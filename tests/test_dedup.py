"""Unit tests for the 4-stage factor deduplication suite.

Coverage:
1. L0 deterministic AST canonicalization, algebraic normalization, shell stripping,
   conservatism, and idempotence.
2. L1 synthetic benchmark panel, all 47 registered operators, numeric safety,
   Appendix C fingerprints, semantic duplicate detection, and degenerate constants.
3. Pluggable L2/L3 interfaces (NoOp defaults + custom mocks) and the synthetic
   vs. real-panel hard-duplicate threshold switch.
4. Fingerprint serialization, legacy SQLite schema migration, cached fingerprint
   reuse / recomputation, end-to-end runner + CLI commit dedup, and 50-thread
   concurrent submission without duplicate inserts.

Only the Python standard library is used by the tests themselves.
"""
from __future__ import annotations

import concurrent.futures
import contextlib
import io
import json
import math
import sqlite3
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.db import StateStore
from src.dedup import (
    BenchmarkPanelProvider,
    DedupConfig,
    FactorDeduplicator,
    L2CheckResult,
    L2SubspaceChecker,
    L3FullPanelVerifier,
    L3VerifyResult,
    NoOpL2Checker,
    NoOpL3Verifier,
    RandomProjector,
    SyntheticBenchmarkPanel,
    canonicalize_ast,
    canonicalize_expr,
    compute_factor_fingerprint,
    evaluate_expr,
    l0_ast_hash,
    pack_fingerprint,
    unpack_fingerprint,
)
from src.dsl_checker import DSLChecker
from src.llm_client import LLMResponse
from src.runner import (
    FactorMiningRunner,
    _persist_factor_with_dedup,
    main as cli_main,
)


APPENDIX_C_EXPRESSIONS = [
    ("LOG_PRICE", "log(close)"),
    ("IVOL_60_MKT", "stddev(ols_resid(returns, index_returns, 60), 60) * sqrt(252)"),
    ("AMPLITUDE_20", "ts_mean((high - low) / delay(close, 1), 20)"),
    ("MAXRET_20", "ts_max(returns, 20)"),
    ("TURNOVER_CHANGE", "ts_mean(turn, 20) / ts_mean(turn, 252) - 1"),
    ("VOL_20", "ts_std(returns, 20) * sqrt(252)"),
    ("VOL_60", "ts_std(returns, 60) * sqrt(252)"),
    ("TURNOVER_VOL_60", "ts_std(turn, 60) / max(ts_mean(turn, 60), 1e-8)"),
    ("BETA_252", "ols_slope(returns, index_returns, 252)"),
    ("SIZE_FLOAT", "log(float_shares * close)"),
    ("MOM_12_1", "delay(close, 21) / delay(close, 252) - 1"),
    ("REV_3M", "-(close / delay(close, 63) - 1)"),
    ("AMIHUD_20", "ts_mean(abs(returns) / amount, 20)"),
    ("INTRADAY_REV_20", "-ts_mean(close / open - 1, 20)"),
    ("NRET_20", "ts_mean(open / delay(close, 1) - 1, 20)"),
    ("REV_1M", "-(close / delay(close, 21) - 1)"),
    ("SHADOW_RATIO_20", "ts_mean((close - low) / max(high - low, 1e-8), 20)"),
]


# One valid DSL expression per registered operator (checked dynamically against
# registry/operators_registry.json: all 47 operators must be covered).
_OPERATOR_EXPRESSIONS = {
    # basic math (10)
    "add": "add(close, open)",
    "sub": "sub(close, open)",
    "mul": "mul(close, open)",
    "div": "div(close, open)",
    "log": "log(close)",
    "abs": "abs(returns)",
    "sqrt": "sqrt(close)",
    "sign": "sign(returns)",
    "max": "max(close, open)",
    "min": "min(close, open)",
    # time series (10)
    "delay": "delay(close, 5)",
    "delta": "delta(close, 5)",
    "ts_mean": "ts_mean(close, 10)",
    "ts_std": "ts_std(returns, 10)",
    "ts_max": "ts_max(high, 10)",
    "ts_min": "ts_min(low, 10)",
    "ts_sum": "ts_sum(volume, 10)",
    "ts_median": "ts_median(close, 10)",
    "ts_rank": "ts_rank(close, 10)",
    "product": "product(close, 3)",
    # cross section (4)
    "rank": "rank(close)",
    "zscore": "zscore(close)",
    "winsorize": "winsorize(close, 0.05)",
    "cs_median": "cs_median(close)",
    # statistics & regression (5)
    "stddev": "stddev(returns, 10)",
    "correlation": "correlation(close, volume, 10)",
    "covariance": "covariance(close, volume, 10)",
    "ols_slope": "ols_slope(returns, index_returns, 10)",
    "ols_resid": "ols_resid(returns, index_returns, 10)",
    # logic & condition (6)
    "where": "where(greater(close, open), close, open)",
    "greater": "greater(close, open)",
    "less": "less(close, open)",
    "isnull": "isnull(close)",
    "and": "and(greater(close, open), greater(volume, turn))",
    "or": "or(greater(close, open), less(close, open))",
    # grouping & neutralization (4)
    "group_rank": "group_rank(close, industry)",
    "industry_mean": "industry_mean(close, industry)",
    "industry_median": "industry_median(close, industry)",
    "neutralize": "neutralize(close, industry)",
    # financial & fundamental (5)
    "ttm": "ttm(np_q)",
    "yoy": "yoy(revenue)",
    "qoq": "qoq(revenue)",
    "pit_asof": "pit_asof(np_ttm, 2)",
    "avg": "avg(close, 10)",
    # event & special (3)
    "event_window": "event_window(greater(close, open), 5)",
    "days_since": "days_since(greater(close, open))",
    "decay_linear": "decay_linear(close, 5)",
}


def _unit_vec(index: int, dim: int = 256) -> list[float]:
    vec = [0.0] * dim
    vec[index] = 1.0
    return vec


def _assert_vectors_close(
    case: unittest.TestCase,
    left: list[float],
    right: list[float],
    places: int = 6,
) -> None:
    case.assertEqual(len(left), len(right))
    for a, b in zip(left, right):
        case.assertAlmostEqual(a, b, places=places)


class TestL0AstCanonical(unittest.TestCase):
    def test_operator_alias_and_arithmetic_equivalence(self) -> None:
        pairs = [
            ("add(close, open)", "close + open"),
            ("sub(close, open)", "close - open"),
            ("mul(close, open)", "close * open"),
            ("div(close, open)", "close / open"),
            ("stddev(returns, 20)", "ts_std(returns, 20)"),
            ("avg(returns, 20)", "ts_mean(returns, 20)"),
            ("delay(close, 0)", "close"),
            ("delta(close, 5)", "close - delay(close, 5)"),
        ]
        for left, right in pairs:
            with self.subTest(left=left, right=right):
                self.assertEqual(
                    canonicalize_expr(left).canonical_ast_expr,
                    canonicalize_expr(right).canonical_ast_expr,
                )
                self.assertEqual(l0_ast_hash(left), l0_ast_hash(right))

    def test_constant_folding_and_algebraic_simplification(self) -> None:
        variants = [
            ("close + 0", "close"),
            ("close * 1", "close"),
            ("close / 1", "close"),
            ("close * 0", "0"),
            ("close - close", "0"),
            ("-(-close)", "close"),
            ("abs(-5)", "5"),
            ("20.0", "20"),
        ]
        for left, right in variants:
            with self.subTest(left=left, right=right):
                self.assertEqual(l0_ast_hash(left), l0_ast_hash(right))
        self.assertEqual(canonicalize_expr("20.0").canonical_ast_expr, "20")
        self.assertEqual(canonicalize_expr("close + 0").canonical_ast_expr, "close")
        self.assertEqual(canonicalize_expr("close * 0").canonical_ast_expr, "0")
        self.assertEqual(canonicalize_expr("close - close").canonical_ast_expr, "0")
        self.assertEqual(canonicalize_expr("abs(-5)").canonical_ast_expr, "5")

    def test_commutativity_and_symmetric_function_ordering(self) -> None:
        pairs = [
            ("close + open", "open + close"),
            ("close * open", "open * close"),
            ("max(close, open)", "max(open, close)"),
            ("min(close, open)", "min(open, close)"),
            (
                "and(greater(close, open), less(volume, turn))",
                "and(less(volume, turn), greater(close, open))",
            ),
            (
                "or(greater(close, open), less(volume, turn))",
                "or(less(volume, turn), greater(close, open))",
            ),
            (
                "correlation(open, volume, 10)",
                "-1 * correlation(volume, open, 10)",
            ),
        ]
        for left, right in pairs:
            with self.subTest(left=left, right=right):
                self.assertEqual(l0_ast_hash(left), l0_ast_hash(right))

    def test_outer_monotonic_affine_shell_stripping(self) -> None:
        base = "close / delay(close, 20) - 1"
        variants = [
            base,
            f"-({base})",
            f"zscore({base})",
            f"rank({base})",
            f"({base}) * sqrt(252)",
        ]
        base_hash = l0_ast_hash(base)
        base_canonical = canonicalize_expr(base).canonical_ast_expr
        for expr in variants:
            with self.subTest(expr=expr):
                self.assertEqual(l0_ast_hash(expr), base_hash)
                self.assertEqual(
                    canonicalize_expr(expr).canonical_ast_expr, base_canonical
                )

        # Domain-narrowing log() and tie-altering winsorize() must NOT be stripped at L0.
        self.assertNotEqual(l0_ast_hash("log(returns)"), l0_ast_hash("returns"))
        self.assertNotEqual(l0_ast_hash("winsorize(returns, 0.5)"), l0_ast_hash("returns"))

        # Top-level additive sign normalization: open - close == close - open.
        self.assertEqual(l0_ast_hash("open - close"), l0_ast_hash("close - open"))
        self.assertEqual(
            canonicalize_expr("open - close").canonical_ast_expr,
            canonicalize_expr("close - open").canonical_ast_expr,
        )

    def test_conservatism_inner_wrappers_reciprocal_and_frequency(self) -> None:
        # Inner monotonic wrappers must NOT be stripped.
        self.assertNotEqual(
            l0_ast_hash("rank(close) + rank(volume)"),
            l0_ast_hash("close + volume"),
        )
        # Reciprocal is not stripped from the numerator side.
        self.assertNotEqual(l0_ast_hash("1 / close"), l0_ast_hash("close"))

        # Frequency participates in the L0 payload only when requested.
        day_freq_hash = l0_ast_hash(
            "close", frequency="日频", include_frequency=True
        )
        month_freq_hash = l0_ast_hash(
            "close", frequency="月频", include_frequency=True
        )
        self.assertNotEqual(day_freq_hash, month_freq_hash)
        self.assertEqual(
            l0_ast_hash("close", frequency="日频", include_frequency=False),
            l0_ast_hash("close", frequency="月频", include_frequency=False),
        )

    def test_canonicalization_idempotence_both_modes(self) -> None:
        checker = DSLChecker()
        expressions = [
            "close / delay(close, 20) - 1",
            "-(close / delay(close, 20) - 1)",
            "zscore(close / open - 1)",
            "rank(close) + rank(volume)",
            "close + open",
            "open - close",
            "close - close",
            "delta(close, 5)",
            "correlation(volume, open, 10)",
            "max(close, open)",
            "abs(-5)",
            "20.0",
            "close * 0",
            "-(-close)",
            "where(greater(close, open), close, open)",
        ]
        for strip in (True, False):
            for expr in expressions:
                with self.subTest(strip=strip, expr=expr):
                    node = checker.parse(expr)
                    once = canonicalize_ast(node, strip_outer_monotonic=strip)
                    twice = canonicalize_ast(once, strip_outer_monotonic=strip)
                    self.assertEqual(twice.canonical(), once.canonical())


class TestL1PanelAndFingerprint(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.panel = SyntheticBenchmarkPanel()
        cfg = DedupConfig()
        cls.projector = RandomProjector(
            input_dim=len(cls.panel.anchor_indices) * cls.panel.n_stocks,
            output_dim=cfg.fingerprint_dim,
            seed=cfg.anchor_seed,
        )

    def test_synthetic_panel_registry_fields_and_financial_couplings(self) -> None:
        panel = self.panel
        self.assertIsInstance(panel, BenchmarkPanelProvider)
        self.assertTrue(panel.is_synthetic)
        self.assertIsNone(panel.get_forward_returns())
        self.assertEqual(
            panel.panel_signature,
            f"synthetic_v2_t{panel.n_dates}_m{panel.n_stocks}"
            f"_a{len(panel.anchor_indices)}_s20261221",
        )
        anchors = panel.anchor_indices
        self.assertEqual(anchors, sorted(anchors))
        self.assertTrue(all(0 <= idx < panel.n_dates for idx in anchors))

        registry_fields = json.loads(
            (ROOT / "registry" / "fields_registry.json").read_text(encoding="utf-8")
        )["fields"]
        self.assertEqual(len(registry_fields), 25)
        for name in registry_fields:
            with self.subTest(field=name):
                matrix = panel.get_field(name)
                self.assertEqual(len(matrix), panel.n_dates)
                self.assertTrue(
                    all(len(row) == panel.n_stocks for row in matrix),
                    f"Unexpected shape for field {name}",
                )
        with self.assertRaises(KeyError):
            panel.get_field("not_a_registered_field_xyz")

        # Cross-field financial couplings generated by the synthetic panel.
        close = panel.get_field("close")
        volume = panel.get_field("volume")
        vwap = panel.get_field("vwap")
        float_shares = panel.get_field("float_shares")
        amount = panel.get_field("amount")
        cap = panel.get_field("cap")
        np_ttm = panel.get_field("np_ttm")
        net_assets = panel.get_field("net_assets")
        eps = panel.get_field("eps")
        roe = panel.get_field("roe")
        ep = panel.get_field("ep")
        bm = panel.get_field("bm")
        pb = panel.get_field("pb")
        pe_ttm = panel.get_field("pe_ttm")

        for t in range(panel.n_dates):
            for i in range(panel.n_stocks):
                if amount[t][i] != volume[t][i] * vwap[t][i]:
                    self.fail(f"amount != volume * vwap at t={t}, i={i}")
                if cap[t][i] != close[t][i] * float_shares[t][i]:
                    self.fail(f"cap != close * float_shares at t={t}, i={i}")
                if ep[t][i] != np_ttm[t][i] / cap[t][i]:
                    self.fail(f"ep != np_ttm / cap at t={t}, i={i}")
                if bm[t][i] != net_assets[t][i] / cap[t][i]:
                    self.fail(f"bm != net_assets / cap at t={t}, i={i}")
                if eps[t][i] != np_ttm[t][i] / float_shares[t][i]:
                    self.fail(f"eps != np_ttm / float_shares at t={t}, i={i}")
                if roe[t][i] != np_ttm[t][i] / net_assets[t][i]:
                    self.fail(f"roe != np_ttm / net_assets at t={t}, i={i}")
                if pb[t][i] != cap[t][i] / net_assets[t][i]:
                    self.fail(f"pb != cap / net_assets at t={t}, i={i}")
                if pe_ttm[t][i] != cap[t][i] / np_ttm[t][i]:
                    self.fail(f"pe_ttm != cap / np_ttm at t={t}, i={i}")

    def test_all_47_registered_operators_evaluate(self) -> None:
        registry = json.loads(
            (ROOT / "registry" / "operators_registry.json").read_text(encoding="utf-8")
        )
        operators = set(registry["operators"])
        self.assertEqual(len(operators), 47)
        self.assertEqual(set(_OPERATOR_EXPRESSIONS), operators)

        panel = SyntheticBenchmarkPanel(n_dates=40, n_stocks=8, anchor_count=6)
        for name in sorted(operators):
            expr = _OPERATOR_EXPRESSIONS[name]
            with self.subTest(operator=name, expr=expr):
                result = evaluate_expr(expr, panel)
                self.assertIsInstance(result, list)
                self.assertEqual(len(result), panel.n_dates)
                for row in result:
                    self.assertEqual(len(row), panel.n_stocks)

    def test_numeric_safety_division_zero_domain_and_large_window(self) -> None:
        panel = SyntheticBenchmarkPanel(n_dates=30, n_stocks=6, anchor_count=4)
        cases = {
            "div_zero_literal": "close / 0",
            "div_zero_matrix": "close / (open - open)",
            "log_negative": "log(-1)",
            "sqrt_negative": "sqrt(-1)",
            "ts_mean_window_500": "ts_mean(close, 500)",
            "ts_std_window_500": "ts_std(returns, 500)",
            "correlation_window_500": "correlation(close, volume, 500)",
        }
        for label, expr in cases.items():
            with self.subTest(case=label):
                result = evaluate_expr(expr, panel)
                self.assertIsInstance(result, list)
                self.assertEqual(len(result), panel.n_dates)
                for row in result:
                    self.assertEqual(len(row), panel.n_stocks)
                    for value in row:
                        # Evaluator sanitizes invalid numeric output to NaN.
                        self.assertTrue(
                            isinstance(value, (int, float))
                            and (math.isnan(value) or math.isfinite(value))
                        )

    def test_appendix_c_expressions_produce_unit_fingerprints(self) -> None:
        self.assertEqual(len(APPENDIX_C_EXPRESSIONS), 17)
        for name, expr in APPENDIX_C_EXPRESSIONS:
            with self.subTest(factor=name):
                fp = compute_factor_fingerprint(expr, self.panel, self.projector)
                self.assertIsNotNone(fp, f"{name} returned no fingerprint")
                assert fp is not None
                self.assertEqual(len(fp), 256)
                self.assertTrue(all(math.isfinite(v) for v in fp))
                norm = math.sqrt(sum(v * v for v in fp))
                self.assertAlmostEqual(norm, 1.0, places=6)

    def test_l1_semantic_equivalence_detection(self) -> None:
        # Disable outer monotonic stripping so close/open - 1 vs log(close/open)
        # reaches L1 instead of matching at L0.
        cfg = DedupConfig(strip_outer_monotonic_in_l0=False)
        pairs = [
            ("np_ttm / cap", "ep"),
            ("net_assets / cap", "bm"),
            ("close / open - 1", "log(close / open)"),
            ("1 / pb", "bm"),
        ]
        for idx, (first_expr, second_expr) in enumerate(pairs):
            with self.subTest(first=first_expr, second=second_expr):
                dedup = FactorDeduplicator(cfg, panel_provider=self.panel)
                first = dedup.check_duplicate(first_expr, frequency="月频")
                self.assertTrue(first.accepted, first.reason)
                self.assertEqual(first.stage, "PASS")
                first_id = f"first_{idx}"
                dedup.register_factor(
                    first_id, first_expr, frequency="月频", decision=first
                )

                second = dedup.check_duplicate(second_expr, frequency="月频")
                self.assertFalse(second.accepted)
                self.assertEqual(second.stage, "L1")
                self.assertEqual(second.error_code, "E_DUPLICATE_L1")
                self.assertEqual(second.matched_factor_id, first_id)
                self.assertIsNotNone(second.similarity)
                assert second.similarity is not None
                self.assertGreaterEqual(
                    second.similarity, cfg.synthetic_hard_dup_threshold
                )

    def test_distinct_logical_factors_pass_l0_and_l1(self) -> None:
        dedup = FactorDeduplicator(DedupConfig(), panel_provider=self.panel)
        expressions = [
            "close / delay(close, 20) - 1",
            "cap",
            "ts_mean(turn, 20)",
        ]
        for idx, expr in enumerate(expressions):
            with self.subTest(expr=expr):
                decision = dedup.check_duplicate(expr, frequency="月频")
                self.assertTrue(
                    decision.accepted,
                    f"{expr} was blocked at {decision.stage}: {decision.error_code}",
                )
                self.assertEqual(decision.stage, "PASS")
                self.assertIsNotNone(decision.fingerprint)
                dedup.register_factor(
                    f"distinct_{idx}", expr, frequency="月频", decision=decision
                )

    def test_degenerate_constant_factor_gracefully_passes_l1(self) -> None:
        dedup = FactorDeduplicator(DedupConfig(), panel_provider=self.panel)
        decision = dedup.check_duplicate("1", frequency="月频")
        self.assertTrue(decision.accepted)
        self.assertEqual(decision.stage, "PASS")
        self.assertIsNone(decision.fingerprint)
        self.assertEqual(decision.reason, "L1_FINGERPRINT_UNAVAILABLE")
        # Registering a factor with no fingerprint must not crash or index L1.
        dedup.register_factor("constant_one", "1", frequency="月频", decision=decision)
        stats = dedup.stats()
        self.assertEqual(stats["indexed_l0"], 1)
        self.assertEqual(stats["indexed_l1"], 0)


class _RecordingL2(L2SubspaceChecker):
    def __init__(self, passed: bool = True, reason: str = "MOCK_L2_RESULT") -> None:
        self.passed = passed
        self.reason = reason
        self.check_calls: list[dict[str, object]] = []
        self.register_calls: list[tuple[str, list[float], list[float] | None]] = []
        self.rebuild_calls: list[list[list[float]]] = []

    def check(self, fingerprint, *, config):  # type: ignore[override]
        fp = list(fingerprint)
        self.check_calls.append({"fingerprint": fp, "config": config})
        return L2CheckResult(
            passed=self.passed,
            reason=self.reason,
            r2=0.42,
            approx_res_ic=0.03,
            residual=list(fp),
        )

    def register(self, factor_id, fingerprint, *, residual=None):  # type: ignore[override]
        self.register_calls.append((factor_id, list(fingerprint), residual))
        return None

    def rebuild_basis(self, fingerprints):  # type: ignore[override]
        self.rebuild_calls.append([list(f) for f in fingerprints])
        return None


class _RecordingL3(L3FullPanelVerifier):
    def __init__(
        self,
        passed: bool = True,
        reason: str = "MOCK_L3_RESULT",
        matched_factor_id: str | None = None,
    ) -> None:
        self.passed = passed
        self.reason = reason
        self.matched_factor_id = matched_factor_id
        self.calls: list[dict[str, object]] = []

    def verify(  # type: ignore[override]
        self, *, candidate_expr, candidate_meta, suspects, config
    ):
        suspect_list = list(suspects)
        self.calls.append(
            {
                "candidate_expr": candidate_expr,
                "candidate_meta": candidate_meta,
                "suspects": suspect_list,
                "config": config,
            }
        )
        matched = self.matched_factor_id
        if matched is None and suspect_list:
            matched = suspect_list[0][0]
        return L3VerifyResult(
            passed=self.passed,
            reason=self.reason,
            matched_factor_id=matched,
        )


class _RealPanel(SyntheticBenchmarkPanel):
    @property
    def is_synthetic(self) -> bool:
        return False

    @property
    def panel_signature(self) -> str:
        return "real_market_panel_v1"


class TestL2L3PluggableInterfaces(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.panel = SyntheticBenchmarkPanel(n_dates=20, n_stocks=6, anchor_count=4)

    def test_default_noop_l2_l3_passthrough(self) -> None:
        cfg = DedupConfig()
        l2 = NoOpL2Checker()
        fingerprint = [0.5, -0.25, 0.25, 0.75]
        l2_result = l2.check(fingerprint, config=cfg)
        self.assertTrue(l2_result.passed)
        self.assertEqual(l2_result.reason, "L2_NOT_ENABLED")
        self.assertEqual(l2_result.residual, fingerprint)
        self.assertIsNone(l2.register("f", fingerprint))
        self.assertIsNone(l2.rebuild_basis([fingerprint]))

        l3 = NoOpL3Verifier()
        l3_result = l3.verify(
            candidate_expr="close",
            candidate_meta={"factor_id": "f"},
            suspects=[("f_old", 0.8)],
            config=cfg,
        )
        self.assertTrue(l3_result.passed)
        self.assertEqual(l3_result.reason, "L3_NOT_ENABLED")
        self.assertIsNone(l3_result.matched_factor_id)

        # Default NoOp checkers are transparent through the deduplicator too.
        dedup = FactorDeduplicator(
            DedupConfig(enable_l2=True, enable_l3=True),
            panel_provider=self.panel,
        )
        first = dedup.check_duplicate(
            "close", frequency="月频", precomputed_fingerprint=_unit_vec(0)
        )
        self.assertTrue(first.accepted)
        self.assertEqual(first.l2_result.reason, "L2_NOT_ENABLED")  # type: ignore[union-attr]
        self.assertIsNone(first.l3_result)
        dedup.register_factor("f_noop", "close", frequency="月频", decision=first)

        moderate = [0.8, 0.6] + [0.0] * 254
        second = dedup.check_duplicate(
            "open", frequency="月频", precomputed_fingerprint=moderate
        )
        self.assertTrue(second.accepted)
        self.assertEqual(second.stage, "PASS")
        self.assertEqual(len(second.suspects), 1)
        self.assertEqual(second.l2_result.reason, "L2_NOT_ENABLED")  # type: ignore[union-attr]
        self.assertIsNotNone(second.l3_result)
        self.assertEqual(second.l3_result.reason, "L3_NOT_ENABLED")  # type: ignore[union-attr]

    def test_custom_l2_checker_accept_reject_and_register(self) -> None:
        cfg = DedupConfig(enable_l2=True)
        mock_l2 = _RecordingL2(passed=True, reason="MOCK_L2_OK")
        dedup = FactorDeduplicator(
            cfg, panel_provider=self.panel, l2_checker=mock_l2
        )
        decision = dedup.check_duplicate(
            "close", frequency="月频", precomputed_fingerprint=_unit_vec(0)
        )
        self.assertTrue(decision.accepted)
        self.assertEqual(decision.stage, "PASS")
        self.assertIsNotNone(decision.l2_result)
        self.assertEqual(len(mock_l2.check_calls), 1)
        self.assertIs(mock_l2.check_calls[0]["config"], cfg)
        checked_fp = mock_l2.check_calls[0]["fingerprint"]
        assert isinstance(checked_fp, list)
        _assert_vectors_close(self, checked_fp, _unit_vec(0))
        self.assertIsNotNone(decision.fingerprint)
        assert decision.fingerprint is not None
        _assert_vectors_close(self, checked_fp, decision.fingerprint)

        dedup.register_factor("l2_ok", "close", frequency="月频", decision=decision)
        self.assertEqual(len(mock_l2.register_calls), 1)
        reg_id, reg_fp, reg_residual = mock_l2.register_calls[0]
        self.assertEqual(reg_id, "l2_ok")
        _assert_vectors_close(self, reg_fp, decision.fingerprint)
        self.assertEqual(reg_residual, decision.l2_result.residual)  # type: ignore[union-attr]

        # Rejecting custom L2 checker -> E_DUPLICATE_L2, and rejected factors
        # must never be registered into the L2 basis.
        mock_l2_reject = _RecordingL2(passed=False, reason="MOCK_L2_REJECT")
        dedup_reject = FactorDeduplicator(
            DedupConfig(enable_l2=True),
            panel_provider=self.panel,
            l2_checker=mock_l2_reject,
        )
        rejected = dedup_reject.check_duplicate(
            "close", frequency="月频", precomputed_fingerprint=_unit_vec(0)
        )
        self.assertFalse(rejected.accepted)
        self.assertEqual(rejected.stage, "L2")
        self.assertEqual(rejected.error_code, "E_DUPLICATE_L2")
        self.assertEqual(rejected.reason, "MOCK_L2_REJECT")
        self.assertIsNotNone(rejected.l2_result)
        self.assertFalse(rejected.l2_result.passed)  # type: ignore[union-attr]
        self.assertEqual(len(mock_l2_reject.check_calls), 1)
        dedup_reject.register_factor(
            "l2_rejected", "close", frequency="月频", decision=rejected
        )
        self.assertEqual(len(mock_l2_reject.register_calls), 0)

    def test_custom_l3_verifier_suspects_sorting_no_suspects_and_rejection(self) -> None:
        cfg = DedupConfig(enable_l3=True)
        mock_l3 = _RecordingL3(passed=False, reason="MOCK_L3_REJECT")
        dedup = FactorDeduplicator(
            cfg, panel_provider=self.panel, l3_verifier=mock_l3
        )
        first = dedup.check_duplicate(
            "close", frequency="月频", precomputed_fingerprint=_unit_vec(0)
        )
        self.assertTrue(first.accepted)
        dedup.register_factor("f1", "close", frequency="月频", decision=first)
        second = dedup.check_duplicate(
            "open", frequency="月频", precomputed_fingerprint=_unit_vec(1)
        )
        self.assertTrue(second.accepted)
        dedup.register_factor("f2", "open", frequency="月频", decision=second)

        raw = [0.7, 0.9] + [0.0] * 254
        norm = math.sqrt(sum(value * value for value in raw))
        expected = [value / norm for value in raw]
        self.assertGreaterEqual(expected[0], cfg.suspect_threshold)
        self.assertGreaterEqual(expected[1], cfg.suspect_threshold)
        self.assertLess(expected[1], cfg.synthetic_hard_dup_threshold)
        self.assertGreater(expected[1], expected[0])

        rejected = dedup.check_duplicate(
            "high", frequency="月频", precomputed_fingerprint=raw
        )
        self.assertFalse(rejected.accepted)
        self.assertEqual(rejected.stage, "L3")
        self.assertEqual(rejected.error_code, "E_DUPLICATE_L3")
        self.assertEqual(rejected.matched_factor_id, "f2")
        self.assertIsNotNone(rejected.l3_result)
        self.assertFalse(rejected.l3_result.passed)  # type: ignore[union-attr]
        self.assertEqual(rejected.l3_result.reason, "MOCK_L3_REJECT")  # type: ignore[union-attr]

        self.assertEqual(len(mock_l3.calls), 1)
        call = mock_l3.calls[0]
        self.assertEqual(call["candidate_expr"], "high")
        self.assertIs(call["config"], cfg)
        call_suspects = call["suspects"]
        assert isinstance(call_suspects, list)
        self.assertEqual([fid for fid, _ in call_suspects], ["f2", "f1"])
        scores = [score for _, score in call_suspects]
        self.assertEqual(scores, sorted(scores, reverse=True))
        self.assertAlmostEqual(scores[0], expected[1], places=5)
        self.assertAlmostEqual(scores[1], expected[0], places=5)
        self.assertTrue(
            all(
                cfg.suspect_threshold <= score < cfg.synthetic_hard_dup_threshold
                for score in scores
            )
        )

        # No suspects -> L3 verifier must not be invoked at all.
        mock_l3_quiet = _RecordingL3(passed=True, reason="MOCK_L3_OK")
        dedup_quiet = FactorDeduplicator(
            DedupConfig(enable_l3=True),
            panel_provider=self.panel,
            l3_verifier=mock_l3_quiet,
        )
        accepted = dedup_quiet.check_duplicate(
            "close", frequency="月频", precomputed_fingerprint=_unit_vec(0)
        )
        self.assertTrue(accepted.accepted)
        dedup_quiet.register_factor(
            "f_quiet", "close", frequency="月频", decision=accepted
        )
        no_suspect = dedup_quiet.check_duplicate(
            "open", frequency="月频", precomputed_fingerprint=_unit_vec(1)
        )
        self.assertTrue(no_suspect.accepted)
        self.assertEqual(no_suspect.stage, "PASS")
        self.assertEqual(no_suspect.suspects, [])
        self.assertIsNone(no_suspect.l3_result)
        self.assertEqual(len(mock_l3_quiet.calls), 0)

    def test_non_synthetic_panel_switches_hard_dup_threshold(self) -> None:
        real_panel = _RealPanel(n_dates=20, n_stocks=6, anchor_count=4)
        self.assertFalse(real_panel.is_synthetic)
        cfg = DedupConfig()
        self.assertEqual(cfg.hard_dup_threshold, 0.85)
        self.assertEqual(cfg.synthetic_hard_dup_threshold, 0.995)

        dedup = FactorDeduplicator(cfg, panel_provider=real_panel)
        self.assertEqual(dedup.effective_hard_dup_threshold, cfg.hard_dup_threshold)
        self.assertEqual(dedup.effective_hard_dup_threshold, 0.85)
        stats = dedup.stats()
        self.assertEqual(stats["effective_hard_dup_threshold"], 0.85)
        self.assertFalse(stats["is_synthetic_panel"])
        self.assertEqual(stats["panel_signature"], "real_market_panel_v1")

        first = dedup.check_duplicate(
            "close", frequency="月频", precomputed_fingerprint=_unit_vec(0)
        )
        self.assertTrue(first.accepted)
        dedup.register_factor("f_real", "close", frequency="月频", decision=first)

        # Similarity 0.9: above real threshold 0.85 -> L1 duplicate.
        candidate = [0.9, math.sqrt(1.0 - 0.81)] + [0.0] * 254
        rejected = dedup.check_duplicate(
            "open", frequency="月频", precomputed_fingerprint=candidate
        )
        self.assertFalse(rejected.accepted)
        self.assertEqual(rejected.stage, "L1")
        self.assertEqual(rejected.error_code, "E_DUPLICATE_L1")
        self.assertIsNotNone(rejected.similarity)
        assert rejected.similarity is not None
        self.assertGreaterEqual(rejected.similarity, 0.85)
        self.assertLess(rejected.similarity, 0.995)

        # Same similarity stays a suspect (not a duplicate) on synthetic panel.
        synthetic = FactorDeduplicator(DedupConfig(), panel_provider=self.panel)
        self.assertEqual(synthetic.effective_hard_dup_threshold, 0.995)
        synth_first = synthetic.check_duplicate(
            "close", frequency="月频", precomputed_fingerprint=_unit_vec(0)
        )
        self.assertTrue(synth_first.accepted)
        synthetic.register_factor(
            "f_synth", "close", frequency="月频", decision=synth_first
        )
        suspect_only = synthetic.check_duplicate(
            "open", frequency="月频", precomputed_fingerprint=candidate
        )
        self.assertTrue(suspect_only.accepted)
        self.assertEqual(suspect_only.stage, "PASS")
        self.assertEqual(len(suspect_only.suspects), 1)
        self.assertEqual(suspect_only.suspects[0][0], "f_synth")


LEGACY_SCHEMA_SQL = """
PRAGMA journal_mode=WAL;

CREATE TABLE articles (
    article_id TEXT PRIMARY KEY,
    work_id TEXT NOT NULL,
    source_kind TEXT NOT NULL,
    title TEXT NOT NULL,
    authors TEXT DEFAULT '',
    institution TEXT DEFAULT '',
    published TEXT DEFAULT '',
    url TEXT DEFAULT '',
    local_path TEXT DEFAULT '',
    sha256 TEXT DEFAULT '',
    page_count INTEGER DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'PENDING',
    error_msg TEXT DEFAULT '',
    retry_count INTEGER DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE factors (
    factor_id TEXT PRIMARY KEY,
    canonical_hash TEXT NOT NULL,
    article_id TEXT NOT NULL,
    work_id TEXT NOT NULL,
    name_cn TEXT NOT NULL,
    name_en TEXT NOT NULL,
    category TEXT NOT NULL,
    subcategory TEXT NOT NULL,
    frequency TEXT NOT NULL,
    formula_expr TEXT NOT NULL,
    trust_tier TEXT NOT NULL DEFAULT 'C',
    evidence_verified INTEGER NOT NULL DEFAULT 0,
    meta_json TEXT NOT NULL,
    ir_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE UNIQUE INDEX idx_factors_canonical ON factors(canonical_hash);
"""


def _factored_meta(factor_id: str, expr: str, frequency: str = "月频") -> dict[str, object]:
    return {
        "factor_id": factor_id,
        "name_cn": f"测试因子_{factor_id}",
        "name_en": f"Test Factor {factor_id}",
        "category": "技术因子",
        "subcategory": "测试",
        "frequency": frequency,
        "formula_expr": expr,
        "trust_tier": "C",
    }


def _factored_ir() -> dict[str, object]:
    return {
        "status_color": "yellow",
        "color_reason": "测试记录",
        "team_impact_score": 5.0,
    }


def _table_columns(db_path: Path, table: str) -> set[str]:
    conn = sqlite3.connect(str(db_path))
    try:
        return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
    finally:
        conn.close()


PAPER_A_TEXT = (
    "Paper A empirical study defines the twenty-day volatility factor as "
    "ts_std(returns, 20) * sqrt(252) and the earnings yield factor as "
    "np_ttm / cap. Cross-sectional equity selection is tested on a large sample.\n"
)

PAPER_B_TEXT = (
    "Paper B replication uses the volatility estimator stddev(returns, 20) and "
    "the value ratio ep for cross-sectional stock selection. "
    "We also test momentum defined as close / delay(close, 20) - 1.\n"
)


def _make_candidate(
    name_cn: str,
    name_en: str,
    expr: str,
    quote: str,
    *,
    category: str = "技术因子",
    frequency: str = "月频",
) -> dict[str, object]:
    return {
        "name_cn": name_cn,
        "name_en": name_en,
        "category": category,
        "subcategory": "测试子类",
        "data_source": "后复权日频行情与财报 (PIT)",
        "frequency": frequency,
        "coverage": "全A",
        "history_start": "2015-01-01",
        "definition": f"{name_cn}的文献定义。",
        "calc_logic": f"按公式 {expr} 计算。",
        "formula_expr": expr,
        "formula_latex": "",
        "logic_notes": "测试说明",
        "application": "横截面选股",
        "cautions": "仅用于测试",
        "axis": "trading_day",
        "definition_page": 1,
        "definition_quote": quote,
        "result_quote": "",
        "reported_metric": "",
        "reported_value": "",
    }


def _paper_payloads() -> dict[str, dict[str, object]]:
    factors_a = [
        _make_candidate(
            "20日波动率(原始)",
            "Vol20Raw",
            "ts_std(returns, 20) * sqrt(252)",
            "ts_std(returns, 20) * sqrt(252)",
            category="风险因子",
        ),
        _make_candidate(
            "盈利收益率(原始)",
            "EarningsYieldRaw",
            "np_ttm / cap",
            "np_ttm / cap",
            category="基本面因子",
        ),
    ]
    factors_b = [
        _make_candidate(
            "20日波动率(别名)",
            "Vol20Alias",
            "stddev(returns, 20)",
            "stddev(returns, 20)",
            category="风险因子",
        ),
        _make_candidate(
            "盈利收益率(ep)",
            "EarningsYieldEP",
            "ep",
            "the value ratio ep",
            category="基本面因子",
        ),
        _make_candidate(
            "20日动量",
            "Mom20Unique",
            "close / delay(close, 20) - 1",
            "close / delay(close, 20) - 1",
            category="技术因子",
        ),
    ]
    return {
        "W_PAPER_A": {
            "article_relevant": True,
            "article_summary": "Paper A scripted extraction",
            "factors": factors_a,
            "blocked_candidates": [],
        },
        "W_PAPER_B": {
            "article_relevant": True,
            "article_summary": "Paper B scripted extraction",
            "factors": factors_b,
            "blocked_candidates": [],
        },
    }


def _runner_config() -> dict[str, object]:
    return {
        "provider": {"name": "scripted-mock"},
        "scheduler": {"academic_weight": 0.6, "domestic_ratio": 0.9},
        "concurrency": {
            "max_workers": 2,
            "syntax_repair_retries": 0,
            "requests_per_second": 100.0,
        },
        "pricing_rmb_per_1m": {"input_miss": 2.0, "input_hit": 0.2, "output": 3.0},
        "budget": {"max_cost_rmb": 20.0, "max_total_tokens": 12_000_000},
        "dedup": {},
    }


class _ScriptedLLMClient:
    def __init__(self, payloads_by_marker: dict[str, dict[str, object]]) -> None:
        self.model = "scripted-mock"
        self._payloads = payloads_by_marker

    def chat(self, system_prompt: str, user_prompt: str) -> LLMResponse:
        payload: dict[str, object] = {
            "article_relevant": False,
            "article_summary": "no matching scripted payload",
            "factors": [],
            "blocked_candidates": [],
        }
        for marker, item in self._payloads.items():
            if marker in user_prompt:
                payload = item
                break
        content = json.dumps(payload, ensure_ascii=False)
        return LLMResponse(
            content=content,
            prompt_tokens=200,
            cached_tokens=0,
            completion_tokens=100,
            latency_ms=1.0,
            model=self.model,
            status="ok",
            usage_source="mock",
            session_id="",
        )


class TestPersistenceConcurrencyAndPipeline(unittest.TestCase):
    def test_pack_unpack_fingerprint_roundtrip_and_invalid_length(self) -> None:
        vec = [math.sin(i * 0.37) for i in range(256)]
        blob = pack_fingerprint(vec)
        self.assertEqual(len(blob), 4 * 256)
        restored = unpack_fingerprint(blob)
        self.assertEqual(len(restored), 256)
        for original, actual in zip(vec, restored):
            self.assertAlmostEqual(original, actual, places=6)

        with self.assertRaises(ValueError):
            unpack_fingerprint(b"\x00\x01\x02")
        with self.assertRaises(ValueError):
            unpack_fingerprint(b"\x00" * 5)

    def test_legacy_schema_migration_and_index_warmup(self) -> None:
        legacy_expr = "close / delay(close, 20) - 1"
        legacy_meta = {
            "factor_id": "LEGACY_0001",
            "name_cn": "旧版动量因子",
            "name_en": "Legacy Momentum",
            "category": "技术因子",
            "subcategory": "动量",
            "data_source": "legacy test",
            "frequency": "月频",
            "coverage": "全A",
            "history_start": "2015-01-01",
            "definition": "旧版动量定义",
            "calc_logic": legacy_expr,
            "formula_expr": legacy_expr,
            "formula_latex": "",
            "logic_notes": "",
            "application": "横截面选股",
            "cautions": "",
            "trust_tier": "C",
            "trust_evidence": "",
        }
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            db_path = tmp / "legacy.sqlite"
            conn = sqlite3.connect(str(db_path))
            try:
                conn.executescript(LEGACY_SCHEMA_SQL)
                conn.execute(
                    """INSERT INTO articles(
                        article_id, work_id, source_kind, title, authors,
                        institution, published, url, local_path, sha256,
                        page_count, status, error_msg, retry_count,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        "legacy_art", "W_LEGACY", "inbox", "Legacy Paper",
                        "", "", "", "", "", "",
                        0, "DONE", "", 0,
                        "2024-01-01T00:00:00+00:00",
                        "2024-01-01T00:00:00+00:00",
                    ),
                )
                conn.execute(
                    """INSERT INTO factors(
                        factor_id, canonical_hash, article_id, work_id,
                        name_cn, name_en, category, subcategory, frequency,
                        formula_expr, trust_tier, evidence_verified,
                        meta_json, ir_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        "LEGACY_0001", "legacy_canonical_hash", "legacy_art",
                        "W_LEGACY", "旧版动量因子", "Legacy Momentum",
                        "技术因子", "动量", "月频", legacy_expr, "C", 0,
                        json.dumps(legacy_meta, ensure_ascii=False), "{}",
                        "2024-01-01T00:00:00+00:00",
                    ),
                )
                conn.commit()
            finally:
                conn.close()

            with StateStore(db_path) as store:
                records = store.list_factor_dedup_records()
                self.assertEqual(len(records), 1)
                record = records[0]
                self.assertEqual(record["factor_id"], "LEGACY_0001")
                self.assertEqual(record["formula_expr"], legacy_expr)
                self.assertEqual(record["ast_hash"], "")
                self.assertIsNone(record["fingerprint_blob"])
                self.assertEqual(record["dedup_meta_json"], "{}")

                dedup = FactorDeduplicator(DedupConfig())
                loaded = dedup.load_from_store(store)
                self.assertEqual(loaded, 1)
                self.assertEqual(dedup.stats()["indexed_l0"], 1)
                self.assertEqual(dedup.stats()["indexed_l1"], 1)
                duplicate = dedup.check_duplicate(legacy_expr, frequency="月频")
                self.assertFalse(duplicate.accepted)
                self.assertEqual(duplicate.stage, "L0")
                self.assertEqual(duplicate.error_code, "E_DUPLICATE_L0")
                self.assertEqual(duplicate.matched_factor_id, "LEGACY_0001")

            # Re-opening the store must be an idempotent migration.
            with StateStore(db_path) as store2:
                self.assertEqual(len(store2.list_factor_dedup_records()), 1)
                dedup2 = FactorDeduplicator(DedupConfig())
                self.assertEqual(dedup2.load_from_store(store2), 1)
                self.assertEqual(dedup2.load_from_store(store2), 0)
                stats = dedup2.stats()
                self.assertEqual(stats["indexed_l0"], 1)
                self.assertEqual(stats["indexed_l1"], 1)

            factor_columns = _table_columns(db_path, "factors")
            self.assertTrue(
                {"ast_hash", "fingerprint_blob", "dedup_meta_json"} <= factor_columns
            )
            article_columns = _table_columns(db_path, "articles")
            self.assertTrue(
                {"region", "source_type", "priority_weight"} <= article_columns
            )

    def test_cached_fingerprint_reuse_and_signature_mismatch_recompute(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            panel = SyntheticBenchmarkPanel(n_dates=40, n_stocks=8, anchor_count=6)
            cfg = DedupConfig()
            projector = RandomProjector(
                input_dim=len(panel.anchor_indices) * panel.n_stocks,
                output_dim=cfg.fingerprint_dim,
                seed=cfg.anchor_seed,
            )
            cached_expr = "close / delay(close, 20) - 1"
            recompute_expr = "ts_mean(turn, 20)"
            cached_vec = compute_factor_fingerprint(cached_expr, panel, projector)
            recompute_vec = compute_factor_fingerprint(recompute_expr, panel, projector)
            self.assertIsNotNone(cached_vec)
            self.assertIsNotNone(recompute_vec)
            assert cached_vec is not None and recompute_vec is not None

            with StateStore(tmp / "state.sqlite") as store:
                store.upsert_article(
                    article_id="art_dedup_store",
                    work_id="W_DEDUP_STORE",
                    source_kind="inbox",
                    title="Dedup Store Paper",
                    status="READY",
                )
                cached_hash = canonicalize_expr(
                    cached_expr,
                    frequency="月频",
                    include_frequency=True,
                    strip_outer_monotonic=True,
                ).ast_hash
                recompute_hash = canonicalize_expr(
                    recompute_expr,
                    frequency="月频",
                    include_frequency=True,
                    strip_outer_monotonic=True,
                ).ast_hash
                inserted_cached = store.insert_factor(
                    factor_id="f_cached",
                    canonical_hash="canon_cached",
                    article_id="art_dedup_store",
                    work_id="W_DEDUP_STORE",
                    meta=_factored_meta("f_cached", cached_expr),
                    ir=_factored_ir(),
                    evidence_verified=False,
                    ast_hash=cached_hash,
                    fingerprint_blob=pack_fingerprint(cached_vec),
                    dedup_meta={"panel_signature": panel.panel_signature},
                )
                inserted_mismatch = store.insert_factor(
                    factor_id="f_mismatch",
                    canonical_hash="canon_mismatch",
                    article_id="art_dedup_store",
                    work_id="W_DEDUP_STORE",
                    meta=_factored_meta("f_mismatch", recompute_expr),
                    ir=_factored_ir(),
                    evidence_verified=False,
                    ast_hash=recompute_hash,
                    fingerprint_blob=pack_fingerprint(recompute_vec),
                    dedup_meta={"panel_signature": "different_panel_signature_v0"},
                )
                self.assertTrue(inserted_cached)
                self.assertTrue(inserted_mismatch)

                records = store.list_factor_dedup_records()
                self.assertEqual(len(records), 2)
                for record in records:
                    self.assertIn("fingerprint_blob", record)
                    self.assertIsNotNone(record["fingerprint_blob"])
                    self.assertEqual(len(record["fingerprint_blob"]), 4 * 256)

                dedup = FactorDeduplicator(cfg, panel_provider=panel)
                with mock.patch(
                    "src.dedup.fingerprint.compute_factor_fingerprint",
                    wraps=compute_factor_fingerprint,
                ) as mocked_compute:
                    loaded = dedup.load_from_store(store)

                self.assertEqual(loaded, 2)
                # Only the signature-mismatched record may trigger re-evaluation;
                # the matching record must reuse its stored fingerprint_blob.
                self.assertEqual(mocked_compute.call_count, 1)
                self.assertEqual(mocked_compute.call_args.args[0], recompute_expr)
                stats = dedup.stats()
                self.assertEqual(stats["indexed_l0"], 2)
                self.assertEqual(stats["indexed_l1"], 2)
                self.assertEqual(stats["panel_signature"], panel.panel_signature)

    def test_runner_end_to_end_l0_l1_dedup(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            docs = tmp / "docs"
            docs.mkdir()
            paper_a = docs / "paper_a.txt"
            paper_b = docs / "paper_b.txt"
            paper_a.write_text(PAPER_A_TEXT, encoding="utf-8")
            paper_b.write_text(PAPER_B_TEXT, encoding="utf-8")

            with StateStore(tmp / "state.sqlite") as store:
                store.upsert_article(
                    article_id="art_paper_a",
                    work_id="W_PAPER_A",
                    source_kind="inbox",
                    title="Paper A",
                    local_path=str(paper_a),
                    status="READY",
                )
                store.upsert_article(
                    article_id="art_paper_b",
                    work_id="W_PAPER_B",
                    source_kind="inbox",
                    title="Paper B",
                    local_path=str(paper_b),
                    status="READY",
                )
                runner = FactorMiningRunner(
                    store=store,
                    config=_runner_config(),
                    client=_ScriptedLLMClient(_paper_payloads()),
                    cache_dir=tmp / ".cache",
                    output_dir=tmp / "outputs",
                    max_workers=2,
                )
                stats = runner.run_batch(limit=10, mode="mock")

                self.assertEqual(stats["articles_attempted"], 2)
                self.assertEqual(stats["articles_done"], 2)
                self.assertEqual(stats["factors_accepted"], 3)
                self.assertEqual(stats["records_blocked"], 2)
                self.assertEqual(stats["operator_gaps_found"], 0)
                self.assertFalse(stats["budget_tripped"])

                factors = store.list_all_factors()
                self.assertEqual(len(factors), 3)
                for row in factors:
                    self.assertTrue(row["ast_hash"])
                    self.assertIsNotNone(row["fingerprint_blob"])
                    self.assertEqual(len(row["fingerprint_blob"]), 4 * 256)
                    dedup_meta = json.loads(row["dedup_meta_json"])
                    self.assertTrue(dedup_meta["accepted"])
                    self.assertEqual(dedup_meta["stage"], "PASS")
                    self.assertEqual(
                        dedup_meta["panel_signature"],
                        runner.deduplicator.panel_provider.panel_signature,
                    )
                formulas = [
                    json.loads(row["meta_json"])["formula_expr"] for row in factors
                ]
                self.assertEqual(
                    len({l0_ast_hash(expr, frequency="月频") for expr in formulas}), 3
                )

                duplicate_rows = [
                    row
                    for row in store.list_all_blocked()
                    if row["error_code"].startswith("E_DUPLICATE_")
                ]
                self.assertEqual(len(duplicate_rows), 2)
                self.assertEqual(
                    sorted(row["error_code"] for row in duplicate_rows),
                    ["E_DUPLICATE_L0", "E_DUPLICATE_L1"],
                )
                for row in duplicate_rows:
                    payload = json.loads(row["payload_json"])
                    self.assertIn("dedup", payload)
                    stage = row["error_code"].rsplit("_", 1)[-1]
                    self.assertEqual(payload["dedup"]["stage"], stage)
                    self.assertIn("因子在", row["reason"])

                dedup_stats = runner.deduplicator.stats()
                self.assertEqual(dedup_stats["indexed_l0"], 3)
                self.assertEqual(dedup_stats["indexed_l1"], 3)
                self.assertTrue((tmp / "outputs" / "factors_meta.csv").is_file())

    def test_cli_commit_mode_l0_l1_dedup(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            docs = tmp / "docs"
            docs.mkdir()
            paper_a = docs / "paper_a.txt"
            paper_b = docs / "paper_b.txt"
            paper_a.write_text(PAPER_A_TEXT, encoding="utf-8")
            paper_b.write_text(PAPER_B_TEXT, encoding="utf-8")

            db_path = tmp / "state.sqlite"
            with StateStore(db_path) as store:
                store.upsert_article(
                    article_id="art_cli_a",
                    work_id="W_PAPER_A",
                    source_kind="inbox",
                    title="Paper A",
                    local_path=str(paper_a),
                    status="READY",
                )
                store.upsert_article(
                    article_id="art_cli_b",
                    work_id="W_PAPER_B",
                    source_kind="inbox",
                    title="Paper B",
                    local_path=str(paper_b),
                    status="READY",
                )

            extracted = tmp / "extracted"
            extracted.mkdir()
            payloads = _paper_payloads()
            (extracted / "art_cli_a.json").write_text(
                json.dumps(payloads["W_PAPER_A"], ensure_ascii=False),
                encoding="utf-8",
            )
            (extracted / "art_cli_b.json").write_text(
                json.dumps(payloads["W_PAPER_B"], ensure_ascii=False),
                encoding="utf-8",
            )
            config_path = tmp / "config.json"
            config_path.write_text(
                json.dumps(_runner_config(), ensure_ascii=False), encoding="utf-8"
            )
            outputs = tmp / "outputs"
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                return_code = cli_main(
                    [
                        "--config",
                        str(config_path),
                        "--db",
                        str(db_path),
                        "--cache",
                        str(tmp / ".cache"),
                        "--output",
                        str(outputs),
                        "commit",
                        "--extracted-dir",
                        str(extracted),
                    ]
                )
            self.assertEqual(return_code, 0)
            result = json.loads(stdout.getvalue())
            self.assertEqual(result["committed_docs"], 2)
            self.assertEqual(result["factors_accepted"], 3)
            self.assertEqual(result["records_blocked"], 2)
            self.assertTrue((outputs / "factors_meta.csv").is_file())

            with StateStore(db_path) as store:
                self.assertEqual(len(store.list_all_factors()), 3)
                duplicate_rows = [
                    row
                    for row in store.list_all_blocked()
                    if row["error_code"].startswith("E_DUPLICATE_")
                ]
                self.assertEqual(len(duplicate_rows), 2)
                self.assertEqual(
                    sorted(row["error_code"] for row in duplicate_rows),
                    ["E_DUPLICATE_L0", "E_DUPLICATE_L1"],
                )

    def test_50_threads_concurrent_equivalent_factor(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            with StateStore(tmp / "state.sqlite") as store:
                store.upsert_article(
                    article_id="art_concurrency",
                    work_id="W_CONCURRENCY",
                    source_kind="inbox",
                    title="Concurrency Test Paper",
                    status="READY",
                )
                dedup = FactorDeduplicator(DedupConfig())
                commit_lock = threading.Lock()
                thread_count = 50
                barrier = threading.Barrier(thread_count)
                expressions = [
                    "ts_std(returns, 20) * sqrt(252)",
                    "stddev(returns, 20)",
                ]

                def submit(index: int) -> tuple[bool, bool]:
                    expr = expressions[index % len(expressions)]
                    meta = _factored_meta(f"CONC_{index:02d}", expr)
                    meta["name_en"] = f"Concurrent Factor {index:02d}"
                    ir = _factored_ir()
                    barrier.wait(timeout=30)
                    return _persist_factor_with_dedup(
                        store=store,
                        deduplicator=dedup,
                        commit_lock=commit_lock,
                        article_id="art_concurrency",
                        work_id="W_CONCURRENCY",
                        meta=meta,
                        ir=ir,
                        cand={"name_en": meta["name_en"]},
                        evidence_verified=False,
                    )

                with concurrent.futures.ThreadPoolExecutor(
                    max_workers=thread_count
                ) as pool:
                    futures = [pool.submit(submit, i) for i in range(thread_count)]
                    results = [future.result(timeout=60) for future in futures]

                inserted = sum(1 for was_inserted, _ in results if was_inserted)
                blocked = sum(1 for _, was_blocked in results if was_blocked)
                self.assertEqual(inserted, 1)
                self.assertEqual(blocked, thread_count - 1)

                factors = store.list_all_factors()
                self.assertEqual(len(factors), 1)
                blocked_rows = store.list_all_blocked()
                self.assertEqual(len(blocked_rows), thread_count - 1)
                error_codes = {row["error_code"] for row in blocked_rows}
                # Under 50-way lock-free pre-check, a thread that misses L0 just before
                # the winner registers may legitimately be caught at L1.
                self.assertTrue(error_codes.issubset({"E_DUPLICATE_L0", "E_DUPLICATE_L1"}))
                self.assertIn("E_DUPLICATE_L0", error_codes)
                stats = dedup.stats()
                self.assertEqual(stats["indexed_l0"], 1)
                self.assertEqual(stats["indexed_l1"], 1)

    def test_audit_regressions_l0_domain_precision_and_nested_delta(self) -> None:
        # Domain-unsafe constants / subtrees must never collapse into `close`.
        for expr in ("close + sqrt(-1)", "close + 1 / 0", "close + 0 * log(returns)"):
            with self.subTest(expr=expr):
                self.assertNotEqual(l0_ast_hash(expr), l0_ast_hash("close"))

        # High-precision numeric literals must not truncate to the same value.
        self.assertNotEqual(
            l0_ast_hash("greater(close / open, 1.000001)"),
            l0_ast_hash("greater(close / open, 1.000004)"),
        )

        # Coefficient-aware additive normal form is strictly idempotent.
        checker = DSLChecker()
        for strip in (True, False):
            node = checker.parse("2 * close - (-3 * open)")
            once = canonicalize_ast(node, strip_outer_monotonic=strip)
            twice = canonicalize_ast(once, strip_outer_monotonic=strip)
            self.assertEqual(
                canonicalize_expr(once.canonical(), strip_outer_monotonic=strip).canonical_ast_expr,
                canonicalize_expr(twice.canonical(), strip_outer_monotonic=strip).canonical_ast_expr,
            )

        # Nested delta(delta(...)) must NOT exponentially explode.
        nested = "close"
        for _ in range(12):
            nested = f"delta({nested}, 1)"
        res = canonicalize_expr(nested)
        self.assertLess(len(res.canonical_ast_expr), 500)

    def test_audit_regressions_l1_numerical_stability_and_long_windows(self) -> None:
        panel = SyntheticBenchmarkPanel()
        projector = RandomProjector(
            input_dim=len(panel.anchor_indices) * panel.n_stocks,
            output_dim=256,
            seed=20261221,
        )

        # 1. Centered rolling std avoids catastrophic cancellation on large piecewise-constant series.
        std_mat = evaluate_expr("ts_std(pit_asof(net_assets), 20)", panel)
        # Inside a flat quarter (e.g. t=40, well within quarter 0 [0..59]), std must be exact 0.0.
        for val in std_mat[40]:
            self.assertEqual(val, 0.0)

        # 2. Scale-adaptive zscore works on tiny-magnitude ratios like abs(returns)/amount.
        z_mat = evaluate_expr("zscore(abs(returns) / amount)", panel)
        finite_cnt = sum(1 for v in z_mat[panel.anchor_indices[-1]] if math.isfinite(v))
        self.assertGreaterEqual(finite_cnt, panel.n_stocks // 2)

        # 3. Two-control neutralize scales controls so huge cap does not swallow returns.
        neu_mat = evaluate_expr("neutralize(returns, cap, returns)", panel)
        for val in neu_mat[panel.anchor_indices[-1]]:
            self.assertTrue(math.isfinite(val))
            self.assertLess(abs(val), 1e-8)

        # 4. Windows exceeding panel length yield None (not silently clamped identical fingerprints).
        self.assertIsNone(compute_factor_fingerprint("delay(close, 300)", panel, projector))
        self.assertIsNone(compute_factor_fingerprint("delay(close, 500)", panel, projector))
        self.assertIsNone(compute_factor_fingerprint("ts_mean(returns, 500)", panel, projector))

    def test_audit_regressions_slug_collision_and_cross_instance_l0(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "state.sqlite"
            with StateStore(db_path) as store:
                store.upsert_article(
                    article_id="art_1", work_id="w_1", source_kind="inbox",
                    title="T1", local_path=str(Path(td) / "a.txt"), status="READY",
                )
                dedup = FactorDeduplicator(DedupConfig())
                lock = threading.Lock()
                # Two distinct factors sharing the exact same candidate factor_id slug -> DB renames second to _v2.
                m1, ir1, c1 = _factored_meta("SAME_SLUG", "returns"), _factored_ir(), {"name_en": "F1"}
                m2, ir2, c2 = _factored_meta("SAME_SLUG", "volume"), _factored_ir(), {"name_en": "F2"}
                m3, ir3, c3 = _factored_meta("OTHER_SLUG", "rank(volume)"), _factored_ir(), {"name_en": "F3"}

                ins1, blk1 = _persist_factor_with_dedup(
                    store=store, deduplicator=dedup, commit_lock=lock,
                    article_id="art_1", work_id="w_1", meta=m1, ir=ir1, cand=c1, evidence_verified=True,
                )
                ins2, blk2 = _persist_factor_with_dedup(
                    store=store, deduplicator=dedup, commit_lock=lock,
                    article_id="art_1", work_id="w_1", meta=m2, ir=ir2, cand=c2, evidence_verified=True,
                )
                ins3, blk3 = _persist_factor_with_dedup(
                    store=store, deduplicator=dedup, commit_lock=lock,
                    article_id="art_1", work_id="w_1", meta=m3, ir=ir3, cand=c3, evidence_verified=True,
                )
                self.assertEqual((ins1, blk1), (True, False))
                self.assertEqual((ins2, blk2), (True, False))
                self.assertEqual((ins3, blk3), (False, True))
                self.assertEqual(dedup.stats()["indexed_l1"], 2)

                # Separate deduplicator instance on same DB cannot bypass L0 uniqueness.
                dedup2 = FactorDeduplicator(DedupConfig())
                m4, ir4, c4 = _factored_meta("CROSS_INST", "zscore(returns)"), _factored_ir(), {"name_en": "F4"}
                ins4, blk4 = _persist_factor_with_dedup(
                    store=store, deduplicator=dedup2, commit_lock=None,
                    article_id="art_1", work_id="w_1", meta=m4, ir=ir4, cand=c4, evidence_verified=True,
                )
                self.assertEqual((ins4, blk4), (False, True))
                self.assertEqual(len(store.list_all_factors()), 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
