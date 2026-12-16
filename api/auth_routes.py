import logging
import uuid
import random
import time
import os
import ipaddress
from datetime import datetime, timezone
from starlette.responses import JSONResponse, PlainTextResponse, Response, StreamingResponse
from starlette.requests import Request
import config
from core.redact import redact
import state
from api.middleware import query_param
from api.ui_routes import _check_login_rate_limit, _record_login_failure

logger = logging.getLogger(__name__)

def _get_full_user() -> dict:
    """Generates a strictly-typed UserDto matched EXACTLY to the main branch."""
    valid_jellyfin_id = "00000000-0000-0000-0000-000000000001"
    server_id = getattr(config, "SERVER_ID", "stash-proxy-server-id")
    expected_user = str(getattr(config, "SJS_USER", "admin")).strip() or "admin"
    expected_pass = str(getattr(config, "SJS_PASSWORD", "")).strip()
    has_pass = bool(expected_pass)

    return {
        "Name": expected_user,
        "ServerId": server_id,
        "Id": valid_jellyfin_id,
        "HasPassword": has_pass,
        "HasConfiguredPassword": has_pass,
        "HasConfiguredEasyPassword": False,
        "EnableAutoLogin": False,
        "LastLoginDate": "2026-01-01T00:00:00.0000000Z",
        "LastActivityDate": "2026-01-01T00:00:00.0000000Z",
        "Configuration": {
            "AudioLanguagePreference": "",
            "PlayDefaultAudioTrack": True,
            "SubtitleLanguagePreference": "",
            "DisplayMissingEpisodes": True,
            "GroupedFolders": [],
            "SubtitleMode": "Default",
            "DisplayCollectionsView": False,
            "EnableLocalPassword": False,
            "OrderedViews": [],
            "LatestItemsExcludes": [],
            "MyMediaExcludes": [],  
            "HidePlayedInLatest": True,
            "RememberAudioSelections": True,
            "RememberSubtitleSelections": True,
            "EnableNextEpisodeAutoPlay": True,
            "CastReceiverId": "F007D354" 
        },
        "Policy": {
            "IsAdministrator": True,
            "IsHidden": False,
            "EnableCollectionManagement": False, 
            "EnableSubtitleManagement": False,   
            "EnableLyricManagement": False,      
            "IsDisabled": False,
            "BlockedTags": [],
            "AllowedTags": [],                   
            "EnableUserPreferenceAccess": True,
            "AccessSchedules": [],
            "BlockUnratedItems": [],
            "EnableRemoteControlOfOtherUsers": True,
            "EnableSharedDeviceControl": True,
            "EnableRemoteAccess": True,
            "EnableLiveTvManagement": False,
            "EnableLiveTvAccess": getattr(config, "ENABLE_LIVE_TV", False) and (getattr(config, "ENABLE_TUNARR", False) or getattr(config, "ENABLE_STASH_CHANNELS", False)),
            "EnableMediaPlayback": True,
            "EnableAudioPlaybackTranscoding": True,
            "EnableVideoPlaybackTranscoding": True,
            "EnablePlaybackRemuxing": True,
            "ForceRemoteSourceTranscoding": False,
            "EnableContentDeletion": False,
            "EnableContentDeletionFromFolders": [],
            "EnableContentDownloading": True,
            "EnableSyncTranscoding": False,
            "EnableMediaConversion": False,
            "EnabledDevices": [],
            "EnableAllDevices": True,
            "EnabledChannels": [],
            "EnableAllChannels": True,
            "EnabledFolders": [],
            "EnableAllFolders": True,
            "InvalidLoginAttemptCount": 0,
            "LoginAttemptsBeforeLockout": -1, 
            "MaxActiveSessions": 0,
            "EnablePublicSharing": False,
            "BlockedMediaFolders": [],
            "BlockedChannels": [],
            "RemoteClientBitrateLimit": 0,
            "AuthenticationProviderId": "Jellyfin.Server.Implementations.Users.DefaultAuthenticationProvider",
            "PasswordResetProviderId": "Jellyfin.Server.Implementations.Users.DefaultPasswordResetProvider",
            "SyncPlayAccess": "CreateAndJoinGroups"
        }
    }

def _parse_client_info(request: Request, body_data: dict) -> dict:
    """Extracts client details from the JSON body or X-Emby-Authorization header."""
    info = {"Client": "Jellyfin-Client", "Device": "Device", "DeviceId": "proxy-v2-id", "Version": "1.0.0"}
    if body_data:
        info.update(body_data)
    
    auth_header = request.headers.get("authorization", "") or request.headers.get("x-emby-authorization", "")
    if auth_header:
        parts = auth_header.replace("MediaBrowser ", "").split(",")
        for part in parts:
            if "=" in part:
                k, v = part.split("=", 1)
                k = k.strip()
                v = v.strip().strip('"')
                if k == "Client": info["Client"] = v
                elif k == "Device": info["Device"] = v
                elif k == "DeviceId": info["DeviceId"] = v
                elif k == "Version": info["Version"] = v
    return info

def _build_auth_payload(request: Request, fake_user: dict, request_data: dict) -> dict:
    """Builds the full auth payload, completely mirroring the main branch SessionInfo."""
    server_id = getattr(config, "SERVER_ID", "stash-proxy-server-id")
    access_token = getattr(config, "PROXY_API_KEY", "")
    client_info = _parse_client_info(request, request_data)

    return {
        "User": fake_user,
        "SessionInfo": {
            "PlayState": {
                "CanSeek": False,
                "IsPaused": False,
                "IsMuted": False,
                "RepeatMode": "RepeatNone",
                "PlaybackOrder": "Default"
            },
            "AdditionalUsers": [],
            "Capabilities": {
                "PlayableMediaTypes": [],
                "SupportedCommands": [],
                "SupportsMediaControl": False,
                "SupportsPersistentIdentifier": True
            },
            "RemoteEndPoint": request.client.host if request.client else "127.0.0.1",
            "PlayableMediaTypes": [],
            "Id": "00000000000000000000000000000002",
            "UserId": fake_user["Id"],
            "UserName": fake_user["Name"],
            "Client": client_info.get("Client"),
            "LastActivityDate": "2026-01-01T00:00:00.0000000Z",
            "LastPlaybackCheckIn": "0001-01-01T00:00:00.0000000Z",
            "DeviceName": client_info.get("Device"),
            "DeviceId": client_info.get("DeviceId"),
            "ApplicationVersion": client_info.get("Version"),
            "IsActive": True,
            "SupportsMediaControl": False,
            "SupportsRemoteControl": False,
            "NowPlayingQueue": [],
            "NowPlayingQueueFullItems": [],
            "HasCustomDeviceName": False,
            "ServerId": server_id,
            "SupportedCommands": []
        },
        "AccessToken": str(access_token),
        "ServerId": str(server_id)
    }


# --- Standard Auth Endpoints ---

async def endpoint_public_users(request: Request):
    valid_jellyfin_id = "00000000-0000-0000-0000-000000000001"
    expected_user = str(getattr(config, "SJS_USER", "admin")).strip() or "admin"
    has_pass = bool(str(getattr(config, "SJS_PASSWORD", "")).strip())
    
    return JSONResponse([{
        "Name": expected_user,
        "Id": valid_jellyfin_id,
        "ServerId": getattr(config, "SERVER_ID", ""),
        "HasPassword": has_pass,
        "HasConfiguredPassword": has_pass,
        "HasConfiguredEasyPassword": False,
        "PrimaryImageTag": None
    }])

async def endpoint_user(request: Request):
    return JSONResponse(_get_full_user())

async def endpoint_users(request: Request):
    return JSONResponse([_get_full_user()])

async def endpoint_authenticate_by_name(request: Request):
    try: data = await request.json()
    except Exception: data = {}

    client_ip = request.client.host if request.client else "127.0.0.1"

    if not _check_login_rate_limit(client_ip):
        logger.warning(f"Rate limit exceeded for login attempts from {client_ip}")
        return JSONResponse({"error": "Too many login attempts"}, status_code=429)

    username = data.get("Username", data.get("username", ""))
    password = data.get("Pw", data.get("pw", data.get("Password", "")))

    expected_user = str(getattr(config, "SJS_USER", "")).strip()
    expected_pass = str(getattr(config, "SJS_PASSWORD", "")).strip()

    if expected_user and (username.lower() != expected_user.lower() or password != expected_pass):
        _record_login_failure(client_ip)
        logger.warning(f"Failed authentication attempt for user '{username}' from IP {client_ip}")
        return JSONResponse({"error": "Invalid username or password"}, status_code=401)

    logger.info(f"User '{username}' successfully authenticated from {client_ip}")
    return JSONResponse(_build_auth_payload(request, _get_full_user(), data))

# --- System Endpoints ---

async def endpoint_system_info_public(request: Request):
    host = request.headers.get("host", "192.168.0.21:8096") 
    return JSONResponse({
        "LocalAddress": f"http://{host}",
        "ServerName": getattr(config, "SERVER_NAME", "Stash Proxy"),
        "Version": config.JELLYFIN_SERVER_VERSION, "ProductName": "Jellyfin Server", "OperatingSystem": "Linux",
        "Id": getattr(config, "SERVER_ID", "stash-proxy-unique-id"), "StartupWizardCompleted": True   
    })

async def endpoint_system_info(request: Request):
    host = request.headers.get("host", f"127.0.0.1:{getattr(config, 'PROXY_PORT', 8096)}")
    return JSONResponse({
        "LocalAddress": f"{request.url.scheme}://{host}",
        "ServerName": getattr(config, "SERVER_NAME", "Stash Proxy") or "Stash Proxy",
        "Version": config.JELLYFIN_SERVER_VERSION, "ProductName": "Jellyfin Server", "OperatingSystem": "Linux",
        "Id": getattr(config, "SERVER_ID", "stash-proxy-server-id-01"), "StartupWizardCompleted": True,
        # jellyfin-web 10.10+ iterates CastReceiverApplications on the Playback
        # settings page; a missing field throws "undefined is not iterable".
        # These are Jellyfin's stock Chromecast receivers.
        "CastReceiverApplications": [
            {"Id": "F007D354", "Name": "Stable"},
            {"Id": "6F511C87", "Name": "Unstable"},
        ],
        "HasPendingRestart": False, "IsShuttingDown": False,
        "SupportsLibraryMonitor": False, "CanSelfRestart": False,
        "CanLaunchWebBrowser": False, "HasUpdateAvailable": False,
        "WebSocketPortNumber": int(getattr(config, "PROXY_PORT", 8096) or 8096),
    })

async def endpoint_system_ping(request: Request):
    return PlainTextResponse("Jellyfin Server")

async def endpoint_system_endpoint(request: Request):
    """Tell the client whether it is on the server's network.

    jellyfin-web 10.10+ skips its bitrate probe and allows LAN direct play
    only when IsInNetwork is true. Without this route the blackhole answers
    `{}`, every client counts as remote, and the bitrate probe can cap
    "Auto" quality at a tiny bitrate.
    """
    from api.middleware import get_client_ip
    try:
        addr = ipaddress.ip_address(get_client_ip(request.scope))
        is_local = addr.is_loopback
        in_network = addr.is_private or addr.is_loopback or addr.is_link_local
    except ValueError:
        is_local = in_network = False
    return JSONResponse({"IsLocal": is_local, "IsInNetwork": in_network})

_BITRATE_TEST_MAX_BYTES = 100_000_000  # Jellyfin's own cap
_BITRATE_TEST_CHUNK = os.urandom(64 * 1024)  # incompressible filler

async def endpoint_bitrate_test(request: Request):
    """Send `Size` bytes so the client can measure throughput (as Jellyfin does)."""
    try:
        size = int(request.query_params.get("size") or request.query_params.get("Size") or 102400)
    except ValueError:
        size = 102400
    size = max(1, min(size, _BITRATE_TEST_MAX_BYTES))

    async def body():
        remaining = size
        while remaining > 0:
            n = min(remaining, len(_BITRATE_TEST_CHUNK))
            yield _BITRATE_TEST_CHUNK[:n]
            remaining -= n

    return StreamingResponse(body(), media_type="application/octet-stream",
                             headers={"Content-Length": str(size), "Cache-Control": "no-store"})

async def endpoint_empty_json_list(request: Request):
    """List-shaped endpoints the proxy has no data for (cultures, countries,
    parental ratings, grouping options). The web client iterates these, so
    the blackhole's `{}` crashes pages such as Playback settings."""
    return JSONResponse([])

async def endpoint_branding_configuration(request: Request):
    return JSONResponse({})

async def endpoint_client_log(request: Request):
    """Intercepts client application logs and saves them to disk for debugging."""
    try:
        # 1. Grab the raw log text sent by the app
        body = await request.body()
        client_ip = request.client.host if request.client else "unknown"
        max_bytes = int(getattr(config, "CLIENT_LOG_MAX_BYTES", 1048576))
        if len(body) > max_bytes:
            logger.warning(f"Rejected oversized client log upload from {client_ip}: {len(body)} bytes")
            return JSONResponse({"error": "Log payload too large"}, status_code=413)
        
        # 2. Extract the actual Client Name using our existing helper
        client_info = _parse_client_info(request, {})
        client_name = client_info.get("Client", "UnknownClient")
        
        # Sanitize the client name so it's safe for Windows/Linux filesystems
        safe_client_name = "".join(c if c.isalnum() else "_" for c in client_name).strip("_")
        
        # 3. Ensure the client_logs directory exists
        log_dir = os.path.join(getattr(config, "LOG_DIR", "."), "client_logs")
        os.makedirs(log_dir, exist_ok=True)
        
        # 4. Save with format: Jellyfin_AndroidTV_192.168.0.173_1775085060.log
        filename = os.path.join(log_dir, f"{safe_client_name}_{client_ip}_{int(time.time())}.log")
        
        # Client logs routinely contain the client's proxy token (api_key= in
        # URLs, X-Emby-Token headers); mask credentials before they hit disk.
        with open(filename, "w", encoding="utf-8") as f:
            f.write(redact(body.decode("utf-8", errors="replace")))
            
        logger.info(f"Client crash log saved to {filename}")
        
    except Exception as e:
        logger.error(f"Failed to save client log: {e}")
        return JSONResponse({"error": redact(str(e))}, status_code=500)
        
    # Always return OK so the client knows it was received
    return JSONResponse({"FileName": os.path.basename(filename)})

# --- Quick Connect Endpoints ---
async def endpoint_quickconnect_enabled(request: Request):
    return Response(content="true", media_type="application/json")

async def endpoint_quickconnect_initiate(request: Request):
    state.clean_expired_quick_connects() 
    secret = str(uuid.uuid4())
    code = str(random.randint(100000, 999999))
    timestamp = time.time()
    
    state.quick_connect_sessions[secret] = {
        "code": code, 
        "authorized": False, 
        "timestamp": timestamp
    }
    logger.debug("QuickConnect initiated for a client session.")
    
    # Parse the client info to populate the required fields
    client_info = _parse_client_info(request, {})
    
    # Return the full QuickConnectResult object instead of just Secret/Code
    response_data = {
        "Authenticated": False,
        "Secret": secret,
        "Code": code,
        "DeviceId": client_info.get("DeviceId", "proxy-handshake-device"),
        "DeviceName": client_info.get("Device", "Stash Proxy Handshake"),
        "AppName": client_info.get("Client", "Stash-Jellyfin-Proxy"),
        "AppVersion": client_info.get("Version", "1.0.0"),
        "DateAdded": datetime.fromtimestamp(timestamp, tz=timezone.utc).isoformat().replace("+00:00", "Z")
    }
    
    return JSONResponse(response_data)

def _approve_quick_connect_code(code) -> bool:
    """Mark the pending Quick Connect session with this code as authorized."""
    if not code:
        return False
    state.clean_expired_quick_connects()
    for session in state.quick_connect_sessions.values():
        if session["code"] == str(code):
            session["authorized"] = True
            return True
    return False


async def endpoint_quickconnect_connect(request: Request):
    secret = query_param(request, "secret")
    session = state.quick_connect_sessions.get(secret)
    
    if not session:
        return Response(status_code=404)
        
    client_info = _parse_client_info(request, {})
    
    response_data = {
        "Authenticated": session.get("authorized", False),
        "Secret": secret,
        "Code": session["code"],
        "DeviceId": client_info.get("DeviceId", "proxy-handshake-device"),
        "DeviceName": client_info.get("Device", "Stash Proxy Handshake"),
        "AppName": client_info.get("Client", "Stash-Jellyfin-Proxy"),
        "AppVersion": client_info.get("Version", "1.0.0"),
        "DateAdded": datetime.fromtimestamp(session["timestamp"], tz=timezone.utc).isoformat().replace("+00:00", "Z")
    }
    return JSONResponse(response_data)

async def endpoint_quickconnect_authorize(request: Request):
    """Admin-page approval (``/api/quickconnect/authorize``).

    Only answered on the admin (UI) port: on the client port the ``/api/`` prefix
    is public whenever REQUIRE_AUTH_FOR_CONFIG is off, which would let a client
    approve its own code and log in without a password.
    """
    from api.middleware import get_arrival_port
    if get_arrival_port(request) != int(getattr(config, "UI_PORT", 8097)):
        return JSONResponse({"Error": "Not found"}, status_code=404)
    if _approve_quick_connect_code(query_param(request, "code")):
        logger.info("QuickConnect Web UI approved a code.")
        return JSONResponse({"Success": True})
    return JSONResponse({"Error": "Invalid code"}, status_code=400)


async def endpoint_quickconnect_authorize_client(request: Request):
    """Jellyfin ``POST /QuickConnect/Authorize?code=…`` from a signed-in client
    (jellyfin-web Settings → Quick Connect).  The middleware has already checked
    the caller's token; Jellyfin answers with a bare boolean."""
    if _approve_quick_connect_code(query_param(request, "code")):
        logger.info("QuickConnect: a signed-in client approved a code.")
        return JSONResponse(True)
    return JSONResponse({"Error": "Unknown quick connect code"}, status_code=404)

async def endpoint_authenticate_by_quickconnect(request: Request):
    """Finalizes QuickConnect by swapping Secret for Token."""
    try:
        data = await request.json()
        secret = data.get("Secret")
    except Exception:
        return Response(status_code=400)

    session = state.quick_connect_sessions.get(secret)
    if not session or not session.get("authorized"):
        return Response(status_code=401)

    logger.info("Finalizing QuickConnect login.")
    
    user_data = _get_full_user()
    response_payload = _build_auth_payload(request, user_data, data)
    
    del state.quick_connect_sessions[secret]
    return JSONResponse(response_payload)

async def endpoint_blackhole(request: Request):
    path_lower = request.url.path.lower()
    
    if "syncplay" in path_lower: return JSONResponse([])
    if "sessions" in path_lower and request.method == "GET": return JSONResponse([])
    if "branding/css" in path_lower: return Response(content="", media_type="text/css")

    array_endpoints = ["/plugins", "/scheduledtasks", "/channels", "/providers"]
    if any(x in path_lower for x in array_endpoints): return JSONResponse([])

    if "/livetv" in path_lower:
        return JSONResponse({"Items": [], "TotalRecordCount": 0, "StartIndex": 0})

    if "configuration" in path_lower:
        return JSONResponse({"PlayDefaultAudioTrack": True, "SubtitleMode": "Default"})

    logger.warning(f"Blackhole: {request.method} {request.url.path}")
    return JSONResponse({})