"""Import every model so Base.metadata is complete (used by Alembic and tests)."""

from app.models.camera import Camera
from app.models.camera_log import CameraLog

__all__ = ["Camera", "CameraLog"]
