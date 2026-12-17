"""End-to-end verification suite for agentParaSearch.

Covers:
1. All 16 real Appendix C factor expressions from 《因子库.pdf》 + log(close).
2. All 6 deterministic DSL error codes (E_SYNTAX, E_UNKNOWN_OP, E_BAD_PARAM,
   E_MISSING_FIELD, E_LOOKAHEAD, E_AXIS).
3. Regression of real positive/negative controls from factor-flow-benchmark/datasets/eval_controls.json.
4. PyMuPDF PDF parsing, HTML parsing, and 0-token OCR_NEEDED guard.
5. 50-way concurrent stress test, 18-column CSV schema parity, operator gap emission,
   report generation, and RMB budget circuit-breaker.
"""
from __future__ import annotations

import csv
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.db import StateStore
from src.dsl_checker import DSLChecker
from src.hooks import CSV_COLUMNS, VALID_CATEGORIES
from src.llm_client import MockLLMClient
from src.parser import is_automatic_pair, parse_document, select_high_signal_pages
from src.report_gen import generate_all_reports
from src.runner import FactorMiningRunner, load_config


APPENDIX_C_EXPRESSIONS = [
    ("LOG_PRICE", "log(close)"),
    ("IVOL_60_MKT", "stddev(ols_resid(returns, index_returns, 60), 60) * sqrt(252)"),
    ("AMPLITUDE_20", "ts_mean((high - low) / delay(close, 1), 20)"),
    ("MAXRET_20", "ts_max(returns, 20)"),
    ("TURNOVER_CHANGE", "ts_mean(turn, 20) / ts_mean(turn, 252) - 1"),
    ("VOL_20", "ts_std(returns, 20) * sqrt(252)"),
    ("VOL_60", "ts_std(returns, 60) * sqrt(252)"),
    ("TURNOVER_VOL_60", "ts_std(turn, 60) / max(ts_mean(turn, 60), 1e-8)"),
    ("BETA_252", "ols_slope(returns, index_returns, 252)"),
    ("SIZE_FLOAT", "log(float_shares * close)"),
    ("MOM_12_1", "delay(close, 21) / delay(close, 252) - 1"),
    ("REV_3M", "-(close / delay(close, 63) - 1)"),
    ("AMIHUD_20", "ts_mean(abs(returns) / amount, 20)"),
    ("INTRADAY_REV_20", "-ts_mean(close / open - 1, 20)"),
    ("NRET_20", "ts_mean(open / delay(close, 1) - 1, 20)"),
    ("REV_1M", "-(close / delay(close, 21) - 1)"),
    ("SHADOW_RATIO_20", "ts_mean((close - low) / max(high - low, 1e-8), 20)"),
]


class TestDSLChecker(unittest.TestCase):
    def setUp(self) -> None:
        self.checker = DSLChecker()

    def test_all_17_official_expressions_pass(self) -> None:
        for name, expr in APPENDIX_C_EXPRESSIONS:
            with self.subTest(factor=name):
                res = self.checker.validate(expr)
                self.assertTrue(res.ok, f"{name} failed: {res.error_code} - {res.reason}")
                self.assertTrue(res.canonical_expr)

    def test_error_codes(self) -> None:
        # E_SYNTAX: Python syntax / assignment / unbalanced paren
        for bad in ("x = close / delay(close, 20)", "lambda x: x + 1", "ts_mean(close, 20"):
            res = self.checker.validate(bad)
            self.assertEqual(res.error_code, "E_SYNTAX", bad)

        # E_UNKNOWN_OP: triggers Operator Gap metadata
        res = self.checker.validate("ts_skew(returns, 20)")
        self.assertEqual(res.error_code, "E_UNKNOWN_OP")
        self.assertEqual(res.unknown_operators[0]["operator_name"], "ts_skew")
        self.assertEqual(res.unknown_operators[0]["required_fields"], ["returns"])

        # E_BAD_PARAM: SUE missing window & rank/ts_rank confusion & zero window
        res_sue = self.checker.validate("stddev(returns, n)")
        self.assertEqual(res_sue.error_code, "E_BAD_PARAM")

        res_rank = self.checker.validate("rank(close, 20)")
        self.assertEqual(res_rank.error_code, "E_BAD_PARAM")
        self.assertIn("ts_rank", res_rank.reason)

        res_zero = self.checker.validate("ts_mean(close, 0)")
        self.assertEqual(res_zero.error_code, "E_BAD_PARAM")

        # E_MISSING_FIELD
        res_fld = self.checker.validate("ts_mean(secret_alpha_col, 20)")
        self.assertEqual(res_fld.error_code, "E_MISSING_FIELD")
        self.assertIn("secret_alpha_col", res_fld.missing_fields)

        # E_LOOKAHEAD
        res_la = self.checker.validate("delay(close, -5)")
        self.assertEqual(res_la.error_code, "E_LOOKAHEAD")

        # E_AXIS: report_period field inside trading_day delay without pit_asof
        res_axis = self.checker.validate("delay(np_q, 4)", declared_axis="trading_day")
        self.assertEqual(res_axis.error_code, "E_AXIS")

        # Valid when wrapped with pit_asof or declared report_period
        self.assertTrue(self.checker.validate("delay(pit_asof(np_q), 4)", declared_axis="trading_day").ok)
        self.assertTrue(self.checker.validate("delay(np_q, 4)", declared_axis="report_period").ok)


class TestEvidenceBridgeAndParser(unittest.TestCase):
    def test_benchmark_eval_controls_regression(self) -> None:
        ctrl_path = ROOT.parent / "factor-flow-benchmark" / "datasets" / "eval_controls.json"
        if not ctrl_path.is_file():
            self.skipTest("eval_controls.json not present")
        cases = json.loads(ctrl_path.read_text(encoding="utf-8"))
        for case in cases:
            with self.subTest(case=case["case"]):
                got = is_automatic_pair(
                    case["quote"],
                    case["metric"],
                    case["value"],
                    factor_name=case.get("factor_name"),
                )
                self.assertEqual(got, case["expected"], f"Mismatch on control: {case['case']}")

    def test_pymupdf_pdf_and_ocr_guard(self) -> None:
        import pymupdf  # type: ignore

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            # 1. Text PDF
            pdf_ok = tmp / "sample.pdf"
            doc = pymupdf.open()
            p1 = doc.new_page()
            p1.insert_text((72, 72), "Momentum Factor Construction: defined as close[t]/close[t-20]-1. Rank IC = 4.20%.")
            doc.save(str(pdf_ok))
            doc.close()

            parsed = parse_document(pdf_ok, cache_dir=tmp / ".cache")
            self.assertFalse(parsed.ocr_needed)
            self.assertEqual(parsed.page_count, 1)
            pgs, sliced = select_high_signal_pages(parsed)
            self.assertEqual(pgs, [1])
            self.assertIn("Momentum Factor Construction", sliced)

            # 2. Blank / scanned-like PDF (0 text chars) -> ocr_needed=True
            pdf_blank = tmp / "blank.pdf"
            doc2 = pymupdf.open()
            doc2.new_page()
            doc2.save(str(pdf_blank))
            doc2.close()
            parsed2 = parse_document(pdf_blank, cache_dir=tmp / ".cache")
            self.assertTrue(parsed2.ocr_needed)

    def test_html_parser(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            html_file = Path(td) / "article.html"
            html_file.write_text(
                "<html><head><script>alert(1)</script></head><body><h1>Factor</h1>"
                "<p>We define the 20-day volatility factor as ts_std(returns, 20) * sqrt(252) with Rank IC = -3.1%.</p>"
                "</body></html>",
                encoding="utf-8",
            )
            parsed = parse_document(html_file)
            self.assertFalse(parsed.ocr_needed)
            self.assertNotIn("alert(1)", parsed.pages[0])
            self.assertIn("ts_std(returns, 20)", parsed.pages[0])


class Test50WayConcurrencyAndBudgetBreaker(unittest.TestCase):
    def test_50_workers_stress_and_outputs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            with StateStore(tmp / "state.sqlite") as store:
                docs_dir = tmp / "docs"
                docs_dir.mkdir()

                # Create 60 distinct synthetic articles
                for i in range(1, 61):
                    p = docs_dir / f"paper_{i:03d}.txt"
                    p.write_text(
                        f"Paper {i}: Cross-sectional equity momentum defined as close / delay(close, {10 + (i % 50)}) - 1.\n"
                        f"Empirical sample 2015-2025 shows strong Rank IC = 3.{i % 9}% across A-shares.\n",
                        encoding="utf-8",
                    )
                    store.upsert_article(
                        article_id=f"art_{i:03d}",
                        work_id=f"arXiv:2612.{i:05d}",
                        source_kind="arxiv",
                        title=f"Synthetic Factor Paper {i}",
                        url=f"https://arxiv.org/abs/2612.{i:05d}",
                        local_path=str(p),
                        status="READY",
                    )

                cfg = load_config(ROOT / "config.example.json")
                runner = FactorMiningRunner(
                    store=store,
                    config=cfg,
                    client=MockLLMClient(latency_ms=30.0),
                    cache_dir=tmp / ".cache",
                    output_dir=tmp / "outputs",
                    max_workers=50,
                )
                stats = runner.run_batch(limit=60, mode="mock")

                self.assertEqual(stats["articles_attempted"], 60)
                self.assertEqual(stats["articles_done"], 60)
                self.assertFalse(stats["budget_tripped"])
                # 60 docs x 30ms sequentially = 1.8s; 50 workers should finish well under 1.2s
                self.assertLess(stats["wall_seconds"], 1.2, f"Expected 50-way speedup, got {stats['wall_seconds']}s")
                # Every 10th doc emits ts_skew -> 6 operator gaps captured
                self.assertEqual(stats["operator_gaps_found"], 6)
                self.assertGreaterEqual(stats["factors_accepted"], 40)

                # Verify 18-column CSV exact parity with official sample CSV
                sample_csv = ROOT / "factorFormat" / "factor_QAPI33_log_price_meta.csv"
                with sample_csv.open("r", encoding="utf-8-sig") as f:
                    official_header = next(csv.reader(f))

                out_csv = tmp / "outputs" / "factors_meta.csv"
                with out_csv.open("r", encoding="utf-8-sig") as f:
                    rows = list(csv.DictReader(f))
                    self.assertEqual(list(rows[0].keys()), official_header)
                    self.assertEqual(list(rows[0].keys()), CSV_COLUMNS)
                    for r in rows:
                        self.assertIn(r["category"], VALID_CATEGORIES)
                        self.assertEqual(r["trust_tier"], "C")
                        self.assertTrue(r["trust_evidence"])

                # Verify operator_gaps.jsonl contains ts_skew with hit_count == 6
                gaps_lines = (tmp / "outputs" / "operator_gaps.jsonl").read_text(encoding="utf-8").splitlines()
                self.assertEqual(len(gaps_lines), 1)
                gap_obj = json.loads(gaps_lines[0])
                self.assertEqual(gap_obj["operator_name"], "ts_skew")
                self.assertEqual(gap_obj["hit_count"], 6)

                # Verify report generation
                rep = generate_all_reports(store, tmp / "outputs")
                usage_md = rep["usage_report_md"].read_text(encoding="utf-8")
                weekly_md = rep["weekly_report_draft_md"].read_text(encoding="utf-8")
                self.assertIn("总 Token 损耗", usage_md)
                self.assertIn("人机分工说明", weekly_md)
                self.assertIn("ts_skew", weekly_md)

    def test_budget_circuit_breaker_trips(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            with StateStore(tmp / "state.sqlite") as store:
                for i in range(1, 15):
                    p = tmp / f"doc_{i}.txt"
                    p.write_text(f"Factor paper {i} with sufficient length for parser signal testing and extraction.\n", encoding="utf-8")
                    store.upsert_article(
                        article_id=f"b_{i}", work_id=f"w_{i}", source_kind="inbox",
                        title=f"Doc {i}", local_path=str(p), status="READY",
                    )
                cfg = load_config(ROOT / "config.example.json")
                cfg["budget"]["max_cost_rmb"] = 0.0005  # Tiny cap -> must trip quickly
                runner = FactorMiningRunner(
                    store=store,
                    config=cfg,
                    client=MockLLMClient(latency_ms=10.0),
                    cache_dir=tmp / ".cache",
                    output_dir=tmp / "outputs",
                    max_workers=2,
                )
                stats = runner.run_batch(limit=15, mode="mock")
                self.assertTrue(stats["budget_tripped"])
                self.assertLess(stats["articles_done"], 15)

    def test_dsh_native_prepare_and_commit_mode(self) -> None:
        from src.runner import main as cli_main

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            inbox = tmp / "inbox"
            inbox.mkdir()
            (inbox / "momentum_note.txt").write_text(
                "Cross-sectional 20-day momentum defined as close / delay(close, 20) - 1. Rank IC = 4.10%.\n",
                encoding="utf-8",
            )
            db = tmp / "state.sqlite"
            cache = tmp / ".cache"
            out = tmp / "outputs"
            chunks = tmp / "chunks"
            extracted = tmp / "extracted"
            extracted.mkdir()

            self.assertEqual(cli_main(["--db", str(db), "--cache", str(cache), "--output", str(out), "ingest", "--inbox", str(inbox)]), 0)
            self.assertEqual(cli_main(["--db", str(db), "--cache", str(cache), "--output", str(out), "prepare", "--chunks-dir", str(chunks)]), 0)
            manifest = json.loads((chunks / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(len(manifest), 1)
            aid = manifest[0]["article_id"]

            # Simulate DSH subagent writing extracted JSON
            (extracted / f"{aid}.json").write_text(
                json.dumps(
                    {
                        "article_relevant": True,
                        "article_summary": "20d momentum",
                        "factors": [
                            {
                                "name_cn": "20日动量",
                                "name_en": "MOM 20",
                                "category": "技术因子",
                                "subcategory": "动量",
                                "data_source": "后复权收盘价",
                                "frequency": "月频",
                                "coverage": "全A",
                                "history_start": "2020-01-01",
                                "definition": "过去20日累计收益率。",
                                "calc_logic": "close / delay(close, 20) - 1",
                                "formula_expr": "close / delay(close, 20) - 1",
                                "formula_latex": "P_t / P_{t-20} - 1",
                                "logic_notes": "动量延续",
                                "application": "横截面选股",
                                "cautions": "注意后复权",
                                "axis": "trading_day",
                                "definition_page": 1,
                                "definition_quote": "Cross-sectional 20-day momentum defined as close / delay(close, 20) - 1.",
                                "result_quote": "Rank IC = 4.10%.",
                                "reported_metric": "Rank IC",
                                "reported_value": "4.10%",
                            }
                        ],
                        "blocked_candidates": [],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            self.assertEqual(
                cli_main(["--db", str(db), "--cache", str(cache), "--output", str(out), "commit", "--extracted-dir", str(extracted), "--with-report"]),
                0,
            )
            self.assertTrue((out / "factors_meta.csv").is_file())
            self.assertTrue((out / "weekly_report_draft.md").is_file())


if __name__ == "__main__":
    unittest.main(verbosity=2)
