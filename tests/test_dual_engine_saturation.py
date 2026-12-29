"""Deterministic offline tests for Stage 2 dual-engine L1 saturation and coalesced activity flushing."""
from __future__ import annotations

import csv
import itertools
import json
import os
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

from src import PACKAGE_ROOT, activity as activity_module, cn_academic
from src.activity import AgentActivityTracker
from src.db import StateStore
from src.hooks import CSV_COLUMNS, hook_export_outputs
from src.llm_client import MockLLMClient, OpenAICompatClient
from src.runner import FactorMiningRunner, load_config
from src.scheduler import Scheduler
from src.web_ui import ProcessManager, collect_status_snapshot

EXAMPLE_CONFIG = PACKAGE_ROOT / "config.example.json"


FACTOR_TEXT = (
    "Momentum Factor Construction\n"
    "We define the 20-day momentum factor as close / delay(close, 20) - 1.\n"
    "Rank IC = 4.2% and long-short annualized return 8.5%.\n"
    + ("The momentum factor is tested on A-share stock returns. " * 70)
)


class _CooldownCase(unittest.TestCase):
    def setUp(self) -> None:
        cn_academic.reset_rate_limit_cooldown()

    def tearDown(self) -> None:
        cn_academic.reset_rate_limit_cooldown()


class TestCoalescedActivityFlushing(_CooldownCase):
    def setUp(self) -> None:
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.runs_dir = self.root / "runs"

    def test_first_write_coalesces_recent_updates_and_flushes_cleanly(self) -> None:
        tracker = AgentActivityTracker(self.runs_dir, flush_interval=0.20)
        writes: list[Path] = []
        real_atomic = activity_module._atomic_write

        def counting_atomic(path, payload):
            writes.append(Path(path))
            return real_atomic(path, payload)

        # Pin monotonic time so rapid updates are provably within < 0.20s.
        with mock.patch("src.activity._atomic_write", side_effect=counting_atomic), \
                mock.patch("src.activity.time.monotonic", return_value=1000.0):
            tracker.set_live(
                "agent-01",
                role="论文提取",
                action="在读论文",
                stage="stage-0",
                target="Paper A",
                detail="first",
            )
            self.assertTrue(tracker.live_path.is_file())
            self.assertEqual(len(writes), 1)
            first_payload = json.loads(tracker.live_path.read_text(encoding="utf-8"))
            self.assertEqual(first_payload["agents"]["agent-01"]["stage"], "stage-0")

            # Rapid updates land in memory but are coalesced into one flush.
            for index in range(1, 21):
                tracker.set_live(
                    "agent-01",
                    role="论文提取",
                    action="在读论文",
                    stage=f"stage-{index}",
                    target="Paper A",
                    detail=f"update-{index}",
                )
            self.assertEqual(len(writes), 1)
            on_disk = json.loads(tracker.live_path.read_text(encoding="utf-8"))
            self.assertEqual(on_disk["agents"]["agent-01"]["stage"], "stage-0")
            self.assertEqual(tracker._live["agent-01"]["stage"], "stage-20")

            # Explicit flush writes the coalesced latest state immediately.
            tracker.flush_live()
            self.assertEqual(len(writes), 2)
            flushed = json.loads(tracker.live_path.read_text(encoding="utf-8"))
            self.assertEqual(flushed["agents"]["agent-01"]["stage"], "stage-20")
            self.assertEqual(list(self.runs_dir.rglob("*.tmp")), [])

            # Prefix cleanup also flushes immediately and only removes matching agents.
            tracker.set_live(
                "scout-local",
                role="联网采集",
                action="在网上找文章",
                stage="inbox",
                target="Local",
            )
            tracker.clear_prefix("agent-")
            cleaned = json.loads(tracker.live_path.read_text(encoding="utf-8"))
            self.assertEqual(set(cleaned["agents"].keys()), {"scout-local"})
            self.assertEqual(list(self.runs_dir.rglob("*.tmp")), [])

            tracker.clear_all()
            empty = json.loads(tracker.live_path.read_text(encoding="utf-8"))
            self.assertEqual(empty["agents"], {})
            self.assertEqual(list(self.runs_dir.rglob("*.tmp")), [])


class TestScaledCompactSemaphoreAndDefaults(_CooldownCase):
    @staticmethod
    def _drain(sem: threading.Semaphore) -> int:
        acquired = 0
        while sem.acquire(blocking=False):
            acquired += 1
            if acquired > 100:
                raise AssertionError("semaphore did not need 100 releases")
        for _ in range(acquired):
            sem.release()
        return acquired

    def setUp(self) -> None:
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = StateStore(self.root / "state.sqlite")
        self.addCleanup(self.store.close)
        self.cfg = load_config(EXAMPLE_CONFIG)

    def test_compact_semaphore_scales_with_max_workers(self) -> None:
        runner = FactorMiningRunner(
            store=self.store,
            config=self.cfg,
            client=MockLLMClient(latency_ms=1),
            cache_dir=self.root / ".cache",
            output_dir=self.root / "out",
            max_workers=50,
        )
        self.assertEqual(runner.max_workers, 50)
        self.assertEqual(self._drain(runner._compact_sem), 25)

        runner.update_max_workers(20)
        self.assertEqual(runner.max_workers, 20)
        self.assertEqual(self._drain(runner._compact_sem), 10)

    def test_openai_compat_client_default_rps_is_50(self) -> None:
        direct = OpenAICompatClient(
            base_url="https://example.invalid/v1",
            model="test-model",
            api_key="test-key",
        )
        self.assertEqual(direct.limiter.rps, 50.0)

        with mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": "mock-env-key"}, clear=False):
            from_example = OpenAICompatClient.from_config(self.cfg)
            self.assertEqual(from_example.limiter.rps, 50.0)
            self.assertEqual(from_example.api_key, "mock-env-key")

            trimmed = {**self.cfg, "concurrency": {
                k: v for k, v in self.cfg.get("concurrency", {}).items()
                if k != "requests_per_second"
            }}
            from_default = OpenAICompatClient.from_config(trimmed)
            self.assertEqual(from_default.limiter.rps, 50.0)


class _LiveArticleProducer:
    """Thread-safe mock channel helper that replenishes READY articles for saturation tests."""

    def __init__(self, store: StateStore, template: Path) -> None:
        self.store = store
        self.template = template
        self._seq = itertools.count(1)
        self._lock = threading.Lock()

    def publish(self, count: int = 1) -> int:
        with self._lock:
            numbers = [next(self._seq) for _ in range(count)]
        for number in numbers:
            article_id = f"live_{number:06d}"
            self.store.upsert_article(
                article_id,
                f"WID-live-{number:06d}",
                "arxiv",
                f"Momentum Factor Construction live {number:06d}",
                local_path=str(self.template),
                status="READY",
                region="cn",
                source_type="academic_paper",
                priority_weight=1.0,
                dedup_by_title=False,
            )
        return count


def _seed_ready_articles(
    store: StateStore,
    template: Path,
    count: int,
    *,
    prefix: str = "seed",
) -> list[str]:
    ids: list[str] = []
    for index in range(count):
        article_id = f"{prefix}_{index:04d}"
        store.upsert_article(
            article_id,
            f"WID-{prefix}-{index:04d}",
            "arxiv",
            f"Momentum Factor Construction {prefix} {index:04d}",
            local_path=str(template),
            status="READY",
            region="cn",
            source_type="academic_paper",
            priority_weight=1.0,
            dedup_by_title=False,
        )
        ids.append(article_id)
    return ids


def _delayed_channel(result: dict, delay: float, producer: _LiveArticleProducer | None = None):
    def fake(*args, **kwargs):
        time.sleep(delay)
        added = producer.publish(1) if producer is not None else 0
        payload = dict(result)
        if "added" in payload:
            payload["added"] = int(payload.get("added") or 0) + added
        return payload
    return fake


class TestDualEngineSaturationBenchmark(_CooldownCase):
    def setUp(self) -> None:
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.template = self.root / "docs" / "factor_template.txt"
        self.template.parent.mkdir(parents=True, exist_ok=True)
        self.template.write_text(FACTOR_TEXT, encoding="utf-8")

    def _run_case(self, scout_workers: int) -> None:
        store = StateStore(self.root / f"state_{scout_workers}.sqlite")
        try:
            _seed_ready_articles(store, self.template, 350, prefix=f"seed{scout_workers}")
            cfg = load_config(EXAMPLE_CONFIG)
            settings = dict(
                cfg["scheduler"],
                search_workers=scout_workers,
                scout_workers=scout_workers,
                agent_workers=50,
                max_backlog=3000,
                report_downloads=8,
                report_index=True,
                continuous_search=False,
                search_results=20,
                history_pages=1,
                crossref_results=20,
                catalog=False,
                pages_auto_push=False,
                domestic_ratio=0.9,
                overseas_burst_cap=2,
            )
            runner = FactorMiningRunner(
                store=store,
                config=cfg,
                client=MockLLMClient(latency_ms=320),
                cache_dir=self.root / f"cache_{scout_workers}",
                output_dir=self.root / f"out_{scout_workers}",
                max_workers=50,
            )
            inbox = self.root / f"inbox_{scout_workers}"
            inbox.mkdir(parents=True, exist_ok=True)
            sched = Scheduler(runner, self.root / f"runs_{scout_workers}", settings,
                              offline=False, inbox=inbox)
            self.assertEqual(sched._effective_scouts, scout_workers)
            self.assertEqual(runner.max_workers, 50)

            producer = _LiveArticleProducer(store, self.template)

            def academic_429(*args, **kwargs):
                time.sleep(0.08)
                raise HTTPError(
                    "https://api.openalex.org/works", 429, "Too Many Requests", {}, None
                )

            patches = [
                ("src.scheduler.ingest_inbox",
                 _delayed_channel({"added": 0, "skipped": 0}, 0.07, producer)),
                ("src.scheduler.ingest_bibtex",
                 _delayed_channel({"added": 0}, 0.07, producer)),
                ("src.scheduler.ingest_cn_industry_sources",
                 _delayed_channel({"added": 0, "matched": 0, "skipped": 0, "failed": 0, "errors": {}},
                                  0.07, producer)),
                ("src.scheduler.refresh",
                 _delayed_channel({"indexed": 0, "matched": 0, "review": 0, "added": 0, "failed": 0},
                                  0.07, producer)),
                ("src.reports_feed.ingest_eastmoney_api",
                 _delayed_channel({"received": 0, "matched": 0, "added": 0, "skipped": 0,
                                   "failed": 0, "page": 1, "qtype": 2}, 0.15, producer)),
                ("src.reports_feed.ingest_sina_reports",
                 _delayed_channel({"received": 0, "matched": 0, "added": 0, "skipped": 0,
                                   "failed": 0, "page": 1}, 0.16, producer)),
                ("src.ingest.ingest_cn_arxiv",
                 _delayed_channel({"added": 0, "downloaded": 0, "skipped": 0, "failed": 0,
                                   "received": 0}, 0.15, producer)),
                ("src.scheduler.ingest_arxiv",
                 _delayed_channel({"added": 0, "downloaded": 0, "skipped": 0,
                                   "fallback_abstract": 0, "received": 0}, 0.16, producer)),
                ("src.scheduler.ingest_crossref",
                 _delayed_channel({"added": 0}, 0.14, producer)),
                ("src.cn_academic.upgrade_unverified_articles",
                 _delayed_channel({"checked": 0, "upgraded": 0, "skipped": 0, "failed": 0},
                                  0.15, producer)),
                ("src.cn_academic.ingest_citation_snowball",
                 _delayed_channel({"checked": 0, "added": 0, "skipped": 0}, 0.15, producer)),
            ]

            t0 = time.monotonic()
            deadline = t0 + 2.0
            run_result: dict = {}

            def run_scheduler() -> None:
                try:
                    run_result["code"] = sched.run_concurrent(
                        limit=50, interval=60, deadline=deadline
                    )
                except BaseException as exc:  # pragma: no cover - failure path
                    run_result["error"] = exc

            samples: list[tuple[float, int, int]] = []
            with ExitStack() as stack:
                for target, effect in patches:
                    stack.enter_context(mock.patch(target, side_effect=effect))
                cn_mock = stack.enter_context(
                    mock.patch("src.cn_academic.ingest_cn_academic", side_effect=academic_429)
                )
                worker_thread = threading.Thread(
                    target=run_scheduler, daemon=True, name=f"scheduler-{scout_workers}"
                )
                worker_thread.start()
                while worker_thread.is_alive():
                    samples.append((
                        time.monotonic(),
                        int(sched.scout_active),
                        len(runner._active_articles),
                    ))
                    worker_thread.join(timeout=0.025)
                worker_thread.join(timeout=10.0)
                self.assertFalse(worker_thread.is_alive())

            self.assertNotIn("error", run_result)
            self.assertEqual(run_result.get("code"), 0)
            self.assertGreaterEqual(cn_mock.call_count, 1)
            self.assertTrue(samples, f"no saturation samples for scouts={scout_workers}")

            peak_scout = max(item[1] for item in samples)
            peak_readers = max(item[2] for item in samples)
            self.assertLessEqual(peak_scout, scout_workers)
            self.assertLessEqual(peak_readers, 50)
            self.assertGreaterEqual(
                peak_scout,
                scout_workers - 1,
                f"peak scout_active={peak_scout}, scouts={scout_workers}",
            )
            self.assertGreaterEqual(
                peak_readers,
                49,
                f"peak active readers={peak_readers}, scouts={scout_workers}",
            )

            steady = [
                item for item in samples
                if t0 + 0.4 <= item[0] <= deadline - 0.2
            ]
            self.assertTrue(steady, f"no steady-state samples for scouts={scout_workers}")
            mean_scout = sum(item[1] for item in steady) / (len(steady) * scout_workers)
            mean_readers = sum(item[2] for item in steady) / (len(steady) * 50)
            # On small cloud VMs (<=4 vCPU, e.g. 2 physical cores sharing ODL), 80-100 Python threads
            # naturally contend on the GIL/CPU scheduler (~80-85% steady utilization vs >=90% on >=8-core hosts).
            min_util = 0.75 if (os.cpu_count() or 1) <= 4 else 0.90
            self.assertGreaterEqual(
                mean_scout,
                min_util,
                f"mean scout utilization={mean_scout:.3f}, scouts={scout_workers}, "
                f"samples={len(steady)}",
            )
            self.assertGreaterEqual(
                mean_readers,
                min_util,
                f"mean reader utilization={mean_readers:.3f}, scouts={scout_workers}, "
                f"samples={len(steady)}",
            )

            with store.transaction() as conn:
                processing = conn.execute(
                    "SELECT COUNT(*) FROM articles WHERE status='PROCESSING'"
                ).fetchone()[0]
            self.assertEqual(processing, 0)
            self.assertTrue((runner.output_dir / "factors_meta.csv").is_file())
        finally:
            store.close()

    def test_dual_engine_30w_plus_50a_saturates(self) -> None:
        self._run_case(30)

    def test_dual_engine_50w_plus_50a_saturates(self) -> None:
        self._run_case(50)


class TestAsyncExportDoesNotBlockRefill(_CooldownCase):
    def setUp(self) -> None:
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.template = self.root / "factor_template.txt"
        self.template.write_text(FACTOR_TEXT, encoding="utf-8")

    def test_slow_export_runs_in_background_and_final_csv_is_consistent(self) -> None:
        store = StateStore(self.root / "state.sqlite")
        self.addCleanup(store.close)
        seed_count = 40
        _seed_ready_articles(store, self.template, seed_count, prefix="exportseed")

        cfg = load_config(EXAMPLE_CONFIG)
        settings = dict(
            cfg["scheduler"],
            search_workers=4,
            scout_workers=4,
            agent_workers=10,
            max_backlog=3000,
            report_index=False,
            report_downloads=0,
            cn_sources_enabled=False,
            cn_academic_enabled=False,
            cn_arxiv_enabled=False,
            sina_reports_enabled=False,
            eastmoney_api_enabled=False,
            crossref_results=0,
            catalog=False,
            pages_auto_push=False,
            continuous_search=False,
        )
        runner = FactorMiningRunner(
            store=store,
            config=cfg,
            client=MockLLMClient(latency_ms=25),
            cache_dir=self.root / ".cache",
            output_dir=self.root / "out",
            max_workers=10,
        )
        folder = self.root / "runs"
        folder.mkdir(parents=True, exist_ok=True)
        inbox = self.root / "inbox"
        inbox.mkdir(parents=True, exist_ok=True)
        sched = Scheduler(runner, folder, settings, offline=True, inbox=inbox)
        self.assertEqual(runner.max_workers, 10)

        calls: list[dict] = []
        real_export = hook_export_outputs

        def slow_export(store_arg, output_dir):
            entry = {
                "start": time.monotonic(),
                "done_at_start": int(store_arg.article_status_counts().get("DONE", 0)),
            }
            time.sleep(0.3)
            result = real_export(store_arg, output_dir)
            entry["end"] = time.monotonic()
            entry["done_at_end"] = int(store_arg.article_status_counts().get("DONE", 0))
            entry["output_dir"] = Path(output_dir)
            calls.append(entry)
            return result

        with mock.patch("src.scheduler.ingest_inbox",
                        side_effect=_delayed_channel({"added": 0, "skipped": 0}, 0.02)), \
                mock.patch("src.hooks.hook_export_outputs", side_effect=slow_export):
            result = sched.run_concurrent(
                limit=50, interval=60, deadline=time.monotonic() + 1.0
            )

        self.assertEqual(result, 0)
        self.assertFalse(any(t.name == "export" and t.is_alive() for t in threading.enumerate()))
        self.assertGreaterEqual(len(calls), 2)

        periodic = calls[0]
        self.assertGreaterEqual(periodic["end"] - periodic["start"], 0.25)
        self.assertGreater(periodic["done_at_start"], 0)
        self.assertGreater(periodic["done_at_end"], periodic["done_at_start"])
        # Slot refill continued while the periodic export thread slept: all remaining
        # seeded articles were processed before that export returned.
        self.assertEqual(periodic["done_at_end"], seed_count)
        self.assertTrue(all("end" in entry for entry in calls))

        csv_path = runner.output_dir / "factors_meta.csv"
        self.assertTrue(csv_path.is_file())
        with csv_path.open("r", encoding="utf-8-sig", newline="") as handle:
            rows = list(csv.reader(handle))
        self.assertTrue(rows)
        self.assertEqual(rows[0], CSV_COLUMNS)
        for row in rows[1:]:
            self.assertEqual(len(row), len(CSV_COLUMNS))


class TestStatusUtilizationFields(_CooldownCase):
    def setUp(self) -> None:
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = StateStore(self.root / "state.sqlite")
        self.addCleanup(self.store.close)
        cfg = load_config(EXAMPLE_CONFIG)
        self.settings = dict(
            cfg["scheduler"],
            search_workers=30,
            scout_workers=30,
            agent_workers=50,
        )
        self.runner = FactorMiningRunner(
            store=self.store,
            config=cfg,
            client=MockLLMClient(latency_ms=1),
            cache_dir=self.root / ".cache",
            output_dir=self.root / "out",
            max_workers=50,
        )
        self.folder = self.root / "runs"
        self.folder.mkdir(parents=True, exist_ok=True)
        self.inbox = self.root / "inbox"
        self.inbox.mkdir(parents=True, exist_ok=True)
        self.sched = Scheduler(self.runner, self.folder, self.settings,
                               offline=True, inbox=self.inbox)
        self.assertEqual(self.sched._effective_scouts, 30)
        self.assertEqual(self.runner.max_workers, 50)

    def test_status_and_web_snapshot_report_utilization_percentages(self) -> None:
        self.sched._dual_engine = False
        self.sched.scout_active = 0
        idle = self.sched.status("idle", reader_active=0)
        self.assertEqual(idle["scout_utilization_pct"], 0.0)
        self.assertEqual(idle["reader_utilization_pct"], 0.0)

        self.sched._dual_engine = True
        self.sched.scout_active = 29
        running = self.sched.status("running", reader_active=49)
        self.assertEqual(running["reader_utilization_pct"], 98.0)
        self.assertEqual(running["scout_utilization_pct"], 96.7)
        self.assertEqual(running["reader_active"], 49)
        self.assertEqual(running["scout_active"], 29)
        self.assertEqual(running["reader_workers"], 50)
        self.assertEqual(running["scout_workers"], 30)

        self.sched.scout_active = 15
        half = self.sched.status("running", reader_active=49)
        self.assertEqual(half["scout_utilization_pct"], 50.0)
        self.assertEqual(half["reader_utilization_pct"], 98.0)

        self.sched.scout_active = 29
        self.sched.overseas_gate = {
            "allow_overseas": False,
            "allowed_overseas": 2,
            "today_cn": 0,
            "today_overseas": 2,
            "reason": "throttled",
            "starvation_relief": True,
        }
        final_status = self.sched.status("running", reader_active=49)
        self.assertTrue(final_status["overseas_gate"].get("starvation_relief"))

        snapshot = collect_status_snapshot(
            db_path=self.store.db_path,
            runs_dir=self.folder,
            config_path=self.root / "ui_config_missing.json",
            example_path=EXAMPLE_CONFIG,
            proc_mgr=ProcessManager(self.root, self.folder),
        )
        self.assertEqual(snapshot["reader_utilization_pct"], 98.0)
        self.assertEqual(snapshot["scout_utilization_pct"], 96.7)
        self.assertEqual(snapshot["reader_active"], 49)
        self.assertEqual(snapshot["scout_active"], 29)
        self.assertEqual(snapshot["reader_workers"], 50)
        self.assertEqual(snapshot["scout_workers"], 30)
        self.assertTrue(snapshot["overseas_gate"].get("starvation_relief"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
