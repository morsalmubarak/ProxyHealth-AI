"""In-memory cache of finished sample-paper results (CL-104; D-29; ARCHITECTURE §7).

A sample paper (``demo_sample_id``) on a live provider costs one model call of 17–70 s, yet the
same request always reads the same synthetic page. ``run_analysis`` therefore keeps the final
``AnalysisResult`` of such a request in process memory and answers an identical request from it
in milliseconds, with no model call.

Privacy guard (``eligible``), explicit on purpose: only a request with a ``demo_sample_id``, no
client pages, no typed ``calendar_notes``, no ``state`` or ``zip3`` and a live provider is ever
cached. Such a request carries nothing the user wrote or photographed and no location — its pages
always come from the bundled fixture (``pipeline.prepare_upload``), and the request itself is kept
only as a SHA-256 key. ``state``/``zip3`` are excluded because the published privacy policy (§6)
and COMPLIANCE_PRIVACY §2.2/§16 say they are not kept on the server, the result is tailored to them
(``resource_preview``) and a key over ~50 states × 1000 prefixes would be trivial to reverse.
Nothing is written to disk and nothing is logged but a content-free hit line. The cache is lost
on every restart (a Render free instance sleeps after 15 idle minutes).

The key covers everything the result depends on: the whole request except ``analysis_id``, the
active pro/fast model ids, ``ANALYZE_THINKING``, the prompts version, the data-use tier and the
reader's local day (``resources_today`` in the pipeline). A result is stored only when it is a
full-quality, complete reading: no ``degraded_model`` or ``translation_partial`` warning, and no
FAST call of the request failed quietly (``PipelineDeps.fast_call_failures``: no extra tags, the
fixed hedge). A hit is returned with a fresh ``request_id``, ``analysis_id``, ``created_at`` and
``latency_ms``; ``model_meta`` keeps the model that really produced it.

Single flight: while one request reads a key, identical requests wait for its answer instead of
paying for their own 17–70 s model call (``flight`` / ``take_off`` / ``land``). If that reading
fails or is cancelled, each waiter reads on its own, as it would have without the cache.
"""

from __future__ import annotations

import asyncio
import hashlib
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime

from proxyhealth_api.ai import prompt_loader
from proxyhealth_api.contracts.analysis import AnalysisResult, AnalyzeRequest
from proxyhealth_api.contracts.enums import DataUseTier, WarningCode
from proxyhealth_api.settings import Settings

MAX_ENTRIES = 256
"""18 samples × a few languages, regions and settings; ≈ 3 MB at 2.5–11.6 KB per result."""
TTL_S = 24 * 60 * 60
NOT_STORED: frozenset[WarningCode] = frozenset(
    {WarningCode.degraded_model, WarningCode.translation_partial}
)
HIT_ROUTE = "analysis.sample_cache.hit"
SHARED_ROUTE = "analysis.sample_cache.shared"
"""Log route of a request answered by an identical request's reading that was running (no key)."""

Flight = asyncio.Future[AnalysisResult | None]


def eligible(req: AnalyzeRequest, settings: Settings) -> bool:
    """The privacy guard (module docstring): a bundled sample, nothing user-supplied, no
    location, live AI."""
    return (
        bool(req.demo_sample_id)
        and not req.pages
        and not any(note.strip() for note in req.preferences.calendar_notes)
        and not req.state
        and not req.zip3
        and settings.ai_provider != "mock"
    )


def cache_key(
    req: AnalyzeRequest, settings: Settings, *, today: date, data_use_tier: DataUseTier
) -> str:
    """SHA-256 over every input the result depends on (module docstring)."""
    parts = (
        req.model_dump_json(exclude={"analysis_id"}),
        settings.active_model_pro,
        settings.active_model_fast,
        settings.analyze_thinking.value,
        prompt_loader.prompts_version(),
        data_use_tier.value,
        today.isoformat(),
    )
    return hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()


def storable(result: AnalysisResult) -> bool:
    """Only a full-quality, complete reading is worth repeating."""
    return not NOT_STORED.intersection(result.warnings)


def fresh_copy(
    result: AnalysisResult,
    *,
    request_id: str,
    analysis_id: str,
    created_at: datetime,
    latency_ms: int,
) -> AnalysisResult:
    """The cached result as this request's own answer: new ids, time and latency."""
    meta = result.model_meta.model_copy(update={"latency_ms": latency_ms})
    return result.model_copy(
        update={
            "request_id": request_id,
            "analysis_id": analysis_id,
            "created_at": created_at,
            "model_meta": meta,
        },
        deep=True,
    )


@dataclass
class _Entry:
    stored_at: float
    result: AnalysisResult


class SampleCache:
    """A small LRU with a time-to-live; one per app (``app.state.sample_cache``)."""

    def __init__(
        self,
        *,
        max_entries: int = MAX_ENTRIES,
        ttl_s: float = TTL_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if max_entries < 1:
            raise ValueError("max_entries must be at least 1")
        self.max_entries = max_entries
        self.ttl_s = ttl_s
        self._clock = clock
        self._entries: OrderedDict[str, _Entry] = OrderedDict()
        self._flights: dict[str, Flight] = {}

    def __len__(self) -> int:
        return len(self._entries)

    def get(self, key: str) -> AnalysisResult | None:
        entry = self._entries.get(key)
        if entry is None:
            return None
        if self._clock() - entry.stored_at >= self.ttl_s:
            del self._entries[key]
            return None
        self._entries.move_to_end(key)
        return entry.result

    def put(self, key: str, result: AnalysisResult) -> bool:
        """Store ``result`` (a private deep copy) unless it is not ``storable``; True if stored."""
        if not storable(result):
            return False
        self._entries[key] = _Entry(self._clock(), result.model_copy(deep=True))
        self._entries.move_to_end(key)
        while len(self._entries) > self.max_entries:
            self._entries.popitem(last=False)
        return True

    def clear(self) -> None:
        self._entries.clear()

    # ------------------------------------------------------------- single flight

    def flight(self, key: str) -> Flight | None:
        """The reading of an identical request that is running right now, if any. Await it
        through ``asyncio.shield`` (a waiter's own cancel must not cancel it): its result is the
        answer, or ``None`` when that reading failed and the waiter must read on its own."""
        return self._flights.get(key)

    def take_off(self, key: str) -> Flight:
        """Register the caller as the request reading ``key`` now; ``land`` must follow."""
        flight: Flight = asyncio.get_running_loop().create_future()
        self._flights[key] = flight
        return flight

    def land(self, key: str, flight: Flight, result: AnalysisResult | None) -> None:
        """End a flight: waiters get a private copy of ``result`` (``None``: read on your own)."""
        if not flight.done():
            flight.set_result(result.model_copy(deep=True) if result is not None else None)
        if self._flights.get(key) is flight:
            del self._flights[key]

    @property
    def flights(self) -> int:
        """Readings running now (tests)."""
        return len(self._flights)


__all__ = [
    "HIT_ROUTE",
    "MAX_ENTRIES",
    "NOT_STORED",
    "SHARED_ROUTE",
    "TTL_S",
    "Flight",
    "SampleCache",
    "cache_key",
    "eligible",
    "fresh_copy",
    "storable",
]
