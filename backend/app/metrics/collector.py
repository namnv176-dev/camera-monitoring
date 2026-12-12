"""Background system metrics sampler (CPU/RAM/GPU) broadcasting over the WebSocket hub."""

import asyncio
import contextlib
import logging
import time

import psutil

from app.core.config import Settings
from app.metrics.gpu import GpuProvider, detect_gpu_provider
from app.realtime.hub import Hub
from app.schemas.metrics import SystemMetrics

log = logging.getLogger(__name__)

_MB = 1024 * 1024


class MetricsCollector:
    def __init__(
        self,
        settings: Settings,
        hub: Hub,
        *,
        gpu_provider: GpuProvider | None = None,
        detect_gpu: bool = True,
    ) -> None:
        self.settings = settings
        self.hub = hub
        self._provider = gpu_provider
        self._detect_gpu = detect_gpu and gpu_provider is None
        self._latest: SystemMetrics | None = None
        self._task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        if self._task is not None:
            return
        if self._detect_gpu:
            self._provider = await asyncio.to_thread(detect_gpu_provider)
            log.info("GPU provider: %s", type(self._provider).__name__ if self._provider else "none")
        psutil.cpu_percent(interval=None)  # prime; later calls are non-blocking deltas
        self._task = asyncio.create_task(self._run(), name="metrics-collector")

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        provider, self._provider = self._provider, None
        if provider is not None:
            await asyncio.to_thread(provider.close)

    def latest(self) -> SystemMetrics | None:
        return self._latest

    async def current(self) -> SystemMetrics:
        return self._latest or await self._sample()

    async def tick(self) -> SystemMetrics:
        metrics = await self._sample()
        self._latest = metrics
        await self.hub.broadcast({"type": "metrics", "payload": metrics.model_dump()})
        return metrics

    async def _sample(self) -> SystemMetrics:
        cpu = psutil.cpu_percent(interval=None)
        vm = psutil.virtual_memory()
        gpu = gpu_mem = None
        if self._provider is not None:
            sample = await asyncio.to_thread(self._provider.sample)
            if sample is not None:
                gpu, gpu_mem = sample.gpu, sample.gpu_mem
        return SystemMetrics(
            cpu=cpu,
            mem=vm.percent,
            mem_used_mb=int(vm.used // _MB),
            mem_total_mb=int(vm.total // _MB),
            gpu=gpu,
            gpu_mem=gpu_mem,
            ts=int(time.time() * 1000),
        )

    async def _run(self) -> None:
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("metrics tick failed")
            await asyncio.sleep(self.settings.metrics_interval_s)
