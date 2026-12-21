"""Factor deduplication package: L0 AST hash, L1 fingerprint scan, and L2/L3 interfaces."""
from __future__ import annotations

from .ast_canonical import canonicalize_ast, canonicalize_expr, l0_ast_hash
from .fingerprint import (
    FactorDeduplicator,
    normalize_vector,
    pack_fingerprint,
    unpack_fingerprint,
)
from .interfaces import (
    BenchmarkPanelProvider,
    DedupConfig,
    DedupDecision,
    L0Result,
    L2CheckResult,
    L2SubspaceChecker,
    L3FullPanelVerifier,
    L3VerifyResult,
    NoOpL2Checker,
    NoOpL3Verifier,
)
from .panel_eval import (
    RandomProjector,
    SyntheticBenchmarkPanel,
    compute_factor_fingerprint,
    evaluate_ast,
    evaluate_expr,
    panel_to_fingerprint,
)

__all__ = [
    "BenchmarkPanelProvider",
    "DedupConfig",
    "DedupDecision",
    "FactorDeduplicator",
    "L0Result",
    "L2CheckResult",
    "L2SubspaceChecker",
    "L3FullPanelVerifier",
    "L3VerifyResult",
    "NoOpL2Checker",
    "NoOpL3Verifier",
    "RandomProjector",
    "SyntheticBenchmarkPanel",
    "canonicalize_ast",
    "canonicalize_expr",
    "compute_factor_fingerprint",
    "evaluate_ast",
    "evaluate_expr",
    "l0_ast_hash",
    "normalize_vector",
    "pack_fingerprint",
    "panel_to_fingerprint",
    "unpack_fingerprint",
]
