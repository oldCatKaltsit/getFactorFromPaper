"""SQLite persistent state queue, factor deduplication store, and AI telemetry log."""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import threading
import time
import unicodedata
from contextlib import contextmanager
from datetime import datetime, timezone
from difflib import SequenceMatcher
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterator

from .source_policy import (
    SOURCE_TYPE_WEIGHTS, article_fields, compute_factor_grade, compute_region_quota, is_cn_china_arxiv,
)

try:
    from .article_filter import normalize_title_for_dedup
except ImportError:
    def normalize_title_for_dedup(title: str) -> str:
        title = unicodedata.normalize("NFKC", title).casefold()
        return "".join(ch for ch in title if ch.isalnum())


try:
    from .article_filter import is_abstract_only_record
except ImportError:
    def is_abstract_only_record(*, local_path: str, source_kind: str) -> bool:
        path = Path(local_path)
        return not path.is_file() or path.name.lower().endswith("_abstract.txt")


@lru_cache(maxsize=16384)
def _title_key(title: str) -> tuple[str, list[str]]:
    normalized = normalize_title_for_dedup(title)
    return normalized, re.findall(r"\d+", unicodedata.normalize("NFKC", title))


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def sha256_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


SCHEMA_SQL = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;
PRAGMA busy_timeout=15000;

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


_MIGRATE_LOCK = threading.Lock()
_MIGRATED_CN_ARXIV_DBS: set[str] = set()


class StateStore:
    """Thread-safe SQLite store with persistent WAL connection for 50-way concurrency."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.academic_weight = 1.0
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.db_path, timeout=30.0, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(SCHEMA_SQL)
            with self._conn:
                self._conn.execute("BEGIN IMMEDIATE")
                self._migrate_policy(self._conn)
            columns = {row[1] for row in self._conn.execute("PRAGMA table_info(telemetry)")}
            if "usage_source" not in columns:
                self._conn.execute("ALTER TABLE telemetry ADD COLUMN usage_source TEXT NOT NULL DEFAULT 'legacy'")
                self._conn.execute("UPDATE telemetry SET usage_source='legacy_estimate' WHERE model='dsh-headless-estimate'")
            if "session_id" not in columns:
                self._conn.execute("ALTER TABLE telemetry ADD COLUMN session_id TEXT NOT NULL DEFAULT ''")
            self._conn.execute("PRAGMA temp_store=MEMORY;")
            self._conn.commit()

    def _migrate_policy(self, conn):
        additions = {
            "articles": {"region": "TEXT NOT NULL DEFAULT 'overseas'",
                         "source_type": "TEXT NOT NULL DEFAULT 'academic_paper'",
                         "priority_weight": "REAL NOT NULL DEFAULT 1.0"},
            "factors": {"status_color": "TEXT NOT NULL DEFAULT 'yellow'",
                        "color_reason": "TEXT NOT NULL DEFAULT ''",
                        "team_impact_score": "REAL NOT NULL DEFAULT 5.0",
                        "color_manual": "INTEGER NOT NULL DEFAULT 0",
                        "ast_hash": "TEXT NOT NULL DEFAULT ''",
                        "fingerprint_blob": "BLOB DEFAULT NULL",
                        "dedup_meta_json": "TEXT NOT NULL DEFAULT '{}'"},
        }
        for table, fields in additions.items():
            columns = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
            for name, definition in fields.items():
                if name not in columns:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_factors_ast_hash ON factors(ast_hash)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_factors_article ON factors(article_id)")
        db_key = "" if str(self.db_path) == ":memory:" else str(self.db_path.resolve())
        should_reclassify = True
        if db_key:
            with _MIGRATE_LOCK:
                should_reclassify = db_key not in _MIGRATED_CN_ARXIV_DBS
        if should_reclassify:
            self.reclassify_cn_arxiv_articles(self.db_path.parent / ".cache")
            if db_key:
                with _MIGRATE_LOCK:
                    _MIGRATED_CN_ARXIV_DBS.add(db_key)
        rows = conn.execute("""SELECT article_id, source_kind, title, institution, url, authors
            FROM articles WHERE region='' OR source_type='' OR
            (region='overseas' AND source_type='academic_paper' AND priority_weight=1.0)""").fetchall()
        for row in rows:
            fields = article_fields(*tuple(row)[1:])
            conn.execute("""UPDATE articles SET region=:region, source_type=:source_type,
                priority_weight=:priority_weight WHERE article_id=:article_id""",
                dict(fields, article_id=row[0]))
        rows = conn.execute("""SELECT f.factor_id, f.frequency, f.evidence_verified, f.meta_json,
            a.region, a.source_type FROM factors f LEFT JOIN articles a USING(article_id)
            WHERE f.color_reason='' AND f.color_manual=0""").fetchall()
        for row in rows:
            meta = self._json_dict(row["meta_json"])
            meta["frequency"] = row["frequency"]
            grade = compute_factor_grade(meta, evidence_verified=bool(row["evidence_verified"]),
                                         article_region=row["region"], article_source_type=row["source_type"])
            conn.execute("""UPDATE factors SET status_color=:status_color, color_reason=:color_reason,
                team_impact_score=:team_impact_score WHERE factor_id=:factor_id""",
                dict(grade, factor_id=row["factor_id"]))

    def reclassify_cn_arxiv_articles(self, cache_dir: Path | None = None) -> dict[str, int]:
        cache_dir = cache_dir or self.db_path.parent / ".cache"
        counts = dict(articles_updated=0, factors_updated=0)
        with self.transaction() as conn:
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute("""SELECT article_id, source_kind, title, institution, url, authors,
                sha256, local_path FROM articles
                WHERE source_kind IN ('arxiv','cn_arxiv') AND region != 'cn'""").fetchall()
            for row in rows:
                excerpt = ""
                paths = []
                if row["sha256"] and Path(row["sha256"]).name == row["sha256"]:
                    paths.append(cache_dir / (row["sha256"] + ".txt"))
                local = Path(row["local_path"] or "")
                if local.suffix.lower() == ".txt":
                    paths.append(local)
                for path in paths:
                    try:
                        with path.open(encoding="utf-8", errors="replace") as file:
                            excerpt = file.read(3500)
                        break
                    except OSError:
                        continue
                if row["source_kind"] != "cn_arxiv" and not is_cn_china_arxiv(
                    row["title"], row["institution"], excerpt, row["authors"]
                ):
                    continue
                fields = article_fields("cn_arxiv", row["title"], row["institution"], row["url"], row["authors"])
                conn.execute("""UPDATE articles SET region='cn', source_type='cn_academic',
                    priority_weight=? WHERE article_id=?""", (fields["priority_weight"], row["article_id"]))
                counts["articles_updated"] += 1
                factors = conn.execute("""SELECT factor_id, frequency, evidence_verified, color_manual,
                    meta_json, ir_json FROM factors WHERE article_id=?""", (row["article_id"],)).fetchall()
                for factor in factors:
                    ir = self._json_dict(factor["ir_json"])
                    ir.update(article_region="cn", article_source_type="cn_academic")
                    if not factor["color_manual"]:
                        data = dict(ir)
                        data.pop("team_impact_score", None)
                        data.update(self._json_dict(factor["meta_json"]))
                        data["frequency"] = factor["frequency"]
                        grade = compute_factor_grade(data, evidence_verified=bool(factor["evidence_verified"]),
                                                     article_region="cn", article_source_type="cn_academic")
                        ir.update(grade)
                        conn.execute("""UPDATE factors SET status_color=:status_color, color_reason=:color_reason,
                            team_impact_score=:team_impact_score WHERE factor_id=:factor_id""",
                            dict(grade, factor_id=factor["factor_id"]))
                    conn.execute("UPDATE factors SET ir_json=? WHERE factor_id=?",
                                 (json.dumps(ir, ensure_ascii=False), factor["factor_id"]))
                    counts["factors_updated"] += 1
        return counts

    @staticmethod
    def _json_dict(raw):
        try:
            data = json.loads(raw)
            return data if isinstance(data, dict) else {}
        except (ValueError, TypeError):
            return {}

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
            if self._conn.in_transaction:
                yield self._conn
                return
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

    def needs_fulltext_upgrade(self, article_id: str) -> bool:
        """Return True if article is absent or currently UNVERIFIED (eligible for full-text upgrade)."""
        with self.transaction() as conn:
            row = conn.execute(
                "SELECT status FROM articles WHERE article_id = ?", (article_id,)
            ).fetchone()
            return row is None or row["status"] == "UNVERIFIED"

    def find_near_duplicate_article(
        self, title: str, *, threshold: float = 0.95, exclude_same_source_prefix: str = ""
    ) -> str | None:
        normalized, digits = _title_key(title)
        if len(normalized) < 12:
            return None
        matcher = SequenceMatcher(None, "", normalized, autojunk=False)
        with self.transaction() as conn:
            rows = conn.execute("SELECT article_id, title FROM articles ORDER BY rowid DESC")
            for row in rows:
                aid = row["article_id"]
                if exclude_same_source_prefix and aid.startswith(exclude_same_source_prefix):
                    continue
                candidate, numbers = _title_key(row["title"])
                if len(candidate) < 12 or numbers != digits:
                    continue
                matcher.set_seq1(candidate)
                if matcher.real_quick_ratio() < threshold or matcher.quick_ratio() < threshold:
                    continue
                if matcher.ratio() >= threshold:
                    return aid
        return None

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
        region: str = "",
        source_type: str = "",
        priority_weight: float | None = None,
        dedup_by_title: bool = True,
    ) -> bool:
        """Insert article if new (or sha256 unseen). Returns True if newly added."""
        now = utc_now()
        with self.transaction() as conn:
            if not region or not source_type or priority_weight is None:
                fields = article_fields(source_kind, title, institution, url, authors)
                region = region or fields["region"]
                source_type = source_type or fields["source_type"]
                if priority_weight is None:
                    priority_weight = fields["priority_weight"]
            if source_type in ("academic_paper", "conference"):
                priority_weight = max(0.1, round(priority_weight * self.academic_weight, 4))
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")
            if sha256:
                dup = conn.execute(
                    "SELECT article_id FROM articles WHERE sha256 = ? AND status = 'DONE'",
                    (sha256,),
                ).fetchone()
                if dup and dup["article_id"] != article_id:
                    return False
            lookup = "SELECT local_path, sha256, page_count, status FROM articles WHERE article_id = ?"
            exists = conn.execute(lookup, (article_id,)).fetchone()
            duplicate_id = None
            if not exists and dedup_by_title and len(title.strip()) >= 10:
                same_src_prefix = ""
                if article_id.startswith("arxiv_") or article_id.startswith("eastmoney_AP"):
                    same_src_prefix = article_id.split("_", 1)[0] + "_"
                duplicate_id = self.find_near_duplicate_article(
                    title, exclude_same_source_prefix=same_src_prefix
                )
                if duplicate_id:
                    exists = conn.execute(lookup, (duplicate_id,)).fetchone()
            if exists:
                if exists["status"] == "UNVERIFIED" and status == "READY" and local_path:
                    if not is_abstract_only_record(local_path=local_path, source_kind=source_kind):
                        self.update_article_status(
                            duplicate_id or article_id, "READY", local_path=local_path,
                            sha256=sha256, page_count=page_count,
                        )
                        return False
                if duplicate_id:
                    return False
                if ((local_path and local_path != exists["local_path"])
                        or (sha256 and sha256 != exists["sha256"])
                        or (page_count > 0 and page_count != exists["page_count"])):
                    conn.execute(
                        """UPDATE articles
                           SET local_path = COALESCE(NULLIF(?, ''), local_path),
                               sha256 = COALESCE(NULLIF(?, ''), sha256),
                               page_count = CASE WHEN ? > 0 THEN ? ELSE page_count END,
                               updated_at = CASE WHEN status IN ('PENDING','READY') THEN ? ELSE updated_at END
                           WHERE article_id = ?""",
                        (local_path, sha256, page_count, page_count, now, article_id),
                    )
                return False
            conn.execute(
                """INSERT INTO articles(
                    article_id, work_id, source_kind, title, authors, institution,
                    published, url, local_path, sha256, page_count, status,
                    created_at, updated_at, region, source_type, priority_weight
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    article_id, work_id, source_kind, title, authors, institution,
                    published, url, local_path, sha256, page_count, status, now, now, region, source_type, priority_weight,
                ),
            )
            return True

    def mark_article_unverified(
        self, article_id: str, reason: str = "无本地全文，标记为 UNVERIFIED"
    ) -> None:
        self.update_article_status(article_id, "UNVERIFIED", error_msg=reason)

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

    def fetch_pending_articles(self, limit: int = 100, include_failed: bool = False, retry_limit: int = 3,
                               domestic_ratio: float | None = None) -> list[dict[str, Any]]:
        statuses = ("PENDING", "READY", "FAILED") if include_failed else ("PENDING", "READY")
        placeholders = ",".join("?" for _ in statuses)
        with self.transaction() as conn:
            query = f"""SELECT * FROM articles WHERE status IN ({placeholders})
                AND (status != 'FAILED' OR retry_count <= ?)"""
            order = " ORDER BY priority_weight DESC, updated_at ASC, article_id ASC LIMIT ?"
            args = (*statuses, retry_limit)
            if domestic_ratio is None:
                return [dict(row) for row in conn.execute(query + order, (*args, limit))]
            cn, overseas = compute_region_quota(limit, domestic_ratio)
            pools = []
            for region in ("cn", "overseas"):
                rows = conn.execute(query + " AND region=?" + order, (*args, region, limit))
                pools.append([dict(row) for row in rows])
            local, foreign = pools
            take = max(cn, limit - len(foreign))
            selected = local[:take] + foreign[:max(overseas, limit - len(local))]
            return sorted(selected, key=lambda r: (-r["priority_weight"], r["updated_at"], r["article_id"]))

    def reset_stale_processing(self) -> int:
        with self.transaction() as conn:
            return conn.execute("UPDATE articles SET status='READY', updated_at=? WHERE status='PROCESSING'",
                                (utc_now(),)).rowcount

    def claim_pending_articles(self, limit: int = 1, include_failed: bool = False, retry_limit: int = 3,
                               domestic_ratio: float | None = None) -> list[dict[str, Any]]:
        if limit <= 0:
            return []
        with self.transaction() as conn:
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")
            rows = self.fetch_pending_articles(limit, include_failed, retry_limit, domestic_ratio)
            now = utc_now()
            for row in rows:
                row.update(status="PROCESSING", updated_at=now)
            conn.executemany("""UPDATE articles SET status='PROCESSING', updated_at=:updated_at
                WHERE article_id=:article_id""", rows)
            return rows

    def insert_factor_ex(
        self,
        *,
        factor_id: str,
        canonical_hash: str,
        article_id: str,
        work_id: str,
        meta: dict[str, Any],
        ir: dict[str, Any],
        evidence_verified: bool,
        status_color: str = "",
        color_reason: str = "",
        team_impact_score: float | None = None,
        ast_hash: str = "",
        fingerprint_blob: bytes | None = None,
        dedup_meta: dict[str, Any] | None = None,
        enforce_unique_ast_hash: bool = False,
    ) -> tuple[bool, str, str]:
        """Insert verified factor and return ``(inserted, actual_factor_id, conflict_factor_id)``."""
        now = utc_now()
        with self.transaction() as conn:
            dup = conn.execute(
                "SELECT factor_id FROM factors WHERE canonical_hash = ?",
                (canonical_hash,),
            ).fetchone()
            if dup:
                return False, "", str(dup["factor_id"])
            if enforce_unique_ast_hash and ast_hash:
                ast_dup = conn.execute(
                    "SELECT factor_id FROM factors WHERE ast_hash = ?",
                    (ast_hash,),
                ).fetchone()
                if ast_dup:
                    return False, "", str(ast_dup["factor_id"])
            # Ensure unique factor_id if slug collides across articles
            fid = factor_id
            suffix = 2
            while conn.execute("SELECT 1 FROM factors WHERE factor_id = ?", (fid,)).fetchone():
                fid = f"{factor_id}_v{suffix}"
                suffix += 1
            meta = dict(meta, factor_id=fid)
            ir = dict(ir, factor_id=fid)
            source = conn.execute("SELECT region, source_type FROM articles WHERE article_id=?",
                                  (article_id,)).fetchone()
            region, category = source or ("overseas", "academic_paper")
            data = {**meta, **ir}
            if team_impact_score is not None:
                data["team_impact_score"] = team_impact_score
            grade = compute_factor_grade(data, evidence_verified=evidence_verified,
                                         article_region=region, article_source_type=category)
            if status_color in ("green", "yellow", "red"):
                grade["status_color"] = status_color
            if color_reason:
                grade["color_reason"] = color_reason
            ir.update(grade, article_region=region, article_source_type=category)
            dedup_json = json.dumps(dedup_meta or {}, ensure_ascii=False)
            conn.execute(
                """INSERT INTO factors(
                    factor_id, canonical_hash, article_id, work_id,
                    name_cn, name_en, category, subcategory, frequency,
                    formula_expr, trust_tier, evidence_verified,
                    meta_json, ir_json, created_at, status_color, color_reason, team_impact_score,
                    ast_hash, fingerprint_blob, dedup_meta_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    fid, canonical_hash, article_id, work_id,
                    meta["name_cn"], meta["name_en"], meta["category"],
                    meta["subcategory"], meta["frequency"], meta["formula_expr"],
                    meta["trust_tier"], 1 if evidence_verified else 0,
                    json.dumps(meta, ensure_ascii=False),
                    json.dumps(ir, ensure_ascii=False), now,
                    grade["status_color"], grade["color_reason"], grade["team_impact_score"],
                    ast_hash or "",
                    sqlite3.Binary(fingerprint_blob) if fingerprint_blob is not None else None,
                    dedup_json,
                ),
            )
            return True, fid, ""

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
        status_color: str = "",
        color_reason: str = "",
        team_impact_score: float | None = None,
        ast_hash: str = "",
        fingerprint_blob: bytes | None = None,
        dedup_meta: dict[str, Any] | None = None,
        enforce_unique_ast_hash: bool = False,
    ) -> bool:
        """Insert verified factor; returns False if canonical formula (or ast_hash) already exists."""
        inserted, _, _ = self.insert_factor_ex(
            factor_id=factor_id,
            canonical_hash=canonical_hash,
            article_id=article_id,
            work_id=work_id,
            meta=meta,
            ir=ir,
            evidence_verified=evidence_verified,
            status_color=status_color,
            color_reason=color_reason,
            team_impact_score=team_impact_score,
            ast_hash=ast_hash,
            fingerprint_blob=fingerprint_blob,
            dedup_meta=dedup_meta,
            enforce_unique_ast_hash=enforce_unique_ast_hash,
        )
        return inserted

    def list_factor_dedup_records(self) -> list[dict[str, Any]]:
        """Lightweight query used to warm up L0/L1 deduplication indexes on startup."""
        with self.transaction() as conn:
            rows = conn.execute(
                """SELECT factor_id, formula_expr, frequency, ast_hash,
                          fingerprint_blob, dedup_meta_json
                   FROM factors ORDER BY created_at ASC"""
            ).fetchall()
            return [dict(r) for r in rows]

    def update_factor_color(self, factor_id: str, status_color: str, color_reason: str = "",
                            manual: bool = True) -> bool:
        if status_color not in ("green", "yellow", "red"):
            return False
        with self.transaction() as conn:
            return conn.execute("""UPDATE factors SET status_color=?, color_reason=?, color_manual=?
                WHERE factor_id=?""", (status_color, color_reason, int(manual), factor_id)).rowcount > 0

    def factor_color_counts(self) -> dict[str, int]:
        counts = dict(green=0, yellow=0, red=0)
        with self.transaction() as conn:
            counts.update(conn.execute("SELECT status_color, COUNT(*) FROM factors GROUP BY status_color"))
        return counts

    def region_stats(self) -> dict[str, Any]:
        stats = {key: dict(cn=0, overseas=0) for key in ("all", "done", "pending", "today")}
        types = dict.fromkeys(SOURCE_TYPE_WEIGHTS, 0)
        kinds: dict[str, int] = {}
        today_kinds: dict[str, int] = {}
        with self.transaction() as conn:
            for region, status, category, kind, count in conn.execute("""
                    SELECT region,status,source_type,source_kind,COUNT(*) FROM articles
                    GROUP BY region,status,source_type,source_kind"""):
                r_key = "cn" if region == "cn" else "overseas"
                stats["all"][r_key] += count
                if status == "DONE":
                    stats["done"][r_key] += count
                elif status in ("PENDING", "READY"):
                    stats["pending"][r_key] += count
                types[category] = types.get(category, 0) + count
                kinds[kind] = kinds.get(kind, 0) + count
            for region, kind, count in conn.execute("""
                    SELECT region,source_kind,COUNT(*) FROM articles
                    WHERE date(created_at,'localtime')=date('now','localtime')
                    GROUP BY region,source_kind"""):
                r_key = "cn" if region == "cn" else "overseas"
                stats["today"][r_key] += count
                today_kinds[kind] = today_kinds.get(kind, 0) + count
        for group in stats.values():
            total = group["cn"] + group["overseas"]
            group["total"] = total
            for region in ("cn", "overseas"):
                group[region + "_pct"] = round(100 * group[region] / total, 1) if total else 0.0
        return dict(stats, by_source_type=types, by_source_kind=kinds, today_by_source_kind=today_kinds)

    def yield_stats(self) -> dict[str, Any]:
        def empty():
            return {region: dict(articles_done=0, articles_failed=0, articles_skipped=0, factors_count=0)
                    for region in ("cn", "overseas", "all")}

        totals, today, recent = empty(), empty(), empty()
        with self.transaction() as conn:
            rows = conn.execute("""
                WITH events(region, metric, ts) AS (
                    SELECT region, CASE status WHEN 'DONE' THEN 'articles_done'
                        WHEN 'FAILED' THEN 'articles_failed' ELSE 'articles_skipped' END, updated_at
                    FROM articles WHERE status IN ('DONE','FAILED','SKIPPED','SKIPPED_LOW_SIGNAL')
                    UNION ALL
                    SELECT a.region, 'factors_count', f.created_at FROM factors f
                    JOIN articles a USING(article_id)
                )
                SELECT region, metric, count(*),
                    sum(date(ts,'localtime')=date('now','localtime')),
                    sum(julianday(ts) >= julianday('now','-30 minutes'))
                FROM events GROUP BY region, metric""").fetchall()
        for region, metric, total, day, last in rows:
            for stats, count in ((totals, total), (today, day), (recent, last)):
                stats[region][metric] += count or 0
                stats["all"][metric] += count or 0
        for stats in (totals, today, recent):
            for values in stats.values():
                done, failed = values["articles_done"], values["articles_failed"]
                values["factors_per_article"] = values["factors_count"] / max(1, done)
                values["fail_rate"] = failed / max(1, done + failed)
        window = dict(recent_fail_rate=recent["all"]["fail_rate"])
        for region in ("cn", "overseas"):
            values = recent[region]
            window[region + "_factors"] = values["factors_count"]
            window[region + "_factors_per_min"] = values["factors_count"] / 30
            window[region + "_done"] = values["articles_done"]
            window[region + "_failed"] = values["articles_failed"]
        return dict(totals, today=today, recent_30m=window)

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
            rows = conn.execute("""SELECT f.*, a.region AS article_region, a.source_type AS article_source_type
                FROM factors f LEFT JOIN articles a USING(article_id) ORDER BY f.created_at ASC""").fetchall()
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
