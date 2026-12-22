"""Unit tests for the sanitized static snapshot exporter (src/pages_snapshot.py)."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.db import StateStore
from src.pages_snapshot import (
    assert_no_sensitive_leaks,
    export_pages_snapshot,
    sanitize_public_text,
    sanitize_public_url,
)

SECRET = "sk-LEAKSECRET1234567890"
SECRET_UPPER = "SK-UPPERSECRET12345678"
SYNTH_INTERNAL_IP = "49.235.0.99"
POISON_PATH = r"C:\Users\test\file.pdf"


class TestSanitizePublicText(unittest.TestCase):
    def test_redacts_secrets_ips_and_paths(self) -> None:
        raw = (
            f"key {SECRET} and {SECRET_UPPER} "
            "Authorization: Bearer abcdefghijklmnop123456 "
            "api_key=plainsecret123 "
            '"api_key": "jsonsecret999" '
            f"endpoint https://{SYNTH_INTERNAL_IP}:443/v1 "
            f"ips 192.168.1.10 {SYNTH_INTERNAL_IP} "
            r"win C:\Users\alice\secret.txt and d:\agentWorkSpace\quant "
            "unix /Users/bob/key.pem"
        )
        out = sanitize_public_text(raw)
        for leaked in (
            SECRET, SECRET_UPPER, "abcdefghijklmnop123456", "plainsecret123", "jsonsecret999",
            SYNTH_INTERNAL_IP, "192.168.1.10", "secret.txt",
            "agentWorkSpace", "key.pem",
        ):
            self.assertNotIn(leaked, out)
        for marker in (
            "[REDACTED]", "Bearer [REDACTED]", "[REDACTED_SECRET]",
            "[INTERNAL_ENDPOINT]", "[REDACTED_IP]", "[LOCAL_PATH]",
        ):
            self.assertIn(marker, out)

    def test_preserves_academic_text_and_formulas(self) -> None:
        for keep in ("Section 2.1.3", "ts_rank(close, 20)", "momentum_20d", "risk-adjusted-return-index"):
            self.assertEqual(sanitize_public_text(keep), keep)
        self.assertEqual(sanitize_public_text(""), "")
        self.assertEqual(sanitize_public_text(None), "")


class TestSanitizePublicUrl(unittest.TestCase):
    def test_allows_public_arxiv_url(self) -> None:
        self.assertEqual(
            sanitize_public_url("https://arxiv.org/abs/2501.01234"),
            "https://arxiv.org/abs/2501.01234",
        )

    def test_rejects_unsafe_urls(self) -> None:
        for bad in (
            "javascript:alert(1)",
            "http://127.0.0.1:8765",
            "http://127.1/test",
            f"https://{SYNTH_INTERNAL_IP}/v1",
            "http://localhost/test",
            "https://user:pass@example.com/report",
            "https://example.com/?api_key%3Dsecret123",
            f"https://example.com/?api_key={SECRET}",
            "https://example.com/items/SK-ABCDEFGHIJKLMNOP",
        ):
            with self.subTest(url=bad):
                self.assertEqual(sanitize_public_url(bad), "")


class TestAssertNoSensitiveLeaks(unittest.TestCase):
    def test_raises_on_each_leak(self) -> None:
        payloads = [
            f'{{"key": "{SECRET}"}}',
            f'{{"key": "{SECRET_UPPER}"}}',
            f'{{"ip": "{SYNTH_INTERNAL_IP}"}}',
            '{"ip": "127.0.0.1"}',
            '{"ip": "169.254.169.254"}',
            json.dumps({"path": r"C:\Users\x\y"}),
            json.dumps({"unix": "/home/alice/secret.txt"}),
            '{"api_key": "x"}',
            json.dumps('{"api_key": "x"}'),
        ]
        for payload in payloads:
            with self.subTest(payload=payload):
                with self.assertRaises(ValueError):
                    assert_no_sensitive_leaks(payload)

    def test_passes_on_clean_snapshot_json(self) -> None:
        clean = json.dumps({
            "region": "cn",
            "formula": "ts_rank(close, 20)",
            "url": "https://arxiv.org/abs/2501.01234",
            "note": "Section 2.1.3",
        })
        self.assertIsNone(assert_no_sensitive_leaks(clean))


class TestExportPagesSnapshot(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.db_path = self.tmp / "state.sqlite"

    def _seed(self) -> None:
        with StateStore(self.db_path) as store:
            store.upsert_article(
                article_id="art_cn", work_id="CN:1", source_kind="cn_industry",
                title="A股动量因子研究 Section 2.1.3",
                url="https://arxiv.org/abs/2501.01234",
                local_path=POISON_PATH, status="DONE",
                region="cn", source_type="cn_academic", priority_weight=1.6,
            )
            store.upsert_article(
                article_id="art_ov", work_id="ARXIV:1", source_kind="arxiv",
                title="Overseas momentum factor",
                url=f"https://{SYNTH_INTERNAL_IP}:443/v1/paper?api_key={SECRET}",
                local_path=POISON_PATH, status="DONE",
                region="overseas", source_type="academic_paper", priority_weight=0.6,
            )
            base_meta = {
                "name_cn": "=CMD|' /c calc'!A0", "name_en": "Momentum", "category": r"C:\Users\test\cat",
                "subcategory": "动量", "frequency": "日频",
                "formula_expr": "ts_rank(close, 20)", "trust_tier": "B",
            }
            poison_reason = f"api_key={SECRET} {SYNTH_INTERNAL_IP} {POISON_PATH}"
            meta_cn = dict(
                base_meta,
                definition=f"Secret {SECRET} on {SYNTH_INTERNAL_IP}",
                calc_logic=f"Read {POISON_PATH} then ts_rank(close, 20)",
                data_source="Wind", coverage="A股", history_start="2010-01",
            )
            self.assertTrue(store.insert_factor(
                factor_id="F_CN_1", canonical_hash="hash_cn_1",
                article_id="art_cn", work_id="CN:1", meta=meta_cn,
                ir={"source_article": {"page_ref": "p1"}},
                evidence_verified=True, color_reason=poison_reason,
                team_impact_score=8.0,
            ))
            self.assertTrue(store.insert_factor(
                factor_id="F_OV_1", canonical_hash="hash_ov_1",
                article_id="art_ov", work_id="ARXIV:1",
                meta=dict(base_meta, definition="Overseas factor"),
                ir={}, evidence_verified=False, team_impact_score=5.0,
            ))

    def test_export_end_to_end(self) -> None:
        self._seed()
        out_dir = self.tmp / "docs" / "data"
        result = export_pages_snapshot(self.db_path, out_dir)

        json_path = out_dir / "snapshot.json"
        csv_path = out_dir / "factors_meta.csv"
        nojekyll = out_dir.parent / ".nojekyll"
        for path in (json_path, csv_path, nojekyll):
            self.assertTrue(path.is_file(), str(path))
        self.assertEqual(result["leak_check"], "PASS")
        self.assertEqual(result["factors_total"], 2)

        snapshot = json.loads(json_path.read_text(encoding="utf-8"))
        self.assertEqual(snapshot["summary"]["factors_total"], 2)
        self.assertEqual(snapshot["region_stats"]["articles"]["cn"], 1)
        self.assertEqual(snapshot["region_stats"]["articles"]["overseas"], 1)
        self.assertEqual(snapshot["region_stats"]["factors"]["cn"], 1)
        self.assertEqual(snapshot["region_stats"]["factors"]["overseas"], 1)
        self.assertEqual(snapshot["region_stats"]["factors"]["total"], 2)

        json_text = json_path.read_text(encoding="utf-8")
        csv_text = csv_path.read_text(encoding="utf-8")
        for text in (json_text, csv_text):
            for poison in (SECRET, "49.235.", "Users", "file.pdf", "api_key="):
                self.assertNotIn(poison, text)
        self.assertIn("[REDACTED]", json_text)
        self.assertIn("[LOCAL_PATH]", json_text)
        self.assertIn("https://arxiv.org/abs/2501.01234", json_text)
        self.assertTrue(csv_text.startswith("\ufeff"))
        self.assertIn("factor_id", csv_text)
        self.assertIn("status_color", csv_text)
        # CSV formula injection neutralized
        self.assertIn("'=CMD|", csv_text)
        # Dict key path sanitized in category_counts
        self.assertNotIn(r"C:\Users\test\cat", snapshot["category_counts"])
        self.assertIn("[LOCAL_PATH]", snapshot["category_counts"])


if __name__ == "__main__":
    unittest.main()
