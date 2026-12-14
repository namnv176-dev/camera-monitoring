"""MediaService: the asyncio-side facade the rest of the backend uses (doc §4.3).

It holds only ids and DTOs, never Gst.* objects, and reaches the engine exclusively through
GstBridge.call. Besides the command facade it runs three background tasks:
- event consumer: lifecycle events -> StatusRegistry, Hub, camera_logs (DB is only written from asyncio);
- heartbeat watchdog: detects a stuck GLib thread (doc §6);
- stats publisher: reads the latest-value cells on its own cadence.
"""

import asyncio
import contextlib
import logging
import uuid
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.enums import ChannelState
from app.core.ids import new_id
from app.media.bridge import BridgeState, GstBridge
from app.media.errors import SubscriptionNotFoundError
from app.media.events import (
    EngineErrorEvent,
    IceCandidateEvent,
    MediaEvent,
    SdpOfferEvent,
    SessionStateEvent,
    SourceStateEvent,
    TrackConfig,
    TrackStateEvent,
)
from app.media.logfmt import source_ref
from app.media.ops import OpResult, SubscriptionOps
from app.media.protocol import MediaEngineProtocol
from app.realtime.hub import Hub
from app.schemas.camera import CameraStatus
from app.schemas.camera_log import CameraLogIn, LogLevel
from app.services.camera_logs import CameraLogService
from app.services.status import StatusRegistry

log = logging.getLogger(__name__)

SessionFactory = Callable[[], AbstractAsyncContextManager[AsyncSession]]
# Receives every event that belongs to one WebRTC session, so the transport can hand it to the client
# owning that session. It is awaited by the single event consumer and must not block on network I/O.
SessionEvent = SdpOfferEvent | IceCandidateEvent | SessionStateEvent | TrackStateEvent
SignalRouter = Callable[[SessionEvent], Awaitable[None]]

# Default log level per state when the engine gives no reason. A message turns the healthy states into
# warnings (e.g. CONNECTING after an error) so camera_logs keeps the raw text (INFO/SUCCESS drop it).
_LEVEL_BY_STATE = {
    ChannelState.CONNECTED: LogLevel.SUCCESS,
    ChannelState.CONNECTING: LogLevel.INFO,
    ChannelState.DISABLED: LogLevel.INFO,
    ChannelState.RECONNECTING: LogLevel.WARNING,
    ChannelState.RESTARTING: LogLevel.WARNING,
    ChannelState.DISCONNECTED: LogLevel.ERROR,
}

# Drain budget for events still queued at shutdown (e.g. final DISCONNECTED states from teardown).
_SHUTDOWN_DRAIN_S = 1.0


class MediaService:
    def __init__(
        self,
        *,
        bridge: GstBridge,
        engine: MediaEngineProtocol,
        hub: Hub,
        status_registry: StatusRegistry,
        session_factory: SessionFactory,
        stall_after_s: float = 3.0,
        stats_interval_s: float = 1.0,
        shutdown_timeout_s: float = 5.0,
        signal_router: SignalRouter | None = None,
    ) -> None:
        self._bridge = bridge
        self._engine = engine
        self._hub = hub
        self._status = status_registry
        self._session_factory = session_factory
        self._stall_after_s = stall_after_s
        # Check a few times per stall window so detection latency stays well under the threshold.
        self._watchdog_interval_s = max(0.02, min(1.0, stall_after_s / 3))
        self._stats_interval_s = stats_interval_s
        self._shutdown_timeout_s = shutdown_timeout_s
        self._signal_router = signal_router
        self._subs: dict[str, SubscriptionOps] = {}
        self._sub_sessions: dict[str, str] = {}  # subscription_id -> session_id
        # Log context only: which camera each track shows, so track lines carry its path and URL.
        self._sub_sources: dict[str, uuid.UUID] = {}
        self._source_refs: dict[uuid.UUID, str] = {}
        self._tasks: list[asyncio.Task[None]] = []
        self._consumer: asyncio.Task[None] | None = None
        self._stopped = False

    @property
    def bridge(self) -> GstBridge:
        return self._bridge

    def state(self) -> str:
        return self._bridge.state.value

    # ---- lifecycle (doc §5) ----------------------------------------------------------------------

    async def start(self) -> None:
        self._bridge.start()
        self._hub.register_snapshot_provider("stats", self._bridge.read_stats)
        # Consumer first, so events posted while the engine starts are handled, not just queued.
        self._consumer = asyncio.create_task(self._consume_events(), name="media-events")
        self._tasks = [
            self._consumer,
            asyncio.create_task(self._watch_heartbeat(), name="media-heartbeat"),
            asyncio.create_task(self._publish_stats(), name="media-stats"),
        ]
        await self._bridge.call(self._engine.start)

    async def stop(self) -> None:
        """Shutdown in the order of doc §5; every step is bounded so a hung engine cannot hang the app."""
        if self._stopped:
            return
        self._stopped = True
        for ops in self._subs.values():
            ops.cancel_all()
        self._subs.clear()

        if self._bridge.state is BridgeState.RUNNING:
            try:
                await self._bridge.call(self._engine.teardown, timeout=self._shutdown_timeout_s)
            except Exception:
                log.exception("media engine teardown failed; stopping the GLib loop anyway")
        await self._bridge.stop(self._shutdown_timeout_s)

        if self._consumer is not None and not self._consumer.done():
            try:
                await asyncio.wait_for(self._bridge.events.join(), _SHUTDOWN_DRAIN_S)
            except TimeoutError:
                log.warning("dropping %d undelivered media events at shutdown", self._bridge.events.qsize())
        for task in self._tasks:
            task.cancel()
        for task in self._tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await task
        self._tasks.clear()

    # ---- command facade (doc §4.3) ------------------------------------------------------------------

    async def subscribe(self, session_id: str, source_id: uuid.UUID, config: TrackConfig) -> str:
        subscription_id, _ = await self.open_track(session_id, source_id, config)
        return subscription_id

    async def open_track(
        self, session_id: str, source_id: uuid.UUID, config: TrackConfig
    ) -> tuple[str, TrackConfig | None]:
        """Subscribe and also return the effective config the policy applied (None if unknown)."""
        subscription_id = str(new_id())
        ops = SubscriptionOps(
            subscription_id,
            apply_config=lambda cfg, rev: self._bridge.call(
                self._engine.apply_track_config, subscription_id, cfg, rev
            ),
            remove=lambda: self._bridge.call(self._engine.remove_track, subscription_id),
        )
        self._subs[subscription_id] = ops
        self._sub_sessions[subscription_id] = session_id
        self._sub_sources[subscription_id] = source_id
        try:
            built = await ops.open(
                lambda: self._bridge.call(
                    self._engine.build_track, subscription_id, session_id, source_id, config
                )
            )
        except BaseException:
            self._forget(subscription_id)
            raise
        effective = built.get("effective_config") if isinstance(built, dict) else None
        return subscription_id, effective if isinstance(effective, TrackConfig) else None

    async def unsubscribe(self, subscription_id: str) -> OpResult:
        ops = self._get_ops(subscription_id)
        try:
            return await ops.unsubscribe()
        finally:
            if ops.closed:
                self._forget(subscription_id)

    async def set_track_config(self, subscription_id: str, config: TrackConfig) -> OpResult:
        return await self._get_ops(subscription_id).set_track_config(config)

    async def apply_answer(self, session_id: str, sdp: str, negotiation_revision: int) -> bool:
        """Apply the browser's answer. False: it answered an older offer and was ignored."""
        # Session-level signaling is not coalesced: each message matters and idle_add keeps it FIFO.
        applied = await self._bridge.call(
            self._engine.set_remote_description, session_id, sdp, negotiation_revision
        )
        return bool(applied)

    async def add_ice(self, session_id: str, mline_index: int, candidate: str) -> None:
        await self._bridge.call(self._engine.add_ice_candidate, session_id, mline_index, candidate)

    async def close_session(self, session_id: str) -> None:
        """Drop every subscription of a session and its webrtcbin (client gone or closed the tab)."""
        for sub_id in [s for s, sess in self._sub_sessions.items() if sess == session_id]:
            ops = self._subs.get(sub_id)
            self._forget(sub_id)
            if ops is not None:
                # Pending (not yet dispatched) configs must not reach the engine after the close.
                ops.cancel_all()
        await self._bridge.call(self._engine.close_session, session_id)

    # ---- sources: one ingest per enabled camera, independent of viewers (ADR-01) ----------------------

    async def add_source(self, source_id: uuid.UUID, url: str, path: str | None = None) -> None:
        self._source_refs[source_id] = source_ref(source_id, path, url)
        await self._bridge.call(self._engine.add_source, source_id, url, path)

    async def update_source(self, source_id: uuid.UUID, url: str, path: str | None = None) -> None:
        self._source_refs[source_id] = source_ref(source_id, path, url)
        await self._bridge.call(self._engine.update_source, source_id, url, path)

    async def remove_source(self, source_id: uuid.UUID) -> None:
        await self._bridge.call(self._engine.remove_source, source_id)
        # Kept until the engine confirms: track events of this source still arrive during the removal.
        self._source_refs.pop(source_id, None)

    def _forget(self, subscription_id: str) -> None:
        self._subs.pop(subscription_id, None)
        self._sub_sessions.pop(subscription_id, None)
        self._sub_sources.pop(subscription_id, None)

    def _track_ref(self, subscription_id: str) -> str:
        source_id = self._sub_sources.get(subscription_id)
        if source_id is None:
            return "path=- url=- source=-"
        return self._source_refs.get(source_id) or source_ref(source_id, None, None)

    def _get_ops(self, subscription_id: str) -> SubscriptionOps:
        ops = self._subs.get(subscription_id)
        if ops is None:
            raise SubscriptionNotFoundError(f"subscription {subscription_id} not found")
        return ops

    # ---- background tasks ----------------------------------------------------------------------

    async def _consume_events(self) -> None:
        while True:
            event = await self._bridge.events.get()
            try:
                await self._handle_event(event)
            except Exception:
                # One bad event (e.g. a camera deleted while its source was still reporting) must not stop
                # delivery of the rest.
                log.exception("failed to handle media event %r", event)
            finally:
                self._bridge.events.task_done()

    async def _handle_event(self, event: MediaEvent) -> None:
        match event:
            case SourceStateEvent():
                await self._on_source_state(event)
            case SdpOfferEvent() | IceCandidateEvent():
                if self._signal_router is None:
                    log.warning(
                        "no signal router; dropping %s for session %s", type(event).__name__, event.session_id
                    )
                else:
                    await self._signal_router(event)
            case TrackStateEvent():
                # A track's own message (stalled, failure reason, rollback) is what an operator looks for.
                level = logging.WARNING if event.message or event.state == "FAILED" else logging.INFO
                log.log(
                    level,
                    "track %s -> %s (rev %s)%s: session=%s %s",
                    event.subscription_id,
                    event.state,
                    event.config_revision,
                    f" [{event.message}]" if event.message else "",
                    event.session_id,
                    self._track_ref(event.subscription_id),
                )
                await self._route_state(event)
            case SessionStateEvent():
                log.info("session %s -> %s", event.session_id, event.state)
                await self._route_state(event)
            case EngineErrorEvent():
                log.error("media engine error [%s] %s: %s", event.scope, event.ref, event.message)

    async def _route_state(self, event: TrackStateEvent | SessionStateEvent) -> None:
        # Unlike SDP/ICE, state is informational: without a router (tests, headless) it is only logged.
        if self._signal_router is not None and event.session_id is not None:
            await self._signal_router(event)

    async def _on_source_state(self, event: SourceStateEvent) -> None:
        prev = self._status.get(event.source_id, enabled=True)
        status = _next_status(prev, event)
        self._status.set(event.source_id, status)
        await self._hub.broadcast(
            {"type": "status", "camera_id": str(event.source_id), "payload": status.model_dump(mode="json")}
        )
        level = _LEVEL_BY_STATE[event.state]
        if event.message and level in (LogLevel.SUCCESS, LogLevel.INFO):
            level = LogLevel.WARNING
        async with self._session_factory() as session:
            await CameraLogService(session, self._hub).record(
                CameraLogIn(
                    camera_id=event.source_id,
                    state=event.state,
                    level=level,
                    message=event.message,
                    ts=datetime.fromtimestamp(event.ts, UTC),
                )
            )

    async def _watch_heartbeat(self) -> None:
        while True:
            await asyncio.sleep(self._watchdog_interval_s)
            age = self._bridge.heartbeat_age()
            state = self._bridge.state
            if state is BridgeState.RUNNING and age > self._stall_after_s:
                self._bridge.mark_stalled()
                log.error("GLib thread stalled: no heartbeat for %.1fs; rejecting media commands", age)
                await self._broadcast_media_state(BridgeState.STALLED, age)
            elif state is BridgeState.STALLED and age <= self._stall_after_s:
                # A transient stall (long GIL hold, slow but finite call) recovers on its own; a call hung
                # in native code never does and needs a process restart (doc §6).
                self._bridge.mark_running()
                log.warning("GLib thread recovered after a stall")
                await self._broadcast_media_state(BridgeState.RUNNING, age)

    async def _broadcast_media_state(self, state: BridgeState, heartbeat_age_s: float) -> None:
        await self._hub.broadcast(
            {
                "type": "media_state",
                "payload": {"state": state.value.upper(), "heartbeat_age_s": round(heartbeat_age_s, 3)},
            }
        )

    async def _publish_stats(self) -> None:
        while True:
            await asyncio.sleep(self._stats_interval_s)
            for key, value in self._bridge.read_stats().items():
                # Frame time changes every tick, so it is folded into the status here instead of being
                # sent as a `status` event: that would broadcast and log a status change once per
                # second per camera. Clients see it live in `stats`; REST status reads it from here.
                last_frame_at = value.get("last_frame_at")
                if last_frame_at is not None:
                    with contextlib.suppress(ValueError):
                        self._status.touch_frame(uuid.UUID(key), last_frame_at)
                await self._hub.broadcast({"type": "stats", "camera_id": key, "payload": value})


def _next_status(prev: CameraStatus, event: SourceStateEvent) -> CameraStatus:
    now_ms = int(event.ts * 1000)
    connected = event.state is ChannelState.CONNECTED
    if connected:
        # Uptime counts from the first CONNECTED of a run, not from every repeated CONNECTED report.
        connected_since = prev.connected_since if prev.state is ChannelState.CONNECTED else now_ms
    else:
        connected_since = None
    entering_reconnect = (
        event.state is ChannelState.RECONNECTING and prev.state is not ChannelState.RECONNECTING
    )
    return CameraStatus(
        state=event.state,
        reconnect_count=prev.reconnect_count + (1 if entering_reconnect else 0),
        connected_since=connected_since,
        last_error=event.message if event.message and not connected else prev.last_error,
        last_frame_at=prev.last_frame_at,
    )
