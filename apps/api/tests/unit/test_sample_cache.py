"""``analysis/sample_cache`` — the in-memory cache of finished sample-paper results (CL-104).

Pure unit tests: the key, the privacy guard, the TTL (injected clock), LRU eviction and what is
never stored. The pipeline/HTTP behaviour is in ``tests/contract/test_latency.py``.
"""

import asyncio
import functools
import tempfile
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pytest

from proxyhealth_api.ai import prompt_loader
from proxyhealth_api.ai.failover import AIService
from proxyhealth_api.ai.mock import MockProvider
from proxyhealth_api.ai.provider import Task
from proxyhealth_api.analysis import pipeline, sample_cache
from proxyhealth_api.analysis.pipeline import PipelineDeps, run_analysis
from proxyhealth_api.analysis.sample_cache import SampleCache, cache_key, eligible, fresh_copy
from proxyhealth_api.contracts.analysis import AnalysisResult, AnalyzeRequest
from proxyhealth_api.contracts.enums import (
    DataUseTier,
    DocumentType,
    ErrorCode,
    Provider,
    WarningCode,
)
from proxyhealth_api.demo.fixtures import FixtureStore
from proxyhealth_api.errors import ApiError
from proxyhealth_api.resources.loader import ResourceRepo
from proxyhealth_api.resources.rules_repo import RulesRepo
from proxyhealth_api.settings import DATA_DIR, Settings
from tests.conftest import FROZEN_NOW, make_settings

MEDICAID = "medicaid_address_confirmation"
TODAY = date(2026, 12, 19)


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def request(**update: Any) -> AnalyzeRequest:
    values: dict[str, Any] = {
        "pages": [], "target_language": "en", "client_platform": "web",
        "demo_sample_id": MEDICAID,
    }  # fmt: skip
    values.update(update)
    return AnalyzeRequest.model_validate(values)


def gemini(tmp_path: Path, **overrides: object) -> Settings:
    return make_settings(tmp_path, ai_provider="gemini", **overrides)


@functools.cache
def _medicaid_result() -> AnalysisResult:
    """One real sample result from the pipeline on the zero-latency mock."""
    with tempfile.TemporaryDirectory() as tmp:
        settings = make_settings(Path(tmp))
        deps = PipelineDeps(
            settings=settings, ai=AIService(MockProvider(STORE, settings), None, settings),
            resources=ResourceRepo.load(DATA_DIR / "resources"),
            rules=RulesRepo.load(DATA_DIR / "rules"), fixtures=STORE, request_id="req-cached",
            data_use_tier=settings.data_use_tier, clock=lambda: FROZEN_NOW,
        )  # fmt: skip
        return asyncio.run(run_analysis(request(), deps))


STORE = FixtureStore.load(DATA_DIR / "fixtures")


def a_result(**update: Any) -> AnalysisResult:
    return _medicaid_result().model_copy(update=update, deep=True)


def key(req: AnalyzeRequest, settings: Settings, **kw: Any) -> str:
    values: dict[str, Any] = {"today": TODAY, "data_use_tier": DataUseTier.paid}
    values.update(kw)
    return cache_key(req, settings, **values)


# ------------------------------------------------------------------------ privacy guard


def test_only_a_bundled_sample_on_a_live_provider_is_eligible(tmp_path: Path) -> None:
    live = gemini(tmp_path)
    assert eligible(request(), live)
    assert eligible(request(), make_settings(tmp_path, ai_provider="openai_compat",
                                             openai_compat_data_tier="local",
                                             openai_compat_model_label="Qwen"))  # fmt: skip
    assert not eligible(request(), make_settings(tmp_path))  # AI_PROVIDER=mock: nothing to save
    page = {"mime_type": "image/png", "data_base64": "iVBORw0KGgo="}
    assert not eligible(request(pages=[page]), live)  # client pages: never cached
    assert not eligible(request(demo_sample_id=None, pages=[page]), live)  # a real upload
    notes = {"calendar_notes": ["dentist on Tuesday"]}
    assert not eligible(request(preferences=notes), live)  # typed text: never cached
    assert eligible(request(preferences={"calendar_notes": ["  ", ""]}), live)  # blank notes


@pytest.mark.parametrize(
    "where", [{"state": "VA"}, {"zip3": "223"}, {"state": "VA", "zip3": "223"}]
)
def test_a_request_with_a_location_is_never_cached(tmp_path: Path, where: dict[str, str]) -> None:
    # Review finding 2: the privacy policy (§6) says state and ZIP prefix are not kept on the
    # server, and a key over ~50 states × 1000 prefixes is trivial to reverse.
    assert not eligible(request(**where), gemini(tmp_path))


# --------------------------------------------------------------------------------- key


def test_key_is_a_sha256_hex_without_request_text(tmp_path: Path) -> None:
    k = key(request(zip3="223", state="VA"), gemini(tmp_path))
    assert len(k) == 64 and int(k, 16) >= 0  # a SHA-256 digest, never the request itself
    assert MEDICAID not in k and "VA" not in k


def test_the_client_analysis_id_does_not_change_the_key(tmp_path: Path) -> None:
    s = gemini(tmp_path)
    assert key(request(analysis_id="a-1"), s) == key(request(analysis_id="b-2"), s)


@pytest.mark.parametrize(
    "change",
    [
        {"target_language": "es"},
        {"demo_sample_id": "jury_summons"},
        {"state": "VA"},
        {"zip3": "223"},
        {"ui_direction": "rtl"},
        {"document_hint": "jury_summons"},
        {"include_page_thumbnails": True},
        {"hide_id_numbers": True},
        {"client_platform": "ios"},
        {"preferences": {"tone": "formal"}},
        {"preferences": {"date_format": "dmy"}},
    ],
)
def test_every_request_field_changes_the_key(tmp_path: Path, change: dict[str, Any]) -> None:
    s = gemini(tmp_path)
    assert key(request(**change), s) != key(request(), s)


@pytest.mark.parametrize(
    "setting",
    [
        {"model_pro": "gemini-3.7-flash"},
        {"model_fast": "gemini-3.1-flash-lite"},
        {"analyze_thinking": "low"},
    ],
)
def test_models_and_thinking_change_the_key(tmp_path: Path, setting: dict[str, Any]) -> None:
    assert key(request(), gemini(tmp_path, **setting)) != key(request(), gemini(tmp_path))


def test_day_tier_and_prompts_version_change_the_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = gemini(tmp_path)
    base = key(request(), s)
    assert key(request(), s, today=date(2026, 12, 20)) != base
    assert key(request(), s, data_use_tier=DataUseTier.mixed) != base
    monkeypatch.setattr(prompt_loader, "prompts_version", lambda: "2099-01-01.1")
    assert key(request(), s) != base


# ------------------------------------------------------------------- store and lookup


def test_put_then_get_returns_a_private_copy() -> None:
    cache = SampleCache()
    res = a_result()
    assert cache.put("k", res) and len(cache) == 1
    got = cache.get("k")
    assert got is not None and got == res and got is not res
    res.summary.title = "changed after storing"
    again = cache.get("k")
    assert again is not None and again.summary.title != "changed after storing"
    assert cache.get("other") is None


def test_entries_expire_after_the_ttl() -> None:
    clock = Clock()
    cache = SampleCache(ttl_s=60, clock=clock)
    cache.put("k", a_result())
    clock.now += 59.9
    assert cache.get("k") is not None
    clock.now += 0.1
    assert cache.get("k") is None and len(cache) == 0  # dropped on the expired read


def test_default_ttl_is_a_day_and_size_256() -> None:
    assert sample_cache.TTL_S == 86_400 and sample_cache.MAX_ENTRIES == 256
    with pytest.raises(ValueError):
        SampleCache(max_entries=0)


def test_least_recently_used_entry_is_evicted() -> None:
    cache = SampleCache(max_entries=2)
    res = a_result()
    cache.put("a", res)
    cache.put("b", res)
    assert cache.get("a") is not None  # "a" is now the most recently used
    cache.put("c", res)
    assert len(cache) == 2
    assert cache.get("b") is None and cache.get("a") is not None and cache.get("c") is not None


@pytest.mark.parametrize("warning", [WarningCode.degraded_model, WarningCode.translation_partial])
def test_degraded_or_partial_results_are_not_stored(warning: WarningCode) -> None:
    cache = SampleCache()
    res = a_result()
    res.warnings = [*res.warnings, warning]
    assert cache.put("k", res) is False
    assert cache.get("k") is None and len(cache) == 0


def test_clear_empties_the_cache() -> None:
    cache = SampleCache()
    cache.put("k", a_result())
    cache.clear()
    assert len(cache) == 0


def test_fresh_copy_has_new_ids_time_and_latency_and_keeps_the_model() -> None:
    res = a_result()
    when = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)
    out = fresh_copy(res, request_id="req-new", analysis_id="an-new", created_at=when,
                     latency_ms=7)  # fmt: skip
    assert (out.request_id, out.analysis_id, out.created_at) == ("req-new", "an-new", when)
    assert out.model_meta.latency_ms == 7
    assert out.model_meta.model_id == res.model_meta.model_id
    assert out.model_meta.provider == res.model_meta.provider
    assert out.demands == res.demands and out.summary == res.summary
    assert res.request_id != "req-new"  # the cached object is untouched


# --------------------------------------------------------- what run_analysis stores (CL-104)


class _Deps:
    """A ``PipelineDeps`` on a live provider with this test's cache (``analyze_upload`` faked)."""

    @staticmethod
    def make(tmp_path: Path, cache: SampleCache, request_id: str = "req-1") -> PipelineDeps:
        settings = gemini(tmp_path)
        return PipelineDeps(
            settings=settings, ai=AIService(MockProvider(STORE, settings), None, settings),
            resources=ResourceRepo.load(DATA_DIR / "resources"),
            rules=RulesRepo.load(DATA_DIR / "rules"), fixtures=STORE, request_id=request_id,
            data_use_tier=settings.data_use_tier, clock=lambda: FROZEN_NOW,
            sample_cache=cache,
        )  # fmt: skip


async def test_a_quietly_failed_fast_call_is_not_cached(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Review finding 3: a failed ``tag`` call is "no extra tags" with no warning; that result must
    # not be replayed to every reader for a day.
    async def reading(req: AnalyzeRequest, deps: PipelineDeps, started: float) -> AnalysisResult:
        deps.fast_call_failures.append(Task.tag)
        return a_result()

    monkeypatch.setattr(pipeline, "analyze_upload", reading)
    cache = SampleCache()
    out = await run_analysis(request(), _Deps.make(tmp_path, cache))
    assert out.summary == a_result().summary and len(cache) == 0


async def test_a_clean_reading_is_cached(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def reading(req: AnalyzeRequest, deps: PipelineDeps, started: float) -> AnalysisResult:
        return a_result()

    monkeypatch.setattr(pipeline, "analyze_upload", reading)
    cache = SampleCache()
    await run_analysis(request(), _Deps.make(tmp_path, cache))
    assert len(cache) == 1 and cache.flights == 0


async def test_generate_records_failed_fast_calls_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Failing(MockProvider):
        name = Provider.gemini

        async def generate_structured(self, **kwargs: Any) -> Any:
            raise ApiError(ErrorCode.upstream_unavailable, 503, "down")

    settings = gemini(tmp_path)
    deps = _Deps.make(tmp_path, SampleCache())
    deps.ai = AIService(Failing(STORE, settings), None, settings)
    tags = await pipeline.run_tag_call(
        deps, "summary", document_type=DocumentType.jury_summons, demo_sample_id=MEDICAID,
        deadline_at=deps.ai.request_deadline(),
    )  # fmt: skip
    assert tags is None  # absorbed: "no extra tags"
    assert deps.fast_call_failures == [Task.tag]
    monkeypatch.setattr(prompt_loader, "system", lambda *a, **k: "s")
    monkeypatch.setattr(prompt_loader, "user", lambda *a, **k: "u")
    with pytest.raises(ApiError):  # a pro task's failure is not "quiet": it is the error
        await pipeline.generate(deps, Task.explain, [], {})
    assert deps.fast_call_failures == [Task.tag]


# ---------------------------------------------------------------------- single flight


class Gate:
    """``analyze_upload`` stand-in that blocks until released and counts readings."""

    def __init__(self, *, fail_first: bool = False) -> None:
        self.release = asyncio.Event()
        self.started = 0
        self.fail_first = fail_first

    async def __call__(
        self, req: AnalyzeRequest, deps: PipelineDeps, started: float
    ) -> AnalysisResult:
        self.started += 1
        n = self.started
        await self.release.wait()
        if self.fail_first and n == 1:
            raise ApiError(ErrorCode.upstream_unavailable, 503, "down")
        return a_result()


async def test_identical_requests_at_once_share_one_reading(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Review finding 4: a cold cache and three identical sample requests → one model reading.
    gate = Gate()
    monkeypatch.setattr(pipeline, "analyze_upload", gate)
    cache = SampleCache()
    tasks = [
        asyncio.create_task(run_analysis(request(), _Deps.make(tmp_path, cache, f"req-{i}")))
        for i in range(3)
    ]
    for _ in range(5):
        await asyncio.sleep(0)
    assert gate.started == 1 and cache.flights == 1
    gate.release.set()
    results = await asyncio.gather(*tasks)
    assert gate.started == 1 and cache.flights == 0 and len(cache) == 1
    assert [r.request_id for r in results] == ["req-cached", "req-1", "req-2"]
    assert len({r.analysis_id for r in results}) == 3
    assert results[1].summary == results[0].summary and results[1] is not results[2]


async def test_waiters_read_on_their_own_when_the_shared_reading_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = Gate(fail_first=True)
    monkeypatch.setattr(pipeline, "analyze_upload", gate)
    cache = SampleCache()
    first = asyncio.create_task(run_analysis(request(), _Deps.make(tmp_path, cache, "a")))
    await asyncio.sleep(0)
    second = asyncio.create_task(run_analysis(request(), _Deps.make(tmp_path, cache, "b")))
    for _ in range(5):
        await asyncio.sleep(0)
    gate.release.set()
    with pytest.raises(ApiError):
        await first
    assert (await second).request_id == "req-cached"  # its own reading (the fake's result)
    assert gate.started == 2 and cache.flights == 0


async def test_a_waiter_cancel_does_not_cancel_the_shared_reading(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = Gate()
    monkeypatch.setattr(pipeline, "analyze_upload", gate)
    cache = SampleCache()
    lead = asyncio.create_task(run_analysis(request(), _Deps.make(tmp_path, cache, "a")))
    await asyncio.sleep(0)
    waiter = asyncio.create_task(run_analysis(request(), _Deps.make(tmp_path, cache, "b")))
    for _ in range(5):
        await asyncio.sleep(0)
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    gate.release.set()
    assert (await lead).summary == a_result().summary
    assert len(cache) == 1 and cache.flights == 0


async def test_a_cancelled_reading_lets_its_waiter_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = Gate()
    monkeypatch.setattr(pipeline, "analyze_upload", gate)
    cache = SampleCache()
    lead = asyncio.create_task(run_analysis(request(), _Deps.make(tmp_path, cache, "a")))
    await asyncio.sleep(0)
    waiter = asyncio.create_task(run_analysis(request(), _Deps.make(tmp_path, cache, "b")))
    for _ in range(5):
        await asyncio.sleep(0)
    lead.cancel()  # e.g. the client went away
    with pytest.raises(asyncio.CancelledError):
        await lead
    for _ in range(5):
        await asyncio.sleep(0)
    assert gate.started == 2  # the waiter took over
    gate.release.set()
    assert (await waiter).summary == a_result().summary
    assert len(cache) == 1 and cache.flights == 0
