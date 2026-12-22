"""Unit tests for article filtering and backup-first non-factor cleanup."""
from __future__ import annotations

import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for entry in (ROOT, ROOT / "scripts"):
    if str(entry) not in sys.path:
        sys.path.insert(0, str(entry))

from cleanup_non_factor_records import cleanup_database
from src.article_filter import (
    classify_article_body, classify_article_metadata, titles_are_near_duplicate,
)
from src.db import StateStore

class TestArticleFilter(unittest.TestCase):
    def test_metadata_blocks_non_factor_examples(self) -> None:
        blocked = [
            "宏观策略周报：政策拐点与市场展望", "A股策略周报：震荡格局下的配置思路",
            "2026年行业配置展望：科技与红利均衡", "估值周报：A股主要指数估值跟踪",
            "新股IPO跟踪：2026年打新策略", "CPI数据点评：通胀温和回升",
        ]
        for title in blocked:
            with self.subTest(title=title):
                decision = classify_article_metadata(title, source_kind="eastmoney_report")
                self.assertFalse(decision.keep)
                self.assertEqual(decision.error_code, "E_NON_FACTOR_REPORT")
        for method_title in (
            "Taming the factor zoo: A Bayesian approach",
            "Dynamic Theme-Level Selection of Equity Factors",
            "因子轮动与风格择时框架研究",
        ):
            with self.subTest(method_title=method_title):
                decision = classify_article_metadata(method_title, source_kind="arxiv")
                self.assertFalse(decision.keep)
                self.assertEqual(decision.error_code, "E_METHODOLOGY_FRAMEWORK")
        f_dec = classify_article_metadata("公众号转述：某多因子策略年化30%", source_kind="cn_industry")
        self.assertFalse(f_dec.keep)
        self.assertEqual(f_dec.error_code, "E_SECOND_HAND_SUMMARY")
        ac_hybrid = classify_article_metadata("高波动风格强势，短期反转因子表现突出", source_kind="eastmoney_report")
        self.assertTrue(ac_hybrid.keep)
    def test_metadata_keeps_factor_examples(self) -> None:
        kept = [
            ("金工：基于全频段量价特征的选股模型", "eastmoney_report"),
            ("市场微观结构研究系列（1）：A股反转之力的微观来源", "sina_report"),
            ("Fama-French Five-Factor Model and Stock Returns", "arxiv"),
            ("CosmosAlpha: A Formulaic Alpha Mining Framework for Equity Returns", "arxiv"),
            ("基于量价因子的多因子选股模型复现", "catalog"),
        ]
        for title, source_kind in kept:
            with self.subTest(title=title):
                decision = classify_article_metadata(title, source_kind=source_kind)
                self.assertTrue(decision.keep)
                self.assertTrue(decision.matched_signals)
    def test_body_classification_and_near_duplicate(self) -> None:
        positive = "因子定义：momentum = close / delay(close, 20) - 1。Rank IC 为 0.08，十分组多空年化收益为 12%。"
        self.assertTrue(classify_article_body(positive, title="动量因子研究").keep)
        self.assertFalse(classify_article_body(
            "公司发布季度经营报告，营业收入同比增长，管理层展望未来市场机会。"
        ).keep)
        pure_c = "因子表现监控：三个月反转最近一周 0.87%，最近一月 0.70%，今年以来 1.07%，历史年化 1.51%。"
        self.assertFalse(classify_article_body(pure_c, title="高波动风格强势，短期反转因子表现突出").keep)
        ac_body = "图3 因子库：因子计算方式 BP=净资产/总市值；图4 沪深300因子表现 最近一周 0.87%，最近一月 0.70%。"
        self.assertTrue(classify_article_body(ac_body, title="高波动风格强势，短期反转因子表现突出").keep)
        self.assertTrue(titles_are_near_duplicate(
            "【国泰君安】市场微观结构研究系列（1）：A股反转之力的微观来源",
            "市场微观结构研究系列(1): A股反转之力的微观来源",
        ))
        self.assertFalse(titles_are_near_duplicate("基于量价特征的选股模型", "Fama-French Five-Factor Model"))
        self.assertTrue(titles_are_near_duplicate("金工：多因子选股模型", "金工：多因子选股模型"))
class TestCleanupDatabase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(); self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name); self.db = self.tmp / "state.sqlite"
        papers = self.tmp / "papers"; papers.mkdir()
        self.cn_pdf = papers / "cn_factor.pdf"; self.cn_pdf.write_bytes(b"%PDF-1.4\n")
        self.arxiv_pdf = papers / "arxiv_factor.pdf"; self.arxiv_pdf.write_bytes(b"%PDF-1.4\n")
        self.abstract_txt = papers / "crossref_abstract.txt"
        self.abstract_txt.write_text("Abstract only: momentum factor in stock returns.", encoding="utf-8")
        self._seed()
    @staticmethod
    def _add_factor(store: StateStore, factor_id: str, article_id: str, work_id: str) -> None:
        inserted = store.insert_factor(
            factor_id=factor_id, canonical_hash=f"hash_{factor_id}",
            article_id=article_id, work_id=work_id,
            meta={"name_cn": factor_id, "name_en": factor_id, "category": "基础因子",
                  "subcategory": "test", "frequency": "日频",
                  "formula_expr": "close / delay(close, 20) - 1", "trust_tier": "C"},
            ir={}, evidence_verified=True,
        )
        assert inserted
    def _seed(self) -> None:
        with StateStore(self.db) as store:
            articles = [
                ("cn_factor", "w_cn", "eastmoney_report", "金工：基于全频段量价特征的选股模型",
                 str(self.cn_pdf), "cn"),
                ("arxiv_factor", "w_arxiv", "arxiv",
                 "Fama-French Five-Factor Model and Stock Returns", str(self.arxiv_pdf), "overseas"),
                ("macro_weekly", "w_macro", "eastmoney_report",
                 "宏观策略周报：政策拐点与市场展望", "", "cn"),
                ("crossref_factor", "w_crossref", "crossref_abstract",
                 "Cross-Sectional Momentum Factor in Stock Returns", str(self.abstract_txt), "overseas"),
            ]
            for article_id, work_id, source_kind, title, local_path, region in articles:
                store.upsert_article(
                    article_id, work_id, source_kind, title,
                    local_path=local_path, status="DONE", region=region,
                )
            for suffix, article_id, work_id in (
                ("cn", "cn_factor", "w_cn"), ("arxiv", "arxiv_factor", "w_arxiv"),
                ("macro", "macro_weekly", "w_macro"), ("crossref", "crossref_factor", "w_crossref"),
            ):
                self._add_factor(store, f"f_{suffix}", article_id, work_id)
            store.record_blocked(
                article_id="macro_weekly", work_id="w_macro", factor_name="macro",
                error_code="E_TEST", reason="test block", raw_expr="", payload={},
            )
            store.record_operator_gap(
                operator_name="test_op", suggested_signature="", article_id="macro_weekly",
                work_id="w_macro", factor_name="macro", formula_expr="", page_ref="",
                required_fields=["close"], notes="test gap",
            )
            store.start_run("run_0", "mock", "test", "test-model", 1)
            for index in range(2):
                store.record_telemetry(
                    run_id=f"run_{index}", worker_id=f"worker_{index}", article_id="macro_weekly",
                    stage="extract", model="test-model", prompt_tokens=10, cached_tokens=0,
                    completion_tokens=5, cost_rmb=0.01, latency_ms=10.0, status="ok",
                )
    def test_dry_run_apply_backup_and_telemetry_preservation(self) -> None:
        before = self.db.read_bytes(); report = self.tmp / "review.csv"
        dry = cleanup_database(self.db, apply=False, report_csv=report)
        self.assertEqual(self.db.read_bytes(), before)
        self.assertEqual(
            (dry["total_articles"], dry["keep_articles"], dry["delete_articles"], dry["unverify_articles"]),
            (4, 2, 1, 1),
        )
        self.assertEqual(
            (dry["delete_factors"], dry["unverify_factors"], dry["delete_blocked"], dry["delete_gaps"]),
            (1, 1, 1, 1),
        )
        self.assertIn("宏观策略周报：政策拐点与市场展望", dry["sample_delete"])
        self.assertIn("金工：基于全频段量价特征的选股模型", dry["sample_keep_cn"])
        self.assertTrue(report.read_bytes().startswith(b"\xef\xbb\xbf"))
        report_text = report.read_text(encoding="utf-8-sig")
        self.assertEqual(
            report_text.splitlines()[0],
            "removed_at,action,article_id,source_kind,region,status,factor_count,source_url,reason,title,removed_formulas",
        )
        for expected in ("macro_weekly", "crossref_factor"):
            self.assertIn(expected, report_text)
        for unexpected in ("cn_factor", "arxiv_factor"):
            self.assertNotIn(unexpected, report_text)
        applied = cleanup_database(self.db, apply=True, backup_dir=self.tmp / "backups")
        backup = Path(applied["backup_path"])
        self.assertTrue(backup.is_file()); self.assertGreater(backup.stat().st_size, 0)
        self.assertEqual(
            (applied["deleted_articles"], applied["deleted_factors"],
             applied["deleted_blocked"], applied["deleted_gaps"],
             applied["unverified_articles"], applied["unverified_factors"]),
            (1, 1, 1, 1, 1, 1),
        )
        backup_conn = sqlite3.connect(backup)
        try:
            self.assertEqual(backup_conn.execute("SELECT COUNT(*) FROM articles").fetchone()[0], 4)
            self.assertEqual(backup_conn.execute("SELECT COUNT(*) FROM telemetry").fetchone()[0], 2)
        finally:
            backup_conn.close()
        conn = sqlite3.connect(self.db)
        conn.row_factory = sqlite3.Row
        try:
            articles = {row["article_id"]: row for row in conn.execute("SELECT * FROM articles")}
            self.assertEqual(set(articles), {"cn_factor", "arxiv_factor", "crossref_factor"})
            self.assertEqual(articles["crossref_factor"]["status"], "UNVERIFIED")
            self.assertEqual(articles["crossref_factor"]["error_msg"], "仅摘要无全文，已标为UNVERIFIED")
            factor_articles = {row[0] for row in conn.execute("SELECT article_id FROM factors")}
            self.assertEqual(factor_articles, {"cn_factor", "arxiv_factor"})
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM blocked_records").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM operator_gaps").fetchone()[0], 0)
            telemetry = conn.execute("SELECT run_id FROM telemetry ORDER BY id").fetchall()
            self.assertEqual({row["run_id"] for row in telemetry}, {"run_0", "run_1"})
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0], 1)
        finally:
            conn.close()
if __name__ == "__main__":
    unittest.main(verbosity=2)
