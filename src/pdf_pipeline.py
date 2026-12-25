from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from contextlib import suppress
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .formula_ocr import PDF_LOCK


DEFAULT_PDF_PARSER_CONFIG = {
    "slow_track_enabled": True,
    "mineru_python": "",
    "docling_enabled": True,
    "slow_track_max_pages": 6,
    "garbled_threshold": 0.18,
    "odl_hybrid_enabled": False,
    "odl_hybrid_url": "http://127.0.0.1:5002",
    "odl_hybrid_backend": "docling-fast",
    "odl_hybrid_mode": "full",
    "odl_max_formula_pages": 3,
    "odl_max_table_pages": 1,
    "odl_timeout_sec": 600,
    "odl_max_concurrency": 1,
    "odl_java_opts": "-Xmx1024m -XX:ActiveProcessorCount=4",
}
_NOISE_RE = re.compile(r"[\ufffd\ue000-\uf8ff\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]|\(cid:\d+\)", re.I)
_CACHE_LOCK = threading.RLock()


def _installed(name: str) -> bool:
    try:
        return bool(importlib.util.find_spec(name))
    except (ImportError, ValueError, OSError, AttributeError):
        return False


def _mineru_python(cfg: dict[str, Any]) -> str:
    for path in (cfg.get("mineru_python"), os.environ.get("MINERU_PYTHON")):
        if path and os.name == "nt" and Path(path).suffix.lower() not in (".exe", ".com"):
            continue
        if path and os.path.isfile(path) and os.access(path, os.X_OK):
            return str(path)
    return ""


def detect_pdf_engines(cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    cfg = {**DEFAULT_PDF_PARSER_CONFIG, **(cfg or {})}
    cmd = _mineru_python(cfg) or shutil.which("mineru") or shutil.which("magic-pdf")
    if not cmd and (_installed("mineru") or _installed("magic_pdf")):
        cmd = sys.executable
    docling = bool(cfg["docling_enabled"] and _installed("docling"))
    return {
        "mineru_available": bool(cmd),
        "mineru_cmd": cmd or "",
        "docling_available": docling,
        "pymupdf_available": _installed("pymupdf"),
        "preferred_slow_engine": "mineru" if cmd else "docling" if docling else "pymupdf",
    }


def compute_garbled_ratio(text: str) -> float:
    if not text:
        return 0.0
    noisy = sum(match.end() - match.start() for match in _NOISE_RE.finditer(text))
    ratio = noisy / len(text)
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if len(lines) >= 25:
        fragmented = sum(len(line) <= 2 for line in lines) / len(lines)
        if fragmented > 0.65:
            ratio = max(ratio, fragmented)
    return min(1.0, ratio)


def detect_problem_pages(
    pages: list[str], *, garbled_threshold: float = 0.18, max_pages: int = 6
) -> list[int]:
    garbled: list[int] = []
    short_pages: list[int] = []
    for number, page in enumerate(pages, 1):
        if compute_garbled_ratio(page) >= garbled_threshold:
            garbled.append(number)
        elif len(pages) > 1 and len(page.strip()) < 40:
            # Avoid burning slow-track budget on a cover/title page of a multi-page report.
            if not (number == 1 and len(pages) > 3):
                short_pages.append(number)
    return (garbled + short_pages)[:max_pages]


def _read_json(path: Path, default: Any) -> Any:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, type(default)):
            return data
    except (OSError, ValueError):
        pass
    return default


def write_cache_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    file = tempfile.NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", delete=False)
    temp = Path(file.name)
    try:
        with file:
            file.write(text)
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def _write_json(path: Path, data: Any) -> None:
    write_cache_text(path, json.dumps(data, ensure_ascii=False))


def _page_map(path: Path, *, tables: bool = False) -> dict:
    result = {}
    for key, value in _read_json(path, {}).items():
        if not key.isdecimal() or int(key) < 1:
            continue
        if tables:
            if isinstance(value, list) and all(isinstance(item, str) for item in value):
                result[int(key)] = value
        elif isinstance(value, str) and value.strip():
            result[int(key)] = value
    return result


def load_layered_cache(cache_dir: Path, sha256: str, *, include_fast: bool = True) -> dict[str, Any]:
    folder = cache_dir / "parsed" / sha256
    with _CACHE_LOCK:
        pages = _read_json(folder / "pages.json", []) if include_fast else []
        return {
            "meta": _read_json(folder / "meta.json", {}),
            "pages": pages if all(isinstance(pg, str) for pg in pages) else [],
            "tables": _page_map(folder / "tables.json", tables=True),
            "slow_pages": _page_map(folder / "slow_track" / "pages.json"),
        }


def save_layered_cache(
    cache_dir: Path, sha256: str, pages: list[str] | None = None, *,
    meta: dict[str, Any] | None = None, tables: dict[int, list[str]] | None = None,
    slow_pages: dict[int, str] | None = None,
) -> None:
    folder = cache_dir / "parsed" / sha256
    slow_file = folder / "slow_track" / "pages.json"
    table_file = folder / "tables.json"
    with _CACHE_LOCK:
        info = {"engine": "pymupdf", "slow_engine": "", "page_count": 0, "garbled_pages": []}
        info.update(_read_json(folder / "meta.json", {}))
        info.update(meta or {})
        if pages is not None:
            _write_json(folder / "pages.json", pages)
            info["page_count"] = len(pages)
        if tables or not table_file.exists():
            merged = _page_map(table_file, tables=True)
            merged.update(tables or {})
            _write_json(table_file, merged)
        recovered = _page_map(slow_file)
        if slow_pages or not slow_file.exists():
            recovered.update(slow_pages or {})
            _write_json(slow_file, recovered)
        info.update(sha256=sha256, slow_pages=sorted(recovered), updated_at=datetime.now(timezone.utc).isoformat())
        _write_json(folder / "meta.json", info)


def _make_subset(raw: bytes, numbers: list[int], path: Path) -> None:
    import pymupdf

    with PDF_LOCK, pymupdf.open(stream=raw, filetype="pdf") as source, pymupdf.open() as subset:
        for number in numbers:
            subset.insert_pdf(source, from_page=number - 1, to_page=number - 1)
        subset.save(str(path))


def _run_mineru(path: Path, numbers: list[int], cmd: str, use_python: bool) -> tuple[dict, dict]:
    output = path.parent / "output"
    args = [cmd]
    if use_python:
        args.extend(["-c", (
            "from importlib.metadata import entry_points\n"
            "scripts = entry_points(group='console_scripts')\n"
            "entry = next(s for name in ('mineru', 'magic-pdf') for s in scripts if s.name == name)\n"
            "entry.load()()\n"
        )])
    args.extend(["-p", str(path), "-o", str(output)])
    subprocess.run(args, check=True, timeout=90, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    parts: dict[int, list[str]] = {}
    tables: dict[int, list[str]] = {}
    for file in output.rglob("*_content_list.json"):
        for item in _read_json(file, []):
            index = item.get("page_idx")
            if not isinstance(index, int) or not 0 <= index < len(numbers):
                continue
            number = numbers[index]
            if item.get("text"):
                parts.setdefault(number, []).append(item["text"])
            if item.get("table_body"):
                tables.setdefault(number, []).append(item["table_body"])
    pages = {n: "\n\n".join(lines).strip() for n, lines in parts.items()}
    if len(numbers) == 1:
        markdown = next(output.rglob("*.md"), None)
        if markdown:
            pages[numbers[0]] = markdown.read_text(encoding="utf-8").strip()
    return pages, tables


def _run_docling(path: Path, numbers: list[int]) -> tuple[dict, dict]:
    from docling.document_converter import DocumentConverter

    document = DocumentConverter().convert(str(path)).document
    pages = {}
    tables: dict[int, list[str]] = {}
    for index, number in enumerate(numbers, 1):
        pages[number] = document.export_to_markdown(page_no=index).strip()
    for table in getattr(document, "tables", []):
        with suppress(Exception):
            index = table.prov[0].page_no
            if 1 <= index <= len(numbers):
                tables.setdefault(numbers[index - 1], []).append(table.export_to_markdown(doc=document))
    return pages, tables


def _ordered_text(page: Any) -> str:
    middle = page.rect.width / 2
    blocks = []
    details = None
    for block in page.get_text("blocks"):
        if not block[4].strip() or (len(block) >= 7 and block[6] != 0):
            continue
        if block[0] < middle < block[2] and "\n" in block[4].strip() and len(block) >= 6:
            if details is None:
                details = {}
                with suppress(Exception):
                    for item in page.get_text("dict", flags=0)["blocks"]:
                        details[item["number"]] = item.get("lines", [])
            rows = details.get(block[5], [])
            if rows and not any(row["bbox"][0] < middle < row["bbox"][2] for row in rows):
                for row in rows:
                    text = "".join(span["text"] for span in row["spans"])
                    blocks.append((*row["bbox"], text))
                continue
        blocks.append(block)
    blocks.sort(key=lambda b: (b[1], b[0]))
    left, right, lines = [], [], []
    for x0, _, x1, _, text, *_ in blocks:
        if x1 <= middle:
            left.append(text.strip())
        elif x0 >= middle:
            right.append(text.strip())
        else:
            lines.extend(left)
            lines.extend(right)
            lines.append(text.strip())
            left.clear()
            right.clear()
    return "\n\n".join(lines + left + right)


def _run_pymupdf(raw: bytes, numbers: list[int]) -> tuple[dict, dict]:
    import pymupdf

    pages = {}
    tables: dict[int, list[str]] = {}
    with PDF_LOCK, pymupdf.open(stream=raw, filetype="pdf") as source:
        for number in numbers:
            page = source[number - 1]
            with suppress(Exception):
                pages[number] = _ordered_text(page)
            with suppress(Exception):
                for table in page.find_tables().tables:
                    if hasattr(table, "to_markdown"):
                        text = table.to_markdown()
                    else:
                        text = "\n".join(" | ".join(cell or "" for cell in row) for row in table.extract())
                    if text.strip():
                        tables.setdefault(number, []).append(text.strip())
    return pages, tables


def run_slow_track_pages(
    pdf_path: Path, raw: bytes, sha256: str, page_nums: list[int], *,
    cache_dir: Path | None = None, cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    cfg = {**DEFAULT_PDF_PARSER_CONFIG, **(cfg or {})}
    limit = max(0, int(cfg["slow_track_max_pages"]))
    requested = sorted({n for n in page_nums if n > 0})[:limit]
    cache = load_layered_cache(cache_dir, sha256, include_fast=False) if cache_dir else {}
    cached = cache.get("slow_pages", {})
    cached_tables = cache.get("tables", {})
    pages = {n: cached[n] for n in requested if n in cached}
    tables = {n: cached_tables[n] for n in requested if n in cached_tables}
    missing = [n for n in requested if n not in pages]
    used = cache.get("meta", {}).get("slow_engine", "") if pages else ""
    result = {"engine_used": used, "pages": pages, "tables": tables, "degraded": used == "pymupdf"}
    if not missing or not cfg["slow_track_enabled"]:
        return result

    engines = detect_pdf_engines(cfg)
    try:
        import pymupdf

        raw = raw or pdf_path.read_bytes()
        with PDF_LOCK, pymupdf.open(stream=raw, filetype="pdf") as source:
            count = len(source)
        missing = [n for n in missing if n <= count]
    except Exception:
        result["degraded"] = True
        return result

    recovered = {}
    excerpts = {}
    for engine in ("mineru", "docling", "pymupdf"):
        if not missing:
            break
        if not engines[f"{engine}_available"]:
            continue
        try:
            if engine == "pymupdf":
                texts, found = _run_pymupdf(raw, missing)
            else:
                with tempfile.TemporaryDirectory() as folder:
                    path = Path(folder) / "subset.pdf"
                    _make_subset(raw, missing, path)
                    if engine == "mineru":
                        cmd = engines["mineru_cmd"]
                        texts, found = _run_mineru(path, missing, cmd, cmd in (sys.executable, _mineru_python(cfg)))
                    else:
                        texts, found = _run_docling(path, missing)
        except Exception:
            result["degraded"] = True
            continue
        if not result["engine_used"]:
            result["engine_used"] = engine
        for n in missing:
            if found.get(n):
                excerpts[n] = found[n]
            text = texts.get(n, "").strip() or "\n\n".join(found.get(n, []))
            if text:
                recovered[n] = text
                result["engine_used"] = engine
        missing = [n for n in missing if n not in recovered]
    pages.update(recovered)
    tables.update(excerpts)
    if missing or result["engine_used"] == "pymupdf":
        result["degraded"] = True
    if cache_dir and recovered:
        save_layered_cache(
            cache_dir, sha256, slow_pages=recovered, tables=excerpts,
            meta={"slow_engine": result["engine_used"], "page_count": count},
        )
    return result
