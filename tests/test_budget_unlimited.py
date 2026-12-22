"""Offline tests for unlimited (0) budgets, dual-verification UI text, and log filtering."""
import json
import tempfile
import unittest
from pathlib import Path

from src import PACKAGE_ROOT
from src.budget import Budget
from src.db import StateStore
from src.llm_client import MockLLMClient
from src.runner import FactorMiningRunner, load_config
from src.scheduler import Scheduler
from src.web_ui import INDEX_HTML, ProcessManager, save_safe_settings


class _Conn:
    def execute(self, sql):
        return self

    def fetchone(self):
        return (0, 0, 0, 0, 0, 0, 0)


class _Tx:
    def __enter__(self):
        return _Conn()

    def __exit__(self, *exc):
        return False


class _Store:
    def transaction(self):
        return _Tx()


class _Runner:
    def __init__(self):
        self.store = _Store()
        self.pricing = {"input_miss": 2.0, "input_hit": 0.2, "output": 3.0}
        self.client = type("Client", (), {"max_tokens": 3072})()
        self.budget = {"max_cost_rmb": 0, "max_total_tokens": 0}


class BudgetUnlimitedTests(unittest.TestCase):
    def test_budget_zero_unlimited_and_negative_rejected(self):
        runner = _Runner()
        settings = {"daily_tokens": 0, "daily_rmb": 0}
        guard = Budget(runner, settings)
        self.assertEqual(guard.limits, {
            "tokens": 0.0, "rmb": 0.0, "daily_tokens": 0.0, "daily_rmb": 0.0,
        })
        request = guard.reserve("system", "prompt")
        self.assertIsNotNone(request)
        self.assertIsNone(guard.reason)

        bad_cases = [
            ({**runner.budget, "max_cost_rmb": -1}, settings),
            ({**runner.budget, "max_total_tokens": float("nan")}, settings),
            ({**runner.budget, "max_total_tokens": float("inf")}, settings),
            (runner.budget, {**settings, "daily_rmb": -0.01}),
            (runner.budget, {**settings, "daily_tokens": float("nan")}),
            (runner.budget, {**settings, "daily_rmb": float("inf")}),
        ]
        for budget_cfg, settings_cfg in bad_cases:
            runner.budget = budget_cfg
            with self.assertRaises(ValueError):
                Budget(runner, settings_cfg)

    def test_scheduler_budget_reason_and_live_reload_unlimited(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        store = StateStore(root / "state.sqlite")
        self.addCleanup(store.close)
        cfg = load_config(PACKAGE_ROOT / "config.example.json")
        cfg["budget"] = {"max_cost_rmb": 0, "max_total_tokens": 0}
        runner = FactorMiningRunner(
            store=store, config=cfg, client=MockLLMClient(latency_ms=1),
            cache_dir=root / "cache", output_dir=root / "out", max_workers=2,
        )
        settings = dict(cfg["scheduler"], daily_rmb=0.000001, daily_tokens=0)
        config_path = root / "config.json"
        config_path.write_text(json.dumps({
            "budget": {"max_cost_rmb": 0, "max_total_tokens": 0},
            "scheduler": {"daily_rmb": 0},
        }), encoding="utf-8")
        job = Scheduler(runner, root, settings, True, root / "inbox", config_path=config_path)
        guard = Budget(runner, settings)
        runner.guard = guard
        self.assertIsNone(guard.reserve("system", "prompt"))
        self.assertEqual(guard.reason, "daily_rmb")

        job._reload_live_settings()
        self.assertEqual(guard.limits["daily_rmb"], 0)
        self.assertIsNone(guard.reason)
        self.assertIsNone(job._budget_reason())

    def test_web_ui_save_safe_settings_zero_and_bounds(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        config_path = Path(tmp.name) / "config.json"
        example = PACKAGE_ROOT / "config.example.json"
        result = save_safe_settings(config_path, example, {
            "budget": {"max_cost_rmb": 0, "max_total_tokens": 0},
            "scheduler": {"daily_rmb": 0, "daily_tokens": 0},
        })
        self.assertEqual(result["budget"]["max_cost_rmb"], 0)
        self.assertEqual(result["budget"]["max_total_tokens"], 0)
        self.assertEqual(result["scheduler"]["daily_rmb"], 0)
        self.assertEqual(result["scheduler"]["daily_tokens"], 0)
        saved = json.loads(config_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["budget"]["max_cost_rmb"], 0)
        self.assertEqual(saved["budget"]["max_total_tokens"], 0)
        self.assertEqual(saved["scheduler"]["daily_rmb"], 0)
        self.assertEqual(saved["scheduler"]["daily_tokens"], 0)

        with self.assertRaises(ValueError):
            save_safe_settings(config_path, example, {"scheduler": {"daily_rmb": -5}})
        with self.assertRaises(ValueError):
            save_safe_settings(config_path, example, {"scheduler": {"daily_tokens": 500}})

    def test_web_ui_html_rename_tooltip_and_unlimited_button(self):
        self.assertIn("双核验严格模式", INDEX_HTML)
        self.assertIn("toggleAllUnlimited", INDEX_HTML)
        self.assertIn("∞ 无上限", INDEX_HTML)
        self.assertNotIn("小崔双核验", INDEX_HTML)

    def test_process_manager_tail_logs_filters_mupdf_noise(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        runs = root / "runs"
        runs.mkdir()
        manager = ProcessManager(root, runs)
        noise = "MuPDF error: syntax error: unknown cid font type"
        real = [f"[运行中] 第{i}轮处理真实日志" for i in range(1, 4)]
        manager.log_path.write_text(
            "\n".join([noise] * 120 + real) + "\n", encoding="utf-8"
        )
        output = manager.tail_logs()
        for line in real:
            self.assertIn(line, output)
        self.assertNotIn("MuPDF error:", output)

        manager.log_path.write_text(
            "\n".join([noise] * 120) + "\n", encoding="utf-8"
        )
        filtered = manager.tail_logs()
        self.assertIn("[日志过滤]", filtered)
        self.assertNotIn("MuPDF error:", filtered)


if __name__ == "__main__":
    unittest.main()
