"""Unit tests for the local interactive Web Control Console (src/web_ui.py)."""
from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
import urllib.error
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
                title="Demo Paper", status="DONE",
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
                }
            },
        )
        self.assertEqual(code3, 200)
        self.assertNotIn("sk-NEW-KEY-ABCDEF1234", raw3)
        upd3 = json.loads(raw3)
        self.assertEqual(upd3["provider_info"]["api_key_masked"], "sk-****1234")
        self.assertEqual(upd3["provider_info"]["base_url"], "http://127.0.0.1:8000/v1")
        self.assertEqual(upd3["provider_info"]["model"], "deepseek-v4.1-flash-1214")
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


if __name__ == "__main__":
    unittest.main(verbosity=2)
