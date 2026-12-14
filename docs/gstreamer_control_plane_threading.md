# Control Plane ↔ GStreamer Threading (asyncio + GLib MainLoop)

> **Date:** 2026-12-12.
> **Scope:** how the FastAPI/asyncio process drives the GStreamer data plane ([gstreamer_multicamera_webrtc_architecture.md](gstreamer_multicamera_webrtc_architecture.md), the **stream doc**) without either side blocking the other. One process, two loops on two threads.
> **Status:** implemented in [backend/app/media/](../backend/app/media/) (`bridge.py`, `service.py`, `engine.py`) and wired into the FastAPI lifespan, REST and `/ws`. The rules in §3 are enforced by tests in `backend/tests/media/`: a GLib-thread spy, an import-boundary test (only the engine imports `Gst`), and plain-data checks on everything that crosses the bridge.

## 1. Problem

FastAPI runs on asyncio. GStreamer needs a running `GLib.MainLoop` for bus watches, timeouts and graph callbacks. Both loops block inside `run()`, so they need separate threads, and neither may block the other, in normal operation or on error paths. Multi-step graph mutations must not race.

There are three kinds of threads, not two:

| Thread | Runs | May touch `Gst.*` |
|---|---|---|
| **asyncio** (main) | FastAPI, WS hub, signaling, DB, metrics | No; IDs and plain DTOs only |
| **GLib** (one, dedicated) | `MainLoop.run()`, bus watch, timeouts, all graph mutation | Yes, exclusively |
| **GStreamer streaming threads** (many) | Data flow, pad probes, `pad-added`, `webrtcbin` signals, promise callbacks | Only to read their own arguments, then post and return |

The third kind is easy to overlook: many callbacks fire on threads that belong to neither loop.

```mermaid
flowchart LR
    subgraph AIO[asyncio thread]
        MS[MediaService<br/>op queues, revisions]
        EC[Event consumer]
        ST[Stats reader 1 s]
        WD[Heartbeat watchdog]
    end
    subgraph GL[GLib thread]
        ME[MediaEngine]
        TK[Heartbeat 500 ms,<br/>source watchdog 1 s]
    end
    subgraph SX[Streaming threads]
        PR[Pad probes]
        WR[webrtcbin signals,<br/>promise callbacks, pad-added]
    end
    MS ==>|"bridge.call: idle_add + Future"| ME
    ME ==>|"post_event: call_soon_threadsafe"| EC
    ME -->|latest-value stats cells| ST
    WR ==>|idle_add| ME
    PR -.->|O 1 counters, timestamps| ME
    TK -.->|last_tick| WD
```

## 2. Decision: the GLib thread exclusively owns the pipeline

Every read or change of the graph runs on the GLib thread: building and linking bins, requesting pads, `set_state`, `create-offer`, `set-remote-description`, caps and bitrate changes. The GLib thread is an actor and its main loop is the mailbox.

- **No locks around the graph.** Single GStreamer calls are thread-safe, but a subscribe (request pads, link, sync state, probe) is not atomic. One thread serializes such sequences for free.
- **Bus watches and timeouts already run there**, so source state, watchdog and commands share one consistent view.
- **asyncio never holds `Gst.*` objects**, only IDs and DTOs. This rules out coroutines touching half-built bins and keeps the API transport-agnostic (§6).

Options rejected: running asyncio on top of GLib (uvicorn owns its loop, often uvloop, and one thread would let a slow handler stall media control); polling the bus from an executor (loses GLib timeouts, still leaves streaming-thread callbacks unsolved); calling GStreamer directly from coroutines (multi-step mutations race with bus handlers).

## 3. Dispatch rules

Dispatch must be two-way, carry results, and never block either side.

| # | Pitfall | Rule |
|---|---|---|
| 1 | An `idle_add` callback returning `True`/`None` reruns forever | Dispatch wrappers always return `GLib.SOURCE_REMOVE` |
| 2 | Fire-and-forget loses results and exceptions | Each command carries a `concurrent.futures.Future`; asyncio awaits it with a timeout. Signal handlers are wrapped and post an `error` event |
| 3 | Deadlock: each loop waits on the other | **Never block on the other loop**: no `.result()` across threads, no `run_coroutine_threadsafe(...).result()`, no `get_state(CLOCK_TIME_NONE)` |
| 4 | Real work in streaming-thread callbacks (linking in `pad-added`, SDP in a promise callback) | Copy the arguments and post: `idle_add` for graph work, `call_soon_threadsafe` for events. Probes stay O(1) |
| 5 | Commands starved by bus traffic (`idle_add` defaults to idle priority) | Dispatch at `GLib.PRIORITY_DEFAULT` |
| 6 | Flooding from UI resizes or reconnect storms | Coalesce per subscription (latest wins, §4.3); at most 256 pending commands, beyond that reject as busy |
| 7 | Multi-step flows (negotiation) span several callbacks | One in-flight operation per subscription, serialized on the asyncio side; revisions mark stale results |
| 8 | Bus watch attached to a context nobody iterates | The GLib thread runs the default `MainContext`; the bus watch is attached from that thread |
| 9 | GIL contention | No JSON, DB, logging bursts or sleeps on the GLib thread; all I/O on asyncio |
| 10 | `call_soon_threadsafe` after the asyncio loop closed | `post_event` checks a closing flag and suppresses the error |
| 11 | A timed-out command may still run | Timeout is not cancellation once started: commands are idempotent or roll back on their own |

## 4. Components

### 4.1 `GstBridge`: the only cross-thread channel

- `async call(fn, *args, timeout=5.0)`: schedules `fn` on the GLib thread via `idle_add(PRIORITY_DEFAULT)` and returns its result or raises its exception. A command not yet started when the timeout fires is cancelled.
- `post_event(event)`: from the GLib or a streaming thread to the asyncio event queue. Lifecycle events (source/track/session state, offers, ICE, errors) are never dropped; their rate is bounded by entity count, not frames.
- `publish_stats(key, value)`: overwrites a latest-value cell (FPS, bitrate, last frame time). asyncio reads the cells on its 1 s tick, so high-rate data never queues and cannot crowd out lifecycle events.
- `assert_glib_thread()`: guard at the top of every engine method.

### 4.2 `MediaEngine` (GLib thread only)

Holds the pipeline, SourceBins, TrackBins, sessions and the budget. Its methods are synchronous functions run by `bridge.call`: `add_source`, `update_source`, `remove_source`, `build_track`, `remove_track`, `apply_track_config`, `set_remote_description`, `add_ice_candidate`, `close_session`, `teardown`. It is the only module that imports `Gst`. Its callbacks follow rule 4: `pad-added`, `on-negotiation-needed` and promise replies hop to the GLib thread with `idle_add`; `on-ice-candidate` posts its event directly; probes update timestamps and counters, which a 1 s GLib timeout turns into source state changes and stats cells.

### 4.3 `MediaService` (asyncio facade)

The API the rest of the backend uses:

| Caller | `MediaService` | Engine command |
|---|---|---|
| `POST /api/stream/{camera_id}` | `open_track` / `subscribe` | budget reserve + `build_track` |
| `DELETE /api/stream/{camera_id}` | `unsubscribe` | `remove_track` |
| `PATCH /api/stream/{camera_id}` | `set_track_config` | `apply_track_config` |
| WS `signal` (answer / ICE) | `apply_answer` / `add_ice` | `set_remote_description` / `add_ice_candidate` |
| WS close | `close_session` | `close_session` |
| Camera create / update / delete | `add_source` / `update_source` / `remove_source` | same |

Per subscription, at most one engine command is in flight. Meanwhile a new `set_track_config` **replaces** the pending one (latest wins: 20 rapid calls → 1 apply), and an `unsubscribe` cancels pending reconfigurations and runs after the in-flight command. `config_revision` and `negotiation_revision` are assigned here.

The **event consumer** task turns lifecycle events into `StatusRegistry` updates, `Hub` broadcasts, `camera_logs` rows (the DB is written only from asyncio) and per-session signaling messages.

### 4.4 Reconnect stays on the GLib side

A bus error or "no frame for 5 s" moves the source to RECONNECTING and schedules the backoff as a GLib timeout; the rebuild also runs there. Only the state events go to asyncio. Recovery therefore does not depend on the control plane being responsive.

## 5. Lifecycle and liveness

**Startup** (FastAPI lifespan, after `Hub` and `StatusRegistry`): `Gst.init` on the main thread → start the bridge thread → `call(engine.start)` (pipeline, bus watch, PLAYING) → start the event consumer and heartbeat watchdog → `add_source` for each enabled camera in the DB → store `media_service` on `app.state`.

**Shutdown:** stop accepting commands and drop pending ones → `call(engine.teardown)` with a timeout → quit the loop and join the thread via `asyncio.to_thread` with a timeout → set the closing flag. A hung teardown is logged, not waited on; the thread is a daemon, so the process can still exit.

| Failure | Detection | Response |
|---|---|---|
| GLib thread stuck | Heartbeat (500 ms) older than 3 s | Engine `STALLED`: media commands rejected with an explicit error, `media_state` broadcast; REST, status and WS keep working |
| One command slow or failing | `call()` timeout or exception | Error to that client only; the track rolls back |
| Source stalled | Probe timestamps checked by a GLib timeout | Reconnect with backoff on the GLib thread |
| Exception in a signal handler | Wrapper | Logged, `error` event; the loop keeps running |

**Limitation:** a GStreamer call hung in native code (e.g. `set_state(NULL)` on a stuck decoder) cannot be interrupted in-process. The heartbeat detects it, but only a process restart recovers it. If this becomes frequent, move the engine into worker processes (§6).

## 6. Moving the engine out of process

`MediaService` reaches the engine only through `call(op, args) → result` and a stream of plain-data events. Replacing `GstBridge` with an IPC bridge to worker processes (pipe or socket + JSON), each running the same engine for a subset of cameras, keeps `MediaService`, the REST/WS contract and the frontend unchanged. The rules in §3 make that move cheap: no `Gst.*` object crosses the boundary, and nothing waits synchronously across it.
