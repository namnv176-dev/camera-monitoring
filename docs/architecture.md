# Camera Management and Video Streaming: System Architecture

> **Status:** consolidated design, 2026-12-12; supersedes v0 ("transcode per FPS profile, one worker process per camera").
> **Role:** the entry point of the design. It states what the system does, why it is built this way, what it assumes and where it stops working. Element-level detail is in the **stream doc** ([gstreamer_multicamera_webrtc_architecture.md](gstreamer_multicamera_webrtc_architecture.md)), thread-level detail in the **threading doc** ([gstreamer_control_plane_threading.md](gstreamer_control_plane_threading.md)). Requirement coverage, measured results and the scaling analysis are in [results-and-operations.md](results-and-operations.md); the submission report is [report/report.md](../report/report.md).

## Contents

1. [Scope](#1-scope)
2. [How the design evolved](#2-how-the-design-evolved)
3. [System overview](#3-system-overview)
4. [Data plane](#4-data-plane)
5. [Channel monitoring and state machines](#5-channel-monitoring-and-state-machines)
6. [Core design decisions](#6-core-design-decisions)
7. [Control plane](#7-control-plane)
8. [APIs and data model](#8-apis-and-data-model)
9. [Assumptions](#9-assumptions)
10. [Constraints](#10-constraints)
11. [Trade-offs](#11-trade-offs)
12. [Limitations and known gaps](#12-limitations-and-known-gaps)
13. [Related documents](#13-related-documents)

---

## 1. Scope

The system ingests RTSP cameras, shows them in a web grid with per-tile FPS control, and manages camera configuration and channel health ([assessment.md](../assessment.md); coverage table in [results-and-operations.md §0](results-and-operations.md#0-summary-and-requirement-coverage)). Out of scope: audio, recording, analytics, PTZ, authentication, multi-host deployment.

## 2. How the design evolved

| Aspect | v0: initial | v1: shared quality profiles | **Current: per-track encoding** |
|---|---|---|---|
| Process model | One worker process per camera | One process, one pipeline | **One process, one pipeline; GLib thread owns it, asyncio drives it through a bridge** |
| Encoders | One per FPS profile per camera | One per (camera, profile), shared via an encoded tee | **One per tile, on the camera's raw tee** |
| Peer connections | One per tile | One per client | **One per browser tab, N tracks** |
| FPS change | Move the viewer between profile tees | Switch profile | **Update the tile's `capsfilter`; no renegotiation** |

- **v0 → v1:** one peer connection per tile does not scale (32 tiles = 32 ICE/DTLS handshakes), and a process per camera cannot put several cameras into one peer connection.
- **v1 → current:** profile refcounting, idle TTL and branch switching were most of the complexity, and shared encoders coupled viewers (one lossy client's PLI forced keyframes on everyone). Viewers per camera are few (operators), so sharing saved little. Per-track encoding makes tiles independent; its cost is bounded by an encode budget.
- **Kept from v0:** control/data plane separation, media straight to the browser, a single DB writer, ingest tied to the camera rather than the viewers, decode once per camera, frame-timestamp watchdog, exponential backoff, structured logs. Worker processes remain the scaling path (§6.2).

## 3. System overview

```mermaid
flowchart LR
  subgraph SRC["Video source (Docker)"]
    FILE[("video/*.mp4<br/>H.264, looped")] --> FF["ffmpeg -stream_loop -1 -re -c:v copy"]
    FF --> MTX["MediaMTX<br/>rtsp://127.0.0.1:8554/{path}"]
  end

  subgraph BE["Backend process (Docker, host network)"]
    subgraph AIO["asyncio thread"]
      API["REST: cameras, logs, stream, metrics"]
      WS["WS /ws: status, stats, metrics,<br/>camera_log, signaling"]
      MS["MediaService<br/>op queues, events, heartbeat"]
      MET["MetricsCollector 1 s"]
      SR["StatusRegistry (RAM)"]
      API --> MS
      WS --> MS
      MS --> SR
      MET --> WS
    end
    BR{{"GstBridge"}}
    subgraph GL["GLib thread + streaming threads"]
      SB["SourceBin per camera<br/>rtspsrc, depay, parse, decode, raw tee"]
      TB["TrackBin per tile<br/>queue, rate, scale, capsfilter, x264, pay"]
      WB["webrtcbin per browser tab"]
      SB --> TB --> WB
    end
    MS <--> BR <--> SB
  end

  DB[("PostgreSQL<br/>cameras, camera_logs")]
  UI["React SPA"]

  API --> DB
  MS -->|camera_logs| DB
  MTX -->|"RTSP/TCP"| SB
  UI <-->|REST| API
  UI <-->|"1 WS per tab"| WS
  WB ==>|"WebRTC, 1 peer connection per tab"| UI
```

| Component | Technology | Role |
|---|---|---|
| Video source | MediaMTX 1.22 + ffmpeg | Simulated cameras, H.264 copied without re-encode |
| Backend | Python 3.12, FastAPI, asyncio | REST, WS hub, signaling, status, metrics, logs |
| Media engine | GStreamer 1.24.2 via PyGObject, same process | Ingest, decode, per-tile encode, WebRTC |
| Database | PostgreSQL 16, SQLAlchemy 2 async, Alembic | Camera config and logs; runtime state in RAM |
| Frontend | React, Vite, TypeScript | Grid, CRUD, logs, metrics |

**Principles:**

- **Control plane vs data plane.** REST, signaling, status and metrics go through asyncio; no frame ever passes through Python.
- **Single DB writer.** The engine emits events; the asyncio event consumer writes `camera_logs`.
- **Ingest follows the camera, not the viewers.** Every enabled camera is decoded even when unwatched, so status, uptime and reconnect work with the grid closed.
- **The DB is the source of truth; the engine is a cache of it,** re-synced at startup and on every camera create/update/delete.

## 4. Data plane

```mermaid
flowchart LR
  subgraph SB["SourceBin (per enabled camera)"]
    RS["rtspsrc tcp, 200 ms"] --> DP["depay, h264parse"]
    DP -->|"probe: ingest fps"| DEC["avdec_h264"]
    DEC -->|"probe: last frame, decode fps,<br/>drop EOS"| T{{"raw tee"}}
  end
  subgraph TB1["TrackBin (per tile)"]
    Q["queue leaky, 2 buffers"] --> VR["videorate"] --> VS["videoconvertscale"] --> CF["capsfilter<br/>WxH@fps"] --> EN["x264enc"] --> PAY["h264parse, rtph264pay"]
  end
  T --> Q
  PAY --> W["webrtcbin slot of the viewer's session"]
```

- **SourceBin:** decodes once per camera; buffers fan out by reference. Reconnect and URL change rebuild only the ingest in front of a persistent tee, so tiles and peer connections survive. EOS is dropped at the tee so a publisher restart cannot end every tile.
- **TrackBin:** each tile owns its chain and thread; a slow encoder drops frames in its own queue. The `capsfilter` is the control point for size and FPS. New tracks start with an IDR; PLI/FIR become keyframes on that track only.
- **Session:** one `webrtcbin` per tab, BUNDLE, H.264 level pinned at 4.0. Sink pads are a slot pool: unsubscribing parks a slot (`sendonly`, no packets) and the next subscribe reuses it, so m-lines never exceed the session's peak track count. A probe on `nicesrc` reports a vanished browser after 6 s of silence.

Element choices and the spikes behind them: stream doc §4 and §8.

## 5. Channel monitoring and state machines

### 5.1 Source (camera channel)

```mermaid
stateDiagram-v2
  [*] --> CONNECTING: camera enabled
  CONNECTING --> CONNECTED: first decoded frame
  CONNECTING --> RECONNECTING: bus error / EOS / no frame within 5 s
  CONNECTED --> RECONNECTING: bus error / EOS / no frame for 5 s
  CONNECTED --> RESTARTING: RTSP URL or path changed
  RESTARTING --> CONNECTED: first frame from the new URL
  RESTARTING --> RECONNECTING: attempt failed
  RECONNECTING --> CONNECTED: a retry receives frames
  RECONNECTING --> DISCONNECTED: 5 failed attempts
  DISCONNECTED --> CONNECTED: a retry (16 s, then every 30 s) receives frames
  CONNECTED --> [*]: disabled or deleted
```

- **Detection:** the bus (ERROR, EOS caught at the tee) for explicit failures, and a watchdog for silent ones: a probe after the decoder stamps the last decoded frame, and a 1 s GLib timeout compares it with `no_frame_timeout_s` (5 s). This is the assessment's incident definition.
- **Backoff:** 1, 2, 4, 8, 16, 30 s (capped) on GLib timeouts. The 5th failure in a row shows the channel as Disconnected, ~15 s after the incident when attempts are refused at once and ~37 s when each attempt waits out the 5 s timeout. Retries continue: the first one after Disconnected waits 16 s, later ones 30 s.
- **Status:** the event consumer maintains `CameraStatus {state, reconnect_count, connected_since, last_error, last_frame_at}`. `reconnect_count` increments on each entry into RECONNECTING; the UI computes uptime from `connected_since`. `last_frame_at` comes from the stats cells (1 s), not from state events.
- **Logs and alerts:** every state change is a `camera_logs` row and a WS `camera_log` message; `raw_log` holds the reason for warnings and errors.

| Internal state | Displayed as |
|---|---|
| `CONNECTED` | Connected |
| `CONNECTING`, `RECONNECTING`, `RESTARTING` | Reconnecting |
| `DISCONNECTED` | Disconnected |
| `DISABLED` | Disabled |

### 5.2 Track, session and engine

- **Track:** `REQUESTED → ATTACHING → NEGOTIATING → ACTIVE ⇄ RECONFIGURING → DETACHING → CLOSED`, `FAILED` from any active state. ACTIVE means the answer for its revision is applied **and** the encoder has produced output; a successful SDP exchange alone is not video on screen. A reconfiguration not seen at the encoder within 3 s is rolled back. Removing a camera ends its tracks as `FAILED: source removed`.
- **Session:** `NEW → NEGOTIATING → CONNECTED → DISCONNECTED/FAILED → CLOSED`. An offer unanswered for 15 s is abandoned.
- **Engine:** `RUNNING` / `STALLED` (GLib heartbeat older than 3 s), broadcast as `media_state`.

## 6. Core design decisions

### 6.1 Stream processing: decode once, encode per tile

Chosen over shared profile encoders (coupled viewers, complex lifecycle), RTSP passthrough with client-side frame dropping (no bandwidth saving; FPS only cosmetic) and keyframe-only passthrough (FPS bound to the GOP). Its cost, linear in tiles, is controlled by **admission**: requests are normalized (clamped to the source and to the camera's `fps`/`resolution` ceiling, FPS snapped to {1, 5, 10, 15, 20, 25, 30}, bitrate 100–8000 kbps) and reserved against a 400 Mpx/s pixel-rate budget measured on the test machine. Detail: stream doc §4.3–§4.4.

### 6.2 Concurrency structure

- **One process, one pipeline.** GStreamer is already multi-threaded (a thread per source, queue and encoder) and media never touches the GIL; Python runs only short callbacks.
- **Strict thread ownership:** asyncio holds only IDs and DTOs; one GLib thread is the only one that mutates the graph; streaming threads copy their arguments, post, and return (threading doc §1–§3).
- **Why not a process per camera:** one peer connection cannot span processes, so one connection per tab would be impossible, and per-process memory (~50–80 MB) multiplies by camera count. The cost is losing hard fault isolation (§12, L1).
- **Planned path out of process:** `MediaService` talks to the engine only through `call(op, args)` and plain-data events, so the bridge can become IPC to N workers without changing the REST/WS contract or the frontend. A tab watching cameras on several workers would then need one peer connection per worker.

### 6.3 Per-tile FPS and live configuration

- **FPS / resolution:** set the TrackBin `capsfilter` caps; x264 reinitializes with an IDR and the browser decodes the new size on the same RTP stream. No SDP renegotiation.
- **Bitrate:** `x264enc.bitrate` while PLAYING.
- **Coalescing:** one in-flight command per tile; rapid changes collapse to the latest.
- **RTSP URL / path:** `PATCH /api/cameras/{id}` rebuilds only the ingest (RESTARTING); viewers keep their tracks.
- **Camera `fps` / `resolution`:** a ceiling for every tile of that camera, re-applied to open tiles as normal reconfigurations. Each tile keeps its viewer's own request, so raising the ceiling restores it.
- **Enable / disable:** adds or removes the source and its tracks.

### 6.4 Signaling and track mapping

- **One WS = one session = one `webrtcbin` = one `RTCPeerConnection`.** The server mints a random `session_id` when `/ws` opens and closes the session with the socket.
- **Tracks over REST, addressed by camera:** `POST/PATCH/DELETE /api/stream/{camera_id}` with the `session_id`, so each tile gets plain HTTP errors.
- **Offers server → client over WS**, carrying `mid_mapping` and `negotiation_revision`; the client binds m-lines to tiles only through the mapping. Unsubscribe sends no offer.
- Contract and rules (early ICE candidates, stale answers, bounded socket queues): stream doc §5.1.

## 7. Control plane

- **Two-way, non-blocking dispatch.** asyncio → GLib with `bridge.call()` (`idle_add` at `PRIORITY_DEFAULT` + a future, 5 s timeout); GLib → asyncio with `call_soon_threadsafe`. Neither side waits synchronously on the other.
- **Lifecycle events vs stats.** Lifecycle events are never dropped; high-rate numbers are latest-value cells read every second.
- **Back-pressure:** at most 256 pending GLib commands.
- **Liveness:** a 500 ms GLib heartbeat; after 3 s without one the engine is `STALLED`, media commands fail explicitly, REST/WS keep working.
- **Startup and shutdown** follow a fixed order in the FastAPI lifespan, every step time-bounded.

Detail: threading doc.

## 8. APIs and data model

| Method and path | Purpose |
|---|---|
| `GET/POST /api/cameras`, `GET/PATCH/DELETE /api/cameras/{id}` | Camera CRUD; every mutation re-syncs the engine and broadcasts `camera_changed` |
| `GET /api/cameras/{id}/status` | Runtime `CameraStatus` |
| `GET /api/cameras/logs` | Camera logs, newest first |
| `GET /api/metrics` | Latest system metrics |
| `POST/PATCH/DELETE /api/stream/{camera_id}` | Open / reconfigure / close the camera's track in the caller's session |
| `GET /api/health` | DB ping |
| `WS /ws` | `snapshot`, `session`, `status`, `stats`, `metrics`, `camera_changed`, `camera_log`, `media_state`, `signal`, `track_state`, `session_state`, `error` |

PostgreSQL holds `cameras` (`id` UUIDv7, `name`, unique `path`, server-only `rtsp_url`, `resolution` up to 1080p, `fps` 1–60, `enabled`) and `camera_logs` (`camera_id` FK with cascade, `state`, `raw_log`, `created_at`, indexed by camera and time). Status, stats, sessions and tracks live in memory. Contracts: [backend spec](backend-fastapi-async-camera-crud-metrics-spec.md), stream doc §5.1, [frontend/API_WIRING.md](../frontend/API_WIRING.md).

## 9. Assumptions

| # | Assumption | If it does not hold |
|---|---|---|
| A1 | Sources are H.264 over RTSP/TCP | Add a depay/parse/decoder per codec; output stays H.264 since tracks re-encode |
| A2 | Few viewers per camera (operators) | Identical requests make per-track encoding wasteful; reintroduce sharing behind the same API, based on benchmarks |
| A3 | Viewers on LAN or localhost; ICE host candidates suffice | Remote viewers need STUN/TURN |
| A4 | Linux with host networking | Bridged Docker needs a fixed UDP port range and 1:1 NAT |
| A5 | One machine, ~32 channels | Beyond that, partition across processes or hosts ([results-and-operations.md §4.4](results-and-operations.md#44-first-bottleneck-from-8-to-80-channels)) |
| A6 | Every enabled camera is decoded continuously | At scale, decode on demand trades status fidelity for CPU |
| A7 | Browsers decode an IDR resolution change on the same RTP stream | Verified in Chromium and the in-process receiver only |
| A8 | MediaMTX serves the looped samples intact | Large-I-frame files (`far.mp4`) need a larger `writeQueueSize` |
| A9 | Trusted users, API on localhost | No auth or ACL (§12) |
| A10 | Budgets measured on the i5-1145G7 transfer roughly | Re-run `scripts/media/bench.py` and set `MEDIA_BUDGET_*` |

## 10. Constraints

- GStreamer 1.24.2 and PyGObject exist only in the backend image; on the host the media layer is off (`MEDIA_ENABLED=false`) and the app must still import.
- Python and GStreamer share one process and the GIL: probes stay O(1); JSON, DB and logging stay off the GLib thread.
- `webrtcbin` behaviour fixes several choices: sink pads cannot be released cleanly, parked slots must stay `sendonly`, each slot keeps one SSRC and continuous sequence numbers, SSRC is pinned before the first offer, MIDs are read from the offer (stream doc §8).
- The H.264 level is fixed at negotiation, so level 4.0 must cover the largest allowed size.
- Intel VA-API on the test host is CQP-only (no HuC firmware).
- The browser limits the grid: each tile is a decoder; a session is capped at 16 tracks.

## 11. Trade-offs

| Decision | Gained | Given up |
|---|---|---|
| One process, one pipeline | One peer connection per tab for any camera mix; shared raw frames; less memory | Hard fault isolation: a native hang stops every camera until restart |
| Per-track encoder | Independent FPS/size/bitrate and keyframes per tile; no profile lifecycle | Encode cost linear in tiles; needs admission control |
| One peer connection per tab | One handshake; browser handles 16–32 tiles | Renegotiation on subscribe; MID mapping and slot logic; a broken connection takes every tile of the tab |
| Caps change instead of renegotiation | 60–230 ms switch | One IDR per change; level negotiated up front |
| Park-and-reuse slots | Bounded m-lines; no offer on unsubscribe | Idle m-lines stay up to the session's peak |
| Always ingest enabled cameras | Status and uptime with nobody watching; instant first frame | Decode CPU for unwatched cameras |
| Leaky queues | No delay build-up | Frames lost under load |
| x264 by default | Bitrate control, keyframes on demand, predictable reconfiguration | ~2× the CPU of VA-API at full HD |
| GLib thread owns the graph | No locks around multi-step mutations | Every command hops threads; one serialization point |
| Status in RAM, logs in DB | Cheap updates; durable incident history | Status resets on restart (rebuilt within seconds) |
| REST for tracks, WS for signaling | Per-tile HTTP errors; one multiplexed WS | Two channels to keep consistent |
| No Redis or other shared store | One backend and one Postgres to run; nothing extra to deploy for a single-instance, localhost system | No connection, rate or quota limits on API clients (L15) |

## 12. Limitations and known gaps

| # | Limitation | Impact | Next step |
|---|---|---|---|
| L1 | A GStreamer call hung in native code cannot be interrupted | Engine STALLED; video stops for all cameras until a process restart; REST/WS keep working | Restart policy; worker processes (§6.2) |
| L2 | The watchdog does not separate a hung decoder from a lost stream | Reconnect may not clear a stuck decoder | Compare ingest and decode counters |
| L3 | Soak memory grows 21–34 MB per 10 min (target 20 MB) | RSS grows on long runs | Traced to decoding the looped samples; re-check with real cameras, then newer GStreamer/libav |
| L4 | Encode cost linear in tiles: ~32 × 720p15 or ~8 × 1080p30 with x264 on the test laptop | Large high-quality grids are clamped or rejected | Small grid sizes; VA/NVENC; workers |
| L5 | VA-API on the test host: CQP only, ignores keyframe requests, ~3 s pause after resize | Not a drop-in replacement | Enable HuC; test NVENC |
| L6 | Every enabled camera is decoded continuously | First limit at 80+ channels with software decode | Hardware decode; decode on demand |
| L7 | No STUN/TURN; host networking required | LAN/localhost only | STUN/TURN, fixed UDP port range |
| L8 | No authentication; `rtsp_url` returned as stored | Unsafe outside localhost | [tech-debt.md](tech-debt.md) SEC-2, SEC-5 |
| L9 | A camera ceiling edit during a tile's subscribe is not pushed to that tile | It runs under the old ceiling until its next PATCH | Re-check the camera after `open_track` |
| L10 | No camera restart endpoint | Toggle `enabled` to force a reconnect | `POST /api/cameras/{id}/restart` |
| L11 | `per_worker` metrics are empty (single process) | No per-channel CPU/RAM | Comes with workers |
| L12 | A broken peer connection or WS drop closes the whole session | Every tile of the tab re-subscribes | Accepted; about one offer/answer round trip |
| L13 | Mid-stream resolution change verified only in Chromium | Possible glitches elsewhere | Test Firefox and Safari |
| L14 | Bitrate and encoder-session budgets are placeholders | Under-protection on hardware with session limits | Measure per deployment |
| L15 | No limits on API clients: WS connections are unbounded, request bodies have no size cap, `GET /api/cameras` has no pagination and camera creation has no quota | A client can exhaust sockets, RAM or the camera table; every WS client adds to each 1 s metrics broadcast | Accepted (§11): limits are deferred to a rate-limiting layer with a shared store such as Redis, which this design does not add. [tech-debt.md](tech-debt.md) SEC-1, SEC-3, SEC-4 |

## 13. Related documents

| Document | Content |
|---|---|
| [../report/report.md](../report/report.md) | Submission report (2 pages) |
| [results-and-operations.md](results-and-operations.md) | Requirement coverage, measured results, operations and scaling in detail |
| [gstreamer_multicamera_webrtc_architecture.md](gstreamer_multicamera_webrtc_architecture.md) | Data plane: elements, policy, budget, WebRTC session, spikes, full benchmark tables |
| [gstreamer_control_plane_threading.md](gstreamer_control_plane_threading.md) | Thread model, `GstBridge`, dispatch rules, lifecycle, liveness |
| [backend-fastapi-async-camera-crud-metrics-spec.md](backend-fastapi-async-camera-crud-metrics-spec.md) | Backend layering, schema, REST and WS contracts, metrics |
| [tech-debt.md](tech-debt.md) | Known security and functional debt |
| [../frontend/API_WIRING.md](../frontend/API_WIRING.md) | Frontend ↔ backend contract and the client-side WebRTC flow |
