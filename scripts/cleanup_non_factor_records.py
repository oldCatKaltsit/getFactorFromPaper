"""Backup-first cleanup of non-factor articles and abstract-only records (Option A)."""
from __future__ import annotations

import argparse
import csv
import json
import sqlite3
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.article_filter import (
    classify_article_body,
    classify_article_metadata,
    is_abstract_only_record,
)
from src.scheduler import exclusive

_BATCH_SIZE = 400
_UNVERIFY_REASON = "无本地全文，标记为 UNVERIFIED 并清理基于纯摘要抽取的因子"
_UNVERIFY_ERROR_MSG = "仅摘要无全文，已标为UNVERIFIED"
_BODY_SUFFIXES = {".txt", ".md", ".html"}
_REPORT_COLUMNS = [
    "removed_at", "action", "article_id", "source_kind", "region", "status",
    "factor_count", "source_url", "reason", "title", "removed_formulas",
]


def _chunks(values: list[str], size: int = _BATCH_SIZE) -> Iterable[list[str]]:
    for index in range(0, len(values), size):
        yield values[index:index + size]


def _placeholders(count: int) -> str:
    return ",".join("?" for _ in range(count))


def _read_local_body(local_path: str, check_pdf_body: bool = False) -> str:
    if not local_path:
        return ""
    path = Path(local_path)
    if not path.is_file():
        return ""
    suffix = path.suffix.lower()
    if suffix in _BODY_SUFFIXES:
        try:
            with path.open(encoding="utf-8", errors="replace") as handle:
                return handle.read(200 * 1024)
        except OSError:
            return ""
    if suffix == ".pdf" and check_pdf_body:
        try:
            from src.parser import parse_document

            parsed = parse_document(path)
            return "\n".join(parsed.pages)[:40 * 1024]
        except Exception:
            return ""
    return ""


def _classify_row(
    title: str, source_kind: str, local_path: str, check_pdf_body: bool
) -> tuple[str, str]:
    metadata = classify_article_metadata(title, source_kind=source_kind)
    body_text = _read_local_body(local_path, check_pdf_body)
    body = classify_article_body(body_text, title=title, source_kind=source_kind) if body_text else None
    if metadata.keep:
        if body is not None and not body.keep:
            # Never reject abstract-only records before marking them UNVERIFIED
            if not is_abstract_only_record(local_path=local_path, source_kind=source_kind, text=body_text):
                return "delete", body.reason
        decision_reason = metadata.reason
    elif not metadata.matched_signals and body is not None and body.keep:
        decision_reason = body.reason
    else:
        return "delete", metadata.reason

    abstract_only = (
        source_kind.lower() in ("crossref_abstract", "openalex_reference")
        or local_path.lower().endswith("_abstract.txt")
        or not local_path
        or (
            not local_path.lower().endswith(".pdf")
            and is_abstract_only_record(local_path=local_path, source_kind=source_kind, text=body_text)
        )
    )
    if abstract_only:
        return "unverify", _UNVERIFY_REASON
    return "keep", decision_reason


def _connect_readonly(db_path: Path) -> sqlite3.Connection:
    try:
        conn = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=30.0)
        conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
        return conn
    except sqlite3.Error:
        conn = sqlite3.connect(db_path, timeout=30.0)
        conn.execute("PRAGMA query_only=ON")
        return conn


def _count_by_article(conn: sqlite3.Connection, table: str) -> dict[str, int]:
    rows = conn.execute(f"SELECT article_id, COUNT(*) FROM {table} GROUP BY article_id").fetchall()
    return {str(article_id): int(count) for article_id, count in rows}


def _delete_by_article(conn: sqlite3.Connection, table: str, article_ids: list[str]) -> int:
    deleted = 0
    for chunk in _chunks(article_ids):
        cursor = conn.execute(
            f"DELETE FROM {table} WHERE article_id IN ({_placeholders(len(chunk))})",
            chunk,
        )
        deleted += cursor.rowcount
    return deleted


def _write_report(report_csv: Path, decisions: list[dict[str, Any]]) -> None:
    report_csv.parent.mkdir(parents=True, exist_ok=True)
    with report_csv.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=_REPORT_COLUMNS)
        writer.writeheader()
        for row in decisions:
            if row["action"] in ("delete", "unverify"):
                writer.writerow({key: row[key] for key in _REPORT_COLUMNS})


def _backup_database(db_path: Path, backup_dir: Path) -> Path:
    backup_dir.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    backup_path = backup_dir / f"state_before_cleanup_{timestamp}.sqlite"
    source = sqlite3.connect(db_path, timeout=30.0)
    target = sqlite3.connect(backup_path)
    try:
        source.backup(target)
    finally:
        target.close()
        source.close()
    if not backup_path.is_file() or backup_path.stat().st_size <= 0:
        raise RuntimeError(f"Backup verification failed: {backup_path}")
    return backup_path


def _apply_cleanup(
    db_path: Path,
    delete_ids: list[str],
    unverify_ids: list[str],
    backup_dir: Path,
) -> tuple[Path, dict[str, int]]:
    with exclusive(db_path.parent):
        backup_path = _backup_database(db_path, backup_dir)
        counts = {
            "deleted_articles": 0,
            "deleted_factors": 0,
            "deleted_blocked": 0,
            "deleted_gaps": 0,
            "unverified_articles": 0,
            "unverified_factors": 0,
        }
        conn = sqlite3.connect(db_path, timeout=30.0)
        try:
            conn.execute("PRAGMA busy_timeout=15000")
            conn.execute("BEGIN IMMEDIATE")
            for table, key in (
                ("factors", "deleted_factors"),
                ("blocked_records", "deleted_blocked"),
                ("operator_gaps", "deleted_gaps"),
                ("articles", "deleted_articles"),
            ):
                counts[key] = _delete_by_article(conn, table, delete_ids)
            counts["unverified_factors"] = _delete_by_article(conn, "factors", unverify_ids)
            for chunk in _chunks(unverify_ids):
                cursor = conn.execute(
                    f"""UPDATE articles SET status='UNVERIFIED', error_msg=?
                        WHERE article_id IN ({_placeholders(len(chunk))})""",
                    [_UNVERIFY_ERROR_MSG, *chunk],
                )
                counts["unverified_articles"] += cursor.rowcount
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
        return backup_path, counts


def cleanup_database(
    db_path: Path,
    *,
    apply: bool = False,
    backup_dir: Path | None = None,
    report_csv: Path | None = None,
    check_pdf_body: bool = False,
) -> dict[str, Any]:
    db_path = Path(db_path)
    conn = _connect_readonly(db_path)
    try:
        article_rows = conn.execute(
            """SELECT article_id, work_id, source_kind, region, title, local_path, status, url
               FROM articles ORDER BY article_id"""
        ).fetchall()
        factor_counts = _count_by_article(conn, "factors")
        factor_formulas: dict[str, list[str]] = {}
        for aid, expr in conn.execute("SELECT article_id, formula_expr FROM factors").fetchall():
            if expr:
                factor_formulas.setdefault(str(aid), []).append(str(expr))
        blocked_counts = _count_by_article(conn, "blocked_records")
        gap_counts = _count_by_article(conn, "operator_gaps")
    finally:
        conn.close()

    removed_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    decisions: list[dict[str, Any]] = []
    for article_id, work_id, source_kind, region, title, local_path, status, url in article_rows:
        article_id = str(article_id)
        source_kind = str(source_kind or "")
        title = str(title or "")
        local_path = str(local_path or "")
        action, reason = _classify_row(title, source_kind, local_path, check_pdf_body)
        decisions.append({
            "removed_at": removed_at,
            "action": action,
            "article_id": article_id,
            "work_id": str(work_id or ""),
            "source_kind": source_kind,
            "region": str(region or ""),
            "status": str(status or ""),
            "title": title,
            "source_url": str(url or ""),
            "local_path": local_path,
            "factor_count": factor_counts.get(article_id, 0),
            "removed_formulas": " | ".join(factor_formulas.get(article_id, [])[:10]),
            "reason": reason,
        })

    delete_rows = [row for row in decisions if row["action"] == "delete"]
    unverify_rows = [row for row in decisions if row["action"] == "unverify"]
    keep_rows = [row for row in decisions if row["action"] == "keep"]
    delete_ids = [row["article_id"] for row in delete_rows]
    unverify_ids = [row["article_id"] for row in unverify_rows]

    if report_csv is not None:
        _write_report(Path(report_csv), decisions)

    summary: dict[str, Any] = {
        "total_articles": len(decisions),
        "keep_articles": len(keep_rows),
        "delete_articles": len(delete_rows),
        "unverify_articles": len(unverify_rows),
        "delete_factors": sum(factor_counts.get(article_id, 0) for article_id in delete_ids),
        "unverify_factors": sum(factor_counts.get(article_id, 0) for article_id in unverify_ids),
        "delete_blocked": sum(blocked_counts.get(article_id, 0) for article_id in delete_ids),
        "delete_gaps": sum(gap_counts.get(article_id, 0) for article_id in delete_ids),
        "sample_delete": [row["title"] for row in delete_rows[:10]],
        "sample_keep_cn": [
            row["title"] for row in keep_rows if row["region"] == "cn"
        ][:10],
    }
    if apply:
        resolved_backup_dir = Path(backup_dir) if backup_dir is not None else db_path.parent / "backups"
        backup_path, applied_counts = _apply_cleanup(
            db_path, delete_ids, unverify_ids, resolved_backup_dir
        )
        summary["backup_path"] = str(backup_path)
        summary.update(applied_counts)
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Clean non-factor articles and abstract-only records from state.sqlite."
    )
    parser.add_argument("--db", type=Path, default=ROOT / "runs" / "state.sqlite")
    parser.add_argument("--apply", action="store_true", default=False)
    parser.add_argument("--backup-dir", type=Path, default=ROOT / "runs" / "backups")
    parser.add_argument("--report-csv", type=Path, default=None)
    parser.add_argument("--check-pdf-body", action="store_true", default=False)
    args = parser.parse_args(argv)
    summary = cleanup_database(
        args.db,
        apply=args.apply,
        backup_dir=args.backup_dir,
        report_csv=args.report_csv,
        check_pdf_body=args.check_pdf_body,
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
