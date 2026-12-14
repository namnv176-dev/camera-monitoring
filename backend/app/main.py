import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api import ws
from app.api.routes import camera_logs, cameras, health, metrics, stream
from app.core.config import Settings, get_settings
from app.db.session import SessionLocal, engine
from app.metrics.collector import MetricsCollector
from app.realtime.hub import Hub
from app.realtime.signaling import SignalingRegistry
from app.services.status import StatusRegistry

if TYPE_CHECKING:
    from app.media.service import MediaService

log = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    hub = Hub()
    status_registry = StatusRegistry()
    signaling = SignalingRegistry()
    collector = MetricsCollector(settings, hub)

    hub.register_snapshot_provider("status", status_registry.snapshot)
    hub.register_snapshot_provider("metrics", collector.latest)

    app.state.hub = hub
    app.state.status_registry = status_registry
    app.state.metrics_collector = collector
    app.state.signaling = signaling
    app.state.media_service = None

    await collector.start()
    try:
        # Inside the try so a later startup failure still runs the shutdown path below.
        if settings.media_enabled:
            app.state.media_service = await _start_media(settings, hub, status_registry, signaling)
        yield
    finally:
        await collector.stop()
        # Media before the hub: teardown may still post final source states that get broadcast (doc §5).
        if app.state.media_service is not None:
            await app.state.media_service.stop()
        # After media.stop(): the engine teardown reports each session CLOSED, which should still reach
        # the viewers before their writers stop.
        await signaling.close_all()
        await hub.close_all()
        await engine.dispose()


async def _start_media(
    settings: Settings, hub: Hub, status_registry: StatusRegistry, signaling: SignalingRegistry
) -> "MediaService":
    # Imported here, not at module top: PyGObject/GStreamer exist only in the Docker image, and the app
    # (and its tests) must still import on a host without them when MEDIA_ENABLED is off.
    from app.media.bridge import GstBridge
    from app.media.engine import MediaEngine, init_gstreamer
    from app.media.service import MediaService
    from app.services.cameras import register_enabled_cameras

    log.info("media layer: %s", init_gstreamer())
    bridge = GstBridge(
        asyncio.get_running_loop(),
        heartbeat_interval_ms=settings.media_heartbeat_interval_ms,
        max_pending=settings.media_max_pending_commands,
        default_timeout_s=settings.media_call_timeout_s,
    )
    service = MediaService(
        bridge=bridge,
        engine=MediaEngine(bridge),
        hub=hub,
        status_registry=status_registry,
        session_factory=SessionLocal,
        stall_after_s=settings.media_stall_after_s,
        stats_interval_s=settings.metrics_interval_s,
        shutdown_timeout_s=settings.media_shutdown_timeout_s,
        signal_router=signaling.route,
    )
    try:
        await service.start()
    except BaseException:
        # Do not leave a GLib thread running behind a failed startup.
        await service.stop()
        raise
    try:
        log.info(
            "media layer: registered %d enabled cameras",
            await register_enabled_cameras(SessionLocal, service),
        )
    except Exception:
        # A DB problem must not take the API down with it; cameras are registered again on every edit.
        log.exception("media layer: could not load cameras to register")
    return service


def create_app() -> FastAPI:
    settings = get_settings()
    # Timestamps are needed to line media events up with access logs and camera edits; the default format
    # has none, which turned the last stall investigation into a `docker logs -t` reconstruction.
    logging.basicConfig(
        level=settings.log_level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    app = FastAPI(title=settings.app_name, lifespan=lifespan)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=False,
        allow_methods=["GET", "POST", "PATCH", "DELETE"],
        allow_headers=["Content-Type"],
    )

    # camera_logs BEFORE cameras: /api/cameras/logs must not be captured by /api/cameras/{camera_id}
    app.include_router(health.router, prefix="/api")
    app.include_router(camera_logs.router, prefix="/api")
    app.include_router(cameras.router, prefix="/api")
    app.include_router(metrics.router, prefix="/api")
    app.include_router(stream.router, prefix="/api")
    app.include_router(ws.router)
    return app


app = create_app()
