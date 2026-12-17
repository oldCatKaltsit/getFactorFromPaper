import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src import PACKAGE_ROOT
from src.db import StateStore
from src.dsh_client import DshClient
from src.dsh_usage import lookup_usage
from src.hooks import hook_verify_evidence
from src.llm_client import LLMResponse
from src.parser import ParsedDocument, select_high_signal_pages, parse_document
from src.runner import FactorMiningRunner, load_config
from src.scheduler import Scheduler

try:
    from compression import zstd
except ImportError:
    import zstandard as zstd


class DshOcr(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = StateStore(self.root / "state.sqlite")
        self.addCleanup(self.store.close)
        self.cfg = load_config(PACKAGE_ROOT / "config.example.json")
        with patch("src.dsh_client.shutil.which", return_value="dsh"):
            self.client = DshClient()
        self.client.home = self.root
        self.runner = FactorMiningRunner(store=self.store, config=self.cfg, client=self.client,
                                         cache_dir=self.root/"cache", output_dir=self.root/"out",
                                         max_workers=1)
        inbox = self.root/"inbox"
        inbox.mkdir()
        (inbox/"test.txt").write_text("Factor construction momentum. " * 20)
        self.job = Scheduler(self.runner, self.root, self.cfg["scheduler"], True, inbox)

    def session(self, leaf, usage, name="session-1"):
        path = self.root/"sessions"/("--C-tmp-"+leaf+"--")/name/"session.v4.jsonl.zstd"
        path.parent.mkdir(parents=True)
        with zstd.open(path, "wb") as f:
            for seq, counters in usage:
                event = {"type":"assistant/message", "seq":seq,
                         "data":{"usage":counters, "stream":[{"chunk":{"usage":counters}}]}}
                f.write((json.dumps(event)+"\n").encode())

    def test_measured_tokens(self):
        counters = dict(inputTokens=5964, outputTokens=7668, totalTokens=13632)
        self.session("other", [(1, counters)])
        with patch("src.dsh_client.subprocess.Popen") as popen:
            def reply(*args, **kwargs):
                self.session(popen.call_args.kwargs["cwd"].name, [(14,counters),(14,counters)])
                return b'{"factors":[]}', b''
            popen.return_value.communicate.side_effect = reply
            popen.return_value.returncode = 0
            status = self.job.cycle(1)
        self.assertEqual(status["spend"]["dsh_tokens"],13632)
        row, = self.store.list_telemetry()
        self.assertEqual(row["session_id"],"session-1")
        self.assertEqual(row["usage_source"],"dsh_session")
        self.assertEqual(row["total_tokens"],13632)
        self.assertEqual(row["cost_rmb"],0.034932)

    def test_cache_and_ambiguity(self):
        counters = dict(inputTokens=11, outputTokens=3, cacheReadTokens=5, totalTokens=19)
        self.session("test", [(1,counters),(2,dict(counters,totalTokens=14))])
        self.assertEqual(lookup_usage(self.root,"test",1)[:3],(27,10,6))
        self.session("test",[(1,counters)],"session-2")
        self.assertIsNone(lookup_usage(self.root,"test",1))
        self.session("broken",[(1,dict(counters,totalTokens=99))])
        self.assertIsNone(lookup_usage(self.root,"broken",1))

    def test_missing_credentials(self):
        with patch("src.dsh_client.subprocess.Popen") as popen:
            popen.return_value.communicate.return_value = (b'',b'MISSING_CREDENTIAL private')
            popen.return_value.returncode = 1
            status = self.job.cycle(1)
        self.assertEqual(status["pause_reason"],"missing_credential")
        self.assertTrue((self.root/"STOP").is_file())
        self.assertEqual(status["queue"],{"READY":1})
        self.assertEqual(status["spend"]["tokens"],0)
        self.assertEqual(self.store.fetch_pending_articles(1)[0]["retry_count"],0)
        self.assertNotIn("private",str(self.store.list_telemetry()))

    def test_unavailable_stops_additional_calls(self):
        reply = LLMResponse('{"factors":[]}',0,0,0,0,"dsh-headless",usage_source="unavailable")
        with patch.object(self.client,"chat",return_value=reply):
            status = self.job.cycle(1)
        self.assertEqual(status["pause_reason"],"usage_unavailable")
        self.assertEqual(status["spend"]["unavailable"],1)
        self.assertTrue((self.root/"STOP").exists())

    def test_scanned_pdf_and_old_cache(self):
        f = self.root/"scan.pdf"
        f.write_bytes(b"fixture")
        with patch("src.parser._extract_pdf_pages",return_value=[""]) as extract:
            with patch("src.parser.read_images",return_value={}):
                self.assertTrue(parse_document(f,self.root).ocr_needed)
            with patch("src.parser.read_images",return_value={1:"Alpha = x/y"}):
                doc = parse_document(f,self.root)
            self.assertEqual(extract.call_count,1)
        self.assertFalse(doc.ocr_needed)
        self.assertIn("Alpha = x/y", select_high_signal_pages(doc)[1])

    def test_ocr_gate(self):
        formula = "alpha = correlation(a,b,12)"
        doc = ParsedDocument(self.root/"sample.pdf", "sample", ["native text "*900,"caption"],"pdf",
                             False,{2:formula})
        pages, text = select_high_signal_pages(doc,max_chars=800)
        self.assertIn(2,pages)
        self.assertIn(formula,text)
        self.assertLessEqual(len(text),800)
        cand = dict(name_en="sample",definition_page=2,definition_quote=formula,formula_expr="close")
        self.assertFalse(hook_verify_evidence(cand,doc).verified)
        native = dict(cand,definition_page=1,definition_quote="native text")
        self.assertTrue(hook_verify_evidence(native,doc).verified)
        self.assertFalse(hook_verify_evidence(dict(native,evidence_source="ocr"),doc).verified)
        reply = LLMResponse(json.dumps({"factors":[cand]}),1,0,1,0,"mock",usage_source="mock")
        with patch("src.runner.parse_document",return_value=doc), patch.object(self.client,"chat",return_value=reply):
            self.job.cycle(1)
        self.assertEqual(self.store.list_all_factors(),[])
        self.assertEqual(self.store.list_all_blocked()[0]["error_code"],"E_OCR_REVIEW")
