"""Local interactive Web Control Console for getFactorFromPaper (stdlib-only, localhost-only).

Provides:
- Live telemetry & queue/budget progress bars (/api/status)
- Safe config editor for daily/total RMB & token caps, run duration, workers, schedule (/api/config)
- One-click Start / Stop / Collect-Only / Reset-Cooldown / Export actions (/api/control/*)
- Live tail of runner stdout/stderr log (/api/logs)

Security:
- Binds strictly to 127.0.0.1
- Never reads, exposes, or overwrites secret API keys in config.json
"""
from __future__ import annotations

import argparse
import ctypes
import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
import webbrowser
from contextlib import closing
from datetime import datetime, timedelta, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from . import PACKAGE_ROOT
from .activity import read_agent_events
from .budget import usage
from .db import StateStore
from .hooks import hook_export_outputs
from .report_gen import generate_all_reports
from .runner import load_config
from .scheduler import build_scout_ids, split_agent_pool

_PROC_LOCK = threading.Lock()


def _is_pid_alive(pid: int | None) -> bool:
    if not isinstance(pid, int) or not 0 < pid <= 0x7fffffff:
        return False
    if os.name == "nt":
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        handle = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return code.value == STILL_ACTIVE
            return True
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    try:
        os.kill(int(pid), 0)
        return True
    except OSError:
        return False


class ProcessManager:
    """Manages a single background runner subprocess started from the Web Console."""

    def __init__(self, root: Path, runs_dir: Path, python_exe: str | None = None) -> None:
        self.root = root
        self.runs_dir = runs_dir
        self.python_exe = python_exe or sys.executable
        self.log_path = runs_dir / "console_runner.log"
        self.meta_path = runs_dir / "console_proc.json"
        self._proc: subprocess.Popen[Any] | None = None
        self._meta: dict[str, Any] = {}
        self._log_file: Any = None
        if self.meta_path.is_file():
            try:
                saved = json.loads(self.meta_path.read_text(encoding="utf-8"))
                if _is_pid_alive(saved.get("pid")):
                    self._meta = saved
            except Exception:
                pass

    def _save_meta(self, payload: dict[str, Any]) -> None:
        try:
            self.runs_dir.mkdir(parents=True, exist_ok=True)
            self.meta_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass

    def _refresh(self) -> None:
        if self._proc is not None and self._proc.poll() is not None:
            self._meta["exit_code"] = self._proc.returncode
            self._meta["finished_at"] = time.time()
            self._meta["pid"] = None
            self._proc = None
            if self._log_file is not None:
                try:
                    self._log_file.close()
                except Exception:
                    pass
                self._log_file = None
            self._save_meta(self._meta)

    def is_running(self) -> bool:
        with _PROC_LOCK:
            self._refresh()
            if self._proc is not None:
                return True
            return _is_pid_alive(self._meta.get("pid"))

    def info(self) -> dict[str, Any]:
        with _PROC_LOCK:
            self._refresh()
            now = time.time()
            ext_alive = (self._proc is None) and _is_pid_alive(self._meta.get("pid"))
            running = (self._proc is not None) or ext_alive
            out = dict(self._meta)
            out["running"] = running
            out["pid"] = self._proc.pid if self._proc is not None else (self._meta.get("pid") if ext_alive else None)
            out["server_now"] = now
            if running and out.get("deadline_ts"):
                out["remaining_seconds"] = max(0, int(out["deadline_ts"] - now))
            else:
                out["remaining_seconds"] = 0
            if running and out.get("started_at"):
                out["elapsed_seconds"] = max(0, int(now - float(out["started_at"])))
            else:
                out["elapsed_seconds"] = 0
            return out

    def start(
        self,
        *,
        engine: str = "DSH",
        workers: int = 2,
        limit: int = 15,
        interval: int = 60,
        duration_minutes: float = 120.0,
        collect_only: bool = False,
        offline: bool = False,
        config_path: Path | None = None,
        db_path: Path | None = None,
    ) -> dict[str, Any]:
        with _PROC_LOCK:
            self._refresh()
            if self._proc is not None:
                raise RuntimeError(f"后台采集进程已在运行 (PID={self._proc.pid})，请先暂停或等待结束")

            self.runs_dir.mkdir(parents=True, exist_ok=True)
            stop_file = self.runs_dir / "STOP"
            if stop_file.exists():
                stop_file.unlink()

            cmd = [self.python_exe, "-B", "-u", "-m", "src.runner"]
            if config_path and config_path.is_file():
                cmd.extend(["--config", str(config_path)])
            if db_path:
                cmd.extend(["--db", str(db_path)])
            cmd.extend(["run", "--daemon"])

            if collect_only:
                cmd.extend(["--collect-only", "--max-cycles", "1"])
            else:
                eng = engine.upper()
                if eng == "DSH":
                    workers = max(1, min(2, int(workers)))
                    cmd.append("--dsh")
                else:
                    workers = max(1, min(50, int(workers)))
                if offline:
                    cmd.append("--offline")
                cmd.extend(
                    [
                        "--workers", str(workers),
                        "--limit", str(max(1, int(limit))),
                        "--interval", str(max(10, int(interval))),
                    ]
                )
                if duration_minutes and float(duration_minutes) > 0:
                    cmd.extend(["--duration-minutes", str(float(duration_minutes))])

            self._log_file = self.log_path.open("a", encoding="utf-8", errors="replace")
            stamp = time.strftime("%Y-%m-%d %H:%M:%S")
            self._log_file.write(f"\n===== [{stamp}] START: {' '.join(cmd)} =====\n")
            self._log_file.flush()

            env = os.environ.copy()
            env["PYTHONIOENCODING"] = "utf-8"
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            self._proc = subprocess.Popen(
                cmd,
                cwd=str(self.root),
                stdout=self._log_file,
                stderr=subprocess.STDOUT,
                env=env,
                creationflags=creationflags,
            )
            now = time.time()
            self._meta = {
                "pid": self._proc.pid,
                "engine": "COLLECT" if collect_only else engine.upper(),
                "workers": workers,
                "max_engine_workers": 2 if engine.upper() == "DSH" else 50,
                "limit": int(limit),
                "interval": int(interval),
                "duration_minutes": float(duration_minutes),
                "started_at": now,
                "deadline_ts": (now + float(duration_minutes) * 60.0) if (not collect_only and duration_minutes > 0) else None,
                "cmd": " ".join(cmd),
            }
            self._save_meta(self._meta)
            return {
                "running": True,
                **self._meta,
            }

    def request_stop(self) -> dict[str, Any]:
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        (self.runs_dir / "STOP").write_text(f"stopped at {time.strftime('%Y-%m-%d %H:%M:%S')}\n", encoding="utf-8")
        return {"stop_requested": True, "process": self.info()}

    def tail_logs(self, max_lines: int = 80) -> str:
        if not self.log_path.is_file():
            return ""
        text = self.log_path.read_text(encoding="utf-8", errors="replace")
        lines = text.splitlines()
        return "\n".join(lines[-max_lines:])


def _mask_secret(val: str) -> str:
    s = (val or "").strip()
    if not s:
        return ""
    if len(s) <= 8:
        return "****"
    return f"{s[:3]}****{s[-4:]}"


def read_safe_settings(config_path: Path, example_path: Path) -> dict[str, Any]:
    """Return UI-editable budget/scheduler/console settings without exposing raw API secrets."""
    base = json.loads(example_path.read_text(encoding="utf-8"))
    cur = json.loads(config_path.read_text(encoding="utf-8")) if config_path.is_file() else {}
    budget = {**base.get("budget", {}), **cur.get("budget", {})}
    scheduler = {**base.get("scheduler", {}), **cur.get("scheduler", {})}
    console = {
        "engine": "DSH",
        "workers": 2,
        "limit": 15,
        "interval": 60,
        "duration_minutes": 120,
        **cur.get("console_defaults", {}),
    }
    prov = {**base.get("provider", {}), **cur.get("provider", {})}
    file_key = str(prov.get("api_key") or "")
    env_key = str(os.environ.get(prov.get("api_key_env", "DEEPSEEK_API_KEY")) or "")
    return {
        "budget": {
            "max_cost_rmb": float(budget.get("max_cost_rmb", 100.0)),
            "max_total_tokens": int(budget.get("max_total_tokens", 60_000_000)),
        },
        "scheduler": {
            "daily_rmb": float(scheduler.get("daily_rmb", 100.0)),
            "daily_tokens": int(scheduler.get("daily_tokens", 60_000_000)),
            "search_hours": float(scheduler.get("search_hours", 0.5)),
            "search_results": int(scheduler.get("search_results", 100)),
            "history_pages": int(scheduler.get("history_pages", 10)),
            "max_backlog": int(scheduler.get("max_backlog", 200)),
            "crossref_results": int(scheduler.get("crossref_results", 20)),
            "report_hour": int(scheduler.get("report_hour", 18)),
            "report_downloads": int(scheduler.get("report_downloads", 0)),
            "report_index": bool(scheduler.get("report_index", True)),
            "continuous_search": bool(scheduler.get("continuous_search", False)),
            "scout_workers": max(1, min(20, int(scheduler.get("scout_workers", 5)))),
            "retries": int(scheduler.get("retries", 3)),
        },
        "console_defaults": {
            "engine": str(console.get("engine", "DSH")).upper(),
            "workers": int(console.get("workers", 2)),
            "limit": int(console.get("limit", 15)),
            "interval": int(console.get("interval", 60)),
            "duration_minutes": float(console.get("duration_minutes", 120)),
        },
        "provider_info": {
            "name": prov.get("name", "deepseek-api"),
            "model": prov.get("model", "deepseek-flash"),
            "base_url": prov.get("base_url", "https://api.deepseek.com/v1"),
            "verify_ssl": bool(prov.get("verify_ssl", True)),
            "bypass_proxy": bool(prov.get("bypass_proxy", False)),
            "has_api_key_in_file": bool(file_key),
            "has_api_key_in_env": bool(env_key),
            "api_key_masked": _mask_secret(file_key or env_key),
        },
    }


def save_safe_settings(config_path: Path, example_path: Path, payload: dict[str, Any]) -> dict[str, Any]:
    """Validate and atomically update safe budget/scheduler/console fields while preserving secrets."""
    if config_path.is_file():
        data = json.loads(config_path.read_text(encoding="utf-8"))
    else:
        data = json.loads(example_path.read_text(encoding="utf-8"))

    b_in = payload.get("budget") or {}
    s_in = payload.get("scheduler") or {}
    c_in = payload.get("console_defaults") or {}
    p_in = payload.get("provider") or {}

    def _num(val: Any, lo: float, hi: float, name: str, as_int: bool = False) -> float | int:
        try:
            v = int(float(val)) if as_int else float(val)
        except Exception as exc:
            raise ValueError(f"字段 {name} 必须为数字") from exc
        if v < lo or v > hi:
            raise ValueError(f"字段 {name} 超出允许范围 [{lo}, {hi}]")
        return v

    budget = data.setdefault("budget", {})
    if "max_cost_rmb" in b_in:
        budget["max_cost_rmb"] = _num(b_in["max_cost_rmb"], 0.1, 10000.0, "max_cost_rmb")
    if "max_total_tokens" in b_in:
        budget["max_total_tokens"] = _num(b_in["max_total_tokens"], 10000, 10_000_000_000, "max_total_tokens", as_int=True)

    example_sched = json.loads(example_path.read_text(encoding="utf-8")).get("scheduler", {})
    sched = {**example_sched, **data.get("scheduler", {})}
    if "daily_rmb" in s_in:
        sched["daily_rmb"] = _num(s_in["daily_rmb"], 0.1, 10000.0, "daily_rmb")
    if "daily_tokens" in s_in:
        sched["daily_tokens"] = _num(s_in["daily_tokens"], 10000, 10_000_000_000, "daily_tokens", as_int=True)
    if "search_hours" in s_in:
        sched["search_hours"] = _num(s_in["search_hours"], 0.05, 168.0, "search_hours")
    if "search_results" in s_in:
        sched["search_results"] = _num(s_in["search_results"], 1, 500, "search_results", as_int=True)
    if "history_pages" in s_in:
        sched["history_pages"] = _num(s_in["history_pages"], 0, 100, "history_pages", as_int=True)
    if "max_backlog" in s_in:
        sched["max_backlog"] = _num(s_in["max_backlog"], 10, 5000, "max_backlog", as_int=True)
    if "crossref_results" in s_in:
        sched["crossref_results"] = _num(s_in["crossref_results"], 0, 100, "crossref_results", as_int=True)
    if "report_hour" in s_in:
        sched["report_hour"] = _num(s_in["report_hour"], 0, 23, "report_hour", as_int=True)
    if "report_downloads" in s_in:
        sched["report_downloads"] = _num(s_in["report_downloads"], 0, 50, "report_downloads", as_int=True)
    if "report_index" in s_in:
        sched["report_index"] = bool(s_in["report_index"])
    if "continuous_search" in s_in:
        sched["continuous_search"] = bool(s_in["continuous_search"])
    if "scout_workers" in s_in:
        sched["scout_workers"] = _num(s_in["scout_workers"], 1, 20, "scout_workers", as_int=True)
    if "retries" in s_in:
        sched["retries"] = _num(s_in["retries"], 0, 10, "retries", as_int=True)
    data["scheduler"] = sched

    cdef = data.setdefault("console_defaults", {})
    if "engine" in c_in:
        eng = str(c_in["engine"]).upper()
        if eng not in ("DSH", "API"):
            raise ValueError("engine 仅支持 DSH 或 API")
        cdef["engine"] = eng
    if "workers" in c_in:
        max_w = 2 if cdef.get("engine", "DSH") == "DSH" else 50
        cdef["workers"] = _num(c_in["workers"], 1, max_w, "workers", as_int=True)
    if "limit" in c_in:
        cdef["limit"] = _num(c_in["limit"], 1, 200, "limit", as_int=True)
    if "interval" in c_in:
        cdef["interval"] = _num(c_in["interval"], 10, 86400, "interval", as_int=True)
    if "duration_minutes" in c_in:
        cdef["duration_minutes"] = _num(c_in["duration_minutes"], 0.0, 10080.0, "duration_minutes")

    prov = data.setdefault("provider", {})
    if "base_url" in p_in:
        bu = str(p_in["base_url"] or "").strip()
        if bu:
            if not (bu.startswith("http://") or bu.startswith("https://")):
                raise ValueError("base_url 必须以 http:// 或 https:// 开头")
            prov["base_url"] = bu.rstrip("/")
    if "model" in p_in:
        mdl = str(p_in["model"] or "").strip()
        if mdl:
            prov["model"] = mdl
    if "verify_ssl" in p_in:
        prov["verify_ssl"] = bool(p_in["verify_ssl"])
    if "bypass_proxy" in p_in:
        prov["bypass_proxy"] = bool(p_in["bypass_proxy"])
    if p_in.get("clear_api_key"):
        prov.pop("api_key", None)
    elif "api_key" in p_in:
        key_val = str(p_in["api_key"] or "").strip()
        if key_val:
            prov["api_key"] = key_val

    tmp = config_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(config_path)
    return read_safe_settings(config_path, example_path)


def _live_snapshot(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        age = time.time() - float(data["updated_ts"])
        if 0 <= age <= 300 and _is_pid_alive(int(data["pid"])):
            return data
    except (OSError, ValueError, KeyError, TypeError, OverflowError):
        pass
    return {}


def _read_active_articles(runs_dir: Path) -> list[dict[str, Any]]:
    items = _live_snapshot(runs_dir / "active_articles.json").get("active")
    return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []


def _activity_seconds(value):
    try:
        seconds = float(value)
        return seconds if 0 < seconds < 1e11 else 0
    except (ValueError, TypeError, OverflowError):
        return 0


def _activity_timestamp(value):
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except (ValueError, OverflowError, OSError):
        return 0


def _recent_agent_calls(db_path: Path):
    if not db_path.is_file():
        return []
    try:
        with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro",
                                     uri=True, timeout=0.2)) as db:
            db.row_factory = sqlite3.Row
            return db.execute("""
                WITH recent AS (SELECT * FROM telemetry ORDER BY id DESC LIMIT 1000)
                SELECT t.worker_id AS agent_id, max(t.created_at) AS ts,
                       coalesce(nullif(a.title,''), t.article_id) AS target, a.url,
                       sum(t.total_tokens) AS tokens, sum(t.latency_ms)/1000.0 AS duration_s,
                       t.status, count(*) AS calls
                FROM recent t LEFT JOIN articles a ON a.article_id=t.article_id
                GROUP BY t.run_id, t.worker_id, t.article_id
                ORDER BY ts DESC LIMIT 300
            """).fetchall()
    except (OSError, sqlite3.Error):
        return []


def collect_agent_activity(
    db_path,
    runs_dir,
    file_status,
    proc_info,
    *,
    active_articles=None,
    scout_workers=5,
    total_workers=50,
):
    eff_scouts, eff_readers = split_agent_pool(total_workers, scout_workers)
    scout_ids = build_scout_ids(eff_scouts)
    scout_set = set(scout_ids)
    reader_ids = [f"agent-{i:02d}" for i in range(1, eff_readers + 1)]
    ids = scout_ids + reader_ids
    counts = dict.fromkeys(ids, 0)
    all_known_readers = {f"agent-{i:02d}" for i in range(1, 51)}
    live = {}
    snapshot = _live_snapshot(runs_dir / "agent_live.json")
    agents = snapshot.get("agents")
    if isinstance(agents, dict):
        for raw_key, item in agents.items():
            key = "scout-arxiv" if raw_key == "scout-net" else raw_key
            if not isinstance(item, dict):
                continue
            if key in counts:
                live[key] = dict(item, agent_id=key)
            elif key.startswith("scout-"):
                counts[key] = 0
                ids.insert(len(scout_ids), key)
                scout_set.add(key)
                live[key] = dict(item, agent_id=key)
            elif key in all_known_readers:
                counts[key] = 0
                ids.append(key)
                live[key] = dict(item, agent_id=key)

    if active_articles is None:
        active_articles = _read_active_articles(runs_dir)
    for article in active_articles:
        key = str(article.get("worker_id"))
        if key in all_known_readers:
            if key not in counts:
                counts[key] = 0
                ids.append(key)
            current = live.get(key, {})
            if not current or _activity_seconds(article.get("stage_at")) > _activity_seconds(current.get("updated_at")):
                live[key] = dict(agent_id=key, role="论文提取", action="在读论文",
                                 stage=article.get("stage"), target=article.get("title"),
                                 detail=article.get("source_kind"), url=article.get("url"),
                                 started_at=article.get("started_at"))

    for item in live.values():
        item["started_at"] = _activity_seconds(item.get("started_at")) or time.time()

    if file_status.get("phase") == "collecting" and not any(k in live for k in scout_set):
        pid = file_status.get("pid") or proc_info.get("pid")
        if _is_pid_alive(pid) or (not pid and proc_info.get("running")):
            live["scout-arxiv"] = dict(
                agent_id="scout-arxiv", role="联网采集", action="在网上找文章",
                stage="collecting", target="多源并发采集", detail="等待来源更新",
                started_at=_activity_timestamp(file_status.get("updated")) or time.time(),
            )

    timeline = []
    completed = {}
    for raw_event in read_agent_events(runs_dir, limit=300):
        raw_key = raw_event.get("agent_id")
        key = "scout-arxiv" if raw_key == "scout-net" else raw_key
        ts = _activity_timestamp(raw_event.get("ts"))
        if not isinstance(key, str) or not ts:
            continue
        if not (key in counts or key.startswith("scout-") or key in all_known_readers):
            continue
        event = dict(raw_event, agent_id=key) if key != raw_key else raw_event
        timeline.append(event)
        completed.setdefault((key, str(event.get("target"))), []).append(ts)

    for row in _recent_agent_calls(db_path):
        key, target = row["agent_id"], row["target"]
        ts = _activity_timestamp(row["ts"])
        if key not in all_known_readers or not ts:
            continue
        if any(abs(ts - end) <= 5 for end in completed.get((key, target), [])):
            continue
        current = live.get(key, {})
        if current.get("target") == target and ts >= (current.get("started_at") or 0):
            continue
        timeline.append(dict(row, role="论文提取", action="阅读论文", stage="模型调用",
                             detail=f"历史调用 {row['calls']} 次", duration_s=round(row["duration_s"] or 0, 2)))

    timeline.sort(key=lambda event: _activity_timestamp(event["ts"]), reverse=True)
    for event in timeline:
        aid = event["agent_id"]
        if aid in counts:
            counts[aid] += 1
    roster = []
    for key in ids:
        role = "联网采集" if key in scout_set else "论文提取"
        item = dict(agent_id=key, role=role, action="空闲待机")
        item.update(live.get(key, {}))
        roster.append(dict(item, busy=key in live, completed_count=counts[key]))
    scouting_count = sum(1 for k in scout_set if k in live)
    return {
        "live": list(live.values()), "roster": roster, "timeline": timeline,
        "summary": dict(busy_count=len(live), total_agents=len(ids),
                        total_workers=max(1, min(50, int(total_workers or 1))),
                        scout_total=len(scout_set),
                        reader_total=len(ids) - len(scout_set),
                        scouting=scouting_count > 0, scouting_count=scouting_count,
                        reading_count=len(live) - scouting_count),
    }


def query_factors_library(
    db_path: Path,
    *,
    q: str = "",
    category: str = "",
    verified: str = "",
    page: int = 1,
    page_size: int = 25,
) -> dict[str, Any]:
    page = max(1, int(page))
    page_size = max(1, min(100, int(page_size)))
    out: dict[str, Any] = {
        "total": 0,
        "all_total": 0,
        "verified_total": 0,
        "page": page,
        "page_size": page_size,
        "category_counts": {},
        "items": [],
    }
    if not db_path.is_file():
        return out

    with StateStore(db_path) as store:
        with store.transaction() as conn:
            totals = conn.execute(
                "SELECT COUNT(*), COALESCE(SUM(evidence_verified), 0) FROM factors"
            ).fetchone()
            out["all_total"] = int(totals[0])
            out["verified_total"] = int(totals[1])
            out["category_counts"] = {
                str(r[0]): int(r[1])
                for r in conn.execute(
                    "SELECT category, COUNT(*) FROM factors GROUP BY category"
                ).fetchall()
            }

            where: list[str] = []
            params: list[Any] = []
            if category.strip():
                where.append("f.category = ?")
                params.append(category.strip())
            if verified in ("1", "true", "yes"):
                where.append("f.evidence_verified = 1")
            elif verified in ("0", "false", "no"):
                where.append("f.evidence_verified = 0")
            if q.strip():
                like = f"%{q.strip()}%"
                where.append(
                    "(f.factor_id LIKE ? OR f.name_cn LIKE ? OR f.name_en LIKE ? "
                    "OR f.formula_expr LIKE ? OR f.subcategory LIKE ? "
                    "OR f.work_id LIKE ? OR COALESCE(a.title, '') LIKE ?)"
                )
                params.extend([like] * 7)

            where_sql = (" WHERE " + " AND ".join(where)) if where else ""
            total_row = conn.execute(
                f"SELECT COUNT(*) FROM factors f LEFT JOIN articles a ON f.article_id = a.article_id{where_sql}",
                params,
            ).fetchone()
            out["total"] = int(total_row[0])

            offset = (page - 1) * page_size
            rows = conn.execute(
                f"""SELECT f.factor_id, f.article_id, f.work_id, f.name_cn, f.name_en,
                           f.category, f.subcategory, f.frequency, f.formula_expr,
                           f.trust_tier, f.evidence_verified, f.meta_json, f.ir_json, f.created_at,
                           COALESCE(a.title, '') AS article_title,
                           COALESCE(a.url, '') AS article_url,
                           COALESCE(a.source_kind, '') AS source_kind,
                           COALESCE(a.authors, '') AS article_authors,
                           COALESCE(a.published, '') AS article_published
                    FROM factors f
                    LEFT JOIN articles a ON f.article_id = a.article_id
                    {where_sql}
                    ORDER BY f.created_at DESC, f.factor_id DESC
                    LIMIT ? OFFSET ?""",
                (*params, page_size, offset),
            ).fetchall()

            items: list[dict[str, Any]] = []
            for r in rows:
                d = dict(r)
                try:
                    d["meta"] = json.loads(d.pop("meta_json") or "{}")
                except Exception:
                    d["meta"] = {}
                try:
                    d["ir"] = json.loads(d.pop("ir_json") or "{}")
                except Exception:
                    d["ir"] = {}
                items.append(d)
            out["items"] = items
    return out


def query_operator_gaps(db_path: Path, *, q: str = "", limit: int = 100) -> dict[str, Any]:
    out: dict[str, Any] = {"total": 0, "summary": [], "items": []}
    if not db_path.is_file():
        return out
    with StateStore(db_path) as store:
        with store.transaction() as conn:
            out["total"] = int(conn.execute("SELECT COUNT(*) FROM operator_gaps").fetchone()[0])
            out["summary"] = [
                {
                    "operator_name": r[0],
                    "count": int(r[1]),
                    "suggested_signature": r[2] or "",
                    "required_fields": r[3] or "",
                }
                for r in conn.execute(
                    """SELECT operator_name, COUNT(*) AS cnt,
                              MAX(suggested_signature), MAX(required_fields)
                       FROM operator_gaps
                       GROUP BY operator_name
                       ORDER BY cnt DESC, operator_name ASC
                       LIMIT 40"""
                ).fetchall()
            ]
            where_sql = ""
            params: list[Any] = []
            if q.strip():
                like = f"%{q.strip()}%"
                where_sql = " WHERE operator_name LIKE ? OR factor_name LIKE ? OR formula_expr LIKE ? OR work_id LIKE ?"
                params.extend([like] * 4)
            rows = conn.execute(
                f"""SELECT id, operator_name, suggested_signature, work_id, factor_name,
                           formula_expr, page_ref, required_fields, notes, created_at
                    FROM operator_gaps
                    {where_sql}
                    ORDER BY id DESC LIMIT ?""",
                (*params, max(1, min(300, int(limit)))),
            ).fetchall()
            out["items"] = [dict(r) for r in rows]
    return out


def collect_status_snapshot(
    *,
    db_path: Path,
    runs_dir: Path,
    config_path: Path,
    example_path: Path,
    proc_mgr: ProcessManager,
) -> dict[str, Any]:
    settings = read_safe_settings(config_path, example_path)
    status_file = runs_dir / "status.json"
    file_status = json.loads(status_file.read_text(encoding="utf-8")) if status_file.is_file() else {}
    sched_file = runs_dir / "schedule.json"
    sched_cursor = json.loads(sched_file.read_text(encoding="utf-8")) if sched_file.is_file() else {}
    stop_exists = (runs_dir / "STOP").exists()

    queue: dict[str, int] = {}
    spend: dict[str, Any] = {
        "tokens": 0, "rmb": 0.0, "daily_tokens": 0, "daily_rmb": 0.0,
        "dsh_tokens": 0, "legacy_estimate": 0, "unavailable": 0,
    }
    counts = {"factors": 0, "verified": 0, "blocked": 0, "operator_gaps": 0}
    recent_runs: list[dict[str, Any]] = []
    recent_factors: list[dict[str, Any]] = []
    recent_articles: list[dict[str, Any]] = []
    up_next_articles: list[dict[str, Any]] = []
    active_articles = _read_active_articles(runs_dir)
    tok_breakdown: dict[str, dict[str, int]] = {
        "today": {"prompt_miss": 0, "cached": 0, "completion": 0, "total": 0},
        "total": {"prompt_miss": 0, "cached": 0, "completion": 0, "total": 0},
    }
    token_rate: dict[str, Any] = {
        "tok_per_sec_10s": 0.0,
        "out_per_sec_10s": 0.0,
        "calls_10s": 0,
        "tok_per_sec_60s": 0.0,
        "out_per_sec_60s": 0.0,
        "calls_60s": 0,
        "latest_run_tok_per_sec": 0.0,
        "avg_call_tok_per_sec": 0.0,
        "avg_call_out_tok_per_sec": 0.0,
    }

    if db_path.is_file():
        with StateStore(db_path) as store:
            queue = store.article_status_counts()
            spend = usage(store)
            with store.transaction() as conn:
                f_row = conn.execute("SELECT COUNT(*), COALESCE(SUM(evidence_verified), 0) FROM factors").fetchone()
                counts["factors"] = int(f_row[0])
                counts["verified"] = int(f_row[1])
                counts["blocked"] = int(conn.execute("SELECT COUNT(*) FROM blocked_records").fetchone()[0])
                counts["operator_gaps"] = int(conn.execute("SELECT COUNT(*) FROM operator_gaps").fetchone()[0])

                t_all = conn.execute(
                    "SELECT COALESCE(SUM(prompt_tokens),0), COALESCE(SUM(cached_tokens),0), COALESCE(SUM(completion_tokens),0) FROM telemetry"
                ).fetchone()
                p_all, c_all, o_all = int(t_all[0]), int(t_all[1]), int(t_all[2])
                tok_breakdown["total"] = {
                    "prompt_miss": max(0, p_all - c_all),
                    "cached": c_all,
                    "completion": o_all,
                    "total": p_all + o_all,
                }
                t_day = conn.execute(
                    "SELECT COALESCE(SUM(prompt_tokens),0), COALESCE(SUM(cached_tokens),0), COALESCE(SUM(completion_tokens),0) FROM telemetry WHERE date(created_at,'localtime')=date('now','localtime')"
                ).fetchone()
                p_d, c_d, o_d = int(t_day[0]), int(t_day[1]), int(t_day[2])
                tok_breakdown["today"] = {
                    "prompt_miss": max(0, p_d - c_d),
                    "cached": c_d,
                    "completion": o_d,
                    "total": p_d + o_d,
                }

                # Real-time tok/s metrics from telemetry timestamps
                now_utc = datetime.now(timezone.utc)
                cut_10s = (now_utc - timedelta(seconds=10)).isoformat()
                cut_60s = (now_utc - timedelta(seconds=60)).isoformat()
                r10 = conn.execute(
                    "SELECT COALESCE(SUM(total_tokens),0), COALESCE(SUM(completion_tokens),0), COUNT(*) FROM telemetry WHERE created_at >= ?",
                    (cut_10s,),
                ).fetchone()
                r60 = conn.execute(
                    "SELECT COALESCE(SUM(total_tokens),0), COALESCE(SUM(completion_tokens),0), COUNT(*) FROM telemetry WHERE created_at >= ?",
                    (cut_60s,),
                ).fetchone()
                token_rate["tok_per_sec_10s"] = round(int(r10[0]) / 10.0, 1)
                token_rate["out_per_sec_10s"] = round(int(r10[1]) / 10.0, 1)
                token_rate["calls_10s"] = int(r10[2])
                token_rate["tok_per_sec_60s"] = round(int(r60[0]) / 60.0, 1)
                token_rate["out_per_sec_60s"] = round(int(r60[1]) / 60.0, 1)
                token_rate["calls_60s"] = int(r60[2])

                call_rows = conn.execute(
                    """SELECT total_tokens, completion_tokens, latency_ms
                       FROM telemetry
                       WHERE status = 'ok' AND latency_ms > 0
                       ORDER BY id DESC LIMIT 20"""
                ).fetchall()
                if call_rows:
                    sum_lat_s = sum(float(x[2]) for x in call_rows) / 1000.0
                    if sum_lat_s > 0:
                        token_rate["avg_call_tok_per_sec"] = round(sum(int(x[0]) for x in call_rows) / sum_lat_s, 1)
                        token_rate["avg_call_out_tok_per_sec"] = round(sum(int(x[1]) for x in call_rows) / sum_lat_s, 1)

                recent_runs = [
                    dict(r)
                    for r in conn.execute(
                        """SELECT run_id, mode, model, max_workers, articles_attempted, articles_done,
                                  factors_accepted, records_blocked, operator_gaps_found,
                                  total_tokens, total_cost_rmb, wall_seconds, started_at
                           FROM runs ORDER BY started_at DESC LIMIT 8"""
                    ).fetchall()
                ]
                for rr in recent_runs:
                    ws = float(rr.get("wall_seconds") or 0)
                    tt = int(rr.get("total_tokens") or 0)
                    if ws > 0 and tt > 0:
                        token_rate["latest_run_tok_per_sec"] = round(tt / ws, 1)
                        break

                recent_factors = [
                    dict(r)
                    for r in conn.execute(
                        """SELECT factor_id, name_cn, category, frequency, formula_expr, evidence_verified, created_at
                           FROM factors ORDER BY created_at DESC LIMIT 8"""
                    ).fetchall()
                ]

                recent_articles = [
                    dict(r)
                    for r in conn.execute(
                        """SELECT a.article_id, a.work_id, a.source_kind, a.title, a.url,
                                  a.status, a.page_count, a.error_msg, a.updated_at,
                                  (SELECT COUNT(*) FROM factors f WHERE f.article_id = a.article_id) AS factor_count,
                                  (SELECT COUNT(*) FROM blocked_records b WHERE b.article_id = a.article_id) AS blocked_count,
                                  (SELECT COALESCE(SUM(t.total_tokens), 0) FROM telemetry t WHERE t.article_id = a.article_id) AS tokens
                           FROM articles a
                           WHERE a.status IN ('DONE', 'OCR_NEEDED', 'FAILED')
                           ORDER BY a.updated_at DESC
                           LIMIT 15"""
                    ).fetchall()
                ]

                active_ids = {str(x.get("article_id", "")) for x in active_articles}
                up_next_raw = conn.execute(
                    """SELECT article_id, work_id, source_kind, title, url, status, page_count, updated_at
                       FROM articles
                       WHERE status IN ('READY', 'PENDING')
                       ORDER BY updated_at ASC, article_id ASC
                       LIMIT 20"""
                ).fetchall()
                up_next_articles = [dict(r) for r in up_next_raw if r["article_id"] not in active_ids][:12]

    next_search = sched_cursor.get("next_search") or 0
    cooldown_left = max(0, int(float(next_search) - time.time())) if next_search else 0

    proc_info = proc_mgr.info()
    # Fallback: if an external runner is alive according to status.json pid, reflect it cleanly
    if not proc_info["running"] and _is_pid_alive(file_status.get("pid")):
        proc_info["running"] = True
        proc_info["pid"] = file_status.get("pid")
        proc_info["engine"] = "DSH" if file_status.get("model") == "dsh-headless" else "API"
        proc_info["workers"] = int(((file_status.get("sources") or {}).get("batch") or {}).get("max_workers") or (2 if proc_info["engine"] == "DSH" else 5))
        proc_info["max_engine_workers"] = 2 if proc_info["engine"] == "DSH" else 50

    pool_total = int(proc_info.get("workers") or 0) if proc_info.get("running") else int(settings["console_defaults"]["workers"])
    pool_total = max(1, min(50, pool_total))
    return {
        "phase": file_status.get("phase", "idle"),
        "updated": file_status.get("updated", ""),
        "errors": file_status.get("errors", {}),
        "budget_reason": file_status.get("budget_reason"),
        "pause_reason": file_status.get("pause_reason"),
        "stop_file_present": stop_exists,
        "search_cooldown_seconds": cooldown_left,
        "queue": queue,
        "counts": counts,
        "spend": spend,
        "token_breakdown": tok_breakdown,
        "token_rate": token_rate,
        "active_articles": active_articles,
        "agent_activity": collect_agent_activity(
            db_path, runs_dir, file_status, proc_info,
            active_articles=active_articles,
            scout_workers=settings["scheduler"]["scout_workers"],
            total_workers=pool_total,
        ),
        "recent_articles": recent_articles,
        "up_next_articles": up_next_articles,
        "limits": {
            "daily_rmb": settings["scheduler"]["daily_rmb"],
            "daily_tokens": settings["scheduler"]["daily_tokens"],
            "max_cost_rmb": settings["budget"]["max_cost_rmb"],
            "max_total_tokens": settings["budget"]["max_total_tokens"],
        },
        "process": proc_info,
        "recent_runs": recent_runs,
        "recent_factors": recent_factors,
    }


INDEX_HTML = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>getFactorFromPaper 控制台</title>
<style>
  :root {
    --bg: #0f1318;
    --panel: #161b22;
    --panel-2: #1c222b;
    --border: #2a3340;
    --text: #e6edf3;
    --muted: #8b949e;
    --accent: #3b82f6;
    --accent-hover: #2563eb;
    --green: #22c55e;
    --amber: #f59e0b;
    --red: #ef4444;
    --mono: ui-monospace, SFMono-Regular, Menlo, Consolas, "Liberation Mono", monospace;
    --sans: "Segoe UI", "Microsoft YaHei", system-ui, -apple-system, sans-serif;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0;
    background: var(--bg);
    color: var(--text);
    font-family: var(--sans);
    font-size: 14px;
    line-height: 1.5;
  }
  .wrap { max-width: 1280px; margin: 0 auto; padding: 18px 20px 36px; }
  .topbar {
    display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between;
    gap: 12px; padding-bottom: 14px; border-bottom: 1px solid var(--border); margin-bottom: 16px;
  }
  .brand { display: flex; align-items: center; gap: 10px; }
  .brand h1 { margin: 0; font-size: 18px; font-weight: 600; letter-spacing: -0.2px; }
  .badge {
    display: inline-flex; align-items: center; gap: 6px; padding: 3px 10px; border-radius: 999px;
    font-size: 12px; font-weight: 600; border: 1px solid var(--border); background: var(--panel-2);
  }
  .dot { width: 8px; height: 8px; border-radius: 50%; background: var(--muted); }
  .badge.ok .dot { background: var(--green); }
  .badge.run .dot { background: var(--accent); box-shadow: 0 0 0 3px rgba(59,130,246,.25); }
  .badge.warn .dot { background: var(--amber); }
  .badge.err .dot { background: var(--red); }

  .actions { display: flex; flex-wrap: wrap; gap: 8px; }
  button {
    cursor: pointer; font-family: inherit; font-size: 13px; font-weight: 500;
    padding: 7px 13px; border-radius: 7px; border: 1px solid var(--border);
    background: var(--panel-2); color: var(--text); transition: background .12s, border-color .12s;
  }
  button:hover { background: #242c38; border-color: #3d495b; }
  button.primary { background: var(--accent); border-color: var(--accent); color: #fff; }
  button.primary:hover { background: var(--accent-hover); }
  button.danger { background: rgba(239,68,68,.14); border-color: rgba(239,68,68,.45); color: #fca5a5; }
  button.danger:hover { background: rgba(239,68,68,.24); }
  button:disabled { opacity: .45; cursor: not-allowed; }

  .kpis {
    display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 12px; margin-bottom: 16px;
  }
  @media (max-width: 960px) { .kpis { grid-template-columns: repeat(2, minmax(0, 1fr)); } }
  .card {
    background: var(--panel); border: 1px solid var(--border); border-radius: 10px; padding: 14px 16px;
  }
  .kpi-label { color: var(--muted); font-size: 12px; margin-bottom: 4px; }
  .kpi-val {
    font-family: var(--mono); font-variant-numeric: tabular-nums;
    font-size: 20px; font-weight: 600; margin-bottom: 8px;
  }
  .kpi-sub { font-size: 12px; color: var(--muted); display: flex; justify-content: space-between; gap: 6px; }
  .bar { height: 6px; background: #232b36; border-radius: 999px; overflow: hidden; margin: 6px 0 4px; }
  .bar > span { display: block; height: 100%; background: var(--accent); border-radius: 999px; transition: width .25s; }
  .bar.warn > span { background: var(--amber); }
  .bar.err > span { background: var(--red); }

  .grid { display: grid; grid-template-columns: 440px minmax(0, 1fr); gap: 14px; align-items: start; }
  @media (max-width: 1020px) { .grid { grid-template-columns: 1fr; } }

  .sec-title {
    display: flex; align-items: center; justify-content: space-between;
    font-size: 14px; font-weight: 600; margin: 0 0 12px; padding-bottom: 8px;
    border-bottom: 1px solid var(--border);
  }
  .form-group { margin-bottom: 12px; }
  .form-row { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; }
  label { display: block; font-size: 12px; color: var(--muted); margin-bottom: 4px; }
  input[type="number"], input[type="text"], input[type="password"], select {
    width: 100%; padding: 7px 9px; border-radius: 6px; border: 1px solid var(--border);
    background: var(--bg); color: var(--text); font-family: var(--mono); font-size: 13px;
  }
  input[type="number"]:focus, input[type="text"]:focus, input[type="password"]:focus, select:focus { outline: none; border-color: var(--accent); }
  .key-row { display: flex; gap: 6px; align-items: center; }
  .key-row input { flex: 1; }
  .key-row button { padding: 7px 9px; font-size: 12px; white-space: nowrap; }
  .presets { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 6px; }
  .chip {
    font-size: 11px; padding: 3px 8px; border-radius: 5px; background: var(--panel-2);
    border: 1px solid var(--border); color: var(--muted); cursor: pointer;
  }
  .chip:hover { color: var(--text); border-color: var(--accent); }
  .divider { height: 1px; background: var(--border); margin: 14px 0; }
  .form-footer { display: flex; gap: 8px; flex-wrap: wrap; margin-top: 14px; }
  .toast {
    margin-top: 10px; font-size: 12px; padding: 8px 10px; border-radius: 6px;
    background: var(--panel-2); border: 1px solid var(--border); display: none;
  }
  .toast.show { display: block; }
  .toast.ok { border-color: rgba(34,197,94,.45); color: #86efac; }
  .toast.err { border-color: rgba(239,68,68,.5); color: #fca5a5; }

  .stack { display: flex; flex-direction: column; gap: 14px; }
  table { width: 100%; border-collapse: collapse; font-size: 12px; }
  th, td { text-align: left; padding: 7px 8px; border-bottom: 1px solid #222a35; }
  th { color: var(--muted); font-weight: 500; }
  td.mono { font-family: var(--mono); font-variant-numeric: tabular-nums; }
  .expr { font-family: var(--mono); font-size: 11.5px; color: #93c5fd; word-break: break-all; }
  .logbox {
    background: #0b0e13; border: 1px solid var(--border); border-radius: 7px;
    padding: 10px 12px; font-family: var(--mono); font-size: 11.5px; line-height: 1.45;
    color: #c9d1d9; max-height: 240px; overflow: auto; white-space: pre-wrap; word-break: break-word;
  }
  .pill-row { display: flex; flex-wrap: wrap; gap: 8px; font-size: 12px; color: var(--muted); }
  .pill { background: var(--panel-2); border: 1px solid var(--border); border-radius: 6px; padding: 4px 8px; font-family: var(--mono); }

  /* Antigravity Context-Window Style Dynamic Gauges */
  .gauges { display: grid; grid-template-columns: 1fr 1.25fr; gap: 12px; margin-bottom: 14px; }
  @media (max-width: 960px) { .gauges { grid-template-columns: 1fr; } }
  .gauge-head { display: flex; align-items: center; justify-content: space-between; gap: 8px; margin-bottom: 8px; }
  .gauge-title { font-size: 13px; font-weight: 600; display: flex; align-items: center; gap: 8px; }
  .gauge-num { font-family: var(--mono); font-variant-numeric: tabular-nums; font-size: 13px; font-weight: 600; }
  .seg-tabs { display: inline-flex; background: var(--bg); border: 1px solid var(--border); border-radius: 6px; padding: 2px; gap: 2px; }
  .seg-tab {
    font-size: 11px; padding: 2px 8px; border-radius: 4px; border: none; background: transparent;
    color: var(--muted); cursor: pointer;
  }
  .seg-tab.active { background: var(--panel-2); color: var(--text); font-weight: 600; }

  .ctx-track {
    position: relative; height: 14px; background: #1d2430; border: 1px solid #2b3545;
    border-radius: 999px; overflow: hidden; display: flex;
  }
  .ctx-track.sm { height: 11px; margin-top: 8px; }
  .ctx-seg {
    height: 100%; transition: width .45s cubic-bezier(.22,1,.36,1); position: relative;
  }
  .ctx-seg.time { background: linear-gradient(90deg, #2563eb, #38bdf8); }
  .ctx-seg.time.done { background: linear-gradient(90deg, #16a34a, #22c55e); }
  .ctx-seg.miss { background: #3b82f6; }
  .ctx-seg.hit { background: #10b981; }
  .ctx-seg.out { background: #a855f7; }
  .ctx-track.active::after {
    content: ""; position: absolute; inset: 0; pointer-events: none;
    background: linear-gradient(110deg, transparent 25%, rgba(255,255,255,.14) 50%, transparent 75%);
    background-size: 220% 100%; animation: sheen 2.2s linear infinite;
  }
  @keyframes sheen { 0% { background-position: 200% 0; } 100% { background-position: -200% 0; } }
  .tick {
    position: absolute; top: 0; bottom: 0; width: 1px; background: rgba(255,255,255,.18); pointer-events: none;
  }
  .tick.warn { background: rgba(245,158,11,.55); }
  .tick.crit { background: rgba(239,68,68,.65); }

  .legend {
    display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between;
    gap: 8px; margin-top: 8px; font-size: 11.5px; color: var(--muted);
  }
  .legend-items { display: flex; flex-wrap: wrap; gap: 12px; }
  .lg-item { display: inline-flex; align-items: center; gap: 5px; font-family: var(--mono); }
  .lg-dot { width: 8px; height: 8px; border-radius: 2px; display: inline-block; }
  .delta-pill {
    font-family: var(--mono); font-size: 11px; padding: 1px 6px; border-radius: 4px;
    background: rgba(16,185,129,.16); color: #6ee7b7; border: 1px solid rgba(16,185,129,.35);
    opacity: 0; transition: opacity .35s;
  }
  .delta-pill.show { opacity: 1; }
  .worker-strip {
    margin-top: 10px; padding-top: 8px; border-top: 1px dashed #26303d;
    display: flex; align-items: center; justify-content: space-between; gap: 8px; font-size: 12px;
  }
  .worker-dots { display: inline-flex; flex-wrap: wrap; gap: 3px; max-width: 240px; }
  .w-dot { width: 7px; height: 7px; border-radius: 2px; background: #26303d; }
  .w-dot.on { background: var(--green); box-shadow: 0 0 5px rgba(34,197,94,.5); }
  .w-dot.scout { background: #38bdf8; box-shadow: 0 0 5px rgba(56,189,248,.5); }
  .w-dot.cap { background: #334155; }

  /* Token/s Speed Telemetry & Sparkline */
  .rate-badge {
    display: inline-flex; align-items: center; gap: 4px; padding: 2px 8px; border-radius: 999px;
    font-family: var(--mono); font-size: 11.5px; font-weight: 600;
    background: var(--bg); border: 1px solid var(--border); color: var(--muted);
  }
  .rate-badge.hot {
    background: rgba(56,189,248,.14); border-color: rgba(56,189,248,.45); color: #7dd3fc;
    box-shadow: 0 0 8px rgba(56,189,248,.2);
  }
  .rate-strip {
    margin-top: 10px; padding-top: 8px; border-top: 1px dashed #26303d;
    display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 10px;
    font-size: 11.5px; color: var(--muted); font-family: var(--mono);
  }
  .rate-metrics { display: flex; flex-wrap: wrap; gap: 12px; }
  .rate-metrics strong { color: var(--text); font-weight: 600; }
  .spark {
    display: inline-flex; align-items: flex-end; gap: 2px; height: 22px; padding: 2px 4px;
    background: #0d1117; border: 1px solid #222b38; border-radius: 5px;
  }
  .spark-bar {
    width: 4px; min-height: 2px; border-radius: 1px; background: #334155;
    transition: height .3s ease;
  }
  .spark-bar.hot { background: #38bdf8; }

  /* Live Reading Articles Window */
  #agentRoster { display:grid; grid-template-columns:repeat(auto-fit,minmax(145px,1fr)); gap:5px; max-height:175px; overflow:auto; margin:12px 0; }
  .agent-chip { text-align:left; font:12px/1.6 var(--sans); color:var(--muted); background:var(--bg); border:1px solid var(--border); padding:6px; border-radius:6px; cursor:pointer; }
  .agent-chip[aria-pressed=true] { border-color:var(--accent); background:var(--panel-2); }
  .agent-chip.reading { color:var(--green); }
  .agent-chip.scouting { color:#38d9fa; }
  .reading b, .scouting b { animation:agentPulse 1.6s ease-in-out infinite; }
  @keyframes agentPulse { 50% { opacity:.5; } }
  #agentsPanel .seg-tabs, #agentsPanel h2 { flex-wrap:wrap; }
  #agentSummary, .agent-event small { color:var(--muted); font-size:12px; }
  .agent-event { border-bottom:1px solid var(--border); padding:6px 0; font-size:13px; line-height:1.9; overflow-wrap:anywhere; }
  .agent-event a, .agent-event strong { color:#79b8ff; }
  .art-list { display: flex; flex-direction: column; gap: 8px; max-height: 280px; overflow: auto; }
  .art-item {
    display: flex; align-items: flex-start; justify-content: space-between; gap: 10px;
    padding: 9px 11px; border-radius: 8px; background: var(--panel-2); border: 1px solid var(--border);
  }
  .art-item.live { border-color: rgba(59,130,246,.42); background: rgba(59,130,246,.07); }
  .art-main { min-width: 0; flex: 1; }
  .art-title {
    font-size: 13px; font-weight: 500; color: var(--text); line-height: 1.35;
    display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden;
  }
  .art-title a { color: #93c5fd; text-decoration: none; }
  .art-title a:hover { text-decoration: underline; }
  .art-meta {
    margin-top: 4px; display: flex; flex-wrap: wrap; gap: 8px; font-size: 11.5px;
    color: var(--muted); font-family: var(--mono);
  }
  .stage-tag {
    display: inline-flex; align-items: center; gap: 4px; padding: 2px 7px; border-radius: 5px;
    font-size: 11px; font-weight: 600; font-family: var(--mono); white-space: nowrap;
    background: rgba(59,130,246,.18); color: #93c5fd; border: 1px solid rgba(59,130,246,.4);
  }
  .stage-tag.parse { background: rgba(245,158,11,.15); color: #fcd34d; border-color: rgba(245,158,11,.4); }
  .stage-tag.hook { background: rgba(34,197,94,.16); color: #86efac; border-color: rgba(34,197,94,.4); }
  .stage-tag.repair { background: rgba(168,85,247,.16); color: #d8b4fe; border-color: rgba(168,85,247,.4); }
  .stage-tag.done { background: rgba(34,197,94,.14); color: #86efac; border-color: rgba(34,197,94,.35); }
  .stage-tag.fail { background: rgba(239,68,68,.15); color: #fca5a5; border-color: rgba(239,68,68,.4); }
  .stage-tag.queue { background: rgba(148,163,184,.14); color: #cbd5e1; border-color: rgba(148,163,184,.35); }
  .art-empty {
    padding: 18px 12px; text-align: center; color: var(--muted); font-size: 12.5px;
    border: 1px dashed var(--border); border-radius: 8px;
  }

  /* Clickable KPI & Factor Library Modal */
  .card.clickable { cursor: pointer; transition: border-color .15s, background .15s; }
  .card.clickable:hover { border-color: var(--accent); background: #1a212b; }
  .modal-backdrop {
    position: fixed; inset: 0; z-index: 999; background: rgba(7,10,15,.78);
    backdrop-filter: blur(4px); display: none; align-items: center; justify-content: center; padding: 18px;
  }
  .modal-backdrop.open { display: flex; }
  .modal {
    width: min(1320px, 100%); height: min(88vh, 860px); background: var(--panel);
    border: 1px solid #354152; border-radius: 12px; display: flex; flex-direction: column;
    overflow: hidden; box-shadow: 0 24px 60px rgba(0,0,0,.55);
  }
  .modal-head {
    display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 10px;
    padding: 13px 18px; border-bottom: 1px solid var(--border); background: #131820;
  }
  .modal-head h2 { margin: 0; font-size: 16px; font-weight: 600; display: flex; align-items: center; gap: 10px; }
  .modal-toolbar {
    padding: 11px 18px; border-bottom: 1px solid var(--border); display: flex; flex-wrap: wrap;
    align-items: center; gap: 10px; background: var(--panel);
  }
  .modal-toolbar input[type="text"] { width: 280px; max-width: 100%; }
  .cat-chips { display: flex; flex-wrap: wrap; gap: 6px; }
  .cat-chip {
    font-size: 12px; padding: 4px 10px; border-radius: 999px; border: 1px solid var(--border);
    background: var(--panel-2); color: var(--muted); cursor: pointer;
  }
  .cat-chip.active { background: rgba(59,130,246,.22); border-color: var(--accent); color: #fff; font-weight: 600; }
  .modal-body {
    flex: 1; min-height: 0; display: grid; grid-template-columns: minmax(0, 1.35fr) minmax(320px, 0.9fr);
  }
  @media (max-width: 980px) { .modal-body { grid-template-columns: 1fr; } }
  .modal-list { overflow: auto; border-right: 1px solid var(--border); padding: 0 14px 14px; }
  .modal-detail { overflow: auto; padding: 14px 16px; background: #12171f; }
  .modal-list tr.sel { background: rgba(59,130,246,.16); }
  .modal-list tbody tr { cursor: pointer; }
  .modal-list tbody tr:hover { background: rgba(59,130,246,.09); }
  .pager {
    display: flex; align-items: center; justify-content: space-between; gap: 10px;
    padding: 10px 18px; border-top: 1px solid var(--border); background: #131820; font-size: 12px; color: var(--muted);
  }
  .detail-kv { display: grid; grid-template-columns: 110px minmax(0, 1fr); gap: 6px 10px; font-size: 12px; margin-top: 10px; }
  .detail-kv .dk { color: var(--muted); }
  .detail-kv .dv { color: var(--text); word-break: break-word; font-family: var(--mono); }
  .dsl-box {
    background: #0a0e14; border: 1px solid #2b3648; border-radius: 7px; padding: 10px 12px;
    font-family: var(--mono); font-size: 12.5px; color: #93c5fd; word-break: break-all; margin: 8px 0;
  }
  .ev-box {
    background: rgba(16,185,129,.08); border: 1px solid rgba(16,185,129,.3); border-radius: 7px;
    padding: 8px 10px; font-size: 12px; color: #d1fae5; margin-top: 8px; line-height: 1.5;
  }
</style>
</head>
<body>
<div class="wrap">
  <div class="topbar">
    <div class="brand">
      <h1>getFactorFromPaper 控制台</h1>
      <span id="statusBadge" class="badge"><span class="dot"></span><span id="statusText">加载中...</span></span>
      <span id="procMeta" style="font-size:12px;color:var(--muted);font-family:var(--mono);"></span>
    </div>
    <div class="actions">
      <button id="btnStart" class="primary" onclick="startRun()">▶ 保存并启动</button>
      <button id="btnStop" class="danger" onclick="stopRun()">■ 优雅暂停</button>
      <button onclick="openScoutModal()">🔍 找论文 Agent <span id="btnScoutCnt" style="font-family:var(--mono);opacity:.85;">(5)</span></button>
      <button onclick="openFactorLib('factors')">📚 查看因子库 <span id="btnLibCnt" style="font-family:var(--mono);opacity:.85;">(0)</span></button>
      <button onclick="collectOnce()">↓ 仅联网采集一轮</button>
      <button onclick="resetCooldown()">↻ 清除搜索冷却</button>
      <button onclick="exportReports()">📄 导出 CSV 与周报</button>
    </div>
  </div>

  <!-- Antigravity-Style Live Time & Token Window Gauges -->
  <div class="gauges">
    <div class="card">
      <div class="gauge-head">
        <div class="gauge-title"><span>⏱ 运行时间窗口</span></div>
        <div class="gauge-num" id="timePctLabel">未定时 / 空闲</div>
      </div>
      <div class="ctx-track" id="timeTrack">
        <div class="ctx-seg time" id="timeSeg" style="width:0%"></div>
        <div class="tick" style="left:25%"></div>
        <div class="tick" style="left:50%"></div>
        <div class="tick" style="left:75%"></div>
      </div>
      <div class="legend">
        <span id="timeElapsed" style="font-family:var(--mono);">已运行 00:00:00</span>
        <span id="timeRemain" style="font-family:var(--mono);">剩余 --:--:--</span>
      </div>
      <div class="worker-strip">
        <span id="workerSummary" style="color:var(--muted);">活跃并发 Agent: 0</span>
        <span class="worker-dots" id="workerDots"></span>
      </div>
    </div>

    <div class="card">
      <div class="gauge-head">
        <div class="gauge-title">
          <span>📊 Token 消耗窗口</span>
          <span class="seg-tabs">
            <button id="tabToday" class="seg-tab active" onclick="setTokScope('today')">今日</button>
            <button id="tabTotal" class="seg-tab" onclick="setTokScope('total')">累计</button>
          </span>
          <span id="tokRateBadge" class="rate-badge" title="实时每秒 Token 消耗速率">⚡ 0 tok/s</span>
          <span id="tokDeltaPill" class="delta-pill">+0 tok</span>
        </div>
        <div class="gauge-num" id="tokWindowHeadline">0 / 60.00M (0.00%)</div>
      </div>
      <!-- Track 1: Quota occupancy (true-to-scale against cap) -->
      <div class="ctx-track" id="tokQuotaTrack" title="相对总上限的真实配额占用">
        <div class="ctx-seg miss" id="tqMiss" style="width:0%"></div>
        <div class="ctx-seg hit" id="tqHit" style="width:0%"></div>
        <div class="ctx-seg out" id="tqOut" style="width:0%"></div>
        <div class="tick warn" style="left:75%" title="75% 预警线"></div>
        <div class="tick crit" style="left:90%" title="90% 熔断警戒线"></div>
      </div>
      <!-- Track 2: Consumed token composition breakdown (100% normalized like Context Window) -->
      <div class="ctx-track sm" id="tokCompTrack" title="已消耗 Token 构成比例（Input未缓存 / 缓存命中 / Output）">
        <div class="ctx-seg miss" id="tcMiss" style="width:0%"></div>
        <div class="ctx-seg hit" id="tcHit" style="width:0%"></div>
        <div class="ctx-seg out" id="tcOut" style="width:0%"></div>
      </div>
      <div class="legend">
        <div class="legend-items">
          <span class="lg-item"><i class="lg-dot" style="background:#3b82f6"></i><span id="lgMiss">Input未缓存 0</span></span>
          <span class="lg-item"><i class="lg-dot" style="background:#10b981"></i><span id="lgHit">缓存命中 0</span></span>
          <span class="lg-item"><i class="lg-dot" style="background:#a855f7"></i><span id="lgOut">Output 0</span></span>
        </div>
        <span id="lgCost" style="font-family:var(--mono);color:var(--text);">¥0.0000 / ¥100</span>
      </div>
      <div class="rate-strip">
        <div class="rate-metrics">
          <span>近10s: <strong id="rt10">0 tok/s</strong></span>
          <span>近60s: <strong id="rt60">0 tok/s</strong></span>
          <span>上批均速: <strong id="rtRun">0 tok/s</strong></span>
          <span>单次生成: <strong id="rtCall">0 tok/s</strong></span>
        </div>
        <div class="spark" id="rateSpark" title="最近 20 次采样每秒 Token 吞吐趋势"></div>
      </div>
    </div>
  </div>

  <div class="kpis">
    <div class="card">
      <div class="kpi-label">今日费用 / 每日上限</div>
      <div class="kpi-val" id="kpiDailyRmb">¥0.00 / ¥100.00</div>
      <div class="bar" id="barDailyRmb"><span style="width:0%"></span></div>
      <div class="kpi-sub"><span id="kpiDailyPct">0%</span><span id="kpiDailyTok">0 / 60M tok</span></div>
    </div>
    <div class="card">
      <div class="kpi-label">累计费用 / 累计上限</div>
      <div class="kpi-val" id="kpiTotalRmb">¥0.00 / ¥100.00</div>
      <div class="bar" id="barTotalRmb"><span style="width:0%"></span></div>
      <div class="kpi-sub"><span id="kpiTotalPct">0%</span><span id="kpiTotalTok">0 / 60M tok</span></div>
    </div>
    <div class="card clickable" onclick="openFactorLib('factors')" title="点击打开完整标准因子库浏览器">
      <div class="kpi-label">合格因子库（18字段 C级 · 点击查看）</div>
      <div class="kpi-val" id="kpiFactors">0 条</div>
      <div class="kpi-sub"><span id="kpiVerified">证据核验 0</span><span id="kpiGaps">算子缺口 0</span></div>
    </div>
    <div class="card">
      <div class="kpi-label">文献队列与冷却</div>
      <div class="kpi-val" id="kpiQueue">DONE 0</div>
      <div class="kpi-sub"><span id="kpiReady">待跑 0 / 拦截 0</span><span id="kpiCooldown">搜索就绪</span></div>
    </div>
  </div>

  <div class="grid">
    <!-- Left: Interactive Controls -->
    <div class="card">
      <h2 class="sec-title"><span>参数与额度配置</span><span id="providerHint" style="font-size:11px;color:var(--muted);font-weight:400;"></span></h2>

      <div class="form-group">
        <div class="form-row">
          <div>
            <label for="daily_rmb">每日费用上限 (RMB)</label>
            <input id="daily_rmb" type="number" step="1" min="0.1" max="10000" />
          </div>
          <div>
            <label for="max_cost_rmb">累计费用上限 (RMB)</label>
            <input id="max_cost_rmb" type="number" step="1" min="0.1" max="10000" />
          </div>
        </div>
        <div class="presets">
          <span class="chip" onclick="setBudgetPreset(20)">预算 ¥20</span>
          <span class="chip" onclick="setBudgetPreset(50)">预算 ¥50</span>
          <span class="chip" onclick="setBudgetPreset(100)">预算 ¥100</span>
          <span class="chip" onclick="setBudgetPreset(200)">预算 ¥200</span>
        </div>
      </div>

      <div class="form-group">
        <div class="form-row">
          <div>
            <label for="daily_tokens">每日 Token 上限</label>
            <input id="daily_tokens" type="number" step="1000000" min="10000" />
          </div>
          <div>
            <label for="max_total_tokens">累计 Token 上限</label>
            <input id="max_total_tokens" type="number" step="1000000" min="10000" />
          </div>
        </div>
      </div>

      <div class="divider"></div>

      <div class="form-group">
        <div class="form-row">
          <div>
            <label for="engine">执行引擎</label>
            <select id="engine" onchange="onEngineChange()">
              <option value="DSH">DSH 本机内置 (1214, 1-2并发)</option>
              <option value="API">DeepSeek API / 本地1214 (1-50并发)</option>
            </select>
          </div>
          <div>
            <label for="workers">并发 Worker 数</label>
            <input id="workers" type="number" step="1" min="1" max="50" />
          </div>
        </div>
      </div>

      <div class="form-group" id="apiConfigBox" style="background:var(--panel-2);border:1px solid var(--border);border-radius:8px;padding:10px;">
        <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px;">
          <span style="font-size:12px;font-weight:600;">🔑 API 接口与密钥（仅存于本地 config.json）</span>
          <span id="keyStatusBadge" style="font-size:11px;font-family:var(--mono);color:var(--muted);">未配置</span>
        </div>
        <div class="form-group" style="margin-bottom:8px;">
          <label for="api_key">API Key（留空则保持已存密钥不变）</label>
          <div class="key-row">
            <input id="api_key" type="password" autocomplete="off" placeholder="sk-..." />
            <button type="button" onclick="toggleKeyVis()" title="显示/隐藏">👁</button>
            <button type="button" onclick="testApiConn()" title="发一条最小请求验证连通性">测试</button>
            <button type="button" class="danger" onclick="clearApiKey()" title="清除本地保存的 Key">清除</button>
          </div>
        </div>
        <div class="form-row">
          <div>
            <label for="base_url">Base URL</label>
            <input id="base_url" type="text" placeholder="https://api.deepseek.com/v1" />
          </div>
          <div>
            <label for="model_name">模型名 (Model)</label>
            <input id="model_name" type="text" placeholder="deepseek-flash" />
          </div>
        </div>
        <div class="presets">
          <span class="chip" onclick="setProviderPreset('https://api.deepseek.com/v1', 'deepseek-flash', true, false)">官方 DeepSeek Flash (1214)</span>
          <span class="chip" onclick="setProviderPreset('https://api.deepseek.com/v1', 'deepseek-chat', true, false)">官方 deepseek-chat</span>
          <span class="chip" onclick="setProviderPreset('http://127.0.0.1:8000/v1', 'deepseek-v4.1-flash-1214', false, true)">本地 1214 模板</span>
        </div>
        <div style="display:flex;flex-wrap:wrap;gap:14px;margin-top:8px;">
          <label style="display:inline-flex;align-items:center;gap:6px;margin:0;cursor:pointer;color:var(--text);font-size:12px;">
            <input id="allow_self_signed_ssl" type="checkbox" /> 允许自签名 HTTPS 证书（内网网关）
          </label>
          <label style="display:inline-flex;align-items:center;gap:6px;margin:0;cursor:pointer;color:var(--text);font-size:12px;">
            <input id="bypass_proxy" type="checkbox" /> 直连该接口（绕过本机代理）
          </label>
        </div>
      </div>

      <div class="form-group">
        <div class="form-row">
          <div>
            <label for="duration_minutes">连续运行时长 (分钟, 0=不限时)</label>
            <input id="duration_minutes" type="number" step="10" min="0" max="10080" />
          </div>
          <div>
            <label for="interval">轮询间隔 (秒)</label>
            <input id="interval" type="number" step="10" min="10" max="86400" />
          </div>
        </div>
        <div class="presets">
          <span class="chip" onclick="setDurationPreset(30)">30分钟</span>
          <span class="chip" onclick="setDurationPreset(120)">2小时</span>
          <span class="chip" onclick="setDurationPreset(240)">4小时</span>
          <span class="chip" onclick="setDurationPreset(480)">8小时</span>
          <span class="chip" onclick="setDurationPreset(0)">不限时连续跑</span>
        </div>
      </div>

      <div class="form-group">
        <div class="form-row">
          <div>
            <label for="limit">每轮最多提取篇数</label>
            <input id="limit" type="number" step="1" min="1" max="200" />
          </div>
          <div>
            <label for="search_hours">主动搜论文间隔 (小时)</label>
            <input id="search_hours" type="number" step="0.25" min="0.05" max="168" />
          </div>
        </div>
      </div>

      <div class="form-group">
        <div class="form-row">
          <div>
            <label for="search_results">单次 arXiv 检索条数</label>
            <input id="search_results" type="number" step="10" min="1" max="500" />
          </div>
          <div>
            <label for="max_backlog">队列积压暂停阈值</label>
            <input id="max_backlog" type="number" step="10" min="10" max="5000" />
          </div>
        </div>
      </div>

      <div class="form-group">
        <div class="form-row">
          <div>
            <label for="report_downloads">东财研报每轮自动下载数 (0=仅线索)</label>
            <input id="report_downloads" type="number" step="1" min="0" max="50" />
          </div>
          <div>
            <label for="report_hour">每日自动日报时刻 (0-23时)</label>
            <input id="report_hour" type="number" step="1" min="0" max="23" />
          </div>
        </div>
      </div>

      <div class="form-group">
        <label style="display:inline-flex;align-items:center;gap:8px;cursor:pointer;color:var(--text);font-size:12.5px;">
          <input id="continuous_search" type="checkbox" />
          <span>🔥 空队列不间断续搜（队列读完后不等冷却，5路采集 Agent 自动翻页续搜，遇429自动退避）</span>
        </label>
      </div>

      <div class="form-footer">
        <button onclick="saveConfig()">💾 仅保存配置</button>
        <button class="primary" onclick="startRun()">▶ 保存并按上述时长启动</button>
      </div>
      <div id="toast" class="toast"></div>
    </div>

    <!-- Right: Live Monitor & Logs -->
    <div class="stack">
      <div class="card" id="agentsPanel">
        <h2 class="sec-title">
          <span>🤖 Agent 状态与活动轨迹</span>
          <span style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
            <span class="pill" id="agentSummary"></span>
            <button type="button" style="padding:3px 9px;font-size:12px;" onclick="openScoutModal()">🔍 调找论文数量</button>
          </span>
        </h2>
        <div class="seg-tabs">
          <button class="seg-tab active" data-view="all">全部动态</button>
          <button class="seg-tab" data-view="busy">正在忙 (<span id="agentBusy">0</span>)</button>
          <button class="seg-tab" data-view="scout">找文章 (scout)</button>
          <button class="seg-tab" data-view="read">读论文 (agents)</button>
        </div>
        <div id="agentRoster" aria-label="Agent 名册"></div>
        <button class="seg-tab" id="agentClear" hidden>清除筛选</button>
        <div class="art-list" id="agentTimeline" aria-label="过去与现在活动时间线"></div>
      </div>
      <div class="card" id="articlesPanel">
        <h2 class="sec-title">
          <span style="display:flex;align-items:center;gap:10px;">
            <span>📖 现在在看什么文章</span>
            <span class="seg-tabs">
              <button id="artTabActive" class="seg-tab active" onclick="setArtTab('active')">正在阅读 (<span id="cntArtActive">0</span>)</button>
              <button id="artTabRecent" class="seg-tab" onclick="setArtTab('recent')">刚读完 (<span id="cntArtRecent">0</span>)</button>
              <button id="artTabNext" class="seg-tab" onclick="setArtTab('next')">排队待读 (<span id="cntArtNext">0</span>)</button>
            </span>
          </span>
          <span id="artPhaseHint" style="font-size:12px;color:var(--muted);font-weight:400;">实时同步</span>
        </h2>
        <div class="art-list" id="articlesList">
          <div class="art-empty">等待加载文章阅读状态...</div>
        </div>
      </div>

      <div class="card">
        <h2 class="sec-title"><span>实时运行日志 (runs/console_runner.log)</span><span id="errSummary" style="font-size:12px;color:var(--amber);font-weight:400;"></span></h2>
        <div class="pill-row" id="queuePills" style="margin-bottom:10px;"></div>
        <div class="logbox" id="logBox">等待日志输出...</div>
      </div>

      <div class="card">
        <h2 class="sec-title"><span>最近批次记录</span><span style="font-size:12px;color:var(--muted);font-weight:400;">每 3 秒自动刷新</span></h2>
        <div style="overflow-x:auto;">
          <table>
            <thead>
              <tr><th>开始时间</th><th>Run ID</th><th>模型</th><th>并发</th><th>完成</th><th>入库/拦截/缺口</th><th>Tokens</th><th>估算费用</th><th>耗时</th></tr>
            </thead>
            <tbody id="runsBody"></tbody>
          </table>
        </div>
      </div>

      <div class="card">
        <h2 class="sec-title">
          <span>最新入库标准因子</span>
          <span style="display:flex;align-items:center;gap:10px;">
            <span style="font-size:12px;color:var(--muted);font-weight:400;">runs/outputs/factors_meta.csv</span>
            <button type="button" style="padding:3px 9px;font-size:12px;" onclick="openFactorLib('factors')">📚 查看全部因子库 →</button>
          </span>
        </h2>
        <div style="overflow-x:auto;">
          <table>
            <thead>
              <tr><th>入库时间</th><th>因子名</th><th>大类/频率</th><th>标准 DSL 表达式</th><th>证据</th></tr>
            </thead>
            <tbody id="factorsBody"></tbody>
          </table>
        </div>
      </div>
    </div>
  </div>
</div>

<!-- Scout Workers Adjuster Modal -->
<div id="scoutModal" class="modal-backdrop" onclick="if (event.target === this) closeScoutModal()">
  <div class="modal" style="width:min(640px,100%);height:auto;max-height:88vh;" role="dialog" aria-modal="true" aria-label="分配找论文与读论文 Agent 比例">
    <div class="modal-head">
      <h2>🔍 分配找论文 / 读论文 Agent 比例</h2>
      <button type="button" class="danger" onclick="closeScoutModal()">✕ 关闭</button>
    </div>
    <div style="padding:18px 20px;overflow:auto;">
      <div style="display:flex;align-items:center;justify-content:space-between;gap:12px;margin-bottom:8px;">
        <label for="scoutRange" style="margin:0;color:var(--text);font-size:13.5px;font-weight:600;" id="scoutPoolTitle">总并发池 50 个 Agent 中的找论文名额</label>
        <input id="scout_workers_modal" type="number" min="1" max="20" step="1" style="width:84px;text-align:center;font-size:15px;font-weight:700;" oninput="syncScoutPreview(this.value)" />
      </div>
      <input id="scoutRange" type="range" min="1" max="20" step="1" value="5" style="width:100%;accent-color:var(--accent);cursor:pointer;" oninput="syncScoutPreview(this.value)" />
      <!-- Visual 2-Segment Pool Split Bar -->
      <div style="margin:12px 0 6px;">
        <div class="ctx-track" style="height:14px;">
          <div class="ctx-seg" id="splitScoutSeg" style="width:10%;background:#38bdf8;"></div>
          <div class="ctx-seg" id="splitReaderSeg" style="width:90%;background:#22c55e;"></div>
        </div>
        <div class="legend" style="margin-top:6px;">
          <span class="lg-item"><i class="lg-dot" style="background:#38bdf8"></i><span id="splitScoutLabel">找论文 5 个</span></span>
          <span class="lg-item"><i class="lg-dot" style="background:#22c55e"></i><span id="splitReaderLabel">读论文扒因子 45 个</span></span>
          <span id="splitTotalLabel" style="font-family:var(--mono);color:var(--text);">合计 50 个 Agent</span>
        </div>
      </div>
      <div class="presets" style="margin:10px 0 14px;">
        <span class="chip" onclick="syncScoutPreview(1)">1 找 / 其余读</span>
        <span class="chip" onclick="syncScoutPreview(3)">3 找 / 其余读</span>
        <span class="chip" onclick="syncScoutPreview(5)">5 找 / 其余读（推荐）</span>
        <span class="chip" onclick="syncScoutPreview(10)">10 找 / 其余读</span>
        <span class="chip" onclick="syncScoutPreview(15)">15 找 / 其余读</span>
        <span class="chip" onclick="syncScoutPreview(20)">20 找 / 其余读</span>
      </div>
      <div style="background:var(--panel-2);border:1px solid var(--border);border-radius:8px;padding:12px 14px;margin-bottom:14px;">
        <div id="scoutAllocSummary" style="font-size:12.5px;color:var(--text);font-weight:600;margin-bottom:8px;"></div>
        <div id="scoutAllocChips" class="pill-row"></div>
        <div style="margin-top:10px;font-size:11.5px;color:var(--muted);line-height:1.5;">
          说明：总 Agent 池始终严格等于左侧设定的「并发 Worker 数」（例如 <strong>50</strong> 个）。从中划出 <strong>X</strong> 个专门负责找文章，剩余 <strong>50 - X</strong> 个专门负责读论文扒因子（两者之和固定为总并发池，不会超出）。arXiv 固定 1 路防 429，其余找论文名额分给 Crossref 多关键词并发与东财/本地。运行中修改后<strong>下轮自动热生效</strong>。
        </div>
      </div>
      <label style="display:inline-flex;align-items:center;gap:8px;cursor:pointer;color:var(--text);font-size:12.5px;margin-bottom:14px;">
        <input id="scoutModalContinuous" type="checkbox" />
        <span>🔥 开启空队列不间断续搜（读完立刻再找，不等搜索冷却）</span>
      </label>
      <div style="display:flex;justify-content:flex-end;gap:8px;">
        <button type="button" onclick="closeScoutModal()">取消</button>
        <button type="button" class="primary" onclick="applyScoutWorkers()">💾 保存并立即应用</button>
      </div>
    </div>
  </div>
</div>

<!-- Factor Library & Operator Gaps Explorer Modal -->
<div id="factorLibModal" class="modal-backdrop" onclick="if (event.target === this) closeFactorLib()">
  <div class="modal" role="dialog" aria-modal="true" aria-label="标准因子库浏览器">
    <div class="modal-head">
      <h2>
        <span>📚 因子库浏览器</span>
        <span class="seg-tabs">
          <button id="libTabFactors" class="seg-tab active" onclick="switchLibTab('factors')">标准因子库 (<span id="libTotalCnt">0</span>)</button>
          <button id="libTabGaps" class="seg-tab" onclick="switchLibTab('gaps')">算子缺口库 (<span id="libGapCnt">0</span>)</button>
        </span>
      </h2>
      <div style="display:flex;gap:8px;align-items:center;">
        <a href="/api/download/factors.csv" style="text-decoration:none;"><button type="button">⬇ 下载 18字段 CSV</button></a>
        <button type="button" onclick="loadLibData()">↻ 刷新</button>
        <button type="button" class="danger" onclick="closeFactorLib()">✕ 关闭</button>
      </div>
    </div>

    <div class="modal-toolbar" id="libToolbar">
      <input id="libSearch" type="text" placeholder="搜索因子名 / DSL表达式 / 论文标题 / Work ID..." oninput="onLibSearchInput()" />
      <div class="cat-chips" id="libCatChips"></div>
      <label id="libVerifiedWrap" style="display:inline-flex;align-items:center;gap:6px;margin:0;cursor:pointer;color:var(--text);font-size:12px;">
        <input id="libOnlyVerified" type="checkbox" onchange="libState.page=1;loadLibData()" /> 仅看证据核验 ✓
      </label>
    </div>

    <div class="modal-body" id="libFactorsView">
      <div class="modal-list">
        <table>
          <thead>
            <tr>
              <th>入库时间</th>
              <th>因子名称</th>
              <th>大类 / 频率</th>
              <th>标准 DSL 表达式</th>
              <th>证据</th>
            </tr>
          </thead>
          <tbody id="libFactorsBody"></tbody>
        </table>
      </div>
      <div class="modal-detail" id="libFactorDetail">
        <div class="art-empty">点击左侧任意因子查看完整 18 字段公司标准元数据、原文证据与来源论文。</div>
      </div>
    </div>

    <div class="modal-body" id="libGapsView" style="display:none;">
      <div class="modal-list">
        <div style="padding:10px 0 6px;font-size:12px;color:var(--muted);">高频缺失算子排行（按论文命中次数）</div>
        <table>
          <thead>
            <tr><th>算子名</th><th>命中次数</th><th>建议签名</th><th>依赖字段</th></tr>
          </thead>
          <tbody id="libGapsSummaryBody"></tbody>
        </table>
      </div>
      <div class="modal-detail">
        <div style="font-size:12px;color:var(--muted);margin-bottom:8px;">最近算子缺口工单明细</div>
        <div id="libGapsDetailList" class="art-list" style="max-height:none;"></div>
      </div>
    </div>

    <div class="pager" id="libPager">
      <span id="libPagerInfo">第 1 页</span>
      <div style="display:flex;gap:8px;">
        <button id="libPrevBtn" type="button" onclick="changeLibPage(-1)">← 上一页</button>
        <button id="libNextBtn" type="button" onclick="changeLibPage(1)">下一页 →</button>
      </div>
    </div>
  </div>
</div>

<script>
const $ = (id) => document.getElementById(id);
const fmtNum = (n) => Number(n || 0).toLocaleString('en-US');
const fmtTokM = (n) => {
  const v = Number(n || 0);
  if (v >= 1e6) return (v / 1e6).toFixed(2) + 'M';
  if (v >= 1e3) return (v / 1e3).toFixed(1) + 'K';
  return String(v);
};
const fmtHMS = (sec) => {
  const s = Math.max(0, Math.floor(sec || 0));
  const h = String(Math.floor(s / 3600)).padStart(2, '0');
  const m = String(Math.floor((s % 3600) / 60)).padStart(2, '0');
  const r = String(s % 60).padStart(2, '0');
  return `${h}:${m}:${r}`;
};
const fmtLocalTime = (iso) => {
  if (!iso) return '-';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return String(iso);
  const mm = String(d.getMonth() + 1).padStart(2, '0');
  const dd = String(d.getDate()).padStart(2, '0');
  const hh = String(d.getHours()).padStart(2, '0');
  const mi = String(d.getMinutes()).padStart(2, '0');
  const ss = String(d.getSeconds()).padStart(2, '0');
  return `${mm}-${dd} ${hh}:${mi}:${ss}`;
};
const escHtml = (s) => String(s == null ? '' : s)
  .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
  .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
const fmtRate = (v) => {
  const n = Number(v || 0);
  if (n >= 10000) return (n / 1000).toFixed(1) + 'K tok/s';
  if (n >= 1000) return (n / 1000).toFixed(2) + 'K tok/s';
  return Math.round(n) + ' tok/s';
};

let tokScope = 'today';
let artTab = 'active';
let lastStatus = null;
let lastTotalTokensSeen = null;
let lastStatusPollMs = 0;
let lastInstantRate = 0;
let rateHistory = new Array(20).fill(0);
let clockOffsetMs = 0;

const CATS = ['基础因子', '技术因子', '基本面因子', '风险因子', '情绪因子'];
const libState = {
  open: false,
  tab: 'factors',
  q: '',
  category: '',
  verified: '',
  page: 1,
  pageSize: 25,
  total: 0,
  items: [],
  selectedId: null,
  timer: null,
};

let agentView = 'all';
let selectedAgent = '';

function tickAgents() {
  document.querySelectorAll('#agentsPanel [data-start]').forEach(el => {
    const seconds = Math.max(0, Math.floor(Date.now()/1000 - Number(el.dataset.start)));
    el.innerHTML = escHtml(seconds + 's');
  });
}

let scoutWorkersConfigured = 5;

function buildScoutIdsPreview(n) {
  const k = Math.max(1, Math.min(20, Math.round(Number(n) || 5)));
  if (k === 1) return ['scout-arxiv'];
  if (k === 2) return ['scout-arxiv', 'scout-crossref-1'];
  if (k === 3) return ['scout-arxiv', 'scout-crossref-1', 'scout-eastmoney'];
  if (k === 4) return ['scout-arxiv', 'scout-crossref-1', 'scout-crossref-2', 'scout-eastmoney'];
  const out = ['scout-arxiv', 'scout-eastmoney', 'scout-local'];
  for (let i = 1; i <= k - 3; i++) out.push(`scout-crossref-${i}`);
  return out;
}

function currentPoolTotal() {
  const proc = (lastStatus && lastStatus.process) || {};
  if (proc.running && Number(proc.workers) > 0) return Math.max(1, Math.min(50, Math.round(Number(proc.workers))));
  return Math.max(1, Math.min(50, Math.round(Number($('workers').value) || 50)));
}

function splitPool(totalW, scoutW) {
  const total = Math.max(1, Math.min(50, Math.round(Number(totalW) || 1)));
  if (total === 1) return { scouts: 1, readers: 1, total: 1, maxScouts: 1 };
  const maxScouts = Math.min(20, total - 1);
  const scouts = Math.max(1, Math.min(maxScouts, Math.round(Number(scoutW) || 1)));
  return { scouts, readers: total - scouts, total, maxScouts };
}

function syncScoutPreview(val) {
  const totalW = currentPoolTotal();
  const sp = splitPool(totalW, val);
  $('scoutRange').max = sp.maxScouts;
  $('scout_workers_modal').max = sp.maxScouts;
  $('scoutRange').value = sp.scouts;
  $('scout_workers_modal').value = sp.scouts;
  $('scoutPoolTitle').textContent = `总并发池 ${sp.total} 个 Agent 中的找论文名额（1 ~ ${sp.maxScouts}）`;

  const sPct = sp.total > 1 ? (sp.scouts / sp.total * 100) : 50;
  const rPct = 100 - sPct;
  $('splitScoutSeg').style.width = sPct.toFixed(1) + '%';
  $('splitReaderSeg').style.width = rPct.toFixed(1) + '%';
  $('splitScoutLabel').textContent = `找论文 ${sp.scouts} 个`;
  $('splitReaderLabel').textContent = sp.total === 1 ? '读论文 1 个（与找论文串行复用）' : `读论文扒因子 ${sp.readers} 个`;
  $('splitTotalLabel').textContent = `总池 ${sp.total} 个 Agent`;

  const ids = buildScoutIdsPreview(sp.scouts);
  const crCnt = ids.filter(x => x.startsWith('scout-crossref-')).length;
  const hasEm = ids.includes('scout-eastmoney') ? 1 : 0;
  const hasLoc = ids.includes('scout-local') ? 1 : 0;
  $('scoutAllocSummary').textContent = `找论文分工：1×arXiv${hasEm ? ' + 1×东财研报' : ''}${hasLoc ? ' + 1×本地/BibTeX' : ''}${crCnt ? ` + ${crCnt}×Crossref并发` : ''}（剩余 ${sp.readers} 个专门读论文扒因子）`;
  $('scoutAllocChips').innerHTML = ids.map(id => `<span class="pill" style="color:#7dd3fc;border-color:rgba(56,189,248,.4);">${escHtml(id)}</span>`).join('');
}

function openScoutModal() {
  syncScoutPreview(scoutWorkersConfigured);
  $('scoutModalContinuous').checked = !!$('continuous_search').checked;
  $('scoutModal').classList.add('open');
}

function closeScoutModal() {
  $('scoutModal').classList.remove('open');
}

async function applyScoutWorkers() {
  const sp = splitPool(currentPoolTotal(), $('scout_workers_modal').value);
  const n = sp.scouts;
  const cont = !!$('scoutModalContinuous').checked;
  try {
    await api('/api/config', {
      method: 'POST',
      body: JSON.stringify({ scheduler: { scout_workers: n, continuous_search: cont } }),
    });
    scoutWorkersConfigured = n;
    $('continuous_search').checked = cont;
    $('btnScoutCnt').textContent = `(${n}/${sp.total})`;
    closeScoutModal();
    showToast(`✓ 已分配总池 ${sp.total} 个 Agent = ${n} 找论文 + ${sp.readers} 读论文（${cont ? '不间断续搜已开启' : '按间隔搜索'}），下轮自动热生效！`, true);
    await refreshStatus();
  } catch (e) {
    showToast('保存找论文 Agent 数量失败: ' + e.message, false);
  }
}

function renderAgents(data) {
  if (!data) return;
  const {summary, roster, live, timeline} = data;
  const scoutCnt = summary.scouting_count != null ? summary.scouting_count : (summary.scouting ? 1 : 0);
  const scoutTot = summary.scout_total != null ? summary.scout_total : scoutWorkersConfigured;
  const readTot = summary.reader_total != null ? summary.reader_total : Math.max(1, (summary.total_agents || 50) - scoutTot);
  $('agentSummary').innerHTML = escHtml(
    '找文章 ' + scoutCnt + '/' + scoutTot + ' · 读论文 ' + summary.reading_count + '/' + readTot +
    ' · 总忙碌 ' + summary.busy_count + '/' + summary.total_agents);
  $('btnScoutCnt').textContent = `(${scoutTot}/${summary.total_agents})`;
  $('agentBusy').innerHTML = escHtml(summary.busy_count);
  $('agentClear').hidden = !selectedAgent;
  $('agentClear').innerHTML = '清除筛选 × ' + escHtml(selectedAgent);
  document.querySelectorAll('#agentsPanel [data-view]').forEach(btn =>
    btn.classList.toggle('active', btn.dataset.view === agentView));
  const busy = new Set(live.map(a => a.agent_id));
  const isScout = id => String(id || '').startsWith('scout-');
  const visible = a => agentView === 'all' ||
    (agentView === 'busy' && busy.has(a.agent_id)) ||
    (agentView === 'scout' && isScout(a.agent_id)) ||
    (agentView === 'read' && !isScout(a.agent_id));
  const timer = a => `<span data-start="${escHtml(Number(a.started_at) || Date.now()/1000)}"></span>`;
  $('agentRoster').innerHTML = roster.filter(visible).map(a => {
    const state = !a.busy ? '' : isScout(a.agent_id) ? ' scouting' : ' reading';
    return `<button class="agent-chip${escHtml(state)}" data-agent="${escHtml(a.agent_id)}"
      aria-pressed="${escHtml(a.agent_id === selectedAgent)}">
      <b>● ${escHtml(a.agent_id)}</b> ${a.busy ? timer(a) : ''}
      <br>${escHtml(a.action)} · ${escHtml(a.busy ? a.stage : '近期 ' + a.completed_count + ' 次')}
    </button>`;
  }).join('') || '<span>当前没有忙碌的 Agent</span>';

  function row(a, ongoing) {
    const title = escHtml(a.target || '未命名');
    const link = /^https?:[/][/]/i.test(a.url || '')
      ? `<a href="${escHtml(a.url)}" target="_blank" rel="noopener noreferrer">${title} ↗</a>` : title;
    const time = ongoing ? '进行中 · ' + timer(a) : escHtml(fmtLocalTime(a.ts));
    const details = [a.detail];
    if (!ongoing) details.push(a.status, (a.tokens || 0) + ' tokens', a.duration_s + 's');
    return `<div class="agent-event">
      <strong>${time}</strong> · ${escHtml(a.agent_id)}
      <span class="pill">${escHtml(a.role)} · ${escHtml(a.action)}</span> ${escHtml(a.stage)}
      <div>${link}</div><small>${escHtml(details.filter(Boolean).join(' · '))}</small>
    </div>`;
  }
  const match = a => selectedAgent ? a.agent_id === selectedAgent : visible(a);
  const rows = live.filter(match).map(a => row(a, true));
  if (selectedAgent && !busy.has(selectedAgent)) rows.push(`<div class="agent-event"><strong>当前</strong> · ${escHtml(selectedAgent)} · <span class="pill">空闲待机</span></div>`);
  rows.push(...timeline.filter(match).map(a => row(a, false)));
  $('agentTimeline').innerHTML = rows.join('') || '<div class="art-empty">暂无活动记录</div>';
  tickAgents();
}

$('agentsPanel').addEventListener('click', event => {
  const btn = event.target.closest('button');
  if (!btn) return;
  if (btn.dataset.view) agentView = btn.dataset.view;
  selectedAgent = btn.dataset.agent === selectedAgent ? '' : (btn.dataset.agent || '');
  $('agentTimeline').scrollTop = 0;
  renderAgents(lastStatus && lastStatus.agent_activity);
});

function setTokScope(scope) {
  tokScope = scope;
  $('tabToday').classList.toggle('active', scope === 'today');
  $('tabTotal').classList.toggle('active', scope === 'total');
  if (lastStatus) renderTokenGauge(lastStatus);
}

function setArtTab(tab) {
  artTab = tab;
  $('artTabActive').classList.toggle('active', tab === 'active');
  $('artTabRecent').classList.toggle('active', tab === 'recent');
  $('artTabNext').classList.toggle('active', tab === 'next');
  if (lastStatus) renderArticlesPanel(lastStatus);
}

function renderTokenRate(st) {
  const tr = (st && st.token_rate) || {};
  const r10 = Number(tr.tok_per_sec_10s || 0);
  const r60 = Number(tr.tok_per_sec_60s || 0);
  const rRun = Number(tr.latest_run_tok_per_sec || 0);
  const rCall = Number(tr.avg_call_out_tok_per_sec || 0);
  const live = Math.max(r10, lastInstantRate);

  const badge = $('tokRateBadge');
  badge.textContent = live > 0 ? `⚡ ${fmtRate(live)}` : `⚡ 0 tok/s`;
  badge.classList.toggle('hot', live > 0);
  badge.title = `近10s实时: ${fmtRate(r10)} | 轮询瞬时: ${fmtRate(lastInstantRate)} | 近60s: ${fmtRate(r60)}`;

  $('rt10').textContent = fmtRate(r10);
  $('rt60').textContent = fmtRate(r60);
  $('rtRun').textContent = rRun > 0 ? fmtRate(rRun) : '-';
  $('rtCall').textContent = rCall > 0 ? fmtRate(rCall) : '-';

  const maxVal = Math.max(100, ...rateHistory);
  $('rateSpark').innerHTML = rateHistory.map(v => {
    const h = v > 0 ? Math.max(18, Math.round((v / maxVal) * 100)) : 10;
    return `<span class="spark-bar ${v > 0 ? 'hot' : ''}" style="height:${h}%" title="${fmtRate(v)}"></span>`;
  }).join('');
}

function stageBadgeClass(stage) {
  if (!stage) return '';
  if (stage.includes('解析')) return 'parse';
  if (stage.includes('修复')) return 'repair';
  if (stage.includes('Hook') || stage.includes('入库')) return 'hook';
  return '';
}

function renderArticlesPanel(st) {
  const active = (st && st.active_articles) || [];
  const recent = (st && st.recent_articles) || [];
  const next = (st && st.up_next_articles) || [];
  $('cntArtActive').textContent = active.length;
  $('cntArtRecent').textContent = recent.length;
  $('cntArtNext').textContent = next.length;

  const proc = (st && st.process) || {};
  const phase = (st && st.phase) || 'idle';
  if (active.length > 0) {
    $('artPhaseHint').textContent = `${active.length} 个 Worker 正在并行阅读`;
  } else if (proc.running && phase === 'collecting') {
    $('artPhaseHint').textContent = '正在联网检索 / 下载新论文...';
  } else if (proc.running) {
    $('artPhaseHint').textContent = st.search_cooldown_seconds > 0
      ? `轮询待机中 · 下次搜论文 ${Math.ceil(st.search_cooldown_seconds / 60)}m`
      : '等待下一批文章入队...';
  } else {
    $('artPhaseHint').textContent = '后台未运行';
  }

  const box = $('articlesList');
  const nowSec = (Date.now() + clockOffsetMs) / 1000;

  if (artTab === 'active') {
    if (!active.length) {
      let msg = '当前没有正在读取的论文。';
      if (proc.running && phase === 'collecting') {
        msg = '🔍 正在联网采集 arXiv / Crossref / 研报新论文，下载完成后将自动分配给并发 Agent 阅读...';
      } else if (next.length > 0) {
        msg = `当前批次间隙，队列中已有 ${next.length} 篇论文待读（点击上方「排队待读」可查看）。`;
      } else if (recent.length > 0) {
        msg = `暂无进行中文章。最近已读完 ${recent.length} 篇（可切换「刚读完」查看成果）。`;
      }
      box.innerHTML = `<div class="art-empty">${escHtml(msg)}</div>`;
      return;
    }
    box.innerHTML = active.map(a => {
      const elapsed = a.started_at ? Math.max(0, Math.floor(nowSec - Number(a.started_at))) : 0;
      const pages = (a.selected_pages && a.selected_pages.length)
        ? `精选页 P${a.selected_pages.join(',')}`
        : (a.page_count ? `${a.page_count}页` : '');
      const titleHtml = a.url
        ? `<a href="${escHtml(a.url)}" target="_blank" rel="noopener">${escHtml(a.title || a.work_id)}</a>`
        : escHtml(a.title || a.work_id);
      return `<div class="art-item live">
        <div class="art-main">
          <div class="art-title">${titleHtml}</div>
          <div class="art-meta">
            <span>${escHtml(a.worker_id || 'agent')}</span>
            <span>${escHtml(a.source_kind || '')}</span>
            <span>${escHtml(a.work_id || '')}</span>
            ${pages ? `<span>${escHtml(pages)}</span>` : ''}
            <span>已读 ${elapsed}s</span>
          </div>
        </div>
        <span class="stage-tag ${stageBadgeClass(a.stage)}">${escHtml(a.stage || '处理中')}</span>
      </div>`;
    }).join('');
    return;
  }

  if (artTab === 'recent') {
    if (!recent.length) {
      box.innerHTML = '<div class="art-empty">暂无已读完的文章记录。</div>';
      return;
    }
    box.innerHTML = recent.map(a => {
      const cls = a.status === 'DONE' ? 'done' : 'fail';
      const titleHtml = a.url
        ? `<a href="${escHtml(a.url)}" target="_blank" rel="noopener">${escHtml(a.title || a.work_id)}</a>`
        : escHtml(a.title || a.work_id);
      const resText = a.status === 'DONE'
        ? `+${a.factor_count || 0} 因子 · 拦截 ${a.blocked_count || 0}`
        : (a.error_msg || a.status);
      return `<div class="art-item">
        <div class="art-main">
          <div class="art-title">${titleHtml}</div>
          <div class="art-meta">
            <span>${escHtml(fmtLocalTime(a.updated_at))}</span>
            <span>${escHtml(a.work_id || '')}</span>
            <span>${escHtml(resText)}</span>
            ${a.tokens ? `<span>${fmtNum(a.tokens)} tok</span>` : ''}
          </div>
        </div>
        <span class="stage-tag ${cls}">${escHtml(a.status)}</span>
      </div>`;
    }).join('');
    return;
  }

  if (!next.length) {
    box.innerHTML = '<div class="art-empty">当前排队队列为空（等待下轮自动检索新文章）。</div>';
    return;
  }
  box.innerHTML = next.map(a => {
    const titleHtml = a.url
      ? `<a href="${escHtml(a.url)}" target="_blank" rel="noopener">${escHtml(a.title || a.work_id)}</a>`
      : escHtml(a.title || a.work_id);
    return `<div class="art-item">
      <div class="art-main">
        <div class="art-title">${titleHtml}</div>
        <div class="art-meta">
          <span>${escHtml(a.source_kind || '')}</span>
          <span>${escHtml(a.work_id || '')}</span>
          ${a.page_count ? `<span>${a.page_count}页</span>` : ''}
        </div>
      </div>
      <span class="stage-tag queue">${escHtml(a.status)}</span>
    </div>`;
  }).join('');
}

function openFactorLib(tab = 'factors', focusFactorId = null) {
  libState.open = true;
  libState.selectedId = focusFactorId || libState.selectedId;
  $('factorLibModal').classList.add('open');
  switchLibTab(tab);
}

function closeFactorLib() {
  libState.open = false;
  $('factorLibModal').classList.remove('open');
}

function switchLibTab(tab) {
  libState.tab = tab;
  $('libTabFactors').classList.toggle('active', tab === 'factors');
  $('libTabGaps').classList.toggle('active', tab === 'gaps');
  $('libFactorsView').style.display = tab === 'factors' ? 'grid' : 'none';
  $('libGapsView').style.display = tab === 'gaps' ? 'grid' : 'none';
  $('libCatChips').style.display = tab === 'factors' ? 'flex' : 'none';
  $('libVerifiedWrap').style.display = tab === 'factors' ? 'inline-flex' : 'none';
  $('libPager').style.display = tab === 'factors' ? 'flex' : 'none';
  loadLibData();
}

function onLibSearchInput() {
  clearTimeout(libState.timer);
  libState.timer = setTimeout(() => {
    libState.q = ($('libSearch').value || '').trim();
    libState.page = 1;
    loadLibData();
  }, 220);
}

function setLibCategory(cat) {
  libState.category = cat;
  libState.page = 1;
  loadLibData();
}

function changeLibPage(delta) {
  const maxPage = Math.max(1, Math.ceil(libState.total / libState.pageSize));
  const next = Math.min(maxPage, Math.max(1, libState.page + delta));
  if (next !== libState.page) {
    libState.page = next;
    loadLibData();
  }
}

async function loadLibData() {
  if (!libState.open) return;
  try {
    if (libState.tab === 'factors') {
      const params = new URLSearchParams({
        q: libState.q,
        category: libState.category,
        verified: $('libOnlyVerified').checked ? '1' : '',
        page: String(libState.page),
        page_size: String(libState.pageSize),
      });
      const data = await api('/api/factors?' + params.toString());
      libState.total = data.total || 0;
      libState.items = data.items || [];
      $('libTotalCnt').textContent = data.all_total || 0;
      renderLibCategoryChips(data.all_total || 0, data.category_counts || {});
      renderLibFactorsTable();
      const maxPage = Math.max(1, Math.ceil(libState.total / libState.pageSize));
      $('libPagerInfo').textContent = `共 ${libState.total} 条匹配（总库 ${data.all_total || 0} 条 · 证据核验 ${data.verified_total || 0} 条） · 第 ${libState.page} / ${maxPage} 页`;
      $('libPrevBtn').disabled = libState.page <= 1;
      $('libNextBtn').disabled = libState.page >= maxPage;
    } else {
      const params = new URLSearchParams({ q: libState.q, limit: '120' });
      const data = await api('/api/operator-gaps?' + params.toString());
      $('libGapCnt').textContent = data.total || 0;
      renderLibGaps(data);
    }
  } catch (e) {
    showToast('加载因子库失败: ' + e.message, false);
  }
}

function renderLibCategoryChips(allTotal, counts) {
  const chips = [
    `<span class="cat-chip ${!libState.category ? 'active' : ''}" onclick="setLibCategory('')">全部 (${allTotal})</span>`
  ];
  for (const c of CATS) {
    const cnt = counts[c] || 0;
    chips.push(`<span class="cat-chip ${libState.category === c ? 'active' : ''}" onclick="setLibCategory('${c}')">${c} (${cnt})</span>`);
  }
  $('libCatChips').innerHTML = chips.join('');
}

function renderLibFactorsTable() {
  const body = $('libFactorsBody');
  if (!libState.items.length) {
    body.innerHTML = '<tr><td colspan="5" style="color:var(--muted);padding:18px;text-align:center;">未找到匹配的因子</td></tr>';
    $('libFactorDetail').innerHTML = '<div class="art-empty">暂无可显示的因子详情。</div>';
    return;
  }
  let chosen = libState.items.find(x => x.factor_id === libState.selectedId) || libState.items[0];
  libState.selectedId = chosen.factor_id;

  body.innerHTML = libState.items.map(f => `
    <tr class="${f.factor_id === libState.selectedId ? 'sel' : ''}" onclick="selectLibFactor('${escHtml(f.factor_id)}')">
      <td class="mono" style="white-space:nowrap;color:var(--muted)">${escHtml(fmtLocalTime(f.created_at))}</td>
      <td><div style="font-weight:500;">${escHtml(f.name_cn)}</div><div style="font-size:11px;color:var(--muted);font-family:var(--mono);">${escHtml(f.name_en || f.factor_id)}</div></td>
      <td class="mono" style="white-space:nowrap;">${escHtml(f.category)} · ${escHtml(f.frequency)}</td>
      <td class="expr">${escHtml(f.formula_expr)}</td>
      <td class="mono">${f.evidence_verified ? '✓' : '-'}</td>
    </tr>`).join('');
  renderLibFactorDetail(chosen);
}

function selectLibFactor(fid) {
  libState.selectedId = fid;
  renderLibFactorsTable();
}

function copyDslExpr(fid) {
  const f = libState.items.find(x => x.factor_id === fid);
  if (!f) return;
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(f.formula_expr || '').then(() => showToast('已复制标准 DSL 表达式到剪贴板', true));
  }
}

function renderLibFactorDetail(f) {
  const meta = f.meta || {};
  const ir = f.ir || {};
  const evText = ir.evidence_snippet || meta.evidence_snippet || '';
  const defPage = ir.definition_page || meta.definition_page || '';
  const paperUrl = f.article_url || meta.source_url || '';
  const paperTitle = f.article_title || meta.source_name || f.work_id;
  const metaOrder = [
    ['factor_id', '因子 ID'], ['name_cn', '中文名'], ['name_en', '英文名'],
    ['category', '大类'], ['subcategory', '子类'], ['trust_tier', '信任分级'],
    ['frequency', '频率'], ['universe', '股票池'], ['direction', '方向'],
    ['window', '回看窗口'], ['parameters', '参数'], ['required_fields', '依赖字段'],
    ['operators_used', '使用算子'], ['source_name', '来源名称'], ['work_id', '文献编号'],
    ['description', '经济逻辑说明'], ['version', '版本'], ['created_at', '入库时间'],
  ];
  const kvHtml = metaOrder.map(([k, label]) => {
    let v = meta[k];
    if (v === undefined || v === null || v === '') v = f[k];
    if (v === undefined || v === null || v === '') v = ir[k];
    if (Array.isArray(v)) v = v.join(', ');
    else if (v && typeof v === 'object') v = JSON.stringify(v);
    if (k === 'created_at') v = fmtLocalTime(v);
    if (v === undefined || v === null || v === '') return '';
    return `<div class="dk">${escHtml(label)}</div><div class="dv">${escHtml(v)}</div>`;
  }).filter(Boolean).join('');

  $('libFactorDetail').innerHTML = `
    <div style="display:flex;justify-content:space-between;align-items:flex-start;gap:10px;">
      <div>
        <div style="font-size:15px;font-weight:600;">${escHtml(f.name_cn)}</div>
        <div style="font-size:12px;color:var(--muted);font-family:var(--mono);margin-top:2px;">${escHtml(f.factor_id)} · ${escHtml(f.trust_tier || 'C')}级 · ${f.evidence_verified ? '✓ 证据核验通过' : '未核验'}</div>
      </div>
      <button type="button" style="padding:4px 10px;font-size:12px;" onclick="copyDslExpr('${escHtml(f.factor_id)}')">📋 复制 DSL</button>
    </div>
    <div class="dsl-box">${escHtml(f.formula_expr)}</div>
    <div style="font-size:12px;color:var(--muted);margin-bottom:6px;">
      来源论文：${paperUrl ? `<a href="${escHtml(paperUrl)}" target="_blank" rel="noopener" style="color:#93c5fd;">${escHtml(paperTitle)}</a>` : escHtml(paperTitle)}
      ${defPage ? ` (P${escHtml(defPage)})` : ''}
    </div>
    ${evText ? `<div class="ev-box"><strong>原文定义证据${defPage ? ` (P${escHtml(defPage)})` : ''}：</strong><br/>${escHtml(evText)}</div>` : ''}
    <div class="detail-kv">${kvHtml}</div>
  `;
}

function renderLibGaps(data) {
  const sum = data.summary || [];
  $('libGapsSummaryBody').innerHTML = sum.map(g => `
    <tr>
      <td class="mono" style="color:#fcd34d;font-weight:600;">${escHtml(g.operator_name)}</td>
      <td class="mono">${g.count}</td>
      <td class="expr">${escHtml(g.suggested_signature || '-')}</td>
      <td class="mono" style="color:var(--muted);">${escHtml(g.required_fields || '-')}</td>
    </tr>`).join('') || '<tr><td colspan="4" style="color:var(--muted)">暂无算子缺口</td></tr>';

  const items = data.items || [];
  $('libGapsDetailList').innerHTML = items.map(it => `
    <div class="art-item">
      <div class="art-main">
        <div class="art-title"><span style="color:#fcd34d;font-family:var(--mono);">${escHtml(it.operator_name)}</span> · ${escHtml(it.factor_name || '-')}</div>
        <div class="expr" style="margin-top:4px;">${escHtml(it.formula_expr || '')}</div>
        <div class="art-meta">
          <span>${escHtml(fmtLocalTime(it.created_at))}</span>
          <span>${escHtml(it.work_id || '')} ${escHtml(it.page_ref || '')}</span>
          <span>${escHtml(it.notes || '')}</span>
        </div>
      </div>
    </div>`).join('') || '<div class="art-empty">暂无明细记录</div>';
}

document.addEventListener('keydown', (e) => {
  if (e.key === 'Escape') {
    if (libState.open) closeFactorLib();
    if ($('scoutModal').classList.contains('open')) closeScoutModal();
  }
});

function renderTimeGauge(st) {
  const proc = (st && st.process) || {};
  const track = $('timeTrack');
  const seg = $('timeSeg');
  const nowSec = (Date.now() + clockOffsetMs) / 1000;

  if (proc.running && proc.started_at) {
    const elapsed = Math.max(0, nowSec - Number(proc.started_at));
    track.classList.add('active');
    if (proc.deadline_ts) {
      const total = Math.max(1, Number(proc.deadline_ts) - Number(proc.started_at));
      const rem = Math.max(0, Number(proc.deadline_ts) - nowSec);
      const pct = Math.min(100, (elapsed / total) * 100);
      seg.style.width = pct.toFixed(2) + '%';
      seg.className = 'ctx-seg time' + (pct >= 100 ? ' done' : '');
      const eta = new Date(Number(proc.deadline_ts) * 1000);
      const etaStr = `${String(eta.getHours()).padStart(2,'0')}:${String(eta.getMinutes()).padStart(2,'0')}`;
      $('timePctLabel').textContent = `${pct.toFixed(1)}% · 预计 ${etaStr} 结束`;
      $('timeElapsed').textContent = `已运行 ${fmtHMS(elapsed)} / ${fmtHMS(total)}`;
      $('timeRemain').textContent = `剩余 ${fmtHMS(rem)}`;
    } else {
      seg.style.width = '100%';
      seg.className = 'ctx-seg time';
      $('timePctLabel').textContent = '连续运行中（不限时）';
      $('timeElapsed').textContent = `已运行 ${fmtHMS(elapsed)}`;
      $('timeRemain').textContent = '手动暂停或预算触顶停止';
    }
  } else {
    track.classList.remove('active');
    seg.style.width = '0%';
    seg.className = 'ctx-seg time';
    $('timePctLabel').textContent = st && st.phase === 'completed' ? '100% · 已按时完成' : '空闲 / 未启动';
    $('timeElapsed').textContent = '已运行 00:00:00';
    $('timeRemain').textContent = '剩余 --:--:--';
  }

  // Concurrency visual strip (strictly splits total pool into X scouts + (W - X) readers)
  const wActive = proc.running ? Number(proc.workers || 0) : 0;
  const eng = proc.engine || $('engine').value || 'DSH';
  const wMax = proc.max_engine_workers || (eng === 'DSH' ? 2 : 50);
  const poolW = proc.running ? wActive : Math.max(1, Math.min(wMax, Number($('workers').value) || wMax));
  const spPool = splitPool(poolW, scoutWorkersConfigured);
  $('workerSummary').innerHTML = proc.running
    ? `总池 <strong style="color:var(--text)">${poolW} 个 ${eng} Agent</strong>（<span style="color:#7dd3fc">${spPool.scouts} 找论文</span> + <span style="color:#86efac">${spPool.readers} 读论文</span>）`
    : `未运行 · 已配 <strong style="color:var(--text)">${poolW} 个 ${eng} Agent</strong>（${spPool.scouts} 找论文 + ${spPool.readers} 读论文）`;
  const dotsTotal = Math.min(50, wMax);
  let html = '';
  for (let i = 0; i < dotsTotal; i++) {
    let cls = 'cap';
    if (proc.running && i < poolW) {
      cls = i < spPool.scouts ? 'scout' : 'on';
    }
    html += `<i class="w-dot ${cls}"></i>`;
  }
  $('workerDots').innerHTML = html;
}

function renderTokenGauge(st) {
  const bd = (st.token_breakdown && st.token_breakdown[tokScope]) || { prompt_miss: 0, cached: 0, completion: 0, total: 0 };
  const lim = st.limits || {};
  const sp = st.spend || {};
  const tokLimit = tokScope === 'today' ? Number(lim.daily_tokens || 1) : Number(lim.max_total_tokens || 1);
  const rmbUsed = tokScope === 'today' ? Number(sp.daily_rmb || 0) : Number(sp.rmb || 0);
  const rmbLimit = tokScope === 'today' ? Number(lim.daily_rmb || 1) : Number(lim.max_cost_rmb || 1);

  const used = Math.max(0, Number(bd.total || 0));
  const quotaPct = tokLimit > 0 ? Math.min(100, (used / tokLimit) * 100) : 0;
  $('tokWindowHeadline').textContent = `${fmtTokM(used)} / ${fmtTokM(tokLimit)} (${quotaPct.toFixed(2)}%)`;

  const isRunning = !!(st.process && st.process.running);
  $('tokQuotaTrack').classList.toggle('active', isRunning);
  $('tokCompTrack').classList.toggle('active', isRunning);

  // Track 1: true-to-scale occupancy against budget cap
  const qMiss = tokLimit > 0 ? (bd.prompt_miss / tokLimit * 100) : 0;
  const qHit = tokLimit > 0 ? (bd.cached / tokLimit * 100) : 0;
  const qOut = tokLimit > 0 ? (bd.completion / tokLimit * 100) : 0;
  $('tqMiss').style.width = (qMiss > 0 ? Math.max(0.4, qMiss) : 0).toFixed(2) + '%';
  $('tqHit').style.width = (qHit > 0 ? Math.max(0.4, qHit) : 0).toFixed(2) + '%';
  $('tqOut').style.width = (qOut > 0 ? Math.max(0.4, qOut) : 0).toFixed(2) + '%';

  // Track 2: 100% normalized composition (Antigravity context-window style)
  const cMiss = used > 0 ? (bd.prompt_miss / used * 100) : 0;
  const cHit = used > 0 ? (bd.cached / used * 100) : 0;
  const cOut = used > 0 ? (bd.completion / used * 100) : 0;
  $('tcMiss').style.width = cMiss.toFixed(2) + '%';
  $('tcHit').style.width = cHit.toFixed(2) + '%';
  $('tcOut').style.width = cOut.toFixed(2) + '%';
  $('tcMiss').title = `Input 未缓存: ${fmtNum(bd.prompt_miss)} (${cMiss.toFixed(1)}%)`;
  $('tcHit').title = `Input 缓存命中: ${fmtNum(bd.cached)} (${cHit.toFixed(1)}%)`;
  $('tcOut').title = `Output 生成: ${fmtNum(bd.completion)} (${cOut.toFixed(1)}%)`;

  const promptSum = bd.prompt_miss + bd.cached;
  const cacheRate = promptSum > 0 ? (bd.cached / promptSum * 100).toFixed(1) : '0.0';
  $('lgMiss').textContent = `Input未缓存 ${fmtTokM(bd.prompt_miss)} (${cMiss.toFixed(0)}%)`;
  $('lgHit').textContent = `缓存命中 ${fmtTokM(bd.cached)} (命中率${cacheRate}%)`;
  $('lgOut').textContent = `Output ${fmtTokM(bd.completion)} (${cOut.toFixed(0)}%)`;
  $('lgCost').textContent = `¥${rmbUsed.toFixed(4)} / ¥${rmbLimit.toFixed(0)}`;
}

function showToast(msg, ok = true) {
  const el = $('toast');
  el.textContent = msg;
  el.className = 'toast show ' + (ok ? 'ok' : 'err');
}

function setBudgetPreset(rmb) {
  $('daily_rmb').value = rmb;
  $('max_cost_rmb').value = Math.max(rmb, Number($('max_cost_rmb').value || 0));
  const toks = Math.round(rmb * 600000);
  $('daily_tokens').value = toks;
  $('max_total_tokens').value = Math.max(toks, Number($('max_total_tokens').value || 0));
}

function setDurationPreset(mins) {
  $('duration_minutes').value = mins;
}

function onEngineChange() {
  const eng = $('engine').value;
  const w = $('workers');
  if (eng === 'DSH') {
    w.max = 2;
    if (Number(w.value) > 2) w.value = 2;
  } else {
    w.max = 50;
    if (Number(w.value) < 5) w.value = 20;
  }
}

function setProviderPreset(url, mdl, verifySsl = true, bypassProxy = false) {
  $('base_url').value = url;
  $('model_name').value = mdl;
  $('allow_self_signed_ssl').checked = !verifySsl;
  $('bypass_proxy').checked = !!bypassProxy;
}

function toggleKeyVis() {
  const el = $('api_key');
  el.type = el.type === 'password' ? 'text' : 'password';
}

async function clearApiKey() {
  try {
    await api('/api/config', { method: 'POST', body: JSON.stringify({ provider: { clear_api_key: true } }) });
    $('api_key').value = '';
    showToast('已清除本地 config.json 中保存的 API Key。', true);
    await loadConfig();
  } catch (e) {
    showToast('清除失败: ' + e.message, false);
  }
}

async function testApiConn() {
  const ok = await saveConfig();
  if (!ok) return;
  showToast('正在发送最小探针测试 API 连通性...', true);
  try {
    const res = await api('/api/control/test-api', { method: 'POST', body: '{}' });
    showToast(`✓ 连通成功！模型=${res.model}，耗时=${res.latency_ms}ms，返回Token=${res.tokens}`, true);
  } catch (e) {
    showToast('连通失败: ' + e.message, false);
  }
}

function gatherPayload() {
  const prov = {
    base_url: ($('base_url').value || '').trim(),
    model: ($('model_name').value || '').trim(),
    verify_ssl: !$('allow_self_signed_ssl').checked,
    bypass_proxy: !!$('bypass_proxy').checked,
  };
  const key = ($('api_key').value || '').trim();
  if (key) prov.api_key = key;
  return {
    budget: {
      max_cost_rmb: Number($('max_cost_rmb').value),
      max_total_tokens: Number($('max_total_tokens').value),
    },
    scheduler: {
      daily_rmb: Number($('daily_rmb').value),
      daily_tokens: Number($('daily_tokens').value),
      search_hours: Number($('search_hours').value),
      search_results: Number($('search_results').value),
      max_backlog: Number($('max_backlog').value),
      report_downloads: Number($('report_downloads').value),
      report_hour: Number($('report_hour').value),
      continuous_search: !!$('continuous_search').checked,
      scout_workers: scoutWorkersConfigured,
    },
    console_defaults: {
      engine: $('engine').value,
      workers: Number($('workers').value),
      limit: Number($('limit').value),
      interval: Number($('interval').value),
      duration_minutes: Number($('duration_minutes').value),
    },
    provider: prov,
  };
}

async function api(path, opts = {}) {
  const res = await fetch(path, {
    headers: { 'Content-Type': 'application/json' },
    ...opts
  });
  const data = await res.json();
  if (!res.ok) throw new Error(data.error || ('HTTP ' + res.status));
  return data;
}

async function loadConfig() {
  const cfg = await api('/api/config');
  $('daily_rmb').value = cfg.scheduler.daily_rmb;
  $('max_cost_rmb').value = cfg.budget.max_cost_rmb;
  $('daily_tokens').value = cfg.scheduler.daily_tokens;
  $('max_total_tokens').value = cfg.budget.max_total_tokens;
  $('search_hours').value = cfg.scheduler.search_hours;
  $('search_results').value = cfg.scheduler.search_results;
  $('max_backlog').value = cfg.scheduler.max_backlog;
  $('report_downloads').value = cfg.scheduler.report_downloads;
  $('report_hour').value = cfg.scheduler.report_hour;
  $('continuous_search').checked = !!cfg.scheduler.continuous_search;
  scoutWorkersConfigured = Number(cfg.scheduler.scout_workers || 5);
  $('btnScoutCnt').textContent = `(${scoutWorkersConfigured})`;
  $('engine').value = cfg.console_defaults.engine;
  $('workers').value = cfg.console_defaults.workers;
  $('limit').value = cfg.console_defaults.limit;
  $('interval').value = cfg.console_defaults.interval;
  $('duration_minutes').value = cfg.console_defaults.duration_minutes;
  onEngineChange();
  const p = cfg.provider_info;
  $('base_url').value = p.base_url || 'https://api.deepseek.com/v1';
  $('model_name').value = p.model || 'deepseek-flash';
  $('allow_self_signed_ssl').checked = p.verify_ssl === false;
  $('bypass_proxy').checked = !!p.bypass_proxy;
  $('api_key').value = '';
  const hasKey = p.has_api_key_in_file || p.has_api_key_in_env;
  $('keyStatusBadge').textContent = hasKey ? `已配置 ${p.api_key_masked || '****'}` : '未配置(可用DSH)';
  $('keyStatusBadge').style.color = hasKey ? '#86efac' : 'var(--muted)';
  $('providerHint').textContent = `模型: ${p.model} | API Key: ${hasKey ? '已配置' : '未配置(可用DSH)'}`;
}

async function saveConfig() {
  try {
    await api('/api/config', { method: 'POST', body: JSON.stringify(gatherPayload()) });
    $('api_key').value = '';
    await loadConfig();
    showToast('配置已保存至本地 config.json（不回传明文，且已纳入 .gitignore 隔离）', true);
    await refreshStatus();
    return true;
  } catch (e) {
    showToast('保存失败: ' + e.message, false);
    return false;
  }
}

async function startRun() {
  const ok = await saveConfig();
  if (!ok) return;
  try {
    const p = gatherPayload().console_defaults;
    const res = await api('/api/control/start', { method: 'POST', body: JSON.stringify(p) });
    showToast(`已启动后台运行 (PID=${res.pid}, 引擎=${res.engine}, 并发=${res.workers}, 时长=${res.duration_minutes || '不限时'}分钟)`, true);
    await refreshStatus();
  } catch (e) {
    showToast('启动失败: ' + e.message, false);
  }
}

async function stopRun() {
  try {
    await api('/api/control/stop', { method: 'POST', body: '{}' });
    showToast('已写入 runs/STOP 暂停标记，当前处理中的文章收尾后自动停机。', true);
    await refreshStatus();
  } catch (e) {
    showToast('暂停失败: ' + e.message, false);
  }
}

async function collectOnce() {
  try {
    const res = await api('/api/control/start', { method: 'POST', body: JSON.stringify({ collect_only: true }) });
    showToast(`已启动单轮纯采集（0 Token，PID=${res.pid}）`, true);
    await refreshStatus();
  } catch (e) {
    showToast('采集启动失败: ' + e.message, false);
  }
}

async function resetCooldown() {
  try {
    await api('/api/control/reset-cooldown', { method: 'POST', body: '{}' });
    showToast('已清除 arXiv / Crossref 搜索冷却，下次调度将立即拉取新文章。', true);
    await refreshStatus();
  } catch (e) {
    showToast('清除冷却失败: ' + e.message, false);
  }
}

async function exportReports() {
  try {
    const res = await api('/api/control/export', { method: 'POST', body: '{}' });
    showToast('导出完成：factors_meta.csv / usage_report.md / weekly_report_draft.md 已刷新。', true);
  } catch (e) {
    showToast('导出失败: ' + e.message, false);
  }
}

function setBar(barId, pct) {
  const el = $(barId);
  const clamped = Math.min(100, Math.max(0, pct));
  el.firstElementChild.style.width = clamped.toFixed(1) + '%';
  el.className = 'bar' + (pct >= 90 ? ' err' : pct >= 70 ? ' warn' : '');
}

async function refreshStatus() {
  try {
    const [st, lg] = await Promise.all([api('/api/status'), api('/api/logs')]);
    lastStatus = st;
    if (st.process && st.process.server_now) {
      clockOffsetMs = Number(st.process.server_now) * 1000 - Date.now();
    }
    const nowPollMs = Date.now();
    const curTotalTok = Number((st.spend && st.spend.tokens) || 0);
    if (lastTotalTokensSeen !== null && lastStatusPollMs > 0) {
      const dtSec = Math.max(0.5, (nowPollMs - lastStatusPollMs) / 1000);
      const diff = Math.max(0, curTotalTok - lastTotalTokensSeen);
      lastInstantRate = diff / dtSec;
      if (diff > 0) {
        const pill = $('tokDeltaPill');
        pill.textContent = `+${fmtNum(diff)} tok`;
        pill.classList.add('show');
        setTimeout(() => pill.classList.remove('show'), 4000);
      }
    } else {
      lastInstantRate = 0;
    }
    lastTotalTokensSeen = curTotalTok;
    lastStatusPollMs = nowPollMs;

    const sampleRate = Math.max(Number((st.token_rate && st.token_rate.tok_per_sec_10s) || 0), lastInstantRate);
    rateHistory.push(sampleRate);
    if (rateHistory.length > 20) rateHistory.shift();

    renderTimeGauge(st);
    renderTokenGauge(st);
    renderTokenRate(st);
    renderAgents(st.agent_activity);
    renderArticlesPanel(st);

    const proc = st.process || {};
    const badge = $('statusBadge');
    let cls = 'ok', label = st.phase || 'idle';
    if (proc.running) { cls = 'run'; label = `运行中 (${proc.engine} w=${proc.workers})`; }
    else if (st.stop_file_present) { cls = 'warn'; label = '已暂停 (STOP)'; }
    else if (label.includes('pause') || label === 'error') { cls = 'err'; }
    else if (label === 'degraded') { cls = 'warn'; }
    badge.className = 'badge ' + cls;
    $('statusText').textContent = label;

    if (proc.running) {
      const rem = proc.remaining_seconds > 0 ? ` · 剩余 ${Math.ceil(proc.remaining_seconds / 60)} 分钟` : ' · 不限时';
      $('procMeta').textContent = `PID ${proc.pid}${rem}`;
    } else {
      $('procMeta').textContent = st.updated ? `最近更新 ${st.updated}` : '';
    }
    $('btnStart').disabled = !!proc.running;

    const sp = st.spend || {}, lim = st.limits || {};
    const dPct = lim.daily_rmb > 0 ? (sp.daily_rmb / lim.daily_rmb * 100) : 0;
    const tPct = lim.max_cost_rmb > 0 ? (sp.rmb / lim.max_cost_rmb * 100) : 0;
    $('kpiDailyRmb').textContent = `¥${Number(sp.daily_rmb || 0).toFixed(3)} / ¥${Number(lim.daily_rmb || 0).toFixed(0)}`;
    $('kpiDailyPct').textContent = `${dPct.toFixed(1)}%`;
    $('kpiDailyTok').textContent = `${fmtTokM(sp.daily_tokens)} / ${fmtTokM(lim.daily_tokens)} tok`;
    setBar('barDailyRmb', dPct);

    $('kpiTotalRmb').textContent = `¥${Number(sp.rmb || 0).toFixed(3)} / ¥${Number(lim.max_cost_rmb || 0).toFixed(0)}`;
    $('kpiTotalPct').textContent = `${tPct.toFixed(1)}%`;
    $('kpiTotalTok').textContent = `${fmtTokM(sp.tokens)} / ${fmtTokM(lim.max_total_tokens)} tok`;
    setBar('barTotalRmb', tPct);

    const cnt = st.counts || {};
    $('kpiFactors').textContent = `${cnt.factors || 0} 条`;
    $('btnLibCnt').textContent = `(${cnt.factors || 0})`;
    $('libTotalCnt').textContent = cnt.factors || 0;
    $('libGapCnt').textContent = cnt.operator_gaps || 0;
    $('kpiVerified').textContent = `证据核验 ${cnt.verified || 0}`;
    $('kpiGaps').textContent = `算子缺口 ${cnt.operator_gaps || 0}`;

    const q = st.queue || {};
    const ready = (q.READY || 0) + (q.PENDING || 0);
    $('kpiQueue').textContent = `DONE ${q.DONE || 0}`;
    $('kpiReady').textContent = `待跑 ${ready} / 拦截 ${cnt.blocked || 0}`;
    $('kpiCooldown').textContent = st.search_cooldown_seconds > 0
      ? `搜论文冷却 ${Math.ceil(st.search_cooldown_seconds / 60)}m`
      : '搜索就绪';

    $('queuePills').innerHTML = Object.entries(q).map(([k, v]) => `<span class="pill">${k}: ${v}</span>`).join('')
      || '<span class="pill">队列为空</span>';

    const errs = Object.entries(st.errors || {});
    $('errSummary').textContent = errs.length ? '异常: ' + errs.map(([k, v]) => `${k}=${v}`).join(', ') : '';

    const box = $('logBox');
    const atBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 40;
    box.textContent = lg.logs || '暂无控制台启动日志。点击上方「保存并启动」即可实时观察输出。';
    if (atBottom) box.scrollTop = box.scrollHeight;

    $('runsBody').innerHTML = (st.recent_runs || []).map(r => `
      <tr>
        <td class="mono" style="white-space:nowrap;color:var(--muted)" title="${r.started_at || ''}">${fmtLocalTime(r.started_at)}</td>
        <td class="mono">${r.run_id}</td>
        <td class="mono">${r.model}</td>
        <td class="mono">${r.max_workers}</td>
        <td class="mono">${r.articles_done}/${r.articles_attempted}</td>
        <td class="mono">${r.factors_accepted}/${r.records_blocked}/${r.operator_gaps_found}</td>
        <td class="mono">${fmtNum(r.total_tokens)}</td>
        <td class="mono">¥${Number(r.total_cost_rmb || 0).toFixed(4)}</td>
        <td class="mono">${Number(r.wall_seconds || 0).toFixed(1)}s</td>
      </tr>`).join('') || '<tr><td colspan="9" style="color:var(--muted)">暂无记录</td></tr>';

    $('factorsBody').innerHTML = (st.recent_factors || []).map(f => `
      <tr style="cursor:pointer;" onclick="openFactorLib('factors', '${escHtml(f.factor_id)}')" title="点击在因子库中查看完整 18 字段详情">
        <td class="mono" style="white-space:nowrap;color:var(--muted)" title="${escHtml(f.created_at || '')}">${escHtml(fmtLocalTime(f.created_at))}</td>
        <td>${escHtml(f.name_cn)}</td>
        <td class="mono">${escHtml(f.category)} · ${escHtml(f.frequency)}</td>
        <td class="expr">${escHtml(f.formula_expr)}</td>
        <td class="mono">${f.evidence_verified ? '✓' : '-'}</td>
      </tr>`).join('') || '<tr><td colspan="5" style="color:var(--muted)">暂无入库因子</td></tr>';
  } catch (e) {
    $('statusText').textContent = '连接断开';
  }
}

loadConfig().then(refreshStatus);
setInterval(refreshStatus, 3000);
setInterval(() => {
  if (lastStatus) {
    tickAgents();
    renderTimeGauge(lastStatus);
    if (artTab === 'active' && lastStatus.active_articles && lastStatus.active_articles.length) {
      renderArticlesPanel(lastStatus);
    }
  }
}, 1000);
</script>
</body>
</html>
"""


def make_handler(
    *,
    root: Path,
    config_path: Path,
    example_path: Path,
    db_path: Path,
    runs_dir: Path,
    output_dir: Path,
    proc_mgr: ProcessManager,
):
    class ConsoleHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            return  # Keep terminal clean

        def _send_json(self, obj: Any, status: int = HTTPStatus.OK) -> None:
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _send_html(self, html: str) -> None:
            raw = html.encode("utf-8")
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length <= 0:
                return {}
            body = self.rfile.read(length).decode("utf-8")
            obj = json.loads(body)
            if not isinstance(obj, dict):
                raise ValueError("JSON body must be an object")
            return obj

        def do_GET(self) -> None:
            parsed_url = urlparse(self.path)
            path = parsed_url.path
            qs = parse_qs(parsed_url.query)
            if path in ("/", "/index.html"):
                self._send_html(INDEX_HTML)
                return
            if path == "/api/config":
                self._send_json(read_safe_settings(config_path, example_path))
                return
            if path == "/api/agents":
                try:
                    status = json.loads((runs_dir / "status.json").read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    status = {}
                safe_cfg = read_safe_settings(config_path, example_path)
                pinfo = proc_mgr.info()
                pool_total = int(pinfo.get("workers") or 0) if pinfo.get("running") else int(safe_cfg["console_defaults"]["workers"])
                sw = safe_cfg["scheduler"]["scout_workers"]
                self._send_json(
                    collect_agent_activity(
                        db_path, runs_dir, status, pinfo,
                        scout_workers=sw, total_workers=max(1, min(50, pool_total)),
                    )
                )
                return
            if path == "/api/status":
                self._send_json(
                    collect_status_snapshot(
                        db_path=db_path,
                        runs_dir=runs_dir,
                        config_path=config_path,
                        example_path=example_path,
                        proc_mgr=proc_mgr,
                    )
                )
                return
            if path == "/api/logs":
                self._send_json({"logs": proc_mgr.tail_logs(100)})
                return
            if path == "/api/factors":
                self._send_json(
                    query_factors_library(
                        db_path,
                        q=(qs.get("q") or [""])[0],
                        category=(qs.get("category") or [""])[0],
                        verified=(qs.get("verified") or [""])[0],
                        page=int((qs.get("page") or ["1"])[0] or "1"),
                        page_size=int((qs.get("page_size") or ["25"])[0] or "25"),
                    )
                )
                return
            if path == "/api/operator-gaps":
                self._send_json(
                    query_operator_gaps(
                        db_path,
                        q=(qs.get("q") or [""])[0],
                        limit=int((qs.get("limit") or ["100"])[0] or "100"),
                    )
                )
                return
            if path == "/api/download/factors.csv":
                csv_path = output_dir / "factors_meta.csv"
                if (not csv_path.is_file()) and db_path.is_file():
                    with StateStore(db_path) as store:
                        hook_export_outputs(store, output_dir)
                if not csv_path.is_file():
                    self._send_json({"error": "尚无可导出的因子库 CSV"}, HTTPStatus.NOT_FOUND)
                    return
                raw = csv_path.read_bytes()
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/csv; charset=utf-8")
                self.send_header("Content-Disposition", 'attachment; filename="factors_meta.csv"')
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(raw)
                return
            self._send_json({"error": "Not found"}, HTTPStatus.NOT_FOUND)

        def do_POST(self) -> None:
            path = urlparse(self.path).path
            try:
                payload = self._read_json()
                if path == "/api/config":
                    updated = save_safe_settings(config_path, example_path, payload)
                    self._send_json(updated)
                    return
                if path == "/api/control/start":
                    res = proc_mgr.start(
                        engine=str(payload.get("engine", "DSH")),
                        workers=int(payload.get("workers", 2)),
                        limit=int(payload.get("limit", 15)),
                        interval=int(payload.get("interval", 60)),
                        duration_minutes=float(payload.get("duration_minutes", 120)),
                        collect_only=bool(payload.get("collect_only", False)),
                        offline=bool(payload.get("offline", False)),
                        config_path=config_path if config_path.is_file() else None,
                        db_path=db_path,
                    )
                    self._send_json(res)
                    return
                if path == "/api/control/stop":
                    self._send_json(proc_mgr.request_stop())
                    return
                if path == "/api/control/reset-cooldown":
                    sched_path = runs_dir / "schedule.json"
                    runs_dir.mkdir(parents=True, exist_ok=True)
                    cur = json.loads(sched_path.read_text(encoding="utf-8")) if sched_path.is_file() else {}
                    cur["next_search"] = 0
                    cur["next_crossref"] = 0
                    cur["next_reports"] = 0
                    sched_path.write_text(json.dumps(cur, ensure_ascii=False, indent=2), encoding="utf-8")
                    self._send_json({"ok": True, "schedule": cur})
                    return
                if path == "/api/control/test-api":
                    from .llm_client import OpenAICompatClient

                    cfg_loaded = load_config(config_path if config_path.is_file() else None)
                    client = OpenAICompatClient.from_config(cfg_loaded)
                    client.max_tokens = 16
                    client.response_format_json = False
                    client.timeout_sec = 30
                    client.max_retries = 0
                    resp = client.chat("Reply with OK only.", "ping")
                    if resp.status != "ok":
                        raise RuntimeError(resp.error_msg or resp.status)
                    self._send_json(
                        {
                            "ok": True,
                            "model": resp.model,
                            "latency_ms": round(resp.latency_ms, 1),
                            "tokens": resp.prompt_tokens + resp.completion_tokens,
                        }
                    )
                    return
                if path == "/api/control/export":
                    with StateStore(db_path) as store:
                        exp = hook_export_outputs(store, output_dir)
                        rep = generate_all_reports(store, output_dir)
                    self._send_json(
                        {
                            "ok": True,
                            "exported": {k: str(v) for k, v in {**exp, **rep}.items()},
                        }
                    )
                    return
                self._send_json({"error": "Not found"}, HTTPStatus.NOT_FOUND)
            except Exception as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)

    return ConsoleHandler


def create_server(
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    root: Path = PACKAGE_ROOT,
    config_path: Path | None = None,
    db_path: Path | None = None,
) -> tuple[ThreadingHTTPServer, ProcessManager]:
    cfg = config_path or (root / "config.json")
    ex = root / "config.example.json"
    runs_dir = (db_path.parent if db_path else (root / "runs"))
    db = db_path or (runs_dir / "state.sqlite")
    out = runs_dir / "outputs"
    proc_mgr = ProcessManager(root, runs_dir)
    handler_cls = make_handler(
        root=root,
        config_path=cfg,
        example_path=ex,
        db_path=db,
        runs_dir=runs_dir,
        output_dir=out,
        proc_mgr=proc_mgr,
    )
    server = ThreadingHTTPServer((host, port), handler_cls)
    return server, proc_mgr


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Local interactive Web Control Console for getFactorFromPaper")
    parser.add_argument("--host", default="127.0.0.1", help="Bind address (default 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8765, help="Port (default 8765)")
    parser.add_argument("--open", action="store_true", help="Open browser automatically")
    args = parser.parse_args(argv)

    server, _ = create_server(host=args.host, port=args.port)
    url = f"http://{args.host}:{args.port}/"
    print(f"getFactorFromPaper Web Console listening at {url} (Ctrl+C to stop)", flush=True)
    if args.open:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nWeb Console stopped.")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
