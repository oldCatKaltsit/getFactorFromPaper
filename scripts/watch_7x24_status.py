#!/usr/bin/env python3
"""Unified live status dashboard combining 7x24 cycle, factor mining, RSI, and GitHub push history."""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

DEFAULT_ROOT = Path("/opt/quantparaMining")


def _safe_run(cmd: list[str], *, cwd: Path | None = None, timeout: int = 5) -> str:
    try:
        res = subprocess.run(
            cmd,
            cwd=str(cwd) if cwd else None,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        return (res.stdout or "").strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def _read_json(path: Path) -> dict[str, Any]:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _fmt_num(val: Any, suffix: str = "", digits: int = 1) -> str:
    if val is None or val == "-":
        return "-"
    try:
        num = float(val)
    except (TypeError, ValueError):
        return str(val)
    if digits == 0:
        return f"{num:,.0f}{suffix}"
    return f"{num:,.{digits}f}{suffix}"


def _memory_summary() -> str:
    meminfo = Path("/proc/meminfo")
    if not meminfo.exists():
        return "N/A (non-Linux)"
    vals: dict[str, int] = {}
    for line in meminfo.read_text(encoding="utf-8", errors="replace").splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0].endswith(":"):
            try:
                vals[parts[0][:-1]] = int(parts[1])
            except ValueError:
                pass
    total = vals.get("MemTotal", 0)
    avail = vals.get("MemAvailable", 0)
    used = max(0, total - avail)
    swap_t = vals.get("SwapTotal", 0)
    swap_f = vals.get("SwapFree", 0)
    swap_u = max(0, swap_t - swap_f)
    gib = 1024 * 1024
    return (
        f"RAM {used / gib:.2f}/{total / gib:.2f} GiB (可用 {avail / gib:.2f} GiB) | "
        f"Swap {swap_u / gib:.2f}/{swap_t / gib:.2f} GiB"
    )


def _service_state(name: str) -> str:
    if os.name == "nt":
        return "n/a"
    out = _safe_run(["systemctl", "is-active", name])
    return out or "unknown"


def parse_cycle_log(log_path: Path) -> dict[str, Any]:
    info: dict[str, Any] = {
        "cycle": "-",
        "phase": "-",
        "phase_started": "-",
        "last_mine_line": "-",
        "pages_events": [],
    }
    if not log_path.exists():
        return info
    lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
    # Scan recent 4000 lines for cycle state and [PAGES] events
    tail = lines[-4000:]
    pending_json: list[str] = []
    collecting_json = False
    current_label = ""
    current_ts = ""
    pages_events: list[dict[str, Any]] = []

    for line in tail:
        m_cyc = re.search(r"CYCLE (\d+) START", line)
        if m_cyc:
            info["cycle"] = f"Cycle {m_cyc.group(1)}"
        m_mine = re.search(r"^\[([0-9\-: ]+)\]\s+\[CYCLE (\d+)\]\[MINE #(\d+)\]\s+Starting factor mining", line)
        if m_mine:
            info["cycle"] = f"Cycle {m_mine.group(2)}"
            info["phase"] = "3h 挖库中 (Mining)"
            info["phase_started"] = m_mine.group(1)
        m_rsi = re.search(r"^\[([0-9\-: ]+)\]\s+\[CYCLE (\d+)\]\[RSI #(\d+)\]\s+Starting RSI", line)
        if m_rsi:
            info["cycle"] = f"Cycle {m_rsi.group(2)}"
            info["phase"] = "1.5h RSI 自迭代中"
            info["phase_started"] = m_rsi.group(1)
        if "[运行中]" in line or "[结束:" in line:
            info["last_mine_line"] = line.strip()

        m_p_start = re.search(r"^\[([0-9\-: ]+)\]\s+\[PAGES\]\[(.+?)\]\s+Exporting and pushing", line)
        if m_p_start:
            current_ts = m_p_start.group(1)
            current_label = m_p_start.group(2)
            pending_json = []
            collecting_json = False
            continue
        if current_label and line.strip() == "{":
            collecting_json = True
            pending_json = ["{"]
            continue
        if collecting_json:
            pending_json.append(line)
            if line.strip() == "}":
                collecting_json = False
                try:
                    payload = json.loads("\n".join(pending_json))
                except ValueError:
                    payload = {}
                pages_events.append({
                    "ts": current_ts,
                    "label": current_label,
                    "status": payload.get("sync_status", "-"),
                    "factors": payload.get("factors_total"),
                    "articles": payload.get("articles_total"),
                    "commit": payload.get("commit", "-"),
                    "rc": None,
                })
            continue
        m_p_end = re.search(r"^\[([0-9\-: ]+)\]\s+\[PAGES\]\[(.+?)\]\s+Snapshot push exited with rc=(\d+)", line)
        if m_p_end:
            rc = int(m_p_end.group(3))
            if pages_events and pages_events[-1]["label"] == m_p_end.group(2) and pages_events[-1]["rc"] is None:
                pages_events[-1]["rc"] = rc
                pages_events[-1]["ts"] = m_p_end.group(1)
            else:
                pages_events.append({
                    "ts": m_p_end.group(1),
                    "label": m_p_end.group(2),
                    "status": "ok" if rc == 0 else f"rc={rc}",
                    "factors": None,
                    "articles": None,
                    "commit": "-",
                    "rc": rc,
                })
            current_label = ""

    info["pages_events"] = pages_events[-8:]
    return info


def query_mining_db(db_path: Path) -> dict[str, Any]:
    out: dict[str, Any] = {
        "available": False,
        "queue": {},
        "factors_total": 0,
        "verified_total": 0,
        "colors": {},
        "today_articles": 0,
        "today_factors": 0,
        "recent_factors": [],
    }
    if not db_path.exists():
        return out
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=3.0)
        conn.row_factory = sqlite3.Row
    except sqlite3.Error:
        return out
    try:
        out["available"] = True
        out["queue"] = dict(conn.execute("SELECT status, count(*) FROM articles GROUP BY status").fetchall())
        row = conn.execute("SELECT count(*), coalesce(sum(evidence_verified), 0) FROM factors").fetchone()
        out["factors_total"] = int(row[0] or 0)
        out["verified_total"] = int(row[1] or 0)
        cols = {r[1] for r in conn.execute("PRAGMA table_info(factors)").fetchall()}
        if "status_color" in cols:
            out["colors"] = dict(conn.execute(
                "SELECT coalesce(status_color,'unknown'), count(*) FROM factors GROUP BY 1"
            ).fetchall())
        today = datetime.now().date().isoformat()
        out["today_articles"] = int(conn.execute(
            "SELECT count(*) FROM articles WHERE date(created_at,'localtime')=?", (today,)
        ).fetchone()[0])
        out["today_factors"] = int(conn.execute(
            "SELECT count(*) FROM factors WHERE date(created_at,'localtime')=?", (today,)
        ).fetchone()[0])
        color_expr = "f.status_color" if "status_color" in cols else "''"
        recent = conn.execute(
            f"""SELECT f.name_cn, f.name_en, {color_expr} AS color, f.evidence_verified,
                       coalesce(a.institution, a.source_kind, '') AS org,
                       datetime(f.created_at,'localtime') AS ts
                FROM factors f LEFT JOIN articles a USING(article_id)
                ORDER BY f.rowid DESC LIMIT 5"""
        ).fetchall()
        out["recent_factors"] = [dict(r) for r in recent]
    except sqlite3.Error:
        pass
    finally:
        conn.close()
    return out


def format_progress_event(ev: dict[str, Any]) -> str | None:
    ts = str(ev.get("timestamp", ""))[-8:]
    phase = ev.get("phase", "")
    it = ev.get("iteration", 0)
    event = ev.get("event", "")
    phase_map = {
        "baseline_dev": "基线 Dev",
        "baseline_holdout": "基线 Holdout",
        "optimizer": f"第{it}轮·优化器",
        "candidate_dev": f"第{it}轮·候选Dev",
        "candidate_dev_confirm": f"第{it}轮·二次复测",
        "final_holdout": "终审 Holdout",
        "unit_tests": "全量单测",
        "publish": "远端发布",
    }
    label = phase_map.get(phase, phase or event)
    if event == "task_done":
        err = ev.get("errors") or {}
        err_s = f" | 拦截 {err}" if err else ""
        tok = ev.get("total_tokens")
        tok_s = f" | tok {tok}" if tok is not None else ""
        return (
            f"[{ts}] [{label}] ({ev.get('index')}/{ev.get('total')}) {ev.get('task_id')} | "
            f"{ev.get('status')} | {ev.get('latency_sec')}s | 有效 {ev.get('accepted')}/{ev.get('raw_factors')}"
            f"{tok_s}{err_s}"
        )
    if event == "task_start":
        return f"[{ts}] [{label}] ({ev.get('index')}/{ev.get('total')}) 正在评测 {ev.get('task_id')}..."
    if event == "phase_done":
        return (
            f"[{ts}] [{label}] 完成 | 质量 {ev.get('quality_score')} | "
            f"有效因子 {ev.get('pos_accepted')} | 均耗 {ev.get('avg_latency_sec')}s"
        )
    if event == "optimizer_done":
        return f"[{ts}] [{label}] 生成补丁: {ev.get('hypothesis', '')}"
    if event == "proposal_rejected":
        return f"[{ts}] [{label}] 补丁拦截: {ev.get('reason', '')}"
    if event == "efficiency_confirm_start":
        return f"[{ts}] [{label}] 命中方案 A 效率双降，启动按需第 2 次确认评测..."
    if event == "holdout_verdict":
        return f"[{ts}] [{label}] Holdout={ev.get('status')} ({ev.get('before')} -> {ev.get('after')})"
    if event == "unit_tests_done":
        return f"[{ts}] [{label}] ok={ev.get('ok')} | {ev.get('count')} 项 | {ev.get('latency_sec')}s"
    if event == "publish_done":
        return f"[{ts}] [{label}] pushed={ev.get('pushed')} created={ev.get('created')} {ev.get('url', '')}"
    return None


def collect_rsi_status(rsi_dir: Path, run_id: str | None = None) -> dict[str, Any]:
    runs_dir = rsi_dir / "runs"
    out: dict[str, Any] = {
        "run_dir": None,
        "summary": {},
        "recent_progress": [],
        "ledger_rows": [],
        "publications": [],
    }
    if not runs_dir.exists():
        return out
    run_dirs = sorted(
        [p for p in runs_dir.iterdir() if p.is_dir() and p.name.startswith("202")],
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    if not run_dirs:
        return out

    # Collect recent GitHub PR/branch publications across last 10 runs
    for rd in run_dirs[:12]:
        s = _read_json(rd / "summary.json")
        pub = s.get("publication")
        if pub or (s.get("kept", 0) > 0 and s.get("branch")):
            out["publications"].append({
                "run_id": rd.name,
                "branch": s.get("branch", "-"),
                "kept": s.get("kept", 0),
                "holdout": s.get("holdout_status", "-"),
                "pushed": bool((pub or {}).get("pushed")),
                "created": bool((pub or {}).get("created")),
                "url": (pub or {}).get("url") or "(仅本地保存/未推送)",
            })
        if len(out["publications"]) >= 5:
            break

    target = runs_dir / run_id if run_id else run_dirs[0]
    if not target.exists():
        return out
    out["run_dir"] = target
    out["summary"] = _read_json(target / "summary.json")

    prog_path = target / "progress.jsonl"
    if prog_path.exists():
        formatted: list[str] = []
        for raw in prog_path.read_text(encoding="utf-8", errors="replace").splitlines()[-40:]:
            if not raw.strip():
                continue
            try:
                ev = json.loads(raw)
            except ValueError:
                continue
            line = format_progress_event(ev)
            if line:
                formatted.append(line)
        out["recent_progress"] = formatted[-8:]

    ledger_path = target / "ledger.jsonl"
    if ledger_path.exists():
        rows = []
        for raw in ledger_path.read_text(encoding="utf-8", errors="replace").splitlines():
            if not raw.strip():
                continue
            try:
                rows.append(json.loads(raw))
            except ValueError:
                continue
        out["ledger_rows"] = rows[-6:]
    return out


def collect_gh_pages_git_log(miner_dir: Path) -> list[str]:
    if not (miner_dir / ".git").exists():
        return []
    out = _safe_run(
        ["git", "log", "origin/gh-pages", "-n", "5", "--date=format:%Y-%m-%d %H:%M",
         "--pretty=format:%cd | %h | %s"],
        cwd=miner_dir,
    )
    if not out:
        out = _safe_run(
            ["git", "log", "gh-pages", "-n", "5", "--date=format:%Y-%m-%d %H:%M",
             "--pretty=format:%cd | %h | %s"],
            cwd=miner_dir,
        )
    return [line for line in out.splitlines() if line.strip()]


def render_dashboard(root: Path, *, run_id: str | None = None) -> str:
    miner_dir = root / "agentParaSearch"
    rsi_dir = root / "rsi-runner"
    log_path = root / "session_7x24_3h_mine_1h30_rsi.log"

    cycle_info = parse_cycle_log(log_path)
    status_json = _read_json(miner_dir / "runs" / "status.json")
    db_info = query_mining_db(miner_dir / "runs" / "state.sqlite")
    rsi_info = collect_rsi_status(rsi_dir, run_id=run_id)
    pages_git = collect_gh_pages_git_log(miner_dir)

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    lines: list[str] = []
    sep = "=" * 78

    lines.append(sep)
    lines.append(f"  Quant 7x24 统一监控看板  |  刷新时间: {now_str}")
    lines.append(sep)

    # 1. System & 7x24 Cycle
    cyc_svc = _service_state("quant-7x24-cycle.service")
    odl_svc = _service_state("odl-hybrid.service")
    lines.append("【1. 7x24 总控与资源状态】")
    lines.append(f"  服务状态 : quant-7x24-cycle={cyc_svc} | odl-hybrid={odl_svc}")
    lines.append(f"  当前周期 : {cycle_info['cycle']} | 阶段: {cycle_info['phase']} (始于 {cycle_info['phase_started']})")
    lines.append(f"  系统内存 : {_memory_summary()}")
    lines.append("")

    # 2. Mining Dashboard
    lines.append("【2. 挖库看板 (agentParaSearch)】")
    if status_json:
        gate = status_json.get("overseas_gate") or {}
        spend = status_json.get("spend") or {}
        sw = f"{status_json.get('scout_active', 0)}/{status_json.get('scout_workers', '-')}"
        rw = f"{status_json.get('reader_active', 0)}/{status_json.get('reader_workers', '-')}"
        lines.append(
            f"  引擎状态 : phase={status_json.get('phase', '-')} | 模型={status_json.get('model', '-')} | "
            f"搜索 {sw} · 阅读 {rw} | 更新于 {status_json.get('updated', '-')}"
        )
        lines.append(
            f"  配比闸门 : {gate.get('reason') or ('纯国内模式' if status_json.get('overseas_throttled') else '运行中')} | "
            f"今日 Token={_fmt_num(spend.get('daily_tokens'), digits=0)} | 估算 ¥{_fmt_num(spend.get('daily_rmb'), digits=4)}"
        )
    if cycle_info["last_mine_line"] != "-":
        lines.append(f"  最新心跳 : {cycle_info['last_mine_line']}")
    if db_info["available"]:
        q = db_info["queue"]
        c = db_info["colors"]
        lines.append(
            f"  文献队列 : DONE={q.get('DONE', 0)} | READY={q.get('READY', 0)} | PROC={q.get('PROCESSING', 0)} | "
            f"SKIP={q.get('SKIPPED_NON_FACTOR', 0)} | UNVERIFIED={q.get('UNVERIFIED', 0)} | 今日新增文献={db_info['today_articles']}"
        )
        lines.append(
            f"  因子总库 : 总计={db_info['factors_total']} (核验通过 {db_info['verified_total']}) | "
            f"绿={c.get('green', 0)} 黄={c.get('yellow', 0)} 红={c.get('red', 0)} | 今日新入库={db_info['today_factors']}"
        )
        if db_info["recent_factors"]:
            lines.append("  最近入库 5 条因子:")
            for f in db_info["recent_factors"]:
                name = f.get("name_cn") or f.get("name_en") or "-"
                tag = f.get("color") or ("verified" if f.get("evidence_verified") else "pending")
                lines.append(f"    - [{tag:<6}] {name} | 来源: {f.get('org') or '-'} | {f.get('ts')}")
    else:
        lines.append("  数据库   : 未找到 runs/state.sqlite")
    lines.append("")

    # 3. RSI Dashboard
    lines.append("【3. RSI 自迭代看板 (rsi-runner · 方案 A)】")
    if rsi_info["run_dir"] is None:
        lines.append("  暂无 RSI 运行目录。")
    else:
        s = rsi_info["summary"]
        state_tag = f"已结束 ({s.get('stop_reason', '-')})" if s else "运行中 (LIVE)"
        lines.append(
            f"  最新目录 : {rsi_info['run_dir'].name} | 状态: {state_tag} | "
            f"KEEP={s.get('kept', '-')} | Holdout={s.get('holdout_status', '-')}"
        )
        if s.get("baseline") and s.get("final"):
            b, f = s["baseline"], s["final"]
            lines.append(
                f"  Dev 指标 : 质量 {_fmt_num(b.get('quality_score'))} -> {_fmt_num(f.get('quality_score'))} | "
                f"阳性因子 {b.get('pos_accepted', '-')} -> {f.get('pos_accepted', '-')} | "
                f"TPF {_fmt_num(b.get('tokens_per_factor'), digits=0)} -> {_fmt_num(f.get('tokens_per_factor'), digits=0)} | "
                f"SPF {_fmt_num(b.get('seconds_per_factor'), 's')} -> {_fmt_num(f.get('seconds_per_factor'), 's')}"
            )
        if rsi_info["ledger_rows"]:
            lines.append("  近期轮次 (ledger.jsonl):")
            for row in rsi_info["ledger_rows"]:
                bm = (row.get("before") or {}).get("metrics") or {}
                am = (row.get("after") or {}).get("metrics") or {}
                q_str = f"{_fmt_num(bm.get('quality_score'))}->{_fmt_num(am.get('quality_score'))}"
                tpf_str = f"{_fmt_num(bm.get('tokens_per_factor'), digits=0)}->{_fmt_num(am.get('tokens_per_factor'), digits=0)}"
                lines.append(
                    f"    第{row.get('iteration')}轮 | {row.get('decision', '-'):<7} | "
                    f"Q {q_str} | TPF {tpf_str} | {row.get('reason', '-')}"
                )
        if rsi_info["recent_progress"]:
            lines.append("  实时进度 (progress.jsonl 最近 8 条):")
            for line in rsi_info["recent_progress"]:
                lines.append(f"    {line}")
    lines.append("")

    # 4. GitHub Push Records
    lines.append("【4. GitHub 推送记录 (gh-pages 看板 + RSI PR 分支)】")
    lines.append("  ① 每小时可视化看板推送 ([PAGES] 日志):")
    if cycle_info["pages_events"]:
        for ev in cycle_info["pages_events"]:
            fac_s = f"{ev['factors']}因子/{ev['articles']}篇" if ev["factors"] is not None else "-"
            lines.append(
                f"    - [{ev['ts']}] {ev['label']} | status={ev['status']} | {fac_s} | commit={ev['commit']} | rc={ev['rc']}"
            )
    else:
        lines.append("    (本次 7x24 日志暂无 [PAGES] 推送记录，首轮将在挖库满 1 小时触发)")

    lines.append("  ② gh-pages 远端最近 5 次提交:")
    if pages_git:
        for gline in pages_git:
            lines.append(f"    - {gline}")
    else:
        lines.append("    (未检测到本地 origin/gh-pages 提交历史)")

    lines.append("  ③ RSI 分支 / PR 推送记录:")
    if rsi_info["publications"]:
        for p in rsi_info["publications"]:
            lines.append(
                f"    - {p['run_id']} | keep={p['kept']} | holdout={p['holdout']} | "
                f"pushed={p['pushed']} | {p['url']}"
            )
    else:
        lines.append("    (近期无 RSI 保留提交记录)")
    lines.append(sep)
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Unified 7x24 status dashboard (Mining + RSI + GitHub Push History)."
    )
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT, help="Parent directory containing agentParaSearch & rsi-runner")
    parser.add_argument("--run-id", default="", help="Optional specific RSI run directory name")
    parser.add_argument("-w", "--watch", action="store_true", help="Continuously refresh the dashboard")
    parser.add_argument("-i", "--interval", type=float, default=5.0, help="Refresh interval seconds in --watch mode (default 5s)")
    args = parser.parse_args(argv)

    root = args.root.resolve()
    run_id = args.run_id.strip() or None
    if not args.watch:
        print(render_dashboard(root, run_id=run_id))
        return 0
    try:
        while True:
            output = render_dashboard(root, run_id=run_id)
            sys.stdout.write("\033[2J\033[H" + output + "\n[按 Ctrl+C 退出实时监控，不影响后台 7x24 服务]\n")
            sys.stdout.flush()
            time.sleep(max(1.0, args.interval))
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
