"""Unit tests for the Agent live state & event log tracker (src/activity.py)."""
from __future__ import annotations

import json
import os
import shutil
import sys
import threading
import time
import unittest
import uuid
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.activity import AgentActivityTracker, read_agent_events


class TestActivityTracker(unittest.TestCase):
    def setUp(self) -> None:
        # Create the temp root under the repo root with the default directory mode
        # (Python's TemporaryDirectory/mkdtemp uses 0o700, which can drop inherited
        # grants in restricted Windows sandboxes and block creating child folders).
        self.tmp = ROOT / f"_tmp_activity_{os.getpid()}_{uuid.uuid4().hex[:8]}"
        self.tmp.mkdir()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.runs_dir = self.tmp / "runs"
        self.tracker = AgentActivityTracker(self.runs_dir)

    def _read_live(self) -> dict:
        self.tracker.flush_live()
        return json.loads(self.tracker.live_path.read_text(encoding="utf-8"))

    def test_set_live_writes_file_and_preserves_started_at(self) -> None:
        self.tracker.set_live(
            "agent-01",
            role="论文提取",
            action="在读论文",
            stage="解析 PDF",
            target="Paper A",
            detail="d1",
            url="https://example.com/a",
        )
        payload = self._read_live()
        self.assertIn("pid", payload)
        self.assertIn("updated_ts", payload)
        a = payload["agents"]["agent-01"]
        self.assertEqual(a["agent_id"], "agent-01")
        self.assertEqual(a["role"], "论文提取")
        self.assertEqual(a["action"], "在读论文")
        self.assertEqual(a["stage"], "解析 PDF")
        self.assertEqual(a["target"], "Paper A")
        self.assertEqual(a["detail"], "d1")
        self.assertEqual(a["url"], "https://example.com/a")
        started = a["started_at"]
        updated = a["updated_at"]

        # Same target + same action keeps original started_at while updated_at advances
        time.sleep(0.03)
        self.tracker.set_live(
            "agent-01",
            role="论文提取",
            action="在读论文",
            stage="大模型提取",
            target="Paper A",
            detail="d2",
        )
        a2 = self._read_live()["agents"]["agent-01"]
        self.assertEqual(a2["started_at"], started)
        self.assertGreater(a2["updated_at"], updated)
        self.assertEqual(a2["stage"], "大模型提取")
        self.assertEqual(a2["detail"], "d2")

        # Switching target refreshes started_at
        time.sleep(0.03)
        self.tracker.set_live(
            "agent-01", role="论文提取", action="在读论文", target="Paper B"
        )
        a3 = self._read_live()["agents"]["agent-01"]
        self.assertGreater(a3["started_at"], started)
        started_b = a3["started_at"]

        # Switching action refreshes started_at even with same target
        time.sleep(0.03)
        self.tracker.set_live(
            "agent-01", role="论文提取", action="Hook 核验", target="Paper B"
        )
        a4 = self._read_live()["agents"]["agent-01"]
        self.assertGreater(a4["started_at"], started_b)

    def test_clear_live_prefix_and_all(self) -> None:
        self.tracker.set_live("scout-net", role="联网采集", action="在网上找文章")
        self.tracker.set_live("agent-01", role="论文提取", action="在读论文", target="A")
        self.tracker.set_live("agent-02", role="论文提取", action="在读论文", target="B")
        self.assertEqual(
            set(self._read_live()["agents"].keys()),
            {"scout-net", "agent-01", "agent-02"},
        )

        self.tracker.clear_live("agent-01")
        self.assertEqual(
            set(self._read_live()["agents"].keys()), {"scout-net", "agent-02"}
        )

        # Clearing a missing agent is a safe no-op
        self.tracker.clear_live("agent-99")
        self.assertEqual(
            set(self._read_live()["agents"].keys()), {"scout-net", "agent-02"}
        )

        self.tracker.clear_prefix("agent-")
        self.assertEqual(set(self._read_live()["agents"].keys()), {"scout-net"})

        self.tracker.clear_all()
        self.assertEqual(self._read_live()["agents"], {})

    def test_record_event_and_read_order_and_fields(self) -> None:
        self.tracker.record_event(
            "agent-01",
            role="论文提取",
            action="在读论文",
            stage="大模型提取",
            target="Paper A",
            detail="ok detail",
            url="https://example.com/a",
            status="ok",
            tokens=1234,
            duration_s=2.3456,
        )
        self.tracker.record_event(
            "scout-net",
            role="联网采集",
            action="在网上找文章",
            detail="found 3",
            status="error",
            duration_s=0,
        )

        events = read_agent_events(self.runs_dir)
        self.assertEqual(len(events), 2)
        # Newest first
        self.assertEqual(events[0]["agent_id"], "scout-net")
        self.assertEqual(events[1]["agent_id"], "agent-01")

        ev = events[1]
        for key in (
            "ts",
            "agent_id",
            "role",
            "action",
            "stage",
            "target",
            "detail",
            "url",
            "status",
            "tokens",
            "duration_s",
        ):
            self.assertIn(key, ev)
        self.assertEqual(ev["role"], "论文提取")
        self.assertEqual(ev["action"], "在读论文")
        self.assertEqual(ev["stage"], "大模型提取")
        self.assertEqual(ev["target"], "Paper A")
        self.assertEqual(ev["detail"], "ok detail")
        self.assertEqual(ev["url"], "https://example.com/a")
        self.assertEqual(ev["status"], "ok")
        self.assertEqual(ev["tokens"], 1234)
        self.assertEqual(ev["duration_s"], 2.35)
        self.assertIsInstance(ev["ts"], str)

        # Defaults are filled for omitted optional fields
        ev2 = events[0]
        self.assertEqual(ev2["stage"], "")
        self.assertEqual(ev2["target"], "")
        self.assertEqual(ev2["url"], "")
        self.assertEqual(ev2["tokens"], 0)
        self.assertEqual(ev2["duration_s"], 0.0)

        # Limit returns only the most recent entries, newest first
        limited = read_agent_events(self.runs_dir, limit=1)
        self.assertEqual(len(limited), 1)
        self.assertEqual(limited[0]["agent_id"], "scout-net")

    def test_read_events_missing_dir_corrupt_lines_and_limit(self) -> None:
        # Missing directory / missing file safe returns empty list
        self.assertEqual(read_agent_events(self.runs_dir / "does-not-exist"), [])
        self.assertEqual(read_agent_events(self.runs_dir), [])

        self.runs_dir.mkdir(parents=True, exist_ok=True)
        raw_lines = [
            json.dumps({"agent_id": "agent-01", "seq": 1}),
            "",
            "{not valid json",
            json.dumps(["not-a-dict"]),
            json.dumps({"agent_id": "agent-02", "seq": 2}),
        ]
        self.tracker.events_path.write_text("\n".join(raw_lines) + "\n", encoding="utf-8")

        events = read_agent_events(self.runs_dir)
        self.assertEqual([e["agent_id"] for e in events], ["agent-02", "agent-01"])

        limited = read_agent_events(self.runs_dir, limit=1)
        self.assertEqual(len(limited), 1)
        self.assertEqual(limited[0]["agent_id"], "agent-02")

    def test_event_log_truncation_keeps_bounded_newest_lines(self) -> None:
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        # Build a >400_000 byte log with 60 lines, then trim with patched max lines.
        pad = "x" * 7000
        lines = [
            json.dumps({"agent_id": f"agent-{i:02d}", "n": i, "pad": pad})
            for i in range(60)
        ]
        self.tracker.events_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        self.assertGreater(self.tracker.events_path.stat().st_size, 400_000)

        with mock.patch("src.activity._MAX_EVENT_LINES", 20):
            self.tracker.record_event(
                "agent-99", role="论文提取", action="在读论文", target="Newest"
            )

        remaining = self.tracker.events_path.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(remaining), 20)
        self.assertEqual(json.loads(remaining[-1])["agent_id"], "agent-99")
        self.assertEqual(json.loads(remaining[0])["n"], 41)

        events = read_agent_events(self.runs_dir, limit=5)
        self.assertEqual(events[0]["agent_id"], "agent-99")
        self.assertEqual(len(events), 5)

    def test_concurrent_set_live_and_record_event(self) -> None:
        n_threads = 10
        events_per_thread = 5
        barrier = threading.Barrier(n_threads)
        errors: list[BaseException] = []
        lock = threading.Lock()

        def worker(idx: int) -> None:
            try:
                barrier.wait(timeout=5)
                for j in range(events_per_thread):
                    self.tracker.set_live(
                        f"agent-{idx:02d}",
                        role="论文提取",
                        action="在读论文",
                        stage=f"stage-{j}",
                        target=f"Paper-{idx}",
                        detail=f"thread {idx} iter {j}",
                    )
                    self.tracker.record_event(
                        f"agent-{idx:02d}",
                        role="论文提取",
                        action="在读论文",
                        target=f"Paper-{idx}",
                        detail=f"thread {idx} iter {j}",
                        tokens=j,
                        duration_s=0.1,
                    )
            except BaseException as exc:  # pragma: no cover - failure path
                with lock:
                    errors.append(exc)

        threads = [
            threading.Thread(target=worker, args=(i,), daemon=True)
            for i in range(n_threads)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=15)
        self.assertEqual(errors, [])
        self.assertTrue(all(not t.is_alive() for t in threads))

        # Live JSON must be valid and contain all agents
        payload = self._read_live()
        self.assertEqual(len(payload["agents"]), n_threads)
        for i in range(n_threads):
            agent = payload["agents"][f"agent-{i:02d}"]
            self.assertEqual(agent["target"], f"Paper-{i}")
            self.assertEqual(agent["stage"], f"stage-{events_per_thread - 1}")

        # Every JSONL line must parse and count must match total writes
        raw_lines = self.tracker.events_path.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(raw_lines), n_threads * events_per_thread)
        parsed = [json.loads(line) for line in raw_lines]
        self.assertEqual(len(parsed), n_threads * events_per_thread)

        # Newest-first reader returns at most the requested limit
        events = read_agent_events(self.runs_dir, limit=20)
        self.assertEqual(len(events), 20)
        self.assertEqual(events[0], parsed[-1])
        self.assertEqual(events[-1], parsed[-20])

        # Prefix cleanup under concurrent updates leaves no matching agents
        self.tracker.clear_prefix("agent-")
        self.assertEqual(self._read_live()["agents"], {})

    def test_concurrent_same_agent_updates_are_consistent(self) -> None:
        n_threads = 10
        barrier = threading.Barrier(n_threads)
        errors: list[BaseException] = []
        lock = threading.Lock()

        def worker(idx: int) -> None:
            try:
                barrier.wait(timeout=5)
                for j in range(3):
                    self.tracker.set_live(
                        "agent-01",
                        role="论文提取",
                        action="在读论文",
                        target=f"Paper-{idx}",
                        detail=f"{idx}-{j}",
                    )
                    self.tracker.record_event(
                        "agent-01",
                        role="论文提取",
                        action="在读论文",
                        target=f"Paper-{idx}",
                        detail=f"{idx}-{j}",
                    )
            except BaseException as exc:  # pragma: no cover - failure path
                with lock:
                    errors.append(exc)

        threads = [
            threading.Thread(target=worker, args=(i,), daemon=True)
            for i in range(n_threads)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=15)
        self.assertEqual(errors, [])
        self.assertTrue(all(not t.is_alive() for t in threads))

        payload = self._read_live()
        self.assertEqual(list(payload["agents"].keys()), ["agent-01"])
        self.assertIn("started_at", payload["agents"]["agent-01"])

        events = read_agent_events(self.runs_dir, limit=100)
        self.assertEqual(len(events), n_threads * 3)
        self.assertTrue(all(e["agent_id"] == "agent-01" for e in events))


if __name__ == "__main__":
    unittest.main(verbosity=2)
