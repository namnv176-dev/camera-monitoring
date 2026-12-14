# GStreamer Dynamic Multi-camera WebRTC Streaming Architecture

> **Version:** 2.0 — Architecture proposal (per-track encoding)  
> **Date:** 12/12/2026  
> **Stack:** Python 3, PyGObject, GStreamer 1.x, WebRTC, WebSocket, JavaScript  
> **Status:** Implemented in `backend/app/media/` (x264 default; VA-API experimental, see §8) and validated by the soak and benchmark in §9 on an i5-1145G7 laptop with MediaMTX sample streams. Not yet reachable from the browser: `ws.py`/camera service wiring is a follow-up.  
> **Change from 1.0:** Removed shared Quality Profiles (ProfileBin + Encoded Tee). Each TrackBin now attaches directly to the source's Raw Tee and owns its frame rate, resolution, bitrate and encoder.

## 1. Goals and scope

Build a media service that ingests multiple camera sources and lets many web clients watch multiple cameras independently over a single WebRTC Peer Connection per client. Clients can subscribe, unsubscribe and change the video parameters of each track (FPS, resolution, bitrate) at runtime without restarting the pipeline.

The design uses **Shared Decoder + Raw Tee + Per-track Encoder**: decoding happens once per source, while every subscription (track) gets its own scale/rate/encode chain. Each track is fully independent; the price is that encoder cost scales with the number of tracks rather than the number of distinct quality levels, so admission control based on an encode budget is a core part of the design, not an afterthought.

### 1.1 Functional requirements

- Camera sources have a stable `source_id`; RTSP or any compatible GStreamer source is supported.
- A client can receive N video tracks, each corresponding to one camera subscription.
- Many clients can watch the same camera; they share the decoder and raw frames, never the encoder.
- Each track sets its own FPS, resolution and bitrate and can change them at runtime without affecting any other track.
- Add/remove subscriptions, reconfigure tracks, reconnect cameras and close sessions at runtime.
- Map media tracks to cameras precisely on the frontend using MID and signaling metadata.
- Manage encode budget, bandwidth, encoder lifecycle, backpressure, errors and metrics.

### 1.2 Out of scope and assumptions

- One-way video from server to browser; audio, recording, AI inference and PTZ are extensions.
- H.264 is the example codec; VP8 or others may be chosen after verifying compatibility and hardware support.
- GStreamer >= 1.22 is the proposed baseline (for `request_pad_simple()`, `videoconvertscale` and related APIs); pin the actual version and plugin build after testing. Newer APIs are not assumed.
- One process, one pipeline is the initial configuration; at scale, partition by worker and/or SFU. No maximum camera/client count is assumed until benchmarked.
- No guarantee of perfectly seamless parameter changes; a resolution change always costs one keyframe, and some encoders may require an encoder swap inside the TrackBin.

## 2. Architecture decisions

| ID | Decision | Rationale and trade-off |
|---|---|---|
| ADR-01 | One decoder per source within a worker | Reuses raw video across all tracks; the source still pays decode cost while kept warm without viewers |
| ADR-02 | Single Raw Tee per source; no Encoded Tee | Every track reads raw frames and owns its processing; removes profile refcount/TTL/dedup logic at the cost of one encoder per track |
| ADR-03 | One `webrtcbin` per peer session | N tracks in one Peer Connection; BUNDLE if negotiated |
| ADR-04 | Each subscription owns a TrackBin: queue, videorate, videoscale, capsfilter, encoder, parser, RTP payloader | Full independence of FPS/resolution/bitrate and keyframe requests; resource cost is linear in track count |
| ADR-05 | Runtime FPS/resolution changes by updating the TrackBin `capsfilter`, not by renegotiating SDP | Same codec/PT/payloader keeps the transceiver and RTP stream; requires an encoder that reinitializes on caps change |
| ADR-06 | Encapsulate with `Gst.Bin` and `Gst.GhostPad` | Modular graph; not true fault isolation |
| ADR-07 | Python owns the Control Plane, GStreamer runs the Data Plane | No per-frame traffic through Python; asyncio ↔ GLib MainLoop dispatch is specified in [gstreamer_control_plane_threading.md](gstreamer_control_plane_threading.md) |
| ADR-08 | Admission and reconfiguration gated by an encode budget | Per-track encoding makes cost proportional to requested pixels/s; reject or clamp requests rather than overload the worker |
| ADR-09 | Prefer latency over completeness for live frames | Leaky queues drop old frames instead of building delay |

## 3. System Architecture

```mermaid
flowchart TB
    subgraph Browser[Web Client]
        UI[Camera Dashboard]
        PC[RTCPeerConnection]
        UI --> PC
    end
    subgraph Control[Python Control Plane]
        SIG[Signaling Handler]
        SM[Session Manager]
        TM[Track Manager]
        SR[Source Registry]
        QP[Track Config Policy]
        RM[Admission / Encode Budget]
        NM[Negotiation Manager]
        PM[Pipeline Manager]
        MON[Metrics / Recovery]
        SIG --> SM --> TM
        TM --> SR
        TM --> QP
        TM --> RM
        SM --> NM
        PM --> MON
    end
    subgraph Media[GStreamer Data Plane - Gst.Pipeline]
        SB1[SourceBin: Camera 01]
        SB2[SourceBin: Camera 02]
        RT1[Raw Tee 01]
        RT2[Raw Tee 02]
        SB1 --> RT1
        SB2 --> RT2
        RT1 --> T1[TrackBin A-01<br/>1920x1080 @ 30]
        RT2 --> T2[TrackBin A-02<br/>640x360 @ 5]
        RT1 --> T3[TrackBin B-01<br/>1280x720 @ 15]
        RT2 --> T4[TrackBin B-02<br/>640x360 @ 10]
        T1 --> WA[webrtcbin A]
        T2 --> WA
        T3 --> WB[webrtcbin B]
        T4 --> WB
    end
    UI <-->|Subscribe / Configure / SDP / ICE / MID| SIG
    SR -.-> RT1
    SR -.-> RT2
    TM -.-> T1
    TM -.-> T2
    TM -.-> T3
    TM -.-> T4
    SM -.-> WA
    PM -.-> Media
    WA ==>|WebRTC media| PC
    WB ==>|WebRTC media| PB[Client B]
```

Solid lines are media flow or internal coordination; dashed lines are graph control. Signaling carries metadata, track configuration, SDP and ICE, never video frames. Media travels over ICE/DTLS-SRTP to the browser, or through TURN when needed.

`Track Config Policy` replaces the former Quality Profile Manager: it validates and clamps each track's requested parameters (against source capabilities, negotiated codec level and per-user limits) but no longer owns shared encoders.

## 4. Media graph

### 4.1 SourceBin — one camera source

```mermaid
flowchart LR
    S[RTSP Camera] --> R[rtspsrc]
    R --> D[RTP depayloader]
    D --> P[Parser]
    P --> DEC[Decoder]
    DEC --> RAW[Raw video caps]
    RAW --> T[Raw tee]
    T --> A[TrackBin A]
    T --> B[TrackBin B]
    T --> N[TrackBin N]
```

H.264 RTSP example: `rtspsrc → rtph264depay → h264parse → decoder → tee`. For RTSP, handle `pad-added` and inspect caps so that only the desired video stream is linked; choose the decoder by codec and device. The Raw Tee uses `allow-not-linked=true` so the source can run with no branches attached.

The SourceBin holds `source_id`, connection state, decoder and raw tee, and publishes the source's native resolution and frame rate (read from the decoder's negotiated caps) so the Track Config Policy can clamp requests. Depending on the Bin structure, expose request GhostPads instead of linking elements across hierarchies. The SourceRegistry returns an acquire/release abstraction for tee pads; callers never manage pads directly.

Raw buffers pushed through `tee` are reference-counted, not copied, so fan-out itself is cheap; the cost lives in each TrackBin's scale/convert/encode chain.

### 4.2 TrackBin — one track, fully self-managed

```mermaid
flowchart LR
    RT[Raw tee src request pad] --> IN[GhostPad sink]
    subgraph TB[TrackBin]
        IN --> Q[queue - leaky, bounded]
        Q --> VR[videorate]
        VR --> VS[videoscale]
        VS --> VC[videoconvert]
        VC --> CF[capsfilter: width height fps format]
        CF --> E[Encoder H264]
        E --> HP[h264parse]
        HP --> PAY[rtph264pay]
        PAY --> RC[RTP caps]
        RC --> OUT[GhostPad src]
    end
    OUT -->|sink request pad| W[webrtcbin]
    W --> BT[Browser video track]
```

| Element | Responsibility |
|---|---|
| `queue` | Gives the track its own streaming thread so a slow encoder never stalls the Raw Tee or sibling tracks; bounded and leaky to drop stale frames |
| `videorate` | Paces the track to its target FPS. Default (resampling) mode with `max-duplication-time=1s`: policy keeps the target ≤ source FPS so it mostly drops, and a duplicate only fills an RTSP jitter hole (see §8 for why not `drop-only`) |
| `videoscale` / `videoconvert` | Resize and convert pixel format to the track's target; `videoconvertscale` (1.22+) may replace both — benchmark |
| `capsfilter` | **The control point of the track**: its `caps` property defines width, height, framerate and format, and is updated at runtime |
| `encoder` | Dedicated to this track; bitrate, GOP and keyframes affect only this track |
| `h264parse` | Normalizes the elementary stream; AU alignment for H.264 |
| `rtph264pay` | Packetizes RTP; stays in place across reconfiguration so SSRC/sequence numbers remain continuous |

Example pipeline fragment (not a complete WebRTC application):

```text
raw_tee. ! queue max-size-buffers=2 max-size-bytes=0 max-size-time=0 leaky=downstream
         ! videorate max-duplication-time=1000000000 skip-to-first=true ! videoconvertscale qos=false
         ! capsfilter name=track_caps caps="video/x-raw,width=1280,height=720,framerate=15/1,format=I420,pixel-aspect-ratio=1/1"
         ! x264enc tune=zerolatency speed-preset=ultrafast bitrate=1200 key-int-max=60 threads=2
         ! h264parse ! video/x-h264,alignment=au
         ! rtph264pay config-interval=-1 aggregate-mode=zero-latency pt=96
         ! application/x-rtp,media=video,encoding-name=H264,clock-rate=90000,payload=96
         ! webrtcbin name=client_A bundle-policy=max-bundle
```

Notes:

- `x264enc` is an illustrative software encoder (bitrate in kbit/s). `threads` is capped per encoder because many encoders now run concurrently; unbounded thread pools per encoder oversubscribe the CPU. For hardware encoders, replace the element, caps, memory features and properties accordingly; do not assume `x264enc` property names or runtime mutability.
- Payload type 96 is an example; codec/PT must match the SDP and avoid conflicts within the BUNDLE group. Never share a payloader across tracks.
- A new track's encoder starts with an IDR frame, so a new subscriber does not wait for someone else's GOP. `config-interval=-1` sends SPS/PPS with every IDR.
- RTCP PLI/FIR from the browser arrive at the encoder as upstream force-key-unit events. Because the encoder is dedicated, honoring them affects only this track; still rate-limit them to bound bitrate spikes on lossy links.

### 4.3 Track parameters and presets

Tracks are no longer bound to a shared profile; the frontend sends explicit parameters per track. Presets remain as UI defaults only:

| Preset | Width × Height | FPS | Target bitrate | Typical use |
|---|---:|---:|---:|---|
| LOW | 640 × 360 | 5 | 400 kbps | Grid / thumbnail |
| MEDIUM | 1280 × 720 | 15 | 1,200 kbps | Focused |
| HIGH | 1920 × 1080 | 30 | 2,500 kbps | Fullscreen |
| Explicit | Client-defined | Client-defined | Client-defined | Any value within policy limits |

These are starting values for experiments, not mandated bitrates.

`TrackConfig = (width, height, fps, bitrate_kbps, codec, config_revision)`. The Track Config Policy normalizes every request before it reaches the graph:

- **Clamp to source:** never upscale beyond the source's native resolution or raise FPS above the source rate; `videorate` cannot create real motion, only duplicates. Cameras whose caps report a variable rate (`framerate=0/1`) are clamped against the measured decode rate instead.
- **Aspect ratio:** derive the missing dimension from the source aspect ratio or apply a configured letterbox policy; force even dimensions for 4:2:0 encoders.
- **Codec level:** the track's maximum resolution × FPS must fit the negotiated H.264 `profile-level-id` (see Section 5); otherwise clamp.
- **Quantization:** optionally snap to a small set of allowed steps (e.g. width multiples of 16, FPS in {1, 5, 10, 15, 25, 30}) to keep encoder behavior predictable and simplify benchmarking.
- **Budget:** compute the delta in encode cost and check it against the worker budget (Section 4.4).

### 4.4 Encode budget and admission

Since every track encodes independently, cost is proportional to the sum over tracks, not the number of distinct quality levels. The Admission / Encode Budget component tracks per worker:

- **Encode pixel rate:** `Σ (width × height × fps)` over active tracks — the primary admission metric for software encoders.
- **Encoder sessions:** count of hardware encoder instances; some GPUs have hard session limits independent of load.
- **Scale/convert load:** included implicitly in pixel rate; validate the ratio by benchmark.
- **Egress bitrate:** `Σ bitrate` per worker and per session.

Subscribe and reconfigure requests reserve budget before touching the graph and release it on rollback. When the budget is exhausted, the policy may reject the request, clamp it to a lower configuration, or (if allowed by product policy) downgrade background tracks of the same session (e.g. hidden grid tiles). Budget limits are configuration values derived from benchmarks on target hardware.

## 5. WebRTC session and track mapping

Each session has exactly one `webrtcbin` in the initial design, corresponding to one `RTCPeerConnection` in the browser. Each subscription sends video through one `sink_%u` and its transceiver. BUNDLE can share transport but does not reduce total media bitrate. A client may open multiple sessions if the application allows; `session_id` is the real key, not the user ID.

| Identifier | Scope |
|---|---|
| `source_id` | Camera in the registry |
| `session_id` | One peer connection |
| `subscription_id` | One camera viewing request (one TrackBin) within a session |
| `config_revision` | Version of a track's FPS/resolution/bitrate configuration |
| `mid` | Media section in the session's SDP |
| `negotiation_revision` | SDP/mapping version, used to discard stale messages |

Do not assume `sink_0` gets MID `0`, or that `ontrack` fires in subscription order. Read the actual MID from the transceiver/SDP once assigned and publish the mapping with its revision; the frontend buffers whichever of track or mapping arrives first. If a transceiver is reused, update the mapping and handle the case where no new `ontrack` fires.

### 5.1 Signaling and track API

One `WS /ws` connection = one client = one session = one `webrtcbin` ↔ one `RTCPeerConnection`, carrying every camera the client watches as its own m-line. The server mints `session_id` (random UUIDv4, so it cannot be guessed) when the socket opens and closes the session, with all its tracks, when the socket closes. Signaling is multiplexed on `/ws` with status/metrics by `type`; tracks are managed over REST, addressed by camera:

| Endpoint | Body / query | Result |
|---|---|---|
| `POST /api/stream/{camera_id}` | `{session_id, width?, height?, fps?, bitrate_kbps?}` (`0` = policy decides) | `201 {camera_id, session_id, subscription_id, effective_config}`; the server then sends a new offer covering all tracks |
| `PATCH /api/stream/{camera_id}` | `{session_id, ...fields to change}` | `{status, config_revision, effective_config}`; no renegotiation (§6.3) |
| `DELETE /api/stream/{camera_id}?session_id=` | | `204`; no offer, the m-line is parked (§8) |

`POST` checks the camera in the DB first: `404` unknown camera, `409` disabled camera or camera already in the session. Then `404` unknown session, `503` media layer disabled/unavailable/busy or source not registered yet, `422` config the policy cannot serve. One track per camera per session keeps `camera_id` a sufficient address. Enabled cameras are registered with the engine at startup and on every camera create/update/delete, so the engine's sources follow the DB.

`/ws` messages (all carry `session_id`):

| Direction | `type` | `payload` |
|---|---|---|
| S→C | `session` | none; sent right after `snapshot` |
| S→C | `signal` | `{sdp: {type: "offer", sdp}, negotiation_revision, mid_mapping}` or `{ice: {candidate, sdpMid: null, sdpMLineIndex}}` |
| S→C | `track_state` | `{subscription_id, state, config_revision, message, effective}`, with `camera_id` in the envelope |
| S→C | `session_state` | `{state, message}` |
| S→C | `error` | `{message}` for a client message that could not be handled; the socket stays open |
| C→S | `signal` | `{sdp: {type: "answer", sdp}, negotiation_revision?}` or `{ice: RTCIceCandidateInit \| null}` |

`mid_mapping` (`subscription_id → mid`) lists every live track of the session, and is how the client binds m-lines to tiles. If an answer has no `negotiation_revision`, the server uses the revision of the last offer sent on that socket. Answers to an older offer are ignored. A `signal` carrying another `session_id` (e.g. a late answer from before a reconnect) is rejected.

Outbound session messages go through a bounded per-connection queue. The router runs inside MediaService's single event consumer, so it must never wait on a slow socket. A full queue closes the socket (`1008`): an offer or candidate cannot be dropped without breaking the peer connection, and the client recovers by reconnecting into a new session.

H.264 level: changing resolution at runtime does not renegotiate SDP, so the negotiated `profile-level-id` must already cover the largest configuration the track may switch to (e.g. 1080p30 needs level 4.0 or higher, while level 3.1 covers 720p30). Either negotiate a level that covers the policy ceiling or record the negotiated level per track and clamp to it. Verify browser behavior with `level-asymmetry-allowed`.

## 6. Runtime lifecycle

### 6.1 Subscribe

```mermaid
sequenceDiagram
    participant C as Browser
    participant S as Signaling
    participant T as TrackManager
    participant B as Budget / Policy
    participant R as Raw Tee
    participant W as webrtcbin
    C->>S: subscribe(source_id, track_config, request_id)
    S->>T: Authenticate, authorize
    T->>B: Normalize config, reserve encode budget
    B-->>T: Effective config (possibly clamped)
    T->>T: Build TrackBin, add to pipeline
    T->>W: Request sink pad, link TrackBin output
    T->>R: Request tee src pad, link TrackBin input, sync state
    W-->>S: on-negotiation-needed
    S->>W: create-offer / set-local-description
    S->>C: SDP offer + revision + MID mapping + effective config
    C->>S: SDP answer
    S->>W: set-remote-description
    C<<->>S: ICE candidates (asynchronous)
    W-->>C: RTP media via WebRTC (starts with IDR)
    C-->>S: Optional first-frame acknowledgement
```

Graph mutation steps:

1. Authenticate the session and camera ACL; serialize operations on the subscription through an operation queue.
2. Normalize the requested config and reserve encode budget; return the effective config to the client if it was clamped.
3. Build the TrackBin with the effective caps and encoder settings, expose sink/src GhostPads, add it to the pipeline (or the correct parent bin).
4. Request the `webrtcbin` sink pad and link downstream first; check `Gst.PadLinkReturn.OK`. Then request the Raw Tee src pad and link upstream. Use a blocking/idle probe on the new tee pad when needed so no buffer enters a half-built branch; block only the new branch, and only briefly.
5. `sync_state_with_parent()`; handle errors/ASYNC appropriately and never block indefinitely. Remove the probe once the branch is ready.
6. Let caps reach `webrtcbin` so it can produce an accurate SDP; do not hold a probe that blocks caps while waiting on a negotiation that depends on those caps.
7. The NegotiationManager handles offer/answer, ICE and mapping; the frontend renders once a valid track arrives. Roll back (unlink, release pads, release budget) on error or timeout.

### 6.2 Unsubscribe

```mermaid
sequenceDiagram
    participant C as Browser
    participant T as TrackManager
    participant R as Raw Tee
    participant B as TrackBin
    participant W as webrtcbin
    participant G as Budget
    C->>T: unsubscribe(subscription_id)
    T->>R: Block tee src pad of this track briefly
    T->>B: Unlink input and RTP output safely
    T->>R: Release tee request pad
    T->>W: Release or retain sink pad per tested reuse policy
    T->>B: Set NULL / remove / disconnect callbacks
    T->>G: Release encode budget
    T<<->>C: Update mapping and renegotiate if needed
```

Never send EOS to the whole pipeline to remove one track. Releasing a request pad does not guarantee removal of the transceiver or SDP m-line. With high churn, consider reusing transceiver slots if the version supports it and it has been tested; otherwise deactivate/renegotiate or replace the peer session in a controlled way when a threshold is reached. Cleanup must be idempotent, including when the client disconnects mid-subscribe. Because the encoder belongs to the TrackBin, there is no shared refcount or idle TTL to manage: the encoder dies with the track.

### 6.3 Runtime track reconfiguration (FPS / resolution / bitrate)

```mermaid
flowchart TD
    R[Client requests new track config] --> N[Normalize and clamp; reserve budget delta]
    N --> K{What changed?}
    K -->|Bitrate only| BR[Set encoder bitrate property if mutable in PLAYING]
    K -->|FPS and/or resolution| CF[Update capsfilter caps]
    CF --> E{Encoder reinitializes on new caps?}
    E -->|Yes| RE[Encoder emits IDR with new SPS/PPS]
    E -->|No| SW[Block input, drain, swap encoder + parser before same payloader]
    SW --> RE
    K -->|Codec| RN[Replace track with controlled renegotiation]
    BR --> OK[Commit config_revision, release old budget]
    RE --> OK
    RN --> OK
    N -. Rejected .-> X[Keep current config, report effective config]
    CF -. Failure .-> RB[Restore previous caps, release reserved delta]
    SW -. Failure .-> RB
```

How a change propagates inside one TrackBin:

- **FPS / resolution:** set the `capsfilter` `caps` property from the control thread. The capsfilter sends a reconfigure upstream; `videorate` and `videoscale` renegotiate on the next buffer and the encoder receives new input caps. `capsfilter caps-change-mode=delayed` can accept in-flight buffers with the old caps during the transition; test which mode avoids `not-negotiated` errors with the chosen elements.
- **Encoder reaction:** software encoders such as `x264enc` reinitialize on new caps and start the new stream with an IDR; `config-interval=-1` ensures SPS/PPS accompany it. Browsers' H.264 decoders handle a resolution change at an IDR within the same RTP stream, so no SDP renegotiation is needed while codec, PT and packetization are unchanged and the new configuration fits the negotiated level.
- **Encoders that cannot reconfigure in flight:** some hardware encoders reject a caps change. Fallback: install a blocking probe on the encoder's input, drain it, replace encoder and parser with new instances configured for the new caps, relink them before the **same** `rtph264pay`, then unblock. Keeping the payloader preserves SSRC and sequence continuity; running time must stay monotonic.
- **Bitrate:** many encoders allow bitrate changes in PLAYING (`x264enc` does for `bitrate`); otherwise treat it like a caps change and use the swap path. Bitrate-only changes do not need a keyframe.
- **Codec change:** requires a new transceiver/track and renegotiation; treat it as unsubscribe + subscribe with mapping handover.

Operational rules:

- Every FPS/resolution change costs an IDR (a short bitrate spike). Debounce and rate-limit reconfiguration per track; UI resizes should send the final size, not a stream of intermediate sizes.
- Reserve the budget delta before applying and release the old reservation only after the change commits, so concurrent requests cannot oversubscribe the worker.
- The change affects only this track; no other client observes it.
- `ACTIVE` returns only after the new configuration is observed (e.g. first encoded frame with new caps on the server side, and optionally `frameWidth`/`frameHeight`/`framesPerSecond` from the client's `getStats()`).

### 6.4 State machines

```mermaid
stateDiagram-v2
    [*] --> REQUESTED
    REQUESTED --> ATTACHING
    ATTACHING --> NEGOTIATING
    NEGOTIATING --> ACTIVE
    ACTIVE --> RECONFIGURING
    RECONFIGURING --> ACTIVE
    ACTIVE --> DETACHING
    ATTACHING --> FAILED
    NEGOTIATING --> FAILED
    RECONFIGURING --> FAILED
    ACTIVE --> FAILED
    FAILED --> DETACHING
    DETACHING --> CLOSED
    CLOSED --> [*]
```

Every non-CLOSED state must handle cancel/disconnect; a failed reconfiguration rolls back to ACTIVE with the previous config when the track still works. `ACTIVE` should carry a separate media state (first-frame received / stalled); a successful SDP exchange is not the same as video on screen. Source state: `CONNECTING → ONLINE → DEGRADED/OFFLINE → RECONNECTING → ONLINE`; session state: `NEW → NEGOTIATING → CONNECTED → DISCONNECTED/FAILED → CLOSED`.

## 7. Trade-offs of per-track encoding

| Aspect | Per-track encoder (this design) | Shared profile encoders (v1.0, removed) |
|---|---|---|
| Independence | Each track sets any FPS/resolution/bitrate; changes never affect others | Tracks limited to a fixed profile set; changing quality means switching profiles |
| Keyframes / PLI | Per track; a lossy client only triggers its own IDRs | Shared encoder; IDRs had to be coalesced across all viewers |
| Congestion adaptation | Possible per track (bitrate driven by that client's feedback) | Could not adapt one viewer without affecting others |
| Control-plane complexity | No profile refcount, TTL, dedup or switch-between-branches logic | Profile lifecycle and branch switching were the hardest parts |
| CPU/GPU cost | Linear in track count: 50 viewers of one camera = 50 encoders | Bounded by sources × profiles |
| Scaling lever | Encode budget, hardware encoders, per-worker partitioning | Adding viewers was nearly free |

Mitigations for the cost side: use hardware encoders where available, clamp parameters aggressively for grid views, cap encoder threads, keep per-track queues leaky, and partition sources across workers. If a deployment later shows many viewers requesting identical parameters for the same camera, reintroducing encode sharing is an optimization to evaluate with benchmark data, not a default.

## 8. Validation notes (spikes, GStreamer 1.24.2 in the backend image)

Spike scripts live in [backend/scripts/media/spikes/](../backend/scripts/media/spikes/) and run inside the backend image against an in-process `webrtcbin` sender/receiver pair (and MediaMTX for RTSP). Results below drive the implementation choices; they are not load tests.

| Question | Result | Decision |
|---|---|---|
| Elements present (T0.1, `scripts/media/check_env.py`) | All required elements present; `x264enc.bitrate` and `capsfilter.caps` are `MUTABLE_PLAYING`. `va*` elements absent in the container (no `/dev/dri` mapped, no VA driver) | x264 is the default encoder; VA-API is optional and needs device + driver (M6) |
| Does `x264enc` follow a capsfilter change mid-stream (T0.2, `caps_change.py`) | Yes, in both `caps-change-mode=immediate` and `delayed`: 0 bus errors, new size reaches the decoder 15–66 ms after `set_property("caps")`, first encoded buffer after each change is a keyframe, FPS within ±10% | Use `caps-change-mode=delayed`; no encoder swap needed for x264 |
| Resolution/FPS change through `webrtcbin` (T0.5, `reuse_and_resize.py`) | 640x360@15 → 1920x1080@30 → 1280x720@15 → 426x240@5 on one transceiver: new size at the receiver after 50–65 ms, FPS exact, **0 renegotiations**, 0 bus errors | ADR-05 confirmed |
| `profile-level-id` in the offer (T0.5) | `rtph264pay` does not put `profile-level-id` in the fmtp by itself (only `packetization-mode` + `sprop-parameter-sets`, which change with resolution). Adding `profile-level-id=(string)42e028,packetization-mode=(string)1` to the RTP capsfilter after the payloader makes the offer carry exactly that fmtp and drops `sprop-parameter-sets`; the value survives resolution changes | Pin `profile-level-id` in the TrackBin's RTP caps; the level is the policy ceiling (§5) |
| What does releasing a `webrtcbin` sink pad do (T0.3, `webrtc_lifecycle.py`) | The transceiver and its m-line stay (still `sendonly`), no `on-negotiation-needed` fires, and the next `request_pad_simple("sink_%u")` creates a **new** transceiver/m-line. Re-requesting the old pad name returns `None` | Do not release sink pads on unsubscribe |
| Can a sink pad be parked and reused (T0.3, `park_pad.py`) | Keep the pad, unlink the TrackBin, set the transceiver `inactive`, renegotiate; later link a new TrackBin into the same pad, set `sendonly`, renegotiate. 3 cycles: m-line count stable, same MID, no new receiver pad (no new `ontrack`), first frame 280–410 ms after the offer, other track unaffected, 0 bus errors. SSRC changes (new payloader) and is announced in the new offer | **Park-and-reuse policy**: a session's sink pads form a pool; m-lines never exceed the peak number of concurrent tracks. Refined in M3 (rows below): a parked slot stays `sendonly` and keeps one SSRC |
| Rebuild the ingest in front of a persistent Raw Tee (T0.4, `ingest_rebuild.py`, `fps_debug.py`) | Unlink + NULL the old ingest (no EOS), link a new one to the tee sink, `sync_state_with_parent()`: frames resume after ~50 ms (videotestsrc) and ~260 ms (RTSP from MediaMTX), 0 PTS regressions at the encoder output, 0 new offers, server-side FPS unchanged (RTSP 30 in → 10 out before and after) | Reconnect and URL changes rebuild only the ingest; tee, TrackBins and sessions stay |
| Dynamic pads (`rtspsrc`, receiving `webrtcbin`) | A buffer pushed into a pad that is not linked yet returns `NOT_LINKED` and stops the upstream source for good (seen on `nicesrc`) | In `pad-added`, install a `BLOCK_DOWNSTREAM` probe on the streaming thread, link on the GLib thread, then remove the probe (threading doc rule 4) |
| SDP lifetime in promise callbacks | The `GstWebRTCSessionDescription` in a promise reply is freed with the promise; passing it to another thread crashes (`gst_sdp_message_copy: assertion 'msg != NULL'`) | Copy `sdp.as_text()` inside the callback and rebuild the description on the GLib thread |
| Measuring FPS at a receiver | Wall-clock windows over decoded frames are distorted by jitter-buffer bursts (e.g. 14.5 measured for a 10 fps stream) | Test tooling measures FPS from buffer PTS spans, not arrival time |
| Memory per subscribe/unsubscribe (T3.3, `test_track_attach.py`) | Three separate retentions, found with RSS after `malloc_trim`, the `leaks` tracer and `/proc/self/smaps`: (1) pad probes hold bound methods of the TrackBin, a cycle through C that Python's GC cannot see, so every detached branch (x264 state included) stayed alive, ~0.35 MB each; (2) a fresh random SSRC per TrackBin makes `rtpbin` on both ends keep per-source state, ~35 KB per cycle, never levelling off over 1250 cycles; (3) each subscribe produced 1 extra offer because `on-negotiation-needed` echoed the engine's own request | `TrackBin.dispose()` removes its probes after the bin is out of the pipeline. One SSRC per slot. `on-negotiation-needed` starts an offer only when the session is idle. Result: slope −0.7…+3.7 MB per 100 cycles (allocator noise; a two-point delta swings ±10 MB as glibc arenas used by x264 threads fragment), 0 GstObject leaks |
| Reusing an SSRC on a slot | A new payloader restarts the sequence number, so SRTP replay protection drops the packets (`Unable to protect buffer (protect failed) code 10`) | The slot owns SSRC, `timestamp-offset` and the next sequence number. RTP timestamps continue because they derive from the shared pipeline running time |
| SSRC in offers for a track that has not streamed yet | The offer is created before the new branch pushes caps, so `webrtcbin` only sees the RTP capsfilter caps: no `a=ssrc` for the new m-line, all bundled m-lines share PT 96, and the receiver routes the new SSRC to the first m-line (track 2's frames arrived on `video0`) | Pin `ssrc` in the TrackBin's RTP capsfilter (known in advance because the slot owns it) |
| Parking a slot as `inactive` and reactivating it with the same SSRC | The receiving `webrtcbin` deactivates the output of that SSRC's chain but keeps the SSRC. On reuse the first packet hits a flushing pad; the `FLUSHING` return stops the shared `nicesrc` task, so **every** track of the session freezes with no bus error (sender `nicesink` keeps counting, receiver `nicesrc` stops) | A parked slot stays `sendonly` and simply carries no packets: each m-line is one continuous RTP stream across the tracks that use it. Unsubscribe therefore needs no offer; reusing a slot still sends one, to deliver the new `subscription_id → mid` mapping |
| Encode latency measurement | `x264enc` rewrites timestamps (adds a 1000 h offset and re-bases them), so matching PTS before and after the encoder never succeeds | Pair frames by order (bframes=0, zero-latency, nothing drops between the probes): p50 12 ms, p95 12–19 ms at 720p15 |
| `videorate` mode on RTSP sources (soak, `test_soak.py`) | `drop-only=true` derives its schedule from the segment; on MediaMTX streams (non-zero segment start, `0/1` caps) it let 20 fps through for a 15 fps track. Averaging mode (`average-period`) only lands on source/k rates: 25 fps → 12.5 fps for both a 15 and a 20 fps track, whatever the period. Default (resampling) mode: exact on test sources (1–24 fps from 25 and 30) and on RTSP (0.0–0.3% worst 10 s window) | Default mode plus `max-duplication-time=1s`, so a source outage is not back-filled with a burst of copies when frames resume |
| QoS on the converter | `GstVideoFilter` enables QoS by default; lateness reported downstream (webrtcbin sink, 200 ms RTSP jitterbuffer upstream) made `videoconvertscale` drop frames on its own: 30 and 15 fps tracks pinned at 7.5 fps | `qos=false` on the converter; pacing belongs to `videorate` and the leaky queue |
| Variable-rate camera caps | MediaMTX-served H.264 decodes with `framerate=0/1`. Passing `0/1` into the track's raw caps aborts the process inside `videorate` (`GST_BUFFER_DURATION_IS_VALID` assertion) | Policy never emits a `0/1` framerate; once a VFR source has been CONNECTED for 2 s its measured decode rate becomes its FPS ceiling |
| Publisher restart on the RTSP server | MediaMTX ends the reader with EOS; EOS through the Raw Tee would end every TrackBin and the `webrtcbin` streams of all sessions behind it | A probe on the tee sink drops EOS and fails the ingest attempt immediately (reconnect with backoff). Measured: RECONNECTING after 0.01 s, CONNECTED again after 3.0 s, frames resume, `reconnect_count` 1 |
| MIDs in the first offer | `transceiver.mid` is only set after the answer is applied, so the first `SdpOfferEvent` had an empty mapping | Read MIDs from the offer's m-line order when the transceiver has none yet |
| Detecting a browser that went away | libnice never fails a peer that just goes silent (closed tab without BYE): `connection-state` stayed CONNECTED for 30 s+ | A probe on the session's `nicesrc` timestamps inbound packets (RTCP RR arrives at least every few seconds); silence for `session_silence_timeout_s` (6 s) reports DISCONNECTED, the next packet CONNECTED again. Detected 3.1 s after close with a 3 s test timeout |
| MediaMTX "reader is too slow, discarding N frames" | Seen for ~20 Mbps 1080p sample files with large I-frames (`far.mp4`), even with a bare `rtspsrc ! fakesink`: ingest 30 fps, decode 1–23 fps from broken GOPs. MediaMTX's per-reader write queue (512 packets by default) overflows on I-frame bursts | Not an engine fault; benchmarks and the soak use paths MediaMTX serves intact. Raise MediaMTX `writeQueueSize` for such sources in deployment |
| VA-API encoder on the target iGPU (M6, Gen12 Tiger Lake, iHD 24.1 from Ubuntu's free build, `docker-compose.va.yml`, `spikes/caps_change_va.py`) | Only `vah264lpenc` (VDEnc) is registered, and its `rate-control` enum offers just `cqp`: VDEnc bitrate control needs HuC firmware, which this host does not load. It accepts system memory only as NV12. Resolution/FPS changes reinitialize it (new size after 20–71 ms standalone), but upstream force-key-unit is ignored (10 PLI/s → only GOP keyframes) and inside the full graph output pauses ~3 s after a resize. With `MEDIA_TEST_ENCODER=va` the M3–M5 suite passes except the reconfigure test (xfail: no bitrate target, resize gap) | x264 stays the default. The VA encoder adapts (NV12 raw caps, cbr → vbr → none), `auto` only selects VA where a bitrate-targeting mode exists, explicit `va` logs that bitrate is ignored. Enabling HuC on the host (`i915.enable_guc=2`) is the prerequisite to revisit; T6.2 (encoder swap) not needed since caps changes reinit |
| Tearing down a session whose peer never finished DTLS (`test_session_teardown.py`) | `transportsendbin` holds outgoing RTP behind a blocking probe until DTLS sets the SRTP key. With a browser gone mid-handshake the probe stays: the TrackBin threads parked in it keep their pads' stream locks, every track reports `stalled`, and closing the session set the TrackBins to NULL first, so the GLib thread waited on those locks forever (`gst_pad_activate_mode` → `pthread_mutex_lock`; engine `STALLED` until restart) | A TrackBin drops encoded frames before its payloader until the session is `CONNECTED` **and** an answer covers the track's m-line (the same condition as `ACTIVE`); then it requests a keyframe and passes nothing before it. Opening on `CONNECTED` alone was measured to misdecode: packets of an m-line the receiver had not applied yet, and P-frames without the SPS/PPS of an IDR, gave 3 of 4 bundled tracks another track's size at first. Session close releases the tee pads, sets `webrtcbin` to NULL (which lifts the block and flushes), and only then stops the TrackBins |
| Renegotiation leaking into the shared source | A track's caps change sent RECONFIGURE upstream through its queue and the tee; the source thread then re-ran the allocation query through the tee, and that serialized query waits on every branch's queue. With a VA branch busy reinitializing, the source thread blocked: no frames for any track of that camera, watchdog reconnect, and the GLib thread stalled in `set_state(NULL)` waiting for it | Each TrackBin drops upstream RECONFIGURE at its queue sink: its converter already adapts any source caps, so a track never needs the source to renegotiate (ADR-04 isolation) |


## 9. Measured results (backend image, Intel Core i5-1145G7 laptop: 4 cores / 8 threads, Iris Xe; GStreamer 1.24.2)

Sources are MediaMTX paths fed from the sample files (`make stream start door office chair lpr`): three 1080p30 and one 720p30 camera at 11–20 Mbps, plus `lpr` (1080p60, 5.5 Mbps). All numbers come from the tests and scripts in `backend/tests/media/` and `backend/scripts/media/`; re-run them before quoting.

### 9.1 Definition-of-Done soak (`tests/media/test_soak.py`, 600 s)

4 RTSP cameras, 2 sessions (in-process receiving `webrtcbin` peers), 8 tracks mixing LOW/MEDIUM/HIGH, production timings (200 ms RTSP latency, 5 s no-frame timeout).

| Session | Camera | Preset | Effective | Worst 10 s window fps deviation | Encode p95 |
|---|---|---|---|---:|---:|
| A | door | HIGH | 1920x1080@30 2500k | 0.3% | 9.7 ms |
| A | office | MEDIUM | 1280x720@15 1200k | 0.6% | 5.6 ms |
| A | chair | LOW | 640x360@5 400k | 2.1% | 3.8 ms |
| A | lpr | MEDIUM | 1280x720@15 1200k | 0.6% | 8.6 ms |
| B | door | LOW | 640x360@5 400k | 2.0% | 3.8 ms |
| B | office | HIGH | 1280x720@30 2500k | 0.3% | 5.1 ms |
| B | chair | MEDIUM | 1280x720@15 1200k | 0.6% | 7.7 ms |
| B | lpr | LOW | 640x360@5 400k | 1.9% | 2.5 ms |

0 engine errors, 0 failed tracks, 0 source reconnects, 0 session drops, 0 receiver bus errors. (`office` HIGH is clamped to its 720p source.)

**Memory: the DoD limit (< 20 MB growth) is not met.** Two 600 s runs grew by +21.4 MB and +33.5 MB, with a trimmed-RSS slope of +3.75 to +4 MB/min for the whole process (sender plus both receiving peers). The fps, error and reconnect criteria passed in both runs (latest worst-window deviation: 2.0%). Attribution:

- Python allocations: flat apart from the receivers' bounded 60 s measurement window (`tracemalloc`, `SOAK_TRACEMALLOC=1`).
- GStreamer objects: no buffer/memory/event leaks (`GST_TRACERS=leaks` after a 2 min run; only the graph's own elements remain referenced).
- Decoding: the growth reproduces with a pure `gst-launch-1.0 rtspsrc ! rtph264depay ! h264parse ! avdec_h264 ! fakesink` on the same MediaMTX paths (about 1.7 MB/min for four of them, independent of `avdec_h264` threading mode and of `MALLOC_ARENA_MAX`). It is absent without decoding, and nearly flat for a clean live H.264 stream (+1 MB in 3 min after warm-up). It also differs per sample file: `chair` flat, `office` about 0.6 MB/min.
- Encoders: eight x264 branches with no WebRTC in a pure `gst-launch` graph: +1 MB in 5 min.
- Trend: a 20 min engine run without WebRTC slows from about 3 to about 1.8 MB/min but had not levelled off.

**Conclusion:** the remaining growth comes from decoding these looped sample streams, not from engine-owned objects. Confirm or rule it out with real cameras before production. If it reproduces there, test a newer GStreamer/libav first.

### 9.2 Functional timings (test suite, x264)

| Measurement | Result |
|---|---|
| Time to first frame after the answer (T4.1) | 0.27 s |
| 4 tracks subscribed in a burst (T4.2) | 2 offers, 4/4 MIDs routed to the right source, longest gap of existing tracks while adding a 5th: 0.04 s |
| Resize / FPS change without renegotiation (T5.1) | New size at the receiver after 0.06–0.23 s, FPS exact (5.00), bitrate 1298–1373 kbps for a 1500 kbps target, 0 offers |
| 20 rapid `set_track_config` calls (T5.2) | 1 engine apply per burst, final state = last request |
| Failed reconfigure | Rolled back after 2.0 s (timeout), track keeps the old config |
| Session teardown | 0.16 s |
| RTSP connect, 4 cameras (marker `rtsp`) | 0.1–0.3 s |
| RTSP publisher kicked by the server | RECONNECTING after 0.01 s, CONNECTED again after 3.0 s, other cameras' decode FPS unchanged |
| Browser vanishes without BYE | DISCONNECTED after 3.1 s (3 s silence timeout in tests, 6 s default) |
| 300 subscribe/unsubscribe cycles on one session | RSS slope below 5 MB per 100 cycles, element count back to baseline, slots stay at 2 |


### 9.3 Encode capacity (`scripts/media/bench.py`, 60 s per row after 10 s warm-up)

The production data plane without WebRTC: 4 warm RTSP sources (`door`, `office`, `chair`, `lpr`), N TrackBins of one preset spread over them, each ending in a non-async `fakesink` after the payloader. CPU is the whole process as a share of the 8 hardware threads; GPU is Intel RC6 busy time. "fps min" is the worst track's delivered rate as a share of its target. A row is sustained when every track holds ≥ 95% and CPU ≤ 80%. The decode-only baseline (4 sources, 0 tracks) is 0.9 cores, 11% CPU.

| Encoder | Preset | Tracks | Mpx/s | CPU | GPU | fps min | Encode p50 / p95 | Sustained |
|---|---|---:|---:|---:|---:|---:|---:|---|
| x264 | LOW 640x360@5 | 4 / 8 / 16 / 32 | 4.6 / 9.2 / 18 / 37 | 12 / 13 / 14 / 17% | — | 1.00 | 1.9 / 2.8 ms (32) | yes |
| x264 | MEDIUM 1280x720@15 | 4 | 55 | 15% | — | 1.00 | 4.0 / 5.4 ms | yes |
| x264 | MEDIUM | 8 | 111 | 21% | — | 1.00 | 5.2 / 7.4 ms | yes |
| x264 | MEDIUM | 16 | 221 | 35% | — | 1.00 | 7.1 / 10.2 ms | yes |
| x264 | MEDIUM | 32 | 442 | 78% | — | 1.00 | 13.9 / 24.2 ms | yes (at the limit) |
| x264 | HIGH 1920x1080@30 | 4 | 214 | 22% | — | 1.00 | 4.6 / 6.2 ms | yes |
| x264 | HIGH | 8 | 428 | 43% | — | 1.00 | 7.2 / 10.7 ms | yes |
| x264 | HIGH | 16 | 857 | 92% | — | 0.80 | 35.6 / 62.6 ms | **no** |
| va (cqp) | LOW | 4 / 8 / 16 / 32 | 4.6 / 9.2 / 18 / 37 | 12 / 13 / 15 / 19% | 2–10% | 1.00 | 4.0 / 6.3 ms (32) | yes |
| va (cqp) | MEDIUM | 8 | 111 | 21% | 19% | 1.00 | 8.2 / 12.7 ms | yes |
| va (cqp) | MEDIUM | 16 | 221 | 36% | 30% | 1.00 | 13.0 / 16.6 ms | yes |
| va (cqp) | MEDIUM | 32 | 442 | 90% | 59% | 0.92 | 69.7 / 136 ms | **no** |
| va (cqp) | HIGH | 4 | 214 | 16% | 30% | 1.00 | 5.9 / 8.7 ms | yes |
| va (cqp) | HIGH | 8 | 428 | 23% | 48% | 1.00 | 10.3 / 16.6 ms | yes |
| va (cqp) | HIGH | 16 | 857 | 42% | 85% | 0.83 | 39.4 / 63.9 ms | **no** |

Reading the table:

- **First bottleneck with x264: CPU.** Capacity is about 430–440 Mpx/s with four 1080p decodes running. The cost is not linear in pixels: 32 small scaled 720p15 tracks cost more CPU than 8 unscaled 1080p30 tracks of the same pixel rate, because every track scales and converts its own frames. The default `budget_pixel_rate` is now 400 Mpx/s (was an unmeasured 160).
- **VA-API (cqp only on this host)** halves the CPU cost of full-HD tracks: 8 × 1080p30 at 23% versus 43% CPU. Its own limits appear early:
  - With large tracks the GPU's fixed-function encoder saturates first (85% busy at 857 Mpx/s).
  - With many small tracks the CPU still saturates first, because scaling, conversion and upload to the GPU stay in software.
  - Without bitrate control and keyframe-on-demand (see §8) it is not a drop-in replacement yet.
- **Latency:** encode stays far below a frame interval until saturation (p95 ≤ 25 ms in every sustained row).
- **Memory:** the bench process keeps memory across configurations, so the `rss_*` columns of the CSV are only comparable within one run. Engine teardown itself was measured flat: 12 rounds of adding and removing 4 RTSP sources stay within 167–179 MB, and 300 track cycles are covered by `test_track_attach.py`.
- **Bench fix found on the way:** with default `fakesink async=true`, every added branch made the pipeline wait for that sink to preroll, and tracks collapsed to 1/16 of their rate at 16 tracks. Production sinks (`webrtcbin`'s `nicesink`) are not async. Through the engine, a burst of 16 concurrent subscribes on a single source delivers full rate on every track.
