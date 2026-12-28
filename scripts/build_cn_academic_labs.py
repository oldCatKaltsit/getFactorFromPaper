"""Build the domestic author watchlist from dated OpenAlex authorships."""
from __future__ import annotations

import argparse
import json
import re
import sys
from collections import defaultdict
from datetime import date
from pathlib import Path
from urllib.parse import urlencode

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src import PACKAGE_ROOT
from src.cn_academic import (
    CN_SUBFIELDS, LAB_PRIORITY, _FINANCE, _NOISE, _fetch, _mailto, _work_id,
    reconstruct_abstract,
)

SCHOOLS = {
    "I99065089": "清华大学",
    "I20231570": "北京大学",
    "I183067930": "上海交通大学",
    "I24943067": "复旦大学",
    "I126520041": "中国科学技术大学",
    "I76130692": "浙江大学",
    "I78988378": "中国人民大学",
    "I181679659": "上海财经大学",
    "I137867983": "中央财经大学",
    "I191208505": "厦门大学",
}
TOPICS = (
    '"A-share" OR "CSI 300" OR "stock selection" OR "alpha factor" OR "factor model" '
    'OR "factor investing" OR "asset pricing" OR "stock return" OR "return predictability" '
    'OR "ETF" OR "exchange traded fund" OR 量化选股 OR 多因子 OR 资产定价 OR 股票收益'
)
CHINA_MARKET = re.compile(
    r"\b(?:china|chinese|shanghai|shenzhen|a[- ]shares?|csi\s*(?:300|500|1000))\b|"
    r"中国|我国|沪深|中证|A股", re.I,
)
QUANT_TOPIC = re.compile(
    r"\b(?:stock (?:returns?|selection|momentum|reversal)|return predict\w*|asset pricing|"
    r"factor (?:models?|investing|portfolios?|pricing)|alpha factors?|fama[-– ]french|"
    r"idiosyncratic volatility|etfs?|exchange[- ]traded funds?)\b|"
    r"选股|因子|资产定价|股票收益|收益率预测|量化投资|指数增强", re.I,
)
OFF_TOPIC_TITLE = re.compile(r"\b(?:bonds?|cryptocurrenc\w*|bitcoin|review|survey)\b|债券|综述", re.I)


def _request(endpoint, filters, fields, size, page=1):
    params = {"filter": filters, "select": fields, "page": page,
              "per-page": size, "mailto": _mailto()}
    url = f"https://api.openalex.org/{endpoint}?" + urlencode(params)
    return json.loads(_fetch(url, 16_000_000))["results"]


def school_works(institution_id, from_year, to_year, per_school):
    filters = (
        f"{CN_SUBFIELDS},title_and_abstract.search:{TOPICS},"
        f"authorships.institutions.id:{institution_id},"
        f"publication_year:{from_year}-{to_year},has_abstract:true"
    )
    fields = "id,title,publication_year,abstract_inverted_index,authorships"
    size = min(100, per_school)
    for offset in range(0, per_school, size):
        items = _request("works", filters, fields, size, offset // size + 1)
        yield from items[:per_school - offset]
        if len(items) < size:
            break


def _short_id(value):
    return (value or "").removeprefix("https://openalex.org/")


def select_labs(works, institution_id, from_year, to_year, min_works):
    papers = defaultdict(list)
    names = {}
    domestic = set()
    seen_ids, seen_titles = set(), set()
    for work in works:
        wid = _work_id(work.get("id"))
        year = work.get("publication_year")
        title = (work.get("title") or "").strip()
        key = re.sub(r"\W+", "", title.casefold())
        if not wid or not key or wid in seen_ids or key in seen_titles:
            continue
        if not isinstance(year, int) or not from_year <= year <= to_year:
            continue
        abstract = reconstruct_abstract(work.get("abstract_inverted_index"))
        # Grant acknowledgements such as "National Natural Science Foundation of China"
        # are not evidence that the study covers the Chinese market.
        abstract = re.split(r"\b(?:funding|acknowledg[e]?ments?)\s*:", abstract, maxsplit=1, flags=re.I)[0]
        text = title + " " + abstract
        if not abstract or not _FINANCE.search(text) or _NOISE.search(text):
            continue
        if OFF_TOPIC_TITLE.search(title) or not QUANT_TOPIC.search(text):
            continue

        # A work-level institution match does not imply every coauthor belongs there.
        team = set()
        for entry in work.get("authorships") or []:
            if not any(_short_id(org.get("id")) == institution_id for org in entry.get("institutions") or []):
                continue
            author = entry.get("author") or {}
            aid = _short_id(author.get("id"))
            if re.fullmatch(r"A[0-9]+", aid) and author.get("display_name"):
                names[aid] = author["display_name"]
                team.add(aid)
        if team:
            seen_ids.add(wid)
            seen_titles.add(key)
            if CHINA_MARKET.search(text):
                domestic.update(team)
        for aid in team:
            papers[aid].append((year, title, wid, team - {aid}))

    labs = []
    for aid, records in papers.items():
        if len(records) < min_works or aid not in domestic:
            continue
        years = sorted({record[0] for record in records})
        teams = {frozenset(record[3]) for record in records if record[3]}
        peers = set().union(*teams)
        # Require different local coauthors on different papers for a same-year relay.
        relay = len(teams) >= 2 and len(peers) >= 2
        if len(years) < 2 and not relay:
            continue
        samples = sorted(records, reverse=True)[:3]
        labs.append({
            "author_id": aid, "author_name": names[aid],
            "institution_id": institution_id, "institution_name": SCHOOLS[institution_id],
            "works_count": len(records), "active_years": years,
            "relay_coauthors": [{"author_id": peer, "author_name": names[peer]}
                                for peer in sorted(peers)] if relay else [],
            "sample_titles": [row[1] for row in samples],
            "sample_work_ids": [row[2] for row in samples],
            "priority_weight": LAB_PRIORITY,
        })
    return labs


def build_registry(from_year, min_works, per_school):
    today = date.today()
    candidates = []
    coverage = {}
    for iid, name in SCHOOLS.items():
        works = list(school_works(iid, from_year, today.year, per_school))
        labs = select_labs(works, iid, from_year, today.year, min_works)
        candidates.extend(labs)
        coverage[iid] = {"name": name, "works_sampled": len(works), "candidates": len(labs)}
        print(f"{iid}: {len(works)} works, {len(labs)} candidates", file=sys.stderr)

    # Query each author once even when several affiliations meet the threshold.
    candidates.sort(key=lambda lab: (-lab["works_count"], -len(lab["active_years"]), lab["author_id"]))
    unique = {}
    for lab in candidates:
        unique.setdefault(lab["author_id"], lab)
    ids = list(unique)
    verified = {}
    for offset in range(0, len(ids), 50):
        batch = ids[offset:offset + 50]
        fields = "id,display_name,affiliations"
        for row in _request("authors", "openalex_id:" + "|".join(batch), fields, len(batch)):
            aid = _short_id(row["id"])
            if aid not in unique or not row.get("display_name"):
                continue
            lab = unique[aid]
            for affiliation in row.get("affiliations") or []:
                iid = _short_id((affiliation.get("institution") or {}).get("id"))
                if iid == lab["institution_id"] and set(lab["active_years"]).intersection(affiliation.get("years") or []):
                    verified[aid] = dict(lab, author_name=row["display_name"])
                    break
    labs = sorted(verified.values(), key=lambda lab: (
        -lab["active_years"][-1], -lab["works_count"], lab["author_id"],
    ))
    metadata = {
        "generated_at": today.isoformat(), "source": "OpenAlex works and authors",
        "from_year": from_year, "to_year": today.year, "min_works": min_works,
        "per_school": per_school, "subfields": CN_SUBFIELDS, "title_and_abstract.search": TOPICS,
        "selection": (
            "同校署名，按作品 ID 和规范化标题去重，标题摘要须通过 _FINANCE、_NOISE 与量化主题筛选，"
            "剔除债券、加密货币、综述等标题，每位作者至少一篇在标题摘要中提及中国市场。"
            "满足篇数且跨年，或不同论文有不同的校内合著者组合（至少两位合著者）。"
            "合著变化仅为接力线索，不推断师生关系。按作者保留篇数最多的机构，"
            "另经 OpenAlex authors 核验作者、机构及重合年份，按最近发文年份降序排列。"
        ),
        "institution_correction": "OpenAlex institutions: I182707071 = Ludong University, "
                                  "I137867983 = Central University of Finance and Economics.",
        "schools": coverage, "unverified_author_ids": sorted(set(ids) - set(verified)),
    }
    return {"metadata": metadata, "labs": labs}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--from-year", type=int, default=2019)
    parser.add_argument("--min-works", type=int, default=2)
    parser.add_argument("--per-school", type=int, default=100)
    parser.add_argument("--output", type=Path, default=PACKAGE_ROOT / "registry/cn_academic_labs.json")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    if not 1 <= args.from_year <= date.today().year or args.min_works < 2 or args.per_school < 1:
        parser.error("expected a valid start year, --min-works >= 2 and --per-school >= 1")
    registry = build_registry(args.from_year, args.min_works, args.per_school)
    print(f"Verified {len(registry['labs'])} labs", file=sys.stderr)
    if args.dry_run:
        print(json.dumps(registry, ensure_ascii=True, indent=2))
    else:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(registry, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
