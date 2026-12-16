"""Stream details Stash doesn't report: bit depth, HDR / Dolby Vision, profile, level.

Stash's scene file record carries container, codecs, size, bitrate and frame
rate, but not the properties a Jellyfin client's CodecProfile conditions test
(``VideoBitDepth``, ``VideoRangeType``, ``VideoProfile``, ``VideoLevel``,
``AudioChannels``, ...).  Without them a 10-bit HEVC, HDR10 or Dolby Vision
file is direct-played to a device that cannot decode it: black screen, no
error.

This module runs ``ffprobe`` once per file against Stash's stream URL (key in
an ``ApiKey`` header, never the URL), normalizes the result to the fields the
condition evaluator and the MediaStreams need, and caches it on disk keyed by
the file's path, size and modification time, so each file is probed once for
the life of the file.  A failed or slow probe returns None and the caller falls
back to Stash's own fields — the same behavior as before probing existed.
"""
import asyncio
import json
import logging
import os
import time
from typing import Any

import config
from core.redact import ffmpeg_stash_input, redact

logger = logging.getLogger(__name__)

PROBE_TIMEOUT_SECONDS = 8.0
_MAX_CONCURRENT_PROBES = 2
_CACHE_FILENAME = "media_probe_cache.json"
_CACHE_SCHEMA = 1

_cache: dict[str, dict] | None = None
_inflight: dict[str, asyncio.Task] = {}
_semaphore: asyncio.Semaphore | None = None
_save_pending = False


# ── ffprobe JSON → normalized info ────────────────────────────────────────────

def _int(value: Any) -> int | None:
    try:
        return int(value) if value not in (None, "", "N/A") else None
    except (TypeError, ValueError):
        return None


def _level(value: Any) -> int | None:
    """ffprobe reports an unknown level as -99 (VP9)."""
    level = _int(value)
    return level if level is not None and level >= 0 else None


def _rate(value: Any) -> float | None:
    """'30000/1001' → 29.97; '0/0' or junk → None."""
    try:
        num, _, den = str(value).partition("/")
        n, d = float(num), float(den or 1)
        return round(n / d, 3) if d and n else None
    except (TypeError, ValueError):
        return None


def _bit_depth(stream: dict) -> int | None:
    depth = _int(stream.get("bits_per_raw_sample"))
    if depth:
        return depth
    pix = str(stream.get("pix_fmt") or "")
    for bits in (16, 12, 10):
        if f"p{bits}" in pix:
            return bits
    return 8 if pix else None


# Dolby Vision base-layer compatibility id → Jellyfin VideoRangeType.
_DOVI_COMPAT = {0: "DOVI", 1: "DOVIWithHDR10", 2: "DOVIWithSDR", 4: "DOVIWithHLG", 6: "DOVIWithHDR10"}


def _range_type(stream: dict) -> str:
    """Jellyfin's VideoRangeType for a video stream."""
    for side in stream.get("side_data_list") or []:
        if "dovi" in str(side.get("side_data_type", "")).lower():
            profile = _int(side.get("dv_profile"))
            if profile == 7:
                return "DOVIWithEL"
            compat = _int(side.get("dv_bl_signal_compatibility_id"))
            return _DOVI_COMPAT.get(compat, "DOVIInvalid")
    transfer = str(stream.get("color_transfer") or "").lower()
    if transfer == "smpte2084":
        return "HDR10"
    if transfer == "arib-std-b67":
        return "HLG"
    return "SDR"


def _dovi_profile(stream: dict) -> int | None:
    for side in stream.get("side_data_list") or []:
        if "dovi" in str(side.get("side_data_type", "")).lower():
            return _int(side.get("dv_profile"))
    return None


def normalize_probe(data: dict) -> dict | None:
    """The fields we use from ffprobe's ``-show_streams -show_format`` JSON."""
    streams = data.get("streams") or []
    video = next((s for s in streams if s.get("codec_type") == "video"
                  and not (s.get("disposition") or {}).get("attached_pic")), None)
    audios = [s for s in streams if s.get("codec_type") == "audio"]
    if video is None:
        return None
    audio = next((a for a in audios if (a.get("disposition") or {}).get("default")), audios[0] if audios else None)

    range_type = _range_type(video)
    sar = str(video.get("sample_aspect_ratio") or "1:1")
    info = {
        "video": {
            "codec": str(video.get("codec_name") or "").lower(),
            "profile": video.get("profile"),
            "level": _level(video.get("level")),
            "bit_depth": _bit_depth(video),
            "pix_fmt": video.get("pix_fmt"),
            "width": _int(video.get("width")),
            "height": _int(video.get("height")),
            "framerate": _rate(video.get("avg_frame_rate")) or _rate(video.get("r_frame_rate")),
            "real_framerate": _rate(video.get("r_frame_rate")),
            "bitrate": _int(video.get("bit_rate")),
            "ref_frames": _int(video.get("refs")),
            "interlaced": str(video.get("field_order") or "progressive") not in ("progressive", "unknown"),
            "anamorphic": sar not in ("1:1", "0:1", "N/A", ""),
            "codec_tag": str(video.get("codec_tag_string") or "").lower() or None,
            "range": "SDR" if range_type == "SDR" else "HDR",
            "range_type": range_type,
            "dv_profile": _dovi_profile(video),
            "color_transfer": video.get("color_transfer"),
            "color_primaries": video.get("color_primaries"),
            "color_space": video.get("color_space"),
        },
        "audio": None,
        "num_video_streams": sum(1 for s in streams if s.get("codec_type") == "video"),
        "num_audio_streams": len(audios),
        "format_bitrate": _int((data.get("format") or {}).get("bit_rate")),
    }
    if audio is not None:
        info["audio"] = {
            "codec": str(audio.get("codec_name") or "").lower(),
            "profile": audio.get("profile"),
            "channels": _int(audio.get("channels")),
            "channel_layout": audio.get("channel_layout"),
            "sample_rate": _int(audio.get("sample_rate")),
            "bitrate": _int(audio.get("bit_rate")),
            "bit_depth": _int(audio.get("bits_per_raw_sample")),
        }
    return info


# ── cache ─────────────────────────────────────────────────────────────────────

def _cache_path() -> str:
    return os.path.join(getattr(config, "LOG_DIR", ".") or ".", _CACHE_FILENAME)


def _load_cache() -> dict:
    global _cache
    if _cache is None:
        _cache = {}
        try:
            with open(_cache_path(), "r", encoding="utf-8") as f:
                raw = json.load(f)
            if raw.get("schema") == _CACHE_SCHEMA:
                _cache = raw.get("entries") or {}
        except FileNotFoundError:
            pass
        except Exception as e:
            logger.warning(f"Media probe cache unreadable, starting empty: {e}")
    return _cache


def _save_cache_soon() -> None:
    """Coalesce writes: one save per event-loop turn burst."""
    global _save_pending
    if _save_pending:
        return
    _save_pending = True

    def _write():
        global _save_pending
        _save_pending = False
        path = _cache_path()
        tmp = path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"schema": _CACHE_SCHEMA, "entries": _cache or {}}, f)
            os.replace(tmp, path)
        except Exception as e:
            logger.warning(f"Media probe cache not saved: {e}")

    try:
        asyncio.get_running_loop().call_later(1.0, _write)
    except RuntimeError:
        _write()


def clear_cache() -> None:
    """Forget everything (tests)."""
    global _cache, _semaphore, _save_pending
    _cache = {}
    _inflight.clear()
    _semaphore = None
    _save_pending = False


def _file_signature(file_data: dict) -> str:
    return f"{file_data.get('path')}|{file_data.get('size')}|{file_data.get('mod_time')}"


def cached_info(scene: dict) -> dict | None:
    """Cached probe for this scene's current file, or None (never probes)."""
    files = (scene or {}).get("files") or []
    if not files or not scene.get("id"):
        return None
    entry = _load_cache().get(str(scene["id"]))
    if entry and entry.get("sig") == _file_signature(files[0]):
        return entry.get("info")
    return None


# ── probing ───────────────────────────────────────────────────────────────────

def ffprobe_path() -> str:
    """ffprobe next to the configured ffmpeg (jellyfin-ffmpeg ships both)."""
    explicit = getattr(config, "FFPROBE_PATH", None)
    if explicit:
        return explicit
    ffmpeg = getattr(config, "FFMPEG_PATH", "ffmpeg") or "ffmpeg"
    head, tail = os.path.split(ffmpeg)
    return os.path.join(head, tail.replace("ffmpeg", "ffprobe", 1)) if "ffmpeg" in tail else "ffprobe"


async def _run_ffprobe(scene_id: str) -> dict | None:
    url = f"{config.get_stash_base()}/scene/{scene_id}/stream"
    cmd = [ffprobe_path(), "-v", "error", "-print_format", "json", "-show_streams", "-show_format",
           "-probesize", "5000000", "-analyzeduration", "5000000", *ffmpeg_stash_input(url)]
    started = time.monotonic()
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    except (FileNotFoundError, PermissionError) as e:
        logger.warning(f"Media probe unavailable ({e.__class__.__name__}: {redact(str(e))})")
        return None
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=PROBE_TIMEOUT_SECONDS)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        logger.warning(f"Media probe timed out after {PROBE_TIMEOUT_SECONDS:.0f}s: scene {scene_id}")
        return None
    if proc.returncode != 0:
        logger.warning(f"Media probe failed for scene {scene_id}: "
                       f"{redact(err.decode('utf-8', 'replace').strip()[-300:])}")
        return None
    try:
        info = normalize_probe(json.loads(out or b"{}"))
    except ValueError:
        return None
    logger.info(f"Media probe: scene {scene_id} in {time.monotonic() - started:.2f}s -> "
                f"{(info or {}).get('video', {}).get('codec')} "
                f"{(info or {}).get('video', {}).get('bit_depth')}-bit "
                f"{(info or {}).get('video', {}).get('range_type')}")
    return info


async def _probe_and_store(scene: dict) -> dict | None:
    global _semaphore
    if _semaphore is None:
        _semaphore = asyncio.Semaphore(_MAX_CONCURRENT_PROBES)
    async with _semaphore:
        info = await _run_ffprobe(str(scene["id"]))
    if info is not None:
        _load_cache()[str(scene["id"])] = {"sig": _file_signature(scene["files"][0]), "info": info}
        _save_cache_soon()
    return info


def _start_probe(scene: dict) -> asyncio.Task:
    """The in-flight probe for this scene, starting one if none is running."""
    key = str(scene["id"])
    task = _inflight.get(key)
    if task is None:
        task = asyncio.ensure_future(_probe_and_store(scene))
        _inflight[key] = task
        task.add_done_callback(lambda _t, k=key: _inflight.pop(k, None))
    return task


async def get_info(scene: dict, timeout: float | None = None) -> dict | None:
    """Probe info for this scene's file: cached, joined in-flight, or probed now.

    ``timeout`` bounds how long *this caller* waits; the probe itself keeps
    running and is cached for the next request.
    """
    info = cached_info(scene)
    if info is not None:
        return info
    files = (scene or {}).get("files") or []
    if not files or not scene.get("id"):
        return None
    key = str(scene["id"])
    task = _start_probe(scene)
    try:
        if timeout is None:
            return await asyncio.shield(task)
        return await asyncio.wait_for(asyncio.shield(task), timeout=timeout)
    except asyncio.TimeoutError:
        logger.info(f"Media probe still running for scene {key}; deciding without it this time")
        return None
    except Exception as e:
        logger.warning(f"Media probe error for scene {key}: {redact(str(e))}")
        return None


def prewarm(scene: dict) -> None:
    """Start a background probe for a scene a client is looking at (no wait)."""
    if cached_info(scene) is not None or not (scene or {}).get("files") or not scene.get("id"):
        return
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return
    _start_probe(scene)
