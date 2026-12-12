"""Definition-of-Done soak: 4 RTSP cameras, 2 sessions, 8 mixed-preset tracks for MEDIA_SOAK_S seconds.

Opt-in (it runs for minutes):

    make up && make stream start door office chair lpr
    docker compose --profile backend run --rm --no-deps -e MEDIA_ENABLED=false -e MEDIA_SOAK_S=600 \\
        -e SOAK_PATHS=door,office,chair,lpr backend uv run --no-sync pytest -s tests/media/test_soak.py

Pick paths MediaMTX can serve intact: with its default write queue (512 packets) it logs "reader is too
slow, discarding N frames" for the ~20 Mbps sample files with large I-frames (far.mp4), even to a bare
`rtspsrc ! fakesink`, and the resulting decode gaps would be blamed on the engine.

Pass criteria (plan DoD 1): every track's out_fps within +-10% of its effective fps in every 10 s window,
0 engine/bus errors, 0 source reconnects, RSS growth < 20 MB from the end of warm-up to the end.
"""

import asyncio
import ctypes
import dataclasses
import os
import time
import tracemalloc

import pytest

pytest.importorskip("gi")

from app.core.enums import ChannelState  # noqa: E402
from app.media.events import EngineErrorEvent, SessionStateEvent, SourceStateEvent, TrackStateEvent  # noqa: E402
from app.media.policy import PRESETS  # noqa: E402
from tests.media._gst_util import TEST_SETTINGS, media_stack, new_source_id, rss_mb  # noqa: E402
from tests.media._util import eventually  # noqa: E402
from tests.media.conftest import RTSP_BASE, live_rtsp_paths  # noqa: E402

pytestmark = pytest.mark.rtsp

SOAK_S = float(os.environ.get("MEDIA_SOAK_S", "0"))
# Opt-in: attribute Python-side memory growth by allocation site (slows per-buffer probes a little).
TRACEMALLOC = os.environ.get("SOAK_TRACEMALLOC") == "1"
WINDOW_S = 10.0
WARMUP_S = 30.0
# Session A and B view all four cameras with a different preset mix (8 tracks, LOW/MEDIUM/HIGH).
LAYOUT = {
    "A": ["HIGH", "MEDIUM", "LOW", "MEDIUM"],
    "B": ["LOW", "HIGH", "MEDIUM", "LOW"],
}


def _trimmed_rss() -> float:
    ctypes.CDLL("libc.so.6").malloc_trim(0)
    return rss_mb()


@pytest.mark.skipif(SOAK_S <= 0, reason="set MEDIA_SOAK_S to run the DoD soak")
async def test_dod_soak():
    wanted = [p for p in os.environ.get("SOAK_PATHS", "").split(",") if p]
    live = live_rtsp_paths()
    paths = [p for p in wanted if p in live] if wanted else live[:4]
    if len(paths) < 4:
        pytest.skip(f"needs 4 live paths, have {paths}")
    # Production timings (not the fast test ones): the soak must not trip on normal RTSP jitter.
    async with media_stack(settings=_production_like()) as st:
        sids = []
        for path in paths:
            sid = new_source_id()
            await st.service.add_source(sid, f"{RTSP_BASE}/{path}")
            sids.append(sid)
        for sid in sids:
            await eventually(
                lambda sid=sid: st.of(SourceStateEvent, source_id=sid, state=ChannelState.CONNECTED), 10
            )
        # Let variable-rate cameras get their measured rate before policy clamps against it.
        await asyncio.sleep(3.0)
        tracks: dict[str, tuple[str, str, str]] = {}  # sub -> (session, camera, preset)
        for session, presets in LAYOUT.items():
            for sid, path, preset in zip(sids, paths, presets, strict=True):
                sub = await st.service.subscribe(session, sid, PRESETS[preset])
                tracks[sub] = (session, path, preset)
        effective = {}
        for sub in tracks:
            await eventually(lambda sub=sub: st.of(TrackStateEvent, subscription_id=sub, state="ACTIVE"), 15)
            effective[sub] = next(
                e.effective for e in st.of(TrackStateEvent, subscription_id=sub) if e.effective is not None
            )

        await asyncio.sleep(WARMUP_S)
        rss0, trimmed0 = rss_mb(), _trimmed_rss()
        if TRACEMALLOC:
            tracemalloc.start(8)
            py0 = tracemalloc.take_snapshot()
        engine_tracks = st.engine._tracks  # noqa: SLF001
        last = {sub: (engine_tracks[sub].bin.counters.frames, time.monotonic()) for sub in tracks}
        worst: dict[str, float] = {sub: 0.0 for sub in tracks}
        series: dict[str, list[float]] = {sub: [] for sub in tracks}
        rss_series: list[float] = []
        windows = 0
        deadline = time.monotonic() + SOAK_S
        while time.monotonic() < deadline:
            await asyncio.sleep(WINDOW_S)
            windows += 1
            now = time.monotonic()
            for sub in tracks:
                frames, t = engine_tracks[sub].bin.counters.frames, now
                fps = (frames - last[sub][0]) / (t - last[sub][1])
                last[sub] = (frames, t)
                series[sub].append(round(fps, 1))
                target = effective[sub].fps
                worst[sub] = max(worst[sub], abs(fps - target) / target)
            rss_series.append(round(_trimmed_rss(), 1))
        rss1, trimmed1 = rss_mb(), _trimmed_rss()
        snap = await st.snapshot()
        if TRACEMALLOC:
            # Python-side growth by allocation site; RSS growth not listed here is native (GStreamer).
            for stat in tracemalloc.take_snapshot().compare_to(py0, "traceback")[:8]:
                print(f"tracemalloc {stat.size_diff / 2**20:+.2f} MB {stat.count_diff:+d} blocks")
                print("    " + "\n    ".join(stat.traceback.format()[-6:]))
            # No tracemalloc.stop(): on the image's Python 3.12.3 it segfaulted (measured, every run) while
            # GStreamer streaming threads were inside Python probes. Tracing simply ends with the process.

        print(f"\nDoD soak: {SOAK_S:.0f}s, {windows} x {WINDOW_S:.0f}s windows, cameras {paths}")
        print(
            f"{'session':8}{'camera':10}{'preset':8}{'effective':22}{'worst fps dev':>14}{'p95 enc ms':>12}"
        )
        for sub, (session, path, preset) in tracks.items():
            e = effective[sub]
            print(
                f"{session:8}{path:10}{preset:8}{f'{e.width}x{e.height}@{e.fps} {e.bitrate_kbps}k':22}"
                f"{worst[sub] * 100:>13.1f}%{snap['tracks'][sub]['encode_latency_p95_ms'] or 0:>12.1f}"
                f"  {series[sub] if len(series[sub]) <= 12 else ''}"
            )
        errors = st.of(EngineErrorEvent)
        failed = st.of(TrackStateEvent, state="FAILED")
        reconnects = st.of(SourceStateEvent, state=ChannelState.RECONNECTING)
        dropped = [e for e in st.of(SessionStateEvent) if e.state in ("DISCONNECTED", "FAILED")]
        bus = [err for peer in st.browser.peers.values() for err in peer.bus_errors]
        print(
            f"rss {rss0:.1f} -> {rss1:.1f} MB (+{rss1 - rss0:.1f}); after malloc_trim {trimmed0:.1f} -> "
            f"{trimmed1:.1f} MB (+{trimmed1 - trimmed0:.1f}); engine errors={len(errors)} failed tracks="
            f"{len(failed)} reconnects={len(reconnects)} session drops={len(dropped)} "
            f"browser bus errors={len(bus)}"
        )
        print(f"trimmed rss per {WINDOW_S:.0f}s window: {rss_series}")
        print(f"trimmed rss slope: {_slope_mb_per_min(rss_series):+.2f} MB/min")
        assert all(w <= 0.10 for w in worst.values()), worst
        assert not errors and not failed and not reconnects and not dropped and not bus
        assert rss1 - rss0 < 20


def _slope_mb_per_min(series: list[float]) -> float:
    # Least-squares slope: single samples swing by +-10 MB as glibc arenas of x264 threads fragment, so a
    # two-point delta is mostly noise; the slope shows whether memory actually trends up.
    n = len(series)
    if n < 2:
        return 0.0
    xs = [i * WINDOW_S / 60 for i in range(n)]
    mx, my = sum(xs) / n, sum(series) / n
    return sum((x - mx) * (y - my) for x, y in zip(xs, series, strict=True)) / sum((x - mx) ** 2 for x in xs)


def _production_like():
    return dataclasses.replace(
        TEST_SETTINGS,
        no_frame_timeout_s=5.0,
        track_stall_s=3.0,
        rtsp_latency_ms=200,
        watchdog_interval_ms=1000,
        session_silence_timeout_s=6.0,
    )
