"""Per-subscription serialization and coalescing on the asyncio side (doc §4.4).

Why here and not on the GLib thread: idle_add is FIFO for single commands, but a subscription's
operations depend on each other (a config change must not overtake the build, an unsubscribe must not
interleave with a reconfigure). Ordering them before they are dispatched keeps the GLib queue short and
means a burst of UI changes costs one GLib command, not one per message (rule 6, stream doc §6.3).

Pure asyncio: the bridge is reached only through the callables passed in, so this is testable without
PyGObject.
"""

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal

from app.media.errors import MediaUnavailableError, SubscriptionClosedError
from app.media.events import TrackConfig

log = logging.getLogger(__name__)

OpStatus = Literal["applied", "superseded", "cancelled"]


@dataclass(frozen=True, slots=True)
class OpResult:
    status: OpStatus
    # For "applied": the revision that was applied. For "superseded": the newer revision that replaced
    # this request, so the caller can report which config will win.
    revision: int
    value: Any = None


ApplyConfig = Callable[[TrackConfig, int], Awaitable[Any]]
Remove = Callable[[], Awaitable[Any]]
Build = Callable[[], Awaitable[Any]]


class SubscriptionOps:
    """At most one in-flight engine command per subscription; config changes are latest-wins.

    Dispatch priority inside the drainer: build (first, once) -> latest pending config -> remove.
    A request that is replaced while waiting resolves immediately as "superseded"; it never reaches the
    GLib thread.
    """

    def __init__(self, subscription_id: str, *, apply_config: ApplyConfig, remove: Remove) -> None:
        self.subscription_id = subscription_id
        self._apply_config = apply_config
        self._remove = remove
        # config_revision is assigned here (not on the GLib side) so a late result can be matched to
        # the request that caused it and stale ones ignored.
        self._revision = 0
        self._build: tuple[Build, asyncio.Future[Any]] | None = None
        self._pending: tuple[TrackConfig, int, asyncio.Future[OpResult]] | None = None
        self._close_fut: asyncio.Future[OpResult] | None = None
        self._closing = False
        self._closed = False
        self._built = False
        self._drainer: asyncio.Task[None] | None = None

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def revision(self) -> int:
        return self._revision

    async def open(self, build: Build) -> Any:
        """Run the build command as the subscription's first operation and return its result."""
        if self._build is not None or self._built or self._closing:
            raise SubscriptionClosedError(f"subscription {self.subscription_id} was already opened")
        fut: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        # Registered before the first await so a set_track_config issued right after cannot overtake it.
        self._build = (build, fut)
        self._ensure_drainer()
        return await fut

    async def set_track_config(self, config: TrackConfig) -> OpResult:
        if self._closing:
            raise SubscriptionClosedError(f"subscription {self.subscription_id} is closing")
        self._revision += 1
        rev = self._revision
        fut: asyncio.Future[OpResult] = asyncio.get_running_loop().create_future()
        if self._pending is not None:
            _, _, older = self._pending
            _resolve(older, OpResult("superseded", rev))
        self._pending = (config, rev, fut)
        self._ensure_drainer()
        return await fut

    async def unsubscribe(self) -> OpResult:
        """Cancel any not-yet-dispatched config and remove the track after the in-flight command.

        Idempotent: concurrent or repeated calls share one removal; calling it on a closed subscription
        returns "applied" without touching the engine (cleanup must survive client disconnects that race
        with an explicit unwatch).
        """
        if self._closed:
            return OpResult("applied", self._revision)
        self._closing = True
        if self._pending is not None:
            _, _, fut = self._pending
            self._pending = None
            _resolve(fut, OpResult("cancelled", self._revision))
        if self._close_fut is None:
            self._close_fut = asyncio.get_running_loop().create_future()
            self._ensure_drainer()
        # shield: a caller that gives up (e.g. its WS closed) must not abort the shared removal.
        return await asyncio.shield(self._close_fut)

    def cancel_all(self) -> None:
        """Shutdown path: resolve every waiter and stop dispatching. The engine teardown cleans the graph."""
        self._closing = True
        self._closed = True
        if self._build is not None:
            _, fut = self._build
            self._build = None
            if not fut.done():
                fut.set_exception(MediaUnavailableError("media engine is shutting down"))
        if self._pending is not None:
            _, _, fut = self._pending
            self._pending = None
            _resolve(fut, OpResult("cancelled", self._revision))
        if self._close_fut is not None:
            _resolve(self._close_fut, OpResult("cancelled", self._revision))
        if self._drainer is not None:
            self._drainer.cancel()

    def _ensure_drainer(self) -> None:
        if self._drainer is None:
            self._drainer = asyncio.create_task(self._drain(), name=f"media-ops-{self.subscription_id}")

    async def _drain(self) -> None:
        # No await between the emptiness checks and `break`, so a request added by another coroutine is
        # either seen by this loop or starts a fresh drainer after `_drainer` is cleared.
        try:
            while True:
                if self._build is not None:
                    await self._run_build()
                elif self._pending is not None and not self._closing:
                    await self._run_config()
                elif self._close_fut is not None and not self._closed:
                    await self._run_remove()
                else:
                    break
        finally:
            self._drainer = None

    async def _run_build(self) -> None:
        assert self._build is not None
        build, fut = self._build
        self._build = None
        try:
            value = await build()
        except asyncio.CancelledError:
            # cancel_all() during shutdown: the waiter must not hang on a drainer that no longer exists.
            if not fut.done():
                fut.set_exception(MediaUnavailableError("media engine is shutting down"))
            raise
        except Exception as exc:
            # Nothing was built, so there is nothing to remove: the subscription is simply dead.
            self._closing = self._closed = True
            if self._pending is not None:
                _resolve(self._pending[2], OpResult("cancelled", self._revision))
                self._pending = None
            if self._close_fut is not None:
                _resolve(self._close_fut, OpResult("applied", self._revision))
            if not fut.done():
                fut.set_exception(exc)
            return
        self._built = True
        if not fut.done():
            fut.set_result(value)

    async def _run_config(self) -> None:
        assert self._pending is not None
        config, rev, fut = self._pending
        self._pending = None
        try:
            value = await self._apply_config(config, rev)
        except asyncio.CancelledError:
            _resolve(fut, OpResult("cancelled", rev))
            raise
        except Exception as exc:
            # The error goes to this caller only; the subscription stays usable because the engine is
            # expected to roll back to the previous config (stream doc §6.3).
            if not fut.done():
                fut.set_exception(exc)
            return
        _resolve(fut, OpResult("applied", rev, value))

    async def _run_remove(self) -> None:
        assert self._close_fut is not None
        fut = self._close_fut
        try:
            value = await self._remove()
        except asyncio.CancelledError:
            _resolve(fut, OpResult("cancelled", self._revision))
            raise
        except Exception as exc:
            # Keep `_closing` so no new work is accepted, but allow a retrying unsubscribe to schedule
            # another removal; engine-side cleanup is idempotent.
            self._close_fut = None
            if not fut.done():
                fut.set_exception(exc)
            return
        self._closed = True
        _resolve(fut, OpResult("applied", self._revision, value))


def _resolve(fut: asyncio.Future[OpResult], result: OpResult) -> None:
    # A waiter cancelled by its caller is already done; the operation itself still ran or was skipped.
    with contextlib.suppress(asyncio.InvalidStateError):
        fut.set_result(result)
