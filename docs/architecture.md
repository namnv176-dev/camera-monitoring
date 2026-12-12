# Camera Management and Video Streaming: System Architecture

> **Status:** Consolidated design, 2026-12-12. Supersedes the initial design (v0, "Option A: transcode per FPS profile, one worker process per camera").
> **Sources merged here:**
> - the initial design (v0, previously this file);
> - [gstreamer_multicamera_webrtc_architecture.md](gstreamer_multicamera_webrtc_architecture.md) (the **stream doc**: data plane, per-track encoding, WebRTC sessions, spikes and measurements);
> - [gstreamer_control_plane_threading.md](gstreamer_control_plane_threading.md) (the **threading doc**: asyncio ↔ GLib control plane).
>
> This file is the entry point. It states what the system does, why it is built this way, what it assumes, and where it stops working. The two detailed docs stay the reference for element-level and thread-level rules; this file links to their sections instead of repeating them.

## Contents

1. [Scope and requirements](#1-scope-and-requirements)
2. [How the design evolved](#2-how-the-design-evolved)
3. [System overview](#3-system-overview)
4. [Data plane: the media graph](#4-data-plane-the-media-graph)
5. [Channel monitoring and state machines](#5-channel-monitoring-and-state-machines)
6. [Core design decisions](#6-core-design-decisions)
7. [Control plane: asyncio and GLib](#7-control-plane-asyncio-and-glib)
8. [APIs and realtime protocol](#8-apis-and-realtime-protocol)
9. [Metrics and measured results](#9-metrics-and-measured-results)
10. [Assumptions](#10-assumptions)
11. [Constraints](#11-constraints)
12. [Trade-offs](#12-trade-offs)
13. [Limitations and known gaps](#13-limitations-and-known-gaps)
14. [Operations and scaling from 8 to 80+ channels](#14-operations-and-scaling-from-8-to-80-channels)
15. [Related documents](#15-related-documents)

---

## 1. Scope and requirements

The system ingests RTSP cameras, shows them in a web grid with per-tile FPS control, and manages camera configuration and channel health. Requirements come from [assessment.md](../assessment.md).

| Requirement | Where it is met |
|---|---|
| Loop sample videos as local RTSP streams | MediaMTX + `ffmpeg -stream_loop -1 -re -c:v copy` per file (`make stream start`) |
| Camera CRUD, settings (RTSP URL, resolution, FPS), status lookup | REST `/api/cameras`, PostgreSQL (§8) |
| Ingest RTSP from registered cameras | One SourceBin per enabled camera (§4.1) |
| ≥ 4 concurrent videos, structure that scales to 32 | One `RTCPeerConnection` per browser tab carrying one track per tile (§6.4); capacity measured in §9.2 |
| Grid view with per-tile FPS change | One TrackBin per tile, FPS changed live through its `capsfilter` (§6.3) |
| Per-channel state: connected / lost / reconnecting | Source state machine (§5) mapped to 3 display states |
| Per-channel FPS or latency | Server-side FPS from pad probes; client FPS/latency from `getStats()` (§9.1) |
| CPU, GPU, memory usage | `MetricsCollector` (psutil, NVML, Intel RC6, AMD sysfs) every 1 s over WS (§9.1) |
| Detect stream failure; "no frame for a given time" = incident | Watchdog on decoded-frame timestamps, 5 s default (§5) |
| Auto-reconnect, log reconnect count / last state | Exponential backoff; `camera_logs` table and `reconnect_count` in status (§5) |
| Per-channel uptime | `connected_since` in status; the FE computes uptime |
| Bonus: apply config changes to the running stream | URL change rebuilds only the ingest; FPS/resolution/bitrate change a track without renegotiation (§6.3) |
| Bonus: alert or store incidents | Every state change is a `camera_logs` row and a WS `camera_log` message (incident toasts in the UI) |

Out of scope: audio, recording, analytics, PTZ, authentication, multi-host deployment.

---

## 2. How the design evolved

The current design is the third iteration. Each step changed one structural choice for a concrete reason.

| Aspect | v0: initial design | v1: shared quality profiles (stream doc 1.0) | **Current: per-track encoding (stream doc 2.0 + threading doc)** |
|---|---|---|---|
| Process model | One worker process per camera, managed by a Supervisor over `multiprocessing.Pipe` | One process, one pipeline | **One process, one `Gst.Pipeline`; GLib thread owns it, asyncio drives it through a bridge** |
| Encoders | One per FPS profile per camera, shared by viewers | One per (camera, quality profile), shared through an encoded tee | **One per track (tile), attached to the camera's raw tee** |
| Peer connections | One `webrtcbin` per viewer per camera (one PC per tile) | One `webrtcbin` per client session | **One `webrtcbin` per client session (one PC per browser tab, N tracks)** |
| FPS change | Move the viewer branch between profile tees | Switch the track to another profile | **Update the track's `capsfilter`; no SDP renegotiation** |
| Decoder hang recovery | `kill -9` the camera's worker | Process restart | **Heartbeat detects a stuck GLib thread; recovery is a process restart** |

Why it changed:

- **v0 → v1: one PC per tile does not scale in the browser.** A 32-tile grid would open 32 `RTCPeerConnection`s, each with its own ICE/DTLS. A process per camera also cannot put several cameras into one PC. Moving to one pipeline lets one `webrtcbin` carry every tile of a tab.
- **v1 → current: shared profiles were the hardest part and bought little.** Profile refcounting, idle TTL, dedup and switching tracks between encoded tees caused most of the complexity. Shared encoders also coupled viewers: one lossy client's PLI forced keyframes on everyone. In this product, viewers per camera are few (operators), so encoder sharing saves little. Per-track encoding makes every tile independent; the cost is bounded by an encode budget (§6.1).
- **Threading was designed explicitly** because asyncio (FastAPI) and GLib (GStreamer) each need a thread that blocks in `run()`, and many GStreamer callbacks fire on a third kind of thread (§7).

What v0 contributed and was kept: control plane / data plane separation, media going straight to the browser, "only the main process writes the DB", ingest lifecycle tied to the camera (not to viewers), decode once per camera, downscale before encode, watchdog on frame timestamps, exponential backoff, structured camera logs. The worker-process model is kept as the planned scaling path (§6.2), and the API is shaped so that move does not change the client.

---

## 3. System overview

```mermaid
flowchart LR
  subgraph SRC["Video source (Docker)"]
    FILE[("video/*.mp4<br/>H.264, looped")] --> FF["ffmpeg -stream_loop -1 -re -c:v copy<br/>one per file"]
    FF --> MTX["MediaMTX<br/>rtsp://127.0.0.1:8554/{path}"]
  end

  subgraph BE["Backend process (Docker, network_mode: host)"]
    subgraph AIO["asyncio thread"]
      API["REST: /api/cameras, /api/cameras/logs,<br/>/api/stream/{camera_id}, /api/metrics"]
      WS["WS /ws: snapshot, status, stats, metrics,<br/>camera_log, signaling"]
      MS["MediaService<br/>op queues, event consumer, heartbeat watchdog"]
      MET["MetricsCollector 1 s"]
      SR["StatusRegistry (RAM)"]
      API --> MS
      WS --> MS
      MS --> SR
      MET --> WS
    end
    BR{{"GstBridge<br/>call() / post_event() / stats cells"}}
    subgraph GL["GLib thread + GStreamer streaming threads"]
      ENG["MediaEngine: one Gst.Pipeline"]
      SB["SourceBin per camera<br/>rtspsrc - depay - parse - decode - raw tee"]
      TB["TrackBin per tile<br/>queue - videorate - scale - capsfilter - x264 - pay"]
      WB["webrtcbin per browser session"]
      ENG --> SB --> TB --> WB
    end
    MS <--> BR <--> ENG
  end

  DB[("PostgreSQL<br/>cameras, camera_logs")]
  UI["React SPA<br/>grid, CRUD, logs, metrics"]

  API --> DB
  MS -->|camera_logs rows| DB
  MTX -->|"RTSP over TCP"| SB
  UI <-->|REST| API
  UI <-->|"1 WebSocket per tab"| WS
  WB ==>|"WebRTC: DTLS-SRTP/UDP, one PC per tab"| UI
```

| Component | Technology | Role |
|---|---|---|
| Video source | MediaMTX 1.22 + ffmpeg | Simulated cameras: one RTSP path per sample file, H.264 copied without re-encode |
| Backend | Python 3.12+, FastAPI, asyncio | REST CRUD, WS hub, signaling, status, metrics, camera logs |
| Media engine | GStreamer 1.24.2 via PyGObject, in the same process | Ingest, decode, per-track scale/rate/encode, WebRTC |
| Database | PostgreSQL 16, SQLAlchemy 2 async, asyncpg, Alembic | Camera config and camera logs. Runtime state lives in RAM |
| Frontend | React + Vite + TypeScript | Grid, per-tile FPS, status, FPS/latency, CPU/GPU/RAM, CRUD, logs |
| Deployment | Docker Compose | Backend uses host networking so ICE needs no port mapping |

**Principles:**

- **Control plane vs data plane.** REST, signaling, status and metrics go through asyncio. Media goes from `webrtcbin` straight to the browser; no frame ever passes through Python.
- **The DB is written only from asyncio.** The engine emits events; the asyncio event consumer writes `camera_logs`.
- **Ingest follows the camera, not the viewers.** Every enabled camera is ingested and decoded even when nobody watches, so status, uptime and reconnect keep working with the grid closed.
- **The DB is the source of truth; the engine is a cache of it.** Enabled cameras are registered at startup and re-synced on every create/update/delete.

---

## 4. Data plane: the media graph

Details: stream doc §4–§6.

```mermaid
flowchart LR
  subgraph SB["SourceBin (one per enabled camera)"]
    RS["rtspsrc<br/>tcp, latency 200 ms"] --> DP["rtph264depay"] --> HP["h264parse"]
    HP -->|"probe: ingest fps"| DEC["avdec_h264<br/>(threads=2)"]
    DEC -->|"probe: last_frame, decode fps,<br/>drop EOS"| T{{"raw tee<br/>allow-not-linked"}}
  end
  subgraph TB1["TrackBin (one per tile)"]
    Q["queue leaky=downstream<br/>2 buffers"] --> VR["videorate<br/>max-duplication-time=1s"] --> VS["videoconvertscale<br/>qos=false"] --> CF["capsfilter<br/>WxH@fps, I420<br/>(control point)"] --> EN["x264enc ultrafast zerolatency<br/>threads=2, bitrate"] --> P["h264parse"] --> PAY["rtph264pay<br/>slot SSRC, pinned profile-level-id"]
  end
  T --> Q
  T --> Q2["TrackBin ..."]
  PAY --> W["webrtcbin of the viewer's session<br/>sink pad = parked/reused slot"]
  Q2 --> W2["webrtcbin of another session"]
```

### 4.1 SourceBin

- Decodes once per camera; raw buffers are fanned out by reference, not copied, so the tee itself is cheap.
- Publishes the source's native size and frame rate so the policy can clamp track requests. Variable-rate sources (`framerate=0/1`, as MediaMTX serves) use the measured decode rate after 2 s of CONNECTED.
- **Reconnect and URL change rebuild only the ingest** in front of a persistent raw tee: TrackBins and sessions stay, frames resume about 260 ms after the new ingest links (stream doc §8, T0.4).
- A probe on the tee sink **drops EOS** (MediaMTX ends readers with EOS when a publisher restarts). Letting EOS through would end every track of every session watching that camera; instead the ingest attempt fails and reconnects.

### 4.2 TrackBin

- Each tile owns its whole chain, so a slow encoder never stalls the tee or sibling tracks (own `queue` thread, leaky, 2 buffers).
- `capsfilter` is the control point: width, height and framerate are changed by setting its `caps` (§6.3).
- `x264enc` is the default encoder; `threads=2` per encoder because many run at once and unbounded pools oversubscribe the CPU. VA-API (`vah264lpenc`) is optional (§13).
- The TrackBin **drops upstream RECONFIGURE at its queue sink.** Otherwise a track's caps change makes the source re-run its allocation query through the tee and wait for every branch, which once froze a whole camera while a VA encoder reinitialized.
- New tracks start with an IDR; browser PLI/FIR become force-key-unit on this track's encoder only, rate-limited to one per second.

### 4.3 Session (`webrtcbin`)

- One `webrtcbin` per browser tab, `bundle-policy=max-bundle`, H.264 PT 96, `profile-level-id` pinned in the RTP caps at the policy ceiling (level 4.0 covers 1080p30).
- **Slot pool:** sink pads are never released. Unsubscribing parks the slot (it stays `sendonly` and carries no packets); the next subscribe in that session reuses it. The m-line count never exceeds the peak number of concurrent tracks, and each slot keeps one SSRC, its timestamp offset and its sequence number (releasing pads, parking as `inactive`, or a fresh SSRC per track each broke something in the spikes; stream doc §8).
- The engine is always the offerer. One offer covers all tracks of the session and carries a `subscription_id → mid` mapping and a `negotiation_revision`.
- A probe on `nicesrc` detects a browser that vanished without BYE: no inbound packet for 6 s reports the session DISCONNECTED (libnice alone did not notice within 30 s).

---

## 5. Channel monitoring and state machines

### 5.1 Source (camera channel) state

```mermaid
stateDiagram-v2
  [*] --> CONNECTING: camera enabled (startup or create/update)
  CONNECTING --> CONNECTED: first decoded frame of this attempt
  CONNECTING --> RECONNECTING: bus error / EOS / no frame within 5 s
  CONNECTED --> RECONNECTING: bus error / EOS / no frame for 5 s
  CONNECTED --> RESTARTING: RTSP URL or path changed
  RESTARTING --> CONNECTED: first frame from the new URL
  RESTARTING --> RECONNECTING: attempt failed
  RECONNECTING --> CONNECTED: a retry receives frames
  RECONNECTING --> DISCONNECTED: 5 failed attempts in a row
  DISCONNECTED --> CONNECTED: a later retry (every 30 s) receives frames
  CONNECTED --> [*]: camera disabled or deleted (status DISABLED / removed)
  RECONNECTING --> [*]: camera disabled or deleted
  DISCONNECTED --> [*]: camera disabled or deleted
```

- **Detection:** two sources. (1) The GStreamer bus (ERROR, and EOS caught at the tee) for explicit failures. (2) A watchdog: a pad probe stamps the time of the last decoded frame, and a 1 s GLib timeout compares it with `no_frame_timeout_s` (5 s). The watchdog catches what the bus never reports, such as a stalled TCP connection. This is the assessment's definition of an incident.
- **Backoff:** 1, 2, 4, 8, 16, 30 s (capped), on GLib timeouts, so recovery does not depend on the asyncio side being responsive. After 5 failed attempts the channel is reported DISCONNECTED but retries continue at 30 s, so a camera that comes back is picked up without operator action.
- **Status:** the asyncio event consumer turns each state event into `CameraStatus {state, reconnect_count, connected_since, last_error, last_frame_at}` in `StatusRegistry`. `reconnect_count` increments on each entry into RECONNECTING; `connected_since` is set on the first CONNECTED of a run and cleared otherwise; the UI computes uptime from it. `last_frame_at` (epoch ms) is not a state event: the engine converts the decode probe's monotonic stamp into the per-source stats cell every tick, and the stats publisher folds it into `StatusRegistry` without broadcasting `status`, so REST status reads it and WS clients see it in `stats`.
- **Logs and alerts:** every state change becomes a `camera_logs` row (`state`, `raw_log`, `created_at`) and a WS `camera_log` message. `raw_log` keeps the reason for warning/error levels and is null for success/info.

| Internal state | Displayed as |
|---|---|
| `CONNECTED` | Connected |
| `CONNECTING`, `RECONNECTING`, `RESTARTING` | Reconnecting |
| `DISCONNECTED` (or unknown) | Lost |
| `DISABLED` | Disabled |

### 5.2 Track and session state

- **Track:** `REQUESTED → ATTACHING → NEGOTIATING → ACTIVE ⇄ RECONFIGURING → DETACHING → CLOSED`, with `FAILED` from any active state. A track becomes ACTIVE only after the answer for its revision is applied **and** the encoder has produced output; a successful SDP exchange alone is not "video on screen". A reconfiguration not observed at the encoder output within 3 s is rolled back to the previous config. Removing a camera ends its tracks as `FAILED: source removed`.
- **Session:** `NEW → NEGOTIATING → CONNECTED → DISCONNECTED/FAILED → CLOSED`. An offer unanswered for 15 s is abandoned so later changes can renegotiate.
- **Engine:** `RUNNING` / `STALLED` (GLib heartbeat older than 3 s), broadcast as `media_state` (§7).

---

## 6. Core design decisions

### 6.1 Stream processing method: decode once, encode per track

| Option | Pros | Cons | Verdict |
|---|---|---|---|
| **Decode → per-track videorate/scale → encode** | Real FPS and bandwidth reduction; every tile independent; FPS/size/bitrate change live | Encode cost grows with the number of tiles | **Chosen**, bounded by an encode budget |
| Decode once, shared encoder per quality profile (v0/v1) | Encode cost bounded by cameras × profiles | Profile lifecycle complexity; viewers coupled through keyframes and bitrate | Removed |
| Passthrough RTSP H.264, drop frames in the client | Almost no server CPU | No bandwidth saving; "FPS" is only a display effect | Rejected |
| Passthrough keyframes only | Cheap | FPS bound to the GOP, very coarse | Rejected |

**Admission control is part of the design, not an afterthought.** Every subscribe and reconfigure first normalizes the request (clamp to the source's size and rate, even dimensions, FPS snapped to {1, 5, 10, 15, 20, 25, 30}, bitrate 100–8000 kbps, H.264 level ceiling), then reserves its cost against the budget:

| Budget | Default | Basis |
|---|---|---|
| Σ width × height × fps | 400 Mpx/s | Measured: x264 sustains ~430–440 Mpx/s on the target laptop with 4 warm 1080p decodes (§9.2) |
| Σ bitrate | 200 Mbps | Placeholder for egress |
| Encoder instances | 64 | Placeholder; relevant for hardware session limits |
| Tracks per session | 16 | Keeps one tab's PC and the browser's decoders bounded |

Requests over budget are rejected (`503`/`422`) or clamped; the reservation is released on rollback. On reconfigure, the delta is reserved first and the old reservation released only after the change commits, so concurrent requests cannot oversubscribe.

### 6.2 Concurrency structure

- **One process, one pipeline.** GStreamer is already multi-threaded: every `queue`, source and encoder has its own streaming thread, and media never touches the GIL. Python only runs light callbacks (probes, bus, signaling).
- **Three kinds of threads, strict ownership** (threading doc §1.1–§2):
  - asyncio thread: FastAPI, WS, DB, metrics. Holds only IDs and plain DTOs, never `Gst.*` objects.
  - one dedicated GLib thread: the only thread that mutates the graph (build/link/unlink, `set_state`, offers, caps and bitrate changes), plus bus watch, watchdog and reconnect timers.
  - GStreamer streaming threads: pad probes, `pad-added`, `webrtcbin` signals, promise callbacks. They copy their arguments, post work to the GLib thread or an event to asyncio, and return. Probes are O(1).
- **Why not a process per camera (v0):** a process cannot share a peer connection with another, so one PC per tab would be impossible, and per-process memory (~50–80 MB) multiplies by camera count. The cost is losing hard fault isolation (§12, §13).
- **Out-of-process path (planned, not built):** `MediaService` talks to the engine only through `call(op, args) → result` and a stream of plain-data events. Replacing `GstBridge` with an IPC bridge to N worker processes, each running the same engine for a subset of cameras, keeps `MediaService`, the REST/WS contract and the frontend unchanged (threading doc §7). Sessions would then be per worker, so a tab watching cameras on several workers would need one PC per worker.

### 6.3 Per-tile FPS control (and live config)

```mermaid
sequenceDiagram
  participant UI as React tile
  participant API as REST /api/stream
  participant MS as MediaService (asyncio)
  participant G as MediaEngine (GLib)
  UI->>API: PATCH /api/stream/{camera_id} {session_id, fps: 5}
  API->>MS: set_track_config(subscription_id, config)
  alt a command for this track is in flight
    MS->>MS: keep only the latest pending config (latest-wins)
  end
  MS->>G: call(apply_track_config, config, revision)
  G->>G: normalize, reserve budget delta, set capsfilter caps
  G-->>MS: accepted (status, revision, effective config)
  MS-->>UI: 200 {status, config_revision, effective_config}
  G->>G: first encoder output with new caps (IDR) observed
  G-->>UI: track_state ACTIVE (rev) via WS
```

- **FPS / resolution:** set the TrackBin `capsfilter` caps (`caps-change-mode=delayed`). `videorate` and the scaler renegotiate on the next buffer, `x264enc` reinitializes and emits an IDR with new SPS/PPS, and the browser decodes the new size on the same RTP stream. **No SDP renegotiation**; measured: new size at the receiver after 60–230 ms, FPS exact.
- **Bitrate:** set `x264enc.bitrate` while PLAYING; no keyframe.
- **Coalescing:** one in-flight command per track; rapid changes collapse to the last one (20 rapid calls → 1 apply).
- **RTSP URL / path:** `PATCH /api/cameras/{id}` hot-applies by rebuilding only the ingest (state RESTARTING); viewers keep their tracks and PC.
- **Enable/disable:** disabling removes the source and ends its tracks; enabling registers it again.
- **Camera `fps` / `resolution` fields:** a per-camera ceiling for every track of that camera (and the UI's default tile FPS). The services pass it with the viewer's request (`TrackConfig.max_*`) and the policy fits the request inside it after the source clamp, keeping the aspect ratio. `PATCH /api/cameras/{id}` changing either re-applies it to every open track as a normal track reconfigure (no renegotiation); each track keeps its viewer's own request, so raising the ceiling restores it.

### 6.4 Signaling and track mapping

- **One WS = one session = one `webrtcbin` = one `RTCPeerConnection`.** The server mints a random UUIDv4 `session_id` when `/ws` opens and closes the session, with all its tracks, when the socket closes.
- **Tracks are managed over REST, addressed by camera:** `POST/PATCH/DELETE /api/stream/{camera_id}` with the `session_id`. One track per camera per session keeps `camera_id` a sufficient address.
- **Offers flow server → client over WS**, answers and ICE client → server. The client binds m-lines to tiles through `mid_mapping`, never through `ontrack` order; stale answers are rejected by `negotiation_revision`, and a `signal` carrying another `session_id` is rejected.
- **Unsubscribe sends no offer** (the slot is parked); reusing a slot sends one, only to deliver the new mapping.
- Outbound session messages use a bounded per-socket queue. A full queue closes the socket (`1008`), because an offer or candidate cannot be dropped without breaking the PC; the client reconnects into a new session and re-POSTs its tiles.

---

## 7. Control plane: asyncio and GLib

Details: threading doc §3–§8.

```mermaid
flowchart LR
  subgraph AIO[asyncio thread]
    REST[REST / WS] --> MS[MediaService]
    MS --> OPS[per-subscription op queue<br/>latest-wins, revisions]
    EC[event consumer] --> OUT[StatusRegistry, Hub,<br/>camera_logs, signaling router]
    STATS[stats reader 1 s] --> HUB2[Hub]
    HBW[heartbeat watchdog]
  end
  subgraph BR[GstBridge]
    CALL["call(fn, args, timeout)<br/>GLib.idle_add PRIORITY_DEFAULT + Future"]
    POST["post_event()<br/>call_soon_threadsafe"]
    CELL[latest-value stats cells]
  end
  subgraph GL[GLib thread]
    ME[MediaEngine]
    TICK[heartbeat 500 ms, watchdog 1 s]
  end
  OPS --> CALL --> ME
  ME --> POST --> EC
  ME --> CELL --> STATS
  TICK -. last_tick .-> HBW
```

- **Two-way, non-blocking dispatch.** asyncio → GLib: `bridge.call()` schedules the function with `GLib.idle_add` at `PRIORITY_DEFAULT` (not the idle default, so bus traffic cannot starve commands) and awaits a `Future` with a timeout (5 s). GLib/streaming → asyncio: `post_event()` via `call_soon_threadsafe`. Neither side ever waits synchronously on the other.
- **Lifecycle events vs stats.** Lifecycle events (source/track/session state, offers, ICE, errors) are never dropped; their rate is bounded by entity count. High-rate numbers (FPS, bitrate, last frame time) are latest-value cells read on the 1 s tick, so they cannot crowd out lifecycle events.
- **Back-pressure.** At most 256 pending GLib commands; beyond that, commands are rejected as busy instead of queuing a reconnect storm.
- **Timeouts are not cancellations.** A command that timed out after it started still finishes; commands are idempotent or roll back on their own.
- **Liveness.** A 500 ms GLib heartbeat; if it is older than 3 s, the engine is `STALLED`, new media commands are rejected with an explicit error, and `media_state` is broadcast. REST, status and WS keep working. A transient stall recovers by itself; a call hung in native code does not (§13).
- **Startup / shutdown** follow a fixed order inside the FastAPI lifespan (threading doc §5); every shutdown step is time-bounded so a hung engine cannot hang the process exit.
- **Enforced by tests:** a GLib-thread spy, an import-boundary test (only the media engine imports `Gst`), and plain-data checks on everything crossing the bridge.

---

## 8. APIs and realtime protocol

Full contracts: [backend-fastapi-async-camera-crud-metrics-spec.md](backend-fastapi-async-camera-crud-metrics-spec.md), stream doc §5.1, [frontend/API_WIRING.md](../frontend/API_WIRING.md).

| Method & path | Purpose |
|---|---|
| `GET/POST /api/cameras`, `GET/PATCH/DELETE /api/cameras/{id}` | Camera CRUD; every mutation re-syncs the engine and broadcasts `camera_changed` |
| `GET /api/cameras/{id}/status` | Runtime `CameraStatus` from `StatusRegistry` |
| `GET /api/cameras/logs?camera_id=\|path=&limit=&offset=` | Camera logs, newest first |
| `GET /api/metrics` | Latest system metrics (fallback when the WS is down) |
| `POST/PATCH/DELETE /api/stream/{camera_id}` | Add / reconfigure / remove the camera's track in the caller's session |
| `GET /api/health` | DB ping |
| `WS /ws` | `snapshot`, `session`, `status`, `stats`, `metrics`, `camera_changed`, `camera_log`, `media_state`, `signal`, `track_state`, `session_state`, `error` |

**Data model (PostgreSQL):**

- `cameras`: `id` (UUIDv7), `name`, `path` (unique, matches the MediaMTX path), `rtsp_url` (server only; the stream URL `rtsp_url/path` is derived, never stored), `resolution` (enum up to `1920x1080`), `fps` (1–60), `enabled`, timestamps.
- `camera_logs`: `id` (UUIDv7), `camera_id` (FK, cascade), `state`, `raw_log` (null for success/info), `created_at`; index `(camera_id, created_at DESC)`.
- Runtime state (status, stats, sessions, tracks) is in memory only.

---

## 9. Metrics and measured results

### 9.1 What is measured and where

| Metric | Source |
|---|---|
| System CPU / RAM | `psutil`, every 1 s |
| GPU | Selected once at startup: NVIDIA NVML → Intel RC6 residency (sysfs) → AMD `gpu_busy_percent` → `null` (UI shows N/A) |
| Server FPS per camera | Probes after `h264parse` (ingest) and after the decoder (decode) |
| Server FPS / bitrate per track | Counters at the TrackBin output |
| Encode latency | Probes before and after the encoder, frames paired by order (x264 rewrites timestamps) |
| Client FPS, jitter-buffer delay, RTT, bitrate | `RTCPeerConnection.getStats()` in the browser |

### 9.2 Results (backend image, Intel Core i5-1145G7, 4C/8T, Iris Xe, GStreamer 1.24.2)

Sources: MediaMTX paths fed from the sample files (three 1080p30 and one 720p30 at 11–20 Mbps, one 1080p60 at 5.5 Mbps). Full tables: stream doc §9.

| Measurement | Result |
|---|---|
| Decode only, 4 cameras | 0.9 cores, 11% CPU |
| Encode capacity, x264, 4 warm 1080p sources | 32 × 640x360@5: 17% CPU. 32 × 1280x720@15 (442 Mpx/s): 78% CPU, at the limit. 8 × 1080p30: 43% CPU. 16 × 1080p30 (857 Mpx/s): 92% CPU, worst track at 80% of target FPS, **not sustained** |
| Encode capacity, VA-API (CQP only on this host) | 8 × 1080p30 at 23% CPU / 48% GPU; 16 × 1080p30 saturates the GPU (85%); 32 × 720p15 saturates the CPU (scaling and upload stay in software) |
| Encode latency, sustained rows | p95 ≤ 25 ms |
| 600 s soak: 4 cameras, 2 sessions, 8 mixed tracks | Worst 10 s FPS deviation ≤ 2.1%; 0 errors, 0 failed tracks, 0 reconnects, 0 session drops. **Memory grew 21–34 MB (limit was 20 MB)**, see §13 |
| First frame after the answer | 0.27 s |
| Resize / FPS change | New size at the receiver in 0.06–0.23 s, 0 offers |
| Publisher restart on the RTSP server | RECONNECTING in 0.01 s, CONNECTED again in 3.0 s; other cameras unaffected |
| Browser closed without BYE | Detected in 3.1 s with a 3 s test timeout (6 s default) |
| 300 subscribe/unsubscribe cycles | Element count back to baseline, slots stay at 2, RSS slope < 5 MB / 100 cycles |

---

## 10. Assumptions

| # | Assumption | If it does not hold |
|---|---|---|
| A1 | Sources are H.264 over RTSP, interleaved TCP, without B-frames issues for WebRTC | Other codecs need another depay/parse/decoder in the SourceBin; the track side re-encodes anyway, so output stays H.264 |
| A2 | Few viewers per camera (operators), so encoder sharing is not worth its complexity | Many viewers with identical settings make per-track encoding wasteful; reintroduce sharing behind the same API, driven by benchmark data |
| A3 | Viewers and backend are on a LAN or localhost; ICE host candidates are enough | Remote viewers need STUN/TURN; there is none |
| A4 | The backend runs on Linux with host networking | Bridged Docker needs a fixed UDP port range and 1:1 NAT for ICE |
| A5 | A single machine serves all cameras; ~32 channels is the target, not 80+ | Above that, partition across processes or hosts (§14) |
| A6 | Every enabled camera is decoded continuously, even with no viewer | Acceptable at 32 channels on hardware decode or small streams; at scale, decoding on demand would trade status fidelity for CPU |
| A7 | Browsers decode H.264 at an IDR resolution change on the same RTP stream, within the negotiated level | Verified in the in-process `webrtcbin` receiver and Chromium; other browsers should be checked |
| A8 | Sample streams loop with `-c:v copy`; MediaMTX serves them intact for the paths used in tests | High-bitrate files with large I-frames (`far.mp4`) overflow MediaMTX's per-reader queue; raise `writeQueueSize` |
| A9 | One trusted user population; the API is on localhost | No auth, no ACL (§13) |
| A10 | Budget numbers measured on the i5-1145G7 transfer roughly to the target machine | Re-run `scripts/media/bench.py` on new hardware and set `MEDIA_BUDGET_*` from it |

---

## 11. Constraints

- **GStreamer 1.24.2 / PyGObject** are only in the backend Docker image; the media layer is off (`MEDIA_ENABLED=false`) on host development, and the app must still import there.
- **Python and GStreamer share one process and the GIL.** Python code on hot paths (probes) must stay O(1); JSON, DB and logging stay off the GLib thread.
- **`webrtcbin` behavior** fixes several choices: sink pads cannot be released without leaving the m-line behind, a parked slot must stay `sendonly`, each slot must keep one SSRC and continuous sequence numbers, the SSRC must be pinned in the RTP caps before the first offer, and MIDs must be read from the offer before an answer arrives (stream doc §8).
- **H.264 level is fixed at negotiation.** Resolution changes do not renegotiate, so the negotiated `profile-level-id` (4.0) must cover the largest configuration the policy allows (1080p30).
- **Intel VA-API on the test host exposes only `vah264lpenc` with CQP** (no HuC firmware loaded): no bitrate target, upstream force-key-unit ignored, a ~3 s output pause after a resize in the full graph.
- **The browser limits the grid:** each tile is a decoder in the tab; one tab's PC is capped at 16 tracks by policy.
- **Single writer to the DB** (asyncio); engine events reach the DB only through the event consumer.
- **Assessment scope:** Docker Compose on one machine, sample files instead of real cameras.

---

## 12. Trade-offs

| Decision | Gained | Given up |
|---|---|---|
| One process, one pipeline (vs process per camera) | One PC per tab for any mix of cameras; shared raw frames; lower memory; simpler IPC | Hard fault isolation: a native hang or crash affects every camera, and only a process restart recovers it |
| Per-track encoder (vs shared profile encoders) | Full independence of FPS/size/bitrate per tile; per-track keyframes and PLI; no profile lifecycle logic | Encode cost is linear in tiles: 50 viewers of one camera = 50 encoders. Needs admission control |
| One PC per tab carrying N tracks (vs one PC per tile) | One ICE/DTLS handshake; BUNDLE; browser handles 16–32 tiles | Renegotiation on subscribe; MID mapping and slot reuse logic; a broken PC takes all tiles of the tab with it |
| Caps change instead of renegotiation for FPS/size | 60–230 ms switch, no offer/answer round trip | One IDR (bitrate spike) per change; level must be negotiated up front for the largest size |
| Park-and-reuse sink slots | Bounded m-line count under churn; no offer on unsubscribe | Idle m-lines stay in the SDP up to the session's peak; SSRC bookkeeping per slot |
| Always ingest enabled cameras | Status, uptime and reconnect work with nobody watching; instant first frame | Decode CPU for unwatched cameras |
| Leaky queues, latency over completeness | Stale frames dropped instead of building delay | Frames are lost under load instead of slowed down |
| Software x264 by default (vs VA-API) | Bitrate control, keyframe-on-demand, predictable reconfiguration | ~2× the CPU of VA-API for full-HD tracks |
| GLib thread owns the graph (actor) | No locks around multi-step graph mutation; consistent view with bus/timers | Every command hops threads; the GLib thread is a single point of serialization |
| Status in RAM, logs in DB | Cheap status updates; durable history of incidents | Status resets on restart (rebuilt within seconds from live ingest) |
| REST for tracks, WS for signaling | Plain HTTP errors (404/409/422/503) per tile; WS stays one multiplexed channel | Two channels to keep consistent; a POST must carry the WS-minted `session_id` |

---

## 13. Limitations and known gaps

| # | Limitation | Impact | Mitigation / next step |
|---|---|---|---|
| L1 | **A GStreamer call hung in native code cannot be interrupted** (e.g. `set_state(NULL)` on a stuck decoder). The decoder-hang case v0 handled with `kill -9` has no in-process recovery | Heartbeat marks the engine STALLED, media commands fail, REST/WS keep working; video stops for all cameras until the process restarts | Container restart policy / supervisor. If frequent, move the engine into worker processes (§6.2) |
| L2 | No P1/P2 split in the watchdog: a hung decoder with live ingest is treated like a lost stream (reconnect), not as a decoder fault | Reconnect may not clear a stuck decoder; a hang inside native code becomes L1 | Compare ingest vs decode counters to classify; restart policy as above |
| L3 | **Soak memory growth 21–34 MB / 10 min** exceeds the 20 MB target | Long runs grow RSS | Attributed to `avdec_h264` decoding the looped sample streams (reproduces with plain `gst-launch`), not to engine objects. Re-check with real cameras; then try a newer GStreamer/libav |
| L4 | Encode cost is linear in tiles; one machine sustains ~32 × 720p15 or ~8 × 1080p30 with x264 | Large grids at high quality are rejected or clamped by the budget | Grid defaults to small sizes; VA/NVENC; partition across workers |
| L5 | VA-API on the test host is CQP-only, ignores keyframe requests and pauses ~3 s after a resize | Not a drop-in replacement; `auto` selects it only where bitrate control exists | Enable HuC (`i915.enable_guc=2`) and re-test; test NVENC on NVIDIA hosts |
| L6 | Every enabled camera is decoded continuously | CPU spent on unwatched cameras; the first limit at 80+ channels with software decode | Hardware decode; decode-on-demand with a lightweight liveness check |
| L7 | No STUN/TURN; host networking required | Works only on LAN/localhost | Add STUN/TURN and a fixed UDP port range for non-host deployments |
| L8 | No authentication or authorization; `rtsp_url` (with credentials) returned as-is; no limit on WS connections or body size | Unsafe outside localhost | See [tech-debt.md](tech-debt.md) SEC-1..SEC-5 |
| L9 | A camera `fps`/`resolution` edit that lands while a track of that camera is still being subscribed is not pushed to that track | That track runs under the old ceiling until its next PATCH | Re-check the camera config after `open_track` returns |
| L10 | No camera restart endpoint (`POST /api/cameras/{id}/restart`) | Operator cannot force a reconnect except by toggling `enabled` | Add the endpoint on top of `update_source` |
| L11 | `per_worker` metrics are empty (single process) | No per-channel CPU/RAM | Per-track encode latency and FPS are available; per-process metrics come with workers |
| L12 | A broken PC or WS drop closes the whole session | Every tile of the tab re-subscribes after reconnect | Accepted; reconnect takes about one offer/answer round trip |
| L13 | Browsers other than Chromium not verified for mid-stream resolution changes | Possible decode glitches elsewhere | Test Firefox/Safari before claiming support |
| L14 | Budget limits other than pixel rate (bitrate, encoder sessions) are placeholders | Under-protection on hardware with session limits | Measure and set per deployment |

---

## 14. Operations and scaling from 8 to 80+ channels

| Situation | Handling |
|---|---|
| Stream drops / TCP stall | Watchdog (no frame 5 s) or bus error → RECONNECTING; rebuild only the ingest with backoff 1 → 30 s; tracks and PCs stay; log row + WS alert |
| Publisher restarts (EOS from MediaMTX) | EOS dropped at the tee; immediate reconnect (measured 3.0 s back to CONNECTED) |
| Camera unreachable for long | DISCONNECTED after 5 attempts; retries every 30 s indefinitely |
| Decoder hang | Watchdog reconnects; if the hang blocks the GLib thread, heartbeat → STALLED, process restart (L1) |
| Engine command slow or failing | Per-call timeout; error to that client only; the track rolls back to its previous config |
| Memory growth | Leaky 2-buffer queues bound per-track buffering; probes removed on dispose; slot SSRC reuse removes per-cycle `rtpbin` growth; residual decode growth under investigation (L3) |
| Slow WS client | Bounded per-socket queue; the socket is closed when full, the client reconnects |

**Bottlenecks as channels grow, in the order they appear:**

1. **Encode CPU (first).** With x264 the budget is ~400 Mpx/s on the test machine, and many small scaled tracks cost more per pixel than few large ones because each track scales and converts its own frames. Levers: small grid presets (640x360@5 costs ~0.5% CPU per track), hardware encode, partitioning.
2. **Decode CPU for always-on ingest.** 4 × 1080p sources cost ~0.9 cores in software; 80 such sources would need ~18 cores before any encode. Levers: hardware decode (VA/NVDEC), lower-resolution substreams from cameras, decode-on-demand.
3. **Hardware encoder limits.** The iGPU's fixed-function encoder saturated at ~857 Mpx/s; consumer NVIDIA GPUs cap concurrent NVENC sessions.
4. **Single process and GIL.** One GLib thread serializes all graph commands, and probe callbacks share the GIL across ~100+ streaming threads. Lever: N worker processes behind the IPC bridge (§6.2), each with its own pipeline and GLib thread.
5. **Client.** A browser cannot decode 80 tiles; one tab is capped at 16 tracks. Levers: paginate the grid, subscribe only visible tiles, small sizes for grid tiles and a single large track for focus.
6. **Network egress.** Σ bitrate over all tracks of all viewers; tracked by the bitrate budget.
7. **Control plane.** WS broadcast of stats/status grows with channels × clients; bounded today by 1 s cells and per-socket queues.

The path to 80+ channels: hardware decode and encode first, then worker processes behind the existing bridge contract, then multiple hosts with cameras partitioned by `source_id`.

---

## 15. Related documents

| Document | Content |
|---|---|
| [gstreamer_multicamera_webrtc_architecture.md](gstreamer_multicamera_webrtc_architecture.md) | Data plane in detail: ADRs, SourceBin/TrackBin elements, track policy, budget, WebRTC session and MID mapping, runtime lifecycle, spike results, benchmarks |
| [gstreamer_control_plane_threading.md](gstreamer_control_plane_threading.md) | Thread model, `GstBridge`, dispatch rules and pitfalls, lifecycle, liveness |
| [backend-fastapi-async-camera-crud-metrics-spec.md](backend-fastapi-async-camera-crud-metrics-spec.md) | Backend layering, DB schema, REST and WS contracts, metrics providers |
| [tech-debt.md](tech-debt.md) | Known security and functional debt |
| [../frontend/API_WIRING.md](../frontend/API_WIRING.md) | Frontend ↔ backend contract, WebRTC flow from the client side |
