"""Offline tests: JSON salvage, LLM escalation, runner fallbacks, DB claims, scheduler, CN-arXiv migration."""
from __future__ import annotations

import concurrent.futures
import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src import PACKAGE_ROOT
from src.db import StateStore
from src.llm_client import LLMResponse, OpenAICompatClient, parse_json_payload
from src.runner import FactorMiningRunner, load_config
from src.scheduler import Scheduler, build_scout_ids


class _StubLLM:
    def __init__(self, replies):
        self.model = "stub-model"
        self.max_tokens_cap = 16384
        self.replies = list(replies)
        self.calls = []

    def chat(self, system_prompt, user_prompt, *, max_tokens_override=None):
        self.calls.append((user_prompt, max_tokens_override))
        reply = self.replies[min(len(self.calls) - 1, len(self.replies) - 1)]
        if isinstance(reply, LLMResponse):
            return reply
        return LLMResponse(reply, 10, 0, 5, 1.0, self.model, status="ok")


class TestResilienceAndParallel(unittest.TestCase):
    def test_parse_json_payload_latex_and_truncation_salvage(self):
        latex = r'{"article_relevant": true, "factors": [{"name_cn": "MOM", "formula_latex": "\frac{a}{b}"}], "blocked_candidates": []}'
        parsed = parse_json_payload(latex)
        self.assertEqual(parsed["factors"][0]["formula_latex"], r"\frac{a}{b}")

        truncated = ('{"article_relevant": true, "article_summary": "demo", "factors": ['
                     '{"name_cn": "F1", "formula_expr": "close - 1"}, '
                     '{"name_cn": "F2", "formula_expr": "close - 2"}, '
                     '{"name_cn": "F3", "formula_expr": "close - 3')
        salvaged = parse_json_payload(truncated)
        self.assertEqual([f["name_cn"] for f in salvaged["factors"]], ["F1", "F2"])
        self.assertEqual(salvaged["article_summary"], "demo")

    def test_llm_client_adaptive_escalation_same_provider(self):
        expected = '{"article_relevant": true, "factors": []}'
        seen = []

        def fake_open(req):
            seen.append((req.full_url, json.loads(req.data.decode("utf-8"))))
            if len(seen) == 1:
                content, finish = "", "length"
                usage = {"prompt_tokens": 100, "completion_tokens": 10, "prompt_cache_hit_tokens": 5}
            else:
                content, finish = expected, "stop"
                usage = {"prompt_tokens": 200, "completion_tokens": 30,
                         "prompt_tokens_details": {"cached_tokens": 20}}
            body = {"model": "deepseek-test", "usage": usage,
                    "choices": [{"message": {"content": content}, "finish_reason": finish}]}
            resp = MagicMock()
            resp.__enter__.return_value = resp
            resp.read.return_value = json.dumps(body).encode("utf-8")
            return resp

        client = OpenAICompatClient(base_url="http://mock.local/v1", model="deepseek-test",
                                    api_key="test", max_tokens=8192, max_tokens_cap=16384, rps=1000)
        with patch.object(client, "_open", side_effect=fake_open) as opened:
            resp = client.chat("system", "user")
        self.assertEqual(opened.call_count, 2)
        self.assertEqual(seen[0][0], seen[1][0])
        self.assertEqual([p["model"] for _, p in seen], ["deepseek-test", "deepseek-test"])
        self.assertEqual([p["max_tokens"] for _, p in seen], [8192, 16384])
        self.assertIn(client.retry_hint, seen[1][1]["messages"][1]["content"])
        self.assertEqual((resp.content, resp.status), (expected, "ok"))
        self.assertEqual((resp.prompt_tokens, resp.completion_tokens, resp.cached_tokens), (300, 40, 25))

    def test_runner_low_signal_skip_and_compact_fallback(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            with StateStore(root / "state.sqlite") as store:
                client = _StubLLM(["", '{"article_relevant": true, "article_summary": "ok", '
                                       '"factors": [], "blocked_candidates": []}'])
                cfg = load_config(PACKAGE_ROOT / "config.example.json")
                runner = FactorMiningRunner(store=store, config=cfg, client=client,
                                            cache_dir=root / "cache", output_dir=root / "out", max_workers=2)
                low_path = root / "low_note.txt"
                low_path.write_text(
                    "Title: Low Signal Demo\n\nAbstract:\n"
                    "A short note about general themes with no quantitative details.", encoding="utf-8")
                store.upsert_article("art_low", "work_low", "cn_openalex", "Low Signal Demo",
                                     local_path=str(low_path), status="READY")
                art = store.fetch_pending_articles(limit=10)[0]
                res = runner._process_one(art, "agent-01", "run_low")
                self.assertEqual(res["status"], "skipped")
                self.assertEqual(len(client.calls), 0)
                self.assertEqual(store.article_status_counts(), {"SKIPPED_LOW_SIGNAL": 1})

                abs_path = root / "only_abstract.txt"
                abs_path.write_text("Abstract only without full PDF.", encoding="utf-8")
                store.upsert_article("art_abs", "work_abs", "cn_openalex", "Abstract Only Paper",
                                     local_path=str(abs_path), status="READY")
                art_abs = store.fetch_pending_articles(limit=10)[0]
                res_abs = runner._process_one(art_abs, "agent-01", "run_low")
                self.assertEqual(res_abs["status"], "skipped")
                self.assertEqual(len(client.calls), 0)
                self.assertEqual(store.article_status_counts(), {"SKIPPED_LOW_SIGNAL": 1, "UNVERIFIED": 1})

                doc_path = root / "paper.txt"
                doc_path.write_text(
                    "Factor construction: momentum = close / delay(close, 20) - 1. Rank IC 0.05.",
                    encoding="utf-8")
                store.upsert_article("art_compact", "work_compact", "catalog", "Momentum Factor",
                                     local_path=str(doc_path), status="READY")
                art2 = store.fetch_pending_articles(limit=10)[0]
                res2 = runner._process_one(art2, "agent-02", "run_low")
                self.assertEqual(res2["status"], "done")
                self.assertEqual(len(client.calls), 2)
                self.assertIn("最多 3 个闭式因子", client.calls[1][0])
                self.assertEqual(client.calls[1][1], 16384)
                self.assertEqual(store.article_status_counts(), {"SKIPPED_LOW_SIGNAL": 1, "UNVERIFIED": 1, "DONE": 1})

    def test_db_claim_concurrent_no_duplicate_and_reset_stale(self):
        with tempfile.TemporaryDirectory() as td:
            with StateStore(Path(td) / "state.sqlite") as store:
                for i in range(10):
                    store.upsert_article(f"art_{i}", f"work_{i}", "inbox", f"Factor Paper {i}",
                                         local_path=f"p{i}.txt", status="READY")
                with concurrent.futures.ThreadPoolExecutor(max_workers=10) as pool:
                    batches = list(pool.map(lambda _: store.claim_pending_articles(limit=2), range(10)))
                claimed = [row["article_id"] for batch in batches for row in batch]
                self.assertEqual(len(claimed), 10)
                self.assertEqual(len(set(claimed)), 10)
                self.assertEqual(store.article_status_counts(), {"PROCESSING": 10})
                self.assertEqual(store.reset_stale_processing(), 10)
                self.assertEqual(store.article_status_counts(), {"READY": 10})

    def test_scheduler_run_concurrent_sliding_window_and_pure_cn_scouts(self):
        ids = build_scout_ids(20, 1.0)
        self.assertEqual(len(ids), 20)
        self.assertNotIn("scout-arxiv", ids)
        self.assertFalse(any(i.startswith("scout-crossref") for i in ids))
        self.assertIn("scout-cn-arxiv", ids)
        self.assertIn("scout-eastmoney", ids)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            with StateStore(root / "state.sqlite") as store:
                for i in range(6):
                    store.upsert_article(f"art-{i:02d}", f"work-{i}", "arxiv",
                                         f"Paper {i} momentum factor", local_path=f"p{i}.txt", status="READY")
                cfg = dict(load_config(PACKAGE_ROOT / "config.example.json")["scheduler"],
                           report_hour=0, report_index=False, cn_sources_enabled=False,
                           cn_academic_enabled=False, scout_workers=1, max_backlog=1000)
                runner = FactorMiningRunner(store=store, config=load_config(PACKAGE_ROOT / "config.example.json"),
                                            client=_StubLLM([]), cache_dir=root / "cache",
                                            output_dir=root / "out", max_workers=4)
                job = Scheduler(runner, root, cfg, offline=True, inbox=root / "inbox")
                job._produce = lambda stop, deadline: None
                starts, ends, lock = {}, {}, threading.Lock()

                def fake_process(article, worker_id, run_id):
                    aid = article["article_id"]
                    with lock:
                        starts[aid] = time.monotonic()
                    time.sleep(0.4 if aid == "art-00" else 0.02)
                    with lock:
                        ends[aid] = time.monotonic()
                    return {"status": "done", "accepted": 1, "blocked": 0, "gaps": 0, "tokens": 0, "cost": 0.0}

                runner._process_one = fake_process
                self.assertEqual(job.run_concurrent(limit=6, interval=1, max_cycles=1), 0)
                self.assertEqual(len(starts), 6)
                fast_ends = [ends[k] for k in ends if k != "art-00"]
                self.assertEqual(len(fast_ends), 5)
                self.assertLess(max(fast_ends), ends["art-00"])

    def test_reclassify_cn_arxiv_migration_preserves_manual_color(self):
        with tempfile.TemporaryDirectory() as td:
            with StateStore(Path(td) / "state.sqlite") as store:
                aid, wid = "arxiv_legacy", "work_legacy"
                store.upsert_article(aid, wid, "arxiv", "A-share momentum factor on CSI 300",
                                     status="DONE", region="overseas", source_type="academic_paper",
                                     priority_weight=1.0)
                for fid, expr in (("f_auto", "close / delay(close, 20) - 1"),
                                  ("f_manual", "ts_mean(close, 5)")):
                    meta = {"name_cn": fid, "name_en": fid, "category": "技术因子",
                            "subcategory": "动量", "frequency": "月频",
                            "formula_expr": expr, "trust_tier": "C"}
                    self.assertTrue(store.insert_factor(
                        factor_id=fid, canonical_hash=f"h_{fid}", article_id=aid, work_id=wid,
                        meta=meta, ir={}, evidence_verified=True))
                store.update_factor_color("f_manual", "red", "人工复核标红", manual=True)
                counts = store.reclassify_cn_arxiv_articles()
                self.assertEqual(counts, {"articles_updated": 1, "factors_updated": 2})
                with store.transaction() as conn:
                    article = dict(conn.execute(
                        "SELECT region, source_type FROM articles WHERE article_id=?", (aid,)).fetchone())
                    rows = {r["factor_id"]: dict(r) for r in conn.execute(
                        "SELECT factor_id, status_color, color_manual, ir_json FROM factors")}
                self.assertEqual((article["region"], article["source_type"]), ("cn", "cn_academic"))
                auto_ir = json.loads(rows["f_auto"]["ir_json"])
                self.assertEqual((auto_ir["article_region"], auto_ir["article_source_type"]),
                                 ("cn", "cn_academic"))
                self.assertEqual(rows["f_auto"]["status_color"], "green")
                self.assertEqual((rows["f_manual"]["status_color"], rows["f_manual"]["color_manual"]),
                                 ("red", 1))
                stats = store.yield_stats()
                self.assertEqual(stats["cn"]["factors_count"], 2)
                self.assertEqual(stats["overseas"]["factors_count"], 0)
                self.assertEqual(stats["recent_30m"]["cn_factors"], 2)

    def test_grok_p0_latex_empty_truncation_and_escalation_preserve(self):
        # 1. LaTeX commands (\theta, \beta, \right, \neq) must not become control chars
        raw_latex = r'{"article_relevant": true, "article_summary": "ok", "factors": [{"formula_latex": "\theta + \beta \right) \neq 0"}], "blocked_candidates": []}'
        parsed = parse_json_payload(raw_latex)
        self.assertEqual(parsed["factors"][0]["formula_latex"], r"\theta + \beta \right) \neq 0")
        # 2. Empty truncated factors array must raise ValueError (not silent DONE)
        with self.assertRaises(ValueError):
            parse_json_payload('{"article_relevant": true, "factors": [{"name_cn": "cut')
        # 3. Escalation failure preserves salvageable truncated first response on same base_url
        import urllib.error
        client = OpenAICompatClient(base_url="http://local.company/v1", model="company-auto",
                                    api_key="k", max_tokens=8192, max_tokens_cap=16384, max_retries=0)
        salvageable = '{"article_relevant":true,"factors":[{"name_cn":"F1","formula_expr":"close/delay(close,20)-1"},{"name_cn":"cut'
        first_body = json.dumps({
            "model": "company-auto",
            "choices": [{"message": {"content": salvageable}, "finish_reason": "length"}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 8192},
        }).encode("utf-8")
        urls = []
        class _R:
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self): return first_body
        def fake_open(req):
            urls.append(req.full_url)
            if len(urls) == 1:
                return _R()
            raise urllib.error.HTTPError(req.full_url, 500, "boom", {}, None)
        with patch.object(client, "_open", side_effect=fake_open):
            resp = client.chat("sys", "usr")
        self.assertEqual(urls, ["http://local.company/v1/chat/completions"] * 2)
        self.assertEqual(resp.status, "ok")
        self.assertEqual(len(parse_json_payload(resp.content)["factors"]), 1)

    def test_grok_p0_non_ok_triggers_same_provider_compact_fallback(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            doc_path = root / "report.txt"
            quote = "因子构建: 20日动量 = close / delay(close, 20) - 1, Rank IC = 0.05"
            doc_path.write_text(quote + "\n" + "实证分析 " * 600, encoding="utf-8")
            with StateStore(root / "state.sqlite") as store:
                store.upsert_article("art_http400", "w400", "eastmoney_report", "多因子研报",
                                     local_path=str(doc_path), status="READY")
                ok_json = json.dumps({
                    "article_relevant": True, "article_summary": "ok",
                    "factors": [{
                        "name_cn": "20日动量", "name_en": "Mom20", "category": "技术因子",
                        "subcategory": "动量", "frequency": "月频",
                        "definition": "20日动量", "calc_logic": "20日收盘价比减1",
                        "formula_expr": "close / delay(close, 20) - 1",
                        "axis": "trading_day", "definition_page": 1, "definition_quote": quote,
                    }],
                    "blocked_candidates": [],
                }, ensure_ascii=False)
                client = _StubLLM([
                    LLMResponse("", 0, 0, 0, 10.0, "company-auto", status="error", error_msg="HTTP 400: max_tokens too large"),
                    LLMResponse(ok_json, 200, 0, 120, 15.0, "company-auto", status="ok"),
                ])
                client.max_tokens = 8192
                client.max_tokens_cap = 16384
                runner = FactorMiningRunner(store=store, config=load_config(PACKAGE_ROOT / "config.example.json"),
                                            client=client, cache_dir=root / "cache", output_dir=root / "out", max_workers=1)
                res = runner.run_batch(limit=1)
                self.assertEqual(res["articles_done"], 1)
                self.assertEqual(res["factors_accepted"], 1)
                self.assertEqual(len(client.calls), 2)
                self.assertEqual(client.calls[1][1], 4096)


if __name__ == "__main__":
    unittest.main(verbosity=2)
