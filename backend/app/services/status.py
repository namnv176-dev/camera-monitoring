"""In-memory runtime status of each camera.

Until the stream layer exists, status is derived: DISABLED if the camera is disabled, otherwise
DISCONNECTED. The stream layer will later call set() here.
"""

import uuid
from typing import Any

from app.core.enums import ChannelState
from app.schemas.camera import CameraStatus


class StatusRegistry:
    def __init__(self) -> None:
        self._items: dict[uuid.UUID, CameraStatus] = {}

    def get(self, camera_id: uuid.UUID, enabled: bool) -> CameraStatus:
        stored = self._items.get(camera_id)
        if stored is not None:
            return stored
        return CameraStatus(state=ChannelState.DISCONNECTED if enabled else ChannelState.DISABLED)

    def set(self, camera_id: uuid.UUID, status: CameraStatus) -> None:
        self._items[camera_id] = status

    def touch_frame(self, camera_id: uuid.UUID, last_frame_at: int) -> None:
        """Record the last decoded frame time (epoch ms) without broadcasting a status change.

        Only updates a camera that already has a status: the stats reader works from a snapshot, so a
        camera removed (or disabled) in between must not be brought back with a stale entry.
        """
        stored = self._items.get(camera_id)
        if stored is not None and stored.last_frame_at != last_frame_at:
            self._items[camera_id] = stored.model_copy(update={"last_frame_at": last_frame_at})

    def remove(self, camera_id: uuid.UUID) -> None:
        self._items.pop(camera_id, None)

    def snapshot(self) -> dict[str, Any]:
        """{camera_id: CameraStatus} for the WS 'snapshot' message."""
        return {str(cid): s.model_dump(mode="json") for cid, s in self._items.items()}
