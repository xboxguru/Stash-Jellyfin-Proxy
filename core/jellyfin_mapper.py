import os
import datetime
import hashlib
import logging
import re
import unicodedata
from typing import Dict, Any
import config
from core.device_profile import direct_play_verdict, stash_transcode_resolution

logger = logging.getLogger(__name__)

# --- REFACTORED HELPERS (DRY) ---
def generate_image_tag(prefix: str, raw_id: str, cache_version: int, version=None) -> str:
    """Cache-busting image tag for an entity.

    Clients cache artwork by tag, so the tag must change when the art does.
    ``version`` is what changes with it: a scene's ``updated_at``, or the
    ``t=`` timestamp Stash puts on performer / studio / tag image URLs (see
    ``stash_image_version``).  ``cache_version`` (the admin page's "bump cache")
    still invalidates everything at once.
    """
    suffix = f"-{version}" if version else ""
    return hashlib.md5(f"{prefix}-{raw_id}-v{cache_version}{suffix}".encode()).hexdigest()


def stash_image_version(image_path) -> str | None:
    """The ``t=`` cache-buster on a Stash image URL (its entity's updated_at)."""
    if not image_path:
        return None
    match = re.search(r"[?&]t=([^&#]+)", str(image_path))
    return match.group(1) if match else None

def build_folder(name: str, folder_id: str, server_id: str, cache_version: int, is_collection: bool = False, collection_type: str = "movies", is_user_view: bool = False) -> dict:
    """Responsibility: Standardize the creation of Jellyfin virtual folders across all routes."""
    logo_hash = generate_image_tag("logo", "proxy", cache_version)
    
    folder = {
        "Name": name, 
        "SortName": name, 
        "Id": folder_id, 
        "Etag": logo_hash, # <-- FIX: Added Etag for Tunarr
        "DisplayPreferencesId": folder_id,
        "ServerId": server_id, 
        "Type": "UserView" if is_user_view else ("CollectionFolder" if is_collection else "Folder"), 
        "IsFolder": True,
        "PrimaryImageAspectRatio": 1.7777777777777777,
        "ImageTags": {"Primary": logo_hash, "Thumb": logo_hash},
        "HasPrimaryImage": True, "HasThumb": True, "HasBackdrop": True, 
        "BackdropImageTags": [logo_hash]
    }
    
    if is_collection or is_user_view: 
        folder["CollectionType"] = collection_type
    if is_user_view:
        folder.update({
            "ItemId": folder_id,
            "ChannelId": None,
            "UserData": {"PlaybackPositionTicks": 0, "PlayCount": 0, "IsFavorite": False, "Played": False, "Key": hyphens(folder_id), "ItemId": folder_id},
            "LibraryOptions": {"PathInfos": []}, "Locations": [],
            "ImageBlurHashes": {}, "LocationType": "FileSystem", "MediaType": "Unknown"
        })
        
    return folder

def encode_id(prefix: str, raw_id: str) -> str:
    s = f"{prefix}-{raw_id}"
    hex_str = s.encode('utf-8').hex()
    if len(hex_str) > 32: return hashlib.md5(s.encode('utf-8')).hexdigest()
    return hex_str.ljust(32, '0')

def decode_id(encoded_id: str) -> str:
    clean_id = encoded_id.replace("-", "")
    if clean_id.startswith("scene") or clean_id.startswith("person") or clean_id.startswith("studio"): return encoded_id
    # Vertical Multi-View items are minted with a 'vscene-' prefix so is_vertical_id()
    # can tell the compositor to trigger; normalize the leading 'v' away here so every
    # other consumer (images, metadata, userdata, streams) sees the plain 'scene-' id
    # and needs no changes.  Handle both the already-decoded and hex-encoded forms.
    if clean_id.startswith("vscene"):
        return "scene-" + encoded_id.split("-", 1)[1] if "-" in encoded_id else encoded_id
    try:
        decoded_str = bytes.fromhex(clean_id).decode('utf-8').replace("\x00", "").strip()
        if decoded_str.startswith("vscene-"):
            return decoded_str[1:]  # "vscene-11" -> "scene-11"
        if any(prefix in decoded_str for prefix in ["scene-", "person-", "studio-", "tag-", "root-", "filter-", "year-", "ch-", "channel-"]):
            return decoded_str
    except Exception: pass
    return encoded_id

def is_vertical_id(encoded_id: str) -> bool:
    """True if this encoded item id was minted for the Vertical Multi-View library.

    Vertical library items carry a 'vscene-' prefix (vs. the normal 'scene-') so the
    compositor triggers only for clips launched from the Vertical library, while
    decode_id() transparently normalizes them back to 'scene-' for every other
    consumer.  The same scene browsed from a normal library keeps its 'scene-' id
    and plays normally (Feature 1 decision 9).
    """
    if not encoded_id:
        return False
    clean_id = encoded_id.replace("-", "")
    if clean_id.startswith("vscene"):
        return True
    try:
        decoded = bytes.fromhex(clean_id).decode("utf-8").replace("\x00", "").strip()
        return decoded.startswith("vscene-")
    except Exception:
        return False

def generate_sort_name(title: str) -> str:
    """Sanitizes titles for strict Android TV / Wholphin alphabet grouping."""
    if not title:
        return ""

    # 1. Transliterate foreign characters (e.g., 'Amélie' -> 'amelie')
    sort_name = unicodedata.normalize('NFKD', str(title)).encode('ASCII', 'ignore').decode('utf-8')
    sort_name = sort_name.lower().strip()

    # 2. Strip leading punctuation and symbols
    # Removes `-`, `*`, `[`, `.`, spaces, etc. from the absolute beginning
    # so "- [ ] The Matrix" becomes "the matrix"
    stripped_prefix = re.sub(r'^[^a-z0-9]+', '', sort_name)
    if stripped_prefix: # Only apply if it didn't strip the entire title (e.g., title is literally "---")
        sort_name = stripped_prefix

    # 3. Strip leading articles (The, A, An)
    for article in ["the ", "a ", "an "]:
        if sort_name.startswith(article):
            sort_name = sort_name[len(article):].strip()
            break

    # 4. Pad numbers with zeros for natural sorting ("scene 2" -> "scene 000002")
    sort_name = re.sub(r'\d+', lambda x: x.group(0).zfill(6), sort_name)

    return sort_name

def hyphens(h: str) -> str:
    if len(h) != 32: return h
    return f"{h[:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:]}"

def _build_trickplay_dict(item_id: str, runtime_ticks: int, files: list) -> dict:
    if runtime_ticks <= 0 or not files: return {}
    video_width = int(files[0].get("width") or 1920)
    video_height = int(files[0].get("height") or 1080)
    aspect_ratio = video_width / video_height if video_height > 0 else 1.777
    actual_width = 160
    actual_height = int(actual_width / aspect_ratio)
    thumbnail_count = 81
    interval_ms = int((runtime_ticks / 10000) / thumbnail_count)
    return {item_id: {str(actual_width): {"Width": actual_width, "Height": actual_height, "TileWidth": 9, "TileHeight": 9, "ThumbnailCount": thumbnail_count, "Interval": interval_ms, "Bandwidth": 0}}}

_LANG_NAMES = {
    "eng": "English", "spa": "Spanish", "fra": "French", "deu": "German",
    "ita": "Italian", "por": "Portuguese", "jpn": "Japanese", "zho": "Chinese",
    "kor": "Korean", "rus": "Russian", "ara": "Arabic", "und": "Unknown",
}

# --- Jellyfin 12.x SDK completeness -------------------------------------------
# The Kotlin SDK (Findroid and other native clients) fails a whole response if
# any non-nullable field in the 12.x OpenAPI schema is missing ("Field
# 'IsOriginal' is required ... but it was missing"). Every MediaSource and
# MediaStream we emit goes through these so the required set lives in one place.
_SDK_STREAM_DEFAULTS = {
    "IsInterlaced": False, "IsDefault": False, "IsForced": False,
    "IsHearingImpaired": False, "IsOriginal": False, "IsExternal": False,
    "IsTextSubtitleStream": False, "SupportsExternalStream": False,
    "AudioSpatialFormat": "None",
}
_SDK_SOURCE_DEFAULTS = {
    "Protocol": "File", "Type": "Default", "IsRemote": False,
    "ReadAtNativeFramerate": False, "IgnoreDts": False, "IgnoreIndex": False,
    "GenPtsInput": False, "SupportsTranscoding": False, "SupportsDirectStream": False,
    "SupportsDirectPlay": False, "IsInfiniteStream": False,
    "UseMostCompatibleTranscodingProfile": False, "RequiresOpening": False,
    "RequiresClosing": False, "RequiresLooping": False, "SupportsProbing": False,
    "TranscodingSubProtocol": "http", "HasSegments": False,
}


def sdk_complete_stream(stream: dict) -> dict:
    """Fill the MediaStream fields the 12.x SDK requires (in place)."""
    for k, v in _SDK_STREAM_DEFAULTS.items():
        if stream.get(k) is None:
            stream[k] = v
    is_video = stream.get("Type") == "Video"
    if stream.get("VideoRange") is None:
        stream["VideoRange"] = "SDR" if is_video else "Unknown"
    if stream.get("VideoRangeType") is None:
        stream["VideoRangeType"] = "SDR" if is_video else "Unknown"
    return stream


def sdk_complete_media_source(source: dict) -> dict:
    """Fill the MediaSourceInfo fields (and its streams) the 12.x SDK requires (in place)."""
    for k, v in _SDK_SOURCE_DEFAULTS.items():
        if source.get(k) is None:
            source[k] = v
    for stream in source.get("MediaStreams") or []:
        sdk_complete_stream(stream)
    return source


def _build_subtitle_streams(item_id: str, captions: list) -> list:
    streams = []
    for i, cap in enumerate(captions):
        lang = cap.get("language_code") or "und"
        fmt = (cap.get("caption_type") or "srt").lower()
        codec = "subrip" if fmt == "srt" else fmt
        index = 2 + i
        lang_name = _LANG_NAMES.get(lang.lower(), lang.upper())
        streams.append({
            "Codec": codec,
            "Type": "Subtitle",
            "Language": lang,
            "Title": lang_name,
            "DisplayTitle": lang_name,
            "Index": index,
            "IsDefault": False,
            "IsForced": False,
            "IsExternal": True,
            "IsTextSubtitleStream": True,
            "SupportsExternalStream": True,
            "IsInterlaced": False,
            "IsHearingImpaired": False,
            "DeliveryMethod": "External",
            "DeliveryUrl": f"/videos/{item_id}/subtitles/{index}/stream.{fmt}"
        })
    return streams

def _apply_probe_to_streams(video_stream: dict, audio_stream: dict, info: dict | None) -> None:
    """Fill MediaStream fields from ffprobe (core.media_probe), so clients see the
    real bit depth, HDR / Dolby Vision range, profile, level and audio layout."""
    if not info:
        return
    v = info.get("video") or {}
    for key, value in (("BitDepth", v.get("bit_depth")), ("Profile", v.get("profile")),
                       ("Level", v.get("level")), ("PixelFormat", v.get("pix_fmt")),
                       ("RefFrames", v.get("ref_frames")), ("CodecTag", v.get("codec_tag")),
                       ("AverageFrameRate", v.get("framerate")), ("RealFrameRate", v.get("real_framerate")),
                       ("VideoRange", v.get("range")), ("VideoRangeType", v.get("range_type")),
                       ("ColorTransfer", v.get("color_transfer")), ("ColorPrimaries", v.get("color_primaries")),
                       ("ColorSpace", v.get("color_space")), ("DvProfile", v.get("dv_profile"))):
        if value is not None:
            video_stream[key] = value
    if v.get("interlaced") is not None:
        video_stream["IsInterlaced"] = bool(v["interlaced"])
    if v.get("anamorphic") is not None:
        video_stream["IsAnamorphic"] = bool(v["anamorphic"])
    a = info.get("audio") or {}
    for key, value in (("Channels", a.get("channels")), ("ChannelLayout", a.get("channel_layout")),
                       ("SampleRate", a.get("sample_rate")), ("BitRate", a.get("bitrate")),
                       ("Profile", a.get("profile")), ("BitDepth", a.get("bit_depth"))):
        if value is not None:
            audio_stream[key] = value


def _build_media_sources(item_id: str, path: str, files: list, runtime_ticks: int, title: str, captions: list = None, vertical: bool = False, force_transcode_only: bool = False, playback: dict | None = None) -> list:
    """``playback`` (PlaybackInfo only): {"device_profile": dict, "max_bitrate": int}
    from the client's request — lets a client that lists the file's container and
    codecs in its DirectPlayProfiles direct-play it, and sizes Stash transcodes to
    the client's bitrate cap."""
    if not path or not files: return []
    file_data = files[0]
    v_codec = str(file_data.get("video_codec") or "h264").lower()
    a_codec = str(file_data.get("audio_codec") or "aac").lower()
    container = str(file_data.get("format") or "mp4").lower()

    needs_transcode = v_codec not in ["h264", "h265", "hevc", "avc", "vp8", "vp9", "av1"] or container not in ["mp4", "m4v", "mov", "webm"]
    base_stream_flags = {"IsInterlaced": False, "IsDefault": True, "IsForced": False, "IsHearingImpaired": False, "IsExternal": False, "IsTextSubtitleStream": False, "SupportsExternalStream": False}

    video_stream = {**base_stream_flags, "Codec": v_codec, "Type": "Video", "Width": file_data.get("width") or 0, "Height": file_data.get("height") or 0, "Index": 0, "BitRate": file_data.get("bit_rate") or 0, "IsAVC": v_codec in ["h264", "avc"]}
    audio_stream = {**base_stream_flags, "Codec": a_codec, "Type": "Audio", "Index": 1, "Channels": 2}
    playback = playback or {}
    media_info = playback.get("media_info")
    _apply_probe_to_streams(video_stream, audio_stream, media_info)
    subtitle_streams = _build_subtitle_streams(item_id, captions or [])

    media_source = {
        "Id": item_id, "Path": path, "Protocol": "File", "Type": "Default", "Container": container,
        "RunTimeTicks": runtime_ticks, "IsRemote": False, "SupportsTranscoding": True, "VideoType": "VideoFile",
        "MediaStreams": [video_stream, audio_stream] + subtitle_streams, "MediaAttachments": [], "Formats": [], "RequiredHttpHeaders": {},
        "Name": title, "Size": int(file_data.get("size") or 0), "ReadAtNativeFramerate": False, "SupportsProbing": True,
        "IgnoreDts": False, "IgnoreIndex": False, "GenPtsInput": False, "IsInfiniteStream": False, "RequiresOpening": False, "RequiresClosing": False, "RequiresLooping": False, "HasSegments": False
    }

    forced_transcode = getattr(config, "ENABLE_FORCED_TRANSCODE", True)
    transcode_url = f"/Videos/{item_id}/master.m3u8"
    stash_res = stash_transcode_resolution(playback.get("max_bitrate"), file_data.get("height"))
    if stash_res:
        transcode_url += f"?StashResolution={stash_res}"
    # The client's DeviceProfile verdict: None when it sent no DirectPlayProfiles.
    profile_verdict, profile_reason = direct_play_verdict(
        playback.get("device_profile"), container, v_codec, a_codec,
        file_data.get("bit_rate"), file_data, media_info)
    client_direct_play = (
        needs_transcode and not vertical and not force_transcode_only and profile_verdict is True
    )
    # A browser-safe file the client's profile rules out (10-bit HEVC on an 8-bit
    # decoder, Dolby Vision on an HDR10 display, 5.1 audio on a stereo-only app...):
    # transcode instead of sending bytes the device can't decode.
    profile_blocks = not needs_transcode and not vertical and profile_verdict is False

    if vertical:
        # Vertical Multi-View: always drive the triptych compositor.  Advertise an
        # HLS transcode and disable direct play so the client fetches our composite
        # manifest instead of the raw file (mirrors the Live TV channel wiring).
        # endpoint_stream detects the vscene- id and redirects to a fresh session;
        # PlaybackInfo overrides this with a session-scoped URL when it runs first.
        media_source.update({"SupportsDirectPlay": False, "SupportsDirectStream": False, "TranscodingUrl": transcode_url, "TranscodingSubProtocol": "hls", "TranscodingContainer": "ts"})
        play_path = "forced-hls (vertical)"
    elif client_direct_play:
        # Not browser-safe, but the client's DeviceProfile lists this container +
        # codecs as direct-playable (e.g. MKV on ExoPlayer) — skip the transcode.
        # static=true tells endpoint_stream to send the original file instead of
        # redirecting to master.m3u8.
        media_source.update({"SupportsDirectPlay": True, "SupportsDirectStream": True, "DirectStreamUrl": f"/Videos/{item_id}/stream?static=true", "TranscodingSubProtocol": "http"})
        play_path = "directplay (client DeviceProfile)"
    elif needs_transcode:
        # Incompatible codec/container — direct play disabled, HLS transcode only (unchanged).
        media_source.update({"SupportsDirectPlay": False, "SupportsDirectStream": False, "TranscodingUrl": transcode_url, "TranscodingSubProtocol": "hls", "TranscodingContainer": "ts"})
        play_path = "forced-hls (incompatible)"
    elif forced_transcode and force_transcode_only:
        # Feature 2 — the client explicitly requested transcode-only for this play
        # (PlaybackInfo sent EnableDirectPlay=false + EnableTranscoding=true, i.e. the user
        # picked "Play with -> Transcoding").  Honor it: disable direct play and advertise the
        # Stash HLS TranscodingUrl only, so the client actually fetches master.m3u8 instead of
        # direct-playing the compatible file (§2.3.1 finding — clients ignore a TranscodingUrl
        # while DirectPlay is still advertised).
        media_source.update({"SupportsDirectPlay": False, "SupportsDirectStream": False, "TranscodingUrl": transcode_url, "TranscodingSubProtocol": "hls", "TranscodingContainer": "ts"})
        play_path = "forced-hls (client-requested)"
    elif profile_blocks:
        media_source.update({"SupportsDirectPlay": False, "SupportsDirectStream": False, "TranscodingUrl": transcode_url, "TranscodingSubProtocol": "hls", "TranscodingContainer": "ts"})
        play_path = f"forced-hls (client profile: {profile_reason})"
    else:
        # Compatible file, no explicit transcode request → DirectPlay only, and crucially NO
        # TranscodingUrl.  Advertising a TranscodingUrl *alongside* DirectPlay (the old
        # dual-advertise) made some clients — notably Firefox Jellyfin Web — load hls.js and
        # then deadlock against the direct .mp4 fetch (§2.10 risk, confirmed 2026-07-15).
        # Forced transcode stays fully available on demand: Wholphin/Fladder re-request
        # PlaybackInfo with EnableDirectPlay=false (handled by the branch above), and
        # SupportsTranscoding=true is still advertised so the client offers the option.  This
        # is identical whether the kill-switch is on or off — the flag now only gates whether
        # an explicit client transcode request (force_transcode_only) is honored.
        media_source.update({"SupportsDirectPlay": True, "SupportsDirectStream": True, "DirectStreamUrl": f"/Videos/{item_id}/stream", "TranscodingSubProtocol": "http"})
        play_path = "directplay (forced-transcode on demand)" if forced_transcode else "directplay-only"

    _probe_desc = (f"{(media_info or {}).get('video', {}).get('bit_depth')}-bit "
                   f"{(media_info or {}).get('video', {}).get('range_type')}") if media_info else "unprobed"
    logger.info(f"PlaybackInfo MediaSource: item={item_id} play_path={play_path} codec={v_codec}/{container} ({_probe_desc}) forced_transcode={forced_transcode} force_transcode_only={force_transcode_only} stash_resolution={stash_res or 'ORIGINAL'}")
    if profile_verdict is not None:
        logger.debug(f"PlaybackInfo DeviceProfile verdict: item={item_id} {profile_verdict} ({profile_reason})")
    return [sdk_complete_media_source(media_source)]

def _build_people(performers: list, cache_version: int, fake_blurhash: str) -> list:
    people_list = []
    for p in performers:
        if p.get("name") and p.get("id"):
            person = {
                "Name": p.get("name"), 
                "Type": "Actor", 
                "Role": "Actor", 
                "Id": encode_id("person", str(p["id"])), 
                "ImageBlurHashes": {}
            }
            if p.get("image_path"):
                p_tag = generate_image_tag("person", p['id'], cache_version, stash_image_version(p.get("image_path")))
                person["PrimaryImageTag"] = p_tag
                person["ImageBlurHashes"] = {"Primary": {p_tag: fake_blurhash}}
            people_list.append(person)
    return people_list

def _build_dates(date_str: str, created_at_str: str, now_iso: str, recent_days_limit: int) -> dict:
    result = {"_is_recent": False}
    if created_at_str:
        base_time = created_at_str.replace("Z", "").replace(" ", "T")[:19]
        formatted_created = f"{base_time}.0000000Z"
        if recent_days_limit > 0:
            try:
                dt = datetime.datetime.strptime(base_time, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=datetime.timezone.utc)
                if (datetime.datetime.now(datetime.timezone.utc) - dt).days <= recent_days_limit: result["_is_recent"] = True
            except Exception: pass
    else: formatted_created = now_iso

    result["DateCreated"] = formatted_created
    if date_str and len(date_str) >= 4:
        try:
            result["ProductionYear"] = int(date_str[:4])
            clean_date = f"{date_str}-01-01" if len(date_str) == 4 else f"{date_str}-01" if len(date_str) == 7 else date_str
            result["PremiereDate"] = f"{clean_date}T00:00:00.0000000Z"
        except (ValueError, TypeError) as e:
            logger.warning(f"Failed to parse date '{date_str}': {e}")
            result["PremiereDate"] = formatted_created
            result["ProductionYear"] = int(formatted_created[:4])
    else:
        result["PremiereDate"] = formatted_created
        result["ProductionYear"] = int(formatted_created[:4])
    return result

def _build_studios(studio_obj: dict, cache_version: int, fake_blurhash: str) -> list:
    if not studio_obj or not studio_obj.get("name"): return []
    studio_id = studio_obj.get("id")
    studio_item = {"Name": studio_obj.get("name"), "Id": encode_id("studio", str(studio_id)), "ImageBlurHashes": {}}
    if studio_obj.get("image_path"):
        s_tag = generate_image_tag("studio", studio_id, cache_version, stash_image_version(studio_obj.get("image_path")))
        studio_item.update({"PrimaryImageTag": s_tag, "ImageTags": {"Primary": s_tag}, "ImageBlurHashes": {"Primary": {s_tag: fake_blurhash}}})
    return [studio_item]

def _with_cached_probe(playback: dict | None, scene: dict) -> dict:
    """``playback`` plus the cached ffprobe details for this scene, if any (no I/O
    beyond the in-memory cache), so browse and detail responses report the real
    stream properties once a file has been probed."""
    playback = dict(playback or {})
    if playback.get("media_info") is None:
        from core import media_probe
        playback["media_info"] = media_probe.cached_info(scene)
    return playback


def build_user_data(scene: Dict[str, Any], item_id: str) -> dict:
    """An item's Jellyfin UserData from its Stash scene — shared by item
    responses and the WebSocket's UserDataChanged (core.userdata_events)."""
    resume_seconds = scene.get("resume_time") or 0
    play_count = scene.get("play_count") or 0
    user_data = {
        "PlaybackPositionTicks": int(resume_seconds * 10000000),
        "PlayCount": play_count,
        "IsFavorite": ((scene.get("rating100") or 0) > 0) if getattr(config, "FAVORITE_ACTION", "o_counter").lower() == "rating" else ((scene.get("o_counter") or 0) > 0),
        "Played": play_count > 0, "Key": hyphens(item_id), "ItemId": item_id,
    }
    files = scene.get("files") or []
    duration = (files[0].get("duration") or 0) if files else 0
    if resume_seconds and duration:
        user_data["PlayedPercentage"] = round(min(100.0, resume_seconds / duration * 100), 2)
    return user_data


def format_jellyfin_item(scene: Dict[str, Any], parent_id: str = None, vertical: bool = False, force_transcode_only: bool = False, playback: dict | None = None) -> Dict[str, Any]:
    raw_id = str(scene.get("id"))
    # Vertical-library items get a 'vscene-' id so playback triggers the compositor;
    # decode_id() normalizes it back to 'scene-' everywhere else (see is_vertical_id).
    item_id = encode_id("vscene" if vertical else "scene", raw_id)
    cache_version = getattr(config, "CACHE_VERSION", 0)
    fake_blurhash = "LKO2?U%2Tw=w]~RBVZRi};RPxuwH"
    files = scene.get("files") or []
    
    path = (files[0].get("path") or "").replace("\\", "/") if files else ""
    runtime_ticks = int((files[0].get("duration") or 0) * 10000000) if files else 0
    title = scene.get("title") or scene.get("code") or (os.path.splitext(os.path.basename(path))[0] if path else f"Scene {raw_id}")
    
    # updated_at moves when the cover changes (Stash's own screenshot URL uses it as ?t=).
    art_version = scene.get("updated_at")
    primary_tag = generate_image_tag("scene", raw_id, cache_version, art_version)
    backdrop_tag = generate_image_tag("backdrop", raw_id, cache_version, art_version)

    item = {
        "Name": title, 
        "SortName": generate_sort_name(title), 
        "Id": item_id, 
        "Etag": primary_tag,
        "OfficialRating": "XXX",
        "CommunityRating": scene.get("o_counter"),
        "CriticRating": scene.get("rating100"),
        "ServerId": getattr(config, "SERVER_ID", "stash-proxy"),
        "Type": "Movie", "IsFolder": False, "MediaType": "Video", "ParentId": parent_id if parent_id else encode_id("root", "scenes"),
        "LocationType": "FileSystem",
        "LockedFields": [],
        "LockData": False,
        "CanDelete": True,
        "CanDownload": True,
        "HasPrimaryImage": True, "HasBackdrop": True, "ImageTags": {"Primary": primary_tag, "Thumb": primary_tag}, 
        "PrimaryImageAspectRatio": 1.777, "BackdropImageTags": [backdrop_tag],
        "ImageBlurHashes": {"Primary": {primary_tag: fake_blurhash}, "Thumb": {primary_tag: fake_blurhash}, "Backdrop": {backdrop_tag: fake_blurhash}},
        "RunTimeTicks": runtime_ticks, "Width": (files[0].get("width") or 0) if files else 0, "Height": (files[0].get("height") or 0) if files else 0,
        "Trickplay": _build_trickplay_dict(item_id, runtime_ticks, files),
        "MediaSources": _build_media_sources(item_id, path, files, runtime_ticks, title, scene.get("captions"), vertical=vertical, force_transcode_only=force_transcode_only, playback=_with_cached_probe(playback, scene)),
        "People": _build_people(scene.get("performers") or [], cache_version, fake_blurhash),
        "Studios": _build_studios(scene.get("studio"), cache_version, fake_blurhash),
        "UserData": build_user_data(scene, item_id),
    }
    
    # --- NEW: Map Stash Markers to Jellyfin Chapters (Path B - Router) ---
    try:
        chapters = []
        seen_ticks = set()
        
        # 1. 0-tick starting chapter (Maps to image_index = 0)
        chapters.append({
            "StartPositionTicks": 0,
            "Name": "Start",
            "ImageTag": generate_image_tag("chapter", f"{raw_id}_0", cache_version),
            "ImageDateModified": "0001-01-01T00:00:00.0000000Z"
        })
        seen_ticks.add(0)
        
        # 2. Sort markers FIRST so array indexes perfectly match Jellyfin requests
        markers = scene.get("scene_markers") or []
        markers.sort(key=lambda x: float(x.get("seconds", 0)))
        
        for idx, marker in enumerate(markers):
            raw_seconds = marker.get("seconds")
            if raw_seconds is None: 
                continue
                
            seconds = float(raw_seconds)
            ticks = int(seconds * 10000000)
            
            if ticks in seen_ticks: 
                continue
            seen_ticks.add(ticks)
            
            marker_title = marker.get("title")
            if not marker_title and marker.get("primary_tag"):
                marker_title = marker["primary_tag"].get("name")
                
            final_title = str(marker_title).strip() if marker_title else f"Chapter {len(chapters)}"
            
            # Use idx + 1 because 0 is the "Start" chapter
            chapter_img_tag = generate_image_tag("chapter", f"{raw_id}_{idx+1}", cache_version)
            
            chapters.append({
                "StartPositionTicks": ticks,
                "Name": final_title,
                "ImageTag": chapter_img_tag,
                "ImageDateModified": "0001-01-01T00:00:00.0000000Z"
            })
            
        if len(chapters) > 1:
            item["Chapters"] = chapters
            
    except Exception as e:
        logger.error(f"Failed to parse markers for scene {raw_id}: {e}")
    # ------------------------------------------------------------
    
    now_iso = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.0000000Z")
    dates_info = _build_dates(scene.get("date"), scene.get("created_at"), now_iso, getattr(config, "RECENT_DAYS", 14))
    
    item_tags = [t.get("name") for t in scene.get("tags") or [] if t.get("name")]
    if dates_info.pop("_is_recent", False): item_tags.append("Recently Added")
    if (scene.get("o_counter") or 0) >= 1: item_tags.append("Onot0")
    
    item["Tags"] = item_tags
    item["Genres"] = item_tags[:10]
    item.update(dates_info)

    overview_parts = [scene.get("details", "")] if scene.get("details") else []
    if scene.get("studio") and scene["studio"].get("name"): overview_parts.append(f"Studio: {scene['studio']['name']}")
    item["Overview"] = "\n\n".join(overview_parts)

    return item

def get_metadata_editor_info() -> Dict[str, Any]:
    """Responsibility: Provide the static layout options for the Jellyfin Metadata Editor UI."""
    return {
        "ParentalRatingOptions": [
            {"Name": "Unrated", "Value": 0},
            {"Name": "PG-13", "Value": 13},
            {"Name": "R", "Value": 17},
            {"Name": "XXX", "Value": 1000}
        ],
        "Countries": [
            {"Name": "US", "DisplayName": "United States", "TwoLetterISORegionName": "US", "ThreeLetterISORegionName": "USA"},
            {"Name": "JP", "DisplayName": "Japan", "TwoLetterISORegionName": "JP", "ThreeLetterISORegionName": "JPN"}
        ],
        "Cultures": [
            {"Name": "English", "DisplayName": "English", "TwoLetterISOLanguageName": "en", "ThreeLetterISOLanguageName": "eng"}
        ],
        "ExternalIdInfos": [
            {"Name": "Stash", "Key": "Stash", "Type": "Movie"}
        ],
        "ContentTypeOptions": []
    }