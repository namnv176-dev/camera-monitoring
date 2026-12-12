"""Camera request/response schemas."""

import uuid
from datetime import datetime
from typing import Annotated
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator, model_validator

from app.core.enums import ChannelState, Resolution

Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
Path = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{1,64}$")]
RtspUrl = Annotated[str, StringConstraints(max_length=1024)]
Fps = Annotated[int, Field(ge=1, le=60)]


def _check_rtsp_url(value: str) -> str:
    """rtsp_url is the RTSP *server* (MediaMTX); the stream URL is rtsp_url + "/" + path (Camera.source_url).

    The stream name lives only in `path`, so a path inside rtsp_url is rejected rather than joined: with
    both, the same camera could be addressed two ways (rtsp://h/door + path "door" -> /door/door), and a
    stale URL path silently pointed the ingest at the wrong stream. Query and fragment are rejected for the
    same reason: appending the path after them would put it in the wrong URL component.
    """
    parts = urlsplit(value.strip())
    if parts.scheme not in ("rtsp", "rtsps") or not parts.hostname:
        raise ValueError("rtsp_url must start with rtsp:// or rtsps:// and include a host")
    if parts.path.strip("/") or parts.query or parts.fragment:
        raise ValueError(
            "rtsp_url must be the server only, e.g. rtsp://host:8554; the stream name goes in path"
        )
    # Stored without a trailing "/" so source_url never gets "//" and equal servers compare equal.
    return f"{parts.scheme}://{parts.netloc}"


class CameraCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Name
    path: Path
    rtsp_url: RtspUrl
    fps: Fps
    resolution: Resolution = Resolution.R720P
    enabled: bool = True

    @field_validator("rtsp_url")
    @classmethod
    def _rtsp(cls, v: str) -> str:
        return _check_rtsp_url(v)


class CameraUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Name | None = None
    path: Path | None = None
    rtsp_url: RtspUrl | None = None
    fps: Fps | None = None
    resolution: Resolution | None = None
    enabled: bool | None = None

    @model_validator(mode="after")
    def _no_explicit_null(self) -> "CameraUpdate":
        for field in self.model_fields_set:
            if getattr(self, field) is None:
                raise ValueError(f"{field} must not be null")
        return self

    @field_validator("rtsp_url")
    @classmethod
    def _rtsp(cls, v: str | None) -> str | None:
        return None if v is None else _check_rtsp_url(v)


class CameraRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    path: str
    rtsp_url: str
    # Derived, read-only: the URL the engine actually ingests. Returned so clients display and search the
    # real stream address instead of re-implementing the join.
    source_url: str
    fps: int
    resolution: Resolution
    enabled: bool
    created_at: datetime
    updated_at: datetime


class CameraStatus(BaseModel):
    state: ChannelState
    reconnect_count: int = 0
    connected_since: int | None = None  # epoch ms
    last_error: str | None = None
    last_frame_at: int | None = None  # epoch ms
