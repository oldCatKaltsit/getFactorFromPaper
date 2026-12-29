import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from src import PACKAGE_ROOT, cn_academic
from src.db import StateStore
from src.runner import load_config
from src.scheduler import Scheduler, build_scout_ids


class DomesticOnlyTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = StateStore(self.root / "state.sqlite")
        self.addCleanup(self.store.close)
        config = load_config(PACKAGE_ROOT / "config.example.json")
        self.settings = config["scheduler"]
        runner = SimpleNamespace(config=config, store=self.store, max_workers=2)
        self.job = Scheduler(runner, self.root, self.settings, inbox=self.root / "inbox")

    def test_defaults_and_scout_ids(self):
        self.assertEqual(self.settings["domestic_ratio"], 1.0)
        self.assertIs(self.settings["cn_arxiv_enabled"], True)
        for ratio in (0.99, 1.0):
            for workers in (1, 30, 50):
                ids = build_scout_ids(workers, ratio)
                self.assertEqual(len(ids), workers)
                self.assertFalse(any(s.startswith(("scout-arxiv", "scout-crossref-")) for s in ids))

    def test_no_overseas_even_when_starved(self):
        for ratio in (0.99, 1.0):
            self.settings["domestic_ratio"] = ratio
            for streaming in (False, True):
                with self.subTest(ratio=ratio, streaming=streaming):
                    self.job.overseas_gate["starvation_relief"] = True
                    tasks = self.job._scout_tasks(streaming=streaming, pending=0)
                    self.assertIn("cn_arxiv", tasks)
                    self.assertNotIn("arxiv", tasks)
                    self.assertNotIn("scholar_bib", tasks)
                    self.assertFalse(any(name.startswith("crossref") for name in tasks))
                    self.assertIs(self.job.overseas_gate["allow_overseas"], False)
                    self.assertIs(self.job.overseas_gate["starvation_relief"], False)
                    with patch("src.scheduler.ingest_inbox"), patch("src.scheduler.ingest_bibtex") as bib:
                        tasks["inbox"]()
                        bib.assert_not_called()
        self.settings["cn_arxiv_enabled"] = False
        self.assertNotIn("cn_arxiv", self.job._scout_tasks(streaming=True, pending=0))

    def test_scheduler_passes_mode_to_snowball_and_upgrades(self):
        for ratio, expected in ((0.9, False), (0.99, True), (1.0, True)):
            self.settings["domestic_ratio"] = ratio
            self.job.state["next_snowball"] = 0
            tasks = self.job._scout_tasks(streaming=True, pending=0)
            with patch.object(cn_academic, "ingest_citation_snowball") as snowball, \
                 patch.object(cn_academic, "upgrade_unverified_articles") as upgrade:
                tasks["cn_snowball"]()
                tasks["unverified"]()
                self.assertIs(snowball.call_args.kwargs["domestic_only"], expected)
                self.assertIs(upgrade.call_args.kwargs["domestic_only"], expected)

    def test_snowball_filters_before_pdf_download(self):
        def work(wid, country):
            return {
                "id": wid,
                "title": f"Stock returns and momentum factors in {country}",
                "abstract_inverted_index": {"Asset": [0], "pricing": [1], "factor": [2], "model": [3]},
                "authorships": [{"institutions": [{"display_name": "University", "country_code": country}]}],
            }

        seed = {"id": "W100", "referenced_works": ["W101", "W102"]}
        domestic, overseas = work("W101", "CN"), work("W102", "US")
        with patch.object(cn_academic, "_seed_ids", return_value=["W100"]), \
             patch.object(cn_academic, "_query", side_effect=[seed, {"results": [overseas, domestic]}]), \
             patch.object(cn_academic, "_oa_pdf", return_value=b"%PDF-1.4") as pdf:
            result = cn_academic.ingest_citation_snowball(
                self.store, self.root, require_pdf=True, domestic_only=True)
        self.assertEqual(result, {"checked": 2, "added": 1, "skipped": 1})
        pdf.assert_called_once_with(domestic)
        with self.store.transaction() as conn:
            rows = conn.execute("SELECT article_id, source_kind, region FROM articles")
            self.assertEqual(list(map(tuple, rows)), [("openalex_W101", "cn_openalex", "cn")])

    def test_upgrade_excludes_historical_overseas_articles(self):
        self.store.upsert_article("abroad", "arXiv:2501.00001", "arxiv", "Global stocks",
                                  status="UNVERIFIED", region="overseas")
        self.store.upsert_article("domestic", "arXiv:2501.00002", "cn_arxiv", "A-share momentum",
                                  status="UNVERIFIED", region="cn")
        with patch.object(cn_academic, "_UPGRADE_TRIED", {}), \
             patch.object(cn_academic, "_fetch", return_value=b"%PDF-1.4") as fetch:
            result = cn_academic.upgrade_unverified_articles(self.store, self.root, domestic_only=True)
            self.assertEqual(result, {"checked": 1, "upgraded": 1, "skipped": 0, "failed": 0})
            fetch.assert_called_once_with("https://arxiv.org/pdf/2501.00002.pdf", 25_000_000)
            self.assertEqual(cn_academic._upgrade_candidates(self.store, 8), [("abroad", "arXiv:2501.00001")])
        with self.store.transaction() as conn:
            statuses = dict(conn.execute("SELECT article_id, status FROM articles"))
            self.assertEqual(statuses, {"domestic": "READY", "abroad": "UNVERIFIED"})

    def test_report_dry_streak_leapfrogs_and_wraps(self):
        self.settings["report_index"] = True
        self.settings["report_downloads"] = 8
        self.settings["eastmoney_api_enabled"] = True
        self.job.state["em_api_page"] = 10
        tasks = self.job._scout_tasks(streaming=True, pending=0)
        dry_res = {"received": 100, "matched": 0, "added": 0, "skipped": 0, "failed": 0, "page": 1, "qtype": 2}
        with patch("src.reports_feed.ingest_eastmoney_api", return_value=dry_res):
            for _ in range(8):
                tasks["eastmoney_api"]()
        # 10 -> 18 claimed over 8 calls, then leapfrog +25 => 43 and 15s cooldown set
        self.assertEqual(self.job.state["em_api_page"], 43)
        self.assertGreater(self.job._cooldowns.get("eastmoney_api", 0.0), 0.0)
        self.assertEqual(self.job._dry_streaks["em_api_page"], 0)

        # Near depth=600, another dry streak wraps cleanly back to page 1.
        self.job.state["em_api_page"] = 580
        with patch("src.reports_feed.ingest_eastmoney_api", return_value=dry_res):
            for _ in range(8):
                tasks["eastmoney_api"]()
        self.assertEqual(self.job.state["em_api_page"], 1)
