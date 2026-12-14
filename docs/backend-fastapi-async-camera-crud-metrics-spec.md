# Backend Spec: FastAPI (camera CRUD, camera logs, metrics)

> Records the agreed backend design decisions. Readers: engineers implementing or reviewing the backend. The media layer and the stream API are in [gstreamer_multicamera_webrtc_architecture.md](gstreamer_multicamera_webrtc_architecture.md); the frontend contract is in [frontend/API_WIRING.md](../frontend/API_WIRING.md).

## 1. Decisions

| Topic | Decision |
|---|---|
| Runtime | Python 3.12, FastAPI, fully async; `uv` project in `backend/` |
| Database | PostgreSQL 16 + `asyncpg` (`docker-compose.yml`, `127.0.0.1:5432`) |
| ORM / migrations | SQLAlchemy 2.x async (`Mapped[...]`, `async_sessionmaker`); Alembic with the async template |
| Config | `pydantic-settings` from `backend/.env`; only `.env.example` is committed; Alembic reads the same `Settings` |
| IDs | UUIDv7 generated in the app (`uuid-utils`) for both tables: time-ordered, compact B-tree index |
| Enums in the DB | `varchar` + `CHECK`, `StrEnum` in Python. No PG `ENUM`, so adding a value needs no type migration |
| Camera addressing | `path` is a unique stream name matching the MediaMTX path (`^[A-Za-z0-9_-]{1,64}$`). `rtsp_url` is the RTSP server only (`rtsp://host:8554`, no path/query). The stream URL `rtsp_url/path` is derived, never stored. Changing either restarts the ingest |
| Incidents | Structured camera logs, not derived events: the media layer reports each state change and the backend stores it as is, keeping its timestamp |
| Runtime state | Status, stats and sessions in memory (`StatusRegistry`); only config and logs in the DB |

## 2. Layering

| Layer | Does | Does not |
|---|---|---|
| **Route** (`api/routes/*`) | Declare path/query/body; validate with Pydantic; call **one** service method; return the result and status code | Query the DB, commit, check existence, `try/except`, raise `HTTPException`, broadcast |
| **Service** (`services/*`) | All business logic: fetch, existence checks, create/update/delete, commit/rollback, map `IntegrityError`, keep the media engine in step with the DB, broadcast `camera_changed` after a successful commit | Build `HTTPException` directly |
| **Errors** (`core/errors.py`) | `NotFoundError` 404, `ConflictError` 409, `DomainValidationError` 422, `ServiceUnavailableError` 503, all subclasses of `HTTPException`, so FastAPI's default handler returns `{"detail": ...}` | |

Dependency chain: `get_session` → service (`CameraService(session, hub, status, media)`, `CameraLogService(session, hub)`) → route. `Hub`, `StatusRegistry`, `MetricsCollector`, `SignalingRegistry` and `MediaService` are singletons created in the lifespan and stored on `app.state`. The `camera_logs` router is included before `cameras`, so `/api/cameras/logs` is not captured by `/api/cameras/{camera_id}`.

Async rules: one `AsyncSession` per request; `expire_on_commit=False` (lazy loads fail in async with `MissingGreenlet`); no lazy relationships; `pool_pre_ping=True`; sync work (NVML, sysfs) goes through `asyncio.to_thread`.

## 3. Database schema

**`cameras`**

| Column | Type | Notes |
|---|---|---|
| `id` | UUID PK | UUIDv7 |
| `name` | varchar(100) | not null |
| `path` | varchar(64) | not null, **unique** |
| `rtsp_url` | varchar(1024) | `rtsp://` or `rtsps://`, server only, no trailing `/` (migration 0002) |
| `fps` | smallint | 1–60, CHECK; per-camera FPS ceiling for every track |
| `resolution` | varchar(16) | CHECK in `426x240, 640x360, 854x480, 1280x720, 1920x1080`; default `1280x720`; per-camera size ceiling |
| `enabled` | boolean | default true |
| `created_at`, `updated_at` | timestamptz | server default `now()` |

**`camera_logs`**

| Column | Type | Notes |
|---|---|---|
| `id` | UUID PK | UUIDv7 |
| `camera_id` | UUID FK → `cameras.id` | `ON DELETE CASCADE` |
| `state` | varchar(16) | CHECK in `CONNECTING, CONNECTED, RECONNECTING, RESTARTING, DISCONNECTED, DISABLED` |
| `raw_log` | text, nullable | The reason for `warning`/`error` logs; null for `success`/`info` |
| `created_at` | timestamptz | When the log happened (`ts` from the media layer, else `now()`) |

Index: `(camera_id, created_at DESC)`.

**Writing logs:** the media event consumer calls `CameraLogService.record(CameraLogIn{camera_id, state, level, message, ts})` in-process, not over HTTP. The service sets `raw_log = message` only for `warning`/`error`, inserts, commits, then broadcasts `camera_log`. There is no write endpoint.

## 4. REST API

| Method and path | Behaviour |
|---|---|
| `GET /api/health` | `SELECT 1` |
| `GET /api/cameras?enabled=` | `Camera[]` |
| `GET /api/cameras/{id}` | 404 if missing |
| `POST /api/cameras` | 201; 409 duplicate `path`; 422 invalid `fps`, `rtsp_url` or `resolution`. Registers the source with the engine if enabled |
| `PATCH /api/cameras/{id}` | Partial update (`exclude_unset`, explicit `null` rejected); 409 duplicate `path`. Hot-applies: URL/path → ingest restart; `fps`/`resolution` → open tracks reconfigured; `enabled` → source added or removed |
| `DELETE /api/cameras/{id}` | 204; logs cascade; the source and its tracks are removed |
| `GET /api/cameras/{id}/status` | `CameraStatus {state, reconnect_count, connected_since, last_error, last_frame_at}` from `StatusRegistry`; before the first event: `DISABLED` if disabled, else `DISCONNECTED` |
| `GET /api/cameras/logs?camera_id=\|path=&limit=&offset=` | Newest first (`created_at DESC, id DESC`); `limit` 1–500 (default 50); filter by `camera_id` **or** `path` (both → 422). Returns `CameraLogPage {items, total, limit, offset}` |
| `GET /api/metrics` | Latest cached `SystemMetrics` |
| `POST`, `PATCH`, `DELETE /api/stream/{camera_id}` | Track API: stream doc §5.1 |

## 5. WebSocket `/ws`

| Server → client | When |
|---|---|
| `snapshot` | On connect: `{status, stats, metrics}` |
| `session` | Right after `snapshot`: this connection's WebRTC `session_id` |
| `metrics` | Every `METRICS_INTERVAL_S` (1 s) |
| `status`, `stats` | On every state change; per camera every 1 s |
| `camera_changed {action}` | After each committed create/update/delete |
| `camera_log` | After each stored log |
| `media_state` | Engine RUNNING / STALLED |
| `signal`, `track_state`, `session_state` | WebRTC signaling of the session (stream doc §5.1) |
| `error` | A client message that could not be handled |

The only client → server message is `signal`. `Hub` (`realtime/hub.py`) handles connect, disconnect, broadcast and snapshot providers.

## 6. Metrics

`MetricsCollector` is an asyncio task started in the lifespan. Every `METRICS_INTERVAL_S` it samples, caches and broadcasts `SystemMetrics`:

- CPU: `psutil.cpu_percent(interval=None)` (non-blocking; the first call primes it).
- Memory: `psutil.virtual_memory()` → `mem`, `mem_used_mb`, `mem_total_mb`.
- GPU: provider chosen once at startup:

| # | Provider | Source | Value |
|---|---|---|---|
| 1 | NVIDIA | `nvidia-ml-py` | Utilization % and memory % |
| 2 | Intel | `/sys/class/drm/card*/gt/gt0/rc6_residency_ms` (readable without root) | busy % = `100 × (1 − Δrc6 / Δwall)` |
| 3 | AMD | `/sys/class/drm/card*/device/gpu_busy_percent` | busy % |
| 4 | none | | `gpu: null` (UI shows N/A) |

`per_worker` stays `{}` until the engine runs in worker processes.

## 7. Acceptance checks

| Area | Expected |
|---|---|
| Camera CRUD | Valid POST → 201 with a UUID; duplicate `path` → 409; `fps=0`, wrong scheme, `resolution=2560x1440` → 422; DELETE → 204, then GET → 404 |
| Logs | Filter by `path` or `camera_id`; both → 422; `limit=501` → 422; `total` stable across `offset`; `info`/`success` rows have `raw_log: null` |
| Metrics | `cpu`, `mem` are numbers; `gpu` is a number on the Intel test host, `null` without a GPU |
| WebSocket | Connect → `snapshot`, `session`, then `metrics` ~1 s; camera create → `camera_changed`; stored log → `camera_log` |
| DB constraints | Duplicate path, unknown resolution, `fps=0`, unknown state are rejected by the DB; deleting a camera deletes its logs |
| Layering | `grep -nE "commit\|execute\|select\(\|HTTPException\|try:" backend/app/api/routes` finds nothing |
