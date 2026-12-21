"""Core contracts, configuration, and pluggable L2/L3 interfaces for factor deduplication.

Architecture (4-stage funnel for N <= 50,000):
- L0: Deterministic AST canonicalization + SHA-256 hash (strict O(1)).
- L1: Anchor cross-sectional rank fingerprint + dense similarity scan (approx O(1) in practice).
- L2: Fixed-rank orthonormal subspace projection (R^2 & incremental residual IC) — pluggable interface.
- L3: Top-k full-panel verification (exact Spearman, bidirectional residual RankIC, return corr) — pluggable interface.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Sequence


@dataclass(frozen=True)
class DedupConfig:
    """Configuration for the 4-stage factor deduplication funnel."""

    enabled: bool = True
    enable_l0: bool = True
    enable_l1: bool = True
    enable_l2: bool = False
    enable_l3: bool = False
    include_frequency_in_l0: bool = True
    strip_outer_monotonic_in_l0: bool = True

    fingerprint_dim: int = 256
    hard_dup_threshold: float = 0.85
    synthetic_hard_dup_threshold: float = 0.995
    suspect_threshold: float = 0.60

    r2_dup_threshold: float = 0.85
    res_ic_threshold: float = 0.015
    ret_corr_threshold: float = 0.80
    top_k_verify: int = 5
    basis_k_max: int = 128
    max_factors: int = 50_000
    anchor_seed: int = 20261221

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "DedupConfig":
        if not data or not isinstance(data, dict):
            return cls()
        defaults = cls()
        return cls(
            enabled=bool(data.get("enabled", defaults.enabled)),
            enable_l0=bool(data.get("enable_l0", defaults.enable_l0)),
            enable_l1=bool(data.get("enable_l1", defaults.enable_l1)),
            enable_l2=bool(data.get("enable_l2", defaults.enable_l2)),
            enable_l3=bool(data.get("enable_l3", defaults.enable_l3)),
            include_frequency_in_l0=bool(
                data.get("include_frequency_in_l0", defaults.include_frequency_in_l0)
            ),
            strip_outer_monotonic_in_l0=bool(
                data.get("strip_outer_monotonic_in_l0", defaults.strip_outer_monotonic_in_l0)
            ),
            fingerprint_dim=max(16, int(data.get("fingerprint_dim", defaults.fingerprint_dim))),
            hard_dup_threshold=float(data.get("hard_dup_threshold", defaults.hard_dup_threshold)),
            synthetic_hard_dup_threshold=float(
                data.get("synthetic_hard_dup_threshold", defaults.synthetic_hard_dup_threshold)
            ),
            suspect_threshold=float(data.get("suspect_threshold", defaults.suspect_threshold)),
            r2_dup_threshold=float(data.get("r2_dup_threshold", defaults.r2_dup_threshold)),
            res_ic_threshold=float(data.get("res_ic_threshold", defaults.res_ic_threshold)),
            ret_corr_threshold=float(data.get("ret_corr_threshold", defaults.ret_corr_threshold)),
            top_k_verify=max(1, int(data.get("top_k_verify", defaults.top_k_verify))),
            basis_k_max=max(1, int(data.get("basis_k_max", defaults.basis_k_max))),
            max_factors=max(1, int(data.get("max_factors", defaults.max_factors))),
            anchor_seed=int(data.get("anchor_seed", defaults.anchor_seed)),
        )


@dataclass(frozen=True)
class L0Result:
    """Output of L0 AST canonicalization."""

    canonical_ast_expr: str
    ast_hash: str
    frequency: str = ""


@dataclass
class L2CheckResult:
    """Output of L2 fixed-rank subspace projection & incremental alpha check."""

    passed: bool
    reason: str = ""
    r2: float | None = None
    approx_res_ic: float | None = None
    residual: list[float] | None = None
    metrics: dict[str, Any] = field(default_factory=dict)


@dataclass
class L3VerifyResult:
    """Output of L3 top-k full-panel verification."""

    passed: bool
    reason: str = ""
    matched_factor_id: str | None = None
    exact_spearman: float | None = None
    residual_rank_ic: float | None = None
    return_corr: float | None = None
    metrics: dict[str, Any] = field(default_factory=dict)


@dataclass
class DedupDecision:
    """Unified decision produced by FactorDeduplicator.check_duplicate()."""

    accepted: bool
    stage: str = "PASS"  # PASS | L0 | L1 | L2 | L3 | DISABLED
    error_code: str = ""  # "" | E_DUPLICATE_L0 | E_DUPLICATE_L1 | E_DUPLICATE_L2 | E_DUPLICATE_L3
    reason: str = ""
    matched_factor_id: str | None = None
    similarity: float | None = None
    ast_hash: str = ""
    canonical_ast_expr: str = ""
    fingerprint: list[float] | None = None
    suspects: list[tuple[str, float]] = field(default_factory=list)
    l2_result: L2CheckResult | None = None
    l3_result: L3VerifyResult | None = None

    def to_meta_dict(self) -> dict[str, Any]:
        """Compact JSON-serializable summary persisted in SQLite / blocked logs."""
        meta: dict[str, Any] = {
            "accepted": self.accepted,
            "stage": self.stage,
            "error_code": self.error_code,
            "reason": self.reason,
            "ast_hash": self.ast_hash,
            "canonical_ast_expr": self.canonical_ast_expr,
        }
        if self.matched_factor_id is not None:
            meta["matched_factor_id"] = self.matched_factor_id
        if self.similarity is not None:
            meta["similarity"] = round(float(self.similarity), 6)
        if self.suspects:
            meta["suspects"] = [
                {"factor_id": fid, "similarity": round(float(sim), 6)}
                for fid, sim in self.suspects
            ]
        if self.l2_result is not None:
            meta["l2"] = {
                "passed": self.l2_result.passed,
                "reason": self.l2_result.reason,
                "r2": self.l2_result.r2,
                "approx_res_ic": self.l2_result.approx_res_ic,
                "metrics": self.l2_result.metrics,
            }
        if self.l3_result is not None:
            meta["l3"] = {
                "passed": self.l3_result.passed,
                "reason": self.l3_result.reason,
                "matched_factor_id": self.l3_result.matched_factor_id,
                "exact_spearman": self.l3_result.exact_spearman,
                "residual_rank_ic": self.l3_result.residual_rank_ic,
                "return_corr": self.l3_result.return_corr,
                "metrics": self.l3_result.metrics,
            }
        return meta


class BenchmarkPanelProvider(ABC):
    """Provides aligned T x M panel matrices for L1 fingerprint evaluation.

    Default implementation uses a deterministic synthetic panel with realistic
    cross-field financial couplings. Downstream deployments with real market data
    can inject a real-market BenchmarkPanelProvider implementing this interface.
    """

    @property
    @abstractmethod
    def is_synthetic(self) -> bool:
        """True if backed by synthetic benchmark data; False for real market data."""

    @property
    @abstractmethod
    def panel_signature(self) -> str:
        """Stable version/shape/seed signature to detect fingerprint incompatibility."""

    @property
    @abstractmethod
    def n_dates(self) -> int:
        """Total number of trading days T (warmup + anchors)."""

    @property
    @abstractmethod
    def n_stocks(self) -> int:
        """Total number of stocks M in the cross-section."""

    @property
    @abstractmethod
    def anchor_indices(self) -> list[int]:
        """Sorted date indices (0 <= idx < n_dates) sampled for fingerprinting."""

    @abstractmethod
    def get_field(self, field_name: str) -> list[list[float]]:
        """Return T x M numeric matrix for a registered DSL field."""

    @abstractmethod
    def get_industry_groups(self) -> list[int]:
        """Return length-M integer industry group codes for cross-sectional grouping."""

    def get_forward_returns(self) -> list[list[float]] | None:
        """Optional T x M forward excess returns for L2 incremental IC estimation."""
        return None


class L2SubspaceChecker(ABC):
    """Pluggable L2 interface: fixed-rank orthonormal subspace projection (O(d * K)).

    Intended future implementation (with real market data + forward returns):
    - Maintain orthonormal basis Q in R^{d x K} (K <= basis_k_max, independent of N).
    - Project candidate fingerprint z onto Q to compute R^2 = ||Q^T z||_2^2.
    - Reject if R^2 >= config.r2_dup_threshold (multicollinearity / linear combination).
    - Estimate residual IC against projected forward-return fingerprint y_z;
      reject if |approx_res_ic| < config.res_ic_threshold.
    - Periodically refresh Q via TruncatedSVD to avoid Gram-Schmidt drift.
    """

    @abstractmethod
    def check(
        self,
        fingerprint: Sequence[float],
        *,
        config: DedupConfig,
    ) -> L2CheckResult:
        """Evaluate candidate fingerprint against the library subspace."""

    @abstractmethod
    def register(
        self,
        factor_id: str,
        fingerprint: Sequence[float],
        *,
        residual: Sequence[float] | None = None,
    ) -> None:
        """Update internal subspace state after a factor is accepted."""

    @abstractmethod
    def rebuild_basis(self, fingerprints: Sequence[Sequence[float]]) -> None:
        """Rebuild orthonormal basis Q from all stored fingerprints (e.g., via SVD)."""


class NoOpL2Checker(L2SubspaceChecker):
    """Default pass-through L2 placeholder when real market L2 is not yet wired."""

    def check(
        self,
        fingerprint: Sequence[float],
        *,
        config: DedupConfig,
    ) -> L2CheckResult:
        return L2CheckResult(
            passed=True,
            reason="L2_NOT_ENABLED",
            residual=list(fingerprint),
        )

    def register(
        self,
        factor_id: str,
        fingerprint: Sequence[float],
        *,
        residual: Sequence[float] | None = None,
    ) -> None:
        return None

    def rebuild_basis(self, fingerprints: Sequence[Sequence[float]]) -> None:
        return None


class L3FullPanelVerifier(ABC):
    """Pluggable L3 interface: exact full-panel verification on Top-k L1 suspects.

    Intended future implementation (with real full-history market & backtest data):
    - Load full T_full x M_full panel for candidate and each suspect in `suspects` (k <= top_k_verify).
    - Verify exact cross-sectional Spearman correlation & top/bottom decile overlap.
    - Compute bidirectional orthogonalized residual RankIC to reject subsumed factors.
    - Compute long-short / long-only excess return time-series correlation.
    """

    @abstractmethod
    def verify(
        self,
        *,
        candidate_expr: str,
        candidate_meta: dict[str, Any],
        suspects: Sequence[tuple[str, float]],
        config: DedupConfig,
    ) -> L3VerifyResult:
        """Run exact verification against at most top_k_verify suspect historical factors."""


class NoOpL3Verifier(L3FullPanelVerifier):
    """Default pass-through L3 placeholder when full-panel backtest verifier is not wired."""

    def verify(
        self,
        *,
        candidate_expr: str,
        candidate_meta: dict[str, Any],
        suspects: Sequence[tuple[str, float]],
        config: DedupConfig,
    ) -> L3VerifyResult:
        return L3VerifyResult(
            passed=True,
            reason="L3_NOT_ENABLED",
        )
