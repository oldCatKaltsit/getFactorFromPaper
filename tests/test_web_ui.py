"""Unit tests for the local interactive Web Control Console (src/web_ui.py)."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.db import StateStore
from src.web_ui import create_server


class TestWebConsole(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.cfg_path = self.tmp / "config.json"
        self.db_path = self.tmp / "runs" / "state.sqlite"
        self.db_path.parent.mkdir(parents=True, exist_ok=True)

        # Seed a config.json containing a fake secret api_key to ensure zero leakage & preservation
        base = json.loads((ROOT / "config.example.json").read_text(encoding="utf-8"))
        base["provider"]["api_key"] = "sk-TOP-SECRET-DO-NOT-LEAK-9999"
        self.cfg_path.write_text(json.dumps(base, ensure_ascii=False, indent=2), encoding="utf-8")

        with StateStore(self.db_path) as store:
            store.upsert_article(
                article_id="art_demo", work_id="arXiv:2612.00001", source_kind="arxiv",
                title="Demo Momentum Paper", url="https://arxiv.org/abs/2612.00001", status="DONE",
            )
            store.upsert_article(
                article_id="art_next", work_id="arXiv:2612.00002", source_kind="arxiv",
                title="Queued Volatility Paper", url="https://arxiv.org/abs/2612.00002", status="READY",
            )
            store.insert_factor(
                factor_id="demo_mom_20",
                canonical_hash="hash_demo_1",
                article_id="art_demo",
                work_id="arXiv:2612.00001",
                meta={
                    "factor_id": "demo_mom_20",
                    "name_cn": "20日动量因子",
                    "name_en": "Momentum 20D",
                    "category": "技术因子",
                    "subcategory": "动量",
                    "frequency": "日频",
                    "formula_expr": "ts_mean(returns, 20)",
                    "trust_tier": "C",
                    "source_name": "Demo Momentum Paper",
                },
                ir={"evidence_snippet": "We define 20-day momentum as ts_mean(returns, 20).", "definition_page": 3},
                evidence_verified=True,
            )
            store.insert_factor(
                factor_id="demo_vol_20",
                canonical_hash="hash_demo_2",
                article_id="art_demo",
                work_id="arXiv:2612.00001",
                meta={
                    "factor_id": "demo_vol_20",
                    "name_cn": "20日波动率风险",
                    "name_en": "Volatility 20D",
                    "category": "风险因子",
                    "subcategory": "波动率",
                    "frequency": "日频",
                    "formula_expr": "ts_std(returns, 20)",
                    "trust_tier": "C",
                    "source_name": "Demo Momentum Paper",
                },
                ir={"evidence_snippet": "20-day return std.", "definition_page": 5},
                evidence_verified=False,
            )
            store.record_operator_gap(
                operator_name="cs_neutralize",
                suggested_signature="cs_neutralize(x, industry)",
                article_id="art_demo",
                work_id="arXiv:2612.00001",
                factor_name="IndNeutMom",
                formula_expr="cs_neutralize(ts_mean(returns, 20), industry)",
                page_ref="P4",
                required_fields=["returns", "industry"],
                notes="Missing operator",
            )
            store.record_telemetry(
                run_id="run_test_1",
                worker_id="agent-01",
                article_id="art_demo",
                stage="extract",
                model="deepseek-flash",
                prompt_tokens=2000,
                cached_tokens=1500,
                completion_tokens=400,
                cost_rmb=0.0025,
                latency_ms=2000.0,
                status="ok",
            )

        self.server, self.proc_mgr = create_server(
            host="127.0.0.1", port=0, root=ROOT, config_path=self.cfg_path, db_path=self.db_path
        )
        self.port = self.server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self._thread.start()
        self.addCleanup(self._shutdown)

    def _shutdown(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def _req(self, path: str, payload: dict | None = None) -> tuple[int, str]:
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        headers = {"Content-Type": "application/json"} if data is not None else {}
        req = urllib.request.Request(self.base_url + path, data=data, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, resp.read().decode("utf-8")
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode("utf-8")

    def test_index_html_served(self) -> None:
        code, body = self._req("/")
        self.assertEqual(code, 200)
        self.assertIn("getFactorFromPaper 控制台", body)
        self.assertIn("daily_rmb", body)
        self.assertIn("duration_minutes", body)
        self.assertIn("tokRateBadge", body)
        self.assertIn("articlesPanel", body)
        self.assertIn("agentsPanel", body)
        self.assertIn("scoutModal", body)
        self.assertIn("factorLibModal", body)
        self.assertIn("regionRatioCard", body)

    def test_config_get_and_post_preserve_secret(self) -> None:
        code, raw = self._req("/api/config")
        self.assertEqual(code, 200)
        self.assertNotIn("sk-TOP-SECRET", raw)
        cfg = json.loads(raw)
        self.assertTrue(cfg["provider_info"]["has_api_key_in_file"])

        # Update daily/total RMB, tokens, duration, search_hours
        code2, raw2 = self._req(
            "/api/config",
            {
                "budget": {"max_cost_rmb": 150.0, "max_total_tokens": 90000000},
                "scheduler": {"daily_rmb": 80.0, "daily_tokens": 50000000, "search_hours": 1.0, "report_hour": 19},
                "console_defaults": {"engine": "DSH", "workers": 2, "limit": 20, "interval": 45, "duration_minutes": 180},
            },
        )
        self.assertEqual(code2, 200)
        updated = json.loads(raw2)
        self.assertEqual(updated["budget"]["max_cost_rmb"], 150.0)
        self.assertEqual(updated["scheduler"]["daily_rmb"], 80.0)
        self.assertEqual(updated["console_defaults"]["duration_minutes"], 180.0)

        # Ensure secret api_key on disk was untouched
        persisted = json.loads(self.cfg_path.read_text(encoding="utf-8"))
        self.assertEqual(persisted["provider"]["api_key"], "sk-TOP-SECRET-DO-NOT-LEAK-9999")
        self.assertEqual(updated["provider_info"]["api_key_masked"], "sk-****9999")

        # Update api_key, base_url, model via UI and verify masked response + persistence
        code3, raw3 = self._req(
            "/api/config",
            {
                "provider": {
                    "api_key": "sk-NEW-KEY-ABCDEF1234",
                    "base_url": "http://127.0.0.1:8000/v1/",
                    "model": "deepseek-v4.1-flash-1214",
                    "verify_ssl": False,
                    "bypass_proxy": True,
                }
            },
        )
        self.assertEqual(code3, 200)
        self.assertNotIn("sk-NEW-KEY-ABCDEF1234", raw3)
        upd3 = json.loads(raw3)
        self.assertEqual(upd3["provider_info"]["api_key_masked"], "sk-****1234")
        self.assertEqual(upd3["provider_info"]["base_url"], "http://127.0.0.1:8000/v1")
        self.assertEqual(upd3["provider_info"]["model"], "deepseek-v4.1-flash-1214")
        self.assertFalse(upd3["provider_info"]["verify_ssl"])
        self.assertTrue(upd3["provider_info"]["bypass_proxy"])
        persisted2 = json.loads(self.cfg_path.read_text(encoding="utf-8"))
        self.assertEqual(persisted2["provider"]["api_key"], "sk-NEW-KEY-ABCDEF1234")

        # Clear api_key via UI
        code4, raw4 = self._req("/api/config", {"provider": {"clear_api_key": True}})
        self.assertEqual(code4, 200)
        self.assertFalse(json.loads(raw4)["provider_info"]["has_api_key_in_file"])
        self.assertNotIn("api_key", json.loads(self.cfg_path.read_text(encoding="utf-8"))["provider"])

    def test_config_rejects_invalid_bounds(self) -> None:
        code, _ = self._req("/api/config", {"scheduler": {"daily_rmb": -5}})
        self.assertEqual(code, 400)
        code2, _ = self._req("/api/config", {"console_defaults": {"engine": "DSH", "workers": 50}})
        self.assertEqual(code2, 400)

    def test_status_stop_cooldown_and_export(self) -> None:
        code, raw = self._req("/api/status")
        self.assertEqual(code, 200)
        st = json.loads(raw)
        self.assertEqual(st["queue"].get("DONE"), 1)
        self.assertFalse(st["process"]["running"])

        # Stop creates STOP file
        code_s, _ = self._req("/api/control/stop", {})
        self.assertEqual(code_s, 200)
        self.assertTrue((self.db_path.parent / "STOP").exists())

        # Reset cooldown clears next_search
        (self.db_path.parent / "schedule.json").write_text('{"next_search": 9999999999}', encoding="utf-8")
        code_r, raw_r = self._req("/api/control/reset-cooldown", {})
        self.assertEqual(code_r, 200)
        self.assertEqual(json.loads(raw_r)["schedule"]["next_search"], 0)

        # Export produces CSV and reports
        code_e, raw_e = self._req("/api/control/export", {})
        self.assertEqual(code_e, 200)
        exp = json.loads(raw_e)["exported"]
        self.assertTrue(Path(exp["factors_meta_csv"]).is_file())
        self.assertTrue(Path(exp["usage_report_md"]).is_file())

    def test_token_rate_active_articles_and_factor_library(self) -> None:
        # Write a live active_articles.json referencing our current alive PID
        act_path = self.db_path.parent / "active_articles.json"
        act_path.write_text(
            json.dumps(
                {
                    "pid": os.getpid(),
                    "run_id": "run_live",
                    "updated_ts": time.time(),
                    "active": [
                        {
                            "article_id": "art_next",
                            "work_id": "arXiv:2612.00002",
                            "title": "Queued Volatility Paper",
                            "source_kind": "arxiv",
                            "worker_id": "agent-01",
                            "stage": "大模型提取",
                            "started_at": time.time() - 5,
                        }
                    ],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        code, raw = self._req("/api/status")
        self.assertEqual(code, 200)
        st = json.loads(raw)
        self.assertGreater(st["token_rate"]["tok_per_sec_10s"], 0.0)
        self.assertGreater(st["token_rate"]["avg_call_out_tok_per_sec"], 0.0)
        self.assertEqual(len(st["active_articles"]), 1)
        self.assertEqual(st["active_articles"][0]["stage"], "大模型提取")
        self.assertEqual(len(st["recent_articles"]), 1)
        self.assertEqual(st["recent_articles"][0]["factor_count"], 2)
        # art_next is active so it should be excluded from up_next_articles
        self.assertEqual(len(st["up_next_articles"]), 0)

        # Dead PID active_articles.json should be ignored automatically
        act_path.write_text(
            json.dumps({"pid": 99999999, "updated_ts": time.time(), "active": [{"article_id": "x"}]}),
            encoding="utf-8",
        )
        _, raw2 = self._req("/api/status")
        st2 = json.loads(raw2)
        self.assertEqual(len(st2["active_articles"]), 0)
        self.assertEqual(len(st2["up_next_articles"]), 1)

        # Factor library search, category filter, verified filter, and CSV download
        c_all, r_all = self._req("/api/factors")
        self.assertEqual(c_all, 200)
        lib = json.loads(r_all)
        self.assertEqual(lib["all_total"], 2)
        self.assertEqual(lib["verified_total"], 1)
        self.assertEqual(lib["category_counts"].get("技术因子"), 1)
        self.assertEqual(lib["category_counts"].get("风险因子"), 1)
        self.assertEqual(lib["items"][0]["article_title"], "Demo Momentum Paper")

        q_cat = urllib.parse.urlencode({"category": "技术因子", "verified": "1", "q": "动量"})
        c_f, r_f = self._req(f"/api/factors?{q_cat}")
        self.assertEqual(c_f, 200)
        lib_f = json.loads(r_f)
        self.assertEqual(lib_f["total"], 1)
        self.assertEqual(lib_f["items"][0]["factor_id"], "demo_mom_20")
        self.assertEqual(lib_f["items"][0]["ir"]["definition_page"], 3)

        # Operator gaps API
        c_g, r_g = self._req("/api/operator-gaps")
        self.assertEqual(c_g, 200)
        gaps = json.loads(r_g)
        self.assertEqual(gaps["total"], 1)
        self.assertEqual(gaps["summary"][0]["operator_name"], "cs_neutralize")

        # CSV download API
        c_csv, r_csv = self._req("/api/download/factors.csv")
        self.assertEqual(c_csv, 200)
        self.assertIn("factor_id", r_csv)
        self.assertIn("demo_mom_20", r_csv)

    def test_agents_activity_api(self) -> None:
        live_path = self.db_path.parent / "agent_live.json"
        live_path.write_text(
            json.dumps(
                {
                    "pid": os.getpid(),
                    "updated_ts": time.time(),
                    "agents": {
                        "scout-arxiv": {
                            "agent_id": "scout-arxiv",
                            "role": "联网采集",
                            "action": "在网上找文章",
                            "stage": "latest",
                            "target": "arXiv 最新论文",
                            "detail": "检索量化关键词",
                            "started_at": time.time() - 8,
                            "updated_at": time.time(),
                        },
                        "scout-crossref-1": {
                            "agent_id": "scout-crossref-1",
                            "role": "联网采集",
                            "action": "在网上找文章",
                            "stage": "crossref",
                            "target": "Crossref 通道 1",
                            "detail": "factor investing",
                            "started_at": time.time() - 4,
                            "updated_at": time.time(),
                        },
                    },
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        ev_path = self.db_path.parent / "agent_events.jsonl"
        ev_path.write_text(
            json.dumps(
                {
                    "ts": "2026-12-17T07:00:00+00:00",
                    "agent_id": "scout-net",
                    "role": "联网采集",
                    "action": "在网上找文章",
                    "stage": "arXiv最新检索",
                    "target": "arXiv",
                    "detail": "新增 5 篇",
                    "status": "ok",
                    "tokens": 0,
                    "duration_s": 3.2,
                },
                ensure_ascii=False,
            ) + "\n",
            encoding="utf-8",
        )

        # Configure API pool of 50 total workers, default 5 scouts -> 5 scouts + 45 readers = 50 total
        c_pool, _ = self._req("/api/config", {"console_defaults": {"engine": "API", "workers": 50}})
        self.assertEqual(c_pool, 200)
        code, raw = self._req("/api/agents")
        self.assertEqual(code, 200)
        act = json.loads(raw)
        self.assertEqual(act["summary"]["busy_count"], 2)
        self.assertEqual(act["summary"]["scouting_count"], 2)
        self.assertTrue(act["summary"]["scouting"])
        self.assertEqual(act["summary"]["scout_total"], 5)
        self.assertEqual(act["summary"]["reader_total"], 45)
        self.assertEqual(act["summary"]["total_agents"], 50)
        # Timeline should merge legacy scout-net JSONL event (mapped to scout-arxiv) and agent-01 SQLite telemetry
        ids_in_tl = {e["agent_id"] for e in act["timeline"]}
        self.assertIn("scout-arxiv", ids_in_tl)
        self.assertIn("agent-01", ids_in_tl)

        # Also exposed inside /api/status
        code_s, raw_s = self._req("/api/status")
        self.assertEqual(code_s, 200)
        st = json.loads(raw_s)
        self.assertIn("agent_activity", st)
        self.assertTrue(st["agent_activity"]["summary"]["scouting"])

        # Update scout_workers to 10 inside 50-agent pool -> 10 scouts + 40 readers = STILL 50 total!
        code_sw, raw_sw = self._req("/api/config", {"scheduler": {"scout_workers": 10, "continuous_search": True}})
        self.assertEqual(code_sw, 200)
        self.assertEqual(json.loads(raw_sw)["scheduler"]["scout_workers"], 10)
        c_ag10, r_ag10 = self._req("/api/agents")
        self.assertEqual(c_ag10, 200)
        ag10 = json.loads(r_ag10)
        self.assertEqual(ag10["summary"]["scout_total"], 10)
        self.assertEqual(ag10["summary"]["reader_total"], 40)
        self.assertEqual(ag10["summary"]["total_agents"], 50)
        # Out-of-bounds scout_workers rejected
        c_bad, _ = self._req("/api/config", {"scheduler": {"scout_workers": 25}})
        self.assertEqual(c_bad, 400)

    def test_region_ratio_factor_colors_and_corrupt_status_resilience(self) -> None:
        # Insert a domestic article & factor so both cn and overseas are present
        with StateStore(self.db_path) as store:
            store.upsert_article(
                article_id="art_cn_1",
                work_id="simuwang:1",
                source_kind="cn_simuwang",
                title="私募排排网：A股中低频多因子选股研究",
                institution="私募排排网",
                url="https://www.simuwang.com/news/2026-12-20/1001.html",
                status="DONE",
            )
            store.insert_factor(
                factor_id="cn_mom_lowfreq",
                canonical_hash="hash_cn_1",
                article_id="art_cn_1",
                work_id="simuwang:1",
                meta={
                    "factor_id": "cn_mom_lowfreq",
                    "name_cn": "中低频行业动量",
                    "name_en": "CN LowFreq Mom",
                    "category": "技术因子",
                    "subcategory": "动量",
                    "frequency": "月频",
                    "formula_expr": "delay(close, 21) / delay(close, 126) - 1",
                    "trust_tier": "C",
                },
                ir={"definition_page": 1},
                evidence_verified=True,
                status_color="green",
                color_reason="国内私募来源且已核验",
                team_impact_score=9.0,
            )

        # Corrupt status.json and schedule.json must not crash /api/status
        (self.db_path.parent / "status.json").write_text("{broken json", encoding="utf-8")
        (self.db_path.parent / "schedule.json").write_text("{broken json", encoding="utf-8")
        code_s, raw_s = self._req("/api/status")
        self.assertEqual(code_s, 200)
        st = json.loads(raw_s)
        self.assertAlmostEqual(st["target_domestic_ratio"], 0.9)
        self.assertEqual(st["region_stats"]["all"]["cn"], 1)
        self.assertEqual(st["region_stats"]["all"]["overseas"], 2)
        self.assertEqual(st["region_stats"]["today"]["cn"], 1)
        self.assertEqual(st["region_stats"]["today"]["overseas"], 2)
        self.assertIn("overseas_gate", st)
        self.assertTrue(st["overseas_throttled"])  # 2 overseas >= burst_cap 2 under 9:1
        self.assertEqual(st["factor_colors"]["green"], 1)

        # Config update for domestic_ratio, cn_sources_enabled, academic_weight + new CN/strict flags
        c_cfg, r_cfg = self._req(
            "/api/config",
            {
                "scheduler": {
                    "domestic_ratio": 0.85,
                    "cn_sources_enabled": False,
                    "cn_academic_enabled": False,
                    "sina_reports_enabled": False,
                    "eastmoney_api_enabled": False,
                    "strict_evidence": True,
                    "overseas_burst_cap": 4,
                    "cn_max_per_site": 10,
                    "academic_weight": 0.4,
                }
            },
        )
        self.assertEqual(c_cfg, 200)
        cfg = json.loads(r_cfg)["scheduler"]
        self.assertAlmostEqual(cfg["domestic_ratio"], 0.85)
        self.assertFalse(cfg["cn_sources_enabled"])
        self.assertFalse(cfg["cn_academic_enabled"])
        self.assertFalse(cfg["sina_reports_enabled"])
        self.assertFalse(cfg["eastmoney_api_enabled"])
        self.assertTrue(cfg["strict_evidence"])
        self.assertEqual(cfg["overseas_burst_cap"], 4)
        self.assertEqual(cfg["cn_max_per_site"], 10)
        self.assertAlmostEqual(cfg["academic_weight"], 0.4)

        # Invalid domestic_ratio / academic_weight / burst_cap rejected
        self.assertEqual(self._req("/api/config", {"scheduler": {"domestic_ratio": 1.5}})[0], 400)
        self.assertEqual(self._req("/api/config", {"scheduler": {"academic_weight": 5.0}})[0], 400)
        self.assertEqual(self._req("/api/config", {"scheduler": {"overseas_burst_cap": 99}})[0], 400)

        # Reset cooldown clears next_cn, next_sina, next_cn_acad, next_snowball as well
        c_rc, r_rc = self._req("/api/control/reset-cooldown", {})
        self.assertEqual(c_rc, 200)
        rc_sched = json.loads(r_rc)["schedule"]
        for key in ("next_cn", "next_sina", "next_cn_acad", "next_snowball"):
            self.assertEqual(rc_sched[key], 0)

        # Filter /api/factors by color and region
        c_g, r_g = self._req("/api/factors?color=green&region=cn")
        self.assertEqual(c_g, 200)
        lib_g = json.loads(r_g)
        self.assertEqual(lib_g["total"], 1)
        self.assertEqual(lib_g["items"][0]["factor_id"], "cn_mom_lowfreq")
        self.assertEqual(lib_g["items"][0]["status_color"], "green")
        self.assertEqual(lib_g["region_counts"]["cn"], 1)

        # Manual override via POST /api/factors/color (200 / 400 / 404)
        c_ok, r_ok = self._req(
            "/api/factors/color",
            {"factor_id": "demo_vol_20", "status_color": "red", "color_reason": "人工复核：不适配中低频"},
        )
        self.assertEqual(c_ok, 200)
        ok_obj = json.loads(r_ok)
        self.assertTrue(ok_obj["ok"])
        self.assertEqual(ok_obj["status_color"], "red")
        self.assertEqual(ok_obj["color_counts"]["red"], 1)

        self.assertEqual(
            self._req("/api/factors/color", {"factor_id": "demo_vol_20", "status_color": "purple"})[0],
            400,
        )
        self.assertEqual(
            self._req("/api/factors/color", {"factor_id": "nonexistent_factor", "status_color": "green"})[0],
            404,
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
