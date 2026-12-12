"""Schemas for system metrics (mirrors frontend `SystemMetrics`)."""

from typing import Any

from pydantic import BaseModel, Field


class SystemMetrics(BaseModel):
    cpu: float  # percent
    mem: float  # percent
    mem_used_mb: int
    mem_total_mb: int
    gpu: float | None = None  # percent; None = no GPU (UI shows N/A)
    gpu_mem: float | None = None  # percent
    per_worker: dict[str, dict[str, Any]] = Field(default_factory=dict)
    ts: int  # epoch milliseconds
