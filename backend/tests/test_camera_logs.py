import uuid
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.enums import ChannelState
from app.core.errors import NotFoundError
from app.models import Camera
from app.schemas.camera_log import CameraLogIn, LogLevel
from app.services.camera_logs import CameraLogService

BASE = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)


async def make_camera(session: AsyncSession, path: str) -> Camera:
    cam = Camera(name=path, path=path, rtsp_url="rtsp://x/y", fps=15)
    session.add(cam)
    await session.commit()
    return cam


@pytest.fixture
def svc(db_session: AsyncSession, app: FastAPI) -> CameraLogService:
    return CameraLogService(db_session, app.state.hub)


def mk(cam: Camera, level: LogLevel = LogLevel.INFO, msg: str | None = "m", ts: datetime | None = None):
    return CameraLogIn(camera_id=cam.id, state=ChannelState.CONNECTED, level=level, message=msg, ts=ts)


@pytest.mark.parametrize("level", [LogLevel.INFO, LogLevel.SUCCESS])
async def test_info_success_have_no_raw_log(svc, db_session, level):
    cam = await make_camera(db_session, "a")
    out = await svc.record(mk(cam, level, "hello"))
    assert out.raw_log is None


@pytest.mark.parametrize("level", [LogLevel.WARNING, LogLevel.ERROR])
async def test_warning_error_keep_message(svc, db_session, level):
    cam = await make_camera(db_session, "a")
    out = await svc.record(mk(cam, level, "boom"))
    assert out.raw_log == "boom"


async def test_explicit_ts_and_default_now(svc, db_session):
    cam = await make_camera(db_session, "a")
    out = await svc.record(mk(cam, ts=BASE))
    assert out.created_at == BASE
    out2 = await svc.record(mk(cam))
    assert abs(datetime.now(UTC) - out2.created_at) < timedelta(seconds=10)


async def test_naive_ts_is_utc(svc, db_session):
    cam = await make_camera(db_session, "a")
    out = await svc.record(mk(cam, ts=BASE.replace(tzinfo=None)))
    assert out.created_at == BASE


async def test_unknown_camera(svc):
    bad = CameraLogIn(camera_id=uuid.uuid4(), state=ChannelState.CONNECTED, level=LogLevel.INFO)
    with pytest.raises(NotFoundError):
        await svc.record(bad)


async def test_broadcast(svc, db_session, ws_messages):
    cam = await make_camera(db_session, "a")
    out = await svc.record(mk(cam, LogLevel.ERROR, "bad", ts=BASE))
    msgs = ws_messages.of_type("camera_log")
    assert len(msgs) == 1
    assert msgs[0]["camera_id"] == str(cam.id)
    assert msgs[0]["payload"]["id"] == str(out.id)
    assert msgs[0]["payload"]["raw_log"] == "bad"
    assert msgs[0]["payload"]["state"] == "CONNECTED"


async def test_unknown_camera_no_broadcast(svc, ws_messages):
    bad = CameraLogIn(camera_id=uuid.uuid4(), state=ChannelState.CONNECTED, level=LogLevel.INFO)
    with pytest.raises(NotFoundError):
        await svc.record(bad)
    assert ws_messages.of_type("camera_log") == []


async def test_filter_by_camera_and_path(svc, db_session, client: AsyncClient):
    a = await make_camera(db_session, "cam-a")
    b = await make_camera(db_session, "cam-b")
    for i in range(3):
        await svc.record(mk(a, ts=BASE + timedelta(seconds=i)))
    await svc.record(mk(b, ts=BASE))

    r = await client.get("/api/cameras/logs", params={"camera_id": str(a.id)})
    assert r.status_code == 200
    body = r.json()
    assert body["total"] == 3
    assert {i["camera_id"] for i in body["items"]} == {str(a.id)}

    r = await client.get("/api/cameras/logs", params={"path": "cam-b"})
    body = r.json()
    assert body["total"] == 1
    assert {i["camera_id"] for i in body["items"]} == {str(b.id)}


async def test_unfiltered_route_not_swallowed(client: AsyncClient):
    r = await client.get("/api/cameras/logs")
    assert r.status_code == 200
    assert r.json() == {"items": [], "total": 0, "limit": 50, "offset": 0}


async def test_unknown_path_and_camera_empty(client: AsyncClient):
    r = await client.get("/api/cameras/logs", params={"path": "nope"})
    assert r.status_code == 200 and r.json()["total"] == 0
    r = await client.get("/api/cameras/logs", params={"camera_id": str(uuid.uuid4())})
    assert r.status_code == 200 and r.json()["total"] == 0


@pytest.mark.parametrize(
    "params",
    [
        {"camera_id": str(uuid.uuid4()), "path": "x"},
        {"limit": 0},
        {"limit": 501},
        {"offset": -1},
        {"bogus": "1"},
        {"path": "bad path!"},
        {"camera_id": "not-a-uuid"},
    ],
)
async def test_invalid_query_422(client: AsyncClient, params):
    r = await client.get("/api/cameras/logs", params=params)
    assert r.status_code == 422


async def test_ordering_and_paging(svc, db_session, client: AsyncClient):
    cam = await make_camera(db_session, "a")
    for i in [2, 0, 4, 1, 3]:
        await svc.record(mk(cam, LogLevel.ERROR, f"m{i}", ts=BASE + timedelta(seconds=i)))

    r = await client.get("/api/cameras/logs", params={"camera_id": str(cam.id), "limit": 10})
    assert [i["raw_log"] for i in r.json()["items"]] == ["m4", "m3", "m2", "m1", "m0"]

    r = await client.get("/api/cameras/logs", params={"camera_id": str(cam.id), "limit": 2, "offset": 1})
    body = r.json()
    assert body["total"] == 5
    assert body["limit"] == 2 and body["offset"] == 1
    assert [i["raw_log"] for i in body["items"]] == ["m3", "m2"]

    r = await client.get("/api/cameras/logs", params={"camera_id": str(cam.id), "limit": 2, "offset": 4})
    body = r.json()
    assert body["total"] == 5
    assert [i["raw_log"] for i in body["items"]] == ["m0"]
