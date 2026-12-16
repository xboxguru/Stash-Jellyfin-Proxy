"""Quick Connect end to end, as jellyfin-web 12.x drives it.

Bugs covered:
  * 12.x polls ``/QuickConnect/Connect?Secret=…`` (capital S) — the handler read
    only ``secret`` and 404'd every poll ("Quick Connect deactivated").
  * Approving from a signed-in client (``POST /QuickConnect/Authorize?code=``)
    fell through to the blackhole: 200, but nothing approved.
  * ``/api/quickconnect/authorize`` sits under the public ``/api/`` prefix, so on
    the client port (with REQUIRE_AUTH_FOR_CONFIG off) an anonymous client could
    approve its own code and log in.  It now only answers on the UI port.
"""
import pytest
from starlette.testclient import TestClient

import config
from tests.conftest import AUTH_HEADER

UI_PORT = 8097
PROXY_PORT = 8096
CLIENT_AUTH = {"Authorization": 'MediaBrowser Client="Jellyfin Web", Device="Firefox", DeviceId="dev-1", Version="12.4.0"'}


@pytest.fixture(autouse=True)
def ports(monkeypatch):
    monkeypatch.setattr(config, "UI_PORT", UI_PORT, raising=False)
    monkeypatch.setattr(config, "PROXY_PORT", PROXY_PORT, raising=False)


def _anon(app, port=PROXY_PORT):
    return TestClient(app, base_url=f"http://testserver:{port}", headers=CLIENT_AUTH)


def _signed_in(app, port=PROXY_PORT):
    return TestClient(app, base_url=f"http://testserver:{port}", headers={**CLIENT_AUTH, **AUTH_HEADER})


def _initiate(client):
    r = client.post("/QuickConnect/Initiate")
    assert r.status_code == 200
    body = r.json()
    return body["Secret"], body["Code"]


def _login(client, secret):
    return client.post("/Users/AuthenticateWithQuickConnect", json={"Secret": secret})


class TestPolling:
    @pytest.mark.parametrize("param", ["Secret", "secret", "SECRET"])
    def test_connect_accepts_secret_any_case(self, app, param):
        c = _anon(app)
        secret, code = _initiate(c)
        r = c.get(f"/QuickConnect/Connect?{param}={secret}")
        assert r.status_code == 200
        assert r.json()["Authenticated"] is False
        assert r.json()["Code"] == code

    def test_unknown_secret_is_404(self, app):
        assert _anon(app).get("/QuickConnect/Connect?Secret=nope").status_code == 404


class TestClientAuthorize:
    def test_signed_in_client_approves_and_device_logs_in(self, app):
        device = _anon(app)
        secret, code = _initiate(device)
        r = _signed_in(app).post(f"/QuickConnect/Authorize?code={code}&userId=x")
        assert r.status_code == 200
        assert r.json() is True
        assert device.get(f"/QuickConnect/Connect?Secret={secret}").json()["Authenticated"] is True
        login = _login(device, secret)
        assert login.status_code == 200
        assert login.json()["AccessToken"]

    def test_anonymous_client_cannot_approve(self, app):
        device = _anon(app)
        secret, code = _initiate(device)
        r = _anon(app).post(f"/QuickConnect/Authorize?code={code}")
        assert r.status_code == 401
        assert _login(device, secret).status_code == 401

    def test_unknown_code_is_404(self, app):
        assert _signed_in(app).post("/QuickConnect/Authorize?code=000000").status_code == 404


class TestAdminPageAuthorize:
    def test_admin_page_on_ui_port_approves(self, app):
        device = _anon(app)
        secret, code = _initiate(device)
        r = _anon(app, UI_PORT).post(f"/api/quickconnect/authorize?code={code}")
        assert r.status_code == 200 and r.json()["Success"] is True
        assert _login(device, secret).status_code == 200

    def test_client_port_cannot_self_approve(self, app):
        """The login-bypass: anonymous POST to /api/… on the client port."""
        device = _anon(app)
        secret, code = _initiate(device)
        r = _anon(app).post(f"/api/quickconnect/authorize?code={code}")
        assert r.status_code == 404
        assert _login(device, secret).status_code == 401

    def test_bad_code_on_ui_port_is_400(self, app):
        assert _anon(app, UI_PORT).post("/api/quickconnect/authorize?code=1").status_code == 400
