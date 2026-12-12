"""Streaming schemas.

- REST `/api/stream/{camera_id}`: add, reconfigure and remove one camera's track in a client's session.
- WS `/ws` `signal` messages: the SDP answer and ICE candidates of that session's single peer connection.
"""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

# Generous for an answer (a browser answer for 36 bundled m-lines is ~20 KB) but bounds what is parsed
# and handed to the GLib thread.
MAX_SDP_CHARS = 64 * 1024

SessionId = Annotated[str, Field(min_length=1, max_length=64)]
# 0 = "let the policy decide": source size for width/height, the preset table for bitrate. The bounds
# only reject nonsense; TrackConfigPolicy clamps to the source and the negotiated H.264 level.
Width = Annotated[int, Field(ge=0, le=7680)]
Height = Annotated[int, Field(ge=0, le=4320)]
TrackFps = Annotated[int, Field(ge=1, le=60)]
Bitrate = Annotated[int, Field(ge=0, le=50_000)]


# ---- REST ------------------------------------------------------------------------------------------


class StreamSubscribe(BaseModel):
    model_config = ConfigDict(extra="forbid")

    session_id: SessionId
    width: Width = 0
    height: Height = 0
    fps: TrackFps = 15
    bitrate_kbps: Bitrate = 0


class StreamUpdate(BaseModel):
    """Partial: omitted fields keep the track's last requested value."""

    model_config = ConfigDict(extra="forbid")

    session_id: SessionId
    width: Width | None = None
    height: Height | None = None
    fps: TrackFps | None = None
    bitrate_kbps: Bitrate | None = None


class TrackConfigRead(BaseModel):
    width: int
    height: int
    fps: int
    bitrate_kbps: int
    codec: str


class StreamTrackRead(BaseModel):
    camera_id: str
    session_id: str
    subscription_id: str
    # What the policy actually applied (clamped to the source and the encode budget).
    effective_config: TrackConfigRead | None


class StreamUpdateRead(BaseModel):
    # "applied", or "superseded" when a newer request for the same track replaced this one before it
    # reached the engine (latest-wins coalescing, app.media.ops).
    status: str
    config_revision: int
    effective_config: TrackConfigRead | None


# ---- WS /ws signal ---------------------------------------------------------------------------------


class _Lenient(BaseModel):
    # The frontend repeats camera_id in its envelope; signaling is per session, not per camera.
    model_config = ConfigDict(extra="ignore")


class SdpAnswer(_Lenient):
    type: Literal["answer"]
    sdp: str = Field(min_length=1, max_length=MAX_SDP_CHARS)


class IceCandidate(_Lenient):
    """RTCIceCandidateInit as produced by `RTCIceCandidate.toJSON()`; camelCase is the browser's."""

    candidate: str = Field(max_length=1024)
    sdpMid: str | None = None  # noqa: N815
    sdpMLineIndex: int | None = Field(default=None, ge=0, le=255)  # noqa: N815


class SignalPayload(_Lenient):
    sdp: SdpAnswer | None = None
    # null is meaningful (end-of-candidates), so presence is checked with model_fields_set.
    ice: IceCandidate | None = None
    # Optional; when sent, an answer to an older offer is detected exactly instead of assumed current.
    negotiation_revision: int | None = Field(default=None, ge=1)

    @model_validator(mode="after")
    def _needs_sdp_or_ice(self) -> "SignalPayload":
        if self.sdp is None and "ice" not in self.model_fields_set:
            raise ValueError("payload needs 'sdp' or 'ice'")
        return self


class ClientSignal(_Lenient):
    type: Literal["signal"]
    # Optional for robustness, but checked when present: after a WS reconnect a late answer for the
    # previous session must not be applied to the new one.
    session_id: str | None = None
    payload: SignalPayload
