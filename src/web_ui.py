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
import subprocess
import sys
import threading
import time
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from . import PACKAGE_ROOT
from .budget import usage
from .db import StateStore
from .hooks import hook_export_outputs
from .report_gen import generate_all_reports
from .runner import load_config

_PROC_LOCK = threading.Lock()


def _is_pid_alive(pid: int | None) -> bool:
    if not pid or pid <= 0:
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
    tok_breakdown: dict[str, dict[str, int]] = {
        "today": {"prompt_miss": 0, "cached": 0, "completion": 0, "total": 0},
        "total": {"prompt_miss": 0, "cached": 0, "completion": 0, "total": 0},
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

                recent_runs = [
                    dict(r)
                    for r in conn.execute(
                        """SELECT run_id, mode, model, max_workers, articles_attempted, articles_done,
                                  factors_accepted, records_blocked, operator_gaps_found,
                                  total_tokens, total_cost_rmb, wall_seconds, started_at
                           FROM runs ORDER BY started_at DESC LIMIT 8"""
                    ).fetchall()
                ]
                recent_factors = [
                    dict(r)
                    for r in conn.execute(
                        """SELECT factor_id, name_cn, category, frequency, formula_expr, evidence_verified, created_at
                           FROM factors ORDER BY created_at DESC LIMIT 8"""
                    ).fetchall()
                ]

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
  .w-dot.cap { background: #334155; }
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
    <div class="card">
      <div class="kpi-label">合格因子库（18字段 C级）</div>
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
          <span class="chip" onclick="setProviderPreset('https://api.deepseek.com/v1', 'deepseek-flash')">官方 DeepSeek Flash (1214)</span>
          <span class="chip" onclick="setProviderPreset('https://api.deepseek.com/v1', 'deepseek-chat')">官方 deepseek-chat</span>
          <span class="chip" onclick="setProviderPreset('http://127.0.0.1:8000/v1', 'deepseek-v4.1-flash-1214')">本地 1214 模板</span>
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

      <div class="form-footer">
        <button onclick="saveConfig()">💾 仅保存配置</button>
        <button class="primary" onclick="startRun()">▶ 保存并按上述时长启动</button>
      </div>
      <div id="toast" class="toast"></div>
    </div>

    <!-- Right: Live Monitor & Logs -->
    <div class="stack">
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
        <h2 class="sec-title"><span>最新入库标准因子</span><span style="font-size:12px;color:var(--muted);font-weight:400;">runs/outputs/factors_meta.csv</span></h2>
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

let tokScope = 'today';
let lastStatus = null;
let lastTotalTokensSeen = null;
let clockOffsetMs = 0;

function setTokScope(scope) {
  tokScope = scope;
  $('tabToday').classList.toggle('active', scope === 'today');
  $('tabTotal').classList.toggle('active', scope === 'total');
  if (lastStatus) renderTokenGauge(lastStatus);
}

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

  // Concurrency visual strip (explicitly shows 2 DSH vs 50 API!)
  const wActive = proc.running ? Number(proc.workers || 0) : 0;
  const eng = proc.engine || $('engine').value || 'DSH';
  const wMax = proc.max_engine_workers || (eng === 'DSH' ? 2 : 50);
  const modeHint = eng === 'DSH' ? 'DSH无头上限2，切API可开50' : 'API高并发模式';
  $('workerSummary').innerHTML = proc.running
    ? `当前活跃并发: <strong style="color:var(--text)">${wActive} 个 ${eng} Agent</strong>（${modeHint}）`
    : `当前未运行（已选 ${eng} 引擎，上限 ${wMax} 并发）`;
  const dotsTotal = Math.min(50, wMax);
  let html = '';
  for (let i = 0; i < dotsTotal; i++) {
    html += `<i class="w-dot ${i < wActive ? 'on' : 'cap'}"></i>`;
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

function setProviderPreset(url, mdl) {
  $('base_url').value = url;
  $('model_name').value = mdl;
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
  $('engine').value = cfg.console_defaults.engine;
  $('workers').value = cfg.console_defaults.workers;
  $('limit').value = cfg.console_defaults.limit;
  $('interval').value = cfg.console_defaults.interval;
  $('duration_minutes').value = cfg.console_defaults.duration_minutes;
  onEngineChange();
  const p = cfg.provider_info;
  $('base_url').value = p.base_url || 'https://api.deepseek.com/v1';
  $('model_name').value = p.model || 'deepseek-flash';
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
    const curTotalTok = Number((st.spend && st.spend.tokens) || 0);
    if (lastTotalTokensSeen !== null && curTotalTok > lastTotalTokensSeen) {
      const diff = curTotalTok - lastTotalTokensSeen;
      const pill = $('tokDeltaPill');
      pill.textContent = `+${fmtNum(diff)} tok`;
      pill.classList.add('show');
      setTimeout(() => pill.classList.remove('show'), 4000);
    }
    lastTotalTokensSeen = curTotalTok;

    renderTimeGauge(st);
    renderTokenGauge(st);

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
      <tr>
        <td class="mono" style="white-space:nowrap;color:var(--muted)" title="${f.created_at || ''}">${fmtLocalTime(f.created_at)}</td>
        <td>${f.name_cn}</td>
        <td class="mono">${f.category} · ${f.frequency}</td>
        <td class="expr">${f.formula_expr}</td>
        <td class="mono">${f.evidence_verified ? '✓' : '-'}</td>
      </tr>`).join('') || '<tr><td colspan="5" style="color:var(--muted)">暂无入库因子</td></tr>';
  } catch (e) {
    $('statusText').textContent = '连接断开';
  }
}

loadConfig().then(refreshStatus);
setInterval(refreshStatus, 3000);
setInterval(() => { if (lastStatus) renderTimeGauge(lastStatus); }, 1000);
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
            path = urlparse(self.path).path
            if path in ("/", "/index.html"):
                self._send_html(INDEX_HTML)
                return
            if path == "/api/config":
                self._send_json(read_safe_settings(config_path, example_path))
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
                    client.timeout_sec = 20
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
