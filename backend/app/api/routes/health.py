from typing import Annotated

from fastapi import APIRouter, Depends

from app.api.deps import get_health_service
from app.services.health import HealthService

router = APIRouter(tags=["health"])


@router.get("/health")
async def health(svc: Annotated[HealthService, Depends(get_health_service)]) -> dict[str, str]:
    return await svc.check()
