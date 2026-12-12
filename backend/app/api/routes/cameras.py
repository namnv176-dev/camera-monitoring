"""Camera routes: thin HTTP layer, all logic lives in CameraService."""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Response, status

from app.api.deps import get_camera_service
from app.schemas.camera import CameraCreate, CameraRead, CameraStatus, CameraUpdate
from app.services.cameras import CameraService

router = APIRouter(prefix="/cameras", tags=["cameras"])

CameraServiceDep = Annotated[CameraService, Depends(get_camera_service)]


@router.get("", response_model=list[CameraRead])
async def list_cameras(service: CameraServiceDep, enabled: Annotated[bool | None, Query()] = None):
    return await service.list(enabled)


@router.post("", response_model=CameraRead, status_code=status.HTTP_201_CREATED)
async def create_camera(data: CameraCreate, service: CameraServiceDep):
    return await service.create(data)


@router.get("/{camera_id}", response_model=CameraRead)
async def get_camera(camera_id: uuid.UUID, service: CameraServiceDep):
    return await service.get(camera_id)


@router.patch("/{camera_id}", response_model=CameraRead)
async def update_camera(camera_id: uuid.UUID, data: CameraUpdate, service: CameraServiceDep):
    return await service.update(camera_id, data)


@router.delete("/{camera_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_camera(camera_id: uuid.UUID, service: CameraServiceDep) -> Response:
    await service.delete(camera_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/{camera_id}/status", response_model=CameraStatus)
async def get_camera_status(camera_id: uuid.UUID, service: CameraServiceDep):
    return await service.get_status(camera_id)
