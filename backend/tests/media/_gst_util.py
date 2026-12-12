"""Shared fixtures-in-code for the GStreamer media tests: a stallable test ingest and a service stack."""

import asyncio
import os
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

import gi

gi.require_version("Gst", "1.0")
from gi.repository import Gst  # noqa: E402

from app.media.bridge import GstBridge  # noqa: E402
from app.media.config import MediaSettings  # noqa: E402
from app.media.engine import MediaEngine, init_gstreamer  # noqa: E402
from app.media.events import MediaEvent  # noqa: E402
from app.media.gst.ingest import build_test_ingest, default_ingest_factory  # noqa: E402
from app.media.service import MediaService  # noqa: E402
from app.realtime.hub import Hub  # noqa: E402
from app.services.status import StatusRegistry  # noqa: E402
from tests.media._peer import FakeBrowser  # noqa: E402

# The graph tests (M3-M5) run against whichever encoder this names, so the same suite validates VA-API
# on a host that maps /dev/dri (docker-compose.va.yml): MEDIA_TEST_ENCODER=va make be-docker-test.
TEST_ENCODER = os.environ.get("MEDIA_TEST_ENCODER", "x264")

# Fast timings so failure paths finish in seconds; production defaults are in MediaSettings.
TEST_SETTINGS = MediaSettings(
    encoder=TEST_ENCODER,
    watchdog_interval_ms=100,
    no_frame_timeout_s=1.0,
    backoff_initial_s=0.4,
    backoff_max_s=1.6,
    disconnected_after_attempts=3,
    track_stall_s=1.0,
    reconfigure_timeout_s=2.0,
    negotiation_timeout_s=5.0,
    session_silence_timeout_s=3.0,
    rtsp_latency_ms=100,
)


class StallableIngest:
    """Ingest factory for test:// URLs whose sources can stop delivering frames without any error."""

    def __init__(self) -> None:
        self.stalled: set[str] = set()  # URLs whose ingests deliver no frames
        self.built: list[tuple[str, Gst.Bin]] = []
        self.build_times: list[tuple[str, float]] = []  # (url, monotonic) of every ingest attempt

    def __call__(self, url: str, settings: MediaSettings, post_to_glib) -> Gst.Bin:
        self.build_times.append((url, time.monotonic()))
        if not url.startswith("test://"):
            return default_ingest_factory(url, settings, post_to_glib)
        bin_ = build_test_ingest(url)
        bin_.get_by_name("valve").set_property("drop", url in self.stalled)
        self.built.append((url, bin_))
        return bin_

    def stall(self, url: str) -> None:
        self.stalled.add(url)
        for u, b in self.built:
            if u == url:
                b.get_by_name("valve").set_property("drop", True)

    def end(self, url: str) -> None:
        """End-of-stream from the newest ingest of `url`, like rtspsrc when the camera ends the session."""
        for u, b in reversed(self.built):
            if u == url:
                b.send_event(Gst.Event.new_eos())
                return

    def resume(self, url: str) -> None:
        self.stalled.discard(url)
        for u, b in self.built:
            if u == url:
                b.get_by_name("valve").set_property("drop", False)


@dataclass
class Stack:
    service: MediaService
    engine: MediaEngine
    bridge: GstBridge
    browser: FakeBrowser
    ingest: StallableIngest
    events: list[MediaEvent] = field(default_factory=list)

    async def call(self, fn, *args, limit_s: float = 5.0):
        return await self.bridge.call(fn, *args, timeout=limit_s)

    async def snapshot(self) -> dict:
        return await self.call(self.engine.snapshot)

    def of(self, kind: type, **match) -> list:
        return [
            e
            for e in self.events
            if isinstance(e, kind) and all(getattr(e, k) == v for k, v in match.items())
        ]


class _NullSession:
    """camera_logs writes need a camera row; engine tests use random source ids, so they are skipped."""

    def add(self, *_a) -> None:
        raise RuntimeError("camera_logs disabled in engine tests")


@asynccontextmanager
async def _null_session() -> AsyncIterator[_NullSession]:
    yield _NullSession()


@asynccontextmanager
async def media_stack(
    settings: MediaSettings = TEST_SETTINGS, session_factory=_null_session
) -> AsyncIterator[Stack]:
    init_gstreamer()
    loop = asyncio.get_running_loop()
    bridge = GstBridge(loop, heartbeat_interval_ms=50, default_timeout_s=5.0)
    ingest = StallableIngest()
    engine = MediaEngine(bridge, settings, ingest_factory=ingest)
    browser = FakeBrowser(loop)
    service = MediaService(
        bridge=bridge,
        engine=engine,
        hub=Hub(),
        status_registry=StatusRegistry(),
        session_factory=session_factory,
        stall_after_s=3.0,
        stats_interval_s=0.2,
        shutdown_timeout_s=5.0,
        signal_router=browser.route,
    )
    browser.service = service
    stack = Stack(service, engine, bridge, browser, ingest)
    original = service._handle_event  # noqa: SLF001 - test tap on the real consumer

    async def tap(event: MediaEvent) -> None:
        stack.events.append(event)
        try:
            await original(event)
        except RuntimeError as exc:  # _NullSession: no camera rows in engine tests
            if "camera_logs disabled" not in str(exc):
                raise

    service._handle_event = tap  # noqa: SLF001
    await service.start()
    try:
        yield stack
    finally:
        await service.stop()
        browser.close()


def make_test_url(pattern: str = "smpte", width: int = 1280, height: int = 720, fps: int = 25) -> str:
    return f"test://{pattern}?width={width}&height={height}&fps={fps}"


def new_source_id() -> uuid.UUID:
    return uuid.uuid4()


def thread_count() -> int:
    """OS threads of this process (GStreamer streaming threads are not Python threads)."""
    return len(os.listdir("/proc/self/task"))


def rss_mb() -> float:
    with open("/proc/self/status") as f:
        for line in f:
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) / 1024
    return 0.0
