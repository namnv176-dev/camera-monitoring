# GStreamer Multi-camera WebRTC Streaming: Data Plane

> **Version:** 2.0, per-track encoding (1.0 used shared quality-profile encoders; removed).
> **Date:** 2026-12-12. **Stack:** Python 3.12, PyGObject, GStreamer 1.24.2, WebRTC.
> **Status:** Implemented in [backend/app/media/](../backend/app/media/), reachable from the browser, and validated by the soak and benchmark in §9. x264 is the default encoder; VA-API is experimental (§8).
> **Scope:** the media graph, track policy, WebRTC sessions and the spikes behind them. System overview: [architecture.md](architecture.md). Threading: [gstreamer_control_plane_threading.md](gstreamer_control_plane_threading.md).

## 1. Goals and scope

Ingest many cameras and let many browser clients each watch several cameras over **one WebRTC peer connection per client**. Each viewed camera is one track whose FPS, resolution and bitrate change at runtime, independently of every other track, without restarting the pipeline.

The design is **shared decoder + raw tee + per-track encoder**: decode once per camera, then give every track its own rate/scale/encode chain. Encode cost therefore scales with the number of tracks, so admission control against an encode budget is a core part of the design.

Out of scope: audio, recording, analytics, PTZ. H.264 only. One process, one pipeline; partitioning across workers is the scaling path ([architecture.md §6.2](architecture.md#62-concurrency-structure)).

## 2. Architecture decisions

| ID | Decision | Trade-off |
|---|---|---|
| ADR-01 | One decoder per source | Raw frames reused by all tracks; an unwatched source still pays decode |
| ADR-02 | One raw tee per source, no encoded tee | No profile refcount/TTL/dedup logic; one encoder per track |
| ADR-03 | One `webrtcbin` per client session | N tracks in one peer connection, BUNDLE |
| ADR-04 | Each track owns a TrackBin (queue → rate → scale → capsfilter → encoder → pay) | Full per-track independence, including keyframes; cost linear in tracks |
| ADR-05 | FPS/resolution change through the TrackBin `capsfilter`, not SDP renegotiation | Needs an encoder that reinitializes on new caps (x264 does) |
| ADR-06 | Python is the control plane, GStreamer the data plane | No per-frame work in Python |
| ADR-07 | Subscribe and reconfigure are gated by an encode budget | Requests are clamped or rejected instead of overloading the host |
| ADR-08 | Latency over completeness | Leaky queues drop stale frames instead of building delay |

## 3. Components

| Component | Code | Role |
|---|---|---|
| Source registry, SourceBin | `media/gst/source_bin.py`, `media/gst/ingest.py` | Ingest, decode, raw tee, reconnect |
| TrackBin | `media/gst/track_bin.py`, `media/gst/encoders.py` | Per-track rate/scale/encode/payload |
| Session | `media/gst/session.py` | `webrtcbin`, slot pool, offers, MID mapping |
| Track config policy | `media/policy.py` | Normalize and clamp requests (§4.3) |
| Encode budget | `media/budget.py` | Admission (§4.4) |
| Engine | `media/engine.py` | Owns the pipeline; runs only on the GLib thread |

## 4. Media graph

### 4.1 SourceBin: one camera

`rtspsrc (TCP, latency 200 ms) → rtph264depay → h264parse → avdec_h264 → tee (allow-not-linked=true)`

- `pad-added` links only the video stream. The tee runs with no branches attached, and fans out buffers by reference (no copies).
- The source publishes its native size and frame rate so the policy can clamp requests.
- The ingest (everything before the tee) is rebuilt on reconnect or URL change; the tee, TrackBins and sessions stay (§8).
- A probe on the tee sink drops EOS: an EOS from the RTSP server would otherwise end every track behind this camera (§8).

### 4.2 TrackBin: one track

| Element | Role |
|---|---|
| `queue max-size-buffers=2 leaky=downstream` | Own streaming thread, so a slow encoder never stalls the tee or sibling tracks. Drops upstream RECONFIGURE (§8) |
| `videorate max-duplication-time=1s` | Paces to the target FPS. Default resampling mode; `drop-only` was inexact on RTSP sources (§8) |
| `videoconvertscale qos=false` | Resize and convert. QoS off, or it drops frames on its own (§8) |
| `capsfilter` | **The control point:** width, height, framerate and format, changed at runtime |
| `x264enc` (or VA) | Dedicated to this track; bitrate, GOP and keyframes affect only this track |
| `h264parse` → `rtph264pay` | AU alignment; the payloader keeps SSRC and sequence numbers continuous |
| RTP capsfilter | Pins `profile-level-id` and the slot's `ssrc` (§8) |

```text
raw_tee. ! queue max-size-buffers=2 max-size-bytes=0 max-size-time=0 leaky=downstream
         ! videorate max-duplication-time=1000000000 skip-to-first=true ! videoconvertscale qos=false
         ! capsfilter caps="video/x-raw,width=1280,height=720,framerate=15/1,format=I420,pixel-aspect-ratio=1/1"
         ! x264enc tune=zerolatency speed-preset=ultrafast bitrate=1200 key-int-max=60 threads=2
         ! h264parse ! video/x-h264,alignment=au
         ! rtph264pay config-interval=-1 aggregate-mode=zero-latency pt=96
         ! application/x-rtp,...,profile-level-id=(string)42e028,ssrc=(uint)<slot ssrc>
         ! webrtcbin bundle-policy=max-bundle
```

- `threads=2` per encoder: many encoders run at once, and unbounded pools oversubscribe the CPU.
- A new track starts with an IDR; `config-interval=-1` sends SPS/PPS with every IDR.
- Browser PLI/FIR reach this track's encoder as force-key-unit events, rate-limited to one per second.

### 4.3 Track parameters and policy

Presets are UI defaults only; clients may send explicit values.

| Preset | Size | FPS | Bitrate | Use |
|---|---:|---:|---:|---|
| LOW | 640 × 360 | 5 | 400 kbps | Grid |
| MEDIUM | 1280 × 720 | 15 | 1,200 kbps | Focused |
| HIGH | 1920 × 1080 | 30 | 2,500 kbps | Full screen |

`TrackConfig = (width, height, fps, bitrate_kbps, max_*)`. The policy normalizes every request before it reaches the graph:

- **Clamp to the source:** no upscaling, no FPS above the source rate. Variable-rate sources (`framerate=0/1`) use the measured decode rate after 2 s CONNECTED.
- **Clamp to the camera ceiling** (`max_*` from the camera's `fps`/`resolution`), keeping the aspect ratio; even dimensions.
- **Codec level:** fit the negotiated H.264 level (4.0, 1080p30), because resolution changes do not renegotiate.
- **Quantize:** FPS in {1, 5, 10, 15, 20, 25, 30}; bitrate 100–8000 kbps.

### 4.4 Encode budget and admission

| Budget | Default | Basis |
|---|---|---|
| Σ width × height × fps | 400 Mpx/s | Measured x264 capacity on the test laptop (§9.3) |
| Σ bitrate | 200 Mbps | Placeholder for egress |
| Encoder instances | 64 | Placeholder for hardware session limits |
| Tracks per session | 16 | Bounds one tab's peer connection and decoders |

Subscribe and reconfigure reserve budget before touching the graph and release it on rollback. On reconfigure, the delta is reserved first and the old reservation released only after commit, so concurrent requests cannot oversubscribe. Over budget → `503`.

## 5. WebRTC session and track mapping

One `WS /ws` = one session = one `webrtcbin` = one browser `RTCPeerConnection`, with one m-line per watched camera.

| Identifier | Scope |
|---|---|
| `session_id` | One peer connection; random UUIDv4 minted when `/ws` opens |
| `subscription_id` | One track (TrackBin) in a session |
| `config_revision` | Version of a track's configuration |
| `mid` | Media section in the session's SDP |
| `negotiation_revision` | Offer version, used to discard stale answers |

Never assume `sink_0` gets MID `0` or that `ontrack` fires in subscription order: the client binds tracks to tiles only through `mid_mapping`.

### 5.1 Signaling and track API

Tracks are managed over REST, addressed by camera (one track per camera per session):

| Endpoint | Body | Result |
|---|---|---|
| `POST /api/stream/{camera_id}` | `{session_id, width?, height?, fps?, bitrate_kbps?}` | `201 {subscription_id, effective_config}`; the server then sends one offer covering all tracks |
| `PATCH /api/stream/{camera_id}` | `{session_id, ...changes}` | `{status, config_revision, effective_config}`; no renegotiation |
| `DELETE /api/stream/{camera_id}?session_id=` | | `204`; no offer, the slot is parked |

Errors: `404` unknown camera or session; `409` camera disabled or already in the session; `422` config the policy cannot serve; `503` media layer unavailable or busy, source not registered yet, or budget exhausted.

`/ws` session messages (all carry `session_id`):

| Direction | `type` | Payload |
|---|---|---|
| S→C | `session` | none; sent right after `snapshot` |
| S→C | `signal` | `{sdp: offer, negotiation_revision, mid_mapping}` or `{ice}` |
| S→C | `track_state` | `{subscription_id, state, config_revision, message, effective}` |
| S→C | `session_state` | `{state, message}` |
| S→C | `error` | `{message}`; the socket stays open |
| C→S | `signal` | `{sdp: answer, negotiation_revision?}` or `{ice \| null}` |

Rules:

- **No server ICE candidate before the first offer.** The browser can add a candidate only after applying an offer, and `webrtcbin` gathers once per session, so an early candidate is lost for good and ICE stays `new`. The session holds early candidates and releases them right after the first offer.
- An answer without `negotiation_revision` is matched to the last offer sent on that socket; answers to older offers are ignored. A `signal` carrying another `session_id` is rejected.
- Outbound messages use a bounded per-socket queue. A full queue closes the socket (`1008`): an offer or candidate cannot be dropped without breaking the peer connection, so the client reconnects into a new session.
- `profile-level-id` is pinned at the policy ceiling (level 4.0), because resolution changes never renegotiate.

## 6. Runtime lifecycle

### 6.1 Subscribe

1. Normalize the config and reserve budget (§4.3–4.4).
2. Take a slot: a parked sink pad of the session's `webrtcbin` if one exists, otherwise a new one. The slot owns the SSRC, timestamp offset and next sequence number.
3. Build the TrackBin, link it downstream into the slot, then link the tee src pad upstream, and `sync_state_with_parent()`.
4. Send one offer with the full `mid_mapping` (MIDs read from the offer's m-line order, §8).
5. The TrackBin passes no encoded frames until the session is CONNECTED **and** an answer covers its m-line; it then requests a keyframe (§8).
6. The track becomes ACTIVE when the encoder has produced output after that answer. Any error or timeout rolls back pads and budget.

### 6.2 Unsubscribe

Release the tee pad, set the TrackBin to NULL, dispose it (removing its probes), release the budget, and **park the slot**: the sink pad and its m-line stay `sendonly` and carry no packets, ready for the next subscribe. No offer is sent. The encoder dies with the track, so there is no shared refcount. Cleanup is idempotent, including when the client disconnects mid-subscribe.

### 6.3 Runtime reconfiguration (FPS / resolution / bitrate)

- **FPS / resolution:** set the `capsfilter` caps (`caps-change-mode=delayed`). `videorate` and the scaler renegotiate on the next buffer; `x264enc` reinitializes and emits an IDR with new SPS/PPS; the browser decodes the new size on the same RTP stream. **No SDP renegotiation.**
- **Bitrate:** set `x264enc.bitrate` while PLAYING; no keyframe.
- **Codec change:** not supported in place; it would be unsubscribe + subscribe.
- **Commit:** ACTIVE returns with the new `config_revision` only after the encoder output shows the new caps. A change not observed within 3 s is rolled back to the previous caps and budget.
- **Rate limiting:** one in-flight command per track; rapid requests collapse to the latest (threading doc §4.3). Each FPS/size change costs one IDR.

### 6.4 State machines

Track: `REQUESTED → ATTACHING → NEGOTIATING → ACTIVE ⇄ RECONFIGURING → DETACHING → CLOSED`, with `FAILED` from any active state. Session: `NEW → NEGOTIATING → CONNECTED → DISCONNECTED/FAILED → CLOSED`. Source states: [architecture.md §5](architecture.md#5-channel-monitoring-and-state-machines).

## 7. Trade-offs of per-track encoding

| Aspect | Per-track encoder (this design) | Shared profile encoders (removed) |
|---|---|---|
| Independence | Any FPS/size/bitrate per track | Fixed profile set |
| Keyframes / PLI | Per track | One lossy viewer forces IDRs on all |
| Control-plane complexity | No profile lifecycle | Refcount, TTL, branch switching |
| Cost | Linear in tracks: 50 viewers of one camera = 50 encoders | Bounded by sources × profiles |

Mitigations: budget, small grid presets, hardware encoders, capped encoder threads, worker partitioning. Encoder sharing may come back only if benchmarks show many viewers with identical settings.

## 8. Validation notes (spikes, GStreamer 1.24.2)

Spikes live in [backend/scripts/media/spikes/](../backend/scripts/media/spikes/) and run in the backend image against an in-process `webrtcbin` sender/receiver pair and MediaMTX. They explain the less obvious choices above.

| Topic | Finding | Decision |
|---|---|---|
| Live caps change on x264 | New size at the decoder 15–66 ms after the caps change, first buffer is a keyframe, 0 errors; through `webrtcbin`: 50–65 ms, 0 renegotiations | ADR-05 confirmed; `caps-change-mode=delayed`; no encoder swap for x264 |
| `profile-level-id` | `rtph264pay` omits it; adding it to the RTP caps makes the offer carry it, stable across resizes | Pin it at the policy ceiling |
| Releasing a `webrtcbin` sink pad | The m-line stays and the next request creates a new one | Never release sink pads; reuse them (slot pool) |
| Parking a slot as `inactive` | On reuse, the receiver's first packet hits a flushing pad, which stops the shared `nicesrc`: **every** track of the session freezes | Parked slots stay `sendonly` and carry nothing; unsubscribe sends no offer |
| New payloader per track | Restarted sequence numbers trip SRTP replay protection; a fresh random SSRC per track grew `rtpbin` state ~35 KB per cycle | The slot owns SSRC, timestamp offset and sequence number |
| SSRC in offers | The offer is made before the new branch pushes caps, so it had no `a=ssrc` and the receiver routed the new track to the first m-line | Pin `ssrc` in the RTP caps (known in advance from the slot) |
| MIDs in the first offer | `transceiver.mid` is set only after the answer | Read MIDs from the offer's m-line order |
| Rebuild ingest in front of a persistent tee | Frames resume ~260 ms after relinking (RTSP), 0 PTS regressions, 0 offers | Reconnect and URL change rebuild only the ingest |
| Publisher restart (MediaMTX) | The reader gets EOS, which through the tee would end every track | Drop EOS at the tee sink and reconnect. Measured: CONNECTED again after 3.0 s |
| Dynamic pads | A buffer pushed into a not-yet-linked pad returns `NOT_LINKED` and stops the source for good | Block the pad in `pad-added`, link on the GLib thread, unblock |
| SDP in promise callbacks | The description is freed with the promise; using it on another thread crashes | Copy `sdp.as_text()` in the callback |
| `videorate` mode | `drop-only` let 20 fps through for a 15 fps track on MediaMTX streams; averaging lands only on source/k rates | Default mode, exact to 0.0–0.3% on RTSP |
| QoS on the converter | Lateness reports made `videoconvertscale` drop frames: 30 fps tracks pinned at 7.5 fps | `qos=false` |
| Variable-rate caps | `framerate=0/1` in a track's raw caps aborts `videorate` | Policy never emits `0/1`; uses the measured rate |
| Memory per subscribe/unsubscribe | Pad probes held bound methods (a cycle through C that Python's GC cannot see), keeping each detached branch alive, ~0.35 MB each; one extra offer per subscribe from `on-negotiation-needed` echoes | `TrackBin.dispose()` removes probes; offers start only when the session is idle. 300 cycles: no growth beyond allocator noise |
| Encode latency | `x264enc` rewrites timestamps, so PTS matching fails | Pair frames by order |
| Silent browser | libnice kept a closed tab CONNECTED for 30 s+ | A probe on `nicesrc` reports DISCONNECTED after 6 s without inbound packets |
| Teardown with unfinished DTLS | TrackBin threads blocked behind the DTLS probe held pad locks; setting the TrackBins to NULL first hung the GLib thread | TrackBins pass no frames until CONNECTED and answered; session close sets `webrtcbin` to NULL before the TrackBins |
| Track caps change and the shared source | RECONFIGURE travelled up through the tee; the source re-ran its allocation query and waited on every branch, freezing the camera while a VA encoder reinitialized | Each TrackBin drops upstream RECONFIGURE at its queue |
| MediaMTX "reader is too slow" | ~20 Mbps files with large I-frames (`far.mp4`) overflow MediaMTX's per-reader queue, even for a bare `rtspsrc` | Not an engine fault; raise `writeQueueSize`; tests use intact paths |
| VA-API on the Iris Xe host | Only `vah264lpenc` with CQP (no HuC firmware): no bitrate target, force-key-unit ignored, ~3 s output pause after a resize in the full graph | x264 stays the default; `auto` picks VA only where bitrate control exists |

## 9. Measured results

Intel Core i5-1145G7 laptop (4C/8T, Iris Xe), backend image. Sources: `door` (1080p30), `office` (720p30), `chair` (1080p30), `lpr` (1080p60) from MediaMTX. Re-run before quoting.

### 9.1 Soak (`tests/media/test_soak.py`, 600 s)

4 cameras, 2 sessions, 8 tracks mixing LOW/MEDIUM/HIGH, production timings. Per-track results: [results-and-operations.md §3.2](results-and-operations.md#32-per-channel-fps-and-latency-600-s-soak). Worst 10 s FPS deviation ≤ 2.1%; 0 errors, failed tracks, reconnects or session drops.

**Memory target (< 20 MB growth) not met:** +21.4 MB and +33.5 MB in two runs (+3.75 to +4 MB/min). Attribution:

- Python allocations flat (`tracemalloc`); no GStreamer object leaks (`GST_TRACERS=leaks`).
- The growth reproduces with a plain `gst-launch-1.0 rtspsrc ! rtph264depay ! h264parse ! avdec_h264 ! fakesink` on the same paths (~1.7 MB/min for four), is absent without decoding, nearly flat on a clean live stream, and differs per file.
- Eight x264 branches without WebRTC: +1 MB in 5 min.

Conclusion: the growth comes from decoding these looped sample files, not from engine objects. Confirm with real cameras; if it reproduces, try a newer GStreamer/libav.

### 9.2 Functional timings (test suite, x264)

| Measurement | Result |
|---|---|
| First frame after the answer | 0.27 s |
| 4 tracks subscribed in a burst | 2 offers, 4/4 MIDs routed correctly; existing tracks paused ≤ 0.04 s when a 5th was added |
| Resize / FPS change | New size at the receiver after 0.06–0.23 s, FPS exact, 0 offers |
| 20 rapid reconfigure calls | 1 engine apply, final state = last request |
| Failed reconfigure | Rolled back after the timeout |
| Session teardown | 0.16 s |
| RTSP connect, 4 cameras | 0.1–0.3 s |
| Publisher kicked by the server | RECONNECTING after 0.01 s, CONNECTED after 3.0 s, other cameras unaffected |
| Browser gone without BYE | DISCONNECTED after 3.1 s (3 s test timeout; 6 s default) |
| 300 subscribe/unsubscribe cycles | Element count back to baseline, 2 slots, RSS slope < 5 MB / 100 cycles |

### 9.3 Encode capacity (`scripts/media/bench.py`)

Production graph without WebRTC: 4 warm sources, N TrackBins of one preset, 60 s per row after 10 s warm-up. CPU = whole process as a share of 8 threads; GPU = Intel RC6 busy. "FPS min" = worst track's delivered share of target. Sustained = every track ≥ 95% and CPU ≤ 80%. Decode-only baseline: 0.9 cores, 11% CPU.

| Encoder | Preset | Tracks | Mpx/s | CPU | GPU | FPS min | Encode p50 / p95 | Sustained |
|---|---|---:|---:|---:|---:|---:|---:|---|
| x264 | LOW | 4 / 8 / 16 / 32 | 4.6 / 9.2 / 18 / 37 | 12 / 13 / 14 / 17% | – | 1.00 | 1.9 / 2.8 ms (32) | yes |
| x264 | MEDIUM | 4 / 8 / 16 | 55 / 111 / 221 | 15 / 21 / 35% | – | 1.00 | 7.1 / 10.2 ms (16) | yes |
| x264 | MEDIUM | 32 | 442 | 78% | – | 1.00 | 13.9 / 24.2 ms | yes (limit) |
| x264 | HIGH | 4 / 8 | 214 / 428 | 22 / 43% | – | 1.00 | 7.2 / 10.7 ms (8) | yes |
| x264 | HIGH | 16 | 857 | 92% | – | 0.80 | 35.6 / 62.6 ms | **no** |
| va (cqp) | LOW | 4–32 | 4.6–37 | 12–19% | 2–10% | 1.00 | 4.0 / 6.3 ms (32) | yes |
| va (cqp) | MEDIUM | 8 / 16 | 111 / 221 | 21 / 36% | 19 / 30% | 1.00 | 13.0 / 16.6 ms (16) | yes |
| va (cqp) | MEDIUM | 32 | 442 | 90% | 59% | 0.92 | 69.7 / 136 ms | **no** |
| va (cqp) | HIGH | 4 / 8 | 214 / 428 | 16 / 23% | 30 / 48% | 1.00 | 10.3 / 16.6 ms (8) | yes |
| va (cqp) | HIGH | 16 | 857 | 42% | 85% | 0.83 | 39.4 / 63.9 ms | **no** |

- **x264 is CPU-bound at ~430–440 Mpx/s** with four decodes running; hence the 400 Mpx/s budget. Cost is not linear in pixels: 32 scaled 720p15 tracks cost more than 8 unscaled 1080p30 tracks at the same pixel rate, because each track scales and converts its own frames.
- **VA-API halves the CPU of full-HD tracks** (8 × 1080p30: 23% vs 43%), but its fixed-function encoder saturates at ~857 Mpx/s, and with many small tracks the CPU still binds first (scaling and upload stay in software).
- **Encode latency** stays far below a frame interval until saturation: p95 ≤ 25 ms in every sustained row.
- **Bench pitfall:** `fakesink async=true` made each new branch wait for preroll, collapsing tracks to 1/16 rate at 16 tracks. Production sinks are not async.
