import uuid

from sqlalchemy import Boolean, CheckConstraint, SmallInteger, String, Uuid, text
from sqlalchemy.orm import Mapped, mapped_column

from app.core.enums import Resolution
from app.core.ids import new_id
from app.db.base import Base, TimestampMixin

RESOLUTION_VALUES = ", ".join(f"'{r.value}'" for r in Resolution)


class Camera(TimestampMixin, Base):
    __tablename__ = "cameras"
    __table_args__ = (
        CheckConstraint("fps BETWEEN 1 AND 60", name="fps_range"),
        CheckConstraint(f"resolution IN ({RESOLUTION_VALUES})", name="resolution_enum"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    path: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    rtsp_url: Mapped[str] = mapped_column(String(1024), nullable=False)
    fps: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    resolution: Mapped[str] = mapped_column(
        String(16), nullable=False, default=Resolution.R720P.value, server_default=Resolution.R720P.value
    )
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=text("true"))

    @property
    def source_url(self) -> str:
        # Computed instead of stored: a stored copy could drift from path/rtsp_url on a partial update.
        # rtsp_url is normalized without a trailing "/" by the schema; rstrip still guards rows written
        # before that rule (or straight into the DB).
        return f"{self.rtsp_url.rstrip('/')}/{self.path}"
