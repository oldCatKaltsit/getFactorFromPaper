"""Bounded local OCR. Keep the image transcription separate from native evidence."""
import json
import logging
import os
import threading
from contextlib import suppress
from pathlib import Path

from . import PACKAGE_ROOT

PDF_LOCK = threading.RLock()
LOG = logging.getLogger(__name__)


def _recognize(fitz, pix, tessdata):
    if pix.alpha:
        pix = fitz.Pixmap(pix, 0)
    if pix.n != 3:
        pix = fitz.Pixmap(fitz.csRGB, pix)
    blob = pix.pdfocr_tobytes(language="eng", tessdata=tessdata)
    with fitz.open("pdf", blob) as result:
        return result.get_page_text(0).strip()


def _clips(fitz, page, scanned):
    if scanned:
        yield page.rect, None
        return
    for im in page.get_image_info(xrefs=True):
        rect = page.rect & (fitz.Rect(im["bbox"]) * page.rotation_matrix)
        if rect.width >= 65 and rect.height >= 8 and im["width"] >= 180:
            yield rect, im


def _ocr(raw, pages, tessdata):
    import pymupdf as fitz
    with suppress(Exception):
        fitz.TOOLS.mupdf_display_errors(False)
        fitz.TOOLS.mupdf_display_warnings(False)
    results = {}
    remaining = 12
    complete = True
    with fitz.open("pdf", raw) as pdf:
        for i, text in enumerate(pages[:60]):
            if not remaining:
                break
            page = pdf[i]
            try:
                for rect, im in _clips(fitz, page, len(text.strip()) < 40):
                    if not remaining:
                        break
                    remaining -= 1
                    if im and im["xref"] and im["width"] * im["height"] <= 6_000_000:
                        pix = fitz.Pixmap(pdf, im["xref"])
                    else:
                        scale = min(3, 2400 / max(rect.width, rect.height))
                        pix = page.get_pixmap(matrix=fitz.Matrix(scale, scale), clip=rect)
                    value = _recognize(fitz, pix, tessdata)
                    if value:
                        results[i+1] = (results.get(i+1, "") + "\n" + value).strip()[:4000]
            except Exception as exc:
                LOG.warning("OCR skipped p%d (%s)", i+1, type(exc).__name__)
                # Leave partial results uncached so a later retry can recover.
                complete = False
    return results, complete


def read_images(raw, pages, sha, cache_dir):
    folder = Path(os.getenv("TESSDATA_PREFIX") or PACKAGE_ROOT / "runs/tessdata")
    lang = folder / "eng.traineddata"
    if not lang.is_file():
        return {}
    cache = cache_dir / f"{sha}.ocr-v1-{lang.stat().st_size}.json" if cache_dir else None
    with PDF_LOCK:
        if cache and cache.exists():
            try:
                return {int(k): v for k, v in json.loads(cache.read_text("utf8")).items()
                        if isinstance(v, str) and 1 <= int(k) <= len(pages)}
            except (ValueError, AttributeError, OSError):
                pass
        try:
            # Some Windows builds of Tesseract cannot open a non-ASCII absolute path.
            location = str(folder.resolve())
            if not location.isascii():
                location = os.path.relpath(folder)
            results, complete = _ocr(raw, pages, location)
            if cache and complete:
                cache.write_text(json.dumps(results, ensure_ascii=False), encoding="utf8")
            return results
        except Exception as exc:
            LOG.warning("Image OCR unavailable (%s)", type(exc).__name__)
            return {}
