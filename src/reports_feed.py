"""Filter the public manymore13/report weekly index before fetching report PDFs."""
import csv
import io
import re
import time
import urllib.request
from .source_policy import article_fields
from .db import sha256_bytes

INDEX = "https://raw.githubusercontent.com/manymore13/report/main/eastmoney/week.md"
ROW = re.compile(
    r'^\|\s*\[(.+?)\]\((https://pdf\.dfcfw\.com/pdf/H3_(AP\d+)_\d+\.pdf(?:\?[\d.]+pdf)?)\)'
    r'\s*\|\s*([^|]*)\|\s*([^|]*)\|', re.M)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def read(url, limit):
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
    matches = [row for row in rows if any(k in row[0] for k in cfg["report_keywords"])]
    matches.sort(key=lambda row: not re.search(r"金融工程|私募|选股|中低频|多因子", row[0]))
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
        if attempts:
            time.sleep(3)
        attempts += 1
        try:
            pdf = read(url, 30_000_000)
            if not pdf.startswith(b"%PDF"):
                raise ValueError("Expected PDF")
            path = folder/(aid + ".pdf")
            path.write_bytes(pdf)
            added += store.upsert_article(
                aid, code, "eastmoney_report", title, institution=org.strip(), url=url,
                **article_fields("eastmoney_report", title, org.strip(), url),
                local_path=str(path), sha256=sha256_bytes(pdf), status="READY")
        except (OSError, ValueError) as exc:
            errors += 1
            if getattr(exc, "code", 0) == 429:
                break
    return dict(indexed=len(rows), matched=len(matches), review=len(leads), added=added, failed=errors)
