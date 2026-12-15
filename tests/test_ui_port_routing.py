"""
GET / picks the admin page vs jellyfin-web by the port the connection arrived
on (scope["server"]), not by the Host header.

Behind Traefik the Host is the public name with no port (sjp.example.com), so
the old request.url.port check sent UI-listener traffic to /web/index.html.

TestClient puts the base_url's host/port in scope["server"] and sends any
explicit Host header unchanged, which models "arrived on 8097, Host says
something else".
"""
import pytest
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

import config
from api import ui_routes
from api.middleware import AuthenticationMiddleware, get_arrival_port

UI_PORT = 8097
PROXY_PORT = 8096


@pytest.fixture
def ports(monkeypatch):
    monkeypatch.setattr(config, "UI_PORT", UI_PORT, raising=False)
    monkeypatch.setattr(config, "PROXY_PORT", PROXY_PORT, raising=False)


def _client(port: int) -> TestClient:
    app = Starlette(routes=[Route("/", ui_routes.root_router, methods=["GET"])])
    return TestClient(app, base_url=f"http://testserver:{port}", follow_redirects=False)


def _is_admin_page(r) -> bool:
    return r.status_code == 200 and r.headers["content-type"].startswith("text/html")


class TestRootRouterByArrivalPort:
    @pytest.mark.parametrize("host", [
        None,                          # Host matches the listener (testserver:8097)
        "sjp.joshtheblack.com",        # reverse proxy, no port
        "sjp-admin.joshtheblack.com",  # reverse proxy, no port
        "sjp.joshtheblack.com:443",    # reverse proxy, explicit port
        "192.168.0.21:8096",           # Host claims the proxy port
    ])
    def test_ui_port_serves_admin_page_whatever_the_host(self, ports, host):
        headers = {"Host": host} if host else {}
        r = _client(UI_PORT).get("/", headers=headers)
        assert _is_admin_page(r), f"Host={host!r} -> {r.status_code} {r.headers.get('location')}"

    @pytest.mark.parametrize("host", [
        None,
        "sjp.joshtheblack.com",
        "sjp.joshtheblack.com:443",
        "192.168.0.21:8097",           # Host claims the UI port
    ])
    def test_proxy_port_redirects_to_web_client(self, ports, host):
        headers = {"Host": host} if host else {}
        r = _client(PROXY_PORT).get("/", headers=headers)
        assert r.status_code == 302
        assert r.headers["location"] == "/web/index.html"


class TestGetArrivalPort:
    class _Req:
        def __init__(self, scope, url_port):
            self.scope = scope
            self.url = type("U", (), {"port": url_port})()

    def test_prefers_server_socket_port(self):
        req = self._Req({"server": ("0.0.0.0", 8097)}, url_port=None)
        assert get_arrival_port(req) == 8097

    def test_falls_back_to_host_port_without_server(self):
        assert get_arrival_port(self._Req({}, url_port=8097)) == 8097
        assert get_arrival_port(self._Req({"server": None}, url_port=8096)) == 8096


class TestCsrfSameOriginBehindProxy:
    """The CSRF check compares Origin with Host; it must keep passing when the
    admin UI is served on its own reverse-proxied hostname."""

    def setup_method(self):
        self.mw = AuthenticationMiddleware(app=None)

    @staticmethod
    def _scope(**headers):
        return {"headers": [(k.encode(), v.encode()) for k, v in headers.items()]}

    def test_https_origin_matching_host_passes(self):
        scope = self._scope(host="sjp-admin.joshtheblack.com",
                            origin="https://sjp-admin.joshtheblack.com")
        assert self.mw._is_same_origin(scope) is True

    def test_foreign_origin_fails(self):
        scope = self._scope(host="sjp-admin.joshtheblack.com",
                            origin="https://evil.example.com")
        assert self.mw._is_same_origin(scope) is False

    def test_missing_origin_and_referer_fails_closed(self):
        assert self.mw._is_same_origin(self._scope(host="sjp-admin.joshtheblack.com")) is False
