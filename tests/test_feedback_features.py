"""Offline unit tests for 2026-12-21 feedback features: source policy, DB migration & quota, CN sources & inbox, and scheduler domestic ratio."""
from __future__ import annotations

import io
import json
import sqlite3
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock
from urllib.error import HTTPError

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.cn_sources import CN_INBOX_CHANNELS, ingest_cn_industry_sources
from src.db import StateStore
from src.ingest import ingest_inbox
from src.scheduler import Scheduler, build_scout_ids
from src.source_policy import (
    KEY_INSTITUTIONS,
    REGION_CN,
    REGION_OVERSEAS,
    SOURCE_TYPE_WEIGHTS,
    classify_article_source,
    compute_factor_grade,
    compute_region_quota,
)


class _DummyClient:
    model = "mock-test-model"
    max_tokens = 2048


class _DummyRunner:
    def __init__(self, store: StateStore, output_dir: Path, max_workers: int = 5) -> None:
        self.store = store
        self.output_dir = output_dir
        self.max_workers = max_workers
        self.client = _DummyClient()
        self.pricing = {"input_miss": 1.0, "input_hit": 0.2, "output": 2.0}
        self.budget = {"max_total_tokens": 10_000_000, "max_cost_rmb": 100.0}
        self.config = {
            "ingest": {
                "arxiv_categories": ["q-fin.PM", "q-fin.ST"],
                "arxiv_keywords": ["momentum", "factor model", "volatility"],
            },
            "budget": dict(self.budget),
            "scheduler": {},
        }
        self._stop_event = threading.Event()
        self._budget_tripped = False
        self.guard = None
        self.retry_limit = 3
        self.stop_file = None

    def run_batch(self, limit: int = 10, include_failed: bool = True, mode: str = "daemon") -> dict:
        return {"budget_tripped": False, "limit": limit, "mode": mode}


def _base_scheduler_settings(**overrides) -> dict:
    cfg = {
        "domestic_ratio": 0.9,
        "cn_sources_enabled": True,
        "academic_weight": 0.6,
        "scout_workers": 5,
        "continuous_search": False,
        "search_hours": 1.0,
        "search_results": 100,
        "history_pages": 5,
        "max_backlog": 200,
        "crossref_results": 20,
        "report_downloads": 0,
        "report_hour": 23,
        "report_index": False,
        "catalog": False,
        "retries": 2,
        "daily_rmb": 100.0,
        "daily_tokens": 10_000_000,
    }
    cfg.update(overrides)
    return cfg


def _create_legacy_db(db_path: Path) -> None:
    """Create a pre-2026-12-21 SQLite schema without region/source_type/priority_weight or factor color columns."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(
            """
            CREATE TABLE articles (
                article_id TEXT PRIMARY KEY,
                work_id TEXT NOT NULL,
                source_kind TEXT NOT NULL,
                title TEXT NOT NULL,
                authors TEXT DEFAULT '',
                institution TEXT DEFAULT '',
                published TEXT DEFAULT '',
                url TEXT DEFAULT '',
                local_path TEXT DEFAULT '',
                sha256 TEXT DEFAULT '',
                page_count INTEGER DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'PENDING',
                error_msg TEXT DEFAULT '',
                retry_count INTEGER DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE factors (
                factor_id TEXT PRIMARY KEY,
                canonical_hash TEXT NOT NULL,
                article_id TEXT NOT NULL,
                work_id TEXT NOT NULL,
                name_cn TEXT NOT NULL,
                name_en TEXT NOT NULL,
                category TEXT NOT NULL,
                subcategory TEXT NOT NULL,
                frequency TEXT NOT NULL,
                formula_expr TEXT NOT NULL,
                trust_tier TEXT NOT NULL DEFAULT 'C',
                evidence_verified INTEGER NOT NULL DEFAULT 0,
                meta_json TEXT NOT NULL,
                ir_json TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE telemetry (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id TEXT NOT NULL,
                worker_id TEXT NOT NULL,
                article_id TEXT NOT NULL,
                stage TEXT NOT NULL,
                model TEXT NOT NULL,
                prompt_tokens INTEGER NOT NULL DEFAULT 0,
                cached_tokens INTEGER NOT NULL DEFAULT 0,
                completion_tokens INTEGER NOT NULL DEFAULT 0,
                total_tokens INTEGER NOT NULL DEFAULT 0,
                cost_rmb REAL NOT NULL DEFAULT 0.0,
                latency_ms REAL NOT NULL DEFAULT 0.0,
                status TEXT NOT NULL,
                error_msg TEXT DEFAULT '',
                created_at TEXT NOT NULL
            );
            """
        )
        now = "2026-12-18T00:00:00+00:00"
        conn.execute(
            """INSERT INTO articles VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                "legacy_cn",
                "em:1001",
                "eastmoney_report",
                "A股多因子周报：量价选股策略",
                "研究员甲",
                "东方财富证券",
                "2026-12-17",
                "https://data.eastmoney.com/report/1001",
                "",
                "sha_cn",
                8,
                "DONE",
                "",
                0,
                now,
                now,
            ),
        )
        conn.execute(
            """INSERT INTO articles VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                "legacy_os",
                "arXiv:2612.01234",
                "arxiv",
                "Cross-Sectional Factor Momentum",
                "Alice Smith",
                "arXiv q-fin",
                "2026-12-17",
                "https://arxiv.org/abs/2612.01234",
                "",
                "sha_os",
                12,
                "READY",
                "",
                0,
                now,
                now,
            ),
        )
        conn.execute(
            """INSERT INTO factors VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                "f_legacy_cn",
                "hash_legacy_cn",
                "legacy_cn",
                "em:1001",
                "月频量价动量",
                "Monthly PV Momentum",
                "技术因子",
                "动量",
                "月频",
                "ts_mean(returns, 20)",
                "B",
                1,
                json.dumps({"frequency": "月频"}, ensure_ascii=False),
                json.dumps({}, ensure_ascii=False),
                now,
            ),
        )
        conn.execute(
            """INSERT INTO factors VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                "f_legacy_os",
                "hash_legacy_os",
                "legacy_os",
                "arXiv:2612.01234",
                "截面动量",
                "CS Momentum",
                "技术因子",
                "动量",
                "日频",
                "rank(ts_mean(returns, 10))",
                "C",
                0,
                json.dumps({"frequency": "日频"}, ensure_ascii=False),
                json.dumps({}, ensure_ascii=False),
                now,
            ),
        )
        conn.commit()
    finally:
        conn.close()


class TestSourcePolicy(unittest.TestCase):
    def test_domestic_key_sources_classified_high_weight(self) -> None:
        academic_w = SOURCE_TYPE_WEIGHTS["academic_paper"]
        cases = [
            ("cn_simuwang", "私募排排网量化多因子月报", "私募排排网", "https://www.simuwang.com/news/1.html", "private_fund"),
            ("cn_howbuy", "好买基金中低频选股研究", "好买基金", "https://www.howbuy.com/news/1.html", "industry_quant"),
            ("cn_huanian", "华年私募量价因子研究", "华年私募", "https://www.simuwang.com/news/2.html", "private_fund"),
            ("eastmoney_report", "A股基本面选股策略周报", "东方财富证券", "https://data.eastmoney.com/report/1", "broker_research"),
            ("inbox_hibor", "券商金工行业轮动因子研究", "中信证券", "", "broker_research"),
        ]
        for kind, title, inst, url, expected_type in cases:
            with self.subTest(kind=kind):
                res = classify_article_source(kind, title, institution=inst, url=url)
                self.assertEqual(res["region"], REGION_CN)
                self.assertEqual(res["source_type"], expected_type)
                self.assertGreater(res["priority_weight"], academic_w)
                self.assertGreater(res["priority_weight"], 3.0)
        for inst_name in KEY_INSTITUTIONS:
            res = classify_article_source("cn_industry", "量化研究笔记", institution=inst_name)
            self.assertEqual(res["region"], REGION_CN)
            self.assertGreaterEqual(res["priority_weight"], 4.0)

    def test_overseas_academic_and_conference_weights(self) -> None:
        arxiv_res = classify_article_source("arxiv", "Cross-Sectional Momentum Factors", institution="MIT University")
        cr_res = classify_article_source("crossref_abstract", "Asset Pricing Anomalies", institution="Stanford University")
        self.assertEqual(arxiv_res["region"], REGION_OVERSEAS)
        self.assertEqual(arxiv_res["source_type"], "academic_paper")
        self.assertEqual(arxiv_res["priority_weight"], SOURCE_TYPE_WEIGHTS["academic_paper"])
        self.assertEqual(cr_res["region"], REGION_OVERSEAS)
        self.assertEqual(cr_res["source_type"], "academic_paper")
        self.assertEqual(cr_res["priority_weight"], SOURCE_TYPE_WEIGHTS["academic_paper"])

        # High-frequency overseas paper receives further penalty
        hf_res = classify_article_source("arxiv", "High-frequency limit order book imbalance")
        self.assertEqual(hf_res["region"], REGION_OVERSEAS)
        self.assertLess(hf_res["priority_weight"], arxiv_res["priority_weight"])

        # Conference / workshop / symposium / 研讨会 / 论坛
        overseas_confs = [
            ("arxiv", "Quantitative Factor Workshop 2026"),
            ("crossref_abstract", "Annual Asset Pricing Symposium"),
        ]
        for kind, title in overseas_confs:
            with self.subTest(title=title):
                res = classify_article_source(kind, title)
                self.assertEqual(res["source_type"], "conference")
                self.assertEqual(res["region"], REGION_OVERSEAS)
                self.assertEqual(res["priority_weight"], SOURCE_TYPE_WEIGHTS["conference"])
                self.assertLess(res["priority_weight"], SOURCE_TYPE_WEIGHTS["academic_paper"])

        domestic_confs = [
            ("eastmoney_report", "A股量化投资研讨会纪要"),
            ("cn_industry", "中国金融工程年度论坛"),
        ]
        for kind, title in domestic_confs:
            with self.subTest(title=title):
                res = classify_article_source(kind, title)
                self.assertEqual(res["source_type"], "conference")
                self.assertEqual(res["region"], REGION_CN)
                self.assertLess(res["priority_weight"], SOURCE_TYPE_WEIGHTS["broker_research"])

    def test_academic_weight_scales_only_academic_and_conference(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "state.sqlite"
            with StateStore(db_path) as store:
                store.academic_weight = 0.5
                store.upsert_article("a_os", "arXiv:1", "arxiv", "Momentum Paper")
                store.upsert_article("a_conf", "arXiv:2", "arxiv", "Factor Workshop")
                store.upsert_article("a_cn", "sm:1", "cn_simuwang", "私募排排网研究", institution="私募排排网")

                with store.transaction() as conn:
                    weights = dict(conn.execute("SELECT article_id, priority_weight FROM articles").fetchall())
                self.assertAlmostEqual(weights["a_os"], 0.3, places=4)
                # 0.3 * 0.5 = 0.15
                self.assertAlmostEqual(weights["a_conf"], 0.15, places=4)
                # Domestic private fund is NOT multiplied by academic_weight
                self.assertGreaterEqual(weights["a_cn"], 4.0)

                # Floor at 0.1 for very small academic_weight
                store.academic_weight = 0.05
                store.upsert_article("a_floor", "arXiv:3", "arxiv", "Tiny Weight Workshop")
                with store.transaction() as conn:
                    floor_w = conn.execute(
                        "SELECT priority_weight FROM articles WHERE article_id='a_floor'"
                    ).fetchone()[0]
                self.assertAlmostEqual(floor_w, 0.1, places=4)

    def test_compute_region_quota(self) -> None:
        self.assertEqual(compute_region_quota(10, 0.9), (9, 1))
        self.assertEqual(compute_region_quota(50, 0.9), (45, 5))
        self.assertEqual(compute_region_quota(10, 0.0), (0, 10))
        self.assertEqual(compute_region_quota(10, 1.0), (10, 0))
        self.assertEqual(compute_region_quota(10, -0.5), (0, 10))
        self.assertEqual(compute_region_quota(10, 1.5), (10, 0))
        self.assertEqual(compute_region_quota(0, 0.9), (0, 0))

    def test_compute_factor_grade(self) -> None:
        # Green: domestic + low/mid freq + verified
        g_cn = compute_factor_grade(
            {"frequency": "月频"},
            evidence_verified=True,
            article_region=REGION_CN,
            article_source_type="private_fund",
            dsl_ok=True,
        )
        self.assertEqual(g_cn["status_color"], "green")
        self.assertGreaterEqual(g_cn["team_impact_score"], 7.0)

        # Green: overseas high-value + low/mid freq + verified
        g_hv = compute_factor_grade(
            {"frequency": "日频", "team_impact_score": 8.0},
            evidence_verified=True,
            article_region=REGION_OVERSEAS,
            article_source_type="academic_paper",
            dsl_ok=True,
        )
        self.assertEqual(g_hv["status_color"], "green")
        self.assertEqual(g_hv["team_impact_score"], 8.0)

        # Yellow: unverified domestic
        y_unver = compute_factor_grade(
            {"frequency": "周频"},
            evidence_verified=False,
            article_region=REGION_CN,
            article_source_type="broker_research",
            dsl_ok=True,
        )
        self.assertEqual(y_unver["status_color"], "yellow")

        # Yellow: verified overseas academic paper awaiting replication (score < 7)
        y_os = compute_factor_grade(
            {"frequency": "日频"},
            evidence_verified=True,
            article_region=REGION_OVERSEAS,
            article_source_type="academic_paper",
            dsl_ok=True,
        )
        self.assertEqual(y_os["status_color"], "yellow")
        self.assertLess(y_os["team_impact_score"], 7.0)

        # Red: low team_impact_score
        r_low = compute_factor_grade(
            {"frequency": "日频", "team_impact_score": 3.0},
            evidence_verified=True,
            article_region=REGION_CN,
            dsl_ok=True,
        )
        self.assertEqual(r_low["status_color"], "red")

        # Red: high-frequency unverified
        r_hf = compute_factor_grade(
            {"frequency": "高频"},
            evidence_verified=False,
            article_region=REGION_OVERSEAS,
            dsl_ok=True,
        )
        self.assertEqual(r_hf["status_color"], "red")

        # Red: DSL failed
        r_dsl = compute_factor_grade(
            {"frequency": "月频", "team_impact_score": 9.0},
            evidence_verified=True,
            article_region=REGION_CN,
            dsl_ok=False,
        )
        self.assertEqual(r_dsl["status_color"], "red")


class TestDatabaseMigrationAndQuota(unittest.TestCase):
    def test_legacy_schema_auto_migration_and_idempotency(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "legacy.sqlite"
            _create_legacy_db(db_path)

            for _attempt in range(2):
                with StateStore(db_path) as store:
                    with store.transaction() as conn:
                        art_cols = {r[1] for r in conn.execute("PRAGMA table_info(articles)")}
                        fac_cols = {r[1] for r in conn.execute("PRAGMA table_info(factors)")}
                        self.assertTrue({"region", "source_type", "priority_weight"}.issubset(art_cols))
                        self.assertTrue(
                            {"status_color", "color_reason", "team_impact_score", "color_manual"}.issubset(fac_cols)
                        )
                        articles = {
                            r["article_id"]: dict(r)
                            for r in conn.execute("SELECT * FROM articles").fetchall()
                        }
                        factors = {
                            r["factor_id"]: dict(r)
                            for r in conn.execute("SELECT * FROM factors").fetchall()
                        }
                self.assertEqual(articles["legacy_cn"]["region"], REGION_CN)
                self.assertEqual(articles["legacy_cn"]["source_type"], "broker_research")
                self.assertGreater(articles["legacy_cn"]["priority_weight"], 3.0)
                self.assertEqual(articles["legacy_os"]["region"], REGION_OVERSEAS)
                self.assertEqual(articles["legacy_os"]["source_type"], "academic_paper")
                self.assertAlmostEqual(articles["legacy_os"]["priority_weight"], 0.6, places=4)

                self.assertEqual(factors["f_legacy_cn"]["status_color"], "green")
                self.assertTrue(factors["f_legacy_cn"]["color_reason"])
                self.assertEqual(factors["f_legacy_os"]["status_color"], "yellow")
                self.assertTrue(factors["f_legacy_os"]["color_reason"])

    def test_fetch_pending_articles_quota_and_backfill(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # Exact 9:1 split with domestic high weight first
            db_a = Path(tmp) / "quota_a.sqlite"
            with StateStore(db_a) as store:
                for i in range(12):
                    w = 4.5 if i == 0 else 4.0
                    store.upsert_article(
                        f"cn_{i:02d}", f"cn:{i}", "cn_simuwang", f"国内研究 {i}",
                        status="READY", region=REGION_CN, source_type="private_fund", priority_weight=w,
                    )
                for i in range(10):
                    store.upsert_article(
                        f"os_{i:02d}", f"arXiv:{i}", "arxiv", f"Overseas Paper {i}",
                        status="READY", region=REGION_OVERSEAS, source_type="academic_paper", priority_weight=0.6,
                    )
                batch = store.fetch_pending_articles(limit=10, domestic_ratio=0.9)
                self.assertEqual(len(batch), 10)
                self.assertEqual(sum(1 for r in batch if r["region"] == REGION_CN), 9)
                self.assertEqual(sum(1 for r in batch if r["region"] == REGION_OVERSEAS), 1)
                self.assertEqual(batch[0]["article_id"], "cn_00")
                self.assertAlmostEqual(batch[0]["priority_weight"], 4.5, places=4)
                self.assertEqual(batch[-1]["region"], REGION_OVERSEAS)

            # Shortfall backfill: only 3 domestic -> 7 overseas fill remaining slots
            db_b = Path(tmp) / "quota_b.sqlite"
            with StateStore(db_b) as store:
                for i in range(3):
                    store.upsert_article(
                        f"cn_{i}", f"cn:{i}", "cn_simuwang", f"国内研究 {i}",
                        status="READY", region=REGION_CN, source_type="private_fund", priority_weight=4.0,
                    )
                for i in range(12):
                    store.upsert_article(
                        f"os_{i:02d}", f"arXiv:{i}", "arxiv", f"Overseas Paper {i}",
                        status="READY", region=REGION_OVERSEAS, source_type="academic_paper", priority_weight=0.6,
                    )
                batch_b = store.fetch_pending_articles(limit=10, domestic_ratio=0.9)
                self.assertEqual(len(batch_b), 10)
                self.assertEqual(sum(1 for r in batch_b if r["region"] == REGION_CN), 3)
                self.assertEqual(sum(1 for r in batch_b if r["region"] == REGION_OVERSEAS), 7)
                self.assertEqual([r["region"] for r in batch_b[:3]], [REGION_CN] * 3)
                self.assertEqual([r["region"] for r in batch_b[3:]], [REGION_OVERSEAS] * 7)

    def test_region_stats_keys_and_percentages(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "stats.sqlite"
            with StateStore(db_path) as store:
                empty = store.region_stats()
                for key in ("all", "done", "pending", "by_source_type", "by_source_kind"):
                    self.assertIn(key, empty)
                self.assertEqual(empty["all"], {"cn": 0, "overseas": 0, "total": 0, "cn_pct": 0.0, "overseas_pct": 0.0})

                store.upsert_article("c1", "c:1", "cn_simuwang", "私募排排网A", status="DONE",
                                     region=REGION_CN, source_type="private_fund", priority_weight=4.0)
                store.upsert_article("c2", "c:2", "eastmoney_report", "东方财富B", status="READY",
                                     region=REGION_CN, source_type="broker_research", priority_weight=3.2)
                store.upsert_article("c3", "c:3", "cn_howbuy", "好买C", status="FAILED",
                                     region=REGION_CN, source_type="industry_quant", priority_weight=3.5)
                store.upsert_article("o1", "o:1", "arxiv", "Paper 1", status="DONE",
                                     region=REGION_OVERSEAS, source_type="academic_paper", priority_weight=0.6)
                store.upsert_article("o2", "o:2", "crossref_abstract", "Paper 2", status="PENDING",
                                     region=REGION_OVERSEAS, source_type="academic_paper", priority_weight=0.6)

                stats = store.region_stats()
                self.assertEqual(stats["all"], {"cn": 3, "overseas": 2, "total": 5, "cn_pct": 60.0, "overseas_pct": 40.0})
                self.assertEqual(stats["done"], {"cn": 1, "overseas": 1, "total": 2, "cn_pct": 50.0, "overseas_pct": 50.0})
                self.assertEqual(stats["pending"], {"cn": 1, "overseas": 1, "total": 2, "cn_pct": 50.0, "overseas_pct": 50.0})
                self.assertEqual(stats["by_source_type"]["private_fund"], 1)
                self.assertEqual(stats["by_source_type"]["broker_research"], 1)
                self.assertEqual(stats["by_source_type"]["industry_quant"], 1)
                self.assertEqual(stats["by_source_type"]["academic_paper"], 2)
                self.assertEqual(stats["by_source_type"]["conference"], 0)
                self.assertEqual(stats["by_source_kind"]["cn_simuwang"], 1)
                self.assertEqual(stats["by_source_kind"]["arxiv"], 1)

    def test_update_factor_color_manual_override_persists(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "color.sqlite"
            with StateStore(db_path) as store:
                store.upsert_article("art_cn", "sm:1", "cn_simuwang", "私募排排网报告",
                                     region=REGION_CN, source_type="private_fund", priority_weight=4.0)
                store.upsert_article("art_os", "arXiv:1", "arxiv", "Overseas Paper",
                                     region=REGION_OVERSEAS, source_type="academic_paper", priority_weight=0.6)
                meta_base = {
                    "name_cn": "因子",
                    "name_en": "Factor",
                    "category": "技术因子",
                    "subcategory": "动量",
                    "frequency": "月频",
                    "formula_expr": "ts_mean(returns, 20)",
                    "trust_tier": "B",
                }
                store.insert_factor(
                    factor_id="f_cn", canonical_hash="h_cn", article_id="art_cn", work_id="sm:1",
                    meta={**meta_base, "name_cn": "国内因子"}, ir={}, evidence_verified=True,
                )
                store.insert_factor(
                    factor_id="f_os", canonical_hash="h_os", article_id="art_os", work_id="arXiv:1",
                    meta={**meta_base, "name_cn": "海外因子", "frequency": "日频"}, ir={}, evidence_verified=False,
                )
                self.assertEqual(store.factor_color_counts(), {"green": 1, "yellow": 1, "red": 0})

                self.assertFalse(store.update_factor_color("f_cn", "purple", "bad"))
                self.assertFalse(store.update_factor_color("missing", "red", "bad"))
                self.assertTrue(store.update_factor_color("f_cn", "red", "人工驳回：存在未来函数", manual=True))
                self.assertTrue(store.update_factor_color("f_os", "green", "", manual=True))
                self.assertEqual(store.factor_color_counts(), {"green": 1, "yellow": 0, "red": 1})

            # Reopening must NOT overwrite manually overridden colors (even when color_reason is empty)
            with StateStore(db_path) as store:
                self.assertEqual(store.factor_color_counts(), {"green": 1, "yellow": 0, "red": 1})
                rows = {r["factor_id"]: r for r in store.list_all_factors()}
                self.assertEqual(rows["f_cn"]["status_color"], "red")
                self.assertEqual(rows["f_cn"]["color_reason"], "人工驳回：存在未来函数")
                self.assertEqual(rows["f_cn"]["color_manual"], 1)
                self.assertEqual(rows["f_os"]["status_color"], "green")
                self.assertEqual(rows["f_os"]["color_manual"], 1)


class TestCnSourcesAndInbox(unittest.TestCase):
    def test_ingest_inbox_recognizes_cn_channels(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            inbox = root / "inbox"
            expected = {
                "simuwang": ("inbox_simuwang", "private_fund", 4.0),
                "howbuy": ("inbox_howbuy", "industry_quant", 4.0),
                "huanian": ("inbox_huanian", "private_fund", 4.0),
                "industry_quant": ("inbox_industry_quant", "industry_quant", 3.5),
            }
            for ch in CN_INBOX_CHANNELS:
                ch_dir = inbox / ch
                ch_dir.mkdir(parents=True, exist_ok=True)
                (ch_dir / f"{ch}_note.txt").write_text(
                    f"Unique content for {ch} quantitative factor research note.", encoding="utf-8"
                )
            with StateStore(root / "state.sqlite") as store:
                res = ingest_inbox(store, inbox)
                self.assertEqual(res["added"], 4)
                with store.transaction() as conn:
                    rows = {
                        r["source_kind"]: dict(r)
                        for r in conn.execute("SELECT source_kind, region, source_type, priority_weight FROM articles")
                    }
                for ch, (source_kind, exp_type, min_weight) in expected.items():
                    with self.subTest(channel=ch):
                        self.assertIn(source_kind, rows)
                        self.assertEqual(rows[source_kind]["region"], REGION_CN)
                        self.assertEqual(rows[source_kind]["source_type"], exp_type)
                        self.assertGreaterEqual(rows[source_kind]["priority_weight"], min_weight)

    def test_ingest_cn_industry_sources_mocked_happy_and_error_paths(self) -> None:
        body_text = (
            "本文围绕中低频量化选股与多因子模型展开实证分析，"
            "系统评估量价因子、基本面因子与行业轮动策略在沪深300和中证500成分股上的超额收益稳定性。"
            "研究结果表明，结合换手率调整与波动率中性化处理后，"
            "指数增强组合在不同市场环境中均保持较为平稳的风险收益特征，适合作为中长期配置的基础信号。"
            "此外，文章进一步对比了月频与周频调仓条件下的交易成本敏感性，"
            "验证了多因子合成权重在样本外区间仍具备持续的选股区分度与稳健性，为金融工程团队提供可落地的实务参考。"
        )
        robots_txt = "User-agent: *\nAllow: /\n"
        simuwang_list = (
            '<html><body>'
            '<a href="/news/2026-12-20/10001.html">华年私募量化多因子选股策略分析</a>'
            '<a href="/news/2026-12-20/10002.html">高频做市招聘启事</a>'
            '</body></html>'
        )
        howbuy_list = (
            '<html><body>'
            '<a href="/news/20001.html">中低频量价因子与指数增强研究</a>'
            '</body></html>'
        )
        article_html = (
            f"<html><body><article><p>发布日期：2026-12-20</p><p>{body_text}</p></article></body></html>"
        )

        def fake_read_ok(url: str) -> str:
            if url.endswith("/robots.txt"):
                return robots_txt
            if url == "https://www.simuwang.com/news":
                return simuwang_list
            if url == "https://www.howbuy.com/news/":
                return howbuy_list
            return article_html

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with StateStore(root / "ok.sqlite") as store:
                with mock.patch("src.cn_sources._read_public", side_effect=fake_read_ok), \
                     mock.patch("src.cn_sources.time.sleep"):
                    res = ingest_cn_industry_sources(store, root / "dl_ok", {"cn_sources_enabled": True})
                self.assertEqual(res["added"], 2)
                self.assertEqual(res["failed"], 0)
                self.assertEqual(res["errors"], {})
                with store.transaction() as conn:
                    rows = [dict(r) for r in conn.execute("SELECT source_kind, region, priority_weight FROM articles")]
                self.assertEqual(len(rows), 2)
                for row in rows:
                    self.assertEqual(row["region"], REGION_CN)
                    self.assertGreaterEqual(row["priority_weight"], 3.5)
                self.assertIn("cn_huanian", {r["source_kind"] for r in rows})
                self.assertIn("cn_howbuy", {r["source_kind"] for r in rows})

                # Disabled flag makes zero HTTP calls
                with mock.patch("src.cn_sources._read_public") as mock_http:
                    res_off = ingest_cn_industry_sources(store, root / "dl_off", {"cn_sources_enabled": False})
                mock_http.assert_not_called()
                self.assertEqual(res_off["added"], 0)

            # Partial HTTP 403 on simuwang does not stop howbuy
            def fake_read_403_and_ok(url: str) -> str:
                if "simuwang.com" in url:
                    raise HTTPError(url, 403, "Forbidden", None, io.BytesIO(b"forbidden"))
                return fake_read_ok(url)

            with StateStore(root / "err1.sqlite") as store:
                with mock.patch("src.cn_sources._read_public", side_effect=fake_read_403_and_ok), \
                     mock.patch("src.cn_sources.time.sleep"):
                    res_err = ingest_cn_industry_sources(store, root / "dl_err1", {"cn_sources_enabled": True})
                self.assertEqual(res_err["added"], 1)
                self.assertEqual(res_err["failed"], 1)
                self.assertIn("simuwang", res_err["errors"])
                self.assertIn("HTTPError", res_err["errors"]["simuwang"])

            # Both HTTP 403 and TimeoutError are recorded without raising
            def fake_read_both_fail(url: str) -> str:
                if "simuwang.com" in url:
                    raise HTTPError(url, 403, "Forbidden", None, io.BytesIO(b"forbidden"))
                raise TimeoutError("request timed out")

            with StateStore(root / "err2.sqlite") as store:
                with mock.patch("src.cn_sources._read_public", side_effect=fake_read_both_fail), \
                     mock.patch("src.cn_sources.time.sleep"):
                    res_both = ingest_cn_industry_sources(store, root / "dl_err2", {"cn_sources_enabled": True})
                self.assertEqual(res_both["added"], 0)
                self.assertEqual(res_both["failed"], 2)
                self.assertIn("HTTPError", res_both["errors"]["simuwang"])
                self.assertIn("TimeoutError", res_both["errors"]["howbuy"])


class TestSchedulerDomesticRatio(unittest.TestCase):
    def test_offline_cycle_creates_cn_inbox_dirs_without_network(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root / "runs"
            inbox = root / "inbox"
            with StateStore(folder / "state.sqlite") as store:
                runner = _DummyRunner(store, folder / "outputs")
                sched = Scheduler(runner, folder, _base_scheduler_settings(), offline=True, inbox=inbox)
                with mock.patch("src.scheduler.ingest_arxiv") as m_arxiv, \
                     mock.patch("src.scheduler.ingest_crossref") as m_cr, \
                     mock.patch("src.scheduler.ingest_bibtex") as m_bib, \
                     mock.patch("src.scheduler.ingest_cn_industry_sources") as m_cn, \
                     mock.patch("src.scheduler.refresh") as m_em:
                    sched.cycle(limit=5)
                m_arxiv.assert_not_called()
                m_cr.assert_not_called()
                m_bib.assert_not_called()
                m_cn.assert_not_called()
                m_em.assert_not_called()
                for ch in CN_INBOX_CHANNELS:
                    self.assertTrue((inbox / ch).is_dir(), f"Missing inbox/{ch}")

    def test_domestic_ratio_scales_and_skips_overseas_search(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # ratio = 0.9 with search_results=100, crossref_results=20 -> arXiv total 10 (5+5), crossref 2
            f1 = root / "runs_09"
            with StateStore(f1 / "state.sqlite") as store:
                runner = _DummyRunner(store, f1 / "outputs")
                sched = Scheduler(
                    runner, f1, _base_scheduler_settings(domestic_ratio=0.9, scout_workers=1),
                    offline=False, inbox=root / "inbox_09",
                )
                with mock.patch("src.scheduler.ingest_arxiv", return_value={"added": 0, "received": 5}) as m_arxiv, \
                     mock.patch("src.scheduler.ingest_crossref", return_value={"added": 0}) as m_cr, \
                     mock.patch("src.scheduler.ingest_bibtex", return_value={"added": 0}), \
                     mock.patch("src.scheduler.ingest_cn_industry_sources", return_value={"added": 0}) as m_cn, \
                     mock.patch("src.scheduler.time.sleep"):
                    sched.collect()
                self.assertEqual(m_cn.call_count, 1)
                self.assertEqual(m_arxiv.call_count, 2)
                arxiv_sizes = [c.kwargs["max_results"] for c in m_arxiv.call_args_list]
                self.assertEqual(arxiv_sizes, [5, 5])
                self.assertEqual(m_cr.call_count, 1)
                self.assertEqual(m_cr.call_args.args[3], 2)

            # ratio = 1.0 skips overseas arXiv & Crossref while keeping CN sources active
            f2 = root / "runs_10"
            with StateStore(f2 / "state.sqlite") as store:
                runner = _DummyRunner(store, f2 / "outputs")
                sched = Scheduler(
                    runner, f2, _base_scheduler_settings(domestic_ratio=1.0, scout_workers=1),
                    offline=False, inbox=root / "inbox_10",
                )
                with mock.patch("src.scheduler.ingest_arxiv") as m_arxiv, \
                     mock.patch("src.scheduler.ingest_crossref") as m_cr, \
                     mock.patch("src.scheduler.ingest_bibtex", return_value={"added": 0}), \
                     mock.patch("src.scheduler.ingest_cn_industry_sources", return_value={"added": 0}) as m_cn:
                    sched.collect()
                m_arxiv.assert_not_called()
                m_cr.assert_not_called()
                self.assertEqual(m_cn.call_count, 1)

    def test_build_scout_ids_range_1_to_20(self) -> None:
        for n in range(1, 21):
            with self.subTest(n=n):
                ids = build_scout_ids(n)
                self.assertEqual(len(ids), n)
                self.assertEqual(len(set(ids)), n)
                if n >= 6:
                    self.assertIn("scout-arxiv", ids)
                balanced = build_scout_ids(n, domestic_ratio=0.5)
                self.assertEqual(len(balanced), n)
                self.assertIn("scout-arxiv", balanced)


if __name__ == "__main__":
    unittest.main(verbosity=2)
