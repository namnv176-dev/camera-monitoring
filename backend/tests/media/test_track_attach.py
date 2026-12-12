"""M3 / T3.3: attaching and detaching TrackBins on a live Raw Tee (stream doc §6.1 steps 3-5, §6.2)."""

import asyncio
import ctypes
import time

import pytest

pytest.importorskip("gi")

from app.core.enums import ChannelState  # noqa: E402
from app.media import engine as engine_module  # noqa: E402
from app.media.events import EngineErrorEvent, SourceStateEvent, TrackConfig, TrackStateEvent  # noqa: E402
from tests.media._gst_util import make_test_url, media_stack, new_source_id, rss_mb  # noqa: E402
from tests.media._util import eventually  # noqa: E402

CYCLES = 300
RSS_EVERY = 25


def _frames(st, session_id: str, mid: str = "video0") -> int:
    peer = st.browser.peers.get(session_id)
    return 0 if peer is None else peer.frame_count(mid)


def _decode_fps(st, sid) -> float:
    return st.bridge.read_stats().get(str(sid), {}).get("decode_fps", 0.0)


def _retained_rss_mb() -> float:
    # glibc keeps freed heap pages mapped; trimming first makes RSS reflect memory that is still referenced,
    # so the delta measures leaks rather than allocator caching from x264's large per-encoder buffers.
    ctypes.CDLL("libc.so.6").malloc_trim(0)
    return rss_mb()


def _slope(points: list[tuple[int, float]]) -> float:
    n = len(points)
    mx = sum(x for x, _ in points) / n
    my = sum(y for _, y in points) / n
    return sum((x - mx) * (y - my) for x, y in points) / sum((x - mx) ** 2 for x, _ in points)


async def _connected_source(st, fps: int = 25):
    sid = new_source_id()
    await st.service.add_source(sid, make_test_url("ball", 1280, 720, fps))
    await eventually(lambda: st.of(SourceStateEvent, source_id=sid, state=ChannelState.CONNECTED), 5)
    # decode_fps comes from a 1 s sliding window; wait for it so later fps checks compare steady values.
    await eventually(lambda: abs(_decode_fps(st, sid) - fps) <= 0.1 * fps, 5)
    return sid


async def test_attach_detach_cycles_on_live_source():
    """300 attach/detach on a running source: no errors, decode_fps +-10%, elements back, RSS < 5 MB/100."""
    async with media_stack() as st:
        sid = await _connected_source(st)
        # An anchor track keeps the session (and its webrtcbin) alive, so the cycles measure only the
        # TrackBin/tee path and reuse the one parked transceiver slot each time.
        await st.service.subscribe("sess", sid, TrackConfig(320, 180, 10, 200))
        await eventually(lambda: _frames(st, "sess") > 3, 10)

        async def cycle() -> str:
            sub = await st.service.subscribe("sess", sid, TrackConfig(640, 360, 15, 500))
            # Detach only after the encoder produced output: the cycle must exercise a branch that frames
            # actually flowed through (encoder init + teardown), not an idle one.
            await eventually(lambda: st.engine._tracks[sub].bin.counters.frames > 0, 5)  # noqa: SLF001
            await st.service.unsubscribe(sub)
            return sub

        for _ in range(50):  # warm up allocator pools, thread stacks and lazily created GStreamer types
            await cycle()
        await asyncio.sleep(0.5)
        base = await st.snapshot()
        base_rss = _retained_rss_mb()
        source = st.engine._sources[sid]  # noqa: SLF001
        fps_samples: list[float] = []
        rss_samples: list[tuple[int, float]] = [(0, base_rss)]
        decoded0, t0 = source.counters.decoded_frames, time.monotonic()
        for i in range(1, CYCLES + 1):
            await cycle()
            if i % 10 == 0:
                fps_samples.append(_decode_fps(st, sid))
            if i % RSS_EVERY == 0:
                rss_samples.append((i, _retained_rss_mb()))
        elapsed = time.monotonic() - t0
        avg_fps = (source.counters.decoded_frames - decoded0) / elapsed
        await asyncio.sleep(0.5)
        after = await st.snapshot()
        growth = _retained_rss_mb() - base_rss
        # Two-point RSS deltas swing by +-10 MB as glibc arenas used by x264's threads fragment and release
        # (seen in smaps as 30 MB anonymous regions appearing and vanishing); the least-squares slope over
        # all samples is what a per-cycle leak would move.
        per_100 = _slope(rss_samples) * 100
        tee = (base["sources"][str(sid)]["tee_pads"], after["sources"][str(sid)]["tee_pads"])
        print(
            f"{CYCLES} cycles in {elapsed:.1f}s; elements {base['elements']}->{after['elements']}; "
            f"tee pads {tee[0]}->{tee[1]}; slots={after['sessions']['sess']['slots']}; "
            f"retained rss +{growth:.1f} MB, slope {per_100:.2f} MB/100 cycles; "
            f"decode_fps avg={avg_fps:.2f} windows={fps_samples}"
        )
        assert not st.of(EngineErrorEvent)
        assert not st.of(TrackStateEvent, state="FAILED")
        assert abs(avg_fps - 25) <= 2.5
        assert all(abs(f - 25) <= 2.5 for f in fps_samples)
        assert after["elements"] == base["elements"]
        assert tee[0] == tee[1]
        assert after["sessions"]["sess"]["slots"] == 2  # the anchor + one parked slot, reused every cycle
        assert per_100 < 5
        # The anchor track kept receiving frames throughout, and the receiver saw no stream errors.
        assert st.browser.peer("sess").last_arrival("video0") > time.monotonic() - 1
        assert not st.browser.peer("sess").bus_errors

        # After 350 reuses the slot's RTP stream (same SSRC, continued seqnum) still reaches the browser:
        # a restarted seqnum would be dropped by SRTP replay protection on the sender, and an inactive
        # round-trip of the transceiver would freeze the receiver (see PeerSession docstring).
        sub = await st.service.subscribe("sess", sid, TrackConfig(640, 360, 15, 500))
        mid = (await st.snapshot())["tracks"][sub]["mid"]
        received = _frames(st, "sess", mid)
        await eventually(lambda: _frames(st, "sess", mid) > received + 10, 10)


@pytest.mark.parametrize("fail_at", ["TrackBin -> webrtcbin", "tee -> TrackBin"])
@pytest.mark.parametrize("existing_session", [False, True])
async def test_failed_link_rolls_back_everything(monkeypatch, fail_at, existing_session):
    """A link failure mid-build leaves no tee pad, element, slot, session or budget behind."""
    async with media_stack() as st:
        sid = await _connected_source(st)
        if existing_session:
            await st.service.subscribe("sess", sid, TrackConfig(320, 180, 10, 200))
            await eventually(lambda: _frames(st, "sess") > 3, 10)
        before = await st.snapshot()

        real_check = engine_module._check_link  # noqa: SLF001

        def failing_check(result, what):
            if what == fail_at:
                raise RuntimeError(f"forced link failure at {what}")
            return real_check(result, what)

        monkeypatch.setattr(engine_module, "_check_link", failing_check)
        with pytest.raises(RuntimeError, match="forced link failure"):
            await st.service.subscribe("sess", sid, TrackConfig(640, 360, 15, 500))
        monkeypatch.setattr(engine_module, "_check_link", real_check)

        after = await st.snapshot()
        print(f"fail_at={fail_at!r} existing_session={existing_session}: before={before} after={after}")
        assert after["elements"] == before["elements"]
        assert after["sources"][str(sid)]["tee_pads"] == before["sources"][str(sid)]["tee_pads"]
        assert set(after["tracks"]) == set(before["tracks"])
        assert set(after["sessions"]) == set(before["sessions"])
        assert after["budget"] == before["budget"]
        failed = st.of(TrackStateEvent, state="FAILED")
        assert len(failed) == 1 and "forced link failure" in failed[0].message

        # The source and any existing track keep working, and a retry now succeeds.
        sub = await st.service.subscribe("sess", sid, TrackConfig(640, 360, 15, 500))
        assert sub in (await st.snapshot())["tracks"]
        assert abs(_decode_fps(st, sid) - 25) <= 2.5
