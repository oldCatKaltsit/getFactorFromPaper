import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

from src.db import StateStore
from src.runner import FactorMiningRunner, load_config
from src.llm_client import MockLLMClient
from src.scheduler import Scheduler, exclusive, sources
from src.ingest import ingest_arxiv
from src.crossref import ingest_bibtex
from src import PACKAGE_ROOT


class ScheduledTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = StateStore(self.root / "state.sqlite")
        self.addCleanup(self.db.close)
        self.cfg = load_config(PACKAGE_ROOT / "config.example.json")
        self.options = dict(
            self.cfg["scheduler"],
            report_hour=0,
            report_index=False,
            cn_sources_enabled=False,
            cn_academic_enabled=False,
            cn_arxiv_enabled=False,
            scout_workers=15,
            search_workers=15,
        )
        self.client = MockLLMClient(latency_ms=1)
        self.runner = FactorMiningRunner(store=self.db, config=self.cfg, client=self.client,
                                         cache_dir=self.root/"cache", output_dir=self.root/"out",
                                         max_workers=3)
        self.inbox = self.root/"inbox"
        self.inbox.mkdir()
        self.job = Scheduler(self.runner, self.root, self.options, True, self.inbox)

    def paper(self, name="sample"):
        folder = self.inbox/"hibor"
        folder.mkdir(exist_ok=True)
        (folder/(name+".txt")).write_text(name + " Factor construction: momentum. IC 0.05. " * 40)

    def test_queue_export_and_report(self):
        self.paper()
        result = self.job.cycle(5)
        self.assertEqual(result["queue"], {"DONE": 1})
        self.assertEqual(result["materials"], {"inbox_hibor/local_text": 1})
        self.assertTrue((self.root/"out"/"factors_meta.csv").exists())
        self.assertEqual(len(list(self.root.glob("daily-*.md"))), 1)
        self.job.cycle(5)
        self.assertEqual(self.client._counter, 1)

    def test_zero_calls_when_budget_tight(self):
        self.paper()
        self.options["daily_rmb"] = 0.00001
        self.assertEqual(self.job.cycle(5)["phase"], "daily_pause")
        self.options["daily_rmb"] = 2
        self.runner.budget["max_cost_rmb"] = 0.00001
        self.assertEqual(self.job.cycle(5)["phase"], "budget_pause")
        self.assertEqual(self.client._counter, 0)
        self.assertEqual(self.db.article_status_counts(), {"READY": 1})

    def test_retry_bound(self):
        self.paper()
        with patch.object(self.client, "chat", side_effect=ValueError("bad input")) as chat:
            for _ in range(6):
                self.job.cycle(1)
            self.assertEqual(chat.call_count, 4)
        self.assertEqual(self.db.article_status_counts(), {"FAILED":1})

    @patch("src.scheduler.time.sleep")
    @patch("src.scheduler.ingest_crossref", return_value={"added":0})
    @patch("src.scheduler.ingest_arxiv", return_value={"received":50})
    def test_restart_and_pagination(self, search, other, sleep):
        self.options["domestic_ratio"] = 0.9
        self.job.offline = False
        self.cfg["ingest"]["arxiv_keywords"] = ["alpha"]
        self.job.cycle(1)
        new = Scheduler(self.runner, self.root, self.options, False, self.inbox)
        new.cycle(1)
        self.assertEqual(search.call_count, 2)
        new.state["next_search"] = 0
        new.cycle(1)
        self.assertEqual(search.call_args.kwargs["start"], 50)
        self.assertEqual(other.call_count, 1)

    @patch("src.scheduler.ingest_crossref", return_value={"added":0})
    @patch("src.scheduler.ingest_arxiv", side_effect=HTTPError("x",429,"",{},None))
    def test_rate_limit_does_not_block_inbox(self, search, other):
        self.options["domestic_ratio"] = 0.9
        self.job.offline = False
        self.paper()
        result = self.job.cycle(1)
        self.assertEqual(result["errors"]["latest"], "HTTPError429")
        self.assertEqual(result["queue"], {"DONE":1})
        other.assert_called_once()
        self.job.cycle(1)
        search.assert_called_once()

    def test_scholar_bib(self):
        (self.inbox/"citation.bib").write_text("@article{ref,\n title={Asset pricing},\n year={2025}\n}")
        record = {"DOI":"10.1234/test", "title":["Asset pricing"], "abstract":"stock returns " * 30}
        data = json.dumps({"message":{"items":[record]}}).encode()
        with patch("src.crossref.time.sleep"), patch("src.crossref._http_get", return_value=data) as fetch:
            for _ in range(2):
                ingest_bibtex(self.db, self.root, self.inbox)
            fetch.assert_called_once()
        self.assertEqual(sources(self.db), {"crossref_abstract/abstract":1})

    def test_arxiv_fallback_and_idempotence(self):
        feed = b'<feed xmlns="http://www.w3.org/2005/Atom"><entry><id>https://arxiv.org/abs/2601.12345v1</id><summary>factor</summary></entry></feed>'
        with patch("src.ingest._http_get", side_effect=[feed, TimeoutError(), feed, b"%PDF-1.4\n%ok\n", feed]) as fetch:
            ingest_arxiv(self.db, self.root, categories=["q-fin.ST"], keywords=["alpha"], delay_sec=0)
            self.assertEqual(sources(self.db), {"arxiv/abstract": 1})
            # Second run upgrades UNVERIFIED abstract to full-text PDF; third run is idempotent.
            ingest_arxiv(self.db, self.root, categories=["q-fin.ST"], keywords=["alpha"], delay_sec=0)
            self.assertEqual(sources(self.db), {"arxiv/pdf": 1})
            ingest_arxiv(self.db, self.root, categories=["q-fin.ST"], keywords=["alpha"], delay_sec=0)
            self.assertEqual(fetch.call_count, 5)

    def test_singleton(self):
        with exclusive(self.root):
            with self.assertRaises(RuntimeError), exclusive(self.root):
                pass
        with exclusive(self.root):
            pass

    def test_report_filter_no_unapproved_download(self):
        from src.reports_feed import refresh
        data = ("| [多因子](https://pdf.dfcfw.com/pdf/H3_AP123_1.pdf?123.pdf) | A | A |\n"
                "| [高股息](https://pdf.dfcfw.com/pdf/H3_AP456_1.pdf) | B | B |\n"
                "| [金融工程](https://example.org/report.pdf) | B | C |\n").encode()
        with patch("src.reports_feed.read", return_value=data) as read:
            result = refresh(self.db, self.root, self.options)
            read.assert_called_once()
            self.assertEqual((result["matched"],result["review"],result["added"]), (1,1,0))
        self.options["report_downloads"] = 1
        with patch("src.reports_feed.read", side_effect=[data,b"%PDF-1.4",data]) as read:
            for _ in range(2):
                refresh(self.db, self.root, self.options)
            self.assertEqual(read.call_count,3)
            self.assertEqual(sources(self.db), {"eastmoney_report/pdf":1})

    def test_dsh_stdin_and_readonly(self):
        from src.dsh_client import DshClient
        with patch("src.dsh_client.shutil.which",return_value="dsh"), patch("subprocess.Popen") as popen:
            popen.return_value.communicate.return_value = (b'{"factors":[]}',None)
            popen.return_value.returncode = 0
            res = DshClient().chat("system","document")
            self.assertEqual(res.status, "ok")
            self.assertEqual(popen.call_args.kwargs["env"]["DSH_PERMISSION_MODE"],"read-only")
            self.assertNotIn("document",popen.call_args.args[0])
            self.assertIn(b"document",popen.return_value.communicate.call_args.args[0])

    def test_reopen_budget_and_rollover(self):
        self.paper()
        self.job.cycle(5)
        self.options["daily_tokens"] = 1
        self.assertEqual(self.job.cycle(5)["phase"], "daily_pause")
        with self.db.transaction() as conn:
            conn.execute("UPDATE telemetry SET created_at='2020-02-01T00:00:00+00:00'")
        self.assertEqual(self.job.cycle(5)["phase"], "idle")
        self.runner.budget["max_total_tokens"] = 1
        self.assertEqual(self.job.cycle(5)["phase"], "budget_pause")
