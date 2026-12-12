# Spec: Backend FastAPI async (CRUD camera, camera log, metrics CPU/RAM/GPU)

> Ghi lại các quyết định thiết kế backend đã chốt. Người đọc: kỹ sư implement và review.

---

## 1. Bối cảnh và phạm vi

- Repo hiện có FE React chạy mock (`frontend/`, contract ở `frontend/src/types.ts` và `frontend/API_WIRING.md`), MediaMTX + Makefile phát video thành RTSP, và `docs/architecture.md`. Chưa có backend.
- Mục tiêu đợt này: backend Python/FastAPI **async hoàn toàn**, SQLAlchemy 2.x async, gồm:
  - CRUD camera.
  - Ghi và tra cứu camera log.
  - Đẩy CPU/RAM/GPU lên FE qua REST và WebSocket.
- Thiết kế chừa sẵn chỗ để phần stream cắm vào sau: status registry (`services/status.py`) và hàm ghi log `CameraLogService.record()`.

## 2. Quyết định đã chốt

| Chủ đề | Quyết định |
|---|---|
| DB | PostgreSQL + `asyncpg`, thêm service `postgres` (image `postgres:16-alpine`, port `127.0.0.1:5432`) vào `docker-compose.yml` |
| ORM | SQLAlchemy 2.x async (`create_async_engine`, `async_sessionmaker`, `Mapped[...]`) |
| Migration | Alembic, template async |
| Config | `pydantic-settings` đọc từ `backend/.env` (`env_file=".env"`); commit `backend/.env.example`, `.env` thật nằm trong `.gitignore`. Alembic dùng chung `Settings` để lấy `DATABASE_URL` |
| ID | UUID cho **cả 2 bảng**, sinh ở app bằng UUIDv7 (`uuid-utils`, `uuid_utils.compat.uuid7()` trả `uuid.UUID` chuẩn): có thứ tự theo thời gian, index B-tree gọn |
| `path` | Tên luồng ngắn, **unique** (vd `door`, `cam03`), khớp path MediaMTX; regex `^[A-Za-z0-9_-]{1,64}$` |
| `rtsp_url` + `path` | `rtsp_url` is the RTSP server only (`rtsp://host:8554`, no path/query); the ingested stream URL is `source_url = rtsp_url + "/" + path`, computed, never stored. Changing either field restarts the ingest. |
| `resolution` | Enum: `426x240`, `640x360`, `854x480`, `1280x720`, `1920x1080` (lớn nhất 1920x1080) |
| Camera log thay cho event | Xem bên dưới |
| Phân trang camera log | `limit` + `offset`, lọc theo `camera_id` **hoặc** `path` |
| Metrics | `GET /api/metrics` + WebSocket `/ws` đẩy `metrics` mỗi 1 s và `snapshot` khi connect |
| DI | Session và service tiêm qua `Depends`: `get_session` → `get_camera_service` / `get_camera_log_service` → route |
| Tooling | `uv` (Python 3.12), project tại `backend/` |
| Kiểu enum trong DB | `Resolution`, `ChannelState` lưu dạng varchar + CHECK, phía Python là `StrEnum`; không dùng PG ENUM để migration dễ khi thêm giá trị |

**Camera log thay cho event, lý do:**

- Phần stream (quản lý trạng thái, auto-reconnect) gửi thẳng **log có cấu trúc** mỗi khi có chuyện xảy ra.
- Backend chuẩn hoá rồi lưu nguyên dòng, giữ đúng thời điểm từng log.
- Backend **không** suy ra/tính toán event (from_state → to_state) nữa.

## 3. Phân tầng (ràng buộc)

| Tầng | Được làm | Không được làm |
|---|---|---|
| **Route** (`api/routes/*`) | Khai báo path/query/body; validate input bằng Pydantic (schema, `Query(ge=, le=)`, `UUID` path param, validator chéo trường); gọi **một** method service; trả kết quả + status code | Truy vấn DB, `commit`, kiểm tra tồn tại, `try/except`, `HTTPException`, broadcast WS, rẽ nhánh nghiệp vụ |
| **Service** (`services/*`) | Toàn bộ nghiệp vụ: fetch, kiểm tra tồn tại, tạo/cập nhật/xoá, `commit` / `rollback`, bắt `IntegrityError`, raise lỗi trong `core/errors.py`, broadcast `camera_changed` sau khi commit thành công | Dựng `HTTPException(...)` trực tiếp với status code rải rác; chỉ dùng các class trong `core/errors.py` |
| **Errors** (`core/errors.py`) | Các lỗi kế thừa `fastapi.HTTPException`: `NotFoundError` → 404, `ConflictError` → 409, `DomainValidationError` → 422. FastAPI tự trả `{"detail": "..."}` bằng handler mặc định của `HTTPException`, không cần handler riêng | |

- Lỗi từ service đi thẳng qua handler mặc định của FastAPI, nên route không cần `try/except` và không tự raise `HTTPException`.
- Validate chéo trường (vd không truyền cả `camera_id` lẫn `path`) đặt trong Pydantic model của query; vẫn thuộc tầng validate.

## 4. Chuỗi DI: session → service → route

```python
async def get_session() -> AsyncIterator[AsyncSession]:
    async with SessionLocal() as session:
        yield session

def get_camera_service(
    session: Annotated[AsyncSession, Depends(get_session)],
    hub: Annotated[Hub, Depends(get_hub)],
    status: Annotated[StatusRegistry, Depends(get_status_registry)],
) -> CameraService:
    return CameraService(session, hub, status)

@router.post("", status_code=201, response_model=CameraRead)
async def create_camera(body: CameraCreate, svc: Annotated[CameraService, Depends(get_camera_service)]):
    return await svc.create(body)
```

- Constructor cố định mà `api/deps.py` gọi: `CameraService(session, hub, status)`, `CameraLogService(session, hub)`, `MetricsCollector(settings, hub)` (có `start()/stop()/latest()`, lifespan gọi).
- `api/deps.py` cung cấp: `get_session`, `get_hub`, `get_status_registry`, `get_metrics_collector`, `get_health_service`, `get_camera_service`, `get_camera_log_service`. `Hub`, `StatusRegistry`, `MetricsCollector` là singleton tạo trong lifespan, lưu ở `app.state`.
- Router `camera_logs` (`/api/cameras/logs`) được include **trước** router `cameras` để không bị `/api/cameras/{camera_id}` bắt nhầm.

## 5. Cấu trúc thư mục

Phân tầng theo loại (`api/routes`, `schemas`, `services`, `models`), mỗi tầng một file cho mỗi tính năng (cameras / camera_logs / metrics).

```
backend/
  pyproject.toml            # fastapi, uvicorn[standard], sqlalchemy[asyncio], asyncpg, alembic,
                            # pydantic-settings, psutil, uuid-utils, nvidia-ml-py
                            # dev: pytest, pytest-asyncio, httpx, ruff
  .env.example              # DATABASE_URL, TEST_DATABASE_URL, METRICS_INTERVAL_S, CORS_ORIGINS, DB_POOL_SIZE, LOG_LEVEL
  .gitignore                # .env, .venv, __pycache__
  alembic.ini
  alembic/env.py            # async env (run_sync), URL lấy từ Settings
  alembic/versions/0001_init_cameras_camera_logs.py
  app/
    main.py                 # create_app(), lifespan (engine, Hub, MetricsCollector), include mọi router
    core/config.py          # Settings(BaseSettings, env_file=".env"), get_settings() có cache
    core/errors.py          # NotFoundError, ConflictError, DomainValidationError (kế thừa HTTPException)
    core/enums.py           # Resolution, ChannelState (StrEnum)
    core/ids.py             # new_id() = uuid7
    db/base.py              # DeclarativeBase + naming convention + TimestampMixin
    db/session.py           # engine, async_sessionmaker(expire_on_commit=False), get_session()
    api/deps.py             # DI providers
    api/ws.py               # WS /ws: snapshot, error cho watch/unwatch/set_fps/signal
    api/routes/health.py
    api/routes/cameras.py   api/routes/camera_logs.py   api/routes/metrics.py
    models/camera.py        models/camera_log.py
    schemas/camera.py       schemas/camera_log.py       schemas/metrics.py
    services/cameras.py     services/status.py          services/camera_logs.py
    metrics/collector.py    metrics/gpu.py
    realtime/hub.py         # connect/disconnect/broadcast, register_snapshot_provider(key, fn)
  tests/
    conftest.py             # DB test riêng, alembic upgrade, mỗi test 1 transaction
                            # (join_transaction_mode="create_savepoint") rồi rollback,
                            # override get_session, fixture client / ws
    test_health.py, test_config.py, test_models.py, test_ws.py
    test_cameras.py    test_camera_logs.py    test_metrics.py
```

## 6. Schema DB

**`cameras`**

| Cột | Kiểu | Ghi chú |
|---|---|---|
| id | UUID PK | UUIDv7 |
| name | varchar(100) | not null |
| path | varchar(64) | not null, **unique** |
| rtsp_url | varchar(1024) | not null, scheme `rtsp://` / `rtsps://`, server only (no path/query/fragment), stored without a trailing `/`; `source_url` = `rtsp_url/path` is derived (migration 0002) |
| fps | smallint | 1..60, CHECK |
| resolution | varchar(16) | giá trị enum `Resolution`, CHECK `IN ('426x240','640x360','854x480','1280x720','1920x1080')`, default `1280x720` |
| enabled | boolean | default true |
| created_at / updated_at | timestamptz | `server_default=now()`, `onupdate` |

`name` và `enabled` giữ lại vì FE contract đang dùng.

**`camera_logs`**

| Cột | Kiểu | Ghi chú |
|---|---|---|
| id | UUID PK | UUIDv7 |
| camera_id | UUID FK → cameras.id | not null, `ON DELETE CASCADE` |
| state | varchar(16) | trạng thái camera tại thời điểm log; CHECK trong `CONNECTING, CONNECTED, RECONNECTING, RESTARTING, DISCONNECTED, DISABLED` |
| raw_log | text null | nội dung log gốc; **null** khi log mức `success` hoặc `info` |
| created_at | timestamptz | thời điểm log phát sinh (`ts` trong log, thiếu thì `now()` phía server) |

- Index: `(camera_id, created_at DESC)`.

## 7. Luồng ghi camera log

- Phần stream (sau này: supervisor trong main process) gọi thẳng `CameraLogService.record(log: CameraLogIn)`, **không qua HTTP**.
- `CameraLogIn` (log có cấu trúc):

| Trường | Kiểu |
|---|---|
| camera_id | UUID |
| state | `ChannelState` |
| level | `success \| info \| warning \| error` |
| message | `str \| None` |
| ts | `datetime \| None` |

- Service chuẩn hoá:
  - `raw_log = None` nếu `level ∈ {success, info}`; ngược lại `raw_log = message`.
  - `created_at = ts or now()`.
  - Insert, commit, rồi broadcast WS `camera_log`.
- Không có endpoint ghi log trong đợt này (chỉ đọc).

## 8. API

| Method & path | Mô tả |
|---|---|
| `GET /api/health` | Ping DB (`SELECT 1`) |
| `GET /api/cameras?enabled=` | List, trả `Camera[]` |
| `GET /api/cameras/{id}` | 404 nếu không có |
| `POST /api/cameras` | 201; 409 nếu trùng `path`; 422 nếu `resolution` ngoài enum |
| `PATCH /api/cameras/{id}` | Partial update (`exclude_unset`); 409 nếu trùng `path` |
| `DELETE /api/cameras/{id}` | 204, cascade log |
| `GET /api/cameras/{id}/status` | `CameraStatus` từ `StatusRegistry` (tạm: `DISABLED` nếu disabled, ngược lại `DISCONNECTED`) |
| `GET /api/cameras/logs?camera_id=&path=&limit=&offset=` | Xem bên dưới |
| `GET /api/metrics` | `SystemMetrics` bản cache mới nhất |
| `WS /ws` | Xem mục 9 |

**`GET /api/cameras/logs`:**

- Sắp xếp newest first: `created_at DESC, id DESC`.
- `limit` 1..500, mặc định 50; `offset` ≥ 0, mặc định 0 (offset paging).
- Lọc theo `camera_id` **hoặc** `path` (join `cameras`); truyền cả hai → 422.
- Trả `CameraLogPage {items, total, limit, offset}`; mỗi item `{id, camera_id, state, raw_log, created_at}`.

`POST /api/cameras/{id}/restart` để lại cho phần stream.

## 9. WebSocket `/ws`

| Message server → client | Khi nào |
|---|---|
| `snapshot` | Khi client connect |
| `metrics` | Mỗi 1 s |
| `camera_changed {action}` | Sau mỗi create/update/delete camera (sau commit thành công) |
| `camera_log` | Sau mỗi log được ghi |
| `session` | Right after `snapshot`: the id of this connection's WebRTC session |
| `signal` / `track_state` / `session_state` | WebRTC signaling of the session; see the stream architecture doc, §5.1 |
| `error` | A client message that could not be handled (bad JSON, bad `signal`, or `watch` / `unwatch` / `set_fps`, which are now `POST` / `PATCH` / `DELETE /api/stream/{camera_id}`) |

- `Hub` (`realtime/hub.py`): connect/disconnect/broadcast, `register_snapshot_provider(key, fn)`.

## 10. Metrics CPU/RAM/GPU

- `MetricsCollector` là một asyncio task tạo trong lifespan, chạy mỗi `METRICS_INTERVAL_S` (mặc định 1 s, đọc từ `.env`), lưu bản mới nhất, broadcast qua hub. Dừng sạch khi shutdown (cancel + await).
- CPU: `psutil.cpu_percent(interval=None)` (không chặn, lần gọi đầu để mồi).
- RAM: `psutil.virtual_memory()` → `mem`, `mem_used_mb`, `mem_total_mb`.
- GPU: chọn provider **một lần lúc startup**, theo thứ tự:

| # | Provider | Nguồn | Giá trị |
|---|---|---|---|
| 1 | NVIDIA | `pynvml` (`nvidia-ml-py`) | util % + mem % |
| 2 | Intel | `/sys/class/drm/card1/gt/gt0/rc6_residency_ms` (đọc được không cần root; máy hiện tại: Iris Xe) | busy% = `100 × (1 − Δrc6_ms / Δwall_ms)` |
| 3 | AMD | `/sys/class/drm/card*/device/gpu_busy_percent` | busy % |
| 4 | Không có | | `gpu: null` (FE hiện N/A) |

- Gọi sync (pynvml, đọc sysfs) bọc trong `asyncio.to_thread` để không chặn event loop.
- `per_worker` để rỗng `{}` cho tới khi có worker.
- Route `/api/metrics` chỉ lấy collector qua DI và trả bản cache.

## 11. Quy tắc async

- Toàn bộ route `async def`; `AsyncSession` một phiên mỗi request qua `get_session()`, tiêm vào service, service tự commit.
- `expire_on_commit=False` để trả model sau commit không gây lazy-load (lazy-load trong async lỗi `MissingGreenlet`); không dùng relationship lazy, nếu cần thì `selectinload`.
- Engine: `pool_pre_ping=True`, pool size từ `.env` (`DB_POOL_SIZE`).
- Không gọi I/O sync trên event loop; việc sync nào cũng qua `asyncio.to_thread`.

## 12. Tiêu chí chấp nhận

| Hạng mục | Hành vi mong đợi |
|---|---|
| POST camera | Hợp lệ → 201, có `id` UUID; trùng `path` → 409; `fps=0`, `rtsp_url` sai scheme, `resolution=2560x1440` → 422 |
| GET / PATCH / DELETE camera | GET list, GET id, PATCH (partial) hoạt động; DELETE → 204, GET lại → 404 |
| Status | `GET /api/cameras/{id}/status` trả `DISABLED` nếu camera disabled, ngược lại `DISCONNECTED` |
| Camera log | `GET /api/cameras/logs?path=door&limit=10&offset=0` và `?camera_id=...` hoạt động; cả hai tham số → 422; `limit=501` → 422; `total` đúng khi đổi `offset`; log `info`/`success` có `raw_log: null`; `ts` truyền vào được lưu làm `created_at` |
| Metrics | `GET /api/metrics` có `cpu`, `mem` là số; `gpu` có số (Intel RC6) trên máy hiện tại; không GPU → `null` |
| WebSocket | Connect nhận `snapshot`, rồi `metrics` mỗi ~1 s; tạo camera → nhận `camera_changed`; ghi log → nhận `camera_log`; connect → nhận `session`; `watch` → nhận `error` |
| DB constraint | Trùng path, resolution ngoài enum, `fps=0`, state lạ đều bị DB từ chối; xoá camera cascade xoá log |
| Phân tầng | `grep -nE "commit\|execute\|select\(\|HTTPException\|try:" backend/app/api/routes` không ra kết quả |

## 13. Ngoài phạm vi

- GStreamer worker, supervisor, WebRTC signaling, endpoint restart (phần stream sẽ là nơi gọi `CameraLogService.record()`).
- Cập nhật FE (làm riêng):
  - `Camera` thêm `path`.
  - `CameraEvent` → `CameraLog {id: string, camera_id, state, raw_log, created_at}`.
  - `listEvents` → `listCameraLogs` gọi `/api/cameras/logs` với `offset` + `path`, nhận `CameraLogPage`.
  - WS `event` → `camera_log`.
  - `RESOLUTION_OPTIONS` khớp enum mới; `CameraForm` thêm ô `path`.
- Auth.
