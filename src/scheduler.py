"""Restartable scheduler for the paper miner. One writer per state directory."""
from __future__ import annotations

import json
import os
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from . import PACKAGE_ROOT
from .crossref import ingest_crossref, ingest_bibtex
from .reports_feed import refresh
from .dashboard import render
from .budget import Budget, usage
from .db import StateStore
from .ingest import ingest_arxiv, ingest_catalog_seeds, ingest_inbox
from .llm_client import MockLLMClient, OpenAICompatClient


def write(path, data):
    tmp = path.with_suffix(path.suffix + '.tmp')
    tmp.write_text(data if isinstance(data, str) else json.dumps(
        data, ensure_ascii=False, indent=2), encoding='utf8')
    tmp.replace(path)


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


class Scheduler:
    def __init__(self, runner, folder, settings, offline=False, inbox=None):
        self.collect_only = False
        self.runner = runner
        self.runner.stop_file = folder / 'STOP'
        self.store = runner.store
        self.folder = folder
        self.settings = settings
        self.offline = offline
        self.inbox = inbox or PACKAGE_ROOT / 'inbox'
        self.cursor = folder / 'schedule.json'
        self.state = json.loads(self.cursor.read_text('utf8')) if self.cursor.exists() else {}
        self.retry_after = 600
        self.errors = {}
        self.result = {}

    def status(self, phase, **extra):
        now = datetime.now().astimezone()
        with self.store.transaction() as db:
            candidates, verified = db.execute(
                "SELECT count(*), coalesce(sum(evidence_verified),0) FROM factors").fetchone()
        snapshot = dict(candidates=candidates, verified=verified, updated=now.isoformat(timespec='seconds'), phase=phase, model=self.runner.client.model,
                        pid=os.getpid(), sources=self.result, errors=self.errors,
                        materials=sources(self.store), queue=self.store.article_status_counts(), spend=usage(self.store),
                        next_search=self.state.get('next_search'), **extra)
        write(self.folder / 'status.json', snapshot)
        write(self.folder / 'dashboard.html', render(snapshot))
        return snapshot

    def progress(self):
        if (self.folder / 'STOP').exists():
            raise InterruptedError("stop requested")
        self.status('collecting')

    def attempt(self, name, action):
        try:
            self.result[name] = action()
            return True
        except InterruptedError:
            raise
        except Exception as exc:
            if getattr(exc, 'code', None) == 429:
                seconds = (getattr(exc, 'headers', None) or {}).get('Retry-After', '')
                self.retry_after = max(1800, int(seconds) if seconds.isdigit() else 0)
            self.errors[name] = type(exc).__name__ + str(getattr(exc, 'code', ''))
            return False

    def collect(self):
        cfg = self.settings
        s = self.state
        ing = self.runner.config['ingest']
        self.attempt('inbox', lambda: ingest_inbox(self.store, self.inbox))
        if not self.offline and time.time() >= s.get('next_bib',0):
            if not self.attempt('scholar_bib', lambda: ingest_bibtex(
                    self.store, self.folder / 'downloads/crossref', self.inbox)):
                s['next_bib'] = time.time() + self.retry_after
                write(self.cursor, s)
        if self.offline or time.time() < s.get('next_search', 0):
            return

        counts = self.store.article_status_counts()
        if sum(counts.get(x, 0) for x in ('READY','PENDING')) >= cfg['max_backlog']:
            return
        if cfg.get('report_index') and time.time() >= s.get('next_reports', 0):
            updated = self.attempt('eastmoney', lambda: refresh(
                self.store, self.folder / 'downloads/eastmoney', cfg))
            s['next_reports'] = time.time() + (cfg['search_hours'] * 3600 if updated else self.retry_after)
        catalog = PACKAGE_ROOT.parent / 'factor-flow-benchmark/datasets/literature_catalog.json'
        if catalog.exists() and cfg.get('catalog', False):
            self.attempt('catalog', lambda: ingest_catalog_seeds(
                self.store, catalog, self.folder / 'downloads/catalog'))
        keys = ing['arxiv_keywords']
        count = cfg['search_results']
        n = count - count // 2
        def search(keywords, offset, size):
            return ingest_arxiv(self.store, self.folder / 'downloads/arxiv',
                                categories=ing['arxiv_categories'], keywords=keywords,
                                start=offset, max_results=size, on_progress=self.progress)
        self.progress()
        ok = self.attempt('latest', lambda: search(keys, 0, n))
        if ok and count > n and cfg['history_pages']:
            # Independent offsets for each keyword, including the first page.
            keyword = keys[s.get('keyword', 0) % len(keys)]
            offsets = s.setdefault('offsets', {})
            offset = offsets.get(keyword, 0)
            time.sleep(6.0)
            self.progress()
            ok = self.attempt('history', lambda: search([keyword], offset, count - n))
            if ok:
                more = self.result['history']['received'] == count - n
                offsets[keyword] = ((offset + count - n) % ((count - n) * cfg['history_pages'])
                                    if more else 0)
                s['keyword'] = (s.get('keyword', 0) + 1) % len(keys)
        if cfg.get('crossref_results') and time.time() >= s.get('next_crossref', 0):
            self.progress()
            pos = s.get('crossref_keyword', 0) % len(keys)
            good = self.attempt('crossref', lambda: ingest_crossref(
                self.store, self.folder / 'downloads/crossref', keys[pos], cfg['crossref_results']))
            if good:
                s['crossref_keyword'] = pos + 1
            s['next_crossref'] = time.time() + (cfg['search_hours'] * 3600 if good else self.retry_after)
        s['next_search'] = time.time() + (cfg['search_hours'] * 3600 if ok else self.retry_after)
        write(self.cursor, s)

    def cycle(self, limit):
        self.retry_after = 600
        self.errors.clear()
        for channel in ("fxbaogao","hibor","eastmoney","yanbaocool","robo","wind",
                        "ths","bloomberg","cninfo","scholar","other"):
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
        job = Scheduler(runner, folder, cfg, args.offline or args.mock)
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
            end = time.monotonic() + args.interval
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
