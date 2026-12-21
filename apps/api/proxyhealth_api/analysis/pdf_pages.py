"""PDF pages in memory with pypdfium2 (D-21; API_CONTRACT §3.5 ``page_thumbnails``).

Rasterises pages to PNG bytes held in memory so the client can draw crops from
``original_text[].blocks[].bbox``; nothing is written to disk and no path is ever opened.

pypdfium2 says "PDFium is inherently not thread-safe", yet PDF work runs in the thread pool for
several requests at once (``pipeline.offload``, ``openai_compat`` via ``asyncio.to_thread``,
``uploads.pdf_page_count``). Every pdfium call in the API therefore holds ``PDFIUM_LOCK``
(re-entrant: a caller may already hold it), so concurrent PDF requests never call into pdfium at
the same time (CL-104). ``rasterize`` takes it per page, around pdfium's render and the copy out of
its bitmap only; the PNG encoding (most of a page's cost) runs outside it, so another request's
page count or one-page render waits for one page, not for a whole document.
"""

from __future__ import annotations

import base64
import io
import threading
from collections.abc import Sequence

import pypdfium2 as pdfium
from PIL import Image

from proxyhealth_api.contracts.analysis import PageThumbnail
from proxyhealth_api.contracts.enums import ErrorCode
from proxyhealth_api.errors import ApiError

THUMBNAIL_LONGEST_EDGE = 1200
POINTS_PER_INCH = 72.0
PDFIUM_LOCK = threading.RLock()
"""Held around every pdfium call in the process (module docstring)."""


def _open(data: bytes) -> pdfium.PdfDocument:
    try:
        return pdfium.PdfDocument(data)
    except Exception as exc:
        raise ApiError(ErrorCode.invalid_request, 400, "The PDF could not be opened.") from exc


def page_count(data: bytes) -> int:
    """Number of pages in the PDF bytes (``400 invalid_request`` when unreadable)."""
    with PDFIUM_LOCK:
        doc = _open(data)
        try:
            return len(doc)
        finally:
            doc.close()


def page_sizes(data: bytes, *, longest_edge: int = THUMBNAIL_LONGEST_EDGE) -> list[tuple[int, int]]:
    """``(width, height)`` in pixels of every page **as the thumbnails would be rendered**.

    These are the ``PageText.width/height`` values that make ``bbox`` crops line up with the
    thumbnails ``rasterize`` produces at the same ``longest_edge``.
    """
    with PDFIUM_LOCK:
        doc = _open(data)
        try:
            sizes: list[tuple[int, int]] = []
            for index in range(len(doc)):
                w_pt, h_pt = doc.get_page_size(index)
                scale = _scale_for(w_pt, h_pt, longest_edge)
                sizes.append((max(1, round(w_pt * scale)), max(1, round(h_pt * scale))))
            return sizes
        finally:
            doc.close()


def _scale_for(w_pt: float, h_pt: float, longest_edge: int) -> float:
    longest = max(w_pt, h_pt, 1.0)
    return longest_edge / longest


def rasterize(
    data: bytes,
    *,
    pages: Sequence[int] | None = None,
    longest_edge: int = THUMBNAIL_LONGEST_EDGE,
    max_pages: int = 60,
) -> list[PageThumbnail]:
    """Render pages (1-based; default all, capped at ``max_pages``) to PNG thumbnails in memory.

    The longest edge is ``longest_edge`` px (≤ 1200 per API_CONTRACT §3.5). Returned
    ``PageThumbnail`` objects carry standard base64 PNG bytes plus pixel size. ``PDFIUM_LOCK`` is
    held per page, not for the whole document (module docstring).
    """
    with PDFIUM_LOCK:
        doc = _open(data)
        try:
            total = len(doc)
        except BaseException:
            doc.close()
            raise
    try:
        wanted = list(pages) if pages is not None else list(range(1, total + 1))
        out: list[PageThumbnail] = []
        for number in wanted[:max_pages]:
            if number < 1 or number > total:
                continue
            image = _render(doc, number - 1, longest_edge)
            buf = io.BytesIO()
            image.save(buf, format="PNG")  # outside the lock: pure Pillow
            out.append(
                PageThumbnail(
                    page=number,
                    mime_type="image/png",
                    data_base64=base64.b64encode(buf.getvalue()).decode("ascii"),
                    width=image.width,
                    height=image.height,
                )
            )
        return out
    finally:
        with PDFIUM_LOCK:
            doc.close()


def _render(doc: pdfium.PdfDocument, index: int, longest_edge: int) -> Image.Image:
    """One page as a Pillow image that owns its pixels (pdfium's page and bitmap are closed before
    the lock is released, so nothing pdfium-owned outlives it)."""
    with PDFIUM_LOCK:
        page = doc[index]
        try:
            w_pt, h_pt = page.get_size()
            bitmap = page.render(scale=_scale_for(w_pt, h_pt, longest_edge))
            try:
                image: Image.Image = bitmap.to_pil()  # may share the bitmap's buffer (RGBA, L)
                return image.copy() if image.mode in ("RGB", "RGBA", "L") else image.convert("RGB")
            finally:
                bitmap.close()
        finally:
            page.close()


def render_page_png(data: bytes, page: int, *, longest_edge: int = THUMBNAIL_LONGEST_EDGE) -> bytes:
    """One page as raw PNG bytes (used to build image ``Part``s or to mask a PDF page)."""
    thumbs = rasterize(data, pages=[page], longest_edge=longest_edge, max_pages=1)
    if not thumbs:
        raise ApiError(ErrorCode.invalid_request, 400, f"The PDF has no page {page}.")
    return base64.b64decode(thumbs[0].data_base64)


__all__ = [
    "PDFIUM_LOCK",
    "THUMBNAIL_LONGEST_EDGE",
    "page_count",
    "page_sizes",
    "rasterize",
    "render_page_png",
]
