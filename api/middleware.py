import re
import urllib.parse
import logging
import time
import ipaddress
from urllib.parse import urlparse
import config
import state

logger = logging.getLogger(__name__)

PUBLIC_ENDPOINTS = {
    "/", "/system/info/public", "/system/info", "/public/system/info",
    "/web/index.html", "/health", "/users/authenticatebyname", "/system/ping",
    "/users/public", "/quickconnect/initiate", "/quickconnect/enabled",
    "/quickconnect/connect", "/users/authenticatewithquickconnect", "/favicon.ico", "/branding/configuration", 
    "/clientlog/document",
    "/api/auth/check",
    "/api/auth/login",
    "/api/auth/logout",
    "/api/login",
    "/api/logout"
}
PUBLIC_PREFIXES = ["/web/", "/assets/", "/api/"]
PUBLIC_API_ENDPOINTS = {
    "/api/auth/check",
    "/api/auth/login",
    "/api/auth/logout",
    "/api/login",
    "/api/logout",
}

def _ip_matches(client_ip: str, entries: list) -> bool:
    """Check if client_ip matches any entry in the list — exact IPs or CIDR ranges (e.g. 192.168.1.0/24)."""
    try:
        addr = ipaddress.ip_address(client_ip)
        for entry in entries:
            try:
                net = ipaddress.ip_network(str(entry), strict=False)
                if addr in net:
                    return True
            except ValueError:
                continue
    except ValueError:
        pass
    return False

def query_param(request, name, default=None):
    """A query parameter, matched case-insensitively.

    Jellyfin is ASP.NET, which binds query names in any case, and clients rely
    on it (jellyfin-web 12.x sends ``Secret=``, others ``secret=``).
    """
    name = name.lower()
    return next((v for k, v in request.query_params.items() if k.lower() == name), default)


def query_values(request, name, default=None):
    """Every value of a query parameter (case-insensitive), joined with commas.

    Repeated parameters (``?Fields=a&Fields=b``) are all kept; ``query_param``
    keeps only one.
    """
    name = name.lower()
    values = [v for k, v in request.query_params.multi_items() if k.lower() == name]
    return ",".join(values) if values else default


def get_arrival_port(request):
    """The port the connection actually arrived on: the listener (8096 proxy /
    8097 UI), not the Host header.

    Behind a reverse proxy the Host header is the public name with no port
    (e.g. sjp.example.com), so request.url.port says nothing about which
    listener took the request. scope["server"] is the bound socket. Fall back
    to the Host-derived port only when the server sets no "server" entry.
    """
    server = request.scope.get("server")
    if server and len(server) > 1 and server[1] is not None:
        return int(server[1])
    return request.url.port


def _arrived_on_client_port(scope) -> bool:
    """True when the connection came in on the Jellyfin client listener
    (PROXY_PORT) and that listener is separate from the admin UI's."""
    proxy_port = int(getattr(config, "PROXY_PORT", 8096))
    if proxy_port == int(getattr(config, "UI_PORT", 8097)):
        return False
    server = scope.get("server")
    return bool(server and len(server) > 1 and server[1] is not None and int(server[1]) == proxy_port)


def get_client_ip(scope) -> str:
    """Extract client IP safely, accounting for reverse proxies."""
    client = scope.get("client")
    direct_client_ip = client[0] if client else "127.0.0.1"
    trust_proxy_headers = bool(getattr(config, "TRUST_PROXY_HEADERS", False))
    trusted_proxy_ips = set(getattr(config, "TRUSTED_PROXY_IPS", []) or [])
    if not trust_proxy_headers:
        return direct_client_ip
    if trusted_proxy_ips and direct_client_ip not in trusted_proxy_ips:
        return direct_client_ip
    for name, value in scope.get("headers", []):
        if name.decode("latin1").lower() == "x-forwarded-for":
            return value.decode("latin1").split(",")[0].strip()
    return direct_client_ip

class AuthenticationMiddleware:
    """ASGI middleware that validates PROXY_API_KEY on protected endpoints."""

    def __init__(self, app):
        self.app = app

    def _get_host_from_headers(self, scope) -> str:
        for key, value in scope.get("headers", []):
            if key.decode("latin1").lower() == "host":
                return value.decode("latin1").strip().lower()
        return ""

    def _is_same_origin(self, scope) -> bool:
        host_header = self._get_host_from_headers(scope)
        if not host_header:
            return False
        for key, value in scope.get("headers", []):
            key_lower = key.decode("latin1").lower()
            if key_lower not in {"origin", "referer"}:
                continue
            parsed = urlparse(value.decode("utf-8", errors="ignore"))
            origin_netloc = (parsed.netloc or "").lower()
            if parsed.scheme in {"http", "https"} and origin_netloc == host_header:
                return True
            return False
        # If browser strips these headers, fail closed for mutation endpoints.
        return False

    def _extract_jellyfin_token(self, scope) -> str | None:
        query_bytes = scope.get("query_string", b"")
        if query_bytes:
            parsed_query = {k.lower(): v for k, v in urllib.parse.parse_qs(query_bytes.decode("utf-8")).items()}
            token = parsed_query.get("api_key", [None])[0] or parsed_query.get("token", [None])[0]
            if token: return token.strip('"').strip("'").strip()

        for key, value in scope.get("headers", []):
            key_lower = key.decode().lower()
            value_str = value.decode("utf-8", errors="ignore")

            if key_lower in ["x-emby-token", "x-mediabrowser-token"]:
                return value_str.strip('"').strip("'").strip()
            elif key_lower in ["authorization", "x-emby-authorization"]:
                if value_str.startswith("Bearer "):
                    return value_str[7:].strip('"').strip("'").strip()
                elif "token=" in value_str.lower():
                    match = re.search(r'token="?([^",\s]+)"?', value_str, re.IGNORECASE)
                    if match: return match.group(1).strip('"').strip("'").strip()
        return None

    def _is_image_or_video_authorized(self, path_lower: str, client_ip: str, scope) -> bool:
        is_media = (
            "/images/" in path_lower
            or "/videos/" in path_lower
            or (path_lower.startswith("/livetv/channels/") and ("stream" in path_lower or "/seg/" in path_lower or "tunarr-relay" in path_lower))
            or (path_lower.startswith("/vertical/") and ("master.m3u8" in path_lower or "/seg/" in path_lower))
        )
        if not is_media:
            return False
            
        static_ips = getattr(config, "AUTHENTICATED_IPS", [])
        if _ip_matches(client_ip, static_ips): return True
            
        auth_ips = getattr(state, "authenticated_ips", {})
        if isinstance(auth_ips, set): 
            auth_ips = {ip: time.time() for ip in auth_ips}
            state.authenticated_ips = auth_ips
        
        if client_ip in auth_ips:
            state.authenticated_ips[client_ip] = time.time()
            return True
            
        all_allowed = set(auth_ips.keys()).union(set(static_ips))
        for key, value in scope.get("headers", []):
            if key.decode("latin1").lower() in ["referer", "origin"]:
                header_val = value.decode("utf-8", errors="ignore")
                if any(re.search(rf"\b{re.escape(ip)}\b", header_val) for ip in all_allowed):
                    return True
        return False

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        start_time = time.time()
        
        original_path = scope.get("path", "")
        query_string = scope.get("query_string", b"").decode("utf-8", errors="ignore")
        method = scope.get("method", "UNK")
        client_ip = get_client_ip(scope)
        
        # --- EXTREME CATCH-ALL LOGGING ---
        full_url_for_log = f"{original_path}?{query_string}" if query_string else original_path
        
        # Check if it is a spammy dashboard polling route
        spammy_routes = ["/api/status", "/api/streams", "/api/logs", "/api/stats", "/api/config", "/api/sysinfo"]
        is_spammy = any(original_path.startswith(route) for route in spammy_routes)

        if is_spammy:
            logger.trace(f"[[ INBOUND ]] {method} {full_url_for_log} | IP: {client_ip}")
        else:
            logger.trace(f"[[ INBOUND ]] {method} {full_url_for_log} | IP: {client_ip}")
        # ---------------------------------

        path_lower = original_path.lower()
        
        # FIX: Strip trailing slashes so Jellyfin clients don't 404/401 randomly
        if path_lower != "/" and path_lower.endswith("/"):
            path_lower = path_lower[:-1]

        if not path_lower.startswith("/web/") and not path_lower.startswith("/assets/"):
            scope["path"] = path_lower

        if method == "OPTIONS":
            return await self.app(scope, receive, send)

        if path_lower.startswith("/emby/"): scope["path"] = path_lower[5:]
        elif path_lower == "/emby": scope["path"] = "/"
        elif path_lower.startswith("/jellyfin/"): scope["path"] = path_lower[9:]
        elif path_lower == "/jellyfin": scope["path"] = "/"
        path_lower = scope["path"]
        
        logger.trace(f"Request: {method} {original_path} (Routed as: {path_lower}) from {client_ip}")

        is_public = path_lower in PUBLIC_ENDPOINTS or any(path_lower.startswith(p) for p in PUBLIC_PREFIXES)
        public_api_endpoints = set(PUBLIC_API_ENDPOINTS)
        if bool(getattr(config, "UI_PUBLIC_STATUS_ENDPOINT", False)):
            public_api_endpoints.add("/api/status")
        is_ui_api = path_lower.startswith("/api/")

        # The admin API belongs to the UI listener only. Jellyfin clients never
        # call /api/..., so on the client listener it simply doesn't exist —
        # whatever REQUIRE_AUTH_FOR_CONFIG says. (Single-port setups, where
        # UI_PORT == PROXY_PORT, keep serving it.)
        if is_ui_api and _arrived_on_client_port(scope):
            logger.debug(f"Admin API request on the client port from {client_ip} to {path_lower}: 404")
            return await self._send_not_found(send)

        allowed_ui_ips = getattr(config, "UI_ALLOWED_IPS", [])
        if allowed_ui_ips and (is_ui_api or path_lower.startswith("/web/")):
            if not _ip_matches(client_ip, allowed_ui_ips):
                logger.warning(f"Blocked UI request from non-allowlisted IP {client_ip} to {path_lower}")
                return await self._send_forbidden(send)

        if is_ui_api:
            if method in {"POST", "PUT", "PATCH", "DELETE"} and bool(getattr(config, "UI_CSRF_PROTECTION", True)):
                if not self._is_same_origin(scope):
                    logger.warning(f"Blocked potential CSRF request to {path_lower} from {client_ip}")
                    return await self._send_forbidden(send)

            if path_lower not in public_api_endpoints and getattr(config, "REQUIRE_AUTH_FOR_CONFIG", False):
                token = next((v.decode().split("ui_session=")[1].split(";")[0] for k, v in scope.get("headers", []) if k.decode().lower() == "cookie" and "ui_session=" in v.decode()), None)
                if not token or token not in getattr(state, "ui_sessions", set()):
                    if is_spammy:
                        logger.debug(f"Unauthorized Web UI polling request from {client_ip} to {path_lower}")
                    else:
                        logger.warning(f"Unauthorized Web UI access attempt from {client_ip} to {path_lower}")
                    return await self._send_unauthorized(send)

            response = await self._process_request(scope, receive, send, start_time, is_spammy)
            return response

        if is_public:
            response = await self._process_request(scope, receive, send, start_time, is_spammy)
            return response

        if not is_public and self._is_image_or_video_authorized(path_lower, client_ip, scope):
            response = await self._process_request(scope, receive, send, start_time, is_spammy)
            return response

        token = self._extract_jellyfin_token(scope)
        expected_key = getattr(config, "PROXY_API_KEY", "").strip()
        
        if token and token == expected_key:
            state.stats["auth_success"] += 1
            state.stats["unique_ips_today"].add(client_ip)
            static_ips = getattr(config, "AUTHENTICATED_IPS", [])
            if not _ip_matches(client_ip, static_ips):
                if not hasattr(state, "authenticated_ips") or isinstance(state.authenticated_ips, set):
                    state.authenticated_ips = {}
                state.authenticated_ips[client_ip] = time.time()
                
            response = await self._process_request(scope, receive, send, start_time)
            return response

        state.stats["auth_failed"] += 1
        logger.warning(f"Unauthorized API request to {original_path} from {client_ip}")
        await self._send_unauthorized(send)
        
    async def _process_request(self, scope, receive, send, start_time, is_spammy=False):
        try:
            response = await self.app(scope, receive, send)
            elapsed = time.time() - start_time
            
            if is_spammy:
                logger.trace(f"Completed {scope['method']} {scope['path']} in {elapsed:.3f}s")
            else:
                logger.debug(f"Completed {scope['method']} {scope['path']} in {elapsed:.3f}s")
            return response
        except Exception as e:
            logger.error(f"Server Error during {scope['method']} {scope['path']}: {e}", exc_info=True)
            raise

    async def _send_unauthorized(self, send):
        response_body = b'{"error": "Unauthorized"}'
        await send({
            "type": "http.response.start", 
            "status": 401, 
            "headers": [[b"content-type", b"application/json"], [b"content-length", str(len(response_body)).encode()]]
        })
        await send({"type": "http.response.body", "body": response_body})

    async def _send_not_found(self, send):
        response_body = b'{"error": "Not Found"}'
        await send({
            "type": "http.response.start",
            "status": 404,
            "headers": [[b"content-type", b"application/json"], [b"content-length", str(len(response_body)).encode()]]
        })
        await send({"type": "http.response.body", "body": response_body})

    async def _send_forbidden(self, send):
        response_body = b'{"error": "Forbidden"}'
        await send({
            "type": "http.response.start",
            "status": 403,
            "headers": [[b"content-type", b"application/json"], [b"content-length", str(len(response_body)).encode()]]
        })
        await send({"type": "http.response.body", "body": response_body})