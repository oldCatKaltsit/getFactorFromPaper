"""Restartable scheduler for the paper miner. One writer per state directory."""
from __future__ import annotations

import concurrent.futures
import json
import os
import sqlite3
import threading
import time
from collections import Counter, deque
from contextlib import contextmanager, nullcontext, suppress
from copy import deepcopy
from datetime import datetime
from functools import partial
from pathlib import Path
from urllib.error import HTTPError

from . import PACKAGE_ROOT, cn_academic
from .activity import AgentActivityTracker
from .cn_sources import CN_INBOX_CHANNELS, ingest_cn_industry_sources
from .source_policy import compute_region_quota, evaluate_overseas_gate
from .crossref import ingest_crossref, ingest_bibtex
from .reports_feed import refresh
from .dashboard import render
from .budget import Budget, usage
from .db import StateStore
from .ingest import CN_ARXIV_KEYWORDS, ingest_arxiv, ingest_catalog_seeds, ingest_inbox
from .llm_client import MAX_COMPANY_CONTEXT_TOKENS, MockLLMClient, OpenAICompatClient


_WRITE_LOCK = threading.Lock()


def write(path, data):
    path = Path(path)
    text = data if isinstance(data, str) else json.dumps(
        data, ensure_ascii=False, indent=2)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    with _WRITE_LOCK:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(text, encoding='utf8')
            for attempt in range(5):
                try:
                    os.replace(tmp, path)
                    return
                except PermissionError:
                    if attempt == 4:
                        if path.name in ('status.json', 'dashboard.html'):
                            return
                        raise
                    time.sleep(0.03)
        finally:
            with suppress(OSError):
                if tmp.exists():
                    tmp.unlink()


@contextmanager
def exclusive(folder):
    folder.mkdir(exist_ok=True, parents=True)
    with (folder / 'scheduler.lock').open('a+b') as file:
        file.seek(0)
        try:
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise RuntimeError('Scheduler already active or lock unavailable') from exc
        yield


def sources(store):
    with store.transaction() as conn:
        return dict(conn.execute("""
            SELECT source_kind || '/' || CASE
                WHEN local_path LIKE '%_lead.txt' THEN 'excerpt'
                WHEN local_path LIKE '%_abstract.txt' OR source_kind='crossref_abstract' THEN 'abstract'
                WHEN lower(local_path) LIKE '%.pdf' THEN 'pdf'
                ELSE 'local_text' END, count(*) FROM articles GROUP BY 1
        """).fetchall())


def daily(store, folder, hour, now):
    day = now.date().isoformat()
    if now.hour < hour:
        return
    with store.transaction() as conn:
        values = []
        for table in ('articles', 'factors', 'blocked_records', 'telemetry'):
            values.append(conn.execute(
                f"SELECT count(*) FROM {table} WHERE date(created_at,'localtime')=?", (day,)
            ).fetchone()[0])
        verified = conn.execute(
            "SELECT count(*) FROM factors WHERE date(created_at,'localtime')=? AND evidence_verified=1",
            (day,)).fetchone()[0]
    totals = usage(store)
    coverage = '，'.join(f'{k} {n}' for k,n in sources(store).items())
    write(folder / f'daily-{day}.md',
          f'# 文献提取日报 {day}（截至 {now:%H:%M}）\n\n'
          f'- 新增文献 {values[0]} 篇，候选因子 {values[1]} 条，其中证据校验通过 {verified} 条。\n'
          f'- 拦截 {values[2]} 条，模型调用记录 {values[3]} 条。\n'
          f'- 累计材料分布（PDF 仅指文件格式） {coverage}。\n'
          f'- 今日 {totals["daily_tokens"]:,} tokens，估算 ¥{totals["daily_rmb"]:.4f}。\n'
          f'- DSH 会话累计 {totals["dsh_tokens"]:,} tokens，历史字节估算 {totals["legacy_estimate"]:,}，缺用量 {totals["unavailable"]} 次。累计估算 ¥{totals["rmb"]:.4f}。以上为候选，不代表回测结果。\n')


def split_agent_pool(total_workers: int, requested_scouts: int = 30) -> tuple[int, int]:
    """Return independent (search workers, reader agents) limits."""
    agents = max(1, min(60, int(total_workers or 50)))
    search_workers = max(1, min(50, int(requested_scouts or 30)))
    return search_workers, agents


def build_scout_ids(scout_workers: int = 30, domestic_ratio: float = 0.9) -> list[str]:
    """Allocate unique search IDs, scaling channels with independent keyword cursors."""
    n = max(1, min(50, int(scout_workers or 30)))
    ratio = min(1.0, max(0.0, float(domestic_ratio)))
    overseas = 0 if ratio >= 0.99 else compute_region_quota(n, ratio)[1]
    if ratio < 0.6:
        overseas = max(min(n, 2), overseas)
    domestic = n - overseas
    cn = ["scout-eastmoney", "scout-sina", "scout-cn_funds", "scout-cn_academic",
          "scout-cn-arxiv", "scout-cn_journal", "scout-local", "scout-eastmoney-2",
          "scout-snowball"][:domestic]
    channels = ("eastmoney", "sina", "cn-arxiv", "unverified")
    for i in range(domestic - len(cn)):
        channel = channels[i % len(channels)]
        first = {"eastmoney": 3, "unverified": 1}.get(channel, 2)
        cn.append(f"scout-{channel}-{first + i // len(channels)}")
    abroad = ["scout-arxiv"] if overseas else []
    abroad.extend(f"scout-crossref-{i}" for i in range(1, overseas))
    return cn + abroad if ratio >= 0.6 else abroad + cn


class Scheduler:
    def __init__(self, runner, folder, settings, offline=False, inbox=None, config_path=None):
        self.collect_only = False
        self.runner = runner
        self.total_workers = max(1, min(60, int(getattr(runner, "max_workers", 50) or 50)))
        self._dsh = runner.config.get('provider', {}).get('name') == 'dsh-headless'
        self.activity = getattr(runner, "activity", None) or AgentActivityTracker(folder)
        self.runner.stop_file = folder / 'STOP'
        self.store = runner.store
        self.folder = folder
        self.settings = settings
        self.offline = offline
        self.inbox = inbox or PACKAGE_ROOT / 'inbox'
        self.config_path = Path(config_path) if config_path else None
        self._config_mtime = None
        self.cursor = folder / 'schedule.json'
        self.state = json.loads(self.cursor.read_text('utf8')) if self.cursor.exists() else {}
        self.retry_after = 600
        self.errors = {}
        self.result = {}
        self._lock = threading.Lock()
        self._pending_lock = threading.Lock()
        self._pending_db = None
        self._dual_engine = False
        self.scout_active = 0
        self._cooldowns = {}
        self._channel_errors = Counter()
        self._dry_streaks = Counter()
        self._shard_turn = 0
        self._region_refresh = 0.0
        self._today = {}
        self._search_settings = None
        ratio = float(settings.get('domestic_ratio', 0.9))
        self.overseas_gate = evaluate_overseas_gate(0, 0, 1.0 if ratio >= 0.99 else ratio,
                                                    burst_cap=int(settings.get('overseas_burst_cap', 2)))
        self.overseas_gate['starvation_relief'] = False
        self._last_pages_push = 0.0
        self._last_pages_sig: tuple[int, int] | None = None
        self._pages_push_thread: threading.Thread | None = None
        self._apply_worker_split()

    def _apply_worker_split(self):
        search_target = self.settings.get("search_workers", self.settings.get("scout_workers", 30))
        agent_target = int(self.settings.get("agent_workers", self.total_workers) or 0)
        if agent_target <= 0:
            agent_target = self.total_workers
        if self._dsh:
            agent_target = min(2, agent_target)
        scouts, readers = split_agent_pool(agent_target, search_target)
        with self._lock:
            self.settings.update(scout_workers=scouts, search_workers=scouts)
            self._effective_scouts = scouts
            if not self._dual_engine and readers != self.runner.max_workers and hasattr(self.runner, 'update_max_workers'):
                self.runner.update_max_workers(readers)
            else:
                self.runner.max_workers = readers
            self.total_workers = readers
        self.store.academic_weight = self.settings.get('academic_weight', 0.6)
        self.runner.config.setdefault('scheduler', {})['domestic_ratio'] = self.settings.get('domestic_ratio', 0.9)
        self.runner.config.setdefault('scheduler', {})['strict_evidence'] = bool(self.settings.get('strict_evidence', False))

    def _reload_live_settings(self):
        raw = {}
        if self.config_path:
            with suppress(OSError, ValueError):
                mtime = self.config_path.stat().st_mtime_ns
                raw = json.loads(self.config_path.read_text(encoding='utf-8'))
                self._config_mtime = mtime
        sched = raw.get('scheduler') or {}
        bud = raw.get('budget') or {}
        runner = self.runner
        # Compare raw aliases so an edit to just the legacy key survives later reloads.
        search = {k: sched[k] for k in ('search_workers', 'scout_workers') if k in sched}
        if search and search != self._search_settings:
            previous = self._search_settings or {}
            target = search.get('search_workers', search.get('scout_workers'))
            if 'scout_workers' in search and search.get('search_workers') == previous.get('search_workers'):
                target = search['scout_workers']
            with suppress(TypeError, ValueError, OverflowError):
                self.settings['search_workers'] = int(target or 30)
                self._search_settings = search
        agent_target = sched.get('agent_workers')
        if 'agent_workers' not in sched and not self._dsh and isinstance(runner.client, OpenAICompatClient):
            agent_target = (raw.get('console_defaults') or {}).get('workers')
        if agent_target is not None:
            with suppress(TypeError, ValueError, OverflowError):
                self.settings['agent_workers'] = int(agent_target)
        try:
            limits = Budget.read_limits({**runner.budget, **bud}, {**self.settings, **sched})
        except ValueError:
            limits = None
        for key in (
            'continuous_search', 'search_hours', 'search_results',
            'max_backlog', 'crossref_results', 'report_downloads', 'report_hour',
            'daily_rmb', 'daily_tokens', 'domestic_ratio', 'cn_sources_enabled',
            'academic_weight', 'cn_academic_enabled', 'sina_reports_enabled',
            'cn_academic_require_pdf', 'cn_lab_watchlist_enabled', 'cn_arxiv_enabled',
            'eastmoney_api_enabled', 'strict_evidence', 'overseas_burst_cap', 'cn_max_per_site',
            'pages_auto_push', 'pages_push_interval_min',
        ):
            if key in sched and (limits is not None or key not in ('daily_rmb', 'daily_tokens')):
                self.settings[key] = sched[key]
        if limits is not None:
            for key in ('max_cost_rmb', 'max_total_tokens'):
                if key in bud:
                    runner.config.setdefault('budget', {})[key] = bud[key]
                    runner.budget[key] = bud[key]
        guard = runner.guard
        provider = raw.get('provider') or {}
        client = runner.client
        if isinstance(client, OpenAICompatClient) and isinstance(provider, dict):
            with suppress(TypeError, ValueError, OverflowError):
                timeout = int(provider.get('timeout_sec', client.timeout_sec))
                tokens = int(provider.get('max_tokens', client.max_tokens))
                cap = int(provider.get('max_tokens_cap', client.max_tokens_cap))
                if min(timeout, tokens, cap) > 0:
                    with guard.lock if guard is not None else nullcontext():
                        client.timeout_sec = timeout
                        client.set_output_limits(tokens, cap)
                        if guard is not None:
                            guard.output = min(client.max_tokens_cap, MAX_COMPANY_CONTEXT_TOKENS)
        if guard is not None and limits is not None:
            with guard.lock:
                old_limits = dict(guard.limits)
                guard.limits = limits
                key = guard.reason
                old_lim = old_limits.get(key, 0) if key else 0
                new_lim = limits.get(key, 0) if key else 0
                relaxed = key in limits and (new_lim <= 0 or (old_lim > 0 and new_lim > old_lim))
                if relaxed and (new_lim <= 0 or usage(self.store)[key] < new_lim):
                    guard.reason = None
                if relaxed and runner._budget_tripped and not guard.reason and not self._budget_reason():
                    runner._budget_tripped = False
                    if not runner.stop_file.exists():
                        runner._stop_event.clear()
        self._apply_worker_split()

    def _maybe_sync_pages(self, *, force: bool = False, timeout_sec: int = 45) -> bool:
        try:
            raw_flag = self.settings.get('pages_auto_push', False)
            enabled = (
                raw_flag.strip().lower() in ('1', 'true', 'yes', 'on')
                if isinstance(raw_flag, str)
                else bool(raw_flag)
            )
            if not enabled or self.offline:
                return False
            if self._pages_push_thread is not None and self._pages_push_thread.is_alive():
                return False
            try:
                interval_min = max(5, min(1440, int(self.settings.get('pages_push_interval_min', 30) or 30)))
            except (TypeError, ValueError):
                interval_min = 30
            now = time.monotonic()
            if not force and self._last_pages_push > 0 and (now - self._last_pages_push) < interval_min * 60:
                return False
            with self.store.transaction() as db:
                fac_cnt = int(db.execute("SELECT COUNT(*) FROM factors").fetchone()[0])
                done_cnt = int(db.execute("SELECT COUNT(*) FROM articles WHERE status='DONE'").fetchone()[0])
            sig = (fac_cnt, done_cnt)
            if self._last_pages_sig == sig:
                self._last_pages_push = now
                return False
            self._last_pages_push = now
        except Exception as exc:
            with suppress(OSError):
                print(f"[{datetime.now():%H:%M:%S}] [Pages同步] 预检异常（不影响挖掘）: {type(exc).__name__}", flush=True)
            return False

        def _run_sync():
            try:
                from .pages_snapshot import publish_pages_snapshot, sanitize_public_text
                res = publish_pages_snapshot(self.store.db_path, PACKAGE_ROOT, push=True, timeout_sec=timeout_sec)
                status = res.get("sync_status")
                if status in ("pushed", "unchanged"):
                    self._last_pages_sig = sig
                with suppress(OSError):
                    if status == "pushed":
                        print(f"[{datetime.now():%H:%M:%S}] [Pages同步] 已自动推送脱敏快照至 {res.get('branch', 'gh-pages')}（{res.get('factors_total', 0)} 因子 / {res.get('articles_total', 0)} 文献）", flush=True)
                    elif status not in ("pushed", "unchanged"):
                        detail = sanitize_public_text(str(res.get('detail', '')))[:120]
                        print(f"[{datetime.now():%H:%M:%S}] [Pages同步] 推送未完成（不影响挖掘）: {status} {detail}", flush=True)
            except Exception as exc:
                with suppress(OSError):
                    from .pages_snapshot import sanitize_public_text
                    msg = sanitize_public_text(f"{type(exc).__name__}: {exc}")[:120]
                    print(f"[{datetime.now():%H:%M:%S}] [Pages同步] 异常（不影响挖掘）: {msg}", flush=True)

        t = threading.Thread(target=_run_sync, name='pages-sync', daemon=True)
        self._pages_push_thread = t
        t.start()
        return True

    def status(self, phase, **extra):
        now = datetime.now().astimezone()
        with self.store.transaction() as db:
            candidates, verified = db.execute(
                "SELECT count(*), coalesce(sum(evidence_verified),0) FROM factors").fetchone()
        with self._lock:
            res_copy = dict(self.result)
            err_copy = dict(self.errors)
            next_search = self.state.get('next_search')
            gate_copy = dict(self.overseas_gate)
            extra.update(scout_workers=self._effective_scouts, reader_workers=self.runner.max_workers,
                         search_workers=self._effective_scouts, agent_workers=self.runner.max_workers)
            if self._dual_engine:
                extra.update(dual_engine=True, scout_active=self.scout_active)
                if phase == 'idle' and (self.scout_active or extra.get('reader_active')):
                    phase = 'running'
            extra['scout_utilization_pct'] = round(min(100.0, 100.0 * extra.get('scout_active', 0) / self._effective_scouts), 1)
            extra['reader_utilization_pct'] = round(min(100.0, 100.0 * extra.get('reader_active', 0) / self.runner.max_workers), 1)
        snapshot = dict(candidates=candidates, verified=verified, updated=now.isoformat(timespec='seconds'), phase=phase, model=self.runner.client.model,
                        pid=os.getpid(), sources=res_copy, errors=err_copy,
                        materials=sources(self.store), queue=self.store.article_status_counts(), spend=usage(self.store),
                        next_search=next_search, overseas_throttled=not gate_copy.get('allow_overseas', True),
                        overseas_gate=gate_copy, yield_stats=self.store.yield_stats(), **extra)
        write(self.folder / 'status.json', snapshot)
        write(self.folder / 'dashboard.html', render(snapshot))
        return snapshot

    def progress(self, *, refill=False):
        if (self.folder / 'STOP').exists() or (self._dual_engine and self.runner._stop_event.is_set()):
            raise InterruptedError("stop requested")
        if self._dual_engine:
            pending = self._pending()
            if pending >= self.settings['max_backlog']:
                raise InterruptedError("backlog full")
            if refill and pending >= 40:
                with self._lock:
                    self.overseas_gate['starvation_relief'] = False
                raise InterruptedError("refill complete")
        else:
            self.status('collecting')

    def _channel_error(self, name, exc):
        limited = getattr(exc, 'code', None) == 429
        with self._lock:
            if self._dual_engine:
                self._channel_errors[name] += 1
                delays = (30, 90, 300) if limited else (15, 45, 180)
                delay = delays[min(3, self._channel_errors[name]) - 1]
                self._cooldowns[name] = max(self._cooldowns.get(name, 0), time.time() + delay)
            elif limited:
                seconds = str((getattr(exc, 'headers', None) or {}).get('Retry-After', ''))
                self.retry_after = max(1800, int(seconds) if seconds.isdigit() else 0)
            self.errors[name] = type(exc).__name__ + str(getattr(exc, 'code', ''))
        if isinstance(exc, HTTPError):
            with suppress(OSError):
                exc.close()

    def attempt(self, name, action):
        try:
            out = action()
            with self._lock:
                self.result[name] = out
                self.errors.pop(name, None)
                self._channel_errors.pop(name, None)
            return True
        except InterruptedError:
            raise
        except Exception as exc:
            self._channel_error(name, exc)
            return False

    def _scout_step(self, name, action, detail="", *, agent_id="scout-local"):
        targets = {
            "cn_sources": "国内私募与基金研究", "inbox": "扫描本地收件箱", "scholar_bib": "解析 Scholar BibTeX",
            "eastmoney": "东财研报周索引", "eastmoney_api": "东财金工策略研报",
            "eastmoney_api_2": "东财行业量化研报", "cn_arxiv": "arXiv 中国市场研究",
            "sina_reports": "新浪财经公开研报", "sina_latest": "新浪财经最新研报", "cn_journal": "国内金融核心期刊",
            "cn_lab_watchlist": "国内高校持续研究课题组",
            "cn_snowball": "文献引用雪球追踪", "catalog": "检索文献目录",
            "latest": "arXiv 最新论文", "history": "arXiv 历史论文",
            "arxiv": "arXiv 全文检索", "unverified": "补全待核验论文全文",
            "crossref": "Crossref 通道 1",
        }
        target_label = targets.get(name)
        if not target_label:
            if name.startswith("crossref_"):
                target_label = f"Crossref 通道 {name.split('_', 1)[1]}"
            elif name.startswith("cn_academic"):
                suffix = name.split("_", 2)[2] if name.count("_") >= 2 else "1"
                target_label = f"国内高校论文通道 {suffix}"
            else:
                target_label = name
        fields = dict(role="联网采集", stage=name, target=target_label,
                      action="扫描收件箱" if name == "inbox" else "在网上找文章")
        started = time.monotonic()
        ok = False
        with suppress(Exception):
            self.activity.set_live(agent_id, **fields, detail=detail)
        try:
            ok = self.attempt(name, action)
            return ok
        finally:
            elapsed = time.monotonic() - started
            if not self._dual_engine:
                with suppress(Exception):
                    self.activity.clear_live(agent_id)
            with suppress(Exception):
                with self._lock:
                    result = self.result.get(name) or {}
                    err_msg = self.errors.get(name, "采集中断")
                if not ok or name != "inbox" or result.get("added") or elapsed >= 1:
                    labels = {
                        "added": "新增", "upgraded": "补全", "received": "返回", "downloaded": "下载",
                        "downloaded_pdf": "下载 PDF", "skipped": "跳过", "indexed": "索引",
                        "matched": "匹配", "failed": "失败", "checked": "检查",
                        "unresolved": "未解析", "usable": "可用", "summary_cards": "摘要卡",
                        "fallback_abstract": "回退摘要", "review": "待审核",
                    }
                    summary = " · ".join(f"{label} {result[k]} 篇"
                                         for k, label in labels.items() if k in result)
                    if not ok:
                        summary = err_msg
                    self.activity.record_event(
                        agent_id, **fields, status="ok" if ok else "error",
                        detail=" · ".join(filter(None, [detail, summary])), duration_s=elapsed,
                    )

    def _pending(self):
        query = "SELECT count(*) FROM articles WHERE status IN ('READY','PENDING')"
        with self._pending_lock:
            if self._pending_db is not None:
                try:
                    return self._pending_db.execute(query).fetchone()[0]
                except sqlite3.Error:
                    self._pending_db.close()
                    self._pending_db = None
        with self.store.transaction() as conn:
            return conn.execute(query).fetchone()[0]

    def _next_arxiv_shard(self, channel, groups, size):
        with self._lock:
            pos = int(self.state.get(channel + '_group', 0)) % len(groups)
            offset = int(self.state.get(channel + '_offset', 0))
            if not 0 <= offset <= 400:
                offset = 0
            self.state[channel + '_group'] = (pos + 1) % len(groups)
            if pos + 1 == len(groups):
                self.state[channel + '_offset'] = offset + size if offset + size <= 400 else 0
            return groups[pos], offset

    def _scout_tasks(self, streaming=False, *, pending=None):
        cfg = dict(self.settings)
        if streaming:
            cfg['_streaming'] = True
        ing = self.runner.config.get('ingest', {})
        s = self.state
        now = time.time()
        ratio = float(cfg.get('domestic_ratio', 0.9))
        domestic_only = ratio >= 0.99
        ids = build_scout_ids(self._effective_scouts, ratio)
        downloads = self.folder / 'downloads'
        local = 'scout-local' if 'scout-local' in ids else ids[0]
        em_agent = 'scout-eastmoney' if 'scout-eastmoney' in ids else ids[0]
        continuous = streaming or bool(cfg.get('continuous_search', False))
        if pending is None:
            pending = self._pending()
        refill = streaming or (continuous and pending == 0 and now >= s.get('min_next_search', 0))
        period = cfg['search_hours'] * 3600

        def _run_local(agent=local):
            self._scout_step('inbox', lambda: ingest_inbox(self.store, self.inbox), agent_id=agent)
            if (not streaming and not self.offline and not domestic_only
                    and self.overseas_gate['allow_overseas'] and now >= s.get('next_bib', 0)):
                if not self._scout_step('scholar_bib', lambda: ingest_bibtex(
                        self.store, downloads / 'crossref', self.inbox), agent_id=local):
                    with self._lock:
                        s['next_bib'] = time.time() + self.retry_after

        tasks = {'inbox': _run_local}
        local_only = self.offline or pending >= cfg['max_backlog'] or (not refill and now < s.get('next_search', 0))
        if not local_only and (not streaming or now >= self._region_refresh):
            self._today = self.store.region_stats()['today']
            self._region_refresh = now + 1.0
        today = self._today
        gate = evaluate_overseas_gate(today.get('cn', 0), today.get('overseas', 0), 1.0 if domestic_only else ratio,
                                      burst_cap=int(cfg.get('overseas_burst_cap', 2)))
        with self._lock:
            relief = pending < 20 or (pending < 40 and self.overseas_gate.get('starvation_relief', False))
            gate['starvation_relief'] = (streaming and not local_only and not domestic_only
                                         and not gate['allow_overseas'] and relief)
            self.overseas_gate = gate
        if local_only:
            return tasks

        def due(key):
            return refill or now >= s.get(key, 0)

        def overseas_limit(size):
            if not size or not gate['allow_overseas']:
                return 0
            return max(1, compute_region_quota(size, ratio)[1])

        def _run_cn_funds(agent='scout-cn_funds' if 'scout-cn_funds' in ids else em_agent):
            ok = self._scout_step('cn_sources', lambda: ingest_cn_industry_sources(
                self.store, downloads / 'cn', cfg, on_progress=self.progress),
                agent_id=agent)
            if ok or not streaming:
                with self._lock:
                    s['next_cn'] = time.time() + (max(600, period) if ok else self.retry_after)

        def _run_index(agent=em_agent):
            ok = self._scout_step('eastmoney', lambda: refresh(self.store, downloads / 'eastmoney', cfg),
                                  agent_id=agent)
            if ok or not streaming:
                with self._lock:
                    s['next_reports'] = time.time() + (period if ok else self.retry_after)

        def _claim_page(key, depth):
            with self._lock:
                page = (int(s.get(key, 1)) - 1) % depth + 1
                if streaming:
                    s[key] = page % depth + 1
                return page

        def _advance_report_cursor(key, step_name, page, em_page, depth, stride, res, ok):
            if not ok:
                return
            received = int(res.get('received') or 0)
            matched = int(res.get('matched') or 0)
            added = int(res.get('added') or 0)
            if page > 1 and received == 0:
                s[key] = 1
                self._dry_streaks[key] = 0
                return
            if received > 0 and matched == 0 and added == 0:
                self._dry_streaks[key] += 1
                if self._dry_streaks[key] >= 8:
                    cur = int(s.get(key, em_page))
                    nxt = cur + stride
                    s[key] = 1 if nxt > depth else nxt
                    self._dry_streaks[key] = 0
                    if streaming:
                        self._cooldowns[step_name] = time.time() + 15.0
                    return
            else:
                self._dry_streaks[key] = 0
            if not streaming:
                s[key] = em_page % depth + 1

        def _run_eastmoney(qtype, agent=None):
            from .reports_feed import ingest_eastmoney_api
            primary = qtype == 2
            key = 'em_api_page' if primary else 'em_api_page_2'
            depth = 600 if primary else 1200
            stride = 25 if primary else 50
            step_name = 'eastmoney_api' if primary else 'eastmoney_api_2'
            em_page = _claim_page(key, depth)
            # 70% history pagination + 30% page 1 latest increment
            page = 1 if not streaming and em_page % 3 == 0 else em_page
            ok = self._scout_step(
                step_name,
                lambda: ingest_eastmoney_api(self.store, downloads / 'eastmoney', cfg,
                                             page=page, qtype=qtype, on_progress=self.progress),
                f"{'策略金工' if primary else '行业量化'}第 {page} 页",
                agent_id=agent or (em_agent if primary else 'scout-eastmoney-2'),
            )
            with self._lock:
                res = self.result.get(step_name) or {}
                _advance_report_cursor(key, step_name, page, em_page, depth, stride, res, ok)

        def _run_sina(agent='scout-sina' if 'scout-sina' in ids else em_agent, *, kind='strategy'):
            from .reports_feed import ingest_sina_reports
            page_key = 'sina_page' if kind == 'strategy' else 'sina_latest_page'
            step_name = 'sina_reports' if kind == 'strategy' else 'sina_latest'
            sp = _claim_page(page_key, 200)
            page = 1 if not streaming and sp % 3 == 0 else sp
            ok = self._scout_step(
                step_name,
                lambda: ingest_sina_reports(self.store, downloads / 'sina', cfg, page=page,
                                            max_articles=max(4, min(12, int(cfg.get('report_downloads') or 8))),
                                            kind=kind, on_progress=self.progress),
                f"{'策略' if kind == 'strategy' else '最新'}公开研报第 {page} 页", agent_id=agent,
            )
            with self._lock:
                res = self.result.get(step_name) or {}
                _advance_report_cursor(page_key, step_name, page, sp, 200, 15, res, ok)
                if kind == 'strategy':
                    s['next_sina'] = time.time() + (period if ok else self.retry_after)

        def _run_cn_arxiv(agent='scout-cn-arxiv'):
            from .ingest import ingest_cn_arxiv
            offset = int(s.get('cn_arxiv_offset', 0))
            size = max(1, min(20, int(cfg['search_results'])))
            kwargs = {}
            if streaming:
                groups = [CN_ARXIV_KEYWORDS[i:i + 2] for i in range(0, len(CN_ARXIV_KEYWORDS), 2)]
                keywords, offset = self._next_arxiv_shard('cn_arxiv', groups, size)
                kwargs['keywords'] = keywords
            ok = self._scout_step(
                'cn_arxiv', lambda: ingest_cn_arxiv(self.store, downloads / 'cn_arxiv',
                                                    start=offset, max_results=size, on_progress=self.progress, **kwargs),
                f"偏移 {offset}", agent_id=agent,
            )
            with self._lock:
                res = self.result.get('cn_arxiv') or {}
                if ok and offset > 0 and res.get('received') == 0:
                    s['cn_arxiv_offset'] = 0
                elif ok and not streaming:
                    s['cn_arxiv_offset'] = (offset + size) % (size * max(1, cfg['history_pages']))

        def _run_academic(name, agent, journal):
            from .cn_academic import CN_ACADEMIC_KEYWORDS, ingest_cn_academic
            with self._lock:
                if journal:
                    kw = '国内金融核心期刊'
                    page = int(s.get('cn_journal_page', 1))
                    s['cn_journal_page'] = page % max(5, cfg['history_pages']) + 1
                else:
                    pos = int(s.get('cn_acad_kw', 0)) % len(CN_ACADEMIC_KEYWORDS)
                    kw = CN_ACADEMIC_KEYWORDS[pos]
                    s['cn_acad_kw'] = (pos + 1) % len(CN_ACADEMIC_KEYWORDS)
                    pages = s.setdefault('cn_acad_pages', {})
                    page = int(pages.get(kw, 1))
                    pages[kw] = page % max(5, cfg['history_pages']) + 1
            self.progress()
            self._scout_step(
                name, lambda: ingest_cn_academic(
                    self.store, downloads / 'cn_academic', keyword="" if journal else kw, page=page,
                    per_page=15, journal_mode=journal, download_pdf=True,
                    require_pdf=bool(cfg.get('cn_academic_require_pdf', True)), on_progress=self.progress,
                ), f"{kw} · 第 {page} 页", agent_id=agent,
            )

        def _run_lab(labs, agent=None):
            with self._lock:
                idx = int(s.get('cn_lab_idx', 0)) % len(labs)
                lab = labs[idx]
                s['cn_lab_idx'] = (idx + 1) % len(labs)
            detail = f"{lab.get('institution_name', '')} · {lab.get('author_name') or lab['author_id']}"
            return self._scout_step('cn_lab_watchlist', lambda: cn_academic.ingest_cn_lab_watchlist(
                self.store, downloads / 'cn_academic', lab=lab,
                require_pdf=bool(cfg.get('cn_academic_require_pdf', True)),
                on_progress=self.progress), detail, agent_id=agent or 'scout-cn_lab_watchlist')

        def _run_snowball(agent=None):
            from .cn_academic import ingest_citation_snowball
            self._scout_step('cn_snowball', lambda: ingest_citation_snowball(
                self.store, downloads / 'cn_academic', max_refs=5,
                require_pdf=bool(cfg.get('cn_academic_require_pdf', True)),
                on_progress=self.progress, domestic_only=domestic_only),
                "高价值种子 1 层引用扩展", agent_id=agent or ('scout-snowball' if 'scout-snowball' in ids else academic[-1]))
            with self._lock:
                s['next_snowball'] = time.time() + max(3600, period * 4)

        keys = ing.get('arxiv_keywords', [])
        count = overseas_limit(cfg['search_results'])
        if gate.get('starvation_relief'):
            count = min(20, int(cfg['search_results']))
        cr_rows = overseas_limit(int(cfg.get('crossref_results') or 0))

        def _run_arxiv(agent='scout-arxiv'):
            progress = partial(self.progress, refill=True) if gate.get('starvation_relief') else self.progress

            def search(keywords, offset, size):
                return ingest_arxiv(self.store, downloads / 'arxiv', categories=ing['arxiv_categories'],
                                    keywords=keywords, start=offset, max_results=size, on_progress=progress)
            progress()
            if streaming:
                size = min(20, count)
                groups = [[kw] for kw in keys]
                group, offset = self._next_arxiv_shard('arxiv', groups, size)
                return self._scout_step('arxiv', lambda: search(group, offset, size),
                                        f"{group[0]} · 偏移 {offset}", agent_id=agent)
            n = count - count // 2
            latest = not continuous or now >= s.get('next_latest', 0) or not cfg['history_pages']
            if count == 1:
                latest = True
            ok = True
            if latest:
                ok = self._scout_step('latest', lambda: search(keys, 0, n),
                                      ", ".join(keys[:4]) + ("..." if len(keys) > 4 else ""),
                                      agent_id='scout-arxiv')
                if ok:
                    with self._lock:
                        s['next_latest'] = time.time() + period
            size = count - n
            if ok and size and cfg['history_pages'] and keys:
                with self._lock:
                    keyword = keys[s.get('keyword', 0) % len(keys)]
                    offsets = s.setdefault('offsets', {})
                    offset = offsets.get(keyword, 0)
                if latest:
                    time.sleep(6.0)
                self.progress()
                ok = self._scout_step('history', lambda: search([keyword], offset, size),
                                      f"{keyword} · 偏移 {offset}", agent_id='scout-arxiv')
                if ok:
                    with self._lock:
                        received = self.result['history']['received']
                        offsets[keyword] = ((offset + received) % (received * cfg['history_pages'])
                                            if received >= size else 0)
                        s['keyword'] = (s.get('keyword', 0) + 1) % len(keys)
            if not ok:
                with self._lock:
                    s['rate_limited_until'] = time.time() + self.retry_after
            return ok

        def _run_crossref(name, agent):
            with self._lock:
                offsets = s.setdefault('crossref_offsets', {})
                pos = int(s.get('crossref_keyword', 0)) % len(keys)
                kw = keys[pos]
                off = int(offsets.get(kw, 0))
                offsets[kw] = (off + cr_rows) % (cr_rows * max(1, cfg['history_pages']))
                s['crossref_keyword'] = (pos + 1) % len(keys)
            self.progress()
            return self._scout_step(
                name, lambda: ingest_crossref(self.store, downloads / 'crossref', kw, cr_rows,
                                              **({'offset': off} if off else {})),
                f"{kw} · 偏移 {off}" if off else kw, agent_id=agent,
            )

        def _run_upgrade(agent='scout-unverified-1'):
            return self._scout_step('unverified', lambda: cn_academic.upgrade_unverified_articles(
                self.store, downloads / 'upgrades', on_progress=self.progress,
                domestic_only=domestic_only), agent_id=agent)

        if streaming:
            tasks['unverified'] = _run_upgrade
            if gate['allow_overseas'] and now >= s.get('next_bib', 0):
                tasks['scholar_bib'] = lambda agent=local: self._scout_step(
                    'scholar_bib', lambda: ingest_bibtex(self.store, downloads / 'crossref', self.inbox),
                    agent_id=agent)
        if cfg.get('cn_sources_enabled', True) and (now >= s.get('next_cn', 0) or (refill and not streaming)):
            tasks['cn_sources'] = _run_cn_funds
        if cfg.get('report_index'):
            if now >= s.get('next_reports', 0):
                tasks['eastmoney'] = _run_index
            if due('next_reports') and cfg.get('eastmoney_api_enabled', True) and int(cfg.get('report_downloads', 0)) > 0:
                tasks['eastmoney_api'] = partial(_run_eastmoney, 2)
                if streaming or 'scout-eastmoney-2' in ids:
                    tasks['eastmoney_api_2'] = partial(_run_eastmoney, 1)
            if cfg.get('sina_reports_enabled', True) and int(cfg.get('report_downloads', 0)) > 0 and due('next_sina'):
                tasks['sina_reports'] = _run_sina
                if (streaming or 'scout-sina-2' in ids) and cfg.get('sina_latest_enabled', True):
                    tasks['sina_latest'] = partial(_run_sina, kind='lastest')
        if (streaming or 'scout-cn-arxiv' in ids) and cfg.get('cn_arxiv_enabled', True):
            tasks['cn_arxiv'] = _run_cn_arxiv
        if cfg.get('cn_academic_enabled', False):
            academic = [sid for sid in ids if sid.startswith('scout-cn_academic')] or [em_agent]
            if due('next_cn_acad'):
                if cfg.get('cn_lab_watchlist_enabled', True):
                    labs = cn_academic.load_cn_academic_labs()
                    if labs:
                        tasks['cn_lab_watchlist'] = partial(_run_lab, labs)
                if streaming or 'scout-cn_journal' in ids:
                    tasks['cn_journal'] = partial(_run_academic, 'cn_journal', agent='scout-cn_journal', journal=True)
                for idx, agent in enumerate(academic):
                    name = 'cn_academic' if idx == 0 else f'cn_academic_{idx + 1}'
                    tasks[name] = partial(_run_academic, name, agent=agent, journal=False)
            if now >= s.get('next_snowball', 0):
                tasks['cn_snowball'] = _run_snowball
        if count and ((streaming and keys) or (not streaming and now >= s.get('rate_limited_until', 0))):
            tasks['arxiv'] = _run_arxiv
        if cr_rows and keys and due('next_crossref'):
            agents = [sid for sid in ids if sid.startswith('scout-crossref-')] or ['scout-arxiv']
            if streaming or (not continuous and self._effective_scouts <= 5):
                agents = agents[:1]
            for idx, agent in enumerate(agents):
                name = 'crossref' if idx == 0 else f'crossref_{idx + 1}'
                tasks[name] = partial(_run_crossref, name, agent=agent)
        catalog = PACKAGE_ROOT.parent / 'factor-flow-benchmark/datasets/literature_catalog.json'
        if cfg.get('catalog', False) and catalog.exists():
            tasks['catalog'] = lambda agent=local: self._scout_step('catalog', lambda: ingest_catalog_seeds(
                self.store, catalog, downloads / 'catalog'), agent_id=agent)
        return tasks

    def collect(self):
        self._apply_worker_split()
        tasks = self._scout_tasks()
        if len(tasks) == 1:
            tasks['inbox']()
            write(self.cursor, self.state)
            return
        with concurrent.futures.ThreadPoolExecutor(max_workers=self._effective_scouts) as pool:
            futures = {name: pool.submit(task) for name, task in tasks.items()}
            outcomes = {name: future.result() for name, future in futures.items()}
        now = time.time()
        period = self.settings['search_hours'] * 3600
        if 'cn_academic' in tasks:
            self.state['next_cn_acad'] = now + period
        if 'crossref' in tasks:
            ok = all(ok for name, ok in outcomes.items() if name.startswith('crossref'))
            self.state['next_crossref'] = now + (period if ok else self.retry_after)
        self.state['next_search'] = now + (period if outcomes.get('arxiv', True) else self.retry_after)
        self.state['min_next_search'] = now + 15.0
        write(self.cursor, self.state)

    def _prepare(self):
        self._reload_live_settings()
        self.retry_after = 600
        self.errors.clear()
        for channel in ("fxbaogao","hibor","eastmoney","yanbaocool","robo","wind",
                        "ths","bloomberg","cninfo","scholar","other", *CN_INBOX_CHANNELS):
            (self.inbox / channel).mkdir(parents=True, exist_ok=True)
        self.result.clear()
        cfg = self.settings
        runner = self.runner
        runner.guard = Budget(runner, cfg)
        if isinstance(runner.client, OpenAICompatClient):
            runner.guard.output = min(runner.client.max_tokens_cap, MAX_COMPANY_CONTEXT_TOKENS)
        runner.retry_limit = cfg['retries']
        runner._stop_event.clear()
        runner._budget_tripped = False

    def _claim_next_scout_shard(self, slot_id: str, tasks, counts, limits, due, elastic_limits=None):
        names = list(tasks)
        openalex = ('cn_academic', 'cn_journal', 'cn_snowball', 'cn_lab_watchlist')
        now = time.time()
        passes = (limits,) if not elastic_limits else (limits, elastic_limits)
        with self._lock:
            for active_limits in passes:
                for i in range(len(names)):
                    index = (self._shard_turn + i) % len(names)
                    name = names[index]
                    if counts[name] >= active_limits.get(name, 1):
                        continue
                    if now < due.get(name, 0) or now < self._cooldowns.get(name, 0):
                        continue
                    if name in openalex:
                        if cn_academic.is_openalex_cooling_down() or sum(counts[k] for k in openalex) >= 2:
                            continue
                    self._shard_turn = index + 1
                    counts[name] += 1
                    return name, partial(tasks[name], agent=slot_id)
        return None

    def _produce(self, stop, deadline):
        active = {}
        due = {}
        periodic = {'inbox': 2, 'scholar_bib': 60, 'catalog': 600}
        workers = self._effective_scouts
        pool = concurrent.futures.ThreadPoolExecutor(max_workers=workers, thread_name_prefix='scout')
        next_save = next_upgrade_check = 0.0
        upgrade_slots = 0
        previous_mode = self._dual_engine
        self._dual_engine = True

        def stopping():
            return (stop.is_set() or self.runner._stop_event.is_set() or self.runner.stop_file.exists()
                    or (deadline is not None and time.monotonic() >= deadline))

        def run(task):
            self.progress()
            with self._lock:
                self.scout_active += 1
            try:
                task()
            finally:
                with self._lock:
                    self.scout_active -= 1

        try:
            while not stopping():
                released = set()
                for future, (slot, name) in list(active.items()):
                    if not future.done():
                        continue
                    released.add(slot)
                    del active[future]
                    try:
                        future.result()
                    except InterruptedError:
                        continue
                    except Exception as exc:
                        self._channel_error(name, exc)
                    if name in periodic:
                        due[name] = time.time() + periodic[name]

                if workers != self._effective_scouts:
                    workers = self._effective_scouts
                    pool.shutdown(wait=False)
                    pool = concurrent.futures.ThreadPoolExecutor(max_workers=workers, thread_name_prefix='scout')

                if len(active) < workers:
                    pending = self._pending()
                    if pending < self.settings['max_backlog']:
                        tasks = self._scout_tasks(streaming=True, pending=pending)
                        ratio = float(self.settings.get('domestic_ratio', 0.9))
                        slots = build_scout_ids(workers, ratio)
                        busy = {slot for slot, _ in active.values()}
                        counts = Counter(name for _, name in active.values())
                        reports = max(6, workers // 4)
                        upgrades = max(4, workers // 6)
                        if 'unverified' in tasks and time.monotonic() >= next_upgrade_check:
                            candidates = cn_academic._upgrade_candidates(
                                self.store, 8 * upgrades, domestic_only=ratio >= 0.99)
                            upgrade_slots = (len(candidates) + 7) // 8
                            next_upgrade_check = time.monotonic() + 1.0
                        limits = {
                            'eastmoney_api': reports, 'eastmoney_api_2': reports,
                            'sina_reports': reports, 'sina_latest': max(2, reports // 2),
                            'cn_arxiv': max(4, workers // 6), 'arxiv': max(4, workers // 5),
                            'unverified': min(upgrades, counts['unverified'] + upgrade_slots),
                            'crossref': max(1, compute_region_quota(workers, ratio)[1] - 1),
                        }
                        elastic_limits = dict(limits)
                        for ch in ('eastmoney_api', 'eastmoney_api_2', 'sina_reports', 'sina_latest', 'cn_arxiv', 'arxiv'):
                            if ch in tasks:
                                elastic_limits[ch] = max(limits.get(ch, 1), workers)
                        for slot in slots:
                            if len(active) >= workers or stopping():
                                break
                            if slot in busy:
                                continue
                            claim = self._claim_next_scout_shard(
                                slot, tasks, counts, limits, due, elastic_limits=elastic_limits
                            )
                            if claim is None:
                                break
                            name, task = claim
                            if name == 'unverified':
                                upgrade_slots -= 1
                            released.discard(slot)
                            active[pool.submit(run, task)] = (slot, name)

                for slot in released:
                    with suppress(Exception):
                        self.activity.clear_live(slot)
                if active and time.monotonic() >= next_save:
                    with self._lock:
                        snapshot = deepcopy(self.state)
                    write(self.cursor, snapshot)
                    next_save = time.monotonic() + 1.0
                if active:
                    concurrent.futures.wait(active, timeout=0.25, return_when=concurrent.futures.FIRST_COMPLETED)
                else:
                    stop.wait(0.1)
        except Exception as exc:
            with self._lock:
                self.errors['producer'] = str(exc)
            stop.set()
        finally:
            pool.shutdown(wait=True)
            if active:
                concurrent.futures.wait(active)
            with suppress(Exception):
                self.activity.clear_prefix('scout-')
            self._dual_engine = previous_mode
            with self._lock:
                final_state = deepcopy(self.state)
            write(self.cursor, final_state)

    def _budget_reason(self):
        guard = self.runner.guard
        reason = guard.reason
        if reason and (reason not in guard.limits or guard.limits[reason] > 0):
            return reason
        if not any(limit > 0 for limit in guard.limits.values()):
            return None
        spent = usage(self.store)
        return next((key for key, limit in guard.limits.items() if limit > 0 and spent[key] >= limit), None)

    def run_concurrent(self, limit: int, interval: int, deadline: float | None = None,
                       max_cycles: int = 0) -> int:
        from .hooks import hook_export_outputs
        from .report_gen import generate_all_reports

        self._prepare()
        self.store.reset_stale_processing()
        self._dual_engine = True
        runner = self.runner
        stop = runner._stop_event
        workers = runner.max_workers
        run_id = f"run_{datetime.now():%Y%m%d_%H%M%S_%f}_daemon_w{workers}"
        provider = runner.config.get('provider', {}).get('name', runner.client.model)
        if isinstance(runner.client, MockLLMClient):
            provider = 'mock'
        started = time.monotonic()
        stats = dict(run_id=run_id, articles_attempted=0, articles_done=0, articles_failed=0, articles_skipped=0,
                     factors_accepted=0, records_blocked=0, operator_gaps_found=0,
                     total_tokens=0, total_cost_rmb=0.0)
        in_flight = {}
        claimed = deque()
        next_claim = None
        claim_pool = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix='claim')
        producer = threading.Thread(target=self._produce, args=(stop, deadline), daemon=True, name='producer')
        pool = concurrent.futures.ThreadPoolExecutor(max_workers=workers, thread_name_prefix='reader')
        reason = self._budget_reason()
        last_export = last_heartbeat = started
        export_thread = heartbeat_thread = None
        completed = 0
        idle_since = started
        remaining = max_cycles * limit if max_cycles else None

        def claim(count):
            return self.store.claim_pending_articles(
                count, include_failed=True, retry_limit=runner.retry_limit,
                domestic_ratio=float(self.settings.get('domestic_ratio', 0.9)),
            )

        def finish(future):
            article, _ = in_flight.pop(future)
            try:
                result = future.result()
            except Exception as exc:
                self.store.update_article_status(article['article_id'], 'FAILED',
                                                 error_msg=type(exc).__name__, inc_retry=True)
                stats['worker_errors'] = stats.get('worker_errors', 0) + 1
                stats['articles_failed'] += 1
                return
            if result['status'] == 'done':
                stats['articles_done'] += 1
            elif result['status'] == 'failed':
                stats['articles_failed'] += 1
            elif result['status'] == 'skipped':
                stats['articles_skipped'] += 1
            elif result['status'] == 'paused':
                stop.set()
            stats['factors_accepted'] += result.get('accepted', 0)
            stats['records_blocked'] += result.get('blocked', 0)
            stats['operator_gaps_found'] += result.get('gaps', 0)
            stats['total_tokens'] += result.get('tokens', 0)
            stats['total_cost_rmb'] += result.get('cost', 0.0)

        def publish(phase, batch, active, **extra):
            with self._lock:
                self.result['batch'] = batch
            snapshot = self.status(phase, reader_active=active, **extra)
            with (self.folder / f'cycles-{datetime.now():%Y-%m}.jsonl').open('a', encoding='utf8') as log:
                log.write(json.dumps(snapshot, ensure_ascii=False) + '\n')
            return snapshot

        def heartbeat(batch, active):
            try:
                snapshot = publish('running', batch, active)
                if hasattr(self.activity, 'flush_live'):
                    self.activity.flush_live()
                if hasattr(runner, 'flush_active'):
                    runner.flush_active()
                queue = snapshot['queue']
                ready = queue.get('READY', 0) + queue.get('PENDING', 0)
                with suppress(OSError):
                    print(f"[{datetime.now():%H:%M:%S}] [运行中] 搜索Worker {snapshot['scout_active']}/{snapshot['scout_workers']} · "
                          f"阅读Agent {active}/{snapshot['reader_workers']} | 本场完成 {batch['articles_done']} 失败 {batch['articles_failed']} "
                          f"跳过 {batch['articles_skipped']} 入库 +{batch['factors_accepted']} | "
                          f"队列 READY={ready} PROC={queue.get('PROCESSING', 0)}", flush=True)
            except Exception as exc:
                with self._lock:
                    self.errors['heartbeat'] = type(exc).__name__

        def export():
            hook_export_outputs(self.store, runner.output_dir)
            daily(self.store, self.folder, self.settings['report_hour'], datetime.now())

        def periodic_export():
            try:
                export()
                self._maybe_sync_pages()
            except Exception as exc:
                with self._lock:
                    self.errors['export'] = type(exc).__name__

        self.store.start_run(run_id, 'daemon', provider, runner.client.model, workers)
        ratio = float(self.settings.get('domestic_ratio', 0.9)) * 100
        with suppress(OSError):
            print(f"[{datetime.now():%H:%M:%S}] [双引擎启动] 搜索Worker={self._effective_scouts} · 阅读Agent={workers} · "
                  f"模型={runner.client.model} · 国内配比={ratio:g}%", flush=True)
        self.state['pending_export'] = True
        write(self.cursor, self.state)
        try:
            if not reason and not runner.stop_file.exists() and (deadline is None or started < deadline):
                if isinstance(self.store, StateStore) and Path(self.store.db_path).is_file():
                    with suppress(sqlite3.Error):
                        uri = Path(self.store.db_path).resolve().as_uri() + '?mode=ro'
                        self._pending_db = sqlite3.connect(uri, uri=True, check_same_thread=False)
                producer.start()
            while not reason and not stop.is_set() and not runner.stop_file.exists():
                timeout = 1.0 if deadline is None else max(0, deadline - time.monotonic())
                if in_flight:
                    done, _ = concurrent.futures.wait(in_flight, timeout=min(timeout, 0.25),
                                                      return_when=concurrent.futures.FIRST_COMPLETED)
                    for future in done:
                        finish(future)
                    completed += len(done)
                    idle_since = time.monotonic()
                if remaining == 0 and not in_flight:
                    break
                now = time.monotonic()
                if deadline is not None and now >= deadline:
                    break
                heartbeat_due = now - last_heartbeat >= 4
                config_changed = False
                if self.config_path:
                    with suppress(OSError):
                        config_changed = self.config_path.stat().st_mtime_ns != self._config_mtime
                if config_changed:
                    self._reload_live_settings()
                elif heartbeat_due:
                    self._apply_worker_split()
                if workers != runner.max_workers:
                    workers = runner.max_workers
                    if hasattr(runner, 'update_max_workers'):
                        runner.update_max_workers(workers)
                    pool.shutdown(wait=False)
                    pool = concurrent.futures.ThreadPoolExecutor(max_workers=workers, thread_name_prefix='reader')
                if config_changed or runner.guard.reason:
                    reason = self._budget_reason()
                if reason or stop.is_set() or runner.stop_file.exists():
                    break
                if deadline is not None and time.monotonic() >= deadline:
                    break
                free_slots = workers - len(in_flight)
                if remaining is not None:
                    free_slots = min(free_slots, remaining)
                if free_slots > 0:
                    if next_claim is not None and (next_claim.done() or len(claimed) < free_slots):
                        claimed.extend(next_claim.result())
                        next_claim = None
                    if len(claimed) < free_slots:
                        claimed.extend(claim(free_slots - len(claimed)))
                    busy = {slot for _, slot in in_flight.values()}
                    slots = (i for i in range(1, workers + 1) if i not in busy)
                    for _ in range(min(free_slots, len(claimed))):
                        if stop.is_set() or runner.stop_file.exists():
                            break
                        if deadline is not None and time.monotonic() >= deadline:
                            break
                        article = claimed.popleft()
                        slot = next(slots)
                        future = pool.submit(runner._process_one, article, f'agent-{slot:02d}', run_id)
                        in_flight[future] = (article, slot)
                        stats['articles_attempted'] += 1
                        if remaining is not None:
                            remaining -= 1
                if len(in_flight) == workers and next_claim is None and len(claimed) <= workers // 4:
                    count = workers // 2 - len(claimed)
                    if remaining is not None:
                        count = min(count, remaining - len(claimed))
                    if count > 0:
                        next_claim = claim_pool.submit(claim, count)
                if completed >= 25 or now - last_export >= 15:
                    if export_thread is None or not export_thread.is_alive():
                        export_thread = threading.Thread(target=periodic_export, name='export', daemon=True)
                        export_thread.start()
                        completed = 0
                        last_export = now
                if not self.result.get('batch'):
                    publish('running', dict(stats), len(in_flight))
                elif heartbeat_due:
                    reason = self._budget_reason()
                    if heartbeat_thread is None or not heartbeat_thread.is_alive():
                        heartbeat_thread = threading.Thread(target=heartbeat, args=(dict(stats), len(in_flight)),
                                                            name='heartbeat', daemon=True)
                        heartbeat_thread.start()
                    last_heartbeat = now
                if not in_flight:
                    if remaining is not None and now - idle_since >= interval:
                        remaining = max(0, remaining - limit)
                        idle_since = now
                        if not remaining:
                            break
                    stop.wait(min(timeout, 0.25))
        finally:
            interrupted = stop.is_set() or runner.stop_file.exists()
            stop.set()
            try:
                claim_pool.shutdown(wait=True)
                pool.shutdown(wait=True)
                for future in concurrent.futures.as_completed(list(in_flight)):
                    with suppress(Exception):
                        finish(future)
                if producer.ident is not None:
                    producer.join()
            finally:
                with self._pending_lock:
                    if self._pending_db is not None:
                        self._pending_db.close()
                        self._pending_db = None
                if export_thread is not None:
                    export_thread.join()
                if heartbeat_thread is not None:
                    heartbeat_thread.join()
                with suppress(Exception):
                    self.store.reset_stale_processing()
                self._dual_engine = False
                with suppress(Exception):
                    self.activity.clear_prefix('scout-')
                    self.activity.clear_prefix('agent-')
            reason = self._budget_reason() or reason
            stats['wall_seconds'] = time.monotonic() - started
            stats['budget_tripped'] = bool(reason)
            stats['total_tokens'], stats['total_cost_rmb'] = self.store.get_total_spend(run_id)
            self.store.finish_run(run_id, stats)
            export()
            self._maybe_sync_pages(force=True, timeout_sec=18)
            if self._pages_push_thread and self._pages_push_thread.is_alive():
                self._pages_push_thread.join(timeout=25.0)
            self.state['pending_export'] = False
            write(self.cursor, self.state)
        if reason in ('missing_credential', 'usage_unavailable'):
            phase = 'dsh_pause'
        elif reason:
            phase = 'daily_pause' if reason.startswith('daily') else 'budget_pause'
        elif interrupted or runner.stop_file.exists():
            phase = 'stopped'
        else:
            phase = 'completed'
        if deadline is not None and time.monotonic() >= deadline:
            generate_all_reports(self.store, runner.output_dir)
        publish(phase, dict(stats), len(in_flight), budget_reason=reason, pause_reason=reason, dual_engine=True, scout_active=0)
        with suppress(OSError):
            print(f"[{datetime.now():%H:%M:%S}] [结束:{phase}] 本场完成 {stats['articles_done']} 篇，"
                  f"入库 {stats['factors_accepted']} 因子，耗时 {stats['wall_seconds']:.1f}s", flush=True)
        return 0

    def cycle(self, limit):
        self._prepare()
        runner = self.runner
        cfg = self.settings
        self.status('checking')
        reason = self._budget_reason()
        if self.collect_only:
            self.collect()
            return self.status('degraded' if self.errors else 'collected')
        if not reason:
            self.collect()
            self.progress()
            if self.state.get('pending_export'):
                from .hooks import hook_export_outputs
                hook_export_outputs(self.store, runner.output_dir)
                self.state['pending_export'] = False
                write(self.cursor, self.state)
            if self.store.fetch_pending_articles(1, True, runner.retry_limit):
                self.status('extracting')
                self.state['pending_export'] = True
                write(self.cursor, self.state)
                batch = runner.run_batch(limit=limit, include_failed=True, mode='daemon')
                self.state['pending_export'] = False
                write(self.cursor, self.state)
                self.result['batch'] = {k:v for k,v in batch.items() if k != 'exported'}
                reason = self._budget_reason()
        if self.result.get('batch') and self.store.article_status_counts().get('FAILED'):
            self.errors['queue'] = 'Failed articles present; inspect runs/state.sqlite'
        daily(self.store, self.folder, cfg['report_hour'], datetime.now())
        self._maybe_sync_pages(force=True, timeout_sec=18)
        if self._pages_push_thread and self._pages_push_thread.is_alive():
            self._pages_push_thread.join(timeout=25.0)
        phase = 'degraded' if self.errors else 'idle'
        if reason:
            phase = 'daily_pause' if reason.startswith('daily') else 'budget_pause'
        if reason in ("missing_credential", "usage_unavailable"):
            return self.status("dsh_pause", pause_reason=reason)
        return self.status(phase, budget_reason=reason)


def serve(args, config):
    from .runner import FactorMiningRunner, load_config
    scheduler = config.get('scheduler', {})
    cfg = {**load_config(PACKAGE_ROOT / 'config.example.json')['scheduler'], **scheduler}
    if 'scout_workers' in scheduler and 'search_workers' not in scheduler:
        cfg['search_workers'] = scheduler['scout_workers']
    workers = args.workers if args.workers is not None else cfg['workers']
    if args.dsh:
        workers = min(workers, 2) if args.workers else 1
        config['provider']['name'] = 'dsh-headless'
    limit = args.limit if args.limit is not None else cfg['batch_size']
    if not (1 <= workers <= 60 and limit > 0 and args.interval >= 1 and
            1 <= cfg['search_results'] <= 1000 and cfg['search_hours'] > 0 and
            cfg['history_pages'] >= 0 and cfg['retries'] >= 0 and args.max_cycles >= 0
            and 0 <= cfg['report_hour'] <= 23):
        raise ValueError('Invalid scheduler limits')
    if args.max_cost_rmb is not None:
        config['budget']['max_cost_rmb'] = args.max_cost_rmb
    if args.preset:
        config['pricing_rmb_per_1m'] = config[args.preset]['pricing_rmb_per_1m']
    folder = args.db.resolve().parent
    if args.mock:
        folder = folder / 'simulation'
        args.db, args.cache, args.output = folder/'mock.sqlite', folder/'.cache', folder/'outputs'
    if (folder / 'STOP').exists():
        print("Paused by STOP file")
        return 0
    with exclusive(folder), StateStore(args.db) as store:
        if args.dsh:
            from .dsh_client import DshClient
            client = DshClient()
        elif args.mock or args.collect_only:
            client = MockLLMClient()
            if args.collect_only:
                client.model = 'no-model'
        else:
            client = OpenAICompatClient.from_config(config, args.preset)
        runner = FactorMiningRunner(store=store, config=config, client=client,
                                    cache_dir=args.cache, output_dir=args.output, max_workers=workers)
        job = Scheduler(
            runner, folder, cfg, args.offline or args.mock,
            config_path=getattr(args, 'config', None) or (PACKAGE_ROOT / 'config.json'),
        )
        job.collect_only = args.collect_only
        duration_min = float(getattr(args, "duration_minutes", 0.0) or 0.0)
        deadline = (time.monotonic() + duration_min * 60.0) if duration_min > 0 else None
        if not args.collect_only and args.max_cycles != 1 and not args.dsh:
            return job.run_concurrent(limit, args.interval, deadline, args.max_cycles)
        cycle = 0
        while not (folder / 'STOP').exists():
            if deadline is not None and time.monotonic() >= deadline:
                break
            cycle += 1
            try:
                state = job.cycle(limit)
            except InterruptedError:
                if (folder / 'STOP').exists():
                    break
                raise
            except Exception as exc:
                state = job.status('error', failure=type(exc).__name__)
                if args.max_cycles == 1:
                    raise
            with (folder / f'cycles-{datetime.now():%Y-%m}.jsonl').open('a', encoding='utf8') as log:
                log.write(json.dumps(state, ensure_ascii=False) + '\n')
            print(json.dumps(state, ensure_ascii=True), flush=True)
            if state['phase'] in ('budget_pause', 'dsh_pause') or (args.max_cycles and cycle >= args.max_cycles):
                return 0
            if deadline is not None and time.monotonic() >= deadline:
                break
            q_counts = store.article_status_counts()
            pending_left = sum(q_counts.get(k, 0) for k in ('READY', 'PENDING'))
            wait_sec = args.interval
            if pending_left > 0:
                wait_sec = min(wait_sec, 8)
            elif cfg.get('continuous_search') and state['phase'] not in ('daily_pause', 'budget_pause', 'dsh_pause'):
                wait_sec = min(wait_sec, 15)
            end = time.monotonic() + wait_sec
            if deadline is not None:
                end = min(end, deadline)
            while time.monotonic() < end and not (folder / 'STOP').exists():
                time.sleep(min(2, max(0, end - time.monotonic())))
        if deadline is not None and time.monotonic() >= deadline:
            from .hooks import hook_export_outputs
            from .report_gen import generate_all_reports
            hook_export_outputs(store, args.output)
            generate_all_reports(store, args.output)
            job.status('completed')
            return 0
        job.status('stopped')
    return 0
