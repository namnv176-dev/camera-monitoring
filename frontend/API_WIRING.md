# Frontend → Backend wiring notes

The FE talks only to the real backend: REST under `/api`, one WebSocket at `/ws`, and WebRTC
media negotiated over that WebSocket. In development, run the BE on `:8000`; the Vite dev server
proxies `/api` and `/ws` to it. Contract types live in [`src/types.ts`](src/types.ts) — change
them there first and let TypeScript point at everything that has to follow.

Configuration (`.env`):

| Variable | Default | Meaning |
|---|---|---|
| `VITE_API_BASE` | `/api` | REST base path |
| `VITE_WS_URL` | `ws(s)://<host>/ws` | WebSocket URL |

## Screens → APIs

| Screen | Route | REST | WebSocket |
|---|---|---|---|
| Header (all pages) | – | API-09 (fallback) | `metrics`, `snapshot`, WS state |
| Monitor grid | `/monitor` | API-01 | `status`, `stats`, `camera_changed`, WebRTC signaling (API-11) |
| Camera list (CRUD) | `/cameras` | API-01, 03, 04, 05 | `status`, `camera_changed` |
| Camera detail | `/cameras/:id` | API-02, 04, 05, 06, 08 | `status`, `stats`, `metrics.per_worker`, `camera_log` |
| Camera logs | `/events` | API-08 | `camera_log` |
| Incident toasts | (global) | – | `camera_log` |

## REST checklist

| ID | Method & path | Body → Response | Used by | File |
|---|---|---|---|---|
| API-01 | `GET /api/cameras` | → `Camera[]` | grid, list, events filter | `src/api/cameras.ts` |
| API-02 | `GET /api/cameras/{id}` | → `Camera` | detail | 〃 |
| API-03 | `POST /api/cameras` | `CameraInput` → `201 Camera` | list "Add camera" | 〃 |
| API-04 | `PATCH /api/cameras/{id}` | `Partial<CameraInput>` → `Camera` | edit, enable/disable | 〃 |
| API-05 | `DELETE /api/cameras/{id}` | → `204` | list, detail | 〃 |
| API-06 | `GET /api/cameras/{id}/status` | → `CameraStatus` | detail "Fetch status" | 〃 |
| API-08 | `GET /api/cameras/logs?camera_id=\|path=&limit=&offset=` | → `CameraLogPage {items, total, limit, offset}` newest first | logs, detail | `src/api/cameraLogs.ts` |
| API-09 | `GET /api/metrics` | → `SystemMetrics` | header, polled every 3 s only while the WS is not open (WS `metrics` is the primary source) | `src/api/metrics.ts` |

Notes:
- `Camera` has a unique `path` slug (`[A-Za-z0-9_-]{1,64}`); the UI shows it instead of the UUID `id`.
- Create/update bodies must contain only writable fields (BE uses `extra="forbid"`); see `toCameraInput()`.
- Validation errors: FastAPI `422 { detail: [...] }` / `4xx { detail: "..." }` are shown in the form as-is (`src/api/http.ts`).
- API-04 **hot-applies** to the running stream (bonus): fps / resolution live, `rtsp_url` or `path` (together they form the stream URL `source_url`) → restart ingest, then broadcasts `camera_changed` + `status`.
- Every mutation (03/04/05) broadcasts `camera_changed` over WS so other open tabs refetch.

## WebSocket `/ws` (API-10) — `src/realtime/hub.ts`

One connection per browser tab, JSON messages `{ type, camera_id?, session_id?, payload }`.

Server → client:

| type | When | Payload |
|---|---|---|
| `snapshot` | once, right after connect (and after every reconnect) | `{ status: {id: CameraStatus}, stats: {id: CameraStats}, metrics }` |
| `status` | on every state change | `CameraStatus` (send `connected_since` epoch ms; the FE computes uptime) |
| `stats` | ~1 s per camera | `CameraStats` (`ingest_fps`, `decode_fps`, `out_fps` per profile) |
| `metrics` | ~1 s | `SystemMetrics` (`gpu: null` → UI shows N/A) |
| `camera_log` | each row written to `camera_logs` | `CameraLog` |
| `camera_changed` | after create / update / delete | `{ action }` |
| `session` | once per connection, right after `snapshot` | none; `session_id` in the envelope |
| `signal` | WebRTC offer / ICE of this tab's session | `ServerSignal` |
| `track_state` | a track of the session changed state | `TrackStatePayload` (+ `camera_id`) |
| `session_state` | the session's peer connection changed state | `{ state, message }` |
| `error` | a client message could not be handled | `{ message }` + `session_id` |

Client → server: only `signal` (SDP answer, ICE).

## WebRTC (API-11) — `src/webrtc/session.ts`, `src/webrtc/player.ts`, `src/api/stream.ts`

One tab = one WS = one BE session = **one `RTCPeerConnection` for every tile**. Each tile is one
track (m-line) of it. The BE is always the offerer; `session.ts` answers and binds tracks to tiles
through `mid_mapping` (`subscription_id → mid`), never through `ontrack` order.

```
BE  → session   {session_id}                         on WS connect
FE  → POST   /api/stream/{camera_id} {session_id, fps}  tile opens -> {subscription_id, effective_config}
BE  → signal    {sdp:{type:"offer"}, negotiation_revision, mid_mapping}   covers all tracks
FE  → signal    {sdp:{type:"answer"}, negotiation_revision}
FE ↔ BE signal  {ice:{candidate,sdpMid,sdpMLineIndex}} | {ice:null} (end of candidates)
BE  → track_state {subscription_id, state: NEGOTIATING|ACTIVE|FAILED...}
FE  → PATCH  /api/stream/{camera_id} {session_id, fps}  no renegotiation
FE  → DELETE /api/stream/{camera_id}?session_id=        tile closed / camera switched / page changed
```

If the WS drops, the BE closes the session with all its tracks; after the reconnect every tile
POSTs again on the new session. A failed peer connection is recovered the same way (the FE
reconnects the WS).

Client-side measurements (no BE work): FPS, latency (jitter buffer delay), RTT,
bitrate from `getStats()`.

## Not in the UI

- **Camera restart (API-07, `POST /api/cameras/{id}/restart`)** does not exist on the BE
  (`docs/architecture.md`, limitation L10), so the UI has no restart button. Toggling `enabled`
  is the way to force a reconnect.
