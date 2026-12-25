"""50-way concurrent orchestrator, 7x24 daemon runner, and CLI entrypoint."""
from __future__ import annotations

import argparse
import concurrent.futures
import inspect
import itertools
import json
import os
import sys
import threading
import time
from contextlib import suppress
from datetime import datetime
from pathlib import Path
from typing import Any

from . import PACKAGE_ROOT, PROMPTS_DIR
from .activity import AgentActivityTracker, _atomic_write
from .article_filter import classify_article_body, is_abstract_only_record
from .db import StateStore
from .dedup import DedupConfig, DedupDecision, FactorDeduplicator, pack_fingerprint
from .dsl_checker import DSLChecker
from .hooks import (
    E_MISSING_PAGE_EVIDENCE,
    E_NON_FACTOR_REPORT,
    E_NO_FORMULA,
    E_NO_FULLTEXT_UNVERIFIED,
    E_OCR_OR_TABLE_FAIL,
    EvidenceCheckResult,
    canonical_factor_hash,
    hook_check_duplicate,
    hook_export_outputs,
    hook_record_telemetry,
    hook_validate_dsl,
    hook_verify_evidence,
    requires_ocr_review,
    normalize_to_company_meta,
)
from .ingest import ingest_arxiv, ingest_catalog_seeds, ingest_inbox
from .llm_client import MockLLMClient, OpenAICompatClient, parse_json_payload
from .parser import ParsedDocument, parse_document, select_high_signal_pages

try:
    from .parser import is_low_signal_document
except ImportError:
    def is_low_signal_document(doc, article=None):
        return False, ""


def load_config(config_path: Path | None) -> dict[str, Any]:
    path = config_path or (PACKAGE_ROOT / "config.json")
    if not path.is_file():
        path = PACKAGE_ROOT / "config.example.json"
    return json.loads(path.read_text(encoding="utf-8"))


def load_system_prompt(prompt_path: Path | None = None) -> str:
    if prompt_path is not None:
        return prompt_path.read_text(encoding="utf-8")
    v2 = PROMPTS_DIR / "extract_factor_v2.md"
    p = v2 if v2.is_file() else (PROMPTS_DIR / "extract_factor_v1.md")
    return p.read_text(encoding="utf-8")


def build_user_prompt(article: dict[str, Any], selected_pages: list[int], sliced_text: str) -> str:
    return (
        f"文章标题: {article.get('title', '')}\n"
        f"Work ID: {article.get('work_id', '')}\n"
        f"作者: {article.get('authors', '')}\n"
        f"机构: {article.get('institution', '')}\n"
        f"发表日期: {article.get('published', '')}\n"
        f"URL: {article.get('url', '')}\n"
        f"本次精选高价值页码: {selected_pages}\n\n"
        f"=== 文献高价值原文片段 ===\n{sliced_text}"
    )


_BODY_FILTER_SOURCES = {
    "eastmoney_report", "sina_report", "cn_industry", "cn_openalex", "cn_journal", "arxiv", "cn_arxiv",
}
_SLOW_RETRY_CODES = {"E_OCR_REVIEW", "E_SYNTAX", "E_MISSING_FIELD"}


def _skip_abstract(store, article):
    local_path = str(article.get("local_path") or "")
    source_kind = str(article.get("source_kind") or "")
    remote = source_kind.lower() in {"crossref_abstract", "openalex_reference"}
    if (remote or local_path.lower().endswith("_abstract.txt")) and is_abstract_only_record(
        local_path=local_path, source_kind=source_kind
    ):
        return _skip_article(store, article, "UNVERIFIED", E_NO_FULLTEXT_UNVERIFIED,
                             "无本地全文，标记为 UNVERIFIED，不送模型抽因子")
    return None


def _skip_article(store, article, status, code, reason):
    store.update_article_status(article["article_id"], status, error_msg=reason, inc_retry=False)
    store.record_blocked(
        article_id=article["article_id"], work_id=article["work_id"], factor_name="",
        error_code=code, reason=reason, raw_expr="", payload={"local_path": str(article.get("local_path") or "")},
    )
    return {"status": "skipped", "accepted": 0, "blocked": 1, "gaps": 0, "tokens": 0, "cost": 0.0}


def _parse_article(article, cache_dir, pdf_cfg) -> tuple[ParsedDocument, bool]:
    """Return a usable first pass and whether a targeted retry is still available."""
    local_path = str(article["local_path"])
    try:
        doc = parse_document(local_path, cache_dir=cache_dir, pdf_cfg=pdf_cfg)
    except TypeError as exc:
        if "unexpected keyword argument 'pdf_cfg'" not in str(exc):
            raise
        return parse_document(local_path, cache_dir=cache_dir), False

    garbled = getattr(doc, "garbled_pages", [])
    needs_recovery = doc.ocr_needed or bool(garbled)
    max_slow = int(pdf_cfg.get("slow_track_max_pages", 6))
    existing_slow = getattr(doc, "slow_pages", {})
    remaining_budget = max(0, max_slow - len(existing_slow))
    base_eligible = (
        article.get("region") == "cn"
        and local_path.lower().endswith(".pdf")
        and pdf_cfg.get("slow_track_enabled", True)
        and remaining_budget > 0
    )
    can_retry = base_eligible and not (needs_recovery and pdf_cfg.get("auto_slow_on_ocr_or_garbled"))
    if can_retry and needs_recovery:
        hints = garbled or range(1, doc.page_count + 1)
        recovered = _slow_parse(doc, local_path, cache_dir, pdf_cfg, hints)
        still_remaining = max(0, max_slow - len(getattr(recovered, "slow_pages", {})))
        return recovered, bool(base_eligible and still_remaining > 0 and not recovered.ocr_needed)
    return doc, bool(base_eligible and remaining_budget > 0)


def _slow_parse(doc, local_path, cache_dir, pdf_cfg, page_hints):
    limit = int(pdf_cfg.get("slow_track_max_pages", 6))
    pages = []
    for n in page_hints:
        if type(n) is int and 1 <= n <= doc.page_count and n not in pages:
            pages.append(n)
            if len(pages) == limit:
                break
    if not pages:
        return doc
    try:
        recovered = parse_document(
            local_path, cache_dir=cache_dir, pdf_cfg=pdf_cfg,
            trigger_slow_track=True, slow_page_hints=pages,
        )
        return doc if recovered.ocr_needed else recovered
    except Exception:
        # An optional parser failure must not discard usable first-pass text.
        return doc


def _screen_document(store, article, doc):
    article_id = article["article_id"]
    if doc.ocr_needed:
        store.update_article_status(
            article_id, "OCR_NEEDED", sha256=doc.sha256, page_count=doc.page_count, error_msg="无可用文本层，待OCR"
        )
        store.record_blocked(
            article_id=article_id, work_id=article["work_id"], factor_name="",
            error_code=E_OCR_OR_TABLE_FAIL, reason="无可用文本层，跳过大模型调用以节省 Token",
            raw_expr="", payload={"local_path": str(article["local_path"]), "pages": doc.page_count},
        )
        return {"status": "ocr_needed", "accepted": 0, "blocked": 1, "gaps": 0, "tokens": 0, "cost": 0.0}

    low_signal, reason = is_low_signal_document(doc, article)
    if low_signal:
        store.update_article_status(
            article_id, "SKIPPED_LOW_SIGNAL", sha256=doc.sha256, page_count=doc.page_count,
            error_msg=reason, inc_retry=False,
        )
        return {"status": "skipped", "accepted": 0, "blocked": 0, "gaps": 0, "tokens": 0, "cost": 0.0}

    source_kind = str(article.get("source_kind") or "")
    if source_kind not in _BODY_FILTER_SOURCES:
        return None
    # Recovered PDF text, tables, and ODL hybrid enrichments are stored separately from fast text.
    extra = list(getattr(doc, "slow_pages", {}).values())
    for tables in getattr(doc, "tables", {}).values():
        extra.extend(tables)
    for formulas in getattr(doc, "odl_formulas", {}).values():
        extra.extend(formulas)
    for tables in getattr(doc, "odl_tables", {}).values():
        extra.extend(tables)
    body = "\n".join([*doc.pages, *extra])
    decision = classify_article_body(body, title=str(article.get("title") or ""), source_kind=source_kind)
    if not decision.keep:
        return _skip_article(store, article, "SKIPPED_NON_FACTOR", E_NON_FACTOR_REPORT, decision.reason)
    return None


def _model_candidates(parsed, config):
    max_factors = int(config.get("ingest", {}).get("max_factors_per_article", 10) or 10)
    candidates = parsed.get("factors") or []
    if max_factors > 0:
        candidates = candidates[:max_factors]
    blocked = parsed.get("blocked_candidates") or []
    if parsed.get("article_relevant") is False and not candidates and not blocked:
        blocked = [{
            "error_code": E_NON_FACTOR_REPORT,
            "reason": str(parsed.get("article_summary") or "模型判定为非因子研报")[:120],
        }]
    return candidates, blocked


def hold_ocr_candidate(store, article, candidate, doc):
    if not requires_ocr_review(candidate, doc):
        return False
    store.record_blocked(
        article_id=article["article_id"], work_id=article["work_id"],
        factor_name=str(candidate.get("name_en") or candidate.get("name_cn") or ""),
        error_code="E_OCR_REVIEW",
        reason=f"请对照 P{candidate.get('definition_page', '?')} 的原图复核运算符、括号和参数",
        raw_expr=str(candidate.get("formula_expr") or ""), payload=candidate,
    )
    return True


def _check_candidate(store, article, cand, doc, strict: bool) -> tuple[EvidenceCheckResult | None, str]:
    if hold_ocr_candidate(store, article, cand, doc):
        return None, "E_OCR_REVIEW"
    expr = str(cand.get("formula_expr") or "").strip()
    if not expr:
        code, reason = E_NO_FORMULA, "缺少因子公式 formula_expr"
    else:
        ev = hook_verify_evidence(
            cand, doc, expected_sha256=str(article.get("sha256") or ""), strict=strict,
        )
        if not (strict and not ev.verified and ev.error_code == E_MISSING_PAGE_EVIDENCE):
            return ev, ""
        code, reason = ev.error_code, ev.notes
    store.record_blocked(
        article_id=article["article_id"], work_id=article["work_id"],
        factor_name=str(cand.get("name_en") or cand.get("name_cn") or ""),
        error_code=code, reason=reason, raw_expr=expr, payload=cand,
    )
    return None, code


def _format_dedup_reason(decision: DedupDecision) -> str:
    parts = [f"因子在 {decision.stage} 阶段判定重复"]
    if decision.reason:
        parts.append(f"原因={decision.reason}")
    if decision.matched_factor_id:
        parts.append(f"命中={decision.matched_factor_id}")
    if decision.similarity is not None:
        parts.append(f"相似度={decision.similarity:.4f}")
    return "，".join(parts)


def _persist_factor_with_dedup(
    *,
    store: StateStore,
    deduplicator: FactorDeduplicator | None,
    commit_lock: threading.Lock | None,
    article_id: str,
    work_id: str,
    meta: dict[str, Any],
    ir: dict[str, Any],
    cand: dict[str, Any],
    evidence_verified: bool,
) -> tuple[bool, bool]:
    """Run L0/L1 (+ pluggable L2/L3) check, persist factor, and update dedup index.

    Returns ``(inserted, blocked_as_duplicate)``.
    """
    # Compute L0/L1 fingerprint outside the commit lock for 50-way concurrency.
    ver_before = deduplicator.index_version if deduplicator is not None else -1
    decision = hook_check_duplicate(
        deduplicator,
        formula_expr=meta["formula_expr"],
        frequency=meta["frequency"],
        candidate_meta=meta,
    )
    if not decision.accepted:
        store.record_blocked(
            article_id=article_id,
            work_id=work_id,
            factor_name=str(cand.get("name_en") or cand.get("name_cn") or ""),
            error_code=decision.error_code or f"E_DUPLICATE_{decision.stage}",
            reason=_format_dedup_reason(decision),
            raw_expr=meta["formula_expr"],
            payload={**cand, "dedup": decision.to_meta_dict()},
        )
        return False, True

    c_hash = canonical_factor_hash(meta["formula_expr"], meta["frequency"])
    fp_blob = pack_fingerprint(decision.fingerprint) if decision.fingerprint is not None else None
    panel_sig = (
        deduplicator.panel_provider.panel_signature
        if deduplicator is not None and deduplicator.panel_provider is not None
        else ""
    )
    cache_sig = deduplicator.cache_signature if deduplicator is not None else ""
    enforce_l0_db = bool(
        deduplicator is not None and deduplicator.config.enabled and deduplicator.config.enable_l0
    )

    def _commit_critical() -> tuple[bool, bool]:
        nonlocal decision
        # Only re-check under commit lock when another worker mutated the index since pre-check.
        if (
            deduplicator is not None
            and commit_lock is not None
            and deduplicator.index_version != ver_before
        ):
            decision = hook_check_duplicate(
                deduplicator,
                formula_expr=meta["formula_expr"],
                frequency=meta["frequency"],
                candidate_meta=meta,
                precomputed_fingerprint=decision.fingerprint,
            )
            if not decision.accepted:
                store.record_blocked(
                    article_id=article_id,
                    work_id=work_id,
                    factor_name=str(cand.get("name_en") or cand.get("name_cn") or ""),
                    error_code=decision.error_code or f"E_DUPLICATE_{decision.stage}",
                    reason=_format_dedup_reason(decision),
                    raw_expr=meta["formula_expr"],
                    payload={**cand, "dedup": decision.to_meta_dict()},
                )
                return False, True

        dedup_meta = decision.to_meta_dict()
        if panel_sig:
            dedup_meta["panel_signature"] = panel_sig
        if cache_sig:
            dedup_meta["cache_signature"] = cache_sig
        inserted, actual_fid, conflict_fid = store.insert_factor_ex(
            factor_id=meta["factor_id"],
            canonical_hash=c_hash,
            article_id=article_id,
            work_id=work_id,
            meta=meta,
            ir=ir,
            evidence_verified=evidence_verified,
            status_color=ir["status_color"],
            color_reason=ir["color_reason"],
            team_impact_score=ir["team_impact_score"],
            ast_hash=decision.ast_hash,
            fingerprint_blob=fp_blob,
            dedup_meta=dedup_meta,
            enforce_unique_ast_hash=enforce_l0_db,
        )
        if not inserted and conflict_fid and enforce_l0_db:
            db_dup = DedupDecision(
                accepted=False,
                stage="L0",
                error_code="E_DUPLICATE_L0",
                reason="L0_DB_AST_HASH_CONFLICT",
                matched_factor_id=conflict_fid,
                similarity=1.0,
                ast_hash=decision.ast_hash,
                canonical_ast_expr=decision.canonical_ast_expr,
            )
            store.record_blocked(
                article_id=article_id,
                work_id=work_id,
                factor_name=str(cand.get("name_en") or cand.get("name_cn") or ""),
                error_code="E_DUPLICATE_L0",
                reason=_format_dedup_reason(db_dup),
                raw_expr=meta["formula_expr"],
                payload={**cand, "dedup": db_dup.to_meta_dict()},
            )
            return False, True
        if inserted and deduplicator is not None:
            deduplicator.register_factor(
                actual_fid or meta["factor_id"],
                meta["formula_expr"],
                frequency=meta["frequency"],
                decision=decision,
            )
        return inserted, False

    if commit_lock is not None:
        with commit_lock:
            return _commit_critical()
    return _commit_critical()


class FactorMiningRunner:
    """Coordinates 50 stateless concurrent extractor workers + 4 deterministic Hooks."""

    def __init__(
        self,
        *,
        store: StateStore,
        config: dict[str, Any],
        client: OpenAICompatClient | MockLLMClient,
        cache_dir: Path,
        output_dir: Path,
        max_workers: int | None = None,
        prompt_path: Path | None = None,
        deduplicator: FactorDeduplicator | None = None,
    ) -> None:
        self.store = store
        self.config = config
        self.store.academic_weight = config.get("scheduler", {}).get("academic_weight", 0.6)
        self.client = client
        self.cache_dir = cache_dir
        self.output_dir = output_dir
        self.update_max_workers(max_workers or int(config.get("concurrency", {}).get("max_workers", 50)))
        self.system_prompt = load_system_prompt(prompt_path)
        self.checker = DSLChecker()
        if deduplicator is not None:
            self.deduplicator = deduplicator
        else:
            self.deduplicator = FactorDeduplicator(DedupConfig.from_dict(config.get("dedup")))
            self.deduplicator.load_from_store(self.store)
        self._dedup_commit_lock = threading.Lock()
        self.pricing = config.get("pricing_rmb_per_1m", {"input_miss": 2.0, "input_hit": 0.2, "output": 3.0})
        self.budget = config.get("budget", {"max_cost_rmb": 20.0, "max_total_tokens": 12_000_000})
        self.syntax_repair_retries = int(config.get("concurrency", {}).get("syntax_repair_retries", 1))
        self.max_pages = int(config.get("ingest", {}).get("max_pages_per_doc", 8))
        self.max_chars = int(config.get("ingest", {}).get("max_chars_per_doc", 16000))

        self._stop_event = threading.Event()
        self._stats_lock = threading.Lock()
        self._budget_tripped = False
        self._activity_lock = threading.Lock()
        self._active_write_lock = threading.Lock()
        self._last_active_flush = 0.0
        self._active_flush_interval = 0.20
        self._active_dirty = False
        self._active_run_id = ""
        self._active_articles: dict[str, dict[str, Any]] = {}
        self.activity = AgentActivityTracker(self.output_dir.parent)
        self.activity_file = self.output_dir.parent / "active_articles.json"

        self.guard = None
        self.retry_limit = 3

    def update_max_workers(self, workers: int) -> None:
        self.max_workers = max(1, int(workers))
        self._compact_sem = threading.Semaphore(max(8, min(self.max_workers, self.max_workers // 2)))

    def _flush_active(self, run_id: str = "", *, force: bool = False) -> None:
        if not self._active_write_lock.acquire(blocking=force):
            return
        try:
            with self._activity_lock:
                now = time.monotonic()
                if not force and self._last_active_flush and now - self._last_active_flush < self._active_flush_interval:
                    return
                if not force and not self._active_dirty:
                    return
                active = sorted(
                    self._active_articles.values(),
                    key=lambda x: (x.get("started_at", 0.0), x.get("worker_id", "")),
                )
                effective_run_id = run_id or self._active_run_id
                self._active_dirty = False
                self._last_active_flush = now
            payload = {"pid": os.getpid(), "run_id": effective_run_id, "updated_ts": time.time(), "active": active}
            if not _atomic_write(self.activity_file, payload):
                with self._activity_lock:
                    self._active_dirty = True
        finally:
            self._active_write_lock.release()

    def flush_active(self) -> None:
        """Flush any coalesced active-article state immediately."""
        with self._activity_lock:
            if not self._active_dirty:
                return
            run_id = self._active_run_id
        self._flush_active(run_id, force=True)

    def _set_active(
        self,
        article: dict[str, Any],
        worker_id: str,
        run_id: str,
        stage: str,
        *,
        page_count: int | None = None,
        selected_pages: list[int] | None = None,
    ) -> None:
        aid = article["article_id"]
        with self._activity_lock:
            cur = self._active_articles.get(aid)
            now = time.time()
            entry = {
                "article_id": aid,
                "work_id": article.get("work_id", ""),
                "title": article.get("title", ""),
                "source_kind": article.get("source_kind", ""),
                "url": article.get("url", ""),
                "worker_id": worker_id,
                "stage": stage,
                "page_count": page_count if page_count is not None else (cur.get("page_count", 0) if cur else int(article.get("page_count") or 0)),
                "selected_pages": selected_pages if selected_pages is not None else (cur.get("selected_pages", []) if cur else []),
                "started_at": cur["started_at"] if cur else now,
                "stage_at": now,
            }
            self._active_articles[aid] = entry
            self._active_dirty = True
            self._active_run_id = run_id
        self._flush_active(run_id)

        with suppress(Exception):
            detail = entry["source_kind"] or ""
            if entry["page_count"]:
                detail += f" · 共 {entry['page_count']} 页"
            if entry["selected_pages"]:
                detail += f" · 选页 {entry['selected_pages']}"
            self.activity.set_live(
                worker_id, role="论文提取", action="在读论文", stage=stage,
                target=entry["title"] or aid, detail=detail, url=entry["url"],
            )

    def _clear_active(self, article_id: str, run_id: str = "") -> None:
        with self._activity_lock:
            if self._active_articles.pop(article_id, None) is None:
                return
            self._active_dirty = True
            if run_id:
                self._active_run_id = run_id
            empty = not self._active_articles
        self._flush_active(run_id, force=empty)

    def _call(self, prompt, worker_id, run_id, article_id, stage, max_tokens_override=None):
        if self._stop_event.is_set() or (self.guard and self.stop_file.exists()):
            return None
        reservations = []
        try:
            if self.guard:
                prompts = [prompt]
                if isinstance(self.client, OpenAICompatClient):
                    prompts.append(prompt + self.client.retry_hint)
                for request in prompts:
                    reservation = self.guard.reserve(self.system_prompt, request)
                    if reservation is None:
                        self._budget_tripped = True
                        self._stop_event.set()
                        return None
                    reservations.append(reservation)
            kwargs = {}
            if max_tokens_override is not None:
                params = inspect.signature(self.client.chat).parameters
                if "max_tokens_override" in params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
                    kwargs["max_tokens_override"] = max_tokens_override
            resp = self.client.chat(self.system_prompt, prompt, **kwargs)
            if resp.usage_source == "unavailable":
                reason = "missing_credential" if resp.status == "missing_credential" else "usage_unavailable"
                self._stop_event.set()
                if self.guard:
                    self.guard.reason = reason
                    self.stop_file.touch()
            cost, tripped = hook_record_telemetry(
                self.store, run_id=run_id, worker_id=worker_id, article_id=article_id,
                stage=stage, model=resp.model, prompt_tokens=resp.prompt_tokens,
                cached_tokens=resp.cached_tokens, completion_tokens=resp.completion_tokens,
                latency_ms=resp.latency_ms, status=resp.status, pricing=self.pricing,
                budget=self.budget, error_msg=resp.error_msg,
                usage_source=resp.usage_source, session_id=resp.session_id,
            )
            return resp, cost, tripped
        finally:
            for reservation in reservations:
                self.guard.release(reservation)

    def _process_one(self, article: dict[str, Any], worker_id: str, run_id: str) -> dict[str, Any]:
        if self._stop_event.is_set() or (self.guard and self.stop_file.exists()):
            return {"status": "budget_stopped", "accepted": 0, "blocked": 0, "gaps": 0, "tokens": 0, "cost": 0.0}

        article_id = article["article_id"]
        started = time.monotonic()
        result = {"status": "error"}
        try:
            self._set_active(article, worker_id, run_id, "解析PDF")
            result = self._process_one_body(article, worker_id, run_id)
            return result
        finally:
            with suppress(Exception):
                self._clear_active(article_id, run_id)
            with suppress(Exception):
                self.activity.clear_live(worker_id)
            if result["status"] != "budget_stopped":
                with suppress(Exception):
                    self.activity.record_event(
                        worker_id, role="论文提取", action="阅读论文", status=result["status"],
                        target=article.get("title") or article_id, url=article.get("url") or "",
                        detail=(f"入库 {result.get('accepted', 0)} · 拦截 {result.get('blocked', 0)}"
                                f" · 缺口 {result.get('gaps', 0)}"),
                        tokens=result.get("tokens", 0), duration_s=time.monotonic() - started,
                    )

    def _process_one_body(self, article: dict[str, Any], worker_id: str, run_id: str) -> dict[str, Any]:
        article_id = article["article_id"]
        local_path = str(article.get("local_path") or "")
        skipped = _skip_abstract(self.store, article)
        if skipped:
            return skipped
        if not local_path or not Path(local_path).is_file():
            self.store.update_article_status(article_id, "FAILED", error_msg="本地文件不存在", inc_retry=True)
            return {"status": "failed", "accepted": 0, "blocked": 0, "gaps": 0, "tokens": 0, "cost": 0.0}

        pdf_cfg = self.config.get("pdf_parser") or {}
        try:
            doc, can_retry = _parse_article(article, self.cache_dir, pdf_cfg)
        except Exception as e:
            self.store.update_article_status(article_id, "FAILED", error_msg=f"解析失败: {e}", inc_retry=True)
            return {"status": "failed", "accepted": 0, "blocked": 0, "gaps": 0, "tokens": 0, "cost": 0.0}

        skipped = _screen_document(self.store, article, doc)
        if skipped:
            return skipped

        broker = (article.get("source_kind") in ("eastmoney_report", "sina_report")
                  or article.get("source_type") == "broker_research")
        limits = {
            "max_pages": max(8, self.max_pages) if broker else self.max_pages,
            "max_chars": max(16000, self.max_chars) if broker else self.max_chars,
        }
        selection = select_high_signal_pages(doc, **limits)
        retry_pages: list[int] = []
        result = self._extract_document(article, worker_id, run_id, doc, selection, retry_pages)
        if result["status"] != "done":
            return result
        if can_retry and not result["accepted"] and retry_pages and not self._stop_event.is_set():
            recovered = _slow_parse(doc, local_path, self.cache_dir, pdf_cfg, retry_pages)
            updated = select_high_signal_pages(recovered, **limits)
            if not recovered.ocr_needed and updated[1] and updated[1] != selection[1]:
                doc = recovered
                retry = self._extract_document(article, worker_id, run_id, doc, updated, [])
                # Keep the initial audit trail and account for both attempts, even on a budget stop.
                for key in ("blocked", "gaps", "tokens", "cost"):
                    retry[key] += result[key]
                result = retry
        if result["status"] == "done":
            self.store.update_article_status(article_id, "DONE", sha256=doc.sha256, page_count=doc.page_count)
        return result

    def _extract_document(
        self, article: dict[str, Any], worker_id: str, run_id: str, doc: ParsedDocument,
        selection: tuple[list[int], str], retry_pages: list[int],
    ) -> dict[str, Any]:
        article_id = article["article_id"]
        work_id = article["work_id"]
        selected_pages, sliced_text = selection
        user_prompt = build_user_prompt(article, selected_pages, sliced_text)

        # Call LLM (Variable Intelligence layer)
        self._set_active(
            article, worker_id, run_id, "大模型提取",
            page_count=doc.page_count, selected_pages=selected_pages,
        )
        tokens_used = 0
        cost_used = 0.0
        last_err_hint = ""
        last_status = ""
        for stage in ("extract", "extract_compact"):
            if stage == "extract_compact":
                selected_pages, sliced_text = select_high_signal_pages(
                    doc, max_pages=min(3, self.max_pages), max_chars=min(6000, self.max_chars),
                )
                user_prompt = build_user_prompt(article, selected_pages, sliced_text) + (
                    "\n\n请简洁思考，仅提取最明确的最多 3 个闭式因子，保留证据定位、原始窗口和歧义说明。"
                    "缺少公式时在 blocked_candidates 中简报原因，仅非因子文章标记 article_relevant 为 false。直接输出紧凑 JSON。"
                )
                hint = last_err_hint.lower()
                self._set_active(article, worker_id, run_id, "排队等待紧凑重试", page_count=doc.page_count, selected_pages=selected_pages)
                with self._compact_sem:
                    if last_status != "ok" or "timed out" in hint or "http 400" in hint or "http 422" in hint:
                        override = min(int(getattr(self.client, "max_tokens", 8192) or 8192), 4096)
                    else:
                        override = getattr(self.client, "max_tokens_cap", 16384)
                    self._set_active(article, worker_id, run_id, "紧凑模式提取", page_count=doc.page_count, selected_pages=selected_pages)
                    result = self._call(user_prompt, worker_id, run_id, article_id, stage, max_tokens_override=override)
            else:
                result = self._call(user_prompt, worker_id, run_id, article_id, stage)
            if result is None:
                return {"status": "budget_stopped", "accepted": 0, "blocked": 0, "gaps": 0,
                        "tokens": tokens_used, "cost": cost_used}
            resp, cost, tripped = result
            tokens_used += resp.prompt_tokens + resp.completion_tokens
            cost_used += cost
            if tripped:
                with self._stats_lock:
                    self._budget_tripped = True
                self._stop_event.set()
            if resp.status == "missing_credential":
                self.store.update_article_status(article_id, "READY", error_msg=resp.error_msg)
                return {"status": "paused", "accepted": 0, "blocked": 0, "gaps": 0,
                        "tokens": tokens_used, "cost": cost_used}
            error = resp.error_msg
            last_err_hint = error or ""
            last_status = resp.status
            if resp.status == "ok":
                try:
                    parsed = parse_json_payload(resp.content)
                    break
                except ValueError as exc:
                    if stage == "extract":
                        if self._stop_event.is_set():
                            return {"status": "budget_stopped", "accepted": 0, "blocked": 0, "gaps": 0,
                                    "tokens": tokens_used, "cost": cost_used}
                        continue
                    error = f"JSON 解析失败: {exc}"
            elif stage == "extract" and resp.usage_source != "unavailable" and not self._stop_event.is_set():
                continue
            self.store.update_article_status(
                article_id, "FAILED", sha256=doc.sha256, page_count=doc.page_count,
                error_msg=error, inc_retry=True,
            )
            return {"status": "failed", "accepted": 0, "blocked": 0, "gaps": 0, "tokens": tokens_used, "cost": cost_used}

        accepted = 0
        blocked = 0
        gaps = 0

        retry_without_page = False

        def note_retry(code, candidate):
            nonlocal retry_without_page
            if str(code) in _SLOW_RETRY_CODES:
                page = candidate.get("definition_page")
                if type(page) is int and 1 <= page <= doc.page_count:
                    retry_pages.append(page)
                else:
                    retry_without_page = True

        candidates, reported_blocks = _model_candidates(parsed, self.config)
        for bc in reported_blocks:
            if not isinstance(bc, dict):
                continue
            note_retry(bc.get("error_code"), bc)
            self.store.record_blocked(
                article_id=article_id,
                work_id=work_id,
                factor_name=str(bc.get("factor_name", "")),
                error_code=str(bc.get("error_code", "E_BAD_PARAM")),
                reason=str(bc.get("reason", "模型标记为无法闭式构造")),
                raw_expr="",
                payload=bc,
            )
            blocked += 1

        # Deterministic Hook 1 -> Hook 2 -> bounded repair -> Hook 3
        self._set_active(article, worker_id, run_id, "Hook核验入库")
        strict = bool(self.config.get("scheduler", {}).get("strict_evidence", False))
        for cand in candidates:
            if not isinstance(cand, dict):
                continue
            ev, code = _check_candidate(self.store, article, cand, doc, strict)
            if ev is None:
                note_retry(code, cand)
                blocked += 1
                continue
            dsl = hook_validate_dsl(self.checker, cand)

            # Bounded 1-shot syntax repair ONLY for E_SYNTAX (never bypass E_UNKNOWN_OP or E_LOOKAHEAD!)
            if (not dsl.ok) and dsl.error_code == "E_SYNTAX" and self.syntax_repair_retries > 0 and not self._stop_event.is_set():
                repair_prompt = (
                    f"你刚才提取的因子 `{cand.get('name_en') or cand.get('name_cn')}` 的表达式 `{cand.get('formula_expr')}` "
                    f"未通过静态语法校验，错误原因：{dsl.reason}。\n"
                    f"请仅修正语法错误（禁止使用 Python 语法或编造算子），返回严格 JSON: {{\"formula_expr\": \"...\"}}。"
                )
                self._set_active(article, worker_id, run_id, "DSL语法修复")
                repair = self._call(repair_prompt, worker_id, run_id, article_id, "repair")
                if repair is None:
                    # Defer this paper rather than treating budget exhaustion as a DSL error.
                    return {"status": "budget_stopped", "accepted": accepted, "blocked": blocked,
                            "gaps": gaps, "tokens": tokens_used, "cost": cost_used}
                r_resp, r_cost, r_tripped = repair
                tokens_used += r_resp.prompt_tokens + r_resp.completion_tokens
                cost_used += r_cost
                if r_resp.status == "missing_credential":
                    self.store.update_article_status(article_id, "READY", error_msg=r_resp.error_msg)
                    return {"status": "paused", "accepted": accepted, "blocked": blocked,
                            "gaps": gaps, "tokens": tokens_used, "cost": cost_used}
                if r_tripped:
                    with self._stats_lock:
                        self._budget_tripped = True
                    self._stop_event.set()
                if r_resp.status == "ok":
                    try:
                        fixed = parse_json_payload(r_resp.content)
                        if fixed.get("formula_expr"):
                            cand["formula_expr"] = str(fixed["formula_expr"])
                            dsl = hook_validate_dsl(self.checker, cand)
                    except Exception:
                        pass

            if not dsl.ok:
                note_retry(dsl.error_code, cand)
                # Emit automatic Operator Gap Request on E_UNKNOWN_OP
                if dsl.error_code == "E_UNKNOWN_OP":
                    for uop in dsl.unknown_operators:
                        self.store.record_operator_gap(
                            operator_name=uop["operator_name"],
                            suggested_signature=uop["suggested_signature"],
                            article_id=article_id,
                            work_id=work_id,
                            factor_name=str(cand.get("name_en") or cand.get("name_cn") or ""),
                            formula_expr=str(cand.get("formula_expr", "")),
                            page_ref=f"P{cand.get('definition_page', '?')}",
                            required_fields=uop.get("required_fields", []),
                            notes=dsl.reason,
                        )
                        gaps += 1
                self.store.record_blocked(
                    article_id=article_id,
                    work_id=work_id,
                    factor_name=str(cand.get("name_en") or cand.get("name_cn") or ""),
                    error_code=dsl.error_code,
                    reason=dsl.reason,
                    raw_expr=str(cand.get("formula_expr", "")),
                    payload=cand,
                )
                blocked += 1
                continue

            meta, ir, schema_err = normalize_to_company_meta(cand, article, dsl, ev)
            if schema_err or meta is None or ir is None:
                self.store.record_blocked(
                    article_id=article_id,
                    work_id=work_id,
                    factor_name=str(cand.get("name_en") or cand.get("name_cn") or ""),
                    error_code="E_SCHEMA",
                    reason=schema_err,
                    raw_expr=dsl.canonical_expr,
                    payload=cand,
                )
                blocked += 1
                continue

            inserted, dup_blocked = _persist_factor_with_dedup(
                store=self.store,
                deduplicator=self.deduplicator,
                commit_lock=self._dedup_commit_lock,
                article_id=article_id,
                work_id=work_id,
                meta=meta,
                ir=ir,
                cand=cand,
                evidence_verified=ev.verified,
            )
            if dup_blocked:
                blocked += 1
            elif inserted:
                accepted += 1

        if retry_without_page:
            retry_pages.extend(selected_pages)
        return {"status": "done", "accepted": accepted, "blocked": blocked, "gaps": gaps, "tokens": tokens_used, "cost": cost_used}

    def run_batch(
        self,
        *,
        limit: int = 100,
        include_failed: bool = False,
        mode: str = "batch",
        notes: str = "",
    ) -> dict[str, Any]:
        articles = self.store.fetch_pending_articles(
            limit=limit, include_failed=include_failed, retry_limit=self.retry_limit,
            domestic_ratio=self.config.get("scheduler", {}).get("domestic_ratio", 0.9),
        )
        run_id = f"run_{datetime.now().strftime('%Y%m%d_%H%M%S_%f')}_{mode}_w{self.max_workers}"
        provider_name = "mock" if isinstance(self.client, MockLLMClient) else self.config.get("provider", {}).get("name", "deepseek-api")
        self.store.start_run(run_id, mode, provider_name, self.client.model, self.max_workers, notes=notes)

        t0 = time.perf_counter()
        stats = {
            "run_id": run_id,
            "max_workers": self.max_workers,
            "articles_attempted": len(articles),
            "articles_done": 0,
            "factors_accepted": 0,
            "records_blocked": 0,
            "operator_gaps_found": 0,
            "total_tokens": 0,
            "total_cost_rmb": 0.0,
            "budget_tripped": False,
        }

        if articles:
            try:
                # A slow job can outlive many later submissions. Keep IDs tied to threads.
                worker = threading.local()
                numbers = itertools.count(1)

                def process(article):
                    if not hasattr(worker, "id"):
                        worker.id = f"agent-{next(numbers):02d}"
                    return self._process_one(article, worker.id, run_id)

                with concurrent.futures.ThreadPoolExecutor(max_workers=self.max_workers) as pool:
                    future_map = {pool.submit(process, art): art for art in articles}
                    for fut in concurrent.futures.as_completed(future_map):
                        try:
                            res = fut.result()
                        except Exception as exc:
                            self.store.update_article_status(
                                future_map[fut]["article_id"], "FAILED",
                                error_msg=type(exc).__name__, inc_retry=True)
                            stats["worker_errors"] = stats.get("worker_errors", 0) + 1
                            continue
                        if res["status"] == "done":
                            stats["articles_done"] += 1
                        elif res["status"] == "skipped":
                            stats["articles_skipped"] = stats.get("articles_skipped", 0) + 1
                        stats["factors_accepted"] += res["accepted"]
                        stats["records_blocked"] += res["blocked"]
                        stats["operator_gaps_found"] += res["gaps"]
                        stats["total_tokens"] += res["tokens"]
                        stats["total_cost_rmb"] += res["cost"]
            finally:
                with suppress(Exception):
                    self.activity.clear_prefix("agent-")
                with self._activity_lock:
                    self._active_articles.clear()
                self._flush_active(run_id, force=True)

        stats["wall_seconds"] = round(time.perf_counter() - t0, 3)
        stats["budget_tripped"] = self._budget_tripped
        self.store.finish_run(run_id, stats)

        # Hook 3: Export standardized files after every batch
        exported = hook_export_outputs(self.store, self.output_dir)
        stats["exported"] = {k: str(v) for k, v in exported.items()}
        return stats


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="agentParaSearch 50-way factor mining CLI")
    parser.add_argument("--config", type=Path, default=None)
    parser.add_argument("--db", type=Path, default=PACKAGE_ROOT / "runs" / "state.sqlite")
    parser.add_argument("--cache", type=Path, default=PACKAGE_ROOT / "runs" / ".cache")
    parser.add_argument("--output", type=Path, default=PACKAGE_ROOT / "runs" / "outputs")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_ing = sub.add_parser("ingest", help="Ingest articles from arXiv, catalog, and/or inbox")
    p_ing.add_argument("--arxiv", type=int, default=0, help="Number of arXiv q-fin papers to fetch")
    p_ing.add_argument("--no-pdf", action="store_true", help="Fetch arXiv abstracts only (fast dry-run)")
    p_ing.add_argument("--catalog", action="store_true", help="Import literature_catalog.json seeds")
    p_ing.add_argument("--inbox", type=Path, default=PACKAGE_ROOT / "inbox")

    p_run = sub.add_parser("run", help="Run concurrent factor extraction batch or 7x24 daemon")
    p_run.add_argument("--workers", type=int, default=None, help="Override max concurrent agents (default 5 for daemon)")
    p_run.add_argument("--limit", type=int, default=None, help="Max articles per batch")
    p_run.add_argument("--max-cost-rmb", type=float, default=None, help="Override budget circuit-breaker (RMB)")
    p_run.add_argument("--preset", type=str, default=None, help="Config preset e.g. local_1214_preset")
    p_run.add_argument("--mock", action="store_true", help="Use offline MockLLMClient (0 API cost)")
    p_run.add_argument("--retry-failed", action="store_true")
    p_run.add_argument("--collect-only", action="store_true", help="Fetch and enqueue without model calls")
    p_run.add_argument("--dsh", action="store_true", help="Run DSH headless extraction in daemon mode")
    p_run.add_argument("--offline", action="store_true", help="Disable network ingestion in daemon")
    p_run.add_argument("--daemon", action="store_true", help="Run 7x24 continuous loop")
    p_run.add_argument("--interval", type=int, default=1800, help="Daemon poll interval in seconds")
    p_run.add_argument("--max-cycles", type=int, default=0, help="Stop daemon after N cycles (0=infinite)")
    p_run.add_argument("--duration-minutes", type=float, default=0.0, help="Stop daemon cleanly after N minutes and export report (0=unlimited)")

    p_exp = sub.add_parser("export", help="Export CSV, IR JSONL, blocked records, gaps, and reports")
    p_exp.add_argument("--with-report", action="store_true")

    p_prep = sub.add_parser("prepare", help="DSH-native Mode A: slice pending docs into chunks/ for DSH subagents (0 API key)")
    p_prep.add_argument("--limit", type=int, default=60)
    p_prep.add_argument("--chunks-dir", type=Path, default=PACKAGE_ROOT / "runs" / "chunks")

    p_com = sub.add_parser("commit", help="DSH-native Mode A: run deterministic Hooks on JSON files produced by DSH subagents")
    p_com.add_argument("--extracted-dir", type=Path, default=PACKAGE_ROOT / "runs" / "extracted")
    p_com.add_argument("--with-report", action="store_true")

    args = parser.parse_args(argv)
    if args.config and not args.config.is_file():
        parser.error("Config file not found")
    if args.cmd == "run" and args.collect_only and (args.mock or args.dsh or not args.daemon):
        parser.error("--collect-only requires --daemon without --mock or --dsh")
    if args.cmd == "run" and args.dsh and (args.mock or args.preset or not args.daemon):
        parser.error("Use --dsh with --daemon only, without --mock or --preset")
    if args.cmd == "run" and args.daemon:
        from .scheduler import serve
        return serve(args, load_config(args.config))
    config = load_config(args.config)
    with StateStore(args.db) as store:
        return _dispatch_cli(args, config, store)


def _dispatch_cli(args: argparse.Namespace, config: dict[str, Any], store: StateStore) -> int:
    store.academic_weight = config.get("scheduler", {}).get("academic_weight", 0.6)

    if args.cmd == "ingest":
        summary: dict[str, Any] = {}
        dl_dir = PACKAGE_ROOT / "runs" / "downloads"
        if args.catalog:
            cat_path = PACKAGE_ROOT.parent / "factor-flow-benchmark" / "datasets" / "literature_catalog.json"
            summary["catalog"] = ingest_catalog_seeds(store, cat_path, dl_dir / "catalog", try_download_pdf=not args.no_pdf)
        if args.arxiv > 0:
            ing_cfg = config.get("ingest", {})
            summary["arxiv"] = ingest_arxiv(
                store,
                dl_dir / "arxiv",
                categories=ing_cfg.get("arxiv_categories", ["q-fin.PM", "q-fin.ST"]),
                keywords=ing_cfg.get("arxiv_keywords", ["alpha factor", "stock return"]),
                max_results=args.arxiv,
                download_pdf=not args.no_pdf,
            )
        summary["inbox"] = ingest_inbox(store, args.inbox)
        summary["queue_status"] = store.article_status_counts()
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "run":
        if args.max_cost_rmb is not None:
            config.setdefault("budget", {})["max_cost_rmb"] = args.max_cost_rmb
        if args.preset and args.preset in config and "pricing_rmb_per_1m" in config[args.preset]:
            config["pricing_rmb_per_1m"] = config[args.preset]["pricing_rmb_per_1m"]

        client: OpenAICompatClient | MockLLMClient
        if args.mock:
            client = MockLLMClient()
        else:
            client = OpenAICompatClient.from_config(config, use_preset=args.preset)

        runner = FactorMiningRunner(
            store=store,
            config=config,
            client=client,
            cache_dir=args.cache,
            output_dir=args.output,
            max_workers=args.workers,
        )

        res = runner.run_batch(limit=args.limit or 100, include_failed=args.retry_failed,
                               mode="mock" if args.mock else "batch")
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "export":
        exported = hook_export_outputs(store, args.output)
        out = {k: str(v) for k, v in exported.items()}
        if args.with_report:
            from .report_gen import generate_all_reports

            out.update({k: str(v) for k, v in generate_all_reports(store, args.output).items()})
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "prepare":
        ing_cfg = config.get("ingest", {})
        max_pages = int(ing_cfg.get("max_pages_per_doc", 6))
        max_chars = int(ing_cfg.get("max_chars_per_doc", 14000))
        args.chunks_dir.mkdir(parents=True, exist_ok=True)
        articles = store.fetch_pending_articles(limit=args.limit)
        manifest: list[dict[str, Any]] = []
        ocr_skipped = 0
        for art in articles:
            lp = art.get("local_path") or ""
            if _skip_abstract(store, art) or not lp or not Path(lp).is_file():
                continue
            doc, _ = _parse_article(art, args.cache, config.get("pdf_parser") or {})
            skipped = _screen_document(store, art, doc)
            if skipped:
                if skipped["status"] == "ocr_needed":
                    ocr_skipped += 1
                continue
            pgs, sliced = select_high_signal_pages(doc, max_pages=max_pages, max_chars=max_chars)
            chunk_path = args.chunks_dir / f"{art['article_id']}.md"
            chunk_path.write_text(build_user_prompt(art, pgs, sliced), encoding="utf-8")
            manifest.append({"article_id": art["article_id"], "work_id": art["work_id"], "chunk_file": str(chunk_path), "pages": pgs})
        manifest_path = args.chunks_dir / "manifest.json"
        manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps({"prepared": len(manifest), "ocr_skipped": ocr_skipped, "manifest": str(manifest_path)}, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "commit":
        checker = DSLChecker()
        deduplicator = FactorDeduplicator(DedupConfig.from_dict(config.get("dedup")))
        deduplicator.load_from_store(store)
        extracted_dir: Path = args.extracted_dir
        extracted_dir.mkdir(parents=True, exist_ok=True)
        articles_by_id = {a["article_id"]: a for a in store.fetch_pending_articles(limit=10000, include_failed=True)}
        accepted = 0
        blocked = 0
        gaps = 0
        committed_docs = 0
        for jf in sorted(extracted_dir.glob("*.json")):
            aid = jf.stem
            art = articles_by_id.get(aid)
            if not art or not art.get("local_path") or not Path(art["local_path"]).is_file():
                continue
            if _skip_abstract(store, art):
                blocked += 1
                continue
            doc, _ = _parse_article(art, args.cache, config.get("pdf_parser") or {})
            try:
                parsed = parse_json_payload(jf.read_text(encoding="utf-8"))
            except Exception as e:
                store.update_article_status(aid, "FAILED", error_msg=f"JSON 解析失败: {e}", inc_retry=True)
                continue
            candidates, reported_blocks = _model_candidates(parsed, config)
            for bc in reported_blocks:
                if isinstance(bc, dict):
                    store.record_blocked(
                        article_id=aid, work_id=art["work_id"],
                        factor_name=str(bc.get("factor_name", "")),
                        error_code=str(bc.get("error_code", "E_BAD_PARAM")),
                        reason=str(bc.get("reason", "")), raw_expr="", payload=bc,
                    )
                    blocked += 1
            strict = bool(config.get("scheduler", {}).get("strict_evidence", False))
            for cand in candidates:
                if not isinstance(cand, dict):
                    continue
                ev, _ = _check_candidate(store, art, cand, doc, strict)
                if ev is None:
                    blocked += 1
                    continue
                dsl = hook_validate_dsl(checker, cand)
                if not dsl.ok:
                    if dsl.error_code == "E_UNKNOWN_OP":
                        for uop in dsl.unknown_operators:
                            store.record_operator_gap(
                                operator_name=uop["operator_name"],
                                suggested_signature=uop["suggested_signature"],
                                article_id=aid, work_id=art["work_id"],
                                factor_name=str(cand.get("name_en") or cand.get("name_cn") or ""),
                                formula_expr=str(cand.get("formula_expr", "")),
                                page_ref=f"P{cand.get('definition_page', '?')}",
                                required_fields=uop.get("required_fields", []),
                                notes=dsl.reason,
                            )
                            gaps += 1
                    store.record_blocked(
                        article_id=aid, work_id=art["work_id"],
                        factor_name=str(cand.get("name_en") or cand.get("name_cn") or ""),
                        error_code=dsl.error_code, reason=dsl.reason,
                        raw_expr=str(cand.get("formula_expr", "")), payload=cand,
                    )
                    blocked += 1
                    continue
                meta, ir, schema_err = normalize_to_company_meta(cand, art, dsl, ev)
                if schema_err or meta is None or ir is None:
                    store.record_blocked(
                        article_id=aid, work_id=art["work_id"],
                        factor_name=str(cand.get("name_en") or cand.get("name_cn") or ""),
                        error_code="E_SCHEMA", reason=schema_err,
                        raw_expr=dsl.canonical_expr, payload=cand,
                    )
                    blocked += 1
                    continue
                inserted, dup_blocked = _persist_factor_with_dedup(
                    store=store,
                    deduplicator=deduplicator,
                    commit_lock=None,
                    article_id=aid,
                    work_id=art["work_id"],
                    meta=meta,
                    ir=ir,
                    cand=cand,
                    evidence_verified=ev.verified,
                )
                if dup_blocked:
                    blocked += 1
                elif inserted:
                    accepted += 1
            store.update_article_status(aid, "DONE", sha256=doc.sha256, page_count=doc.page_count)
            committed_docs += 1

        exported = hook_export_outputs(store, args.output)
        res = {
            "committed_docs": committed_docs,
            "factors_accepted": accepted,
            "records_blocked": blocked,
            "operator_gaps_found": gaps,
            "exported": {k: str(v) for k, v in exported.items()},
        }
        if args.with_report:
            from .report_gen import generate_all_reports

            res["reports"] = {k: str(v) for k, v in generate_all_reports(store, args.output).items()}
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    return 0


if __name__ == "__main__":
    raise SystemExit(main())

