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


class TestPublishPagesSnapshotAndSettings(unittest.TestCase):
    def test_publish_uses_gh_pages_plumbing_and_falls_back_to_proxy(self) -> None:
        from unittest.mock import patch
        import subprocess
        from src.pages_snapshot import DEFAULT_PAGES_BRANCH, publish_pages_snapshot

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            db_path = root / "runs" / "state.sqlite"
            db_path.parent.mkdir(parents=True, exist_ok=True)
            (root / "docs").mkdir(parents=True, exist_ok=True)
            (root / "docs" / "index.html").write_text("<html>ok</html>", encoding="utf-8")
            with StateStore(db_path) as store:
                store.upsert_article(
                    article_id="a1", work_id="W1", source_kind="cn_industry",
                    title="A股量价因子", url="https://arxiv.org/abs/2501.00001",
                    status="DONE", region="cn", source_type="industry_quant", priority_weight=3.8,
                )

            calls: list[list[str]] = []

            def fake_git(_repo, args, timeout_sec=45, input_text=None):
                calls.append(list(args))
                if args[:1] == ["fetch"]:
                    return subprocess.CompletedProcess(args, 128, stdout="", stderr="not found")
                if "-c" in args and "fetch" in args:
                    return subprocess.CompletedProcess(args, 128, stdout="", stderr="not found")
                if args[:1] == ["rev-parse"]:
                    return subprocess.CompletedProcess(args, 1, stdout="", stderr="")
                if args[:2] == ["hash-object", "-w"]:
                    return subprocess.CompletedProcess(args, 0, stdout="1" * 40 + "\n", stderr="")
                if args[:1] == ["mktree"]:
                    return subprocess.CompletedProcess(args, 0, stdout="2" * 40 + "\n", stderr="")
                if args[:1] == ["commit-tree"]:
                    return subprocess.CompletedProcess(args, 0, stdout="3" * 40 + "\n", stderr="")
                if args[:1] == ["push"]:
                    return subprocess.CompletedProcess(args, 128, stdout="", stderr="connect failed")
                if "-c" in args and "push" in args:
                    return subprocess.CompletedProcess(args, 0, stdout="ok\n", stderr="")
                if args[:1] == ["update-ref"]:
                    return subprocess.CompletedProcess(args, 0, stdout="", stderr="")
                return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

            with patch("src.pages_snapshot._run_git", side_effect=fake_git), \
                 patch("src.pages_snapshot._local_proxy_available", return_value=True):
                res = publish_pages_snapshot(db_path, root, push=True)

            self.assertEqual(res["sync_status"], "pushed")
            self.assertTrue(res["pushed"])
            self.assertEqual(res["branch"], DEFAULT_PAGES_BRANCH)
            self.assertFalse(any(c[:1] in (["checkout"], ["commit"], ["add"]) for c in calls))
            proxy_pushes = [c for c in calls if "-c" in c and "push" in c]
            self.assertTrue(proxy_pushes)
            self.assertIn(f"{'3' * 40}:refs/heads/{DEFAULT_PAGES_BRANCH}", proxy_pushes[0])

    def test_publish_refuses_protected_code_branches_and_invalid_refs(self) -> None:
        from src.pages_snapshot import publish_pages_snapshot

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            db_path = root / "state.sqlite"
            StateStore(db_path).close()

            for forbidden in ("main", "MAIN", "master"):
                res = publish_pages_snapshot(db_path, root, push=True, branch=forbidden)
                self.assertEqual(res["sync_status"], "protected_branch")
                self.assertFalse(res["pushed"])

            res3 = publish_pages_snapshot(db_path, root, push=True, branch="+gh-pages")
            self.assertEqual(res3["sync_status"], "invalid_ref")

    def test_publish_skips_commit_when_semantically_unchanged(self) -> None:
        from unittest.mock import patch
        import subprocess
        from src.pages_snapshot import export_pages_snapshot, publish_pages_snapshot

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            db_path = root / "state.sqlite"
            StateStore(db_path).close()
            (root / "docs").mkdir(parents=True, exist_ok=True)
            (root / "docs" / "index.html").write_text("<html>dash</html>", encoding="utf-8")

            export_pages_snapshot(db_path, root / "docs" / "data")
            snap_obj = json.loads((root / "docs" / "data" / "snapshot.json").read_text(encoding="utf-8"))
            snap_obj["generated_at"] = "2020-01-01T00:00:00+00:00"
            prev_snap_text = json.dumps(snap_obj, ensure_ascii=False)
            prev_csv_text = (root / "docs" / "data" / "factors_meta.csv").read_text(encoding="utf-8-sig")

            calls: list[list[str]] = []

            def fake_git(_repo, args, timeout_sec=45, input_text=None):
                calls.append(list(args))
                if args[:1] == ["fetch"]:
                    return subprocess.CompletedProcess(args, 0, stdout="", stderr="")
                if args[:1] == ["rev-parse"]:
                    return subprocess.CompletedProcess(args, 0, stdout="a" * 40 + "\n", stderr="")
                if args[:1] == ["show"]:
                    target = args[1]
                    if target.endswith(":data/snapshot.json"):
                        return subprocess.CompletedProcess(args, 0, stdout=prev_snap_text, stderr="")
                    if target.endswith(":data/factors_meta.csv"):
                        return subprocess.CompletedProcess(args, 0, stdout=prev_csv_text, stderr="")
                    if target.endswith(":index.html"):
                        return subprocess.CompletedProcess(args, 0, stdout="<html>dash</html>", stderr="")
                return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

            with patch("src.pages_snapshot._run_git", side_effect=fake_git):
                res = publish_pages_snapshot(db_path, root, push=True)
            self.assertEqual(res["sync_status"], "unchanged")
            self.assertFalse(any(c[:1] == ["commit-tree"] for c in calls))

    def test_web_ui_saves_pages_auto_push_settings(self) -> None:
        from src import PACKAGE_ROOT
        from src.web_ui import save_safe_settings

        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "config.json"
            example = PACKAGE_ROOT / "config.example.json"
            saved = save_safe_settings(cfg_path, example, {
                "scheduler": {"pages_auto_push": True, "pages_push_interval_min": 45},
            })
            self.assertTrue(saved["scheduler"]["pages_auto_push"])
            self.assertEqual(saved["scheduler"]["pages_push_interval_min"], 45)
            with self.assertRaises(ValueError):
                save_safe_settings(cfg_path, example, {"scheduler": {"pages_push_interval_min": 1}})

    def test_publish_real_git_tree_has_no_cr_in_filenames(self) -> None:
        import subprocess
        from src.pages_snapshot import publish_pages_snapshot

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            remote = base / "remote.git"
            repo = base / "repo"
            repo.mkdir()
            subprocess.run(["git", "init", "--bare", str(remote)], check=True, capture_output=True)
            subprocess.run(["git", "init", "-b", "main", str(repo)], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "Tester"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@localhost"], check=True)
            subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", str(remote)], check=True)
            (repo / "docs").mkdir()
            (repo / "docs" / "index.html").write_text("<html>ok</html>\n", encoding="utf-8")
            db_path = repo / "runs" / "state.sqlite"
            db_path.parent.mkdir()
            StateStore(db_path).close()

            res = publish_pages_snapshot(db_path, repo, push=True, branch="gh-pages")
            self.assertEqual(res["sync_status"], "pushed", res)
            ls = subprocess.run(
                ["git", "-C", str(remote), "ls-tree", "-r", "--name-only", "gh-pages"],
                check=True,
                capture_output=True,
            )
            names = ls.stdout.decode("utf-8").splitlines()
            self.assertEqual(
                sorted(names),
                [".nojekyll", "data/factors_meta.csv", "data/snapshot.json", "index.html"],
            )
            self.assertTrue(all("\r" not in n for n in names))


if __name__ == "__main__":
    unittest.main()
