"""Offline unit tests for 2026-12-21 CN acquisition boost, Xiao Cui evidence gate, and 6-tier policy."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from bs4 import BeautifulSoup

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src import PACKAGE_ROOT
from src.cn_academic import (
    CN_TOP_JOURNAL_ISSNS,
    ingest_citation_snowball,
    ingest_cn_academic,
    reconstruct_abstract,
)
from src.cn_sources import _news_url, ingest_cn_industry_sources
from src.db import StateStore
from src.hooks import hook_verify_evidence
from src.llm_client import MockLLMClient
from src.parser import ParsedDocument
from src.reports_feed import ingest_eastmoney_api, ingest_sina_reports
from src.runner import FactorMiningRunner, load_config
from src.scheduler import Scheduler, build_scout_ids
from src.source_policy import (
    REGION_CN,
    REGION_OVERSEAS,
    SOURCE_TYPE_WEIGHTS,
    classify_article_source,
    evaluate_overseas_gate,
)


def _inverted_index(text: str) -> dict[str, list[int]]:
    index: dict[str, list[int]] = {}
    for pos, word in enumerate(text.split()):
        index.setdefault(word, []).append(pos)
    return index


def _sample_work(
    wid: str,
    title: str,
    abstract: str,
    *,
    doi: str = "",
    is_oa: bool = False,
    pdf_url: str = "",
    cn_inst: str = "Peking University",
    refs: list[str] | None = None,
) -> dict:
    institutions = (
        [{"display_name": cn_inst, "country_code": "CN"}] if cn_inst else []
    )
    return {
        "id": f"https://openalex.org/{wid}",
        "doi": f"https://doi.org/{doi}" if doi else None,
        "title": title,
        "publication_date": "2026-12-10",
        "abstract_inverted_index": _inverted_index(abstract),
        "open_access": {"is_oa": is_oa, "oa_url": pdf_url or None},
        "primary_location": {
            "is_oa": is_oa,
            "pdf_url": pdf_url or None,
            "landing_page_url": f"https://example.edu.cn/{wid}",
        },
        "authorships": [
            {
                "author": {"display_name": "Zhang San"},
                "institutions": institutions,
            }
        ],
        "referenced_works": refs or [],
    }


def _article_row(store: StateStore, article_id: str) -> dict:
    with store.transaction() as conn:
        row = conn.execute(
            "SELECT * FROM articles WHERE article_id = ?", (article_id,)
        ).fetchone()
    assert row is not None, f"Missing article {article_id}"
    return dict(row)


class TestCnAcademic(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = StateStore(self.root / "state.sqlite")
        self.addCleanup(self.store.close)
        self.dl = self.root / "cn_academic"

    def test_reconstruct_abstract(self) -> None:
        self.assertEqual(
            reconstruct_abstract(
                {"returns": [2, 5], "Stock": [0], "predict": [1], "and": [3], "alpha": [4]}
            ),
            "Stock predict returns and alpha returns",
        )
        self.assertEqual(reconstruct_abstract(None), "")
        self.assertEqual(reconstruct_abstract({}), "")
        self.assertEqual(
            reconstruct_abstract(
                {"bad": "oops", "neg": [-1], "flag": [True], "valid": [0], "word": [1]}
            ),
            "valid word",
        )

    def test_ingest_cn_academic_filter_pdf_and_fallback(self) -> None:
        noise = _sample_work(
            "W100",
            "Clinical cancer patients study",
            "Medical biology trial analyzing disease protein markers in patients.",
        )
        pdf_work = _sample_work(
            "W101",
            "A-share stock return prediction with alpha factors",
            "We construct a momentum factor and evaluate cross-sectional returns on CSI 300 stocks.",
            doi="10.1000/cn-pdf-101",
            is_oa=True,
            pdf_url="https://example.edu.cn/papers/w101.pdf",
        )
        fallback_work = _sample_work(
            "W102",
            "CSI 500 equity returns and factor investing",
            "This study investigates alpha factors and expected returns in A-share equity markets.",
            doi="10.1000/cn-abs-102",
            is_oa=True,
            pdf_url="https://example.edu.cn/papers/w102.pdf",
        )
        no_oa_work = _sample_work(
            "W103",
            "量化选股多因子模型与超额收益研究",
            "本文基于A股市场研究多因子量化选股框架与指数增强策略的超额收益。",
            is_oa=False,
        )

        def fake_fetch(url: str, limit: int) -> bytes:
            if url.endswith("w101.pdf"):
                return b"%PDF-1.4\n%mock pdf bytes\n"
            if url.endswith("w102.pdf"):
                return b"<html>not a pdf paywall page</html>"
            raise AssertionError(f"Unexpected fetch URL: {url}")

        with patch(
            "src.cn_academic._query",
            return_value={"results": [noise, pdf_work, fallback_work, no_oa_work]},
        ) as mock_query, patch("src.cn_academic._fetch", side_effect=fake_fetch):
            res = ingest_cn_academic(
                self.store,
                self.dl,
                keyword="alpha factor",
                page=2,
                per_page=10,
                journal_mode=False,
                download_pdf=True,
            )

        self.assertEqual(res["received"], 4)
        self.assertEqual(res["usable"], 3)
        self.assertEqual(res["added"], 3)
        self.assertEqual(res["downloaded_pdf"], 1)
        self.assertEqual(res["abstract_only"], 2)
        self.assertEqual(res["skipped"], 1)
        self.assertEqual(res["page"], 2)
        self.assertEqual(res["keyword"], "alpha factor")
        self.assertIn(
            "authorships.institutions.country_code:CN",
            mock_query.call_args.kwargs["filter"],
        )

        r101 = _article_row(self.store, "openalex_W101")
        self.assertEqual(r101["source_kind"], "cn_openalex")
        self.assertEqual(r101["region"], REGION_CN)
        self.assertEqual(r101["source_type"], "cn_academic")
        self.assertTrue(r101["local_path"].endswith("openalex_W101.pdf"))
        self.assertTrue(Path(r101["local_path"]).read_bytes().startswith(b"%PDF"))

        r102 = _article_row(self.store, "openalex_W102")
        self.assertEqual(r102["source_kind"], "cn_openalex")
        self.assertEqual(r102["region"], REGION_CN)
        self.assertEqual(r102["source_type"], "cn_academic")
        self.assertTrue(r102["local_path"].endswith("openalex_W102_abstract.txt"))
        self.assertIn(
            "Abstract:\nThis study investigates alpha factors",
            Path(r102["local_path"]).read_text(encoding="utf-8"),
        )

        r103 = _article_row(self.store, "openalex_W103")
        self.assertTrue(r103["local_path"].endswith("openalex_W103_abstract.txt"))
        self.assertEqual(r103["source_type"], "cn_academic")

    def test_ingest_cn_academic_journal_mode(self) -> None:
        journal_work = _sample_work(
            "W201",
            "基于资产定价理论的A股因子研究",
            "本文利用沪深300股票数据检验多因子资产定价模型与超额收益。",
            is_oa=False,
        )
        with patch("src.cn_academic._query", return_value={"results": [journal_work]}) as mock_query:
            res = ingest_cn_academic(
                self.store,
                self.dl,
                page=1,
                per_page=5,
                journal_mode=True,
                download_pdf=False,
            )

        self.assertEqual(res["added"], 1)
        self.assertEqual(res["abstract_only"], 1)
        self.assertEqual(res["downloaded_pdf"], 0)
        filt = mock_query.call_args.kwargs["filter"]
        self.assertIn("primary_location.source.issn:", filt)
        for issn in CN_TOP_JOURNAL_ISSNS:
            self.assertIn(issn, filt)

        row = _article_row(self.store, "openalex_W201")
        self.assertEqual(row["source_kind"], "cn_journal")
        self.assertEqual(row["region"], REGION_CN)
        self.assertEqual(row["source_type"], "cn_academic")

    def test_ingest_citation_snowball_dedup(self) -> None:
        self.store.upsert_article(
            "seed_1",
            "10.1234/seed-factor",
            "cn_openalex",
            "Seed A-share Momentum Factor",
            status="DONE",
            region="cn",
            source_type="cn_academic",
            priority_weight=1.6,
        )
        self.store.insert_factor(
            factor_id="LIT_seed1:mom",
            canonical_hash="hash_seed_mom",
            article_id="seed_1",
            work_id="10.1234/seed-factor",
            meta={
                "name_cn": "动量因子",
                "name_en": "Momentum",
                "category": "技术因子",
                "subcategory": "动量",
                "frequency": "月频",
                "formula_expr": "ts_mean(ret, 20)",
                "trust_tier": "C",
            },
            ir={"formula": "ts_mean(ret, 20)"},
            evidence_verified=True,
            team_impact_score=8.0,
        )
        # Pre-existing reference by OpenAlex ID and by DOI
        self.store.upsert_article(
            "openalex_W901",
            "W901",
            "cn_openalex",
            "Already Saved Ref",
            status="READY",
        )
        self.store.upsert_article(
            "existing_doi_art",
            "10.5555/existing-doi",
            "crossref_abstract",
            "Already Saved By DOI",
            status="READY",
        )

        seed_detail = {
            "id": "https://openalex.org/W900",
            "referenced_works": [
                "https://openalex.org/W901",
                "https://openalex.org/W902",
                "https://openalex.org/W903",
            ],
        }
        new_ref = _sample_work(
            "W902",
            "Cross-sectional stock returns in China",
            "We test momentum factor and earnings surprise predictors on A-share stocks.",
            doi="10.5555/new-ref-902",
            cn_inst="Tsinghua University",
        )
        doi_dup_ref = _sample_work(
            "W903",
            "Duplicate DOI stock return study",
            "Asset pricing factor model for stock returns and alpha factors.",
            doi="10.5555/existing-doi",
            cn_inst="Fudan University",
        )

        def fake_query(path: str = "", **params) -> dict:
            if path:
                return seed_detail
            self.assertIn("W902|W903", params["filter"])
            return {"results": [new_ref, doi_dup_ref]}

        with patch("src.cn_academic._query", side_effect=fake_query):
            first = ingest_citation_snowball(self.store, self.dl, max_refs=5)

        self.assertEqual(first["checked"], 2)
        self.assertEqual(first["added"], 1)
        self.assertEqual(first["skipped"], 1)
        self.assertTrue(self.store.has_article("openalex_W902"))
        self.assertFalse(self.store.has_article("openalex_W903"))
        r902 = _article_row(self.store, "openalex_W902")
        self.assertEqual(r902["source_kind"], "cn_openalex")
        self.assertEqual(r902["region"], REGION_CN)
        self.assertEqual(r902["source_type"], "cn_academic")

        # Second call skips W901 and W902 via has_article; only W903 checked and skipped by DOI
        def fake_query_second(path: str = "", **params) -> dict:
            if path:
                return seed_detail
            self.assertEqual(params["filter"], "openalex_id:W903,has_abstract:true")
            return {"results": [doi_dup_ref]}

        with patch("src.cn_academic._query", side_effect=fake_query_second):
            second = ingest_citation_snowball(self.store, self.dl, max_refs=5)
        self.assertEqual(second["checked"], 1)
        self.assertEqual(second["added"], 0)
        self.assertEqual(second["skipped"], 1)


class TestEastmoneyApiAndSinaReports(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = StateStore(self.root / "state.sqlite")
        self.addCleanup(self.store.close)
        self.cfg = {"report_keywords": ["多因子", "量化", "选股"], "report_downloads": 5}

    def test_eastmoney_api_qtype2_strategy_extracts_pdf_link(self) -> None:
        listing = json.dumps(
            {
                "data": [
                    {
                        "title": "量化选股多因子月报：量价因子表现跟踪",
                        "orgSName": "国泰君安证券",
                        "researcher": "研究员甲",
                        "publishDate": "2026-12-18 00:00:00",
                        "encodeUrl": "enc+123==",
                    },
                    {
                        "title": "生猪养殖行业跟踪：猪价短期波动",
                        "orgSName": "某券商",
                        "researcher": "研究员乙",
                        "publishDate": "2026-12-18 00:00:00",
                        "encodeUrl": "enc+noise",
                    },
                ]
            }
        ).encode("utf-8")
        detail = (
            '<html><script>var pdf="https://pdf.dfcfw.com/pdf/H3_AP2026121801_1.pdf";</script></html>'
        ).encode("utf-8")
        calls: list[str] = []

        def fake_read(url: str, limit: int = 5_000_000) -> bytes:
            calls.append(url)
            if "reportapi.eastmoney.com/report/jg" in url:
                return listing
            if "zw_strategy.jshtml" in url:
                self.assertIn("encodeUrl=enc%2B123%3D%3D", url)
                return detail
            if url == "https://pdf.dfcfw.com/pdf/H3_AP2026121801_1.pdf":
                return b"%PDF-1.4\n%strategy pdf\n"
            raise AssertionError(f"Unexpected URL: {url}")

        with patch("src.reports_feed._report_read", side_effect=fake_read):
            res = ingest_eastmoney_api(
                self.store, self.root / "em", self.cfg, page=1, qtype=2
            )

        self.assertEqual(res["received"], 2)
        self.assertEqual(res["matched"], 1)
        self.assertEqual(res["added"], 1)
        self.assertEqual(res["failed"], 0)
        self.assertEqual(res["qtype"], 2)
        self.assertEqual(len(calls), 3)

        row = _article_row(self.store, "eastmoney_AP2026121801")
        self.assertEqual(row["source_kind"], "eastmoney_report")
        self.assertEqual(row["region"], REGION_CN)
        self.assertEqual(row["source_type"], "broker_research")
        self.assertEqual(row["published"], "2026-12-18")
        self.assertTrue(Path(row["local_path"]).read_bytes().startswith(b"%PDF"))

    def test_eastmoney_api_qtype1_industry_direct_infocode_and_zero_downloads(self) -> None:
        listing = json.dumps(
            {
                "data": [
                    {
                        "title": "金融工程专题：景气度与估值多因子选股模型",
                        "orgSName": "海通证券",
                        "researcher": "研究员丙",
                        "publishDate": "2026-12-19 00:00:00",
                        "infoCode": "AP2026121999",
                    }
                ]
            }
        ).encode("utf-8")
        calls: list[str] = []

        def fake_read(url: str, limit: int = 5_000_000) -> bytes:
            calls.append(url)
            if "reportapi.eastmoney.com/report/list" in url:
                return listing
            if url == "https://pdf.dfcfw.com/pdf/H3_AP2026121999_1.pdf":
                return b"%PDF-1.4\n%industry pdf\n"
            raise AssertionError(f"Unexpected URL: {url}")

        with patch("src.reports_feed._report_read", side_effect=fake_read):
            res = ingest_eastmoney_api(
                self.store, self.root / "em", self.cfg, page=2, qtype=1
            )

        self.assertEqual(res["received"], 1)
        self.assertEqual(res["matched"], 1)
        self.assertEqual(res["added"], 1)
        self.assertEqual(res["qtype"], 1)
        self.assertFalse(any("zw_strategy.jshtml" in u for u in calls))
        row = _article_row(self.store, "eastmoney_AP2026121999")
        self.assertEqual(row["region"], REGION_CN)
        self.assertEqual(row["source_type"], "broker_research")

        # report_downloads=0 -> count matches only, no detail/PDF download
        calls.clear()
        cfg_zero = dict(self.cfg, report_downloads=0)
        with patch("src.reports_feed._report_read", side_effect=fake_read):
            res_zero = ingest_eastmoney_api(
                self.store, self.root / "em", cfg_zero, page=1, qtype=1
            )
        self.assertEqual(res_zero["received"], 1)
        self.assertEqual(res_zero["matched"], 1)
        self.assertEqual(res_zero["added"], 0)
        self.assertEqual(res_zero["failed"], 0)
        self.assertEqual(len(calls), 1)

    def test_sina_reports_gb18030_public_prose(self) -> None:
        list_html = (
            "<html><body><table>"
            "<tr>"
            '<td><a href="//stock.finance.sina.com.cn/stock/go.php/vReport_Show/kind/strategy/rptid/7890123/index.phtml" '
            'title="多因子选股模型专题：红利低波与动量因子构建">多因子选股模型专题：红利低波与动量因子构建</a></td>'
            "<td>2026-12-20</td><td>中金公司</td>"
            "</tr>"
            "<tr>"
            '<td><a href="//stock.finance.sina.com.cn/stock/go.php/vReport_Show/kind/strategy/rptid/7890124/index.phtml" '
            'title="生猪养殖价格跟踪点评">生猪养殖价格跟踪点评</a></td>'
            "<td>2026-12-20</td><td>某机构</td>"
            "</tr>"
            "</table></body></html>"
        ).encode("gb18030")
        prose = (
            "本报告围绕A股市场多因子量化选股框架展开研究，重点分析红利低波、估值、景气度与动量因子的月频收益表现。"
            "因子计算公式为 close / delay(close, 20) - 1，全A样本 Rank IC 为 0.06，十分组多空年化收益为 12%。"
            * 6
        )
        detail_html = (
            f'<html><body><div class="blk_container"><script>var x=1;</script><p>{prose}</p></div></body></html>'
        ).encode("gb18030")

        def fake_read(url: str, limit: int = 5_000_000) -> bytes:
            if "vReport_List/kind/strategy" in url:
                return list_html
            if "rptid/7890123" in url:
                return detail_html
            raise AssertionError(f"Unexpected URL: {url}")

        with patch("src.reports_feed._report_read", side_effect=fake_read):
            res = ingest_sina_reports(
                self.store, self.root / "sina", self.cfg, page=1, max_articles=5
            )

        self.assertEqual(res["received"], 2)
        self.assertEqual(res["matched"], 1)
        self.assertEqual(res["added"], 1)
        self.assertEqual(res["failed"], 0)

        row = _article_row(self.store, "sina_7890123")
        self.assertEqual(row["source_kind"], "sina_report")
        self.assertEqual(row["region"], REGION_CN)
        self.assertEqual(row["source_type"], "broker_research")
        self.assertEqual(row["institution"], "中金公司")
        self.assertEqual(row["published"], "2026-12-20")
        txt_path = Path(row["local_path"])
        self.assertTrue(txt_path.name.endswith(".txt"))
        content = txt_path.read_text(encoding="utf-8")
        self.assertIn("Evidence Level: public_prose", content)
        self.assertIn("Title: 多因子选股模型专题：红利低波与动量因子构建", content)
        self.assertIn("Institution: 中金公司", content)
        self.assertIn("多因子量化选股框架", content)
        self.assertNotIn("var x=1", content)


class TestCnSourcesUpgrades(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = StateStore(self.root / "state.sqlite")
        self.addCleanup(self.store.close)

    def test_howbuy_allows_data_domain_and_category_pages_with_cap(self) -> None:
        self.assertEqual(
            _news_url("https://www.howbuy.com/news/", "https://data.howbuy.com/news/123456.html"),
            "https://data.howbuy.com/news/123456.html",
        )
        self.assertEqual(
            _news_url("https://www.howbuy.com/news/c/1.htm", "https://data.howbuy.com/news/654321.html"),
            "https://data.howbuy.com/news/654321.html",
        )

        body_text = (
            "本文深度探讨A股中低频量化选股与多因子模型，重点分析量价因子与基本面因子在指数增强策略中的超额收益来源。"
            * 4
        )
        article_html = f"<html><body><article><p>{body_text}</p><span>2026-12-20</span></article></body></html>"
        visited: list[str] = []

        def fake_site_page(url: str, cache: dict) -> BeautifulSoup:
            visited.append(url)
            if url == "https://www.simuwang.com/news":
                return BeautifulSoup("<html><body><div>empty</div></body></html>", "html.parser")
            if url == "https://www.howbuy.com/news/":
                return BeautifulSoup(
                    '<a href="https://data.howbuy.com/news/1001.html">多因子选股模型构建研究</a>',
                    "html.parser",
                )
            if url == "https://www.howbuy.com/news/c/1.htm":
                return BeautifulSoup(
                    '<a href="https://data.howbuy.com/news/1002.html">指数增强超额收益分析</a>'
                    '<a href="https://data.howbuy.com/news/1003.html">基本面因子选股复盘</a>',
                    "html.parser",
                )
            if url.startswith("https://data.howbuy.com/news/"):
                return BeautifulSoup(article_html, "html.parser")
            return BeautifulSoup("<html><body></body></html>", "html.parser")

        cfg = {"cn_sources_enabled": True, "cn_max_per_site": 2}
        with patch("src.cn_sources._site_page", side_effect=fake_site_page):
            res = ingest_cn_industry_sources(self.store, self.root / "cn", cfg)

        self.assertIn("https://www.howbuy.com/news/c/1.htm", visited)
        self.assertEqual(res["added"], 2)
        self.assertEqual(res["failed"], 0)
        self.assertIn("https://data.howbuy.com/news/1001.html", visited)
        self.assertIn("https://data.howbuy.com/news/1002.html", visited)
        self.assertNotIn("https://data.howbuy.com/news/1003.html", visited)

    def test_simuwang_spa_empty_html_graceful_note_not_failed(self) -> None:
        def fake_read_public(url: str) -> str:
            if url.endswith("/robots.txt"):
                return "User-agent: *\nAllow: /\n"
            return '<html><body><div id="app">Loading SPA...</div></body></html>'

        cfg = {"cn_sources_enabled": True, "cn_max_per_site": 4}
        with patch("src.cn_sources._read_public", side_effect=fake_read_public), patch(
            "src.cn_sources.time.sleep"
        ):
            res = ingest_cn_industry_sources(self.store, self.root / "cn", cfg)

        self.assertEqual(res["failed"], 0)
        self.assertEqual(res["errors"], {})
        self.assertEqual(res["added"], 0)
        self.assertEqual(res.get("notes", {}).get("simuwang"), "spa_use_inbox")


class TestXiaoCuiEvidenceGate(unittest.TestCase):
    def _doc(self, page_text: str, sha256: str = "abc123def456") -> ParsedDocument:
        return ParsedDocument(
            path=Path("paper.pdf"),
            sha256=sha256,
            pages=[page_text],
            format="pdf",
            ocr_needed=False,
        )

    def test_placeholder_values_rejected(self) -> None:
        doc = self._doc("Factor momentum is defined as the 20-day return average.")
        for placeholder in ("未知", "N/A", "待核"):
            ev = hook_verify_evidence(
                {
                    "definition_quote": "Factor momentum is defined as the 20-day return average.",
                    "definition_page": 1,
                    "reported_metric": "IC",
                    "reported_value": placeholder,
                    "result_quote": f"IC is {placeholder}",
                },
                doc,
            )
            self.assertFalse(ev.verified, f"Placeholder {placeholder} must not verify")
            self.assertFalse(ev.metric_matched)
            self.assertFalse(ev.strict_verified)

        ev_def = hook_verify_evidence(
            {"definition_quote": "未知", "definition_page": 1},
            doc,
        )
        self.assertFalse(ev_def.quote_matched)
        self.assertFalse(ev_def.verified)

    def test_sha256_mismatch_fails_verification(self) -> None:
        doc = self._doc(
            "We define the reversal factor as negative 5-day return.",
            sha256="1111aaaa",
        )
        ev = hook_verify_evidence(
            {
                "definition_quote": "We define the reversal factor as negative 5-day return.",
                "definition_page": 1,
            },
            doc,
            expected_sha256="9999bbbb",
        )
        self.assertFalse(ev.sha256_matched)
        self.assertFalse(ev.verified)
        self.assertFalse(ev.strict_verified)
        self.assertIn("SHA256", ev.notes)

    def test_ic_bounds_and_icir_allowed(self) -> None:
        text = (
            "We define the alpha factor as cross-sectional rank of volume change. "
            "Empirical result: IC = 2.5, Rank IC = 180%, ICIR = 2.5."
        )
        doc = self._doc(text)

        ev_ic_bad = hook_verify_evidence(
            {
                "definition_quote": "We define the alpha factor as cross-sectional rank of volume change.",
                "definition_page": 1,
                "reported_metric": "IC",
                "reported_value": "2.5",
                "result_quote": "IC = 2.5",
            },
            doc,
        )
        self.assertFalse(ev_ic_bad.metric_matched)
        self.assertFalse(ev_ic_bad.verified)

        ev_ric_bad = hook_verify_evidence(
            {
                "definition_quote": "We define the alpha factor as cross-sectional rank of volume change.",
                "definition_page": 1,
                "reported_metric": "Rank IC",
                "reported_value": "180%",
                "result_quote": "Rank IC = 180%",
            },
            doc,
        )
        self.assertFalse(ev_ric_bad.metric_matched)
        self.assertFalse(ev_ric_bad.verified)

        ev_icir_ok = hook_verify_evidence(
            {
                "definition_quote": "We define the alpha factor as cross-sectional rank of volume change.",
                "definition_page": 1,
                "reported_metric": "ICIR",
                "reported_value": "2.5",
                "result_quote": "ICIR = 2.5",
            },
            doc,
        )
        self.assertTrue(ev_icir_ok.metric_matched)
        self.assertTrue(ev_icir_ok.verified)
        self.assertTrue(ev_icir_ok.strict_verified)

    def test_extended_long_short_and_sharpe_metrics(self) -> None:
        doc = self._doc(
            "因子定义：计算过去20日收益率均值作为动量因子。"
            "回测显示多空年化收益率为18.5%，夏普比率1.76。"
        )
        ev_ls = hook_verify_evidence(
            {
                "definition_quote": "计算过去20日收益率均值作为动量因子。",
                "definition_page": 1,
                "reported_metric": "多空年化",
                "reported_value": "18.5%",
                "result_quote": "回测显示多空年化收益率为18.5%",
            },
            doc,
        )
        self.assertTrue(ev_ls.metric_matched)
        self.assertTrue(ev_ls.strict_verified)
        self.assertTrue(ev_ls.verified)

        ev_sharpe = hook_verify_evidence(
            {
                "definition_quote": "计算过去20日收益率均值作为动量因子。",
                "definition_page": 1,
                "reported_metric": "夏普",
                "reported_value": "1.76",
                "result_quote": "夏普比率1.76",
            },
            doc,
        )
        self.assertTrue(ev_sharpe.metric_matched)
        self.assertTrue(ev_sharpe.strict_verified)

    def test_strict_false_vs_strict_true(self) -> None:
        doc = self._doc(
            "We define turnover surprise as today turnover minus 20-day mean. "
            "Empirical test shows ICIR = 1.92."
        )
        formula_only = {
            "definition_quote": "We define turnover surprise as today turnover minus 20-day mean.",
            "definition_page": 1,
        }
        ev_lenient = hook_verify_evidence(formula_only, doc, strict=False)
        self.assertTrue(ev_lenient.verified)
        self.assertTrue(ev_lenient.formula_verified)
        self.assertFalse(ev_lenient.strict_verified)
        self.assertIsNone(ev_lenient.metric_matched)

        ev_strict_missing = hook_verify_evidence(formula_only, doc, strict=True)
        self.assertFalse(ev_strict_missing.verified)
        self.assertTrue(ev_strict_missing.formula_verified)
        self.assertFalse(ev_strict_missing.strict_verified)

        with_metric = dict(
            formula_only,
            reported_metric="ICIR",
            reported_value="1.92",
            result_quote="Empirical test shows ICIR = 1.92.",
        )
        ev_strict_ok = hook_verify_evidence(with_metric, doc, strict=True)
        self.assertTrue(ev_strict_ok.strict_verified)
        self.assertTrue(ev_strict_ok.verified)
        self.assertTrue(ev_strict_ok.formula_verified)


class TestSixTierPolicyAndOverseasGate(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = StateStore(self.root / "state.sqlite")
        self.addCleanup(self.store.close)

    def test_six_tier_weight_order(self) -> None:
        self.assertGreater(SOURCE_TYPE_WEIGHTS["private_fund"], SOURCE_TYPE_WEIGHTS["industry_quant"])
        self.assertGreater(SOURCE_TYPE_WEIGHTS["industry_quant"], SOURCE_TYPE_WEIGHTS["broker_research"])
        self.assertGreater(SOURCE_TYPE_WEIGHTS["broker_research"], SOURCE_TYPE_WEIGHTS["cn_academic"])
        self.assertGreater(SOURCE_TYPE_WEIGHTS["cn_academic"], SOURCE_TYPE_WEIGHTS["academic_paper"])
        self.assertGreater(SOURCE_TYPE_WEIGHTS["academic_paper"], SOURCE_TYPE_WEIGHTS["conference"])

        cn_oa = classify_article_source("cn_openalex", "A-share momentum")
        self.assertEqual(cn_oa["region"], REGION_CN)
        self.assertEqual(cn_oa["source_type"], "cn_academic")
        cn_jr = classify_article_source("cn_journal", "因子研究")
        self.assertEqual(cn_jr["region"], REGION_CN)
        self.assertEqual(cn_jr["source_type"], "cn_academic")
        sina = classify_article_source("sina_report", "多因子策略周报", "中金公司")
        self.assertEqual(sina["region"], REGION_CN)
        self.assertEqual(sina["source_type"], "broker_research")

    def test_evaluate_overseas_gate(self) -> None:
        g_start = evaluate_overseas_gate(today_cn=0, today_overseas=0, domestic_ratio=0.9, burst_cap=2)
        self.assertTrue(g_start["allow_overseas"])

        g_burst_hit = evaluate_overseas_gate(today_cn=0, today_overseas=2, domestic_ratio=0.9, burst_cap=2)
        self.assertFalse(g_burst_hit["allow_overseas"])

        # Contract: 27 CN today at 9:1 ratio allows 3 overseas papers (27 * 0.1 / 0.9 == 3)
        g_ratio_allow = evaluate_overseas_gate(today_cn=27, today_overseas=2, domestic_ratio=0.9, burst_cap=2)
        self.assertTrue(g_ratio_allow["allow_overseas"])
        self.assertEqual(g_ratio_allow["allowed_overseas"], 3)

        g_cn_only = evaluate_overseas_gate(today_cn=27, today_overseas=0, domestic_ratio=1.0, burst_cap=2)
        self.assertFalse(g_cn_only["allow_overseas"])
        self.assertEqual(g_cn_only["allowed_overseas"], 0)

    def test_region_stats_today_and_source_kinds(self) -> None:
        self.store.upsert_article(
            "a_cn_em", "em1", "eastmoney_report", "A股量化周报", status="DONE"
        )
        self.store.upsert_article(
            "a_cn_oa", "oa1", "cn_openalex", "CSI 300 factor study", status="READY"
        )
        self.store.upsert_article(
            "a_ov_ax", "ax1", "arxiv", "Factor Momentum", status="DONE"
        )
        self.store.upsert_article(
            "a_old", "old1", "sina_report", "历史策略报告", status="DONE"
        )
        with self.store.transaction() as conn:
            conn.execute(
                "UPDATE articles SET created_at='2020-01-01T00:00:00+00:00' WHERE article_id='a_old'"
            )

        stats = self.store.region_stats()
        self.assertEqual(stats["today"]["cn"], 2)
        self.assertEqual(stats["today"]["overseas"], 1)
        self.assertEqual(stats["today"]["total"], 3)
        self.assertEqual(
            stats["today_by_source_kind"],
            {"eastmoney_report": 1, "cn_openalex": 1, "arxiv": 1},
        )
        self.assertIn("cn_academic", stats["by_source_type"])
        self.assertEqual(stats["by_source_type"]["cn_academic"], 1)
        self.assertEqual(stats["all"]["cn"], 3)
        self.assertEqual(stats["all"]["overseas"], 1)

    def test_build_scout_ids_twenty_domestic_majority(self) -> None:
        ids = build_scout_ids(20, domestic_ratio=0.9)
        self.assertEqual(len(ids), 20)
        self.assertEqual(len(set(ids)), 20)
        self.assertIn("scout-arxiv", ids)
        domestic = [
            sid
            for sid in ids
            if sid != "scout-arxiv" and not sid.startswith("scout-crossref-")
        ]
        self.assertGreaterEqual(len(domestic), 15)

    def test_scheduler_collect_throttles_overseas_but_runs_domestic(self) -> None:
        # Seed 2 overseas DONE articles today so burst_cap=2 throttles overseas while pending==0
        for idx in (1, 2):
            self.store.upsert_article(
                f"ov_{idx}",
                f"arXiv:2612.0000{idx}",
                "arxiv",
                f"Overseas Paper {idx}",
                status="DONE",
                region=REGION_OVERSEAS,
                source_type="academic_paper",
            )

        cfg = load_config(PACKAGE_ROOT / "config.example.json")
        settings = dict(
            cfg["scheduler"],
            domestic_ratio=0.9,
            overseas_burst_cap=2,
            scout_workers=5,
            search_workers=5,
            report_index=True,
            report_downloads=5,
            eastmoney_api_enabled=True,
            sina_reports_enabled=True,
            cn_sources_enabled=True,
            cn_academic_enabled=True,
            crossref_results=20,
            search_results=20,
            max_backlog=200,
            catalog=False,
        )
        runner = FactorMiningRunner(
            store=self.store,
            config=cfg,
            client=MockLLMClient(latency_ms=1),
            cache_dir=self.root / "cache",
            output_dir=self.root / "out",
            max_workers=12,
        )
        inbox = self.root / "inbox"
        inbox.mkdir()
        sched = Scheduler(runner, self.root, settings, offline=False, inbox=inbox)

        with patch("src.scheduler.ingest_arxiv") as mock_arxiv, patch(
            "src.scheduler.ingest_crossref"
        ) as mock_crossref, patch(
            "src.scheduler.ingest_cn_industry_sources",
            return_value={"added": 0, "matched": 0, "skipped": 0, "failed": 0, "errors": {}},
        ) as mock_cn_fund, patch(
            "src.scheduler.refresh",
            return_value={"indexed": 0, "matched": 0, "review": 0, "added": 0, "failed": 0},
        ) as mock_refresh, patch(
            "src.reports_feed.ingest_eastmoney_api",
            return_value={"received": 0, "matched": 0, "added": 0, "skipped": 0, "failed": 0, "page": 1, "qtype": 2},
        ) as mock_em_api, patch(
            "src.reports_feed.ingest_sina_reports",
            return_value={"received": 0, "matched": 0, "added": 0, "skipped": 0, "failed": 0, "page": 1},
        ) as mock_sina, patch(
            "src.cn_academic.ingest_cn_academic",
            return_value={"received": 0, "usable": 0, "added": 0, "downloaded_pdf": 0, "abstract_only": 0, "skipped": 0, "page": 1, "keyword": ""},
        ) as mock_cn_acad, patch(
            "src.cn_academic.ingest_citation_snowball",
            return_value={"checked": 0, "added": 0, "skipped": 0},
        ), patch(
            "src.ingest.ingest_cn_arxiv",
            return_value={"added": 0, "downloaded": 0, "skipped": 0, "failed": 0, "received": 0},
        ):
            sched.collect()

        mock_arxiv.assert_not_called()
        mock_crossref.assert_not_called()
        self.assertFalse(sched.overseas_gate["allow_overseas"])
        self.assertTrue(sched.status("idle")["overseas_throttled"])
        mock_cn_fund.assert_called_once()
        mock_refresh.assert_called_once()
        mock_em_api.assert_called_once()
        mock_sina.assert_called_once()
        self.assertGreaterEqual(mock_cn_acad.call_count, 1)


if __name__ == "__main__":
    unittest.main()
