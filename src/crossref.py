"""Optional Crossref abstract feed. No arbitrary publisher URLs are fetched."""
import json
import time
import re
from urllib.parse import urlencode
from bs4 import BeautifulSoup

from .db import sha256_bytes, sha256_text
from .ingest import _http_get


def ingest_crossref(store, folder, keyword, count, offset=0):
    folder.mkdir(parents=True, exist_ok=True)
    params = {"query.title": keyword, "rows": count, "sort": "published",
              "order": "desc", "filter": "has-abstract:true,type:journal-article",
              "select": "DOI,title,abstract,published"}
    if offset and int(offset) > 0:
        params["offset"] = int(offset)
    query = urlencode(params)
    items = json.loads(_http_get("https://api.crossref.org/works?" + query))["message"]["items"]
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
            published="-".join(str(v).zfill(2) for v in parts),
            url="https://doi.org/" + doi, local_path=str(path), sha256=sha256_bytes(body),
            status="READY")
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
                url = "https://api.crossref.org/works/" + quote(doi, safe="")
                items = [json.loads(_http_get(url))["message"]]
            else:
                url = "https://api.crossref.org/works?" + urlencode({"query.title":title,"rows":3})
                def norm(t):
                    return re.sub(r"\W", "", t.casefold())
                items = [i for i in json.loads(_http_get(url))["message"]["items"]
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

