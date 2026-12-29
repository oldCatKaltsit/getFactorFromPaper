"""Four deterministic post-processing Hooks (zero LLM tokens):

Hook 1 (hook_verify_evidence): Verifies page quote existence & IC/ICIR table alignment.
Hook 2 (hook_validate_dsl):    AST checks formula_expr against operator/field registries.
Hook 3 (hook_export_outputs):  Enforces 18-col Factor DB CSV + cross-platform IR JSON + gaps.
Hook 4 (hook_record_telemetry):Logs per-call tokens/latency/RMB cost & checks budget cap.
"""
from __future__ import annotations

import csv
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import REGISTRY_DIR
from .source_policy import compute_factor_grade
from .db import StateStore, sha256_text
from .dedup import DedupDecision, FactorDeduplicator
from .dsl_checker import DSLChecker, DSLValidationResult
from .parser import ParsedDocument, compact, is_automatic_pair, normalize

E_NON_FACTOR_REPORT = "E_NON_FACTOR_REPORT"
E_METHODOLOGY_FRAMEWORK = "E_METHODOLOGY_FRAMEWORK"
E_NO_FULLTEXT_UNVERIFIED = "E_NO_FULLTEXT_UNVERIFIED"
E_NO_FORMULA = "E_NO_FORMULA"
E_OCR_OR_TABLE_FAIL = "E_OCR_OR_TABLE_FAIL"
E_MISSING_PAGE_EVIDENCE = "E_MISSING_PAGE_EVIDENCE"
E_AMBIGUOUS_SPEC = "E_AMBIGUOUS_SPEC"

SCHEMA_ENUMS: dict[str, Any] = json.loads(
    (REGISTRY_DIR / "schema_enums.json").read_text(encoding="utf-8")
)
CSV_COLUMNS: list[str] = SCHEMA_ENUMS["csv_columns"]
VALID_CATEGORIES: set[str] = set(SCHEMA_ENUMS["categories"])
VALID_FREQUENCIES: set[str] = set(SCHEMA_ENUMS["frequencies"])


@dataclass
class EvidenceCheckResult:
    verified: bool
    quote_matched: bool
    metric_matched: bool | None
    notes: str
    formula_verified: bool = False
    strict_verified: bool = False
    sha256_matched: bool = True
    evidence_ref: str = ""
    has_table_or_fig_ref: bool = False
    error_code: str = ""
    evidence_tier: str = ""


def _slugify(text: str, max_len: int = 36) -> str:
    s = re.sub(r"[^A-Za-z0-9]+", "_", (text or "").strip().lower()).strip("_")
    return (s[:max_len].strip("_") or "factor")


def build_factor_id(article: dict[str, Any], name_en: str, name_cn: str) -> str:
    kind = (article.get("source_kind") or "lit").upper()
    prefix_map = {"ARXIV": "ARXIV", "CATALOG": "LIT", "INBOX": "DOC", "WEB": "WEB"}
    prefix = prefix_map.get(kind, "LIT")
    short_art = re.sub(r"[^A-Za-z0-9]+", "", str(article.get("article_id", "")))[-10:] or "src"
    slug = _slugify(name_en or name_cn)
    return f"{prefix}_{short_art}:{slug}"


# ---------------------------------------------------------------------------
# Hook 1: Evidence Grounding & Metric Verification (reuses benchmark/flow.py)
# ---------------------------------------------------------------------------
def requires_ocr_review(candidate, doc):
    if candidate.get("source_from_ocr") is True or "ocr" in str(candidate.get("evidence_source", "")).lower():
        return True
    if not doc.ocr_pages:
        return False
    quote = compact(str(candidate.get("definition_quote") or ""))
    if quote and any(quote in compact(txt) for txt in doc.ocr_pages.values()):
        return True
    result = compact(str(candidate.get("result_quote") or ""))
    # Never promote an OCR-only quote via fuzzy prefix matching; accept native/slow/table text.
    in_text = lambda needle: any(_page_contains(doc, i, needle) for i in range(1, doc.page_count + 1))
    return (not quote or not in_text(quote) or (bool(result) and not in_text(result)))


_PLACEHOLDER_RE = re.compile(r"(?:未知|待核(?:验|实)?|待补充|N/?A|TBD|unknown|none|null|-)[。.]*", re.I)
_VALUE_RE = re.compile(r"(?:[+-]\s*)?(?:\d+(?:\.\d+)?|\.\d+)(?:\s*%)?")
_RETURN_LABEL_RE = re.compile(
    r"多空(?:年化|收益)?|分层(?:收益)?|年化超额|MFE(?:历史年化|组合)?|历史年化|近一?年年化|年化收益|超额收益|"
    r"long[-\s–—]*short|Sharpe|夏普", re.I
)
_IC_METRIC_KEYS = {"IC", "RANKIC", "ICIR", "RANKICIR", "IR"}
_EVIDENCE_LABEL_RE = re.compile(
    r"表\s*\d+|图\s*\d+|Table\s+\d+|Figure\s+\d+|Fig\.\s*\d+|公式\s*[(（]?\s*\d+", re.I
)
_CALENDAR_UNIT_RE = re.compile(r"自然月|自然日|日历月|季度|财报期|calendar\s+month", re.I)
_WINDOW_WARNING = "原文参数单位含自然时间口径，DSL 已按交易日近似，复现前需核对窗口对齐"


def _page_contains(doc: ParsedDocument, page: int, needle: str) -> bool:
    """Check native text, slow-track excerpts, and ODL hybrid formulas/tables."""
    if needle in compact(doc.pages[page - 1]):
        return True
    slow = getattr(doc, "slow_pages", {}).get(page, "")
    tables = getattr(doc, "tables", {}).get(page, [])
    odl_formulas = getattr(doc, "odl_formulas", {}).get(page, [])
    odl_tables = getattr(doc, "odl_tables", {}).get(page, [])
    return (
        needle in compact(slow)
        or any(needle in compact(table) for table in tables)
        or any(needle in compact(formula) for formula in odl_formulas)
        or any(needle in compact(table) for table in odl_tables)
    )


def _return_pair(quote: str, metric: str, value: str) -> bool:
    labels = _RETURN_LABEL_RE.findall(normalize(metric))
    if not labels or not _VALUE_RE.fullmatch(value):
        return False
    key = re.sub(r"[-\s–—]", "", labels[-1]).lower()
    text = normalize(quote)
    for match in _RETURN_LABEL_RE.finditer(text):
        if re.sub(r"[-\s–—]", "", match.group()).lower() != key:
            continue
        tail = text[match.end():match.end() + 80]
        number = _VALUE_RE.search(tail)
        if not number:
            continue
        between = tail[:number.start()]
        if re.search(r"[;。,]|(?:Rank\s*)?IC(?:IR)?(?![a-z])", between, re.I):
            continue
        if any(other != "年化超额" for other in _RETURN_LABEL_RE.findall(between)):
            continue
        if compact(number.group()) == value and not re.match(r"[eE][+-]?\d", tail[number.end():]):
            return True
    return False


def hook_verify_evidence(
    candidate: dict[str, Any],
    doc: ParsedDocument,
    *,
    expected_sha256: str = "",
    strict: bool = False,
) -> EvidenceCheckResult:
    """Verify definition_quote and optional IC/ICIR metric against source document."""
    expected = (expected_sha256 or "").strip().lower()
    sha256_matched = not expected or expected == (doc.sha256 or "").strip().lower()
    notes_parts: list[str] = []
    if not sha256_matched:
        notes_parts.append("原件SHA256不一致(需重抽)")
    def_quote = (candidate.get("definition_quote") or "").strip()
    def_page = candidate.get("definition_page")
    valid_page = type(def_page) is int and 1 <= def_page <= doc.page_count
    res_quote = (candidate.get("result_quote") or "").strip()
    evidence_ref = str(candidate.get("evidence_ref") or "").strip()
    has_label = bool(_EVIDENCE_LABEL_RE.search(evidence_ref or f"{def_quote}\n{res_quote}"))
    if not evidence_ref and valid_page:
        evidence_ref = f"P{def_page}"
    elif evidence_ref:
        ref_page = re.match(r"P\s*(\d+)", evidence_ref, re.I)
        if not ref_page or not 1 <= int(ref_page[1]) <= doc.page_count:
            notes_parts.append("证据定位页码无效")
        elif valid_page and int(ref_page[1]) != def_page:
            notes_parts.append("证据定位与定义页码不一致")
    if requires_ocr_review(candidate, doc):
        notes_parts.append("E_OCR_REVIEW")
        return EvidenceCheckResult(verified=False, quote_matched=False, metric_matched=None,
                                   notes="; ".join(notes_parts), sha256_matched=sha256_matched,
                                   evidence_ref=evidence_ref, has_table_or_fig_ref=has_label,
                                   error_code="E_OCR_REVIEW")
    metric = (candidate.get("reported_metric") or "").strip()
    raw_value = candidate.get("reported_value")
    metric_value = str(raw_value).strip() if raw_value is not None else ""
    factor_name = (candidate.get("name_en") or candidate.get("name_cn") or "").strip()

    quote_matched = False
    if _PLACEHOLDER_RE.fullmatch(compact(def_quote)):
        notes_parts.append("定义引文为占位词")
    elif def_quote:
        needle = compact(def_quote)
        # Check exact cited page first, then scan all pages for robustness
        if valid_page and _page_contains(doc, def_page, needle):
            quote_matched = True
            notes_parts.append(f"原文定义已核验(P{def_page})")
        if not quote_matched and len(needle) >= 12:
            for idx in range(1, doc.page_count + 1):
                if _page_contains(doc, idx, needle):
                    quote_matched = True
                    notes_parts.append(f"原文定义跨页匹配(P{idx})")
                    break
        if not quote_matched:
            # Fuzzy fallback: check longest 24-char anchor substring so minor PDF linebreaks don't false-reject
            anchor = needle[: min(len(needle), 28)]
            if len(anchor) >= 16 and any(_page_contains(doc, i, anchor) for i in range(1, doc.page_count + 1)):
                quote_matched = True
                notes_parts.append("原文定义锚点匹配")
            else:
                notes_parts.append("定义引文未在原文精确命中")
    else:
        notes_parts.append("模型未返回原文定义引文")

    if quote_matched:
        for field in ("original", "formula_latex"):
            anchor = compact(str(candidate.get(field) or ""))
            if anchor and not _PLACEHOLDER_RE.fullmatch(anchor) and anchor in compact(def_quote):
                notes_parts.append(f"定义引文包含公式锚点({field})")
                break

    metric_matched: bool | None = None
    metric_is_ic_family = False
    if any(_PLACEHOLDER_RE.fullmatch(compact(s)) for s in (metric, metric_value, res_quote)):
        metric_matched = False
        notes_parts.append("指标、数值或结果引文为占位词")
    elif metric and metric_value:
        key = re.sub(r"[_-]", "", compact(metric)).upper()
        metric_is_ic_family = key in _IC_METRIC_KEYS
        value = compact(metric_value)
        if not res_quote:
            metric_matched = False
            notes_parts.append("有指标数值但缺原文结果引文")
        elif _RETURN_LABEL_RE.search(metric):
            metric_matched = _return_pair(res_quote, metric, value)
        elif key in ("IC", "RANKIC") and (
            not _VALUE_RE.fullmatch(value)
            or abs(float(value.removesuffix("%"))) > (100 if value.endswith("%") else 1)
        ):
            metric_matched = False
            notes_parts.append("IC数值格式错误或超出合理范围(±1或±100%)")
        elif metric_is_ic_family and _RETURN_LABEL_RE.search(res_quote) and (
            not re.search(r"(?:rank\s*)?ic(?:ir)?|信息系数", res_quote, re.I)
            or any(
                _return_pair(res_quote, lbl, value)
                for lbl in set(_RETURN_LABEL_RE.findall(normalize(res_quote)))
            )
        ):
            metric_matched = False
            notes_parts.append("年化/多空/MFE收益不得填入IC/ICIR字段")
        else:
            metric_matched = is_automatic_pair(res_quote, metric, metric_value, factor_name=None)
            if not metric_matched and factor_name:
                metric_matched = is_automatic_pair(res_quote, metric, metric_value, factor_name=factor_name)
        notes_parts.append(
            f"指标核验通过({metric}={metric_value})"
            if metric_matched
            else f"指标未通过自动门禁({metric}={metric_value})"
        )

    raw_tier = str(candidate.get("evidence_tier") or "").strip().upper()
    if raw_tier == "C":
        evidence_tier = "C"
    elif quote_matched and metric_matched is True and metric_is_ic_family:
        evidence_tier = "A"
    elif quote_matched:
        evidence_tier = "B"
    else:
        evidence_tier = "C"

    strict_verified = quote_matched and metric_matched is True and sha256_matched
    verified = quote_matched and metric_matched is not False and sha256_matched
    return EvidenceCheckResult(
        verified=strict_verified if strict else verified,
        quote_matched=quote_matched,
        metric_matched=metric_matched,
        notes="; ".join(notes_parts),
        formula_verified=quote_matched,
        strict_verified=strict_verified,
        sha256_matched=sha256_matched,
        evidence_ref=evidence_ref,
        has_table_or_fig_ref=has_label,
        error_code=E_MISSING_PAGE_EVIDENCE if strict and not valid_page and not quote_matched else "",
        evidence_tier=evidence_tier,
    )


# ---------------------------------------------------------------------------
# Hook 2: DSL AST Validation & Operator Gap Generation
# ---------------------------------------------------------------------------
def hook_validate_dsl(
    checker: DSLChecker,
    candidate: dict[str, Any],
) -> DSLValidationResult:
    expr = (candidate.get("formula_expr") or "").strip()
    axis = (candidate.get("axis") or "trading_day").strip()
    return checker.validate(expr, declared_axis=axis)


# ---------------------------------------------------------------------------
# Hook 3: 18-Column Company Schema Normalization, Persistence & Export
# ---------------------------------------------------------------------------
def normalize_to_company_meta(
    candidate: dict[str, Any],
    article: dict[str, Any],
    dsl: DSLValidationResult,
    ev: EvidenceCheckResult,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, str]:
    """Validate and map candidate -> (18-col meta dict, cross-platform IR dict, error_reason)."""
    name_cn = (candidate.get("name_cn") or "").strip()
    name_en = (candidate.get("name_en") or "").strip()
    if not name_cn and not name_en:
        return None, None, "缺少因子中英文名称"
    name_cn = name_cn or name_en
    name_en = name_en or name_cn

    category = (candidate.get("category") or "").strip()
    if category not in VALID_CATEGORIES:
        # Safe normalization for common aliases
        alias = {
            "量价因子": "技术因子",
            "动量因子": "技术因子",
            "反转因子": "技术因子",
            "财务因子": "基本面因子",
            "波动率因子": "风险因子",
            "流动性因子": "技术因子",
            "风格因子": "风险因子",
            "文本情绪": "情绪因子",
        }
        category = alias.get(category, "")
        if category not in VALID_CATEGORIES:
            return None, None, f"category '{candidate.get('category')}' 不在官方 5 大类枚举中"

    subcategory = (candidate.get("subcategory") or "未分类").strip()
    frequency = (candidate.get("frequency") or "月频").strip()
    if frequency not in VALID_FREQUENCIES:
        freq_alias = {"day": "日频", "daily": "日频", "week": "周频", "weekly": "周频",
                      "month": "月频", "monthly": "月频", "quarter": "季频", "quarterly": "季频",
                      "event": "事件驱动", "intraday": "高频", "high": "高频"}
        frequency = freq_alias.get(frequency.lower(), "月频")

    definition = (candidate.get("definition") or "").strip()
    calc_logic = (candidate.get("calc_logic") or "").strip()
    if not definition or not calc_logic:
        return None, None, "缺少 definition 或 calc_logic"

    factor_id = build_factor_id(article, name_en, name_cn)
    evidence_ref = ev.evidence_ref or str(candidate.get("evidence_ref") or "").strip()
    raw_window_spec = str(candidate.get("raw_window_spec") or "").strip()
    ambiguity_notes = str(candidate.get("ambiguity_notes") or "").strip()
    if not ambiguity_notes and _CALENDAR_UNIT_RE.search(raw_window_spec) and any(
        window in {20, 21, 60, 63, 252} for windows in dsl.window_params.values() for window in windows
    ):
        ambiguity_notes = _WINDOW_WARNING
    raw_dir = str(candidate.get("direction") or "").strip().lower()
    if raw_dir in ("positive", "pos", "+", "正向", "正", "1"):
        direction = "positive"
    elif raw_dir in ("negative", "neg", "反向", "负", "-1"):
        direction = "negative"
    else:
        direction = ""
    raw_tier = (ev.evidence_tier or str(candidate.get("evidence_tier") or "")).strip().upper()
    evidence_tier = raw_tier if raw_tier in ("A", "B", "C") else ("B" if ev.quote_matched else "C")
    raw_cls = str(candidate.get("source_class") or "").strip().upper()
    if raw_cls in ("D", "F"):
        return None, None, f"来源类型为 {raw_cls}（方法论/框架或二手转述），按规范拒收"
    source_class = raw_cls if raw_cls in ("A", "B", "C", "E") else ""
    provenance = {
        "evidence_ref": evidence_ref,
        "raw_window_spec": raw_window_spec,
        "ambiguity_notes": ambiguity_notes,
        "direction": direction,
        "evidence_tier": evidence_tier,
        "source_class": source_class,
    }
    page_ref = f"P{candidate.get('definition_page')}" if candidate.get("definition_page") else "P?"
    quote_preview = (candidate.get("definition_quote") or "")[:160].replace("\n", " ")
    evidence_parts = [
        f"literature: {article.get('title', '')}",
        f"work_id={article.get('work_id', '')}",
        f"url={article.get('url', '')}",
        f"ref={evidence_ref or page_ref}",
        f"tier={evidence_tier}",
        f"dir={direction}" if direction else "",
        f"check={ev.notes}",
    ]
    if quote_preview:
        evidence_parts.append(f"quote=\"{quote_preview}\"")

    meta: dict[str, Any] = {
        "factor_id": factor_id,
        "name_cn": name_cn,
        "name_en": name_en,
        "category": category,
        "subcategory": subcategory,
        "data_source": (candidate.get("data_source") or "公开文献定义（待映射至 Quant API）").strip(),
        "frequency": frequency,
        "coverage": (candidate.get("coverage") or "原文样本市场（待映射全A）").strip(),
        "history_start": (candidate.get("history_start") or "").strip(),
        "definition": definition,
        "calc_logic": calc_logic,
        "formula_expr": dsl.canonical_expr,
        "formula_latex": (candidate.get("formula_latex") or "").strip(),
        "logic_notes": (candidate.get("logic_notes") or "").strip(),
        "application": (candidate.get("application") or "横截面选股 / 多因子研究候选").strip(),
        "cautions": (candidate.get("cautions") or "仅文献抽取(C级)，入产前需完成复权、停牌与PIT口径核验及真实面板验真。").strip(),
        "trust_tier": SCHEMA_ENUMS["default_literature_trust_tier"],  # Always "C"
        "trust_evidence": " | ".join(p for p in evidence_parts if p),
    }
    if ambiguity_notes and ambiguity_notes not in meta["cautions"]:
        meta["cautions"] += " " + ambiguity_notes

    # Cross-platform IR matching 因子自动化与跨平台适配架构方案.pdf Section 3
    ir: dict[str, Any] = {
        **provenance,
        "factor_id": factor_id,
        "formula": definition,
        "calc_expr": dsl.canonical_expr,
        "raw_expr": (candidate.get("formula_expr") or "").strip(),
        "dialect": "standard",
        "schema_version": "1.0",
        "definition_version": "1.0",
        "inputs": {
            fld: {"source": "pending_binding", "axis": dsl.inferred_axis}
            for fld in dsl.fields_used
        },
        "operators": dsl.operators_used,
        "axis": "report_period" if dsl.inferred_axis == "report_period" else "exchange_session",
        "group_by": "code",
        "order_by": "date",
        "include_today": True,
        "params": dsl.window_params,
        "missing": "strict",
        "source_article": {
            **provenance,
            "article_id": article.get("article_id"),
            "work_id": article.get("work_id"),
            "title": article.get("title"),
            "url": article.get("url"),
            "definition_page": candidate.get("definition_page"),
            "evidence_verified": ev.verified,
        },
    }
    region = article.get("region", "overseas")
    category = article.get("source_type", "academic_paper")
    ir.update(article_region=region, article_source_type=category)
    ir.update(compute_factor_grade(dict(candidate, frequency=frequency), evidence_verified=ev.verified,
                                   article_region=region, article_source_type=category, dsl_ok=dsl.ok))
    return meta, ir, ""


def hook_export_outputs(store: StateStore, output_dir: Path) -> dict[str, Path]:
    """Export all canonical artifacts from SQLite into output_dir."""
    output_dir.mkdir(parents=True, exist_ok=True)
    factors = store.list_all_factors()
    blocked = store.list_all_blocked()
    gaps = store.list_all_operator_gaps()

    # 1. Company 18-column Factor DB CSV (UTF-8 with BOM for Excel compatibility)
    csv_path = output_dir / "factors_meta.csv"
    with csv_path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_COLUMNS)
        writer.writeheader()
        for row in factors:
            meta = json.loads(row["meta_json"])
            writer.writerow({col: meta.get(col, "") for col in CSV_COLUMNS})

    # 2. Cross-platform standard IR JSONL
    ir_path = output_dir / "factors_ir.jsonl"
    with ir_path.open("w", encoding="utf-8") as f:
        for row in factors:
            ir = json.loads(row["ir_json"])
            for key in ("status_color", "color_reason", "team_impact_score", "article_region", "article_source_type"):
                ir[key] = row[key]
            f.write(json.dumps(ir, ensure_ascii=False) + "\n")

    # 3. Blocked records JSONL ("every input has an outcome, not just successes")
    blocked_path = output_dir / "blocked_records.jsonl"
    with blocked_path.open("w", encoding="utf-8") as f:
        for row in blocked:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")

    # 4. Aggregated Operator Gap Requests (Section 8 of 因子库.pdf)
    gaps_path = output_dir / "operator_gaps.jsonl"
    grouped: dict[str, dict[str, Any]] = {}
    for g in gaps:
        name = g["operator_name"]
        entry = grouped.setdefault(
            name,
            {
                "operator_name": name,
                "suggested_signature": g["suggested_signature"],
                "hit_count": 0,
                "required_fields": set(),
                "affected_factors": [],
                "source_examples": [],
            },
        )
        entry["hit_count"] += 1
        if g["required_fields"]:
            entry["required_fields"].update(x for x in g["required_fields"].split(",") if x)
        entry["affected_factors"].append(g["factor_name"] or g["formula_expr"])
        if len(entry["source_examples"]) < 5:
            entry["source_examples"].append(
                {
                    "work_id": g["work_id"],
                    "page_ref": g["page_ref"],
                    "formula_expr": g["formula_expr"],
                }
            )
    with gaps_path.open("w", encoding="utf-8") as f:
        for entry in sorted(grouped.values(), key=lambda x: -x["hit_count"]):
            out_row = dict(entry)
            out_row["required_fields"] = sorted(entry["required_fields"])
            out_row["affected_factors"] = sorted(set(entry["affected_factors"]))
            f.write(json.dumps(out_row, ensure_ascii=False) + "\n")

    return {
        "factors_meta_csv": csv_path,
        "factors_ir_jsonl": ir_path,
        "blocked_records_jsonl": blocked_path,
        "operator_gaps_jsonl": gaps_path,
    }


# ---------------------------------------------------------------------------
# Hook 4: AI Usage & Cost Telemetry + Budget Circuit Breaker
# ---------------------------------------------------------------------------
def compute_cost_rmb(
    prompt_tokens: int,
    cached_tokens: int,
    completion_tokens: int,
    pricing: dict[str, float],
) -> float:
    miss_tokens = max(0, prompt_tokens - cached_tokens)
    return (
        miss_tokens * float(pricing.get("input_miss", 2.0)) / 1_000_000.0
        + cached_tokens * float(pricing.get("input_hit", 0.2)) / 1_000_000.0
        + completion_tokens * float(pricing.get("output", 3.0)) / 1_000_000.0
    )


def hook_record_telemetry(
    store: StateStore,
    *,
    run_id: str,
    worker_id: str,
    article_id: str,
    stage: str,
    model: str,
    prompt_tokens: int,
    cached_tokens: int,
    completion_tokens: int,
    latency_ms: float,
    status: str,
    pricing: dict[str, float],
    budget: dict[str, float],
    error_msg: str = "",
    usage_source: str = "api",
    session_id: str = "",
) -> tuple[float, bool]:
    """Record one LLM call and return (cost_rmb, budget_tripped)."""
    cost = compute_cost_rmb(prompt_tokens, cached_tokens, completion_tokens, pricing)
    store.record_telemetry(
        run_id=run_id,
        worker_id=worker_id,
        article_id=article_id,
        stage=stage,
        model=model,
        prompt_tokens=prompt_tokens,
        cached_tokens=cached_tokens,
        completion_tokens=completion_tokens,
        cost_rmb=cost,
        latency_ms=latency_ms,
        status=status,
        error_msg=error_msg, usage_source=usage_source, session_id=session_id,
    )
    total_tokens, total_cost = store.get_total_spend()
    max_cost = float(budget.get("max_cost_rmb", 20.0))
    max_tokens = int(budget.get("max_total_tokens", 12_000_000))
    tripped = (max_cost > 0 and total_cost >= max_cost) or (max_tokens > 0 and total_tokens >= max_tokens)
    return cost, tripped


def canonical_factor_hash(canonical_expr: str, frequency: str) -> str:
    return sha256_text(f"{canonical_expr}||{frequency}")


def hook_check_duplicate(
    deduplicator: FactorDeduplicator | None,
    *,
    formula_expr: str,
    frequency: str = "",
    candidate_meta: dict[str, Any] | None = None,
    precomputed_fingerprint: list[float] | None = None,
) -> DedupDecision:
    """Deterministic L0/L1 (+ pluggable L2/L3) factor deduplication Hook."""
    if deduplicator is None:
        return DedupDecision(accepted=True, stage="DISABLED", reason="DEDUP_NOT_CONFIGURED")
    return deduplicator.check_duplicate(
        formula_expr,
        frequency=frequency,
        candidate_meta=candidate_meta,
        precomputed_fingerprint=precomputed_fingerprint,
    )
