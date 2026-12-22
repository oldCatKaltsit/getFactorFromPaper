"""Optional Crossref abstract feed. No arbitrary publisher URLs are fetched."""
import json
import os
import random
import re
import threading
import time
import urllib.error
from urllib.parse import urlencode
from bs4 import BeautifulSoup

from .article_filter import classify_article_metadata
from .source_policy import article_fields
from .db import sha256_bytes, sha256_text
from .ingest import _http_get

_CR_MAX_INFLIGHT = 3
_CR_MIN_INTERVAL_SEC = 0.45
_CR_SEM = threading.Semaphore(_CR_MAX_INFLIGHT)
_CR_PACE_LOCK = threading.Lock()
_CR_NEXT_ALLOWED = 0.0


def _crossref_mailto() -> str:
    return (os.environ.get("CROSSREF_MAILTO") or "quant-research@agentmatrix.local").strip()


def _pace_crossref() -> None:
    """Serialize request starts with polite spacing so multi-scout bursts never trip 429/proxy resets."""
    global _CR_NEXT_ALLOWED
    while True:
        with _CR_PACE_LOCK:
            now = time.monotonic()
            wait = _CR_NEXT_ALLOWED - now
            if wait <= 0:
                _CR_NEXT_ALLOWED = now + _CR_MIN_INTERVAL_SEC
                return
        time.sleep(min(wait, 2.0))


def _push_backoff(seconds: float) -> None:
    """Coordinate sibling Crossref scouts to back off together whenever a 429/503 is observed."""
    global _CR_NEXT_ALLOWED
    with _CR_PACE_LOCK:
        target = time.monotonic() + max(0.5, float(seconds))
        if target > _CR_NEXT_ALLOWED:
            _CR_NEXT_ALLOWED = target


def _crossref_get(url: str, *, retries: int = 3, base_wait: float = 2.0) -> bytes:
    """Fetch Crossref API politely with bounded concurrency, pacing, and 429/URLError retry."""
    for attempt in range(retries + 1):
        _pace_crossref()
        with _CR_SEM:
            try:
                return _http_get(url)
            except urllib.error.HTTPError as exc:
                if exc.code in (429, 500, 502, 503, 504) and attempt < retries:
                    hdr = (exc.headers or {}).get("Retry-After", "")
                    hdr_s = float(hdr) if str(hdr).isdigit() else 0.0
                    wait_s = min(30.0, max(base_wait * (2 ** attempt), hdr_s) + random.uniform(0.2, 0.8))
                    _push_backoff(wait_s)
                    time.sleep(wait_s)
                    continue
                raise
            except (urllib.error.URLError, TimeoutError, OSError):
                if attempt < retries:
                    wait_s = min(20.0, base_wait * (2 ** attempt) + random.uniform(0.2, 0.8))
                    _push_backoff(min(wait_s, 3.0))
                    time.sleep(wait_s)
                    continue
                raise
    raise RuntimeError("unreachable")


def ingest_crossref(store, folder, keyword, count, offset=0):
    folder.mkdir(parents=True, exist_ok=True)
    params = {"query.title": keyword, "rows": count, "sort": "published",
              "order": "desc", "filter": "has-abstract:true,type:journal-article",
              "select": "DOI,title,abstract,published",
              "mailto": _crossref_mailto()}
    if offset and int(offset) > 0:
        params["offset"] = int(offset)
    query = urlencode(params)
    items = json.loads(_crossref_get("https://api.crossref.org/works?" + query))["message"]["items"]
    return _save_items(store, folder, items)


_NON_FINANCE_RE = re.compile(
    r"\b(spatial equity|social equity|health equity|gender equity|climate|urban|disaster|"
    r"contractual equity|remedial|dispute resolution|hospital|patient|housing|municipality|"
    r"stock-renewal|livestock|fishery|carbon stock|forest stock|seed stock)\b",
    re.I,
)
_FINANCE_CORE_RE = re.compile(
    r"\b(asset pricing|stock return|stock returns|equity return|equity returns|alpha factor|"
    r"cross-sectional return|fama[- ]french|fama[- ]macbeth|sharpe ratio|information coefficient|"
    r"rank ic|idiosyncratic volatility|momentum factor|reversal factor|factor investing|"
    r"quantitative trading|stock market|a-share|crsp|csi\s*300|s&p\s*500)\b",
    re.I,
)


def _save_items(store, folder, items, filter_topic=True):
    folder.mkdir(parents=True, exist_ok=True)
    added = usable = 0
    for item in items:
        doi = item.get("DOI", "").strip().lower()
        title = (item.get("title") or [""])[0]
        abstract = BeautifulSoup(item.get("abstract") or "", "html.parser").get_text(" ", strip=True)
        combined = title + " " + abstract
        if not doi or len(abstract) < 150:
            continue
        if filter_topic and (_NON_FINANCE_RE.search(combined) or not _FINANCE_CORE_RE.search(combined)):
            continue
        if filter_topic and not classify_article_metadata(
            title, summary=abstract, source_kind="crossref_abstract"
        ).keep:
            continue
        usable += 1
        article_id = "crossref_" + sha256_text(doi)[:24]
        if store.has_article(article_id):
            continue
        path = folder / (article_id + ".txt")
        body = f"Title: {title}\nDOI: {doi}\nAbstract only:\n{abstract}".encode()
        path.write_bytes(body)
        parts = item.get("published", {}).get("date-parts", [[]])[0]
        added += store.upsert_article(
            article_id, doi, "crossref_abstract", title,
            **article_fields("crossref_abstract", title),
            published="-".join(str(v).zfill(2) for v in parts),
            url="https://doi.org/" + doi, local_path=str(path), sha256=sha256_bytes(body),
            status="UNVERIFIED")
    return {"received": len(items), "added": added, "usable": usable}


def ingest_bibtex(store, folder, inbox):
    """Resolve simple Scholar BibTeX records via DOI or exact normalized title."""
    from urllib.parse import quote

    added = missing = checked = 0
    for bib in sorted(inbox.rglob("*.bib")):
        for entry in re.split(r"(?m)^\s*@\w+\s*[\{(]", bib.read_text("utf-8-sig"))[1:]:
            def field(name):
                match = re.search(r'(?im)^\s*'+name+r'\s*=\s*["{](.*?)["}]\s*,?\s*$', entry)
                return match.group(1).strip() if match else ""
            title, doi = field("title"), field("doi").lower()
            if not (title or doi):
                missing += 1
                continue
            key = sha256_text(doi or title)
            with store.transaction() as conn:
                conn.execute("CREATE TABLE IF NOT EXISTS bib_checked (id TEXT PRIMARY KEY)")
                if conn.execute("SELECT 1 FROM bib_checked WHERE id=?", (key,)).fetchone():
                    continue
            if checked >= 10:
                return dict(added=added, unresolved=missing, checked=checked)
            time.sleep(1.1)
            checked += 1
            if doi:
                url = "https://api.crossref.org/works/" + quote(doi, safe="") + "?" + urlencode({"mailto": _crossref_mailto()})
                items = [json.loads(_crossref_get(url))["message"]]
            else:
                url = "https://api.crossref.org/works?" + urlencode({"query.title": title, "rows": 3, "mailto": _crossref_mailto()})
                def norm(t):
                    return re.sub(r"\W", "", t.casefold())
                items = [i for i in json.loads(_crossref_get(url))["message"]["items"]
                         if norm((i.get("title") or [""])[0]) == norm(title)]
            if len(items) == 1:
                res = _save_items(store, folder, items, filter_topic=False)
                added += res["added"]
                missing += int(not res["usable"])
            else:
                missing += 1
            with store.transaction() as conn:
                conn.execute("INSERT OR IGNORE INTO bib_checked VALUES (?)", (key,))
    return dict(added=added, unresolved=missing, checked=checked)

