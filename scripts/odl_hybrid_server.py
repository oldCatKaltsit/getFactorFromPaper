#!/usr/bin/env python3
"""Persistent OpenDataLoader-PDF Hybrid server launcher with FP32 formula support.

Setting ``FORMULA_FP32=1`` switches Docling's CodeFormulaV2 model from BF16 to
FP32 so CPUs without native AVX512-BF16 / AMX-BF16 avoid slow BF16 emulation.
"""
from __future__ import annotations

import os
import threading
import time
from typing import Any


def _configure_formula_dtype() -> None:
    if os.environ.get("FORMULA_FP32", "1") == "1":
        from docling.datamodel.pipeline_options import PdfPipelineOptions

        options = PdfPipelineOptions.model_fields["code_formula_options"].default
        engine = options.model_spec.engine_overrides["transformers"]
        engine.torch_dtype = "float32"
        engine.extra_config["torch_dtype"] = "float32"


def install_stuck_watchdog(
    *,
    timeout_sec: float | None = None,
    converter_cls: Any = None,
    exit_fn=os._exit,
    poll_interval: float | None = None,
) -> threading.Event | None:
    """Wrap ``converter_cls.convert`` and force-exit if a C++/PyTorch call hangs."""
    raw = os.environ.get("ODL_STUCK_TIMEOUT_SEC", "240") if timeout_sec is None else str(timeout_sec)
    try:
        limit = float(raw)
    except ValueError:
        limit = 240.0
    if limit <= 0:
        return None
    if converter_cls is None:
        from docling.document_converter import DocumentConverter

        converter_cls = DocumentConverter

    lock = threading.Lock()
    active: dict[int, tuple[float, str]] = {}
    seq = 0
    orig_convert = converter_cls.convert

    def _guarded_convert(self, source, *args, **kwargs):
        nonlocal seq
        with lock:
            seq += 1
            token = seq
            active[token] = (time.monotonic(), str(source)[:120])
        try:
            return orig_convert(self, source, *args, **kwargs)
        finally:
            with lock:
                active.pop(token, None)

    converter_cls.convert = _guarded_convert
    stop_event = threading.Event()
    interval = max(0.01, min(5.0, limit / 4.0)) if poll_interval is None else max(0.005, poll_interval)

    def _monitor() -> None:
        while not stop_event.wait(interval):
            now = time.monotonic()
            stuck: tuple[float, str] | None = None
            with lock:
                for started, label in active.values():
                    elapsed = now - started
                    if elapsed > limit:
                        stuck = (elapsed, label)
                        break
            if stuck is not None:
                elapsed, label = stuck
                print(
                    f"[WATCHDOG] Docling conversion stuck {elapsed:.1f}s > {limit:.1f}s "
                    f"(source={label}); exiting (137) for systemd recovery.",
                    flush=True,
                )
                exit_fn(137)
                return

    thread = threading.Thread(target=_monitor, name="odl-stuck-watchdog", daemon=True)
    thread.start()
    return stop_event


if __name__ == "__main__":
    import torch
    from opendataloader_pdf.hybrid_server import main

    _configure_formula_dtype()
    install_stuck_watchdog()
    print(
        "ODL Hybrid Server starting:",
        f"torch={torch.__version__}",
        f"cuda={torch.cuda.is_available()}",
        f"FORMULA_FP32={os.environ.get('FORMULA_FP32', '1')}",
        f"ODL_STUCK_TIMEOUT_SEC={os.environ.get('ODL_STUCK_TIMEOUT_SEC', '240')}",
        flush=True,
    )
    main()
