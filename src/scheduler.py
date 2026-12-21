"""Restartable scheduler for the paper miner. One writer per state directory."""
from __future__ import annotations

import concurrent.futures
import json
import os
import threading
import time
from contextlib import contextmanager, suppress
from datetime import datetime
from pathlib import Path

from . import PACKAGE_ROOT
from .activity import AgentActivityTracker
from .cn_sources import CN_INBOX_CHANNELS, ingest_cn_industry_sources
from .source_policy import compute_region_quota
from .crossref import ingest_crossref, ingest_bibtex
from .reports_feed import refresh
from .dashboard import render
from .budget import Budget, usage
from .db import StateStore
from .ingest import ingest_arxiv, ingest_catalog_seeds, ingest_inbox
from .llm_client import MockLLMClient, OpenAICompatClient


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


def split_agent_pool(total_workers: int, scout_workers: int = 5) -> tuple[int, int]:
    """Partition total_workers into (scout_count, reader_count) so scout + reader == total_workers (for total >= 2)."""
    total = max(1, min(50, int(total_workers or 1)))
    if total == 1:
        return 1, 1
    max_scouts = min(20, total - 1)
    scouts = max(1, min(max_scouts, int(scout_workers or 1)))
    readers = total - scouts
    return scouts, readers


def build_scout_ids(scout_workers: int = 5) -> list[str]:
    """Return active scout agent IDs for a configured scout_workers count (1..20)."""
    n = max(1, min(20, int(scout_workers or 5)))
    if n == 1:
        return ["scout-arxiv"]
    if n == 2:
        return ["scout-arxiv", "scout-crossref-1"]
    if n == 3:
        return ["scout-arxiv", "scout-crossref-1", "scout-eastmoney"]
    if n == 4:
        return ["scout-arxiv", "scout-crossref-1", "scout-crossref-2", "scout-eastmoney"]
    return ["scout-arxiv", "scout-eastmoney", "scout-local"] + [
        f"scout-crossref-{i}" for i in range(1, n - 2)
    ]


class Scheduler:
    def __init__(self, runner, folder, settings, offline=False, inbox=None, config_path=None):
        self.collect_only = False
        self.runner = runner
        self.total_workers = max(1, min(50, int(getattr(runner, "max_workers", 1) or 1)))
        self.activity = getattr(runner, "activity", None) or AgentActivityTracker(folder)
        self.runner.stop_file = folder / 'STOP'
        self.store = runner.store
        self.folder = folder
        self.settings = settings
        self.offline = offline
        self.inbox = inbox or PACKAGE_ROOT / 'inbox'
        self.config_path = Path(config_path) if config_path else None
        self.cursor = folder / 'schedule.json'
        self.state = json.loads(self.cursor.read_text('utf8')) if self.cursor.exists() else {}
        self.retry_after = 600
        self.errors = {}
        self.result = {}
        self._lock = threading.Lock()
        self._effective_scouts = 1
        self._apply_worker_split()

    def _apply_worker_split(self):
        scouts, readers = split_agent_pool(self.total_workers, self.settings.get("scout_workers", 5))
        self._effective_scouts = scouts
        self.runner.max_workers = readers
        self.store.academic_weight = self.settings.get('academic_weight', 0.6)
        self.runner.config.setdefault('scheduler', {})['domestic_ratio'] = self.settings.get('domestic_ratio', 0.9)

    def _reload_live_settings(self):
        if self.config_path and self.config_path.is_file():
            with suppress(Exception):
                raw = json.loads(self.config_path.read_text(encoding='utf-8'))
                sched = raw.get('scheduler') or {}
                for key in (
                    'scout_workers', 'continuous_search', 'search_hours', 'search_results',
                    'max_backlog', 'crossref_results', 'report_downloads', 'report_hour',
                    'daily_rmb', 'daily_tokens', 'domestic_ratio', 'cn_sources_enabled', 'academic_weight',
                ):
                    if key in sched:
                        self.settings[key] = sched[key]
                bud = raw.get('budget') or {}
                for key in ('max_cost_rmb', 'max_total_tokens'):
                    if key in bud:
                        self.runner.config.setdefault('budget', {})[key] = bud[key]
                        self.runner.budget[key] = bud[key]
        self._apply_worker_split()

    def status(self, phase, **extra):
        now = datetime.now().astimezone()
        with self.store.transaction() as db:
            candidates, verified = db.execute(
                "SELECT count(*), coalesce(sum(evidence_verified),0) FROM factors").fetchone()
        with self._lock:
            res_copy = dict(self.result)
            err_copy = dict(self.errors)
            next_search = self.state.get('next_search')
        snapshot = dict(candidates=candidates, verified=verified, updated=now.isoformat(timespec='seconds'), phase=phase, model=self.runner.client.model,
                        pid=os.getpid(), sources=res_copy, errors=err_copy,
                        materials=sources(self.store), queue=self.store.article_status_counts(), spend=usage(self.store),
                        next_search=next_search, **extra)
        write(self.folder / 'status.json', snapshot)
        write(self.folder / 'dashboard.html', render(snapshot))
        return snapshot

    def progress(self):
        if (self.folder / 'STOP').exists():
            raise InterruptedError("stop requested")
        self.status('collecting')

    def attempt(self, name, action):
        try:
            out = action()
            with self._lock:
                self.result[name] = out
            return True
        except InterruptedError:
            raise
        except Exception as exc:
            with self._lock:
                if getattr(exc, 'code', None) == 429:
                    seconds = (getattr(exc, 'headers', None) or {}).get('Retry-After', '')
                    self.retry_after = max(1800, int(seconds) if seconds.isdigit() else 0)
                self.errors[name] = type(exc).__name__ + str(getattr(exc, 'code', ''))
            return False

    def _scout_step(self, name, action, detail="", *, agent_id="scout-local"):
        targets = {
            "cn_sources": "国内私募与金工研究", "inbox": "扫描本地收件箱", "scholar_bib": "解析 Scholar BibTeX",
            "eastmoney": "扫描东方财富研报", "catalog": "检索文献目录",
            "latest": "arXiv 最新论文", "history": "arXiv 历史论文",
            "crossref": "Crossref 通道 1",
        }
        target_label = targets.get(name)
        if not target_label:
            if name.startswith("crossref_"):
                target_label = f"Crossref 通道 {name.split('_', 1)[1]}"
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
            with suppress(Exception):
                self.activity.clear_live(agent_id)
            with suppress(Exception):
                with self._lock:
                    result = self.result.get(name) or {}
                    err_msg = self.errors.get(name, "采集中断")
                if not ok or name != "inbox" or result.get("added") or elapsed >= 1:
                    labels = {
                        "added": "新增", "received": "返回", "downloaded": "下载",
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

    def collect(self):
        cfg = self.settings
        s = self.state
        ing = self.runner.config['ingest']
        now = time.time()
        counts = self.store.article_status_counts()
        pending = sum(counts.get(x, 0) for x in ('READY', 'PENDING'))
        continuous = bool(cfg.get('continuous_search', False))

        def _run_local():
            self._scout_step('inbox', lambda: ingest_inbox(self.store, self.inbox), agent_id='scout-local')
            if not self.offline and time.time() >= s.get('next_bib', 0):
                if not self._scout_step(
                    'scholar_bib',
                    lambda: ingest_bibtex(self.store, self.folder / 'downloads/crossref', self.inbox),
                    agent_id='scout-local',
                ):
                    with self._lock:
                        s['next_bib'] = time.time() + self.retry_after
                        write(self.cursor, s)

        search_due = now >= s.get('next_search', 0)
        refill_due = (
            continuous
            and pending == 0
            and now >= s.get('min_next_search', 0)
        )
        if self.offline or (not search_due and not refill_due):
            _run_local()
            return

        if pending >= cfg['max_backlog']:
            _run_local()
            return

        keys = ing['arxiv_keywords']
        ratio = cfg.get('domestic_ratio', 0.9)

        def overseas_limit(size):
            if ratio >= 1:
                return 0
            return max(1, compute_region_quota(size, ratio)[1])

        count = overseas_limit(cfg['search_results'])
        n = count - count // 2
        self._apply_worker_split()
        scout_workers = self._effective_scouts
        scout_ids = build_scout_ids(scout_workers)
        local_agent = 'scout-local' if 'scout-local' in scout_ids else scout_ids[0]
        em_agent = 'scout-eastmoney' if 'scout-eastmoney' in scout_ids else scout_ids[0]
        cr_agents = [sid for sid in scout_ids if sid.startswith('scout-crossref-')]
        arxiv_ok_holder = [True]

        def _run_local_assigned():
            self._scout_step('inbox', lambda: ingest_inbox(self.store, self.inbox), agent_id=local_agent)
            if not self.offline and time.time() >= s.get('next_bib', 0):
                if not self._scout_step(
                    'scholar_bib',
                    lambda: ingest_bibtex(self.store, self.folder / 'downloads/crossref', self.inbox),
                    agent_id=local_agent,
                ):
                    with self._lock:
                        s['next_bib'] = time.time() + self.retry_after
                        write(self.cursor, s)

        def _run_eastmoney():
            if cfg.get('cn_sources_enabled', True) and now >= s.get('next_cn', 0):
                self._scout_step(
                    'cn_sources',
                    lambda: ingest_cn_industry_sources(self.store, self.folder / 'downloads/cn', cfg,
                                                       on_progress=self.progress),
                    agent_id=em_agent,
                )
                with self._lock:
                    s['next_cn'] = time.time() + max(600, cfg['search_hours'] * 3600)
            if cfg.get('report_index') and time.time() >= s.get('next_reports', 0):
                updated = self._scout_step(
                    'eastmoney',
                    lambda: refresh(self.store, self.folder / 'downloads/eastmoney', cfg),
                    agent_id=em_agent,
                )
                with self._lock:
                    s['next_reports'] = time.time() + (cfg['search_hours'] * 3600 if updated else self.retry_after)
            catalog = PACKAGE_ROOT.parent / 'factor-flow-benchmark/datasets/literature_catalog.json'
            if catalog.exists() and cfg.get('catalog', False):
                self._scout_step(
                    'catalog',
                    lambda: ingest_catalog_seeds(self.store, catalog, self.folder / 'downloads/catalog'),
                    agent_id=local_agent,
                )

        def _run_arxiv():
            if not count or time.time() < s.get('rate_limited_until', 0):
                return
            def search(keywords, offset, size):
                return ingest_arxiv(self.store, self.folder / 'downloads/arxiv',
                                    categories=ing['arxiv_categories'], keywords=keywords,
                                    start=offset, max_results=size, on_progress=self.progress)
            self.progress()
            ok = True
            need_latest = count == 1 or (not continuous) or (time.time() >= s.get('next_latest', 0))
            if need_latest:
                ok = self._scout_step(
                    'latest',
                    lambda: search(keys, 0, n),
                    ", ".join(keys[:4]) + ("..." if len(keys) > 4 else ""),
                    agent_id='scout-arxiv',
                )
                if ok:
                    with self._lock:
                        s['next_latest'] = time.time() + cfg['search_hours'] * 3600
            if ok and count > n and cfg['history_pages']:
                with self._lock:
                    keyword = keys[s.get('keyword', 0) % len(keys)]
                    offsets = s.setdefault('offsets', {})
                    offset = offsets.get(keyword, 0)
                if need_latest:
                    time.sleep(6.0)
                self.progress()
                ok = self._scout_step(
                    'history',
                    lambda: search([keyword], offset, count - n),
                    f"{keyword} · 偏移 {offset}",
                    agent_id='scout-arxiv',
                )
                if ok:
                    with self._lock:
                        received = self.result['history']['received']
                        more = received >= count - n
                        offsets[keyword] = ((offset + received) % (received * cfg['history_pages'])
                                            if more else 0)
                        s['keyword'] = (s.get('keyword', 0) + 1) % len(keys)
            arxiv_ok_holder[0] = ok
            if not ok:
                with self._lock:
                    if '429' in str(self.errors.get('latest', '')) or '429' in str(self.errors.get('history', '')):
                        s['rate_limited_until'] = time.time() + self.retry_after

        cr_rows = overseas_limit(int(cfg['crossref_results'])) if cfg.get('crossref_results') else 0
        crossref_due = bool(cr_rows) and (
            time.time() >= s.get('next_crossref', 0) or refill_due
        )
        cr_jobs: list[tuple[str, str, str, int]] = []
        if crossref_due and keys:
            active_cr_agents = cr_agents if cr_agents else ['scout-arxiv']
            if (not continuous) and len(active_cr_agents) > 1 and scout_workers <= 5:
                active_cr_agents = active_cr_agents[:1]
            with self._lock:
                cr_offsets = s.setdefault('crossref_offsets', {})
                pos = int(s.get('crossref_keyword', 0))
                max_cr_offset = cr_rows * max(1, int(cfg.get('history_pages', 5)))
                for idx, ag_id in enumerate(active_cr_agents):
                    kw = keys[(pos + idx) % len(keys)]
                    off = int(cr_offsets.get(kw, 0))
                    cr_offsets[kw] = (off + cr_rows) % max_cr_offset if max_cr_offset > cr_rows else 0
                    step_name = 'crossref' if idx == 0 else f'crossref_{idx + 1}'
                    cr_jobs.append((step_name, ag_id, kw, off))
                s['crossref_keyword'] = (pos + len(active_cr_agents)) % len(keys)

        cr_ok: list[bool] = [True] * max(1, len(cr_jobs))

        def _make_cr_task(idx: int, step_name: str, ag_id: str, kw: str, off: int):
            def _run():
                self.progress()
                detail = f"{kw} · 偏移 {off}" if off else kw
                cr_ok[idx] = self._scout_step(
                    step_name,
                    lambda: ingest_crossref(
                        self.store, self.folder / 'downloads/crossref', kw, cr_rows, offset=off
                    ) if off else ingest_crossref(
                        self.store, self.folder / 'downloads/crossref', kw, cr_rows
                    ),
                    detail,
                    agent_id=ag_id,
                )
            return _run

        tasks = [_run_local_assigned, _run_eastmoney, _run_arxiv] + [
            _make_cr_task(i, sn, aid, kw, off) for i, (sn, aid, kw, off) in enumerate(cr_jobs)
        ]
        if scout_workers == 1:
            for fn in tasks:
                fn()
        else:
            with concurrent.futures.ThreadPoolExecutor(max_workers=min(len(tasks), scout_workers)) as pool:
                futs = [pool.submit(fn) for fn in tasks]
                for fut in concurrent.futures.as_completed(futs):
                    fut.result()

        with self._lock:
            if crossref_due:
                good_cr = all(cr_ok)
                s['next_crossref'] = time.time() + (cfg['search_hours'] * 3600 if good_cr else self.retry_after)
            ok_all = arxiv_ok_holder[0]
            s['next_search'] = time.time() + (cfg['search_hours'] * 3600 if ok_all else self.retry_after)
            s['min_next_search'] = time.time() + 15.0
            write(self.cursor, s)

    def cycle(self, limit):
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
        runner.retry_limit = cfg['retries']
        runner._stop_event.clear()
        runner._budget_tripped = False
        self.status('checking')
        totals = usage(self.store)
        reason = next((k for k,v in runner.guard.limits.items() if totals[k] >= v), None)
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
                reason = runner.guard.reason or ('total' if batch['budget_tripped'] else None)
        if self.result.get('batch') and self.store.article_status_counts().get('FAILED'):
            self.errors['queue'] = 'Failed articles present; inspect runs/state.sqlite'
        daily(self.store, self.folder, cfg['report_hour'], datetime.now())
        phase = 'degraded' if self.errors else 'idle'
        if reason:
            phase = 'daily_pause' if reason.startswith('daily') else 'budget_pause'
        if reason in ("missing_credential", "usage_unavailable"):
            return self.status("dsh_pause", pause_reason=reason)
        return self.status(phase, budget_reason=reason)


def serve(args, config):
    from .runner import FactorMiningRunner, load_config
    cfg = {**load_config(PACKAGE_ROOT / 'config.example.json')['scheduler'],
           **config.get('scheduler', {})}
    workers = args.workers if args.workers is not None else cfg['workers']
    if args.dsh:
        workers = min(workers, 2) if args.workers else 1
        config['provider']['name'] = 'dsh-headless'
    limit = args.limit if args.limit is not None else cfg['batch_size']
    if not (1 <= workers <= 50 and limit > 0 and args.interval >= 1 and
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
