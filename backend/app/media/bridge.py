"""GstBridge: the only channel between the asyncio thread and the GLib thread (doc §4.1, §4.8).

Threads involved (doc §1.1):
- asyncio thread: FastAPI, WS hub, DB. Never touches Gst.* objects.
- GLib thread ("glib-main"): runs GLib.MainLoop on the default MainContext and owns the graph.
- GStreamer streaming threads: may only copy their arguments and post (run_on_glib / post_event).

Every cross-thread hop is post-only in both directions: nothing here ever blocks waiting for the other
loop (doc §3.2 rule 3). The rule numbers in comments refer to doc §3.2.
"""

import asyncio
import concurrent.futures
import contextlib
import functools
import logging
import threading
import time
from collections.abc import Callable
from enum import StrEnum
from typing import Any

from gi.repository import GLib

from app.media.errors import MediaBusyError, MediaUnavailableError
from app.media.events import EngineErrorEvent, MediaEvent

log = logging.getLogger(__name__)


class BridgeState(StrEnum):
    NEW = "new"
    RUNNING = "running"
    # The GLib thread stopped ticking (a GStreamer call or handler is stuck). Commands are rejected so
    # callers fail fast instead of each waiting out its own timeout.
    STALLED = "stalled"
    STOPPED = "stopped"


class GstBridge:
    def __init__(
        self,
        aio_loop: asyncio.AbstractEventLoop,
        *,
        heartbeat_interval_ms: int = 500,
        max_pending: int = 256,
        default_timeout_s: float = 5.0,
    ) -> None:
        self._aio_loop = aio_loop
        self._heartbeat_interval_ms = heartbeat_interval_ms
        self._max_pending = max_pending
        self._default_timeout_s = default_timeout_s
        # Default context on purpose (rule 8): GLib.idle_add() and bus.add_signal_watch() attach to it
        # without extra plumbing, and nothing else in the process iterates it.
        self._glib_loop = GLib.MainLoop()
        self._thread = threading.Thread(target=self._run, name="glib-main", daemon=True)
        self._glib_thread_id: int | None = None
        self._tick_source_id: int | None = None
        self._state = BridgeState.NEW
        # Set only after the GLib thread is gone; makes post_event a no-op during interpreter/loop
        # shutdown (rule 10).
        self._closing = False
        # Counted on the asyncio thread only (incremented before the await, decremented after), so it
        # needs no lock. It under-counts a command that timed out but is still stuck on the GLib thread;
        # that case is what the heartbeat watchdog exists for.
        self._pending = 0
        # Lifecycle events only. Unbounded on purpose: they are never dropped and their rate is bounded by
        # the number of entities, not frames. High-rate data goes to the stats cells instead.
        self.events: asyncio.Queue[MediaEvent] = asyncio.Queue()
        self._stats: dict[str, Any] = {}
        # Written from streaming threads, read from asyncio. A lock keeps the snapshot consistent without
        # relying on GIL details (and stays correct on a free-threaded build).
        self._stats_lock = threading.Lock()
        self.last_tick = 0.0

    # ---- lifecycle -------------------------------------------------------------------------------

    @property
    def state(self) -> BridgeState:
        return self._state

    @property
    def pending(self) -> int:
        return self._pending

    @property
    def glib_thread_id(self) -> int | None:
        return self._glib_thread_id

    def start(self) -> None:
        if self._state is not BridgeState.NEW:
            raise RuntimeError(f"GstBridge cannot start from state {self._state}")
        # Seed the heartbeat so the watchdog does not see a huge age before the first tick fires.
        self.last_tick = time.monotonic()
        self._state = BridgeState.RUNNING
        self._thread.start()

    def _run(self) -> None:
        self._glib_thread_id = threading.get_ident()
        # The heartbeat measures loop responsiveness, not stream health: a stuck call on this thread
        # stops the ticks, which is exactly what the asyncio watchdog needs to see.
        self._tick_source_id = GLib.timeout_add(self._heartbeat_interval_ms, self._tick)
        self._glib_loop.run()

    def _tick(self) -> bool:
        self.last_tick = time.monotonic()
        return GLib.SOURCE_CONTINUE

    def heartbeat_age(self) -> float:
        return time.monotonic() - self.last_tick

    def mark_stalled(self) -> None:
        if self._state is BridgeState.RUNNING:
            self._state = BridgeState.STALLED

    def mark_running(self) -> None:
        if self._state is BridgeState.STALLED:
            self._state = BridgeState.RUNNING

    # ASYNC109: the timeout bounds a thread join done via to_thread; asyncio.timeout around the call
    # could not stop the join itself, only abandon it.
    async def stop(self, timeout: float = 5.0) -> bool:  # noqa: ASYNC109
        """Quit the GLib loop and join its thread without blocking asyncio. Returns False if it hung.

        Callers run the engine teardown through call() *before* this; once stopped, no command is
        accepted. A thread that does not exit in time is reported, not waited on forever: it is a daemon,
        so the process can still exit (doc §5 step 4, §6 limitation).
        """
        if self._state is BridgeState.STOPPED:
            return not self._thread.is_alive()
        self._state = BridgeState.STOPPED
        if not self._thread.is_alive():
            self._closing = True
            return True

        def quit_loop() -> bool:
            # Remove the heartbeat too: the default context outlives this bridge, and a stale timeout
            # would keep firing inside the next loop that iterates it (e.g. the next test's bridge).
            if self._tick_source_id is not None:
                GLib.source_remove(self._tick_source_id)
                self._tick_source_id = None
            self._glib_loop.quit()
            return GLib.SOURCE_REMOVE

        GLib.idle_add(quit_loop, priority=GLib.PRIORITY_DEFAULT)
        # to_thread: Thread.join blocks, and the asyncio loop must keep serving REST/WS meanwhile.
        await asyncio.to_thread(self._thread.join, timeout)
        self._closing = True
        if self._thread.is_alive():
            log.error(
                "GLib thread did not exit within %.1fs; a GStreamer call is probably stuck in native code. "
                "Restart the process to recover.",
                timeout,
            )
            return False
        return True

    # ---- asyncio -> GLib ---------------------------------------------------------------------------

    # ASYNC109: a per-command timeout is part of the bridge contract (doc §4.1), and it must cancel the
    # queued GLib command, which an outer asyncio.timeout would also do but callers would have to repeat.
    async def call(self, fn: Callable[..., Any], *args: Any, timeout: float | None = None) -> Any:  # noqa: ASYNC109
        """Run fn(*args) on the GLib thread and return its result (or raise its exception).

        On timeout or caller cancellation, a command that has not started is cancelled and never runs; one
        that already started finishes and its result is discarded. Commands must therefore be idempotent
        or roll back on their own.
        """
        if self._state is not BridgeState.RUNNING:
            raise MediaUnavailableError(f"media engine is {self._state.value}")
        if self._pending >= self._max_pending:
            raise MediaBusyError(f"too many pending media commands ({self._pending})")

        cf: concurrent.futures.Future[Any] = concurrent.futures.Future()

        def invoke() -> bool:
            # False means the asyncio side already gave up and cancelled: skip the work entirely.
            if cf.set_running_or_notify_cancel():
                try:
                    cf.set_result(fn(*args))
                except BaseException as exc:  # rule 2: every failure reaches the awaiting caller
                    cf.set_exception(exc)
            return GLib.SOURCE_REMOVE  # rule 1: True/None-as-truthy would re-run the command forever

        self._pending += 1
        try:
            # rule 5: PRIORITY_DEFAULT (not the idle default) so bus traffic cannot starve commands.
            GLib.idle_add(invoke, priority=GLib.PRIORITY_DEFAULT)
            # wrap_future propagates cancellation (wait_for timeout or caller cancel) to cf, which makes
            # set_running_or_notify_cancel() return False if the command is still queued.
            return await asyncio.wait_for(
                asyncio.wrap_future(cf), self._default_timeout_s if timeout is None else timeout
            )
        finally:
            self._pending -= 1

    # ---- GLib / streaming threads -> asyncio -----------------------------------------------------

    def post_event(self, event: MediaEvent) -> None:
        """Enqueue a lifecycle event for the asyncio side. Callable from any thread; never blocks."""
        if self._closing:
            return
        with contextlib.suppress(RuntimeError):  # rule 10: asyncio loop already closed during shutdown
            self._aio_loop.call_soon_threadsafe(self.events.put_nowait, event)

    def publish_stats(self, key: str, value: Any) -> None:
        """Overwrite a latest-value cell. High-frequency data never queues, so it cannot crowd out events."""
        with self._stats_lock:
            self._stats[key] = value

    def read_stats(self) -> dict[str, Any]:
        with self._stats_lock:
            return dict(self._stats)

    def clear_stats(self, key: str) -> None:
        with self._stats_lock:
            self._stats.pop(key, None)

    # ---- helpers for engine callbacks ----------------------------------------------------------

    def guard(self, fn: Callable[..., Any], *, scope: str = "engine") -> Callable[..., Any]:
        """Wrap a signal handler / callback so an exception is logged and posted instead of lost.

        PyGObject only prints exceptions from callbacks to stderr and carries on (rule 2); this turns them
        into an EngineErrorEvent the control plane can see. The wrapper returns None on failure, which
        also removes a GLib source that raised.
        """

        @functools.wraps(fn)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            try:
                return fn(*args, **kwargs)
            except Exception as exc:
                log.exception("media callback %s failed", getattr(fn, "__qualname__", fn))
                self.post_event(EngineErrorEvent(scope=scope, message=f"{type(exc).__name__}: {exc}"))
                return None

        return wrapper

    def run_on_glib(self, fn: Callable[..., Any], *args: Any, scope: str = "engine") -> None:
        """Hop from a streaming thread to the GLib thread (rule 4): copy args, post, return.

        Used for work that touches the graph (linking a pad in pad-added, set-local-description after an
        offer promise) and therefore must not run on the streaming thread that fired the callback.
        """
        guarded = self.guard(fn, scope=scope)

        def once() -> bool:
            guarded(*args)
            return GLib.SOURCE_REMOVE

        GLib.idle_add(once, priority=GLib.PRIORITY_DEFAULT)

    def assert_glib_thread(self) -> None:
        """Guard at the top of every MediaEngine method. Raises rather than `assert` so -O keeps it."""
        if threading.get_ident() != self._glib_thread_id:
            raise RuntimeError("MediaEngine methods must run on the GLib thread (use GstBridge.call)")
