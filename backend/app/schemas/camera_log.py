"""Camera log schemas."""

import uuid
from datetime import UTC, datetime
from enum import StrEnum
from typing import Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.core.enums import ChannelState

MAX_MESSAGE_LEN = 16 * 1024


class LogLevel(StrEnum):
    SUCCESS = "success"
    INFO = "info"
    WARNING = "warning"
    ERROR = "error"


class CameraLogIn(BaseModel):
    """Structured log sent in-process by the stream layer."""

    camera_id: uuid.UUID
    state: ChannelState
    level: LogLevel
    message: str | None = Field(default=None, max_length=MAX_MESSAGE_LEN)
    ts: datetime | None = None

    @field_validator("ts")
    @classmethod
    def _ts_utc(cls, v: datetime | None) -> datetime | None:
        if v is not None and v.tzinfo is None:
            return v.replace(tzinfo=UTC)
        return v


class CameraLogRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    camera_id: uuid.UUID
    state: ChannelState
    raw_log: str | None
    created_at: datetime


class CameraLogQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")

    camera_id: uuid.UUID | None = None
    path: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{1,64}$")
    limit: int = Field(default=50, ge=1, le=500)
    offset: int = Field(default=0, ge=0)

    @model_validator(mode="after")
    def _one_filter(self) -> Self:
        if self.camera_id is not None and self.path is not None:
            raise ValueError("provide either camera_id or path, not both")
        return self


class CameraLogPage(BaseModel):
    items: list[CameraLogRead]
    total: int
    limit: int
    offset: int
