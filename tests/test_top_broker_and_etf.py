"""Offline checks for broker ranking, ETF discovery and limited download slots."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from bs4 import BeautifulSoup

from src import REGISTRY_DIR, cn_sources, reports_feed, source_policy
from src.db import StateStore
from src.source_policy import article_fields, classify_article_source, lookup_broker_tier


class BrokerPolicyTests(unittest.TestCase):
    def test_registry_and_aliases(self):
        data = json.loads((REGISTRY_DIR / "top_brokers.json").read_text(encoding="utf-8"))
        self.assertIn("中低频", data["huanian_positioning"]["style"])
        for tier, boost, names in (
            ("tier1", 0.8, "兴业证券 长江证券 申万宏源 国信证券 招商证券 国盛证券"),
            ("tier2", 0.4, "广发证券 华泰证券 开源证券 中信建投 国泰海通 天风证券 中金公司"),
        ):
            self.assertCountEqual([row["name"] for row in data[tier]], names.split())
            for row in data[tier]:
                for name in [row["name"], *row["aliases"]]:
                    self.assertEqual(lookup_broker_tier(name), (tier, boost), name)
        self.assertEqual(lookup_broker_tier("申万宏源证券研究所"), ("tier1", 0.8))
        for name in ("国泰君安证券", "海通证券", "中金证券"):
            self.assertEqual(lookup_broker_tier(name), ("tier2", 0.4))
        for name in ("", "普通证券", "招商银行", "开源模型", "长江电力"):
            self.assertEqual(lookup_broker_tier(name), (None, 0.0))
        self.assertEqual(source_policy.report_broker_tier("", "开源：量化框架实战"), (None, 0.0))
        self.assertEqual(source_policy.report_broker_tier("", "招商：银行股估值"), (None, 0.0))

    def test_missing_registry_is_cached_and_neutral(self):
        load = source_policy._load_top_brokers
        load.cache_clear()
        self.addCleanup(load.cache_clear)
        with patch.object(Path, "read_text", side_effect=FileNotFoundError) as read:
            for _ in range(2):
                self.assertEqual(lookup_broker_tier("兴业证券"), (None, 0.0))
            read.assert_called_once()

    def test_weight_and_title_fallback(self):
        title = "中证A500指数增强与量价多因子选股"
        for org, weight, tag in [
            ("兴业证券", 4.8, "新财富Tier1金工"), ("申万宏源", 4.8, "新财富Tier1金工"),
            ("华泰证券", 4.4, "头部Tier2金工"), ("开源证券", 4.4, "头部Tier2金工"),
            ("普通证券", 4.0, None),
        ]:
            result = classify_article_source("eastmoney_report", title, org)
            self.assertEqual(result["priority_weight"], weight, org)
            if tag:
                self.assertIn(tag, result["tags"])
        args = ("sina_report", "【申万金工】" + title)
        self.assertEqual(article_fields(*args), {
            "region": "cn", "source_type": "broker_research", "priority_weight": 4.8,
        })
        self.assertEqual(article_fields(*args, "开源证券")["priority_weight"], 4.4)
        for topic in ("指数增强", "量化多头", "市场中性"):
            self.assertEqual(article_fields("eastmoney_report", topic)["priority_weight"], 4.0)
        for word in ("高频", "微结构", "做市"):
            self.assertEqual(article_fields("sina_report", word + title, "兴业证券")["priority_weight"], 4.4)

    def test_etf_topics_and_noise(self):
        for topic in ("ETF轮动", "行业ETF", "主题ETF", "宽基ETF", "Smart Beta", "smartbeta",
                      "ETF资金流", "ETF申赎", "折溢价", "ETF择时", "大类资产配置", "中证A500", "A500"):
            with self.subTest(topic=topic):
                self.assertTrue(reports_feed._matches(topic + "深度研究", {}))
                self.assertRegex(topic, reports_feed._QUANT)
                self.assertRegex(topic, cn_sources.TOPIC)
                self.assertEqual(article_fields("sina_report", topic)["priority_weight"], 4.0)
        for title in ("宏观周报：大类资产配置", "原油商品期货择时", "市场日报：A500",
                      "市场周报：行业ETF", "ETF资金流周报", "研报摘要：Smart Beta",
                      "高频ETF轮动", "ETF折溢价微结构", "宽基ETF做市",
                      "A500行情播报", "ETF资金流追踪", "High-frequency ETF arbitrage"):
            self.assertFalse(reports_feed._matches(title, {"report_keywords": ["ETF"]}), title)

    def test_industry_links(self):
        keep = ["华年投资", "华年基金", "宽基ETF", "Smart Beta", "中证A500"]
        titles = keep + ["高频ETF轮动", "宽基ETF微结构", "行业ETF做市", "华年投资招聘"]
        soup = BeautifulSoup("".join(f'<a href="/news/{i}.html">{t}</a>' for i, t in enumerate(titles)),
                             "html.parser")
        links = cn_sources._links(soup, "https://www.howbuy.com/news/")
        self.assertEqual([title for title, _ in links], keep)


class BrokerFeedTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.store = StateStore(self.folder / "state.sqlite")
        self.addCleanup(self.store.close)

    def test_archive_and_dequeue_by_dynamic_weight(self):
        for i, org in enumerate(("普通证券", "华泰证券", "兴业证券")):
            reports_feed._archive_report(
                self.store, self.folder, f"eastmoney_AP{i}", f"AP{i}", "eastmoney_report",
                "ETF轮动", org, "", "", b"%PDF-1.4")
        rows = self.store.fetch_pending_articles()
        self.assertEqual([(r["institution"], r["priority_weight"]) for r in rows],
                         [("兴业证券", 4.8), ("华泰证券", 4.4), ("普通证券", 4.0)])
        for row in rows:
            self.assertEqual((row["region"], row["source_type"]), ("cn", "broker_research"))

    def test_eastmoney_one_slot(self):
        rows = [
            {"title": "金融工程多因子选股", "orgSName": "普通证券", "infoCode": "AP1"},
            {"title": "ETF择时", "orgSName": "开源证券", "infoCode": "AP2"},
            {"title": "盈利预期与估值", "orgSName": "国信证券", "infoCode": "AP3"},
            {"title": "金融工程深度专题：ETF轮动", "orgSName": "兴业证券", "infoCode": "AP4"},
        ]
        with patch.object(reports_feed, "_report_read",
                          side_effect=[json.dumps({"data": rows}).encode(), b"%PDF-1.4"]) as read:
            result = reports_feed.ingest_eastmoney_api(self.store, self.folder, {}, qtype=1, max_downloads=1)
        self.assertEqual((result["matched"], result["added"]), (4, 1))
        self.assertEqual(read.call_args.args[0], "https://pdf.dfcfw.com/pdf/H3_AP4_1.pdf")
        self.assertTrue(self.store.has_article("eastmoney_AP4"))

    def test_weekly_index_one_slot(self):
        data = ("| [多因子](https://pdf.dfcfw.com/pdf/H3_AP1_1.pdf) | A | 普通证券 |\n"
                "| [宽基ETF](https://pdf.dfcfw.com/pdf/H3_AP2_1.pdf) | B | 长江证券 |\n").encode()
        with patch.object(reports_feed, "read", side_effect=[data, b"%PDF-1.4"]):
            result = reports_feed.refresh(self.store, self.folder, {"report_downloads": 1})
        self.assertEqual((result["matched"], result["added"]), (2, 1))
        self.assertTrue(self.store.has_article("eastmoney_AP2"))

    def test_sina_one_slot(self):
        listing = "".join(
            f'<tr><td><a href="/vReport_Show/kind/strategy/rptid/{i}/index.phtml">{title}</a></td>'
            f'<td>{org}</td></tr>'
            for i, title, org in [(1, "多因子选股", "普通证券"), (2, "行业ETF", "申万宏源证券")]
        )
        detail = '<div class="blk_container">' + "ETF轮动分层回测与因子构建。" * 20 + "</div>"
        with patch.object(reports_feed, "_report_read",
                          side_effect=[s.encode("gb18030") for s in (listing, detail)]):
            result = reports_feed.ingest_sina_reports(self.store, self.folder, {}, max_articles=1)
        self.assertEqual((result["matched"], result["added"]), (2, 1))
        self.assertTrue(self.store.has_article("sina_2"))

    def test_placeholder_single_page_pdf_rejected_and_multi_page_accepted(self):
        import pymupdf as fitz

        def make_pdf(pages):
            doc = fitz.open()
            for text in pages:
                page = doc.new_page()
                page.insert_text((72, 72), text)
            data = doc.tobytes()
            doc.close()
            return data

        one_page = make_pdf(["Cover page only"])
        two_page_ok = make_pdf(["Factor research cover", "Section 1: Alpha factor formula and IC results."])
        rows = [
            {"title": "金融工程深度专题：ETF轮动", "orgSName": "兴业证券", "infoCode": "AP10"},
            {"title": "多因子选股深度研究", "orgSName": "华泰证券", "infoCode": "AP11"},
        ]
        with patch.object(reports_feed, "_report_read",
                          side_effect=[json.dumps({"data": rows}).encode(), one_page, two_page_ok]):
            result = reports_feed.ingest_eastmoney_api(self.store, self.folder, {}, qtype=1, max_downloads=2)
        self.assertEqual((result["failed"], result["added"]), (1, 1))
        self.assertFalse(self.store.has_article("eastmoney_AP10"))
        self.assertTrue(self.store.has_article("eastmoney_AP11"))

    def test_sina_lastest_feed_preserves_link_kind(self):
        listing = (
            '<tr><td><a href="/vReport_Show/kind/industry/rptid/88/index.phtml">行业ETF轮动深度专题</a></td>'
            '<td>兴业证券</td></tr>'
        )
        detail = '<div class="blk_container">' + "行业ETF轮动因子构建与分层回测结果。" * 20 + "</div>"
        with patch.object(reports_feed, "_report_read",
                          side_effect=[s.encode("gb18030") for s in (listing, detail)]) as read:
            result = reports_feed.ingest_sina_reports(self.store, self.folder, {}, max_articles=1, kind="lastest")
        self.assertEqual((result["kind"], result["added"]), ("lastest", 1))
        self.assertIn("kind/lastest/index.phtml", read.call_args_list[0].args[0])
        self.assertIn("kind/industry/rptid/88/index.phtml", read.call_args_list[1].args[0])
        self.assertTrue(self.store.has_article("sina_88"))
