"""Secret handling: keep credentials out of logs, FFmpeg logs and outbound URLs.

Two halves:

* **Redaction** (`redact`, `RedactingFilter`, `install_log_redaction`): the safety
  net. Masks ``apikey=`` / ``api_key=`` / token-style query params, ``ApiKey:`` /
  ``X-Emby-Token:`` style header values, bearer tokens, and any literal occurrence
  of a configured secret (STASH_API_KEY, PROXY_API_KEY, SJS_PASSWORD) with ``***``.
  Installed on every logging handler, and applied to every FFmpeg stderr line before
  it reaches a per-session log file.

* **Stash auth** (`stash_auth_hook`, `ffmpeg_stash_input`, `strip_apikey`): the fix.
  Everything the proxy fetches from Stash carries the key in the ``ApiKey`` HTTP
  header (which Stash's auth middleware checks on every route, not just GraphQL),
  so it never appears in a URL to begin with.
"""
import logging
import re
import urllib.parse

import httpx

import config

MASK = "***"

# Config attributes whose literal values are masked wherever they appear.
SECRET_CONFIG_KEYS = ("STASH_API_KEY", "PROXY_API_KEY", "SJS_PASSWORD")

# Literal masking skips very short values: masking a 3-character password
# everywhere it happens to appear would mangle unrelated log text.
_MIN_LITERAL_LEN = 6

# name=value, name: value, "name": "value", 'name': 'value' — as found in URLs,
# header dumps, dict/JSON reprs and FFmpeg -headers arguments.  The name must not
# be preceded by a word char or hyphen, so `next_token=` or `X-Emby-Token` (matched
# as a whole by its own alternative) don't double-trigger.
_KEYED_SECRET_RE = re.compile(
    r"""(?ix)
    (?<![\w-])
    (
      (?:api[_-]?key|access[_-]?token|x-emby-token|x-mediabrowser-token
         |token|password|passwd|pw|secret)
      ['"]?\s*[:=]\s*['"]?
    )
    ([^\s&'",;\\<>]+)
    """
)

# `Authorization: Bearer <token>`
_BEARER_RE = re.compile(r"(?i)(\bbearer\s+)([A-Za-z0-9._~+/=-]+)")


# Every secret value this process has seen.  Read from `config` on each call, so
# a key changed through a settings save or config reload is masked at once with
# no restart; earlier values are kept so a rotated-out key stays masked too (an
# in-flight FFmpeg or a late error message can still carry it).
_seen_secrets: set[str] = set()


def _literal_secrets() -> list[str]:
    """Configured secret values (current and retired, plus URL-encoded forms), longest first."""
    for key in SECRET_CONFIG_KEYS:
        v = str(getattr(config, key, "") or "").strip()
        if len(v) >= _MIN_LITERAL_LEN and v not in _seen_secrets:
            _seen_secrets.add(v)
    values: set[str] = set()
    for v in _seen_secrets:
        values.add(v)
        values.add(urllib.parse.quote(v, safe=""))
        values.add(urllib.parse.quote_plus(v))
    return sorted(values, key=len, reverse=True)


def redact(text) -> str:
    """Return `text` with every recognizable credential replaced by ``***``.

    Idempotent, and safe on any input (non-strings are str()'d).
    """
    if text is None:
        return ""
    if not isinstance(text, str):
        text = str(text)
    if not text:
        return text
    for secret in _literal_secrets():
        if secret in text:
            text = text.replace(secret, MASK)
    text = _KEYED_SECRET_RE.sub(lambda m: m.group(1) + MASK, text)
    text = _BEARER_RE.sub(lambda m: m.group(1) + MASK, text)
    return text


# ── logging ────────────────────────────────────────────────────────────────────

_EXC_FORMATTER = logging.Formatter()


class RedactingFilter(logging.Filter):
    """Masks credentials in a record's message, exception text and stack info.

    Runs on handlers, so it sees every record that reaches them regardless of
    which logger produced it (our modules, hypercorn, httpx, asyncio...).  The
    message is rendered once and the args dropped, so formatters downstream can't
    re-introduce an unredacted value.  Exception tracebacks are pre-rendered into
    ``exc_text`` (which Formatter.format uses verbatim when set) and redacted, so an
    ``httpx`` error carrying a URL in its message is masked too.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
        except Exception:
            return True  # let the handler report the broken format string
        clean = redact(msg)
        if clean != msg or record.args:
            record.msg, record.args = clean, None
        if record.exc_info and not record.exc_text:
            try:
                record.exc_text = _EXC_FORMATTER.formatException(record.exc_info)
            except Exception:
                pass
        if record.exc_text:
            record.exc_text = redact(record.exc_text)
        if record.stack_info:
            record.stack_info = redact(record.stack_info)
        return True


REDACTING_FILTER = RedactingFilter()

# Server loggers that may carry their own handlers (hypercorn when given a
# string log target; uvicorn if anyone ever swaps the server in).
SERVER_LOGGERS = ("hypercorn.error", "hypercorn.access",
                  "uvicorn", "uvicorn.error", "uvicorn.access")


def install_log_redaction() -> None:
    """Attach the redacting filter to every handler that exists right now.

    Covers the root logger's handlers (stdout + the rotating log file), the
    server loggers above, and any other logger that has its own handlers.
    Safe to call repeatedly.  Filters live on handler objects, so they survive
    hypercorn's dictConfig() resetting logger levels.
    """
    loggers = [logging.getLogger()]
    loggers += [logging.getLogger(n) for n in SERVER_LOGGERS]
    loggers += [lg for lg in logging.root.manager.loggerDict.values()
                if isinstance(lg, logging.Logger)]
    for lg in loggers:
        if REDACTING_FILTER not in lg.filters:
            lg.addFilter(REDACTING_FILTER)
        for h in lg.handlers:
            if REDACTING_FILTER not in h.filters:
                h.addFilter(REDACTING_FILTER)


class RedactingLogFile:
    """Text file wrapper whose write() masks credentials first.

    Used for the per-session FFmpeg logs (livetv_ffmpeg/, vertical_ffmpeg/): every
    command line, stderr line and marker written to them goes through `redact`,
    whichever code path wrote it.
    """

    def __init__(self, fh):
        self._fh = fh

    def write(self, text: str) -> int:
        return self._fh.write(redact(text))

    def __getattr__(self, name):
        return getattr(self._fh, name)


def open_redacting_log(path: str) -> RedactingLogFile:
    """``open(path, "a")`` for an FFmpeg session log, wrapped in RedactingLogFile."""
    return RedactingLogFile(open(path, "a", encoding="utf-8", errors="replace"))


# ── Stash authentication without URLs ─────────────────────────────────────────

_APIKEY_PARAM_NAMES = {"apikey", "api_key"}


def stash_api_key() -> str:
    return str(getattr(config, "STASH_API_KEY", "") or "").strip()


def stash_headers() -> dict:
    """``{"ApiKey": <key>}`` when a key is configured, else ``{}``."""
    key = stash_api_key()
    return {"ApiKey": key} if key else {}


def _origin(url) -> tuple:
    u = httpx.URL(str(url))
    port = u.port or {"http": 80, "https": 443}.get(u.scheme)
    return (u.scheme, (u.host or "").lower(), port)


def is_stash_url(url) -> bool:
    """True when `url` points at the configured Stash server (same origin)."""
    try:
        return _origin(url) == _origin(config.get_stash_base())
    except Exception:
        return False


async def stash_auth_hook(request: httpx.Request) -> None:
    """httpx request event hook: send the Stash key as a header, only to Stash.

    Event hooks run for every request *including each redirect hop*, so the key is
    added when the target is Stash and stripped when it isn't (a Tunarr logo, the
    Handy API, a cross-origin redirect) — the key never leaves for another host.
    """
    key = stash_api_key()
    if key and is_stash_url(request.url):
        request.headers["ApiKey"] = key
    elif "apikey" in request.headers:
        del request.headers["apikey"]


def stash_http_client(**kwargs) -> httpx.AsyncClient:
    """An httpx.AsyncClient that authenticates to Stash via the ApiKey header."""
    hooks = kwargs.pop("event_hooks", {}) or {}
    hooks = {k: list(v) for k, v in hooks.items()}
    hooks.setdefault("request", []).append(stash_auth_hook)
    return httpx.AsyncClient(event_hooks=hooks, **kwargs)


def strip_apikey(url: str) -> str:
    """Remove any ``apikey`` / ``api_key`` query parameter from `url`.

    For URLs Stash hands back (GraphQL ``paths`` such as sprite/funscript may embed
    the key) before they're logged, cached, or fetched with the header instead.
    """
    if not url or "?" not in url:
        return url
    parts = urllib.parse.urlsplit(url)
    kept = [(k, v) for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
            if k.lower() not in _APIKEY_PARAM_NAMES]
    return urllib.parse.urlunsplit(parts._replace(query=urllib.parse.urlencode(kept)))


def ffmpeg_stash_input(url: str) -> list:
    """FFmpeg tokens for one Stash HTTP input: ``[-headers "ApiKey: k\\r\\n"] -i url``.

    ``-headers`` is an input (HTTP protocol) option, so it must sit immediately
    before the ``-i`` it applies to; FFmpeg keeps it for every request on that
    input, including -ss range requests and -reconnect / -stream_loop reopens.
    """
    key = stash_api_key()
    if key:
        return ["-headers", f"ApiKey: {key}\r\n", "-i", url]
    return ["-i", url]
