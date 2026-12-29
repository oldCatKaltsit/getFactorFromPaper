from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
import time
import urllib.request
from contextlib import nullcontext
from email.utils import parsedate_to_datetime
from http.client import HTTPException
from itertools import zip_longest
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit

from . import PACKAGE_ROOT
from .article_filter import classify_article_metadata, is_abstract_only_record
from .db import sha256_bytes, sha256_text

CN_ACADEMIC_KEYWORDS: list[str] = [
    "A-share alpha factor", "A-share multi-factor", "CSI 300 factor model",
    "CSI 500 stock return", "A-share momentum factor", "A-share reversal factor",
    "A-share idiosyncratic volatility", "A-share stock liquidity factor",
    "cross-sectional asset pricing China", "quantitative stock selection China",
    "earnings surprise A-share", "machine learning alpha factor China",
    "量化选股", "多因子", "量价因子", "选股因子", "指数增强", "行业轮动",
    "反转因子", "动量因子", "波动率因子", "A股因子模型",
]
CN_TOP_JOURNAL_ISSNS: tuple[str, ...] = (
    "1002-7246", "1002-5502", "1000-6788", "1003-207X", "1007-9807", "1000-3894",
)

_WORKS = "https://api.openalex.org/works"
CN_SUBFIELDS = "primary_topic.subfield.id:subfields/2003|subfields/2002|subfields/1702"
LAB_PRIORITY = 2.2
_FIELDS = ("id,doi,title,publication_date,abstract_inverted_index,open_access,"
           "primary_location,best_oa_location,locations,authorships,referenced_works")
_FINANCE = re.compile(
    r"选股|多因子|量价因子|动量因子|反转因子|波动率因子|基本面因子|因子挖掘|因子构建|因子模型|"
    r"资产定价|量化选股|量化投资|量化交易|指数增强|行业轮动|截面收益|超额收益|"
    r"股票收益|股市收益|收益率预测|A股.*(?:因子|选股|动量|反转|波动|收益)|沪深300|中证500|中证1000|"
    r"\b(?:a[- ]shares?|csi\s*(?:300|500|1000)|alpha factors?|"
    r"factor (?:investing|models?|portfolios?|premia|pricing)|multi[- ]factor|"
    r"cross[- ]sectional (?:stock |equity |asset )?returns?|"
    r"stock (?:return|returns|momentum|reversal|liquidity|volatility|selection)|"
    r"equity (?:return|returns|premium|premia|factor)|expected (?:stock |equity )?returns?|"
    r"return predictability|idiosyncratic volatility|earnings surprise|"
    r"fama[- ](?:french|macbeth)|asset pricing|quantitative (?:investing|investment|trading)|"
    r"sharpe ratio|etfs?|exchange[- ]traded funds?)\b",
    re.I,
)
_NOISE = re.compile(
    r"新质生产力|绿色金融|碳中和|碳排放|蓝碳|碳市场|气候变化|气候风险|重污染|数字化转型|"
    r"中小企业|乡村振兴|供应链金融|企业治理|ESG评级|可持续发展|"
    r"临床|疾病|基因|生物学|地理|材料|土壤|生态|细胞|病患|"
    r"\b(?:new quality productive|green finance|green innovation|green investor|"
    r"carbon (?:emission|market|neutral|stocks?)|blue carbon|climate (?:change|transition|risk)|"
    r"sustainability|sustainable development|esg (?:rating|reporting|performance)|"
    r"digital transformation|sme development|corporate governance|rural|agriculture|supply chain|"
    r"clinical|patients?|disease|medical|biology|genetic|genome|protein|cancer|cells?|"
    r"geograph\w*|materials?|soil|forest|fish stocks?|livestock|biodiversity|"
    r"high[- ]frequency|algorithmic trading|limit order book|market microstructure|"
    r"高频|微结构|做市|"
    r"benchmark for|fineval|mm-fineval)\b",
    re.I,
)
_HARD_FACTOR = re.compile(
    r"alpha factors?|multi[- ]factor|factor models?|量价因子|多因子|选股因子",
    re.I,
)
_PACE_LOCK = threading.Lock()
_NEXT_REQUEST: dict[str, float] = {}
_OA_API_SEM = threading.Semaphore(3)
_RATE_LIMITED_UNTIL = 0.0
_CONSECUTIVE_429 = 0
_UPGRADE_TRIED: dict[str, float] = {}
_UPGRADE_LOCK = threading.Lock()


def is_openalex_cooling_down() -> bool:
    with _PACE_LOCK:
        return time.monotonic() < _RATE_LIMITED_UNTIL


def reset_rate_limit_cooldown() -> None:
    """Clear the shared OpenAlex 429 cooldown timer (for tests)."""
    global _RATE_LIMITED_UNTIL, _CONSECUTIVE_429
    with _PACE_LOCK:
        _RATE_LIMITED_UNTIL = 0.0
        _CONSECUTIVE_429 = 0


def reconstruct_abstract(inverted_index: dict[str, list[int]] | None) -> str:
    words = {}
    for word, positions in (inverted_index or {}).items():
        if not isinstance(positions, list):
            continue
        for index in positions:
            if type(index) is int and index >= 0:
                words[index] = word
    return " ".join(words[i] for i in sorted(words)).strip()


def _mailto():
    return (os.getenv("OPENALEX_MAILTO") or os.getenv("CROSSREF_MAILTO")
            or "quant-research@agentmatrix.local").strip()


def _api_key():
    return (os.getenv("OPENALEX_API_KEY") or "").strip()


def _retry_delay(header, attempt):
    if header:
        try:
            return max(0, float(header))
        except ValueError:
            try:
                return max(0, parsedate_to_datetime(header).timestamp() - time.time())
            except (ValueError, TypeError, OverflowError):
                pass
    return 2 ** attempt


def _paced_read(request, limit, is_api):
    global _CONSECUTIVE_429, _RATE_LIMITED_UNTIL
    url = request.full_url
    host = urlsplit(url).netloc.lower()
    if is_api and is_openalex_cooling_down():
        raise HTTPError(url, 429, "OpenAlex shared cooldown active", {}, None)
    with _OA_API_SEM if is_api else nullcontext():
        if host == "arxiv.org":
            from .ingest import _pace_arxiv_host
            _pace_arxiv_host(url)
        else:
            with _PACE_LOCK:
                now = time.monotonic()
                if is_api and now < _RATE_LIMITED_UNTIL:
                    raise HTTPError(url, 429, "OpenAlex shared cooldown active", {}, None)
                slot = max(now, _NEXT_REQUEST.get(host, 0.0))
                api_interval = 0.25 if _api_key() else 1.0
                _NEXT_REQUEST[host] = slot + (api_interval if is_api else 0.05)
            if slot > now:
                time.sleep(slot - now)
        if is_api and is_openalex_cooling_down():
            raise HTTPError(url, 429, "OpenAlex shared cooldown active", {}, None)
        try:
            with urllib.request.urlopen(request, timeout=15 if is_api else 10) as response:
                final_url = getattr(response, "url", url)
                if isinstance(final_url, str) and urlsplit(final_url).scheme != "https":
                    raise ValueError("Expected HTTPS")
                data = response.read(limit + 1)
                if is_api and getattr(response, "status", 200) == 200:
                    with _PACE_LOCK:
                        _CONSECUTIVE_429 = 0
                if len(data) > limit:
                    raise ValueError("Source file exceeds size limit")
                return data
        except HTTPError as exc:
            if is_api and exc.code == 429:
                header_delay = _retry_delay((exc.headers or {}).get("Retry-After"), 0) if (exc.headers or {}).get("Retry-After") else 0.0
                with _PACE_LOCK:
                    _CONSECUTIVE_429 += 1
                    base_delay = (30, 90, 240)[min(_CONSECUTIVE_429, 3) - 1]
                    delay = min(1800.0, max(float(base_delay), float(header_delay)))
                    _RATE_LIMITED_UNTIL = time.monotonic() + delay
            raise


def _fetch(url, limit):
    is_api = urlsplit(url).hostname == "api.openalex.org"
    max_attempts = 3 if is_api else 1
    request = urllib.request.Request(url, headers={
        "User-Agent": f"FactorResearchBot/1.0 (mailto:{_mailto()})",
    })
    for attempt in range(max_attempts):
        try:
            return _paced_read(request, limit, is_api)
        except HTTPError as exc:
            delay = _retry_delay((exc.headers or {}).get("Retry-After"), attempt)
            exc.close()
            if attempt == max_attempts - 1 or not 500 <= exc.code < 600:
                raise
            time.sleep(min(delay, 10.0))
        except (URLError, TimeoutError, HTTPException, OSError):
            if attempt == max_attempts - 1:
                raise
            time.sleep(1.5 * (attempt + 1))


def _query(path="", **params):
    params.update(mailto=_mailto(), select=_FIELDS)
    key = _api_key()
    if key:
        params["api_key"] = key
    return json.loads(_fetch(_WORKS + path + "?" + urlencode(params), 16_000_000))


def _work_id(value):
    match = re.fullmatch(r"(?:https?://openalex\.org/)?(W[0-9]+)", str(value or ""), re.I)
    return match.group(1).upper() if match else ""


def _doi(value):
    return re.sub(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", "", (value or "").strip().lower())


def _authors(item):
    authors = []
    institutions = []
    for entry in item.get("authorships") or []:
        name = (entry.get("author") or {}).get("display_name")
        if name:
            authors.append(name)
        for org in entry.get("institutions") or []:
            name = org.get("display_name")
            if org.get("country_code") == "CN" and name and name not in institutions:
                institutions.append(name)
    return ", ".join(authors), ", ".join(institutions)


def _oa_pdf(item):
    location = item.get("primary_location") or {}
    best_oa = item.get("best_oa_location") or {}
    access = item.get("open_access") or {}
    if access.get("is_oa") is False:
        return None
    candidates: list[str | None] = [
        location.get("pdf_url") if location.get("is_oa") is not False else None,
        best_oa.get("pdf_url") if best_oa.get("is_oa") is not False else None,
    ]
    for loc in item.get("locations") or []:
        if isinstance(loc, dict) and loc.get("is_oa") is not False and loc.get("pdf_url"):
            candidates.append(loc.get("pdf_url"))
    candidates.append(access.get("oa_url"))
    unique_urls = [u for u in dict.fromkeys(candidates) if u][:2]
    for url in unique_urls:
        try:
            parts = urlsplit(url)
            if parts.scheme != "https" or not parts.hostname or parts.username is not None:
                continue
            arxiv = parts.hostname in ("arxiv.org", "www.arxiv.org") and parts.path.startswith("/pdf/")
            if not (parts.path.lower().endswith(".pdf") or arxiv):
                continue
            raw = _fetch(url, 25_000_000)
            if raw.startswith(b"%PDF"):
                return raw
        except (ValueError, OSError, HTTPException):
            continue
    return None


def _upgrade_candidates(store, limit, *, reserve=False, domestic_only: bool = False):
    if limit <= 0:
        return []
    query = """SELECT article_id, work_id FROM articles WHERE status='UNVERIFIED'
               AND (work_id GLOB 'arXiv:?*' OR (work_id GLOB '10.*' AND ?))"""
    if domestic_only:
        query += " AND region='cn'"
    candidates = []
    include_doi = not is_openalex_cooling_down()
    with store.transaction() as conn, _UPGRADE_LOCK:
        now = time.monotonic()
        while _UPGRADE_TRIED:
            oldest = next(iter(_UPGRADE_TRIED))
            if now - _UPGRADE_TRIED[oldest] < 1800:
                break
            del _UPGRADE_TRIED[oldest]
        for aid, work_id in conn.execute(query, (include_doi,)):
            if aid in _UPGRADE_TRIED:
                continue
            candidates.append((aid, work_id))
            if reserve:
                _UPGRADE_TRIED[aid] = now
            if len(candidates) >= limit:
                break
    return candidates


def upgrade_unverified_articles(store, download_dir: Path, *, limit: int = 8,
                                on_progress=None, domestic_only: bool = False) -> dict[str, int]:
    result = dict(checked=0, upgraded=0, skipped=0, failed=0)
    batch = _upgrade_candidates(store, limit, reserve=True, domestic_only=domestic_only)
    unstarted = {aid for aid, _ in batch}
    try:
        for aid, work_id in batch:
            if on_progress:
                on_progress()
            if work_id.startswith("10.") and is_openalex_cooling_down():
                continue
            unstarted.remove(aid)
            result["checked"] += 1
            try:
                if work_id.startswith("arXiv:"):
                    arxiv_id = quote(work_id[6:], safe="/")
                    raw = _fetch(f"https://arxiv.org/pdf/{arxiv_id}.pdf", 25_000_000)
                else:
                    work = _query("/https://doi.org/" + quote(work_id, safe="/"))
                    raw = _oa_pdf(work)
                if not raw or not raw.startswith(b"%PDF"):
                    result["skipped"] += 1
                    continue
                if Path(aid).name != aid or ":" in aid:
                    raise ValueError("Invalid article filename")
                download_dir.mkdir(parents=True, exist_ok=True)
                path = download_dir / f"{aid}.pdf"
                path.write_bytes(raw)
                digest = sha256_bytes(raw)
                with store.transaction() as conn:
                    if not conn.execute(
                        "SELECT 1 FROM articles WHERE article_id=? AND status='UNVERIFIED'", (aid,)
                    ).fetchone():
                        result["skipped"] += 1
                        continue
                    store.update_article_status(aid, "READY", local_path=str(path), sha256=digest)
                result["upgraded"] += 1
            except (OSError, HTTPException, ValueError, TypeError, AttributeError, sqlite3.Error):
                result["failed"] += 1
    finally:
        with _UPGRADE_LOCK:
            for aid in unstarted:
                _UPGRADE_TRIED.pop(aid, None)
    return result


def _save_work(store, folder, item, kind, download_pdf, *, require_pdf: bool = False,
               priority_weight: float | None = None):
    wid = _work_id(item.get("id"))
    title = (item.get("title") or "").strip()
    abstract = reconstruct_abstract(item.get("abstract_inverted_index"))
    text = title + " " + abstract
    if not wid or not title or not abstract or not _FINANCE.search(text):
        return "irrelevant"
    if _NOISE.search(title) or (_NOISE.search(abstract) and not _HARD_FACTOR.search(text)):
        return "irrelevant"
    if not classify_article_metadata(title, summary=abstract, source_kind=kind).keep:
        return "irrelevant"
    doi = _doi(item.get("doi"))
    aid = "openalex_" + wid
    crossref_id = "crossref_" + sha256_text(doi)[:24] if doi else ""
    if not store.needs_fulltext_upgrade(aid) or (crossref_id and not store.needs_fulltext_upgrade(crossref_id)):
        return "duplicate"
    authors, institution = _authors(item)
    published = item.get("publication_date") or ""
    url = (item.get("primary_location") or {}).get("landing_page_url")
    url = url or ("https://doi.org/" + doi if doi else item["id"])
    raw = _oa_pdf(item) if download_pdf else None
    if require_pdf and not raw:
        return "no_pdf"
    folder.mkdir(parents=True, exist_ok=True)
    if raw:
        path = folder / (aid + ".pdf")
        category = "downloaded_pdf"
    else:
        refs = ", ".join(item.get("referenced_works") or [])
        raw = (f"Title: {title}\nOpenAlex ID: {item['id']}\nDOI: {doi}\nAuthors: {authors}\n"
               f"CN Institutions: {institution}\nPublished: {published}\nURL: {url}\n"
               f"Referenced Works: {refs}\n\nAbstract:\n{abstract}\n").encode("utf-8")
        path = folder / (aid + "_abstract.txt")
        category = "abstract_only"
    path.write_bytes(raw)
    domestic = kind != "openalex_reference"
    status = "UNVERIFIED" if is_abstract_only_record(local_path=str(path), source_kind=kind) else "READY"
    added = store.upsert_article(
        aid, doi or wid, kind, title, authors=authors, institution=institution, published=published,
        url=url, local_path=str(path), sha256=sha256_bytes(raw), status=status,
        region="cn" if domestic else "overseas",
        source_type="cn_academic" if domestic else "academic_paper",
        priority_weight=priority_weight if priority_weight is not None else (1.6 if domestic else 0.6),
    )
    return category if added else "duplicate"


def load_cn_academic_labs(labs_path: Path | None = None) -> list[dict[str, Any]]:
    path = labs_path or PACKAGE_ROOT / "registry" / "cn_academic_labs.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    labs = data.get("labs") if isinstance(data, dict) else data
    if not isinstance(labs, list):
        return []
    return [lab for lab in labs if isinstance(lab, dict)
            and re.fullmatch(r"A[0-9]+", str(lab.get("author_id", "")))]


def ingest_cn_lab_watchlist(store, download_dir: Path, *, lab: dict[str, Any] | None = None,
                            labs_path: Path | None = None, page: int = 1, per_page: int = 15,
                            download_pdf: bool = True, require_pdf: bool = False,
                            on_progress=None) -> dict[str, Any]:
    if lab is None:
        labs = load_cn_academic_labs(labs_path)
        if not labs:
            return dict(received=0, usable=0, added=0, downloaded_pdf=0, abstract_only=0,
                        skipped=0, skipped_no_pdf=0, page=page, keyword="", author_id="")
        lab = labs[0]
    return ingest_cn_academic(store, download_dir, lab=lab, page=page, per_page=per_page,
                              download_pdf=download_pdf, require_pdf=require_pdf, on_progress=on_progress)


def ingest_cn_academic(store, download_dir: Path, *, keyword: str = "", page: int = 1,
                       per_page: int = 20, journal_mode: bool = False, download_pdf: bool = True,
                       require_pdf: bool = False, on_progress=None,
                       lab: dict[str, Any] | None = None) -> dict[str, Any]:
    weight = None
    if lab is not None:
        author_id = str(lab.get("author_id", ""))
        if not re.fullmatch(r"A[0-9]+", author_id):
            raise ValueError("Invalid OpenAlex author ID")
        filt = f"authorships.author.id:{author_id},has_abstract:true"
        weight = max(2.0, float(lab.get("priority_weight", LAB_PRIORITY)))
    else:
        scope = "authorships.institutions.country_code:CN"
        search = keyword
        if journal_mode:
            scope = "primary_location.source.issn:" + "|".join(CN_TOP_JOURNAL_ISSNS)
            search = keyword or "factor OR 因子 OR 股票 OR 收益 OR 量化"
            filt = f"{scope},has_abstract:true"
        else:
            filt = f"{scope},has_abstract:true,{CN_SUBFIELDS}"
        if search:
            filt += ",title_and_abstract.search:" + search
    if require_pdf and download_pdf:
        filt += ",open_access.is_oa:true"
    params = {"filter": filt, "sort": "publication_date:desc",
              "page": page, "per-page": per_page}
    if on_progress:
        on_progress()
    items = _query(**params)["results"]
    result = dict(received=len(items), usable=0, added=0, downloaded_pdf=0, abstract_only=0,
                  skipped=0, skipped_no_pdf=0, page=page, keyword=keyword)
    if lab is not None:
        result["author_id"] = author_id
    kind = "cn_journal" if journal_mode else "cn_openalex"
    for item in items:
        if on_progress:
            on_progress()
        category = _save_work(store, Path(download_dir), item, kind, download_pdf,
                              require_pdf=require_pdf, priority_weight=weight)
        if category != "irrelevant":
            result["usable"] += 1
        if category == "no_pdf":
            result["skipped"] += 1
            result["skipped_no_pdf"] += 1
        elif category in ("irrelevant", "duplicate"):
            result["skipped"] += 1
        else:
            result["added"] += 1
            result[category] += 1
    return result


def _seed_ids(store):
    with store.transaction() as conn:
        rows = conn.execute("""
            SELECT a.work_id FROM articles a JOIN factors f USING(article_id)
            WHERE a.work_id LIKE '10.%/%' OR a.work_id LIKE '%doi.org/10.%/%'
               OR a.work_id LIKE 'doi:10.%/%' OR a.work_id LIKE 'https://openalex.org/W%'
               OR a.work_id GLOB 'W[0-9]*'
            GROUP BY a.work_id
            ORDER BY MAX(f.evidence_verified) DESC, MAX(f.team_impact_score) DESC, MAX(a.region='cn') DESC,
                     MAX(f.created_at) DESC LIMIT 2
        """).fetchall()
    return [row[0] for row in rows]


def _new_references(store, refs, seen, limit):
    shared = set()
    if len(refs) == 2:
        shared = set(refs[0]).intersection(refs[1])
    candidates = []
    for group in zip_longest(*refs):
        for wid in group:
            if wid and wid not in seen:
                seen.add(wid)
                candidates.append(wid)
    candidates.sort(key=lambda wid: wid not in shared)
    ids = []
    for wid in candidates:
        if not store.has_article("openalex_" + wid):
            ids.append(wid)
            if len(ids) >= limit:
                break
    return ids


def ingest_citation_snowball(store, download_dir: Path, *, max_refs: int = 5,
                             require_pdf: bool = False, on_progress=None,
                             domestic_only: bool = False) -> dict[str, Any]:
    result = dict(checked=0, added=0, skipped=0)
    if max_refs <= 0:
        return result
    try:
        seeds = _seed_ids(store)
    except (sqlite3.Error, AttributeError, TypeError):
        result["skipped"] += 1
        return result
    refs = []
    seen = set()
    for seed in seeds:
        if on_progress:
            on_progress()
        try:
            key = _work_id(seed) or "https://doi.org/" + quote(_doi(seed), safe="/")
            work = _query("/" + key)
            seen.add(_work_id(work.get("id")))
            refs.append([_work_id(ref) for ref in work.get("referenced_works") or []])
        except (OSError, ValueError, HTTPException, TypeError, AttributeError):
            result["skipped"] += 1
    try:
        ids = _new_references(store, refs, seen, max_refs)
    except sqlite3.Error:
        result["skipped"] += 1
        return result
    if not ids:
        return result
    if on_progress:
        on_progress()
    result["checked"] = len(ids)
    try:
        filt = "openalex_id:" + "|".join(ids) + ",has_abstract:true"
        if require_pdf:
            filt += ",open_access.is_oa:true"
        items = _query(filter=filt, **{"per-page": len(ids)})["results"]
        items.sort(key=lambda item: (not _authors(item)[1], item.get("publication_date") or ""))
    except (OSError, ValueError, HTTPException, KeyError, TypeError, AttributeError):
        result["skipped"] += len(ids)
        return result
    pending = set(ids)
    for item in items:
        if on_progress:
            on_progress()
        try:
            wid = _work_id(item.get("id"))
            if wid not in pending:
                continue
            pending.remove(wid)
            institution = _authors(item)[1]
            if domestic_only and not institution:
                continue  # All unadded references count toward skipped below.
            kind = "cn_openalex" if institution else "openalex_reference"
            doi = _doi(item.get("doi"))
            if doi:
                with store.transaction() as conn:
                    if conn.execute(
                        "SELECT 1 FROM articles WHERE lower(work_id) IN (?, ?) LIMIT 1",
                        (doi, "https://doi.org/" + doi),
                    ).fetchone():
                        continue
            category = _save_work(store, Path(download_dir), item, kind, download_pdf=require_pdf, require_pdf=require_pdf)
            if category in ("abstract_only", "downloaded_pdf"):
                result["added"] += 1
        except (sqlite3.Error, OSError, ValueError, KeyError, TypeError, AttributeError):
            continue
    result["skipped"] += len(ids) - result["added"]
    return result
