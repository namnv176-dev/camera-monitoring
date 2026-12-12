"""M2: SourceBin lifecycle, watchdog and reconnect (plan T2.1-T2.4; stream doc §4.1, threading doc §4.7)."""

import asyncio
import time

import pytest

pytest.importorskip("gi")

from app.core.enums import ChannelState  # noqa: E402
from app.media.events import EngineErrorEvent, SdpOfferEvent, SourceStateEvent, TrackConfig  # noqa: E402
from tests.media._gst_util import TEST_SETTINGS, make_test_url, media_stack, new_source_id, thread_count  # noqa: E402
from tests.media._util import eventually  # noqa: E402


def states(stack, sid) -> list[ChannelState]:
    return [e.state for e in stack.of(SourceStateEvent, source_id=sid)]


async def test_engine_start_teardown_idempotent():
    """T2.1: lifecycle on the GLib thread; teardown twice is harmless."""
    async with media_stack() as st:
        snap = await st.snapshot()
        assert snap["elements"] == 0
        await st.call(st.engine.teardown)
        await st.call(st.engine.teardown)
        await st.call(st.engine.start)  # restartable after teardown


async def test_engine_commands_refuse_other_threads():
    """Rule §8: every public engine method asserts the GLib thread."""
    async with media_stack() as st:
        with pytest.raises(RuntimeError, match="GLib thread"):
            st.engine.add_source(new_source_id(), make_test_url())
        with pytest.raises(RuntimeError, match="GLib thread"):
            st.engine.snapshot()


async def test_source_connects_and_reports_decode_fps():
    """T2.2: CONNECTED <= 2 s; decode_fps = 25 +-10% after 3 s; stats cell cleared on remove."""
    async with media_stack() as st:
        sid = new_source_id()
        t0 = time.monotonic()
        await st.service.add_source(sid, make_test_url("ball", 1280, 720, 25))
        await eventually(lambda: ChannelState.CONNECTED in states(st, sid), 2.0)
        connect_s = time.monotonic() - t0
        await asyncio.sleep(3.0)
        stats = st.bridge.read_stats()[str(sid)]
        print(f"connect={connect_s:.2f}s stats={stats}")
        assert abs(stats["decode_fps"] - 25) <= 2.5
        snap = await st.snapshot()
        assert snap["sources"][str(sid)]["info"] == (1280, 720, 25, 1)
        await st.service.remove_source(sid)
        assert str(sid) not in st.bridge.read_stats()
        await st.service.remove_source(sid)  # idempotent


async def test_add_remove_cycles_do_not_leak():
    """T2.2: 20 add/remove cycles -> element count and OS threads back to baseline, no errors."""
    async with media_stack() as st:
        warm = new_source_id()
        await st.service.add_source(warm, make_test_url())
        await eventually(lambda: ChannelState.CONNECTED in states(st, warm), 3)
        await st.service.remove_source(warm)
        await asyncio.sleep(0.3)
        base_elements = (await st.snapshot())["elements"]
        base_threads = thread_count()
        for _ in range(20):
            sid = new_source_id()
            await st.service.add_source(sid, make_test_url("snow", 640, 360, 30))
            await eventually(lambda sid=sid: ChannelState.CONNECTED in states(st, sid), 3)
            await st.service.remove_source(sid)
        await asyncio.sleep(0.5)
        snap = await st.snapshot()
        print(f"elements {base_elements}->{snap['elements']} threads {base_threads}->{thread_count()}")
        assert snap["elements"] == base_elements
        assert abs(thread_count() - base_threads) <= 2
        assert not st.of(EngineErrorEvent)


async def test_stall_reconnect_backoff_and_recovery():
    """T2.3: stall -> RECONNECTING <= timeout+1 s; retries follow the backoff; DISCONNECTED after N;
    resume -> CONNECTED <= current backoff + 2 s; a sibling source keeps its decode FPS."""
    s = TEST_SETTINGS
    async with media_stack() as st:
        sid, other = new_source_id(), new_source_id()
        url = make_test_url("ball", 640, 360, 25)
        await st.service.add_source(sid, url)
        await st.service.add_source(other, make_test_url("snow", 640, 360, 25))
        await eventually(lambda: ChannelState.CONNECTED in states(st, sid), 3)
        await eventually(lambda: ChannelState.CONNECTED in states(st, other), 3)
        await asyncio.sleep(1.5)

        t_stall = time.monotonic()
        st.ingest.stall(url)
        await eventually(lambda: ChannelState.RECONNECTING in states(st, sid), s.no_frame_timeout_s + 1.0)
        detect_s = time.monotonic() - t_stall
        # stay stalled across N attempts -> exactly one DISCONNECTED; then two more capped retries
        await eventually(lambda: ChannelState.DISCONNECTED in states(st, sid), 15)
        await eventually(lambda: len([u for u, _ in st.ingest.build_times if u == url]) >= 6, 15)
        other_fps = st.bridge.read_stats()[str(other)]["decode_fps"]

        attempts = [t for u, t in st.ingest.build_times if u == url]
        deltas = [round(b - a, 2) for a, b in zip(attempts, attempts[1:], strict=False)]
        # attempt k (k>=1) starts no_frame_timeout + backoff(k-1) after the previous one started
        expected = [
            s.no_frame_timeout_s + min(s.backoff_max_s, s.backoff_initial_s * 2**k)
            for k in range(len(deltas))
        ]
        print(f"detect={detect_s:.2f}s deltas={deltas} expected={expected} sibling decode_fps={other_fps}")
        # the first delta includes the time CONNECTED before the stall: skip it
        for got, want in zip(deltas[1:], expected[1:], strict=True):
            assert abs(got - want) <= 0.5, (deltas, expected)
        assert abs(other_fps - 25) <= 2.5

        t_resume = time.monotonic()
        st.ingest.resume(url)
        n_connected = states(st, sid).count(ChannelState.CONNECTED)
        await eventually(
            lambda: states(st, sid).count(ChannelState.CONNECTED) > n_connected, s.backoff_max_s + 3
        )
        print(f"recovered in {time.monotonic() - t_resume:.2f}s; states={states(st, sid)}")
        assert states(st, sid).count(ChannelState.DISCONNECTED) == 1
        assert st.service._status.get(sid, True).reconnect_count == 1  # noqa: SLF001


async def test_update_source_keeps_track_and_session():
    """T2.4: hot URL change rebuilds only the ingest: frames resume <= 3 s, no new offer."""
    async with media_stack() as st:
        sid = new_source_id()
        await st.service.add_source(sid, make_test_url("ball", 1280, 720, 25))
        await eventually(lambda: ChannelState.CONNECTED in states(st, sid), 3)
        await st.service.subscribe("s1", sid, TrackConfig(640, 360, 10, 400))
        await eventually(
            lambda: "s1" in st.browser.peers and st.browser.peer("s1").frame_count("video0") > 3, 10
        )
        await asyncio.sleep(1.0)
        offers = len(st.of(SdpOfferEvent))
        rev = (await st.snapshot())["sessions"]["s1"]["revision"]
        t0 = time.monotonic()
        await st.service.update_source(sid, make_test_url("snow", 1280, 720, 25))
        await eventually(lambda: st.browser.peer("s1").first_frame_after("video0", t0 + 0.05) is not None, 3)
        resumed = st.browser.peer("s1").first_frame_after("video0", t0 + 0.05) - t0
        print(f"frames resumed {resumed:.2f}s after update_source; states={states(st, sid)}")
        assert ChannelState.RESTARTING in states(st, sid)
        await eventually(lambda: states(st, sid)[-1] is ChannelState.CONNECTED, 3)
        assert len(st.of(SdpOfferEvent)) == offers
        assert (await st.snapshot())["sessions"]["s1"]["revision"] == rev


async def test_end_of_stream_from_camera_reconnects_without_killing_tracks():
    """An ingest EOS (rtspsrc when the camera ends the session) must stop at the tee: the source
    reconnects at once and the track keeps streaming on the same session, without a new offer."""
    async with media_stack() as st:
        sid = new_source_id()
        url = make_test_url("ball", 1280, 720, 25)
        await st.service.add_source(sid, url)
        await eventually(lambda: ChannelState.CONNECTED in states(st, sid), 3)
        await st.service.subscribe("s1", sid, TrackConfig(640, 360, 10, 400))
        await eventually(
            lambda: "s1" in st.browser.peers and st.browser.peer("s1").frame_count("video0") > 3, 10
        )
        offers = len(st.browser.peer("s1").offers)
        t0 = time.monotonic()
        await st.call(st.ingest.end, url)  # sent from the GLib thread, like a streaming-side EOS
        await eventually(lambda: ChannelState.RECONNECTING in states(st, sid), 2)
        detect_s = time.monotonic() - t0
        await eventually(lambda: states(st, sid)[-1] is ChannelState.CONNECTED, 5)
        t1 = time.monotonic()
        await eventually(lambda: st.browser.peer("s1").first_frame_after("video0", t1) is not None, 5)
        resumed_s = st.browser.peer("s1").first_frame_after("video0", t1) - t0
        print(f"EOS -> RECONNECTING after {detect_s:.2f}s; browser frames again {resumed_s:.2f}s after EOS")
        assert detect_s < TEST_SETTINGS.no_frame_timeout_s  # from the EOS itself, not the watchdog
        assert len(st.browser.peer("s1").offers) == offers
        assert not st.browser.peer("s1").bus_errors
