"""``FixtureStore`` (BUILD_PLAN §4.1; ARCHITECTURE §2 ``demo/``; D-29).

Loads ``data/fixtures/<id>/manifest.yaml`` for every sample paper at boot. Everything else — page
PNGs, ``transcript.txt``, ``out.<lang>.json``, ``clerk.<lang>.json`` — is read from disk on first
use and cached in memory. Fixture files are committed, synthetic and watermarked SAMPLE; nothing
user-supplied is ever read or written here (ARCHITECTURE §7).

``out(lang)`` returns the recorded model output with the ``_meta`` object removed (AI_PROMPTS
§10.2); ``match_dhash`` compares an uploaded page against the precomputed page hashes of every
fixture (or of one ``kind`` when given) and returns the nearest one within ``max_hamming``
(ties → manifest order), so a photographed printed SAMPLE sheet resolves to its fixture in
zero-key mode. ``clerk_translation(lang, english)`` returns the recorded ``clerk_translate`` answer
(``clerk.<lang>.json``, AI_PROMPTS §5.5.4) whose English card is exactly ``english``, so the mock
shows a recorded sample's card in its recorded language instead of the ``⟦tag⟧`` pseudo text.
"""

from __future__ import annotations

import io
import json
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Literal

import yaml
from PIL import Image
from pydantic import BaseModel, ValidationError

from proxyhealth_api.contracts.demo import DemoFixture
from proxyhealth_api.contracts.model_out import AnalysisModelOut, TroubleshootModelOut
from proxyhealth_api.demo.phash import HashError, dhash, hamming, hex_to_hash

FixtureKind = Literal["document", "screenshot"]
FixtureOut = AnalysisModelOut | TroubleshootModelOut

# The fixture everything falls back to when a caller needs "some" sample (hour-one behaviour).
DEFAULT_FIXTURE_ID = "medicaid_address_confirmation"
# The footers ``scripts/make_fixtures.py`` prints at the bottom of every sample page and every
# sample screenshot (D-29). A model transcribes them with the page or screen, but they are no part
# of what they mark: the analysis and troubleshoot pipelines drop red flags (and the analysis plan
# steps) that rest on them and never score them as a scam sign (``analysis/classify.py``,
# ``analysis/troubleshoot_pipeline.py``; DOCUMENT_TAXONOMY §6.3).
SAMPLE_FOOTER = "SAMPLE — synthetic document made for demonstration. Not a real letter."
SAMPLE_SCREEN_FOOTER = "SAMPLE — synthetic screen made for demonstration. Not a real website."
SAMPLE_FOOTERS = (SAMPLE_FOOTER, SAMPLE_SCREEN_FOOTER)
SAMPLE_BANNER_RATIO = 0.9


def banner_words(text: str) -> str:
    """``text`` as case-folded words (NFKC; punctuation and dashes dropped) for banner matching."""
    folded = unicodedata.normalize("NFKC", text).casefold()
    return " ".join(re.sub(r"[^\w]+", " ", folded).split())


_FOOTER_WORDS = tuple(banner_words(footer) for footer in SAMPLE_FOOTERS)


def is_sample_banner(text: str | None) -> bool:
    """``text`` is the SAMPLE footer of a demo paper or demo screenshot, a piece of one ("Not a
    real letter.", "Not a real website.") or the bare SAMPLE watermark — nothing else is printed
    in it. Such a text asks for nothing, so a red flag quoting it is no sign of a fake or scam
    paper or screen (``analysis/classify.py``, ``analysis/scam.py``,
    ``analysis/troubleshoot_pipeline.py``)."""
    words = banner_words(text or "")
    if not words:
        return False
    if words == "sample" or (
        len(words.split()) >= 3 and any(f" {words} " in f" {f} " for f in _FOOTER_WORDS)
    ):
        return True
    # A whole footer with a transcription slip ("demonstation") still counts.
    return any(
        SequenceMatcher(None, words, footer, autojunk=False).ratio() >= SAMPLE_BANNER_RATIO
        for footer in _FOOTER_WORDS
    )


class FixtureError(Exception):
    """A fixture folder is malformed (bad manifest, unreadable output). Boot fails loudly."""


@dataclass(frozen=True)
class ClerkCard:
    """A recorded ``clerk_translate`` answer: the English clerk card and its translation."""

    english: str
    translated: str


def squash(text: str) -> str:
    """Whitespace-normalised text (the clerk-card match key)."""
    return " ".join(text.split())


@dataclass
class Fixture:
    """One sample paper or screenshot on disk."""

    manifest: DemoFixture
    dir: Path
    dhash: int
    page_dhashes: list[int]
    today: date
    expected: dict[str, Any] = field(default_factory=dict)
    recorded_on: str | None = None
    _pngs: dict[int, bytes] = field(default_factory=dict, repr=False)
    _sizes: dict[int, tuple[int, int]] = field(default_factory=dict, repr=False)
    _outs: dict[str, FixtureOut | None] = field(default_factory=dict, repr=False)
    _metas: dict[str, dict[str, Any]] = field(default_factory=dict, repr=False)
    _clerk: dict[str, ClerkCard | None] = field(default_factory=dict, repr=False)
    _transcript: str | None = field(default=None, repr=False)

    @property
    def id(self) -> str:
        return self.manifest.id

    @property
    def kind(self) -> FixtureKind:
        return self.manifest.kind

    @property
    def languages(self) -> list[str]:
        return list(self.manifest.available_target_languages)

    def page_png(self, n: int) -> bytes:
        """PNG bytes of page ``n`` (1-based); ``KeyError`` for a page that does not exist."""
        if not 1 <= n <= self.manifest.pages:
            raise KeyError(n)
        cached = self._pngs.get(n)
        if cached is None:
            path = self.dir / f"page-{n}.png"
            if not path.is_file():
                raise KeyError(n)
            cached = path.read_bytes()
            self._pngs[n] = cached
        return cached

    def page_size(self, n: int) -> tuple[int, int]:
        """``(width, height)`` of page ``n`` from the PNG header only (no pixel decode; CL-104).

        Equal to ``redaction.image_size`` for every fixture page: the generated PNGs carry no
        EXIF orientation (``tests/unit/test_fixture_page_size.py``)."""
        cached = self._sizes.get(n)
        if cached is None:
            with Image.open(io.BytesIO(self.page_png(n))) as image:
                cached = (image.width, image.height)
            self._sizes[n] = cached
        return cached

    @property
    def transcript(self) -> str:
        if self._transcript is None:
            path = self.dir / "transcript.txt"
            self._transcript = path.read_text("utf-8") if path.is_file() else ""
        return self._transcript

    def _load(self, lang: str) -> None:
        path = self.dir / f"out.{lang}.json"
        if not path.is_file():
            self._outs[lang] = None
            return
        try:
            raw: dict[str, Any] = json.loads(path.read_text("utf-8"))
        except ValueError as exc:
            raise FixtureError(f"{path}: not valid JSON ({exc})") from exc
        meta = raw.pop("_meta", None)
        self._metas[lang] = dict(meta) if isinstance(meta, dict) else {}
        schema: type[BaseModel] = (
            TroubleshootModelOut if self.kind == "screenshot" else AnalysisModelOut
        )
        try:
            parsed = schema.model_validate(raw)
        except ValidationError as exc:
            raise FixtureError(f"{path}: {exc.error_count()} validation error(s)") from exc
        assert isinstance(parsed, AnalysisModelOut | TroubleshootModelOut)
        self._outs[lang] = parsed

    def out(self, lang: str) -> FixtureOut | None:
        """The recorded output for exactly ``lang`` (``None`` when not recorded).

        Only the manifest's ``available_target_languages`` are ever loaded or cached, so an
        arbitrary (pattern-valid) request tag cannot grow the per-fixture cache.
        """
        if lang not in self.manifest.available_target_languages:
            return None
        if lang not in self._outs:
            self._load(lang)
        return self._outs.get(lang)

    def analysis_out(self, lang: str) -> AnalysisModelOut | None:
        out = self.out(lang)
        return out if isinstance(out, AnalysisModelOut) else None

    def troubleshoot_out(self, lang: str) -> TroubleshootModelOut | None:
        out = self.out(lang)
        return out if isinstance(out, TroubleshootModelOut) else None

    def clerk_card(self, lang: str) -> ClerkCard | None:
        """The recorded clerk-card translation for exactly ``lang`` (``None`` when not recorded).

        Like ``out``, only the manifest's recorded languages are ever read or cached.
        """
        if self.kind != "document" or lang not in self.manifest.available_target_languages:
            return None
        if lang not in self._clerk:
            path = self.dir / f"clerk.{lang}.json"
            card: ClerkCard | None = None
            if path.is_file():
                try:
                    raw = json.loads(path.read_text("utf-8"))
                except ValueError as exc:
                    raise FixtureError(f"{path}: not valid JSON ({exc})") from exc
                english = raw.get("english") if isinstance(raw, dict) else None
                translated = raw.get("translated") if isinstance(raw, dict) else None
                if not (isinstance(english, str) and english.strip()) or not (
                    isinstance(translated, str) and translated.strip()
                ):
                    raise FixtureError(f"{path}: needs non-empty 'english' and 'translated'")
                card = ClerkCard(english=english.strip(), translated=translated.strip())
            self._clerk[lang] = card
        return self._clerk[lang]

    def meta(self, lang: str) -> dict[str, Any]:
        """The ``_meta`` object of ``out.<lang>.json`` (empty when absent)."""
        self.out(lang)
        return dict(self._metas.get(lang, {}))

    def distance(self, value: int) -> int:
        """Smallest Hamming distance between ``value`` and any page of this fixture."""
        return min(hamming(value, h) for h in (self.page_dhashes or [self.dhash]))


def _manifest(path: Path) -> Fixture:
    try:
        raw = yaml.safe_load(path.read_text("utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise FixtureError(f"{path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise FixtureError(f"{path}: manifest must be a mapping")
    try:
        manifest = DemoFixture.model_validate(
            {k: raw[k] for k in DemoFixture.model_fields if k in raw}
        )
        page_hashes = [hex_to_hash(str(h)) for h in raw.get("page_dhashes") or [raw["dhash"]]]
        today = date.fromisoformat(str(raw["today"]))
        main_hash = hex_to_hash(str(raw["dhash"]))
    except (KeyError, ValueError, ValidationError) as exc:
        raise FixtureError(f"{path}: {exc}") from exc
    if manifest.id != path.parent.name:
        raise FixtureError(f"{path}: id {manifest.id!r} does not match its folder")
    expected = raw.get("expected") or {}
    return Fixture(
        manifest=manifest,
        dir=path.parent,
        dhash=main_hash,
        page_dhashes=page_hashes,
        today=today,
        expected=dict(expected) if isinstance(expected, dict) else {},
        recorded_on=str(raw["recorded_on"]) if raw.get("recorded_on") else None,
    )


class FixtureStore:
    """All sample papers, in id order (the sample picker's order)."""

    def __init__(self, fixtures: list[Fixture]) -> None:
        self._by_id = {f.manifest.id: f for f in fixtures}

    @classmethod
    def load(cls, dir: Path) -> FixtureStore:  # noqa: A002 - name fixed by BUILD_PLAN §4.1
        """Read every ``dir/*/manifest.yaml``; a missing directory gives an empty store."""
        if not dir.is_dir():
            return cls([])
        return cls([_manifest(p) for p in sorted(dir.glob("*/manifest.yaml"))])

    def __len__(self) -> int:
        return len(self._by_id)

    def ids(self) -> list[str]:
        return list(self._by_id)

    def all(self) -> list[Fixture]:
        return list(self._by_id.values())

    def list(self) -> list[DemoFixture]:
        return [f.manifest for f in self._by_id.values()]

    def get(self, id: str) -> Fixture | None:  # noqa: A002 - name fixed by BUILD_PLAN §4.1
        return self._by_id.get(id)

    def default(self) -> Fixture | None:
        return self._by_id.get(DEFAULT_FIXTURE_ID) or next(iter(self._by_id.values()), None)

    def clerk_translation(self, lang: str, english: str) -> str | None:
        """The recorded translation of exactly this English clerk card in ``lang`` (whitespace
        aside), from any document fixture that recorded ``lang``; ``None`` when there is none."""
        wanted = squash(english)
        if not wanted:
            return None
        for fixture in self._by_id.values():
            card = fixture.clerk_card(lang)
            if card is not None and squash(card.english) == wanted:
                return card.translated
        return None

    def match_dhash(
        self, png_or_jpeg: bytes, max_hamming: int, *, kind: FixtureKind | None = None
    ) -> Fixture | None:
        """Nearest fixture within ``max_hamming`` bits (BUILD_PLAN §4.1 two-argument form).

        Searches every fixture by default; ``kind`` (additive keyword) narrows the search to
        documents or portal screenshots, as ``MockProvider`` does per task.
        """
        try:
            value = dhash(png_or_jpeg)
        except HashError:
            return None
        best: Fixture | None = None
        best_distance = max_hamming + 1
        for fixture in self._by_id.values():
            if kind is not None and fixture.kind != kind:
                continue
            d = fixture.distance(value)
            if d < best_distance:
                best, best_distance = fixture, d
        return best


__all__ = [
    "DEFAULT_FIXTURE_ID",
    "SAMPLE_BANNER_RATIO",
    "SAMPLE_FOOTER",
    "SAMPLE_FOOTERS",
    "SAMPLE_SCREEN_FOOTER",
    "ClerkCard",
    "Fixture",
    "FixtureError",
    "FixtureKind",
    "FixtureOut",
    "FixtureStore",
    "banner_words",
    "is_sample_banner",
    "squash",
]
