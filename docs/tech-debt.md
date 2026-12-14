# Tech debt: backend

Known technical debt in `backend/`. Sources: a read-only security review by Codex on 2026-12-11, with every item checked against the code, plus gaps noted during implementation. Last checked against the code on 2026-12-14.

Severities are our assessment after that check, not the ones Codex assigned (Codex rated all five security items HIGH). No item is critical.

Status values: **Open** (to be fixed), **Accepted** (a known gap kept on purpose, recorded in [architecture.md §12](architecture.md#12-limitations-and-known-gaps)), **Resolved** (listed at the end for history).

## Security and robustness

| # | Issue | Severity | Status | Location | Scenario | Fix |
|---|---|---|---|---|---|---|
| SEC-1 | WebSocket `/ws` has no connection limit; a slow client is removed from the broadcast list but its socket stays open | High | Limit: Accepted (L15). Socket left open: Open | `app/realtime/hub.py` (`connect`, `broadcast`), `app/api/ws.py` | Opening thousands of `/ws` connections costs sockets and RAM, and each 1 s metrics broadcast scales with the client count. A client slower than `SEND_TIMEOUT_S` silently stops receiving updates without being disconnected, so the frontend never knows to reconnect | Limit: deferred with the other client limits, since the design adds no shared store such as Redis (architecture §11, L15). Socket: on a send error or timeout, `close()` the socket instead of only discarding it; consider a bounded per-client send queue |
| SEC-2 | Camera credentials are returned in plain text by `GET /api/cameras` and `GET /api/cameras/{id}` | High once the API is exposed beyond localhost | Open | `app/schemas/camera.py` (`_check_rtsp_url`, `CameraRead.rtsp_url`, `CameraRead.source_url`) | `rtsp_url` now holds the server only (migration 0002), but `_check_rtsp_url` keeps the netloc, so `rtsp://user:pass@host:8554` is stored and returned as is. Both `rtsp_url` and the derived `source_url` expose it to anyone who can reach the API (there is no auth yet) | Mask the password in responses (`rtsp://user:***@host`) for both fields; a PATCH without `rtsp_url` keeps the stored value. The frontend must change too: `CameraForm` shows and resubmits `rtsp_url` |
| SEC-3 | No HTTP request body size limit | Medium–High | Accepted (L15) | `app/main.py` (`FastAPI(...)`) | A very large JSON body (chunked included) sent to `POST`/`PATCH /api/cameras` is read fully into RAM before validation | Set `max_body_size` (supported since FastAPI 0.167) to a small value, e.g. 64 KiB, and return `413`. This one needs no shared store and can be done in-process if the decision is revisited |
| SEC-4 | `GET /api/cameras` has no pagination and camera creation has no quota | Medium | Accepted (L15) | `app/services/cameras.py` (`list`, `create`) | Spamming `POST /api/cameras` with distinct `path` values makes every list load and serialize the whole table | Cap the number of cameras (the system targets 32 channels) or add `limit`/`offset` to the list. Pagination also requires a frontend change (`listCameras` expects an array) |
| SEC-5 | Compose uses the default Postgres password `orbro`, and the app connects as that superuser | Medium (dev) | Open | `docker-compose.yml` (service `postgres`), `backend/.env.example` | The port is bound to `127.0.0.1` only, but on a shared machine any local process can log in as superuser and read or delete data | Require a password (`${POSTGRES_PASSWORD:?}`); create a non-superuser role for the app; change the password on volumes already initialized with the default |

## Unfinished functionality

| # | Issue | Status | Location | Notes |
|---|---|---|---|---|
| FN-1 | The first GPU sample after startup is `gpu: null` on Intel | Open | `app/metrics/gpu.py` (`IntelRc6Provider`) | Busy% comes from the RC6 delta between two reads, so the first read has nothing to compare with. Prime one read in `__init__` |

## Environment

| # | Issue | Status | Notes |
|---|---|---|---|
| ENV-1 | `uv` creates the venv with Python 3.14 instead of 3.12 | Open | `requires-python = ">=3.12"` and ruff targets py312. Add `backend/.python-version` to pin it |
| ENV-2 | `postgres:16-alpine` instead of 17 as originally planned | Accepted | Chosen because the image download was slow during implementation; the schema does not depend on the version |

## Resolved

| # | Issue | Resolution |
|---|---|---|
| FN-2 | `StatusRegistry` was a stub that derived state from `enabled` only | The media event consumer now calls `StatusRegistry.set()` on every source state change (`app/media/service.py`). `get()` still falls back to `DISCONNECTED`/`DISABLED` for a camera with no runtime status yet |
| FN-3 | Nothing called `CameraLogService.record()` | Every source state change is recorded as a `camera_logs` row and pushed over WS (`app/media/service.py`) |
| FN-4 | Frontend out of step with the API contract | `Camera.path`, `CameraLog`/`CameraLogPage`, `listCameraLogs` (`GET /api/cameras/logs` with `offset` and `path`), WS `camera_log`, and `RESOLUTION_OPTIONS` matching the backend enum are all in place (`frontend/src/types.ts`, `src/api/cameraLogs.ts`, `src/config.ts`) |
| FN-5 | `MediaEngine` was a placeholder raising `NotImplementedError` | Implemented: SourceBin with watchdog and reconnect, TrackBin, `webrtcbin` sessions, and registration of enabled cameras at startup (`app/media/engine.py`, `app/services/cameras.py`) |
