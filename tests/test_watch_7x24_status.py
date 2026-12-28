"""Offline unit tests for scripts/watch_7x24_status.py."""
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from scripts import watch_7x24_status as dash


class WatchStatusDashboardTests(unittest.TestCase):
    def test_render_unified_dashboard_with_mining_rsi_and_github_pushes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            miner_runs = root / "agentParaSearch" / "runs"
            miner_runs.mkdir(parents=True)
            rsi_run = root / "rsi-runner" / "runs" / "20261228-193000-prompt-abcd1234"
            rsi_run.mkdir(parents=True)

            # 1. Mock 7x24 log with cycle state & hourly [PAGES] push
            (root / "session_7x24_3h_mine_1h30_rsi.log").write_text(
                "\n".join([
                    "[2026-12-28 16:30:33] ==================== CYCLE 1 START ====================",
                    "[2026-12-28 16:30:33] [CYCLE 1][MINE #1] Starting factor mining: remaining=10800s (180m), workers=15",
                    "[17:29:50] [运行中] 搜索Worker 10/10 · 阅读Agent 15/15 | 本场完成 20 失败 0 跳过 10 入库 +8 | 队列 READY=15 PROC=15",
                    "[2026-12-28 17:30:33] [PAGES][Cycle 1 Hour 1] Exporting and pushing sanitized snapshot to gh-pages...",
                    "{",
                    '  "factors_total": 168,',
                    '  "articles_total": 529,',
                    '  "sync_status": "pushed",',
                    '  "commit": "abc123456789"',
                    "}",
                    "[2026-12-28 17:30:36] [PAGES][Cycle 1 Hour 1] Snapshot push exited with rc=0",
                ]),
                encoding="utf-8",
            )

            # 2. Mock mining status.json and SQLite DB
            (miner_runs / "status.json").write_text(json.dumps({
                "phase": "running",
                "model": "company-auto",
                "scout_active": 10,
                "scout_workers": 10,
                "reader_active": 15,
                "reader_workers": 15,
                "updated": "2026-12-28T17:30:00+08:00",
                "overseas_throttled": True,
                "overseas_gate": {"reason": "纯国内模式 (10:0)，已关闭海外抓取"},
                "spend": {"daily_tokens": 500000, "daily_rmb": 0.0},
            }, ensure_ascii=False), encoding="utf-8")

            conn = sqlite3.connect(miner_runs / "state.sqlite")
            conn.execute("CREATE TABLE articles (article_id TEXT, status TEXT, institution TEXT, source_kind TEXT, created_at TEXT)")
            conn.execute("CREATE TABLE factors (article_id TEXT, name_cn TEXT, name_en TEXT, status_color TEXT, evidence_verified INT, created_at TEXT)")
            conn.execute("INSERT INTO articles VALUES ('a1', 'DONE', '兴业证券', 'eastmoney_report', datetime('now'))")
            conn.execute("INSERT INTO factors VALUES ('a1', 'ETF资金流动量', 'etf_flow', 'green', 1, datetime('now'))")
            conn.commit()
            conn.close()

            # 3. Mock RSI run summary, ledger, and progress
            (rsi_run / "summary.json").write_text(json.dumps({
                "run_id": rsi_run.name,
                "kept": 1,
                "branch": "rsi/20261228-193000-abcd12-prompt",
                "holdout_status": "passed",
                "stop_reason": "max_iters",
                "baseline": {"quality_score": 1.0, "pos_accepted": 5, "tokens_per_factor": 20000.0, "seconds_per_factor": 60.0},
                "final": {"quality_score": 3.5, "pos_accepted": 6, "tokens_per_factor": 15000.0, "seconds_per_factor": 42.0},
                "publication": {"pushed": True, "created": True, "url": "https://github.com/example/repo/pull/5"},
            }), encoding="utf-8")
            (rsi_run / "progress.jsonl").write_text(json.dumps({
                "timestamp": "2026-12-28T19:35:00",
                "phase": "candidate_dev_confirm",
                "iteration": 1,
                "event": "efficiency_confirm_start",
            }) + "\n", encoding="utf-8")
            (rsi_run / "ledger.jsonl").write_text(json.dumps({
                "iteration": 1,
                "decision": "KEEP",
                "reason": "repeated_efficiency_gain",
                "before": {"metrics": {"quality_score": 1.0, "tokens_per_factor": 20000.0}},
                "after": {"metrics": {"quality_score": 3.5, "tokens_per_factor": 15000.0}},
            }) + "\n", encoding="utf-8")

            rendered = dash.render_dashboard(root)
            for expected in (
                "【1. 7x24 总控与资源状态】",
                "Cycle 1",
                "【2. 挖库看板 (agentParaSearch)】",
                "ETF资金流动量",
                "兴业证券",
                "【3. RSI 自迭代看板 (rsi-runner · 方案 A)】",
                "20,000 -> 15,000",
                "repeated_efficiency_gain",
                "命中方案 A 效率双降",
                "【4. GitHub 推送记录 (gh-pages 看板 + RSI PR 分支)】",
                "Cycle 1 Hour 1",
                "abc123456789",
                "https://github.com/example/repo/pull/5",
            ):
                self.assertIn(expected, rendered)


if __name__ == "__main__":
    unittest.main()
