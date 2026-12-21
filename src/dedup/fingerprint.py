"""Factor fingerprint storage and staged duplicate checks."""
from __future__ import annotations

import heapq
import json
import logging
import math
import struct
import threading
from array import array
from operator import itemgetter
from typing import Any, Sequence

try:
    import numpy as np
except ImportError:
    np = None

from .ast_canonical import canonicalize_expr
from .interfaces import (
    BenchmarkPanelProvider,
    DedupConfig,
    DedupDecision,
    L0Result,
    L2SubspaceChecker,
    L3FullPanelVerifier,
    NoOpL2Checker,
    NoOpL3Verifier,
)
from .panel_eval import RandomProjector, SyntheticBenchmarkPanel, compute_factor_fingerprint

logger = logging.getLogger(__name__)

try:
    from math import sumprod
except ImportError:
    def sumprod(left: Sequence[float], right: Sequence[float]) -> float:
        return sum(a * b for a, b in zip(left, right))


def pack_fingerprint(vec: Sequence[float]) -> bytes:
    return struct.pack(f"<{len(vec)}f", *vec)


def unpack_fingerprint(blob: bytes) -> list[float]:
    if len(blob) % 4:
        raise ValueError("Fingerprint byte length must be a multiple of 4")
    return list(struct.unpack(f"<{len(blob) // 4}f", blob))


def normalize_vector(vec: Sequence[float]) -> list[float] | None:
    values = [float(value) for value in vec]
    norm = math.hypot(*values)
    if norm <= 1e-12 or not math.isfinite(norm):
        return None
    return [value / norm for value in values]


class FactorDeduplicator:
    def __init__(
        self,
        config: DedupConfig | None = None,
        *,
        panel_provider: BenchmarkPanelProvider | None = None,
        l2_checker: L2SubspaceChecker | None = None,
        l3_verifier: L3FullPanelVerifier | None = None,
    ) -> None:
        self.config = config or DedupConfig()
        self.panel_provider = panel_provider
        self.l2_checker = l2_checker if l2_checker is not None else NoOpL2Checker()
        self.l3_verifier = l3_verifier if l3_verifier is not None else NoOpL3Verifier()
        self._lock = threading.RLock()
        self._ast_hash_to_id: dict[str, str] = {}
        self._factor_ids: list[str] = []
        self._indexed_ids: set[str] = set()
        self._vectors: list[array[float]] = []
        self._matrix: np.ndarray | None = None
        self._capacity_warned = False
        self._version = 0
        self.projector: RandomProjector | None = None

        cfg = self.config
        if cfg.enabled and cfg.enable_l1:
            if self.panel_provider is None:
                self.panel_provider = SyntheticBenchmarkPanel(seed=cfg.anchor_seed)
            panel = self.panel_provider
            self.projector = RandomProjector(
                input_dim=len(panel.anchor_indices) * panel.n_stocks,
                output_dim=cfg.fingerprint_dim,
                seed=cfg.anchor_seed,
            )
            if np is not None:
                self._matrix = np.empty((cfg.max_factors, cfg.fingerprint_dim), dtype=np.float16)

    @property
    def effective_hard_dup_threshold(self) -> float:
        if self.panel_provider is not None and self.panel_provider.is_synthetic:
            return self.config.synthetic_hard_dup_threshold
        return self.config.hard_dup_threshold

    @property
    def index_version(self) -> int:
        with self._lock:
            return self._version

    @property
    def cache_signature(self) -> str:
        cfg = self.config
        psig = self.panel_provider.panel_signature if self.panel_provider is not None else "none"
        return (
            f"v1|{psig}|d{cfg.fingerprint_dim}|s{cfg.anchor_seed}"
            f"|l0f{int(cfg.include_frequency_in_l0)}|l0m{int(cfg.strip_outer_monotonic_in_l0)}"
        )

    def _canonicalize(self, expr: str, frequency: str) -> L0Result:
        return canonicalize_expr(
            expr,
            frequency=frequency,
            include_frequency=self.config.include_frequency_in_l0,
            strip_outer_monotonic=self.config.strip_outer_monotonic_in_l0,
        )

    def _fingerprint(
        self, expr: str, precomputed: Sequence[float] | None
    ) -> tuple[list[float] | None, str]:
        try:
            vec = precomputed
            if vec is None and self.panel_provider is not None and self.projector is not None:
                vec = compute_factor_fingerprint(expr, self.panel_provider, self.projector)
            if vec is None:
                return None, "L1_FINGERPRINT_UNAVAILABLE"
            if len(vec) != self.config.fingerprint_dim:
                return None, "L1_FINGERPRINT_DIMENSION_MISMATCH"
            z = normalize_vector(vec)
            if z is None:
                return None, "L1_FINGERPRINT_DEGENERATE"
            return z, ""
        except Exception as exc:
            logger.debug("L1 fingerprint evaluation failed", exc_info=True)
            return None, f"L1_FINGERPRINT_FAILED: {type(exc).__name__}"

    def _matches(self, z: list[float], hard_threshold: float) -> list[tuple[str, float]]:
        matches: list[tuple[str, float]] = []
        threshold = min(hard_threshold, self.config.suspect_threshold)
        if self._matrix is not None:
            query = np.asarray(z, dtype=np.float32)
            with self._lock:
                n = len(self._factor_ids)
                if not n:
                    return matches
                scores = np.minimum(1.0, np.abs(self._matrix[:n].astype(np.float32) @ query))
                best = int(scores.argmax())
                if float(scores[best]) >= hard_threshold:
                    return [(self._factor_ids[best], float(scores[best]))]
                ids = self._factor_ids.copy()
            for i in np.flatnonzero(scores >= threshold):
                score = min(1.0, float(scores[i]))
                if score >= threshold:
                    matches.append((ids[i], score))
        else:
            with self._lock:
                ids = self._factor_ids.copy()
                vectors = self._vectors.copy()
            for factor_id, vec in zip(ids, vectors):
                score = min(1.0, abs(sumprod(vec, z)))
                if score >= threshold:
                    matches.append((factor_id, score))
        return matches

    def check_duplicate(
        self,
        formula_expr: str,
        *,
        frequency: str = "",
        candidate_meta: dict[str, Any] | None = None,
        precomputed_fingerprint: Sequence[float] | None = None,
    ) -> DedupDecision:
        cfg = self.config
        if not cfg.enabled:
            return DedupDecision(accepted=True, stage="DISABLED", reason="DEDUP_DISABLED")

        decision = DedupDecision(accepted=True, stage="PASS")
        if cfg.enable_l0:
            l0 = self._canonicalize(formula_expr, frequency)
            decision.ast_hash = l0.ast_hash
            decision.canonical_ast_expr = l0.canonical_ast_expr
            with self._lock:
                hit_id = self._ast_hash_to_id.get(l0.ast_hash)
            if hit_id is not None:
                return DedupDecision(
                    accepted=False, stage="L0", error_code="E_DUPLICATE_L0",
                    reason="L0_AST_HASH_MATCH", matched_factor_id=hit_id, similarity=1.0,
                    ast_hash=l0.ast_hash, canonical_ast_expr=l0.canonical_ast_expr,
                )

        if not cfg.enable_l1:
            return decision
        z, decision.reason = self._fingerprint(formula_expr, precomputed_fingerprint)
        if z is None:
            return decision
        decision.fingerprint = z
        hard_threshold = self.effective_hard_dup_threshold
        matches = self._matches(z, hard_threshold)
        if matches:
            best_id, best_score = max(matches, key=itemgetter(1))
            if best_score >= hard_threshold:
                decision.accepted = False
                decision.stage = "L1"
                decision.error_code = "E_DUPLICATE_L1"
                decision.reason = "L1_ABSOLUTE_SIMILARITY_MATCH"
                decision.matched_factor_id = best_id
                decision.similarity = best_score
                return decision
            decision.suspects = heapq.nlargest(cfg.top_k_verify, matches, key=itemgetter(1))

        if cfg.enable_l2:
            with self._lock:
                l2_res = self.l2_checker.check(z, config=cfg)
            decision.l2_result = l2_res
            if not l2_res.passed:
                decision.accepted = False
                decision.stage = "L2"
                decision.error_code = "E_DUPLICATE_L2"
                decision.reason = l2_res.reason
                return decision

        if cfg.enable_l3 and decision.suspects:
            l3_res = self.l3_verifier.verify(
                candidate_expr=formula_expr,
                candidate_meta=candidate_meta or {},
                suspects=decision.suspects,
                config=cfg,
            )
            decision.l3_result = l3_res
            if not l3_res.passed:
                decision.accepted = False
                decision.stage = "L3"
                decision.error_code = "E_DUPLICATE_L3"
                decision.reason = l3_res.reason
                decision.matched_factor_id = l3_res.matched_factor_id
        return decision

    def _index(
        self,
        factor_id: str,
        ast_hash: str,
        z: list[float] | None,
        residual: Sequence[float] | None = None,
    ) -> bool:
        with self._lock:
            if factor_id in self._indexed_ids:
                return False
            added_l0 = bool(ast_hash) and ast_hash not in self._ast_hash_to_id
            if added_l0:
                self._ast_hash_to_id[ast_hash] = factor_id
                self._version += 1
            if z is None:
                return added_l0
            if self.config.enable_l2:
                self.l2_checker.register(factor_id, z, residual=residual)
            n = len(self._factor_ids)
            if n >= self.config.max_factors:
                if not self._capacity_warned:
                    logger.warning("L1 index capacity reached (%d factors)", n)
                    self._capacity_warned = True
                if self.config.enable_l2:
                    self._indexed_ids.add(factor_id)
                return added_l0 or self.config.enable_l2
            if self._matrix is not None:
                self._matrix[n] = z
            else:
                self._vectors.append(array("f", z))
            self._factor_ids.append(factor_id)
            self._indexed_ids.add(factor_id)
            self._version += 1
            return True

    def register_factor(
        self,
        factor_id: str,
        formula_expr: str,
        *,
        frequency: str = "",
        decision: DedupDecision | None = None,
        ast_hash: str | None = None,
        fingerprint: Sequence[float] | None = None,
    ) -> None:
        cfg = self.config
        if not cfg.enabled or (decision is not None and not decision.accepted):
            return
        with self._lock:
            if factor_id in self._indexed_ids:
                return
        residual = None
        if decision is not None:
            ast_hash = ast_hash or decision.ast_hash
            if decision.l2_result is not None:
                residual = decision.l2_result.residual
            if fingerprint is None:
                fingerprint = decision.fingerprint
        if not cfg.enable_l0:
            ast_hash = ""
        elif not ast_hash:
            ast_hash = self._canonicalize(formula_expr, frequency).ast_hash
        z = None
        if cfg.enable_l1 and (fingerprint is not None or decision is None):
            z, _ = self._fingerprint(formula_expr, fingerprint)
        self._index(factor_id, ast_hash, z, residual)

    def _cached_fingerprint(self, record: dict[str, Any]) -> list[float] | None:
        blob = record.get("fingerprint_blob")
        if not blob or self.panel_provider is None:
            return None
        try:
            meta = record.get("dedup_meta_json")
            if not isinstance(meta, dict):
                meta = json.loads(meta)
            if not isinstance(meta, dict):
                return None
            if meta.get("panel_signature") != self.panel_provider.panel_signature:
                return None
            cached_sig = meta.get("cache_signature")
            if cached_sig and cached_sig != self.cache_signature:
                return None
            if len(blob) != 4 * self.config.fingerprint_dim:
                return None
            return normalize_vector(unpack_fingerprint(blob))
        except (ValueError, TypeError, struct.error):
            return None

    def load_from_store(self, store: Any) -> int:
        cfg = self.config
        if not cfg.enabled:
            return 0
        reader = getattr(store, "list_factor_dedup_records", None)
        if not callable(reader):
            reader = store.list_all_factors
        loaded = 0
        for row in reader():
            record = dict(row)
            factor_id = record.get("factor_id")
            if not factor_id:
                continue
            with self._lock:
                if factor_id in self._indexed_ids:
                    continue
            expr = record.get("formula_expr") or ""
            ast_hash = ""
            if cfg.enable_l0:
                ast_hash = record.get("ast_hash") or ""
                if not ast_hash and expr:
                    try:
                        ast_hash = self._canonicalize(expr, record.get("frequency") or "").ast_hash
                    except (ValueError, RecursionError):
                        logger.warning("Cannot canonicalize stored factor %s", factor_id)
            z = None
            if cfg.enable_l1:
                z = self._cached_fingerprint(record)
                if z is None and expr:
                    z, _ = self._fingerprint(expr, None)
            if self._index(factor_id, ast_hash, z):
                loaded += 1
        if loaded > 0 and cfg.enable_l2:
            with self._lock:
                if self._matrix is not None:
                    vecs = [self._matrix[i].astype(np.float32).tolist() for i in range(len(self._factor_ids))]
                else:
                    vecs = [list(v) for v in self._vectors]
                if vecs:
                    self.l2_checker.rebuild_basis(vecs)
        return loaded

    def stats(self) -> dict[str, Any]:
        cfg = self.config
        panel = self.panel_provider
        with self._lock:
            indexed_l0 = len(self._ast_hash_to_id)
            indexed_l1 = len(self._factor_ids)
        return {
            "enabled": cfg.enabled,
            "enable_l0": cfg.enable_l0,
            "enable_l1": cfg.enable_l1,
            "enable_l2": cfg.enable_l2,
            "enable_l3": cfg.enable_l3,
            "indexed_l0": indexed_l0,
            "indexed_l1": indexed_l1,
            "fingerprint_dim": cfg.fingerprint_dim,
            "panel_signature": panel.panel_signature if panel is not None else "",
            "cache_signature": self.cache_signature,
            "is_synthetic_panel": panel.is_synthetic if panel is not None else False,
            "effective_hard_dup_threshold": self.effective_hard_dup_threshold,
            "index_version": self.index_version,
            "numpy_backend": np is not None,
        }
