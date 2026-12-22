"""Unit tests for dual-track PDF parsing, strict extraction hooks, and runner guards."""
from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src import pdf_pipeline
from src.db import StateStore, sha256_bytes
from src.dsl_checker import DSLChecker
from src.hooks import (
    EvidenceCheckResult,
    hook_verify_evidence,
    normalize_to_company_meta,
)
from src.parser import (
    ParsedDocument,
    score_page_signal,
    select_high_signal_pages,
)
from src.pdf_pipeline import compute_garbled_ratio, detect_problem_pages
from src.runner import FactorMiningRunner, _model_candidates


class _NoCallClient:
    """LLM stub that fails loudly if a 0-token gate accidentally calls the model."""

    model = "stub-model"

    def __init__(self) -> None:
        self.calls = 0

    def chat(self, system_prompt: str, user_prompt: str, *, max_tokens_override=None):
        self.calls += 1
        raise AssertionError("unexpected LLM call")


def _article_row(db_path: Path, article_id: str) -> dict:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT status, error_msg FROM articles WHERE article_id = ?", (article_id,)
        ).fetchone()
        return dict(row) if row else {}
    finally:
        conn.close()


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


class TestPdfEngineDetectionAndSlowTrack(unittest.TestCase):
    def test_absent_mineru_and_docling_degrade_to_pymupdf(self) -> None:
        def fake_installed(name: str) -> bool:
            return name == "pymupdf"

        with (
            patch.object(pdf_pipeline, "_installed", side_effect=fake_installed),
            patch.object(pdf_pipeline.shutil, "which", return_value=None),
            patch.dict(pdf_pipeline.os.environ, {"MINERU_PYTHON": ""}),
        ):
            engines = pdf_pipeline.detect_pdf_engines(
                {"mineru_python": "", "docling_enabled": True}
            )
        self.assertEqual(engines["preferred_slow_engine"], "pymupdf")
        self.assertFalse(engines["mineru_available"])
        self.assertFalse(engines["docling_available"])
        self.assertTrue(engines["pymupdf_available"])

    def test_slow_track_parses_requested_subset_and_reuses_cache(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            pdf_path = tmp / "multi_page.pdf"
            _make_text_pdf(
                pdf_path,
                [f"Page {n}: factor construction and Rank IC test content." for n in range(1, 5)],
            )
            raw = pdf_path.read_bytes()
            sha = sha256_bytes(raw)
            cache_dir = tmp / ".cache"
            cfg = {"slow_track_max_pages": 2, "slow_track_enabled": True}
            engines = {
                "mineru_available": False,
                "mineru_cmd": "",
                "docling_available": False,
                "pymupdf_available": True,
                "preferred_slow_engine": "pymupdf",
            }
            real_pymupdf = pdf_pipeline._run_pymupdf
            with (
                patch.object(pdf_pipeline, "detect_pdf_engines", return_value=engines),
                patch.object(pdf_pipeline, "_run_pymupdf", wraps=real_pymupdf) as mocked_run,
            ):
                first = pdf_pipeline.run_slow_track_pages(
                    pdf_path, raw, sha, [1, 2, 3, 4], cache_dir=cache_dir, cfg=cfg
                )
                self.assertEqual(mocked_run.call_count, 1)
                self.assertEqual(mocked_run.call_args[0][1], [1, 2])
                self.assertEqual(set(first["pages"]), {1, 2})
                self.assertIn("Page 1", first["pages"][1])
                self.assertIn("Page 2", first["pages"][2])
                self.assertNotIn(3, first["pages"])
                self.assertEqual(first["engine_used"], "pymupdf")
                self.assertTrue(first["degraded"])

                folder = cache_dir / "parsed" / sha
                for rel in ("meta.json", "tables.json", "slow_track/pages.json"):
                    self.assertTrue((folder / rel).is_file(), rel)
                meta = json.loads((folder / "meta.json").read_text(encoding="utf-8"))
                self.assertEqual(meta["sha256"], sha)
                self.assertEqual(meta["slow_engine"], "pymupdf")
                self.assertEqual(meta["slow_pages"], [1, 2])

                second = pdf_pipeline.run_slow_track_pages(
                    pdf_path, raw, sha, [1, 2, 3, 4], cache_dir=cache_dir, cfg=cfg
                )
                self.assertEqual(mocked_run.call_count, 1)
                self.assertEqual(set(second["pages"]), {1, 2})
                self.assertEqual(second["engine_used"], "pymupdf")


class TestGarbledDetection(unittest.TestCase):
    def test_cid_and_replacement_text_are_flagged_but_clean_text_is_not(self) -> None:
        clean_cn = (
            "因子定义：20日动量因子等于过去20个交易日收盘价收益率，"
            "Rank IC为0.08，多空年化收益12%。"
        )
        clean_en = (
            "Momentum factor is defined as close divided by lagged close minus one. "
            "Rank IC is 0.05 and Sharpe ratio is 1.2."
        )
        cid_page = "(cid:123) " * 8 + "公式 (cid:456)"
        replacement_page = "因子公式 = " + "\ufffd" * 20

        self.assertGreaterEqual(compute_garbled_ratio(cid_page), 0.18)
        self.assertGreaterEqual(compute_garbled_ratio(replacement_page), 0.18)
        self.assertLess(compute_garbled_ratio(clean_cn), 0.05)
        self.assertLess(compute_garbled_ratio(clean_en), 0.05)

        problems = detect_problem_pages(
            [clean_cn, cid_page, clean_en, replacement_page],
            garbled_threshold=0.18,
            max_pages=6,
        )
        self.assertIn(2, problems)
        self.assertIn(4, problems)
        self.assertNotIn(1, problems)
        self.assertNotIn(3, problems)


class TestScreenPageSignals(unittest.TestCase):
    def test_conclusion_page_outscores_appendix_and_disclaimer_and_is_selected(self) -> None:
        high = (
            "结论：最终推荐因子如下。因子库汇总与因子计算方式：\n"
            "momentum = close / delay(close, 20) - 1\n"
            "Rank IC = 0.08，ICIR = 1.5，多空年化收益 12%，Sharpe 1.8，"
            "表 3 给出十分组回测结果。"
        )
        appendix = "Appendix Tables: Data sources and variable definitions are listed for reference only."
        disclaimer = "免责声明：本报告仅供参考，不构成任何投资建议，版权归本公司所有。"

        high_score = score_page_signal(high, 5, 10)
        self.assertGreater(high_score, score_page_signal(appendix, 5, 10))
        self.assertGreater(high_score, score_page_signal(disclaimer, 5, 10))
        self.assertGreater(score_page_signal(high, 9, 10), score_page_signal(appendix, 9, 10))

        doc = ParsedDocument(
            path=Path("sample.pdf"),
            sha256="abc",
            pages=[
                "Cover page with generic overview of the report and publication metadata.",
                appendix,
                disclaimer,
                high,
                "References: factor investing literature and data appendix.",
            ],
            format="pdf",
            ocr_needed=False,
        )
        selected, sliced = select_high_signal_pages(doc, max_pages=1, max_chars=4000)
        self.assertEqual(selected, [4])
        self.assertIn("[Page 4 / 5]", sliced)
        self.assertIn("最终推荐因子", sliced)


class TestArticleQueueAndDedup(unittest.TestCase):
    def test_unverified_articles_are_excluded_from_pending_and_claim(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            with StateStore(tmp / "state.sqlite") as store:
                self.assertTrue(
                    store.upsert_article(
                        "unv_1",
                        "W1",
                        "cn_industry",
                        "【国泰君安】多因子选股研究（A股市场实证）",
                        local_path=str(tmp / "missing_abstract.txt"),
                        status="UNVERIFIED",
                        region="cn",
                        source_type="broker_research",
                        priority_weight=1.0,
                    )
                )
                self.assertEqual(store.fetch_pending_articles(limit=10), [])
                self.assertEqual(store.claim_pending_articles(limit=10), [])
                self.assertEqual(store.article_status_counts(), {"UNVERIFIED": 1})

    def test_near_duplicate_title_is_deduped_when_existing_has_full_text(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            pdf_path = tmp / "fulltext.pdf"
            pdf_path.write_bytes(b"%PDF-1.4\n% full text placeholder\n%%EOF\n")
            with StateStore(tmp / "state.sqlite") as store:
                self.assertTrue(
                    store.upsert_article(
                        "art_existing",
                        "W1",
                        "cn_industry",
                        "【国泰君安】多因子选股研究（A股市场实证）",
                        local_path=str(pdf_path),
                        status="READY",
                        region="cn",
                        source_type="broker_research",
                        priority_weight=1.0,
                    )
                )
                self.assertFalse(
                    store.upsert_article(
                        "art_duplicate",
                        "W2",
                        "cn_industry",
                        "多因子选股研究(A股市场实证)",
                        local_path=str(pdf_path),
                        status="READY",
                        region="cn",
                        source_type="broker_research",
                        priority_weight=1.0,
                    )
                )
                self.assertTrue(store.has_article("art_existing"))
                self.assertFalse(store.has_article("art_duplicate"))
                pending = store.fetch_pending_articles(limit=10)
                self.assertEqual([a["article_id"] for a in pending], ["art_existing"])

    def test_unverified_abstract_record_upgrades_to_ready_with_fulltext_pdf(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            abstract_path = tmp / "paper_abstract.txt"
            abstract_path.write_text(
                "Abstract only: cross-sectional momentum factor in stock returns.",
                encoding="utf-8",
            )
            pdf_path = tmp / "paper.pdf"
            pdf_path.write_bytes(b"%PDF-1.4\n% full text placeholder\n%%EOF\n")
            with StateStore(tmp / "state.sqlite") as store:
                self.assertTrue(
                    store.upsert_article(
                        "art_upgrade",
                        "W1",
                        "crossref_abstract",
                        "Cross-Sectional Momentum Factor in Stock Returns",
                        local_path=str(abstract_path),
                        status="UNVERIFIED",
                        region="overseas",
                        source_type="academic_paper",
                        priority_weight=1.0,
                    )
                )
                self.assertEqual(store.fetch_pending_articles(limit=10), [])
                self.assertFalse(
                    store.upsert_article(
                        "art_upgrade",
                        "W1",
                        "crossref_abstract",
                        "Cross-Sectional Momentum Factor in Stock Returns",
                        local_path=str(pdf_path),
                        sha256="a" * 64,
                        page_count=4,
                        status="READY",
                        region="overseas",
                        source_type="academic_paper",
                        priority_weight=1.0,
                    )
                )
                pending = store.fetch_pending_articles(limit=10)
                self.assertEqual([a["article_id"] for a in pending], ["art_upgrade"])
                row = pending[0]
                self.assertEqual(row["status"], "READY")
                self.assertEqual(row["local_path"], str(pdf_path))
                self.assertEqual(row["sha256"], "a" * 64)
                self.assertEqual(row["page_count"], 4)


class TestStrictEvidenceAndProvenance(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.checker = DSLChecker()

    @staticmethod
    def _doc(pages: list[str], sha256: str = "a" * 64) -> ParsedDocument:
        return ParsedDocument(
            path=Path("sample.pdf"),
            sha256=sha256,
            pages=pages,
            format="pdf",
            ocr_needed=False,
        )

    @staticmethod
    def _candidate(**overrides) -> dict:
        candidate = {
            "name_cn": "20日动量",
            "name_en": "MOM20",
            "category": "技术因子",
            "subcategory": "动量",
            "frequency": "月频",
            "definition": "过去20个交易日平均收盘价动量。",
            "calc_logic": "对收盘价取20日移动平均。",
            "formula_expr": "ts_mean(close, 20)",
            "definition_page": 1,
            "definition_quote": "",
            "result_quote": "",
            "reported_metric": "",
            "reported_value": "",
        }
        candidate.update(overrides)
        return candidate

    @staticmethod
    def _article() -> dict:
        return {
            "article_id": "art_1",
            "work_id": "W1",
            "title": "动量因子研究",
            "url": "https://example.org/paper",
            "region": "overseas",
            "source_type": "academic_paper",
        }

    def test_provenance_evidence_ref_direction_and_raw_formula_preserved(self) -> None:
        quote = "因子定义：过去20个交易日的平均收盘价作为动量代理。"
        doc = self._doc(["目录与摘要。", quote])
        candidate = self._candidate(
            definition_page=2,
            definition_quote=quote,
            formula_expr="ts_mean(close,20)",
            evidence_ref="P2 · 表3",
            direction="反向",
            cautions="初始提示",
        )
        ev = hook_verify_evidence(candidate, doc)
        self.assertTrue(ev.verified, ev.notes)
        self.assertEqual(ev.evidence_ref, "P2 · 表3")
        self.assertTrue(ev.has_table_or_fig_ref)

        dsl = self.checker.validate(candidate["formula_expr"])
        self.assertTrue(dsl.ok, dsl.reason)
        meta, ir, err = normalize_to_company_meta(candidate, self._article(), dsl, ev)
        self.assertEqual(err, "")
        self.assertIsNotNone(meta)
        self.assertIsNotNone(ir)
        assert meta is not None and ir is not None
        self.assertEqual(ir["direction"], "negative")
        self.assertEqual(ir["source_article"]["direction"], "negative")
        self.assertEqual(ir["evidence_ref"], "P2 · 表3")
        self.assertEqual(candidate["formula_expr"], "ts_mean(close,20)")
        self.assertEqual(ir["raw_expr"], "ts_mean(close,20)")
        self.assertEqual(meta["formula_expr"], "ts_mean(close, 20)")
        self.assertIn("dir=negative", meta["trust_evidence"])

    def test_calendar_unit_window_populates_ambiguity_and_cautions(self) -> None:
        doc = self._doc(["因子定义：20日平均收盘价动量。"])
        candidate = self._candidate(
            definition_quote="20日平均收盘价动量",
            raw_window_spec="1个自然月",
            ambiguity_notes="",
            cautions="需使用后复权价格核验",
        )
        ev = EvidenceCheckResult(
            verified=True,
            quote_matched=True,
            metric_matched=None,
            notes="原文定义已核验(P1)",
            evidence_tier="B",
            evidence_ref="P1",
        )
        dsl = self.checker.validate("ts_mean(close, 20)")
        self.assertTrue(dsl.ok, dsl.reason)
        meta, ir, err = normalize_to_company_meta(candidate, self._article(), dsl, ev)
        self.assertEqual(err, "")
        self.assertIsNotNone(meta)
        self.assertIsNotNone(ir)
        assert meta is not None and ir is not None
        self.assertEqual(ir["raw_window_spec"], "1个自然月")
        self.assertIn("自然时间口径", ir["ambiguity_notes"])
        self.assertIn("窗口对齐", ir["ambiguity_notes"])
        self.assertIn("自然时间口径", meta["cautions"])
        self.assertIn("需使用后复权价格核验", meta["cautions"])
        self.assertTrue(doc.pages)

    def test_rank_ic_verified_gets_evidence_tier_a(self) -> None:
        page = "因子定义：Mom20 = close / delay(close, 20) - 1。回测显示：Rank IC = 0.05。"
        candidate = self._candidate(
            definition_quote="Mom20 = close / delay(close, 20) - 1",
            result_quote="回测显示：Rank IC = 0.05。",
            reported_metric="Rank IC",
            reported_value="0.05",
        )
        ev = hook_verify_evidence(candidate, self._doc([page]), strict=True)
        self.assertTrue(ev.quote_matched, ev.notes)
        self.assertTrue(ev.metric_matched, ev.notes)
        self.assertEqual(ev.evidence_tier, "A")
        self.assertTrue(ev.verified)

    def test_mfe_return_only_verified_gets_evidence_tier_b(self) -> None:
        page = "因子定义：Mom19 = close / delay(close, 19) - 1。回测显示：MFE历史年化 6.19%。"
        candidate = self._candidate(
            definition_quote="Mom19 = close / delay(close, 19) - 1",
            result_quote="回测显示：MFE历史年化 6.19%。",
            reported_metric="MFE历史年化",
            reported_value="6.19%",
        )
        ev = hook_verify_evidence(candidate, self._doc([page]))
        self.assertTrue(ev.quote_matched, ev.notes)
        self.assertTrue(ev.metric_matched, ev.notes)
        self.assertEqual(ev.evidence_tier, "B")

    def test_mfe_annualized_value_stuffed_into_ic_field_fails_metric_match(self) -> None:
        page = "因子定义：Mom19 = close / delay(close, 19) - 1。回测显示：MFE历史年化 6.19%。"
        candidate = self._candidate(
            definition_quote="Mom19 = close / delay(close, 19) - 1",
            result_quote="回测显示：MFE历史年化 6.19%。",
            reported_metric="IC",
            reported_value="6.19%",
        )
        ev = hook_verify_evidence(candidate, self._doc([page]))
        self.assertTrue(ev.quote_matched, ev.notes)
        self.assertIs(ev.metric_matched, False)
        self.assertIn("MFE", ev.notes)

    def test_strict_missing_page_and_unmatched_quote_returns_missing_page_error(self) -> None:
        candidate = self._candidate(
            definition_quote="模型编造的定义引文在原文中完全不存在",
            result_quote="",
            reported_metric="",
            reported_value="",
        )
        candidate.pop("definition_page", None)
        doc = self._doc(["这是一页正文，包含动量因子的定义与实验描述，但没有模型引用的句子。"])
        ev = hook_verify_evidence(candidate, doc, strict=True)
        self.assertFalse(ev.quote_matched)
        self.assertFalse(ev.verified)
        self.assertEqual(ev.error_code, "E_MISSING_PAGE_EVIDENCE")


class TestRunnerCapsAndGuards(unittest.TestCase):
    def test_model_candidates_caps_factors_per_article(self) -> None:
        parsed = {
            "factors": [{"name_en": f"F{i}"} for i in range(15)],
            "blocked_candidates": [],
        }
        candidates, blocked = _model_candidates(
            parsed, {"ingest": {"max_factors_per_article": 10}}
        )
        self.assertEqual(len(candidates), 10)
        self.assertEqual([c["name_en"] for c in candidates], [f"F{i}" for i in range(10)])
        self.assertEqual(blocked, [])

        limited, _ = _model_candidates(parsed, {"ingest": {"max_factors_per_article": 3}})
        self.assertEqual(len(limited), 3)
        defaulted, _ = _model_candidates(parsed, {})
        self.assertEqual(len(defaulted), 10)

    @staticmethod
    def _runner(store: StateStore, client: _NoCallClient, cache: Path, output: Path):
        return FactorMiningRunner(
            store=store,
            config={"dedup": {"enabled": False}},
            client=client,
            cache_dir=cache,
            output_dir=output,
            max_workers=1,
        )

    def test_abstract_txt_is_marked_unverified_with_zero_llm_calls(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            db_path = tmp / "state.sqlite"
            output = tmp / "outputs"
            output.mkdir()
            abstract = tmp / "paper_abstract.txt"
            abstract.write_text(
                "Abstract only: cross-sectional momentum factor in stock returns.",
                encoding="utf-8",
            )
            with StateStore(db_path) as store:
                store.upsert_article(
                    "abs_1",
                    "W1",
                    "crossref_abstract",
                    "Cross-Sectional Momentum Factor",
                    local_path=str(abstract),
                    status="READY",
                    region="overseas",
                    source_type="academic_paper",
                    priority_weight=1.0,
                )
                article = store.fetch_pending_articles(limit=10)[0]
                client = _NoCallClient()
                runner = self._runner(store, client, tmp / "cache", output)
                result = runner._process_one(article, "agent-01", "run_test")
                self.assertEqual(client.calls, 0)
                self.assertEqual(result["status"], "skipped")
                self.assertEqual(result["blocked"], 1)
                self.assertEqual(result["tokens"], 0)
                row = _article_row(db_path, "abs_1")
                self.assertEqual(row["status"], "UNVERIFIED")
                self.assertIn("无本地全文", row["error_msg"])
                blocked = store.list_all_blocked()
                self.assertEqual(len(blocked), 1)
                self.assertEqual(blocked[0]["error_code"], "E_NO_FULLTEXT_UNVERIFIED")

    def test_non_factor_broker_report_is_skipped_with_zero_llm_calls(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            db_path = tmp / "state.sqlite"
            output = tmp / "outputs"
            output.mkdir()
            report = tmp / "broker_report.txt"
            report.write_text(
                "公司发布季度经营报告，营业收入同比增长，管理层展望未来市场机会。"
                "本周市场回顾与行业配置观点。",
                encoding="utf-8",
            )
            with StateStore(db_path) as store:
                store.upsert_article(
                    "nf_1",
                    "W2",
                    "eastmoney_report",
                    "宏观策略周报：政策拐点与市场展望",
                    local_path=str(report),
                    status="READY",
                    region="cn",
                    source_type="broker_research",
                    priority_weight=1.0,
                )
                article = store.fetch_pending_articles(limit=10)[0]
                client = _NoCallClient()
                runner = self._runner(store, client, tmp / "cache", output)
                result = runner._process_one(article, "agent-02", "run_test")
                self.assertEqual(client.calls, 0)
                self.assertEqual(result["status"], "skipped")
                self.assertEqual(result["blocked"], 1)
                self.assertEqual(result["tokens"], 0)
                row = _article_row(db_path, "nf_1")
                self.assertEqual(row["status"], "SKIPPED_NON_FACTOR")
                blocked = store.list_all_blocked()
                self.assertEqual(len(blocked), 1)
                self.assertEqual(blocked[0]["error_code"], "E_NON_FACTOR_REPORT")


if __name__ == "__main__":
    unittest.main()
