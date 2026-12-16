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
