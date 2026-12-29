"""Selective OpenDataLoader-PDF Hybrid refinement (formula LaTeX + Markdown tables).

Implements the benchmarked 4C8G hybrid parsing strategy:
1. Fast PyMuPDF first-pass extracts all pages in milliseconds.
2. Zero-token page router selects at most ``odl_max_formula_pages`` (default 3)
   formula/broken pages plus ``odl_max_table_pages`` (default 1) key table page.
3. Only the selected subset PDF is sent to a local persistent ODL Hybrid server
   (``docling-fast`` + CodeFormulaV2 FP32 + TableFormer), serialized by a
   bounded semaphore (default 1) so 15-50 concurrent extraction workers never
   exceed 8 GiB RAM.
4. Extracted formulas and tables are mapped back to original 1-based page
   numbers and cached per SHA-256 in ``cache_dir/parsed/<sha256>/odl_hybrid.json``.
5. Any unavailability, import error, or timeout degrades gracefully to the fast
   PyMuPDF text layer without failing the article.
"""
from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import threading
import time
import urllib.request
from contextlib import suppress
from pathlib import Path
from typing import Any

from .formula_ocr import PDF_LOCK
from .pdf_pipeline import DEFAULT_PDF_PARSER_CONFIG, _CACHE_LOCK, write_cache_text

LOG = logging.getLogger(__name__)

_CACHE_VERSION = 1
_HEALTH_COOLDOWN_SEC = 15.0

_SEM_LOCK = threading.Lock()
_SEMAPHORES: dict[tuple[str, int], threading.Semaphore] = {}
_HEALTH_LOCK = threading.Lock()
_UNHEALTHY_UNTIL: dict[str, float] = {}

_EQ_NUM_RE = re.compile(r"(?m)^[ \t]*\(\d{1,3}[a-z]?\)[ \t]*$")
_SIGN_RE = re.compile(r"[=≈≡]")
_MATH_RE = re.compile(r"[∑√∫∏∈]|(?m:^[XP]$)")
_SHORT_LINE_RE = re.compile(r"(?m)^[ \t]*\S{1,3}[ \t]*$")
_TABLE_CAPTION_RE = re.compile(r"(?im)^[ \t]*(?:Table|表)\s*\w{1,4}[.:： ]")
_METRIC_HINT_RE = re.compile(r"(?i)\b(?:avg|rank[ -]?)?IC\b|ICIR|Sharpe|t-stat|夏普|分层收益")


def reset_odl_state() -> None:
    """Reset health cooldowns and semaphores (primarily for unit tests)."""
    with _HEALTH_LOCK:
        _UNHEALTHY_UNTIL.clear()
    with _SEM_LOCK:
        _SEMAPHORES.clear()


def _get_semaphore(url: str, max_concurrency: int) -> threading.Semaphore:
    cap = max(1, int(max_concurrency))
    key = (url.rstrip("/"), cap)
    with _SEM_LOCK:
        sem = _SEMAPHORES.get(key)
        if sem is None:
            sem = threading.Semaphore(cap)
            _SEMAPHORES[key] = sem
        return sem


def route_hybrid_pages(
    pages: list[str],
    *,
    garbled_pages: list[int] | None = None,
    ocr_pages: dict[int, str] | None = None,
    max_formula_pages: int = 3,
    max_table_pages: int = 1,
) -> tuple[list[int], list[dict[str, Any]]]:
    """Select high-value formula/broken pages and key empirical table pages (1-based)."""
    garbled_set = set(garbled_pages or ())
    ocr_set = set((ocr_pages or {}).keys())
    page_count = len(pages)
    ranks: list[dict[str, Any]] = []
    for i, text in enumerate(pages, 1):
        numbers = len(_EQ_NUM_RE.findall(text))
        signs = len(_SIGN_RE.findall(text))
        math = len(_MATH_RE.findall(text))
        short = len(_SHORT_LINE_RE.findall(text))
        captions = len(_TABLE_CAPTION_RE.findall(text))
        metrics = len(_METRIC_HINT_RE.findall(text))
        broken = i in garbled_set or (len(text.strip()) < 40 and i in ocr_set)

        formula_score = 0.0
        if broken or numbers or (signs and math) or (signs >= 2 and short >= 10 and not captions):
            formula_score = (
                20.0 * broken
                + 6.0 * min(3, numbers)
                + 2.0 * min(4, math)
                + float(min(4, signs))
                + min(2.0, short / 12.0)
            )

        table_score = 0.0
        if captions and metrics:
            table_score = float(min(8, metrics) + min(2, captions)) + min(2.0, short / 10.0)
            if page_count and i > page_count * 0.8:
                table_score *= 0.5

        ranks.append({
            "page": i,
            "formula": round(formula_score, 3),
            "table": round(table_score, 3),
            "broken": broken,
        })

    f_cap = max(0, int(max_formula_pages))
    t_cap = max(0, int(max_table_pages))
    chosen = [x["page"] for x in sorted(ranks, key=lambda r: -r["formula"]) if x["formula"]][:f_cap]
    extra = [
        x["page"]
        for x in sorted(ranks, key=lambda r: -r["table"])
        if x["table"] and x["page"] not in chosen
    ][:t_cap]
    return sorted(chosen + extra), ranks


def _walk_nodes(obj: Any):
    if isinstance(obj, dict):
        yield obj
        for child in obj.values():
            yield from _walk_nodes(child)
    elif isinstance(obj, list):
        for child in obj:
            yield from _walk_nodes(child)


def extract_odl_patches(
    data: Any, mapping: list[int]
) -> tuple[dict[int, list[str]], dict[int, list[str]]]:
    """Map ODL JSON formula and table nodes back to original 1-based PDF page numbers."""
    formulas: dict[int, list[str]] = {}
    tables: dict[int, list[str]] = {}
    seen: set[int] = set()
    for node in _walk_nodes(data):
        index = node.get("page number")
        if not isinstance(index, int) or not (1 <= index <= len(mapping)):
            continue
        page = mapping[index - 1]
        seen.add(page)
        ntype = node.get("type")
        if ntype == "formula":
            content = str(node.get("content") or "").strip()
            if content:
                formulas.setdefault(page, []).append(content)
        elif ntype == "table":
            rows = []
            for row in node.get("rows") or []:
                if not isinstance(row, dict):
                    continue
                cells = []
                for cell in row.get("cells") or []:
                    parts = [
                        str(y["content"]).replace("\n", " ").strip()
                        for y in _walk_nodes(cell)
                        if isinstance(y.get("content"), str) and y["content"].strip()
                    ]
                    cells.append(" ".join(parts))
                if cells:
                    rows.append("|" + "|".join(cells) + "|")
            if rows:
                tables.setdefault(page, []).append("\n".join(rows))
    if seen != set(mapping):
        LOG.warning("ODL hybrid returned pages %s for requested mapping %s", sorted(seen), mapping)
    return formulas, tables


def _cache_path(cache_dir: Path, sha256: str) -> Path:
    return cache_dir / "parsed" / sha256 / "odl_hybrid.json"


def _load_odl_cache(
    cache_dir: Path | None, sha256: str, expected_pages: list[int]
) -> dict[str, Any] | None:
    if not cache_dir:
        return None
    path = _cache_path(cache_dir, sha256)
    with _CACHE_LOCK:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
    if not isinstance(payload, dict) or payload.get("version") != _CACHE_VERSION:
        return None
    if payload.get("pages") != expected_pages:
        return None

    def _int_list_map(raw_map: Any) -> dict[int, list[str]]:
        out: dict[int, list[str]] = {}
        if not isinstance(raw_map, dict):
            return out
        for k, v in raw_map.items():
            if str(k).isdecimal() and int(k) >= 1 and isinstance(v, list):
                items = [item for item in v if isinstance(item, str) and item.strip()]
                if items:
                    out[int(k)] = items
        return out

    return {
        "pages": expected_pages,
        "formulas": _int_list_map(payload.get("formulas")),
        "tables": _int_list_map(payload.get("tables")),
        "cached": True,
        "degraded": False,
    }


def _save_odl_cache(
    cache_dir: Path | None,
    sha256: str,
    pages: list[int],
    formulas: dict[int, list[str]],
    tables: dict[int, list[str]],
    elapsed_s: float,
) -> None:
    if not cache_dir:
        return
    path = _cache_path(cache_dir, sha256)
    payload = {
        "version": _CACHE_VERSION,
        "pages": pages,
        "formulas": {str(k): v for k, v in sorted(formulas.items())},
        "tables": {str(k): v for k, v in sorted(tables.items())},
        "elapsed_s": round(elapsed_s, 3),
    }
    with _CACHE_LOCK:
        with suppress(OSError):
            write_cache_text(path, json.dumps(payload, ensure_ascii=False))


def _check_service_health(url: str, timeout_sec: float = 2.0) -> bool:
    base = url.rstrip("/")
    now = time.monotonic()
    with _HEALTH_LOCK:
        if _UNHEALTHY_UNTIL.get(base, 0.0) > now:
            return False
    try:
        with urllib.request.urlopen(f"{base}/health", timeout=timeout_sec) as resp:
            ok = resp.status == 200
    except Exception:
        ok = False
    if not ok:
        with _HEALTH_LOCK:
            _UNHEALTHY_UNTIL[base] = now + _HEALTH_COOLDOWN_SEC
    return ok


def _write_subset_pdf(raw: bytes, pages: list[int], dest: Path) -> None:
    import pymupdf  # type: ignore

    with PDF_LOCK, pymupdf.open(stream=raw, filetype="pdf") as src:
        src.select([p - 1 for p in pages])
        src.save(str(dest), garbage=3)


def _convert_subset(subset_pdf: Path, out_dir: Path, cfg: dict[str, Any]) -> Any:
    import opendataloader_pdf as odl  # type: ignore

    timeout_ms = max(10_000, int(float(cfg.get("odl_timeout_sec", 180)) * 1000))
    java_opts = str(cfg.get("odl_java_opts") or "").strip()
    prev_java_opts = os.environ.get("JAVA_TOOL_OPTIONS")
    if java_opts and not prev_java_opts:
        os.environ["JAVA_TOOL_OPTIONS"] = java_opts
    try:
        odl.convert(
            input_path=str(subset_pdf),
            output_dir=str(out_dir),
            format="json",
            hybrid=str(cfg.get("odl_hybrid_backend", "docling-fast")),
            hybrid_mode=str(cfg.get("odl_hybrid_mode", "full")),
            hybrid_url=str(cfg.get("odl_hybrid_url", "http://127.0.0.1:5002")).rstrip("/"),
            hybrid_timeout=str(timeout_ms),
            image_output="off",
            quiet=True,
        )
    finally:
        if java_opts and prev_java_opts is None:
            os.environ.pop("JAVA_TOOL_OPTIONS", None)
    json_file = next(out_dir.glob("*.json"), None)
    if json_file is None:
        raise RuntimeError("ODL hybrid convert produced no JSON output")
    return json.loads(json_file.read_text(encoding="utf-8"))


def refine_document_with_odl(
    *,
    raw: bytes,
    sha256: str,
    pages: list[str],
    garbled_pages: list[int] | None = None,
    ocr_pages: dict[int, str] | None = None,
    cache_dir: Path | None = None,
    cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run selective ODL Hybrid refinement on a PDF with caching and safe degradation."""
    merged = {**DEFAULT_PDF_PARSER_CONFIG, **(cfg or {})}
    empty = {"pages": [], "formulas": {}, "tables": {}, "cached": False, "degraded": False}
    if not merged.get("odl_hybrid_enabled", False) or not pages:
        return empty

    selected, _ = route_hybrid_pages(
        pages,
        garbled_pages=garbled_pages,
        ocr_pages=ocr_pages,
        max_formula_pages=int(merged.get("odl_max_formula_pages", 3)),
        max_table_pages=int(merged.get("odl_max_table_pages", 1)),
    )
    if not selected:
        return empty

    cached = _load_odl_cache(cache_dir, sha256, selected)
    if cached is not None:
        return cached

    url = str(merged.get("odl_hybrid_url", "http://127.0.0.1:5002")).rstrip("/")
    if not _check_service_health(url):
        LOG.warning("ODL hybrid server unavailable at %s; falling back to fast PyMuPDF text", url)
        return {**empty, "degraded": True}

    sem = _get_semaphore(url, int(merged.get("odl_max_concurrency", 1)))
    t0 = time.perf_counter()
    with sem:
        # Re-check cache after acquiring semaphore in case another worker just refined this SHA-256.
        cached = _load_odl_cache(cache_dir, sha256, selected)
        if cached is not None:
            return cached
        try:
            with tempfile.TemporaryDirectory(prefix="odl_hybrid_") as tmp:
                tmp_dir = Path(tmp)
                subset_pdf = tmp_dir / "selected.pdf"
                out_dir = tmp_dir / "odl"
                out_dir.mkdir()
                _write_subset_pdf(raw, selected, subset_pdf)
                data = _convert_subset(subset_pdf, out_dir, merged)
            formulas, tables = extract_odl_patches(data, selected)
            elapsed = time.perf_counter() - t0
            _save_odl_cache(cache_dir, sha256, selected, formulas, tables, elapsed)
            return {
                "pages": selected,
                "formulas": formulas,
                "tables": tables,
                "cached": False,
                "degraded": False,
            }
        except Exception as exc:
            with _HEALTH_LOCK:
                _UNHEALTHY_UNTIL[url] = time.monotonic() + _HEALTH_COOLDOWN_SEC
            LOG.warning("ODL hybrid refinement failed (%s: %s); falling back to fast text", type(exc).__name__, exc)
            return {**empty, "degraded": True}
