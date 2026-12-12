"""Real RTSP cameras from MediaMTX (plan T2.2, T2.3 RTSP criteria). Marker `rtsp`: skipped without streams.

Run with `make up && make stream start N=4` first. The publisher-drop test kicks a publisher through the
MediaMTX API, so it only runs on a path named in RTSP_KICK_PATH whose ffmpeg restarts by itself
(`make stream start <name> RESTART=1`): it must never take down a stream someone else is watching.
"""

import json
import os
import time
import urllib.request

import pytest

pytest.importorskip("gi")

from app.core.enums import ChannelState  # noqa: E402
from app.media.events import EngineErrorEvent, SourceStateEvent, TrackConfig  # noqa: E402
from tests.media._gst_util import media_stack, new_source_id  # noqa: E402
from tests.media._util import eventually  # noqa: E402
from tests.media.conftest import MEDIAMTX_API, RTSP_BASE, live_rtsp_paths  # noqa: E402

pytestmark = pytest.mark.rtsp


def _decode_fps(st, sid) -> float:
    return st.bridge.read_stats().get(str(sid), {}).get("decode_fps", 0.0)


async def test_four_rtsp_cameras_connect_and_decode():
    """T2.2: CONNECTED <= 3 s for each of 4 cameras; every camera decodes with a known size and rate."""
    paths = live_rtsp_paths()[:4]
    if len(paths) < 4:
        pytest.skip(f"needs 4 live MediaMTX paths, have {paths}")
    async with media_stack() as st:
        sids = {}
        t0 = time.monotonic()
        for path in paths:
            sid = new_source_id()
            sids[path] = sid
            await st.service.add_source(sid, f"{RTSP_BASE}/{path}")
        connect_s = {}
        for path, sid in sids.items():
            await eventually(
                lambda sid=sid: st.of(SourceStateEvent, source_id=sid, state=ChannelState.CONNECTED), 5
            )
            connect_s[path] = round(
                st.of(SourceStateEvent, source_id=sid, state=ChannelState.CONNECTED)[0].ts, 3
            )
        await eventually(lambda: all(_decode_fps(st, s) > 0 for s in sids.values()), 5)
        await eventually(lambda: all(st.engine._sources[s].info is not None for s in sids.values()), 5)  # noqa: SLF001
        snap = await st.snapshot()
        elapsed = {p: round(ts - (time.time() - (time.monotonic() - t0)), 2) for p, ts in connect_s.items()}
        info = {p: snap["sources"][str(s)]["info"] for p, s in sids.items()}
        fps = {p: round(_decode_fps(st, s), 1) for p, s in sids.items()}
        print(f"connected after (s): {elapsed}; info: {info}; decode_fps: {fps}")
        assert all(v <= 3.0 for v in elapsed.values())
        assert all(i[0] > 0 and i[1] > 0 for i in info.values())
        assert not st.of(EngineErrorEvent)


def _kick_publisher(path: str) -> None:
    with urllib.request.urlopen(f"{MEDIAMTX_API}/v3/rtspsessions/list", timeout=2) as resp:  # noqa: S310
        sessions = json.load(resp)["items"]
    ids = [s["id"] for s in sessions if s.get("path") == path and s.get("state") == "publish"]
    assert ids, f"no publisher on {path}"
    req = urllib.request.Request(f"{MEDIAMTX_API}/v3/rtspsessions/kick/{ids[0]}", method="POST")
    urllib.request.urlopen(req, timeout=2).close()  # noqa: S310


async def test_rtsp_publisher_drop_reconnects_and_counts_once():
    """T2.3: camera stream stops -> RECONNECTING <= 6 s; back -> CONNECTED, reconnect_count +1; the other
    cameras keep decoding within +-10%; a track on the dropped camera resumes without a new offer."""
    path = os.environ.get("RTSP_KICK_PATH")
    paths = live_rtsp_paths()
    if not path or path not in paths or len(paths) < 2:
        pytest.skip("set RTSP_KICK_PATH to a live path started with `make stream start <name> RESTART=1`")
    other_path = next(p for p in paths if p != path)
    async with media_stack() as st:
        sid, other = new_source_id(), new_source_id()
        await st.service.add_source(sid, f"{RTSP_BASE}/{path}")
        await st.service.add_source(other, f"{RTSP_BASE}/{other_path}")
        for s in (sid, other):
            await eventually(
                lambda s=s: st.of(SourceStateEvent, source_id=s, state=ChannelState.CONNECTED), 5
            )
        sub = await st.service.subscribe("s1", sid, TrackConfig(640, 360, 10, 500))
        await eventually(
            lambda: "s1" in st.browser.peers and st.browser.peer("s1").frame_count("video0") > 5, 10
        )
        await eventually(lambda: _decode_fps(st, other) > 0, 5)
        other_fps_before = _decode_fps(st, other)
        offers_before = len(st.browser.peer("s1").offers)

        t0 = time.monotonic()
        _kick_publisher(path)
        await eventually(lambda: st.of(SourceStateEvent, source_id=sid, state=ChannelState.RECONNECTING), 10)
        detect_s = time.monotonic() - t0
        other_fps_during = _decode_fps(st, other)
        connected = len(st.of(SourceStateEvent, source_id=sid, state=ChannelState.CONNECTED))
        await eventually(
            lambda: len(st.of(SourceStateEvent, source_id=sid, state=ChannelState.CONNECTED)) > connected, 30
        )
        back_s = time.monotonic() - t0
        t1 = time.monotonic()
        peer = st.browser.peer("s1")
        await eventually(lambda: peer.first_frame_after("video0", t1) is not None, 10)
        status = st.service._status.get(sid, enabled=True)  # noqa: SLF001
        print(
            f"RECONNECTING after {detect_s:.2f}s, CONNECTED again after {back_s:.2f}s, "
            f"reconnect_count={status.reconnect_count}, "
            f"other decode_fps {other_fps_before:.1f}->{other_fps_during:.1f}"
        )
        assert detect_s <= 6.0
        assert status.reconnect_count == 1
        assert abs(other_fps_during - other_fps_before) <= 0.1 * other_fps_before
        assert len(peer.offers) == offers_before
        assert (await st.snapshot())["tracks"][sub]["state"] == "ACTIVE"
