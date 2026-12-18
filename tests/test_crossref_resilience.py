"""Unit tests for Crossref polite pool, concurrency semaphore, and 429/URLError retry."""
from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src import crossref
from src.db import StateStore


class TestCrossrefResilience(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        crossref._CR_NEXT_ALLOWED = 0.0

    def _sample_payload(self, doi: str = "10.1000/test.factor") -> bytes:
        return json.dumps(
            {
                "message": {
                    "items": [
                        {
                            "DOI": doi,
                            "title": ["Cross-Sectional Momentum Factor in Stock Returns"],
                            "abstract": (
                                "We study an alpha factor for equity returns and asset pricing "
                                "using cross-sectional return sorting and Fama-MacBeth regressions "
                                "on stock market data across twenty years of daily observations."
                            ),
                            "published": {"date-parts": [[2026, 12, 1]]},
                        }
                    ]
                }
            }
        ).encode("utf-8")

    def test_retries_429_and_urlerror_and_sends_mailto(self) -> None:
        seen_urls: list[str] = []
        payload = self._sample_payload()
        calls = [0]

        def fake_get(url: str) -> bytes:
            seen_urls.append(url)
            calls[0] += 1
            if calls[0] == 1:
                raise urllib.error.HTTPError(url, 429, "Too Many Requests", {"Retry-After": "1"}, None)
            if calls[0] == 2:
                raise urllib.error.URLError("proxy reset")
            return payload

        with StateStore(self.tmp / "s.sqlite") as store:
            with patch("src.crossref._http_get", side_effect=fake_get), patch("src.crossref.time.sleep"):
                res = crossref.ingest_crossref(store, self.tmp / "cr", "momentum", 10, offset=20)
        self.assertEqual(res["added"], 1)
        self.assertEqual(calls[0], 3)
        self.assertIn("mailto=", seen_urls[0])
        self.assertIn("offset=20", seen_urls[0])

    def test_concurrency_semaphore_caps_inflight_sockets(self) -> None:
        lock = threading.Lock()
        active = [0]
        peak = [0]
        payload = self._sample_payload("10.1000/conc.factor")

        def slow_get(url: str) -> bytes:
            with lock:
                active[0] += 1
                peak[0] = max(peak[0], active[0])
            time.sleep(0.03)
            with lock:
                active[0] -= 1
            return payload

        with patch("src.crossref._http_get", side_effect=slow_get), patch("src.crossref._CR_MIN_INTERVAL_SEC", 0.0):
            threads = [
                threading.Thread(target=crossref._crossref_get, args=(f"https://api.crossref.org/works?q={i}",))
                for i in range(10)
            ]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=5)
        self.assertLessEqual(peak[0], crossref._CR_MAX_INFLIGHT)
        self.assertGreaterEqual(peak[0], 1)

    def test_scheduler_write_thread_safe_under_20_scouts(self) -> None:
        from src.scheduler import write

        target = self.tmp / "status.json"
        errors: list[Exception] = []

        def writer(idx: int) -> None:
            try:
                for step in range(5):
                    write(target, {"scout": idx, "step": step})
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=writer, args=(i,)) for i in range(20)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
        self.assertEqual(errors, [])
        parsed = json.loads(target.read_text(encoding="utf-8"))
        self.assertIn("scout", parsed)
        self.assertEqual(list(self.tmp.glob("*.tmp")), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
