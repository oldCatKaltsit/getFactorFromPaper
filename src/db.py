"""SQLite persistent state queue, factor deduplication store, and AI telemetry log."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def sha256_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


SCHEMA_SQL = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;
PRAGMA busy_timeout=30000;

CREATE TABLE IF NOT EXISTS articles (
    article_id TEXT PRIMARY KEY,
    work_id TEXT NOT NULL,
    source_kind TEXT NOT NULL,          -- arxiv | catalog | inbox | web
    title TEXT NOT NULL,
    authors TEXT DEFAULT '',
    institution TEXT DEFAULT '',
    published TEXT DEFAULT '',
    url TEXT DEFAULT '',
    local_path TEXT DEFAULT '',
    sha256 TEXT DEFAULT '',
    page_count INTEGER DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'PENDING',  -- PENDING | READY | EXTRACTED | DONE | OCR_NEEDED | FAILED | SKIPPED
    error_msg TEXT DEFAULT '',
    retry_count INTEGER DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_articles_status ON articles(status);
CREATE INDEX IF NOT EXISTS idx_articles_sha ON articles(sha256);

CREATE TABLE IF NOT EXISTS factors (
    factor_id TEXT PRIMARY KEY,
    canonical_hash TEXT NOT NULL,
    article_id TEXT NOT NULL,
    work_id TEXT NOT NULL,
    name_cn TEXT NOT NULL,
    name_en TEXT NOT NULL,
    category TEXT NOT NULL,
    subcategory TEXT NOT NULL,
    frequency TEXT NOT NULL,
    formula_expr TEXT NOT NULL,
    trust_tier TEXT NOT NULL DEFAULT 'C',
    evidence_verified INTEGER NOT NULL DEFAULT 0,
    meta_json TEXT NOT NULL,
    ir_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY(article_id) REFERENCES articles(article_id)
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_factors_canonical ON factors(canonical_hash);

CREATE TABLE IF NOT EXISTS blocked_records (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    article_id TEXT NOT NULL,
    work_id TEXT NOT NULL,
    factor_name TEXT DEFAULT '',
    error_code TEXT NOT NULL,
    reason TEXT NOT NULL,
    raw_expr TEXT DEFAULT '',
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS operator_gaps (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    operator_name TEXT NOT NULL,
    suggested_signature TEXT DEFAULT '',
    article_id TEXT NOT NULL,
    work_id TEXT NOT NULL,
    factor_name TEXT DEFAULT '',
    formula_expr TEXT DEFAULT '',
    page_ref TEXT DEFAULT '',
    required_fields TEXT DEFAULT '',
    notes TEXT DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_op_gaps_name ON operator_gaps(operator_name);

CREATE TABLE IF NOT EXISTS telemetry (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    worker_id TEXT NOT NULL,
    article_id TEXT NOT NULL,
    stage TEXT NOT NULL,                -- extract | repair
    model TEXT NOT NULL,
    prompt_tokens INTEGER NOT NULL DEFAULT 0,
    cached_tokens INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    total_tokens INTEGER NOT NULL DEFAULT 0,
    cost_rmb REAL NOT NULL DEFAULT 0.0,
    latency_ms REAL NOT NULL DEFAULT 0.0,
    status TEXT NOT NULL,               -- ok | error | timeout | rate_limited
    error_msg TEXT DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_telemetry_run ON telemetry(run_id);

CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    mode TEXT NOT NULL,                 -- batch | daemon | benchmark | mock
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    max_workers INTEGER NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT DEFAULT '',
    wall_seconds REAL DEFAULT 0.0,
    articles_attempted INTEGER DEFAULT 0,
    articles_done INTEGER DEFAULT 0,
    factors_accepted INTEGER DEFAULT 0,
    records_blocked INTEGER DEFAULT 0,
    operator_gaps_found INTEGER DEFAULT 0,
    total_tokens INTEGER DEFAULT 0,
    total_cost_rmb REAL DEFAULT 0.0,
    budget_tripped INTEGER DEFAULT 0,
    notes TEXT DEFAULT ''
);
"""


class StateStore:
    """Thread-safe SQLite store with persistent WAL connection for 50-way concurrency."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(self.db_path, timeout=30.0, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(SCHEMA_SQL)
            columns = {row[1] for row in self._conn.execute("PRAGMA table_info(telemetry)")}
            if "usage_source" not in columns:
                self._conn.execute("ALTER TABLE telemetry ADD COLUMN usage_source TEXT NOT NULL DEFAULT 'legacy'")
                self._conn.execute("UPDATE telemetry SET usage_source='legacy_estimate' WHERE model='dsh-headless-estimate'")
            if "session_id" not in columns:
                self._conn.execute("ALTER TABLE telemetry ADD COLUMN session_id TEXT NOT NULL DEFAULT ''")
            self._conn.execute("PRAGMA temp_store=MEMORY;")
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except Exception:
                pass

    def __enter__(self) -> "StateStore":
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            try:
                yield self._conn
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    def has_article(self, article_id: str) -> bool:
        with self.transaction() as conn:
            return conn.execute(
                "SELECT 1 FROM articles WHERE article_id = ?", (article_id,)
            ).fetchone() is not None

    def upsert_article(
        self,
        article_id: str,
        work_id: str,
        source_kind: str,
        title: str,
        *,
        authors: str = "",
        institution: str = "",
        published: str = "",
        url: str = "",
        local_path: str = "",
        sha256: str = "",
        page_count: int = 0,
        status: str = "PENDING",
    ) -> bool:
        """Insert article if new (or sha256 unseen). Returns True if newly added."""
        now = utc_now()
        with self.transaction() as conn:
            if sha256:
                dup = conn.execute(
                    "SELECT article_id FROM articles WHERE sha256 = ? AND status = 'DONE'",
                    (sha256,),
                ).fetchone()
                if dup and dup["article_id"] != article_id:
                    return False
            exists = conn.execute(
                "SELECT article_id, status FROM articles WHERE article_id = ?",
                (article_id,),
            ).fetchone()
            if exists:
                if local_path or sha256:
                    conn.execute(
                        """UPDATE articles
                           SET local_path = COALESCE(NULLIF(?, ''), local_path),
                               sha256 = COALESCE(NULLIF(?, ''), sha256),
                               page_count = CASE WHEN ? > 0 THEN ? ELSE page_count END,
                               updated_at = ?
                           WHERE article_id = ?""",
                        (local_path, sha256, page_count, page_count, now, article_id),
                    )
                return False
            conn.execute(
                """INSERT INTO articles(
                    article_id, work_id, source_kind, title, authors, institution,
                    published, url, local_path, sha256, page_count, status,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    article_id, work_id, source_kind, title, authors, institution,
                    published, url, local_path, sha256, page_count, status, now, now,
                ),
            )
            return True

    def update_article_status(
        self,
        article_id: str,
        status: str,
        *,
        error_msg: str = "",
        sha256: str = "",
        local_path: str = "",
        page_count: int = 0,
        inc_retry: bool = False,
    ) -> None:
        now = utc_now()
        with self.transaction() as conn:
            conn.execute(
                """UPDATE articles
                   SET status = ?,
                       error_msg = ?,
                       sha256 = COALESCE(NULLIF(?, ''), sha256),
                       local_path = COALESCE(NULLIF(?, ''), local_path),
                       page_count = CASE WHEN ? > 0 THEN ? ELSE page_count END,
                       retry_count = retry_count + ?,
                       updated_at = ?
                   WHERE article_id = ?""",
                (
                    status, error_msg, sha256, local_path,
                    page_count, page_count, 1 if inc_retry else 0, now, article_id,
                ),
            )

    def fetch_pending_articles(self, limit: int = 100, include_failed: bool = False, retry_limit: int = 3) -> list[dict[str, Any]]:
        statuses = ("PENDING", "READY", "FAILED") if include_failed else ("PENDING", "READY")
        placeholders = ",".join("?" for _ in statuses)
        with self.transaction() as conn:
            rows = conn.execute(
                f"SELECT * FROM articles WHERE status IN ({placeholders}) AND (status != 'FAILED' OR retry_count <= ?) ORDER BY updated_at, article_id LIMIT ?",
                (*statuses, retry_limit, limit),
            ).fetchall()
            return [dict(r) for r in rows]

    def insert_factor(
        self,
        *,
        factor_id: str,
        canonical_hash: str,
        article_id: str,
        work_id: str,
        meta: dict[str, Any],
        ir: dict[str, Any],
        evidence_verified: bool,
    ) -> bool:
        """Insert verified factor; returns False if canonical formula already exists."""
        now = utc_now()
        with self.transaction() as conn:
            dup = conn.execute(
                "SELECT factor_id FROM factors WHERE canonical_hash = ?",
                (canonical_hash,),
            ).fetchone()
            if dup:
                return False
            # Ensure unique factor_id if slug collides across articles
            fid = factor_id
            suffix = 2
            while conn.execute("SELECT 1 FROM factors WHERE factor_id = ?", (fid,)).fetchone():
                fid = f"{factor_id}_v{suffix}"
                suffix += 1
            meta = dict(meta, factor_id=fid)
            ir = dict(ir, factor_id=fid)
            conn.execute(
                """INSERT INTO factors(
                    factor_id, canonical_hash, article_id, work_id,
                    name_cn, name_en, category, subcategory, frequency,
                    formula_expr, trust_tier, evidence_verified,
                    meta_json, ir_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    fid, canonical_hash, article_id, work_id,
                    meta["name_cn"], meta["name_en"], meta["category"],
                    meta["subcategory"], meta["frequency"], meta["formula_expr"],
                    meta["trust_tier"], 1 if evidence_verified else 0,
                    json.dumps(meta, ensure_ascii=False),
                    json.dumps(ir, ensure_ascii=False),
                    now,
                ),
            )
            return True

    def record_blocked(
        self,
        *,
        article_id: str,
        work_id: str,
        factor_name: str,
        error_code: str,
        reason: str,
        raw_expr: str,
        payload: dict[str, Any],
    ) -> None:
        with self.transaction() as conn:
            conn.execute(
                """INSERT INTO blocked_records(
                    article_id, work_id, factor_name, error_code, reason,
                    raw_expr, payload_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    article_id, work_id, factor_name, error_code, reason,
                    raw_expr, json.dumps(payload, ensure_ascii=False), utc_now(),
                ),
            )

    def record_operator_gap(
        self,
        *,
        operator_name: str,
        suggested_signature: str,
        article_id: str,
        work_id: str,
        factor_name: str,
        formula_expr: str,
        page_ref: str,
        required_fields: list[str],
        notes: str,
    ) -> None:
        with self.transaction() as conn:
            conn.execute(
                """INSERT INTO operator_gaps(
                    operator_name, suggested_signature, article_id, work_id,
                    factor_name, formula_expr, page_ref, required_fields,
                    notes, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    operator_name, suggested_signature, article_id, work_id,
                    factor_name, formula_expr, page_ref,
                    ",".join(sorted(set(required_fields))), notes, utc_now(),
                ),
            )

    def record_telemetry(
        self,
        *,
        run_id: str,
        worker_id: str,
        article_id: str,
        stage: str,
        model: str,
        prompt_tokens: int,
        cached_tokens: int,
        completion_tokens: int,
        cost_rmb: float,
        latency_ms: float,
        status: str,
        error_msg: str = "",
        usage_source: str = "api",
        session_id: str = "",
    ) -> None:
        total = prompt_tokens + completion_tokens
        with self.transaction() as conn:
            conn.execute(
                """INSERT INTO telemetry(
                    run_id, worker_id, article_id, stage, model,
                    prompt_tokens, cached_tokens, completion_tokens, total_tokens,
                    cost_rmb, latency_ms, status, error_msg, created_at, usage_source, session_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    run_id, worker_id, article_id, stage, model,
                    prompt_tokens, cached_tokens, completion_tokens, total,
                    round(cost_rmb, 6), round(latency_ms, 2),
                    status, error_msg, utc_now(), usage_source, session_id,
                ),
            )

    def start_run(self, run_id: str, mode: str, provider: str, model: str, max_workers: int, notes: str = "") -> None:
        with self.transaction() as conn:
            conn.execute(
                """INSERT OR REPLACE INTO runs(
                    run_id, mode, provider, model, max_workers, started_at, notes
                ) VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (run_id, mode, provider, model, max_workers, utc_now(), notes),
            )

    def finish_run(self, run_id: str, stats: dict[str, Any]) -> None:
        with self.transaction() as conn:
            conn.execute(
                """UPDATE runs
                   SET finished_at = ?, wall_seconds = ?, articles_attempted = ?,
                       articles_done = ?, factors_accepted = ?, records_blocked = ?,
                       operator_gaps_found = ?, total_tokens = ?, total_cost_rmb = ?,
                       budget_tripped = ?
                   WHERE run_id = ?""",
                (
                    utc_now(),
                    round(stats.get("wall_seconds", 0.0), 3),
                    int(stats.get("articles_attempted", 0)),
                    int(stats.get("articles_done", 0)),
                    int(stats.get("factors_accepted", 0)),
                    int(stats.get("records_blocked", 0)),
                    int(stats.get("operator_gaps_found", 0)),
                    int(stats.get("total_tokens", 0)),
                    round(stats.get("total_cost_rmb", 0.0), 6),
                    1 if stats.get("budget_tripped") else 0,
                    run_id,
                ),
            )

    def get_total_spend(self, run_id: str | None = None) -> tuple[int, float]:
        with self.transaction() as conn:
            if run_id:
                row = conn.execute(
                    "SELECT COALESCE(SUM(total_tokens),0), COALESCE(SUM(cost_rmb),0.0) FROM telemetry WHERE run_id = ?",
                    (run_id,),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT COALESCE(SUM(total_tokens),0), COALESCE(SUM(cost_rmb),0.0) FROM telemetry"
                ).fetchone()
            return int(row[0]), float(row[1])

    def list_all_factors(self) -> list[dict[str, Any]]:
        with self.transaction() as conn:
            rows = conn.execute("SELECT * FROM factors ORDER BY created_at ASC").fetchall()
            return [dict(r) for r in rows]

    def list_all_blocked(self) -> list[dict[str, Any]]:
        with self.transaction() as conn:
            rows = conn.execute("SELECT * FROM blocked_records ORDER BY id ASC").fetchall()
            return [dict(r) for r in rows]

    def list_all_operator_gaps(self) -> list[dict[str, Any]]:
        with self.transaction() as conn:
            rows = conn.execute("SELECT * FROM operator_gaps ORDER BY id ASC").fetchall()
            return [dict(r) for r in rows]

    def list_telemetry(self, run_id: str | None = None) -> list[dict[str, Any]]:
        with self.transaction() as conn:
            if run_id:
                rows = conn.execute(
                    "SELECT * FROM telemetry WHERE run_id = ? ORDER BY id ASC", (run_id,)
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM telemetry ORDER BY id ASC").fetchall()
            return [dict(r) for r in rows]

    def list_runs(self) -> list[dict[str, Any]]:
        with self.transaction() as conn:
            rows = conn.execute("SELECT * FROM runs ORDER BY started_at ASC").fetchall()
            return [dict(r) for r in rows]

    def article_status_counts(self) -> dict[str, int]:
        with self.transaction() as conn:
            rows = conn.execute(
                "SELECT status, COUNT(*) AS cnt FROM articles GROUP BY status"
            ).fetchall()
            return {r["status"]: int(r["cnt"]) for r in rows}
