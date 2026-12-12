"""MediaService over a real GstBridge with a fake engine, plus lifespan integration."""

import asyncio
import threading
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import pytest

pytest.importorskip("gi")

from fastapi import FastAPI  # noqa: E402
from httpx import ASGITransport, AsyncClient  # noqa: E402
from sqlalchemy import func, select  # noqa: E402
from sqlalchemy.ext.asyncio import AsyncSession  # noqa: E402

from app.core.config import get_settings  # noqa: E402
from app.core.enums import ChannelState  # noqa: E402
from app.db.session import get_session  # noqa: E402
from app.main import create_app  # noqa: E402
from app.media.bridge import BridgeState, GstBridge  # noqa: E402
from app.media.engine import MediaEngine, init_gstreamer  # noqa: E402
from app.media.errors import MediaUnavailableError, SourceNotFoundError  # noqa: E402
from app.media.events import SourceStateEvent, TrackConfig  # noqa: E402
from app.media.service import MediaService  # noqa: E402
from app.models import Camera, CameraLog  # noqa: E402
from tests.media._util import eventually  # noqa: E402

CONFIG = TrackConfig(width=640, height=360, fps=5, bitrate_kbps=400)


class FakeEngine:
    """Records commands; asserts each one really runs on the GLib thread, as the real engine will."""

    def __init__(self, bridge: GstBridge) -> None:
        self.bridge = bridge
        self.calls: list[tuple] = []

    def _record(self, *call: object) -> None:
        self.bridge.assert_glib_thread()
        self.calls.append(call)

    def start(self) -> None:
        self._record("start")

    def teardown(self) -> None:
        self._record("teardown")

    def build_track(self, subscription_id, session_id, source_id, config):
        self._record("build_track", subscription_id, session_id)
        return {"mid": "0"}

    def apply_track_config(self, subscription_id, config, revision):
        self._record("apply_track_config", subscription_id, config.fps, revision)
        return revision

    def remove_track(self, subscription_id):
        self._record("remove_track", subscription_id)

    def set_remote_description(self, session_id, sdp, negotiation_revision):
        self._record("set_remote_description", session_id, negotiation_revision)

    def add_ice_candidate(self, session_id, mline_index, candidate):
        self._record("add_ice_candidate", session_id, mline_index)

    def add_source(self, source_id, rtsp_url):
        self._record("add_source", source_id)

    def remove_source(self, source_id):
        self._record("remove_source", source_id)


@pytest.fixture
async def media(app: FastAPI, db_session: AsyncSession) -> AsyncIterator[MediaService]:
    @asynccontextmanager
    async def session_factory() -> AsyncIterator[AsyncSession]:
        yield db_session

    bridge = GstBridge(asyncio.get_running_loop(), heartbeat_interval_ms=20, default_timeout_s=2.0)
    service = MediaService(
        bridge=bridge,
        engine=FakeEngine(bridge),
        hub=app.state.hub,
        status_registry=app.state.status_registry,
        session_factory=session_factory,
        stall_after_s=0.2,
        stats_interval_s=0.05,
        shutdown_timeout_s=2.0,
    )
    await service.start()
    yield service
    await service.stop()


def engine_of(service: MediaService) -> FakeEngine:
    return service._engine  # noqa: SLF001 - test hook


def post_from_thread(bridge: GstBridge, event: SourceStateEvent) -> None:
    t = threading.Thread(target=bridge.post_event, args=(event,))
    t.start()
    t.join()


async def drain(bridge: GstBridge) -> None:
    # post_event only *schedules* put_nowait via call_soon_threadsafe; yield once so it lands in the queue
    # before join(), otherwise join() sees an empty queue and returns early.
    await asyncio.sleep(0)
    await asyncio.wait_for(bridge.events.join(), 2)


async def make_camera(session: AsyncSession, path: str) -> Camera:
    cam = Camera(name=path, path=path, rtsp_url="rtsp://x/y", fps=15)
    session.add(cam)
    await session.commit()
    return cam


async def test_source_state_updates_status_hub_and_camera_logs(media, app, db_session, ws_messages):
    cam = await make_camera(db_session, "door")
    registry = app.state.status_registry

    post_from_thread(media.bridge, SourceStateEvent(cam.id, ChannelState.CONNECTED, ts=1000.0))
    await drain(media.bridge)
    status = registry.get(cam.id, enabled=True)
    assert status.state is ChannelState.CONNECTED
    assert status.connected_since == 1_000_000

    post_from_thread(media.bridge, SourceStateEvent(cam.id, ChannelState.RECONNECTING, "no frame for 5s"))
    await drain(media.bridge)
    status = registry.get(cam.id, enabled=True)
    assert status.state is ChannelState.RECONNECTING
    assert status.reconnect_count == 1
    assert status.connected_since is None
    assert status.last_error == "no frame for 5s"

    assert [m["payload"]["state"] for m in ws_messages.of_type("status")] == ["CONNECTED", "RECONNECTING"]
    logs = ws_messages.of_type("camera_log")
    assert [m["payload"]["raw_log"] for m in logs] == [None, "no frame for 5s"]
    count = await db_session.scalar(select(func.count()).where(CameraLog.camera_id == cam.id))
    assert count == 2


async def test_failing_event_does_not_stop_the_consumer(media, app, db_session):
    # Read the id up front: the failed insert rolls the session back, which expires `cam`.
    cam_id = (await make_camera(db_session, "kitchen")).id
    # Unknown camera: the camera_logs FK fails inside the consumer, which must log and carry on.
    post_from_thread(media.bridge, SourceStateEvent(uuid.uuid4(), ChannelState.CONNECTING))
    post_from_thread(media.bridge, SourceStateEvent(cam_id, ChannelState.CONNECTING))
    await drain(media.bridge)
    assert app.state.status_registry.get(cam_id, enabled=True).state is ChannelState.CONNECTING


async def test_subscription_commands_go_through_the_glib_thread(media):
    sub = await media.subscribe("session-1", uuid.uuid4(), CONFIG)
    hd = TrackConfig(width=1280, height=720, fps=15, bitrate_kbps=1200)
    applied = await media.set_track_config(sub, hd)
    assert (applied.status, applied.revision) == ("applied", 1)
    await media.apply_answer("session-1", "v=0", 1)
    await media.add_ice("session-1", 0, "candidate:1")
    assert (await media.unsubscribe(sub)).status == "applied"

    assert [c[0] for c in engine_of(media).calls] == [
        "start",
        "build_track",
        "apply_track_config",
        "set_remote_description",
        "add_ice_candidate",
        "remove_track",
    ]


async def test_watchdog_marks_stall_and_recovery(media, ws_messages):
    release = threading.Event()
    blocker = asyncio.create_task(media.bridge.call(release.wait, 5, timeout=5))
    try:
        await eventually(lambda: media.bridge.state is BridgeState.STALLED)
        with pytest.raises(MediaUnavailableError, match="stalled"):
            await media.bridge.call(lambda: None)
        assert media.state() == "stalled"
    finally:
        release.set()
    await blocker
    await eventually(lambda: media.bridge.state is BridgeState.RUNNING)
    assert await media.bridge.call(lambda: "ok") == "ok"
    states = [m["payload"]["state"] for m in ws_messages.of_type("media_state")]
    assert states == ["STALLED", "RUNNING"]


async def test_stats_cells_are_broadcast(media, ws_messages):
    media.bridge.publish_stats("cam-1", {"ingest_fps": 25})
    await eventually(lambda: bool(ws_messages.of_type("stats")))
    expected = {"type": "stats", "camera_id": "cam-1", "payload": {"ingest_fps": 25}}
    assert ws_messages.of_type("stats")[0] == expected


async def test_stats_last_frame_reaches_rest_status(media, app, db_session):
    cam = await make_camera(db_session, "door")
    registry = app.state.status_registry
    post_from_thread(media.bridge, SourceStateEvent(cam.id, ChannelState.CONNECTED, ts=1000.0))
    await drain(media.bridge)

    media.bridge.publish_stats(str(cam.id), {"ingest_fps": 25, "last_frame_at": 1_234_567})
    await eventually(lambda: registry.get(cam.id, enabled=True).last_frame_at == 1_234_567)
    assert registry.get(cam.id, enabled=True).state is ChannelState.CONNECTED

    # A camera without a status (removed meanwhile) is not brought back by a late stats cell.
    gone = uuid.uuid4()
    media.bridge.publish_stats(str(gone), {"last_frame_at": 1})
    await asyncio.sleep(0.15)
    assert gone not in registry.snapshot()


async def test_stop_tears_down_on_glib_thread_then_quits(media):
    await media.stop()
    assert engine_of(media).calls[-1] == ("teardown",)
    assert media.bridge.state is BridgeState.STOPPED
    assert not media.bridge._thread.is_alive()  # noqa: SLF001
    await media.stop()  # idempotent: the fixture calls it again


async def test_real_engine_rejects_unknown_source_and_tears_down():
    """The engine behind the service is the real one now: commands are validated, not NotImplemented."""
    init_gstreamer()
    bridge = GstBridge(asyncio.get_running_loop(), heartbeat_interval_ms=20)
    engine = MediaEngine(bridge)
    bridge.start()
    try:
        await bridge.call(engine.start)
        assert engine.started
        with pytest.raises(SourceNotFoundError):
            await bridge.call(engine.build_track, "sub", "session", uuid.uuid4(), CONFIG)
        snapshot = await bridge.call(engine.snapshot)
        assert snapshot["tracks"] == {} and snapshot["sessions"] == {}
        assert snapshot["budget"]["encoders"] == 0  # a rejected build reserves nothing
        await bridge.call(engine.teardown)
        assert not engine.started
    finally:
        assert await bridge.stop(2.0)


async def test_lifespan_starts_and_stops_media(monkeypatch, db_session):
    monkeypatch.setattr(get_settings(), "media_enabled", True)
    application = create_app()

    async def _override_session() -> AsyncIterator[AsyncSession]:
        yield db_session

    application.dependency_overrides[get_session] = _override_session
    async with application.router.lifespan_context(application):
        service = application.state.media_service
        assert service.state() == "running"
        async with AsyncClient(transport=ASGITransport(app=application), base_url="http://test") as c:
            r = await c.get("/api/health")
        assert r.json() == {"status": "ok", "db": "ok", "media": "running"}
    assert service.state() == "stopped"
    assert not service.bridge._thread.is_alive()  # noqa: SLF001
