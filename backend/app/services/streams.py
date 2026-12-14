"""Tracks of a client's WebRTC session, addressed by camera: REST /api/stream/{camera_id}.

The session (one peer connection) is owned by the client's `/ws` socket (app.realtime.signaling); this
service only adds, reconfigures and removes tracks in it. One track per camera per session: the UI
shows a camera once per page, and it lets `camera_id` address the track without exposing
subscription ids in the URL.
"""

import contextlib
import dataclasses
import logging
import uuid
from typing import TYPE_CHECKING

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import (
    AppError,
    ConflictError,
    DomainValidationError,
    NotFoundError,
    ServiceUnavailableError,
)
from app.media.errors import (
    InvalidTrackConfigError,
    MediaError,
    SessionNotFoundError,
    SubscriptionClosedError,
    SubscriptionNotFoundError,
)
from app.media.events import TrackConfig
from app.models.camera import Camera
from app.realtime.signaling import COMMAND_ERRORS, SignalingRegistry, SignalingSession, TrackEntry
from app.schemas.stream import (
    StreamSubscribe,
    StreamTrackRead,
    StreamUpdate,
    StreamUpdateRead,
    TrackConfigRead,
)

log = logging.getLogger(__name__)

if TYPE_CHECKING:
    from app.media.service import MediaService


class StreamService:
    def __init__(
        self, session: AsyncSession, media: "MediaService | None", signaling: SignalingRegistry
    ) -> None:
        self.session = session
        self.media = media
        self.signaling = signaling

    async def subscribe(self, camera_id: uuid.UUID, data: StreamSubscribe) -> StreamTrackRead:
        # The DB is the source of truth for which cameras exist and may be watched; the engine only
        # knows the sources it was told about, and a mismatch must not surface as an engine error.
        camera = await self.session.get(Camera, camera_id)
        if camera is None:
            raise NotFoundError(f"camera {camera_id} not found")
        if not camera.enabled:
            raise ConflictError(f"camera {camera_id} is disabled")
        media = self._media()
        sig = self._session(data.session_id)
        if camera_id in sig.tracks:
            raise ConflictError(
                f"camera {camera_id} is already in session {sig.session_id}; PATCH or DELETE it"
            )

        config = TrackConfig(
            width=data.width, height=data.height, fps=data.fps, bitrate_kbps=data.bitrate_kbps
        )
        # Reserved before the await so a concurrent duplicate request gets 409 instead of a second track.
        # The entry keeps the viewer's own request, without the ceiling: raising the camera's limit later
        # must give the viewer back what they asked for.
        entry = TrackEntry(subscription_id=None, requested=config)
        sig.tracks[camera_id] = entry
        try:
            subscription_id, effective = await media.open_track(
                sig.session_id, camera_id, with_camera_ceiling(config, camera)
            )
        except BaseException as exc:
            if sig.tracks.get(camera_id) is entry:
                del sig.tracks[camera_id]
            if isinstance(exc, COMMAND_ERRORS):
                raise _http_error(exc) from exc
            raise
        if sig.closed:
            # The socket closed while the track was being built: its close_session may have run before
            # this track existed, which would leave a webrtcbin nobody can signal. Close it again.
            with contextlib.suppress(*COMMAND_ERRORS):
                await media.close_session(sig.session_id)
            raise NotFoundError(f"stream session {sig.session_id} was closed")
        entry.subscription_id = subscription_id
        return StreamTrackRead(
            camera_id=str(camera_id),
            session_id=sig.session_id,
            subscription_id=subscription_id,
            effective_config=_config_read(effective),
        )

    async def update(self, camera_id: uuid.UUID, data: StreamUpdate) -> StreamUpdateRead:
        media = self._media()
        sig = self._session(data.session_id)
        entry = self._entry(sig, camera_id)
        changes = data.model_dump(exclude_unset=True, exclude={"session_id"}, exclude_none=True)
        # Merged into the last *requested* config, not the effective one: a clamp (e.g. a 15 fps source
        # turning 30 into 15) must not become the new request when only the bitrate changes.
        target = dataclasses.replace(entry.requested, **changes)
        camera = await self.session.get(Camera, camera_id)
        # A deleted camera's tracks are already FAILED; the engine answers that, not a 404 from here.
        capped = with_camera_ceiling(target, camera) if camera is not None else target
        try:
            result = await media.set_track_config(entry.subscription_id, capped)  # type: ignore[arg-type]
        except COMMAND_ERRORS as exc:
            raise _http_error(exc) from exc
        entry.requested = target
        effective = result.value if isinstance(result.value, TrackConfig) else None
        return StreamUpdateRead(
            status=result.status, config_revision=result.revision, effective_config=_config_read(effective)
        )

    async def unsubscribe(self, camera_id: uuid.UUID, session_id: str) -> None:
        media = self._media()
        sig = self._session(session_id)
        entry = self._entry(sig, camera_id)
        try:
            await media.unsubscribe(entry.subscription_id)  # type: ignore[arg-type]
        except (SubscriptionNotFoundError, SubscriptionClosedError):
            pass  # already gone (e.g. its source was removed); removing the entry is all that is left
        except COMMAND_ERRORS as exc:
            # Entry kept: the track may still exist, and the client can retry the DELETE.
            raise _http_error(exc) from exc
        sig.tracks.pop(camera_id, None)

    # ---- helpers -----------------------------------------------------------------------------------

    def _media(self) -> "MediaService":
        if self.media is None:
            raise ServiceUnavailableError("media layer is disabled")
        return self.media

    def _session(self, session_id: str) -> SignalingSession:
        sig = self.signaling.get(session_id)
        if sig is None:
            raise NotFoundError(f"stream session {session_id} not found; it is opened by WS /ws")
        return sig

    def _entry(self, sig: SignalingSession, camera_id: uuid.UUID) -> TrackEntry:
        entry = sig.tracks.get(camera_id)
        if entry is None:
            raise NotFoundError(f"camera {camera_id} is not in session {sig.session_id}")
        if entry.subscription_id is None:
            raise ConflictError(f"camera {camera_id} is still being added to session {sig.session_id}")
        return entry


def with_camera_ceiling(config: TrackConfig, camera: Camera) -> TrackConfig:
    """Cap a viewer's request by the camera's configured `fps` and `resolution`.

    The camera config is an operator-set ceiling, not a fixed output: viewers still pick lower FPS or
    sizes per tile. Applied at every subscribe/update and re-applied to open tracks when the camera is
    edited (CameraService), so the ceiling holds without the engine having to know about cameras.
    """
    width, _, height = camera.resolution.partition("x")
    return dataclasses.replace(config, max_width=int(width), max_height=int(height), max_fps=camera.fps)


def _config_read(config: TrackConfig | None) -> TrackConfigRead | None:
    return TrackConfigRead(**config.output_fields()) if config is not None else None


def _http_error(exc: MediaError | TimeoutError) -> AppError:
    message = str(exc) or "media engine did not respond in time"  # str(TimeoutError()) is empty
    if isinstance(exc, InvalidTrackConfigError):
        return DomainValidationError(message)
    if isinstance(exc, SubscriptionNotFoundError | SubscriptionClosedError | SessionNotFoundError):
        return NotFoundError(message)
    # SourceNotFoundError lands here too: the camera exists and is enabled in the DB (checked first),
    # so an unregistered source is a transient sync gap, not a missing resource.
    # Only the 503 path is logged: the cases above are client mistakes, while an HTTPException raised for
    # an unhealthy engine would otherwise leave nothing but an access-log line with no reason.
    log.warning("media command failed (%s): %s", type(exc).__name__, message)
    return ServiceUnavailableError(message)
