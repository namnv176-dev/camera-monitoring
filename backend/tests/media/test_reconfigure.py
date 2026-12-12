"""M5: per-track reconfiguration while streaming, without renegotiation (plan T5.1, T5.2; stream doc §6.3)."""

import asyncio
import dataclasses
import time

import pytest

pytest.importorskip("gi")

from app.core.enums import ChannelState  # noqa: E402
from app.media.errors import InvalidTrackConfigError, MediaBudgetExceededError  # noqa: E402
from app.media.events import SourceStateEvent, TrackConfig, TrackStateEvent  # noqa: E402
from tests.media._gst_util import (  # noqa: E402
    TEST_ENCODER,
    TEST_SETTINGS,
    make_test_url,
    media_stack,
    new_source_id,
)
from tests.media._util import eventually  # noqa: E402

BASE = TrackConfig(640, 360, 15, 400)


async def _source(st, pattern: str = "snow", width: int = 1280, height: int = 720, fps: int = 30):
    sid = new_source_id()
    url = make_test_url(pattern, width, height, fps)
    await st.service.add_source(sid, url)
    await eventually(lambda: st.of(SourceStateEvent, source_id=sid, state=ChannelState.CONNECTED), 5)
    await eventually(lambda: st.engine._sources[sid].info is not None, 5)  # noqa: SLF001
    return sid, url


async def _track(st, session_id: str, sid, config: TrackConfig) -> tuple[str, str]:
    sub = await st.service.subscribe(session_id, sid, config)
    peer = lambda: st.browser.peers.get(session_id)  # noqa: E731

    def mid() -> str | None:
        p = peer()
        for offer in reversed(p.offers if p else []):
            if sub in offer.mid_mapping:
                return offer.mid_mapping[sub]
        return None

    await eventually(lambda: mid() is not None and peer().frame_count(mid()) >= 5, 10)
    await eventually(lambda: st.of(TrackStateEvent, subscription_id=sub, state="ACTIVE"), 5)
    return sub, mid()


@pytest.mark.xfail(
    TEST_ENCODER == "va",
    reason="VA on Gen12 without HuC: cqp only (no bitrate target) and ~3 s without output after a resize "
    "(stream doc §8)",
    strict=False,
)
async def test_resolution_fps_bitrate_change_without_renegotiation():
    """T5.1: new size <= 1 s, fps +-10% over 3 s, bitrate +-25% over 5 s, 0 offers, sibling untouched."""
    async with media_stack() as st:
        sid, _ = await _source(st)
        sub, mid = await _track(st, "s1", sid, BASE)
        other, other_mid = await _track(st, "s1", sid, TrackConfig(320, 180, 10, 200))
        peer = st.browser.peer("s1")
        offers_before = len(peer.offers)
        await asyncio.sleep(2.0)
        other_fps_before = peer.fps(other_mid, 2.0)

        # Resolution (and fps) change.
        target = TrackConfig(1280, 720, 5, 400)
        t0 = time.monotonic()
        result = await st.service.set_track_config(sub, target)
        await eventually(lambda: peer.first_frame_after(mid, t0, (1280, 720)) is not None, 3)
        resize_s = peer.first_frame_after(mid, t0, (1280, 720)) - t0
        await eventually(
            lambda: any(
                e.config_revision == result.revision
                for e in st.of(TrackStateEvent, subscription_id=sub, state="ACTIVE")
            ),
            3,
        )
        await asyncio.sleep(3.5)
        fps = peer.fps(mid, 3.0)

        # Bitrate-only change (snow pattern keeps the encoder at its target rate).
        await st.service.set_track_config(sub, dataclasses.replace(target, bitrate_kbps=1500))
        await asyncio.sleep(6.5)  # 1.5 s for rate control to settle, then a full 5 s window
        kbps = peer.kbps(mid, 5.0)
        other_fps_after = peer.fps(other_mid, 2.0)
        print(
            f"resize seen after {resize_s:.2f}s; fps after 15->5: {fps:.2f}; "
            f"kbps at 1500 target: {kbps:.0f}; offers {offers_before}->{len(peer.offers)}; "
            f"sibling fps {other_fps_before:.1f}->{other_fps_after:.1f} size {peer.size(other_mid)}"
        )
        assert resize_s <= 1.0
        assert abs(fps - 5) <= 0.5
        assert abs(kbps - 1500) <= 0.25 * 1500
        assert len(peer.offers) == offers_before  # ADR-05: no renegotiation
        assert peer.size(other_mid) == (320, 180)
        assert abs(other_fps_after - other_fps_before) <= 0.1 * other_fps_before
        snap = (await st.snapshot())["tracks"][sub]
        assert snap["config"] == dataclasses.replace(target, bitrate_kbps=1500)
        assert snap["observed"][:2] == (1280, 720)


async def test_rejected_change_keeps_old_config():
    """T5.1 failure paths: over budget, unsupported codec -> error to the caller, track unchanged."""
    settings = dataclasses.replace(TEST_SETTINGS, budget_pixel_rate=640 * 360 * 15 + 10_000)
    async with media_stack(settings) as st:
        sid, _ = await _source(st)
        sub, mid = await _track(st, "s1", sid, BASE)
        peer = st.browser.peer("s1")
        budget_before = (await st.snapshot())["budget"]
        with pytest.raises(MediaBudgetExceededError):
            await st.service.set_track_config(sub, TrackConfig(1280, 720, 15, 400))
        with pytest.raises(InvalidTrackConfigError):
            await st.service.set_track_config(sub, dataclasses.replace(BASE, codec="VP8"))
        t = time.monotonic()
        await asyncio.sleep(1.5)
        snap = await st.snapshot()
        assert snap["tracks"][sub]["config"] == BASE
        assert snap["budget"] == budget_before
        assert peer.first_frame_after(mid, t, (640, 360)) is not None
        assert peer.first_frame_after(mid, t, (1280, 720)) is None
        # The subscription is still usable afterwards.
        await st.service.set_track_config(sub, dataclasses.replace(BASE, bitrate_kbps=300))


async def test_unconfirmed_change_rolls_back_on_timeout():
    """T5.1 failure path: a caps change never observed (source stalled) is rolled back after
    reconfigure_timeout_s; when frames return the track still has its old size."""
    async with media_stack() as st:
        sid, url = await _source(st)
        sub, mid = await _track(st, "s1", sid, BASE)
        peer = st.browser.peer("s1")
        budget_before = (await st.snapshot())["budget"]
        st.ingest.stall(url)
        await asyncio.sleep(0.3)
        t0 = time.monotonic()
        await st.service.set_track_config(sub, TrackConfig(1280, 720, 15, 400))

        def rolled_back() -> list[TrackStateEvent]:
            events = st.of(TrackStateEvent, subscription_id=sub, state="ACTIVE")
            return [e for e in events if e.message and "previous config kept" in e.message]

        await eventually(rolled_back, TEST_SETTINGS.reconfigure_timeout_s + 2)
        rollback_s = time.monotonic() - t0
        snap = await st.snapshot()
        st.ingest.resume(url)
        t1 = time.monotonic()
        await eventually(lambda: peer.first_frame_after(mid, t1) is not None, 10)
        print(f"rolled back after {rollback_s:.2f}s; first frame after resume {peer.size(mid)}")
        assert snap["tracks"][sub]["config"] == BASE
        assert snap["budget"] == budget_before
        assert peer.first_frame_after(mid, t1, (640, 360)) is not None
        assert peer.first_frame_after(mid, t1, (1280, 720)) is None


async def test_burst_of_configs_is_coalesced(monkeypatch):
    """T5.2: 20 set_track_config in a burst reach the engine <= 3 times; the last config wins."""
    async with media_stack() as st:
        sid, _ = await _source(st)
        sub, mid = await _track(st, "s1", sid, BASE)
        calls: list[TrackConfig] = []
        original = st.engine.apply_track_config

        def counting(subscription_id, config, revision):
            calls.append(config)
            return original(subscription_id, config, revision)

        monkeypatch.setattr(st.engine, "apply_track_config", counting)
        configs = [TrackConfig(320 + 32 * i, 180 + 18 * i, 10, 300 + 10 * i) for i in range(20)]
        results = await asyncio.gather(*(st.service.set_track_config(sub, c) for c in configs))
        last = configs[-1]
        await eventually(lambda: st.browser.peer("s1").size(mid) == (last.width, last.height), 5)
        statuses = [r.status for r in results]
        print(
            f"engine applies: {len(calls)}; statuses: {statuses.count('applied')} applied, "
            f"{statuses.count('superseded')} superseded"
        )
        assert len(calls) <= 3
        assert calls[-1] == last
        assert (await st.snapshot())["tracks"][sub]["config"] == last
        assert statuses[-1] == "applied"
