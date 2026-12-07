"""Secret handling: the Stash API key (and other credentials) never reach a log,
an FFmpeg log, a URL the proxy builds, or anything sent to a client.

Covers core/redact.py (redaction, the logging filter, header auth helpers) and
the call sites that used to put ``?apikey=`` into URLs.
"""
import asyncio
import io
import logging
import os
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

import config
from core import redact as R
from core.redact import (
    MASK, RedactingFilter, ffmpeg_stash_input, install_log_redaction,
    open_redacting_log, redact, stash_auth_hook, stash_http_client, strip_apikey,
)
from core.jellyfin_mapper import encode_id
from tests.conftest import TEST_API_KEY, make_scene

# Shaped like a real Stash key (a JWT).
KEY = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJ1aWQiOiJhZG1pbiJ9.s3cr3tS1gnatur3"
PROXY_KEY = TEST_API_KEY  # conftest sets config.PROXY_API_KEY to this


@pytest.fixture
def stash_key(monkeypatch):
    monkeypatch.setattr(config, "STASH_API_KEY", KEY)
    return KEY


@pytest.fixture
def capture():
    """A logger whose only handler carries the redacting filter (like main.py's)."""
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
    handler.addFilter(R.REDACTING_FILTER)
    lg = logging.getLogger("tests.redact.capture")
    lg.handlers, lg.propagate = [handler], False
    lg.setLevel(logging.DEBUG)
    yield lg, stream
    lg.handlers = []


def _assert_clean(text: str):
    assert KEY not in text
    assert PROXY_KEY not in text


# ── redact() ──────────────────────────────────────────────────────────────────

class TestRedactText:
    @pytest.mark.parametrize("text", [
        "GET http://stash:9999/scene/1/stream?apikey=abc123def456",
        "GET http://stash:9999/scene/1/stream?start=5&ApiKey=abc123def456&x=1",
        "/Videos/1/stream?api_key=abc123def456&Static=true",
        "/Videos/1/stream?API_KEY=abc123def456",
        "/socket?token=abc123def456",
        "ApiKey: abc123def456",
        "X-Emby-Token: abc123def456",
        "x-mediabrowser-token: abc123def456",
        'Authorization: MediaBrowser Client="Android", Token="abc123def456"',
        "Authorization: Bearer abc123def456",
        "{'ApiKey': 'abc123def456', 'Accept': '*/*'}",
        '{"AccessToken": "abc123def456"}',
        '{"password": "abc123def456"}',
        "-headers ApiKey: abc123def456\r\n -i http://stash/scene/1/stream",
    ])
    def test_masks_keyed_values(self, text):
        out = redact(text)
        assert "abc123def456" not in out
        assert MASK in out

    def test_masks_bare_configured_key(self, stash_key):
        out = redact(f"Input #0, mov, from 'something {KEY} odd'")
        assert KEY not in out and MASK in out

    def test_masks_url_encoded_key(self, monkeypatch):
        monkeypatch.setattr(config, "STASH_API_KEY", "a+b/c=d?e&f")
        out = redact("x=1&k=a%2Bb%2Fc%3Dd%3Fe%26f")
        assert "a%2Bb%2Fc%3Dd%3Fe%26f" not in out

    def test_masks_proxy_key_and_password_literals(self, stash_key, monkeypatch):
        monkeypatch.setattr(config, "SJS_PASSWORD", "hunter2hunter2")
        out = redact(f"{PROXY_KEY} and hunter2hunter2")
        assert PROXY_KEY not in out and "hunter2hunter2" not in out

    def test_preserves_unrelated_text(self, stash_key):
        text = ("LiveTV feeder: channel 'ch_1' scene id=42 seek=1.0s "
                "-filter_complex [0:v]scale=608:1080,pad=1920:1080 -map 0:a:0? next_token=keep")
        assert redact(text) == text

    def test_idempotent(self, stash_key):
        once = redact(f"?apikey={KEY}&api_key={PROXY_KEY}")
        assert redact(once) == once

    def test_non_string_input(self, stash_key):
        assert KEY not in redact({"STASH_API_KEY": KEY})
        assert redact(None) == ""


# ── logging filter ────────────────────────────────────────────────────────────

class TestRedactingFilter:
    def test_fstring_message(self, capture, stash_key):
        lg, out = capture
        lg.info(f"Stream request initiated -> URL: http://stash/scene/1/stream?apikey={KEY}")
        _assert_clean(out.getvalue())
        assert "apikey=***" in out.getvalue()

    def test_percent_args(self, capture, stash_key):
        lg, out = capture
        lg.debug("headers=%s url=%s", {"ApiKey": KEY}, f"/x?api_key={PROXY_KEY}")
        _assert_clean(out.getvalue())

    def test_exception_message_and_traceback(self, capture, stash_key):
        lg, out = capture
        req = httpx.Request("GET", f"http://stash:9999/scene/1/stream?apikey={KEY}")
        resp = httpx.Response(500, request=req)
        try:
            resp.raise_for_status()
        except httpx.HTTPStatusError as e:
            assert KEY in str(e)  # the library really does embed the URL
            lg.error(f"Stream passthrough failed: {e}")
            lg.exception("Server Error during GET /videos/1/stream")
        text = out.getvalue()
        _assert_clean(text)
        assert "Traceback" in text and "HTTPStatusError" in text

    def test_logging_config_object_never_shows_key(self, capture, stash_key, monkeypatch):
        monkeypatch.setattr(config, "SJS_PASSWORD", "s3cretPassw0rd")
        lg, out = capture
        settings = {k: getattr(config, k) for k in dir(config) if k.isupper()}
        lg.info("Loaded config: %s", settings)
        lg.info(f"Loaded config: {settings!r}")
        lg.debug(vars(config))
        text = out.getvalue()
        _assert_clean(text)
        assert "s3cretPassw0rd" not in text

    def test_uvicorn_and_hypercorn_access_records(self, stash_key):
        """install_log_redaction covers server loggers that own their handlers."""
        streams = {}
        for name in ("uvicorn.access", "hypercorn.access"):
            lg = logging.getLogger(name)
            s = io.StringIO()
            lg.handlers, lg.propagate = [logging.StreamHandler(s)], False
            lg.setLevel(logging.INFO)
            streams[name] = (lg, s)
        try:
            install_log_redaction()
            path = f"/Videos/1/stream?api_key={PROXY_KEY}&apikey={KEY}"
            # uvicorn's access format (positional args)
            streams["uvicorn.access"][0].info(
                '%s - "%s %s HTTP/%s" %d', "10.0.0.5:51234", "GET", path, "1.1", 200)
            # hypercorn's access format (a mapping of atoms)
            streams["hypercorn.access"][0].info(
                '%(h)s "%(r)s" %(s)s', {"h": "10.0.0.5", "r": f"GET {path} HTTP/1.1", "s": 200})
            for _, s in streams.values():
                text = s.getvalue()
                assert text and KEY not in text and PROXY_KEY not in text
        finally:
            for lg, _ in streams.values():
                lg.handlers, lg.propagate = [], True
                lg.setLevel(logging.NOTSET)

    def test_install_covers_root_handlers(self):
        root = logging.getLogger()
        h = logging.StreamHandler(io.StringIO())
        root.addHandler(h)
        try:
            install_log_redaction()
            assert R.REDACTING_FILTER in h.filters
            install_log_redaction()  # idempotent
            assert h.filters.count(R.REDACTING_FILTER) == 1
        finally:
            root.removeHandler(h)

    def test_main_routes_hypercorn_through_root(self):
        """main.py hands hypercorn logger objects, so no private unfiltered handler."""
        src = open(os.path.join(config.SCRIPT_DIR, "main.py"), encoding="utf-8").read()
        assert 'hypercorn_config.errorlog = logging.getLogger("hypercorn.error")' in src
        assert "hypercorn_config.accesslog = None" in src
        assert "install_log_redaction()" in src


# ── FFmpeg ────────────────────────────────────────────────────────────────────

def _assert_key_only_in_headers(cmd: list, key: str):
    http_inputs = [i for i, t in enumerate(cmd) if t == "-i" and str(cmd[i + 1]).startswith("http")]
    assert http_inputs, "expected at least one HTTP input"
    for i in http_inputs:
        url = cmd[i + 1]
        assert key not in url and "apikey" not in url.lower()
        assert cmd[i - 2] == "-headers", "header option must sit right before its -i"
        assert cmd[i - 1] == f"ApiKey: {key}\r\n"
    assert cmd.count("-headers") == len(http_inputs)
    assert key not in R.redact(" ".join(cmd))


class TestFFmpegCommands:
    def test_stash_input_without_key_has_no_headers(self):
        assert ffmpeg_stash_input("http://s/scene/1/stream") == ["-i", "http://s/scene/1/stream"]

    def test_vertical_composite_cmd(self, stash_key):
        from api.vertical_engine import build_composite_cmd
        cmd = build_composite_cmd("ffmpeg", "1", "2", "3", 12.0, "out",
                                  left_seek=1.0, right_seek=2.0, duration=30.0)
        _assert_key_only_in_headers(cmd, KEY)

    def test_vertical_audio_cmd(self, stash_key):
        from api.vertical_engine import build_audio_cmd
        _assert_key_only_in_headers(build_audio_cmd("ffmpeg", "2", 5.0, "out"), KEY)

    async def test_live_tv_feeder_cmds(self, stash_key, monkeypatch):
        import api.live_tv_engine as lte
        cmds = []

        class _Proc:
            pid, returncode = 1, 0
            stderr = asyncio.StreamReader()
            stderr.feed_eof()

            async def wait(self):
                return 0

        async def fake_exec(*cmd, **kw):
            cmds.append(list(cmd))
            return _Proc()

        class _Backend:
            def sub_outputs(self):
                return ("vout", "aout")

            async def wait_master_audio_attached(self, timeout=15.0):
                return True

        monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
        mgr = lte._FFmpegChannelManager()
        await mgr._feed_one_scene("cid", "77", _Backend(), "http://localhost:9999",
                                  "ffmpeg", 3.0, 60.0)
        assert len(cmds) >= 2  # video + audio subs
        for cmd in cmds:
            if any(str(t).startswith("http") for t in cmd):
                _assert_key_only_in_headers(cmd, KEY)

    async def test_stderr_lines_are_redacted(self, stash_key):
        from api.live_tv_engine import _iter_stderr_lines
        reader = asyncio.StreamReader()
        reader.feed_data(
            f"Input #0, mov,mp4, from 'http://stash:9999/scene/1/stream?apikey={KEY}':\r"
            f"  ApiKey: {KEY}\n".encode())
        reader.feed_eof()
        lines = [line async for line in _iter_stderr_lines(reader)]
        assert len(lines) == 2
        assert all(KEY not in line for line in lines)

    def test_session_log_file_is_redacted(self, stash_key, tmp_path):
        path = tmp_path / "ch.log"
        fh = open_redacting_log(str(path))
        fh.write(f"master cmd: ffmpeg -headers ApiKey: {KEY}\r\n -i http://s/x?apikey={KEY}\n")
        fh.flush()
        fh.close()
        text = path.read_text(encoding="utf-8")
        assert KEY not in text and "master cmd" in text


# ── header auth for the proxy's own HTTP requests ─────────────────────────────

class TestStashHeaderAuth:
    async def test_hook_adds_key_for_stash_only(self, stash_key):
        to_stash = httpx.Request("GET", "http://localhost:9999/scene/1/screenshot")
        await stash_auth_hook(to_stash)
        assert to_stash.headers["ApiKey"] == KEY

        elsewhere = httpx.Request("GET", "http://tunarr:8000/logo.png", headers={"ApiKey": "leak"})
        await stash_auth_hook(elsewhere)
        assert "apikey" not in elsewhere.headers

    async def test_client_never_forwards_key_across_redirect(self, stash_key):
        seen = []

        def handler(request: httpx.Request):
            seen.append((str(request.url), request.headers.get("ApiKey")))
            if request.url.host == "localhost":
                return httpx.Response(302, headers={"Location": "http://cdn.example/img.png"})
            return httpx.Response(200, content=b"img")

        async with stash_http_client(transport=httpx.MockTransport(handler),
                                     follow_redirects=True) as client:
            r = await client.get("http://localhost:9999/tag/1/image")
        assert r.status_code == 200
        assert seen[0] == ("http://localhost:9999/tag/1/image", KEY)
        assert seen[1] == ("http://cdn.example/img.png", None)
        assert all(KEY not in url for url, _ in seen)

    def test_strip_apikey(self):
        assert strip_apikey("http://s/scene/1/sprite?t=5&apikey=abc") == "http://s/scene/1/sprite?t=5"
        assert strip_apikey("http://s/x?API_KEY=abc") == "http://s/x"
        assert strip_apikey("http://s/x") == "http://s/x"


# ── nothing keyed reaches a client ────────────────────────────────────────────

def _mock_stream_response(body=b"bytes"):
    r = MagicMock()
    r.status_code = 200
    r.headers = {"content-type": "video/mp4"}
    async def _aiter(chunk_size=8192):
        yield body
    r.aiter_bytes = _aiter
    r.aclose = AsyncMock()
    return r


@pytest.fixture
def download_client():
    from api import stream_routes
    app = Starlette(routes=[Route("/items/{item_id}/download", stream_routes.endpoint_stream)])
    return TestClient(app)


class TestNothingKeyedReachesClients:
    def test_hls_playlist_rewrite_never_emits_key(self, client, stash_key, monkeypatch):
        monkeypatch.setattr(config, "ENABLE_FORCED_TRANSCODE", True)
        scene = make_scene(scene_id="123", video_codec="h264", fmt="mp4")
        playlist = MagicMock(status_code=200, text=(
            "#EXTM3U\n"
            f'#EXT-X-MAP:URI="http://localhost:9999/scene/123/init.mp4?apikey={KEY}"\n'
            "#EXTINF:6.0,\n"
            f"http://localhost:9999/scene/123/stream.m3u8/0.ts?resolution=ORIGINAL&apikey={KEY}\n"
            "#EXT-X-ENDLIST\n"))
        get = AsyncMock(return_value=playlist)
        with patch("core.stash_client.get_scene", new=AsyncMock(return_value=scene)), \
             patch("api.stream_routes.stream_client.get", new=get):
            r = client.get(f"/videos/{encode_id('scene', '123')}/master.m3u8")
        assert r.status_code == 200
        assert KEY not in r.text and "apikey" not in r.text.lower()
        assert "/hls/0.ts" in r.text
        assert KEY not in get.call_args.args[0]  # upstream URL is key-free too

    def test_download_is_proxied_not_redirected(self, download_client, stash_key):
        scene = make_scene(scene_id="123", video_codec="h264", fmt="mp4")
        built = {}

        def fake_build(method, url, headers=None):
            built.update(method=method, url=url, headers=headers or {})
            return MagicMock()

        with patch("core.stash_client.get_scene", new=AsyncMock(return_value=scene)), \
             patch("api.stream_routes.stream_client.build_request", side_effect=fake_build), \
             patch("api.stream_routes.stream_client.send",
                   new=AsyncMock(return_value=_mock_stream_response())):
            r = download_client.get(f"/items/{encode_id('scene', '123')}/download",
                                    headers={"X-Emby-Token": PROXY_KEY, "Cookie": "ui_session=abc"},
                                    follow_redirects=False)
        assert r.status_code == 200
        assert "location" not in r.headers
        assert "attachment" in r.headers.get("content-disposition", "")
        assert KEY not in built["url"] and "apikey" not in built["url"]
        # The client's own proxy credentials are not forwarded to Stash.
        assert not {k.lower() for k in built["headers"]} & {"x-emby-token", "authorization", "cookie"}

    def test_stream_passthrough_url_is_key_free(self, client, stash_key):
        scene = make_scene(scene_id="123", video_codec="h264", fmt="mp4")
        built = {}
        with patch("core.stash_client.get_scene", new=AsyncMock(return_value=scene)), \
             patch("api.stream_routes.stream_client.build_request",
                   side_effect=lambda m, u, headers=None: built.update(url=u) or MagicMock()), \
             patch("api.stream_routes.stream_client.send",
                   new=AsyncMock(return_value=_mock_stream_response())):
            r = client.get(f"/videos/{encode_id('scene', '123')}/stream?StartTimeTicks=50000000")
        assert r.status_code == 200
        assert "start=5.0" in built["url"] and KEY not in built["url"]

    def test_vertical_fallback_is_proxied_not_redirected(self, client, stash_key, monkeypatch):
        from api.vertical_engine import _vertical_manager
        monkeypatch.setattr(config, "ENABLE_VERTICAL_MULTI", True)
        scene = make_scene(scene_id="123", video_codec="h264", fmt="mp4")
        built = {}
        with patch("core.stash_client.get_scene", new=AsyncMock(return_value=scene)), \
             patch.object(_vertical_manager, "ensure", new=AsyncMock(return_value=False)), \
             patch("api.stream_routes.stream_client.build_request",
                   side_effect=lambda m, u, headers=None: built.update(url=u) or MagicMock()), \
             patch("api.stream_routes.stream_client.send",
                   new=AsyncMock(return_value=_mock_stream_response())):
            r = client.get(f"/videos/{encode_id('vscene', '123')}/stream", follow_redirects=False)
        assert r.status_code == 200
        assert "location" not in r.headers
        assert KEY not in built["url"]

    async def test_live_tv_logo_and_icons_are_key_free(self, stash_key, monkeypatch):
        import api.live_tv_data as ltd
        cfg = {"tvg_id": "ch_k", "name": "K", "number": "5001", "stash_type": "tag",
               "source_ids": ["9"], "order": 0}
        monkeypatch.setattr(ltd, "_channels_config", [cfg])
        monkeypatch.setitem(ltd._stash_channels_cache, "data", None)
        monkeypatch.setitem(ltd._stash_channels_cache, "ts", 0.0)
        tags = [{"id": "9", "name": "T", "image_path": f"http://localhost:9999/tag/9/image?t=1&apikey={KEY}"}]
        with patch("core.stash_client.get_all_tags", new=AsyncMock(return_value=tags)):
            channels = await ltd._get_stash_channels()
        ch = next(c for c in channels if c["tvg_id"] == "ch_k")
        assert ch["logo"] and KEY not in ch["logo"]
        assert KEY not in ltd._stash_screenshot_url("42")

    def test_guide_scene_picker_thumbs_use_proxy_route(self, stash_key, monkeypatch):
        import api.live_tv_admin_routes as admin
        monkeypatch.setitem(admin._stash_channels_cache, "data", [{"tvg_id": "ch_k"}])
        scenes = [{"id": "42", "title": "S", "duration_sec": 60}]
        monkeypatch.setattr(admin, "_fetch_scenes_for_stash_channel", AsyncMock(return_value=scenes))
        app = Starlette(routes=[Route("/api/livetv/channel-scenes/{tvg_id}", admin.endpoint_channel_scenes)])
        r = TestClient(app).get("/api/livetv/channel-scenes/ch_k")
        assert r.status_code == 200
        assert r.json()["scenes"][0]["thumb"] == "/api/livetv/scene/42/screenshot"
        assert KEY not in r.text


# ── settings UI / log viewer ──────────────────────────────────────────────────

@pytest.fixture
def ui_client(monkeypatch):
    from api import ui_routes
    monkeypatch.setattr(config, "save_config", lambda: None)
    app = Starlette(routes=[
        Route("/api/config", ui_routes.api_get_config, methods=["GET"]),
        Route("/api/config", ui_routes.api_post_config, methods=["POST"]),
        Route("/api/logs", ui_routes.api_get_logs, methods=["GET"]),
    ])
    return TestClient(app)


class TestSettingsAndLogs:
    def test_settings_load_never_shows_stash_key(self, ui_client, stash_key, monkeypatch):
        monkeypatch.setattr(config, "SJS_PASSWORD", "s3cretPassw0rd")
        r = ui_client.get("/api/config")
        assert r.status_code == 200
        assert KEY not in r.text and "s3cretPassw0rd" not in r.text
        assert r.json()["config"]["STASH_API_KEY"] == "***redacted***"  # "a key is set"

    def test_settings_save_logs_nothing_secret(self, ui_client, stash_key, caplog):
        # caplog's handler has no redacting filter: this checks the code itself
        # never logs the submitted key, not just that the safety net masks it.
        with caplog.at_level(logging.DEBUG):
            r = ui_client.post("/api/config", json={
                "STASH_API_KEY": "brand-new-key-0123456789", "NOT_A_REAL_KEY": "x"})
        assert r.status_code == 200
        assert config.STASH_API_KEY == "brand-new-key-0123456789"
        assert "brand-new-key-0123456789" not in caplog.text
        assert KEY not in caplog.text

    def test_settings_save_keeps_key_on_redacted_placeholder(self, ui_client, stash_key):
        ui_client.post("/api/config", json={"STASH_API_KEY": "***redacted***"})
        assert config.STASH_API_KEY == KEY

    def test_log_viewer_redacts_old_log_lines(self, ui_client, stash_key):
        path = os.path.join(config.LOG_DIR, config.LOG_FILE)
        with open(path, "w", encoding="utf-8") as f:
            f.write(f"2026-01-01 00:00:00,000 [DEBUG] api.stream_routes: Stream request -> "
                    f"URL: http://stash/scene/1/stream?apikey={KEY}\n")
        r = ui_client.get("/api/logs")
        assert r.status_code == 200 and r.json()["entries"]
        assert KEY not in r.text


# ── key change at runtime (settings save / config reload, no restart) ────────

NEW_KEY = "eyJhbGciOiJIUzI1NiJ9.eyJ1aWQiOiJyb3RhdGVkIn0.n3wS1gnatur3AfterRotation"


class TestKeyRotation:
    async def _assert_new_key_in_use(self, old_key):
        # httpx hook: header carries the new key.
        req = httpx.Request("GET", "http://localhost:9999/scene/1/screenshot")
        await stash_auth_hook(req)
        assert req.headers["ApiKey"] == NEW_KEY
        # FFmpeg: -headers carries the new key.
        tokens = ffmpeg_stash_input("http://localhost:9999/scene/1/stream")
        assert tokens[:2] == ["-headers", f"ApiKey: {NEW_KEY}\r\n"]
        assert all(old_key not in t for t in tokens)
        # GraphQL client headers too.
        from core.stash_client import _StashConnectionManager
        assert _StashConnectionManager().get_headers()["ApiKey"] == NEW_KEY

    async def test_settings_save_new_key_masked_and_used(self, ui_client, stash_key, capture):
        lg, stream = capture
        lg.info(f"before change: {KEY}")  # primes the old key
        r = ui_client.post("/api/config", json={"STASH_API_KEY": NEW_KEY})
        assert r.status_code == 200 and config.STASH_API_KEY == NEW_KEY

        lg.info(f"bare new key {NEW_KEY} and url http://s/x?k={NEW_KEY}")
        lg.info("old key after rotation %s", KEY)
        out = stream.getvalue()
        assert NEW_KEY not in out and KEY not in out
        assert out.count(MASK) >= 4
        await self._assert_new_key_in_use(KEY)

    async def test_config_reload_new_key_masked_and_used(self, stash_key, capture, tmp_path, monkeypatch):
        lg, stream = capture
        redact(KEY)  # old key seen by this process
        conf = tmp_path / "stash_jellyfin_proxy.conf"
        conf.write_text(f"STASH_API_KEY = {NEW_KEY}\n", encoding="utf-8")
        monkeypatch.setattr(config, "CONFIG_FILE", str(conf))
        config.load_config_file()
        assert config.STASH_API_KEY == NEW_KEY

        lg.warning(f"reloaded, key is {NEW_KEY}; old was {KEY}")
        out = stream.getvalue()
        assert NEW_KEY not in out and KEY not in out
        await self._assert_new_key_in_use(KEY)

    def test_new_proxy_key_and_password_masked(self, capture, monkeypatch):
        lg, stream = capture
        monkeypatch.setattr(config, "PROXY_API_KEY", "rotated-proxy-key-5f2a9c")
        monkeypatch.setattr(config, "SJS_PASSWORD", "R0tatedPassw0rd")
        lg.info("p=rotated-proxy-key-5f2a9c x R0tatedPassw0rd")
        out = stream.getvalue()
        assert "rotated-proxy-key-5f2a9c" not in out and "R0tatedPassw0rd" not in out


# ── Range / seeking / resume through the proxied download & vertical fallback ─

_FILE = bytes(range(256)) * 4096  # 1 MiB


def _range_stash(seen: list):
    """Fake Stash: honours Range like a real file server; records what it got."""
    def handler(request: httpx.Request):
        seen.append(dict(request.headers))
        rng = request.headers.get("range")
        common = {"Accept-Ranges": "bytes", "Content-Type": "video/mp4"}
        if not rng:
            return httpx.Response(200, headers={**common, "Content-Length": str(len(_FILE))},
                                  content=_FILE)
        start, _, end = rng.removeprefix("bytes=").partition("-")
        start, end = int(start), int(end) if end else len(_FILE) - 1
        body = _FILE[start:end + 1]
        return httpx.Response(206, headers={
            **common, "Content-Length": str(len(body)),
            "Content-Range": f"bytes {start}-{end}/{len(_FILE)}"}, content=body)
    return handler


@pytest.fixture
def fake_stash_stream(monkeypatch):
    from api import stream_routes
    seen = []
    monkeypatch.setattr(stream_routes, "stream_client",
                        stash_http_client(transport=httpx.MockTransport(_range_stash(seen))))
    return seen


_CLIENT_HEADERS = {"Range": "bytes=1000-1999", "If-Range": '"etag-1"',
                   "X-Emby-Token": PROXY_KEY, "Authorization": f'MediaBrowser Token="{PROXY_KEY}"',
                   "Cookie": "ui_session=abc"}


def _assert_range_round_trip(r, seen):
    assert r.status_code == 206
    assert r.headers["content-range"] == f"bytes 1000-1999/{len(_FILE)}"
    assert r.headers["accept-ranges"] == "bytes"
    assert r.headers["content-length"] == "1000"
    assert r.content == _FILE[1000:2000]
    up = {k.lower(): v for k, v in seen[-1].items()}
    assert up["range"] == "bytes=1000-1999" and up["if-range"] == '"etag-1"'
    assert up["apikey"] == KEY  # ours, via the hook
    assert not {"x-emby-token", "authorization", "cookie"} & up.keys()


class TestProxiedRangeRequests:
    def test_download_forwards_range_and_returns_206(self, download_client, stash_key, fake_stash_stream):
        scene = make_scene(scene_id="123", video_codec="h264", fmt="mp4")
        with patch("core.stash_client.get_scene", new=AsyncMock(return_value=scene)):
            r = download_client.get(f"/items/{encode_id('scene', '123')}/download",
                                    headers=_CLIENT_HEADERS)
        _assert_range_round_trip(r, fake_stash_stream)
        assert "attachment" in r.headers["content-disposition"]

    def test_download_without_range_is_full_200(self, download_client, stash_key, fake_stash_stream):
        scene = make_scene(scene_id="123", video_codec="h264", fmt="mp4")
        with patch("core.stash_client.get_scene", new=AsyncMock(return_value=scene)):
            r = download_client.get(f"/items/{encode_id('scene', '123')}/download")
        assert r.status_code == 200
        assert r.headers["content-length"] == str(len(_FILE))
        assert r.headers["accept-ranges"] == "bytes"
        assert r.content == _FILE

    def test_vertical_fallback_forwards_range_and_returns_206(self, client, stash_key,
                                                              fake_stash_stream, monkeypatch):
        from api.vertical_engine import _vertical_manager
        monkeypatch.setattr(config, "ENABLE_VERTICAL_MULTI", True)
        scene = make_scene(scene_id="123", video_codec="h264", fmt="mp4")
        with patch("core.stash_client.get_scene", new=AsyncMock(return_value=scene)), \
             patch.object(_vertical_manager, "ensure", new=AsyncMock(return_value=False)):
            r = client.get(f"/videos/{encode_id('vscene', '123')}/stream", headers=_CLIENT_HEADERS)
        _assert_range_round_trip(r, fake_stash_stream)

    async def test_passthrough_streams_in_chunks(self, stash_key, monkeypatch):
        """The response is returned before the upstream body is read, and relayed in
        small chunks — the file is never buffered whole in memory."""
        from starlette.requests import Request
        from starlette.responses import StreamingResponse
        from api import stream_routes

        pulled = []

        class _Upstream(httpx.AsyncByteStream):
            async def __aiter__(self):
                for i in range(64):  # 64 x 64 KiB = 4 MiB
                    pulled.append(i)
                    yield b"\0" * 65536

        def handler(request):
            return httpx.Response(200, headers={"Content-Length": str(64 * 65536)}, stream=_Upstream())

        monkeypatch.setattr(stream_routes, "stream_client",
                            stash_http_client(transport=httpx.MockTransport(handler)))
        scope = {"type": "http", "method": "GET", "path": "/", "query_string": b"",
                 "headers": [(b"range", b"bytes=0-")]}
        resp = await stream_routes._stream_passthrough("http://localhost:9999/scene/1/stream",
                                                       Request(scope))
        assert isinstance(resp, StreamingResponse)
        assert pulled == []  # nothing read from Stash yet
        sizes = []
        async for chunk in resp.body_iterator:
            sizes.append(len(chunk))
            if len(sizes) == 3:
                break
        assert max(sizes) <= 8192 and len(pulled) <= 2  # 8 KiB relays, pulled on demand
