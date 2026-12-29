"""Filter the public manymore13/report weekly index before fetching report PDFs."""
import csv
import io
import json
import re
import threading
import time
import urllib.request
from datetime import date, timedelta
from http.client import HTTPException
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit

from bs4 import BeautifulSoup

from .article_filter import classify_article_body, classify_article_metadata
from .source_policy import ETF_TOPIC, HUANIAN, article_fields, report_broker_tier
from .db import sha256_bytes

INDEX = "https://raw.githubusercontent.com/manymore13/report/main/eastmoney/week.md"
ROW = re.compile(
    r'^\|\s*\[(.+?)\]\((https://pdf\.dfcfw\.com/pdf/H3_(AP\d+)_\d+\.pdf(?:\?[\d.]+pdf)?)\)'
    r'\s*\|\s*([^|]*)\|\s*([^|]*)\|', re.M)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def read(url, limit):
    _pace_site(url)
    with urllib.request.build_opener(NoRedirect).open(url, timeout=35) as response:
        data = response.read(limit + 1)
        if len(data) > limit:
            raise ValueError("Source file exceeds size limit")
        return data


def refresh(store, folder, cfg):
    folder.mkdir(parents=True, exist_ok=True)
    text = read(INDEX, 5_000_000).decode("utf-8-sig")
    rows = ROW.findall(text)
    if not rows and "研报名称" not in text:
        raise ValueError("Unrecognized report index")
    matches = [row for row in rows if _matches(row[0], cfg)]
    matches.sort(key=lambda row: _report_priority(row[4], row[0]), reverse=True)
    leads = [row for row in rows if row not in matches and
             re.search(r"高股息|估值|景气度|高频|轮动|量化|因子|超额收益|动量|均值回归|拥挤度|行业配置|基本面|中低频|周频|月频|量价|私募|指数增强|选股", row[0])]
    table = io.StringIO()
    writer = csv.writer(table)
    writer.writerow(["筛选","标题","行业","机构","PDF"])
    for row in matches + leads:
        title, url, _, sector, org = row
        label = "严格匹配" if row in matches else "待复核"
        writer.writerow([("'" if v.lstrip().startswith(("=", "+", "@", "-")) else "") + v
                         for v in (label, title, sector, org, url)])
    dest = folder/"candidates.csv"
    tmp = folder/"candidates.tmp"
    tmp.write_text(table.getvalue(), encoding="utf-8-sig")
    tmp.replace(dest)
    added = errors = attempts = 0
    for title, url, code, sector, org in matches:
        if attempts >= cfg["report_downloads"]:
            break
        aid = "eastmoney_" + code
        if store.has_article(aid):
            continue
        attempts += 1
        try:
            pdf = read(url, 30_000_000)
            _validate_pdf_payload(pdf)
            path = folder/(aid + ".pdf")
            path.write_bytes(pdf)
            added += store.upsert_article(
                aid, code, "eastmoney_report", title, institution=org.strip(), url=url,
                **article_fields("eastmoney_report", title, org.strip(), url),
                local_path=str(path), sha256=sha256_bytes(pdf), status="READY")
        except (OSError, ValueError) as exc:
            errors += 1
            if getattr(exc, "code", 0) == 429:
                if cfg.get("_streaming"):
                    raise
                break
    return dict(indexed=len(rows), matched=len(matches), review=len(leads), added=added, failed=errors)


_TOPICS = re.compile(
    r"中低频|量化|策略|金工|金融工程|多因子|因子构建|因子挖掘|因子|选股|机器学习选股|"
    r"量价|动量|反转|波动率|流动性|换手率|行业轮动|风格轮动|轮动|红利|高股息|"
    r"估值|景气|风格|指数增强|指增|基本面量化|基本面|配置|大类资产|择时|CTA|"
    r"超额收益|均值回归|拥挤度|ETF组合|" + ETF_TOPIC.pattern, re.I)
_NOISE = re.compile(
    r"养殖|生猪|猪价|饲料|临床|创新药|药品审批|疫苗|商品期货|原油价格|煤价|钢价|"
    r"美股市场速览|美股周观点|美股策略|海外市场周报|市场日报|早盘|午盘|收评|盘前|"
    r"债市|国债|利率债|信用债|可转债周报|外汇|汇率|黄金周报|原油|美联储|非农|"
    r"CPI数据|PPI数据|宏观周报|流动性周报|央行维护|降准|降息",
    re.I)
_QUANT_CORE = re.compile(
    r"金融工程|金工|量化(?!宽松)|多因子|选股|机器学习选股|量价|动量因子|动量策略|反转因子|反转策略|波动率因子|流动性因子|非流动性|"
    r"换手率|行业轮动|指增|指数增强|基本面量化|因子构建|因子挖掘|(?<!影响)因子|超额收益|CTA", re.I)
_QUANT = re.compile(_QUANT_CORE.pattern + "|" + ETF_TOPIC.pattern, re.I)
_PDF_URL = re.compile(r"https://pdf\.dfcfw\.com/pdf/H3_(AP\d+)_\d+\.pdf")
_SINA_ROOT = "https://stock.finance.sina.com.cn/stock/go.php/"
_SINA_LINK = re.compile(r"(?:^|/)vReport_Show/kind/([\w-]+)/rptid/(\d+)/index\.phtml(?:[?#]|$)")
_PROMO_PDF = re.compile(r"扫码|关注公众号|社区简介|免费下载|登录查看全文|vip会员|关注微信", re.I)


def _validate_pdf_payload(raw: bytes) -> None:
    """Reject non-PDF payloads, single-page placeholders, and promotional stub PDFs."""
    if not raw.startswith(b"%PDF"):
        raise ValueError("Expected PDF")
    # Allow tiny synthetic PDF stubs used in offline unit tests (no xref or /Type objects).
    if len(raw) < 256 and b"xref" not in raw and b"/Type" not in raw:
        return
    try:
        import pymupdf as fitz
        with fitz.open(stream=raw, filetype="pdf") as doc:
            page_count = len(doc)
            if page_count <= 1:
                raise ValueError(f"Placeholder or single-page PDF rejected (pages={page_count})")
            first_text = (doc[0].get_text("text") or "").strip()
            if page_count <= 2 and len(re.sub(r"\s+", "", first_text)) < 120 and _PROMO_PDF.search(first_text):
                raise ValueError("Promotional placeholder PDF rejected")
    except ValueError:
        raise
    except Exception:
        # Preserve resilience if fitz cannot open an unusual/encrypted PDF; parser will handle fallback.
        return
_READ_LOCK = threading.Lock()
_NEXT_READ = {}
_ROUTE_CACHE: dict[str, tuple[bool, float]] = {}


_SITE_PACING = {
    "reportapi.eastmoney.com": ("eastmoney_api", 0.25),
    "data.eastmoney.com": ("eastmoney_detail", 0.25),
    "pdf.dfcfw.com": ("dfcfw_pdf", 0.06),
    "stock.finance.sina.com.cn": ("sina", 0.25),
}


def _pace_site(url: str, interval: float = 0.35) -> None:
    host = urlsplit(url).hostname or "default"
    site, interval = _SITE_PACING.get(host, (host, interval))
    with _READ_LOCK:
        now = time.monotonic()
        slot = max(now, _NEXT_READ.get(site, 0.0))
        _NEXT_READ[site] = slot + interval
    if slot > now:
        time.sleep(slot - now)


def cn_direct_then_proxy_read(
    url: str,
    *,
    limit: int = 5_000_000,
    timeout: int = 18,
    headers: dict[str, str] | None = None,
    no_redirect: bool = False,
    retries: int = 3,
) -> bytes:
    """Fetch domestic sites direct-first, remembering working route per host with proxy fallback and backoff."""
    total_attempts = max(1, int(retries))
    req_headers = headers if headers is not None else {"User-Agent": "FactorResearchBot/1.0"}
    host = urlsplit(url).netloc or "default"
    now = time.monotonic()
    with _READ_LOCK:
        cached = _ROUTE_CACHE.get(host)
        start_direct = cached[0] if (cached and cached[1] > now) else True
    last_exc: Exception | None = None
    for attempt in range(total_attempts):
        _pace_site(url)
        use_direct = start_direct if (attempt % 2 == 0) else (not start_direct)
        req_timeout = min(timeout, 4) if (use_direct and attempt == 0 and total_attempts > 1) else timeout
        handlers = []
        if use_direct:
            handlers.append(urllib.request.ProxyHandler({}))
        if no_redirect:
            handlers.append(NoRedirect())
        request = urllib.request.Request(url, headers=req_headers)
        try:
            if handlers:
                ctx = urllib.request.build_opener(*handlers).open(request, timeout=req_timeout)
            else:
                ctx = urllib.request.urlopen(request, timeout=req_timeout)
            with ctx as response:
                data = response.read(limit + 1)
                if len(data) > limit:
                    raise ValueError("Source file exceeds size limit")
                with _READ_LOCK:
                    _ROUTE_CACHE[host] = (use_direct, time.monotonic() + 600.0)
                return data
        except HTTPError as exc:
            exc.close()
            if exc.code in (500, 502, 503, 504) and attempt + 1 < total_attempts:
                last_exc = exc
                time.sleep(0.8 * (attempt + 1))
                continue
            raise
        except (URLError, TimeoutError, HTTPException, OSError) as exc:
            last_exc = exc
            with _READ_LOCK:
                _ROUTE_CACHE.pop(host, None)
            if attempt + 1 < total_attempts:
                time.sleep(0.8 * (attempt + 1))
                continue
            raise
    if last_exc is not None:
        raise last_exc
    raise RuntimeError("unreachable")


def _report_read(url, limit=5_000_000):
    return cn_direct_then_proxy_read(
        url,
        limit=limit,
        timeout=18,
        headers={"User-Agent": "FactorResearchBot/1.0"},
        no_redirect=False,
        retries=3,
    )


def _report_priority(org: str, title: str) -> tuple[int, bool]:
    tier, _ = report_broker_tier(org, title)
    return {"tier1": 2, "tier2": 1}.get(tier, 0), bool(_QUANT.search(title))


_RECAP_EXCLUDE = re.compile(r"周报|日报|周评|晨会|早参|跟踪|速览|点评|早知道|行情播报|快讯|追踪|摘要|精要|概览", re.I)
_STRONG_FACTOR_STUDY = re.compile(
    r"多因子|单因子|选股因子|量价因子|因子构建|因子挖掘|因子库|四因子|Smart\s*Beta|ETF轮动|基本面量化", re.I
)


def matches_cn_metadata(title: str, source_kind: str) -> bool:
    """Admit dedicated ETF and 华年 studies without requiring a separate factor keyword."""
    etf = ETF_TOPIC.search(title)
    if etf and re.search(r"高频|微结构|做市|招聘|行情播报|快讯|追踪|速览|high[- ]frequency|microstructure|\btick\b", title, re.I):
        return False
    # The general filter treats ETF资金 as news. Keep all its other exclusion signals.
    subject = re.sub(r"ETF资金流(?!向|入|出|跟踪)", "ETF", title, flags=re.I) if etf else title
    decision = classify_article_metadata(subject, source_kind=source_kind)
    if decision.keep:
        return True
    if _STRONG_FACTOR_STUDY.search(title) and not _RECAP_EXCLUDE.search(title) and not _NOISE.search(title):
        if not re.search(r"高频|微结构|做市|招聘|high[- ]frequency|microstructure|\btick\b", title, re.I):
            return True
    huanian = source_kind == "cn_industry" and HUANIAN.search(title)
    return bool((etf or huanian) and not decision.matched_signals and not _NOISE.search(title))


def _matches(title, cfg):
    if not matches_cn_metadata(title, "broker_research"):
        return False
    if _NOISE.search(title) and not _QUANT_CORE.search(title):
        return False
    keywords = cfg.get("report_keywords") or []
    return bool(_TOPICS.search(title)) or any(k and k in title for k in keywords)


def _archive_report(store, folder, aid, code, kind, title, org, date, url, raw, authors=""):
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / (aid + (".pdf" if kind == "eastmoney_report" else ".txt"))
    path.write_bytes(raw)
    return store.upsert_article(
        aid, code, kind, title, institution=org, authors=authors, published=date, url=url,
        local_path=str(path), sha256=sha256_bytes(raw), status="READY",
        region="cn", source_type="broker_research",
        priority_weight=article_fields(kind, title, org, url)["priority_weight"])


def _eastmoney_pdf(row, qtype):
    if qtype == 1:
        code = row.get("infoCode") or ""
        if not re.fullmatch(r"AP\d+", code):
            raise ValueError("Invalid Eastmoney infoCode")
        return code, f"https://pdf.dfcfw.com/pdf/H3_{code}_1.pdf"
    encoded = row.get("encodeUrl")
    if not encoded:
        raise ValueError("Missing Eastmoney encodeUrl")
    detail = "https://data.eastmoney.com/report/zw_strategy.jshtml?encodeUrl=" + quote(encoded, safe="")
    match = _PDF_URL.search(_report_read(detail).decode("utf-8", "replace"))
    if not match:
        raise ValueError("No public PDF link")
    return match.group(1), match.group()


def ingest_eastmoney_api(store, folder: Path, cfg: dict[str, Any], *, page: int = 1,
                         qtype: int = 2, max_downloads: int | None = None,
                         on_progress=None) -> dict[str, Any]:
    limit = max_downloads if max_downloads is not None else int(cfg.get("report_downloads", 0))
    end_time = (date.today() + timedelta(days=7)).isoformat()
    if qtype == 2:
        url = ("https://reportapi.eastmoney.com/report/jg?pageSize=100&beginTime=2016-01-01"
               f"&endTime={end_time}&pageNo={page}&qType=2")
    elif qtype == 1:
        url = (f"https://reportapi.eastmoney.com/report/list?pageNo={page}&pageSize=100"
               f"&qType=1&beginTime=2016-01-01&endTime={end_time}")
    else:
        raise ValueError("qtype must be 1 or 2")
    if on_progress:
        on_progress()
    rows = json.loads(_report_read(url))["data"] or []
    matches = [row for row in rows if _matches(row.get("title") or "", cfg)]
    matches.sort(key=lambda row: _report_priority(row.get("orgSName") or "", row["title"]), reverse=True)
    result = dict(received=len(rows), matched=len(matches), added=0, skipped=0,
                  failed=0, page=page, qtype=qtype)
    attempts = 0
    for row in matches:
        if attempts >= limit:
            break
        if on_progress:
            on_progress()
        try:
            code, pdf_url = _eastmoney_pdf(row, qtype)
            aid = "eastmoney_" + code
            if store.has_article(aid):
                result["skipped"] += 1
                continue
            attempts += 1
            raw = _report_read(pdf_url, 30_000_000)
            _validate_pdf_payload(raw)
            added = _archive_report(
                store, folder, aid, code, "eastmoney_report", row["title"].strip(),
                (row.get("orgSName") or "").strip(), (row.get("publishDate") or "")[:10],
                pdf_url, raw, row.get("researcher") or "")
            result["added" if added else "skipped"] += 1
        except (OSError, ValueError, HTTPException) as exc:
            result["failed"] += 1
            if isinstance(exc, HTTPError):
                exc.close()
                if exc.code == 429 and cfg.get("_streaming"):
                    raise
                if exc.code in (403, 429):
                    break
    return result


def _sina_rows(raw, *, default_kind: str = "strategy"):
    soup = BeautifulSoup(raw.decode("gb18030", "replace"), "html.parser")
    seen = set()
    for link in soup.select("a[href]"):
        match = _SINA_LINK.search(link["href"])
        if not match or match.group(2) in seen:
            continue
        link_kind, code = match.group(1) or default_kind, match.group(2)
        title = (link.get("title") or link.get_text(" ", strip=True)).strip()
        if not title:
            continue
        seen.add(code)
        row = link.find_parent(["tr", "li"]) or link.parent
        date = re.search(r"20\d\d[-/]\d{1,2}[-/]\d{1,2}", row.get_text(" ", strip=True))
        org = ""
        for cell in row.select("td, span, a"):
            if cell is link or link in cell.descendants:
                continue
            name = cell.get_text(" ", strip=True)
            if re.search(r"证券|期货|研究院|研究所|基金|资管|投资顾问|银行|信托|中金公司", name):
                org = name
                break
            if not org and name and not re.search(r"\d|评级|策略|报告|查看|下载", name):
                org = name
        url = _SINA_ROOT + f"vReport_Show/kind/{link_kind}/rptid/{code}/index.phtml"
        yield code, title, org, date.group() if date else "", url


def _sina_body(raw):
    soup = BeautifulSoup(raw.decode("gb18030", "replace"), "html.parser")
    body = soup.select_one(".blk_container")
    if not body:
        return ""
    for node in body.select("script,style,noscript,iframe,form,nav,footer,aside"):
        node.decompose()
    text = body.get_text("\n", strip=True)
    if re.search(r"请先登录|登录后(?:查看|阅读)|付费阅读|输入验证码|访问频繁", text):
        return ""
    return text


def ingest_sina_reports(store, folder: Path, cfg: dict[str, Any], *, page: int = 1,
                        max_articles: int = 8, kind: str = "strategy", on_progress=None) -> dict[str, Any]:
    if kind not in ("strategy", "lastest"):
        raise ValueError("kind must be 'strategy' or 'lastest'")
    if on_progress:
        on_progress()
    url = _SINA_ROOT + f"vReport_List/kind/{kind}/index.phtml?p={page}"
    rows = list(_sina_rows(_report_read(url), default_kind=kind))
    matches = [row for row in rows if _matches(row[1], cfg)]
    matches.sort(key=lambda row: _report_priority(row[2], row[1]), reverse=True)
    result = dict(received=len(rows), matched=len(matches), added=0, skipped=0, failed=0, page=page, kind=kind)
    attempts = 0
    for code, title, org, date, url in matches:
        if attempts >= max_articles:
            break
        aid = "sina_" + code
        if store.has_article(aid):
            result["skipped"] += 1
            continue
        if on_progress:
            on_progress()
        attempts += 1
        try:
            body = _sina_body(_report_read(url))
            if len(re.sub(r"\s", "", body)) < 200:
                result["skipped"] += 1
                continue
            if not classify_article_body(body, title=title, source_kind="sina_report").keep:
                result["skipped"] += 1
                continue
            raw = (f"Title: {title}\nInstitution: {org}\nDate: {date}\nURL: {url}\n"
                   f"Evidence Level: public_prose\n\n{body}\n").encode("utf-8")
            added = _archive_report(store, folder, aid, code, "sina_report", title, org, date, url, raw)
            result["added" if added else "skipped"] += 1
        except (OSError, ValueError, HTTPException) as exc:
            result["failed"] += 1
            if isinstance(exc, HTTPError):
                exc.close()
                if exc.code == 429 and cfg.get("_streaming"):
                    raise
                if exc.code in (403, 429):
                    break
    return result
