"""Deterministic offline tests for Stage 1 search saturation, pacing, and cooldowns."""
from __future__ import annotations

import sys
import tempfile
import threading
import time
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest import mock
from urllib.error import HTTPError

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src import PACKAGE_ROOT, cn_academic, reports_feed
from src.cn_academic import (
    is_openalex_cooling_down,
    reset_rate_limit_cooldown,
    upgrade_unverified_articles,
)
from src.db import StateStore, sha256_bytes
from src.llm_client import MockLLMClient
from src.runner import FactorMiningRunner, load_config
from src.scheduler import Scheduler, build_scout_ids

EXAMPLE_CONFIG = PACKAGE_ROOT / "config.example.json"


class _CooldownCase(unittest.TestCase):
    def setUp(self) -> None:
        reset_rate_limit_cooldown()

    def tearDown(self) -> None:
        reset_rate_limit_cooldown()


class _NoopActivity:
    """Avoid filesystem contention while benchmarking scheduler saturation."""

    def set_live(self, *args, **kwargs):
        return None

    def clear_live(self, *args, **kwargs):
        return None

    def clear_prefix(self, *args, **kwargs):
        return None

    def record_event(self, *args, **kwargs):
        return None


def _make_scheduler(root: Path, store: StateStore, workers: int, overrides: dict | None = None):
    cfg = load_config(EXAMPLE_CONFIG)
    settings = dict(
        cfg["scheduler"],
        scout_workers=workers,
        search_workers=workers,
        agent_workers=workers,
    )
    if overrides:
        settings.update(overrides)
    runner = FactorMiningRunner(
        store=store,
        config=cfg,
        client=MockLLMClient(latency_ms=1),
        cache_dir=root / "cache",
        output_dir=root / "out",
        max_workers=workers,
    )
    inbox = root / "inbox"
    inbox.mkdir(parents=True, exist_ok=True)
    sched = Scheduler(runner, root, settings, offline=False, inbox=inbox)
    sched.activity = _NoopActivity()
    return runner, sched


class TestBalancedScoutIds(_CooldownCase):
    def test_30_and_50_workers_are_balanced_and_unique(self) -> None:
        for workers in (30, 50):
            with self.subTest(workers=workers):
                ids = build_scout_ids(workers, domestic_ratio=0.9)
                self.assertEqual(len(ids), workers)
                self.assertEqual(len(set(ids)), workers)
                self.assertTrue(all(item.startswith("scout-") for item in ids))
                academic = [sid for sid in ids if sid.startswith("scout-cn_academic")]
                self.assertGreaterEqual(len(academic), 1)
                self.assertLessEqual(len(academic), 3)


class TestPerHostPacing(_CooldownCase):
    def test_different_hosts_do_not_serialize_behind_sleep(self) -> None:
        saved = dict(reports_feed._NEXT_READ)

        def restore() -> None:
            reports_feed._NEXT_READ.clear()
            reports_feed._NEXT_READ.update(saved)

        self.addCleanup(restore)
        reports_feed._NEXT_READ.clear()

        hosts = [
            ("https://reportapi.eastmoney.com/report/jg", 0.25),
            ("https://pdf.dfcfw.com/pdf/H3_AP2026010101_1.pdf", 0.06),
            ("https://stock.finance.sina.com.cn/stock/go.php/vReport_List/kind/strategy/index.phtml", 0.25),
        ]
        sleeps: list[float] = []
        lock_free: list[bool] = []

        def fake_sleep(seconds: float) -> None:
            sleeps.append(round(seconds, 6))
            acquired = reports_feed._READ_LOCK.acquire(timeout=0.05)
            lock_free.append(acquired)
            if acquired:
                reports_feed._READ_LOCK.release()

        with mock.patch("src.reports_feed.time.monotonic", return_value=1000.0), \
                mock.patch("src.reports_feed.time.sleep", side_effect=fake_sleep):
            # First request per host has an empty slot and must not sleep.
            for url, _ in hosts:
                reports_feed._pace_site(url)
            self.assertEqual(sleeps, [])
            self.assertEqual(
                {site: round(slot, 3) for site, slot in reports_feed._NEXT_READ.items()},
                {"eastmoney_api": 1000.25, "dfcfw_pdf": 1000.06, "sina": 1000.25},
            )

            # Each host sleeps only its own interval; the shared lock is not
            # held while sleeping, so hosts cannot serialize behind each other.
            for url, _ in hosts:
                reports_feed._pace_site(url)

        self.assertEqual(sleeps, [interval for _, interval in hosts])
        self.assertEqual(lock_free, [True, True, True])


class TestOpenAlexProgressiveCooldown(_CooldownCase):
    def test_progressive_cooldown_and_clean_reset(self) -> None:
        saved_next = dict(cn_academic._NEXT_REQUEST)

        def restore_next() -> None:
            cn_academic._NEXT_REQUEST.clear()
            cn_academic._NEXT_REQUEST.update(saved_next)

        self.addCleanup(restore_next)
        cn_academic._NEXT_REQUEST.clear()

        clock = [1000.0]
        url = "https://api.openalex.org/works?filter=test"

        def raise_429(*args, **kwargs):
            raise HTTPError(url, 429, "Too Many Requests", {}, None)

        def fetch_at(now: float) -> float:
            clock[0] = now
            with self.assertRaises(HTTPError):
                cn_academic._fetch(url, 1024)
            return round(cn_academic._RATE_LIMITED_UNTIL - now, 6)

        with mock.patch("src.cn_academic.time.monotonic", side_effect=lambda: clock[0]), \
                mock.patch("src.cn_academic.time.sleep"), \
                mock.patch("src.cn_academic.urllib.request.urlopen", side_effect=raise_429):
            durations = [fetch_at(1000.0)]
            self.assertTrue(is_openalex_cooling_down())
            clock[0] = 1029.0
            self.assertTrue(is_openalex_cooling_down())
            clock[0] = 1030.0
            self.assertFalse(is_openalex_cooling_down())

            durations.append(fetch_at(1030.0))
            clock[0] = 1119.0
            self.assertTrue(is_openalex_cooling_down())
            clock[0] = 1120.0
            self.assertFalse(is_openalex_cooling_down())

            durations.append(fetch_at(1120.0))
            clock[0] = 1359.0
            self.assertTrue(is_openalex_cooling_down())
            clock[0] = 1360.0
            self.assertFalse(is_openalex_cooling_down())

            durations.append(fetch_at(1360.0))
            clock[0] = 1599.0
            self.assertTrue(is_openalex_cooling_down())

            self.assertEqual(durations, [30.0, 90.0, 240.0, 240.0])
            self.assertTrue(all(b >= a for a, b in zip(durations, durations[1:])))
            self.assertLessEqual(max(durations), 240.0)

            reset_rate_limit_cooldown()
            self.assertFalse(is_openalex_cooling_down())
            # Reset also clears the consecutive counter, so the next 429 starts at 30s again.
            self.assertEqual(fetch_at(1601.0), 30.0)


class TestUpgradeUnverifiedArticles(_CooldownCase):
    def setUp(self) -> None:
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = StateStore(self.root / "state.sqlite")
        self.addCleanup(self.store.close)
        saved = dict(cn_academic._UPGRADE_TRIED)

        def restore() -> None:
            cn_academic._UPGRADE_TRIED.clear()
            cn_academic._UPGRADE_TRIED.update(saved)

        self.addCleanup(restore)
        cn_academic._UPGRADE_TRIED.clear()

    def test_arxiv_upgrade_saves_pdf_and_second_call_skips(self) -> None:
        aid = "arxiv_2501.00001"
        abstract_path = self.root / "abstracts" / f"{aid}_abstract.txt"
        abstract_path.parent.mkdir(parents=True)
        abstract_path.write_text(
            "Title: A-share Momentum Factor Study\nURL: https://arxiv.org/abs/2501.00001\n\n"
            "Abstract:\nWe test a momentum factor on A-share stocks.\n",
            encoding="utf-8",
        )
        self.store.upsert_article(
            aid,
            "arXiv:2501.00001",
            "arxiv",
            "A-share Momentum Factor Study",
            local_path=str(abstract_path),
            sha256=sha256_bytes(abstract_path.read_bytes()),
            status="UNVERIFIED",
            region="overseas",
            source_type="academic_paper",
            priority_weight=0.6,
            dedup_by_title=False,
        )

        pdf_bytes = b"%PDF-1.4\n%mock upgraded pdf\n"
        download_dir = self.root / "upgrades"
        urls: list[str] = []

        def fake_fetch(url: str, limit: int) -> bytes:
            urls.append(url)
            if url == "https://arxiv.org/pdf/2501.00001.pdf":
                return pdf_bytes
            raise AssertionError(f"Unexpected fetch URL: {url}")

        with mock.patch("src.cn_academic._fetch", side_effect=fake_fetch):
            first = upgrade_unverified_articles(self.store, download_dir, limit=8)

        self.assertEqual(first, {"checked": 1, "upgraded": 1, "skipped": 0, "failed": 0})
        self.assertEqual(urls, ["https://arxiv.org/pdf/2501.00001.pdf"])
        pdf_path = download_dir / f"{aid}.pdf"
        self.assertTrue(pdf_path.is_file())
        self.assertEqual(pdf_path.read_bytes(), pdf_bytes)
        with self.store.transaction() as conn:
            row = dict(conn.execute(
                "SELECT status, local_path, sha256 FROM articles WHERE article_id = ?", (aid,)
            ).fetchone())
        self.assertEqual(row["status"], "READY")
        self.assertEqual(row["local_path"], str(pdf_path))
        self.assertEqual(row["sha256"], sha256_bytes(pdf_bytes))
        self.assertIn(aid, cn_academic._UPGRADE_TRIED)

        with mock.patch("src.cn_academic._fetch", side_effect=fake_fetch) as second_fetch:
            second = upgrade_unverified_articles(self.store, download_dir, limit=8)
        self.assertEqual(second, {"checked": 0, "upgraded": 0, "skipped": 0, "failed": 0})
        second_fetch.assert_not_called()

        with self.store.transaction() as conn:
            status = conn.execute(
                "SELECT status FROM articles WHERE article_id = ?", (aid,)
            ).fetchone()[0]
        self.assertEqual(status, "READY")


class TestSearchSaturationBenchmark(_CooldownCase):
    @staticmethod
    def _seed_unverified(store: StateStore) -> None:
        for index in range(8):
            store.upsert_article(
                f"bench_unverified_{index}",
                f"arXiv:2501.00{index:03d}",
                "arxiv",
                f"Benchmark unverified factor paper {index}",
                status="UNVERIFIED",
                region="overseas",
                source_type="academic_paper",
                priority_weight=0.6,
                dedup_by_title=False,
            )
        with store.transaction() as conn:
            conn.execute(
                "UPDATE articles SET created_at = ? WHERE article_id LIKE 'bench_unverified_%'",
                ("2020-01-01T00:00:00+00:00",),
            )

    @staticmethod
    def _delayed(result: dict, delay: float):
        def fake(*args, **kwargs):
            time.sleep(delay)
            return dict(result)
        return fake

    def test_30_and_50_workers_saturate_with_openalex_429(self) -> None:
        for workers in (30, 50):
            with self.subTest(workers=workers), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                store = StateStore(root / "state.sqlite")
                try:
                    self._seed_unverified(store)
                    runner, sched = _make_scheduler(
                        root,
                        store,
                        workers,
                        dict(
                            report_downloads=15,
                            max_backlog=300,
                            domestic_ratio=0.9,
                            overseas_burst_cap=2,
                            search_results=20,
                            history_pages=1,
                            report_index=True,
                            eastmoney_api_enabled=True,
                            sina_reports_enabled=True,
                            cn_sources_enabled=True,
                            cn_academic_enabled=True,
                            cn_arxiv_enabled=True,
                            cn_academic_require_pdf=True,
                            crossref_results=20,
                            catalog=False,
                        ),
                    )
                    self.assertEqual(sched._effective_scouts, workers)

                    patches = [
                        ("src.scheduler.ingest_inbox", self._delayed({"added": 0, "skipped": 0}, 0.075)),
                        ("src.scheduler.ingest_bibtex", self._delayed({}, 0.08)),
                        ("src.scheduler.ingest_cn_industry_sources", self._delayed(
                            {"added": 0, "matched": 0, "skipped": 0, "failed": 0, "errors": {}}, 0.082
                        )),
                        ("src.scheduler.refresh", self._delayed(
                            {"indexed": 0, "matched": 0, "review": 0, "added": 0, "failed": 0}, 0.078
                        )),
                        ("src.reports_feed.ingest_eastmoney_api", self._delayed(
                            {"received": 0, "matched": 0, "added": 0, "skipped": 0, "failed": 0,
                             "page": 1, "qtype": 2}, 0.08
                        )),
                        ("src.reports_feed.ingest_sina_reports", self._delayed(
                            {"received": 0, "matched": 0, "added": 0, "skipped": 0, "failed": 0, "page": 1},
                            0.084
                        )),
                        ("src.ingest.ingest_cn_arxiv", self._delayed(
                            {"added": 0, "downloaded": 0, "skipped": 0, "failed": 0, "received": 0},
                            0.083
                        )),
                        ("src.cn_academic.ingest_citation_snowball", self._delayed(
                            {"checked": 0, "added": 0, "skipped": 0}, 0.08
                        )),
                        ("src.scheduler.ingest_arxiv", self._delayed(
                            {"added": 0, "downloaded": 0, "skipped": 0, "fallback_abstract": 0, "received": 0},
                            0.08
                        )),
                        ("src.scheduler.ingest_crossref", self._delayed({"added": 0}, 0.08)),
                        ("src.cn_academic.upgrade_unverified_articles", self._delayed(
                            {"checked": 0, "upgraded": 0, "skipped": 0, "failed": 0}, 0.08
                        )),
                    ]

                    def academic_429(*args, **kwargs):
                        time.sleep(0.08)
                        raise HTTPError(
                            "https://api.openalex.org/works", 429, "Too Many Requests", {}, None
                        )

                    stop = threading.Event()
                    samples: list[tuple[float, int]] = []
                    sampler_done = threading.Event()
                    t0 = time.monotonic()
                    deadline = t0 + 1.5

                    def sampler() -> None:
                        while not sampler_done.is_set() and time.monotonic() <= deadline:
                            samples.append((time.monotonic(), sched.scout_active))
                            time.sleep(0.02)

                    sampler_thread = threading.Thread(target=sampler, daemon=True)
                    sampler_thread.start()
                    with ExitStack() as stack:
                        for target, effect in patches:
                            stack.enter_context(mock.patch(target, side_effect=effect))
                        cn_mock = stack.enter_context(
                            mock.patch("src.cn_academic.ingest_cn_academic", side_effect=academic_429)
                        )
                        sched._produce(stop, deadline)
                    sampler_done.set()
                    sampler_thread.join(timeout=1.0)
                    self.assertFalse(sampler_thread.is_alive())

                    self.assertNotIn("producer", sched.errors)
                    self.assertGreaterEqual(cn_mock.call_count, 1)
                    self.assertTrue(any("429" in str(value) for value in sched.errors.values()))
                    self.assertTrue(samples, f"no samples for workers={workers}")

                    peak = max(active for _, active in samples)
                    steady = [active for ts, active in samples if ts - t0 >= 0.3]
                    self.assertTrue(steady, f"no steady-state samples for workers={workers}")
                    mean_utilization = sum(steady) / (len(steady) * workers)
                    self.assertLessEqual(peak, workers)
                    self.assertGreaterEqual(
                        peak,
                        workers - 1,
                        f"peak={peak} for workers={workers}, samples={samples}",
                    )
                    self.assertGreaterEqual(
                        mean_utilization,
                        0.90,
                        f"mean_utilization={mean_utilization:.3f}, min={min(steady)}, "
                        f"workers={workers}, steady_samples={len(steady)}",
                    )
                finally:
                    store.close()


class TestStrategyAStarvationRelief(_CooldownCase):
    def setUp(self) -> None:
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = StateStore(self.root / "state.sqlite")
        self.addCleanup(self.store.close)

    def _seed_overseas_done(self, count: int = 3) -> None:
        for index in range(count):
            self.store.upsert_article(
                f"overseas_seed_{index}",
                f"arXiv:2401.0000{index}",
                "arxiv",
                f"Overseas seed factor paper {index}",
                status="DONE",
                region="overseas",
                source_type="academic_paper",
                priority_weight=0.6,
                dedup_by_title=False,
            )

    def _seed_old_pending(self, count: int, start: int) -> None:
        for index in range(start, start + count):
            self.store.upsert_article(
                f"queue_seed_{index}",
                f"10.9999/queue.{index}",
                "cn_openalex",
                f"Old pending queue factor paper {index}",
                status="READY",
                region="cn",
                source_type="cn_academic",
                priority_weight=1.6,
                dedup_by_title=False,
            )
        with self.store.transaction() as conn:
            conn.execute(
                "UPDATE articles SET created_at = ? WHERE article_id LIKE 'queue_seed_%'",
                ("2020-01-01T00:00:00+00:00",),
            )

    def test_relief_refills_until_pending_recovers_then_gate_restores(self) -> None:
        self._seed_overseas_done(3)
        today = self.store.region_stats()["today"]
        self.assertEqual(today["cn"], 0)
        self.assertGreaterEqual(today["overseas"], 2)

        runner, sched = _make_scheduler(
            self.root,
            self.store,
            8,
            dict(
                domestic_ratio=0.9,
                overseas_burst_cap=2,
                max_backlog=300,
                search_results=20,
                history_pages=1,
                report_index=False,
                report_downloads=0,
                eastmoney_api_enabled=False,
                sina_reports_enabled=False,
                cn_sources_enabled=False,
                cn_academic_enabled=False,
                cn_arxiv_enabled=False,
                crossref_results=0,
                catalog=False,
            ),
        )
        sched._dual_engine = True

        def fake_arxiv(*args, **kwargs):
            return {"added": 2, "downloaded": 2, "skipped": 0, "fallback_abstract": 0, "received": 2}

        tasks = sched._scout_tasks(streaming=True, pending=0)
        self.assertFalse(sched.overseas_gate["allow_overseas"])
        self.assertTrue(sched.overseas_gate["starvation_relief"])
        self.assertIn("arxiv", tasks)
        calls: list[dict] = []

        def record_arxiv(*args, **kwargs):
            calls.append(kwargs)
            return fake_arxiv(*args, **kwargs)

        with mock.patch("src.scheduler.ingest_arxiv", side_effect=record_arxiv):
            tasks["arxiv"]()
        self.assertEqual(calls[0]["max_results"], 20)
        self.assertTrue(getattr(calls[0]["on_progress"], "keywords", {}).get("refill", False))

        # Still below the 40-item recovery threshold: relief stays sticky and refill continues.
        self._seed_old_pending(25, 0)
        self.assertEqual(sched._pending(), 25)
        sched._region_refresh = 0.0
        tasks = sched._scout_tasks(streaming=True, pending=25)
        self.assertTrue(sched.overseas_gate["starvation_relief"])
        self.assertIn("arxiv", tasks)
        calls.clear()
        with mock.patch("src.scheduler.ingest_arxiv", side_effect=record_arxiv):
            tasks["arxiv"]()
            sched.progress(refill=True)
        self.assertEqual(calls[0]["max_results"], 20)

        # Queue recovered to 40: relief ends and the normal 9:1 gate (0 CN today) closes overseas.
        self._seed_old_pending(15, 25)
        self.assertEqual(sched._pending(), 40)
        sched._region_refresh = 0.0
        tasks = sched._scout_tasks(streaming=True, pending=40)
        self.assertFalse(sched.overseas_gate["allow_overseas"])
        self.assertFalse(sched.overseas_gate["starvation_relief"])
        self.assertNotIn("arxiv", tasks)

        sched.overseas_gate["starvation_relief"] = True
        with self.assertRaises(InterruptedError):
            sched.progress(refill=True)
        self.assertFalse(sched.overseas_gate["starvation_relief"])


if __name__ == "__main__":
    unittest.main()
