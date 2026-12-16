"""Honor a client's Jellyfin DeviceProfile when deciding direct play.

The proxy used to transcode every file whose container/codec isn't on a fixed
browser-safe list (MKV, AVI, WMV, TS, ...), even for clients that say they can
play it.  Findroid, for example, sends a "Direct play all" profile, and every
ExoPlayer client plays MKV natively, so those plays waited 5–15 s for Stash to
start an HLS transcode for nothing.

This module answers one question: does the client's DeviceProfile list a
DirectPlayProfile for this file's container + video codec + audio codec (and
is the file under the client's static bitrate cap)?  Like Jellyfin, an empty
Container/VideoCodec/AudioCodec field in a profile means "any".  CodecProfile
conditions (bit depth, level, ...) are not evaluated — this is a deliberate,
conservative subset: it can only turn a would-be transcode into direct play
when the client explicitly claims support.
"""
from typing import Any

# Stash (ffprobe) container names → the names Jellyfin clients use in profiles.
_CONTAINER_ALIASES = {
    "matroska": {"mkv", "matroska"},
    "mkv": {"mkv", "matroska"},
    "mpegts": {"ts", "mpegts", "m2ts"},
    "ts": {"ts", "mpegts"},
    "mp4": {"mp4", "m4v"},
    "m4v": {"m4v", "mp4"},
    "mov": {"mov"},
    "webm": {"webm"},
    "avi": {"avi"},
    "wmv": {"wmv", "asf"},
    "asf": {"asf", "wmv"},
    "flv": {"flv"},
}

_CODEC_ALIASES = {
    "h264": {"h264", "avc"},
    "avc": {"h264", "avc"},
    "hevc": {"hevc", "h265"},
    "h265": {"hevc", "h265"},
}


def _split(value: Any) -> set[str]:
    if not value:
        return set()
    if isinstance(value, (list, tuple)):
        items = value
    else:
        items = str(value).split(",")
    return {str(v).strip().lower() for v in items if str(v).strip()}


def _matches(field: Any, names: set[str]) -> bool:
    allowed = _split(field)
    return not allowed or bool(allowed & names)


def client_can_direct_play(profile: dict | None, container: str, video_codec: str,
                           audio_codec: str | None, bitrate: int | None = None) -> bool:
    """True if ``profile`` explicitly allows direct play of this file.

    Returns False for a missing/empty profile, so callers keep their existing
    behavior for clients that send none.
    """
    if not isinstance(profile, dict):
        return False
    profiles = profile.get("DirectPlayProfiles") or []
    if not profiles:
        return False

    max_static = profile.get("MaxStaticBitrate")
    if bitrate and isinstance(max_static, (int, float)) and max_static > 0 and bitrate > max_static:
        return False

    container = (container or "").lower()
    video_codec = (video_codec or "").lower()
    audio_codec = (audio_codec or "").lower()
    containers = _CONTAINER_ALIASES.get(container, {container})
    vcodecs = _CODEC_ALIASES.get(video_codec, {video_codec})
    acodecs = _CODEC_ALIASES.get(audio_codec, {audio_codec}) if audio_codec else set()

    for p in profiles:
        if not isinstance(p, dict):
            continue
        if str(p.get("Type", "Video")).lower() != "video":
            continue
        if not _matches(p.get("Container"), containers):
            continue
        if not _matches(p.get("VideoCodec"), vcodecs):
            continue
        # A file with no audio track matches any AudioCodec list.
        if acodecs and not _matches(p.get("AudioCodec"), acodecs):
            continue
        return True
    return False


# Stash StreamingResolutionEnum values by maximum height.
_STASH_RESOLUTIONS = ((240, "LOW"), (480, "STANDARD"), (720, "STANDARD_HD"),
                      (1080, "FULL_HD"), (2160, "FOUR_K"))

# Client bitrate cap (bits/s) → largest height worth sending.  Stash's NVENC HLS
# runs at -cq 15, which measured ≈18 Mbps at 1080p and ≈108 Mbps at 4K, so 4K is
# only kept for clients that allow ≥120 Mbps.
_BITRATE_HEIGHTS = ((120_000_000, 2160), (20_000_000, 1080), (8_000_000, 720),
                    (3_000_000, 480), (0, 240))


def stash_transcode_resolution(max_bitrate: Any, source_height: Any) -> str | None:
    """Stash ``resolution=`` value for an HLS transcode, or None for ORIGINAL.

    Picks the largest height the client's MaxStreamingBitrate can carry and
    returns it only when it is below the source height (Stash never upscales,
    and ORIGINAL avoids a needless scale filter).
    """
    try:
        cap = int(max_bitrate or 0)
        src = int(source_height or 0)
    except (TypeError, ValueError):
        return None
    if cap <= 0 or src <= 0:
        return None
    target = next(h for limit, h in _BITRATE_HEIGHTS if cap >= limit)
    if target >= src:
        return None
    return next(name for h, name in _STASH_RESOLUTIONS if h >= target)


VALID_STASH_RESOLUTIONS = {name for _, name in _STASH_RESOLUTIONS} | {"ORIGINAL"}
