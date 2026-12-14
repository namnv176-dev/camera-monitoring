# Camera Management and Video Streaming: Results and Operations (detail)

> **Date:** 2026-12-14
> **Role:** the detailed companion of the 2-page submission report [report/report.md](../report/report.md). It follows the four sections [assessment.md](../assessment.md) asks for: system structure, core design decisions, measured results, operations and scaling. Design detail: [architecture.md](architecture.md) and the documents it links. Demo recording, screenshots and logs: [report/demo/](../report/demo/).

## 0. Summary and requirement coverage

Each RTSP camera is decoded once by GStreamer. Every grid tile is its own WebRTC track with its own encoder, and all tiles of a browser tab share one `RTCPeerConnection`, so a tile's FPS changes live without renegotiation or effect on other tiles. FastAPI manages cameras in PostgreSQL and pushes status, FPS, metrics and incident logs over one WebSocket to a React SPA.

| Requirement | How it is met |
|---|---|
| Loop sample videos as local RTSP | MediaMTX + one `ffmpeg -re -stream_loop -1 -c:v copy` per file (§1.1) |
| Camera registration and CRUD (RTSP URL, resolution, FPS) | REST `/api/cameras`, PostgreSQL (§1.4) |
| Ingest RTSP from registered cameras | One SourceBin per enabled camera (§1.2) |
| ≥ 4 concurrent videos; structure scalable to 32 | One peer connection per tab, N tracks; 32 tiles measured (§3.3) |
| Grid with per-tile FPS change | One TrackBin per tile, FPS set via its `capsfilter` (§2.3) |
| Per-channel state: connected / lost / reconnecting | Source state machine → 3 display states (§2.4) |
| Per-channel FPS or latency | Server FPS from pad probes; client FPS and latency from `getStats()` (§3.1) |
| CPU, GPU, memory | psutil + NVML / Intel RC6 / AMD sysfs, every 1 s over WS (§3.1) |
| Detect failure; no frame for a set time = incident | Bus errors + watchdog on decoded frames, 5 s (§2.4) |
| Auto-reconnect; log reconnect count / last state | Backoff 1–30 s; `reconnect_count`; `camera_logs` (§2.4) |
| Per-channel uptime | `connected_since` → uptime in the UI (§2.4) |
| Bonus: config changes apply to the running stream | URL change rebuilds only the ingest; FPS/size/bitrate change live (§2.3) |
| Bonus: alert or store incidents | `camera_logs` row + WS `camera_log` push, toasts in the UI (§2.4) |

## 1. System structure

```mermaid
flowchart LR
  subgraph SRC["1. Video input"]
    FILE[("video/*.mp4")] --> FF["ffmpeg loop, -c:v copy"] --> MTX["MediaMTX RTSP"]
  end
  subgraph BE["Backend process"]
    SB["2-3. SourceBin per camera<br/>rtspsrc, depay, parse,<br/>avdec_h264, raw tee"]
    TB["TrackBin per tile<br/>rate, scale, capsfilter,<br/>x264enc, pay"]
    WB["4. webrtcbin per tab"]
    API["5. REST + WS<br/>(asyncio)"]
    SB --> TB --> WB
    API <-->|GstBridge| SB
  end
  DB[("PostgreSQL")]
  UI["React SPA"]
  MTX -->|RTSP/TCP| SB
  API --> DB
  UI <-->|REST, 1 WS per tab| API
  WB ==>|"WebRTC, 1 peer connection per tab"| UI
```

### 1.1 Video input

`ffmpeg -re -stream_loop -1 -c:v copy` publishes each file in `video/` to MediaMTX as one RTSP path (`door.mp4` → `rtsp://127.0.0.1:8554/door`), in real time and without re-encoding.

### 1.2 Ingest and decoding

One SourceBin per enabled camera: `rtspsrc` (TCP, 200 ms jitter buffer) → `rtph264depay` → `h264parse` → `avdec_h264` → raw `tee`, which shares buffers by reference with all tiles. Enabled cameras are decoded even when unwatched, so status, uptime and reconnect work with the grid closed. Reconnects rebuild only the part before the tee.

### 1.3 Per-tile processing and delivery to the web

- One TrackBin per tile: leaky 2-buffer `queue` → `videorate` → `videoconvertscale` → `capsfilter` → `x264enc` → `rtph264pay`, on its own thread.
- One `webrtcbin` per tab carries one m-line per tile (one ICE/DTLS handshake for the grid). The server is the offerer over the tab's WebSocket and sends a `subscription_id → mid` mapping that binds m-lines to tiles. No frame passes through Python.

### 1.4 API and admin UI

| API | Purpose |
|---|---|
| `/api/cameras` (`GET`, `POST`), `/api/cameras/{id}` (`GET`, `PATCH`, `DELETE`) | Camera CRUD: `name`, `path`, `rtsp_url`, `resolution` (240p–1080p), `fps` (1–60), `enabled` |
| `GET /api/cameras/{id}/status` | `state`, `reconnect_count`, `connected_since`, `last_error`, `last_frame_at` |
| `GET /api/cameras/logs` | Incident and state-change history, filtered by camera, paged |
| `GET /api/metrics` | CPU, GPU, memory |
| `/api/stream/{camera_id}` (`POST`, `PATCH`, `DELETE`) | Open, reconfigure, close a tile's track |
| `WS /ws` | Status, stats, metrics, logs, camera changes, WebRTC signaling |

UI screens: **Monitor** (grid; each tile has an FPS selector, status badge, FPS, latency and uptime), **Cameras** (CRUD, enable/disable), **Camera detail**, **Events** (log table), plus a CPU/GPU/memory header and incident toasts. Contracts: [architecture.md §8](architecture.md#8-apis-and-data-model).

## 2. Core design decisions

### 2.1 Stream processing: decode once, encode per tile

| Option | Verdict |
|---|---|
| **Decode once; per-tile rate, scale, encode** | **Chosen:** real FPS and bandwidth reduction, independent tiles. Cost grows with tiles, so it is budgeted |
| Shared encoder per (camera, quality profile) | Built, then removed: complex lifecycle, and one lossy viewer's keyframe requests hit everyone |
| Pass H.264 through, drop frames in the browser | Rejected: no bandwidth saving; FPS only cosmetic |
| Pass through keyframes only | Rejected: FPS bound to the camera's GOP |

**Admission control:** each request is clamped to the source and the camera's `fps`/`resolution` ceiling, FPS snapped to {1, 5, 10, 15, 20, 25, 30}, then reserved against a 400 Mpx/s pixel-rate budget (the measured x264 capacity, §3.3). Over budget → `503`.

### 2.2 Concurrency structure

- **One process, one GStreamer pipeline.** GStreamer already runs a thread per source, queue and encoder, in C without the GIL; Python only runs short callbacks.
- **Strict thread ownership:**

  | Thread | Owns |
  |---|---|
  | asyncio | FastAPI, WS, DB, metrics; only IDs and plain data, never `Gst.*` objects |
  | One GLib thread | Every graph change, bus watch, watchdog and reconnect timers; serializes multi-step changes without locks |
  | Streaming threads | Probes and signals; copy arguments, hand off, return (probes O(1)) |

- **Non-blocking hand-off:** `GLib.idle_add` + a future (5 s timeout) one way, `call_soon_threadsafe` the other. At most 256 pending commands; per-tile commands coalesce (latest wins).
- **Not a process per camera:** a peer connection cannot span processes. The price is fault isolation (§4.2); the plain-data bridge can later become IPC to worker processes.

### 2.3 Per-tile FPS control

```mermaid
sequenceDiagram
  participant UI as Grid tile
  participant MS as REST + MediaService
  participant G as Engine (GLib thread)
  UI->>MS: PATCH /api/stream/{camera_id} {session_id, fps: 5}
  MS->>G: apply_track_config (latest wins per tile)
  G->>G: normalize, reserve budget delta, set capsfilter caps
  G-->>UI: 200 {effective_config, config_revision}
  G->>G: encoder emits IDR with the new caps
  G-->>UI: WS track_state ACTIVE
```

- New `capsfilter` caps make `x264enc` restart with an IDR on the same RTP stream. **No SDP renegotiation:** visible at the receiver in 60–230 ms, FPS exact. H.264 level 4.0 is negotiated up front for the largest size; a change not seen within 3 s is rolled back.
- **Live config (bonus):** a new `rtsp_url`/`path` rebuilds only that camera's ingest; a new camera `fps`/`resolution` is applied to its open tiles.

### 2.4 Status monitoring

- **Detection:** bus ERROR/EOS for explicit failures; for silent ones, a probe after the decoder stamps each frame and a 1 s timer flags "no frame for 5 s" (the incident definition).
- **Auto-reconnect:** backoff 1, 2, 4, 8, 16 s, then 30 s (capped) on GLib timers. The 5th failure in a row shows the channel as Disconnected: ~15 s after the incident when each attempt is refused at once, ~37 s when each attempt waits out the 5 s no-frame timeout. Retries never stop while the camera is enabled: the next one is 16 s later, then every 30 s.
- **Display:** `CONNECTED` → Connected; `CONNECTING`/`RECONNECTING`/`RESTARTING` → Reconnecting; `DISCONNECTED` → Disconnected.
- **Status and incidents:** `state`, `reconnect_count`, `connected_since` (uptime), `last_error`; every change is a `camera_logs` row and a WS push (toasts, Events screen).
- **Engine liveness:** a 500 ms GLib heartbeat; after 3 s without one the engine is `STALLED` and REST/WS keep working.

State machines: [architecture.md §5](architecture.md#5-channel-monitoring-and-state-machines).

## 3. Measured results

**Setup:** Intel Core i5-1145G7 laptop (4C/8T, Iris Xe iGPU), 16 GB RAM (15.3 GiB visible to Linux), Ubuntu 24.04.5 LTS, Linux 7.0, Docker 29.8.1, backend image with GStreamer 1.24.2. Sources: `door` (1080p30, 12 Mbps), `office` (720p30, 11 Mbps), `chair` (1080p30, 20 Mbps), `lpr` (1080p60, 5.5 Mbps). CPU = whole backend process as a share of 8 threads.

### 3.1 What is measured and where

| Metric | Source | Shown in |
|---|---|---|
| Per-channel ingest / decode FPS | Probes after `h264parse` and the decoder | Tile, camera detail |
| Per-tile output FPS, bitrate | TrackBin output counters | WS `stats` |
| Encode latency | Probes around the encoder | Tests, benchmark |
| Client FPS, latency (jitter-buffer delay), RTT | `getStats()` in the browser | Tile |
| CPU, memory | `psutil`, 1 s | Header |
| GPU | NVML → Intel RC6 → AMD sysfs → none (N/A) | Header |

### 3.2 Per-channel FPS and latency (600 s soak)

4 cameras, 2 sessions, 8 tiles, production timings (`tests/media/test_soak.py`).

| Session | Camera | Effective config | Worst 10 s FPS deviation | Encode p95 |
|---|---|---|---:|---:|
| A | door | 1920x1080@30, 2500 kbps | 0.3% | 9.7 ms |
| A | office | 1280x720@15, 1200 kbps | 0.6% | 5.6 ms |
| A | chair | 640x360@5, 400 kbps | 2.1% | 3.8 ms |
| A | lpr | 1280x720@15, 1200 kbps | 0.6% | 8.6 ms |
| B | door | 640x360@5, 400 kbps | 2.0% | 3.8 ms |
| B | office | 1280x720@30, 2500 kbps | 0.3% | 5.1 ms |
| B | chair | 1280x720@15, 1200 kbps | 0.6% | 7.7 ms |
| B | lpr | 640x360@5, 400 kbps | 1.9% | 2.5 ms |

0 engine errors, failed tiles, reconnects or session drops.

| Latency component | Value |
|---|---|
| RTSP jitter buffer | 200 ms (configured) |
| Encode p95, all sustained benchmark rows | ≤ 25 ms |
| First frame after the SDP answer | 0.27 s |
| FPS / resolution change visible at the receiver | 0.06–0.23 s |
| Client jitter-buffer delay, 2x2 grid at 720p15 | 8–149 ms per tile |
| Source-to-display latency, 2x2 grid at 720p15 | p50 173 ms, p95 273 ms (150 samples) |

**Source-to-display latency** (2026-12-14, Google Chrome 154 headless with default settings, same host) uses a synthetic `clock` camera: each frame carries its epoch-ms timestamp as a bit pattern before the publisher encodes it, and the page decodes the pattern at `requestVideoFrameCallback`'s expected display time. It therefore includes publisher encode, MediaMTX, the 200 ms RTSP jitter buffer, decode, per-tile encode, WebRTC and browser decode. All 4 tiles held 15.0 fps with 0 dropped frames and 0 freezes. A second backend instance decoding 8 other cameras ran on the host at the same time (~2.4 cores, host CPU 94%), so this is an upper bound for an idle host. Raw output: [report/demo/logs/latency-2x2.log](../report/demo/logs/latency-2x2.log). A camera's own sensor-to-encoder delay is not included. Leaky 2-buffer queues keep delay from building up under load (frames are dropped instead).

### 3.3 Encode capacity: how many channels

`scripts/media/bench.py`: production graph without WebRTC, 4 decoding sources, N tiles, 60 s per row. Sustained = every tile ≥ 95% of target FPS and CPU ≤ 80%. Decode only: 0.9 cores, 11% CPU.

| Encoder | Tiles × config | Mpx/s | CPU | GPU | Worst tile FPS | Encode p95 | Sustained |
|---|---|---:|---:|---:|---:|---:|---|
| x264 | 32 × 640x360@5 | 37 | 17% | – | 100% | 2.8 ms | yes |
| x264 | 16 × 1280x720@15 | 221 | 35% | – | 100% | 10.2 ms | yes |
| x264 | **32 × 1280x720@15** | 442 | 78% | – | 100% | 24.2 ms | yes, at the limit |
| x264 | 8 × 1920x1080@30 | 428 | 43% | – | 100% | 10.7 ms | yes |
| x264 | 16 × 1920x1080@30 | 857 | 92% | – | 80% | 62.6 ms | **no** |
| VA-API | 8 × 1920x1080@30 | 428 | 23% | 48% | 100% | 16.6 ms | yes |
| VA-API | 16 × 1920x1080@30 | 857 | 42% | 85% | 83% | 63.9 ms | **no** |

**On this laptop with x264: 32 tiles at 720p15 or 8 at 1080p30, sustained at full FPS.** The ≥ 4 requirement is met with a wide margin, and the 32-channel target in the 720p15 configuration, at the CPU limit. Only 4 *separate* sources were decoded; the decode cost of more sources is estimated in §4.4. Full tables: [stream doc §9.3](gstreamer_multicamera_webrtc_architecture.md#93-encode-capacity-scriptsmediabenchpy).

### 3.4 Memory and recovery

| Measurement | Result |
|---|---|
| Memory growth, 600 s soak (target < 20 MB) | +21.4 / +33.5 MB: **not met**. Reproduces with a plain `gst-launch` decode of the looped samples; no engine leaks found |
| 300 tile open/close cycles | Element count back to baseline, RSS slope < 5 MB / 100 cycles |
| RTSP publisher restarted | RECONNECTING after 0.01 s, CONNECTED after 3.0 s; other cameras unaffected |
| Browser closed without goodbye | Detected after 3.1 s (3 s test timeout; 6 s default) |

## 4. Operations and scaling

### 4.1 Stream drop

| Case | Handling |
|---|---|
| Error or closed connection | Bus ERROR → RECONNECTING; only the ingest is rebuilt, backoff 1 → 30 s; tiles and peer connections stay; frames resume ~260 ms after relinking |
| Silent TCP stall | Watchdog: no decoded frame for 5 s → same reconnect |
| Publisher restart (MediaMTX EOS) | EOS dropped at the tee so it cannot end every tile; immediate reconnect (3.0 s) |
| Long outage | Disconnected after 5 failed attempts (~15–37 s); retries continue while enabled, 16 s later, then every 30 s |
| Every case | Log row, WS push, `reconnect_count` + 1, uptime reset |

### 4.2 Decoder hang

- **Decoder stuck, ingest alive:** the watchdog stamps frames *after* the decoder, so it sees no output for 5 s and rebuilds the ingest including the decoder.
- **Native call blocks the GLib thread** (e.g. `set_state(NULL)` on a stuck decoder): Python cannot interrupt it. The heartbeat marks the engine `STALLED`, REST/WS keep working, and **video needs a process restart** (container restart policy). If this becomes frequent, worker processes let a hung one be killed alone.

### 4.3 Memory growth

- Bounded buffering (leaky 2-buffer queues), graph churn (probes removed on dispose, WebRTC slots reused, one SSRC per slot) and control plane (256 pending commands, latest-value stats, bounded per-socket queues).
- **Open item:** decoding the looped samples grows ~2–4 MB/min (§3.4); check with real cameras, then a newer GStreamer/libav.

### 4.4 First bottleneck from 8 to 80+ channels

Measured costs: **decode** ~0.22 cores per source (0.9 cores for the 4 test sources), paid by every enabled camera; **encode** ~400 Mpx/s of x264 output in total, shared by all tiles of all viewers.

| Channels | Decode only (estimate) | Encode, grid 640x360@5 | Encode, grid 1280x720@15 |
|---:|---|---|---|
| 8 | ~1.8 cores (~22%) | 9 Mpx/s | 111 Mpx/s |
| 32 | ~7 cores (~90%) | 37 Mpx/s | 442 Mpx/s (at the limit) |
| 80 | **~18 cores (~2.2× the laptop)** | 92 Mpx/s | 1.1 Gpx/s (2.8× the limit) |

Decode figures are linear estimates from the 4-source measurement.

**The first bottleneck is CPU; which part depends on what grows:**

1. **Decode CPU of always-on ingest: the first wall as cameras grow to 80.** Software decode alone saturates the laptop at ~35 cameras, before any encoding. Levers: hardware decode, camera sub-streams, decode on demand.
2. **Encode CPU: the first wall with few cameras but large tiles** (8 × 1080p30 = 43%). Levers: small grid sizes (enforced by the budget), hardware encode, workers.
3. **Hardware encoder limits:** the iGPU saturates at ~857 Mpx/s; consumer GPUs cap NVENC sessions.
4. **One process, one GLib thread, one GIL.** Lever: worker processes behind the bridge.
5. **The browser** cannot decode 80 tiles (16 per session). Levers: pagination, subscribe only visible tiles.
6. **Network egress and WS stats** grow with channels × viewers.

**Path to 80+:** hardware decode/encode, then worker processes partitioned by camera, then several hosts; REST, WS and the frontend stay unchanged.

## 5. Known limitations

- A native call hung on the GLib thread stops all video until a process restart.
- Soak memory growth exceeds the 20 MB target (traced to decoding the looped samples).
- Source-to-display latency is measured for a 2x2 grid only; 32+ separate sources are not benchmarked end to end (§4.4 is an estimate).
- VA-API on the test host is CQP-only, so x264 stays the default.
- No STUN/TURN or authentication: LAN/localhost only.
- No limits on API clients (WS connections, body size, camera count, list pagination): left out on purpose so the design needs no Redis.

Full list with next steps: [architecture.md §12](architecture.md#12-limitations-and-known-gaps).
