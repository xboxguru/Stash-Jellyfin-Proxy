"""Channel lookup must not cost a Tunarr M3U fetch on ordinary plays.

Before: a vertical (vscene-) item wasn't on the skip list, so every Vertical
PlaybackInfo ran the full channel lookup, and the lookup refreshed the Tunarr
M3U even with ENABLE_TUNARR off.  With an unreachable TUNER_M3U_URL that was a
~2 s connect failure on every play.
"""
import asyncio

import pytest

import config
from api import live_tv_data
from core.jellyfin_mapper import encode_id


@pytest.mark.parametrize("prefix", ["scene", "vscene", "tag", "studio", "person", "root"])
def test_stash_items_skip_channel_lookup(prefix):
    assert live_tv_data._is_stash_item(encode_id(prefix, "123")) is True


def test_channel_ids_are_not_stash_items():
    assert live_tv_data._is_stash_item(encode_id("ch", "t2")) is False


def test_vertical_item_lookup_never_fetches_m3u(monkeypatch):
    calls = []

    async def fake_get_channels():
        calls.append(1)
        return []

    monkeypatch.setattr(live_tv_data, "_get_channels", fake_get_channels)
    monkeypatch.setattr(config, "ENABLE_TUNARR", True, raising=False)
    assert asyncio.run(live_tv_data.get_channel_by_jellyfin_id(encode_id("vscene", "2110"))) is None
    assert calls == []


def test_lookup_miss_skips_m3u_when_tunarr_disabled(monkeypatch):
    calls = []

    async def fake_get_channels():
        calls.append(1)
        return []

    async def fake_stash_channels():
        return []

    monkeypatch.setattr(live_tv_data, "_get_channels", fake_get_channels)
    monkeypatch.setattr(live_tv_data, "_get_stash_channels", fake_stash_channels)
    monkeypatch.setattr(config, "ENABLE_TUNARR", False, raising=False)
    monkeypatch.setattr(config, "ENABLE_STASH_CHANNELS", True, raising=False)
    assert asyncio.run(live_tv_data.get_channel_by_jellyfin_id(encode_id("ch", "nope"))) is None
    assert calls == []


def test_lookup_miss_refreshes_m3u_when_tunarr_enabled(monkeypatch):
    calls = []

    async def fake_get_channels():
        calls.append(1)
        return []

    monkeypatch.setattr(live_tv_data, "_get_channels", fake_get_channels)
    monkeypatch.setattr(config, "ENABLE_TUNARR", True, raising=False)
    monkeypatch.setattr(config, "ENABLE_STASH_CHANNELS", False, raising=False)
    asyncio.run(live_tv_data.get_channel_by_jellyfin_id(encode_id("ch", "nope")))
    assert calls == [1]
