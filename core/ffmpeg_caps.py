"""Small, cached FFmpeg feature probes shared by the Live TV and Vertical engines.

``-readrate_initial_burst`` (FFmpeg 6.1+) lets an input read the first N seconds
as fast as possible and only then settle to ``-readrate``.  Live outputs use it
so the first HLS segments exist within a second or two instead of after N
seconds of real-time reading.  Older FFmpeg rejects the option outright, so we
probe once per binary and fall back to plain ``-re`` when it is missing.
"""
import logging
import subprocess

logger = logging.getLogger(__name__)

_BURST_CACHE: dict[str, bool] = {}

# Input probe budget for Stash HTTP sources (applied per input).  FFmpeg's
# default (5 MB / 5 s) can cost seconds per open over HTTP; MP4/MKV carry their
# codec parameters in the header, so 2 MB / 2 s is plenty and still leaves room
# for MPEG-TS sources whose audio starts late.  (Silo uses 0.5 MB for MP4/MKV.)
FAST_PROBE_ARGS: tuple[str, ...] = ("-probesize", "2000000", "-analyzeduration", "2000000")


def supports_readrate_burst(ffmpeg_bin: str = "ffmpeg") -> bool:
    """True if this ffmpeg accepts ``-readrate_initial_burst`` (cached per binary)."""
    if ffmpeg_bin in _BURST_CACHE:
        return _BURST_CACHE[ffmpeg_bin]
    cmd = [ffmpeg_bin, "-hide_banner", "-loglevel", "error",
           "-readrate", "1", "-readrate_initial_burst", "1",
           "-f", "lavfi", "-i", "anullsrc=r=8000:cl=mono", "-t", "0.05", "-f", "null", "-"]
    try:
        ok = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            timeout=15).returncode == 0
    except (OSError, subprocess.SubprocessError):
        ok = False
    _BURST_CACHE[ffmpeg_bin] = ok
    logger.info(f"FFmpeg {'supports' if ok else 'lacks'} -readrate_initial_burst "
                f"({'fast live start' if ok else 'falling back to -re'})")
    return ok


def realtime_pace_args(ffmpeg_bin: str, burst_seconds: float) -> tuple[str, ...]:
    """Input pacing for a real-time (live) read.

    With ``burst_seconds`` > 0 and a capable ffmpeg: read the first
    ``burst_seconds`` at full speed, then at 1x.  Otherwise plain ``-re``.
    """
    if burst_seconds and burst_seconds > 0 and supports_readrate_burst(ffmpeg_bin):
        return ("-readrate", "1", "-readrate_initial_burst", f"{burst_seconds:g}")
    return ("-re",)


def clear_cache() -> None:
    _BURST_CACHE.clear()
