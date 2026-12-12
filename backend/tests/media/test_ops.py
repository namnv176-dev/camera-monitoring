"""SubscriptionOps: per-subscription serialization and latest-wins coalescing (doc §4.4, §4.6).

Pure asyncio: the engine is replaced by gated coroutines, so no PyGObject is needed.
"""

import asyncio

import pytest

from app.media.errors import SubscriptionClosedError
from app.media.events import TrackConfig
from app.media.ops import OpResult, SubscriptionOps
from tests.media._util import eventually


def cfg(fps: int) -> TrackConfig:
    return TrackConfig(width=640, height=360, fps=fps, bitrate_kbps=400)


class FakeTrack:
    """Records the order engine commands are dispatched in; `gates[rev]` holds a config command open."""

    def __init__(self) -> None:
        self.log: list[str] = []
        self.gates: dict[str, asyncio.Event] = {}
        self.fail: set[str] = set()

    async def _step(self, name: str) -> str:
        self.log.append(name)
        if name in self.gates:
            await self.gates[name].wait()
        if name in self.fail:
            raise RuntimeError(f"{name} failed")
        return name

    def hold(self, name: str) -> asyncio.Event:
        self.gates[name] = asyncio.Event()
        return self.gates[name]

    async def build(self) -> str:
        return await self._step("build")

    async def apply(self, config: TrackConfig, rev: int) -> str:
        return await self._step(f"apply{rev}")

    async def remove(self) -> str:
        return await self._step("remove")

    def ops(self) -> SubscriptionOps:
        return SubscriptionOps("sub", apply_config=self.apply, remove=self.remove)


async def test_rapid_changes_coalesce_to_latest():
    """Doc §4.6: rev 1 in flight, rev 2 and 3 arrive -> only 1 and 3 reach the engine."""
    t = FakeTrack()
    ops = t.ops()
    await ops.open(t.build)
    gate = t.hold("apply1")

    first = asyncio.create_task(ops.set_track_config(cfg(10)))
    await eventually(lambda: t.log == ["build", "apply1"])
    second = asyncio.create_task(ops.set_track_config(cfg(15)))
    third = asyncio.create_task(ops.set_track_config(cfg(25)))

    assert await second == OpResult("superseded", 3)
    gate.set()
    assert await first == OpResult("applied", 1, "apply1")
    assert await third == OpResult("applied", 3, "apply3")
    assert t.log == ["build", "apply1", "apply3"]


async def test_config_issued_during_build_waits_for_build():
    t = FakeTrack()
    ops = t.ops()
    gate = t.hold("build")
    opened = asyncio.create_task(ops.open(t.build))
    await eventually(lambda: t.log == ["build"])

    change = asyncio.create_task(ops.set_track_config(cfg(5)))
    await asyncio.sleep(0.01)
    assert t.log == ["build"]

    gate.set()
    assert await opened == "build"
    assert (await change).status == "applied"
    assert t.log == ["build", "apply1"]


async def test_unsubscribe_cancels_pending_and_runs_after_in_flight():
    t = FakeTrack()
    ops = t.ops()
    await ops.open(t.build)
    gate = t.hold("apply1")

    in_flight = asyncio.create_task(ops.set_track_config(cfg(10)))
    await eventually(lambda: t.log[-1:] == ["apply1"])
    pending = asyncio.create_task(ops.set_track_config(cfg(15)))
    await asyncio.sleep(0)
    unsub = asyncio.create_task(ops.unsubscribe())

    assert await pending == OpResult("cancelled", 2)
    assert "remove" not in t.log
    gate.set()
    assert (await in_flight).status == "applied"
    assert (await unsub).status == "applied"
    assert t.log == ["build", "apply1", "remove"]
    assert ops.closed

    with pytest.raises(SubscriptionClosedError):
        await ops.set_track_config(cfg(30))


async def test_unsubscribe_is_idempotent():
    t = FakeTrack()
    ops = t.ops()
    await ops.open(t.build)
    gate = t.hold("remove")

    a = asyncio.create_task(ops.unsubscribe())
    b = asyncio.create_task(ops.unsubscribe())
    await eventually(lambda: "remove" in t.log)
    gate.set()
    assert (await a).status == (await b).status == "applied"
    assert (await ops.unsubscribe()).status == "applied"
    assert t.log.count("remove") == 1


async def test_failed_config_reaches_only_its_caller():
    t = FakeTrack()
    ops = t.ops()
    await ops.open(t.build)
    t.fail.add("apply1")

    with pytest.raises(RuntimeError, match="apply1 failed"):
        await ops.set_track_config(cfg(10))
    assert (await ops.set_track_config(cfg(15))) == OpResult("applied", 2, "apply2")


async def test_failed_build_closes_subscription_without_remove():
    t = FakeTrack()
    ops = t.ops()
    t.fail.add("build")

    with pytest.raises(RuntimeError, match="build failed"):
        await ops.open(t.build)
    assert ops.closed
    assert (await ops.unsubscribe()).status == "applied"
    assert t.log == ["build"]


async def test_failed_remove_can_be_retried():
    t = FakeTrack()
    ops = t.ops()
    await ops.open(t.build)
    t.fail.add("remove")

    with pytest.raises(RuntimeError, match="remove failed"):
        await ops.unsubscribe()
    assert not ops.closed
    t.fail.clear()
    assert (await ops.unsubscribe()).status == "applied"
    assert ops.closed


async def test_cancel_all_resolves_every_waiter():
    t = FakeTrack()
    ops = t.ops()
    await ops.open(t.build)
    t.hold("apply1")

    in_flight = asyncio.create_task(ops.set_track_config(cfg(10)))
    await eventually(lambda: t.log[-1:] == ["apply1"])
    pending = asyncio.create_task(ops.set_track_config(cfg(15)))
    await asyncio.sleep(0)

    ops.cancel_all()
    assert await pending == OpResult("cancelled", 2)
    # The drainer was cancelled mid-command; its caller is resolved instead of hanging.
    assert await asyncio.wait_for(in_flight, 1) == OpResult("cancelled", 1)
    assert ops.closed
