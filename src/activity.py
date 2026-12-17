"""Lightweight thread-safe live state & historical event log for all Agents (scout + workers)."""
from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_LOCK = threading.Lock()
_MAX_EVENT_LINES = 1200


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _atomic_write(path: Path, payload: dict[str, Any]) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    raw = json.dumps(payload, ensure_ascii=False)
    for _ in range(3):
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(raw, encoding="utf-8")
            os.replace(tmp, path)
            return
        except Exception:
            time.sleep(0.02)


class AgentActivityTracker:
    """Persists each agent's live state (agent_live.json) and past timeline (agent_events.jsonl)."""

    def __init__(self, runs_dir: Path) -> None:
        self.runs_dir = Path(runs_dir)
        self.live_path = self.runs_dir / "agent_live.json"
        self.events_path = self.runs_dir / "agent_events.jsonl"
        self._live: dict[str, dict[str, Any]] = {}

    def _flush_live_locked(self) -> None:
        payload = {
            "pid": os.getpid(),
            "updated_ts": time.time(),
            "agents": dict(self._live),
        }
        _atomic_write(self.live_path, payload)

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
    ) -> None:
        now = time.time()
        with _LOCK:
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
            self._flush_live_locked()

    def clear_live(self, agent_id: str) -> None:
        with _LOCK:
            if agent_id in self._live:
                self._live.pop(agent_id, None)
                self._flush_live_locked()

    def clear_prefix(self, prefix: str) -> None:
        with _LOCK:
            keys = [k for k in self._live if k.startswith(prefix)]
            if keys:
                for k in keys:
                    self._live.pop(k, None)
                self._flush_live_locked()

    def clear_all(self) -> None:
        with _LOCK:
            self._live.clear()
            self._flush_live_locked()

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
        with _LOCK:
            try:
                self.runs_dir.mkdir(parents=True, exist_ok=True)
                with self.events_path.open("a", encoding="utf-8") as fh:
                    fh.write(line)
                # Keep log file bounded for fast reads
                if self.events_path.stat().st_size > 400_000:
                    lines = self.events_path.read_text(encoding="utf-8", errors="replace").splitlines()
                    if len(lines) > _MAX_EVENT_LINES:
                        trimmed = "\n".join(lines[-_MAX_EVENT_LINES:]) + "\n"
                        tmp = self.events_path.with_suffix(".jsonl.tmp")
                        tmp.write_text(trimmed, encoding="utf-8")
                        os.replace(tmp, self.events_path)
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
