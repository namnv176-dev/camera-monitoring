"""WebRTC signaling for the single peer connection of each `/ws` client (stream doc §1, §5, §6.1).

One `/ws` connection = one client = one WebRTC session = one webrtcbin <-> one RTCPeerConnection, which
carries every camera the client watches as its own track/m-line. The session therefore lives exactly as
long as the socket that delivers its offers: the server mints `session_id` when `/ws` opens and closes
the session (all its tracks) when the socket goes away. Tracks are added, reconfigured and removed over
REST `/api/stream/{camera_id}` (app.services.streams), which needs this `session_id`; offers, ICE and
track/session state come back here, multiplexed with status/metrics by `type` (architecture.md, WS
protocol).

Server -> client (every message carries `session_id`):
- `session`       sent right after `snapshot`; the id to pass to `/api/stream/{camera_id}`;
- `signal`        `{sdp: {type: "offer", sdp}, negotiation_revision, mid_mapping}` or
                  `{ice: {candidate, sdpMid, sdpMLineIndex}}`;
- `track_state`   `{subscription_id, state, config_revision, message, effective}`, plus `camera_id`;
- `session_state` `{state, message}`;
- `error`         `{message}` for a client message that could not be handled.

Client -> server: `signal` with `{sdp: {type: "answer", sdp}, negotiation_revision?}` or
`{ice: {candidate, sdpMid, sdpMLineIndex} | null}`.
"""

import asyncio
import contextlib
import json
import logging
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from fastapi import WebSocket
from fastapi.encoders import jsonable_encoder
from pydantic import ValidationError

from app.media.errors import MediaError, MediaUnavailableError
from app.media.events import IceCandidateEvent, SdpOfferEvent, SessionStateEvent, TrackConfig, TrackStateEvent
from app.schemas.stream import ClientSignal

if TYPE_CHECKING:
    # Type-only: app.media.service pulls in the GLib bridge, which needs PyGObject (Docker image only).
    from app.media.service import MediaService

log = logging.getLogger(__name__)

SessionEvent = SdpOfferEvent | IceCandidateEvent | SessionStateEvent | TrackStateEvent

SEND_TIMEOUT_S = 2.0
# A session produces one offer per track change, ~10 ICE candidates and a few state changes per track;
# a backlog this deep means the client stopped reading, not a burst.
OUTBOX_SIZE = 512
MAX_MESSAGE_BYTES = 128 * 1024
CLOSE_POLICY = 1008

# Message types of the per-tile design that predates this one; answered with a pointer, not silence.
LEGACY_STREAM_TYPES = {"watch", "unwatch", "set_fps"}

# What a media command may raise that is the media layer's state, not a bug in this module.
COMMAND_ERRORS = (MediaError, TimeoutError)


@dataclass
class TrackEntry:
    """One camera watched in a session. `subscription_id` is None while its subscribe is in flight."""

    subscription_id: str | None
    requested: TrackConfig


class SignalingSession:
    """The session owned by one `/ws` connection.

    Sends go through a bounded queue drained by a writer task, not straight to the socket: the router is
    called from MediaService's single event consumer, which also writes camera_logs and status, so one
    slow browser must never stall media events for everybody else. SDP and ICE cannot be dropped without
    breaking the peer connection, so overflow closes the socket; the client reconnects and starts a new
    session, which is the same recovery as any WS drop.
    """

    def __init__(self, ws: WebSocket, session_id: str) -> None:
        self.ws = ws
        self.session_id = session_id
        # The frontend's answer may omit the revision; the last offer shown on this socket is the one
        # being answered (a session has exactly one socket).
        self.last_offer_revision = 0
        self.tracks: dict[uuid.UUID, TrackEntry] = {}
        self.closed = False
        self.overflowed = False
        self._outbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue(OUTBOX_SIZE)
        self._writer: asyncio.Task[None] | None = None
        self._abort: asyncio.Task[None] | None = None

    def start(self) -> None:
        self._writer = asyncio.create_task(self._write(), name=f"signaling-writer-{self.session_id}")

    def camera_of(self, subscription_id: str) -> uuid.UUID | None:
        for camera_id, entry in self.tracks.items():
            if entry.subscription_id == subscription_id:
                return camera_id
        return None

    def send(self, msg_type: str, payload: dict[str, Any] | None = None, **envelope: Any) -> None:
        if self.closed or self.overflowed:
            return
        msg: dict[str, Any] = {"type": msg_type, "session_id": self.session_id, **envelope}
        if payload is not None:
            msg["payload"] = payload
        try:
            self._outbox.put_nowait(jsonable_encoder(msg))
        except asyncio.QueueFull:
            log.warning("session %s: client stopped reading signaling, closing its socket", self.session_id)
            self.overflowed = True
            if self._writer is not None:
                self._writer.cancel()
            self._abort = asyncio.create_task(self._close_socket())

    def deliver(self, event: SessionEvent) -> None:
        match event:
            case SdpOfferEvent():
                self.last_offer_revision = event.negotiation_revision
                self.send(
                    "signal",
                    {
                        "sdp": {"type": "offer", "sdp": event.sdp},
                        "negotiation_revision": event.negotiation_revision,
                        "mid_mapping": event.mid_mapping,
                    },
                )
            case IceCandidateEvent():
                # sdpMid is left null: webrtcbin reports only the m-line index, and the browser accepts
                # either one. With max-bundle every candidate belongs to the single bundled transport.
                ice = {"candidate": event.candidate, "sdpMid": None, "sdpMLineIndex": event.mline_index}
                self.send("signal", {"ice": ice})
            case TrackStateEvent():
                camera_id = self.camera_of(event.subscription_id)
                self.send(
                    "track_state",
                    {
                        "subscription_id": event.subscription_id,
                        "state": event.state,
                        "config_revision": event.config_revision,
                        "message": event.message,
                        "effective": event.effective.output_fields() if event.effective else None,
                    },
                    camera_id=str(camera_id) if camera_id else None,
                )
            case SessionStateEvent():
                self.send("session_state", {"state": event.state, "message": event.message})

    async def _write(self) -> None:
        while True:
            msg = await self._outbox.get()
            await asyncio.wait_for(self.ws.send_json(msg), SEND_TIMEOUT_S)

    async def _close_socket(self) -> None:
        with contextlib.suppress(Exception):  # the socket may already be gone
            await self.ws.close(CLOSE_POLICY)

    async def stop(self) -> None:
        """Stop sending. The socket itself belongs to the `/ws` handler and the Hub."""
        self.closed = True
        for task in (self._writer, self._abort):
            if task is not None and not task.done():
                task.cancel()
            if task is not None:
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task


class SignalingRegistry:
    """session_id -> SignalingSession. Its `route` is MediaService's `signal_router`."""

    def __init__(self) -> None:
        self._sessions: dict[str, SignalingSession] = {}

    @property
    def count(self) -> int:
        return len(self._sessions)

    def open(self, ws: WebSocket) -> SignalingSession:
        # uuid4, not the app's time-ordered uuid7: knowing a session_id is what lets a REST call add or
        # remove its tracks, so it must not be guessable from the time the socket was opened.
        session = SignalingSession(ws, str(uuid.uuid4()))
        self._sessions[session.session_id] = session
        session.start()
        session.send("session")
        return session

    def get(self, session_id: str) -> SignalingSession | None:
        return self._sessions.get(session_id)

    def tracks_of(self, camera_id: uuid.UUID) -> list[TrackEntry]:
        """Every built track of one camera, across all open sessions (for camera-wide config changes).

        A list, not a generator: callers await between items, and a session may close meanwhile.
        Entries still being subscribed are skipped: their subscribe read the ceiling when it started. A
        camera edit inside that sub-second window reaches the track at its next PATCH; accepted rather
        than queueing config changes behind in-flight subscribes.
        """
        return [
            entry
            for session in self._sessions.values()
            if not session.closed
            for cid, entry in session.tracks.items()
            if cid == camera_id and entry.subscription_id is not None
        ]

    async def close(self, session: SignalingSession, media: "MediaService | None") -> None:
        """The socket is gone: drop the session and every track of its peer connection."""
        if self._sessions.get(session.session_id) is session:
            del self._sessions[session.session_id]
        await session.stop()
        if media is None:
            return
        try:
            await media.close_session(session.session_id)
        except MediaUnavailableError:
            pass  # shutting down: the engine teardown releases every session anyway
        except Exception:
            log.exception("closing media session %s failed", session.session_id)

    async def route(self, event: SessionEvent) -> None:
        # Never awaits the socket (see SignalingSession), so the media event consumer is not held up.
        if event.session_id is None:
            return
        session = self._sessions.get(event.session_id)
        if session is None:
            # Normal after a disconnect: teardown still reports the session's final states.
            log.debug("no signaling session %s; dropping %s", event.session_id, type(event).__name__)
            return
        session.deliver(event)

    async def close_all(self) -> None:
        """Shutdown: stop every writer. The Hub closes the sockets; the engine teardown the sessions."""
        for session in list(self._sessions.values()):
            await session.stop()
        self._sessions.clear()


async def handle_client_message(raw: str, session: SignalingSession, media: "MediaService | None") -> None:
    """Handle one client message on `/ws`. Problems are reported as `error`; the socket stays open,
    because it is also the client's status/metrics channel."""
    if len(raw) > MAX_MESSAGE_BYTES:
        session.send("error", {"message": "message too large"})
        return
    try:
        msg = json.loads(raw)
    except ValueError:
        session.send("error", {"message": "invalid JSON"})
        return
    if not isinstance(msg, dict):
        session.send("error", {"message": "message must be a JSON object"})
        return

    msg_type = msg.get("type")
    if msg_type in LEGACY_STREAM_TYPES:
        session.send(
            "error",
            {"message": f"'{msg_type}' is not a WS message; use POST/PATCH/DELETE /api/stream/{{camera_id}}"},
        )
        return
    if msg_type != "signal":
        session.send("error", {"message": "unknown message type"})
        return

    try:
        signal = ClientSignal.model_validate(msg)
    except ValidationError as exc:
        session.send("error", {"message": _validation_message(exc)})
        return
    if signal.session_id is not None and signal.session_id != session.session_id:
        session.send("error", {"message": f"session {signal.session_id} is not this connection's session"})
        return
    if media is None:
        session.send("error", {"message": "media layer is disabled"})
        return
    try:
        await _apply_signal(signal, session, media)
    except COMMAND_ERRORS as exc:
        # str(TimeoutError()) is empty.
        message = str(exc) or "media engine did not respond in time"
        # The error frame only reaches the browser; without this the server keeps no trace of the refusal.
        log.warning("session %s: signal rejected (%s): %s", session.session_id, type(exc).__name__, message)
        session.send("error", {"message": message})


async def _apply_signal(signal: ClientSignal, session: SignalingSession, media: "MediaService") -> None:
    payload = signal.payload
    if payload.sdp is not None:
        revision = payload.negotiation_revision or session.last_offer_revision
        if revision == 0:
            session.send("error", {"message": "no offer has been sent yet"})
            return
        # A False result is a stale answer (a newer offer is already on its way); the engine logs it and
        # the client answers the next offer, so nothing is reported back.
        await media.apply_answer(session.session_id, payload.sdp.sdp, revision)
    if payload.ice is not None and payload.ice.candidate:
        # A null/empty candidate is the browser's end-of-candidates. It is not forwarded: whether
        # webrtcbin accepts an empty candidate differs across versions, and connectivity checks carry on
        # with the pairs already known.
        # A missing index falls back to 0: with max-bundle all m-lines share the first transport.
        await media.add_ice(session.session_id, payload.ice.sdpMLineIndex or 0, payload.ice.candidate)


def _validation_message(exc: ValidationError) -> str:
    first = exc.errors()[0]
    where = ".".join(str(p) for p in first["loc"]) or "message"
    return f"invalid message: {where}: {first['msg']}"
