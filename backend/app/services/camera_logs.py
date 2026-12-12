"""Camera log business logic."""

from datetime import UTC, datetime

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import NotFoundError
from app.models.camera import Camera
from app.models.camera_log import CameraLog
from app.realtime.hub import Hub
from app.schemas.camera_log import (
    CameraLogIn,
    CameraLogPage,
    CameraLogQuery,
    CameraLogRead,
    LogLevel,
)

_NO_RAW_LOG_LEVELS = {LogLevel.SUCCESS, LogLevel.INFO}


class CameraLogService:
    def __init__(self, session: AsyncSession, hub: Hub) -> None:
        self.session = session
        self.hub = hub

    async def record(self, log: CameraLogIn) -> CameraLogRead:
        row = CameraLog(
            camera_id=log.camera_id,
            state=log.state.value,
            raw_log=None if log.level in _NO_RAW_LOG_LEVELS else log.message,
            created_at=log.ts or datetime.now(UTC),
        )
        self.session.add(row)
        try:
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            raise NotFoundError(f"camera {log.camera_id} not found") from exc

        read = CameraLogRead.model_validate(row)
        await self.hub.broadcast(
            {
                "type": "camera_log",
                "camera_id": str(read.camera_id),
                "payload": read.model_dump(mode="json"),
            }
        )
        return read

    async def list(self, query: CameraLogQuery) -> CameraLogPage:
        conditions = []
        joined = query.path is not None
        if query.camera_id is not None:
            conditions.append(CameraLog.camera_id == query.camera_id)
        if query.path is not None:
            conditions.append(Camera.path == query.path)

        def scoped(stmt):  # noqa: ANN001, ANN202
            if joined:
                stmt = stmt.join(Camera, Camera.id == CameraLog.camera_id)
            return stmt.where(*conditions)

        total = await self.session.scalar(scoped(select(func.count()).select_from(CameraLog))) or 0
        rows = await self.session.scalars(
            scoped(select(CameraLog))
            .order_by(CameraLog.created_at.desc(), CameraLog.id.desc())
            .limit(query.limit)
            .offset(query.offset)
        )
        return CameraLogPage(
            items=[CameraLogRead.model_validate(r) for r in rows],
            total=total,
            limit=query.limit,
            offset=query.offset,
        )
