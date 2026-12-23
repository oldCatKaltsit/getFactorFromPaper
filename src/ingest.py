"""Three-source deterministic article ingestor (arXiv q-fin + catalog seeds + local inbox/)."""
from __future__ import annotations

import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

from .article_filter import classify_article_metadata, is_abstract_only_record
from .cn_sources import CN_INBOX_CHANNELS
from .source_policy import article_fields
from .db import StateStore, sha256_bytes, sha256_text

USER_AGENT = "agentParaSearch/1.0 (https://github.com/oldCatKaltsit/getFactorFromPaper; mailto:quant-research@agentmatrix.local)"
ATOM_NS = {"atom": "http://www.w3.org/2005/Atom", "arxiv": "http://arxiv.org/schemas/atom"}
CN_ARXIV_KEYWORDS: list[str] = [
    "A-share",
    "CSI 300",
    "CSI 500",
    "Chinese stock",
    "China stock market",
    "Shanghai Stock Exchange",
    "Shenzhen Stock Exchange",
]
_CN_ARXIV_CATEGORIES: tuple[str, ...] = (
    "q-fin.PM", "q-fin.ST", "q-fin.TR", "q-fin.CP", "q-fin.GN", "q-fin.RM",
)
_CN_ARXIV_FACTOR_TERMS: tuple[str, ...] = (
    "factor", "return", "alpha", "momentum", "volatility", "portfolio",
)


_ARXIV_API_SEM = threading.Semaphore(2)
_ARXIV_PACE_LOCK = threading.Lock()
_ARXIV_NEXT: dict[str, float] = {}


def _pace_arxiv_host(url: str) -> None:
    host = urllib.parse.urlsplit(url).hostname
    interval = 1.8 if host == "export.arxiv.org" else 0.15
    with _ARXIV_PACE_LOCK:
        now = time.monotonic()
        slot = max(now, _ARXIV_NEXT.get(host, 0.0))
        _ARXIV_NEXT[host] = slot + interval
    if slot > now:
        time.sleep(slot - now)


def _http_get(url: str, timeout: int = 30) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def _http_get_retry(url: str, *, timeout: int = 30, retries: int = 2, base_wait: float = 12.0, on_progress=None) -> bytes:
    """Retry transient HTTP 429/503 responses politely (skipped when retries <= 0)."""
    for attempt in range(retries + 1):
        try:
            with _ARXIV_API_SEM:
                _pace_arxiv_host(url)
                if on_progress:
                    on_progress()
                return _http_get(url, timeout=timeout)
        except urllib.error.HTTPError as exc:
            if exc.code in (429, 503) and attempt < retries:
                hdr = (exc.headers or {}).get("Retry-After", "")
                wait_s = max(base_wait * (attempt + 1), float(hdr) if str(hdr).isdigit() else 0.0)
                wait_s = min(wait_s, 60.0)
                end = time.monotonic() + wait_s
                while time.monotonic() < end:
                    if on_progress:
                        on_progress()
                    time.sleep(min(2.0, max(0.0, end - time.monotonic())))
                continue
            raise
    raise RuntimeError("unreachable")


def ingest_arxiv(
    store: StateStore,
    download_dir: Path,
    *,
    categories: list[str],
    keywords: list[str],
    max_results: int = 30,
    download_pdf: bool = True,
    delay_sec: float = 3.1,
    start: int = 0,
    on_progress=None,
) -> dict[str, int]:
    """Query arXiv API for q-fin factor papers and optionally download open-access PDFs."""
    download_dir.mkdir(parents=True, exist_ok=True)
    cat_expr = " OR ".join(f"cat:{c}" for c in categories)
    kw_expr = " OR ".join(f'all:"{k}"' for k in keywords)
    search_query = f"({cat_expr}) AND ({kw_expr})"

    params = urllib.parse.urlencode(
        {
            "search_query": search_query,
            "start": start,
            "max_results": max_results,
            "sortBy": "submittedDate",
            "sortOrder": "descending",
        }
    )
    api_url = f"https://export.arxiv.org/api/query?{params}"
    xml_bytes = (
        _http_get_retry(api_url, timeout=30, retries=2, base_wait=12.0, on_progress=on_progress)
        if delay_sec > 0
        else _http_get(api_url, timeout=30)
    )
    root = ET.fromstring(xml_bytes)

    added = 0
    downloaded = 0
    skipped = 0
    failed = 0

    if root.tag != "{http://www.w3.org/2005/Atom}feed":
        raise ValueError("Invalid arXiv response")
    entries = root.findall("atom:entry", ATOM_NS)
    for entry in entries:
        if on_progress:
            on_progress()
        raw_id = (entry.findtext("atom:id", "", ATOM_NS) or "").strip()
        m = re.search(r"arxiv\.org/abs/([^\s/]+)", raw_id)
        arxiv_id = m.group(1) if m else sha256_text(raw_id)[:12]
        if not m or not re.fullmatch(r"\d{4}\.\d{4,5}(?:v\d+)?", arxiv_id):
            if "api/errors" in raw_id or not m:
                raise ValueError("arXiv rejected query")
            continue
        base_id = re.sub(r"v\d+$", "", arxiv_id)
        article_id = f"arxiv_{re.sub(r'[^A-Za-z0-9._-]', '_', base_id)}"

        if not store.needs_fulltext_upgrade(article_id):
            skipped += 1
            continue
        title = " ".join((entry.findtext("atom:title", "", ATOM_NS) or "").split())
        summary = " ".join((entry.findtext("atom:summary", "", ATOM_NS) or "").split())
        published = (entry.findtext("atom:published", "", ATOM_NS) or "")[:10]
        authors = "; ".join(
            (a.findtext("atom:name", "", ATOM_NS) or "").strip()
            for a in entry.findall("atom:author", ATOM_NS)
        )
        if title and not classify_article_metadata(
            title, summary=summary, source_kind="arxiv"
        ).keep:
            skipped += 1
            continue
        pdf_url = f"https://arxiv.org/pdf/{arxiv_id}.pdf"
        abs_url = f"https://arxiv.org/abs/{arxiv_id}"

        local_file = download_dir / f"{article_id}.pdf"
        abstract_file = download_dir / f"{article_id}_abstract.txt"
        sha = ""
        local_path = ""
        status = "PENDING"

        if download_pdf:
            if local_file.is_file() and local_file.stat().st_size > 1000:
                sha = sha256_bytes(local_file.read_bytes())
                local_path = str(local_file)
                status = "READY"
            else:
                try:
                    if delay_sec > 0:
                        _pace_arxiv_host(pdf_url)
                    pdf_bytes = _http_get(pdf_url, timeout=45)
                    if pdf_bytes[:4] == b"%PDF":
                        part = local_file.with_suffix(f".{threading.get_ident()}.part")
                        part.write_bytes(pdf_bytes)
                        part.replace(local_file)
                        sha = sha256_bytes(pdf_bytes)
                        local_path = str(local_file)
                        status = "READY"
                        downloaded += 1
                    else:
                        raise ValueError("Response is not a PDF")
                except Exception as exc:
                    if getattr(exc, "code", None) == 429:
                        raise
                    # Fallback: save abstract text cleanly so pipeline can inspect without crashing
                    abstract_file.write_text(
                        f"Title: {title}\nAuthors: {authors}\nPublished: {published}\nURL: {abs_url}\n\nAbstract:\n{summary}\n",
                        encoding="utf-8",
                    )
                    sha = sha256_bytes(abstract_file.read_bytes())
                    local_path = str(abstract_file)
                    status = "UNVERIFIED"
                    failed += 1
        else:
            abstract_file.write_text(
                f"Title: {title}\nAuthors: {authors}\nPublished: {published}\nURL: {abs_url}\n\nAbstract:\n{summary}\n",
                encoding="utf-8",
            )
            sha = sha256_bytes(abstract_file.read_bytes())
            local_path = str(abstract_file)
            status = "UNVERIFIED"

        if local_path:
            status = (
                "UNVERIFIED"
                if is_abstract_only_record(local_path=local_path, source_kind="arxiv")
                else "READY"
            )

        is_new = store.upsert_article(
            article_id=article_id,
            work_id=f"arXiv:{arxiv_id}",
            source_kind="arxiv",
            **article_fields("arxiv", title, "arXiv q-fin", abs_url, authors),
            title=title,
            authors=authors,
            institution="arXiv q-fin",
            published=published,
            url=abs_url,
            local_path=local_path,
            sha256=sha,
            status=status,
        )
        if is_new:
            added += 1
        else:
            skipped += 1

    return {"added": added, "downloaded": downloaded, "skipped": skipped, "fallback_abstract": failed, "received": len(entries)}


def ingest_cn_arxiv(
    store: StateStore,
    download_dir: Path,
    *,
    keywords: list[str] | None = None,
    max_results: int = 20,
    start: int = 0,
    delay_sec: float = 3.1,
    on_progress=None,
) -> dict[str, int]:
    """Query arXiv q-fin for China/A-share quantitative factor papers (full-text PDF only)."""
    download_dir.mkdir(parents=True, exist_ok=True)
    cn_terms = keywords if keywords else CN_ARXIV_KEYWORDS
    cat_expr = " OR ".join(f"cat:{c}" for c in _CN_ARXIV_CATEGORIES)
    cn_expr = " OR ".join(f'all:"{k}"' for k in cn_terms)
    factor_expr = " OR ".join(f'all:"{t}"' for t in _CN_ARXIV_FACTOR_TERMS)
    search_query = f"({cat_expr}) AND ({cn_expr}) AND ({factor_expr})"

    params = urllib.parse.urlencode(
        {
            "search_query": search_query,
            "start": start,
            "max_results": max_results,
            "sortBy": "submittedDate",
            "sortOrder": "descending",
        }
    )
    api_url = f"https://export.arxiv.org/api/query?{params}"
    xml_bytes = (
        _http_get_retry(api_url, timeout=30, retries=2, base_wait=12.0, on_progress=on_progress)
        if delay_sec > 0
        else _http_get(api_url, timeout=30)
    )
    root = ET.fromstring(xml_bytes)

    if root.tag != "{http://www.w3.org/2005/Atom}feed":
        raise ValueError("Invalid arXiv response")
    entries = root.findall("atom:entry", ATOM_NS)

    added = 0
    downloaded = 0
    skipped = 0
    failed = 0
    skipped_no_pdf = 0

    for entry in entries:
        if on_progress:
            on_progress()
        raw_id = (entry.findtext("atom:id", "", ATOM_NS) or "").strip()
        m = re.search(r"arxiv\.org/abs/([^\s/]+)", raw_id)
        arxiv_id = m.group(1) if m else sha256_text(raw_id)[:12]
        if not m or not re.fullmatch(r"\d{4}\.\d{4,5}(?:v\d+)?", arxiv_id):
            if "api/errors" in raw_id or not m:
                raise ValueError("arXiv rejected query")
            continue
        base_id = re.sub(r"v\d+$", "", arxiv_id)
        clean_id = re.sub(r"[^A-Za-z0-9._-]", "_", base_id)
        article_id = f"arxiv_{clean_id}"

        if not store.needs_fulltext_upgrade(article_id) or not store.needs_fulltext_upgrade(f"cn_arxiv_{clean_id}"):
            skipped += 1
            continue

        title = " ".join((entry.findtext("atom:title", "", ATOM_NS) or "").split())
        summary = " ".join((entry.findtext("atom:summary", "", ATOM_NS) or "").split())
        published = (entry.findtext("atom:published", "", ATOM_NS) or "")[:10]
        authors = "; ".join(
            (a.findtext("atom:name", "", ATOM_NS) or "").strip()
            for a in entry.findall("atom:author", ATOM_NS)
        )
        if title and not classify_article_metadata(
            title, summary=summary, source_kind="cn_arxiv"
        ).keep:
            skipped += 1
            continue
        pdf_url = f"https://arxiv.org/pdf/{arxiv_id}.pdf"
        abs_url = f"https://arxiv.org/abs/{arxiv_id}"

        local_file = download_dir / f"{article_id}.pdf"
        sha = ""
        if local_file.is_file() and local_file.stat().st_size > 1000:
            existing = local_file.read_bytes()
            if existing[:4] == b"%PDF":
                sha = sha256_bytes(existing)

        if not sha:
            try:
                if delay_sec > 0:
                    _pace_arxiv_host(pdf_url)
                pdf_bytes = _http_get(pdf_url, timeout=45)
                if pdf_bytes[:4] != b"%PDF":
                    raise ValueError("Response is not a PDF")
                part = local_file.with_suffix(f".{threading.get_ident()}.part")
                part.write_bytes(pdf_bytes)
                part.replace(local_file)
                sha = sha256_bytes(pdf_bytes)
                downloaded += 1
            except Exception as exc:
                if getattr(exc, "code", None) == 429:
                    raise
                failed += 1
                skipped_no_pdf += 1
                continue

        is_new = store.upsert_article(
            article_id=article_id,
            work_id=f"arXiv:{arxiv_id}",
            source_kind="cn_arxiv",
            region="cn",
            source_type="cn_academic",
            priority_weight=1.8,
            title=title,
            authors=authors,
            institution="arXiv q-fin (CN)",
            published=published,
            url=abs_url,
            local_path=str(local_file),
            sha256=sha,
            status="READY",
        )
        if is_new:
            added += 1
        else:
            skipped += 1

    return {
        "added": added,
        "downloaded": downloaded,
        "skipped": skipped,
        "failed": failed,
        "skipped_no_pdf": skipped_no_pdf,
        "received": len(entries),
    }


def ingest_catalog_seeds(
    store: StateStore,
    catalog_path: Path,
    download_dir: Path,
    *,
    try_download_pdf: bool = True,
) -> dict[str, int]:
    """Import verified literature & broker leads from factor-flow-benchmark/datasets/literature_catalog.json."""
    download_dir.mkdir(parents=True, exist_ok=True)
    catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
    entries: list[dict[str, Any]] = list(catalog.get("papers", [])) + list(catalog.get("brokers", []))

    added = 0
    downloaded = 0
    summary_only = 0

    for item in entries:
        article_id = f"cat_{item['id']}"
        if store.has_article(article_id):
            continue
        title = item.get("title", "")
        authors = "; ".join(item.get("authors", []))
        institution = item.get("institution", "")
        published = item.get("published", "")
        url = item.get("url", "")
        work_id = item.get("work_id", item["id"])

        local_path = ""
        sha = ""
        if try_download_pdf:
            pdf_urls = [u for u in [url, *item.get("alternate_urls", [])] if u.lower().endswith(".pdf")]
            for pdf_u in pdf_urls:
                target = download_dir / f"{article_id}.pdf"
                if target.is_file() and target.stat().st_size > 1000:
                    local_path = str(target)
                    sha = sha256_bytes(target.read_bytes())
                    break
                try:
                    raw = _http_get(pdf_u, timeout=30)
                    if raw[:4] == b"%PDF":
                        target.write_bytes(raw)
                        local_path = str(target)
                        sha = sha256_bytes(raw)
                        downloaded += 1
                        break
                except Exception:
                    continue

        if not local_path:
            # Materialize verified structured quote card as clean UTF-8 txt (zero fabricated pages)
            txt_path = download_dir / f"{article_id}_lead.txt"
            lines = [
                f"Title: {title}",
                f"Work ID: {work_id}",
                f"Institution: {institution}",
                f"Authors: {authors}",
                f"Published: {published}",
                f"URL: {url}",
                f"Market: {item.get('market', '')} | Period: {item.get('period', '')}",
                f"Factor Name: {item.get('factor_name', '')}",
                "",
                "Definition Quote:",
                item.get("definition_quote", ""),
                "",
                "Metrics Quote:",
                item.get("metrics_quote", ""),
                "",
                f"Evidence Level: {item.get('evidence_level', '')}",
                f"Known Gaps: {item.get('gaps', '')}",
            ]
            txt_path.write_text("\n".join(lines), encoding="utf-8")
            local_path = str(txt_path)
            sha = sha256_bytes(txt_path.read_bytes())
            summary_only += 1

        if store.upsert_article(
            article_id=article_id,
            work_id=work_id,
            source_kind="catalog",
            **article_fields("catalog", title, institution, url, authors),
            title=title,
            authors=authors,
            institution=institution,
            published=published,
            url=url,
            local_path=local_path,
            sha256=sha,
            status="READY",
        ):
            added += 1

    return {"added": added, "downloaded_pdf": downloaded, "summary_cards": summary_only}


def ingest_inbox(store: StateStore, inbox_dir: Path) -> dict[str, int]:
    """Scan local inbox/ folder for dropped PDF, HTML, TXT, or MD reports (7x24 watch hook)."""
    inbox_dir.mkdir(parents=True, exist_ok=True)
    added = 0
    skipped = 0
    for path in sorted(inbox_dir.rglob("*")):
        if not path.is_file() or path.suffix.lower() not in (".pdf", ".txt", ".md", ".html", ".htm"):
            continue
        if not path.resolve().is_relative_to(inbox_dir.resolve()):
            continue
        parts = path.relative_to(inbox_dir).parts
        source = parts[0].lower() if len(parts) > 1 else ""
        channels = {"fxbaogao","hibor","eastmoney","yanbaocool","robo","wind",
                    "ths","bloomberg","cninfo","scholar","other", *CN_INBOX_CHANNELS}
        channel = "inbox_" + source if source in channels else "inbox"
        raw = path.read_bytes()
        sha = sha256_bytes(raw)
        article_id = f"inbox_{sha[:12]}"
        is_new = store.upsert_article(
            article_id=article_id,
            work_id=f"local:{path.name}",
            source_kind=channel,
            **article_fields(channel, path.stem, "local_inbox"),
            title=path.stem,
            institution="local_inbox",
            local_path=str(path.resolve()),
            sha256=sha,
            status="READY",
        )
        if is_new:
            added += 1
        else:
            skipped += 1
    return {"added": added, "skipped": skipped}
