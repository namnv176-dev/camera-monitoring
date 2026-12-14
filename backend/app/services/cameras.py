"""Camera business logic, including keeping the media engine's sources in step with the DB."""

import asyncio
import logging
import uuid
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from typing import TYPE_CHECKING, Literal

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ConflictError, NotFoundError
from app.media.errors import MediaError
from app.media.logfmt import source_ref
from app.models.camera import Camera
from app.realtime.hub import Hub
from app.realtime.signaling import SignalingRegistry
from app.schemas.camera import CameraCreate, CameraStatus, CameraUpdate
from app.services.status import StatusRegistry
from app.services.streams import with_camera_ceiling

if TYPE_CHECKING:
    # Type-only: app.media.service needs PyGObject, which exists only in the Docker image.
    from app.media.service import MediaService

log = logging.getLogger(__name__)


class CameraService:
    def __init__(
        self,
        session: AsyncSession,
        hub: Hub,
        status: StatusRegistry,
        media: "MediaService | None" = None,
        signaling: SignalingRegistry | None = None,
    ) -> None:
        self.session = session
        self.hub = hub
        self.status = status
        # None when MEDIA_ENABLED is off: CRUD then only touches the DB.
        self.media = media
        # Where open tracks live (per /ws session); needed to push a camera's fps/resolution to them.
        self.signaling = signaling

    async def list(self, enabled: bool | None = None) -> list[Camera]:
        stmt = select(Camera).order_by(Camera.created_at, Camera.id)
        if enabled is not None:
            stmt = stmt.where(Camera.enabled == enabled)
        return list((await self.session.scalars(stmt)).all())

    async def get(self, camera_id: uuid.UUID) -> Camera:
        camera = await self.session.get(Camera, camera_id)
        if camera is None:
            raise NotFoundError(f"camera {camera_id} not found")
        return camera

    async def create(self, data: CameraCreate) -> Camera:
        camera = Camera(**data.model_dump())
        self.session.add(camera)
        await self._commit(camera.path)
        await self.session.refresh(camera)
        await self._sync_source(camera)
        await self._notify(camera.id, "created")
        return camera

    async def update(self, camera_id: uuid.UUID, data: CameraUpdate) -> Camera:
        camera = await self.get(camera_id)
        changes = data.model_dump(exclude_unset=True)
        for key, value in changes.items():
            setattr(camera, key, value)
        await self._commit(changes.get("path", camera.path))
        await self.session.refresh(camera)
        # path is half of the ingest URL (Camera.source_url), so renaming it re-points the ingest too.
        if changes.keys() & {"enabled", "rtsp_url", "path"}:
            await self._sync_source(camera)
        if camera.enabled and changes.keys() & {"fps", "resolution"}:
            await self._apply_ceiling(camera)
        await self._notify(camera.id, "updated")
        return camera

    async def delete(self, camera_id: uuid.UUID) -> None:
        camera = await self.get(camera_id)
        await self.session.delete(camera)
        await self.session.commit()
        await self._drop_source(camera_id)
        self.status.remove(camera_id)
        await self._notify(camera_id, "deleted")

    async def get_status(self, camera_id: uuid.UUID) -> CameraStatus:
        camera = await self.get(camera_id)
        return self.status.get(camera.id, camera.enabled)

    async def _sync_source(self, camera: Camera) -> None:
        """Make the engine ingest exactly the enabled cameras, with their current URL.

        Runs after the commit: the DB change stands even if the engine refuses, because the camera
        record is what the user edited and the engine is a cache of it. A failure is logged and the
        camera is picked up at the next restart (register_enabled_cameras) or the next edit.
        """
        if self.media is None:
            return
        if not camera.enabled:
            await self._drop_source(camera.id)
            # A disabled camera keeps no runtime status; without this the last CONNECTED would linger,
            # because a removed source reports nothing more.
            self.status.remove(camera.id)
            await self.hub.broadcast(
                {
                    "type": "status",
                    "camera_id": str(camera.id),
                    "payload": self.status.get(camera.id, enabled=False).model_dump(mode="json"),
                }
            )
            return
        try:
            # Idempotent, and hot-applies a changed URL (rebuilds only the ingest, stream doc §8 T0.4).
            await self.media.add_source(camera.id, camera.source_url, path=camera.path)
        except (MediaError, TimeoutError):
            log.warning(
                "could not register camera with the media engine: %s",
                source_ref(camera.id, camera.path, camera.source_url),
                exc_info=True,
            )

    async def _apply_ceiling(self, camera: Camera) -> None:
        """Re-apply the camera's fps/resolution ceiling to every open track of it, without renegotiation.

        Each track is reconfigured from its viewer's own request (TrackEntry.requested) capped by the new
        ceiling, so lowering and then raising the limit returns viewers to what they picked. Tracks are
        updated concurrently: each waits for its own engine round trip, and they are independent. Like
        _sync_source, failures are logged, not raised: the DB edit stands and is applied at the next
        subscribe or PATCH of that track.
        """
        if self.media is None or self.signaling is None:
            return
        tracks = [
            (entry.subscription_id, entry.requested)
            for entry in self.signaling.tracks_of(camera.id)
            if entry.subscription_id is not None
        ]
        if not tracks:
            return
        media = self.media
        results = await asyncio.gather(
            *(media.set_track_config(sub, with_camera_ceiling(req, camera)) for sub, req in tracks),
            return_exceptions=True,
        )
        for (sub, _), result in zip(tracks, results, strict=True):
            if isinstance(result, MediaError | TimeoutError):
                # Typically the track closed while this ran (SubscriptionNotFound/Closed): nothing to do.
                log.info("camera %s: track %s not reconfigured: %s", camera.id, sub, result)
            elif isinstance(result, BaseException):
                raise result

    async def _drop_source(self, camera_id: uuid.UUID) -> None:
        if self.media is None:
            return
        try:
            # Tracks of this camera end as FAILED "source removed"; their viewers are told through
            # track_state and remove them with DELETE /api/stream/{camera_id}.
            await self.media.remove_source(camera_id)
        except (MediaError, TimeoutError):
            log.warning("could not remove camera %s from the media engine", camera_id, exc_info=True)

    async def _commit(self, path: str) -> None:
        try:
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            raise ConflictError(f"camera path '{path}' already exists") from exc

    async def _notify(self, camera_id: uuid.UUID, action: Literal["created", "updated", "deleted"]) -> None:
        await self.hub.broadcast(
            {"type": "camera_changed", "camera_id": str(camera_id), "payload": {"action": action}}
        )


async def register_enabled_cameras(
    session_factory: Callable[[], AbstractAsyncContextManager[AsyncSession]], media: "MediaService"
) -> int:
    """Startup: register every enabled camera with the engine (ingest is independent of viewers,
    ADR-01). Returns how many were registered; one bad camera does not stop the others."""
    async with session_factory() as session:
        cameras = list((await session.scalars(select(Camera).where(Camera.enabled.is_(True)))).all())
    registered = 0
    for camera in cameras:
        try:
            await media.add_source(camera.id, camera.source_url, path=camera.path)
            registered += 1
        except (MediaError, TimeoutError):
            log.warning(
                "could not register camera with the media engine: %s",
                source_ref(camera.id, camera.path, camera.source_url),
                exc_info=True,
            )
    return registered
