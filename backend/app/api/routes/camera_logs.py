"""Camera log routes (read-only; logs are written in-process by the stream layer)."""

from typing import Annotated

from fastapi import APIRouter, Depends, Query

from app.api.deps import get_camera_log_service
from app.schemas.camera_log import CameraLogPage, CameraLogQuery
from app.services.camera_logs import CameraLogService

router = APIRouter(prefix="/cameras/logs", tags=["camera-logs"])


@router.get("", response_model=CameraLogPage)
async def list_camera_logs(
    query: Annotated[CameraLogQuery, Query()],
    service: Annotated[CameraLogService, Depends(get_camera_log_service)],
) -> CameraLogPage:
    return await service.list(query)
