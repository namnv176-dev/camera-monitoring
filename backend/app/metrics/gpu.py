"""GPU utilisation providers, chosen once at startup: NVML -> Intel RC6 -> AMD sysfs -> none."""

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

log = logging.getLogger(__name__)

DRM_ROOT = Path("/sys/class/drm")


@dataclass(frozen=True)
class GpuSample:
    gpu: float  # percent
    gpu_mem: float | None = None  # percent


class GpuProvider(Protocol):
    def sample(self) -> GpuSample | None: ...

    def close(self) -> None: ...


def _clamp(value: float) -> float:
    return max(0.0, min(100.0, value))


class NvmlProvider:
    def __init__(self) -> None:
        import pynvml

        self._nvml = pynvml
        pynvml.nvmlInit()
        try:
            if pynvml.nvmlDeviceGetCount() < 1:
                raise RuntimeError("no NVML devices")
            self._handle = pynvml.nvmlDeviceGetHandleByIndex(0)
        except Exception:
            pynvml.nvmlShutdown()
            raise

    def sample(self) -> GpuSample | None:
        try:
            util = self._nvml.nvmlDeviceGetUtilizationRates(self._handle)
            mem = self._nvml.nvmlDeviceGetMemoryInfo(self._handle)
            mem_pct = 100.0 * mem.used / mem.total if mem.total else None
            return GpuSample(_clamp(float(util.gpu)), mem_pct)
        except Exception:
            return None

    def close(self) -> None:
        try:
            self._nvml.nvmlShutdown()
        except Exception:
            log.debug("nvmlShutdown failed", exc_info=True)


class IntelRc6Provider:
    """Busy% derived from the RC6 (render sleep) residency counter."""

    def __init__(self, path: Path, clock: Callable[[], float] = time.monotonic) -> None:
        self._path = path
        self._clock = clock
        self._prev: tuple[float, float] | None = None  # (rc6_ms, wall_ms)

    def _read_ms(self) -> float:
        return float(self._path.read_text().strip())

    def sample(self) -> GpuSample | None:
        try:
            rc6 = self._read_ms()
        except (OSError, ValueError):
            return None
        wall = self._clock() * 1000.0
        prev, self._prev = self._prev, (rc6, wall)
        if prev is None:
            return None
        d_wall = wall - prev[1]
        if d_wall <= 0:
            return None
        busy = 100.0 * (1.0 - (rc6 - prev[0]) / d_wall)
        return GpuSample(_clamp(busy), None)

    def close(self) -> None:
        pass


class AmdSysfsProvider:
    def __init__(self, device_dir: Path) -> None:
        self._dir = device_dir

    def _read_int(self, name: str) -> int:
        return int((self._dir / name).read_text().strip())

    def sample(self) -> GpuSample | None:
        try:
            busy = float(self._read_int("gpu_busy_percent"))
        except (OSError, ValueError):
            return None
        mem_pct: float | None = None
        try:
            total = self._read_int("mem_info_vram_total")
            if total > 0:
                mem_pct = _clamp(100.0 * self._read_int("mem_info_vram_used") / total)
        except (OSError, ValueError):
            mem_pct = None
        return GpuSample(_clamp(busy), mem_pct)

    def close(self) -> None:
        pass


def detect_gpu_provider(sysfs_root: Path = DRM_ROOT) -> GpuProvider | None:
    try:
        return NvmlProvider()
    except Exception as exc:  # NVML missing, no driver, no device...
        log.debug("NVML unavailable: %r", exc)

    rc6 = next(iter(sorted(sysfs_root.glob("card[0-9]*/gt/gt0/rc6_residency_ms"))), None)
    if rc6 is not None:
        return IntelRc6Provider(rc6)

    amd = next(iter(sorted(sysfs_root.glob("card[0-9]*/device/gpu_busy_percent"))), None)
    if amd is not None:
        return AmdSysfsProvider(amd.parent)
    return None
