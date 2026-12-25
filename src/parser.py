"""Multi-format document parser (PyMuPDF + HTML + TXT) and high-signal page slicer.

Reuses the proven normalization and IC/table verification primitives from
`factor-flow-benchmark/flow.py` when present in the workspace.
"""
from __future__ import annotations

import importlib.util
import re
import shutil
import subprocess
import sys
import unicodedata
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from bs4 import BeautifulSoup

from .db import sha256_bytes
from .formula_ocr import PDF_LOCK, read_images
from .odl_hybrid import refine_document_with_odl
from .pdf_pipeline import (
    DEFAULT_PDF_PARSER_CONFIG, detect_problem_pages, load_layered_cache,
    run_slow_track_pages, save_layered_cache, write_cache_text,
)

# Try importing upgraded factor-flow-benchmark/flow.py directly so our evidence
# verification stays 100% in sync with the team's 20/20 benchmarked gate.
_BENCH_FLOW_PATH = Path(__file__).resolve().parent.parent.parent / "factor-flow-benchmark" / "flow.py"
_bench_flow = None
if _BENCH_FLOW_PATH.is_file():
    _spec = importlib.util.spec_from_file_location("factor_flow_bench", _BENCH_FLOW_PATH)
    if _spec and _spec.loader:
        _mod = importlib.util.module_from_spec(_spec)
        try:
            _spec.loader.exec_module(_mod)
            _bench_flow = _mod
        except Exception:
            _bench_flow = None


def normalize(s: str) -> str:
    if _bench_flow is not None:
        return _bench_flow.normalize(s)
    return unicodedata.normalize("NFKC", s).replace("−", "-").replace("：", ":")


def compact(s: str) -> str:
    if _bench_flow is not None:
        return _bench_flow.compact(s)
    return "".join(normalize(s).split())


def _markdown_table_to_columns(quote: str) -> str:
    """Convert Markdown pipe rows into double-space columns for table_pairs matching."""
    out: list[str] = []
    for raw_line in quote.splitlines():
        line = raw_line.strip()
        if "|" in line:
            stripped = line.strip("|").strip()
            if stripped and set(stripped) <= set("-:| \t"):
                continue
            cells = [c.strip() for c in line.strip("|").split("|")]
            out.append("  ".join(cells))
        else:
            out.append(raw_line)
    return "\n".join(out)


def is_automatic_pair(quote: str, metric: str, value: str, factor_name: str | None = None) -> bool:
    if _bench_flow is not None:
        if bool(_bench_flow.is_automatic_pair(quote, metric, value, factor_name)):
            return True
        if "|" in quote:
            return bool(_bench_flow.is_automatic_pair(_markdown_table_to_columns(quote), metric, value, factor_name))
        return False
    # Fallback minimal check if benchmark/flow.py is unavailable
    return compact(metric).lower() in compact(quote).lower() and compact(value) in compact(quote)


METRIC_RE = (
    _bench_flow.METRIC
    if _bench_flow is not None
    else re.compile(r"(?<![A-Za-z0-9_])(?:rank[ \t_-]*)?IC(?:[ \t_-]*IR)?(?![A-Za-z0-9_])|秩?信息系数", re.I)
)
METHOD_RE = re.compile(
    r"构造|定义|计算公式|因子构建|因子计算|因子定义|指标构建|计算方式|计算步骤|"
    r"截面标准化|市值中性化|行业中性化|"
    r"factor construction|defined as|we define|lookback|formula|"
    r"cross-sectional|momentum|reversal|volatility|illiquidity|turnover|beta|idiosyncratic|"
    r"\\frac|\\sum|\\ln|eq\.|equation\s*\(\d+\)",
    re.I,
)
EMPIRICAL_RE = re.compile(
    r"Rank\s*IC|ICIR|信息系数|Sharpe|夏普比率|夏普|信息比率|多空年化|多空|"
    r"分层回测|分层|分组收益|十分组|五分组|年化超额|最大回撤|胜率|换手率|"
    r"t-stat|t-value|Fama-MacBeth|alpha|超额收益|Table\s+\d|表\s*\d",
    re.I,
)
CONCLUSION_CORE_RE = re.compile(
    r"结论|核心结论|总结|最终推荐因子|推荐因子|因子筛选总结|精选因子|核心因子|因子库|因子表现|"
    r"实测\s*IC|表\s*\d+.*因子|图\s*\d+.*因子|conclusion|summary of factors|recommended factors|selected factors",
    re.I,
)
NOISE_SECTION_RE = re.compile(r"^\s*(References|Bibliography|参考文献|Appendix\s+Tables|Acknowledgements)\b", re.I | re.M)
CN_NOISE_PAGE_RE = re.compile(
    r"免责声明|分析师声明|法律声明|投资评级说明|重要提示|证券研究报告.*目录|"
    r"风险提示.*不构成投资建议|版权所有|公司声明"
)
_LOW_SIGNAL_SOURCES = frozenset(
    ("cn_openalex", "cn_journal", "crossref_abstract", "openalex_reference")
)
_ABSTRACT_HEADER_RE = re.compile(
    r"^(?:Title|OpenAlex ID|DOI|Authors|CN Institutions|Published|URL|Referenced Works|"
    r"Work ID|Source|Date|Evidence Level|Market|Factor Name|Known Gaps):\s.*$",
    re.M,
)
_FORMULA_SIGNAL_RE = re.compile(
    r"=|\s/\s|[A-Za-z0-9_)\]]/[A-Za-z0-9_(\[]|std\(|log\(|sum\(|"
    r"因子构建|因子定义|计算公式|Rank\s*IC|ICIR|多空|分层|动量|反转|换手率|波动率",
    re.I,
)


@dataclass
class ParsedDocument:
    path: Path
    sha256: str
    pages: list[str]
    format: str
    ocr_needed: bool
    ocr_pages: dict[int, str] = field(default_factory=dict)
    parse_engine: str = "pymupdf"
    garbled_pages: list[int] = field(default_factory=list)
    slow_pages: dict[int, str] = field(default_factory=dict)
    tables: dict[int, list[str]] = field(default_factory=dict)
    odl_pages: list[int] = field(default_factory=list)
    odl_formulas: dict[int, list[str]] = field(default_factory=dict)
    odl_tables: dict[int, list[str]] = field(default_factory=dict)

    @property
    def page_count(self) -> int:
        return len(self.pages)


def _extract_pdf_pages(raw: bytes) -> list[str]:
    """Extract PDF pages with PyMuPDF first (no Poppler needed), fallback to pdftotext."""
    try:
        import pymupdf  # type: ignore

        with suppress(Exception):
            pymupdf.TOOLS.mupdf_display_errors(False)
            pymupdf.TOOLS.mupdf_display_warnings(False)
        doc = pymupdf.open(stream=raw, filetype="pdf")
        try:
            pages = [page.get_text("text") or "" for page in doc]
        finally:
            doc.close()
        return pages
    except Exception:
        exe = shutil.which("pdftotext")
        if not exe:
            raise
        out = subprocess.run(
            [exe, "-enc", "UTF-8", "-layout", "-", "-"],
            input=raw,
            capture_output=True,
            check=True,
            timeout=90,
        ).stdout
        return out.decode("utf-8-sig", errors="replace").removesuffix("\f").split("\f")


def _extract_html_pages(raw: bytes, chunk_chars: int = 3500) -> list[str]:
    try:
        html = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        html = raw.decode("gb18030", errors="replace")
    soup = BeautifulSoup(html, "lxml")
    for tag in soup(["script", "style", "nav", "footer", "header", "noscript", "aside"]):
        tag.decompose()
    text = soup.get_text("\n", strip=True)
    text = re.sub(r"\n{3,}", "\n\n", text)
    if not text:
        return [""]
    # Split long HTML articles into pseudo-pages for consistent page citations
    pages: list[str] = []
    buf: list[str] = []
    size = 0
    for para in text.split("\n"):
        if size + len(para) > chunk_chars and buf:
            pages.append("\n".join(buf))
            buf = [para]
            size = len(para)
        else:
            buf.append(para)
            size += len(para) + 1
    if buf:
        pages.append("\n".join(buf))
    return pages


def parse_document(
    path: Path | str, cache_dir: Path | None = None, *,
    pdf_cfg: dict[str, Any] | None = None, trigger_slow_track: bool = False,
    slow_page_hints: list[int] | None = None,
) -> ParsedDocument:
    """Parse PDF, HTML, or TXT into page-indexed normalized text with SHA-256 caching."""
    p = Path(path)
    raw = p.read_bytes()
    sha = sha256_bytes(raw)
    suffix = p.suffix.lower()

    is_pdf = suffix == ".pdf"
    cache = load_layered_cache(cache_dir, sha) if cache_dir and is_pdf else {}
    cache_file = (cache_dir / f"{sha}.txt") if cache_dir else None
    if cache.get("pages"):
        pages = cache["pages"]
    elif cache_file and cache_file.is_file():
        cached_text = cache_file.read_text(encoding="utf-8")
        pages = cached_text.split("\f")
    elif is_pdf:
        with PDF_LOCK:
            pages = _extract_pdf_pages(raw)
    elif suffix in (".html", ".htm"):
        pages = _extract_html_pages(raw)
    elif suffix in (".txt", ".md"):
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = raw.decode("gb18030", errors="replace")
        pages = text.removesuffix("\f").split("\f")
    else:
        raise ValueError(f"Unsupported document format: {suffix}")

    if not cache.get("pages"):
        pages = [normalize(pg) for pg in pages]
        if cache_file and not cache_file.is_file():
            write_cache_text(cache_file, "\f".join(pages))

    images = read_images(raw, pages, sha, cache_dir) if is_pdf else {}
    needed = not images and not any(len(pg.strip()) >= 40 for pg in pages)
    doc = ParsedDocument(p, sha, pages, suffix.lstrip("."), needed, images)
    if not is_pdf:
        return doc

    cfg = {**DEFAULT_PDF_PARSER_CONFIG, **(pdf_cfg or {})}
    limit = max(0, int(cfg["slow_track_max_pages"]))
    doc.garbled_pages = detect_problem_pages(
        pages, garbled_threshold=cfg["garbled_threshold"], max_pages=limit,
    )
    meta = cache.get("meta", {})
    if cache_dir and (not cache.get("pages") or meta.get("garbled_pages") != doc.garbled_pages):
        save_layered_cache(
            cache_dir, sha, pages if not cache.get("pages") else None,
            meta={"garbled_pages": doc.garbled_pages},
        )
    doc.slow_pages = cache.get("slow_pages", {})
    doc.tables = cache.get("tables", {})
    doc.parse_engine = meta.get("slow_engine") or meta.get("engine") or "pymupdf"
    automatic = cfg.get("auto_slow_on_ocr_or_garbled") and (needed or doc.garbled_pages)
    if cfg["slow_track_enabled"] and limit and (trigger_slow_track or automatic):
        hints = slow_page_hints or doc.garbled_pages or [1, 2]
        numbers = sorted({n for n in hints if 1 <= n <= doc.page_count})[:limit]
        result = run_slow_track_pages(p, raw, sha, numbers, cache_dir=cache_dir, cfg=cfg)
        doc.slow_pages.update(result["pages"])
        doc.tables.update(result["tables"])
        doc.parse_engine = result["engine_used"] or doc.parse_engine
    if doc.ocr_needed:
        for n, fast in enumerate(pages, 1):
            recovered = doc.slow_pages.get(n, "").strip()
            if any(table.strip() for table in doc.tables.get(n, [])) or (
                recovered and (doc.parse_engine != "pymupdf" or compact(recovered) != compact(fast))
            ):
                doc.ocr_needed = False
                break
    if cfg.get("odl_hybrid_enabled") and not doc.ocr_needed:
        odl_res = refine_document_with_odl(
            raw=raw,
            sha256=sha,
            pages=pages,
            garbled_pages=doc.garbled_pages,
            ocr_pages=doc.ocr_pages,
            cache_dir=cache_dir,
            cfg=cfg,
        )
        if not odl_res.get("degraded"):
            doc.odl_pages = list(odl_res.get("pages") or [])
            doc.odl_formulas = dict(odl_res.get("formulas") or {})
            doc.odl_tables = dict(odl_res.get("tables") or {})
            if doc.odl_formulas or doc.odl_tables:
                doc.parse_engine = "odl_hybrid"
    return doc


def is_low_signal_document(
    doc: ParsedDocument,
    article: dict[str, Any] | None = None,
) -> tuple[bool, str]:
    """0-Token gate: skip short abstract-only text files without any formula/factor signal."""
    if doc.format == "pdf":
        return False, ""
    full_text = "\n".join(doc.pages).strip()
    source_kind = str((article or {}).get("source_kind") or "")
    is_abstract = (
        "_abstract.txt" in doc.path.name.lower()
        or source_kind in _LOW_SIGNAL_SOURCES
    )
    if len(full_text) < 2800 and is_abstract:
        # Strip metadata header lines and URLs so `https://` or `DOI: 10.x/y` never fake `/`
        body = _ABSTRACT_HEADER_RE.sub("", full_text)
        body = re.sub(r"https?://\S+", "", body)
        has_signal = bool(
            METHOD_RE.search(body)
            or METRIC_RE.search(body)
            or EMPIRICAL_RE.search(body)
            or _FORMULA_SIGNAL_RE.search(body)
        )
        if not has_signal:
            return True, "纯摘要且无公式/因子定义信号，0-Token跳过"
    return False, ""


def score_page_signal(page_text: str, page_num: int, total_pages: int) -> float:
    """Heuristic zero-token relevance score for selecting factor-dense pages."""
    text = page_text.strip()
    conclusion_bonus = 4.5 if CONCLUSION_CORE_RE.search(text) else 0.0
    if len(text) < 60:
        return -1.0 + conclusion_bonus
    score = conclusion_bonus
    # Penalize pure reference pages near the end
    if page_num > max(2, int(total_pages * 0.7)) and NOISE_SECTION_RE.search(text[:300]):
        score -= 5.0
    if page_num == 1:
        score += 3.5  # Abstract / title / overview always valuable
    method_hits = len(METHOD_RE.findall(text))
    metric_hits = len(METRIC_RE.findall(text))
    emp_hits = len(EMPIRICAL_RE.findall(text))
    score += min(method_hits, 8) * 1.2
    score += min(metric_hits, 6) * 2.0
    score += min(emp_hits, 6) * 1.0
    # Formula density bonus (=, /, -, sum, fraction indicators)
    eq_hits = len(re.findall(r"[=≈]|∑|√|ln\(|log\(|std\(|mean\(", text))
    score += min(eq_hits, 8) * 0.6
    # Penalize Chinese broker boilerplate/disclaimer/cover/TOC pages
    if CN_NOISE_PAGE_RE.search(text):
        score -= 4.0 if (eq_hits == 0 and metric_hits == 0) else 1.5
    return score


def select_high_signal_pages(
    doc: ParsedDocument,
    *,
    max_pages: int = 6,
    max_chars: int = 14000,
) -> tuple[list[int], str]:
    """Select the highest-signal pages and format them with explicit [Page N] headers.

    Cuts LLM input token cost by 70-85% on 30-50 page academic PDFs while keeping
    exact page numbers for deterministic evidence verification.
    """
    if doc.ocr_needed:
        return [], ""

    pages = []
    for number, fast in enumerate(doc.pages, 1):
        body = doc.slow_pages.get(number, "").strip() or fast.strip()
        for table in doc.tables.get(number, []):
            if table.strip() and table.strip() not in body:
                body = (body + "\n\n" + table.strip()).strip()
        pages.append(body)

    # Use benchmark/flow.py select_snippets pages as priority anchors when available
    anchor_pages: set[int] = {1}
    if _bench_flow is not None:
        try:
            _, snippets = _bench_flow.select_snippets(pages, 4)
            for pg_no, _ in snippets:
                anchor_pages.add(int(pg_no))
        except Exception:
            pass

    scored = []
    for idx, pg in enumerate(pages, 1):
        if not pg and idx not in doc.ocr_pages:
            continue
        score = score_page_signal(pg + doc.ocr_pages.get(idx, ""), idx, doc.page_count)
        if idx in doc.ocr_pages:
            score += 5
        if idx in anchor_pages:
            score += 2.5
        if pg and (idx in doc.slow_pages or idx in doc.tables) and len(pg) < 60:
            score = max(score, 0.5)
        scored.append((score, idx))
    scored.sort(key=lambda item: (-item[0], item[1]))

    chosen_nums = sorted([idx for sc, idx in scored[:max_pages] if sc > 0] or [1])
    if doc.odl_formulas or doc.odl_tables:
        return _merge_odl_hybrid_pages(doc, pages, chosen_nums, max_pages=max_pages, max_chars=max_chars)
    parts: list[str] = []
    used_chars = 0
    final_pages: list[int] = []

    # Reserve space for images even when long native pages fill the input window.
    images = [n for n in chosen_nums if n in doc.ocr_pages]
    if images:
        allowance = max_chars if not any(pages) else max_chars // 3
        for n in images:
            label = f"\n===== [Page {n} / {doc.page_count}] [OCR unverified] =====\n"
            size = allowance // len(images) - len(label)
            if size > 0:
                block = label + doc.ocr_pages[n][:size]
                parts.append(block)
                used_chars += len(block)
                final_pages.append(n)
    for pg_no in chosen_nums:
        body = pages[pg_no - 1]
        if not body:
            continue
        header = f"\n===== [Page {pg_no} / {doc.page_count}] =====\n"
        remaining = max_chars - used_chars - len(header)
        if remaining <= 0:
            break
        if len(body) > remaining:
            marker = "\n...[truncated]..."
            if remaining <= len(marker):
                break
            body = body[:remaining-len(marker)] + marker
        parts.append(header + body)
        used_chars += len(header) + len(body)
        final_pages.append(pg_no)

    return sorted(set(final_pages)), "".join(parts).strip()


def _merge_odl_hybrid_pages(
    doc: ParsedDocument,
    pages: list[str],
    native_selected: list[int],
    *,
    max_pages: int,
    max_chars: int,
) -> tuple[list[int], str]:
    """Merge ODL-refined LaTeX formulas & Markdown tables with native page context.

    Follows the benchmarked priority budget (50% formulas, up to 62.5% formulas+tables,
    remaining budget distributed across selected pages around equation/table anchors).
    """
    refined = [p for p in doc.odl_pages if 1 <= p <= doc.page_count]
    if not refined:
        refined = sorted(set(doc.odl_formulas) | set(doc.odl_tables))
    order = list(dict.fromkeys(refined + native_selected))[:max_pages]
    if not order:
        order = native_selected[:max_pages] or [1]

    formula_limit = max(0, int(max_chars * 0.50))
    table_limit = max(0, int(max_chars * 0.625))
    parts: list[str] = []
    used = 0
    final_pages: list[int] = []

    def _add(chunk: str, limit: int, page: int) -> bool:
        nonlocal used
        if used + len(chunk) <= limit:
            parts.append(chunk)
            used += len(chunk)
            final_pages.append(page)
            return True
        return False

    formula_pages = list(dict.fromkeys(refined + sorted(doc.odl_formulas)))
    for page in formula_pages:
        for formula in doc.odl_formulas.get(page, []):
            _add(f"\n[Page {page}] Formula\n$$\n{formula}\n$$\n", formula_limit, page)

    table_pages = list(dict.fromkeys(refined + sorted(doc.odl_tables)))
    for page in table_pages:
        if used >= table_limit:
            break
        for table in doc.odl_tables.get(page, []):
            if used >= table_limit:
                break
            body = table[:1800]
            if len(table) > 1800:
                body = body.rsplit("\n", 1)[0] + "\n[...]"
            _add(f"\n[Page {page}] Table\n{body}\n", table_limit, page)

    for idx, page in enumerate(order):
        raw = pages[page - 1] or doc.ocr_pages.get(page, "")
        if not raw:
            continue
        section = f"\n===== [Page {page} / {doc.page_count}] =====\n"
        room = (max_chars - used) // (len(order) - idx)
        if room <= len(section):
            continue
        if len(raw) + len(section) > room:
            avail = room - len(section) - 12
            if avail <= 0:
                continue
            pos = next((i for i in (raw.find("="), raw.lower().find("table ")) if i >= 0), 0)
            start = max(0, min(len(raw) - avail, pos - room // 3))
            raw = ("[...] " if start else "") + raw[start:start + avail] + " [...]"
        _add(section + raw, max_chars, page)

    return sorted(set(final_pages or order)), "".join(parts).strip()
