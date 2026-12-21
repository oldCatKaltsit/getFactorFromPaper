"""L1 panel evaluator, synthetic benchmark panel, and random-projection fingerprints.

This module intentionally uses only the Python standard library (with an optional
numpy acceleration path inside :class:`RandomProjector`).  It provides:

* :class:`SyntheticBenchmarkPanel` -- deterministic T x M synthetic market panel
  covering all 25 registered fields with realistic cross-field couplings.
* :func:`evaluate_ast` / :func:`evaluate_expr` -- pure-Python evaluator covering
  all 47 operators in ``registry/operators_registry.json``.
* :class:`RandomProjector` -- fixed Rademacher random projection + L2 norm.
* :func:`panel_to_fingerprint` -- anchor-date cross-sectional average-rank
  fingerprint.
* :func:`compute_factor_fingerprint` -- convenience composition of the above.
"""
from __future__ import annotations

import bisect
import math
import random
from collections import deque
from typing import Any, Sequence

try:  # package import (src.dedup.panel_eval)
    from .interfaces import BenchmarkPanelProvider
    from ..dsl_checker import ASTNode, DSLChecker
except ImportError:  # pragma: no cover - direct path import fallback
    from interfaces import BenchmarkPanelProvider  # type: ignore
    from dsl_checker import ASTNode, DSLChecker  # type: ignore


_NAN = math.nan
_SUMPROD = getattr(math, "sumprod", None)
if _SUMPROD is None:  # pragma: no cover - Python < 3.12 fallback

    def _SUMPROD(a: Sequence[float], b: Sequence[float]) -> float:  # type: ignore
        return sum(x * y for x, y in zip(a, b))


# ---------------------------------------------------------------------------
# Synthetic benchmark panel
# ---------------------------------------------------------------------------

_FIELD_NAMES = (
    "close",
    "open",
    "high",
    "low",
    "volume",
    "amount",
    "returns",
    "turn",
    "vwap",
    "cap",
    "float_shares",
    "index_returns",
    "industry",
    "np_ttm",
    "np_q",
    "revenue",
    "net_assets",
    "total_assets",
    "cfo",
    "eps",
    "pe_ttm",
    "pb",
    "roe",
    "ep",
    "bm",
)


class SyntheticBenchmarkPanel(BenchmarkPanelProvider):
    """Deterministic synthetic equity panel with realistic finance couplings."""

    def __init__(
        self,
        n_dates: int = 300,
        n_stocks: int = 32,
        anchor_count: int = 24,
        seed: int = 20261221,
    ) -> None:
        self._n_dates = max(1, int(n_dates))
        self._n_stocks = max(1, int(n_stocks))
        self._seed = int(seed)
        self._n_groups = 8

        self._anchor_indices = self._select_anchors(
            self._n_dates, max(1, int(anchor_count))
        )

        rng = random.Random(self._seed)
        self._groups, self._fields = self._build_panel(rng)

    # -- anchor selection --------------------------------------------------

    @staticmethod
    def _select_anchors(n_dates: int, anchor_count: int) -> list[int]:
        if n_dates <= 1:
            return [0]
        count = max(1, min(anchor_count, n_dates))
        if count == n_dates:
            return list(range(n_dates))
        # Prefer a full 252-day warm-up when n_dates permits so 1-year rolling/lag
        # expressions have complete history across all anchors; fall back to 20%
        # warm-up on compact panels.
        if n_dates >= 252 + count:
            warmup = 252
        else:
            warmup = min(max(n_dates // 5, 0), n_dates - count)
        start = warmup
        if count == 1:
            return [n_dates - 1]
        span = (n_dates - 1) - start
        indices: list[int] = []
        last = -1
        for i in range(count):
            idx = start + (i * span) // (count - 1)
            if idx <= last:
                idx = last + 1
            if idx >= n_dates:
                idx = n_dates - 1
            indices.append(idx)
            last = idx
        # Ensure uniqueness/order even in degenerate tiny panels.
        return sorted(set(indices))[:count]

    # -- interface properties ---------------------------------------------

    @property
    def is_synthetic(self) -> bool:
        return True

    @property
    def panel_signature(self) -> str:
        return (
            f"synthetic_v2_t{self._n_dates}_m{self._n_stocks}"
            f"_a{len(self._anchor_indices)}_s{self._seed}"
        )

    @property
    def n_dates(self) -> int:
        return self._n_dates

    @property
    def n_stocks(self) -> int:
        return self._n_stocks

    @property
    def anchor_indices(self) -> list[int]:
        return list(self._anchor_indices)

    def get_field(self, field_name: str) -> list[list[float]]:
        if field_name not in self._fields:
            raise KeyError(f"Unknown field: {field_name}")
        return self._fields[field_name]

    def get_industry_groups(self) -> list[int]:
        return list(self._groups)

    def get_forward_returns(self) -> list[list[float]] | None:
        return None

    # -- data generation ---------------------------------------------------

    def _build_panel(
        self, rng: random.Random
    ) -> tuple[list[int], dict[str, list[list[float]]]]:
        T = self._n_dates
        M = self._n_stocks

        # Industry classification (8 groups, balanced round-robin then shuffled)
        groups = [i % self._n_groups for i in range(M)]
        rng.shuffle(groups)
        industry_mat = [[float(groups[i]) for i in range(M)] for _ in range(T)]

        # Market index daily returns: mild trend + volatility clustering
        index_returns_t: list[float] = []
        vol = 0.010
        for t in range(T):
            vol = 0.0008 + 0.92 * vol + 0.0014 * abs(rng.gauss(0.0, 0.5))
            vol = max(0.004, min(0.025, vol))
            trend = 0.0002 + 0.00035 * math.sin(t / 23.0)
            r = trend + vol * rng.gauss(0.0, 1.0)
            r = max(-0.06, min(0.06, r))
            index_returns_t.append(r)
        index_returns = [[index_returns_t[t]] * M for t in range(T)]

        # Industry daily factor returns
        industry_returns = [
            [rng.gauss(0.0, 0.0085) for _ in range(self._n_groups)]
            for _ in range(T)
        ]

        # Stock-level latent parameters
        betas = [rng.uniform(0.55, 1.45) for _ in range(M)]
        init_prices = [rng.uniform(6.0, 90.0) for _ in range(M)]
        base_float_shares = [rng.uniform(2.0e8, 4.0e9) for _ in range(M)]
        base_turn = [rng.uniform(0.004, 0.030) for _ in range(M)]

        # Daily returns = beta * market + industry + idiosyncratic
        returns: list[list[float]] = []
        for t in range(T):
            mkt = index_returns_t[t]
            ind_row = industry_returns[t]
            row: list[float] = []
            for i in range(M):
                g = groups[i]
                ind = ind_row[g] if 0 <= g < self._n_groups else 0.0
                idio = rng.gauss(0.0, 0.0155)
                r = betas[i] * mkt + ind + idio
                if r > 0.10:
                    r = 0.10
                elif r < -0.10:
                    r = -0.10
                row.append(r)
            returns.append(row)

        # Close prices from compounding returns
        close: list[list[float]] = [[0.0] * M for _ in range(T)]
        for i in range(M):
            p = init_prices[i]
            if p <= 0.0:
                p = 1.0
            close[0][i] = p
            for t in range(1, T):
                p *= 1.0 + returns[t][i]
                if p < 1.0e-4:
                    p = 1.0e-4
                close[t][i] = p

        # Open / high / low / vwap
        open_m: list[list[float]] = [[0.0] * M for _ in range(T)]
        high_m: list[list[float]] = [[0.0] * M for _ in range(T)]
        low_m: list[list[float]] = [[0.0] * M for _ in range(T)]
        vwap_m: list[list[float]] = [[0.0] * M for _ in range(T)]
        for t in range(T):
            prev_row = close[t - 1] if t > 0 else close[0]
            for i in range(M):
                gap = rng.gauss(0.0, 0.004)
                gap = max(-0.03, min(0.03, gap))
                op = prev_row[i] * (1.0 + gap)
                if op <= 1.0e-4:
                    op = 1.0e-4
                c = close[t][i]
                ret_abs = abs(returns[t][i])
                hi_pct = abs(rng.gauss(0.0, 0.009)) + 0.20 * ret_abs
                lo_pct = abs(rng.gauss(0.0, 0.009)) + 0.20 * ret_abs
                if hi_pct > 0.15:
                    hi_pct = 0.15
                if lo_pct > 0.15:
                    lo_pct = 0.15
                hi = max(op, c) * (1.0 + hi_pct)
                lo = min(op, c) * (1.0 - lo_pct)
                if lo <= 0.0:
                    lo = min(op, c) * 0.5
                base = (op + hi + lo + c) * 0.25
                vw = base * (1.0 + rng.uniform(-0.002, 0.002))
                if vw < lo:
                    vw = lo
                if vw > hi:
                    vw = hi
                open_m[t][i] = op
                high_m[t][i] = hi
                low_m[t][i] = lo
                vwap_m[t][i] = vw

        # Float shares: positive, very slowly varying
        float_shares: list[list[float]] = [[0.0] * M for _ in range(T)]
        for i in range(M):
            fs = base_float_shares[i]
            for t in range(T):
                if t > 0:
                    fs *= 1.0 + rng.uniform(-0.0004, 0.0006)
                    floor = base_float_shares[i] * 0.2
                    if fs < floor:
                        fs = floor
                float_shares[t][i] = fs

        # Turnover positively coupled to |returns| and intraday amplitude
        turn_m: list[list[float]] = [[0.0] * M for _ in range(T)]
        volume_m: list[list[float]] = [[0.0] * M for _ in range(T)]
        amount_m: list[list[float]] = [[0.0] * M for _ in range(T)]
        cap_m: list[list[float]] = [[0.0] * M for _ in range(T)]
        for t in range(T):
            for i in range(M):
                c = close[t][i]
                amp = (high_m[t][i] - low_m[t][i]) / c if c > 0.0 else 0.0
                ret_abs = abs(returns[t][i])
                noise = math.exp(rng.gauss(0.0, 0.25))
                turn = base_turn[i] * (0.35 + 14.0 * ret_abs + 10.0 * amp) * noise
                if turn < 1.0e-5:
                    turn = 1.0e-5
                elif turn > 0.5:
                    turn = 0.5
                fs = float_shares[t][i]
                vol = turn * fs
                vwap = vwap_m[t][i]
                turn_m[t][i] = turn
                volume_m[t][i] = vol
                amount_m[t][i] = vol * vwap
                cap_m[t][i] = c * fs

        # Quarterly financial statements (stepwise every ~60 trading days)
        Q = max(1, (T + 59) // 60)
        fin_keys = (
            "net_assets",
            "total_assets",
            "np_q",
            "np_ttm",
            "revenue",
            "cfo",
            "eps",
            "roe",
            "ep",
            "pe_ttm",
            "bm",
            "pb",
        )
        fin: dict[str, list[list[float]]] = {
            k: [[_NAN] * M for _ in range(T)] for k in fin_keys
        }

        for i in range(M):
            cap0 = close[0][i] * float_shares[0][i]
            pb0 = rng.uniform(0.9, 4.0)
            na = cap0 / pb0
            if na < 1.0e6:
                na = 1.0e6

            na_q: list[float] = []
            ta_q: list[float] = []
            npq_q: list[float] = []
            npttm_q: list[float] = []
            rev_q: list[float] = []
            cfo_q: list[float] = []
            npq_hist: list[float] = []

            for q in range(Q):
                if q > 0:
                    growth = rng.uniform(-0.03, 0.08)
                    na *= 1.0 + growth
                    if na < 1.0e4:
                        na = 1.0e4
                ta = na * rng.uniform(1.25, 2.5)
                rev = ta * rng.uniform(0.25, 0.95) * math.exp(rng.gauss(0.0, 0.08))
                if rev <= 1.0:
                    rev = 1.0
                margin = max(-0.18, min(0.30, rng.gauss(0.07, 0.05)))
                npq = rev * margin
                min_abs = max(1.0, rev * 0.002)
                if abs(npq) < min_abs:
                    npq = min_abs if margin >= 0.0 else -min_abs
                npq_hist.append(npq)
                tail = npq_hist[-4:]
                npttm = sum(tail) * 4.0 / len(tail)
                if abs(npttm) < 1.0e-6:
                    npttm = 1.0e-6 if npttm >= 0.0 else -1.0e-6
                cfo = npttm * rng.uniform(0.65, 1.40) + na * rng.gauss(0.0, 0.008)
                if abs(cfo) < 1.0e-6:
                    cfo = 1.0e-6 if cfo >= 0.0 else -1.0e-6

                na_q.append(na)
                ta_q.append(ta)
                npq_q.append(npq)
                npttm_q.append(npttm)
                rev_q.append(rev)
                cfo_q.append(cfo)

            for t in range(T):
                q = t // 60
                if q >= Q:
                    q = Q - 1
                na_v = na_q[q]
                ta_v = ta_q[q]
                npq_v = npq_q[q]
                npttm_v = npttm_q[q]
                rev_v = rev_q[q]
                cfo_v = cfo_q[q]
                fs = float_shares[t][i]
                cap_v = cap_m[t][i]

                fin["net_assets"][t][i] = na_v
                fin["total_assets"][t][i] = ta_v
                fin["np_q"][t][i] = npq_v
                fin["np_ttm"][t][i] = npttm_v
                fin["revenue"][t][i] = rev_v
                fin["cfo"][t][i] = cfo_v
                fin["eps"][t][i] = npttm_v / fs
                fin["roe"][t][i] = npttm_v / na_v
                fin["ep"][t][i] = npttm_v / cap_v
                fin["bm"][t][i] = na_v / cap_v
                fin["pe_ttm"][t][i] = (
                    cap_v / npttm_v if abs(npttm_v) >= 1.0e-12 else _NAN
                )
                fin["pb"][t][i] = cap_v / na_v

        fields: dict[str, list[list[float]]] = {
            "close": close,
            "open": open_m,
            "high": high_m,
            "low": low_m,
            "volume": volume_m,
            "amount": amount_m,
            "returns": returns,
            "turn": turn_m,
            "vwap": vwap_m,
            "cap": cap_m,
            "float_shares": float_shares,
            "index_returns": index_returns,
            "industry": industry_mat,
        }
        fields.update(fin)
        # Guarantee all 25 registry fields are present.
        for name in _FIELD_NAMES:
            if name not in fields:
                fields[name] = [[_NAN] * M for _ in range(T)]
        return groups, fields


# ---------------------------------------------------------------------------
# Small numeric / matrix helpers
# ---------------------------------------------------------------------------


def _sanitize(v: Any) -> float:
    if v is None:
        return _NAN
    try:
        f = float(v)
    except Exception:
        return _NAN
    return f if math.isfinite(f) else _NAN


def _truthy(v: Any) -> bool:
    if v is None:
        return False
    try:
        f = float(v)
    except Exception:
        return False
    return math.isfinite(f) and f != 0.0


def _safe_add(x: float, y: float) -> float:
    z = x + y
    return z if math.isfinite(z) else _NAN


def _safe_sub(x: float, y: float) -> float:
    z = x - y
    return z if math.isfinite(z) else _NAN


def _safe_mul(x: float, y: float) -> float:
    z = x * y
    return z if math.isfinite(z) else _NAN


def _safe_div(x: float, y: float) -> float:
    if y == 0.0:
        return _NAN
    try:
        z = x / y
    except (ZeroDivisionError, OverflowError):
        return _NAN
    return z if math.isfinite(z) else _NAN


def _safe_log(x: float) -> float:
    if not math.isfinite(x) or x <= 0.0:
        return _NAN
    z = math.log(x)
    return z if math.isfinite(z) else _NAN


def _safe_sqrt(x: float) -> float:
    if not math.isfinite(x) or x < 0.0:
        return _NAN
    z = math.sqrt(x)
    return z if math.isfinite(z) else _NAN


def _safe_abs(x: float) -> float:
    if not math.isfinite(x):
        return _NAN
    return abs(x)


def _safe_sign(x: float) -> float:
    if not math.isfinite(x):
        return _NAN
    if x > 0.0:
        return 1.0
    if x < 0.0:
        return -1.0
    return 0.0


def _safe_neg(x: float) -> float:
    if not math.isfinite(x):
        return _NAN
    return -x


def _safe_max(x: float, y: float) -> float:
    if not (math.isfinite(x) and math.isfinite(y)):
        return _NAN
    return x if x >= y else y


def _safe_min(x: float, y: float) -> float:
    if not (math.isfinite(x) and math.isfinite(y)):
        return _NAN
    return x if x <= y else y


def _op_greater(x: float, y: float) -> float:
    if not (math.isfinite(x) and math.isfinite(y)):
        return 0.0
    return 1.0 if x > y else 0.0


def _op_less(x: float, y: float) -> float:
    if not (math.isfinite(x) and math.isfinite(y)):
        return 0.0
    return 1.0 if x < y else 0.0


def _op_isnull(x: float) -> float:
    return 0.0 if math.isfinite(x) else 1.0


def _op_and(x: float, y: float) -> float:
    return 1.0 if (_truthy(x) and _truthy(y)) else 0.0


def _op_or(x: float, y: float) -> float:
    return 1.0 if (_truthy(x) or _truthy(y)) else 0.0


def _unary_op(value: Any, fn: Any) -> Any:
    if isinstance(value, list):
        return [[_sanitize(fn(x)) for x in row] for row in value]
    return _sanitize(fn(float(value)))


def _binary_op(left: Any, right: Any, fn: Any) -> Any:
    left_mat = isinstance(left, list)
    right_mat = isinstance(right, list)
    if not left_mat and not right_mat:
        return _sanitize(fn(float(left), float(right)))
    if left_mat and right_mat:
        return [
            [_sanitize(fn(x, y)) for x, y in zip(lrow, rrow)]
            for lrow, rrow in zip(left, right)
        ]
    if left_mat:
        y = float(right)
        return [[_sanitize(fn(x, y)) for x in row] for row in left]
    x = float(left)
    return [[_sanitize(fn(x, y)) for y in row] for row in right]


def _ternary_where(cond: Any, a: Any, b: Any) -> Any:
    c_mat = isinstance(cond, list)
    a_mat = isinstance(a, list)
    b_mat = isinstance(b, list)
    if not (c_mat or a_mat or b_mat):
        return _sanitize(a if _truthy(cond) else b)
    ref = cond if c_mat else (a if a_mat else b)
    rows = len(ref)
    out: list[list[float]] = []
    for t in range(rows):
        c_row = cond[t] if c_mat else None
        a_row = a[t] if a_mat else None
        b_row = b[t] if b_mat else None
        width = len(ref[t])
        row: list[float] = []
        for j in range(width):
            cv = c_row[j] if c_row is not None else cond
            av = a_row[j] if a_row is not None else a
            bv = b_row[j] if b_row is not None else b
            row.append(_sanitize(av if _truthy(cv) else bv))
        out.append(row)
    return out


def _ensure_matrix(value: Any, T: int, M: int) -> list[list[float]]:
    if isinstance(value, list):
        return value
    x = _sanitize(value)
    row = [x] * M
    return [row[:] for _ in range(T)]


def _get_int_arg(value: Any, default: int = 1) -> int:
    if isinstance(value, list):
        for row in value:
            for x in row:
                if isinstance(x, (int, float)) and math.isfinite(x):
                    return int(round(float(x)))
        return default
    try:
        f = float(value)
    except Exception:
        return default
    if not math.isfinite(f):
        return default
    return int(round(f))


def _get_float_arg(value: Any, default: float = 0.01) -> float:
    if isinstance(value, list):
        for row in value:
            for x in row:
                if isinstance(x, (int, float)) and math.isfinite(x):
                    return float(x)
        return default
    try:
        f = float(value)
    except Exception:
        return default
    return f if math.isfinite(f) else default


def _clamp_window(w: int, T: int) -> int:
    if T <= 0:
        return 1
    if w <= 0:
        return 1
    # Do not silently truncate windows larger than T; callers return NaN when w > T.
    return int(w)


def _clamp_lag(lag: int, T: int) -> int:
    if T <= 0 or lag < 0:
        return 0
    # Do not silently clamp lag >= T; _delay_matrix naturally yields NaN.
    return int(lag)


def _average_ranks(values: list[float]) -> list[float]:
    """Return 1-based average ranks (ties receive the mean rank)."""
    n = len(values)
    if n == 0:
        return []
    order = sorted(range(n), key=values.__getitem__)
    ranks = [0.0] * n
    i = 0
    while i < n:
        j = i + 1
        v = values[order[i]]
        while j < n and values[order[j]] == v:
            j += 1
        avg = (i + 1 + j) / 2.0
        for k in range(i, j):
            ranks[order[k]] = avg
        i = j
    return ranks


# ---------------------------------------------------------------------------
# Time-series helpers
# ---------------------------------------------------------------------------


def _delay_matrix(matrix: list[list[float]], lag: int) -> list[list[float]]:
    T = len(matrix)
    if T == 0:
        return []
    M = len(matrix[0])
    if lag <= 0:
        return [row[:] for row in matrix]
    out: list[list[float]] = [[_NAN] * M for _ in range(T)]
    for t in range(lag, T):
        out[t] = matrix[t - lag][:]
    return out


def _rolling_basic(
    matrix: list[list[float]], w: int, mode: str
) -> list[list[float]]:
    T = len(matrix)
    if T == 0:
        return []
    M = len(matrix[0])
    out: list[list[float]] = [[_NAN] * M for _ in range(T)]
    if w > T:
        return out
    for j in range(M):
        q: deque[Any] = deque()
        s = 0.0
        cnt = 0
        for t in range(T):
            v = matrix[t][j]
            if isinstance(v, (int, float)) and math.isfinite(v):
                fv = float(v)
                q.append(fv)
                s += fv
                cnt += 1
            else:
                q.append(None)
            if len(q) > w:
                old = q.popleft()
                if old is not None:
                    s -= old
                    cnt -= 1
            if mode == "sum":
                if cnt > 0:
                    out[t][j] = s if math.isfinite(s) else _NAN
            elif mode == "mean":
                if cnt > 0:
                    val = s / cnt
                    out[t][j] = val if math.isfinite(val) else _NAN
            else:  # std: centered two-pass avoids catastrophic cancellation on large constants
                if cnt >= 2:
                    vals = [x for x in q if x is not None]
                    if min(vals) == max(vals):
                        out[t][j] = 0.0
                    else:
                        mean = sum(vals) / cnt
                        var = sum((x - mean) * (x - mean) for x in vals) / cnt
                        if var < 0.0:
                            var = 0.0
                        val = math.sqrt(var)
                        out[t][j] = val if math.isfinite(val) else _NAN
                elif cnt == 1:
                    out[t][j] = 0.0
    return out


def _rolling_order_stat(
    matrix: list[list[float]], w: int, mode: str
) -> list[list[float]]:
    T = len(matrix)
    if T == 0:
        return []
    M = len(matrix[0])
    out: list[list[float]] = [[_NAN] * M for _ in range(T)]
    if w > T:
        return out
    for j in range(M):
        q: deque[Any] = deque()
        sorted_vals: list[float] = []
        for t in range(T):
            raw = matrix[t][j]
            if isinstance(raw, (int, float)) and math.isfinite(raw):
                v = float(raw)
                q.append(v)
                bisect.insort(sorted_vals, v)
            else:
                v = _NAN
                q.append(None)
            if len(q) > w:
                old = q.popleft()
                if old is not None:
                    idx = bisect.bisect_left(sorted_vals, old)
                    if idx < len(sorted_vals):
                        del sorted_vals[idx]
            if mode == "max":
                if sorted_vals:
                    out[t][j] = sorted_vals[-1]
            elif mode == "min":
                if sorted_vals:
                    out[t][j] = sorted_vals[0]
            elif mode == "median":
                n = len(sorted_vals)
                if n > 0:
                    if n & 1:
                        out[t][j] = sorted_vals[n // 2]
                    else:
                        out[t][j] = 0.5 * (
                            sorted_vals[n // 2 - 1] + sorted_vals[n // 2]
                        )
            else:  # ts_rank
                if math.isfinite(v) and sorted_vals:
                    n = len(sorted_vals)
                    if n <= 1:
                        out[t][j] = 0.5
                    else:
                        left = bisect.bisect_left(sorted_vals, v)
                        right = bisect.bisect_right(sorted_vals, v)
                        avg_rank0 = left + (right - left - 1) / 2.0
                        out[t][j] = avg_rank0 / (n - 1.0)
    return out


def _rolling_product(matrix: list[list[float]], w: int) -> list[list[float]]:
    T = len(matrix)
    if T == 0:
        return []
    M = len(matrix[0])
    out: list[list[float]] = [[_NAN] * M for _ in range(T)]
    if w > T:
        return out
    for j in range(M):
        q: deque[Any] = deque()
        for t in range(T):
            raw = matrix[t][j]
            if isinstance(raw, (int, float)) and math.isfinite(raw):
                q.append(float(raw))
            else:
                q.append(None)
            if len(q) > w:
                q.popleft()
            prod = 1.0
            seen = False
            ok = True
            for x in q:
                if x is not None:
                    prod *= x
                    seen = True
                    if not math.isfinite(prod):
                        ok = False
                        break
            if seen and ok and math.isfinite(prod):
                out[t][j] = prod
    return out


def _rolling_decay_linear(
    matrix: list[list[float]], w: int
) -> list[list[float]]:
    T = len(matrix)
    if T == 0:
        return []
    M = len(matrix[0])
    out: list[list[float]] = [[_NAN] * M for _ in range(T)]
    if w > T:
        return out
    for j in range(M):
        q: deque[Any] = deque()
        for t in range(T):
            raw = matrix[t][j]
            if isinstance(raw, (int, float)) and math.isfinite(raw):
                q.append(float(raw))
            else:
                q.append(None)
            if len(q) > w:
                q.popleft()
            num = 0.0
            den = 0.0
            for idx, x in enumerate(q):
                if x is not None:
                    wt = idx + 1.0
                    num += wt * x
                    den += wt
            if den > 0.0:
                val = num / den
                if math.isfinite(val):
                    out[t][j] = val
    return out


def _rolling_pair_stat(
    y_mat: list[list[float]],
    x_mat: list[list[float]],
    w: int,
    mode: str,
) -> list[list[float]]:
    T = len(y_mat)
    if T == 0:
        return []
    M = len(y_mat[0])
    out: list[list[float]] = [[_NAN] * M for _ in range(T)]
    if w > T:
        return out
    for j in range(M):
        q: deque[tuple[int, float, float]] = deque()
        sx = 0.0
        sy = 0.0
        sxx = 0.0
        syy = 0.0
        sxy = 0.0
        for t in range(T):
            yv = y_mat[t][j]
            xv = x_mat[t][j]
            if (
                isinstance(yv, (int, float))
                and isinstance(xv, (int, float))
                and math.isfinite(yv)
                and math.isfinite(xv)
            ):
                fy = float(yv)
                fx = float(xv)
                q.append((t, fy, fx))
                sx += fx
                sy += fy
                sxx += fx * fx
                syy += fy * fy
                sxy += fx * fy
            cutoff = t - w + 1
            while q and q[0][0] < cutoff:
                _, oy, ox = q.popleft()
                sx -= ox
                sy -= oy
                sxx -= ox * ox
                syy -= oy * oy
                sxy -= ox * oy
            n = len(q)
            if n < 2:
                continue
            mx = sx / n
            my = sy / n
            varx = sum((ox - mx) * (ox - mx) for _, _, ox in q) / n
            vary = sum((oy - my) * (oy - my) for _, oy, _ in q) / n
            cov = sum((ox - mx) * (oy - my) for _, oy, ox in q) / n
            scale_x = abs(sxx / n)
            scale_y = abs(syy / n)
            tol_x = max(1.0e-24 * scale_x, 1.0e-300)
            tol_y = max(1.0e-24 * scale_y, 1.0e-300)
            if mode == "cov":
                out[t][j] = cov if math.isfinite(cov) else _NAN
            elif mode == "corr":
                if varx > tol_x and vary > tol_y:
                    val = cov / math.sqrt(varx * vary)
                    if math.isfinite(val):
                        if val > 1.0:
                            val = 1.0
                        elif val < -1.0:
                            val = -1.0
                        out[t][j] = val
            elif mode == "slope":
                if varx > tol_x:
                    val = cov / varx
                    out[t][j] = val if math.isfinite(val) else _NAN
            else:  # ols_resid(y, x)
                y_now = y_mat[t][j]
                x_now = x_mat[t][j]
                if not (
                    isinstance(y_now, (int, float))
                    and isinstance(x_now, (int, float))
                    and math.isfinite(y_now)
                    and math.isfinite(x_now)
                ):
                    continue
                fy = float(y_now)
                fx = float(x_now)
                if varx > tol_x:
                    slope = cov / varx
                    intercept = my - slope * mx
                else:
                    slope = 0.0
                    intercept = my
                resid = fy - (intercept + slope * fx)
                out[t][j] = resid if math.isfinite(resid) else _NAN
    return out


# ---------------------------------------------------------------------------
# Cross-sectional helpers
# ---------------------------------------------------------------------------


def _cross_rank(matrix: list[list[float]]) -> list[list[float]]:
    T = len(matrix)
    if T == 0:
        return []
    M = len(matrix[0])
    out: list[list[float]] = [[_NAN] * M for _ in range(T)]
    for t, row in enumerate(matrix):
        idx = [
            j
            for j, v in enumerate(row)
            if isinstance(v, (int, float)) and math.isfinite(v)
        ]
        n = len(idx)
        if n == 0:
            continue
        vals = [float(row[j]) for j in idx]
        ranks = _average_ranks(vals)
        if n == 1:
            out[t][idx[0]] = 0.5
        else:
            denom = n - 1.0
            for k, j in enumerate(idx):
                out[t][j] = (ranks[k] - 1.0) / denom
    return out


def _cross_zscore(matrix: list[list[float]]) -> list[list[float]]:
    T = len(matrix)
    if T == 0:
        return []
    M = len(matrix[0])
    out: list[list[float]] = [[_NAN] * M for _ in range(T)]
    for t, row in enumerate(matrix):
        idx = [
            j
            for j, v in enumerate(row)
            if isinstance(v, (int, float)) and math.isfinite(v)
        ]
        n = len(idx)
        if n == 0:
            continue
        vals = [float(row[j]) for j in idx]
        mean = sum(vals) / n
        var = sum((v - mean) * (v - mean) for v in vals) / n
        mean_sq = sum(v * v for v in vals) / n
        if var <= max(1.0e-24 * mean_sq, 1.0e-300):
            continue
        std = math.sqrt(var)
        if std <= 0.0 or not math.isfinite(std):
            continue
        for j in idx:
            val = (float(row[j]) - mean) / std
            out[t][j] = val if math.isfinite(val) else _NAN
    return out


def _quantile_sorted(sorted_vals: list[float], q: float) -> float:
    n = len(sorted_vals)
    if n == 0:
        return _NAN
    if q <= 0.0:
        return sorted_vals[0]
    if q >= 1.0:
        return sorted_vals[-1]
    pos = q * (n - 1)
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return sorted_vals[lo]
    frac = pos - lo
    return sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac


def _cross_winsorize(
    matrix: list[list[float]], params: list[float]
) -> list[list[float]]:
    T = len(matrix)
    if T == 0:
        return []
    M = len(matrix[0])
    out: list[list[float]] = [[_NAN] * M for _ in range(T)]

    use_quantile = True
    qlo, qhi = 0.01, 0.99
    abs_lo, abs_hi = -math.inf, math.inf
    if len(params) == 0:
        pass
    elif len(params) == 1:
        p = params[0]
        if 0.0 < p < 0.5:
            qlo, qhi = p, 1.0 - p
        elif 0.5 <= p < 1.0:
            qlo, qhi = 1.0 - p, p
        elif 1.0 <= p <= 50.0:
            qlo, qhi = p / 100.0, 1.0 - p / 100.0
        else:
            use_quantile = False
            abs_lo, abs_hi = -math.inf, math.inf
    else:
        a, b = params[0], params[1]
        if a > b:
            a, b = b, a
        if 0.0 <= a < b <= 1.0:
            qlo, qhi = a, b
        elif 0.0 <= a < b <= 100.0 and (b > 1.0 or a > 1.0):
            qlo, qhi = a / 100.0, b / 100.0
        else:
            use_quantile = False
            abs_lo, abs_hi = a, b

    for t, row in enumerate(matrix):
        vals = sorted(
            float(v)
            for v in row
            if isinstance(v, (int, float)) and math.isfinite(v)
        )
        if not vals:
            continue
        if use_quantile:
            lo = _quantile_sorted(vals, qlo)
            hi = _quantile_sorted(vals, qhi)
        else:
            lo, hi = abs_lo, abs_hi
        if lo > hi:
            lo, hi = hi, lo
        if not math.isfinite(lo):
            lo = -math.inf
        if not math.isfinite(hi):
            hi = math.inf
        for j, raw in enumerate(row):
            if isinstance(raw, (int, float)) and math.isfinite(raw):
                fv = float(raw)
                if fv < lo:
                    fv = lo
                elif fv > hi:
                    fv = hi
                out[t][j] = fv if math.isfinite(fv) else _NAN
    return out


def _cs_median(matrix: list[list[float]]) -> list[list[float]]:
    T = len(matrix)
    if T == 0:
        return []
    M = len(matrix[0])
    out: list[list[float]] = [[_NAN] * M for _ in range(T)]
    for t, row in enumerate(matrix):
        vals = sorted(
            float(v)
            for v in row
            if isinstance(v, (int, float)) and math.isfinite(v)
        )
        n = len(vals)
        if n == 0:
            continue
        if n & 1:
            med = vals[n // 2]
        else:
            med = 0.5 * (vals[n // 2 - 1] + vals[n // 2])
        if not math.isfinite(med):
            continue
        for j, raw in enumerate(row):
            if isinstance(raw, (int, float)) and math.isfinite(raw):
                out[t][j] = med
    return out


# ---------------------------------------------------------------------------
# Grouping / neutralization helpers
# ---------------------------------------------------------------------------


def _group_rows(
    ctx: "_EvalContext", value: Any
) -> list[list[float]]:
    T, M = ctx.T, ctx.M
    if isinstance(value, list):
        return value
    g = _sanitize(value)
    row = [g] * M
    return [row[:] for _ in range(T)]


def _default_group_rows(ctx: "_EvalContext") -> list[list[float]]:
    if ctx.industry_groups is not None and len(ctx.industry_groups) >= ctx.M:
        row = [float(g) for g in ctx.industry_groups[: ctx.M]]
    else:
        row = [float(i) for i in range(ctx.M)]
    return [row[:] for _ in range(ctx.T)]


def _group_buckets(
    row: list[float], grow: list[float]
) -> dict[float, list[tuple[int, float]]]:
    buckets: dict[float, list[tuple[int, float]]] = {}
    for j, raw in enumerate(row):
        if not (isinstance(raw, (int, float)) and math.isfinite(raw)):
            continue
        if j >= len(grow):
            continue
        g = grow[j]
        if not (isinstance(g, (int, float)) and math.isfinite(g)):
            continue
        buckets.setdefault(float(g), []).append((j, float(raw)))
    return buckets


def _group_rank(
    matrix: list[list[float]], groups: list[list[float]]
) -> list[list[float]]:
    T = len(matrix)
    if T == 0:
        return []
    M = len(matrix[0])
    out: list[list[float]] = [[_NAN] * M for _ in range(T)]
    for t, row in enumerate(matrix):
        grow = groups[t] if t < len(groups) else None
        if grow is None:
            continue
        buckets = _group_buckets(row, grow)
        for items in buckets.values():
            n = len(items)
            vals = [v for _, v in items]
            ranks = _average_ranks(vals)
            if n == 1:
                out[t][items[0][0]] = 0.5
            else:
                denom = n - 1.0
                for k, (j, _) in enumerate(items):
                    out[t][j] = (ranks[k] - 1.0) / denom
    return out


def _group_aggregate(
    matrix: list[list[float]],
    groups: list[list[float]],
    mode: str,
) -> list[list[float]]:
    T = len(matrix)
    if T == 0:
        return []
    M = len(matrix[0])
    out: list[list[float]] = [[_NAN] * M for _ in range(T)]
    for t, row in enumerate(matrix):
        grow = groups[t] if t < len(groups) else None
        if grow is None:
            continue
        buckets = _group_buckets(row, grow)
        agg: dict[float, float] = {}
        for g, items in buckets.items():
            vals = [v for _, v in items]
            n = len(vals)
            if mode == "mean":
                agg[g] = sum(vals) / n
            else:
                vals.sort()
                if n & 1:
                    agg[g] = vals[n // 2]
                else:
                    agg[g] = 0.5 * (vals[n // 2 - 1] + vals[n // 2])
        for j, raw in enumerate(row):
            if not (isinstance(raw, (int, float)) and math.isfinite(raw)):
                continue
            if j >= len(grow):
                continue
            g = grow[j]
            if not (isinstance(g, (int, float)) and math.isfinite(g)):
                continue
            val = agg.get(float(g))
            if val is not None:
                out[t][j] = val if math.isfinite(val) else _NAN
    return out


def _is_group_like(
    ctx: "_EvalContext", arg_node: ASTNode | None, value: Any
) -> bool:
    if arg_node is not None and arg_node.kind == "field":
        if str(arg_node.value) == "industry":
            return True
    if not isinstance(value, list):
        return False
    T = len(value)
    if T == 0:
        return False
    if not value[0]:
        return False
    sample_ts = {0, T // 2, T - 1}
    seen: set[int] = set()
    max_groups = max(2, min(256, len(value[0]) * 2))
    for t in sample_ts:
        if t < 0 or t >= T:
            continue
        row = value[t]
        for raw in row:
            if not (isinstance(raw, (int, float)) and math.isfinite(raw)):
                continue
            fv = float(raw)
            if abs(fv - round(fv)) > 1.0e-9:
                return False
            iv = int(round(fv))
            if iv < -1 or iv > 100:
                return False
            seen.add(iv)
            if len(seen) > max_groups:
                return False
    return len(seen) > 0


def _demean_row_by_group(
    row: list[float], grow: list[float]
) -> list[float]:
    M = len(row)
    out = [_NAN] * M
    buckets = _group_buckets(row, grow)
    for items in buckets.values():
        n = len(items)
        mean = sum(v for _, v in items) / n
        for j, v in items:
            out[j] = v - mean
    return out


def _fit_line(xs: list[float], ys: list[float]) -> tuple[float, float] | None:
    n = len(xs)
    if n < 2:
        return None
    mx = sum(xs) / n
    my = sum(ys) / n
    sxx = sum((x - mx) * (x - mx) for x in xs)
    mean_sq = sum(x * x for x in xs) / n
    tol = max(1.0e-24 * mean_sq * n, 1.0e-300)
    if sxx <= tol:
        return (my, 0.0)
    sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    slope = sxy / sxx
    if not math.isfinite(slope):
        return (my, 0.0)
    return (my - slope * mx, slope)


def _neutralize_one_row(
    yrow: list[float], xrow: list[float]
) -> list[float]:
    M = len(yrow)
    out = [_NAN] * M
    idx = [
        j
        for j in range(min(M, len(xrow)))
        if (
            isinstance(yrow[j], (int, float))
            and isinstance(xrow[j], (int, float))
            and math.isfinite(yrow[j])
            and math.isfinite(xrow[j])
        )
    ]
    if not idx:
        return out
    xs = [float(xrow[j]) for j in idx]
    ys = [float(yrow[j]) for j in idx]
    fit = _fit_line(xs, ys)
    if fit is None:
        # Single observation -> residual zero
        out[idx[0]] = 0.0
        return out
    intercept, slope = fit
    for j in idx:
        resid = float(yrow[j]) - (intercept + slope * float(xrow[j]))
        out[j] = resid if math.isfinite(resid) else _NAN
    return out


def _neutralize_group_control_row(
    yrow: list[float],
    grow: list[float],
    brow: list[float],
) -> list[float]:
    M = len(yrow)
    out = [_NAN] * M
    buckets = _group_buckets(yrow, grow)
    for items in buckets.values():
        idxs = [j for j, _ in items]
        mean_y = sum(float(yrow[j]) for j in idxs) / len(idxs)
        bidx = [
            j
            for j in idxs
            if (
                j < len(brow)
                and isinstance(brow[j], (int, float))
                and math.isfinite(brow[j])
            )
        ]
        if len(bidx) >= 2:
            xs = [float(brow[j]) for j in bidx]
            ys = [float(yrow[j]) for j in bidx]
            fit = _fit_line(xs, ys)
        else:
            fit = None
        if fit is None:
            for j in idxs:
                resid = float(yrow[j]) - mean_y
                out[j] = resid if math.isfinite(resid) else _NAN
            continue
        intercept, slope = fit
        for j in idxs:
            if j in bidx:
                pred = intercept + slope * float(brow[j])
            else:
                pred = mean_y
            resid = float(yrow[j]) - pred
            out[j] = resid if math.isfinite(resid) else _NAN
    return out


def _neutralize_two_controls_row(
    yrow: list[float], x1row: list[float], x2row: list[float]
) -> list[float]:
    M = len(yrow)
    out = [_NAN] * M
    idx = [
        j
        for j in range(min(M, len(x1row), len(x2row)))
        if (
            isinstance(yrow[j], (int, float))
            and isinstance(x1row[j], (int, float))
            and isinstance(x2row[j], (int, float))
            and math.isfinite(yrow[j])
            and math.isfinite(x1row[j])
            and math.isfinite(x2row[j])
        )
    ]
    n = len(idx)
    if n == 0:
        return out
    if n == 1:
        out[idx[0]] = 0.0
        return out
    ys = [float(yrow[j]) for j in idx]
    a1 = [float(x1row[j]) for j in idx]
    a2 = [float(x2row[j]) for j in idx]
    my = sum(ys) / n
    m1 = sum(a1) / n
    m2 = sum(a2) / n
    d1 = [x - m1 for x in a1]
    d2 = [x - m2 for x in a2]
    dy = [y - my for y in ys]
    norm1 = math.sqrt(sum(v * v for v in d1))
    norm2 = math.sqrt(sum(v * v for v in d2))
    scale1 = math.sqrt(sum(v * v for v in a1))
    scale2 = math.sqrt(sum(v * v for v in a2))
    ok1 = norm1 > max(1.0e-12 * scale1, 1.0e-150)
    ok2 = norm2 > max(1.0e-12 * scale2, 1.0e-150)
    b1 = b2 = 0.0
    if ok1 and ok2:
        u1 = [v / norm1 for v in d1]
        u2 = [v / norm2 for v in d2]
        r12 = sum(x * z for x, z in zip(u1, u2))
        r1y = sum(x * y for x, y in zip(u1, dy))
        r2y = sum(z * y for z, y in zip(u2, dy))
        det = 1.0 - r12 * r12
        if det > 1.0e-12:
            b1 = (r1y - r12 * r2y) / (det * norm1)
            b2 = (r2y - r12 * r1y) / (det * norm2)
        else:
            b1 = r1y / norm1
    elif ok1:
        b1 = sum(x * y for x, y in zip(d1, dy)) / (norm1 * norm1)
    elif ok2:
        b2 = sum(z * y for z, y in zip(d2, dy)) / (norm2 * norm2)
    for k, j in enumerate(idx):
        pred = my + b1 * d1[k] + b2 * d2[k]
        resid = ys[k] - pred
        out[j] = resid if math.isfinite(resid) else _NAN
    return out


def _neutralize_matrix(
    matrix: list[list[float]],
    groups: list[list[float]] | None,
    control: list[list[float]] | None,
    second_control: list[list[float]] | None = None,
) -> list[list[float]]:
    T = len(matrix)
    if T == 0:
        return []
    M = len(matrix[0])
    out: list[list[float]] = [[_NAN] * M for _ in range(T)]
    for t in range(T):
        yrow = matrix[t]
        if groups is not None:
            grow = groups[t] if t < len(groups) else None
            if grow is None:
                continue
            if control is not None:
                brow = control[t] if t < len(control) else None
                if brow is None:
                    continue
                out[t] = _neutralize_group_control_row(yrow, grow, brow)
            else:
                out[t] = _demean_row_by_group(yrow, grow)
        elif control is not None and second_control is not None:
            c1 = control[t] if t < len(control) else None
            c2 = second_control[t] if t < len(second_control) else None
            if c1 is None or c2 is None:
                continue
            out[t] = _neutralize_two_controls_row(yrow, c1, c2)
        elif control is not None:
            crow = control[t] if t < len(control) else None
            if crow is None:
                continue
            out[t] = _neutralize_one_row(yrow, crow)
    return out


# ---------------------------------------------------------------------------
# Financial / event helpers
# ---------------------------------------------------------------------------


def _ttm_matrix(matrix: list[list[float]]) -> list[list[float]]:
    T = len(matrix)
    if T == 0:
        return []
    M = len(matrix[0])
    out: list[list[float]] = [[_NAN] * M for _ in range(T)]
    lags = (0, 60, 120, 180)
    for t in range(T):
        avail = [lag for lag in lags if t - lag >= 0]
        k = len(avail)
        if k == 0:
            continue
        factor = 4.0 / k
        for j in range(M):
            total = 0.0
            ok = True
            for lag in avail:
                v = matrix[t - lag][j]
                if isinstance(v, (int, float)) and math.isfinite(v):
                    total += float(v)
                else:
                    ok = False
                    break
            if ok:
                val = total * factor
                if math.isfinite(val):
                    out[t][j] = val
    return out


def _pct_change_matrix(
    matrix: list[list[float]], lag: int
) -> list[list[float]]:
    T = len(matrix)
    if T == 0:
        return []
    M = len(matrix[0])
    out: list[list[float]] = [[_NAN] * M for _ in range(T)]
    if lag <= 0:
        return out
    for t in range(T):
        prev_t = t - lag
        if prev_t < 0:
            prev_t = 0
        cur_row = matrix[t]
        prev_row = matrix[prev_t]
        for j in range(M):
            cur = cur_row[j]
            prev = prev_row[j]
            if not (
                isinstance(cur, (int, float))
                and isinstance(prev, (int, float))
                and math.isfinite(cur)
                and math.isfinite(prev)
            ):
                continue
            fp = float(prev)
            if abs(fp) < 1.0e-12:
                continue
            val = (float(cur) - fp) / abs(fp)
            if math.isfinite(val):
                out[t][j] = val
    return out


def _event_window_matrix(
    cond: Any,
    value: Any | None,
    w: int,
    T: int,
    M: int,
) -> list[list[float]]:
    c_mat = _ensure_matrix(cond, T, M)
    v_mat = _ensure_matrix(value, T, M) if value is not None else None
    out: list[list[float]] = [[0.0] * M for _ in range(T)]
    for j in range(M):
        q: deque[float] = deque()
        running = 0.0
        for t in range(T):
            c = c_mat[t][j]
            active = (
                isinstance(c, (int, float))
                and math.isfinite(c)
                and float(c) != 0.0
            )
            if active:
                if v_mat is None:
                    contrib = 1.0
                else:
                    raw = v_mat[t][j]
                    contrib = (
                        float(raw)
                        if (isinstance(raw, (int, float)) and math.isfinite(raw))
                        else 0.0
                    )
            else:
                contrib = 0.0
            q.append(contrib)
            running += contrib
            if len(q) > w:
                running -= q.popleft()
            out[t][j] = running if math.isfinite(running) else _NAN
    return out


def _days_since_matrix(cond: Any, T: int, M: int) -> list[list[float]]:
    c_mat = _ensure_matrix(cond, T, M)
    out: list[list[float]] = [[0.0] * M for _ in range(T)]
    for j in range(M):
        last = -1
        for t in range(T):
            c = c_mat[t][j]
            active = (
                isinstance(c, (int, float))
                and math.isfinite(c)
                and float(c) != 0.0
            )
            if active:
                last = t
                out[t][j] = 0.0
            else:
                if last < 0:
                    out[t][j] = float(t + 1)
                else:
                    out[t][j] = float(t - last)
    return out


# ---------------------------------------------------------------------------
# Evaluator
# ---------------------------------------------------------------------------


class _EvalContext:
    __slots__ = ("panel", "T", "M", "field_cache", "industry_groups")

    def __init__(self, panel: BenchmarkPanelProvider) -> None:
        self.panel = panel
        self.T = int(panel.n_dates)
        self.M = int(panel.n_stocks)
        self.field_cache: dict[str, list[list[float]]] = {}
        try:
            self.industry_groups: list[int] | None = [
                int(g) for g in panel.get_industry_groups()
            ]
        except Exception:
            self.industry_groups = None

    def get_field(self, name: str) -> list[list[float]]:
        cached = self.field_cache.get(name)
        if cached is not None:
            return cached
        mat = self.panel.get_field(name)
        self.field_cache[name] = mat
        return mat


def _eval_node(node: ASTNode, ctx: _EvalContext) -> Any:
    kind = node.kind
    if kind == "num":
        return _sanitize(node.value)
    if kind == "field":
        return ctx.get_field(str(node.value))
    if kind == "unary":
        value = _eval_node(node.args[0], ctx)
        op = str(node.value)
        if op == "-":
            return _unary_op(value, _safe_neg)
        if op == "+":
            return value
        raise ValueError(f"Unsupported unary operator: {op}")
    if kind == "binop":
        left = _eval_node(node.args[0], ctx)
        right = _eval_node(node.args[1], ctx)
        op = str(node.value)
        if op == "+":
            return _binary_op(left, right, _safe_add)
        if op == "-":
            return _binary_op(left, right, _safe_sub)
        if op == "*":
            return _binary_op(left, right, _safe_mul)
        if op == "/":
            return _binary_op(left, right, _safe_div)
        raise ValueError(f"Unsupported binary operator: {op}")
    if kind == "call":
        return _eval_call(node, ctx)
    raise ValueError(f"Unknown AST node kind: {kind}")


def _eval_call(node: ASTNode, ctx: _EvalContext) -> Any:
    op = str(node.value)
    args = node.args
    vals = [_eval_node(a, ctx) for a in args]
    T, M = ctx.T, ctx.M

    # ---- basic math (10) ------------------------------------------------
    if op == "add":
        return _binary_op(vals[0], vals[1], _safe_add)
    if op == "sub":
        return _binary_op(vals[0], vals[1], _safe_sub)
    if op == "mul":
        return _binary_op(vals[0], vals[1], _safe_mul)
    if op == "div":
        return _binary_op(vals[0], vals[1], _safe_div)
    if op == "log":
        return _unary_op(vals[0], _safe_log)
    if op == "abs":
        return _unary_op(vals[0], _safe_abs)
    if op == "sqrt":
        return _unary_op(vals[0], _safe_sqrt)
    if op == "sign":
        return _unary_op(vals[0], _safe_sign)
    if op == "max":
        return _binary_op(vals[0], vals[1], _safe_max)
    if op == "min":
        return _binary_op(vals[0], vals[1], _safe_min)

    # ---- time series (10) -----------------------------------------------
    if op == "delay":
        x = vals[0]
        lag = _get_int_arg(vals[1], 0)
        if not isinstance(x, list):
            return _sanitize(x)
        return _delay_matrix(x, _clamp_lag(lag, T))
    if op == "delta":
        x = vals[0]
        lag = _clamp_lag(_get_int_arg(vals[1], 1), T)
        if not isinstance(x, list):
            return 0.0 if math.isfinite(float(x)) else _NAN
        delayed = _delay_matrix(x, lag)
        return _binary_op(x, delayed, _safe_sub)
    if op == "ts_sum":
        x = vals[0]
        w = _clamp_window(_get_int_arg(vals[1], 1), T)
        if not isinstance(x, list):
            return _sanitize(float(x) * w)
        return _rolling_basic(x, w, "sum")
    if op in ("ts_mean", "avg"):
        x = vals[0]
        w = _clamp_window(_get_int_arg(vals[1], 1), T)
        if not isinstance(x, list):
            return _sanitize(x)
        return _rolling_basic(x, w, "mean")
    if op in ("ts_std", "stddev"):
        x = vals[0]
        w = _clamp_window(_get_int_arg(vals[1], 1), T)
        if not isinstance(x, list):
            return 0.0 if math.isfinite(float(x)) else _NAN
        return _rolling_basic(x, w, "std")
    if op == "ts_max":
        x = vals[0]
        w = _clamp_window(_get_int_arg(vals[1], 1), T)
        if not isinstance(x, list):
            return _sanitize(x)
        return _rolling_order_stat(x, w, "max")
    if op == "ts_min":
        x = vals[0]
        w = _clamp_window(_get_int_arg(vals[1], 1), T)
        if not isinstance(x, list):
            return _sanitize(x)
        return _rolling_order_stat(x, w, "min")
    if op == "ts_median":
        x = vals[0]
        w = _clamp_window(_get_int_arg(vals[1], 1), T)
        if not isinstance(x, list):
            return _sanitize(x)
        return _rolling_order_stat(x, w, "median")
    if op == "ts_rank":
        x = vals[0]
        w = _clamp_window(_get_int_arg(vals[1], 1), T)
        if not isinstance(x, list):
            return 0.5 if math.isfinite(float(x)) else _NAN
        return _rolling_order_stat(x, w, "ts_rank")
    if op == "product":
        x = vals[0]
        w = _clamp_window(_get_int_arg(vals[1], 1), T)
        if not isinstance(x, list):
            try:
                return _sanitize(float(x) ** w)
            except Exception:
                return _NAN
        return _rolling_product(x, w)

    # ---- cross section (4) ---------------------------------------------
    if op == "rank":
        x = _ensure_matrix(vals[0], T, M)
        return _cross_rank(x)
    if op == "zscore":
        x = _ensure_matrix(vals[0], T, M)
        return _cross_zscore(x)
    if op == "winsorize":
        x = _ensure_matrix(vals[0], T, M)
        params = [_get_float_arg(v) for v in vals[1:]]
        return _cross_winsorize(x, params)
    if op == "cs_median":
        x = _ensure_matrix(vals[0], T, M)
        return _cs_median(x)

    # ---- statistics & regression (4 remaining; stddev above) -----------
    if op in ("correlation", "covariance", "ols_slope", "ols_resid"):
        y = _ensure_matrix(vals[0], T, M)
        x = _ensure_matrix(vals[1], T, M)
        w = _clamp_window(_get_int_arg(vals[2], 1), T)
        mode_map = {
            "correlation": "corr",
            "covariance": "cov",
            "ols_slope": "slope",
            "ols_resid": "ols_resid",
        }
        return _rolling_pair_stat(y, x, w, mode_map[op])

    # ---- logic & condition (6) -----------------------------------------
    if op == "where":
        return _ternary_where(vals[0], vals[1], vals[2])
    if op == "greater":
        return _binary_op(vals[0], vals[1], _op_greater)
    if op == "less":
        return _binary_op(vals[0], vals[1], _op_less)
    if op == "isnull":
        return _unary_op(vals[0], _op_isnull)
    if op == "and":
        return _binary_op(vals[0], vals[1], _op_and)
    if op == "or":
        return _binary_op(vals[0], vals[1], _op_or)

    # ---- grouping & neutralization (4) ---------------------------------
    if op == "group_rank":
        x = _ensure_matrix(vals[0], T, M)
        groups = _group_rows(ctx, vals[1])
        return _group_rank(x, groups)
    if op == "industry_mean":
        x = _ensure_matrix(vals[0], T, M)
        groups = (
            _group_rows(ctx, vals[1])
            if len(vals) >= 2
            else _default_group_rows(ctx)
        )
        return _group_aggregate(x, groups, "mean")
    if op == "industry_median":
        x = _ensure_matrix(vals[0], T, M)
        groups = (
            _group_rows(ctx, vals[1])
            if len(vals) >= 2
            else _default_group_rows(ctx)
        )
        return _group_aggregate(x, groups, "median")
    if op == "neutralize":
        x = _ensure_matrix(vals[0], T, M)
        arg1 = args[1] if len(args) >= 2 else None
        arg2 = args[2] if len(args) >= 3 else None
        val1 = vals[1] if len(vals) >= 2 else None
        val2 = vals[2] if len(vals) >= 3 else None
        g1 = _is_group_like(ctx, arg1, val1)
        g2 = _is_group_like(ctx, arg2, val2) if arg2 is not None else False
        if len(vals) >= 3:
            if g1:
                groups = _group_rows(ctx, val1)
                control = _ensure_matrix(val2, T, M)
                return _neutralize_matrix(x, groups, control)
            if g2:
                groups = _group_rows(ctx, val2)
                control = _ensure_matrix(val1, T, M)
                return _neutralize_matrix(x, groups, control)
            c1 = _ensure_matrix(val1, T, M)
            c2 = _ensure_matrix(val2, T, M)
            return _neutralize_matrix(x, None, c1, c2)
        if g1:
            groups = _group_rows(ctx, val1)
            return _neutralize_matrix(x, groups, None)
        control = _ensure_matrix(val1, T, M)
        return _neutralize_matrix(x, None, control)

    # ---- financial & fundamental (5) -----------------------------------
    if op == "ttm":
        x = vals[0]
        if not isinstance(x, list):
            return _sanitize(float(x) * 4.0)
        return _ttm_matrix(x)
    if op == "yoy":
        x = vals[0]
        if not isinstance(x, list):
            return 0.0 if math.isfinite(float(x)) else _NAN
        return _pct_change_matrix(x, 240)
    if op == "qoq":
        x = vals[0]
        if not isinstance(x, list):
            return 0.0 if math.isfinite(float(x)) else _NAN
        return _pct_change_matrix(x, 60)
    if op == "pit_asof":
        x = vals[0]
        if len(vals) < 2:
            if isinstance(x, list):
                return x
            return _sanitize(x)
        lag = _clamp_lag(_get_int_arg(vals[1], 0), T)
        if lag <= 0:
            if isinstance(x, list):
                return x
            return _sanitize(x)
        if not isinstance(x, list):
            return _sanitize(x)
        return _delay_matrix(x, lag)

    # ---- event & special (3) -------------------------------------------
    if op == "event_window":
        cond = vals[0]
        w = _clamp_window(_get_int_arg(vals[1], 1), T)
        value = vals[2] if len(vals) >= 3 else None
        return _event_window_matrix(cond, value, w, T, M)
    if op == "days_since":
        return _days_since_matrix(vals[0], T, M)
    if op == "decay_linear":
        x = vals[0]
        w = _clamp_window(_get_int_arg(vals[1], 1), T)
        if not isinstance(x, list):
            return _sanitize(x)
        return _rolling_decay_linear(x, w)

    raise ValueError(f"Unsupported operator: {op}")


def evaluate_ast(node: ASTNode, panel: BenchmarkPanelProvider) -> list[list[float]]:
    """Evaluate an already-parsed AST against a benchmark panel."""
    ctx = _EvalContext(panel)
    result = _eval_node(node, ctx)
    T, M = ctx.T, ctx.M
    if isinstance(result, list):
        # Normalise shape defensively
        if len(result) != T:
            T = len(result)
        return result
    value = _sanitize(result)
    row = [value] * M
    return [row[:] for _ in range(T)]


_CHECKER: DSLChecker | None = None


def _get_checker() -> DSLChecker:
    global _CHECKER
    if _CHECKER is None:
        _CHECKER = DSLChecker()
    return _CHECKER


def evaluate_expr(expr: str, panel: BenchmarkPanelProvider) -> list[list[float]]:
    """Parse and evaluate a DSL expression against a benchmark panel."""
    if not isinstance(expr, str) or not expr.strip():
        raise ValueError("Expression must be a non-empty string")
    checker = _get_checker()
    ast = checker.parse(expr.strip())
    return evaluate_ast(ast, panel)


# ---------------------------------------------------------------------------
# Random projection & fingerprints
# ---------------------------------------------------------------------------


class RandomProjector:
    """Fixed Rademacher random projection followed by L2 normalisation."""

    def __init__(
        self,
        input_dim: int,
        output_dim: int = 256,
        seed: int = 20261221,
    ) -> None:
        self.input_dim = max(1, int(input_dim))
        self.output_dim = max(1, int(output_dim))
        self.seed = int(seed)
        rng = random.Random(self.seed)
        scale = 1.0 / math.sqrt(float(self.output_dim))
        rows: list[list[float]] = []
        for _ in range(self.output_dim):
            rows.append(
                [
                    scale if rng.random() < 0.5 else -scale
                    for _ in range(self.input_dim)
                ]
            )
        self._rows = rows
        self._np = None
        self._np_rows = None
        try:  # Optional numpy acceleration; pure Python path is always valid.
            import numpy as np  # type: ignore

            self._np = np
            self._np_rows = np.asarray(rows, dtype=np.float64)
        except Exception:
            self._np = None
            self._np_rows = None

    def project(self, vec: Sequence[float]) -> list[float] | None:
        if len(vec) != self.input_dim:
            raise ValueError(
                f"RandomProjector expects input_dim={self.input_dim}, got {len(vec)}"
            )
        vals_list: list[float] | None = None
        if self._np is not None and self._np_rows is not None:
            try:
                arr = self._np.asarray(vec, dtype=self._np.float64)
                if not bool(self._np.all(self._np.isfinite(arr))):
                    return None
                proj = self._np_rows.dot(arr)
                vals_list = proj.tolist()
            except Exception:
                vals_list = None
        if vals_list is None:
            try:
                vec_f = [float(x) for x in vec]
            except Exception:
                return None
            for x in vec_f:
                if not math.isfinite(x):
                    return None
            vals_list = [_SUMPROD(row, vec_f) for row in self._rows]
        norm_sq = 0.0
        for v in vals_list:
            if not math.isfinite(v):
                return None
            norm_sq += v * v
        norm = math.sqrt(norm_sq)
        if norm <= 0.0 or not math.isfinite(norm):
            return None
        inv = 1.0 / norm
        return [v * inv for v in vals_list]


def panel_to_fingerprint(
    matrix: Sequence[Sequence[float]],
    anchor_indices: Sequence[int],
    projector: RandomProjector,
) -> list[float] | None:
    """Build an L2-normalised multi-anchor cross-sectional rank fingerprint."""
    T = len(matrix)
    if T == 0 or not anchor_indices:
        return None
    M = len(matrix[0])
    if M == 0:
        return None
    day_vectors: list[list[float]] = []
    valid_days = 0
    zero_vec = [0.0] * M
    for t in anchor_indices:
        if t < 0 or t >= T:
            day_vectors.append([0.0] * M)
            continue
        row = matrix[t]
        width = len(row)
        if width < M:
            width = M
        finite_idx: list[int] = []
        finite_vals: list[float] = []
        for j in range(min(M, len(row))):
            v = row[j]
            if isinstance(v, (int, float)) and math.isfinite(v):
                finite_idx.append(j)
                finite_vals.append(float(v))
        if len(finite_idx) < 3:
            day_vectors.append(zero_vec[:])
            continue
        if max(finite_vals) == min(finite_vals):
            day_vectors.append(zero_vec[:])
            continue
        ranks = _average_ranks(finite_vals)
        n = len(ranks)
        mean = sum(ranks) / n
        centered = [r - mean for r in ranks]
        norm_sq = sum(c * c for c in centered)
        norm = math.sqrt(norm_sq)
        if norm <= 0.0 or not math.isfinite(norm):
            day_vectors.append(zero_vec[:])
            continue
        inv = 1.0 / norm
        vec = zero_vec[:]
        for k, j in enumerate(finite_idx):
            vec[j] = centered[k] * inv
        day_vectors.append(vec)
        valid_days += 1

    min_valid = max(1, (len(anchor_indices) + 1) // 2)
    if valid_days < min_valid:
        return None
    flat: list[float] = []
    for vec in day_vectors:
        flat.extend(vec)
    inv_sqrt = 1.0 / math.sqrt(float(valid_days))
    flat = [x * inv_sqrt for x in flat]
    projected = projector.project(flat)
    if projected is None:
        return None
    # projector.project already L2-normalises; guard against numerical edge.
    norm_sq = sum(x * x for x in projected)
    norm = math.sqrt(norm_sq)
    if norm <= 0.0 or not math.isfinite(norm):
        return None
    inv = 1.0 / norm
    return [x * inv for x in projected]


def compute_factor_fingerprint(
    expr: str,
    panel: BenchmarkPanelProvider,
    projector: RandomProjector,
) -> list[float] | None:
    """Evaluate *expr* and return its fingerprint (None on failure/degenerate)."""
    try:
        matrix = evaluate_expr(expr, panel)
        anchors = panel.anchor_indices
        if callable(anchors):  # defensive for custom providers
            anchors = anchors()
        return panel_to_fingerprint(matrix, anchors, projector)
    except Exception:
        return None
