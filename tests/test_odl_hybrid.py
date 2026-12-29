"""Offline unit tests for selective OpenDataLoader-PDF Hybrid integration."""
from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src import odl_hybrid
from src.db import sha256_bytes
from src.hooks import hook_verify_evidence, requires_ocr_review
from src.odl_hybrid import (
    extract_odl_patches,
    refine_document_with_odl,
    reset_odl_state,
    route_hybrid_pages,
)
from src.parser import ParsedDocument, parse_document, select_high_signal_pages


def _make_text_pdf(path: Path, page_texts: list[str]) -> None:
    import pymupdf  # type: ignore

    doc = pymupdf.open()
    try:
        for text in page_texts:
            page = doc.new_page()
            page.insert_text((72, 72), text)
        doc.save(str(path))
    finally:
        doc.close()


class TestOdlHybridRouting(unittest.TestCase):
    def test_route_selects_top_three_formula_and_one_table_page(self) -> None:
        pages = [
            "Introduction to quantitative equity investing and literature review.",
            "Factor definition:\nα = ∑ r_i / √N\n(1)\n(2)\n",
            "Volatility proxy:\nσ = ∑ x_i\n(3)\n",
            "Table 1. Factor Performance\nRank IC = 0.06, ICIR = 1.4, Sharpe = 1.9, t-stat = 4.2",
            "Momentum signal:\nM = ∑ (P_t - P_{t-1})\n(4)\n(5)\n(6)\n",
            "Liquidity factor:\nL = √(V)\n(7)\n",
            "References and bibliography.",
        ]
        selected, ranks = route_hybrid_pages(pages, garbled_pages=[], ocr_pages={})
        # Top 3 formula pages: 5 (3 eq nums), 2 (2 eq nums), 3 or 6 (1 eq num); plus table page 4
        self.assertEqual(len(selected), 4)
        self.assertIn(5, selected)
        self.assertIn(2, selected)
        self.assertIn(4, selected)
        self.assertEqual(len(ranks), 7)

    def test_route_returns_empty_when_no_formula_or_table_signal(self) -> None:
        pages = [
            "Abstract: this essay discusses qualitative governance principles.",
            "Section 2: historical background of corporate boards.",
        ]
        selected, _ = route_hybrid_pages(pages)
        self.assertEqual(selected, [])


class TestOdlPatchExtraction(unittest.TestCase):
    def test_extract_odl_patches_maps_subset_pages_to_original(self) -> None:
        odl_json = {
            "kids": [
                {"page number": 1, "type": "formula", "content": r"\alpha_t = \frac{C_t}{C_{t-20}} - 1"},
                {"page number": 1, "type": "formula", "content": "   "},
                {
                    "page number": 2,
                    "type": "table",
                    "rows": [
                        {"cells": [{"content": "Factor"}, {"content": "Rank IC"}]},
                        {"cells": [{"content": "Mom20"}, {"content": "0.062"}]},
                    ],
                },
            ]
        }
        formulas, tables = extract_odl_patches(odl_json, mapping=[3, 7])
        self.assertEqual(formulas, {3: [r"\alpha_t = \frac{C_t}{C_{t-20}} - 1"]})
        self.assertEqual(tables, {7: ["|Factor|Rank IC|\n|Mom20|0.062|"]})


class TestOdlCacheDegradationAndConcurrency(unittest.TestCase):
    def setUp(self) -> None:
        reset_odl_state()

    def tearDown(self) -> None:
        reset_odl_state()

    def test_refine_caches_and_reuses_result(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            pdf = tmp / "paper.pdf"
            pages = [
                "Overview of stock return predictability.",
                "Equation definition:\nR = ∑ w_i\n(1)\n",
                "Table 2: Empirical Results\nRank IC 0.05, ICIR 1.3, Sharpe 1.7",
            ]
            _make_text_pdf(pdf, pages)
            raw = pdf.read_bytes()
            sha = sha256_bytes(raw)
            cache = tmp / ".cache"
            cfg = {"odl_hybrid_enabled": True, "odl_hybrid_url": "http://127.0.0.1:5002"}
            fake_json = {
                "kids": [
                    {"page number": 1, "type": "formula", "content": r"R = \sum w_i"},
                    {
                        "page number": 2,
                        "type": "table",
                        "rows": [
                            {"cells": [{"content": "Metric"}, {"content": "Value"}]},
                            {"cells": [{"content": "Rank IC"}, {"content": "0.05"}]},
                        ],
                    },
                ]
            }
            with (
                patch.object(odl_hybrid, "_check_service_health", return_value=True),
                patch.object(odl_hybrid, "_convert_subset", return_value=fake_json) as mocked_conv,
            ):
                first = refine_document_with_odl(
                    raw=raw, sha256=sha, pages=pages, cache_dir=cache, cfg=cfg
                )
                self.assertEqual(mocked_conv.call_count, 1)
                self.assertFalse(first["cached"])
                self.assertFalse(first["degraded"])
                self.assertEqual(first["pages"], [2, 3])
                self.assertEqual(first["formulas"], {2: [r"R = \sum w_i"]})
                self.assertIn(3, first["tables"])

                cache_file = cache / "parsed" / sha / "odl_hybrid.json"
                self.assertTrue(cache_file.is_file())
                payload = json.loads(cache_file.read_text(encoding="utf-8"))
                self.assertEqual(payload["pages"], [2, 3])

                second = refine_document_with_odl(
                    raw=raw, sha256=sha, pages=pages, cache_dir=cache, cfg=cfg
                )
                self.assertEqual(mocked_conv.call_count, 1)
                self.assertTrue(second["cached"])
                self.assertEqual(second["formulas"], first["formulas"])
                self.assertEqual(second["tables"], first["tables"])

    def test_service_down_degrades_gracefully_without_caching_failure(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            pdf = tmp / "paper.pdf"
            pages = ["Intro.", "Formula:\nα = ∑ x\n(1)\n"]
            _make_text_pdf(pdf, pages)
            raw = pdf.read_bytes()
            sha = sha256_bytes(raw)
            cache = tmp / ".cache"
            cfg = {"odl_hybrid_enabled": True, "odl_hybrid_url": "http://127.0.0.1:59999"}
            with patch.object(odl_hybrid, "_check_service_health", return_value=False):
                res = refine_document_with_odl(
                    raw=raw, sha256=sha, pages=pages, cache_dir=cache, cfg=cfg
                )
            self.assertTrue(res["degraded"])
            self.assertEqual(res["formulas"], {})
            self.assertFalse((cache / "parsed" / sha / "odl_hybrid.json").exists())

    def test_concurrency_semaphore_serializes_odl_calls(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            active = 0
            peak = 0
            lock = threading.Lock()

            def slow_convert(subset_pdf, out_dir, cfg):
                nonlocal active, peak
                with lock:
                    active += 1
                    peak = max(peak, active)
                time.sleep(0.08)
                with lock:
                    active -= 1
                return {"kids": [{"page number": 1, "type": "formula", "content": "x = y"}]}

            cfg = {
                "odl_hybrid_enabled": True,
                "odl_hybrid_url": "http://127.0.0.1:5002",
                "odl_max_concurrency": 1,
            }
            pdfs = []
            for idx in range(3):
                p = tmp / f"p{idx}.pdf"
                pages = [f"Doc {idx} formula:\nα = ∑ x_{idx}\n(1)\n"]
                _make_text_pdf(p, pages)
                pdfs.append((p.read_bytes(), sha256_bytes(p.read_bytes()), pages))

            with (
                patch.object(odl_hybrid, "_check_service_health", return_value=True),
                patch.object(odl_hybrid, "_convert_subset", side_effect=slow_convert),
            ):
                threads = [
                    threading.Thread(
                        target=refine_document_with_odl,
                        kwargs={"raw": raw, "sha256": sha, "pages": pgs, "cache_dir": None, "cfg": cfg},
                    )
                    for raw, sha, pgs in pdfs
                ]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join()
            self.assertEqual(peak, 1)


class TestHybridMergeAndEvidenceGrounding(unittest.TestCase):
    def setUp(self) -> None:
        reset_odl_state()

    def tearDown(self) -> None:
        reset_odl_state()

    def test_parse_document_and_hybrid_merge_prioritize_formulas_and_tables(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            pdf = tmp / "quant.pdf"
            pages = [
                "Title: Momentum Alpha Study\nAbstract: we construct a momentum factor.",
                "Method section: factor construction formula:\nα = ∑ r_i\n(1)\n" + ("context text " * 200),
                "Table 1. Out-of-sample test\nRank IC = 0.07, ICIR = 1.5, Sharpe = 2.1",
            ]
            _make_text_pdf(pdf, pages)
            fake_json = {
                "kids": [
                    {"page number": 1, "type": "formula", "content": r"\alpha_{i,t} = \frac{close_t}{close_{t-20}} - 1"},
                    {
                        "page number": 2,
                        "type": "table",
                        "rows": [
                            {"cells": [{"content": "Factor"}, {"content": "Rank IC"}, {"content": "Sharpe"}]},
                            {"cells": [{"content": "Mom20"}, {"content": "0.07"}, {"content": "2.1"}]},
                        ],
                    },
                ]
            }
            cfg = {"odl_hybrid_enabled": True, "slow_track_enabled": False}
            with (
                patch.object(odl_hybrid, "_check_service_health", return_value=True),
                patch.object(odl_hybrid, "_convert_subset", return_value=fake_json),
            ):
                doc = parse_document(pdf, cache_dir=tmp / ".cache", pdf_cfg=cfg)

            self.assertEqual(doc.parse_engine, "odl_hybrid")
            self.assertEqual(doc.odl_pages, [2, 3])
            self.assertIn(2, doc.odl_formulas)
            self.assertIn(3, doc.odl_tables)

            selected, sliced = select_high_signal_pages(doc, max_pages=8, max_chars=2400)
            self.assertLessEqual(len(sliced), 2400)
            self.assertIn("[Page 2] Formula", sliced)
            self.assertIn(r"\alpha_{i,t} = \frac{close_t}{close_{t-20}} - 1", sliced)
            self.assertIn("[Page 3] Table", sliced)
            self.assertIn("|Mom20|0.07|2.1|", sliced)
            self.assertIn(2, selected)
            self.assertIn(3, selected)

    def test_hook_verify_evidence_accepts_odl_formula_and_table_quotes(self) -> None:
        doc = ParsedDocument(
            path=Path("sample.pdf"),
            sha256="b" * 64,
            pages=["Abstract", "Garbled native formula text", "Empirical summary"],
            format="pdf",
            ocr_needed=False,
            ocr_pages={2: "noisy tesseract text"},
            parse_engine="odl_hybrid",
            odl_pages=[2, 3],
            odl_formulas={2: [r"\alpha_{i,t} = \frac{close_t}{close_{t-20}} - 1"]},
            odl_tables={3: ["|Factor|Rank IC|ICIR|\n|Mom20|0.07|1.5|"]},
        )
        candidate = {
            "name_cn": "20日动量",
            "name_en": "Mom20",
            "definition_page": 2,
            "definition_quote": r"\alpha_{i,t} = \frac{close_t}{close_{t-20}} - 1",
            "result_quote": "|Factor|Rank IC|ICIR|\n|Mom20|0.07|1.5|",
            "reported_metric": "Rank IC",
            "reported_value": "0.07",
            "formula_expr": "close / delay(close, 20) - 1",
        }
        self.assertFalse(requires_ocr_review(candidate, doc))
        ev = hook_verify_evidence(candidate, doc)
        self.assertTrue(ev.quote_matched, ev.notes)
        self.assertTrue(ev.verified, ev.notes)


class TestOdlWatchdogAndFailureCooldown(unittest.TestCase):
    def setUp(self) -> None:
        reset_odl_state()

    def tearDown(self) -> None:
        reset_odl_state()

    def test_convert_failure_sets_health_cooldown(self) -> None:
        from src.pdf_pipeline import DEFAULT_PDF_PARSER_CONFIG

        self.assertEqual(DEFAULT_PDF_PARSER_CONFIG["odl_timeout_sec"], 180)
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            pdf = tmp / "paper.pdf"
            pages = ["Intro.", "Formula:\nα = ∑ x\n(1)\n"]
            _make_text_pdf(pdf, pages)
            raw = pdf.read_bytes()
            sha = sha256_bytes(raw)
            url = "http://127.0.0.1:5002"
            cfg = {"odl_hybrid_enabled": True, "odl_hybrid_url": url}
            with (
                patch.object(odl_hybrid, "_check_service_health", return_value=True),
                patch.object(odl_hybrid, "_convert_subset", side_effect=RuntimeError("boom")),
            ):
                res = refine_document_with_odl(raw=raw, sha256=sha, pages=pages, cache_dir=tmp / ".cache", cfg=cfg)
            self.assertTrue(res["degraded"])
            self.assertGreater(odl_hybrid._UNHEALTHY_UNTIL.get(url, 0.0), time.monotonic())

    def test_stuck_watchdog_triggers_exit_only_when_hung(self) -> None:
        from scripts.odl_hybrid_server import install_stuck_watchdog

        class FakeConverter:
            def convert(self, source):
                if source == "hang.pdf":
                    time.sleep(0.25)
                return f"ok:{source}"

        exits: list[int] = []
        stop = install_stuck_watchdog(
            timeout_sec=0.06,
            converter_cls=FakeConverter,
            exit_fn=lambda code: exits.append(code),
            poll_interval=0.01,
        )
        assert stop is not None
        try:
            conv = FakeConverter()
            self.assertEqual(conv.convert("fast.pdf"), "ok:fast.pdf")
            time.sleep(0.08)
            self.assertEqual(exits, [])

            t = threading.Thread(target=conv.convert, args=("hang.pdf",))
            t.start()
            t.join(timeout=1.0)
            self.assertEqual(exits, [137])
        finally:
            stop.set()


if __name__ == "__main__":
    unittest.main()
