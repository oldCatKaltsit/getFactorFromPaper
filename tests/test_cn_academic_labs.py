import json
import tempfile
import unittest
from collections import Counter
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from scripts import build_cn_academic_labs as builder
from src import PACKAGE_ROOT, cn_academic
from src.db import StateStore
from src.runner import load_config
from src.scheduler import Scheduler


SCHOOL = "I20231570"
AUTHOR = "A5100377951"
PEERS = ("A5000879438", "A5049366822")


def work(number, year, *peers, title=None):
    def authorship(aid, iid):
        return {
            "author": {"id": f"https://openalex.org/{aid}", "display_name": f"Author {aid}"},
            "institutions": [{"id": f"https://openalex.org/{iid}", "country_code": "CN"}],
        }

    return {
        "id": f"https://openalex.org/W{number}",
        "title": title or f"A-share factor model for stock returns in China {number}",
        "publication_year": year,
        "abstract_inverted_index": {"Asset": [0], "pricing": [1], "in": [2], "China": [3]},
        "authorships": [authorship(aid, SCHOOL) for aid in (AUTHOR, *peers)]
                       + [authorship("A5076770079", "I137867983")],
    }


class RegistryTests(unittest.TestCase):
    def test_checked_in_evidence(self):
        path = PACKAGE_ROOT / "registry/cn_academic_labs.json"
        registry = json.loads(path.read_text(encoding="utf-8"))
        meta, labs = registry["metadata"], registry["labs"]
        date.fromisoformat(meta["generated_at"])
        self.assertEqual(set(meta["schools"]), set(builder.SCHOOLS))
        self.assertEqual(labs, cn_academic.load_cn_academic_labs())
        self.assertTrue(labs)
        self.assertEqual(len(labs), len({lab["author_id"] for lab in labs}))
        for lab in labs:
            self.assertRegex(lab["author_id"], r"^A[0-9]+$")
            self.assertTrue(lab["author_name"])
            self.assertEqual(builder.SCHOOLS[lab["institution_id"]], lab["institution_name"])
            self.assertGreaterEqual(lab["works_count"], max(2, meta["min_works"]))
            self.assertTrue(len(lab["active_years"]) >= 2 or len(lab["relay_coauthors"]) >= 2)
            self.assertTrue(lab["sample_titles"])
            self.assertEqual(len(lab["sample_titles"]), len(lab["sample_work_ids"]))
            for wid in lab["sample_work_ids"]:
                self.assertRegex(wid, r"^W[0-9]+$")
            self.assertGreaterEqual(lab["priority_weight"], 2.0)

    def test_selection_years_local_affiliations_duplicates_and_noise(self):
        works = [
            work(1, 2021), work(1, 2022), work(2, 2022), work(3, 2018),
            work(4, 2023, title=work(2, 2022)["title"].upper() + "!"),
            work(5, 2024, title="Clinical genetics and stock returns"),
            work(6, 2024, title="Corporate bond factor model"),
            work(7, 2024, title="Stock returns in China")
            | {"abstract_inverted_index": {"cancer": [0]}},
        ]
        labs = builder.select_labs(works, SCHOOL, 2019, 2026, 2)
        self.assertEqual([lab["author_id"] for lab in labs], [AUTHOR])
        self.assertEqual(labs[0]["works_count"], 2)
        self.assertEqual(labs[0]["active_years"], [2021, 2022])
        self.assertEqual(labs[0]["relay_coauthors"], [])
        self.assertFalse(builder.select_labs(works, SCHOOL, 2019, 2026, 3))

    def test_same_year_requires_distinct_local_teams(self):
        stable = [work(1, 2024, *PEERS), work(2, 2024, *PEERS)]
        self.assertFalse(builder.select_labs(stable, SCHOOL, 2019, 2026, 2))
        changing = [work(1, 2024, PEERS[0]), work(2, 2024, PEERS[1])]
        labs = builder.select_labs(changing, SCHOOL, 2019, 2026, 2)
        self.assertEqual(len(labs), 1)
        self.assertEqual({peer["author_id"] for peer in labs[0]["relay_coauthors"]}, set(PEERS))

    def test_funding_acknowledgements_do_not_establish_market(self):
        works = [work(i, 2020 + i, title=f"Factor model in European stock markets {i}") for i in (1, 2)]
        for item in works:
            item["abstract_inverted_index"] = {"Study.": [0], "Funding:": [1], "China": [2]}
        self.assertEqual(builder.select_labs(works, SCHOOL, 2019, 2026, 2), [])

    def test_query_filters_and_independent_author_verification(self):
        response = json.dumps({"results": [work(1, 2021), work(2, 2023)]}).encode()
        wrong_year = json.dumps({"results": [{
            "id": AUTHOR, "display_name": "Author",
            "affiliations": [{"institution": {"id": SCHOOL}, "years": [2017]}],
        }]}).encode()
        with patch.object(builder, "SCHOOLS", {SCHOOL: "北京大学"}), \
                patch.object(builder, "_fetch", side_effect=[response, wrong_year]) as fetch, \
                patch("sys.stderr"):
            registry = builder.build_registry(2019, 2, 100)
        self.assertEqual(registry["labs"], [])
        self.assertEqual(registry["metadata"]["unverified_author_ids"], [AUTHOR])
        query = parse_qs(urlsplit(fetch.call_args_list[0].args[0]).query)
        self.assertNotIn("search", query)
        self.assertIn("mailto", query)
        for term in (cn_academic.CN_SUBFIELDS, "title_and_abstract.search:",
                     f"authorships.institutions.id:{SCHOOL}", "publication_year:2019-"):
            self.assertIn(term, query["filter"][0])
        self.assertIn("/authors?", fetch.call_args_list[1].args[0])

    def test_dry_run_does_not_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "labs.json"
            args = ["build_cn_academic_labs.py", "--dry-run", "--output", str(path)]
            with patch("sys.argv", args), patch("sys.stdout"), patch("sys.stderr"), \
                    patch.object(builder, "build_registry", return_value={"labs": []}) as build:
                builder.main()
            build.assert_called_once_with(2019, 2, 100)
            self.assertFalse(path.exists())


class WatchlistTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = StateStore(self.root / "state.sqlite")
        self.addCleanup(self.store.close)

    def test_ingest_by_author(self):
        items = [work(1, 2024), work(2, 2023, title="Cancer patients and stock returns"),
                 work(3, 2023, title="Corporate governance in China"),
                 work(4, 2024, title="Cryptocurrency and stock returns"),
                 work(5, 2024, title="Active Trading in ETFs: High-Frequency Algorithmic Trading")]
        progress = Mock()
        with patch.object(cn_academic, "_query", return_value={"results": items}) as query:
            result = cn_academic.ingest_cn_lab_watchlist(
                self.store, self.root, lab={"author_id": AUTHOR}, page=2,
                download_pdf=False, on_progress=progress,
            )
        query.assert_called_once_with(filter=f"authorships.author.id:{AUTHOR},has_abstract:true",
                                      sort="publication_date:desc", page=2, **{"per-page": 15})
        self.assertEqual(progress.call_count, len(items) + 1)
        self.assertEqual((result["added"], result["skipped"]), (1, 4))
        with self.store.transaction() as db:
            rows = db.execute("SELECT region, source_type, priority_weight FROM articles").fetchall()
        self.assertEqual(list(map(tuple, rows)), [("cn", "cn_academic", 2.2)])

    def test_missing_or_invalid_registry_never_queries(self):
        path = self.root / "missing.json"
        with patch.object(cn_academic, "_query") as query:
            self.assertEqual(cn_academic.load_cn_academic_labs(path), [])
            result = cn_academic.ingest_cn_lab_watchlist(self.store, self.root, labs_path=path)
            self.assertEqual(result["added"], 0)
            with self.assertRaises(ValueError):
                cn_academic.ingest_cn_lab_watchlist(self.store, self.root, lab={"author_id": "bad,id"})
            query.assert_not_called()

    def test_load_watchlist_and_require_pdf(self):
        path = self.root / "labs.json"
        path.write_text(json.dumps({"labs": [{"author_id": AUTHOR}]}), encoding="utf-8")
        with patch.object(cn_academic, "_query", return_value={"results": [work(1, 2023)]}) as query, \
                patch.object(cn_academic, "_oa_pdf", return_value=None):
            result = cn_academic.ingest_cn_lab_watchlist(self.store, self.root, labs_path=path, require_pdf=True)
        self.assertIn("open_access.is_oa:true", query.call_args.kwargs["filter"])
        self.assertEqual(result["author_id"], AUTHOR)
        self.assertEqual((result["added"], result["skipped_no_pdf"]), (0, 1))
        self.assertFalse(self.store.has_article("openalex_W1"))

    def test_keyword_search_is_scoped(self):
        with patch.object(cn_academic, "_query", return_value={"results": []}) as query:
            cn_academic.ingest_cn_academic(self.store, self.root, keyword="stock selection")
        self.assertNotIn("search", query.call_args.kwargs)
        self.assertIn(cn_academic.CN_SUBFIELDS, query.call_args.kwargs["filter"])
        self.assertIn("title_and_abstract.search:stock selection", query.call_args.kwargs["filter"])

    def test_scheduler_rotation_switches_and_openalex_limits(self):
        cfg = load_config(PACKAGE_ROOT / "config.example.json")
        settings = dict(cfg["scheduler"], cn_academic_enabled=True, cn_academic_require_pdf=True)
        runner = SimpleNamespace(config=cfg, store=self.store, max_workers=2)
        job = Scheduler(runner, self.root, settings)
        labs = [{"author_id": AUTHOR}, {"author_id": PEERS[0]}]
        name = "cn_lab_watchlist"
        with patch.object(cn_academic, "load_cn_academic_labs", return_value=labs) as load, \
                patch.object(cn_academic, "ingest_cn_lab_watchlist", return_value={"added": 0}) as ingest:
            task = job._scout_tasks(pending=0)[name]
            task()
            self.assertEqual(job.state["cn_lab_idx"], 1)
            job._scout_tasks(streaming=True, pending=0)[name](agent="scout-test")
            self.assertEqual(job.state["cn_lab_idx"], 0)
            self.assertEqual([call.kwargs["lab"] for call in ingest.call_args_list], labs)
            self.assertTrue(ingest.call_args.kwargs["require_pdf"])
            counts = Counter(cn_academic=1, cn_journal=1)
            self.assertIsNone(job._claim_next_scout_shard("slot", {name: task}, counts, {}, {}))
            with patch.object(cn_academic, "is_openalex_cooling_down", return_value=True):
                self.assertIsNone(job._claim_next_scout_shard("slot", {name: task}, Counter(), {}, {}))
            settings["cn_lab_watchlist_enabled"] = False
            self.assertNotIn(name, job._scout_tasks(pending=0))
            settings.update(cn_lab_watchlist_enabled=True, cn_academic_enabled=False)
            self.assertNotIn(name, job._scout_tasks(pending=0))
            settings["cn_academic_enabled"] = True
            load.return_value = []
            self.assertNotIn(name, job._scout_tasks(pending=0))


if __name__ == "__main__":
    unittest.main()
