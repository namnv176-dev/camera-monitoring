"""WebSocket /ws. Uses Starlette's TestClient (own loop/thread); the WS path does not touch the DB.

Signaling on this socket is covered by tests/test_stream.py.
"""

import asyncio

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.realtime.hub import Hub


@pytest.fixture
def sync_client():
    with TestClient(create_app()) as c:
        yield c


def connect(ws) -> str:
    """Consume the two opening messages; return the session id."""
    assert ws.receive_json()["type"] == "snapshot"
    session = ws.receive_json()
    assert session["type"] == "session"
    return session["session_id"]


def test_snapshot_then_session_on_connect(sync_client):
    with sync_client.websocket_connect("/ws") as ws:
        msg = ws.receive_json()
        session = ws.receive_json()
    assert msg["type"] == "snapshot"
    assert set(msg["payload"]) >= {"status", "stats", "metrics"}
    assert session["type"] == "session"
    assert session["session_id"]


@pytest.mark.parametrize("msg_type", ["watch", "unwatch", "set_fps"])
def test_per_tile_messages_point_to_the_stream_api(sync_client, msg_type):
    with sync_client.websocket_connect("/ws") as ws:
        session_id = connect(ws)
        ws.send_json({"type": msg_type, "camera_id": "x", "session_id": session_id, "payload": {}})
        reply = ws.receive_json()
    assert reply["type"] == "error"
    assert reply["session_id"] == session_id
    assert "/api/stream/{camera_id}" in reply["payload"]["message"]


def test_invalid_json_returns_error(sync_client):
    with sync_client.websocket_connect("/ws") as ws:
        session_id = connect(ws)
        ws.send_text("{not json")
        reply = ws.receive_json()
    assert reply == {"type": "error", "session_id": session_id, "payload": {"message": "invalid JSON"}}


def test_broadcast_reaches_all_clients(sync_client):
    hub: Hub = sync_client.app.state.hub
    with sync_client.websocket_connect("/ws") as a, sync_client.websocket_connect("/ws") as b:
        connect(a)
        connect(b)
        sync_client.portal.call(hub.broadcast, {"type": "camera_changed", "payload": {"action": "created"}})
        assert a.receive_json()["type"] == "camera_changed"
        assert b.receive_json()["type"] == "camera_changed"


class _Broken:
    async def send_json(self, data):
        raise RuntimeError("gone")


async def test_broadcast_drops_failing_client(ws_messages, app):
    hub: Hub = app.state.hub
    hub._clients.add(_Broken())  # noqa: SLF001
    await hub.broadcast({"type": "x"})
    await asyncio.sleep(0)
    assert hub.client_count == 1
    assert ws_messages.of_type("x")
