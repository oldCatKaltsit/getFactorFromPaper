#!/usr/bin/env python3
"""Persistent OpenDataLoader-PDF Hybrid server launcher with FP32 formula support.

Setting ``FORMULA_FP32=1`` switches Docling's CodeFormulaV2 model from BF16 to
FP32 so CPUs without native AVX512-BF16 / AMX-BF16 avoid slow BF16 emulation.
"""
from __future__ import annotations

import os
import torch
from docling.datamodel.pipeline_options import PdfPipelineOptions
from opendataloader_pdf.hybrid_server import main


def _configure_formula_dtype() -> None:
    if os.environ.get("FORMULA_FP32", "1") == "1":
        options = PdfPipelineOptions.model_fields["code_formula_options"].default
        engine = options.model_spec.engine_overrides["transformers"]
        engine.torch_dtype = "float32"
        engine.extra_config["torch_dtype"] = "float32"


if __name__ == "__main__":
    _configure_formula_dtype()
    print(
        "ODL Hybrid Server starting:",
        f"torch={torch.__version__}",
        f"cuda={torch.cuda.is_available()}",
        f"FORMULA_FP32={os.environ.get('FORMULA_FP32', '1')}",
        flush=True,
    )
    main()
