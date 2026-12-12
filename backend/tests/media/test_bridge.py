"""GstBridge against a real GLib.MainLoop (no GStreamer elements needed).

Each test blocks the GLib thread with a threading.Event where it needs to; the `gate` fixture always
releases it before the bridge is stopped, so the shared default MainContext is free for the next test.
"""

import asyncio
import logging
import threading
import uuid

import pytest

pytest.importorskip("gi")

from app.core.enums import ChannelState  # noqa: E402
from app.media.bridge import BridgeState, GstBridge  # noqa: E402
from app.media.errors import MediaBusyError, MediaUnavailableError  # noqa: E402
from app.media.events import EngineErrorEvent, SourceStateEvent  # noqa: E402
from tests.media._util import eventually  # noqa: E402

MAX_PENDING = 8


def make_bridge() -> GstBridge:
    return GstBridge(
        asyncio.get_running_loop(), heartbeat_interval_ms=20, max_pending=MAX_PENDING, default_timeout_s=2.0
    )


@pytest.fixture
async def bridge():
    b = make_bridge()
    b.start()
    yield b
    assert await b.stop(2.0), "GLib thread did not exit"


class Gate:
    """Blocks the GLib thread inside a command until released."""

    def __init__(self) -> None:
        self.entered = threading.Event()
        self.release = threading.Event()

    def block(self) -> str:
        self.entered.set()
        self.release.wait(5)
        return "released"


@pytest.fixture
def gate(bridge):  # depends on bridge so it is torn down (released) before the bridge stops
    g = Gate()
    yield g
    g.release.set()


async def block_glib(bridge: GstBridge, gate: Gate) -> asyncio.Task:
    task = asyncio.create_task(bridge.call(gate.block, timeout=5))
    await asyncio.to_thread(gate.entered.wait, 2)
    return task


def noop() -> None:
    return None


async def test_call_runs_on_glib_thread_and_returns_result(bridge):
    tid = await bridge.call(threading.get_ident)
    assert tid == bridge.glib_thread_id
    assert tid != threading.get_ident()
    assert await bridge.call(lambda a, b: a + b, 2, 3) == 5


async def test_exception_reaches_caller_and_loop_survives(bridge):
    def boom() -> None:
        raise ValueError("bad graph")

    with pytest.raises(ValueError, match="bad graph"):
        await bridge.call(boom)
    assert await bridge.call(lambda: "still alive") == "still alive"


async def test_commands_run_once_in_fifo_order(bridge):
    seen: list[int] = []
    await asyncio.gather(*(bridge.call(seen.append, i) for i in range(MAX_PENDING)))
    # A source returning a truthy value would be re-dispatched forever (rule 1); give it a chance to.
    await asyncio.sleep(0.05)
    await bridge.call(noop)
    assert seen == list(range(MAX_PENDING))


async def test_timeout_cancels_queued_command(bridge, gate):
    blocker = await block_glib(bridge, gate)
    ran: list[int] = []
    with pytest.raises(TimeoutError):
        await bridge.call(ran.append, 1, timeout=0.05)
    gate.release.set()
    assert await blocker == "released"
    await bridge.call(noop)
    assert ran == []


async def test_timeout_of_running_command_discards_result(bridge, gate):
    done: list[str] = []

    def slow() -> int:
        gate.block()
        done.append("finished")
        return 42

    task = asyncio.create_task(bridge.call(slow, timeout=0.05))
    await asyncio.to_thread(gate.entered.wait, 2)
    with pytest.raises(TimeoutError):
        await task
    gate.release.set()
    await bridge.call(noop)
    assert done == ["finished"]


async def test_post_event_from_streaming_and_glib_threads(bridge):
    from_streaming = SourceStateEvent(uuid.uuid4(), ChannelState.CONNECTING)
    from_glib = SourceStateEvent(uuid.uuid4(), ChannelState.CONNECTED)

    t = threading.Thread(target=bridge.post_event, args=(from_streaming,))
    t.start()
    t.join()
    await bridge.call(bridge.post_event, from_glib)

    assert await asyncio.wait_for(bridge.events.get(), 1) == from_streaming
    assert await asyncio.wait_for(bridge.events.get(), 1) == from_glib


async def test_pending_cap_rejects_with_busy(bridge, gate):
    blocker = await block_glib(bridge, gate)
    queued = [asyncio.create_task(bridge.call(noop)) for _ in range(MAX_PENDING - 1)]
    await eventually(lambda: bridge.pending == MAX_PENDING)

    with pytest.raises(MediaBusyError):
        await bridge.call(noop)

    gate.release.set()
    await asyncio.gather(blocker, *queued)
    assert bridge.pending == 0


async def test_calls_rejected_before_start_and_after_stop():
    b = make_bridge()
    with pytest.raises(MediaUnavailableError, match="new"):
        await b.call(noop)
    b.start()
    assert await b.call(lambda: 1) == 1
    assert await b.stop(2.0)
    assert b.state is BridgeState.STOPPED
    with pytest.raises(MediaUnavailableError, match="stopped"):
        await b.call(noop)
    # Rule 10: posting after shutdown is a silent no-op, never an exception on the caller's thread.
    b.post_event(SourceStateEvent(uuid.uuid4(), ChannelState.DISCONNECTED))
    assert b.events.empty()


async def test_stop_reports_a_hung_glib_thread(caplog):
    b = make_bridge()
    b.start()
    g = Gate()
    blocker = await block_glib(b, g)
    try:
        with caplog.at_level(logging.ERROR, logger="app.media.bridge"):
            assert await b.stop(0.1) is False
        assert "did not exit" in caplog.text
    finally:
        g.release.set()
    # Once unblocked, the queued quit runs and the thread exits: nothing leaks into later tests.
    assert await blocker == "released"
    await asyncio.to_thread(b._thread.join, 2)  # noqa: SLF001 - verifying the thread really ended
    assert not b._thread.is_alive()  # noqa: SLF001


async def test_heartbeat_advances_and_stops_when_blocked(bridge, gate):
    first = bridge.last_tick
    await eventually(lambda: bridge.last_tick > first)
    assert bridge.heartbeat_age() < 0.5

    await block_glib(bridge, gate)
    await asyncio.sleep(0.15)
    assert bridge.heartbeat_age() >= 0.1
    gate.release.set()
    await eventually(lambda: bridge.heartbeat_age() < 0.1)


async def test_stalled_bridge_rejects_commands_until_marked_running(bridge):
    bridge.mark_stalled()
    with pytest.raises(MediaUnavailableError, match="stalled"):
        await bridge.call(noop)
    bridge.mark_running()
    assert await bridge.call(lambda: "ok") == "ok"


async def test_run_on_glib_hops_threads_and_guards_exceptions(bridge):
    seen: list[int] = []

    def boom() -> None:
        raise RuntimeError("pad link failed")

    def from_streaming_thread() -> None:
        bridge.run_on_glib(lambda: seen.append(threading.get_ident()))
        bridge.run_on_glib(boom, scope="source")

    t = threading.Thread(target=from_streaming_thread)
    t.start()
    t.join()

    event = await asyncio.wait_for(bridge.events.get(), 1)
    assert isinstance(event, EngineErrorEvent)
    assert event.scope == "source"
    assert "pad link failed" in event.message
    assert seen == [bridge.glib_thread_id]


async def test_assert_glib_thread(bridge):
    with pytest.raises(RuntimeError, match="GLib thread"):
        bridge.assert_glib_thread()
    await bridge.call(bridge.assert_glib_thread)


async def test_stats_cells_keep_latest_value_only(bridge):
    def publish() -> None:
        for fps in range(100):
            bridge.publish_stats("cam1", {"fps": fps})

    await asyncio.to_thread(publish)
    assert bridge.read_stats() == {"cam1": {"fps": 99}}
    bridge.clear_stats("cam1")
    assert bridge.read_stats() == {}
