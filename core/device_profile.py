"""Honor a client's Jellyfin DeviceProfile when deciding direct play.

The proxy used to transcode every file whose container/codec isn't on a fixed
browser-safe list (MKV, AVI, WMV, TS, ...), even for clients that say they can
play it.  Findroid, for example, sends a "Direct play all" profile, and every
ExoPlayer client plays MKV natively, so those plays waited 5–15 s for Stash to
start an HLS transcode for nothing.

This module answers one question: does the client's DeviceProfile list a
DirectPlayProfile for this file's container + video codec + audio codec, is
the file under the client's static bitrate cap, and does it pass every
CodecProfile condition that applies (bit depth, HDR / Dolby Vision range,
profile, level, reference frames, audio channels, ...)?  Like Jellyfin, an
empty Container/VideoCodec/AudioCodec field in a profile means "any".

Stash doesn't report bit depth, range, profile or level; those come from
``core.media_probe`` (ffprobe, cached).  A property we don't know passes its
condition unless the client marked the condition ``IsRequired`` — Jellyfin's
own rule — so a missing probe degrades to the old container/codec-only check.
"""
from typing import Any

# Stash (ffprobe) container names → the names Jellyfin clients use in profiles.
_CONTAINER_ALIASES = {
    "matroska": {"mkv", "matroska"},
    "mkv": {"mkv", "matroska"},
    "mpegts": {"ts", "mpegts", "m2ts"},
    "ts": {"ts", "mpegts"},
    # One ISO-BMFF family: ffprobe (and so Jellyfin) reports all three as
    # "mov,mp4,m4a,...", and a profile listing mp4 plays .mov/.m4v the same way.
    "mp4": {"mp4", "m4v", "mov"},
    "m4v": {"m4v", "mp4", "mov"},
    "mov": {"mov", "mp4", "m4v"},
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


# ── CodecProfile conditions ───────────────────────────────────────────────────

_BOOL_PROPS = {"IsInterlaced", "IsAnamorphic", "IsAvc", "IsSecondaryAudio"}
_STRING_PROPS = {"VideoProfile", "VideoRange", "VideoRangeType", "VideoCodecTag", "AudioProfile"}

# A Dolby Vision file with a compatible base layer plays as that base layer on a
# player without DV (the RPU is ignored); profile 5 ("DOVI") and 7 have none.
_RANGE_FALLBACK = {"DOVIWithHDR10": "HDR10", "DOVIWithHLG": "HLG", "DOVIWithSDR": "SDR",
                   "DOVIWithHDR10Plus": "HDR10", "HDR10Plus": "HDR10"}


def _norm(value: Any) -> str:
    return str(value).strip().lower().replace(" ", "")


def stream_properties(container: str, video_codec: str, audio_codec: str | None,
                      stash_file: dict | None = None, info: dict | None = None) -> dict:
    """Jellyfin ProfileConditionValue name → this file's value (None = unknown)."""
    stash_file = stash_file or {}
    video = (info or {}).get("video") or {}
    audio = (info or {}).get("audio") or {}
    container = (container or "").lower()
    vcodec = (video_codec or "").lower()
    return {
        "Width": video.get("width") or stash_file.get("width"),
        "Height": video.get("height") or stash_file.get("height"),
        "VideoBitDepth": video.get("bit_depth"),
        "VideoProfile": video.get("profile"),
        "VideoLevel": video.get("level"),
        "VideoFramerate": video.get("framerate") or stash_file.get("frame_rate"),
        "VideoBitrate": video.get("bitrate") or stash_file.get("bit_rate"),
        "RefFrames": video.get("ref_frames"),
        "IsInterlaced": video.get("interlaced"),
        "IsAnamorphic": video.get("anamorphic"),
        "VideoCodecTag": video.get("codec_tag"),
        "VideoRange": video.get("range"),
        "VideoRangeType": video.get("range_type"),
        "IsAvc": (vcodec in ("h264", "avc") and container in ("mp4", "m4v", "mov")) if vcodec else None,
        "NumVideoStreams": (info or {}).get("num_video_streams"),
        "NumAudioStreams": (info or {}).get("num_audio_streams"),
        "AudioChannels": audio.get("channels"),
        "AudioBitrate": audio.get("bitrate"),
        "AudioProfile": audio.get("profile"),
        "AudioSampleRate": audio.get("sample_rate"),
        "AudioBitDepth": audio.get("bit_depth"),
        "IsSecondaryAudio": False if audio_codec else None,
    }


def _condition_ok(cond: dict, props: dict) -> bool:
    prop = cond.get("Property")
    kind = str(cond.get("Condition") or "").lower()
    expected = cond.get("Value")
    if prop not in props:
        return True                      # a property we don't model: can't judge, don't block
    actual = props[prop]
    if actual is None or actual == "":
        return not cond.get("IsRequired", False)
    if expected is None:
        return True

    if prop in _BOOL_PROPS:
        a, e = bool(actual), str(expected).strip().lower() == "true"
        return a == e if kind == "equals" else a != e if kind == "notequals" else True

    if prop in _STRING_PROPS:
        options = {_norm(v) for v in str(expected).split("|") if v.strip()}
        candidates = {_norm(actual)}
        if prop == "VideoRangeType" and actual in _RANGE_FALLBACK:
            candidates.add(_norm(_RANGE_FALLBACK[actual]))
        if kind in ("equals", "equalsany"):
            return bool(candidates & options)
        if kind == "notequals":
            return _norm(actual) not in options
        return True

    try:
        a = float(actual)
    except (TypeError, ValueError):
        return True
    if kind == "equalsany":
        try:
            return any(a == float(v) for v in str(expected).split("|") if v.strip())
        except ValueError:
            return True
    try:
        e = float(expected)
    except (TypeError, ValueError):
        return True
    return {"equals": a == e, "notequals": a != e,
            "lessthanequal": a <= e, "greaterthanequal": a >= e}.get(kind, True)


def _codec_profile_failures(profile: dict, kind: str, codec_names: set[str],
                            containers: set[str], props: dict) -> list[str]:
    failures = []
    for cp in profile.get("CodecProfiles") or []:
        if not isinstance(cp, dict) or str(cp.get("Type") or "").lower() != kind:
            continue
        if not _matches(cp.get("Codec"), codec_names) or not _matches(cp.get("Container"), containers):
            continue
        if not all(_condition_ok(c, props) for c in cp.get("ApplyConditions") or [] if isinstance(c, dict)):
            continue
        for c in cp.get("Conditions") or []:
            if isinstance(c, dict) and not _condition_ok(c, props):
                failures.append(f"{c.get('Property')} {props.get(c.get('Property'))!r} "
                                f"fails {c.get('Condition')} {c.get('Value')!r}")
    return failures


def direct_play_verdict(profile: dict | None, container: str, video_codec: str,
                        audio_codec: str | None, bitrate: int | None = None,
                        stash_file: dict | None = None, info: dict | None = None) -> tuple[bool | None, str]:
    """(verdict, reason) for direct-playing this file to this client.

    verdict is None when the client sent no DirectPlayProfiles (nothing to
    judge by — callers keep their default), else True/False.
    """
    if not isinstance(profile, dict):
        return None, "no device profile"
    profiles = profile.get("DirectPlayProfiles") or []
    if not profiles:
        return None, "no DirectPlayProfiles"

    max_static = profile.get("MaxStaticBitrate")
    if bitrate and isinstance(max_static, (int, float)) and max_static > 0 and bitrate > max_static:
        return False, f"bitrate {bitrate} over MaxStaticBitrate {max_static}"

    container = (container or "").lower()
    video_codec = (video_codec or "").lower()
    audio_codec = (audio_codec or "").lower()
    containers = _CONTAINER_ALIASES.get(container, {container})
    vcodecs = _CODEC_ALIASES.get(video_codec, {video_codec})
    acodecs = _CODEC_ALIASES.get(audio_codec, {audio_codec}) if audio_codec else set()

    listed = False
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
        listed = True
        break
    if not listed:
        return False, f"{container}/{video_codec}/{audio_codec or '-'} not in DirectPlayProfiles"

    props = stream_properties(container, video_codec, audio_codec, stash_file, info)
    failures = _codec_profile_failures(profile, "video", vcodecs, containers, props)
    if acodecs:
        failures += _codec_profile_failures(profile, "videoaudio", acodecs, containers, props)
    if failures:
        return False, "; ".join(failures)
    return True, "allowed by DeviceProfile" + ("" if info else " (unprobed)")


def client_can_direct_play(profile: dict | None, container: str, video_codec: str,
                           audio_codec: str | None, bitrate: int | None = None,
                           stash_file: dict | None = None, info: dict | None = None) -> bool:
    """True if ``profile`` explicitly allows direct play of this file.

    Returns False for a missing/empty profile, so callers keep their existing
    behavior for clients that send none.
    """
    verdict, _ = direct_play_verdict(profile, container, video_codec, audio_codec,
                                     bitrate, stash_file, info)
    return bool(verdict)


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
