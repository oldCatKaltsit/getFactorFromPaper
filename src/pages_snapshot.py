"""Sanitized static snapshot exporter for GitHub Pages read-only dashboard.

Security boundaries:
- NEVER reads config.json, .env*, or API key environment variables.
- Opens state.sqlite read-only (never mutates production DB).
- Recursively redacts API keys, Bearer tokens, IP addresses, internal endpoints,
  and local Windows/POSIX filesystem paths.
- Fails closed via assert_no_sensitive_leaks() before writing any output file.
"""

from __future__ import annotations

import csv
import io
import ipaddress
import json
import math
import os
import re
import socket
import sqlite3
import subprocess
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from src.source_policy import classify_article_source

DEFAULT_REPO_URL = "https://github.com/oldCatKaltsit/getFactorFromPaper"
DEFAULT_PAGES_BRANCH = "gh-pages"
PROTECTED_CODE_BRANCHES = frozenset({"main", "master"})
PAGES_SYNC_PATHS = ("docs/data/snapshot.json", "docs/data/factors_meta.csv", "docs/.nojekyll")
VALID_COLORS = ("green", "yellow", "red")
VALID_REGIONS = ("cn", "overseas")

META_18_HEADERS = [
    "factor_id",
    "name_cn",
    "name_en",
    "category",
    "subcategory",
    "data_source",
    "frequency",
    "coverage",
    "history_start",
    "definition",
    "calc_logic",
    "formula_expr",
    "formula_latex",
    "logic_notes",
    "application",
    "cautions",
    "trust_tier",
    "trust_evidence",
]

CSV_EXTRA_HEADERS = [
    "status_color",
    "color_reason",
    "team_impact_score",
    "evidence_verified",
    "article_region",
    "article_source_type",
    "article_institution",
    "article_title",
    "article_url",
    "created_at",
]

_RE_SK_TOKEN = re.compile(r"(?i)(?<![A-Za-z0-9])sk-[A-Za-z0-9_-]{8,}\b")
_RE_GH_TOKEN = re.compile(
    r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9_]{16,}\b|\bgithub_pat_[A-Za-z0-9_]{20,}\b"
)
_RE_URL_USERINFO = re.compile(r"(https?://)([^/\s@:]+:[^/\s@]+@)", re.I)
_RE_BEARER = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._-]{12,}")
_RE_SECRET_KV = re.compile(
    r'(?i)"?\b(?:api[_-]?key|access[_-]?token|secret[_-]?key|password|auth[_-]?token|base_url)\b"?\s*[:=]\s*"?[^\s,\'";}\]]+"?'
)
_RE_INTERNAL_URL = re.compile(
    r"https?://(?:\d{1,3}(?:\.\d{1,3}){3}|localhost|\[[0-9a-fA-F:]+\])(?::\d+)?[^\s'\"<>)\]]*",
    re.I,
)
_RE_IPV4_CANDIDATE = re.compile(r"\b(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})\b")
_RE_WIN_PATH = re.compile(r"[A-Za-z]:\\[^\s'\"<>|]+")
_RE_WIN_SLASH_PATH = re.compile(
    r"(?i)[A-Za-z]:/(?:Users|Windows|agentWorkSpace|Program Files)[^\s'\"<>|]*"
)
_RE_UNIX_HOME_PATH = re.compile(r"(?:/Users/|/home/)[^\s'\"<>|]+")
_RE_PURE_NUM = re.compile(r"^-?\d+(?:\.\d+)?$")

_LEAK_RULES: list[tuple[str, re.Pattern[str]]] = [
    ("api_key_sk_token", re.compile(r"(?i)(?<![A-Za-z0-9])sk-[A-Za-z0-9_-]{12,}")),
    ("github_pat_token", _RE_GH_TOKEN),
    ("bearer_token", re.compile(r"(?i)Bearer\s+[A-Za-z0-9._-]{16,}")),
    ("company_internal_ip", re.compile(r"\b49\.235\.\d{1,3}\.\d{1,3}\b")),
    (
        "private_or_loopback_ip",
        re.compile(
            r"(?:^|[\s\"'=:(/])(?:10\.\d{1,3}\.\d{1,3}|192\.168\.\d{1,3}|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}|127\.\d{1,3}\.\d{1,3}|169\.254\.\d{1,3})\.\d{1,3}\b"
        ),
    ),
    (
        "windows_local_path",
        re.compile(r"(?i)[A-Za-z]:(?:\\+|/)(?:Users|agentWorkSpace|Windows|Program Files)(?:\\+|/)"),
    ),
    ("unix_home_path", re.compile(r"(?:/Users/|/home/)[^\s'\"<>|]+")),
    ("forbidden_config_key", re.compile(r'\\?"(?:api_key|base_url)\\?"\s*:')),
]


def _replace_ipv4(match: re.Match[str]) -> str:
    octets = [int(match.group(i)) for i in range(1, 5)]
    if all(0 <= o <= 255 for o in octets):
        return "[REDACTED_IP]"
    return match.group(0)


def sanitize_public_text(value: Any) -> str:
    """Redact API keys, internal URLs, IPv4 addresses, and local filesystem paths."""
    if value is None:
        return ""
    text = str(value)
    if not text:
        return ""
    text = _RE_SK_TOKEN.sub("[REDACTED]", text)
    text = _RE_GH_TOKEN.sub("[REDACTED]", text)
    text = _RE_URL_USERINFO.sub(r"\1[REDACTED]@", text)
    text = _RE_BEARER.sub("Bearer [REDACTED]", text)
    text = _RE_SECRET_KV.sub("[REDACTED_SECRET]", text)
    text = _RE_INTERNAL_URL.sub("[INTERNAL_ENDPOINT]", text)
    text = _RE_IPV4_CANDIDATE.sub(_replace_ipv4, text)
    text = _RE_WIN_PATH.sub("[LOCAL_PATH]", text)
    text = _RE_WIN_SLASH_PATH.sub("[LOCAL_PATH]", text)
    text = _RE_UNIX_HOME_PATH.sub("[LOCAL_PATH]", text)
    return text


def sanitize_public_url(url: Any) -> str:
    """Allow only public http/https URLs without IP literals, localhost, credentials, or secrets."""
    raw = str(url or "").strip()
    if not raw:
        return ""
    decoded_lower = unquote(raw).lower()
    if any(
        tok in decoded_lower
        for tok in ("sk-", "api_key=", "apikey=", "access_token=", "secret=", "password=")
    ):
        return ""
    try:
        parsed = urlparse(raw)
    except ValueError:
        return ""
    if parsed.scheme not in ("http", "https"):
        return ""
    if parsed.username is not None or parsed.password is not None:
        return ""
    host = (parsed.hostname or "").strip().lower()
    if not host or host in ("localhost", "ip6-localhost"):
        return ""
    if host.endswith((".local", ".internal", ".lan", ".corp", ".home")):
        return ""
    try:
        ipaddress.ip_address(host.strip("[]"))
        return ""
    except ValueError:
        pass
    if "." not in host:
        return ""
    # Reject shorthand numeric/hex host forms like 127.1 or 0x7f.1
    if all(re.fullmatch(r"(?:0x[0-9a-f]+|\d+)", part) for part in host.split(".")):
        return ""
    cleaned = sanitize_public_text(raw)
    if cleaned != raw:
        return ""
    return raw


def sanitize_public_value(obj: Any) -> Any:
    """Recursively sanitize nested dicts (both keys and values), lists, and strings."""
    if isinstance(obj, str):
        return sanitize_public_text(obj)
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else 0.0
    if isinstance(obj, list):
        return [sanitize_public_value(v) for v in obj]
    if isinstance(obj, tuple):
        return [sanitize_public_value(v) for v in obj]
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            clean_k = sanitize_public_text(str(k))
            clean_v = sanitize_public_value(v)
            if clean_k in out and isinstance(out[clean_k], int) and isinstance(clean_v, int):
                out[clean_k] += clean_v
            else:
                out[clean_k] = clean_v
        return out
    return obj


def assert_no_sensitive_leaks(payload_text: str) -> None:
    """Fail-closed scanner for secrets, internal IPs, and host paths."""
    for rule_name, pattern in _LEAK_RULES:
        if pattern.search(payload_text):
            raise ValueError(f"Public snapshot leak check failed: rule '{rule_name}' triggered")


def _connect_readonly(db_path: Path) -> sqlite3.Connection:
    resolved = db_path.resolve()
    try:
        uri = f"file:{resolved.as_posix()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=15.0)
    except sqlite3.Error:
        conn = sqlite3.connect(str(resolved), timeout=15.0)
    conn.row_factory = sqlite3.Row
    return conn


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()
    return row is not None


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    if not _table_exists(conn, table):
        return set()
    return {str(r[1]) for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def _opt_col(cols: set[str], name: str, fallback: str, alias: str = "") -> str:
    prefix = f"{alias}." if alias else ""
    return f"COALESCE({prefix}{name}, {fallback})" if name in cols else fallback


def _pct_block(cn: int, overseas: int) -> dict[str, Any]:
    total = cn + overseas
    return {
        "cn": cn,
        "overseas": overseas,
        "total": total,
        "cn_pct": round((cn / total) * 100.0, 1) if total else 0.0,
        "overseas_pct": round((overseas / total) * 100.0, 1) if total else 0.0,
    }


def _resolve_source(row: dict[str, Any]) -> tuple[str, str, float]:
    region = str(row.get("region") or "").strip().lower()
    source_type = str(row.get("source_type") or "").strip().lower()
    weight = row.get("priority_weight")
    if region in VALID_REGIONS and source_type and weight is not None:
        try:
            return region, source_type, round(float(weight), 2)
        except (TypeError, ValueError):
            pass
    inferred = classify_article_source(
        str(row.get("source_kind") or ""),
        title=str(row.get("title") or ""),
        institution=str(row.get("institution") or ""),
        url=str(row.get("url") or ""),
        authors=str(row.get("authors") or ""),
    )
    final_region = region if region in VALID_REGIONS else str(inferred["region"])
    final_type = source_type or str(inferred["source_type"])
    try:
        final_weight = round(float(weight if weight is not None else inferred["priority_weight"]), 2)
    except (TypeError, ValueError):
        final_weight = float(inferred["priority_weight"])
    return final_region, final_type, final_weight


def _extract_detail_fields(meta: dict[str, Any], ir: dict[str, Any]) -> dict[str, str]:
    src = ir.get("source_article") if isinstance(ir.get("source_article"), dict) else {}
    return {
        "data_source": str(meta.get("data_source") or ""),
        "coverage": str(meta.get("coverage") or ""),
        "history_start": str(meta.get("history_start") or ""),
        "definition": str(meta.get("definition") or ""),
        "calc_logic": str(meta.get("calc_logic") or ""),
        "formula_latex": str(meta.get("formula_latex") or ""),
        "logic_notes": str(meta.get("logic_notes") or ""),
        "application": str(meta.get("application") or ""),
        "cautions": str(meta.get("cautions") or ""),
        "trust_evidence": str(meta.get("trust_evidence") or ""),
        "hypothesis": str(meta.get("logic_notes") or meta.get("definition") or ""),
        "expected_direction": str(meta.get("application") or ""),
        "evidence_quote": str(meta.get("trust_evidence") or src.get("evidence_quote") or ""),
        "page_ref": str(src.get("page_ref") or ""),
        "ic_reported": str(src.get("ic_reported") or ""),
        "sharpe_reported": str(src.get("sharpe_reported") or ""),
        "sample_period": str(meta.get("history_start") or src.get("sample_period") or ""),
        "universe": str(meta.get("coverage") or src.get("universe") or ""),
    }


def build_pages_snapshot(
    db_path: Path,
    *,
    repo_url: str = DEFAULT_REPO_URL,
) -> dict[str, Any]:
    """Build sanitized JSON-serializable snapshot dict from state.sqlite."""
    now_iso = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    snapshot: dict[str, Any] = {
        "schema_version": "pages-snapshot-v1",
        "generated_at": now_iso,
        "repo_url": sanitize_public_url(repo_url) or DEFAULT_REPO_URL,
        "summary": {
            "articles_total": 0,
            "articles_done": 0,
            "articles_ready": 0,
            "articles_failed": 0,
            "articles_ocr_needed": 0,
            "factors_total": 0,
            "factors_verified": 0,
            "blocked_total": 0,
            "operator_gaps_total": 0,
            "runs_total": 0,
            "total_tokens": 0,
            "cached_tokens": 0,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "cache_hit_pct": 0.0,
            "total_cost_rmb": 0.0,
            "avg_factors_per_done_article": 0.0,
        },
        "queue": {},
        "region_stats": {
            "articles": _pct_block(0, 0),
            "factors": _pct_block(0, 0),
        },
        "yield_stats": {
            "cn": {"articles_done": 0, "factors": 0, "factors_per_article": 0.0},
            "overseas": {"articles_done": 0, "factors": 0, "factors_per_article": 0.0},
            "all": {"articles_done": 0, "factors": 0, "factors_per_article": 0.0},
        },
        "factor_colors": {c: 0 for c in VALID_COLORS},
        "category_counts": {},
        "source_type_counts": {},
        "runs": [],
        "recent_articles": [],
        "operator_gaps": {"total": 0, "summary": [], "items": []},
        "factors": [],
    }

    if not db_path.is_file():
        return snapshot

    conn = _connect_readonly(db_path)
    try:
        art_cols = _table_columns(conn, "articles")
        fac_cols = _table_columns(conn, "factors")
        has_runs = _table_exists(conn, "runs")
        has_tel = _table_exists(conn, "telemetry")
        has_blk = _table_exists(conn, "blocked_records")
        has_gaps = _table_exists(conn, "operator_gaps")

        # 1. Queue & article region/done stats
        art_region_counts = {"cn": 0, "overseas": 0}
        art_done_by_region = {"cn": 0, "overseas": 0}
        if art_cols:
            for r in conn.execute(
                "SELECT COALESCE(status, 'UNKNOWN'), COUNT(*) FROM articles GROUP BY 1"
            ).fetchall():
                snapshot["queue"][str(r[0])] = int(r[1])

            art_rows = conn.execute(
                f"""SELECT status,
                           {_opt_col(art_cols, 'region', "''")} AS region,
                           {_opt_col(art_cols, 'source_type', "''")} AS source_type,
                           {_opt_col(art_cols, 'priority_weight', 'NULL')} AS priority_weight,
                           {_opt_col(art_cols, 'source_kind', "''")} AS source_kind,
                           {_opt_col(art_cols, 'title', "''")} AS title,
                           {_opt_col(art_cols, 'institution', "''")} AS institution,
                           {_opt_col(art_cols, 'url', "''")} AS url,
                           {_opt_col(art_cols, 'authors', "''")} AS authors
                    FROM articles"""
            ).fetchall()
            for r in art_rows:
                reg, _, _ = _resolve_source(dict(r))
                art_region_counts[reg] += 1
                if str(r["status"] or "").upper() == "DONE":
                    art_done_by_region[reg] += 1

        # 2. Factors (all rows, sanitized)
        fac_region_counts = {"cn": 0, "overseas": 0}
        cat_counts: dict[str, int] = {}
        src_type_counts: dict[str, int] = {}
        color_counts = {c: 0 for c in VALID_COLORS}
        verified_total = 0

        if fac_cols:
            has_art_join = bool(art_cols)
            join_sql = "LEFT JOIN articles a ON f.article_id = a.article_id" if has_art_join else ""
            art_select = (
                f"""COALESCE(a.title, '') AS article_title,
                    COALESCE(a.url, '') AS article_url,
                    {_opt_col(art_cols, 'source_kind', "''", 'a')} AS source_kind,
                    {_opt_col(art_cols, 'authors', "''", 'a')} AS article_authors,
                    {_opt_col(art_cols, 'published', "''", 'a')} AS article_published,
                    {_opt_col(art_cols, 'region', "''", 'a')} AS region,
                    {_opt_col(art_cols, 'source_type', "''", 'a')} AS source_type,
                    {_opt_col(art_cols, 'priority_weight', 'NULL', 'a')} AS priority_weight,
                    {_opt_col(art_cols, 'institution', "''", 'a')} AS institution"""
                if has_art_join
                else """'' AS article_title, '' AS article_url, '' AS source_kind,
                        '' AS article_authors, '' AS article_published, '' AS region,
                        '' AS source_type, NULL AS priority_weight, '' AS institution"""
            )
            f_rows = conn.execute(
                f"""SELECT f.factor_id,
                           {_opt_col(fac_cols, 'article_id', "''", 'f')} AS article_id,
                           {_opt_col(fac_cols, 'work_id', "''", 'f')} AS work_id,
                           {_opt_col(fac_cols, 'name_cn', "''", 'f')} AS name_cn,
                           {_opt_col(fac_cols, 'name_en', "''", 'f')} AS name_en,
                           {_opt_col(fac_cols, 'category', "''", 'f')} AS category,
                           {_opt_col(fac_cols, 'subcategory', "''", 'f')} AS subcategory,
                           {_opt_col(fac_cols, 'frequency', "''", 'f')} AS frequency,
                           {_opt_col(fac_cols, 'formula_expr', "''", 'f')} AS formula_expr,
                           {_opt_col(fac_cols, 'trust_tier', "'C'", 'f')} AS trust_tier,
                           {_opt_col(fac_cols, 'evidence_verified', '0', 'f')} AS evidence_verified,
                           {_opt_col(fac_cols, 'meta_json', "'{}'", 'f')} AS meta_json,
                           {_opt_col(fac_cols, 'ir_json', "'{}'", 'f')} AS ir_json,
                           {_opt_col(fac_cols, 'created_at', "''", 'f')} AS created_at,
                           {_opt_col(fac_cols, 'status_color', "'yellow'", 'f')} AS status_color,
                           {_opt_col(fac_cols, 'color_reason', "''", 'f')} AS color_reason,
                           {_opt_col(fac_cols, 'team_impact_score', 'NULL', 'f')} AS team_impact_score,
                           {_opt_col(fac_cols, 'color_manual', '0', 'f')} AS color_manual,
                           {art_select}
                    FROM factors f
                    {join_sql}
                    ORDER BY f.created_at DESC, f.factor_id DESC"""
            ).fetchall()

            for r in f_rows:
                d = dict(r)
                try:
                    meta = json.loads(d.get("meta_json") or "{}")
                    if not isinstance(meta, dict):
                        meta = {}
                except ValueError:
                    meta = {}
                try:
                    ir = json.loads(d.get("ir_json") or "{}")
                    if not isinstance(ir, dict):
                        ir = {}
                except ValueError:
                    ir = {}

                reg, stype, weight = _resolve_source(
                    {
                        "region": d.get("region"),
                        "source_type": d.get("source_type"),
                        "priority_weight": d.get("priority_weight"),
                        "source_kind": d.get("source_kind"),
                        "title": d.get("article_title"),
                        "institution": d.get("institution"),
                        "url": d.get("article_url"),
                        "authors": d.get("article_authors"),
                    }
                )
                color = str(d.get("status_color") or "yellow").strip().lower()
                if color not in VALID_COLORS:
                    color = "yellow"
                verified = 1 if int(d.get("evidence_verified") or 0) else 0
                verified_total += verified
                color_counts[color] += 1
                fac_region_counts[reg] += 1
                cat = sanitize_public_text(str(d.get("category") or "未分类").strip() or "未分类")
                cat_counts[cat] = cat_counts.get(cat, 0) + 1
                src_type_counts[stype] = src_type_counts.get(stype, 0) + 1

                score_raw = d.get("team_impact_score")
                try:
                    val = None if score_raw is None else float(score_raw)
                    score = None if (val is None or not math.isfinite(val)) else round(val, 2)
                except (TypeError, ValueError):
                    score = None

                details = _extract_detail_fields(meta, ir)
                snapshot["factors"].append(
                    {
                        "factor_id": sanitize_public_text(d.get("factor_id")),
                        "article_id": sanitize_public_text(d.get("article_id")),
                        "work_id": sanitize_public_text(d.get("work_id")),
                        "name_cn": sanitize_public_text(d.get("name_cn")),
                        "name_en": sanitize_public_text(d.get("name_en")),
                        "category": sanitize_public_text(cat),
                        "subcategory": sanitize_public_text(d.get("subcategory")),
                        "frequency": sanitize_public_text(d.get("frequency")),
                        "formula_expr": sanitize_public_text(d.get("formula_expr")),
                        "trust_tier": sanitize_public_text(d.get("trust_tier") or "C"),
                        "evidence_verified": verified,
                        "status_color": color,
                        "color_reason": sanitize_public_text(d.get("color_reason")),
                        "team_impact_score": score,
                        "color_manual": 1 if int(d.get("color_manual") or 0) else 0,
                        "article_region": reg,
                        "article_source_type": stype,
                        "article_priority_weight": weight,
                        "article_institution": sanitize_public_text(d.get("institution")),
                        "article_title": sanitize_public_text(d.get("article_title")),
                        "article_url": sanitize_public_url(d.get("article_url")),
                        "article_authors": sanitize_public_text(d.get("article_authors")),
                        "article_published": sanitize_public_text(d.get("article_published")),
                        "created_at": sanitize_public_text(d.get("created_at")),
                        **{k: sanitize_public_text(v) for k, v in details.items()},
                    }
                )

        # 3. Telemetry totals
        prompt_tok = cached_tok = comp_tok = total_tok = 0
        total_cost = 0.0
        if has_tel:
            tel_cols = _table_columns(conn, "telemetry")
            row = conn.execute(
                f"""SELECT COALESCE(SUM({_opt_col(tel_cols, 'prompt_tokens', '0')}), 0),
                           COALESCE(SUM({_opt_col(tel_cols, 'cached_tokens', '0')}), 0),
                           COALESCE(SUM({_opt_col(tel_cols, 'completion_tokens', '0')}), 0),
                           COALESCE(SUM({_opt_col(tel_cols, 'total_tokens', '0')}), 0),
                           COALESCE(SUM({_opt_col(tel_cols, 'cost_rmb', '0.0')}), 0.0)
                    FROM telemetry"""
            ).fetchone()
            prompt_tok = int(row[0] or 0)
            cached_tok = int(row[1] or 0)
            comp_tok = int(row[2] or 0)
            total_tok = int(row[3] or (prompt_tok + comp_tok))
            total_cost = round(float(row[4] or 0.0), 4)

        # 4. Runs (latest 25)
        runs_total = 0
        if has_runs:
            runs_total = int(conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0])
            run_cols = _table_columns(conn, "runs")
            r_rows = conn.execute(
                f"""SELECT run_id,
                           {_opt_col(run_cols, 'started_at', "''")} AS started_at,
                           {_opt_col(run_cols, 'mode', "''")} AS mode,
                           {_opt_col(run_cols, 'model', "''")} AS model,
                           {_opt_col(run_cols, 'max_workers', '0')} AS max_workers,
                           {_opt_col(run_cols, 'articles_attempted', '0')} AS articles_attempted,
                           {_opt_col(run_cols, 'articles_done', '0')} AS articles_done,
                           {_opt_col(run_cols, 'factors_accepted', '0')} AS factors_accepted,
                           {_opt_col(run_cols, 'records_blocked', '0')} AS records_blocked,
                           {_opt_col(run_cols, 'operator_gaps_found', '0')} AS operator_gaps_found,
                           {_opt_col(run_cols, 'total_tokens', '0')} AS total_tokens,
                           {_opt_col(run_cols, 'total_cost_rmb', '0.0')} AS total_cost_rmb,
                           {_opt_col(run_cols, 'wall_seconds', '0.0')} AS wall_seconds
                    FROM runs
                    ORDER BY started_at DESC
                    LIMIT 25"""
            ).fetchall()
            for r in r_rows:
                snapshot["runs"].append(
                    {
                        "run_id": sanitize_public_text(r["run_id"]),
                        "started_at": sanitize_public_text(r["started_at"]),
                        "mode": sanitize_public_text(r["mode"]),
                        "model": sanitize_public_text(r["model"]),
                        "max_workers": int(r["max_workers"] or 0),
                        "articles_attempted": int(r["articles_attempted"] or 0),
                        "articles_done": int(r["articles_done"] or 0),
                        "factors_accepted": int(r["factors_accepted"] or 0),
                        "records_blocked": int(r["records_blocked"] or 0),
                        "operator_gaps_found": int(r["operator_gaps_found"] or 0),
                        "total_tokens": int(r["total_tokens"] or 0),
                        "total_cost_rmb": round(float(r["total_cost_rmb"] or 0.0), 4),
                        "wall_seconds": round(float(r["wall_seconds"] or 0.0), 1),
                    }
                )

        # 5. Recent articles (latest 40 DONE/OCR_NEEDED/FAILED, zero local_path / error_msg)
        if art_cols:
            fac_cnt_expr = (
                "(SELECT COUNT(*) FROM factors f WHERE f.article_id = a.article_id)"
                if fac_cols
                else "0"
            )
            blk_cnt_expr = (
                "(SELECT COUNT(*) FROM blocked_records b WHERE b.article_id = a.article_id)"
                if has_blk
                else "0"
            )
            tok_sum_expr = (
                "(SELECT COALESCE(SUM(t.total_tokens), 0) FROM telemetry t WHERE t.article_id = a.article_id)"
                if has_tel
                else "0"
            )
            ra_rows = conn.execute(
                f"""SELECT a.article_id,
                           {_opt_col(art_cols, 'work_id', "''", 'a')} AS work_id,
                           {_opt_col(art_cols, 'source_kind', "''", 'a')} AS source_kind,
                           {_opt_col(art_cols, 'title', "''", 'a')} AS title,
                           {_opt_col(art_cols, 'url', "''", 'a')} AS url,
                           {_opt_col(art_cols, 'authors', "''", 'a')} AS authors,
                           {_opt_col(art_cols, 'institution', "''", 'a')} AS institution,
                           {_opt_col(art_cols, 'region', "''", 'a')} AS region,
                           {_opt_col(art_cols, 'source_type', "''", 'a')} AS source_type,
                           {_opt_col(art_cols, 'priority_weight', 'NULL', 'a')} AS priority_weight,
                           {_opt_col(art_cols, 'status', "''", 'a')} AS status,
                           {_opt_col(art_cols, 'page_count', '0', 'a')} AS page_count,
                           {_opt_col(art_cols, 'updated_at', "''", 'a')} AS updated_at,
                           {fac_cnt_expr} AS factor_count,
                           {blk_cnt_expr} AS blocked_count,
                           {tok_sum_expr} AS tokens
                    FROM articles a
                    WHERE a.status IN ('DONE', 'OCR_NEEDED', 'FAILED')
                    ORDER BY a.updated_at DESC
                    LIMIT 40"""
            ).fetchall()
            for r in ra_rows:
                d = dict(r)
                reg, stype, weight = _resolve_source(d)
                snapshot["recent_articles"].append(
                    {
                        "article_id": sanitize_public_text(d.get("article_id")),
                        "work_id": sanitize_public_text(d.get("work_id")),
                        "title": sanitize_public_text(d.get("title")),
                        "url": sanitize_public_url(d.get("url")),
                        "region": reg,
                        "source_type": stype,
                        "institution": sanitize_public_text(d.get("institution")),
                        "priority_weight": weight,
                        "status": sanitize_public_text(d.get("status")),
                        "page_count": int(d.get("page_count") or 0),
                        "factor_count": int(d.get("factor_count") or 0),
                        "blocked_count": int(d.get("blocked_count") or 0),
                        "tokens": int(d.get("tokens") or 0),
                        "updated_at": sanitize_public_text(d.get("updated_at")),
                    }
                )

        # 6. Blocked & Operator gaps
        blocked_total = (
            int(conn.execute("SELECT COUNT(*) FROM blocked_records").fetchone()[0])
            if has_blk
            else 0
        )
        gaps_total = 0
        if has_gaps:
            gaps_total = int(conn.execute("SELECT COUNT(*) FROM operator_gaps").fetchone()[0])
            snapshot["operator_gaps"]["total"] = gaps_total
            snapshot["operator_gaps"]["summary"] = [
                {
                    "operator_name": sanitize_public_text(r[0]),
                    "count": int(r[1]),
                    "suggested_signature": sanitize_public_text(r[2]),
                    "required_fields": sanitize_public_text(r[3]),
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
            snapshot["operator_gaps"]["items"] = [
                {
                    "id": int(r["id"]),
                    "operator_name": sanitize_public_text(r["operator_name"]),
                    "suggested_signature": sanitize_public_text(r["suggested_signature"]),
                    "work_id": sanitize_public_text(r["work_id"]),
                    "factor_name": sanitize_public_text(r["factor_name"]),
                    "formula_expr": sanitize_public_text(r["formula_expr"]),
                    "page_ref": sanitize_public_text(r["page_ref"]),
                    "required_fields": sanitize_public_text(r["required_fields"]),
                    "notes": sanitize_public_text(r["notes"]),
                    "created_at": sanitize_public_text(r["created_at"]),
                }
                for r in conn.execute(
                    """SELECT id, operator_name, suggested_signature, work_id, factor_name,
                              formula_expr, page_ref, required_fields, notes, created_at
                       FROM operator_gaps
                       ORDER BY id DESC
                       LIMIT 80"""
                ).fetchall()
            ]

        # 7. Assemble summary, region_stats, yield_stats
        articles_total = sum(snapshot["queue"].values())
        articles_done = int(snapshot["queue"].get("DONE", 0))
        factors_total = len(snapshot["factors"])
        all_done = art_done_by_region["cn"] + art_done_by_region["overseas"]

        def _yield_block(done_n: int, fac_n: int) -> dict[str, Any]:
            return {
                "articles_done": done_n,
                "factors": fac_n,
                "factors_per_article": round(fac_n / done_n, 3) if done_n else 0.0,
            }

        snapshot["summary"].update(
            {
                "articles_total": articles_total,
                "articles_done": articles_done,
                "articles_ready": int(snapshot["queue"].get("READY", 0)),
                "articles_failed": int(snapshot["queue"].get("FAILED", 0)),
                "articles_ocr_needed": int(snapshot["queue"].get("OCR_NEEDED", 0)),
                "factors_total": factors_total,
                "factors_verified": verified_total,
                "blocked_total": blocked_total,
                "operator_gaps_total": gaps_total,
                "runs_total": runs_total,
                "total_tokens": total_tok,
                "cached_tokens": cached_tok,
                "prompt_tokens": prompt_tok,
                "completion_tokens": comp_tok,
                "cache_hit_pct": round((cached_tok / prompt_tok) * 100.0, 1) if prompt_tok else 0.0,
                "total_cost_rmb": total_cost,
                "avg_factors_per_done_article": (
                    round(factors_total / articles_done, 3) if articles_done else 0.0
                ),
            }
        )
        snapshot["region_stats"] = {
            "articles": _pct_block(art_region_counts["cn"], art_region_counts["overseas"]),
            "factors": _pct_block(fac_region_counts["cn"], fac_region_counts["overseas"]),
        }
        snapshot["yield_stats"] = {
            "cn": _yield_block(art_done_by_region["cn"], fac_region_counts["cn"]),
            "overseas": _yield_block(art_done_by_region["overseas"], fac_region_counts["overseas"]),
            "all": _yield_block(all_done, factors_total),
        }
        snapshot["factor_colors"] = color_counts
        snapshot["category_counts"] = dict(
            sorted(cat_counts.items(), key=lambda kv: (-kv[1], kv[0]))
        )
        snapshot["source_type_counts"] = dict(
            sorted(src_type_counts.items(), key=lambda kv: (-kv[1], kv[0]))
        )
    finally:
        conn.close()

    return sanitize_public_value(snapshot)


def _neutralize_csv_formula(cell: str) -> str:
    """Prevent spreadsheet formula injection while keeping pure signed numbers intact."""
    if not cell:
        return ""
    first = cell[0]
    if first in ("=", "+", "@", "\t", "\r"):
        return "'" + cell
    if first == "-" and not _RE_PURE_NUM.match(cell):
        return "'" + cell
    return cell


def render_factors_csv(factors: list[dict[str, Any]]) -> str:
    """Render sanitized factors as CSV string (standard 18 fields + review metadata)."""
    headers = META_18_HEADERS + CSV_EXTRA_HEADERS
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=headers, extrasaction="ignore", lineterminator="\n")
    writer.writeheader()
    for item in factors:
        row = {h: _neutralize_csv_formula(sanitize_public_text(item.get(h, ""))) for h in headers}
        row["article_url"] = sanitize_public_url(item.get("article_url", ""))
        writer.writerow(row)
    return buf.getvalue()


def _atomic_write_text(path: Path, text: str, *, encoding: str = "utf-8") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding=encoding)
    os.replace(tmp, path)


def export_pages_snapshot(
    db_path: Path,
    out_dir: Path,
    *,
    repo_url: str = DEFAULT_REPO_URL,
    write_nojekyll: bool = True,
) -> dict[str, Any]:
    """Build, leak-check, and atomically write docs/data/snapshot.json + factors_meta.csv."""
    snapshot = build_pages_snapshot(db_path, repo_url=repo_url)
    json_text = json.dumps(snapshot, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    csv_text = render_factors_csv(snapshot["factors"])

    # Fail-closed leak verification BEFORE touching disk
    assert_no_sensitive_leaks(json_text)
    assert_no_sensitive_leaks(csv_text)

    json_path = out_dir / "snapshot.json"
    csv_path = out_dir / "factors_meta.csv"
    _atomic_write_text(json_path, json_text, encoding="utf-8")
    _atomic_write_text(csv_path, csv_text, encoding="utf-8-sig")

    nojekyll_path: Path | None = None
    if write_nojekyll:
        nojekyll_path = out_dir.parent / ".nojekyll"
        nojekyll_path.parent.mkdir(parents=True, exist_ok=True)
        if not nojekyll_path.exists():
            nojekyll_path.write_text("", encoding="utf-8")

    return {
        "snapshot_path": str(json_path),
        "csv_path": str(csv_path),
        "nojekyll_path": str(nojekyll_path) if nojekyll_path else "",
        "snapshot_bytes": json_path.stat().st_size,
        "csv_bytes": csv_path.stat().st_size,
        "factors_total": snapshot["summary"]["factors_total"],
        "articles_total": snapshot["summary"]["articles_total"],
        "region_factors": snapshot["region_stats"]["factors"],
        "factor_colors": snapshot["factor_colors"],
        "leak_check": "PASS",
    }


def _local_proxy_available(
    host: str = "127.0.0.1", port: int = 7897, timeout: float = 0.25
) -> bool:
    """Return True if a local TCP proxy endpoint accepts connections."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _run_git(
    repo_root: Path,
    args: list[str],
    *,
    timeout_sec: int = 45,
    input_text: str | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run a git command inside repo_root, sending raw LF UTF-8 bytes on stdin."""
    raw_input = None if input_text is None else input_text.encode("utf-8")
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo_root),
        input=raw_input,
        capture_output=True,
        timeout=timeout_sec,
    )
    return subprocess.CompletedProcess(
        proc.args,
        proc.returncode,
        stdout=(proc.stdout or b"").decode("utf-8", errors="replace"),
        stderr=(proc.stderr or b"").decode("utf-8", errors="replace"),
    )


def _run_git_network(
    repo_root: Path,
    args: list[str],
    *,
    timeout_sec: int = 45,
) -> subprocess.CompletedProcess[str]:
    """Run a network git command with automatic local proxy fallback (127.0.0.1:7897)."""
    res = _run_git(repo_root, args, timeout_sec=timeout_sec)
    if res.returncode != 0 and _local_proxy_available("127.0.0.1", 7897):
        res = _run_git(
            repo_root,
            [
                "-c",
                "http.proxy=http://127.0.0.1:7897",
                "-c",
                "https.proxy=http://127.0.0.1:7897",
                *args,
            ],
            timeout_sec=timeout_sec,
        )
    return res


def _normalize_snapshot_for_diff(raw_json: str) -> Any | None:
    try:
        obj = json.loads(raw_json)
    except ValueError:
        return None
    if isinstance(obj, dict):
        obj = dict(obj)
        obj.pop("generated_at", None)
    return obj


def _remote_pages_unchanged(
    repo_root: Path,
    parent_sha: str,
    *,
    snap_path: Path,
    csv_path: Path,
    index_path: Path,
) -> bool:
    """Return True if gh-pages snapshot data and index.html match parent_sha semantically."""
    prev_snap = _run_git(repo_root, ["show", f"{parent_sha}:data/snapshot.json"], timeout_sec=15)
    prev_csv = _run_git(repo_root, ["show", f"{parent_sha}:data/factors_meta.csv"], timeout_sec=15)
    if prev_snap.returncode != 0 or prev_csv.returncode != 0:
        return False

    cur_snap_obj = _normalize_snapshot_for_diff(snap_path.read_text(encoding="utf-8"))
    prev_snap_obj = _normalize_snapshot_for_diff(prev_snap.stdout)
    if cur_snap_obj is None or cur_snap_obj != prev_snap_obj:
        return False

    cur_csv = csv_path.read_text(encoding="utf-8-sig").replace("\r\n", "\n")
    old_csv = prev_csv.stdout.lstrip("\ufeff").replace("\r\n", "\n")
    if cur_csv != old_csv:
        return False

    if index_path.is_file():
        prev_idx = _run_git(repo_root, ["show", f"{parent_sha}:index.html"], timeout_sec=15)
        if prev_idx.returncode != 0:
            return False
        cur_idx = index_path.read_text(encoding="utf-8").replace("\r\n", "\n")
        old_idx = prev_idx.stdout.replace("\r\n", "\n")
        if cur_idx != old_idx:
            return False
    return True


_RE_SAFE_REF = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")


@contextmanager
def _pages_sync_lock(repo_root: Path, stale_sec: float = 180.0):
    """Cross-process atomic lockfile to serialize git commit/push across miner and web UI."""
    lock_path = repo_root / "runs" / ".pages_sync.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    acquired = False
    for _ in range(2):
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            try:
                os.write(fd, f"{os.getpid()}:{time.time():.0f}\n".encode("ascii"))
            finally:
                os.close(fd)
            acquired = True
            break
        except FileExistsError:
            try:
                if time.time() - lock_path.stat().st_mtime > stale_sec:
                    lock_path.unlink(missing_ok=True)
                    continue
            except OSError:
                pass
            break
        except OSError:
            break
    try:
        yield acquired
    finally:
        if acquired:
            try:
                lock_path.unlink(missing_ok=True)
            except OSError:
                pass


def _valid_git_ref(name: str) -> bool:
    return bool(name and _RE_SAFE_REF.match(name) and ".." not in name and not name.startswith("-"))


def publish_pages_snapshot(
    db_path: Path,
    repo_root: Path,
    *,
    push: bool = True,
    branch: str = DEFAULT_PAGES_BRANCH,
    remote: str = "origin",
    timeout_sec: int = 45,
    repo_url: str = DEFAULT_REPO_URL,
) -> dict[str, Any]:
    """Export sanitized Pages snapshot and publish via git plumbing to a dedicated branch (gh-pages).

    This NEVER switches branches, NEVER modifies the working tree or git index,
    and refuses direct pushes to protected code branches (main/master).
    """
    if push and (not _valid_git_ref(remote) or not _valid_git_ref(branch)):
        return {
            "sync_status": "invalid_ref",
            "pushed": False,
            "detail": "remote or branch name is not allowed",
            "leak_check": "SKIPPED",
        }
    if push and branch.strip().lower() in PROTECTED_CODE_BRANCHES:
        return {
            "sync_status": "protected_branch",
            "pushed": False,
            "detail": (
                f"refusing to push Pages snapshot directly to protected code branch "
                f"'{branch}'; publish to '{DEFAULT_PAGES_BRANCH}' instead"
            ),
            "leak_check": "SKIPPED",
        }

    with _pages_sync_lock(repo_root) as acquired:
        if push and not acquired:
            return {
                "sync_status": "busy",
                "pushed": False,
                "detail": "another Pages sync is already running",
                "leak_check": "SKIPPED",
            }

        export_res = export_pages_snapshot(
            db_path,
            repo_root / "docs" / "data",
            repo_url=repo_url,
            write_nojekyll=True,
        )
        if not push:
            return {**export_res, "sync_status": "exported_only", "pushed": False, "detail": ""}

        try:
            snap_path = repo_root / "docs" / "data" / "snapshot.json"
            csv_path = repo_root / "docs" / "data" / "factors_meta.csv"
            index_path = repo_root / "docs" / "index.html"

            # Best-effort fetch so our commit builds on top of the latest remote gh-pages tip
            _run_git_network(repo_root, ["fetch", remote, branch], timeout_sec=timeout_sec)

            parent_sha = ""
            for ref in (f"refs/remotes/{remote}/{branch}", f"refs/heads/{branch}"):
                rev = _run_git(repo_root, ["rev-parse", "--verify", "--quiet", ref], timeout_sec=10)
                if rev.returncode == 0 and rev.stdout.strip():
                    parent_sha = rev.stdout.strip()
                    break

            if parent_sha and _remote_pages_unchanged(
                repo_root,
                parent_sha,
                snap_path=snap_path,
                csv_path=csv_path,
                index_path=index_path,
            ):
                return {
                    **export_res,
                    "sync_status": "unchanged",
                    "pushed": False,
                    "branch": branch,
                    "detail": "no snapshot diff",
                }

            # Hash sanitized snapshot blobs directly into git object store (working tree untouched)
            snap_blob = _run_git(repo_root, ["hash-object", "-w", "--", str(snap_path)], timeout_sec=15)
            csv_blob = _run_git(repo_root, ["hash-object", "-w", "--", str(csv_path)], timeout_sec=15)
            nojekyll_blob = _run_git(
                repo_root, ["hash-object", "-w", "--stdin"], timeout_sec=15, input_text=""
            )
            for proc in (snap_blob, csv_blob, nojekyll_blob):
                if proc.returncode != 0 or not proc.stdout.strip():
                    return {
                        **export_res,
                        "sync_status": "git_error",
                        "pushed": False,
                        "detail": sanitize_public_text(proc.stderr or proc.stdout),
                    }

            index_sha = ""
            if index_path.is_file():
                idx_blob = _run_git(
                    repo_root, ["hash-object", "-w", "--", str(index_path)], timeout_sec=15
                )
                if idx_blob.returncode != 0 or not idx_blob.stdout.strip():
                    return {
                        **export_res,
                        "sync_status": "git_error",
                        "pushed": False,
                        "detail": sanitize_public_text(idx_blob.stderr or idx_blob.stdout),
                    }
                index_sha = idx_blob.stdout.strip()

            data_tree_spec = (
                f"100644 blob {csv_blob.stdout.strip()}\tfactors_meta.csv\n"
                f"100644 blob {snap_blob.stdout.strip()}\tsnapshot.json\n"
            )
            data_tree = _run_git(repo_root, ["mktree"], timeout_sec=15, input_text=data_tree_spec)
            if data_tree.returncode != 0 or not data_tree.stdout.strip():
                return {
                    **export_res,
                    "sync_status": "git_error",
                    "pushed": False,
                    "detail": sanitize_public_text(data_tree.stderr or data_tree.stdout),
                }

            root_entries = [
                f"100644 blob {nojekyll_blob.stdout.strip()}\t.nojekyll",
                f"040000 tree {data_tree.stdout.strip()}\tdata",
            ]
            if index_sha:
                root_entries.append(f"100644 blob {index_sha}\tindex.html")
            root_tree = _run_git(
                repo_root,
                ["mktree"],
                timeout_sec=15,
                input_text="\n".join(root_entries) + "\n",
            )
            if root_tree.returncode != 0 or not root_tree.stdout.strip():
                return {
                    **export_res,
                    "sync_status": "git_error",
                    "pushed": False,
                    "detail": sanitize_public_text(root_tree.stderr or root_tree.stdout),
                }

            msg = (
                f"Auto-update Pages snapshot ({export_res['factors_total']} factors, "
                f"{export_res['articles_total']} articles)"
            )
            commit_args = ["commit-tree", root_tree.stdout.strip()]
            if parent_sha:
                commit_args.extend(["-p", parent_sha])
            commit_args.extend(["-m", msg])
            cm = _run_git(repo_root, commit_args, timeout_sec=20)
            if cm.returncode != 0 or not cm.stdout.strip():
                return {
                    **export_res,
                    "sync_status": "commit_failed",
                    "pushed": False,
                    "detail": sanitize_public_text(cm.stderr or cm.stdout),
                }
            commit_sha = cm.stdout.strip()

            ps = _run_git_network(
                repo_root,
                ["push", remote, f"{commit_sha}:refs/heads/{branch}"],
                timeout_sec=timeout_sec,
            )
            if ps.returncode != 0:
                return {
                    **export_res,
                    "sync_status": "push_failed",
                    "pushed": False,
                    "branch": branch,
                    "detail": sanitize_public_text(ps.stderr or ps.stdout),
                }

            _run_git(
                repo_root,
                ["update-ref", f"refs/remotes/{remote}/{branch}", commit_sha],
                timeout_sec=10,
            )
            return {
                **export_res,
                "sync_status": "pushed",
                "pushed": True,
                "branch": branch,
                "commit": commit_sha[:12],
                "detail": "ok",
            }
        except (subprocess.TimeoutExpired, OSError) as exc:
            return {
                **export_res,
                "sync_status": "push_failed",
                "pushed": False,
                "branch": branch,
                "detail": sanitize_public_text(str(exc)),
            }
