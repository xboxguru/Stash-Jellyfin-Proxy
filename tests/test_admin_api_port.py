"""The admin API (/api/...) answers only on the UI listener.

TestClient puts the base_url's port in scope["server"], which is what the
middleware reads as the arrival port.
"""
import pytest
from starlette.testclient import TestClient

import config

PROXY_PORT = 8096
UI_PORT = 8097


@pytest.fixture(autouse=True)
def _ports(monkeypatch):
    monkeypatch.setattr(config, "PROXY_PORT", PROXY_PORT, raising=False)
    monkeypatch.setattr(config, "UI_PORT", UI_PORT, raising=False)
    monkeypatch.setattr(config, "REQUIRE_AUTH_FOR_CONFIG", False, raising=False)


def _client(app, port):
    return TestClient(app, base_url=f"http://testserver:{port}")


@pytest.mark.parametrize("path", ["/api/auth/check", "/API/auth/check", "/jellyfin/api/auth/check"])
def test_admin_api_is_404_on_client_port(app, path):
    assert _client(app, PROXY_PORT).get(path).status_code == 404


def test_admin_api_post_is_404_on_client_port(app):
    # 404 before CSRF or auth checks: the route doesn't exist here at all.
    r = _client(app, PROXY_PORT).post("/api/quickconnect/authorize?code=123456",
                                      headers={"Origin": f"http://testserver:{PROXY_PORT}"})
    assert r.status_code == 404


def _admin_probe(app, port):
    """An admin route the test app mounts; an unknown code gives 400 when reached."""
    return _client(app, port).post("/api/quickconnect/authorize?code=1",
                                   headers={"Origin": f"http://testserver:{port}"}).status_code


def test_admin_api_served_on_ui_port(app):
    assert _admin_probe(app, UI_PORT) == 400


def test_jellyfin_routes_still_served_on_client_port(app):
    assert _client(app, PROXY_PORT).get("/System/Info/Public").status_code == 200


def test_single_port_setup_keeps_admin_api(app, monkeypatch):
    monkeypatch.setattr(config, "UI_PORT", PROXY_PORT, raising=False)
    assert _admin_probe(app, PROXY_PORT) == 400
