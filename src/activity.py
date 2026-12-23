"""Lightweight thread-safe live state & historical event log for all Agents (scout + workers)."""
from __future__ import annotations

import json
import os
import threading
import time
from contextlib import suppress
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

_MAX_EVENT_LINES = 1200


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _atomic_write(path: Path, payload: dict[str, Any] | str) -> bool:
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    raw = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(raw, encoding="utf-8")
        for attempt in range(3):
            try:
                os.replace(tmp, path)
                return True
            except OSError:
                if attempt < 2:
                    time.sleep(0.02)
    except OSError:
        pass
    finally:
        with suppress(OSError):
            tmp.unlink(missing_ok=True)
    return False


class AgentActivityTracker:
    """Persists each agent's live state (agent_live.json) and past timeline (agent_events.jsonl)."""

    def __init__(self, runs_dir: Path, flush_interval: float = 0.20) -> None:
        self.runs_dir = Path(runs_dir)
        self.live_path = self.runs_dir / "agent_live.json"
        self.events_path = self.runs_dir / "agent_events.jsonl"
        self._live: dict[str, dict[str, Any]] = {}
        self._live_lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._events_lock = threading.Lock()
        self._live_dirty = False
        self._last_flush = 0.0
        self._flush_interval = flush_interval
        self._flush_thread: threading.Thread | None = None
        self._flush_pending = False

    def _mark_live_locked(self, force: bool) -> Callable[[], None] | None:
        self._live_dirty = True
        now = time.monotonic()
        if force or self._last_flush == 0.0:
            self._last_flush = now
            return self.flush_live
        if now - self._last_flush >= self._flush_interval:
            if not self._flush_pending and (self._flush_thread is None or not self._flush_thread.is_alive()):
                self._last_flush = now
                self._flush_pending = True
                self._flush_thread = threading.Thread(target=self.flush_live, name="activity-flush", daemon=True)
                return self._flush_thread.start
        return None

    def flush_live(self) -> None:
        with self._write_lock:
            with self._live_lock:
                self._flush_pending = False
                if not self._live_dirty:
                    return
                payload = {"pid": os.getpid(), "updated_ts": time.time(), "agents": dict(self._live)}
                self._live_dirty = False
                self._last_flush = time.monotonic()
            if not _atomic_write(self.live_path, payload):
                with self._live_lock:
                    self._live_dirty = True

    def set_live(
        self,
        agent_id: str,
        *,
        role: str,
        action: str,
        stage: str = "",
        target: str = "",
        detail: str = "",
        url: str = "",
        force: bool = False,
    ) -> None:
        now = time.time()
        with self._live_lock:
            prev = self._live.get(agent_id)
            same_target = prev is not None and prev.get("target") == target and prev.get("action") == action
            self._live[agent_id] = {
                "agent_id": agent_id,
                "role": role,
                "action": action,
                "stage": stage,
                "target": target,
                "detail": detail,
                "url": url,
                "started_at": prev["started_at"] if same_target else now,
                "updated_at": now,
            }
            flush = self._mark_live_locked(force)
        if flush:
            flush()

    def clear_live(self, agent_id: str, *, force: bool = False) -> None:
        with self._live_lock:
            if self._live.pop(agent_id, None) is None and not force:
                return
            flush = self._mark_live_locked(force)
        if flush:
            flush()

    def clear_prefix(self, prefix: str) -> None:
        with self._live_lock:
            keys = [k for k in self._live if k.startswith(prefix)]
            for k in keys:
                self._live.pop(k, None)
            self._live_dirty = True
        self.flush_live()

    def clear_all(self) -> None:
        with self._live_lock:
            self._live.clear()
            self._live_dirty = True
        self.flush_live()

    def record_event(
        self,
        agent_id: str,
        *,
        role: str,
        action: str,
        stage: str = "",
        target: str = "",
        detail: str = "",
        url: str = "",
        status: str = "ok",
        tokens: int = 0,
        duration_s: float = 0.0,
    ) -> None:
        ev = {
            "ts": _utc_now(),
            "agent_id": agent_id,
            "role": role,
            "action": action,
            "stage": stage,
            "target": target,
            "detail": detail,
            "url": url,
            "status": status,
            "tokens": int(tokens or 0),
            "duration_s": round(float(duration_s or 0.0), 2),
        }
        line = json.dumps(ev, ensure_ascii=False) + "\n"
        with self._events_lock:
            try:
                self.runs_dir.mkdir(parents=True, exist_ok=True)
                with self.events_path.open("a", encoding="utf-8") as fh:
                    fh.write(line)
                # Keep log file bounded for fast reads
                if self.events_path.stat().st_size > 400_000:
                    lines = self.events_path.read_text(encoding="utf-8", errors="replace").splitlines()
                    if len(lines) > _MAX_EVENT_LINES:
                        trimmed = "\n".join(lines[-_MAX_EVENT_LINES:]) + "\n"
                        _atomic_write(self.events_path, trimmed)
            except Exception:
                pass


def read_agent_events(runs_dir: Path, limit: int = 120) -> list[dict[str, Any]]:
    path = Path(runs_dir) / "agent_events.jsonl"
    if not path.is_file():
        return []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        out: list[dict[str, Any]] = []
        for raw in reversed(lines[-max(limit * 2, 200):]):
            raw = raw.strip()
            if not raw:
                continue
            try:
                obj = json.loads(raw)
                if isinstance(obj, dict):
                    out.append(obj)
                    if len(out) >= limit:
                        break
            except Exception:
                continue
        return out
    except Exception:
        return []
