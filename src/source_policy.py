"""Deterministic source ranking and pre-validation factor review."""
import json
import re
from functools import lru_cache
from typing import Any

from . import REGISTRY_DIR

REGION_CN = "cn"
REGION_OVERSEAS = "overseas"
SOURCE_TYPE_WEIGHTS = {
    "private_fund": 4.2, "industry_quant": 3.8, "broker_research": 3.5,
    "cn_academic": 1.6, "academic_paper": 0.6, "conference": 0.3,
}
KEY_INSTITUTIONS = ("私募排排网", "好买基金", "华年私募")
BROKER_CHANNELS = {"broker_research", "eastmoney_report", "sina_report", "inbox_eastmoney", "inbox_fxbaogao", "inbox_hibor",
                   "inbox_yanbaocool", "inbox_robo", "inbox_wind", "inbox_ths", "inbox_cninfo"}
CN_ACADEMIC_CHANNELS = {"cn_openalex", "cn_journal", "cn_arxiv"}
LOW_FREQ = ("日频", "周频", "月频", "季频")
HUANIAN = re.compile(r"华年(?:私募|投资|基金)")
_BROKER_TAGS = {"tier1": "新财富Tier1金工", "tier2": "头部Tier2金工"}


@lru_cache(maxsize=1)
def _load_top_brokers() -> tuple[list[tuple[re.Pattern[str], str, float]], list[tuple[re.Pattern[str], str, float]], str]:
    """Compile the optional registry once for both ingestion and classification."""
    try:
        config = json.loads((REGISTRY_DIR / "top_brokers.json").read_text(encoding="utf-8"))
        org_tiers = []
        title_tiers = []
        for tier in _BROKER_TAGS:
            names = [name for row in config[tier] for name in (row["name"], *row["aliases"]) if name]
            # Short aliases like 开源 and 招商 also occur in unrelated titles and bank names.
            org_patterns = [re.escape(name) if len(name) > 2 else
                            rf"(?<!\w){re.escape(name)}(?=$|\W|证券|金工|金融工程|研究所)" for name in names]
            title_patterns = [re.escape(name) if len(name) > 2 else
                              rf"(?<!\w){re.escape(name)}(?=证券|金工|金融工程|研究所)" for name in names]
            if org_patterns:
                org_tiers.append((re.compile("|".join(org_patterns)), tier, float(config["boost"][tier])))
                title_tiers.append((re.compile("|".join(title_patterns)), tier, float(config["boost"][tier])))
        keywords = [re.escape(k).replace(r"\ ", r"\s*") for k in config["etf_keywords"] if k]
        return org_tiers, title_tiers, "|".join(keywords) or r"(?!)"
    except (OSError, ValueError, TypeError, KeyError):
        return [], [], r"(?!)"


ETF_TOPIC = re.compile(_load_top_brokers()[2], re.I)


def lookup_broker_tier(institution: str) -> tuple[str | None, float]:
    for pattern, tier, boost in _load_top_brokers()[0]:
        if pattern.search(institution or ""):
            return tier, boost
    return None, 0.0


def report_broker_tier(institution: str, title: str) -> tuple[str | None, float]:
    tier, boost = lookup_broker_tier(institution)
    if tier:
        return tier, boost
    for pattern, t_tier, t_boost in _load_top_brokers()[1]:
        if pattern.search(title or ""):
            return t_tier, t_boost
    return None, 0.0


def is_cn_china_arxiv(title: str = "", institution: str = "", summary: str = "", authors: str = "") -> bool:
    market = re.search(
        r"\b(?:a[-‐‑– ]shares?|csi\s*(?:300|500|1000)|sse|szse|(?:shanghai|shenzhen)\s+stock|"
        r"(?:china(?:['’]s)?|chinese)\s+(?:stocks?|equity|equities))\b|"
        r"A\s*股|沪深|中证|上证|深证|创业板|科创板|中国股市",
        f"{title} {summary}", re.I,
    )
    if market:
        return True
    return bool(re.search(
        r"\b(?:Tsinghua|Peking University|Fudan|Shanghai Jiao Tong|Zhejiang University|USTC|"
        r"University of Science and Technology of China|Nanjing University|Renmin University|"
        r"CUFE|SUFE|SWUFE|Xiamen University|Wuhan University|Sun Yat[- ]sen|"
        r"Chinese Academy of Sciences|CUHK|HKUST|HKU)\b|"
        r"清华大学|北京大学|复旦大学|上海交通大学|浙江大学|中国人民大学|中科院|中国科学院|上海财经|中央财经",
        " ".join(f"{institution} {summary} {authors}".split()), re.I,
    ))


def classify_article_source(source_kind: str, title: str = "", institution: str = "",
                            url: str = "", authors: str = "") -> dict[str, Any]:
    kind = source_kind.lower()
    origin = f"{kind} {institution} {url}".lower()
    title = (title or "").lower()
    text = f"{origin} {title} {authors}".lower()
    cn_arxiv = kind == "cn_arxiv" or (kind == "arxiv" and is_cn_china_arxiv(title, institution, "", authors))
    cn_acad = cn_arxiv or kind in CN_ACADEMIC_CHANNELS
    foreign = (kind in {"arxiv", "crossref_abstract", "inbox_scholar", "inbox_bloomberg"}) and not cn_acad
    broker = kind in BROKER_CHANNELS or re.search(r"证券|券商|dfcfw|eastmoney|sina_report|研报|broker research", origin)
    key = re.search(r"私募排排网|simuwang|好买|howbuy|华年|huanian", text)
    domestic = (cn_acad or broker or key or kind in {"cn_industry", "inbox_industry_quant"}
                or re.search(r"基金|私募|金工|金融工程", origin)
                or re.search(r"a股|a[- ]shares?\b|沪深|中证|私募|证券|券商", title)
                or len(re.findall(r"[\u3400-\u9fff]", title)) >= 4)
    cn = bool(domestic and not foreign)
    tags = []
    if cn_arxiv:
        category = "cn_academic"
    elif re.search(r"workshop|symposium|conference|proceedings|研讨会|论坛|年会|峰会|学术会议", text):
        category = "conference"
    elif cn_acad:
        category = "cn_academic"
    elif foreign or re.search(r"大学|高校|学位论文|学术论文|university|学院论文", text):
        category = "cn_academic" if (cn and not foreign) else "academic_paper"
    elif cn and (re.search(r"simuwang|华年|huanian|私募排排网|私募", origin)
                 or HUANIAN.search(title) or re.search(r"私募排排网|私募研报", title)):
        category = "private_fund"
    elif cn and re.search(r"好买|howbuy", origin):
        category = "industry_quant"
    elif cn and (broker or re.search(r"证券|券商|研报", title)):
        category = "broker_research"
    elif cn:
        category = "industry_quant"
    else:
        category = "academic_paper"
    weight = SOURCE_TYPE_WEIGHTS[category]
    if category == "conference" and cn:
        weight = 0.7
    if category == "broker_research":
        tier, boost = report_broker_tier(institution, title)
        if tier:
            weight += boost
            tags.append(_BROKER_TAGS[tier])
    if cn and category not in {"conference", "academic_paper"}:
        if ETF_TOPIC.search(title) or re.search(
            r"中低频|多因子|量价|选股|基本面|行业轮动|超额收益|月频|周频|日频|a股|a[- ]share|"
            r"csi\s*(300|500|1000)|沪深300|中证500|中证1000|私募|指数增强|量化多头|市场中性", title
        ):
            weight += 0.2 if category == "cn_academic" else 0.5
            tags.append("中低频实务")
        if key and not cn_arxiv:
            weight = max(weight, 4.2)
            tags.append("重点机构")
    if not cn_arxiv and re.search(r"high[- ]frequency|\btick\b|order book|limit order|nanosecond|高频|微结构|做市|纯理论", title):
        weight -= 0.4
        tags.append("频率或理论偏离")
    return dict(region=REGION_CN if cn else REGION_OVERSEAS, source_type=category,
                priority_weight=round(max(0.1, weight), 2), tags=tags)


def article_fields(*args, **kwargs):
    fields = classify_article_source(*args, **kwargs)
    fields.pop("tags")
    return fields


def compute_factor_grade(candidate_or_meta: dict[str, Any], *, evidence_verified: bool,
                         article_region: str = "overseas", article_source_type: str = "academic_paper",
                         dsl_ok: bool = True) -> dict[str, Any]:
    """External validators may supply DSL and evidence verdicts at this boundary."""
    data = candidate_or_meta
    frequency = data.get("frequency")
    cn = article_region == REGION_CN
    industry = article_source_type in {"industry_quant", "private_fund", "broker_research"}
    score = data.get("team_impact_score")
    if type(score) not in (int, float) or not 1 <= score <= 10:
        score = 4 + cn + industry + (frequency in LOW_FREQ) + bool(evidence_verified)
        if data.get("low_freq_fit") is False:
            score -= 1
    color = "red"
    if not dsl_ok:
        reason = "DSL 校验失败"
    elif score < 4:
        reason = "团队实战价值低于 4 分"
    elif frequency == "高频" and not evidence_verified:
        reason = "高频因子缺少可核实证据"
    elif data.get("high_risk") is True or data.get("unusable") is True:
        reason = "已标记高风险或不可用"
    elif evidence_verified and frequency in LOW_FREQ and (score >= 7 or cn):
        color = "green"
        reason = "DSL 与证据通过，频率适配，" + ("国内来源" if cn else "团队价值至少 7 分")
    else:
        color = "yellow"
        reason = "原文证据待复核"
        if evidence_verified:
            reason = "频率待适配" if frequency not in LOW_FREQ else "海外因子待国内复现"
    return dict(status_color=color, color_reason=reason, team_impact_score=float(score))


def compute_region_quota(batch_size: int, domestic_ratio: float) -> tuple[int, int]:
    size = max(0, int(batch_size))
    cn = int(size * min(1.0, max(0.0, domestic_ratio)) + 0.5)
    return cn, size - cn


def evaluate_overseas_gate(
    today_cn: int,
    today_overseas: int,
    domestic_ratio: float,
    burst_cap: int = 2,
) -> dict[str, Any]:
    """Strict soft gate (Option A): throttle overseas collection once today's ratio cap is reached."""
    r = min(1.0, max(0.0, float(domestic_ratio)))
    cn_n = max(0, int(today_cn))
    ov_n = max(0, int(today_overseas))
    cap = max(0, int(burst_cap))
    if r >= 1.0:
        return {
            "allow_overseas": False,
            "allowed_overseas": 0,
            "today_cn": cn_n,
            "today_overseas": ov_n,
            "reason": "纯国内模式 (10:0)，已关闭海外抓取",
        }
    if r <= 0.0:
        return {
            "allow_overseas": True,
            "allowed_overseas": 999999,
            "today_cn": cn_n,
            "today_overseas": ov_n,
            "reason": "纯海外模式，不限海外抓取",
        }
    ratio_allowed = int((cn_n * (1.0 - r)) / r + 1e-9)
    allowed = max(cap, ratio_allowed)
    allow = ov_n < allowed
    reason = (
        f"今日海外 {ov_n}/{allowed} 篇（国内 {cn_n} 篇），允许小额配额抓取"
        if allow
        else f"已触发 {int(round(r * 100))}:{int(round((1 - r) * 100))} 节流闸门：今日海外 {ov_n} 篇已达上限 {allowed}（国内 {cn_n} 篇），专注国内源翻页"
    )
    return {
        "allow_overseas": allow,
        "allowed_overseas": allowed,
        "today_cn": cn_n,
        "today_overseas": ov_n,
        "reason": reason,
    }
