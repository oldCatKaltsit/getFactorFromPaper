"""Offline regression tests for CN high-yield ingestion and parser slicing."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from urllib.error import HTTPError, URLError

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.cn_academic import _NOISE, ingest_cn_academic
from src.db import StateStore
from src.ingest import CN_ARXIV_KEYWORDS, ingest_cn_arxiv
from src.parser import ParsedDocument, is_low_signal_document, score_page_signal
from src.reports_feed import cn_direct_then_proxy_read, ingest_eastmoney_api

def _inv(text: str) -> dict[str, list[int]]:
    out: dict[str, list[int]] = {}
    for pos, word in enumerate(text.split()):
        out.setdefault(word, []).append(pos)
    return out

def _work(wid: str, title: str, abstract: str, pdf_url: str = "") -> dict:
    return {
        "id": f"https://openalex.org/{wid}", "doi": None, "title": title,
        "publication_date": "2026-12-20", "abstract_inverted_index": _inv(abstract),
        "open_access": {"is_oa": bool(pdf_url), "oa_url": pdf_url or None},
        "primary_location": {"is_oa": bool(pdf_url), "pdf_url": pdf_url or None,
                             "landing_page_url": f"https://example.cn/{wid}"},
        "authorships": [{"author": {"display_name": "Zhang San"},
                         "institutions": [{"display_name": "Peking University", "country_code": "CN"}]}],
        "referenced_works": []}

class TestCnYieldBoost(unittest.TestCase):
    def setUp(self) -> None:
        real_mkdir = os.mkdir
        with mock.patch("os.mkdir", side_effect=lambda p, mode=0o777: real_mkdir(p)):
            tmp = tempfile.TemporaryDirectory(dir=ROOT)
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = StateStore(self.root / "state.sqlite")
        self.addCleanup(self.store.close)

    @staticmethod
    def _resp(data: bytes) -> mock.MagicMock:
        response = mock.MagicMock()
        response.__enter__.return_value = response
        response.read.return_value = data
        return response

    def test_cn_direct_then_proxy_fallback(self) -> None:
        url = "https://data.eastmoney.com/report/detail.html"
        opener = mock.MagicMock()
        opener.open.side_effect = [URLError("direct blocked"), self._resp(b"direct")]
        with mock.patch("src.reports_feed.urllib.request.build_opener", return_value=opener), \
             mock.patch("src.reports_feed.urllib.request.urlopen", return_value=self._resp(b"proxy-ok")) as urlopen, \
             mock.patch("src.reports_feed.time.sleep"):
            data = cn_direct_then_proxy_read(url, retries=2, timeout=1)
        self.assertEqual((data, opener.open.call_count, urlopen.call_count), (b"proxy-ok", 1, 1))

        from src import reports_feed as _rf
        _rf._ROUTE_CACHE.clear()
        blocked = mock.MagicMock()
        blocked.open.side_effect = HTTPError(url, 404, "Not Found", {}, None)
        with mock.patch("src.reports_feed.urllib.request.build_opener", return_value=blocked), \
             mock.patch("src.reports_feed.urllib.request.urlopen") as urlopen2, \
             mock.patch("src.reports_feed.time.sleep"):
            with self.assertRaises(HTTPError):
                cn_direct_then_proxy_read(url, retries=3, timeout=1)
        self.assertEqual(blocked.open.call_count, 1); urlopen2.assert_not_called()
    def test_eastmoney_quant_priority_sort(self) -> None:
        rows = [
            {"title": "A股市场策略周报：估值与景气跟踪", "infoCode": "AP2026010101", "orgSName": "甲证券", "publishDate": "2026-12-20 00:00:00"},
            {"title": "金融工程多因子周报：量价选股策略", "infoCode": "AP2026010102", "orgSName": "乙证券", "publishDate": "2026-12-20 00:00:00"},
        ]
        pdf_urls: list[str] = []

        def fake_read(url: str, limit: int = 5_000_000) -> bytes:
            if "reportapi.eastmoney.com/report/list" in url:
                return json.dumps({"data": rows}).encode("utf-8")
            if url.endswith("AP2026010102_1.pdf"):
                pdf_urls.append(url)
                return b"%PDF-1.4\n%quant priority pdf\n"
            raise AssertionError(f"Unexpected URL: {url}")

        cfg = {"report_keywords": ["策略", "多因子"], "report_downloads": 5}
        with mock.patch("src.reports_feed._report_read", side_effect=fake_read):
            res = ingest_eastmoney_api(self.store, self.root / "em", cfg, page=1, qtype=1, max_downloads=1)
        self.assertEqual((res["added"], pdf_urls), (1, ["https://pdf.dfcfw.com/pdf/H3_AP2026010102_1.pdf"]))
        self.assertEqual((self.store.has_article("eastmoney_AP2026010102"),
                          self.store.has_article("eastmoney_AP2026010101")), (True, False))
    def test_cn_academic_require_pdf_and_noise_filter(self) -> None:
        noise = [("W300", "ESG评级与A股股票收益研究"), ("W301", "新质生产力与企业因子选股"),
                 ("W302", "气候转型与气候变化下的量化选股"), ("W303", "碳排放约束与A股超额收益因子")]
        items = [_work(wid, title, "量化选股 多因子 超额收益 股票收益 研究") for wid, title in noise]
        for wid, title in noise:
            self.assertTrue(_NOISE.search(title), title)
        items += [
            _work("W304", "A-share momentum factor and stock returns",
                  "We construct a momentum factor and test cross-sectional stock returns on CSI 300.",
                  "https://example.cn/good.pdf"),
            _work("W305", "A-share reversal factor and stock returns",
                  "We construct a reversal factor and test cross-sectional stock returns on CSI 500.",
                  "https://example.cn/bad.pdf"),
        ]

        def fake_fetch(url: str, limit: int) -> bytes:
            if url.endswith("good.pdf"):
                return b"%PDF-1.4\n%good\n"
            if url.endswith("bad.pdf"):
                return b"<html>paywall, not pdf</html>"
            raise AssertionError(f"Unexpected URL: {url}")

        dl = self.root / "cn_academic"
        with mock.patch("src.cn_academic._query", return_value={"results": items}) as query, \
             mock.patch("src.cn_academic._fetch", side_effect=fake_fetch):
            res = ingest_cn_academic(self.store, dl, keyword="factor", download_pdf=True, require_pdf=True)
        filt = query.call_args.kwargs["filter"]
        self.assertIn("open_access.is_oa:true", filt)
        self.assertIn("authorships.institutions.country_code:CN", filt)
        self.assertEqual((res["added"], res["downloaded_pdf"], res["skipped_no_pdf"]), (1, 1, 1))
        self.assertEqual((self.store.has_article("openalex_W304"), self.store.has_article("openalex_W305")), (True, False))
        self.assertFalse((dl / "openalex_W305_abstract.txt").exists())
        self.assertTrue((dl / "openalex_W304.pdf").read_bytes().startswith(b"%PDF"))
    def test_ingest_cn_arxiv_pdf_only(self) -> None:
        xml = (
            '<feed xmlns="http://www.w3.org/2005/Atom">'
            '<entry><id>http://arxiv.org/abs/2501.00001v1</id><title>China A-share Factor Alpha</title>'
            '<summary>Momentum factor returns on Chinese stocks.</summary>'
            '<published>2025-01-02T00:00:00Z</published><author><name>Li</name></author></entry>'
            '<entry><id>http://arxiv.org/abs/2501.00002v1</id><title>Broken PDF Momentum Factor Paper</title>'
            '<summary>Momentum factor returns on stock markets.</summary><published>2025-01-03T00:00:00Z</published>'
            '<author><name>Wang</name></author></entry></feed>'
        ).encode("utf-8")

        def fake_get(url: str, timeout: int = 30) -> bytes:
            if "api/query" in url:
                return xml
            if url.endswith("2501.00001v1.pdf"):
                return b"%PDF-1.4\n%cn arxiv pdf\n"
            if url.endswith("2501.00002v1.pdf"):
                return b"<html>not a pdf</html>"
            raise AssertionError(f"Unexpected URL: {url}")

        dl = self.root / "cn_arxiv"
        self.assertTrue(CN_ARXIV_KEYWORDS)
        with mock.patch("src.ingest._http_get", side_effect=fake_get):
            res = ingest_cn_arxiv(self.store, dl, delay_sec=0, max_results=2)
        self.assertEqual((res["received"], res["added"], res["failed"], res["skipped_no_pdf"]), (2, 1, 1, 1))
        self.assertEqual((self.store.has_article("arxiv_2501.00001"), self.store.has_article("arxiv_2501.00002")), (True, False))
        with self.store.transaction() as conn:
            row = dict(conn.execute("SELECT * FROM articles WHERE article_id='arxiv_2501.00001'").fetchone())
        self.assertEqual((row["source_kind"], row["region"], row["source_type"], row["priority_weight"]),
                         ("cn_arxiv", "cn", "cn_academic", 1.8))
        self.assertFalse(any(dl.glob("*_abstract.txt")))
    def _doc(self, text: str, name: str = "openalex_W1_abstract.txt", fmt: str = "txt") -> ParsedDocument:
        return ParsedDocument(Path(name), "sha", [text], fmt, False)
    def test_parser_low_signal_gate(self) -> None:
        short = "Title: Demo\nURL: https://example.com/a/b\n\nAbstract:\nThis short abstract mentions stock markets only."
        low, reason = is_low_signal_document(self._doc(short))
        self.assertTrue(low)
        self.assertTrue(reason)
        for text in ("Abstract:\nx = mean(y)\n", "Abstract:\n该因子 Rank IC 为 0.05\n"):
            self.assertEqual(is_low_signal_document(self._doc(text)), (False, ""))
        self.assertEqual(is_low_signal_document(self._doc(short, "paper.pdf", "pdf")), (False, ""))
    def test_parser_cn_broker_page_scoring(self) -> None:
        cover = ("免责声明：本报告仅供客户参考，不构成投资建议。"
                 "分析师声明：本报告观点仅代表分析师本人。"
                 "法律声明：未经许可不得复制或转载，本公司保留所有权利。")
        body = ("因子构建：以过去20日收益率构造动量因子，计算公式为 rank(close) / mean(volume)。"
                "回测显示 Rank IC = 0.08，多空年化收益18.5%，夏普比率1.6。")
        self.assertGreater(score_page_signal(body, 2, 2), score_page_signal(cover, 1, 2))


if __name__ == "__main__":
    unittest.main()
