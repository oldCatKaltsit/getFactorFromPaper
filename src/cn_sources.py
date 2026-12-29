"""公开资讯适配器。授权导出资料可手动投递至 inbox/<channel>/，渠道见 CN_INBOX_CHANNELS。"""
import re
import time
from itertools import islice
from pathlib import Path
from typing import Any
from urllib.error import HTTPError
from urllib.parse import urljoin, urlsplit
from urllib.robotparser import RobotFileParser

from bs4 import BeautifulSoup

from .db import sha256_bytes, sha256_text
from .reports_feed import cn_direct_then_proxy_read, matches_cn_metadata
from .source_policy import ETF_TOPIC, HUANIAN, article_fields

CN_INBOX_CHANNELS = ("simuwang", "howbuy", "huanian", "industry_quant")
LISTS = {
    "simuwang": ("私募排排网", "https://www.simuwang.com/news"),
    "howbuy": ("好买基金", "https://www.howbuy.com/news/"),
}
HOWBUY_CATEGORIES = ("c/1.htm", "c/31.htm", "c/41.htm")
AGENT = "FactorResearchBot"
TOPIC = re.compile(
    r"量化|因子|选股|中低频|轮动|量价|基本面|超额收益|指增|指数增强|金融工程|股息策略|"
    + HUANIAN.pattern + "|" + ETF_TOPIC.pattern, re.I)
BLOCKED = re.compile(r"请先登录|登录后(查看|阅读)|访问频繁|安全验证|滑动验证|输入验证码|captcha|access denied", re.I)


def _read_public(url):
    raw = cn_direct_then_proxy_read(
        url,
        limit=2_000_000,
        timeout=10,
        headers={"User-Agent": AGENT},
        no_redirect=True,
        retries=3,
    )
    encoding = "gb18030" if re.search(br"charset=['\"]?gb", raw[:2048], re.I) else "utf-8"
    return raw.decode(encoding, errors="replace")


def _page(url, rules):
    if not rules.can_fetch(AGENT, url):
        raise PermissionError("robots.txt 禁止访问")
    delay = rules.crawl_delay(AGENT) or 2
    rate = rules.request_rate(AGENT)
    if rate:
        delay = max(delay, rate.seconds / max(1, rate.requests))
    if delay > 15:
        raise PermissionError("站点要求更长访问间隔，本轮跳过")
    time.sleep(max(2, delay))
    soup = BeautifulSoup(_read_public(url), "html.parser")
    for node in soup.select("script,style,noscript,nav,footer,aside,form,iframe"):
        node.decompose()
    if BLOCKED.search(soup.get_text(" ", strip=True)) or soup.select_one('[id*="captcha"]'):
        raise PermissionError("检测到访问限制")
    return soup


def _news_url(listing, href):
    link = urlsplit(urljoin(listing, href))
    host = urlsplit(listing).netloc
    if host in ("www.howbuy.com", "data.howbuy.com"):
        if link.netloc not in ("www.howbuy.com", "data.howbuy.com") or link.scheme not in ("https", "http"):
            return ""
    elif link.netloc != host or link.scheme != "https":
        return ""
    pattern = r"/news/(?:\d{4}-\d\d-\d\d/)?\d+\.html"
    if link.netloc == "data.howbuy.com":
        pattern = r"/news/\d+\.html"
    if not re.fullmatch(pattern, link.path):
        return ""
    return link._replace(scheme="https", query="", fragment="").geturl()


def _links(soup, listing):
    seen = set()
    for anchor in soup.select("a[href]"):
        title = " ".join(anchor.stripped_strings) or anchor.get("title", "").strip()
        if (
            not TOPIC.search(title)
            or re.search("高频|微结构|做市|招聘", title)
            or not matches_cn_metadata(title, "cn_industry")
        ):
            continue
        url = _news_url(listing, anchor["href"])
        if url and url not in seen:
            seen.add(url)
            yield title, url


def _site_page(url, cache):
    robots = urljoin(url, "/robots.txt")
    if robots not in cache:
        rules = RobotFileParser(robots)
        try:
            directives = _read_public(robots)
            if BLOCKED.search(directives) or "<html" in directives.lower():
                raise PermissionError("无法确认 robots.txt 访问规则")
            rules.parse(directives.splitlines())
        except HTTPError as exc:
            exc.close()
            if exc.code != 404:
                raise
            rules.parse([])
        cache[robots] = rules
    return _page(url, cache[robots])


def _site_links(store, channel, listing, cache, result):
    listings = [listing]
    if channel == "howbuy":
        listings.extend(urljoin(listing, path) for path in HOWBUY_CATEGORIES)
    seen = set()
    for url in listings:
        index = _site_page(url, cache)
        if channel == "simuwang" and not any(
            _news_url(url, anchor["href"]) for anchor in index.select("a[href]")
        ):
            result.setdefault("notes", {})["simuwang"] = "spa_use_inbox"
        for title, article in _links(index, url):
            if article in seen:
                continue
            seen.add(article)
            result["matched"] += 1
            aid = "cn_" + sha256_text(article)[:24]
            if store.has_article(aid):
                result["skipped"] += 1
                continue
            yield aid, title, article


def ingest_cn_industry_sources(store, download_dir, cfg, *, on_progress=None) -> dict[str, Any]:
    result = dict(added=0, matched=0, skipped=0, failed=0, errors={})
    folder = Path(download_dir)
    if not cfg.get("cn_sources_enabled", True):
        return result
    limit = int(cfg.get("cn_max_per_site", 8))
    if limit <= 0:
        return result
    cache = {}
    for channel, (institution, listing) in LISTS.items():
        if on_progress:
            on_progress()
        checking_progress = False
        try:
            links = _site_links(store, channel, listing, cache, result)
            for aid, title, url in islice(links, limit):
                if on_progress:
                    checking_progress = True
                    on_progress()
                    checking_progress = False
                page = _site_page(url, cache)
                body = page.select_one("article, #content, .article-content, .news-content, .articleContent, .newsContent")
                paragraphs = (body or page).select("p")
                content = "\n".join(p.get_text(strip=True) for p in paragraphs if len(p.get_text(strip=True)) >= 15)
                if not content and body:
                    content = body.get_text("\n", strip=True)
                if len(content) < 150 or not TOPIC.search(content):
                    result["skipped"] += 1
                    continue
                date = re.search(r"20\d\d[-/年]\d{1,2}[-/月]\d{1,2}", page.get_text(" ", strip=True))
                published = date.group() if date else ""
                kind = "cn_huanian" if HUANIAN.search(title) else "cn_" + channel
                raw = (f"Title: {title}\nInstitution: {institution}\nSource: {channel}\n"
                       f"URL: {url}\nDate: {published}\n\n{content}").encode("utf-8")
                folder.mkdir(parents=True, exist_ok=True)
                path = folder / (aid + ".txt")
                path.write_bytes(raw)
                result["added"] += store.upsert_article(
                    aid, url, kind, title, institution=institution, url=url, published=published,
                    local_path=str(path), sha256=sha256_bytes(raw), status="READY",
                    **article_fields(kind, title, institution, url))
        except Exception as exc:
            if checking_progress:
                raise
            if isinstance(exc, HTTPError):
                exc.close()
            result["failed"] += 1
            result["errors"][channel] = f"{type(exc).__name__}: {exc}"[:240]
    return result
