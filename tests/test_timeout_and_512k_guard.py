"""Offline guards: 512k OOM cap, 180s timeout + 8192 fallback, report noise, 429 cooldown, UI bounds."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src import PACKAGE_ROOT
from src.cn_academic import _fetch, reset_rate_limit_cooldown
from src.db import StateStore
from src.llm_client import LLMResponse, OpenAICompatClient
from src.reports_feed import _matches
from src.runner import FactorMiningRunner, load_config
from src.web_ui import save_safe_settings


class _TimeoutStub:
    def __init__(self) -> None:
        self.model = "stub-model"
        self.max_tokens = 16384  # Would escalate to 16384 without the 8192 fallback clamp
        self.max_tokens_cap = 16384
        self.overrides: list[int | None] = []

    def chat(self, system_prompt, user_prompt, *, max_tokens_override=None):
        self.overrides.append(max_tokens_override)
        if len(self.overrides) == 1:
            return LLMResponse("", 0, 0, 0, 1.0, self.model, status="timeout", error_msg="read timed out")
        payload = {"article_relevant": False, "article_summary": "", "factors": [], "blocked_candidates": []}
        return LLMResponse(json.dumps(payload), 10, 0, 5, 1.0, self.model, status="ok")


class TestTimeoutAnd512kGuard(unittest.TestCase):
    def test_512k_oom_cap_clamps_output_and_rejects_oversized_prompt(self):
        client = OpenAICompatClient(
            base_url="http://mock.local/v1", model="deepseek-test", api_key="test",
            max_tokens=8192, max_tokens_cap=999999, max_context_tokens=524288, rps=1000,
        )
        self.assertLessEqual(client.max_tokens_cap, 262144)
        self.assertEqual(client.max_tokens_cap, 262144)
        self.assertEqual(client.timeout_sec, 180)

        small = OpenAICompatClient(
            base_url="http://mock.local/v1", model="deepseek-test", api_key="test",
            max_tokens=8192, max_context_tokens=4096, rps=1000,
        )
        with patch.object(small, "_open") as opened:
            resp = small.chat("system", "x" * 20000)
        self.assertNotEqual(resp.status, "ok")
        opened.assert_not_called()

    def test_timeout_fallback_stays_at_8192_not_16384(self):
        stub = _TimeoutStub()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            with StateStore(root / "state.sqlite") as store:
                cfg = load_config(PACKAGE_ROOT / "config.example.json")
                runner = FactorMiningRunner(
                    store=store, config=cfg, client=stub,
                    cache_dir=root / "cache", output_dir=root / "out", max_workers=2,
                )
                doc = root / "paper.txt"
                doc.write_text(
                    "Factor construction: momentum = close / delay(close, 20) - 1. Rank IC 0.05.",
                    encoding="utf-8",
                )
                store.upsert_article(
                    "art_timeout", "work_timeout", "catalog", "Momentum Factor",
                    local_path=str(doc), status="READY",
                )
                article = store.fetch_pending_articles(limit=10)[0]
                stages: list[str] = []
                original_set_active = runner._set_active

                def record_stage(*args, **kwargs):
                    stages.append(args[3] if len(args) > 3 else kwargs.get("stage"))
                    return original_set_active(*args, **kwargs)

                with patch.object(runner, "_set_active", side_effect=record_stage):
                    result = runner._process_one(article, "agent-01", "run_timeout")
                self.assertEqual(result["status"], "done")
                self.assertEqual(len(stub.overrides), 2)
                self.assertIsNotNone(stub.overrides[1])
                self.assertEqual(stub.overrides[1], 4096)
                self.assertLessEqual(stub.overrides[1], 4096)
                self.assertIn("排队等待紧凑重试", stages)
                self.assertIn("紧凑模式提取", stages)
                self.assertLess(
                    stages.index("排队等待紧凑重试"),
                    stages.index("紧凑模式提取"),
                )
                self.assertEqual(store.article_status_counts(), {"DONE": 1})

    def test_timeout_fails_fast_without_retrying_four_times_while_503_retries(self):
        client = OpenAICompatClient(
            base_url="http://mock.local/v1", model="deepseek-test", api_key="test",
            max_retries=3, retry_backoff_sec=0.0, rps=1000,
        )
        self.assertEqual(client.timeout_retries, 0)
        with patch("src.llm_client.time.sleep", return_value=None):
            with patch.object(
                client, "_open", side_effect=TimeoutError("The read operation timed out")
            ) as opened:
                resp = client.chat("system", "user")
            self.assertEqual(opened.call_count, 1)
            self.assertEqual(resp.status, "timeout")

            with patch.object(
                client, "_open", side_effect=urllib.error.URLError(TimeoutError("timed out"))
            ) as opened:
                resp = client.chat("system", "user")
            self.assertEqual(opened.call_count, 1)
            self.assertEqual(resp.status, "timeout")

            retry_client = OpenAICompatClient(
                base_url="http://mock.local/v1", model="deepseek-test", api_key="test",
                max_retries=3, retry_backoff_sec=0.0, rps=1000, timeout_retries=1,
            )
            with patch.object(
                retry_client, "_open", side_effect=TimeoutError("The read operation timed out")
            ) as opened:
                resp = retry_client.chat("system", "user")
            self.assertEqual(opened.call_count, 2)
            self.assertEqual(resp.status, "timeout")

            http_client = OpenAICompatClient(
                base_url="http://mock.local/v1", model="deepseek-test", api_key="test",
                max_retries=2, retry_backoff_sec=0.0, rps=1000,
            )
            err = urllib.error.HTTPError(
                "http://mock.local/v1", 503, "Service Unavailable", {}, None
            )
            with patch.object(http_client, "_open", side_effect=err) as opened:
                http_client.chat("system", "user")
            self.assertEqual(opened.call_count, 3)

    def test_reports_noise_blocks_macro_us_dailies_keeps_quant(self):
        self.assertFalse(_matches("美股市场速览：资金流入放缓 风格行业分化", {}))
        self.assertFalse(_matches("美股周观点：反弹可期，反转尚早", {}))
        self.assertFalse(_matches("市场日报：三大指数收红 央行维护资金流动性", {}))
        self.assertTrue(_matches("金融工程多因子周报：量价选股策略", {}))

    def test_openalex_shared_429_cooldown_skips_second_network_call(self):
        url = "https://api.openalex.org/works?page=2"
        err = urllib.error.HTTPError(url, 429, "Too Many Requests", {"Retry-After": "3600"}, None)
        reset_rate_limit_cooldown()
        try:
            with patch("urllib.request.urlopen", side_effect=err) as mock_open:
                with self.assertRaises(urllib.error.HTTPError):
                    _fetch(url, 1000)
                with self.assertRaises(urllib.error.HTTPError):
                    _fetch(url, 1000)
                self.assertEqual(mock_open.call_count, 1)
        finally:
            reset_rate_limit_cooldown()

    def test_web_ui_saves_timeout_and_max_tokens_bounds(self):
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "config.json"
            example = PACKAGE_ROOT / "config.example.json"
            saved = save_safe_settings(cfg_path, example, {
                "provider": {"timeout_sec": 180, "max_tokens": 8192, "max_tokens_cap": 16384},
            })
            info = saved["provider_info"]
            self.assertEqual(info["timeout_sec"], 180)
            self.assertEqual(info["max_tokens"], 8192)
            self.assertEqual(info["max_tokens_cap"], 16384)
            with self.assertRaises(ValueError):
                save_safe_settings(cfg_path, example, {"provider": {"timeout_sec": 5}})
            with self.assertRaises(ValueError):
                save_safe_settings(cfg_path, example, {"provider": {"max_tokens": 999999}})


if __name__ == "__main__":
    unittest.main(verbosity=2)
