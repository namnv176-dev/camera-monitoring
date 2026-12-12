import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, String, Text, Uuid, func, text
from sqlalchemy.orm import Mapped, mapped_column

from app.core.enums import ChannelState
from app.core.ids import new_id
from app.db.base import Base

STATE_VALUES = ", ".join(f"'{s.value}'" for s in ChannelState)


class CameraLog(Base):
    """One structured log line sent by the stream layer, normalised and stored as-is."""

    __tablename__ = "camera_logs"
    __table_args__ = (
        CheckConstraint(f"state IN ({STATE_VALUES})", name="state_enum"),
        Index("ix_camera_logs_camera_id_created_at", "camera_id", text("created_at DESC")),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    camera_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("cameras.id", ondelete="CASCADE"), nullable=False
    )
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    # NULL for success/info logs; raw message for warning/error.
    raw_log: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
