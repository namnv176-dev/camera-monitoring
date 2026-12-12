"""Metrics routes."""

from fastapi import APIRouter, Depends

from app.api.deps import get_metrics_collector
from app.metrics.collector import MetricsCollector
from app.schemas.metrics import SystemMetrics

router = APIRouter(prefix="/metrics", tags=["metrics"])


@router.get("", response_model=SystemMetrics)
async def get_metrics(
    collector: MetricsCollector = Depends(get_metrics_collector),
) -> SystemMetrics:
    return await collector.current()
