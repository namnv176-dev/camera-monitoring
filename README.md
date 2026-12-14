# camera-monitoring

Multi-camera monitoring system: RTSP cameras are ingested and decoded with GStreamer, shown in a web grid over WebRTC with a live FPS control per tile, and managed through a REST API with per-channel status, auto-reconnect, incident logs and CPU/GPU/memory metrics.

**Start here:** [docs/report.md](docs/report.md) is the assessment report: system structure, core design decisions, measured results, and operations and scaling.

## Stack

| Part | Technology |
|---|---|
| Simulated cameras | MediaMTX 1.22 + ffmpeg, one looped RTSP path per file in `video/` |
| Backend | Python 3.12, FastAPI, asyncio; GStreamer 1.24 through PyGObject in the same process |
| Database | PostgreSQL 16, SQLAlchemy 2 (async), Alembic |
| Frontend | React, TypeScript, Vite |
| Deployment | Docker Compose (backend and MediaMTX use host networking) |

## Requirements

- Linux. The backend uses `network_mode: host` so WebRTC (ICE over UDP) needs no port mapping.
- Docker with Compose v2.
- `ffmpeg` and GNU `make` on the host (they publish the sample videos).
- Node.js and npm (frontend dev server).
- A Chromium-based browser. Mid-stream resolution changes are verified there only.
- The sample videos (H.264 `.mp4`) copied into `video/`. They are not in git (about 360 MB); each file becomes one simulated camera named after the file.
- Optional: `uv`, to run the backend on the host without the media layer.

## Run

```bash
# 1. Configuration
cp backend/.env.example backend/.env

# 2. Build the backend image (GStreamer, PyGObject, x264, libav, libnice)
make be-docker-build

# 3. Start Postgres and MediaMTX, then create the schema
docker compose up -d postgres mediamtx
make be-docker-migrate

# 4. Publish the sample videos as RTSP streams (one per file, looped)
make stream start door office chair lpr     # or: make stream start N=8, or all files
make stream status

# 5. Start the backend on 127.0.0.1:8000 (foreground, MEDIA_ENABLED=true)
make be-docker-up

# 6. In another terminal, start the frontend on http://localhost:5173
make fe-dev
```

Register cameras on the **Cameras** screen, or through the API. `rtsp_url` is the RTSP server only, and `path` is the stream name:

```bash
for p in door office chair lpr; do
  curl -s -X POST http://127.0.0.1:8000/api/cameras \
    -H 'Content-Type: application/json' \
    -d "{\"name\":\"$p\",\"path\":\"$p\",\"rtsp_url\":\"rtsp://127.0.0.1:8554\",\"fps\":15,\"resolution\":\"1280x720\"}"
done
```

Then open **Monitor** to see the grid. To try failure handling, stop a stream with `make stream stop door`: its tile goes to *Reconnecting*, then *Lost*, and comes back to *Connected* after `make stream start door`. Each change is listed on the **Events** screen.

Stop everything with `make down`. `make help` lists every target.

## Tests and measurements

All commands run inside the backend image. The media tests and the benchmark need the MediaMTX streams from step 4.

```bash
# Full test suite (includes tests/media)
make be-docker-test

# 600 s soak: 4 cameras, 2 sessions, 8 tracks (report §3.2)
docker compose --profile backend run --rm --no-deps -e MEDIA_ENABLED=false -e MEDIA_SOAK_S=600 \
  -e SOAK_PATHS=door,office,chair,lpr backend uv run --no-sync pytest -s tests/media/test_soak.py

# Encode-capacity benchmark (report §3.3)
docker compose --profile backend run --rm --no-deps -e MEDIA_ENABLED=false backend \
  uv run --no-sync python scripts/media/bench.py --paths door,office,chair,lpr \
  --tracks 4,8,16,32 --presets LOW,MEDIUM,HIGH --encoders x264 --duration 60 --csv bench.csv
```

For Intel VA-API hardware encoding, add `-f docker-compose.yml -f docker-compose.va.yml` before `--profile`; see [docker-compose.va.yml](docker-compose.va.yml).

## Repository layout

| Path | Content |
|---|---|
| [backend/app/api/](backend/app/api/) | REST routes and the WebSocket endpoint |
| [backend/app/services/](backend/app/services/) | Camera CRUD, camera logs, status registry, stream (tile) service |
| [backend/app/media/](backend/app/media/) | Media layer: `MediaService` (asyncio side), `GstBridge`, and the GStreamer engine in `gst/` |
| [backend/app/metrics/](backend/app/metrics/) | CPU, memory and GPU collectors |
| [backend/app/realtime/](backend/app/realtime/) | WebSocket hub and WebRTC signaling |
| [backend/tests/](backend/tests/) | API tests; `tests/media/` covers the engine, soak and RTSP behaviour |
| [backend/scripts/media/](backend/scripts/media/) | Benchmark, environment check and the GStreamer spikes behind the design |
| [frontend/src/](frontend/src/) | React SPA: grid, camera CRUD, events, metrics bar, WebRTC client |
| `video/` | Sample videos, one simulated camera per file (not committed) |

## Documentation

| Document | Content |
|---|---|
| [docs/report.md](docs/report.md) | Assessment report |
| [docs/architecture.md](docs/architecture.md) | Main design document: requirements, state machines, assumptions, trade-offs, limitations |
| [docs/gstreamer_multicamera_webrtc_architecture.md](docs/gstreamer_multicamera_webrtc_architecture.md) | Data plane in detail, spike results, full benchmark tables |
| [docs/gstreamer_control_plane_threading.md](docs/gstreamer_control_plane_threading.md) | asyncio ↔ GLib threading model |
| [docs/backend-fastapi-async-camera-crud-metrics-spec.md](docs/backend-fastapi-async-camera-crud-metrics-spec.md) | Backend layering, schema, REST and WS contracts |
| [frontend/API_WIRING.md](frontend/API_WIRING.md) | Frontend ↔ backend contract |
| [docs/tech-debt.md](docs/tech-debt.md) | Known security and functional debt |
