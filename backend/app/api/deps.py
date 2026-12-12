"""Dependency providers: session -> service -> route. Shared by all features; feature tasks do not edit."""

from typing import TYPE_CHECKING, Annotated, Any

from fastapi import Depends
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import HTTPConnection

from app.core.config import Settings, get_settings
from app.db.session import get_session
from app.metrics.collector import MetricsCollector
from app.realtime.hub import Hub
from app.realtime.signaling import SignalingRegistry
from app.services.camera_logs import CameraLogService
from app.services.cameras import CameraService
from app.services.health import HealthService
from app.services.status import StatusRegistry
from app.services.streams import StreamService

if TYPE_CHECKING:
    from app.media.service import MediaService

SessionDep = Annotated[AsyncSession, Depends(get_session)]
SettingsDep = Annotated[Settings, Depends(get_settings)]


def get_hub(conn: HTTPConnection) -> Hub:
    return conn.app.state.hub


def get_status_registry(conn: HTTPConnection) -> StatusRegistry:
    return conn.app.state.status_registry


def get_signaling(conn: HTTPConnection) -> SignalingRegistry:
    return conn.app.state.signaling


def get_metrics_collector(conn: HTTPConnection) -> MetricsCollector:
    return conn.app.state.metrics_collector


def get_media_service(conn: HTTPConnection) -> "MediaService | None":
    """None when MEDIA_ENABLED is off. Typed lazily: app.media needs PyGObject, absent outside Docker."""
    return getattr(conn.app.state, "media_service", None)


def get_media_state(conn: HTTPConnection) -> str:
    service = get_media_service(conn)
    return "disabled" if service is None else service.state()


HubDep = Annotated[Hub, Depends(get_hub)]
StatusRegistryDep = Annotated[StatusRegistry, Depends(get_status_registry)]
SignalingDep = Annotated[SignalingRegistry, Depends(get_signaling)]
# Any, not "MediaService | None": FastAPI evaluates parameter annotations, and the real type can only be
# imported where PyGObject exists.
MediaDep = Annotated[Any, Depends(get_media_service)]


def get_health_service(
    session: SessionDep, media_state: Annotated[str, Depends(get_media_state)]
) -> HealthService:
    return HealthService(session, media_state)


def get_camera_service(
    session: SessionDep, hub: HubDep, status: StatusRegistryDep, media: MediaDep, signaling: SignalingDep
) -> CameraService:
    return CameraService(session, hub, status, media, signaling)


def get_stream_service(session: SessionDep, signaling: SignalingDep, media: MediaDep) -> StreamService:
    return StreamService(session, media, signaling)


def get_camera_log_service(session: SessionDep, hub: HubDep) -> CameraLogService:
    return CameraLogService(session, hub)
