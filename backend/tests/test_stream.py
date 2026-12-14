"""Streaming: one WebRTC session per `/ws` client, tracks added per camera over /api/stream/{camera_id}.

The media layer is a pure-asyncio fake installed on app.state, so these run without PyGObject; the real
offer/answer/ICE exchange against webrtcbin is covered by tests/media.
"""

import asyncio
import time
import uuid
from contextlib import asynccontextmanager

import pytest
from fastapi.testclient import TestClient
from httpx import AsyncClient

from app.main import create_app
from app.media.errors import InvalidTrackConfigError, SourceNotFoundError
from app.media.events import IceCandidateEvent, SdpOfferEvent, SessionStateEvent, TrackConfig, TrackStateEvent
from app.media.ops import OpResult
from app.realtime.signaling import OUTBOX_SIZE, SignalingRegistry, SignalingSession, TrackEntry
from app.services.cameras import register_enabled_cameras
from tests.conftest import FakeWebSocket

CAMERA = {"name": "Front", "path": "front", "rtsp_url": "rtsp://10.0.0.1:554", "fps": 15}


class FakeMedia:
    """Stands in for MediaService and records every command."""

    def __init__(self, registry: SignalingRegistry | None = None) -> None:
        self.registry = registry
        self.calls: list[tuple] = []
        self.open_error: Exception | None = None
        self.before_open_returns = None  # hook to simulate the socket closing mid-subscribe
        self._n = 0

    async def open_track(self, session_id: str, source_id: uuid.UUID, config: TrackConfig):
        self.calls.append(("open_track", session_id, source_id, config))
        if self.open_error is not None:
            raise self.open_error
        if self.before_open_returns is not None:
            await self.before_open_returns()
        self._n += 1
        return f"sub-{self._n}", TrackConfig(640, 360, min(config.fps, 15), 400)

    async def set_track_config(self, subscription_id: str, config: TrackConfig) -> OpResult:
        self.calls.append(("set_track_config", subscription_id, config))
        return OpResult("applied", 1, config)

    async def unsubscribe(self, subscription_id: str) -> OpResult:
        self.calls.append(("unsubscribe", subscription_id))
        return OpResult("applied", 1)

    async def apply_answer(self, session_id: str, sdp: str, revision: int) -> bool:
        self.calls.append(("answer", session_id, sdp, revision))
        return True

    async def add_ice(self, session_id: str, mline_index: int, candidate: str) -> None:
        self.calls.append(("ice", session_id, mline_index, candidate))

    async def close_session(self, session_id: str) -> None:
        self.calls.append(("close", session_id))

    async def add_source(self, source_id: uuid.UUID, url: str, path: str | None = None) -> None:
        self.calls.append(("add_source", source_id, url))

    async def remove_source(self, source_id: uuid.UUID) -> None:
        self.calls.append(("remove_source", source_id))

    async def stop(self) -> None:  # called by the app lifespan on shutdown
        pass

    def of(self, kind: str) -> list[tuple]:
        return [c for c in self.calls if c[0] == kind]


def wait_for(predicate, timeout: float = 2.0) -> None:
    # Cleanup after a client disconnect runs on the app's loop, in the TestClient's thread.
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("condition not met in time")
        time.sleep(0.01)


# ---- WS /ws: the session and its signaling --------------------------------------------------------


@pytest.fixture
def sync_client():
    with TestClient(create_app()) as c:
        yield c


@pytest.fixture
def sync_media(sync_client) -> FakeMedia:
    fake = FakeMedia(sync_client.app.state.signaling)
    sync_client.app.state.media_service = fake
    return fake


def connect(ws) -> str:
    """Consume snapshot + session; return the session id."""
    assert ws.receive_json()["type"] == "snapshot"
    session = ws.receive_json()
    assert session["type"] == "session"
    return session["session_id"]


def offer(client: TestClient, session_id: str, revision: int) -> None:
    registry: SignalingRegistry = client.app.state.signaling
    event = SdpOfferEvent(session_id, f"v=0 rev{revision}", {"sub-1": "0", "sub-2": "1"}, revision)
    client.portal.call(registry.route, event)


def test_each_ws_client_gets_its_own_session(sync_client):
    with sync_client.websocket_connect("/ws") as a, sync_client.websocket_connect("/ws") as b:
        assert connect(a) != connect(b)
        assert sync_client.app.state.signaling.count == 2
    wait_for(lambda: sync_client.app.state.signaling.count == 0)


def test_offer_answer_ice_on_one_peer_connection(sync_client, sync_media):
    with sync_client.websocket_connect("/ws") as ws:
        session_id = connect(ws)
        offer(sync_client, session_id, 2)
        msg = ws.receive_json()
        assert msg == {
            "type": "signal",
            "session_id": session_id,
            "payload": {
                "sdp": {"type": "offer", "sdp": "v=0 rev2"},
                "negotiation_revision": 2,
                # Both cameras are m-lines of the same offer: one peer connection.
                "mid_mapping": {"sub-1": "0", "sub-2": "1"},
            },
        }
        # The frontend's shape: no revision, camera_id in the envelope.
        ws.send_json(
            {
                "type": "signal",
                "camera_id": "x",
                "session_id": session_id,
                "payload": {"sdp": {"type": "answer", "sdp": "v=0 answer"}},
            }
        )
        cand = {"candidate": "candidate:1 1 UDP 1 h 1 typ host", "sdpMid": "0", "sdpMLineIndex": 0}
        ws.send_json({"type": "signal", "session_id": session_id, "payload": {"ice": cand}})
        ws.send_json({"type": "signal", "payload": {"ice": None}})  # end-of-candidates: not forwarded
        ws.send_json({"type": "signal", "payload": {"ice": {"candidate": "c2", "sdpMid": "1"}}})
        wait_for(lambda: len(sync_media.of("ice")) == 2)

    wait_for(lambda: sync_media.of("close"))
    assert sync_media.of("answer") == [("answer", session_id, "v=0 answer", 2)]
    assert sync_media.of("ice") == [
        ("ice", session_id, 0, "candidate:1 1 UDP 1 h 1 typ host"),
        ("ice", session_id, 0, "c2"),  # no index: the bundled transport is m-line 0
    ]
    assert sync_media.of("close") == [("close", session_id)]


@pytest.mark.parametrize(
    ("msg", "fragment"),
    [
        ("{nope", "invalid JSON"),
        ('{"type": "watch", "camera_id": "c", "payload": {"fps": 5}}', "/api/stream/{camera_id}"),
        ('{"type": "nope"}', "unknown message type"),
        ('{"type": "signal", "payload": {}}', "payload needs 'sdp' or 'ice'"),
        ('{"type": "signal", "payload": {"sdp": {"type": "offer", "sdp": "x"}}}', "payload.sdp.type"),
        ('{"type": "signal", "payload": {"sdp": {"type": "answer", "sdp": "x"}}}', "no offer has been sent"),
        ('{"type": "signal", "session_id": "old", "payload": {"ice": null}}', "not this connection"),
    ],
)
def test_bad_client_message_reports_error_and_keeps_socket(sync_client, sync_media, msg, fragment):
    with sync_client.websocket_connect("/ws") as ws:
        session_id = connect(ws)
        ws.send_text(msg)
        reply = ws.receive_json()
        assert reply["type"] == "error"
        assert reply["session_id"] == session_id
        assert fragment in reply["payload"]["message"]
        offer(sync_client, session_id, 1)
        assert ws.receive_json()["type"] == "signal"  # still open and routed


def test_signal_without_media_layer(sync_client):
    with sync_client.websocket_connect("/ws") as ws:
        connect(ws)
        ws.send_json({"type": "signal", "payload": {"ice": {"candidate": "c"}}})
        assert ws.receive_json()["payload"] == {"message": "media layer is disabled"}


def test_router_delivers_events_only_to_the_owning_session(sync_client, sync_media):
    registry: SignalingRegistry = sync_client.app.state.signaling
    with sync_client.websocket_connect("/ws") as a, sync_client.websocket_connect("/ws") as b:
        sid_a, sid_b = connect(a), connect(b)
        cam = uuid.uuid4()
        registry.get(sid_a).tracks[cam] = TrackEntry("sub-1", TrackConfig(0, 0, 15, 0))
        effective = TrackConfig(width=640, height=360, fps=5, bitrate_kbps=400)
        sync_client.portal.call(registry.route, IceCandidateEvent(sid_b, 0, "cand-b"))
        sync_client.portal.call(
            registry.route, TrackStateEvent("sub-1", "ACTIVE", 0, session_id=sid_a, effective=effective)
        )
        sync_client.portal.call(registry.route, SessionStateEvent(sid_a, "CONNECTED"))
        sync_client.portal.call(registry.route, SessionStateEvent("unknown", "CONNECTED"))  # no-op

        track = a.receive_json()
        assert track["type"] == "track_state"
        assert track["camera_id"] == str(cam)
        assert track["payload"] == {
            "subscription_id": "sub-1",
            "state": "ACTIVE",
            "config_revision": 0,
            "message": None,
            "effective": {"width": 640, "height": 360, "fps": 5, "bitrate_kbps": 400, "codec": "H264"},
        }
        assert a.receive_json()["payload"] == {"state": "CONNECTED", "message": None}
        assert b.receive_json()["payload"] == {
            "ice": {"candidate": "cand-b", "sdpMid": None, "sdpMLineIndex": 0}
        }


class _StuckSocket(FakeWebSocket):
    def __init__(self) -> None:
        super().__init__()
        self.closed_with: int | None = None

    async def send_json(self, data):
        await asyncio.Event().wait()

    async def close(self, code: int = 1000) -> None:
        self.closed_with = code


async def test_overflow_closes_the_socket_instead_of_blocking_the_router():
    ws = _StuckSocket()
    session = SignalingSession(ws, "s1")
    session.start()
    for _ in range(OUTBOX_SIZE + 2):  # one is held by the stuck writer, then the queue fills
        session.send("signal", {"ice": None})
        await asyncio.sleep(0)
    assert session.overflowed
    await asyncio.sleep(0.01)
    assert ws.closed_with == 1008
    await session.stop()


# ---- REST /api/stream/{camera_id} -------------------------------------------------------------------


@pytest.fixture
def media(app) -> FakeMedia:
    fake = FakeMedia(app.state.signaling)
    app.state.media_service = fake
    return fake


@pytest.fixture
async def session(app) -> SignalingSession:
    """A session as /ws would open it, on a recording socket."""
    return app.state.signaling.open(FakeWebSocket())


async def make_camera(client: AsyncClient, **over) -> str:
    r = await client.post("/api/cameras", json={**CAMERA, **over})
    assert r.status_code == 201, r.text
    return r.json()["id"]


async def test_tracks_of_several_cameras_share_one_session(client, media, session):
    cam_a = await make_camera(client)
    cam_b = await make_camera(client, path="back")

    ra = await client.post(f"/api/stream/{cam_a}", json={"session_id": session.session_id, "fps": 10})
    rb = await client.post(f"/api/stream/{cam_b}", json={"session_id": session.session_id, "fps": 30})
    assert ra.status_code == rb.status_code == 201
    assert ra.json() == {
        "camera_id": cam_a,
        "session_id": session.session_id,
        "subscription_id": "sub-1",
        "effective_config": {"width": 640, "height": 360, "fps": 10, "bitrate_kbps": 400, "codec": "H264"},
    }
    opened = media.of("open_track")
    assert [c[1] for c in opened] == [session.session_id, session.session_id]  # one peer connection
    assert [c[2] for c in opened] == [uuid.UUID(cam_a), uuid.UUID(cam_b)]
    # The camera's fps/resolution (CAMERA: 15 fps, default 1280x720) travel along as the ceiling.
    assert opened[0][3] == TrackConfig(0, 0, 10, 0, max_width=1280, max_height=720, max_fps=15)

    dup = await client.post(f"/api/stream/{cam_a}", json={"session_id": session.session_id})
    assert dup.status_code == 409


async def test_subscribe_checks_the_camera_in_the_db_first(client, media, session):
    body = {"session_id": session.session_id}
    assert (await client.post(f"/api/stream/{uuid.uuid4()}", json=body)).status_code == 404
    off = await make_camera(client, path="off", enabled=False)
    r = await client.post(f"/api/stream/{off}", json=body)
    assert r.status_code == 409
    assert "disabled" in r.json()["detail"]
    assert not media.of("open_track")


async def test_subscribe_needs_an_open_session(client, media):
    cam = await make_camera(client)
    r = await client.post(f"/api/stream/{cam}", json={"session_id": "nope"})
    assert r.status_code == 404
    assert "/ws" in r.json()["detail"]


async def test_subscribe_without_media_layer(client, session):
    cam = await make_camera(client)
    r = await client.post(f"/api/stream/{cam}", json={"session_id": session.session_id})
    assert r.status_code == 503


@pytest.mark.parametrize(
    ("error", "code"),
    [(SourceNotFoundError("source x is not registered"), 503), (InvalidTrackConfigError("bad codec"), 422)],
)
async def test_engine_errors_map_to_http_and_release_the_slot(client, media, session, error, code):
    cam = await make_camera(client)
    media.open_error = error
    r = await client.post(f"/api/stream/{cam}", json={"session_id": session.session_id})
    assert r.status_code == code
    assert not session.tracks
    media.open_error = None
    assert (
        await client.post(f"/api/stream/{cam}", json={"session_id": session.session_id})
    ).status_code == 201


async def test_session_closed_during_subscribe(client, app, media, session):
    cam = await make_camera(client)

    async def close_socket():
        await app.state.signaling.close(session, media)

    media.before_open_returns = close_socket
    r = await client.post(f"/api/stream/{cam}", json={"session_id": session.session_id})
    assert r.status_code == 404
    # Once by the socket close, once more for the track built after it.
    assert media.of("close") == [("close", session.session_id)] * 2


async def test_patch_merges_into_the_requested_config(client, media, session):
    cam = await make_camera(client)
    sid = session.session_id
    await client.post(f"/api/stream/{cam}", json={"session_id": sid, "fps": 30, "width": 1280})
    r = await client.patch(f"/api/stream/{cam}", json={"session_id": sid, "bitrate_kbps": 900})
    assert r.status_code == 200
    assert r.json() == {
        "status": "applied",
        "config_revision": 1,
        "effective_config": {"width": 1280, "height": 0, "fps": 30, "bitrate_kbps": 900, "codec": "H264"},
    }
    r = await client.patch(f"/api/stream/{cam}", json={"session_id": sid, "fps": 5})
    assert media.of("set_track_config")[-1] == (
        "set_track_config",
        "sub-1",
        TrackConfig(1280, 0, 5, 900, max_width=1280, max_height=720, max_fps=15),
    )
    assert (await client.patch(f"/api/stream/{uuid.uuid4()}", json={"session_id": sid})).status_code == 404


async def test_camera_fps_and_resolution_edit_reconfigures_open_tracks(client, media, session):
    cam = await make_camera(client)
    other = await make_camera(client, path="back")
    sid = session.session_id
    await client.post(f"/api/stream/{cam}", json={"session_id": sid, "fps": 30, "width": 1920})
    await client.post(f"/api/stream/{other}", json={"session_id": sid, "fps": 30})

    r = await client.patch(f"/api/cameras/{cam}", json={"fps": 10, "resolution": "640x360"})
    assert r.status_code == 200
    # Only that camera's track, rebuilt from the viewer's own request under the new ceiling.
    assert media.of("set_track_config") == [
        (
            "set_track_config",
            "sub-1",
            TrackConfig(1920, 0, 30, 0, max_width=640, max_height=360, max_fps=10),
        )
    ]
    # The stored request is unchanged, so raising the ceiling later gives the viewer 30 fps back.
    assert session.tracks[uuid.UUID(cam)].requested == TrackConfig(1920, 0, 30, 0)

    await client.patch(f"/api/cameras/{cam}", json={"name": "renamed"})
    assert len(media.of("set_track_config")) == 1  # not a fps/resolution change


async def test_delete_removes_only_that_track(client, media, session):
    cam_a = await make_camera(client)
    cam_b = await make_camera(client, path="back")
    sid = session.session_id
    await client.post(f"/api/stream/{cam_a}", json={"session_id": sid})
    await client.post(f"/api/stream/{cam_b}", json={"session_id": sid})

    r = await client.delete(f"/api/stream/{cam_a}", params={"session_id": sid})
    assert r.status_code == 204
    assert media.of("unsubscribe") == [("unsubscribe", "sub-1")]
    assert list(session.tracks) == [uuid.UUID(cam_b)]
    assert not media.of("close")  # the peer connection stays for the other camera
    assert (await client.delete(f"/api/stream/{cam_a}", params={"session_id": sid})).status_code == 404


# ---- camera CRUD keeps the engine's sources in step (FN-7) -----------------------------------------


async def test_camera_crud_syncs_engine_sources(client, media, ws_messages):
    cam = await make_camera(client)
    cid = uuid.UUID(cam)
    # The engine gets the composed stream URL, never the bare server.
    assert media.of("add_source") == [("add_source", cid, "rtsp://10.0.0.1:554/front")]

    await client.patch(f"/api/cameras/{cam}", json={"rtsp_url": "rtsp://10.0.0.2"})
    assert media.of("add_source")[-1] == ("add_source", cid, "rtsp://10.0.0.2/front")

    # Renaming the path re-points the ingest: it is half of the URL.
    await client.patch(f"/api/cameras/{cam}", json={"path": "gate"})
    assert media.of("add_source")[-1] == ("add_source", cid, "rtsp://10.0.0.2/gate")

    await client.patch(f"/api/cameras/{cam}", json={"name": "renamed"})
    assert len(media.of("add_source")) == 3  # nothing the engine cares about changed

    await client.patch(f"/api/cameras/{cam}", json={"enabled": False})
    assert media.of("remove_source") == [("remove_source", cid)]
    assert ws_messages.of_type("status")[-1]["payload"]["state"] == "DISABLED"

    await client.patch(f"/api/cameras/{cam}", json={"enabled": True})
    assert len(media.of("add_source")) == 4

    await client.delete(f"/api/cameras/{cam}")
    assert media.of("remove_source")[-1] == ("remove_source", cid)

    off = await make_camera(client, path="off", enabled=False)
    assert all(c[1] != uuid.UUID(off) for c in media.of("add_source"))


async def test_register_enabled_cameras_at_startup(client, db_session):
    on = uuid.UUID(await make_camera(client))
    await make_camera(client, path="off", enabled=False)

    @asynccontextmanager
    async def factory():
        yield db_session

    media = FakeMedia()
    assert await register_enabled_cameras(factory, media) == 1
    assert media.of("add_source") == [("add_source", on, "rtsp://10.0.0.1:554/front")]
