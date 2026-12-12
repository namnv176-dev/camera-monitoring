import asyncio
from pathlib import Path

import pytest
from fastapi import FastAPI
from httpx import AsyncClient

from app.core.config import get_settings
from app.metrics import gpu as gpu_mod
from app.metrics.collector import MetricsCollector
from app.metrics.gpu import (
    AmdSysfsProvider,
    GpuSample,
    IntelRc6Provider,
    detect_gpu_provider,
)
from app.realtime.hub import Hub
from tests.conftest import FakeWebSocket


class Clock:
    def __init__(self) -> None:
        self.t = 100.0

    def __call__(self) -> float:
        return self.t


def _rc6_file(tmp_path: Path, value: int) -> Path:
    d = tmp_path / "card0" / "gt" / "gt0"
    d.mkdir(parents=True, exist_ok=True)
    f = d / "rc6_residency_ms"
    f.write_text(f"{value}\n")
    return f


def _amd_dir(tmp_path: Path, busy: int = 42, with_mem: bool = True) -> Path:
    d = tmp_path / "card0" / "device"
    d.mkdir(parents=True, exist_ok=True)
    (d / "gpu_busy_percent").write_text(f"{busy}\n")
    if with_mem:
        (d / "mem_info_vram_used").write_text("250\n")
        (d / "mem_info_vram_total").write_text("1000\n")
    return d


@pytest.fixture
def no_nvml(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom() -> None:
        raise RuntimeError("no nvml")

    monkeypatch.setattr(gpu_mod, "NvmlProvider", boom)


def test_intel_busy_percent(tmp_path: Path) -> None:
    f = _rc6_file(tmp_path, 0)
    clock = Clock()
    p = IntelRc6Provider(f, clock)
    assert p.sample() is None  # first sample only primes
    f.write_text("250\n")
    clock.t += 1.0
    s = p.sample()
    assert s is not None
    assert s.gpu == pytest.approx(75.0)
    assert s.gpu_mem is None


def test_intel_clamps(tmp_path: Path) -> None:
    f = _rc6_file(tmp_path, 0)
    clock = Clock()
    p = IntelRc6Provider(f, clock)
    p.sample()
    f.write_text("5000\n")
    clock.t += 1.0
    assert p.sample() == GpuSample(0.0, None)


def test_intel_unreadable(tmp_path: Path) -> None:
    f = _rc6_file(tmp_path, 0)
    p = IntelRc6Provider(f, Clock())
    f.unlink()
    assert p.sample() is None
    f.write_text("garbage")
    assert p.sample() is None


def test_amd_provider(tmp_path: Path) -> None:
    p = AmdSysfsProvider(_amd_dir(tmp_path))
    assert p.sample() == GpuSample(42.0, 25.0)


def test_amd_without_mem_and_unreadable(tmp_path: Path) -> None:
    d = _amd_dir(tmp_path, with_mem=False)
    p = AmdSysfsProvider(d)
    assert p.sample() == GpuSample(42.0, None)
    (d / "gpu_busy_percent").unlink()
    assert p.sample() is None


def test_detect_none(tmp_path: Path, no_nvml: None) -> None:
    assert detect_gpu_provider(tmp_path) is None


def test_detect_intel_then_amd(tmp_path: Path, no_nvml: None) -> None:
    _rc6_file(tmp_path, 0)
    _amd_dir(tmp_path)
    assert isinstance(detect_gpu_provider(tmp_path), IntelRc6Provider)


def test_detect_amd(tmp_path: Path, no_nvml: None) -> None:
    _amd_dir(tmp_path)
    assert isinstance(detect_gpu_provider(tmp_path), AmdSysfsProvider)


async def test_collector_without_gpu() -> None:
    c = MetricsCollector(get_settings(), Hub(), detect_gpu=False)
    assert c.latest() is None
    m = await c.tick()
    assert m.gpu is None and m.gpu_mem is None
    assert c.latest() is m


async def test_current_does_not_broadcast() -> None:
    hub = Hub()
    fake = FakeWebSocket()
    hub._clients.add(fake)  # noqa: SLF001
    c = MetricsCollector(get_settings(), hub, detect_gpu=False)
    await c.current()
    assert fake.messages == []
    assert c.latest() is None


async def test_stop_without_start() -> None:
    c = MetricsCollector(get_settings(), Hub(), detect_gpu=False)
    await c.stop()


async def test_get_metrics(client: AsyncClient) -> None:
    r = await client.get("/api/metrics")
    assert r.status_code == 200
    body = r.json()
    assert 0 <= body["cpu"] <= 100
    assert 0 <= body["mem"] <= 100
    assert body["mem_total_mb"] >= body["mem_used_mb"] > 0
    assert "gpu" in body and "gpu_mem" in body
    assert body["per_worker"] == {}
    assert body["ts"] > 0


async def test_tick_broadcasts(app: FastAPI, ws_messages: FakeWebSocket) -> None:
    m = await app.state.metrics_collector.tick()
    msgs = ws_messages.of_type("metrics")
    assert msgs
    assert msgs[-1]["payload"]["ts"] == m.ts


async def test_loop_survives_failing_tick() -> None:
    class Flaky:
        def __init__(self) -> None:
            self.calls = 0

        def sample(self) -> GpuSample | None:
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("boom")
            return GpuSample(10.0, 20.0)

        def close(self) -> None:
            pass

    settings = get_settings().model_copy(update={"metrics_interval_s": 0.01})
    provider = Flaky()
    c = MetricsCollector(settings, Hub(), gpu_provider=provider)
    await c.start()
    for _ in range(100):
        if c.latest() is not None:
            break
        await asyncio.sleep(0.01)
    await c.stop()
    assert provider.calls >= 2
    latest = c.latest()
    assert latest is not None and latest.gpu == 10.0 and latest.gpu_mem == 20.0
