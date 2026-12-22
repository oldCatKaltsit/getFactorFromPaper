"""Local, deterministic checks before article download and LLM extraction."""

import re
import unicodedata
from dataclasses import dataclass
from difflib import SequenceMatcher
from pathlib import Path


E_NON_FACTOR_REPORT = "E_NON_FACTOR_REPORT"
E_METHODOLOGY_FRAMEWORK = "E_METHODOLOGY_FRAMEWORK"
E_SECOND_HAND_SUMMARY = "E_SECOND_HAND_SUMMARY"


@dataclass
class FilterDecision:
    keep: bool
    error_code: str
    reason: str
    matched_signals: list[str]


def _normalize(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).lower()
    return re.sub(r"[‐‑‒–—−]", "-", text)


_HARD_DOMAIN_EXCLUDE = re.compile(
    r"碳市场|银行业|电子行业|生猪|养殖|宏观(?:策略|周报|月报)?|债券|转债|国债|美债|固收|"
    r"行业配置|金股推荐|金股|策略周报|策略周评|策略观点|策略跟踪|策略视角|"
    r"风格月报|红利策略|北交所(?:投资)?策略|行业轮动策略|量价齐升|量价质|"
    r"(?<![a-z])(?:esg|cryptocurrenc\w*|bitcoin|stablecoin|money laundering)(?![a-z])"
)

_STRONG = re.compile(
    r"多因子(?:选股|模型|框架|研究)|选股因子|因子(?:挖掘|复现|构建|库|合成|体系|测试|全解析)|"
    r"(?:量价|动量|反转|波动率|换手率|基本面|知情交易)因子|金融工程|金工(?!具|业|艺)|"
    r"量化选股|指数增强|指增(?!长|加|幅|速)|"
    r"(?<![a-z])(?:alpha\s*(?:factors?|mining)|factor\s*models?|"
    r"formulaic\s*alphas?|fama[- ]french|empirical\s+asset\s+pricing)(?![a-z])"
)

_NOISE = re.compile(
    r"非金融|影响因子|环境保护|气候|碳排放|碳中和|碳交易|碳足迹|碳市场|绿色金融|"
    r"医学|医疗|疾病|病患|患者|临床|癌症|肿瘤|病理|生物|基因|蛋白质|细胞|病毒|药物|"
    r"糖尿病|高血压|心血管|冠心病|发病|致病|感染|死亡率|流行病|"
    r"物理|量子力学|动量(?:守恒|优化|梯度)|角动量|化学反应|农业生产|"
    r"生态(?:系统|因子)|气象|水文|降水|教育研究|教学|心理学|"
    r"宏观|量化宽松|货币政策|财政政策|经济形势|通胀|加息|降息|央行|政策拐点|"
    r"策略(?:观点|周|月报|季报|年报|点评|跟踪|报告|视角|专题)|投资策略|红利策略|行业轮动策略|"
    r"(?:年度?|季度?|[一二三四]季度|中期|半年度?)(?:a股|港股|市场)?策略|"
    r"行业(?:配置|研究|深度|专题|分析|报告|跟踪|周报|月报|观点|展望)|金股|"
    r"新股|打新|首发上市|债券|转债|国债|美债|信用债|利率债|债市|固收|固定收益|"
    r"大宗商品|商品期货|期货市场|原油|贵金属|量价齐升|量价质|风格月报|"
    r"(?:中报|年报|季报|财报|业绩|盈利)(?:解读|点评|综述|回顾|速递|快报)|"
    r"市场(?:回顾|复盘|点评|综述|周报|展望)|行情(?:复盘|回顾|点评)|"
    r"周观察|周观点|周评|周报|月报|早报|晨会|收盘点评|资金流(?:向|入|出|跟踪)|"
    r"etf(?:资金|流向|跟踪)|指数.{0,12}(?:季检|调整|调仓|调样|换股|再平衡|新规)|"
    r"综述|文献回顾|研究述评|大模型微调|"
    r"(?<![a-z])(?:esg|ipos?|cpi|pmi|gdp|qe|carbon|climate|biolog\w*|medical|clinical|"
    r"patients?|diseases?|cancer|genetics|genom\w*|proteins?|biomedical|diabetes|"
    r"impact factors?|risk factors? for|macroeconomic\w*|monetary policy|"
    r"quantitative easing|inflation|bonds?|treasur(?:ies|y yields?)|fixed[- ]income|commodit(?:y|ies)|"
    r"cryptocurrenc\w*|bitcoin|stablecoin|money laundering|"
    r"sector allocation|industry (?:research|allocation)|weekly (?:strategy|outlook)|"
    r"market (?:review|commentary|outlook)|earnings (?:review|commentary|calls?|recap)|"
    r"etf flows?|index rebalanc\w*|surveys?|literature review|systematic review|"
    r"fine[- ]?tun(?:e|ed|ing))(?![a-z])"
)

_FACTOR = re.compile(
    r"多因子|选股因子|选股模型|量化选股|量价(?:因子|特征|模型|选股)|"
    r"(?:动量|反转|波动率|换手率|非流动性|特质波动|残差|知情交易)(?:因子|效应|溢价|异象|特征|之谜|之力)|"
    r"因子(?:挖掘|复现|构建|库|测试|检验|合成|表现|动量|全解析)|"
    r"阿尔法|盈利预期|基本面量化|遗传规划|截面收益|超额收益|"
    r"(?<![a-z])(?:alpha\s*(?:mining|factors?|collections?|generation|discovery)|sue|pead|"
    r"factor (?:investing|zoo|pricing|mining|construction|replication|reproduction|model\w*)|"
    r"multi[- ]factor|cross[- ]sectional.*?returns?|"
    r"stock returns? predict\w*|return predictability|fama[- ]macbeth|"
    r"empirical\s+asset\s+pricing|machine learning in the chinese stock market|"
    r"asset pricing.*?(?:factors?|anomal\w*|cross[- ]sectional|momentum|volatility|liquidity)|"
    r"idiosyncratic (?:volatility|momentum)|momentum.*?(?:factors?|effects?|anomal\w*|strateg(?:y|ies)|stocks?)|"
    r"reversal.*?(?:factors?|effects?|anomal\w*|stocks?)|amihud|illiquidity|"
    r"size and value in china|technical indicators?.*?stock returns?|earnings surprises?|"
    r"(?:stock|equity) selection model|quantitative factors?)(?![a-z])"
)

_ACADEMIC = re.compile(
    r"(?<![a-z])papers?|academic|journal|arxiv|ssrn|openalex|crossref|semantic[-_ ]?scholar|论文|期刊"
)
_RESEARCH_PROSE = re.compile(
    r"本文|本研究|实证|截面收益|股票收益|this paper|we (?:study|show|examine|find)|"
    r"stock returns?|asset pricing|cross[- ]sectional"
)
_SECOND_HAND = re.compile(
    r"公众号|微信推文|二手转述|研报精读|研报摘要|ai摘要|新闻稿|财经媒体|转载自"
)
_METHODOLOGY_FRAMEWORK = re.compile(
    r"因子(?:择时|轮动|配置|筛选框架|挑选框架|组合优化|权重优化)|组合构建(?:框架|方法)|风险模型参数|"
    r"(?<![a-z])(?:taming the factor zoo|factor (?:timing|rotation|allocation|selection framework)|"
    r"factor zoo.{0,24}(?:bayesian|selection|shrinkage|machine learning)|"
    r"dynamic .{0,24}selection|portfolio construction framework)(?![a-z])"
)
_CONCRETE_FACTOR_OVERRIDE = re.compile(
    r"因子库|因子计算方式|单因子测试|因子公式|(?<![a-z])formulaic\s*alphas?(?![a-z])"
)
_TYPE_C_MONITOR = re.compile(
    r"(?:最近|近)一?周.{0,40}(?:最近|近)一?月|今年以来.{0,40}历史年化|因子表现监控"
)


def classify_article_metadata(
    title: str, *, summary: str = "", source_kind: str = "", institution: str = ""
) -> FilterDecision:
    """Only explicit title anchors can override a hard exclusion."""
    title = " ".join(_normalize(title).split())
    second_hand = _SECOND_HAND.search(title)
    if second_hand:
        return FilterDecision(
            False, E_SECOND_HAND_SUMMARY, "二手转述/摘要页，非公开原文（F类）", [second_hand[0]]
        )
    method = _METHODOLOGY_FRAMEWORK.search(title)
    if method and not _CONCRETE_FACTOR_OVERRIDE.search(title):
        return FilterDecision(
            False, E_METHODOLOGY_FRAMEWORK, "方法论/框架/择时轮动类文章（D类），非具体因子构造", [method[0]]
        )
    hard_excl = _HARD_DOMAIN_EXCLUDE.search(title)
    if hard_excl and not _CONCRETE_FACTOR_OVERRIDE.search(title):
        return FilterDecision(
            False, E_NON_FACTOR_REPORT, "非因子研报：标题命中硬排除领域", [hard_excl[0]]
        )
    match = _STRONG.search(title)
    if not match:
        noise = _NOISE.search(title)
        if noise:
            return FilterDecision(
                False, E_NON_FACTOR_REPORT, "非因子研报：标题命中排除项", [noise[0]]
            )
        match = _FACTOR.search(title)

    if match:
        return FilterDecision(True, "", "标题命中因子研究信号", [match[0]])

    if title and summary:
        summary = " ".join(_normalize(summary).split())
        academic = _ACADEMIC.search(source_kind.lower())
        if not source_kind and not institution:
            academic = _RESEARCH_PROSE.search(summary)
        if academic and not _NOISE.search(summary) and not _METHODOLOGY_FRAMEWORK.search(summary):
            combined = title + " " + summary
            match = _STRONG.search(combined) or _FACTOR.search(combined)
            if match:
                return FilterDecision(True, "", "论文摘要补充因子研究信号", [match[0]])

    return FilterDecision(False, E_NON_FACTOR_REPORT, "缺少因子挖掘或复现信号", [])


_DEFINITION = re.compile(
    r"因子(?:定义|构建|计算|库|公式)|计算公式|计算方式|净资产\s*/\s*总市值|"
    r"(?<![a-z])(?:formulas?|formulae|defined as|factor construction)(?![a-z])|"
    r"(?<![a-z])(?:ts_|(?:rank|delay|std|mean)\s*\()|\\(?:frac|sum)|"
    r"(?<![:/?&])\b[a-zA-Z_][a-zA-Z0-9_]{0,24}\s*=\s*(?!https?:|\d{4}-\d{2}|utf-8)[^=\n]{2,80}?(?:[/*+]|\s-\s)"
)
_BACKTEST = re.compile(
    r"rank\s*ic|(?<![a-z])ic(?:ir|均值|值)?(?![a-z])|信息系数|"
    r"多空(?:年化|收益|组合)|(?:十|五|10|5)分组|分层回测|分组收益|"
    r"information coefficient|(?:quantile|quintile|decile)s?|long[- ]short returns?"
)
_METRIC = re.compile(
    r"收益率|换手率|市盈率|市净率|收盘价|因子表现|因子检验|"
    r"fama[- ]macbeth|t[- ]stat|t值|sharpe|夏普比率|超额收益"
)
_COMMENTARY = re.compile(
    r"宏观|政策|央行|降息|加息|通胀|(?<!非)流动性|经济复苏|大盘|板块|行情|市场观点|"
    r"投资建议|建议关注|配置|推荐|看好|市场回顾|市场展望|策略观点|"
    r"market (?:outlook|commentary|review)|monetary policy|macroeco|inflation"
)


def classify_article_body(text: str, *, title: str = "", source_kind: str = "") -> FilterDecision:
    """Check parsed text independently of the metadata decision."""
    text = _normalize(text).strip()
    norm_title = _normalize(title)
    def_match = _DEFINITION.search(text)
    bt_match = _BACKTEST.search(text)

    method = _METHODOLOGY_FRAMEWORK.search(norm_title)
    if method and not (def_match and bt_match):
        return FilterDecision(
            False, E_METHODOLOGY_FRAMEWORK,
            "方法论/框架类文章（D类）且正文未同时提供具体因子公式与IC/回测证据，0-Token跳过", [method[0]]
        )

    if _TYPE_C_MONITOR.search(text) and not def_match:
        return FilterDecision(
            False, E_NON_FACTOR_REPORT,
            "纯表现监控跟踪（C类），缺少因子计算方式/公式定义，不新增因子", []
        )

    signals = [m[0] for m in (def_match, bt_match) if m]
    if signals:
        return FilterDecision(True, "", "正文命中因子定义或回测证据", signals)

    if len(text) >= 800:
        metric = _METRIC.search(text)
        if metric and (_STRONG.search(norm_title) or not (_NOISE.search(norm_title) or _COMMENTARY.search(text))):
            return FilterDecision(True, "", "正文命中量化指标", [metric[0]])

    return FilterDecision(
        False, E_NON_FACTOR_REPORT,
        "正文缺少因子公式定义与实证回测证据（IC/分组/多空），0-Token跳过", []
    )


def normalize_title_for_dedup(title: str) -> str:
    title = _normalize(title)
    title = re.sub(r"【[^】]*】|\[[^\]]*\]", "", title)
    title = re.sub(r"^\s*[\u4e00-\u9fff]{2,8}证券(?:研究报告|[\s:|/-]+)", "", title)
    title = re.sub(r"证券研究报告|深度报告|专题报告", "", title)
    return "".join(char for char in title if char.isalnum())


def titles_are_near_duplicate(title_a: str, title_b: str, threshold: float = 0.92) -> bool:
    na = normalize_title_for_dedup(title_a)
    nb = normalize_title_for_dedup(title_b)
    if na == nb:
        return True
    if min(len(na), len(nb)) < 8:
        return False
    return SequenceMatcher(None, na, nb).ratio() >= threshold


def is_abstract_only_record(*, local_path: str = "", source_kind: str = "", text: str = "") -> bool:
    """Check file presence and supplied evidence markers without reading the file."""
    if not local_path:
        return True
    path = Path(local_path)
    if not path.is_file() or path.name.lower().endswith("_abstract.txt"):
        return True
    if source_kind.lower() in ("crossref_abstract", "openalex_reference"):
        if path.suffix.lower() != ".pdf":
            return True
    return bool(re.search(r"Evidence\s+Level\s*:\s*abstract_only|Metadata\s+only", text, re.I))
