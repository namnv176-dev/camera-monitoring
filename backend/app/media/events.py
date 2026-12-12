"""Plain data that crosses the asyncio <-> GLib boundary.

Only ids and primitive values, never Gst.* objects (doc §2, §7): this is what lets the asyncio side stay
ignorant of half-built bins, and what keeps the contract serializable for a future out-of-process engine.
Frozen so an event cannot be mutated by one thread while another reads it.
"""

import time
import uuid
from dataclasses import dataclass, field

from app.core.enums import ChannelState


@dataclass(frozen=True, slots=True)
class TrackConfig:
    """Requested parameters of one track (stream doc §4.3); normalization happens before the engine."""

    width: int
    height: int
    fps: int
    bitrate_kbps: int
    codec: str = "H264"
    # Ceiling from the camera's own config (0 = none). Kept apart from the request instead of clamping
    # width/height before the engine: only the policy knows the source aspect, so only it can fit a
    # "source size" (0x0) request into the box without distorting it. Effective configs carry 0 here.
    max_width: int = 0
    max_height: int = 0
    max_fps: int = 0

    def output_fields(self) -> dict[str, int | str]:
        """The parameters a client sees: the ceiling is a server-side input, not part of the wire format."""
        return {
            "width": self.width,
            "height": self.height,
            "fps": self.fps,
            "bitrate_kbps": self.bitrate_kbps,
            "codec": self.codec,
        }


@dataclass(frozen=True, slots=True)
class SourceStateEvent:
    """A camera source changed state.

    `state` reuses ChannelState so the consumer can write camera_logs directly (the table has a CHECK
    constraint on exactly these values). `message` is the reason for warnings/errors, None otherwise.
    """

    source_id: uuid.UUID
    state: ChannelState
    message: str | None = None
    ts: float = field(default_factory=time.time)  # epoch seconds, taken where the change was observed


TRACK_STATES = ("ATTACHING", "NEGOTIATING", "ACTIVE", "RECONFIGURING", "FAILED", "CLOSED")


@dataclass(frozen=True, slots=True)
class TrackStateEvent:
    """A track changed state (stream doc §6.4).

    `state` is one of TRACK_STATES. ACTIVE is re-posted with message="stalled" when the encoder stops
    producing frames and again with message=None when it recovers: that is the separate media state of
    §6.4 (an answered SDP is not the same as video on screen). `effective` carries the config that is
    actually applied after policy clamping, so the client can show it.
    """

    subscription_id: str
    state: str
    config_revision: int | None = None
    message: str | None = None
    ts: float = field(default_factory=time.time)
    session_id: str | None = None
    effective: TrackConfig | None = None


SESSION_STATES = ("NEW", "NEGOTIATING", "CONNECTED", "DISCONNECTED", "FAILED", "CLOSED")


@dataclass(frozen=True, slots=True)
class SessionStateEvent:
    """Peer connection state of one session, from webrtcbin's connection-state (stream doc §6.4)."""

    session_id: str
    state: str
    message: str | None = None
    ts: float = field(default_factory=time.time)


@dataclass(frozen=True, slots=True)
class SdpOfferEvent:
    session_id: str
    sdp: str
    # subscription_id -> mid; read from the transceivers after set-local-description, never assumed.
    mid_mapping: dict[str, str]
    negotiation_revision: int


@dataclass(frozen=True, slots=True)
class IceCandidateEvent:
    session_id: str
    mline_index: int
    candidate: str


@dataclass(frozen=True, slots=True)
class EngineErrorEvent:
    """An exception escaped a GLib/streaming-thread callback; the loop kept running (doc §3.2 rule 2)."""

    scope: str
    message: str
    ref: str | None = None  # id of the affected source/session/subscription, when known
    ts: float = field(default_factory=time.time)


MediaEvent = (
    SourceStateEvent
    | TrackStateEvent
    | SessionStateEvent
    | SdpOfferEvent
    | IceCandidateEvent
    | EngineErrorEvent
)
