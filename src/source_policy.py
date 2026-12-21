"""Deterministic source ranking and pre-validation factor review."""
import re
from typing import Any

REGION_CN = "cn"
REGION_OVERSEAS = "overseas"
SOURCE_TYPE_WEIGHTS = {
    "private_fund": 4.0, "industry_quant": 3.5, "broker_research": 3.2,
    "academic_paper": 0.6, "conference": 0.3,
}
KEY_INSTITUTIONS = ("私募排排网", "好买基金", "华年私募")
BROKER_CHANNELS = {"eastmoney_report", "inbox_eastmoney", "inbox_fxbaogao", "inbox_hibor",
                   "inbox_yanbaocool", "inbox_robo", "inbox_wind", "inbox_ths", "inbox_cninfo"}
LOW_FREQ = ("日频", "周频", "月频", "季频")


def classify_article_source(source_kind: str, title: str = "", institution: str = "",
                            url: str = "", authors: str = "") -> dict[str, Any]:
    kind = source_kind.lower()
    origin = f"{kind} {institution} {url}".lower()
    title = (title or "").lower()
    text = f"{origin} {title} {authors}".lower()
    foreign = kind in {"arxiv", "crossref_abstract", "inbox_scholar", "inbox_bloomberg"}
    broker = kind in BROKER_CHANNELS or re.search(r"证券|券商|dfcfw|eastmoney|研报|broker research", origin)
    key = re.search(r"私募排排网|simuwang|好买|howbuy|华年|huanian", text)
    domestic = (broker or key or kind in {"cn_industry", "inbox_industry_quant"}
                or re.search(r"基金|私募|金工|金融工程", origin)
                or re.search(r"a股|a[- ]shares?\b|沪深|中证|私募|证券|券商", title)
                or len(re.findall(r"[\u3400-\u9fff]", title)) >= 4)
    cn = bool(domestic and not foreign)
    tags = []
    if re.search(r"workshop|symposium|conference|proceedings|研讨会|论坛|年会|峰会|学术会议", text):
        category = "conference"
    elif foreign or re.search(r"大学|高校|学位论文|学术论文|university|学院论文", text):
        category = "academic_paper"
    elif cn and (re.search(r"simuwang|华年|huanian|私募排排网|私募", origin)
                 or re.search(r"华年私募|私募排排网|私募研报", title)):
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
        weight = 0.9
    if cn and category not in {"conference", "academic_paper"}:
        if re.search(r"中低频|多因子|量价|选股|基本面|行业轮动|超额收益|月频|周频|日频|a股|沪深300|中证500|中证1000|私募", title):
            weight += 0.5
            tags.append("中低频实务")
        if key:
            weight = max(weight, 4.0)
            tags.append("重点机构")
    if re.search(r"high[- ]frequency|\btick\b|order book|limit order|nanosecond|高频|微结构|做市|纯理论", title):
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
