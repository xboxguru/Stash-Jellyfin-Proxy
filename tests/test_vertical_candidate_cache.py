"""The vertical candidate pool is cached between plays (it was re-fetched from
Stash on every Vertical play and every Vertical TV block, ~0.7 s each)."""
import asyncio

from core import vertical_selection


def _portrait(i):
    return {"id": str(i), "files": [{"width": 1080, "height": 1920, "duration": 30}]}


def test_candidates_cached_between_calls(monkeypatch):
    calls = []

    async def fake_fetch(*a, **k):
        calls.append(1)
        return {"scenes": [_portrait(1), _portrait(2), _portrait(3)]}

    monkeypatch.setattr(vertical_selection.stash_client, "fetch_scenes", fake_fetch)
    first = asyncio.run(vertical_selection._fetch_vertical_candidates())
    second = asyncio.run(vertical_selection._fetch_vertical_candidates())
    assert len(first) == 3 and second == first
    assert calls == [1]


def test_cache_expires(monkeypatch):
    calls = []

    async def fake_fetch(*a, **k):
        calls.append(1)
        return {"scenes": [_portrait(1)]}

    monkeypatch.setattr(vertical_selection.stash_client, "fetch_scenes", fake_fetch)
    asyncio.run(vertical_selection._fetch_vertical_candidates())
    vertical_selection._candidate_cache["ts"] -= vertical_selection._CANDIDATE_TTL_SECONDS + 1
    asyncio.run(vertical_selection._fetch_vertical_candidates())
    assert calls == [1, 1]


def test_empty_result_not_cached(monkeypatch):
    calls = []

    async def fake_fetch(*a, **k):
        calls.append(1)
        return {"scenes": []}

    monkeypatch.setattr(vertical_selection.stash_client, "fetch_scenes", fake_fetch)
    asyncio.run(vertical_selection._fetch_vertical_candidates())
    asyncio.run(vertical_selection._fetch_vertical_candidates())
    assert calls == [1, 1]
