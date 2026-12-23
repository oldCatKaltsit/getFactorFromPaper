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
import re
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
from .llm_client import MAX_COMPANY_CONTEXT_TOKENS, context_token_limit
from .report_gen import generate_all_reports
from .runner import load_config
from .scheduler import build_scout_ids, split_agent_pool
from .source_policy import SOURCE_TYPE_WEIGHTS, evaluate_overseas_gate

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
                    workers = max(1, min(60, int(workers)))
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
        with self.log_path.open("rb") as log:
            size = log.seek(0, os.SEEK_END)
            start = max(0, size - 256 * 1024)
            log.seek(start)
            raw = log.read(size - start)
        if start and b"\n" in raw:
            raw = raw.partition(b"\n")[2]
        lines = []
        filtered = 0
        for line in raw.decode("utf-8", errors="replace").splitlines():
            if re.match(r"^MuPDF (?:error|warning):", line):
                filtered += 1
            elif line.strip():
                lines.append(line)
            elif lines and lines[-1]:
                lines.append("")
        if lines and not lines[-1]:
            lines.pop()
        if filtered and not lines:
            return f"[日志过滤] 已自动屏蔽历史 {filtered} 条 PyMuPDF 字体兼容警告，等待新运行日志..."
        return "\n".join(lines[-max_lines:])


def _mask_secret(val: str) -> str:
    s = (val or "").strip()
    if not s:
        return ""
    if len(s) <= 8:
        return "****"
    return f"{s[:3]}****{s[-4:]}"


def _clamp_float(val: Any, lo: float, hi: float, default: float) -> float:
    """Coerce to float within [lo, hi]; fall back to default on garbage/NaN."""
    try:
        v = float(val)
    except (TypeError, ValueError):
        return float(default)
    if v != v:  # NaN
        return float(default)
    return max(lo, min(hi, v))


def _as_bool(val: Any, default: bool = False) -> bool:
    if isinstance(val, bool):
        return val
    if val is None:
        return default
    if isinstance(val, (int, float)):
        return bool(val)
    s = str(val).strip().lower()
    if s in ("1", "true", "yes", "on", "y"):
        return True
    if s in ("0", "false", "no", "off", "n", ""):
        return False
    return default


_SCHEDULER_SWITCHES = {
    "cn_academic_enabled": True,
    "cn_academic_require_pdf": True,
    "cn_arxiv_enabled": True,
    "sina_reports_enabled": True,
    "eastmoney_api_enabled": True,
    "strict_evidence": False,
    "pages_auto_push": False,
}
_SCHEDULER_LIMITS = {
    "overseas_burst_cap": (0, 50, 2),
    "cn_max_per_site": (1, 30, 8),
    "pages_push_interval_min": (5, 1440, 30),
}


def read_safe_settings(config_path: Path, example_path: Path) -> dict[str, Any]:
    """Return UI-editable budget/scheduler/console settings without exposing raw API secrets."""
    base = json.loads(example_path.read_text(encoding="utf-8"))
    cur = json.loads(config_path.read_text(encoding="utf-8")) if config_path.is_file() else {}
    budget = {**base.get("budget", {}), **cur.get("budget", {})}
    scheduler = {**base.get("scheduler", {}), **cur.get("scheduler", {})}
    console = {
        "engine": "API",
        "workers": 50,
        "limit": 50,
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
            "scout_workers": max(1, min(50, int(scheduler.get("search_workers", scheduler.get("scout_workers", 30)) or 30))),
            "search_workers": max(1, min(50, int(scheduler.get("search_workers", scheduler.get("scout_workers", 30)) or 30))),
            "agent_workers": max(1, min(60, int(scheduler.get("agent_workers", console.get("workers", 50)) or 50))),
            "retries": int(scheduler.get("retries", 3)),
            # 2026-12-21 meeting feedback: domestic:overseas article mix (default 9:1)
            "domestic_ratio": round(_clamp_float(scheduler.get("domestic_ratio", 0.9), 0.0, 1.0, 0.9), 4),
            "cn_sources_enabled": _as_bool(scheduler.get("cn_sources_enabled", True), True),
            **{k: _as_bool(scheduler.get(k), default) for k, default in _SCHEDULER_SWITCHES.items()},
            **{k: int(_clamp_float(scheduler.get(k), lo, hi, default))
               for k, (lo, hi, default) in _SCHEDULER_LIMITS.items()},
            "academic_weight": round(_clamp_float(scheduler.get("academic_weight", 0.6), 0.1, 2.0, 0.6), 3),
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
            "timeout_sec": int(prov.get("timeout_sec", 180)),
            "max_context_tokens": context_token_limit(int(prov.get("max_context_tokens", MAX_COMPANY_CONTEXT_TOKENS))),
            "max_tokens": int(prov.get("max_tokens", 8192)),
            "max_tokens_cap": int(prov.get("max_tokens_cap", 16384)),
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
        if v != v:  # reject NaN, which silently passes range comparisons
            raise ValueError(f"字段 {name} 必须为数字")
        if v < lo or v > hi:
            raise ValueError(f"字段 {name} 超出允许范围 [{lo}, {hi}]")
        return v

    def _token_limit(val: Any, name: str) -> int:
        value = _num(val, 0, 100_000_000_000, name)
        if not value.is_integer() or 0 < value < 10000:
            raise ValueError(f"字段 {name} 必须为 0（无上限）或 10000 至 100000000000 之间的整数")
        return int(value)

    budget = data.setdefault("budget", {})
    if "max_cost_rmb" in b_in:
        budget["max_cost_rmb"] = _num(b_in["max_cost_rmb"], 0, 100000.0, "max_cost_rmb")
    if "max_total_tokens" in b_in:
        budget["max_total_tokens"] = _token_limit(b_in["max_total_tokens"], "max_total_tokens")

    example_sched = json.loads(example_path.read_text(encoding="utf-8")).get("scheduler", {})
    sched = {**example_sched, **data.get("scheduler", {})}
    if "daily_rmb" in s_in:
        sched["daily_rmb"] = _num(s_in["daily_rmb"], 0, 100000.0, "daily_rmb")
    if "daily_tokens" in s_in:
        sched["daily_tokens"] = _token_limit(s_in["daily_tokens"], "daily_tokens")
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
    if "scout_workers" in s_in or "search_workers" in s_in:
        sw_raw = s_in["search_workers"] if "search_workers" in s_in else s_in["scout_workers"]
        sw_val = _num(sw_raw, 1, 50, "search_workers", as_int=True)
        sched["scout_workers"] = sw_val
        sched["search_workers"] = sw_val
    if "agent_workers" in s_in:
        sched["agent_workers"] = _num(s_in["agent_workers"], 1, 60, "agent_workers", as_int=True)
    if "retries" in s_in:
        sched["retries"] = _num(s_in["retries"], 0, 10, "retries", as_int=True)
    if "domestic_ratio" in s_in:
        sched["domestic_ratio"] = round(float(_num(s_in["domestic_ratio"], 0.0, 1.0, "domestic_ratio")), 4)
    if "cn_sources_enabled" in s_in:
        sched["cn_sources_enabled"] = _as_bool(s_in["cn_sources_enabled"], True)
    for key in _SCHEDULER_SWITCHES:
        if key in s_in:
            if not isinstance(s_in[key], bool):
                raise ValueError(f"字段 {key} 必须为布尔值")
            sched[key] = s_in[key]
    for key, (lo, hi, _) in _SCHEDULER_LIMITS.items():
        if key in s_in:
            if type(s_in[key]) is not int or not lo <= s_in[key] <= hi:
                raise ValueError(f"字段 {key} 必须为 [{lo}, {hi}] 范围内的整数")
            sched[key] = s_in[key]
    if "academic_weight" in s_in:
        sched["academic_weight"] = round(float(_num(s_in["academic_weight"], 0.1, 2.0, "academic_weight")), 3)
    data["scheduler"] = sched

    cdef = data.setdefault("console_defaults", {})
    if "engine" in c_in:
        eng = str(c_in["engine"]).upper()
        if eng not in ("DSH", "API"):
            raise ValueError("engine 仅支持 DSH 或 API")
        cdef["engine"] = eng
    if "workers" in c_in:
        max_w = 2 if cdef.get("engine", "API") == "DSH" else 60
        cdef["workers"] = _num(c_in["workers"], 1, max_w, "workers", as_int=True)
        if cdef.get("engine", "API") != "DSH" and "agent_workers" not in s_in:
            sched["agent_workers"] = cdef["workers"]
            data["scheduler"] = sched
    if "limit" in c_in:
        cdef["limit"] = _num(c_in["limit"], 1, 200, "limit", as_int=True)
    if "interval" in c_in:
        cdef["interval"] = _num(c_in["interval"], 10, 86400, "interval", as_int=True)
    if "duration_minutes" in c_in:
        cdef["duration_minutes"] = _num(c_in["duration_minutes"], 0.0, 10080.0, "duration_minutes")

    prov = data.setdefault("provider", {})
    for key, lo, hi in (("timeout_sec", 15, 600), ("max_tokens", 1024, 65536), ("max_tokens_cap", 1024, 131072)):
        if key in p_in:
            if type(p_in[key]) is not int or not lo <= p_in[key] <= hi:
                raise ValueError(f"字段 {key} 必须为 [{lo}, {hi}] 范围内的整数")
            prov[key] = p_in[key]
    if "max_tokens" in p_in or "max_tokens_cap" in p_in:
        tokens = int(prov.get("max_tokens", 8192))
        if not 1024 <= tokens <= 65536:
            raise ValueError("字段 max_tokens 必须为 [1024, 65536] 范围内的整数")
        prov["max_tokens_cap"] = min(131072, max(tokens, int(prov.get("max_tokens_cap", 16384))))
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


def _agent_display_name(agent_id: str) -> str:
    if agent_id.startswith("scout-cn-acad-"):
        return "国内高校/顶刊 " + agent_id.removeprefix("scout-cn-acad-")
    if agent_id.startswith("scout-cn_academic-"):
        return "国内高校/顶刊 " + agent_id.removeprefix("scout-cn_academic-")
    if agent_id.startswith("scout-crossref-"):
        return "海外 Crossref " + agent_id.removeprefix("scout-crossref-")
    return {
        "scout-eastmoney": "东财研报",
        "scout-eastmoney-2": "东财行业金工",
        "scout-cn-arxiv": "arXiv 中国/A股",
        "scout-cn_arxiv": "arXiv 中国/A股",
        "scout-sina": "新浪研报",
        "scout-cn-fund": "国内私募/好买",
        "scout-cn_funds": "国内私募/好买",
        "scout-cn_academic": "国内高校/顶刊",
        "scout-cn_journal": "国内核心期刊",
        "scout-snowball": "引文滚雪球",
        "scout-local": "本地投递/BibTeX",
        "scout-arxiv": "海外 arXiv",
    }.get(agent_id, agent_id)


def collect_agent_activity(
    db_path,
    runs_dir,
    file_status,
    proc_info,
    *,
    active_articles=None,
    scout_workers=30,
    total_workers=50,
    domestic_ratio=0.9,
):
    eff_scouts, eff_readers = split_agent_pool(total_workers, scout_workers)
    scout_ids = build_scout_ids(eff_scouts, domestic_ratio)
    scout_set = set(scout_ids)
    reader_ids = [f"agent-{i:02d}" for i in range(1, eff_readers + 1)]
    ids = scout_ids + reader_ids
    counts = dict.fromkeys(ids, 0)
    all_known_readers = {f"agent-{i:02d}" for i in range(1, 61)}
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
                # A previous round can still be running after a ratio change.
                # Reuse an idle slot so its live ID does not inflate the pool.
                idle = next((sid for sid in reversed(scout_ids)
                             if sid != "scout-arxiv" and sid not in agents and sid in scout_set), None)
                if idle:
                    scout_set.remove(idle)
                    ids.remove(idle)
                    del counts[idle]
                counts[key] = 0
                ids.insert(len(scout_set), key)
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

    if file_status.get("phase") == "collecting" and not any(k in live for k in scout_set):
        pid = file_status.get("pid") or proc_info.get("pid")
        if _is_pid_alive(pid) or (not pid and proc_info.get("running")):
            live["scout-arxiv"] = dict(
                agent_id="scout-arxiv", role="联网采集", action="在网上找文章",
                stage="collecting", target="多源并发采集", detail="等待来源更新",
                started_at=_activity_timestamp(file_status.get("updated")) or time.time(),
            )

    for item in live.values():
        item["started_at"] = _activity_seconds(item.get("started_at")) or time.time()
        item["display_name"] = _agent_display_name(item["agent_id"])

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
        event["display_name"] = _agent_display_name(aid)
        if aid in counts:
            counts[aid] += 1
    roster = []
    for key in ids:
        role = "联网采集" if key in scout_set else "论文提取"
        item = dict(agent_id=key, display_name=_agent_display_name(key), role=role, action="空闲待机")
        item.update(live.get(key, {}))
        roster.append(dict(item, busy=key in live, completed_count=counts[key]))
    scouting_count = sum(1 for k in scout_set if k in live)
    return {
        "live": list(live.values()), "roster": roster, "timeline": timeline,
        "summary": dict(busy_count=len(live), total_agents=len(ids),
                        total_workers=len(scout_set),
                        agent_total=len(ids) - len(scout_set),
                        scout_total=len(scout_set),
                        reader_total=len(ids) - len(scout_set),
                        scouting=scouting_count > 0, scouting_count=scouting_count,
                        reading_count=len(live) - scouting_count),
    }


# ---------------------------------------------------------------------------
# Region (cn / overseas) & factor three-colour grading helpers (2026-12-21)
# All helpers degrade gracefully on legacy DBs lacking the new columns.
# ---------------------------------------------------------------------------
VALID_FACTOR_COLORS: tuple[str, ...] = ("green", "yellow", "red")
VALID_REGIONS: tuple[str, ...] = ("cn", "overseas")
SOURCE_TYPE_KEYS = tuple(SOURCE_TYPE_WEIGHTS)
_CN_SOURCE_KINDS = frozenset((
    "sina_report", "cn_openalex", "cn_journal", "cn_arxiv",
    "eastmoney_report", "cn_simuwang", "cn_howbuy", "cn_huanian", "cn_industry",
    "inbox_eastmoney", "inbox_fxbaogao", "inbox_hibor", "inbox_yanbaocool", "inbox_robo",
    "inbox_wind", "inbox_ths", "inbox_cninfo", "inbox_simuwang", "inbox_howbuy",
    "inbox_huanian", "inbox_industry_quant",
))
_OVERSEAS_SOURCE_KINDS = frozenset(("arxiv", "crossref_abstract", "inbox_scholar", "inbox_bloomberg"))
_CN_HINT_KEYWORDS: tuple[str, ...] = (
    "私募排排网", "simuwang", "好买", "howbuy", "华年", "huanian", "证券", "基金", "私募", "金工", "dfcfw",
)
_CN_HINT_RE = re.compile("|".join(re.escape(k) for k in _CN_HINT_KEYWORDS), re.IGNORECASE)
_CONFERENCE_RE = re.compile(r"workshop|symposium|conference|proceedings|研讨会|论坛|年会|峰会", re.IGNORECASE)
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_DONE_STATUSES = ("DONE",)
_PENDING_STATUSES = ("PENDING", "READY")

try:  # Prefer the shared deterministic policy (Worker-1 module) whenever it is available.
    from .source_policy import classify_article_source as _policy_classify
except Exception:  # pragma: no cover - older checkouts without src/source_policy.py
    _policy_classify = None


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    try:
        return {str(r[1]) for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    except sqlite3.Error:
        return set()


def _opt_col(cols: set[str], name: str, default_sql: str, alias: str) -> str:
    """SQL fragment selecting alias.name when the column exists, else a literal default."""
    return f"COALESCE({alias}.{name}, {default_sql})" if name in cols else default_sql


def _color_sql_expr(fac_cols: set[str], alias: str = "f") -> str:
    if "status_color" in fac_cols:
        return (
            f"(CASE WHEN LOWER(COALESCE({alias}.status_color, '')) IN ('green', 'yellow', 'red') "
            f"THEN LOWER({alias}.status_color) ELSE 'yellow' END)"
        )
    return f"(CASE WHEN COALESCE({alias}.evidence_verified, 0) = 1 THEN 'green' ELSE 'yellow' END)"


def _region_sql_expr(art_cols: set[str], alias: str = "a") -> str:
    if "region" in art_cols:
        return f"(CASE WHEN {alias}.region = 'cn' THEN 'cn' ELSE 'overseas' END)"
    kinds = ",".join(f"'{k}'" for k in sorted(_CN_SOURCE_KINDS))
    conds = [f"COALESCE({alias}.source_kind, '') IN ({kinds})"]
    for col in ("institution", "url"):
        if col in art_cols:
            conds.extend(f"COALESCE({alias}.{col}, '') LIKE '%{kw}%'" for kw in _CN_HINT_KEYWORDS)
    return f"(CASE WHEN {' OR '.join(conds)} THEN 'cn' ELSE 'overseas' END)"


def _infer_article_source(
    source_kind: str = "", title: str = "", institution: str = "", url: str = "", authors: str = "",
) -> dict[str, Any]:
    """Region / source_type / priority_weight for rows lacking the persisted columns."""
    if _policy_classify is not None:
        try:
            res = _policy_classify(source_kind or "", title or "", institution or "", url or "", authors or "")
            if isinstance(res, dict) and res.get("region") in VALID_REGIONS:
                return {
                    "region": str(res["region"]),
                    "source_type": str(res.get("source_type") or "academic_paper"),
                    "priority_weight": float(res.get("priority_weight") or 1.0),
                }
        except Exception:
            pass
    sk = str(source_kind or "").strip().lower()
    hint = f"{institution or ''} {url or ''}"
    is_cn = sk in _CN_SOURCE_KINDS or bool(_CN_HINT_RE.search(hint))
    if not is_cn and sk not in _OVERSEAS_SOURCE_KINDS and len(_CJK_RE.findall(str(title or ""))) >= 4:
        is_cn = True
    probe = f"{sk} {hint}".lower()
    if _CONFERENCE_RE.search(f"{title or ''} {institution or ''}"):
        source_type = "conference"
    elif not is_cn:
        source_type = "academic_paper"
    elif sk in ("cn_openalex", "cn_journal", "cn_arxiv"):
        source_type = "cn_academic"
    elif any(k in probe for k in ("simuwang", "huanian", "私募", "华年")):
        source_type = "private_fund"
    elif any(k in probe for k in ("howbuy", "好买", "industry")):
        source_type = "industry_quant"
    else:
        source_type = "broker_research"
    weight = SOURCE_TYPE_WEIGHTS.get(source_type, 1.0)
    if source_type == "conference" and is_cn:
        weight = 0.9
    return {"region": "cn" if is_cn else "overseas", "source_type": source_type, "priority_weight": weight}


def _fill_source_fields(
    d: dict[str, Any],
    *,
    region_key: str = "region",
    type_key: str = "source_type",
    weight_key: str = "priority_weight",
    kind_key: str = "source_kind",
    title_key: str = "title",
    inst_key: str = "institution",
    url_key: str = "url",
) -> dict[str, Any]:
    """Backfill region/source_type/priority_weight in-place for legacy rows (no-op on migrated DBs)."""
    if d.get(type_key) and d.get(weight_key) is not None and d.get(region_key) in VALID_REGIONS:
        return d
    info = _infer_article_source(
        str(d.get(kind_key) or ""), str(d.get(title_key) or ""),
        str(d.get(inst_key) or ""), str(d.get(url_key) or ""),
    )
    if d.get(region_key) not in VALID_REGIONS:
        d[region_key] = info["region"]
    if not d.get(type_key):
        d[type_key] = info["source_type"]
    if d.get(weight_key) is None:
        d[weight_key] = info["priority_weight"]
    return d


def _pct_block(cn: int, overseas: int) -> dict[str, Any]:
    cn, overseas = max(0, int(cn)), max(0, int(overseas))
    total = cn + overseas
    return {
        "cn": cn,
        "overseas": overseas,
        "total": total,
        "cn_pct": round(cn * 100.0 / total, 1) if total else 0.0,
        "overseas_pct": round(overseas * 100.0 / total, 1) if total else 0.0,
    }


def _empty_region_stats() -> dict[str, Any]:
    return {
        "today": _pct_block(0, 0),
        "all": _pct_block(0, 0),
        "done": _pct_block(0, 0),
        "pending": _pct_block(0, 0),
        "by_source_type": dict.fromkeys(SOURCE_TYPE_KEYS, 0),
        "by_source_kind": {},
        "today_by_source_kind": {},
    }


def _normalize_region_stats(raw: Any) -> dict[str, Any]:
    out = _empty_region_stats()
    if not isinstance(raw, dict):
        return out
    for scope in ("today", "all", "done", "pending"):
        blk = raw.get(scope)
        if isinstance(blk, dict):
            try:
                out[scope] = _pct_block(int(blk.get("cn") or 0), int(blk.get("overseas") or 0))
            except (TypeError, ValueError):
                pass
    for key in ("by_source_type", "by_source_kind", "today_by_source_kind"):
        src = raw.get(key)
        if isinstance(src, dict):
            for k, v in src.items():
                try:
                    out[key][str(k)] = max(0, int(v or 0))
                except (TypeError, ValueError):
                    continue
    return out


def _region_stats_from_conn(conn: sqlite3.Connection) -> dict[str, Any]:
    """Fallback aggregation matching StateStore.region_stats() when the store lacks it."""
    out = _empty_region_stats()
    cols = _table_columns(conn, "articles")
    if not cols:
        return out
    tallies = {scope: {"cn": 0, "overseas": 0} for scope in ("today", "all", "done", "pending")}
    by_type: dict[str, int] = out["by_source_type"]
    by_kind: dict[str, int] = out["by_source_kind"]
    today_kinds = out["today_by_source_kind"]
    today_sql = "date(created_at,'localtime')=date('now','localtime')" if "created_at" in cols else "0"
    kind_sql = "COALESCE(source_kind, '')" if "source_kind" in cols else "''"
    status_sql = "COALESCE(status, '')" if "status" in cols else "''"

    def _add(region: str, source_type: Any, source_kind: Any, status: str, today: bool, n: int) -> None:
        reg = region if region in VALID_REGIONS else "overseas"
        tallies["all"][reg] += n
        if status in _DONE_STATUSES:
            tallies["done"][reg] += n
        elif status in _PENDING_STATUSES:
            tallies["pending"][reg] += n
        st = str(source_type or "academic_paper")
        by_type[st] = by_type.get(st, 0) + n
        sk = str(source_kind or "unknown")
        by_kind[sk] = by_kind.get(sk, 0) + n
        if today:
            tallies["today"][reg] += n
            today_kinds[sk] = today_kinds.get(sk, 0) + n

    try:
        if {"region", "source_type"} <= cols:
            rows = conn.execute(
                f"""SELECT COALESCE(region, 'overseas'), COALESCE(source_type, 'academic_paper'),
                           {kind_sql}, {status_sql}, {today_sql}, COUNT(*)
                    FROM articles GROUP BY 1, 2, 3, 4, 5"""
            ).fetchall()
            for r in rows:
                _add(*r)
        else:
            title = "COALESCE(title, '')" if "title" in cols else "''"
            inst = "COALESCE(institution, '')" if "institution" in cols else "''"
            url = "COALESCE(url, '')" if "url" in cols else "''"
            authors = "COALESCE(authors, '')" if "authors" in cols else "''"
            rows = conn.execute(
                f"SELECT {kind_sql}, {title}, {inst}, {url}, {authors}, {status_sql}, {today_sql} FROM articles"
            ).fetchall()
            for r in rows:
                info = _infer_article_source(str(r[0]), str(r[1]), str(r[2]), str(r[3]), str(r[4]))
                _add(info["region"], info["source_type"], r[0], str(r[5]), bool(r[6]), 1)
    except sqlite3.Error:
        return _empty_region_stats()
    for scope, t in tallies.items():
        out[scope] = _pct_block(t["cn"], t["overseas"])
    return out


def _store_region_stats(store: StateStore) -> dict[str, Any]:
    read_stats = getattr(store, "region_stats", None)
    try:
        raw = read_stats() if read_stats else None
    except sqlite3.OperationalError:
        raw = None
    if isinstance(raw, dict) and "today" in raw and "today_by_source_kind" in raw:
        return _normalize_region_stats(raw)
    with store.transaction() as conn:
        return _region_stats_from_conn(conn)


def _region_snapshot(stats: dict[str, Any], scheduler: dict[str, Any]) -> dict[str, Any]:
    today = stats["today"]
    gate = evaluate_overseas_gate(
        today["cn"], today["overseas"], scheduler["domestic_ratio"],
        burst_cap=scheduler["overseas_burst_cap"],
    )
    return {
        "region_stats": stats,
        "target_domestic_ratio": scheduler["domestic_ratio"],
        "overseas_gate": gate,
        "overseas_throttled": not gate["allow_overseas"],
    }


def _normalize_color_counts(raw: Any) -> dict[str, int]:
    out = dict.fromkeys(VALID_FACTOR_COLORS, 0)
    if isinstance(raw, dict):
        for k in VALID_FACTOR_COLORS:
            try:
                out[k] = max(0, int(raw.get(k) or 0))
            except (TypeError, ValueError):
                pass
    return out


def _factor_color_counts_from_conn(conn: sqlite3.Connection, fac_cols: set[str] | None = None) -> dict[str, int]:
    out = dict.fromkeys(VALID_FACTOR_COLORS, 0)
    cols = fac_cols if fac_cols is not None else _table_columns(conn, "factors")
    if not cols:
        return out
    try:
        for r in conn.execute(f"SELECT {_color_sql_expr(cols)}, COUNT(*) FROM factors f GROUP BY 1").fetchall():
            key = str(r[0])
            if key in out:
                out[key] += int(r[1])
    except sqlite3.Error:
        pass
    return out


def update_factor_color_safe(
    db_path: Path, factor_id: Any, status_color: Any, color_reason: Any = "",
) -> dict[str, Any]:
    """Manually re-grade a factor (green/yellow/red). Raises ValueError (400) / LookupError (404)."""
    fid = str(factor_id or "").strip()
    color = str(status_color or "").strip().lower()
    reason = str(color_reason or "").strip()[:500]
    if not fid:
        raise ValueError("factor_id 不能为空")
    if color not in VALID_FACTOR_COLORS:
        raise ValueError("status_color 仅支持 green / yellow / red")
    if not db_path.is_file():
        raise LookupError("因子库尚未创建")
    with StateStore(db_path) as store:
        if hasattr(store, "update_factor_color"):
            updated = bool(store.update_factor_color(fid, color, color_reason=reason, manual=True))
        else:
            with store.transaction() as conn:
                cols = _table_columns(conn, "factors")
                if "status_color" not in cols:
                    raise ValueError("当前因子库尚未升级三色字段，请重启后台完成自动迁移后再试")
                sets = ["status_color = ?"]
                params: list[Any] = [color]
                if "color_reason" in cols:
                    sets.append("color_reason = ?")
                    params.append(reason)
                if "color_manual" in cols:
                    sets.append("color_manual = 1")
                cur = conn.execute(f"UPDATE factors SET {', '.join(sets)} WHERE factor_id = ?", (*params, fid))
                updated = cur.rowcount > 0
        if not updated:
            raise LookupError(f"未找到因子 {fid}")
        counts: dict[str, int] | None = None
        if hasattr(store, "factor_color_counts"):
            try:
                counts = _normalize_color_counts(store.factor_color_counts())
            except Exception:
                counts = None
        if counts is None:
            with store.transaction() as conn:
                counts = _factor_color_counts_from_conn(conn)
    return {"ok": True, "factor_id": fid, "status_color": color, "color_reason": reason, "color_counts": counts}


def query_factors_library(
    db_path: Path,
    *,
    q: str = "",
    category: str = "",
    verified: str = "",
    color: str = "",
    region: str = "",
    page: int = 1,
    page_size: int = 25,
) -> dict[str, Any]:
    page = max(1, int(page))
    page_size = max(1, min(100, int(page_size)))
    color = str(color or "").strip().lower()
    color = color if color in VALID_FACTOR_COLORS else ""
    region = str(region or "").strip().lower()
    region = region if region in VALID_REGIONS else ""
    out: dict[str, Any] = {
        "total": 0,
        "all_total": 0,
        "verified_total": 0,
        "page": page,
        "page_size": page_size,
        "color": color,
        "region": region,
        "category_counts": {},
        "color_counts": dict.fromkeys(VALID_FACTOR_COLORS, 0),
        "region_counts": dict.fromkeys(VALID_REGIONS, 0),
        "items": [],
    }
    if not db_path.is_file():
        return out

    with StateStore(db_path) as store:
        with store.transaction() as conn:
            fac_cols = _table_columns(conn, "factors")
            art_cols = _table_columns(conn, "articles")
            color_expr = _color_sql_expr(fac_cols)
            region_expr = _region_sql_expr(art_cols)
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
            out["color_counts"] = _factor_color_counts_from_conn(conn, fac_cols)
            for r in conn.execute(
                f"SELECT {region_expr}, COUNT(*) FROM factors f "
                f"LEFT JOIN articles a ON f.article_id = a.article_id GROUP BY 1"
            ).fetchall():
                key = str(r[0])
                if key in out["region_counts"]:
                    out["region_counts"][key] += int(r[1])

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
            if color:
                where.append(f"{color_expr} = ?")
                params.append(color)
            if region:
                where.append(f"{region_expr} = ?")
                params.append(region)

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
                           COALESCE(a.published, '') AS article_published,
                           {color_expr} AS status_color,
                           {_opt_col(fac_cols, 'color_reason', "''", 'f')} AS color_reason,
                           {_opt_col(fac_cols, 'team_impact_score', 'NULL', 'f')} AS team_impact_score,
                           {_opt_col(fac_cols, 'color_manual', '0', 'f')} AS color_manual,
                           {region_expr} AS article_region,
                           {_opt_col(art_cols, 'source_type', "''", 'a')} AS article_source_type,
                           {_opt_col(art_cols, 'priority_weight', 'NULL', 'a')} AS article_priority_weight,
                           {_opt_col(art_cols, 'institution', "''", 'a')} AS article_institution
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
                d["color_manual"] = int(d.get("color_manual") or 0)
                try:
                    d["team_impact_score"] = (
                        None if d.get("team_impact_score") is None else round(float(d["team_impact_score"]), 2)
                    )
                except (TypeError, ValueError):
                    d["team_impact_score"] = None
                _fill_source_fields(
                    d, region_key="article_region", type_key="article_source_type",
                    weight_key="article_priority_weight", title_key="article_title",
                    inst_key="article_institution", url_key="article_url",
                )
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
    def read_snapshot(path: Path) -> dict[str, Any]:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    file_status = read_snapshot(runs_dir / "status.json")
    sched_cursor = read_snapshot(runs_dir / "schedule.json")
    region_stats = _empty_region_stats()
    yield_stats: dict[str, Any] = {}
    factor_colors = _normalize_color_counts({})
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
            region_stats = _store_region_stats(store)
            try:
                stats = store.yield_stats()
                if isinstance(stats, dict):
                    yield_stats = stats
            except (AttributeError, TypeError, KeyError, sqlite3.Error):
                # Older stores or schemas may not support yield metrics.
                pass
            factor_colors = _normalize_color_counts(store.factor_color_counts())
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
                        """SELECT f.factor_id, f.name_cn, f.category, f.frequency, f.formula_expr,
                                  f.evidence_verified, f.created_at, f.status_color, f.color_reason,
                                  f.team_impact_score, a.region, a.source_type,
                                  a.region AS article_region, a.source_type AS article_source_type
                           FROM factors f LEFT JOIN articles a ON a.article_id = f.article_id
                           ORDER BY f.created_at DESC, f.factor_id DESC LIMIT 8"""
                    ).fetchall()
                ]

                recent_articles = [
                    dict(r)
                    for r in conn.execute(
                        """SELECT a.article_id, a.work_id, a.source_kind, a.title, a.url,
                                  a.region, a.source_type, a.priority_weight,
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
                if active_ids:
                    placeholders = ",".join("?" for _ in active_ids)
                    sources = {
                        str(row["article_id"]): dict(row)
                        for row in conn.execute(
                            f"""SELECT article_id, region, source_type, priority_weight
                                FROM articles WHERE article_id IN ({placeholders})""",
                            tuple(active_ids),
                        )
                    }
                    for article in active_articles:
                        article.update(sources.get(str(article.get("article_id")), {}))
                up_next_raw = conn.execute(
                    """SELECT article_id, work_id, source_kind, title, url, status, page_count, updated_at,
                              region, source_type, priority_weight
                       FROM articles
                       WHERE status IN ('READY', 'PENDING')
                       ORDER BY priority_weight DESC, updated_at ASC, article_id ASC
                       LIMIT ?""",
                    (12 + len(active_ids),),
                ).fetchall()
                up_next_articles = [dict(r) for r in up_next_raw if r["article_id"] not in active_ids][:12]

    for article in active_articles:
        _fill_source_fields(article)

    next_search = sched_cursor.get("next_search") or 0
    cooldown_left = max(0, int(float(next_search) - time.time())) if next_search else 0

    proc_info = proc_mgr.info()
    # Fallback: if an external runner is alive according to status.json pid, reflect it cleanly
    if not proc_info["running"] and _is_pid_alive(file_status.get("pid")):
        proc_info["running"] = True
        proc_info["pid"] = file_status.get("pid")
        proc_info["engine"] = "DSH" if file_status.get("model") == "dsh-headless" else "API"
        proc_info["workers"] = int(((file_status.get("sources") or {}).get("batch") or {}).get("max_workers") or (2 if proc_info["engine"] == "DSH" else 5))
        proc_info["max_engine_workers"] = 2 if proc_info["engine"] == "DSH" else 60

    live_readers = int(file_status.get("reader_workers") or 0) if proc_info.get("running") else 0
    pool_total = (
        live_readers
        or (int(proc_info.get("workers") or 0) if proc_info.get("running") else 0)
        or int(settings["scheduler"].get("agent_workers") or settings["console_defaults"]["workers"])
    )
    pool_total = max(1, min(60, pool_total))
    scouts, readers = split_agent_pool(pool_total, settings["scheduler"]["scout_workers"])

    def status_count(key: str, default: int = 0) -> int:
        try:
            return max(0, int(file_status.get(key, default)))
        except (TypeError, ValueError, OverflowError):
            return default

    scout_active = status_count("scout_active")
    reader_active = status_count("reader_active")
    scout_total_cnt = status_count("scout_workers", scouts)
    reader_total_cnt = status_count("reader_workers", readers)
    scout_util = round(min(100.0, scout_active * 100.0 / scout_total_cnt), 1) if scout_total_cnt > 0 else 0.0
    reader_util = round(min(100.0, reader_active * 100.0 / reader_total_cnt), 1) if reader_total_cnt > 0 else 0.0
    region_snap = _region_snapshot(region_stats, settings["scheduler"])
    if isinstance(file_status.get("overseas_gate"), dict) and file_status["overseas_gate"].get("starvation_relief"):
        region_snap["overseas_gate"] = dict(region_snap.get("overseas_gate") or {}, starvation_relief=True)

    return {
        "phase": file_status.get("phase", "idle"),
        "dual_engine": bool(file_status.get("dual_engine", False)),
        "scout_active": scout_active,
        "reader_active": reader_active,
        "scout_workers": scout_total_cnt,
        "reader_workers": reader_total_cnt,
        "scout_utilization_pct": scout_util,
        "reader_utilization_pct": reader_util,
        "updated": file_status.get("updated", ""),
        "errors": file_status.get("errors", {}),
        "budget_reason": file_status.get("budget_reason"),
        "pause_reason": file_status.get("pause_reason"),
        "stop_file_present": stop_exists,
        "search_cooldown_seconds": cooldown_left,
        "queue": queue,
        "yield_stats": yield_stats,
        **region_snap,
        "factor_colors": factor_colors,
        "counts": counts,
        "spend": spend,
        "token_breakdown": tok_breakdown,
        "token_rate": token_rate,
        "active_articles": active_articles,
        "agent_activity": collect_agent_activity(
            db_path, runs_dir, file_status, proc_info,
            active_articles=active_articles,
            scout_workers=settings["scheduler"]["scout_workers"],
            domestic_ratio=settings["scheduler"]["domestic_ratio"],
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
  .brand { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; }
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
  #dualEngineBadge[hidden] { display:none; }
  #dualEngineBadge, #queuePills { font-variant-numeric:tabular-nums; }
  #dualEngineBadge { color:#77d7ff; border-color:#215373; background:#102c42; }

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
  .budget-heading { display:flex; flex-wrap:wrap; align-items:center; justify-content:space-between; gap:6px; margin-bottom:10px; }
  .budget-heading small { color:#cbd5e1; }
  #btnAllUnlimited { color:#93c5fd; border-color:#386aa1; background:#142b46; font-weight:600; }
  #btnAllUnlimited[aria-pressed=true] { color:#fcd68a; border-color:#a16b24; background:#392913; }
  #btnAllUnlimited:hover { filter:brightness(1.2); }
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
  .cluster { display:flex; align-items:center; flex-wrap:wrap; gap:7px; }
  .grade, .region, .weight, .score {
    display:inline-flex; align-items:center; white-space:nowrap; font:500 12px/1.5 var(--mono);
    padding:2px 8px; border-radius:999px; border:1px solid var(--border); color:#cbd5e1;
    background:#17202b;
  }
  .green, .cn { color:#6ee7bd; background:#10302b; border-color:#225847; }
  .yellow { color:#fcd476; background:#352b18; border-color:#644820; }
  .red { color:#ff9d95; background:#391e23; border-color:#73363b; }
  .overseas { color:#77d7ff; background:#102c42; border-color:#215373; }
  .grade[aria-pressed=true], button.grade:hover { outline:1px solid currentColor; outline-offset:1px; }
  .factor-tags { margin-top:6px; gap:4px; }
  .grading { margin:12px 0; padding:10px; background:#101620; border-radius:8px; font-size:12px; }
  .grading p { color:#b8c5d5; line-height:1.6; overflow-wrap:anywhere; }
  #libFilters { flex-basis:100%; }
  #libRegion { width:auto; font-size:12px; padding:4px 10px; border-radius:20px; }
  #regionRatioCard { margin-bottom:16px; font-size:13px; font-variant-numeric:tabular-nums; }
  #ratioScopes { gap:4px; }
  #ratioScopes button { padding:4px 8px; }
  #overseasGate { margin-left:auto; }
  #overseasGate .grade { padding:4px 10px; font-weight:600; cursor:help; }
  .ratio-grid { display:grid; grid-template-columns:1fr 1fr; gap:28px; }
  .ratio-grid label { margin:0; display:inline-flex; align-items:center; gap:6px; }
  #ratioForm { display:grid; gap:11px; border-left:1px solid var(--border); padding-left:24px; }
  #domestic_ratio { flex:1; min-width:100px; width:auto; padding:0; accent-color:#43d6a5; }
  #ratioForm input[type=number] { width:66px; padding:5px; }
  #ratioForm input[type=checkbox] { margin:0; accent-color:#34d399; }
  #ratioForm label { color:#cbd5e1; }
  .source-options { display:grid; grid-template-columns:repeat(auto-fit,minmax(182px,1fr)); gap:10px; }
  .tip-wrap {
    display:inline-grid; place-items:center; width:17px; height:17px; border-radius:50%;
    border:1px solid #64748b; background:#1e293b; color:#bfdbfe; font-weight:600; cursor:help;
  }
  .tip-pop {
    position:fixed; z-index:900; pointer-events:none; visibility:hidden;
    width:min(350px, calc(100vw - 32px)); padding:12px 14px; border-radius:9px;
    background:#0f172a; color:#f1f5f9; border:1px solid #64748b; box-shadow:0 8px 28px #000a;
    font:13px/1.7 var(--sans); text-align:left; white-space:normal; overflow-wrap:anywhere;
  }
  .strict-label:hover .tip-pop, .strict-label:focus-within .tip-pop { visibility:visible; }
  .strict-label:hover .tip-wrap, .strict-label:focus-within .tip-wrap { border-color:#93c5fd; }
  #ratioForm button[type=submit] { margin-left:auto; }
  .ratio-track { position:relative; margin:34px 2px 14px; height:12px; border-radius:6px; background:#273241; }
  #cnFill { height:100%; border-radius:inherit; background:#34d399; transition:width .25s; }
  #ratioTick { position:absolute; top:-5px; bottom:-5px; width:2px; background:white; box-shadow:0 0 0 1px #101620; }
  #ratioTarget { position:absolute; bottom:21px; transform:translateX(-50%); color:#edf4ff; white-space:nowrap; font:12px var(--mono); }
  #yieldStrip { display:grid; gap:5px; margin-top:12px; color:var(--muted); font-size:12px; }
  #yieldStrip .cluster { gap:5px; }
  #yieldStrip .metric-label { min-width:9em; }
  #sourceMix, #todayChannels { margin-top:12px; gap:5px; color:#acbacb; font-size:12px; }
  #todayChannels .weight { padding:1px 6px; color:#a7e8d7; }
  .toast.show { position:fixed; z-index:1200; right:18px; bottom:18px; max-width:90vw; pointer-events:none; }
  @media(max-width:980px) {
    .ratio-grid { grid-template-columns:1fr; gap:16px; }
    #ratioForm { border-left:0; border-top:1px solid var(--border); padding:14px 0 0; }
    #factorLibModal .modal-toolbar { max-height:28vh; overflow:auto; }
    #libFactorsView { grid-template-rows:1fr 1fr; grid-template-columns:minmax(0,1fr); }
  }
</style>
</head>
<body>
<div class="wrap">
  <div class="topbar">
    <div class="brand">
      <h1>getFactorFromPaper 控制台</h1>
      <span id="statusBadge" class="badge"><span class="dot"></span><span id="statusText">加载中...</span></span>
      <span id="dualEngineBadge" class="badge" hidden></span>
      <span id="procMeta" style="font-size:12px;color:var(--muted);font-family:var(--mono);"></span>
    </div>
    <div class="actions">
      <button id="btnOneClick" class="primary" onclick="oneClickStart()" title="清除搜索冷却、保存当前配置并立即启动双引擎">🚀 一键启动</button>
      <button id="btnStart" onclick="startRun()">▶ 保存并启动</button>
      <button id="btnStop" class="danger" onclick="stopRun()">■ 优雅暂停</button>
      <button onclick="openScoutModal()">🔧 调整 Worker 数量 <span id="btnScoutCnt" style="font-family:var(--mono);opacity:.85;">(30)</span></button>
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

  <section class="card" id="regionRatioCard">
    <h2 class="sec-title cluster">
      <span id="ratioTitle">国内 / 海外文章占比与 9:1 配比</span>
      <span class="cluster" id="ratioScopes">
        <button class="cat-chip active" data-scope="today">今日新增</button>
        <button class="cat-chip" data-scope="all">全部文献</button>
        <button class="cat-chip" data-scope="done">已完成</button>
        <button class="cat-chip" data-scope="pending">排队待读</button>
      </span>
      <span id="overseasGate" role="status">正在读取海外配额</span>
    </h2>
    <div class="ratio-grid">
      <div>
        <div class="ratio-track" id="ratioTrack">
          <div id="cnFill"></div><span id="ratioTick"></span><span id="ratioTarget"></span>
        </div>
        <div class="cluster" style="justify-content:space-between">
          <strong class="region cn" id="cnCount"></strong>
          <strong class="region overseas" id="overseasCount"></strong>
        </div>
        <div id="yieldStrip">
          <div class="cluster">
            <span class="metric-label">文章读取失败率</span>
            <span class="grade" id="failAll">全库 —</span>
            <span class="grade" id="failRecent">近 30 分钟 —</span>
          </div>
          <div class="cluster">
            <span class="metric-label" id="yieldScope">今日因子 / 篇</span>
            <span class="region cn" id="cnYield">国内 —</span> vs
            <span class="region overseas" id="overseasYield">海外 —</span>
          </div>
          <div class="cluster">
            <span class="metric-label">近 30 分钟产出</span>
            <span class="region cn" id="cnRate">国内 —</span>
            <span class="region overseas" id="overseasRate">海外 —</span>
          </div>
        </div>
        <div id="sourceMix" class="cluster"></div>
        <div id="todayChannels" class="cluster"></div>
      </div>
      <form id="ratioForm">
        <div class="cluster" id="ratioPresets">
          <button type="button" class="cat-chip" data-pct="90">9:1 (默认)</button>
          <button type="button" class="cat-chip" data-pct="80">8:2</button>
          <button type="button" class="cat-chip" data-pct="70">7:3</button>
          <button type="button" class="cat-chip" data-pct="100">10:0 纯国内</button>
        </div>
        <div class="cluster">
          <input type="range" id="domestic_ratio" min="0" max="100" step="0.01" value="90" aria-label="国内目标占比">
          <output for="domestic_ratio" id="ratioPreview"></output>
        </div>
        <div class="source-options">
          <label title="私募排排网、好买、华年"><input type="checkbox" id="cn_sources_enabled" checked>国内金工与私募</label>
          <label><input type="checkbox" id="cn_academic_enabled" checked>国内高校/顶刊 (OpenAlex)</label>
          <label><input type="checkbox" id="cn_academic_require_pdf" checked>仅收 OA 全文 PDF</label>
          <label><input type="checkbox" id="cn_arxiv_enabled" checked>arXiv 中国/A股全文</label>
          <label><input type="checkbox" id="sina_reports_enabled" checked>新浪公开研报</label>
          <label class="strict-label"><input type="checkbox" id="strict_evidence" aria-describedby="strictTip">双核验严格模式
            <span class="tip-wrap" tabindex="0" aria-describedby="strictTip" onclick="event.preventDefault();event.stopPropagation();">?<span class="tip-pop" role="tooltip" id="strictTip">开启后需同时满足「原文定义/公式命中 + 原文实证指标（IC/Rank IC/多空收益）配对通过 + 原件 SHA256 一致」才标为“已核验”（更严格，入绿灯门槛更高）；关闭时，原文定义命中且无冲突指标即可通过。</span></span>
          </label>
        </div>
        <div class="cluster">
          <label title="0 表示仅收集线索">东财研报每轮下载 <input id="report_downloads" type="number" step="1" min="0" max="50" required></label>
          <label>海外学术/会议权重 <input id="academic_weight" type="number" min="0.1" max="2" step="any" value="0.6" required></label>
          <button type="submit" class="primary" id="applyRatio">保存并应用</button>
        </div>
      </form>
    </div>
  </section>

  <div class="grid">
    <!-- Left: Interactive Controls -->
    <div class="card">
      <h2 class="sec-title"><span>参数与额度配置</span><span id="providerHint" style="font-size:11px;color:var(--muted);font-weight:400;"></span></h2>

      <div class="budget-heading">
        <small id="limitHint">各项单独设置，0 = 无上限</small>
        <button type="button" id="btnAllUnlimited" onclick="toggleAllUnlimited()" aria-pressed="false" disabled>🔓 一键全部解限（无上限）</button>
      </div>
      <div class="form-group">
        <div class="form-row">
          <div>
            <label for="daily_rmb">每日费用上限 (RMB)</label>
            <input id="daily_rmb" type="number" step="any" min="0" max="100000" aria-describedby="limitHint" required />
          </div>
          <div>
            <label for="max_cost_rmb">累计费用上限 (RMB)</label>
            <input id="max_cost_rmb" type="number" step="any" min="0" max="100000" aria-describedby="limitHint" required />
          </div>
        </div>
        <div class="presets">
          <span class="chip" onclick="setBudgetPreset(20)">预算 ¥20</span>
          <span class="chip" onclick="setBudgetPreset(50)">预算 ¥50</span>
          <span class="chip" onclick="setBudgetPreset(100)">预算 ¥100</span>
          <span class="chip" onclick="setBudgetPreset(200)">预算 ¥200</span>
          <button type="button" class="chip" onclick="setRmbUnlimited()">🔓 费用无上限</button>
        </div>
      </div>

      <div class="form-group">
        <div class="form-row">
          <div>
            <label for="daily_tokens">每日 Token 上限</label>
            <input id="daily_tokens" type="number" step="1" min="0" max="100000000000" aria-describedby="limitHint" required />
          </div>
          <div>
            <label for="max_total_tokens">累计 Token 上限</label>
            <input id="max_total_tokens" type="number" step="1" min="0" max="100000000000" aria-describedby="limitHint" required />
          </div>
        </div>
        <div class="presets">
          <button type="button" class="chip" onclick="setTokenPreset(10000000)">10M</button>
          <button type="button" class="chip" onclick="setTokenPreset(50000000)">50M</button>
          <button type="button" class="chip" onclick="setTokenPreset(200000000)">200M</button>
          <button type="button" class="chip" onclick="setTokenUnlimited()">🔓 Token 无上限</button>
        </div>
      </div>

      <div class="divider"></div>

      <div class="form-group">
        <div class="form-row">
          <div>
            <label for="engine">执行引擎</label>
            <select id="engine" onchange="onEngineChange()">
              <option value="DSH">DSH 本机内置 (1214, 1-2 Agent)</option>
              <option value="API">DeepSeek API / 本地1214 (1-60 Agent)</option>
            </select>
          </div>
          <div>
            <label for="workers">并发 Agent 数（阅读抽取，默认 50）</label>
            <input id="workers" type="number" step="1" min="1" max="60" value="50" />
          </div>
        </div>
        <div class="form-row" style="margin-top:8px;">
          <div>
            <label for="search_workers_input">并发 Worker 数（搜索采集，默认 30，不占 Agent 数）</label>
            <input id="search_workers_input" type="number" step="1" min="1" max="50" value="30" oninput="scoutWorkersConfigured=Math.max(1,Math.min(50,parseInt(this.value,10)||30));$('btnScoutCnt').textContent='('+scoutWorkersConfigured+')';" />
          </div>
          <div style="display:flex;align-items:flex-end;">
            <span style="font-size:11.5px;color:var(--muted);line-height:1.45;">Agent 专职读文章扒因子，Worker 专职搜文章下载；两池独立并行，互不扣减名额。</span>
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
        <div class="form-row" style="margin-top:8px;">
          <div>
            <label for="provider_timeout_sec">单次超时 (秒)</label>
            <input id="provider_timeout_sec" type="number" min="15" max="600" step="1" value="180" required />
          </div>
          <div>
            <label for="provider_max_tokens">单次最大输出 (max_tokens)</label>
            <input id="provider_max_tokens" type="number" min="1024" max="65536" step="1" value="8192" required />
          </div>
        </div>
        <div style="margin-top:4px;font-size:11px;color:var(--muted);">本地上限 512k (1M 压测易 OOM)，建议单次输出 8192–16384、超时 180s</div>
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
        <label for="report_hour">每日自动日报时刻 (0-23时)</label>
        <input id="report_hour" type="number" step="1" min="0" max="23" />
      </div>

      <div class="form-group">
        <label style="display:inline-flex;align-items:center;gap:8px;cursor:pointer;color:var(--text);font-size:12.5px;">
          <input id="continuous_search" type="checkbox" />
          <span>🔥 空队列不间断续搜（队列读完后自动翻页，海外采集仍受配额限制）</span>
        </label>
      </div>

      <div class="form-group" style="display:flex;flex-wrap:wrap;align-items:center;gap:10px;">
        <label style="display:inline-flex;align-items:center;gap:8px;cursor:pointer;color:var(--text);font-size:12.5px;">
          <input id="pages_auto_push" type="checkbox" />
          <span>🌐 自动同步 GitHub Pages 快照（仅推送脱敏快照至独立 gh-pages 分支，不污染 main）</span>
        </label>
        <label style="display:inline-flex;align-items:center;gap:5px;font-size:12px;color:var(--muted);">
          <span>每</span>
          <input id="pages_push_interval_min" type="number" min="5" max="1440" step="5" value="30" style="width:72px;padding:4px 6px;" />
          <span>分钟</span>
        </label>
        <button type="button" id="btnPushPagesNow" style="padding:4px 10px;font-size:12px;" onclick="pushPagesNow()">🚀 立即推送 Pages</button>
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
          <span>🤖 Agent / Worker 状态与活动轨迹</span>
          <span style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
            <span class="pill" id="agentSummary"></span>
            <button type="button" style="padding:3px 9px;font-size:12px;" onclick="openScoutModal()">🔧 调整 Worker 数量</button>
          </span>
        </h2>
        <div class="seg-tabs">
          <button class="seg-tab active" data-view="all">全部动态</button>
          <button class="seg-tab" data-view="busy">正在忙 (<span id="agentBusy">0</span>)</button>
          <button class="seg-tab" data-view="scout">搜索 Worker</button>
          <button class="seg-tab" data-view="read">阅读 Agent</button>
        </div>
        <div id="agentRoster" aria-label="Agent 与 Worker 名册"></div>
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
        <div class="cluster" id="factorColors" style="margin-bottom:10px"></div>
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

<!-- Search Workers Adjuster Modal -->
<div id="scoutModal" class="modal-backdrop" onclick="if (event.target === this) closeScoutModal()">
  <div class="modal" style="width:min(640px,100%);height:auto;max-height:88vh;" role="dialog" aria-modal="true" aria-label="调整搜索 Worker 数量">
    <div class="modal-head">
      <h2>🔧 调整搜索 Worker 数量（不占 Agent 总数）</h2>
      <button type="button" class="danger" onclick="closeScoutModal()">✕ 关闭</button>
    </div>
    <div style="padding:18px 20px;overflow:auto;">
      <div style="display:flex;align-items:center;justify-content:space-between;gap:12px;margin-bottom:8px;">
        <label for="scoutRange" style="margin:0;color:var(--text);font-size:13.5px;font-weight:600;" id="scoutPoolTitle">独立搜索 Worker 数量（1 ~ 50，不扣减阅读 Agent）</label>
        <input id="scout_workers_modal" type="number" min="1" max="50" step="1" style="width:84px;text-align:center;font-size:15px;font-weight:700;" oninput="syncScoutPreview(this.value)" />
      </div>
      <input id="scoutRange" type="range" min="1" max="50" step="1" value="30" style="width:100%;accent-color:var(--accent);cursor:pointer;" oninput="syncScoutPreview(this.value)" />
      <!-- Visual 2-Pool Overview Bar -->
      <div style="margin:12px 0 6px;">
        <div class="ctx-track" style="height:14px;">
          <div class="ctx-seg" id="splitScoutSeg" style="width:37.5%;background:#38bdf8;"></div>
          <div class="ctx-seg" id="splitReaderSeg" style="width:62.5%;background:#22c55e;"></div>
        </div>
        <div class="legend" style="margin-top:6px;">
          <span class="lg-item"><i class="lg-dot" style="background:#38bdf8"></i><span id="splitScoutLabel">搜索 Worker 30 个</span></span>
          <span class="lg-item"><i class="lg-dot" style="background:#22c55e"></i><span id="splitReaderLabel">阅读 Agent 50 个（独立）</span></span>
          <span id="splitTotalLabel" style="font-family:var(--mono);color:var(--text);">合计并发 80（30 Worker + 50 Agent）</span>
        </div>
      </div>
      <div class="presets" style="margin:10px 0 14px;">
        <span class="chip" onclick="syncScoutPreview(5)">5 Worker</span>
        <span class="chip" onclick="syncScoutPreview(10)">10 Worker</span>
        <span class="chip" onclick="syncScoutPreview(20)">20 Worker</span>
        <span class="chip" onclick="syncScoutPreview(30)">30 Worker（默认）</span>
        <span class="chip" onclick="syncScoutPreview(40)">40 Worker</span>
        <span class="chip" onclick="syncScoutPreview(50)">50 Worker</span>
      </div>
      <div style="background:var(--panel-2);border:1px solid var(--border);border-radius:8px;padding:12px 14px;margin-bottom:14px;">
        <div id="scoutAllocSummary" style="font-size:12.5px;color:var(--text);font-weight:600;margin-bottom:8px;"></div>
        <div id="scoutAllocChips" class="pill-row"></div>
        <div style="margin-top:10px;font-size:11.5px;color:var(--muted);line-height:1.5;">
          搜索 Worker 与阅读 Agent 完全独立，<strong>调整 Worker 不会占用或减少 Agent 数量</strong>。单站点内置礼貌限速防 429，运行中修改后<strong>自动热生效</strong>。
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
      <div class="cluster" id="libFilters">
        <div class="cluster" id="libColors"></div>
        <select id="libRegion" aria-label="文章区域" onchange="libState.page=1;loadLibData()">
          <option value="">全部区域</option><option value="cn">🇨🇳 国内</option><option value="overseas">🌍 海外</option>
        </select>
      </div>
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
const strictLabel = $('strict_evidence').closest('label');
function positionStrictTip() {
  if (!strictLabel.matches(':hover, :focus-within')) return;
  const icon = strictLabel.querySelector('.tip-wrap').getBoundingClientRect();
  const tip = $('strictTip');
  const left = Math.min(icon.right - tip.offsetWidth, document.documentElement.clientWidth - tip.offsetWidth - 12);
  const below = icon.bottom + 8;
  const top = below + tip.offsetHeight <= window.innerHeight - 12 ? below : icon.top - tip.offsetHeight - 8;
  tip.style.left = Math.max(12, left) + 'px';
  tip.style.top = Math.max(12, top) + 'px';
}
strictLabel.addEventListener('mouseenter', positionStrictTip);
strictLabel.addEventListener('focusin', positionStrictTip);
window.addEventListener('resize', positionStrictTip);
window.addEventListener('scroll', positionStrictTip, {passive:true});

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
  color: '',
  request: 0,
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

let scoutWorkersConfigured = 30;

let scoutPlans = {};

function currentPoolTotal() {
  const proc = (lastStatus && lastStatus.process) || {};
  if (proc.running && Number(proc.workers) > 0) return Math.max(1, Math.min(60, Math.round(Number(proc.workers))));
  return Math.max(1, Math.min(60, Math.round(Number($('workers').value) || 50)));
}

function splitPool(agentCount, searchWorkerCount) {
  const readers = Math.max(1, Math.min(60, Math.round(Number(agentCount) || 50)));
  const maxScouts = 50;
  const scouts = Math.max(1, Math.min(maxScouts, Math.round(Number(searchWorkerCount) || 30)));
  return { scouts, readers, total: scouts + readers, maxScouts };
}

function syncScoutPreview(val) {
  const agentCnt = currentPoolTotal();
  const sp = splitPool(agentCnt, val);
  $('scoutRange').max = sp.maxScouts;
  $('scout_workers_modal').max = sp.maxScouts;
  $('scoutRange').value = sp.scouts;
  $('scout_workers_modal').value = sp.scouts;
  $('scoutPoolTitle').textContent = `独立搜索 Worker 数量（1 ~ ${sp.maxScouts}，不占 ${sp.readers} 个阅读 Agent 名额）`;

  const sPct = sp.total > 0 ? (sp.scouts / sp.total * 100) : 50;
  const rPct = 100 - sPct;
  $('splitScoutSeg').style.width = sPct.toFixed(1) + '%';
  $('splitReaderSeg').style.width = rPct.toFixed(1) + '%';
  $('splitScoutLabel').textContent = `搜索 Worker ${sp.scouts} 个`;
  $('splitReaderLabel').textContent = `阅读 Agent ${sp.readers} 个（独立）`;
  $('splitTotalLabel').textContent = `合计并发 ${sp.total}（${sp.scouts} Worker + ${sp.readers} Agent）`;

  const plan = scoutPlans[sp.scouts] || {};
  $('scoutAllocSummary').innerHTML = escHtml(`搜索 Worker 通道分配（共 ${sp.scouts} 个独立 Worker）`);
  $('scoutAllocChips').innerHTML = Object.entries(plan).map(([id, name]) =>
    `<span class="pill" title="${escHtml(id)}" style="color:#7dd3fc;border-color:rgba(56,189,248,.4);">${escHtml(name)}</span>`).join('');
}

async function openScoutModal() {
  scoutPlans = {};
  syncScoutPreview(scoutWorkersConfigured);
  $('scoutModalContinuous').checked = !!$('continuous_search').checked;
  $('scoutModal').classList.add('open');
  try {
    scoutPlans = await api('/api/agents?scout_preview=1');
    syncScoutPreview($('scoutRange').value);
  } catch (err) { showToast(err.message, false); }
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
      body: JSON.stringify({ scheduler: { scout_workers: n, search_workers: n, continuous_search: cont } }),
    });
    scoutWorkersConfigured = n;
    if ($('search_workers_input')) $('search_workers_input').value = n;
    $('continuous_search').checked = cont;
    $('btnScoutCnt').textContent = `(${n})`;
    closeScoutModal();
    showToast(`✓ 已设置独立搜索 Worker = ${n}（不占 ${sp.readers} 个阅读 Agent，${cont ? '不间断续搜已开启' : '按间隔搜索'}），已热生效！`, true);
    await refreshStatus();
  } catch (e) {
    showToast('保存搜索 Worker 数量失败: ' + e.message, false);
  }
}

function renderAgents(data) {
  if (!data) return;
  const {summary, roster, live, timeline} = data;
  const scoutCnt = summary.scouting_count != null ? summary.scouting_count : (summary.scouting ? 1 : 0);
  const scoutTot = summary.scout_total != null ? summary.scout_total : scoutWorkersConfigured;
  const readTot = summary.reader_total != null ? summary.reader_total : currentPoolTotal();
  $('agentSummary').innerHTML = escHtml(
    'Worker 搜索 ' + scoutCnt + '/' + scoutTot + ' · Agent 阅读 ' + summary.reading_count + '/' + readTot +
    ' · 总忙碌 ' + summary.busy_count + '/' + (scoutTot + readTot));
  $('btnScoutCnt').textContent = `(${scoutTot})`;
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
      <b title="${escHtml(a.agent_id)}">● ${escHtml(a.display_name || a.agent_id)}</b> ${a.busy ? timer(a) : ''}
      <br>${escHtml(a.action)} · ${escHtml(a.busy ? a.stage : '近期 ' + a.completed_count + ' 次')}
    </button>`;
  }).join('') || '<span>当前没有忙碌的 Agent</span>';

  function row(a, ongoing) {
    const title = escHtml(a.target || '未命名');
    const link = httpLink(a.url)
      ? `<a href="${escHtml(a.url)}" target="_blank" rel="noopener noreferrer">${title} ↗</a>` : title;
    const time = ongoing ? '进行中 · ' + timer(a) : escHtml(fmtLocalTime(a.ts));
    const details = [a.detail];
    if (!ongoing) details.push(a.status, (a.tokens || 0) + ' tokens', a.duration_s + 's');
    return `<div class="agent-event">
      <strong>${time}</strong> · <span title="${escHtml(a.agent_id)}">${escHtml(a.display_name || a.agent_id)}</span>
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
    return `<span class="spark-bar ${v > 0 ? 'hot' : ''}" style="height:${escHtml(h)}%" title="${escHtml(fmtRate(v))}"></span>`;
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
        msg = '🔍 正在采集研报和论文，下载完成后将自动分配给 Agent 阅读…';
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
      const titleHtml = httpLink(a.url)
        ? `<a href="${escHtml(a.url)}" target="_blank" rel="noopener noreferrer">${escHtml(a.title || a.work_id)}</a>`
        : escHtml(a.title || a.work_id);
      return `<div class="art-item live">
        <div class="art-main">
          <div class="art-title">${titleHtml}</div>
          <div class="art-meta">
            ${regionBadge(a.region)} ${weightBadge(a.priority_weight)}
            <span>${escHtml(a.worker_id || 'agent')}</span>
            <span>${escHtml(a.source_kind || '')}</span>
            <span>${escHtml(a.work_id || '')}</span>
            ${pages ? `<span>${escHtml(pages)}</span>` : ''}
            <span>已读 ${escHtml(elapsed)}s</span>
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
      const titleHtml = httpLink(a.url)
        ? `<a href="${escHtml(a.url)}" target="_blank" rel="noopener noreferrer">${escHtml(a.title || a.work_id)}</a>`
        : escHtml(a.title || a.work_id);
      const resText = a.status === 'DONE'
        ? `+${a.factor_count || 0} 因子 · 拦截 ${a.blocked_count || 0}`
        : (a.error_msg || a.status);
      return `<div class="art-item">
        <div class="art-main">
          <div class="art-title">${titleHtml}</div>
          <div class="art-meta">
            ${regionBadge(a.region)} ${weightBadge(a.priority_weight)}
            <span>${escHtml(fmtLocalTime(a.updated_at))}</span>
            <span>${escHtml(a.work_id || '')}</span>
            <span>${escHtml(resText)}</span>
            ${a.tokens ? `<span>${escHtml(fmtNum(a.tokens))} tok</span>` : ''}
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
    const titleHtml = httpLink(a.url)
      ? `<a href="${escHtml(a.url)}" target="_blank" rel="noopener noreferrer">${escHtml(a.title || a.work_id)}</a>`
      : escHtml(a.title || a.work_id);
    return `<div class="art-item">
      <div class="art-main">
        <div class="art-title">${titleHtml}</div>
        <div class="art-meta">
          ${regionBadge(a.region)} ${weightBadge(a.priority_weight)}
          <span>${escHtml(a.source_kind || '')}</span>
          <span>${escHtml(a.work_id || '')}</span>
          ${a.page_count ? `<span>${escHtml(a.page_count)}页</span>` : ''}
        </div>
      </div>
      <span class="stage-tag queue">${escHtml(a.status)}</span>
    </div>`;
  }).join('');
}

const sourceLabels = {
  private_fund: '私募/华年', industry_quant: '好买/金工', broker_research: '券商研报',
  cn_academic: '国内高校', academic_paper: '海外学术(降权)', conference: '会议研讨会(降权)'
};
const grades = {
  green: ['🟢', '绿', '高价值'], yellow: ['🟡', '黄', '待复核'], red: ['🔴', '红', '低适配/风险']
};
let ratioScope = 'today';

function httpLink(url) {
  if (typeof url !== 'string' || !/^https?:[/][/]/i.test(url)) return false;
  try { return !!new URL(url).hostname; } catch { return false; }
}

function renderTodayChannels(kinds = {}) {
  const counts = [
    ['东财研报', kinds.eastmoney_report],
    ['新浪研报', kinds.sina_report],
    ['国内高校', kinds.cn_openalex],
    ['国内顶刊', kinds.cn_journal],
    ['私募/好买', ['cn_howbuy', 'cn_simuwang', 'cn_huanian'].reduce((n, k) => n + Number(kinds[k] || 0), 0)],
    ['本地投递', Object.keys(kinds).filter(k => k.startsWith('inbox')).reduce((n, k) => n + Number(kinds[k] || 0), 0)]
  ];
  $('todayChannels').innerHTML = '今日各国内通道产出 ' + counts.map(([label, count]) =>
    `<span class="weight">${escHtml(label)} · ${escHtml(count || 0)}</span>`).join('');
}

function renderFailRate(id, label, rate) {
  const pill = $(id);
  const valid = Number.isFinite(rate) && rate >= 0 && rate <= 1;
  const grade = !valid ? '' : rate <= 0.001 ? 'green' : rate > 0.01 ? 'red' : 'yellow';
  const note = grade === 'green' ? ' 达标' : grade === 'red' ? ' 警示' : '';
  pill.className = 'grade ' + grade;
  pill.textContent = label + ' ' + (valid ? (rate * 100).toFixed(2) + '%' + note : '—');
}

function renderYield(stats) {
  const recent = stats?.recent_30m;
  renderFailRate('failAll', '全库', stats?.all?.fail_rate);
  renderFailRate('failRecent', '近 30 分钟', recent?.recent_fail_rate);

  const today = ratioScope === 'today';
  const scope = today ? stats?.today : stats;
  $('yieldScope').textContent = today ? '今日因子 / 篇' : '全库因子 / 篇';
  const fixed = value => Number.isFinite(value) ? value.toFixed(2) : '—';
  for (const [region, label] of [['cn', '国内'], ['overseas', '海外']]) {
    const perArticle = scope?.[region]?.factors_per_article;
    const perMin = recent?.[region + '_factors_per_min'];
    const count = recent?.[region + '_factors'];
    $(region + 'Yield').textContent = `${label} ${fixed(perArticle)}`;
    $(region + 'Rate').textContent = `${label} ${fixed(perMin)}/min (${Number.isFinite(count) ? fmtNum(count) : '—'}条)`;
  }
}

function renderRatio(st) {
  if (!st) return;
  renderYield(st.yield_stats);
  const stats = st.region_stats;
  if (!stats || !stats[ratioScope]) return;
  const block = stats[ratioScope];
  const pct = Number((st.target_domestic_ratio * 100).toFixed(2));
  const ratio = pct % 10 === 0 ? (pct / 10) + ':' + (10 - pct / 10) : pct + '% 国内';
  $('ratioTitle').innerHTML = '国内 / 海外文章占比与 ' + escHtml(ratio) + ' 配比';
  const throttled = st.overseas_throttled;
  const relief = !!(st.overseas_gate?.starvation_relief);
  const reason = st.overseas_gate?.reason || '';
  const gateText = relief ? '🔵 策略A应急补水中' : (throttled ? '🟠 海外已节流' : '🟢 海外配额正常');
  const gateCls = relief ? 'green' : (throttled ? 'yellow' : 'green');
  $('overseasGate').innerHTML = `<span class="grade ${gateCls}" title="${escHtml(reason)}">${gateText}</span>`;
  $('ratioTick').style.left = pct + '%';
  $('ratioTarget').style.left = 'clamp(64px,' + pct + '%,100% - 64px)';
  $('ratioTarget').innerHTML = '目标 ' + escHtml(ratio);
  $('cnFill').style.width = block.cn_pct + '%';
  $('ratioTrack').style.background = block.total ? '#38bdf8' : '';
  $('cnCount').innerHTML = escHtml(`国内 ${block.cn} 篇 (${block.cn_pct}%)`);
  $('overseasCount').innerHTML = escHtml(`海外 ${block.overseas} 篇 (${block.overseas_pct}%)`);
  $('sourceMix').innerHTML = '全库来源 ' + Object.entries(sourceLabels).map(([key,label]) =>
    `<span class="weight">${escHtml(label)} · ${escHtml(stats.by_source_type[key] || 0)}</span>`).join('');
  renderTodayChannels(stats.today_by_source_kind);
  for (const b of $('ratioScopes').children) {
    b.classList.toggle('active', b.dataset.scope === ratioScope);
    b.setAttribute('aria-pressed', b.dataset.scope === ratioScope);
  }
}

function previewRatio(value) {
  $('domestic_ratio').value = value;
  const pct = Number($('domestic_ratio').value);
  $('ratioPreview').textContent = '国内 ' + pct + '% : 海外 ' + Number((100 - pct).toFixed(2)) + '%';
  for (const b of $('ratioPresets').children) b.classList.toggle('active', Number(b.dataset.pct) === pct);
}
$('ratioScopes').onclick = e => {
  if (!e.target.dataset.scope) return;
  ratioScope = e.target.dataset.scope;
  renderRatio(lastStatus);
};
$('ratioPresets').onclick = e => {
  if (e.target.dataset.pct) previewRatio(e.target.dataset.pct);
};
$('domestic_ratio').oninput = e => previewRatio(e.target.value);
function ratioSettings() {
  // An unchanged value in an older tab must not overwrite a newer download limit.
  const downloads = $('report_downloads');
  return {
    domestic_ratio: Number($('domestic_ratio').value) / 100,
    cn_sources_enabled: $('cn_sources_enabled').checked,
    cn_academic_enabled: $('cn_academic_enabled').checked,
    cn_academic_require_pdf: $('cn_academic_require_pdf').checked,
    cn_arxiv_enabled: $('cn_arxiv_enabled').checked,
    sina_reports_enabled: $('sina_reports_enabled').checked,
    strict_evidence: $('strict_evidence').checked,
    ...(downloads.value !== downloads.defaultValue && downloads.value !== ''
      ? {report_downloads: Number(downloads.value)} : {}),
    academic_weight: Number($('academic_weight').value)
  };
}
$('ratioForm').onsubmit = async e => {
  e.preventDefault();
  const scheduler = ratioSettings();
  $('applyRatio').disabled = true;
  try {
    await api('/api/config', {method:'POST', body:JSON.stringify({scheduler})});
    if (scheduler.report_downloads != null) $('report_downloads').defaultValue = scheduler.report_downloads;
    showToast('配比、采集与核验设置已保存，下轮调度生效');
    await refreshStatus();
  } catch (err) { showToast(err.message, false); }
  finally { $('applyRatio').disabled = false; }
};

function regionBadge(region) {
  if (region === 'cn') return '<span class="region cn">国内</span>';
  if (region === 'overseas') return '<span class="region overseas">海外</span>';
  return '<span class="region">区域未知</span>';
}
function weightBadge(value) {
  return `<span class="weight">权重 ${escHtml(value == null ? '—' : Number(value).toFixed(1))}</span>`;
}
function factorTags(f) {
  const color = Object.hasOwn(grades, f.status_color) ? f.status_color : 'yellow';
  const [icon, name, meaning] = grades[color];
  const score = f.team_impact_score == null ? '—' : Number(f.team_impact_score).toFixed(1) + '分';
  return `<div class="cluster factor-tags">
    <span class="grade ${escHtml(color)}" title="${escHtml(f.color_reason)}">${icon} ${name} · ${meaning}</span>
    ${regionBadge(f.article_region)}<span class="score" title="团队价值分">${escHtml(score)}</span></div>`;
}
function colorButtons(counts, library = false) {
  const all = library ? `<button class="cat-chip ${libState.color ? '' : 'active'}" data-color="">全部颜色</button>` : '';
  return all + Object.entries(grades).map(([key,[icon,name]]) => {
    const count = escHtml(counts[key] || 0);
    return `<button class="grade ${key}" data-color="${key}" aria-pressed="${library && libState.color === key}">
      ${icon} ${name} ${library ? '(' + count + ')' : count}</button>`;
  }).join('');
}
function resetLibFilters(color) {
  clearTimeout(libState.timer);
  libState.page = 1;
  libState.category = '';
  libState.q = '';
  $('libSearch').value = '';
  $('libRegion').value = '';
  $('libOnlyVerified').checked = false;
  libState.color = color;
}
$('factorColors').onclick = e => {
  if (!e.target.dataset.color) return;
  openFactorLib('factors', null, e.target.dataset.color);
};
$('libColors').onclick = e => {
  if (e.target.dataset.color === undefined) return;
  libState.color = e.target.dataset.color;
  libState.page = 1;
  loadLibData();
};
function renderLibFilters(data) {
  $('libColors').innerHTML = colorButtons(data.color_counts, true);
  $('libRegion').options[1].textContent = '🇨🇳 国内 (' + data.region_counts.cn + ')';
  $('libRegion').options[2].textContent = '🌍 海外 (' + data.region_counts.overseas + ')';
}
$('libFactorDetail').onclick = async e => {
  const color = e.target.dataset.grade;
  if (!color) return;
  const group = e.target.parentElement;
  const reason = $('manualReason').value.trim() || '人工标' + grades[color][1];
  const body = {factor_id:libState.selectedId, status_color:color, color_reason:reason};
  for (const button of group.children) button.disabled = true;
  try {
    const result = await api('/api/factors/color', {method:'POST', body:JSON.stringify(body)});
    $('factorColors').innerHTML = colorButtons(result.color_counts);
    showToast('已保存' + grades[color][1] + '色分级');
    await Promise.all([loadLibData(), refreshStatus()]);
  } catch (err) { showToast(err.message, false); }
  finally { for (const button of group.children) button.disabled = false; }
};

function openFactorLib(tab = 'factors', focusFactorId = null, color = '') {
  if (tab === 'factors') resetLibFilters(color);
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
  $('libFilters').style.display = tab === 'factors' ? 'flex' : 'none';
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
  const request = ++libState.request;
  try {
    if (libState.tab === 'factors') {
      const params = new URLSearchParams({
        q: libState.q,
        category: libState.category,
        color: libState.color,
        region: $('libRegion').value,
        verified: $('libOnlyVerified').checked ? '1' : '',
        page: String(libState.page),
        page_size: String(libState.pageSize),
      });
      const data = await api('/api/factors?' + params.toString());
      if (request !== libState.request) return;
      renderLibFilters(data);
      libState.total = data.total || 0;
      const maxPage = Math.max(1, Math.ceil(libState.total / libState.pageSize));
      if (libState.page > maxPage) {
        libState.page = maxPage;
        return loadLibData();
      }
      libState.items = data.items || [];
      $('libTotalCnt').textContent = data.all_total || 0;
      renderLibCategoryChips(data.all_total || 0, data.category_counts || {});
      renderLibFactorsTable();
      $('libPagerInfo').textContent = `共 ${libState.total} 条匹配（总库 ${data.all_total || 0} 条 · 证据核验 ${data.verified_total || 0} 条） · 第 ${libState.page} / ${maxPage} 页`;
      $('libPrevBtn').disabled = libState.page <= 1;
      $('libNextBtn').disabled = libState.page >= maxPage;
    } else {
      const params = new URLSearchParams({ q: libState.q, limit: '120' });
      const data = await api('/api/operator-gaps?' + params.toString());
      if (request !== libState.request) return;
      $('libGapCnt').textContent = data.total || 0;
      renderLibGaps(data);
    }
  } catch (e) {
    showToast('加载因子库失败: ' + e.message, false);
  }
}

function renderLibCategoryChips(allTotal, counts) {
  const chips = [
    `<span class="cat-chip ${!libState.category ? 'active' : ''}" onclick="setLibCategory('')">全部 (${escHtml(allTotal)})</span>`
  ];
  for (const c of CATS) {
    const cnt = counts[c] || 0;
    chips.push(`<span class="cat-chip ${libState.category === c ? 'active' : ''}" onclick="setLibCategory('${c}')">${c} (${escHtml(cnt)})</span>`);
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
    <tr class="${f.factor_id === libState.selectedId ? 'sel' : ''}" data-id="${escHtml(f.factor_id)}" onclick="selectLibFactor(this.dataset.id)">
      <td class="mono" style="white-space:nowrap;color:var(--muted)">${escHtml(fmtLocalTime(f.created_at))}</td>
      <td><div style="font-weight:500;">${escHtml(f.name_cn)}</div><div style="font-size:11px;color:var(--muted);font-family:var(--mono);">${escHtml(f.name_en || f.factor_id)}</div>${factorTags(f)}</td>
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
      <button type="button" style="padding:4px 10px;font-size:12px;" data-id="${escHtml(f.factor_id)}" onclick="copyDslExpr(this.dataset.id)">📋 复制 DSL</button>
    </div>
    <div class="grading">
      ${factorTags(f)}
      <p>${f.color_manual ? '人工分级' : '自动分级'} · ${escHtml(f.color_reason || '暂无分级理由')}</p>
      <p>团队价值分 ${escHtml(f.team_impact_score ?? '—')} / 10 ·
        ${escHtml(sourceLabels[f.article_source_type] || f.article_source_type)} ${weightBadge(f.article_priority_weight)}</p>
      <input id="manualReason" type="text" maxlength="500" placeholder="人工改色理由（选填）" aria-label="人工改色理由">
      <div class="cluster" style="margin-top:8px">
        <button class="grade green" data-grade="green">🟢 标绿</button>
        <button class="grade yellow" data-grade="yellow">🟡 标黄</button>
        <button class="grade red" data-grade="red">🔴 标红</button>
      </div>
    </div>
    <div class="dsl-box">${escHtml(f.formula_expr)}</div>
    <div style="font-size:12px;color:var(--muted);margin-bottom:6px;">
      来源论文：${httpLink(paperUrl) ? `<a href="${escHtml(paperUrl)}" target="_blank" rel="noopener noreferrer" style="color:#93c5fd;">${escHtml(paperTitle)}</a>` : escHtml(paperTitle)}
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
      <td class="mono">${escHtml(g.count)}</td>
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
    ? `总池 <strong style="color:var(--text)">${escHtml(poolW)} 个 ${escHtml(eng)} Agent</strong>（<span style="color:#7dd3fc">${escHtml(spPool.scouts)} 找论文</span> + <span style="color:#86efac">${escHtml(spPool.readers)} 读论文</span>）`
    : `未运行 · 已配 <strong style="color:var(--text)">${escHtml(poolW)} 个 ${escHtml(eng)} Agent</strong>（${escHtml(spPool.scouts)} 找论文 + ${escHtml(spPool.readers)} 读论文）`;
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

function formatRmbUsage(used, limit) {
  const cap = limit > 0 ? '¥' + Number(limit) : '∞ 无上限';
  return `¥${Number(used || 0).toFixed(3)} / ${cap}`;
}

function formatTokenUsage(used, limit) {
  return `${fmtTokM(used)} / ${limit > 0 ? fmtTokM(limit) : '∞ 无上限'}`;
}

function renderTokenGauge(st) {
  const bd = (st.token_breakdown && st.token_breakdown[tokScope]) || { prompt_miss: 0, cached: 0, completion: 0, total: 0 };
  const lim = st.limits || {};
  const sp = st.spend || {};
  const tokLimit = Number(tokScope === 'today' ? lim.daily_tokens : lim.max_total_tokens);
  const rmbUsed = tokScope === 'today' ? Number(sp.daily_rmb || 0) : Number(sp.rmb || 0);
  const rmbLimit = Number(tokScope === 'today' ? lim.daily_rmb : lim.max_cost_rmb);

  const used = Math.max(0, Number(bd.total || 0));
  const quotaPct = tokLimit > 0 ? Math.min(100, (used / tokLimit) * 100) : 0;
  $('tokWindowHeadline').textContent = formatTokenUsage(used, tokLimit) +
    (tokLimit > 0 ? ` (${quotaPct.toFixed(2)}%)` : '');

  const isRunning = !!(st.process && st.process.running);
  $('tokQuotaTrack').classList.toggle('active', isRunning && tokLimit > 0);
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
  $('lgCost').textContent = formatRmbUsage(rmbUsed, rmbLimit);
}

function showToast(msg, ok = true) {
  const el = $('toast');
  el.textContent = msg;
  el.className = 'toast show ' + (ok ? 'ok' : 'err');
  clearTimeout(showToast.timer);
  showToast.timer = setTimeout(() => el.classList.remove('show'), 4000);
}

function setBudgetPreset(rmb) {
  $('daily_rmb').value = rmb;
  const total = Number($('max_cost_rmb').value);
  $('max_cost_rmb').value = total > 0 ? Math.max(rmb, total) : rmb;
}

function setRmbUnlimited() {
  $('daily_rmb').value = $('max_cost_rmb').value = 0;
}

function setTokenPreset(tokens) {
  $('daily_tokens').value = $('max_total_tokens').value = tokens;
}

function setTokenUnlimited() {
  setTokenPreset(0);
}

const defaultLimits = {daily_rmb: 100, max_cost_rmb: 100, daily_tokens: 60000000, max_total_tokens: 60000000};
const limitKeys = Object.keys(defaultLimits);
let prevLimits = null;
let savedLimits = null;

function updateUnlimitedButton(limits) {
  const btn = $('btnAllUnlimited');
  if (!limitKeys.every(key => Number.isFinite(limits[key]))) return;
  savedLimits = Object.fromEntries(limitKeys.map(key => [key, limits[key]]));
  const unlimited = limitKeys.every(key => savedLimits[key] === 0);
  btn.setAttribute('aria-pressed', String(unlimited));
  btn.textContent = unlimited ? '🔒 已解限（点击恢复限额）' : '🔓 一键全部解限（无上限）';
}

async function toggleAllUnlimited() {
  const btn = $('btnAllUnlimited');
  if (btn.disabled || !savedLimits) return;
  const restore = limitKeys.every(key => savedLimits[key] === 0);
  const before = Object.fromEntries(limitKeys.map(key => [key, $(key).value]));
  if (!restore) {
    prevLimits = {...savedLimits};
    for (const key of limitKeys) {
      const value = Number(before[key]);
      if ($(key).validity.valid && value > 0 && (!key.endsWith('tokens') || value >= 10000)) prevLimits[key] = value;
    }
  }
  btn.disabled = true;
  for (const key of limitKeys) $(key).value = restore ? (prevLimits || defaultLimits)[key] : 0;
  try {
    if (!await saveConfig()) {
      for (const key of limitKeys) $(key).value = before[key];
    }
  } finally {
    btn.disabled = false;
  }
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
    w.max = 60;
    if (Number(w.value) < 1) w.value = 50;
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
    timeout_sec: Number($('provider_timeout_sec').value),
    max_tokens: Number($('provider_max_tokens').value),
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
      ...ratioSettings(),
      report_hour: Number($('report_hour').value),
      continuous_search: !!$('continuous_search').checked,
      pages_auto_push: !!$('pages_auto_push').checked,
      pages_push_interval_min: Math.max(5, Math.min(1440, parseInt($('pages_push_interval_min').value, 10) || 30)),
      scout_workers: Math.max(1, Math.min(50, parseInt(($('search_workers_input') && $('search_workers_input').value) || scoutWorkersConfigured, 10) || 30)),
      search_workers: Math.max(1, Math.min(50, parseInt(($('search_workers_input') && $('search_workers_input').value) || scoutWorkersConfigured, 10) || 30)),
      agent_workers: Math.max(1, Math.min(60, parseInt($('workers').value, 10) || 50)),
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

async function pushPagesNow() {
  const btn = $('btnPushPagesNow');
  if (btn) btn.disabled = true;
  try {
    showToast('正在导出脱敏快照并推送 GitHub Pages...', true);
    const res = await api('/api/control/push-pages', { method: 'POST', body: '{}' });
    const st = res.sync_status || 'unknown';
    if (st === 'pushed') {
      showToast(`已推送 Pages 快照（${res.factors_total ?? 0} 因子 / ${res.articles_total ?? 0} 文献）`, true);
    } else if (st === 'unchanged') {
      showToast('快照无变化，跳过重复提交', true);
    } else {
      showToast(`Pages 推送未完成 (${st}): ${res.detail || ''}`, false);
    }
  } catch (e) {
    showToast('Pages 推送失败: ' + e.message, false);
  } finally {
    if (btn) btn.disabled = false;
  }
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
  previewRatio((cfg.scheduler.domestic_ratio * 100).toFixed(2));
  $('cn_sources_enabled').checked = cfg.scheduler.cn_sources_enabled;
  $('cn_academic_enabled').checked = cfg.scheduler.cn_academic_enabled;
  $('cn_academic_require_pdf').checked = cfg.scheduler.cn_academic_require_pdf ?? true;
  $('cn_arxiv_enabled').checked = cfg.scheduler.cn_arxiv_enabled ?? true;
  $('sina_reports_enabled').checked = cfg.scheduler.sina_reports_enabled;
  $('strict_evidence').checked = cfg.scheduler.strict_evidence;
  $('academic_weight').value = cfg.scheduler.academic_weight;
  $('daily_rmb').value = cfg.scheduler.daily_rmb;
  $('max_cost_rmb').value = cfg.budget.max_cost_rmb;
  $('daily_tokens').value = cfg.scheduler.daily_tokens;
  $('max_total_tokens').value = cfg.budget.max_total_tokens;
  updateUnlimitedButton({...cfg.scheduler, ...cfg.budget});
  $('btnAllUnlimited').disabled = false;
  $('search_hours').value = cfg.scheduler.search_hours;
  $('search_results').value = cfg.scheduler.search_results;
  $('max_backlog').value = cfg.scheduler.max_backlog;
  $('report_downloads').defaultValue = cfg.scheduler.report_downloads ?? '';
  $('report_downloads').value = $('report_downloads').defaultValue;
  $('report_hour').value = cfg.scheduler.report_hour;
  $('continuous_search').checked = !!cfg.scheduler.continuous_search;
  $('pages_auto_push').checked = !!cfg.scheduler.pages_auto_push;
  $('pages_push_interval_min').value = cfg.scheduler.pages_push_interval_min ?? 30;
  scoutWorkersConfigured = Number(cfg.scheduler.search_workers || cfg.scheduler.scout_workers || 30);
  if ($('search_workers_input')) $('search_workers_input').value = scoutWorkersConfigured;
  $('btnScoutCnt').textContent = `(${scoutWorkersConfigured})`;
  $('engine').value = cfg.console_defaults.engine;
  $('workers').value = cfg.scheduler.agent_workers || cfg.console_defaults.workers;
  $('limit').value = cfg.console_defaults.limit;
  $('interval').value = cfg.console_defaults.interval;
  $('duration_minutes').value = cfg.console_defaults.duration_minutes;
  onEngineChange();
  const p = cfg.provider_info;
  $('base_url').value = p.base_url || 'https://api.deepseek.com/v1';
  $('model_name').value = p.model || 'deepseek-flash';
  $('provider_timeout_sec').value = p.timeout_sec ?? 180;
  $('provider_max_tokens').value = p.max_tokens ?? 8192;
  $('allow_self_signed_ssl').checked = p.verify_ssl === false;
  $('bypass_proxy').checked = !!p.bypass_proxy;
  $('api_key').value = '';
  const hasKey = p.has_api_key_in_file || p.has_api_key_in_env;
  $('keyStatusBadge').textContent = hasKey ? `已配置 ${p.api_key_masked || '****'}` : '未配置(可用DSH)';
  $('keyStatusBadge').style.color = hasKey ? '#86efac' : 'var(--muted)';
  $('providerHint').textContent = `模型: ${p.model} | API Key: ${hasKey ? '已配置' : '未配置(可用DSH)'}`;
}

async function saveConfig() {
  if (!$('ratioForm').reportValidity()) return false;
  if (!$('provider_timeout_sec').reportValidity() || !$('provider_max_tokens').reportValidity()) return false;
  for (const key of limitKeys) {
    if (!$(key).reportValidity()) return false;
  }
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

async function oneClickStart() {
  try {
    await api('/api/control/reset-cooldown', { method: 'POST', body: '{}' });
  } catch (e) {
    showToast('清除冷却失败: ' + e.message, false);
    return;
  }
  await startRun();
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
    showToast('已清除国内外采集冷却，海外采集仍受今日配额限制。', true);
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
  el.firstElementChild.style.width = clamped > 0 ? clamped.toFixed(1) + '%' : '0%';
  el.className = 'bar' + (pct >= 90 ? ' err' : pct >= 70 ? ' warn' : '');
}

function summarizeErrors(errors) {
  const groups = new Map();
  for (const [name, code] of Object.entries(errors || {})) {
    const base = name.replace(/_\d+$/, '');
    const key = JSON.stringify([base, code]);
    if (!groups.has(key)) groups.set(key, {name, base, code, count: 0});
    groups.get(key).count++;
  }
  const items = Array.from(groups.values(), ({name, base, code, count}) =>
    count > 1 ? `${base}(×${count})=${code}` : `${name}=${code}`);
  return items.length ? '异常: ' + items.join(', ') : '';
}

async function refreshStatus() {
  try {
    const [st, lg] = await Promise.all([api('/api/status'), api('/api/logs')]);
    lastStatus = st;
    updateUnlimitedButton(st.limits || {});
    renderRatio(st);
    $('factorColors').innerHTML = colorButtons(st.factor_colors);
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
    const dual = $('dualEngineBadge');
    const sAct = st.scout_active ?? 0, sTot = st.scout_workers ?? 0;
    const rAct = st.reader_active ?? 0, rTot = st.reader_workers ?? 0;
    dual.hidden = !(st.phase === 'running' || (st.dual_engine && (sAct > 0 || rAct > 0)));
    const sPct = st.scout_utilization_pct ?? (sTot ? Math.min(100, (sAct * 100 / sTot)).toFixed(1) : '0.0');
    const rPct = st.reader_utilization_pct ?? (rTot ? Math.min(100, (rAct * 100 / rTot)).toFixed(1) : '0.0');
    const reliefTag = st.overseas_gate?.starvation_relief ? ' · 策略A补水中' : '';
    dual.textContent = `双引擎并行 · Worker ${sAct}/${sTot || '—'} (${sPct}%) · Agent ${rAct}/${rTot || '—'} (${rPct}%)${reliefTag}`;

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
    $('kpiDailyRmb').textContent = formatRmbUsage(sp.daily_rmb, lim.daily_rmb);
    $('kpiDailyPct').textContent = `${dPct.toFixed(1)}%`;
    $('kpiDailyTok').textContent = formatTokenUsage(sp.daily_tokens, lim.daily_tokens) + (lim.daily_tokens > 0 ? ' tok' : '');
    setBar('barDailyRmb', dPct);

    $('kpiTotalRmb').textContent = formatRmbUsage(sp.rmb, lim.max_cost_rmb);
    $('kpiTotalPct').textContent = `${tPct.toFixed(1)}%`;
    $('kpiTotalTok').textContent = formatTokenUsage(sp.tokens, lim.max_total_tokens) + (lim.max_total_tokens > 0 ? ' tok' : '');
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

    const queueCounts = {READY: 0, PROCESSING: 0, DONE: 0, FAILED: 0, SKIPPED_LOW_SIGNAL: 0, ...q};
    $('queuePills').innerHTML = Object.entries(queueCounts).map(([k, v]) =>
      `<span class="pill">${escHtml(k)}: ${escHtml(v ?? 0)}</span>`).join('');

    $('errSummary').textContent = summarizeErrors(st.errors);

    const box = $('logBox');
    const atBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 40;
    box.textContent = lg.logs || '暂无控制台启动日志。点击上方「保存并启动」即可实时观察输出。';
    if (atBottom) box.scrollTop = box.scrollHeight;

    $('runsBody').innerHTML = (st.recent_runs || []).map(r => `
      <tr>
        <td class="mono" style="white-space:nowrap;color:var(--muted)" title="${escHtml(r.started_at || '')}">${escHtml(fmtLocalTime(r.started_at))}</td>
        <td class="mono">${escHtml(r.run_id)}</td>
        <td class="mono">${escHtml(r.model)}</td>
        <td class="mono">${escHtml(r.max_workers)}</td>
        <td class="mono">${escHtml(r.articles_done)}/${escHtml(r.articles_attempted)}</td>
        <td class="mono">${escHtml(r.factors_accepted)}/${escHtml(r.records_blocked)}/${escHtml(r.operator_gaps_found)}</td>
        <td class="mono">${escHtml(fmtNum(r.total_tokens))}</td>
        <td class="mono">¥${escHtml(Number(r.total_cost_rmb || 0).toFixed(4))}</td>
        <td class="mono">${escHtml(Number(r.wall_seconds || 0).toFixed(1))}s</td>
      </tr>`).join('') || '<tr><td colspan="9" style="color:var(--muted)">暂无记录</td></tr>';

    $('factorsBody').innerHTML = (st.recent_factors || []).map(f => `
      <tr style="cursor:pointer;" data-id="${escHtml(f.factor_id)}" onclick="openFactorLib('factors', this.dataset.id)" title="点击在因子库中查看完整 18 字段详情">
        <td class="mono" style="white-space:nowrap;color:var(--muted)" title="${escHtml(f.created_at || '')}">${escHtml(fmtLocalTime(f.created_at))}</td>
        <td>${escHtml(f.name_cn)}${factorTags(f)}</td>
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
                safe_cfg = read_safe_settings(config_path, example_path)
                scheduler = safe_cfg["scheduler"]
                if qs.get("scout_preview") == ["1"]:
                    self._send_json({
                        n: {sid: _agent_display_name(sid) for sid in build_scout_ids(n, scheduler["domestic_ratio"])}
                        for n in range(1, 51)
                    })
                    return
                try:
                    status = json.loads((runs_dir / "status.json").read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    status = {}
                pinfo = proc_mgr.info()
                live_readers = int(status.get("reader_workers") or 0) if (isinstance(status, dict) and pinfo.get("running")) else 0
                pool_total = (
                    live_readers
                    or (int(pinfo.get("workers") or 0) if pinfo.get("running") else 0)
                    or int(scheduler.get("agent_workers") or safe_cfg["console_defaults"]["workers"])
                )
                activity = collect_agent_activity(
                    db_path, runs_dir, status if isinstance(status, dict) else {}, pinfo,
                    scout_workers=scheduler["scout_workers"], total_workers=max(1, min(60, pool_total)),
                    domestic_ratio=scheduler["domestic_ratio"],
                )
                stats = _empty_region_stats()
                if db_path.is_file():
                    with StateStore(db_path) as store:
                        stats = _store_region_stats(store)
                self._send_json({**activity, **_region_snapshot(stats, scheduler)})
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
                        color=(qs.get("color") or [""])[0],
                        region=(qs.get("region") or [""])[0],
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
                if path == "/api/factors/color":
                    fid = payload.get("factor_id")
                    color = payload.get("status_color")
                    reason = payload.get("color_reason", "")
                    if not isinstance(fid, str) or not fid.strip() or color not in VALID_FACTOR_COLORS:
                        raise ValueError("请提供有效的 factor_id 和 green / yellow / red 分级")
                    if not isinstance(reason, str):
                        raise ValueError("color_reason 必须是字符串")
                    try:
                        result = update_factor_color_safe(db_path, fid, color, reason)
                    except LookupError as exc:
                        self._send_json({"error": str(exc)}, HTTPStatus.NOT_FOUND)
                        return
                    self._send_json(result)
                    return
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
                    try:
                        cur = json.loads(sched_path.read_text(encoding="utf-8")) if sched_path.is_file() else {}
                    except (OSError, ValueError):
                        cur = {}
                    if not isinstance(cur, dict):
                        cur = {}
                    for key in ("next_search", "next_crossref", "next_reports", "next_cn", "next_cn_sources",
                                "next_sina", "next_cn_acad", "next_cn_arxiv", "next_snowball"):
                        cur[key] = 0
                    tmp_sched = sched_path.with_name(f"{sched_path.name}.{os.getpid()}.tmp")
                    tmp_sched.write_text(json.dumps(cur, ensure_ascii=False, indent=2), encoding="utf-8")
                    os.replace(tmp_sched, sched_path)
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
                if path == "/api/control/push-pages":
                    origin = (self.headers.get("Origin") or "").strip().lower()
                    if origin and not (
                        origin.startswith("http://127.0.0.1:")
                        or origin.startswith("http://localhost:")
                        or origin in ("http://127.0.0.1", "http://localhost")
                    ):
                        self._send_json({"error": "Cross-origin push forbidden"}, HTTPStatus.FORBIDDEN)
                        return
                    from .pages_snapshot import publish_pages_snapshot

                    res = publish_pages_snapshot(db_path, PACKAGE_ROOT, push=True)
                    safe_res = {
                        k: v for k, v in res.items()
                        if k not in ("snapshot_path", "csv_path", "nojekyll_path")
                    }
                    self._send_json({"ok": res.get("sync_status") in ("pushed", "unchanged"), **safe_res})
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
