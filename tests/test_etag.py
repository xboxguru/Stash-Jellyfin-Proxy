"""ETag / 304: JSON lists, tagged images (answered locally) and untagged images
(revalidated by Stash)."""
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
from starlette.applications import Starlette
from starlette.responses import JSONResponse, PlainTextResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from core.etag import JsonETagMiddleware
from core.jellyfin_mapper import encode_id


def _app():
    async def items(request):
        return JSONResponse({"Items": [1, 2, 3]})

    async def text(request):
        return PlainTextResponse("hello")

    async def admin(request):
        return JSONResponse({"ok": True})

    return JsonETagMiddleware(Starlette(routes=[Route("/items", items), Route("/text", text),
                                                Route("/api/status", admin)]))


class TestJsonETag:
    def test_first_response_has_weak_etag(self):
        r = TestClient(_app()).get("/items")
        assert r.status_code == 200 and r.headers["etag"].startswith('W/"')
        assert r.headers["cache-control"] == "private, no-cache"
        assert r.json() == {"Items": [1, 2, 3]}

    def test_matching_if_none_match_gets_304(self):
        c = TestClient(_app())
        etag = c.get("/items").headers["etag"]
        r = c.get("/items", headers={"If-None-Match": etag})
        assert r.status_code == 304 and r.content == b"" and r.headers["etag"] == etag

    def test_strong_form_of_the_tag_also_matches(self):
        c = TestClient(_app())
        etag = c.get("/items").headers["etag"]
        assert c.get("/items", headers={"If-None-Match": etag.removeprefix("W/")}).status_code == 304

    def test_stale_tag_gets_full_body(self):
        r = TestClient(_app()).get("/items", headers={"If-None-Match": 'W/"old"'})
        assert r.status_code == 200 and r.json() == {"Items": [1, 2, 3]}

    def test_non_json_and_admin_api_untouched(self):
        c = TestClient(_app())
        assert "etag" not in c.get("/text").headers
        assert "etag" not in c.get("/api/status").headers

    def test_proxy_item_list_revalidates(self, client):
        from tests.conftest import make_scene
        scene = make_scene(scene_id="5")
        with patch("core.stash_client.get_scene", new=AsyncMock(return_value=scene)):
            first = client.get(f"/items/{encode_id('scene', '5')}")
            again = client.get(f"/items/{encode_id('scene', '5')}", headers={"If-None-Match": first.headers["etag"]})
        assert first.status_code == 200 and again.status_code == 304


def _upstream(status=200, headers=None, body=b"img"):
    r = MagicMock()
    r.status_code = status
    r.headers = httpx.Headers({"content-type": "image/jpeg", **(headers or {})})

    async def it(chunk_size=8192):
        yield body
    r.aiter_bytes = it
    r.aclose = AsyncMock()
    return r


class TestImageETag:
    def test_tagged_image_gets_long_cache_and_etag(self, client):
        url = f"/items/{encode_id('scene', '9')}/images/Primary?tag=abc"
        with patch("api.image_routes.image_client.send", new=AsyncMock(return_value=_upstream())):
            r = client.get(url)
        assert r.status_code == 200 and "immutable" in r.headers["cache-control"] and r.headers["etag"]

    def test_tagged_revalidation_never_touches_stash(self, client):
        url = f"/items/{encode_id('scene', '9')}/images/Primary?tag=abc"
        with patch("api.image_routes.image_client.send", new=AsyncMock(return_value=_upstream())):
            etag = client.get(url).headers["etag"]
        send = AsyncMock(return_value=_upstream())
        with patch("api.image_routes.image_client.send", new=send):
            r = client.get(url, headers={"If-None-Match": etag})
        assert r.status_code == 304
        send.assert_not_called()

    def test_new_tag_means_new_etag(self, client):
        base = f"/items/{encode_id('scene', '9')}/images/Primary"
        with patch("api.image_routes.image_client.send", new=AsyncMock(return_value=_upstream())):
            a = client.get(base + "?tag=one").headers["etag"]
            b = client.get(base + "?tag=two").headers["etag"]
        assert a != b

    def test_untagged_image_short_cache_and_stash_validators(self, client):
        url = f"/items/{encode_id('scene', '9')}/images/Primary"
        up = _upstream(headers={"etag": '"stash-1"', "last-modified": "Wed, 01 Jan 2026 00:00:00 GMT"})
        with patch("api.image_routes.image_client.send", new=AsyncMock(return_value=up)):
            r = client.get(url)
        assert r.headers["cache-control"] == "public, max-age=3600"
        assert r.headers["etag"] == '"stash-1"' and "last-modified" in r.headers

    def test_untagged_revalidation_forwards_to_stash(self, client):
        url = f"/items/{encode_id('scene', '9')}/images/Primary"
        build = MagicMock(return_value=MagicMock())
        with patch("api.image_routes.image_client.build_request", new=build), \
             patch("api.image_routes.image_client.send",
                   new=AsyncMock(return_value=_upstream(status=304, headers={"etag": '"stash-1"'}))):
            r = client.get(url, headers={"If-None-Match": '"stash-1"'})
        assert r.status_code == 304
        assert build.call_args.kwargs["headers"] == {"if-none-match": '"stash-1"'}


def test_admin_tag_image_route_still_proxies(client, monkeypatch):
    # The admin page's tag image goes through _proxy_image with the new signature.
    import config
    from starlette.testclient import TestClient as TC
    monkeypatch.setattr(config, "REQUIRE_AUTH_FOR_CONFIG", False, raising=False)
    from api import live_tv_admin_routes
    from starlette.applications import Starlette as S
    app = S(routes=[Route("/api/livetv/stash-tag-image/{tag_id}", live_tv_admin_routes.endpoint_stash_tag_image)])
    with patch("api.image_routes.image_client.send", new=AsyncMock(return_value=_upstream(body=b"tagimg"))):
        r = TC(app).get("/api/livetv/stash-tag-image/12")
    assert r.status_code == 200 and r.content == b"tagimg"
