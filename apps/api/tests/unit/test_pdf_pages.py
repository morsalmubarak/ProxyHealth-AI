"""WP2 — ``analysis/pdf_pages.py``: page counts, thumbnail rasterisation, all in memory."""

from __future__ import annotations

import base64
import builtins
import io
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from typing import Any

import pypdfium2 as pdfium
import pytest
from PIL import Image

from proxyhealth_api.analysis import pdf_pages
from proxyhealth_api.errors import ApiError
from tests.unit._fixtures_wp2 import pdf_bytes

_real_open = builtins.open


@pytest.fixture(autouse=True)
def forbid_disk_writes(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    def guarded(file: Any, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        if any(flag in mode for flag in "wax+"):
            raise AssertionError(f"disk write attempted: open({file!r}, {mode!r})")
        return _real_open(file, mode, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", guarded)
    yield


def test_page_count() -> None:
    assert pdf_pages.page_count(pdf_bytes(pages=4)) == 4
    with pytest.raises(ApiError) as exc:
        pdf_pages.page_count(b"%PDF-1.4 nope")
    assert exc.value.status == 400


def test_rasterize_all_pages_as_png_with_longest_edge() -> None:
    thumbs = pdf_pages.rasterize(pdf_bytes(pages=2, size=(200, 300)), longest_edge=600)
    assert [t.page for t in thumbs] == [1, 2]
    for t in thumbs:
        assert t.mime_type == "image/png"
        raw = base64.b64decode(t.data_base64)
        assert raw.startswith(b"\x89PNG")
        im = Image.open(io.BytesIO(raw))
        assert (im.width, im.height) == (t.width, t.height)
        assert max(t.width, t.height) == 600
        assert t.width == 400 and t.height == 600


def test_rasterize_respects_page_selection_and_cap() -> None:
    data = pdf_bytes(pages=3)
    thumbs = pdf_pages.rasterize(data, pages=[3, 1, 9], longest_edge=100)
    assert [t.page for t in thumbs] == [3, 1]
    assert len(pdf_pages.rasterize(data, longest_edge=100, max_pages=2)) == 2


def test_page_sizes_match_thumbnails() -> None:
    data = pdf_bytes(pages=2, size=(200, 300))
    sizes = pdf_pages.page_sizes(data, longest_edge=600)
    thumbs = pdf_pages.rasterize(data, longest_edge=600)
    assert sizes == [(t.width, t.height) for t in thumbs] == [(400, 600), (400, 600)]


def test_render_page_png() -> None:
    png = pdf_pages.render_page_png(pdf_bytes(pages=1), 1, longest_edge=120)
    assert png.startswith(b"\x89PNG")
    with pytest.raises(ApiError):
        pdf_pages.render_page_png(pdf_bytes(pages=1), 2)


# ------------------------------------------------ pdfium is not thread-safe (CL-104)


class _Probe:
    """Wraps pdfium documents, pages and bitmaps and records how many threads are inside a pdfium
    call at once; each call sleeps a little to widen the window two unlocked threads overlap in."""

    def __init__(self, real_open: Any) -> None:
        self.real_open = real_open
        self.active = 0
        self.peak = 0
        self.calls = 0
        self.lock = threading.Lock()

    @contextmanager
    def inside(self) -> Iterator[None]:
        with self.lock:
            self.active += 1
            self.calls += 1
            self.peak = max(self.peak, self.active)
        try:
            time.sleep(0.002)
            yield
        finally:
            with self.lock:
                self.active -= 1

    def wrap(self, value: Any) -> Any:
        if isinstance(value, pdfium.PdfPage | pdfium.PdfBitmap):
            return _Proxy(value, self)
        return value

    def __call__(self, data: Any) -> Any:  # stands in for ``pdfium.PdfDocument``
        with self.inside():
            return _Proxy(self.real_open(data), self)


class _Proxy:
    def __init__(self, target: Any, probe: _Probe) -> None:
        self._target = target
        self._probe = probe

    def __getattr__(self, name: str) -> Any:
        attr = getattr(self._target, name)
        if not callable(attr):
            return attr
        probe = self._probe

        def call(*args: Any, **kwargs: Any) -> Any:
            with probe.inside():
                return probe.wrap(attr(*args, **kwargs))

        return call

    def __len__(self) -> int:
        with self._probe.inside():
            return len(self._target)

    def __getitem__(self, index: int) -> Any:
        with self._probe.inside():
            return self._probe.wrap(self._target[index])


def test_concurrent_pdf_calls_never_overlap_in_pdfium(monkeypatch: pytest.MonkeyPatch) -> None:
    from proxyhealth_api.analysis import uploads

    probe = _Probe(pdfium.PdfDocument)
    monkeypatch.setattr(pdfium, "PdfDocument", probe)  # the module pdf_pages and uploads use
    data = pdf_bytes(pages=2)
    jobs = [
        lambda: pdf_pages.rasterize(data, longest_edge=200),
        lambda: pdf_pages.page_sizes(data),
        lambda: pdf_pages.page_count(data),
        lambda: pdf_pages.render_page_png(data, 1, longest_edge=200),
        lambda: uploads.pdf_page_count(data),
    ] * 3
    with ThreadPoolExecutor(max_workers=6) as pool:
        results = [f.result() for f in [pool.submit(job) for job in jobs]]
    assert len(results) == len(jobs)
    assert probe.calls > len(jobs)  # every document, page and bitmap call went through the probe
    assert probe.peak == 1, "two threads were inside pdfium at the same time"
    assert probe.active == 0
    rendered = [r for r in results[0::5] if isinstance(r, list)]
    assert [len(t) for t in rendered] == [2, 2, 2]  # rasterize still renders every page


def test_png_encoding_runs_outside_the_lock(monkeypatch: pytest.MonkeyPatch) -> None:
    # Review finding 5: a long document's rasterize must not hold every other request's page count
    # (and the image slot it sits in) for the whole document.
    encoding = threading.Event()
    lock_free_while_encoding: list[bool] = []
    real_save = Image.Image.save

    def slow_save(self: Image.Image, fp: Any, *args: Any, **kwargs: Any) -> None:
        def probe() -> None:
            got = pdf_pages.PDFIUM_LOCK.acquire(blocking=False)
            if got:
                pdf_pages.PDFIUM_LOCK.release()
            lock_free_while_encoding.append(got)

        checker = threading.Thread(target=probe)
        checker.start()
        checker.join()
        encoding.set()
        time.sleep(0.3)
        real_save(self, fp, *args, **kwargs)

    data, other = pdf_bytes(pages=3), pdf_bytes(pages=1)
    monkeypatch.setattr(Image.Image, "save", slow_save)
    with ThreadPoolExecutor(max_workers=1) as pool:
        job = pool.submit(pdf_pages.rasterize, data, longest_edge=200)
        assert encoding.wait(5)
        t0 = time.monotonic()
        assert pdf_pages.page_count(other) == 1
        waited = time.monotonic() - t0
        thumbs = job.result()
    assert waited < 0.2, f"page_count waited {waited:.2f} s behind another document's PNG encoding"
    assert lock_free_while_encoding and all(lock_free_while_encoding)
    assert [t.page for t in thumbs] == [1, 2, 3]


def test_the_lock_is_reentrant_for_render_page_png() -> None:
    with pdf_pages.PDFIUM_LOCK:  # a caller already holding it (render_page_png → rasterize)
        assert pdf_pages.render_page_png(pdf_bytes(pages=1), 1, longest_edge=100)
