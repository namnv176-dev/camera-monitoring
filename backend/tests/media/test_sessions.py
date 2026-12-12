"""M4: PeerSession + build/remove track measured end to end (plan T4.1-T4.5, T2.1 teardown).

Every number comes from the FakeBrowser (a receiving webrtcbin in this process) or from the engine's own
snapshot, through the real MediaService -> GstBridge -> MediaEngine path.
"""

import asyncio
import dataclasses
import enum
import re
import threading
import time
import uuid

import pytest

pytest.importorskip("gi")

from gi.repository import Gst  # noqa: E402

from app.core.enums import ChannelState  # noqa: E402
from app.media.errors import MediaBudgetExceededError  # noqa: E402
from app.media.events import (  # noqa: E402
    EngineErrorEvent,
    SdpOfferEvent,
    SessionStateEvent,
    SourceStateEvent,
    TrackConfig,
    TrackStateEvent,
)
from tests.media._gst_util import TEST_SETTINGS, make_test_url, media_stack, new_source_id  # noqa: E402
from tests.media._util import eventually  # noqa: E402

LOW = TrackConfig(640, 360, 15, 500)


async def _source(st, width: int = 1280, height: int = 720, fps: int = 25, pattern: str = "ball"):
    sid = new_source_id()
    url = make_test_url(pattern, width, height, fps)
    await st.service.add_source(sid, url)
    await eventually(lambda: st.of(SourceStateEvent, source_id=sid, state=ChannelState.CONNECTED), 5)
    # Policy clamps against the decoded caps, so wait until the source knows its size.
    await eventually(lambda: st.engine._sources[sid].info is not None, 5)  # noqa: SLF001
    return sid, url


def _offers(st, session_id: str) -> list[SdpOfferEvent]:
    # Offers go straight to the signal router (the FakeBrowser), not through the tapped event handler.
    peer = st.browser.peers.get(session_id)
    return [] if peer is None else list(peer.offers)


def _mid(st, session_id: str, sub: str) -> str | None:
    for offer in reversed(_offers(st, session_id)):
        if sub in offer.mid_mapping:
            return offer.mid_mapping[sub]
    return None


def _frames(st, session_id: str, mid: str | None) -> int:
    peer = st.browser.peers.get(session_id)
    return 0 if peer is None or mid is None else peer.frame_count(mid)


def _effective(st, sub: str) -> TrackConfig:
    return next(e.effective for e in st.of(TrackStateEvent, subscription_id=sub) if e.effective is not None)


def _active(st, sub: str) -> bool:
    return bool(st.of(TrackStateEvent, subscription_id=sub, state="ACTIVE"))


async def _ready(st, session_id: str, sub: str, frames: int = 5, limit_s: float = 10) -> str:
    await eventually(lambda: _frames(st, session_id, _mid(st, session_id, sub)) >= frames, limit_s)
    return _mid(st, session_id, sub)


# ---- T4.1 --------------------------------------------------------------------------------------------------


async def test_single_track_first_frame_caps_and_mapping():
    """T4.1: first frame <= 2 s after the answer; decoded caps = effective config; mapping = real MID."""
    async with media_stack() as st:
        sid, _ = await _source(st)
        sub = await st.service.subscribe("s1", sid, LOW)
        mid = await _ready(st, "s1", sub)
        await eventually(lambda: _active(st, sub), 5)
        peer = st.browser.peer("s1")
        offer_index = next(i for i, o in enumerate(peer.offers) if sub in o.mid_mapping)
        answered = peer.answer_times[offer_index]
        ttff = peer.first_frame_after(mid, answered) - answered
        snap = await st.snapshot()
        await asyncio.sleep(2.0)
        fps = peer.fps(mid, 2.0)
        print(
            f"ttff after answer={ttff:.2f}s size={peer.size(mid)} fps={fps:.1f} "
            f"offers={len(_offers(st, 's1'))}"
        )
        assert ttff <= 2.0
        assert _effective(st, sub) == LOW
        assert peer.size(mid) == (LOW.width, LOW.height)
        assert abs(fps - LOW.fps) <= 0.1 * LOW.fps
        assert snap["tracks"][sub]["mid"] == mid
        assert mid in peer.mids()  # the browser's transceiver carries the same MID
        assert len(_offers(st, "s1")) == 1  # on-negotiation-needed no longer doubles the first offer


# ---- T4.2 --------------------------------------------------------------------------------------------------

SIZES = [(640, 360), (800, 450), (960, 540), (1280, 720)]


async def test_four_tracks_one_session_bundle_routing_and_hot_add():
    """T4.2: 4 rapid subscribes -> <= 4 offers, 4 m-lines in one BUNDLE, each MID shows its own source,
    every track has frames <= 3 s; a 5th track added live costs the others no gap > 500 ms."""
    async with media_stack() as st:
        sources = [
            await _source(st, w, h, 25, pattern)
            for (w, h), pattern in zip(SIZES, ["ball", "smpte", "snow", "pinwheel"], strict=True)
        ]
        t0 = time.monotonic()
        subs = await asyncio.gather(
            *(st.service.subscribe("s1", sid, TrackConfig(1920, 1080, 15, 800)) for sid, _ in sources)
        )
        mids = [await _ready(st, "s1", sub, limit_s=10) for sub in subs]
        all_frames_s = time.monotonic() - t0
        peer = st.browser.peer("s1")
        offers = _offers(st, "s1")
        last = offers[-1].sdp
        bundle = re.search(r"a=group:BUNDLE ([^\r\n]+)", last).group(1).split()
        routed = [peer.size(mid) == size for mid, size in zip(mids, SIZES, strict=True)]
        print(
            f"offers={len(offers)} m-lines={last.count('m=video')} bundle={bundle} routed={routed} "
            f"all frames in {all_frames_s:.2f}s"
        )
        assert len(offers) <= 4
        assert last.count("m=video") == 4 and sorted(bundle) == sorted(mids)
        assert all(routed)
        assert all_frames_s <= 3.0

        hot = time.monotonic()
        fifth = await st.service.subscribe("s1", sources[0][0], TrackConfig(320, 180, 15, 300))
        await _ready(st, "s1", fifth)
        gaps = [peer.max_gap(mid, hot) for mid in mids]
        print(f"5th track: gaps of the other 4 while it was added: {[round(g, 3) for g in gaps]}")
        assert max(gaps) <= 0.5
        assert peer.size(_mid(st, "s1", fifth)) == (320, 180)
        assert not st.of(EngineErrorEvent) and not peer.bus_errors


# ---- T4.3 --------------------------------------------------------------------------------------------------


async def test_unsubscribe_stops_mid_and_releases_budget():
    """T4.3: unsubscribed MID silent <= 1 s, sibling fps +-10%, budget drops by exactly that track."""
    async with media_stack() as st:
        sid, _ = await _source(st)
        a = await st.service.subscribe("s1", sid, LOW)
        b = await st.service.subscribe("s1", sid, TrackConfig(320, 180, 10, 200))
        mid_a, mid_b = await _ready(st, "s1", a), await _ready(st, "s1", b)
        before = (await st.snapshot())["budget"]
        await st.service.unsubscribe(a)
        stopped_at = time.monotonic()
        after = (await st.snapshot())["budget"]
        await asyncio.sleep(2.5)
        peer = st.browser.peer("s1")
        silent_after = peer.last_arrival(mid_a) - stopped_at
        fps_b = peer.fps(mid_b, 2.0)
        print(
            f"last frame on unsubscribed mid {silent_after:+.2f}s after unsubscribe; sibling fps={fps_b:.1f}"
        )
        assert silent_after <= 1.0
        assert abs(fps_b - 10) <= 1.0
        eff = _effective(st, a)
        assert before["pixel_rate"] - after["pixel_rate"] == eff.width * eff.height * eff.fps
        assert before["bitrate_kbps"] - after["bitrate_kbps"] == eff.bitrate_kbps
        assert before["encoders"] - after["encoders"] == 1


async def test_close_session_returns_to_baseline_and_is_idempotent():
    """T4.3: close_session removes webrtcbin and every track; elements and budget back to baseline."""
    async with media_stack() as st:
        sid, _ = await _source(st)
        baseline = await st.snapshot()
        subs = [await st.service.subscribe("s1", sid, LOW) for _ in range(3)]
        for sub in subs:
            await _ready(st, "s1", sub)
        await st.service.close_session("s1")
        await st.service.close_session("s1")  # idempotent
        await st.call(st.engine.remove_track, subs[0])  # a late unsubscribe after the close
        after = await st.snapshot()
        print(f"elements {baseline['elements']} -> {after['elements']}, budget {after['budget']}")
        assert after["elements"] == baseline["elements"]
        assert after["sessions"] == {} and after["tracks"] == {}
        assert after["budget"] == baseline["budget"]
        assert st.of(SessionStateEvent, session_id="s1", state="CLOSED")
        assert {e.subscription_id for e in st.of(TrackStateEvent, state="CLOSED")} == set(subs)


async def test_fifty_subscribe_cycles_on_one_session():
    """T4.3: 50 subscribe/unsubscribe cycles: 0 errors, m-lines bounded by the peak concurrency (2)."""
    async with media_stack() as st:
        sid, _ = await _source(st)
        anchor = await st.service.subscribe("s1", sid, TrackConfig(320, 180, 10, 200))
        await _ready(st, "s1", anchor)
        for _ in range(50):
            sub = await st.service.subscribe("s1", sid, LOW)
            await _ready(st, "s1", sub, frames=1)
            await st.service.unsubscribe(sub)
            await st.call(st.engine.remove_track, sub)  # double remove is a no-op
        snap = await st.snapshot()
        last = _offers(st, "s1")[-1].sdp
        print(
            f"slots={snap['sessions']['s1']['slots']} m-lines={last.count('m=video')} "
            f"offers={len(_offers(st, 's1'))}"
        )
        assert snap["sessions"]["s1"]["slots"] == 2 and last.count("m=video") == 2
        assert not st.of(EngineErrorEvent) and not st.of(TrackStateEvent, state="FAILED")
        assert not st.browser.peer("s1").bus_errors and not st.browser.errors
        assert st.browser.peer("s1").last_arrival(_mid(st, "s1", anchor)) > time.monotonic() - 1
        # A live browser never trips the silence check (it sends RTCP about every second).
        assert not st.of(SessionStateEvent, session_id="s1", state="DISCONNECTED")


# ---- T4.4 --------------------------------------------------------------------------------------------------


async def test_admission_rejects_over_budget_without_touching_graph():
    """T4.4: limit = 2 x 720p15; the 3rd subscribe raises to the caller and the graph is unchanged."""
    # Two 720p15 tracks plus a little headroom, so a tiny third track still fits but a third HD one does not.
    settings = dataclasses.replace(TEST_SETTINGS, budget_pixel_rate=2 * 1280 * 720 * 15 + 50_000)
    async with media_stack(settings) as st:
        sid, _ = await _source(st)
        hd = TrackConfig(1280, 720, 15, 1500)
        for _ in range(2):
            await _ready(st, "s1", await st.service.subscribe("s1", sid, hd))
        before = await st.snapshot()
        with pytest.raises(MediaBudgetExceededError):
            await st.service.subscribe("s1", sid, hd)
        after = await st.snapshot()
        assert after["elements"] == before["elements"]
        assert after["tracks"].keys() == before["tracks"].keys()
        assert after["sessions"]["s1"]["slots"] == before["sessions"]["s1"]["slots"]
        assert after["budget"] == before["budget"]
        # A smaller track that fits is still admitted.
        await _ready(st, "s1", await st.service.subscribe("s1", sid, TrackConfig(64, 36, 5, 100)), frames=1)


async def test_oversized_request_is_clamped_to_source():
    """T4.4: a 4K60 request on a 1080p30 source is served as 1080p30 within the bitrate ceiling."""
    async with media_stack() as st:
        sid, _ = await _source(st, 1920, 1080, 30)
        sub = await st.service.subscribe("s1", sid, TrackConfig(3840, 2160, 60, 50_000))
        mid = await _ready(st, "s1", sub)
        eff = _effective(st, sub)
        print(f"4K60 request -> effective {eff}")
        assert (eff.width, eff.height, eff.fps) == (1920, 1080, 30)
        assert eff.bitrate_kbps <= TEST_SETTINGS.max_bitrate_kbps
        assert st.browser.peer("s1").size(mid) == (1920, 1080)


# ---- T4.5 --------------------------------------------------------------------------------------------------


async def test_session_connected_then_disconnected():
    """T4.5: SessionStateEvent CONNECTED <= 2 s after subscribe; DISCONNECTED/FAILED <= 10 s after the
    browser goes away."""
    async with media_stack() as st:
        sid, _ = await _source(st)
        t0 = time.monotonic()
        await st.service.subscribe("s1", sid, LOW)
        await eventually(lambda: st.of(SessionStateEvent, session_id="s1", state="CONNECTED"), 5)
        connected_s = time.monotonic() - t0
        peer = st.browser.peer("s1")
        await asyncio.to_thread(peer.close)
        t1 = time.monotonic()

        def gone() -> list[SessionStateEvent]:
            events = st.of(SessionStateEvent, session_id="s1")
            return [e for e in events if e.state in ("DISCONNECTED", "FAILED")]

        try:
            await eventually(gone, 15, interval_s=0.1)
        finally:
            print(
                f"connected after {connected_s:.2f}s; "
                f"disconnect seen after {time.monotonic() - t1:.2f}s: {gone()}"
            )
        assert connected_s <= 2.0
        assert time.monotonic() - t1 <= 10.0
        assert "no packets from the peer" in gone()[0].message


async def test_track_stall_and_recovery_events():
    """T4.5: a stalled source puts its ACTIVE track into message="stalled" <= track_stall_s + 1 s, and a
    recovery clears it."""
    async with media_stack() as st:
        sid, url = await _source(st)
        sub = await st.service.subscribe("s1", sid, LOW)
        await _ready(st, "s1", sub)
        await eventually(lambda: _active(st, sub), 5)
        stalled = lambda: st.of(TrackStateEvent, subscription_id=sub, state="ACTIVE", message="stalled")  # noqa: E731
        t0 = time.monotonic()
        st.ingest.stall(url)
        await eventually(stalled, 5)
        stall_s = time.monotonic() - t0
        n_active = len(st.of(TrackStateEvent, subscription_id=sub, state="ACTIVE"))
        st.ingest.resume(url)
        t1 = time.monotonic()
        await eventually(
            lambda: (
                len(st.of(TrackStateEvent, subscription_id=sub, state="ACTIVE", message=None)) >= 2
                and len(st.of(TrackStateEvent, subscription_id=sub, state="ACTIVE")) > n_active
            ),
            10,
        )
        print(f"stalled reported after {stall_s:.2f}s, cleared {time.monotonic() - t1:.2f}s after resume")
        assert stall_s <= TEST_SETTINGS.track_stall_s + 1.0


# ---- T2.1 teardown + cross-cutting rules -------------------------------------------------------------------


def _plain(value, path="event") -> None:
    """Recursively assert a value is made of primitives / events DTOs only (threading doc §2, §7)."""
    if value is None or isinstance(value, str | int | float | bool | uuid.UUID | enum.Enum):
        return
    if isinstance(value, dict):
        for k, v in value.items():
            _plain(k, f"{path}.key")
            _plain(v, f"{path}[{k!r}]")
        return
    if isinstance(value, list | tuple | set):
        for i, v in enumerate(value):
            _plain(v, f"{path}[{i}]")
        return
    if dataclasses.is_dataclass(value) and type(value).__module__ == "app.media.events":
        for f in dataclasses.fields(value):
            _plain(getattr(value, f.name), f"{path}.{f.name}")
        return
    raise AssertionError(f"{path} carries a non-plain value: {type(value)!r}")


async def test_graph_mutations_on_glib_thread_plain_events_and_fast_teardown(monkeypatch):
    """Rules 1/4 of the threading doc and T2.1: every link/add/remove/set_state runs on the GLib thread,
    events and snapshots carry no Gst objects, and teardown of 4 sources + 8 tracks takes <= 2 s."""
    threads: dict[str, set[int]] = {}

    def spy(cls, name):
        original = getattr(cls, name)

        def wrapper(self, *args, **kwargs):
            threads.setdefault(f"{cls.__name__}.{name}", set()).add(threading.get_ident())
            return original(self, *args, **kwargs)

        monkeypatch.setattr(cls, name, wrapper)

    for cls, name in [
        (Gst.Pad, "link"),
        (Gst.Pad, "unlink"),
        (Gst.Element, "link"),
        (Gst.Element, "set_state"),
        (Gst.Bin, "add"),
        (Gst.Bin, "remove"),
    ]:
        spy(cls, name)

    async with media_stack() as st:
        sources = [await _source(st, w, h) for w, h in SIZES]
        subs = []
        for session in ("s1", "s2"):
            for sid, _ in sources:
                subs.append((session, await st.service.subscribe(session, sid, LOW)))
        for session, sub in subs:
            await _ready(st, session, sub, frames=1)
        snap = await st.snapshot()
        t0 = time.monotonic()
        await st.call(st.engine.teardown)
        teardown_s = time.monotonic() - t0
        glib = st.bridge._thread.ident  # noqa: SLF001
        # The FakeBrowser's peers are closed from a worker thread by the fixture, after this check.
        off_thread = {k: v - {glib} for k, v in threads.items() if v - {glib}}
        print(
            f"teardown of 4 sources + 8 tracks + 2 sessions: {teardown_s:.2f}s; calls per method: "
            f"{ {k: len(v) for k, v in threads.items()} }"
        )
        assert teardown_s <= 2.0
        assert not off_thread, off_thread
        for i, event in enumerate(st.events):
            _plain(event, f"events[{i}]")
        _plain(snap, "snapshot")


async def test_concurrent_subscribe_burst_on_one_source():
    """16 subscribes on one camera fired at once (e.g. many viewers opening it together): every track
    reaches ACTIVE and keeps its fps, and the shared source keeps decoding. Guards the attach path
    (one branch per command, RECONFIGURE stopped at each TrackBin) against tee-wide stalls."""
    async with media_stack() as st:
        sid, _ = await _source(st, fps=25)
        cfg = TrackConfig(320, 180, 5, 150)
        subs = await asyncio.gather(*[st.service.subscribe(f"s{i % 2}", sid, cfg) for i in range(16)])
        for sub in subs:
            await eventually(lambda sub=sub: _active(st, sub), 10)
        tracks = st.engine._tracks  # noqa: SLF001
        before = {sub: tracks[sub].bin.counters.frames for sub in subs}
        await asyncio.sleep(4.0)
        rates = {sub: (tracks[sub].bin.counters.frames - before[sub]) / 4.0 for sub in subs}
        decode = st.bridge.read_stats()[str(sid)]["decode_fps"]
        print(
            f"burst of 16: track fps min {min(rates.values()):.2f} max {max(rates.values()):.2f}, "
            f"decode {decode}"
        )
        assert all(abs(r - 5) <= 0.5 for r in rates.values()), rates
        assert decode >= 22.5
