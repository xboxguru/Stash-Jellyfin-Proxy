"""ETag / 304 for JSON GET responses.

Jellyfin clients re-request the same lists constantly (home rows, library
pages, item details).  Each response gets a weak ETag hashed from its body;
when the client sends that tag back in ``If-None-Match`` and the body is
unchanged, the proxy answers ``304 Not Modified`` with no body.  The Stash
query still runs (that's how we know nothing changed), but the client skips
the download and re-parse — noticeable for jellyfin-web on big lists.

Only GET/HEAD 200 responses with a JSON content type are touched; streams,
images, playlists and the admin API (``/api/...``) pass straight through.
"""
import hashlib

_JSON_TYPES = (b"application/json",)


def _header(headers, name: bytes):
    name = name.lower()
    return next((v for k, v in headers if k.lower() == name), None)


def _tag_matches(if_none_match: str, etag: str) -> bool:
    """RFC 9110 weak comparison: W/"x" and "x" match each other."""
    if not if_none_match:
        return False
    if if_none_match.strip() == "*":
        return True
    bare = etag.removeprefix("W/")
    return any(t.strip().removeprefix("W/") == bare for t in if_none_match.split(","))


class JsonETagMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if (scope["type"] != "http" or scope.get("method") not in ("GET", "HEAD")
                or scope.get("path", "").lower().startswith("/api/")):
            return await self.app(scope, receive, send)

        if_none_match = (_header(scope.get("headers") or [], b"if-none-match") or b"").decode("latin-1")
        start = None
        chunks: list[bytes] = []
        passthrough = False

        async def wrapped_send(message):
            nonlocal start, passthrough
            if passthrough:
                return await send(message)
            if message["type"] == "http.response.start":
                headers = message.get("headers") or []
                ctype = (_header(headers, b"content-type") or b"").lower()
                cache = (_header(headers, b"cache-control") or b"").lower()
                if (message.get("status") != 200 or not ctype.startswith(_JSON_TYPES)
                        or _header(headers, b"etag") is not None or b"no-store" in cache):
                    passthrough = True
                    return await send(message)
                start = message
                return
            if message["type"] == "http.response.body":
                chunks.append(message.get("body", b""))
                if message.get("more_body", False):
                    return
                body = b"".join(chunks)
                etag = 'W/"' + hashlib.blake2b(body, digest_size=12).hexdigest() + '"'
                headers = [(k, v) for k, v in (start.get("headers") or [])
                           if k.lower() not in (b"etag", b"content-length")]
                headers.append((b"etag", etag.encode("latin-1")))
                if _header(headers, b"cache-control") is None:
                    # Storable, but revalidate every time: always fresh, never re-downloaded.
                    headers.append((b"cache-control", b"private, no-cache"))
                if _tag_matches(if_none_match, etag):
                    keep = [(k, v) for k, v in headers if k.lower() != b"content-type"]
                    await send({"type": "http.response.start", "status": 304, "headers": keep})
                    return await send({"type": "http.response.body", "body": b""})
                headers.append((b"content-length", str(len(body)).encode("latin-1")))
                await send({**start, "headers": headers})
                return await send({"type": "http.response.body", "body": body})
            return await send(message)

        await self.app(scope, receive, wrapped_send)
