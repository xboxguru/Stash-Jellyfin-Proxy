"""core.media_probe: ffprobe JSON → normalized stream info, and its cache."""
import asyncio

import pytest

from core import media_probe


def _video(**over):
    stream = {"codec_type": "video", "codec_name": "hevc", "profile": "Main 10", "level": 153,
              "pix_fmt": "yuv420p10le", "width": 3840, "height": 2160,
              "avg_frame_rate": "24000/1001", "r_frame_rate": "24000/1001", "refs": 1,
              "field_order": "progressive", "sample_aspect_ratio": "1:1",
              "codec_tag_string": "hvc1", "color_transfer": "smpte2084",
              "color_primaries": "bt2020", "color_space": "bt2020nc", "disposition": {"default": 1}}
    stream.update(over)
    return stream


def _audio(**over):
    stream = {"codec_type": "audio", "codec_name": "eac3", "channels": 6, "channel_layout": "5.1(side)",
              "sample_rate": "48000", "bit_rate": "640000", "disposition": {"default": 1}}
    stream.update(over)
    return stream


def _dovi(profile, compat):
    return [{"side_data_type": "DOVI configuration record", "dv_profile": profile,
             "dv_bl_signal_compatibility_id": compat}]


class TestNormalize:
    def test_hdr10_hevc(self):
        info = media_probe.normalize_probe({"streams": [_video(), _audio()], "format": {"bit_rate": "40000000"}})
        v, a = info["video"], info["audio"]
        assert (v["codec"], v["bit_depth"], v["range"], v["range_type"]) == ("hevc", 10, "HDR", "HDR10")
        assert v["profile"] == "Main 10" and v["level"] == 153 and v["codec_tag"] == "hvc1"
        assert v["framerate"] == pytest.approx(23.976, abs=0.001)
        assert (a["codec"], a["channels"], a["sample_rate"]) == ("eac3", 6, 48000)
        assert info["num_audio_streams"] == 1 and info["format_bitrate"] == 40_000_000

    def test_sdr_h264_8bit(self):
        info = media_probe.normalize_probe({"streams": [_video(codec_name="h264", profile="High", level=41,
                                                               pix_fmt="yuv420p", color_transfer="bt709")]})
        v = info["video"]
        assert (v["bit_depth"], v["range_type"], v["range"]) == (8, "SDR", "SDR")
        assert info["audio"] is None

    def test_hlg(self):
        info = media_probe.normalize_probe({"streams": [_video(color_transfer="arib-std-b67")]})
        assert info["video"]["range_type"] == "HLG"

    @pytest.mark.parametrize("profile,compat,expected", [
        (8, 1, "DOVIWithHDR10"),
        (8, 4, "DOVIWithHLG"),
        (8, 2, "DOVIWithSDR"),
        (5, 0, "DOVI"),
        (7, 6, "DOVIWithEL"),
    ])
    def test_dolby_vision(self, profile, compat, expected):
        info = media_probe.normalize_probe({"streams": [_video(side_data_list=_dovi(profile, compat))]})
        assert info["video"]["range_type"] == expected
        assert info["video"]["dv_profile"] == profile
        assert info["video"]["range"] == "HDR"

    def test_bit_depth_prefers_raw_sample(self):
        info = media_probe.normalize_probe({"streams": [_video(bits_per_raw_sample="12", pix_fmt="yuv420p")]})
        assert info["video"]["bit_depth"] == 12

    def test_cover_art_is_not_the_video(self):
        cover = {"codec_type": "video", "codec_name": "mjpeg", "disposition": {"attached_pic": 1}}
        info = media_probe.normalize_probe({"streams": [cover, _video(codec_name="h264")]})
        assert info["video"]["codec"] == "h264"

    def test_interlaced_and_anamorphic(self):
        info = media_probe.normalize_probe({"streams": [_video(field_order="tt", sample_aspect_ratio="32:27")]})
        assert info["video"]["interlaced"] is True and info["video"]["anamorphic"] is True

    def test_no_video_is_none(self):
        assert media_probe.normalize_probe({"streams": [_audio()]}) is None


def _scene(scene_id="7", mod_time="2026-01-01T00:00:00Z"):
    return {"id": scene_id, "files": [{"path": "/data/a.mp4", "size": 100, "mod_time": mod_time}]}


class TestCache:
    def test_probe_once_then_cached(self, monkeypatch):
        calls = []

        async def fake(scene_id):
            calls.append(scene_id)
            return {"video": {"codec": "hevc", "bit_depth": 10, "range_type": "SDR"}}

        monkeypatch.setattr(media_probe, "_run_ffprobe", fake)

        async def run():
            first = await media_probe.get_info(_scene())
            second = await media_probe.get_info(_scene())
            return first, second

        first, second = asyncio.run(run())
        assert first == second and first["video"]["bit_depth"] == 10
        assert calls == ["7"]
        assert media_probe.cached_info(_scene()) == first

    def test_changed_file_is_reprobed(self, monkeypatch):
        calls = []

        async def fake(scene_id):
            calls.append(scene_id)
            return {"video": {"codec": "h264"}}

        monkeypatch.setattr(media_probe, "_run_ffprobe", fake)

        async def run():
            await media_probe.get_info(_scene(mod_time="old"))
            assert media_probe.cached_info(_scene(mod_time="new")) is None
            await media_probe.get_info(_scene(mod_time="new"))

        asyncio.run(run())
        assert calls == ["7", "7"]

    def test_concurrent_requests_share_one_probe(self, monkeypatch):
        calls = []

        async def fake(scene_id):
            calls.append(scene_id)
            await asyncio.sleep(0.05)
            return {"video": {"codec": "h264"}}

        monkeypatch.setattr(media_probe, "_run_ffprobe", fake)

        async def run():
            return await asyncio.gather(*(media_probe.get_info(_scene()) for _ in range(5)))

        results = asyncio.run(run())
        assert calls == ["7"] and all(r == results[0] for r in results)

    def test_slow_probe_times_out_for_caller_but_still_caches(self, monkeypatch):
        async def fake(scene_id):
            await asyncio.sleep(0.2)
            return {"video": {"codec": "hevc"}}

        monkeypatch.setattr(media_probe, "_run_ffprobe", fake)

        async def run():
            quick = await media_probe.get_info(_scene(), timeout=0.01)
            await asyncio.sleep(0.3)
            return quick, media_probe.cached_info(_scene())

        quick, later = asyncio.run(run())
        assert quick is None and later == {"video": {"codec": "hevc"}}

    def test_failed_probe_is_not_cached(self, monkeypatch):
        async def fake(scene_id):
            return None

        monkeypatch.setattr(media_probe, "_run_ffprobe", fake)
        assert asyncio.run(media_probe.get_info(_scene())) is None
        assert media_probe.cached_info(_scene()) is None

    def test_cache_survives_restart(self, monkeypatch):
        async def fake(scene_id):
            return {"video": {"codec": "av1"}}

        monkeypatch.setattr(media_probe, "_run_ffprobe", fake)

        async def run():
            await media_probe.get_info(_scene())
            await asyncio.sleep(1.2)          # the coalesced save runs after ~1s

        asyncio.run(run())
        media_probe._cache = None             # simulate a fresh process
        assert media_probe.cached_info(_scene()) == {"video": {"codec": "av1"}}


def test_ffprobe_path_follows_ffmpeg(monkeypatch):
    import config
    monkeypatch.setattr(config, "FFMPEG_PATH", "/usr/lib/jellyfin-ffmpeg/ffmpeg", raising=False)
    assert media_probe.ffprobe_path().replace("\\", "/") == "/usr/lib/jellyfin-ffmpeg/ffprobe"
    monkeypatch.setattr(config, "FFMPEG_PATH", r"C:\tools\ffmpeg.exe", raising=False)
    assert media_probe.ffprobe_path().endswith("ffprobe.exe")


def test_unknown_level_is_none():
    info = media_probe.normalize_probe({"streams": [_video(codec_name="vp9", level=-99)]})
    assert info["video"]["level"] is None
