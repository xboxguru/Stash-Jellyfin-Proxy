"""Live start pacing and the Live TV encoder selection."""
import pytest

import config
from core import ffmpeg_caps
from api import live_tv_engine


@pytest.fixture(autouse=True)
def _clear():
    ffmpeg_caps.clear_cache()
    yield
    ffmpeg_caps.clear_cache()


def test_burst_when_supported(monkeypatch):
    monkeypatch.setitem(ffmpeg_caps._BURST_CACHE, "ff", True)
    assert ffmpeg_caps.realtime_pace_args("ff", 8) == ("-readrate", "1", "-readrate_initial_burst", "8")


def test_plain_re_without_burst_request(monkeypatch):
    monkeypatch.setitem(ffmpeg_caps._BURST_CACHE, "ff", True)
    assert ffmpeg_caps.realtime_pace_args("ff", 0) == ("-re",)


def test_falls_back_to_re_on_old_ffmpeg(monkeypatch):
    monkeypatch.setitem(ffmpeg_caps._BURST_CACHE, "ff", False)
    assert ffmpeg_caps.realtime_pace_args("ff", 8) == ("-re",)


def test_missing_binary_means_unsupported():
    assert ffmpeg_caps.supports_readrate_burst("definitely-not-an-ffmpeg-binary") is False


def test_live_tv_uses_vertical_encoder_by_default(monkeypatch):
    monkeypatch.setattr(config, "VERTICAL_HWACCEL", "auto", raising=False)
    monkeypatch.delattr(config, "LIVE_TV_HWACCEL", raising=False)
    assert live_tv_engine.live_tv_hwaccel_mode() == "auto"


def test_live_tv_override(monkeypatch):
    monkeypatch.setattr(config, "VERTICAL_HWACCEL", "auto", raising=False)
    monkeypatch.setattr(config, "LIVE_TV_HWACCEL", "none", raising=False)
    assert live_tv_engine.live_tv_hwaccel_mode() == "none"


def test_live_segment_grid():
    assert live_tv_engine.LIVE_SEG_SECONDS == 2
