"""``POST /v1/analyze`` latency work (CL-104) through the real app.

* ``ANALYZE_THINKING`` on the mock: the demo result is unchanged and ``model_meta`` names the level.
* The sample-paper cache: a repeat of an identical sample request on a live provider makes no
  model call and gets new ids; any change to the request (another language, typed calendar notes)
  reads again; a request with a state or ZIP prefix is never cached; identical requests at once
  share one reading (single flight). The "live provider" is the fixture mock reporting as
  ``gemini`` with a call counter (the pattern of ``test_analyze.ScriptedProvider``), so nothing
  leaves the machine.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from proxyhealth_api.ai.failover import AIService
from proxyhealth_api.ai.mock import MockProvider
from proxyhealth_api.ai.provider import StructuredResult, Task
from proxyhealth_api.contracts.analysis import AnalysisResult
from proxyhealth_api.contracts.enums import Provider
from proxyhealth_api.demo.fixtures import FixtureStore
from proxyhealth_api.main import create_app
from proxyhealth_api.settings import DATA_DIR, Settings
from tests.conftest import make_settings

STORE = FixtureStore.load(DATA_DIR / "fixtures")
MEDICAID = "medicaid_address_confirmation"


class CountingGemini(MockProvider):
    """The fixture mock reporting as ``gemini``; counts every model call by task."""

    name = Provider.gemini

    def __init__(self, settings: Settings) -> None:
        super().__init__(STORE, settings)
        self.calls: list[Task] = []

    async def generate_structured(self, **kwargs: Any) -> StructuredResult:
        self.calls.append(kwargs["task"])
        return await super().generate_structured(**kwargs)


@asynccontextmanager
async def serve(settings: Settings) -> AsyncIterator[tuple[FastAPI, httpx.AsyncClient]]:
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
            yield app, client


def demo_body(**extra: Any) -> dict[str, Any]:
    return {"pages": [], "demo_sample_id": MEDICAID, "target_language": "en",
            "client_platform": "web", **extra}  # fmt: skip


async def analyze(client: httpx.AsyncClient, payload: dict[str, Any]) -> AnalysisResult:
    r = await client.post("/v1/analyze", json=payload)
    assert r.status_code == 200, r.text
    return AnalysisResult.model_validate(r.json())


# ---------------------------------------------------------------------- ANALYZE_THINKING


async def test_mock_with_low_analyze_thinking_gives_the_same_demo_result(tmp_path: Path) -> None:
    async with serve(make_settings(tmp_path / "high")) as (_, client):
        high = await analyze(client, demo_body())
    async with serve(make_settings(tmp_path / "low", analyze_thinking="low")) as (_, client):
        low = await analyze(client, demo_body())
    assert high.model_meta.thinking_level == "high"
    assert low.model_meta.thinking_level == "low"
    same = {"request_id", "analysis_id", "created_at", "model_meta"}
    assert low.model_dump(exclude=same) == high.model_dump(exclude=same)


# ------------------------------------------------------------------- sample-paper cache


@pytest.fixture
async def live(tmp_path: Path) -> AsyncIterator[tuple[httpx.AsyncClient, CountingGemini]]:
    settings = make_settings(tmp_path, ai_provider="gemini")
    async with serve(settings) as (app, client):
        provider = CountingGemini(settings)
        app.state.ai = AIService(provider, None, settings)
        yield client, provider


async def test_a_repeat_sample_request_makes_no_model_call_and_gets_new_ids(
    live: tuple[httpx.AsyncClient, CountingGemini],
) -> None:
    client, provider = live
    first = await analyze(client, demo_body(analysis_id="an-first"))
    calls = len(provider.calls)
    assert Task.analyze_single in provider.calls
    second = await analyze(client, demo_body(analysis_id="an-second"))
    assert len(provider.calls) == calls, "the repeat was answered without a model call"
    assert second.analysis_id == "an-second" and first.analysis_id == "an-first"
    assert second.request_id != first.request_id
    assert second.created_at >= first.created_at
    assert second.model_meta.provider == "gemini" and second.model_meta.demo
    assert second.model_meta.model_id == first.model_meta.model_id
    assert second.model_dump(exclude={"request_id", "analysis_id", "created_at", "model_meta"}) == (
        first.model_dump(exclude={"request_id", "analysis_id", "created_at", "model_meta"})
    )
    third = await analyze(client, demo_body())  # no client id: the server makes one
    assert third.analysis_id not in ("an-first", "an-second") and len(provider.calls) == calls


async def test_another_language_reads_again(
    live: tuple[httpx.AsyncClient, CountingGemini],
) -> None:
    client, provider = live
    await analyze(client, demo_body())
    calls = len(provider.calls)
    es = await analyze(client, demo_body(target_language="es"))
    assert es.target_language == "es"
    assert provider.calls[calls:].count(Task.analyze_single) == 1


async def test_typed_calendar_notes_are_never_cached(
    live: tuple[httpx.AsyncClient, CountingGemini],
) -> None:
    client, provider = live
    notes = {"preferences": {"calendar_notes": ["work shift Mondays"]}}
    await analyze(client, demo_body(**notes))
    await analyze(client, demo_body(**notes))
    assert provider.calls.count(Task.analyze_single) == 2


async def test_a_reader_location_is_never_cached(
    live: tuple[httpx.AsyncClient, CountingGemini],
) -> None:
    # Privacy policy §6: state and ZIP prefix are not kept on the server (review finding 2).
    client, provider = live
    where = {"state": "VA", "zip3": "223"}
    await analyze(client, demo_body(**where))
    await analyze(client, demo_body(**where))
    assert provider.calls.count(Task.analyze_single) == 2


async def test_identical_requests_at_once_make_one_model_reading(tmp_path: Path) -> None:
    # Single flight (review finding 4): a cold cache and three identical requests at once.
    settings = make_settings(tmp_path, ai_provider="gemini")

    class Slow(CountingGemini):
        async def generate_structured(self, **kwargs: Any) -> StructuredResult:
            if kwargs["task"] is Task.analyze_single:
                await asyncio.sleep(0.05)
            return await super().generate_structured(**kwargs)

    async with serve(settings) as (app, client):
        provider = Slow(settings)
        app.state.ai = AIService(provider, None, settings)
        results = await asyncio.gather(*(analyze(client, demo_body()) for _ in range(3)))
        assert provider.calls.count(Task.analyze_single) == 1
        assert len({r.request_id for r in results}) == 3
        assert len(app.state.sample_cache) == 1


async def test_the_mock_never_uses_the_cache(tmp_path: Path) -> None:
    async with serve(make_settings(tmp_path)) as (app, client):
        await analyze(client, demo_body())
        await analyze(client, demo_body())
        assert len(app.state.sample_cache) == 0
