"""DeviceProfile-driven direct play and bitrate-sized Stash transcodes.

* A non-browser-safe file (MKV, TS, ...) direct-plays when the client's
  DirectPlayProfiles list its container + codecs (Jellyfin semantics; empty
  field = any).  No profile / empty profile → unchanged (HLS transcode).
* Stash HLS transcodes get ``resolution=`` from the client's
  MaxStreamingBitrate, carried on the TranscodingUrl and every segment URL.
"""
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from core.device_profile import client_can_direct_play, stash_transcode_resolution
from core.jellyfin_mapper import encode_id
from tests.conftest import make_scene

ANDROID_TV = {
    "Name": "AndroidTV-Default", "MaxStreamingBitrate": 104857600, "MaxStaticBitrate": 104857600,
    "DirectPlayProfiles": [
        {"Container": "asf,dash,hls,m4v,mkv,mov,mp4,ogm,ogv,ts,vob,webm,wmv,xvid",
         "AudioCodec": "aac,ac3,eac3,flac,mp3,opus,truehd,vorbis",
         "VideoCodec": "av1,h264,hevc,mpeg2video,vc1,vp8,vp9", "Type": "Video"},
        {"Container": "", "AudioCodec": "aac,mp3", "VideoCodec": "", "Type": "Audio"},
    ],
}
BROWSER = {"DirectPlayProfiles": [{"Container": "mp4,m4v", "VideoCodec": "h264", "AudioCodec": "aac,mp3", "Type": "Video"}]}


class TestClientCanDirectPlay:
    def test_mkv_h264_on_android_tv(self):
        assert client_can_direct_play(ANDROID_TV, "matroska", "h264", "aac") is True

    def test_mpegts_hevc_on_android_tv(self):
        assert client_can_direct_play(ANDROID_TV, "mpegts", "hevc", "ac3") is True

    def test_avi_not_listed(self):
        assert client_can_direct_play(ANDROID_TV, "avi", "h264", "aac") is False

    def test_unlisted_video_codec(self):
        assert client_can_direct_play(ANDROID_TV, "matroska", "mpeg4", "aac") is False

    def test_unlisted_audio_codec(self):
        assert client_can_direct_play(ANDROID_TV, "matroska", "h264", "dts") is False

    def test_no_audio_track_matches(self):
        assert client_can_direct_play(ANDROID_TV, "matroska", "h264", None) is True

    def test_browser_profile_rejects_mkv(self):
        assert client_can_direct_play(BROWSER, "matroska", "h264", "aac") is False

    def test_webm_profile_does_not_cover_mkv(self):
        p = {"DirectPlayProfiles": [{"Container": "webm", "VideoCodec": "", "AudioCodec": "", "Type": "Video"}]}
        assert client_can_direct_play(p, "matroska", "vp9", "opus") is False

    def test_empty_fields_mean_any(self):
        p = {"DirectPlayProfiles": [{"Container": "", "VideoCodec": "", "AudioCodec": "", "Type": "Video"}]}
        assert client_can_direct_play(p, "avi", "mpeg4", "mp3") is True

    def test_audio_profile_ignored_for_video(self):
        p = {"DirectPlayProfiles": [{"Container": "", "VideoCodec": "", "AudioCodec": "", "Type": "Audio"}]}
        assert client_can_direct_play(p, "matroska", "h264", "aac") is False

    @pytest.mark.parametrize("profile", [None, {}, {"DirectPlayProfiles": []}, "junk"])
    def test_missing_or_empty_profile(self, profile):
        # Findroid's "Direct play all" profile has an empty DirectPlayProfiles list.
        assert client_can_direct_play(profile, "matroska", "h264", "aac") is False

    def test_over_static_bitrate_cap(self):
        assert client_can_direct_play(ANDROID_TV, "matroska", "h264", "aac", bitrate=200_000_000) is False


class TestStashTranscodeResolution:
    @pytest.mark.parametrize("cap,src,expected", [
        (None, 2160, None),               # no cap → original
        (0, 2160, None),
        (104_857_600, 2160, "FULL_HD"),   # AndroidTV default cap: 4K → 1080p
        (150_000_000, 2160, None),        # ≥120 Mbps keeps 4K
        (104_857_600, 1080, None),        # never upscale / no-op scale
        (10_000_000, 1080, "STANDARD_HD"),
        (4_000_000, 1080, "STANDARD"),
        (1_000_000, 1080, "LOW"),
        (4_000_000, 480, None),
        ("junk", 1080, None),
    ])
    def test_mapping(self, cap, src, expected):
        assert stash_transcode_resolution(cap, src) == expected


def _post(client, scene, body):
    encoded = encode_id("scene", scene["id"])
    with patch("core.stash_client.get_scene", new=AsyncMock(return_value=scene)):
        r = client.post(f"/items/{encoded}/playbackinfo", json=body)
    assert r.status_code == 200
    return encoded, r.json()["MediaSources"][0]


class TestPlaybackInfoIntegration:
    def test_mkv_direct_plays_for_capable_client(self, client):
        scene = make_scene(scene_id="77", video_codec="h264", fmt="matroska")
        encoded, ms = _post(client, scene, {"DeviceProfile": ANDROID_TV})
        assert ms["SupportsDirectPlay"] is True
        assert ms["DirectStreamUrl"] == f"/Videos/{encoded}/stream?static=true"
        assert "TranscodingUrl" not in ms

    def test_mkv_still_transcodes_for_browser(self, client):
        scene = make_scene(scene_id="77", video_codec="h264", fmt="matroska")
        encoded, ms = _post(client, scene, {"DeviceProfile": BROWSER})
        assert ms["SupportsDirectPlay"] is False
        assert ms["TranscodingUrl"].startswith(f"/Videos/{encoded}/master.m3u8")

    def test_mkv_transcodes_without_profile(self, client):
        scene = make_scene(scene_id="77", video_codec="h264", fmt="matroska")
        _, ms = _post(client, scene, {})
        assert ms["SupportsDirectPlay"] is False

    def test_forced_transcode_overrides_profile(self, client, monkeypatch):
        monkeypatch.setattr("config.ENABLE_FORCED_TRANSCODE", True)
        scene = make_scene(scene_id="77", video_codec="h264", fmt="matroska")
        _, ms = _post(client, scene, {"DeviceProfile": ANDROID_TV, "EnableDirectPlay": False,
                                      "EnableTranscoding": True})
        assert ms["SupportsDirectPlay"] is False
        assert "master.m3u8" in ms["TranscodingUrl"]

    def test_4k_transcode_url_carries_resolution(self, client):
        scene = make_scene(scene_id="78", video_codec="hevc", fmt="avi", width=3840, height=2160)
        encoded, ms = _post(client, scene, {"MaxStreamingBitrate": 104857600})
        assert ms["TranscodingUrl"] == f"/Videos/{encoded}/master.m3u8?StashResolution=FULL_HD"

    def test_resolution_from_device_profile_cap(self, client):
        scene = make_scene(scene_id="78", video_codec="hevc", fmt="avi", width=3840, height=2160)
        _, ms = _post(client, scene, {"DeviceProfile": {"MaxStreamingBitrate": 10_000_000}})
        assert ms["TranscodingUrl"].endswith("?StashResolution=STANDARD_HD")

    def test_1080p_transcode_url_has_no_resolution(self, client):
        scene = make_scene(scene_id="79", video_codec="mpeg4", fmt="avi")
        encoded, ms = _post(client, scene, {"MaxStreamingBitrate": 104857600})
        assert ms["TranscodingUrl"] == f"/Videos/{encoded}/master.m3u8"


def _mock_stream():
    r = MagicMock()
    r.status_code = 200
    r.headers = {"content-type": "video/x-matroska"}

    async def it(chunk_size=8192):
        yield b"mkv-bytes"
    r.aiter_bytes = it
    r.aclose = AsyncMock()
    return r


class TestStreamEndpoints:
    def test_static_true_passes_mkv_through(self, client):
        scene = make_scene(scene_id="77", video_codec="h264", fmt="matroska")
        encoded = encode_id("scene", "77")
        build = MagicMock(return_value=MagicMock())
        with patch("core.stash_client.get_scene", new=AsyncMock(return_value=scene)), \
             patch("api.stream_routes.stream_client.build_request", new=build), \
             patch("api.stream_routes.stream_client.send", new=AsyncMock(return_value=_mock_stream())):
            r = client.get(f"/videos/{encoded}/stream?static=true", follow_redirects=False)
        assert r.status_code == 200
        assert r.content == b"mkv-bytes"
        assert build.call_args[0][1].endswith("/scene/77/stream")

    def test_mkv_without_static_still_redirects_to_hls(self, client):
        scene = make_scene(scene_id="77", video_codec="h264", fmt="matroska")
        encoded = encode_id("scene", "77")
        with patch("core.stash_client.get_scene", new=AsyncMock(return_value=scene)):
            r = client.get(f"/videos/{encoded}/stream", follow_redirects=False)
        assert r.status_code == 302 and "master.m3u8" in r.headers["location"]

    def test_master_playlist_and_segments_carry_resolution(self, client):
        scene = make_scene(scene_id="78", video_codec="hevc", fmt="avi", width=3840, height=2160)
        encoded = encode_id("scene", "78")
        pl = MagicMock(status_code=200, text="#EXTM3U\n#EXTINF:2.0,\n0.ts?resolution=FULL_HD\n#EXT-X-ENDLIST\n")
        get = AsyncMock(return_value=pl)
        with patch("core.stash_client.get_scene", new=AsyncMock(return_value=scene)), \
             patch("api.stream_routes.stream_client.get", new=get):
            r = client.get(f"/videos/{encoded}/master.m3u8?StashResolution=FULL_HD")
        assert get.call_args[0][0].endswith("/scene/78/stream.m3u8?resolution=FULL_HD")
        assert "/hls/0.ts?resolution=FULL_HD" in r.text

        build = MagicMock(return_value=MagicMock())
        with patch("api.stream_routes.stream_client.build_request", new=build), \
             patch("api.stream_routes.stream_client.send", new=AsyncMock(return_value=_mock_stream())):
            client.get(f"/videos/{encoded}/hls/0.ts?resolution=FULL_HD")
        assert build.call_args[0][1].endswith("/scene/78/stream.m3u8/0.ts?resolution=FULL_HD")

    def test_bogus_resolution_ignored(self, client):
        scene = make_scene(scene_id="78", video_codec="hevc", fmt="avi")
        encoded = encode_id("scene", "78")
        pl = MagicMock(status_code=200, text="#EXTM3U\n0.ts\n")
        get = AsyncMock(return_value=pl)
        with patch("core.stash_client.get_scene", new=AsyncMock(return_value=scene)), \
             patch("api.stream_routes.stream_client.get", new=get):
            client.get(f"/videos/{encoded}/master.m3u8?StashResolution=../../x")
        assert get.call_args[0][0].endswith("/scene/78/stream.m3u8")


# ── CodecProfile conditions (direct_play_verdict) ─────────────────────────────

from core.device_profile import direct_play_verdict  # noqa: E402

# Shaped like Jellyfin for Android TV on an 8-bit, HDR10-only TV.
HDR10_TV = {
    "DirectPlayProfiles": [{"Type": "Video", "Container": "mp4,mkv,ts",
                            "VideoCodec": "h264,hevc", "AudioCodec": "aac,ac3,eac3"}],
    "CodecProfiles": [
        {"Type": "Video", "Codec": "hevc", "Conditions": [
            {"Condition": "EqualsAny", "Property": "VideoProfile", "Value": "main", "IsRequired": False},
            {"Condition": "LessThanEqual", "Property": "VideoBitDepth", "Value": "8", "IsRequired": False},
            {"Condition": "EqualsAny", "Property": "VideoRangeType", "Value": "SDR|HDR10|HLG", "IsRequired": False},
        ]},
        {"Type": "Video", "Codec": "h264", "Conditions": [
            {"Condition": "LessThanEqual", "Property": "VideoLevel", "Value": "51", "IsRequired": False},
        ]},
        {"Type": "VideoAudio", "Codec": "eac3,ac3", "Conditions": [
            {"Condition": "LessThanEqual", "Property": "AudioChannels", "Value": "2", "IsRequired": False},
        ]},
    ],
}


def _info(**video):
    base = {"codec": "hevc", "profile": "Main", "bit_depth": 8, "range_type": "SDR", "level": 120}
    base.update(video)
    return {"video": base, "audio": {"codec": "aac", "channels": 2}}


class TestConditions:
    def test_8bit_sdr_hevc_allowed(self):
        assert direct_play_verdict(HDR10_TV, "mp4", "hevc", "aac", info=_info())[0] is True

    def test_10bit_hevc_blocked(self):
        ok, reason = direct_play_verdict(HDR10_TV, "mp4", "hevc", "aac",
                                         info=_info(profile="Main 10", bit_depth=10))
        assert ok is False and "VideoBitDepth" in reason and "VideoProfile" in reason

    def test_profile5_dolby_vision_blocked(self):
        ok, reason = direct_play_verdict(HDR10_TV, "mkv", "hevc", "aac", info=_info(range_type="DOVI"))
        assert ok is False and "VideoRangeType" in reason

    def test_dolby_vision_with_hdr10_base_plays_on_hdr10_display(self):
        assert direct_play_verdict(HDR10_TV, "mkv", "hevc", "aac",
                                   info=_info(range_type="DOVIWithHDR10"))[0] is True

    def test_dolby_vision_with_hdr10_blocked_on_sdr_only_display(self):
        sdr_only = {**HDR10_TV, "CodecProfiles": [{"Type": "Video", "Codec": "hevc", "Conditions": [
            {"Condition": "EqualsAny", "Property": "VideoRangeType", "Value": "SDR"}]}]}
        assert direct_play_verdict(sdr_only, "mkv", "hevc", "aac",
                                   info=_info(range_type="DOVIWithHDR10"))[0] is False

    def test_h264_level_condition_only_applies_to_h264(self):
        assert direct_play_verdict(HDR10_TV, "mp4", "h264", "aac",
                                   info=_info(codec="h264", level=52))[0] is False
        assert direct_play_verdict(HDR10_TV, "mp4", "h264", "aac",
                                   info=_info(codec="h264", level=41))[0] is True

    def test_audio_channel_condition(self):
        info = {"video": {"codec": "h264", "level": 41}, "audio": {"codec": "eac3", "channels": 6}}
        ok, reason = direct_play_verdict(HDR10_TV, "mkv", "h264", "eac3", info=info)
        assert ok is False and "AudioChannels" in reason

    def test_unknown_values_pass_unless_required(self):
        assert direct_play_verdict(HDR10_TV, "mp4", "hevc", "aac", info=None)[0] is True
        required = {**HDR10_TV, "CodecProfiles": [{"Type": "Video", "Codec": "hevc", "Conditions": [
            {"Condition": "LessThanEqual", "Property": "VideoBitDepth", "Value": "8", "IsRequired": True}]}]}
        assert direct_play_verdict(required, "mp4", "hevc", "aac", info=None)[0] is False

    def test_apply_conditions_gate_the_profile(self):
        gated = {**HDR10_TV, "CodecProfiles": [{
            "Type": "Video", "Codec": "h264",
            "ApplyConditions": [{"Condition": "GreaterThanEqual", "Property": "Width", "Value": "1900"}],
            "Conditions": [{"Condition": "LessThanEqual", "Property": "RefFrames", "Value": "4"}]}]}
        small = {"video": {"codec": "h264", "width": 1280, "ref_frames": 8}}
        large = {"video": {"codec": "h264", "width": 1920, "ref_frames": 8}}
        assert direct_play_verdict(gated, "mp4", "h264", "aac", info=small)[0] is True
        assert direct_play_verdict(gated, "mp4", "h264", "aac", info=large)[0] is False

    def test_stash_fields_fill_in_without_probe(self):
        capped = {**HDR10_TV, "CodecProfiles": [{"Type": "Video", "Conditions": [
            {"Condition": "LessThanEqual", "Property": "Height", "Value": "1080"}]}]}
        assert direct_play_verdict(capped, "mp4", "h264", "aac", stash_file={"height": 2160})[0] is False

    def test_no_direct_play_profiles_is_no_verdict(self):
        assert direct_play_verdict({"DirectPlayProfiles": []}, "mp4", "h264", "aac")[0] is None
        assert direct_play_verdict(None, "mp4", "h264", "aac")[0] is None

    def test_container_not_listed_reason(self):
        ok, reason = direct_play_verdict(HDR10_TV, "avi", "h264", "aac")
        assert ok is False and "not in DirectPlayProfiles" in reason


# jellyfin-web 12.4 in Chrome, from a real log (abridged).
WEB_CHROME = {"DirectPlayProfiles": [
    {"Container": "webm", "Type": "Video", "VideoCodec": "vp8,vp9,av1", "AudioCodec": "vorbis,opus"},
    {"Container": "mp4,m4v", "Type": "Video", "VideoCodec": "h264,hevc,vp9,av1",
     "AudioCodec": "aac,mp3,mp2,opus,flac,vorbis"},
]}


def _media_info(scene_id="90", bit_depth=10, range_type="SDR", profile="Main 10"):
    return {"video": {"codec": "hevc", "profile": profile, "bit_depth": bit_depth, "range_type": range_type,
                      "range": "SDR" if range_type == "SDR" else "HDR", "level": 150},
            "audio": {"codec": "aac", "channels": 6, "sample_rate": 48000}}


class TestProfileOnBrowserSafeFiles:
    """Browser-safe files (mp4/h264/hevc) used to direct-play to every client
    unchecked; a client's DeviceProfile can now rule them out."""

    def test_10bit_hevc_mp4_transcodes_on_8bit_tv(self, client, monkeypatch):
        from core import media_probe

        async def probe(scene, timeout=None):
            return _media_info()
        monkeypatch.setattr(media_probe, "get_info", probe)
        scene = make_scene(scene_id="90", video_codec="hevc", fmt="mp4")
        encoded, ms = _post(client, scene, {"DeviceProfile": HDR10_TV})
        assert ms["SupportsDirectPlay"] is False
        assert ms["TranscodingUrl"].startswith(f"/Videos/{encoded}/master.m3u8")
        video = next(s for s in ms["MediaStreams"] if s["Type"] == "Video")
        assert video["BitDepth"] == 10 and video["Profile"] == "Main 10"

    def test_8bit_hevc_mp4_still_direct_plays(self, client, monkeypatch):
        from core import media_probe

        async def probe(scene, timeout=None):
            return _media_info(bit_depth=8, profile="Main")
        monkeypatch.setattr(media_probe, "get_info", probe)
        scene = make_scene(scene_id="91", video_codec="hevc", fmt="mp4")
        _, ms = _post(client, scene, {"DeviceProfile": HDR10_TV})
        assert ms["SupportsDirectPlay"] is True and "TranscodingUrl" not in ms

    def test_ac3_mp4_transcodes_in_browser(self, client):
        scene = make_scene(scene_id="92", video_codec="h264", fmt="mp4")
        scene["files"][0]["audio_codec"] = "ac3"
        _, ms = _post(client, scene, {"DeviceProfile": WEB_CHROME})
        assert ms["SupportsDirectPlay"] is False and "master.m3u8" in ms["TranscodingUrl"]

    def test_mov_direct_plays_in_browser(self, client):
        scene = make_scene(scene_id="93", video_codec="h264", fmt="mov")
        _, ms = _post(client, scene, {"DeviceProfile": WEB_CHROME})
        assert ms["SupportsDirectPlay"] is True

    def test_empty_direct_play_list_is_unchanged(self, client):
        scene = make_scene(scene_id="94", video_codec="hevc", fmt="mp4")
        _, ms = _post(client, scene, {"DeviceProfile": {"Name": "Direct play all", "DirectPlayProfiles": []}})
        assert ms["SupportsDirectPlay"] is True

    def test_no_profile_never_probes(self, client, monkeypatch):
        from core import media_probe
        called = []

        async def probe(scene, timeout=None):
            called.append(scene["id"])
            return None
        monkeypatch.setattr(media_probe, "get_info", probe)
        _post(client, make_scene(scene_id="95", video_codec="h264", fmt="mp4"), {})
        assert called == []

    def test_cached_probe_enriches_item_details(self, client):
        from core import media_probe
        scene = make_scene(scene_id="96", video_codec="hevc", fmt="mp4")
        media_probe._load_cache()["96"] = {"sig": media_probe._file_signature(scene["files"][0]),
                                           "info": _media_info(range_type="HDR10")}
        encoded = encode_id("scene", "96")
        with patch("core.stash_client.get_scene", new=AsyncMock(return_value=scene)):
            r = client.get(f"/items/{encoded}")
        video = next(s for s in r.json()["MediaSources"][0]["MediaStreams"] if s["Type"] == "Video")
        audio = next(s for s in r.json()["MediaSources"][0]["MediaStreams"] if s["Type"] == "Audio")
        assert video["VideoRangeType"] == "HDR10" and video["VideoRange"] == "HDR"
        assert audio["Channels"] == 6
