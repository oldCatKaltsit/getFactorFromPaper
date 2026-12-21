"""公开资讯适配器。授权导出资料可手动投递至 inbox/<channel>/，渠道见 CN_INBOX_CHANNELS。"""
import re
import time
import urllib.request
from pathlib import Path
from typing import Any
from urllib.error import HTTPError
from urllib.parse import urljoin, urlsplit
from urllib.robotparser import RobotFileParser

from bs4 import BeautifulSoup

from .db import sha256_bytes, sha256_text
from .reports_feed import NoRedirect
from .source_policy import article_fields

CN_INBOX_CHANNELS = ("simuwang", "howbuy", "huanian", "industry_quant")
LISTS = {
    "simuwang": ("私募排排网", "https://www.simuwang.com/news"),
    "howbuy": ("好买基金", "https://www.howbuy.com/news/"),
}
AGENT = "FactorResearchBot"
TOPIC = re.compile(r"量化|因子|选股|中低频|轮动|量价|基本面|超额收益|指增|指数增强|金融工程|股息策略|华年私募")
BLOCKED = re.compile(r"请先登录|登录后(查看|阅读)|访问频繁|安全验证|滑动验证|输入验证码|captcha|access denied", re.I)


def _read_public(url):
    req = urllib.request.Request(url, headers={"User-Agent": AGENT})
    with urllib.request.build_opener(NoRedirect).open(req, timeout=5) as response:
        raw = response.read(2_000_001)
        if len(raw) > 2_000_000:
            raise ValueError("页面超出大小限制")
        encoding = response.headers.get_content_charset()
        if not encoding:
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


def _links(soup, listing):
    seen = set()
    for anchor in soup.select("a[href]"):
        title = " ".join(anchor.stripped_strings) or anchor.get("title", "").strip()
        if not TOPIC.search(title) or re.search("高频|微结构|做市|招聘", title):
            continue
        link = urlsplit(urljoin(listing, anchor["href"]))
        if link.scheme != "https" or link.netloc != urlsplit(listing).netloc:
            continue
        if not re.fullmatch(r"/news/(?:\d{4}-\d\d-\d\d/)?\d+\.html", link.path):
            continue
        url = link._replace(query="", fragment="").geturl()
        if url not in seen:
            seen.add(url)
            yield title, url


def ingest_cn_industry_sources(store, download_dir, cfg, *, on_progress=None) -> dict[str, Any]:
    result = dict(added=0, matched=0, skipped=0, failed=0, errors={})
    folder = Path(download_dir)
    if not cfg.get("cn_sources_enabled", True):
        return result
    for channel, (institution, listing) in LISTS.items():
        if on_progress:
            on_progress()
        checking_progress = False
        try:
            robots = urljoin(listing, "/robots.txt")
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
            index = _page(listing, rules)
            attempts = 0
            for title, url in _links(index, listing):
                result["matched"] += 1
                aid = "cn_" + sha256_text(url)[:24]
                if store.has_article(aid):
                    result["skipped"] += 1
                    continue
                if attempts >= 2:
                    break
                attempts += 1
                if on_progress:
                    checking_progress = True
                    on_progress()
                    checking_progress = False
                page = _page(url, rules)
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
                kind = "cn_huanian" if "华年私募" in title else "cn_" + channel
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
