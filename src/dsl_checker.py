"""Deterministic DSL AST parser, operator/field validator, and error classifier.

Implements the official MVP grammar and error codes from:
- 因子算子库建设建议 (因子库.pdf) Section 4 & 8
- 因子自动化与跨平台适配架构方案.pdf Section 3 & 6
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import REGISTRY_DIR

# Lexer token patterns
_TOKEN_RE = re.compile(
    r"""
    (?P<SPACE>\s+)
  | (?P<NUMBER>(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)
  | (?P<IDENT>[A-Za-z_][A-Za-z0-9_]*)
  | (?P<OP>[+\-*/(),])
  | (?P<BAD>.)
    """,
    re.VERBOSE,
)

_FORBIDDEN_PYTHON_KEYWORDS = {
    "def", "lambda", "for", "while", "if", "else", "elif", "return",
    "import", "from", "class", "try", "except", "with", "as", "pass",
    "True", "False", "None",
}


class DSLSyntaxError(ValueError):
    pass


@dataclass
class ASTNode:
    kind: str  # num | field | unary | binop | call
    value: Any
    args: list["ASTNode"] = field(default_factory=list)

    def canonical(self) -> str:
        if self.kind == "num":
            # Normalize e.g. 20.0 -> 20, keep scientific/float compact
            v = float(self.value)
            if v.is_integer() and "e" not in str(self.value).lower():
                return str(int(v))
            return f"{v:g}"
        if self.kind == "field":
            return str(self.value)
        if self.kind == "unary":
            inner = self.args[0].canonical()
            if self.args[0].kind == "binop":
                return f"-({inner})"
            return f"-{inner}"
        if self.kind == "binop":
            left = self.args[0].canonical()
            right = self.args[1].canonical()
            return f"({left} {self.value} {right})"
        if self.kind == "call":
            rendered = ", ".join(a.canonical() for a in self.args)
            return f"{self.value}({rendered})"
        raise ValueError(f"Unknown AST kind: {self.kind}")


class _Parser:
    def __init__(self, expr: str) -> None:
        self.expr = expr
        self.tokens: list[tuple[str, str, int]] = []
        for m in _TOKEN_RE.finditer(expr):
            kind = m.lastgroup or "BAD"
            text = m.group()
            if kind == "SPACE":
                continue
            if kind == "BAD":
                raise DSLSyntaxError(f"非法字符 '{text}' (位置 {m.start()})")
            self.tokens.append((kind, text, m.start()))
        self.pos = 0

    def _peek(self) -> tuple[str, str, int] | None:
        return self.tokens[self.pos] if self.pos < len(self.tokens) else None

    def _consume(self, expected_text: str | None = None) -> tuple[str, str, int]:
        tok = self._peek()
        if tok is None:
            raise DSLSyntaxError("表达式意外结束")
        if expected_text is not None and tok[1] != expected_text:
            raise DSLSyntaxError(f"期望 '{expected_text}'，但遇到 '{tok[1]}' (位置 {tok[2]})")
        self.pos += 1
        return tok

    def parse(self) -> ASTNode:
        if not self.tokens:
            raise DSLSyntaxError("空表达式")
        node = self._parse_expr()
        if self._peek() is not None:
            tok = self._peek()
            raise DSLSyntaxError(f"多余符号 '{tok[1]}' (位置 {tok[2]})")
        return node

    def _parse_expr(self) -> ASTNode:
        node = self._parse_term()
        while (tok := self._peek()) is not None and tok[1] in ("+", "-"):
            op = self._consume()[1]
            right = self._parse_term()
            node = ASTNode("binop", op, [node, right])
        return node

    def _parse_term(self) -> ASTNode:
        node = self._parse_factor()
        while (tok := self._peek()) is not None and tok[1] in ("*", "/"):
            op = self._consume()[1]
            right = self._parse_factor()
            node = ASTNode("binop", op, [node, right])
        return node

    def _parse_factor(self) -> ASTNode:
        tok = self._peek()
        if tok is not None and tok[1] == "-":
            self._consume("-")
            return ASTNode("unary", "-", [self._parse_factor()])
        if tok is not None and tok[1] == "+":
            self._consume("+")
            return self._parse_factor()
        return self._parse_atom()

    def _parse_atom(self) -> ASTNode:
        tok = self._peek()
        if tok is None:
            raise DSLSyntaxError("缺少操作数")
        kind, text, pos = tok
        if kind == "NUMBER":
            self._consume()
            return ASTNode("num", text)
        if kind == "IDENT":
            if text in _FORBIDDEN_PYTHON_KEYWORDS:
                raise DSLSyntaxError(f"禁止出现 Python 关键字 '{text}' (位置 {pos})")
            self._consume()
            nxt = self._peek()
            if nxt is not None and nxt[1] == "(":
                self._consume("(")
                args: list[ASTNode] = []
                if (after := self._peek()) is not None and after[1] == ")":
                    raise DSLSyntaxError(f"函数 '{text}()' 参数列表不能为空 (位置 {pos})")
                args.append(self._parse_expr())
                while (sep := self._peek()) is not None and sep[1] == ",":
                    self._consume(",")
                    args.append(self._parse_expr())
                self._consume(")")
                return ASTNode("call", text, args)
            return ASTNode("field", text)
        if text == "(":
            self._consume("(")
            inner = self._parse_expr()
            self._consume(")")
            return inner
        raise DSLSyntaxError(f"无法解析的符号 '{text}' (位置 {pos})")


@dataclass
class DSLValidationResult:
    ok: bool
    error_code: str = ""          # "" | E_SYNTAX | E_UNKNOWN_OP | E_BAD_PARAM | E_MISSING_FIELD | E_LOOKAHEAD | E_AXIS
    reason: str = ""
    canonical_expr: str = ""
    operators_used: list[str] = field(default_factory=list)
    fields_used: list[str] = field(default_factory=list)
    unknown_operators: list[dict[str, Any]] = field(default_factory=list)
    missing_fields: list[str] = field(default_factory=list)
    window_params: dict[str, list[int]] = field(default_factory=dict)
    inferred_axis: str = "trading_day"


class DSLChecker:
    """Validates factor DSL expressions against official operator & field registries."""

    def __init__(
        self,
        operators_path: Path | None = None,
        fields_path: Path | None = None,
    ) -> None:
        op_path = operators_path or (REGISTRY_DIR / "operators_registry.json")
        fld_path = fields_path or (REGISTRY_DIR / "fields_registry.json")
        self.operators: dict[str, dict[str, Any]] = json.loads(
            op_path.read_text(encoding="utf-8")
        )["operators"]
        self.fields: dict[str, dict[str, Any]] = json.loads(
            fld_path.read_text(encoding="utf-8")
        )["fields"]

    def parse(self, expr: str) -> ASTNode:
        return _Parser(expr.strip()).parse()

    @staticmethod
    def _extract_numeric_literal(node: ASTNode) -> float | None:
        if node.kind == "num":
            return float(node.value)
        if node.kind == "unary" and node.value == "-" and node.args[0].kind == "num":
            return -float(node.args[0].value)
        return None

    def validate(self, expr: str, declared_axis: str = "trading_day") -> DSLValidationResult:
        cleaned = (expr or "").strip()
        if not cleaned:
            return DSLValidationResult(False, "E_SYNTAX", "formula_expr 为空")
        if "=" in cleaned or ";" in cleaned or "\n" in cleaned:
            return DSLValidationResult(False, "E_SYNTAX", "表达式禁止包含赋值语句、分号或多行代码")

        try:
            ast = self.parse(cleaned)
        except DSLSyntaxError as e:
            return DSLValidationResult(False, "E_SYNTAX", str(e))

        operators_used: list[str] = []
        fields_used: list[str] = []
        unknown_ops: list[dict[str, Any]] = []
        missing_fields: list[str] = []
        window_params: dict[str, list[int]] = {}
        first_error: tuple[str, str] | None = None
        axes_seen: set[str] = set()

        def set_err(code: str, msg: str) -> None:
            nonlocal first_error
            # Priority: E_LOOKAHEAD > E_UNKNOWN_OP > E_BAD_PARAM > E_MISSING_FIELD > E_AXIS
            prio = {"E_LOOKAHEAD": 1, "E_UNKNOWN_OP": 2, "E_BAD_PARAM": 3, "E_MISSING_FIELD": 4, "E_AXIS": 5}
            if first_error is None or prio.get(code, 9) < prio.get(first_error[0], 9):
                first_error = (code, msg)

        def collect_fields(node: ASTNode) -> list[str]:
            if node.kind == "field":
                return [str(node.value)]
            out: list[str] = []
            for a in node.args:
                out.extend(collect_fields(a))
            return out

        def collect_unwrapped_report_fields(node: ASTNode) -> list[str]:
            if node.kind == "call" and str(node.value) in ("pit_asof", "ttm", "yoy", "qoq"):
                return []
            if node.kind == "field":
                name = str(node.value)
                if name in self.fields and self.fields[name]["axis"] == "report_period":
                    return [name]
                return []
            out: list[str] = []
            for a in node.args:
                out.extend(collect_unwrapped_report_fields(a))
            return out

        def walk(node: ASTNode, inside_pit_wrapper: bool = False) -> None:
            if node.kind == "field":
                name = str(node.value)
                fields_used.append(name)
                if name not in self.fields:
                    if name not in missing_fields:
                        missing_fields.append(name)
                    set_err("E_MISSING_FIELD", f"未知数据字段 '{name}'（请确认字段字典或补充数据源）")
                else:
                    axis = self.fields[name]["axis"]
                    axes_seen.add(axis)
                return

            if node.kind == "call":
                op_name = str(node.value)
                operators_used.append(op_name)
                is_pit = inside_pit_wrapper or op_name in ("pit_asof", "ttm", "yoy", "qoq")

                if op_name not in self.operators:
                    sig_args = ", ".join(f"arg{i+1}" for i in range(len(node.args)))
                    unknown_ops.append(
                        {
                            "operator_name": op_name,
                            "suggested_signature": f"{op_name}({sig_args})",
                            "arity": len(node.args),
                            "required_fields": sorted(set(collect_fields(node))),
                        }
                    )
                    set_err("E_UNKNOWN_OP", f"算子 '{op_name}' 未在官方算子库登记，已触发算子需求单")
                    for a in node.args:
                        walk(a, is_pit)
                    return

                spec = self.operators[op_name]
                min_a, max_a = spec["arity"]
                if not (min_a <= len(node.args) <= max_a):
                    hint = ""
                    if op_name == "rank" and len(node.args) == 2:
                        hint = "（截面排名 rank 仅接受 1 个参数，时序分位请改用 ts_rank(x, d)）"
                    elif op_name in ("max", "min") and len(node.args) == 1:
                        hint = "（max/min 为双参运算，窗口极值请用 ts_max/ts_min）"
                    set_err(
                        "E_BAD_PARAM",
                        f"算子 '{op_name}' 期望 {min_a}..{max_a} 个参数，实际 {len(node.args)} 个{hint}",
                    )

                win_idx = spec.get("window_arg")
                if win_idx is not None and win_idx < len(node.args):
                    val = self._extract_numeric_literal(node.args[win_idx])
                    if val is None or not val.is_integer():
                        set_err(
                            "E_BAD_PARAM",
                            f"算子 '{op_name}' 第 {win_idx + 1} 个窗口参数必须为显式整数常量（遇到 '{node.args[win_idx].canonical()}'）",
                        )
                    else:
                        ival = int(val)
                        if spec.get("non_negative_lag") and ival < 0:
                            set_err("E_LOOKAHEAD", f"delay 步长 {ival} < 0，疑似引入未来数据")
                        elif not spec.get("allow_zero_window") and ival <= 0:
                            set_err("E_BAD_PARAM", f"算子 '{op_name}' 窗口参数 {ival} 必须 > 0")
                        elif ival > 1250:
                            set_err("E_BAD_PARAM", f"算子 '{op_name}' 窗口参数 {ival} 超出合理上限 (1250)")
                        else:
                            window_params.setdefault(op_name, []).append(ival)

                # Axis check: report_period fields inside trading-day rolling ops without pit wrapper
                if op_name in ("delay", "delta", "ts_mean", "ts_std", "ts_max", "ts_min", "ts_sum", "ts_rank", "stddev"):
                    rep_fields = collect_unwrapped_report_fields(node.args[0])
                    if rep_fields and not is_pit and declared_axis != "report_period":
                        set_err(
                            "E_AXIS",
                            f"财报字段 {rep_fields} 直接用于日频时序算子 '{op_name}'，需先用 pit_asof()/ttm() 对齐或声明 report_period 时间轴",
                        )

                for a in node.args:
                    walk(a, is_pit)
                return

            for a in node.args:
                walk(a, inside_pit_wrapper)

        walk(ast)

        inferred_axis = "report_period" if axes_seen == {"report_period"} else (declared_axis or "trading_day")
        canonical = ast.canonical()

        if first_error is not None:
            return DSLValidationResult(
                ok=False,
                error_code=first_error[0],
                reason=first_error[1],
                canonical_expr=canonical,
                operators_used=sorted(set(operators_used)),
                fields_used=sorted(set(fields_used)),
                unknown_operators=unknown_ops,
                missing_fields=sorted(set(missing_fields)),
                window_params=window_params,
                inferred_axis=inferred_axis,
            )

        return DSLValidationResult(
            ok=True,
            canonical_expr=canonical,
            operators_used=sorted(set(operators_used)),
            fields_used=sorted(set(fields_used)),
            window_params=window_params,
            inferred_axis=inferred_axis,
        )
