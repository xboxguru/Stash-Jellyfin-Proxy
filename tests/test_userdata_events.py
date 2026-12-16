"""Live UserDataChanged over the WebSocket."""
import asyncio
import json
from unittest.mock import AsyncMock, patch

from starlette.applications import Starlette
from starlette.routing import Route, WebSocketRoute
from starlette.testclient import TestClient

import routes as app_routes
from api import userdata_routes
from core import userdata_events
from core.jellyfin_mapper import build_user_data, encode_id
from tests.conftest import make_scene


class FakeSocket:
    def __init__(self, fail=False):
        self.sent, self.fail = [], fail

    async def send_text(self, text):
        if self.fail:
            raise RuntimeError("closed")
        self.sent.append(json.loads(text))


def test_batches_latest_entry_per_item():
    ws = FakeSocket()
    userdata_events.register(ws)

    async def run():
        userdata_events.publish({"ItemId": "a", "PlayCount": 1})
        userdata_events.publish({"ItemId": "b", "PlayCount": 1})
        userdata_events.publish({"ItemId": "a", "PlayCount": 2})
        await asyncio.sleep(userdata_events.BATCH_DELAY_SECONDS + 0.1)

    asyncio.run(run())
    assert len(ws.sent) == 1
    msg = ws.sent[0]
    assert msg["MessageType"] == "UserDataChanged" and msg["MessageId"]
    assert msg["Data"]["UserId"] == userdata_events.USER_ID
    assert {e["ItemId"]: e["PlayCount"] for e in msg["Data"]["UserDataList"]} == {"a": 2, "b": 1}


def test_large_batches_are_split():
    ws = FakeSocket()
    userdata_events.register(ws)

    async def run():
        for i in range(userdata_events.MAX_ENTRIES_PER_MESSAGE + 5):
            userdata_events.publish({"ItemId": f"i{i}"})
        await userdata_events.flush()

    asyncio.run(run())
    assert [len(m["Data"]["UserDataList"]) for m in ws.sent] == [userdata_events.MAX_ENTRIES_PER_MESSAGE, 5]


def test_dead_socket_is_dropped():
    good, dead = FakeSocket(), FakeSocket(fail=True)
    userdata_events.register(good)
    userdata_events.register(dead)

    async def run():
        userdata_events.publish({"ItemId": "x"})
        await userdata_events.flush()

    asyncio.run(run())
    assert len(good.sent) == 1 and userdata_events.connected() == 1


def test_nothing_queued_without_clients():
    userdata_events.publish({"ItemId": "x"})
    assert userdata_events._pending == {}


def test_build_user_data():
    scene = make_scene(scene_id="4")
    scene.update({"resume_time": 30, "play_count": 2})
    scene["files"][0]["duration"] = 120
    ud = build_user_data(scene, encode_id("scene", "4"))
    assert ud["PlaybackPositionTicks"] == 300_000_000 and ud["Played"] is True
    assert ud["PlayedPercentage"] == 25.0 and ud["ItemId"] == encode_id("scene", "4")


def _ws_app():
    return Starlette(routes=[
        WebSocketRoute("/socket", app_routes._dummy_websocket),
        Route("/users/{user_id}/playeditems/{item_id}", userdata_routes.endpoint_mark_played, methods=["POST"]),
    ])


def test_mark_played_pushes_to_connected_client():
    scene = make_scene(scene_id="12")
    played = dict(scene, play_count=1)
    item = encode_id("scene", "12")
    # One shared event loop for the socket and the request, as in production.
    with TestClient(_ws_app()) as client, \
         patch("core.stash_client.get_scene", new=AsyncMock(side_effect=[scene, played])), \
         patch("core.stash_client.increment_play_count", new=AsyncMock()):
        with client.websocket_connect("/socket") as ws:
            assert json.loads(ws.receive_text())["MessageType"] == "ForceKeepAlive"
            r = client.post(f"/users/x/playeditems/{item}")
            assert r.status_code == 200
            msg = json.loads(ws.receive_text())
    assert msg["MessageType"] == "UserDataChanged"
    entry = msg["Data"]["UserDataList"][0]
    assert entry["ItemId"] == item and entry["Played"] is True and entry["PlayCount"] == 1
