"""DB-level constraints created by the Alembic migration (not just Pydantic validation)."""

import uuid

import pytest
from sqlalchemy import func, insert, select
from sqlalchemy.exc import IntegrityError

from app.core.enums import ChannelState
from app.models import Camera, CameraLog


def _camera(**kw) -> Camera:
    data = {"name": "Door", "path": "door", "rtsp_url": "rtsp://127.0.0.1:8554/door", "fps": 15}
    data.update(kw)
    return Camera(**data)


async def _expect_integrity_error(db_session, obj) -> None:
    db_session.add(obj)
    with pytest.raises(IntegrityError):
        await db_session.flush()
    await db_session.rollback()


async def test_camera_defaults(db_session):
    cam = _camera()
    db_session.add(cam)
    await db_session.flush()
    await db_session.refresh(cam)
    assert isinstance(cam.id, uuid.UUID) and cam.id.version == 7
    assert cam.resolution == "1280x720"
    assert cam.enabled is True
    assert cam.created_at is not None and cam.updated_at is not None


async def test_path_unique(db_session):
    db_session.add(_camera())
    await db_session.flush()
    await _expect_integrity_error(db_session, _camera(name="Other"))


@pytest.mark.parametrize("fps", [0, 61])
async def test_fps_range(db_session, fps):
    await _expect_integrity_error(db_session, _camera(fps=fps))


async def test_resolution_enum(db_session):
    await _expect_integrity_error(db_session, _camera(resolution="2560x1440"))


async def test_log_state_enum(db_session):
    cam = _camera()
    db_session.add(cam)
    await db_session.flush()
    await _expect_integrity_error(db_session, CameraLog(camera_id=cam.id, state="BROKEN"))


async def test_log_requires_existing_camera(db_session):
    await _expect_integrity_error(db_session, CameraLog(camera_id=uuid.uuid4(), state="CONNECTED"))


async def test_delete_camera_cascades_logs(db_session):
    cam = _camera()
    db_session.add(cam)
    await db_session.flush()
    await db_session.execute(
        insert(CameraLog),
        [
            {"camera_id": cam.id, "state": ChannelState.CONNECTING.value},
            {"camera_id": cam.id, "state": ChannelState.CONNECTED.value, "raw_log": None},
        ],
    )
    await db_session.delete(cam)
    await db_session.flush()
    count = await db_session.scalar(select(func.count()).select_from(CameraLog))
    assert count == 0
