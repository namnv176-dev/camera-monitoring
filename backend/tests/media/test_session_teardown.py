"""Tearing down tracks and sessions whose peer connection never finished DTLS.

webrtcbin's transportsendbin holds outgoing RTP behind a blocking pad probe until the DTLS handshake sets
the SRTP key. A browser that leaves mid-handshake (tab closed, WS reconnect while the camera list changes)
leaves that probe in place for good. Before the fix, the TrackBin streaming threads parked in it while
holding their pad stream locks, every track of the session reported "stalled", and closing the session
set the TrackBins to NULL first: the GLib thread then waited on those stream locks forever and the whole
engine went STALLED until the process restarted.
"""

import asyncio

import pytest

pytest.importorskip("gi")

from app.core.enums import ChannelState  # noqa: E402
from app.media.bridge import BridgeState  # noqa: E402
from app.media.events import SessionStateEvent, SourceStateEvent, TrackConfig, TrackStateEvent  # noqa: E402
from tests.media._gst_util import make_test_url, media_stack, new_source_id  # noqa: E402
from tests.media._util import eventually  # noqa: E402

LOW = TrackConfig(640, 360, 15, 500)
# Long enough for an unguarded branch to fill its queue and park in the DTLS block (it took < 1 s in the
# reproduction), short enough to keep the test fast.
FLOW_S = 2.0


async def _sources(st, n: int) -> list:
    ids = []
    for pattern in ["ball", "smpte", "snow", "pinwheel"][:n]:
        sid = new_source_id()
        await st.service.add_source(sid, make_test_url(pattern, 1280, 720, 25))
        ids.append(sid)
    for sid in ids:
        connected = {"source_id": sid, "state": ChannelState.CONNECTED}
        await eventually(lambda c=connected: st.of(SourceStateEvent, **c), 5)
        await eventually(lambda sid=sid: st.engine._sources[sid].info is not None, 5)  # noqa: SLF001
    return ids


async def _tracks_without_dtls(st, n: int) -> list[str]:
    """n tracks in session s1, answered but with no ICE exchanged, encoders producing for FLOW_S."""
    st.browser.ice_enabled = False
    subs = [await st.service.subscribe("s1", sid, LOW) for sid in await _sources(st, n)]
    await eventually(lambda: "s1" in st.browser.peers and st.browser.peers["s1"].answers >= 1, 5)
    tracks = st.engine._tracks  # noqa: SLF001
    await eventually(lambda: all(tracks[s].bin.counters.frames > 0 for s in subs), 5)
    await asyncio.sleep(FLOW_S)
    return subs


def _assert_engine_alive(st) -> None:
    assert st.bridge.state is BridgeState.RUNNING
    assert st.bridge.heartbeat_age() < 1.0


async def test_close_session_before_dtls_does_not_hang_the_glib_thread():
    async with media_stack() as st:
        subs = await _tracks_without_dtls(st, 4)
        assert not st.of(SessionStateEvent, session_id="s1", state="CONNECTED")
        # Not ACTIVE: nothing can reach the browser before DTLS, so claiming the track plays is wrong.
        assert not any(st.of(TrackStateEvent, subscription_id=s, state="ACTIVE") for s in subs)
        # The encoders keep producing behind the gate, so no track reports a stall either.
        assert not any(e.message == "stalled" for e in st.of(TrackStateEvent))

        await asyncio.wait_for(st.service.close_session("s1"), 4)

        _assert_engine_alive(st)
        snap = await st.snapshot()
        assert snap["tracks"] == {}
        for s in subs:
            await eventually(lambda s=s: st.of(TrackStateEvent, subscription_id=s, state="CLOSED"), 2)


async def test_unsubscribe_before_dtls_does_not_hang_the_glib_thread():
    async with media_stack() as st:
        first, second = await _tracks_without_dtls(st, 2)

        await asyncio.wait_for(st.service.unsubscribe(first), 4)
        _assert_engine_alive(st)
        assert first not in (await st.snapshot())["tracks"]

        await asyncio.wait_for(st.service.close_session("s1"), 4)
        _assert_engine_alive(st)
        assert (await st.snapshot())["tracks"] == {}
        assert st.of(TrackStateEvent, subscription_id=second, state="CLOSED")


async def test_track_is_active_only_after_the_peer_connection_is_connected():
    async with media_stack() as st:
        (sid,) = await _sources(st, 1)
        sub = await st.service.subscribe("s1", sid, LOW)
        await eventually(lambda: st.of(TrackStateEvent, subscription_id=sub, state="ACTIVE"), 10)
        connected = st.events.index(st.of(SessionStateEvent, session_id="s1", state="CONNECTED")[0])
        active = st.events.index(st.of(TrackStateEvent, subscription_id=sub, state="ACTIVE")[0])
        assert connected < active
        # The gate opened: the browser decodes frames of this track.
        peer = st.browser.peer("s1")
        await eventually(lambda: any(peer.frame_count(m) >= 5 for m in peer.mids() if m), 5)
