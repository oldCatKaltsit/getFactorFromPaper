"""L0 deterministic AST canonicalization + SHA-256 hashing for factor deduplication.

Reuses the official DSL lexer/parser from :mod:`src.dsl_checker`.
Canonicalization is:
- deterministic (operator aliases normalized, commutative operands sorted),
- domain-safe (never drops potentially NaN-producing subtrees or invalid constants,
  never blindly strips domain-changing ``log`` or tie-altering ``winsorize``),
- non-expanding (reduces ``x - delay(x, w)`` to ``delta(x, w)`` instead of
  exponentially expanding nested ``delta`` calls),
- idempotent (``canonicalize_ast(canonicalize_ast(n)) == canonicalize_ast(n)``),
- high-precision for numeric literals (``:.12g``).
"""
from __future__ import annotations

import hashlib
import math
from typing import Any

try:
    from ..dsl_checker import ASTNode, _Parser
    from .interfaces import L0Result
except ImportError:  # pragma: no cover
    from src.dsl_checker import ASTNode, _Parser
    from src.dedup.interfaces import L0Result

__all__ = [
    "canonicalize_ast",
    "canonicalize_expr",
    "l0_ast_hash",
]

_MAX_AST_DEPTH = 128


def _format_number(value: float) -> str:
    """Normalize finite numeric literal with round-trip-safe 12-digit precision."""
    v = float(value)
    if math.isnan(v):
        return "nan"
    if math.isinf(v):
        return "inf" if v > 0 else "-inf"
    if v == 0.0:
        v = 0.0
    if v.is_integer() and abs(v) < 1e15:
        return str(int(v))
    return f"{v:.12g}"


def _render_canonical(node: ASTNode) -> str:
    """Render canonical AST string preserving high numeric literal precision."""
    if node.kind == "num":
        return _format_number(float(node.value))
    if node.kind == "field":
        return str(node.value)
    if node.kind == "unary":
        inner = _render_canonical(node.args[0])
        if node.args[0].kind == "binop":
            return f"-({inner})"
        return f"-{inner}"
    if node.kind == "binop":
        left = _render_canonical(node.args[0])
        right = _render_canonical(node.args[1])
        return f"({left} {node.value} {right})"
    if node.kind == "call":
        rendered = ", ".join(_render_canonical(a) for a in node.args)
        return f"{node.value}({rendered})"
    raise ValueError(f"Unknown AST kind: {node.kind}")


def _num_node(value: float) -> ASTNode:
    return ASTNode("num", _format_number(value))


def _is_zero_number(node: ASTNode) -> bool:
    return node.kind == "num" and float(node.value) == 0.0


def _is_const_expr(node: ASTNode) -> bool:
    kind = node.kind
    if kind == "num":
        return True
    if kind == "unary":
        return len(node.args) == 1 and node.value in ("-", "+") and _is_const_expr(node.args[0])
    if kind == "binop":
        return (
            len(node.args) == 2
            and node.value in ("+", "-", "*", "/")
            and _is_const_expr(node.args[0])
            and _is_const_expr(node.args[1])
        )
    if kind == "call":
        return str(node.value) in ("sqrt", "abs") and len(node.args) == 1 and _is_const_expr(node.args[0])
    return False


def _try_eval_const(node: ASTNode) -> float | None:
    """Evaluate a pure constant expression; returns None if invalid/non-finite."""
    try:
        kind = node.kind
        if kind == "num":
            v = float(node.value)
            return v if math.isfinite(v) else None
        if kind == "unary" and len(node.args) == 1:
            v = _try_eval_const(node.args[0])
            if v is None:
                return None
            out = -v if node.value == "-" else (v if node.value == "+" else None)
            return out if out is not None and math.isfinite(out) else None
        if kind == "binop" and len(node.args) == 2:
            left = _try_eval_const(node.args[0])
            right = _try_eval_const(node.args[1])
            if left is None or right is None:
                return None
            op = node.value
            if op == "+":
                out = left + right
            elif op == "-":
                out = left - right
            elif op == "*":
                out = left * right
            elif op == "/":
                if right == 0.0:
                    return None
                out = left / right
            else:
                return None
            return out if math.isfinite(out) else None
        if kind == "call" and len(node.args) == 1:
            v = _try_eval_const(node.args[0])
            if v is None:
                return None
            op = str(node.value)
            if op == "sqrt":
                if v < 0.0:
                    return None
                out = math.sqrt(v)
                return out if math.isfinite(out) else None
            if op == "abs":
                out = abs(v)
                return out if math.isfinite(out) else None
    except (OverflowError, ValueError, ZeroDivisionError):
        return None
    return None


def _is_domain_safe(node: ASTNode) -> bool:
    """Conservative check: True only when node cannot introduce domain NaNs (div/log/sqrt)."""
    if node.kind == "num":
        return math.isfinite(float(node.value))
    if node.kind == "field":
        return True
    if node.kind == "unary":
        return len(node.args) == 1 and _is_domain_safe(node.args[0])
    if node.kind == "binop":
        return node.value in ("+", "-", "*") and all(_is_domain_safe(a) for a in node.args)
    return False


# ---------------------------------------------------------------------------
# Multiplication / division normal form
# ---------------------------------------------------------------------------

def _extract_mul(node: ASTNode) -> tuple[float, list[ASTNode]]:
    if node.kind == "unary" and node.value == "-" and len(node.args) == 1:
        c, factors = _extract_mul(node.args[0])
        return -c, factors
    if node.kind == "binop" and node.value == "*" and len(node.args) == 2:
        c1, f1 = _extract_mul(node.args[0])
        c2, f2 = _extract_mul(node.args[1])
        return c1 * c2, f1 + f2
    if node.kind == "num":
        return float(node.value), []
    return 1.0, [node]


def _left_assoc_mul(factors: list[ASTNode]) -> ASTNode:
    prod = factors[0]
    for factor in factors[1:]:
        prod = ASTNode("binop", "*", [prod, factor])
    return prod


def _normalize_mul_factors(constant: float, factors: list[ASTNode]) -> ASTNode:
    c = float(constant)
    ordered = sorted(factors, key=_render_canonical)
    if not ordered:
        return _num_node(c)
    if c == 0.0:
        # Only collapse 0 * x -> 0 when every factor is domain-safe (no log/div/sqrt NaN loss).
        if all(_is_domain_safe(f) for f in ordered):
            return _num_node(0.0)
        return _left_assoc_mul([_num_node(0.0)] + ordered)
    if c == 1.0:
        return _left_assoc_mul(ordered)
    if c == -1.0:
        prod = _left_assoc_mul(ordered)
        if prod.kind == "binop" and prod.value in ("+", "-"):
            return _canon_neg(prod)
        return ASTNode("unary", "-", [prod])
    return _left_assoc_mul([_num_node(c)] + ordered)


def _canon_div(left: ASTNode, right: ASTNode) -> ASTNode:
    if right.kind == "num":
        rv = float(right.value)
        if rv == 0.0:
            return ASTNode("binop", "/", [left, right])
        if rv == 1.0:
            return left
        if rv == -1.0:
            return _canon_neg(left)
        if left.kind == "num":
            return _num_node(float(left.value) / rv)
    return ASTNode("binop", "/", [left, right])


# ---------------------------------------------------------------------------
# Addition / subtraction normal form (coefficient-aware & strictly idempotent)
# ---------------------------------------------------------------------------

def _split_term_coeff(node: ASTNode) -> tuple[float, ASTNode | None]:
    """Split a canonical term into (numeric_coeff, positive_base_node | None)."""
    c, factors = _extract_mul(node)
    if not factors:
        return c, None
    ordered = sorted(factors, key=_render_canonical)
    if c == 0.0 and not all(_is_domain_safe(f) for f in ordered):
        # Preserve domain-unsafe zero products as an uncollapsible term.
        return 1.0, _left_assoc_mul([_num_node(0.0)] + ordered)
    return c, _left_assoc_mul(ordered)


def _collect_add_terms(node: ASTNode, sign: float, out: list[tuple[float, ASTNode | None]]) -> None:
    if node.kind == "binop" and node.value in ("+", "-") and len(node.args) == 2:
        _collect_add_terms(node.args[0], sign, out)
        right_sign = sign if node.value == "+" else -sign
        _collect_add_terms(node.args[1], right_sign, out)
        return
    if node.kind == "unary" and node.value == "-" and len(node.args) == 1:
        _collect_add_terms(node.args[0], -sign, out)
        return
    coeff, base = _split_term_coeff(node)
    out.append((sign * coeff, base))


def _build_scaled_term(abs_coeff: float, base: ASTNode) -> ASTNode:
    if abs_coeff == 1.0:
        return base
    return _normalize_mul_factors(abs_coeff, [base])


def _try_fold_delta(entries: list[tuple[float, ASTNode]], const_val: float) -> ASTNode | None:
    """Safely fold ``x - delay(x, w)`` -> ``delta(x, w)`` without expanding trees."""
    if const_val != 0.0 or len(entries) != 2:
        return None
    (c1, n1), (c2, n2) = entries
    if abs(c1) != 1.0 or abs(c2) != 1.0 or c1 + c2 != 0.0:
        return None
    for (ca, na), (cb, nb) in (((c1, n1), (c2, n2)), ((c2, n2), (c1, n1))):
        if nb.kind == "call" and str(nb.value) == "delay" and len(nb.args) == 2:
            if _render_canonical(nb.args[0]) == _render_canonical(na):
                delta_node = ASTNode("call", "delta", [na, nb.args[1]])
                return delta_node if ca > 0 else ASTNode("unary", "-", [delta_node])
    return None


def _build_additive(terms: list[tuple[float, ASTNode | None]]) -> ASTNode:
    const_val = 0.0
    grouped: dict[str, list[Any]] = {}
    unsafe_zero_terms: list[ASTNode] = []

    for coeff, base in terms:
        if base is None:
            const_val += coeff
            continue
        key = _render_canonical(base)
        entry = grouped.get(key)
        if entry is None:
            grouped[key] = [base, coeff]
        else:
            entry[1] += coeff

    entries: list[tuple[float, ASTNode]] = []
    for key in sorted(grouped.keys()):
        base, coeff = grouped[key]
        if coeff == 0.0:
            if not _is_domain_safe(base):
                unsafe_zero_terms.append(_left_assoc_mul([_num_node(0.0), base]))
            continue
        entries.append((coeff, base))

    for uz in unsafe_zero_terms:
        entries.append((1.0, uz))

    if not entries:
        return _num_node(const_val)

    folded = _try_fold_delta(entries, const_val)
    if folded is not None:
        return folded

    first_coeff, first_base = entries[0]
    first_abs = _build_scaled_term(abs(first_coeff), first_base)
    expr = _canon_neg(first_abs) if first_coeff < 0.0 else first_abs

    for coeff, base in entries[1:]:
        scaled = _build_scaled_term(abs(coeff), base)
        expr = ASTNode("binop", "-" if coeff < 0.0 else "+", [expr, scaled])

    if const_val != 0.0:
        if const_val > 0.0:
            expr = ASTNode("binop", "+", [expr, _num_node(const_val)])
        else:
            expr = ASTNode("binop", "-", [expr, _num_node(-const_val)])
    return expr


# ---------------------------------------------------------------------------
# Core recursive canonicalizer
# ---------------------------------------------------------------------------

def _canon_neg(node: ASTNode) -> ASTNode:
    if node.kind == "num":
        return _num_node(-float(node.value))
    if node.kind == "unary" and node.value == "-" and len(node.args) == 1:
        return node.args[0]
    if node.kind == "binop" and node.value in ("+", "-") and len(node.args) == 2:
        terms: list[tuple[float, ASTNode | None]] = []
        _collect_add_terms(node, -1.0, terms)
        return _build_additive(terms)
    if node.kind == "binop" and node.value == "*" and len(node.args) == 2:
        c, factors = _extract_mul(node)
        return _normalize_mul_factors(-c, factors)
    return ASTNode("unary", "-", [node])


def _canon_binop(op: str, left: ASTNode, right: ASTNode) -> ASTNode:
    if op == "+":
        terms: list[tuple[float, ASTNode | None]] = []
        _collect_add_terms(left, 1.0, terms)
        _collect_add_terms(right, 1.0, terms)
        return _build_additive(terms)
    if op == "-":
        terms = []
        _collect_add_terms(left, 1.0, terms)
        _collect_add_terms(right, -1.0, terms)
        return _build_additive(terms)
    if op == "*":
        c1, f1 = _extract_mul(left)
        c2, f2 = _extract_mul(right)
        return _normalize_mul_factors(c1 * c2, f1 + f2)
    if op == "/":
        return _canon_div(left, right)
    return ASTNode("binop", op, [left, right])


def _canon_call(name: str, args: list[ASTNode]) -> ASTNode:
    if name in ("add", "sub", "mul", "div") and len(args) == 2:
        op = {"add": "+", "sub": "-", "mul": "*", "div": "/"}[name]
        return _canon_binop(op, args[0], args[1])
    if name == "stddev" and len(args) == 2:
        return ASTNode("call", "ts_std", args)
    if name == "avg" and len(args) == 2:
        return ASTNode("call", "ts_mean", args)
    if name == "delay" and len(args) == 2:
        if _is_zero_number(args[1]):
            return args[0]
        return ASTNode("call", "delay", args)
    if name == "delta" and len(args) == 2:
        if _is_zero_number(args[1]) and _is_domain_safe(args[0]):
            return _num_node(0.0)
        return ASTNode("call", "delta", args)
    if name == "abs" and len(args) == 1:
        if args[0].kind == "num":
            return _num_node(abs(float(args[0].value)))
        return ASTNode("call", "abs", args)
    if name in ("max", "min", "and", "or") and len(args) == 2:
        a, b = args
        if _render_canonical(b) < _render_canonical(a):
            a, b = b, a
        return ASTNode("call", name, [a, b])
    if name in ("correlation", "covariance") and len(args) >= 3:
        a, b = args[0], args[1]
        if _render_canonical(b) < _render_canonical(a):
            a, b = b, a
        return ASTNode("call", name, [a, b, *args[2:]])
    return ASTNode("call", name, args)


def _canon(node: ASTNode, depth: int = 0) -> ASTNode:
    if depth > _MAX_AST_DEPTH:
        raise ValueError(f"AST depth exceeds safety limit ({_MAX_AST_DEPTH})")
    kind = node.kind
    if kind == "num":
        return _num_node(float(node.value))
    if kind == "field":
        return ASTNode("field", node.value)
    if kind == "unary":
        if node.value == "-" and len(node.args) == 1:
            return _canon_neg(_canon(node.args[0], depth + 1))
        return ASTNode("unary", node.value, [_canon(a, depth + 1) for a in node.args])
    if kind == "binop":
        if len(node.args) != 2:
            return ASTNode("binop", node.value, [_canon(a, depth + 1) for a in node.args])
        left = _canon(node.args[0], depth + 1)
        right = _canon(node.args[1], depth + 1)
        return _canon_binop(str(node.value), left, right)
    if kind == "call":
        args = [_canon(a, depth + 1) for a in node.args]
        return _canon_call(str(node.value), args)
    raise ValueError(f"Unknown AST kind: {kind}")


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def canonicalize_ast(node: ASTNode, *, strip_outer_monotonic: bool = True) -> ASTNode:
    """Return the deterministic, domain-safe canonical form of ``node``.

    When ``strip_outer_monotonic`` is True, strictly order-preserving/reversing
    full-domain shells are peeled **only from the root**:
    - unary negation ``-x``, leading sign of top-level additive polynomials
    - ``rank(x)``, ``zscore(x)``
    - finite scalar affine shifts/scales (``x + c``, ``c * x``, ``x / c``)

    Domain-narrowing ``log(x)`` and tie-altering ``winsorize(x, ...)`` are
    intentionally NOT stripped at L0; domain-safe equivalences like ``log(cap)``
    vs ``cap`` are handled accurately by L1.
    """
    cur = _canon(node)
    if not strip_outer_monotonic:
        return cur

    while True:
        if _is_const_expr(cur):
            break

        if cur.kind == "unary" and cur.value == "-" and len(cur.args) == 1:
            cur = cur.args[0]
            continue

        # Normalize leading sign of top-level additive polynomial so (open - close)
        # and (close - open) collapse identically and idempotently.
        if cur.kind == "binop" and cur.value in ("+", "-") and len(cur.args) == 2:
            terms: list[tuple[float, ASTNode | None]] = []
            _collect_add_terms(cur, 1.0, terms)
            non_const = [(c, b) for c, b in terms if b is not None]
            if non_const and non_const[0][0] < 0.0:
                cur = _canon_neg(cur)
                continue

        # Only globally order-preserving wrappers that preserve valid domain & ties.
        if cur.kind == "call" and len(cur.args) == 1:
            op = str(cur.value)
            if op in ("rank", "zscore"):
                cur = cur.args[0]
                continue

        if cur.kind == "binop" and len(cur.args) == 2:
            op = str(cur.value)
            left, right = cur.args
            lc = _is_const_expr(left)
            rc = _is_const_expr(right)

            if op in ("+", "-"):
                if lc and rc:
                    break
                if lc:
                    v = _try_eval_const(left)
                    if v is not None and math.isfinite(v):
                        cur = right
                        continue
                if rc:
                    v = _try_eval_const(right)
                    if v is not None and math.isfinite(v):
                        cur = left
                        continue
            elif op == "*":
                if lc and rc:
                    break
                if lc:
                    v = _try_eval_const(left)
                    if v is not None and math.isfinite(v) and v != 0.0:
                        cur = right
                        continue
                elif rc:
                    v = _try_eval_const(right)
                    if v is not None and math.isfinite(v) and v != 0.0:
                        cur = left
                        continue
            elif op == "/":
                if lc and rc:
                    break
                if rc and not lc:
                    v = _try_eval_const(right)
                    if v is not None and math.isfinite(v) and v != 0.0:
                        cur = left
                        continue

        break

    return cur


def canonicalize_expr(
    expr: str,
    *,
    frequency: str = "",
    include_frequency: bool = True,
    strip_outer_monotonic: bool = True,
) -> L0Result:
    """Parse, canonicalize, and SHA-256 hash a factor DSL expression."""
    ast = _Parser((expr or "").strip()).parse()
    canonical_node = canonicalize_ast(
        ast, strip_outer_monotonic=strip_outer_monotonic
    )
    canonical_ast_expr = _render_canonical(canonical_node)
    freq = (frequency or "").strip()
    payload = (
        f"{canonical_ast_expr}||{freq}" if include_frequency else canonical_ast_expr
    )
    ast_hash = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    return L0Result(
        canonical_ast_expr=canonical_ast_expr,
        ast_hash=ast_hash,
        frequency=freq,
    )


def l0_ast_hash(
    expr: str,
    *,
    frequency: str = "",
    include_frequency: bool = True,
    strip_outer_monotonic: bool = True,
) -> str:
    """Convenience wrapper returning only the L0 AST hash."""
    return canonicalize_expr(
        expr,
        frequency=frequency,
        include_frequency=include_frequency,
        strip_outer_monotonic=strip_outer_monotonic,
    ).ast_hash
