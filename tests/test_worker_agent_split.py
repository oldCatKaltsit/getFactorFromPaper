"""Unit tests for independent search-worker and reader-agent pool sizing."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.scheduler import build_scout_ids, split_agent_pool
from src.web_ui import (
    collect_agent_activity,
    read_safe_settings,
    save_safe_settings,
)

EXAMPLE = ROOT / "config.example.json"


class WorkerAgentSplitTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.config_path = self.root / "config.json"

    def test_search_workers_do_not_subtract_from_readers(self):
        self.assertEqual(split_agent_pool(50, 30), (30, 50))

    def test_pool_upper_bounds_and_clamping(self):
        self.assertEqual(split_agent_pool(60, 50), (50, 60))
        self.assertEqual(split_agent_pool(1, 1), (1, 1))
        self.assertEqual(split_agent_pool(999, 999), (50, 60))
        self.assertEqual(split_agent_pool(-10, 999), (50, 1))
        self.assertEqual(split_agent_pool(999, -10), (1, 60))

    def test_scout_ids_are_unique_for_30_and_50(self):
        for count in (30, 50):
            with self.subTest(count=count):
                ids = build_scout_ids(count, 0.9)
                self.assertEqual(len(ids), count)
                self.assertEqual(len(set(ids)), count)
                self.assertTrue(all(item.startswith("scout-") for item in ids))

    def test_safe_settings_defaults_from_example(self):
        settings = read_safe_settings(self.config_path, EXAMPLE)
        self.assertEqual(settings["scheduler"]["search_workers"], 30)
        self.assertEqual(settings["scheduler"]["scout_workers"], 30)
        self.assertEqual(settings["scheduler"]["agent_workers"], 50)
        self.assertEqual(settings["console_defaults"]["workers"], 50)

    def test_safe_settings_persists_independent_worker_counts(self):
        payload = {
            "scheduler": {"search_workers": 40, "agent_workers": 55},
            "console_defaults": {"engine": "API", "workers": 55},
        }
        saved = save_safe_settings(self.config_path, EXAMPLE, payload)
        self.assertEqual(saved["scheduler"]["search_workers"], 40)
        self.assertEqual(saved["scheduler"]["scout_workers"], 40)
        self.assertEqual(saved["scheduler"]["agent_workers"], 55)
        self.assertEqual(saved["console_defaults"]["workers"], 55)

        reloaded = read_safe_settings(self.config_path, EXAMPLE)
        self.assertEqual(reloaded["scheduler"]["search_workers"], 40)
        self.assertEqual(reloaded["scheduler"]["agent_workers"], 55)
        raw = json.loads(self.config_path.read_text(encoding="utf-8"))
        self.assertEqual(raw["scheduler"]["search_workers"], 40)
        self.assertEqual(raw["scheduler"]["agent_workers"], 55)
        self.assertEqual(raw["console_defaults"]["workers"], 55)

    def test_safe_settings_rejects_out_of_range_worker_counts(self):
        with self.assertRaises(ValueError):
            save_safe_settings(
                self.config_path, EXAMPLE, {"scheduler": {"search_workers": 51}}
            )
        with self.assertRaises(ValueError):
            save_safe_settings(
                self.config_path, EXAMPLE, {"scheduler": {"agent_workers": 61}}
            )

    def test_activity_summary_keeps_scouts_and_readers_additive(self):
        activity = collect_agent_activity(
            self.root / "state.sqlite",
            self.root / "runs",
            {},
            {},
            active_articles=[],
            scout_workers=30,
            total_workers=50,
        )
        summary = activity["summary"]
        self.assertEqual(summary["scout_total"], 30)
        self.assertEqual(summary["reader_total"], 50)
        self.assertEqual(summary["total_agents"], 80)


if __name__ == "__main__":
    unittest.main()
