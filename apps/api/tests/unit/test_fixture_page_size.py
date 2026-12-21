"""``Fixture.page_size`` (CL-104): the PNG header size equals the fully decoded, EXIF-oriented
size ``redaction.image_size`` gives, for every page of every bundled sample, so the pipeline can
skip the decode (≈ 10 ms per sample page) without moving a single crop."""

import io

import pytest
from PIL import Image

from proxyhealth_api.analysis import redaction
from proxyhealth_api.demo.fixtures import FixtureStore
from proxyhealth_api.settings import DATA_DIR

STORE = FixtureStore.load(DATA_DIR / "fixtures")
PAGES = [(f.id, n) for f in STORE.all() for n in range(1, f.manifest.pages + 1)]
EXIF_ORIENTATION = 0x0112


def test_every_fixture_is_covered() -> None:
    assert len(STORE) >= 18 and len(PAGES) >= len(STORE)


@pytest.mark.parametrize(("fixture_id", "page"), PAGES)
def test_header_size_equals_the_decoded_size(fixture_id: str, page: int) -> None:
    fixture = STORE.get(fixture_id)
    assert fixture is not None
    assert fixture.page_size(page) == redaction.image_size(fixture.page_png(page))


@pytest.mark.parametrize(("fixture_id", "page"), PAGES)
def test_no_fixture_page_carries_an_exif_orientation(fixture_id: str, page: int) -> None:
    fixture = STORE.get(fixture_id)
    assert fixture is not None
    with Image.open(io.BytesIO(fixture.page_png(page))) as image:
        assert image.getexif().get(EXIF_ORIENTATION) in (None, 1)


def test_page_size_is_cached_and_rejects_missing_pages() -> None:
    fixture = STORE.get("medicaid_address_confirmation")
    assert fixture is not None
    first = fixture.page_size(1)
    assert fixture.page_size(1) is first
    with pytest.raises(KeyError):
        fixture.page_size(fixture.manifest.pages + 1)
