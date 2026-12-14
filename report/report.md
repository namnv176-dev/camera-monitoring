# Camera Management and Video Streaming: Assessment Report

2026-12-14 · Code: https://github.com/namnv176-dev/camera-monitoring · Run: [README](../README.md) · Demo and logs: [demo/](demo/) · AI log: [ai-usage-log.md](ai-usage-log.md) · Sources: [sources.md](sources.md) · Details: [results-and-operations.md](../docs/results-and-operations.md), [architecture.md](../docs/architecture.md)

## 1. Selected assignment

**Camera management and video streaming system** ([assessment.md](../assessment.md)). The system:
- Loops the sample videos as local RTSP cameras.
- Ingests registered cameras and shows ≥ 4 at once in a web grid, with a structure that scales to 32 channels.
- Changes FPS per tile.
- Provides camera CRUD (RTSP URL, resolution, FPS).
- Reports per-channel state (connected / disconnected / reconnecting), FPS, latency, uptime and reconnects.
- Shows host CPU, GPU and memory.

Both bonus items are implemented: live configuration changes and stored, pushed incidents.

## 2. Problem analysis

1. **Per-tile FPS against cost.** One tile's FPS must change live without touching the others. Passing the camera's H.264 through cannot lower FPS or bandwidth: dropping frames in the browser is cosmetic, and keyframes-only ties FPS to the GOP. Real control needs decode and re-encode, and that cost grows with every tile.
2. **Health must not depend on viewers.** Status, uptime and incidents belong to the camera, so ingest runs for every enabled camera even when nobody watches. A stream that freezes without an error must still be detected.
3. **Many tiles in one browser.** 32 tiles as 32 peer connections means 32 ICE/DTLS handshakes. One connection carrying N tracks needs renegotiation as tiles come and go.
4. **asyncio and a real-time media graph in one service.** The API, database and WebSocket run on asyncio. GStreamer runs its own threads, and its graph must not be changed from several threads. Neither side may block the other, and no per-frame work may run under the GIL.

Constraint: one laptop without a discrete GPU, so CPU bounds throughput.

## 3. Implementation approach

`ffmpeg -stream_loop -1 -c:v copy` → MediaMTX → **SourceBin** per camera (`rtspsrc` → `rtph264depay` → `h264parse` → `avdec_h264` → raw `tee`) → **TrackBin** per tile (`queue` → `videorate` → `videoconvertscale` → `capsfilter` → `x264enc` → `rtph264pay`) → one **`webrtcbin`** per browser tab → React grid. FastAPI and PostgreSQL handle cameras and camera logs. One WebSocket per tab carries status, stats, metrics, logs and signaling.

| # | Decision | Trade-off |
|---|---|---|
| 1 | Decode once per camera, encode per tile. FPS/size change = new caps on the tile's `capsfilter`: x264 restarts with an IDR on the same RTP stream, without SDP renegotiation | Real, independent FPS and bandwidth per tile. Cost is linear in tiles, so admission uses a 400 Mpx/s budget (measured x264 capacity); requests over it get `503` |
| 2 | Always-on ingest per enabled camera. Watchdog on decoded frames: no frame for 5 s = incident; bus ERROR/EOS too. Backoff 1→30 s, Disconnected after 5 failures, retries continue. Each change → `camera_logs` row + WS push | Health without viewers; decode CPU spent on unwatched cameras |
| 3 | One `RTCPeerConnection` per tab with one m-line per tile. The server offers and maps subscription → mid; freed slots are reused | One handshake per tab; renegotiation logic (ICE candidates are held until the first offer, a race found under load) |
| 4 | One process, one pipeline. A GLib thread owns every graph change. asyncio talks to it via `GLib.idle_add` + future, the GLib thread replies via `call_soon_threadsafe`. Streaming-thread callbacks only post. A heartbeat flags `STALLED` | No locks, no frames in Python; but a native hang stops all video until restart. Not a process per camera: one peer connection cannot carry tracks from several processes |
| Bonus | New `rtsp_url`/`path` rebuilds only that ingest; a new camera FPS/resolution ceiling applies to open tiles; incidents shown as toasts | — |

**Verification:** 229 tests pass in the GStreamer image ([pytest.log](demo/logs/pytest.log)), covering real `webrtcbin` negotiation, RTSP reconnects and a regression test for a teardown deadlock. The 600 s soak is opt-in. A scripted browser run produced the [screenshots](demo/screenshots/) and [backend log](demo/logs/backend-full-flow.log) of the full flow.

## 4. Measured results

**Host:** Intel Core i5-1145G7 (4C/8T), Intel Iris Xe iGPU, 16 GB RAM, Ubuntu 24.04.5, Docker 29.8.1, GStreamer 1.24.2, x264, Chrome 154. **Sources** (looped sample files): `door` 1080p30 12 Mbps, `office` 720p30 11 Mbps, `chair` 1080p30 20 Mbps, `lpr` 1080p60 5.5 Mbps. All values were measured on this host; the only estimate is marked.

| Metric | Result | Run |
|---|---|---|
| Concurrent channels (encode capacity; 4 decoding sources; 60 s per row) | x264: **32 tiles × 720p15** at full FPS, 78% CPU (the limit); 8 × 1080p30 at 43%; 16 × 1080p30 fails (80% FPS, 92% CPU). VA-API: 8 × 1080p30 at 23% CPU / 48% GPU, GPU saturated at 16 | [`bench.py`](../docs/gstreamer_multicamera_webrtc_architecture.md#93-encode-capacity-scriptsmediabenchpy), 12-12 |
| FPS per channel, 600 s soak (4 cameras, 2 sessions, 8 tiles, 360p5–1080p30) | Worst 10 s deviation 0.3–2.1%; encode p95 2.5–9.7 ms; 0 errors, reconnects or drops | [`test_soak.py`](../docs/results-and-operations.md#32-per-channel-fps-and-latency-600-s-soak), 12-12 |
| FPS per tile in Chrome (2x2, 720p15) | 15.0 fps on all 4 tiles, 0 dropped, 0 freezes | [latency-2x2.log](demo/logs/latency-2x2.log) |
| Latency | Source-to-display **p50 173 ms / p95 273 ms**, including the 200 ms RTSP jitter buffer. FPS change visible in 0.06–0.23 s; first frame 0.27 s after the SDP answer | same; [timings](../docs/gstreamer_multicamera_webrtc_architecture.md#92-functional-timings-test-suite-x264) |
| Failure handling | Publisher stopped → Reconnecting 0.26 s after the first read error → Disconnected after 5 failed attempts, 15.1 s later; publisher restarted → Connected at the next retry, 16.7 s after Disconnected | [backend-full-flow.log](demo/logs/backend-full-flow.log) |
| CPU / GPU / memory | Decode of the 4 sources: 0.9 cores. Backend RSS ~580 MiB with 4 tiles. Soak growth +21.4 / +33.5 MB per 10 min: **over the 20 MB target**; it reproduces with plain `gst-launch` decoding of the looped files | |

The 12-14 runs shared the host with another backend instance decoding 8 cameras (~2.4 cores; host CPU 94%). The latency above is therefore an upper bound for an idle host, and in the demo `door` shows 25–28 fps instead of 30.

**8 → 80+ channels (estimate, linear in the measured costs):** decode costs ~0.22 cores per source, and encode tops out at ~400 Mpx/s in total. 80 always-on cameras need ~18 cores for decode alone, 2.2× this laptop. **Software decode is the first bottleneck** as cameras grow. With few cameras but large tiles, encode is first.

## 5. Limitations and improvements

| Limitation | Improvement |
|---|---|
| A native GStreamer hang stops all video (`STALLED`; REST/WS stay up) | Restart policy now; worker processes per camera group behind the same bridge |
| Always-on software decode: CPU-bound at ~35 cameras (estimate) | Hardware decode (VA-API/NVDEC), camera sub-streams, decode on demand |
| Encode is linear in tiles; 32 × 720p15 is the limit | Small tiles (budget), hardware encode (VA-API here needs HuC firmware for bitrate mode), only visible tiles |
| Soak memory growth over target | Re-test with real cameras and a newer GStreamer/libav |
| No auth, STUN/TURN or client limits (no Redis, by choice); RTSP credentials returned | Auth, credential masking, TURN, rate limits |
| End-to-end measured at 4 tiles only; 32+ sources estimated | Run [demo/scripts/](demo/scripts/) at 16/32 tiles on an idle host |
