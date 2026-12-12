# Control Plane ↔ GStreamer Threading Design (asyncio + GLib MainLoop)

> **Version:** 1.0 — Architecture proposal  
> **Date:** 12/12/2026  
> **Scope:** How the FastAPI/asyncio main process drives the GStreamer data plane described in [gstreamer_multicamera_webrtc_architecture.md](gstreamer_multicamera_webrtc_architecture.md) without either side blocking the other.  
> **Topology:** One process, two loops on two threads: asyncio on the main thread, `GLib.MainLoop` on a dedicated thread.  
> **Status:** `GstBridge`, `MediaService` (op queue, event consumer, heartbeat watchdog) and lifespan wiring are implemented in [backend/app/media/](../backend/app/media/) and run in the Docker image (`make be-docker-up`). `MediaEngine` builds the real graph (SourceBin + Raw Tee, per-track TrackBin, one `webrtcbin` per session) and every rule in §3.2/§8 is enforced by tests in `backend/tests/media/` (GLib-thread spy, import-boundary and plain-data checks). Still open: `ws.py` and the camera service are not wired to `MediaService` (no browser reaches the engine yet). Soak and benchmark numbers are in the architecture doc §8–§9.

## 1. Problem

The backend main process runs FastAPI on asyncio (REST, the WebSocket hub, signaling, DB access). GStreamer needs a running GLib main loop for bus watches, GLib timeouts and the callbacks that drive graph mutation. Each of the two loops owns its thread and blocks inside `run()`, so they cannot share one thread without one of them starving.

Requirements:

- Neither loop may block the other, in normal operation or on error paths.
- The main process controls the pipeline through a small, awaitable API (subscribe, unsubscribe, reconfigure, signaling) and receives state changes as events.
- Graph mutations (stream doc §6.1–6.3) must not race with each other.

### 1.1 Threads in play

The design has to handle three kinds of threads, not two:

| Thread | Runs | May touch `Gst.*` objects |
|---|---|---|
| **asyncio thread** (main) | FastAPI, WS hub, signaling, DB, metrics | No; holds IDs and DTOs only |
| **GLib thread** (one, dedicated) | `GLib.MainLoop.run()`, bus watch, `timeout_add`, all graph mutation | Yes, exclusively |
| **GStreamer streaming threads** (many, created by GStreamer) | Data flow, pad probes, `pad-added`, `on-negotiation-needed`, `on-ice-candidate`, `GstPromise` reply callbacks | Only to read their own arguments; then post work and return |

The third kind is the one most designs overlook: many signals and callbacks fire on threads that belong to neither loop, so they can't do loop work directly.

```mermaid
flowchart LR
    subgraph AIO[asyncio thread]
        WS[WS handler / REST]
        MS[MediaService]
        EV[Event consumer]
        WS --> MS
    end
    subgraph GL[GLib thread]
        ML[GLib.MainLoop]
        ME[MediaEngine]
        BUS[Bus watch]
        HB[Heartbeat timeout]
        ML --> ME
        ML --> BUS
        ML --> HB
    end
    subgraph ST[GStreamer streaming threads]
        PR[Pad probes]
        WR[webrtcbin signals / promise callbacks]
        PA[pad-added]
    end
    MS ==>|bridge.call: GLib.idle_add + Future| ME
    ME -.->|Future result| MS
    ME ==>|post_event: call_soon_threadsafe| EV
    WR ==>|GLib.idle_add: hop to GLib thread| ME
    PA ==>|GLib.idle_add| ME
    PR -.->|O1 counters / timestamps| ME
    EV --> HUB[Hub / StatusRegistry]
```

## 2. Decision: the GLib thread exclusively owns the pipeline

All work that reads or changes the GStreamer graph runs on the GLib thread. This includes building and linking bins, requesting and releasing pads, `set_state`, emitting `create-offer` / `set-remote-description`, and updating `capsfilter` caps or encoder bitrate. The GLib thread works as an actor, and its main loop is the mailbox.

Why:

- **No locks around the graph.** A subscribe is a multi-step sequence: request pads, link, sync state, probe. Individual GStreamer calls are thread-safe, but a sequence of them is not atomic. Running every sequence on one thread serializes them for free.
- **Bus watches and GLib timeouts already run there**, so source state, watchdog checks and command handling share one consistent view of the graph.
- **The asyncio side never holds `Gst.*` objects.** It works with `source_id`, `session_id`, `subscription_id`, `config_revision` and plain DTOs. This removes a whole class of bugs where a coroutine touches a half-built bin. It also keeps the API transport-agnostic (§7).

## 3. Is "dispatch" the right approach?

**Yes, if the dispatch is two-way, carries results and never blocks either side.** A naive `GLib.idle_add(fn)` that fires and forgets is not enough.

### 3.1 Options considered

| Option | Verdict | Reason |
|---|---|---|
| **Two-way dispatch bridge**: asyncio → GLib via `GLib.idle_add` + `Future`; GLib/streaming → asyncio via `loop.call_soon_threadsafe` | **Chosen** | Each loop keeps its own thread. Commands are serialized on the GLib thread and results/errors come back as awaitables. Works unchanged with uvicorn/uvloop |
| One loop for both: asyncio on top of GLib (`gi.events.GLibEventLoopPolicy`, PyGObject ≥ 3.50) | Rejected | uvicorn creates and owns its event loop (often uvloop), so swapping the policy is fragile. On a single thread, a slow request handler stalls media control and vice versa |
| No MainLoop; poll the bus with `timed_pop` from an executor | Rejected | Loses GLib timeouts/watches, adds polling latency, and still leaves the streaming-thread callbacks unsolved |
| Call GStreamer directly from coroutines | Rejected | Multi-step graph mutations interleave with bus handlers and other coroutines, so they race; every bin would need ad-hoc locking |

### 3.2 Pitfalls of naive dispatch and the rules that fix them

| # | Pitfall | Rule |
|---|---|---|
| 1 | An `idle_add` callback that returns `None`/`True` is rescheduled forever, so a command runs repeatedly | Dispatch wrappers always return `GLib.SOURCE_REMOVE`; handlers never return booleans meant for GLib |
| 2 | Fire-and-forget loses results and exceptions (PyGObject prints them to stderr and continues) | Each command carries a `concurrent.futures.Future`; the asyncio side awaits `asyncio.wrap_future(f)` with a timeout. Signal handlers are wrapped in `try/except` that logs and posts an `error` event |
| 3 | Deadlock: the GLib thread waits on asyncio while asyncio waits on GLib | **Never block on the other loop.** No `future.result()` on the GLib thread, no `run_coroutine_threadsafe(...).result()`, no `get_state(Gst.CLOCK_TIME_NONE)`. Cross-thread communication is post-only in both directions |
| 4 | Streaming-thread callbacks doing real work: linking pads in `pad-added`, building SDP inside a promise callback | Streaming-thread callbacks only copy their arguments and post: `GLib.idle_add` to continue graph work, or `call_soon_threadsafe` for a pure event. Pad probes stay O(1) (update a timestamp or counter) because they run per buffer and hold the GIL |
| 5 | Command starvation: `idle_add` defaults to `PRIORITY_DEFAULT_IDLE`, below bus watches, so a chatty bus delays commands | Dispatch commands at `GLib.PRIORITY_DEFAULT` so they interleave fairly with bus messages |
| 6 | Flooding: UI resizes or a reconnect storm queue thousands of commands | Coalesce on the asyncio side (latest-wins per subscription, §4.4). Cap pending commands per worker and reject with a busy error when the cap is exceeded |
| 7 | Ordering across multi-step operations: negotiation spans several callbacks, so FIFO dispatch alone does not keep it consistent | `idle_add` at equal priority is FIFO for single commands. Multi-step flows are serialized per session by the asyncio-side state machine (stream doc §6.4): one in-flight operation per subscription, later ones queued or coalesced |
| 8 | Wrong main context: bus watches or sources attached to a context nobody iterates | The GLib thread runs the **default** `GLib.MainContext`, and nothing else in the process iterates it. `bus.add_signal_watch()` is called from inside the GLib thread |
| 9 | GIL contention: Python work on either thread delays the other | Keep GLib-thread handlers short: no JSON encoding, DB, logging bursts or sleeps. Do serialization and I/O on asyncio. The GLib loop releases the GIL while it waits for events |
| 10 | Calling `call_soon_threadsafe` after the asyncio loop has closed raises `RuntimeError` during shutdown | `post_event` checks a `closing` flag and suppresses that error; shutdown order is fixed (§5) |

## 4. Component design

```mermaid
flowchart TB
    subgraph AIO[asyncio thread]
        WS[api/ws.py: watch / unwatch / set_fps / signal]
        REST[REST: camera CRUD]
        MS[MediaService - async facade]
        OPS[Per-subscription op queue / state machine]
        EC[Event consumer task]
        STATS[Stats snapshot reader]
        HUB[Hub]
        SR[StatusRegistry]
        WS --> MS
        REST --> MS
        MS --> OPS
        EC --> HUB
        EC --> SR
        STATS --> HUB
    end
    subgraph BR[GstBridge]
        CALL[call fn, args, timeout]
        POST[post_event]
        CELL[Latest-value stats cells]
    end
    subgraph GL[GLib thread]
        ME[MediaEngine]
        SRC[SourceBins + bus]
        TRK[TrackBins]
        RTC[webrtcbin sessions]
        ME --> SRC
        ME --> TRK
        ME --> RTC
    end
    OPS --> CALL --> ME
    ME --> POST --> EC
    ME --> CELL --> STATS
```

### 4.1 `GstBridge`

`GstBridge` owns the GLib thread and is the **only** cross-thread channel.

- `start()` / `stop()`: thread and loop lifecycle (§5).
- `async call(fn, *args, timeout) -> result` (asyncio → GLib): schedules `fn(*args)` on the GLib thread and returns its result, or raises its exception. On timeout the caller gets `TimeoutError`. If the command has not started yet, it is cancelled. If it has started, it finishes and its result is discarded, so commands must be idempotent or roll back on their own.
- `post_event(event)` (GLib or streaming thread → asyncio): enqueues a lifecycle event (`source_state`, `track_state`, `sdp_offer`, `ice_candidate`, `error`). Lifecycle events are never dropped. Their rate is bounded by the number of entities, not by frames.
- `publish_stats(key, value)`: overwrites a latest-value cell (fps, bitrate, last frame time per source and track). The asyncio side reads the cells on its own cadence (e.g. the existing 1 s metrics tick). High-frequency data therefore never queues up and cannot crowd out lifecycle events.
- `glib_thread_id` + `assert_glib_thread()`: debug guard called at the top of every `MediaEngine` method.

### 4.2 `MediaEngine` (GLib thread only)

`MediaEngine` holds the pipeline, the SourceBins (stream doc §4.1), the TrackBins (§4.2), the webrtcbin sessions (§5) and the encode budget accounting (§4.4). Its methods are plain synchronous functions that `bridge.call` runs, for example `build_track(...)`, `remove_track(...)`, `apply_track_config(...)`, `set_remote_description(...)`, `add_ice_candidate(...)`, `teardown()`. It is the only module allowed to import `Gst`.

Callbacks it registers follow rule 4:

- `pad-added` (rtspsrc) → `GLib.idle_add(self._link_source_pad, source_id, pad)`.
- `on-negotiation-needed` → `GLib.idle_add(self._create_offer, session_id)`.
- `Gst.Promise` reply (offer created) → `GLib.idle_add(self._on_offer_created, session_id, offer)` → `set-local-description` on the GLib thread → `bridge.post_event(sdp_offer)`.
- `on-ice-candidate` → `bridge.post_event(ice_candidate)` directly, because it carries data only and needs no graph work.
- Pad probes → update `last_frame_ts`/counters. A GLib `timeout_add(1000)` on the GLib thread turns these into `source_state` transitions ("no frame within T" → RECONNECTING) and stats cells.

### 4.3 `MediaService` (asyncio facade)

`MediaService` is the API the rest of the backend uses. It maps the message types already reserved in [backend/app/api/ws.py](../backend/app/api/ws.py):

| WS message | `MediaService` method | GLib-side command |
|---|---|---|
| `watch` | `subscribe(session_id, source_id, track_config)` | budget reserve + `build_track` |
| `unwatch` | `unsubscribe(subscription_id)` | `remove_track` |
| `set_fps` (generalized to a track config) | `set_track_config(subscription_id, config)` | `apply_track_config` |
| `signal` (answer / ICE) | `apply_answer(...)` / `add_ice(...)` | `set_remote_description` / `add_ice_candidate` |

It also runs the **event consumer task**, which reads lifecycle events and forwards them. `source_state` goes to `StatusRegistry.set()` ([backend/app/services/status.py](../backend/app/services/status.py)) and to `Hub.broadcast`. `sdp_offer`/`ice_candidate` go to `Hub.send` for the owning session. Camera log rows go to the DB, which is only ever written from asyncio.

### 4.4 Serialization and coalescing on the asyncio side

Each subscription has at most one in-flight GLib command. While one is in flight:

- A new `set_track_config` **replaces** the pending config (latest-wins). When the in-flight command completes, only the latest pending config is dispatched. This implements the debounce rule from stream doc §6.3 without adding entries to the GLib queue.
- An `unsubscribe` cancels any pending (not yet dispatched) reconfiguration and runs after the in-flight command.
- `config_revision` / `negotiation_revision` are assigned here, so stale results arriving late are recognized and ignored.

### 4.5 Sequence: subscribe

```mermaid
sequenceDiagram
    participant C as Browser
    participant A as asyncio: WS + MediaService
    participant B as GstBridge
    participant G as GLib thread: MediaEngine
    participant W as webrtcbin streaming thread
    C->>A: watch(source_id, track_config)
    A->>B: await call(build_track, ...)
    B->>G: idle_add(PRIORITY_DEFAULT)
    G->>G: reserve budget, build TrackBin, link, sync state
    G-->>B: Future.set_result(subscription_id)
    B-->>A: subscription_id
    W->>G: on-negotiation-needed → idle_add(create_offer)
    G->>W: emit create-offer (Gst.Promise)
    W->>G: promise reply → idle_add(on_offer_created)
    G->>G: set-local-description, read MID mapping
    G->>B: post_event(sdp_offer, mapping, revision)
    B->>A: call_soon_threadsafe → event queue
    A->>C: SDP offer + MID mapping
    C->>A: signal(answer)
    A->>B: await call(set_remote_description, ...)
    W-->>B: on-ice-candidate → post_event
    B-->>A: ICE candidates → Browser
```

### 4.6 Sequence: rapid FPS changes (coalescing)

```mermaid
sequenceDiagram
    participant C as Browser
    participant A as asyncio: MediaService
    participant G as GLib thread
    C->>A: set_fps 10 (rev 1)
    A->>G: call(apply_track_config, rev 1)
    C->>A: set_fps 15 (rev 2)
    A->>A: pending = rev 2
    C->>A: set_fps 25 (rev 3)
    A->>A: pending = rev 3 (rev 2 dropped)
    G-->>A: rev 1 applied
    A->>G: call(apply_track_config, rev 3)
    G-->>A: rev 3 applied
    A->>C: track_state ACTIVE, effective config rev 3
```

### 4.7 Sequence: source failure

```mermaid
sequenceDiagram
    participant S as rtspsrc / decoder
    participant G as GLib thread
    participant A as asyncio: event consumer
    participant H as Hub / StatusRegistry / DB
    S->>G: bus ERROR or no frame within T (watchdog timeout)
    G->>G: source state → RECONNECTING, schedule backoff timeout
    G->>A: post_event(source_state RECONNECTING)
    A->>H: StatusRegistry.set, Hub.broadcast, camera_logs row
    G->>G: backoff fires: rebuild SourceBin
    G->>A: post_event(source_state ONLINE)
    A->>H: update status and uptime
```

Reconnect backoff runs on GLib timeouts, not on asyncio. This keeps recovery inside the thread that owns the graph and means it does not depend on the control plane being responsive.

### 4.8 Bridge sketch

Illustrative only. It shows the mechanics the rules above require, not production code.

```python
import asyncio
import concurrent.futures
import threading
import time

from gi.repository import GLib


class GstBridge:
    def __init__(self, aio_loop: asyncio.AbstractEventLoop) -> None:
        self._aio_loop = aio_loop
        # Default context on purpose: nothing else in the process iterates it, and
        # bus.add_signal_watch() / GLib.idle_add() attach to it without extra plumbing.
        self._glib_loop = GLib.MainLoop()
        self._thread = threading.Thread(target=self._run, name="glib-main", daemon=True)
        self.events: asyncio.Queue = asyncio.Queue()  # lifecycle only; stats use cells
        self.last_tick = 0.0
        self._accepting = False
        self._closing = False

    def start(self) -> None:
        self._accepting = True
        self._thread.start()

    def _run(self) -> None:
        self.glib_thread_id = threading.get_ident()
        # Heartbeat measures loop responsiveness, not stream health: a stuck GStreamer call
        # on this thread stops the ticks, which is what the asyncio watchdog needs to see.
        GLib.timeout_add(500, self._tick)
        self._glib_loop.run()

    def _tick(self) -> bool:
        self.last_tick = time.monotonic()
        return GLib.SOURCE_CONTINUE

    async def call(self, fn, *args, timeout: float = 5.0):
        if not self._accepting:
            raise RuntimeError("media engine is not accepting commands")
        cf: concurrent.futures.Future = concurrent.futures.Future()

        def invoke() -> bool:
            # False means the asyncio side already timed out and cancelled: skip the work.
            if cf.set_running_or_notify_cancel():
                try:
                    cf.set_result(fn(*args))
                except BaseException as exc:  # surface every failure to the awaiting caller
                    cf.set_exception(exc)
            return GLib.SOURCE_REMOVE  # returning True/None would re-run the command forever

        # PRIORITY_DEFAULT (not the idle default) so commands are not starved by bus traffic.
        GLib.idle_add(invoke, priority=GLib.PRIORITY_DEFAULT)
        # wait_for cancels the wrapped future on timeout; that cancels cf if still queued.
        return await asyncio.wait_for(asyncio.wrap_future(cf), timeout)

    def post_event(self, event) -> None:
        """Callable from the GLib thread or any streaming thread; never blocks."""
        if self._closing:
            return
        try:
            self._aio_loop.call_soon_threadsafe(self.events.put_nowait, event)
        except RuntimeError:  # asyncio loop already closed during shutdown
            pass
```

## 5. Lifecycle integration

Startup, inside the FastAPI `lifespan` in [backend/app/main.py](../backend/app/main.py), after `Hub` and `StatusRegistry` are created:

1. `Gst.init(None)` once, on the main thread, before any GStreamer use.
2. `bridge = GstBridge(asyncio.get_running_loop()); bridge.start()`.
3. `await bridge.call(engine.start)`: create the pipeline, attach the bus watch from the GLib thread, set PLAYING.
4. Start the event consumer task and the heartbeat watchdog task, then `await bridge.call(engine.add_source, ...)` for each enabled camera from the DB.
5. Store `media_service` on `app.state`, as the code already does for `hub` and `status_registry`.

Shutdown, in the `finally` block before `hub.close_all()`:

1. Stop accepting commands and cancel pending coalesced operations.
2. `await bridge.call(engine.teardown, timeout=T)`: set sources and sessions to NULL, release pads.
3. `GLib.idle_add(glib_loop.quit)`, then `await asyncio.to_thread(thread.join, T)` so the join does not block the asyncio loop.
4. Set `closing`. If the thread is still alive, log it loudly. The thread is a daemon so the process can still exit; a hung teardown is reported, not waited on forever.

## 6. Liveness and failure handling

| Failure | Detection | Response |
|---|---|---|
| GLib thread stuck (a GStreamer call blocks, a handler loops) | asyncio watchdog: `now - bridge.last_tick > T` | Mark the media engine `STALLED`, reject new commands with an explicit error, broadcast a degraded state, expose it in health. Recovery is a process restart (see below) |
| Single command slow or failing | `call()` timeout or exception | Error to that client only; the subscription state machine rolls back (stream doc §6.4) |
| Source stalled (no frames) | Pad probe timestamps checked by a GLib `timeout_add` | Reconnect with backoff on the GLib thread; `source_state` events to asyncio (§4.7) |
| Handler exception in a signal callback | `try/except` wrapper | Log + `error` event; the loop keeps running |
| asyncio loop overloaded | Lifecycle queue size metric | Alert; stats are unaffected because they are latest-value cells |

**Limitation:** in a single process, a GStreamer call that hangs inside native code, such as `set_state(NULL)` on a stuck hardware decoder, cannot be interrupted or killed. The heartbeat detects it and the control plane stays responsive, so REST, status and the WebSocket keep working. The only reliable recovery is to restart the process, from a container restart policy or a supervisor. If this becomes frequent, move `MediaEngine` into worker processes, as [architecture.md](architecture.md) §6.2 describes.

## 7. Forward compatibility: moving the engine out of process

`MediaService` talks to the engine only through `call(op, args) → result` and a stream of events whose payloads contain IDs and plain data. That contract is transport-agnostic. Replacing `GstBridge` with an IPC bridge to a worker process (pipe/socket + JSON) keeps `MediaService`, the WS protocol and the frontend unchanged. Inside the worker, the same bridge pattern connects the IPC reader to the worker's GLib loop. The rules in §3.2 are what make that move cheap: no `Gst.*` objects cross the boundary, and nothing waits synchronously across it.

## 8. Rules checklist

**Do**

- Mutate the graph only on the GLib thread (`assert_glib_thread()` in every `MediaEngine` method).
- Dispatch asyncio → GLib with `bridge.call(...)` and a timeout; dispatch GLib/streaming → asyncio with `post_event` or stats cells.
- Return `GLib.SOURCE_REMOVE` from one-shot sources; dispatch commands at `PRIORITY_DEFAULT`.
- In streaming-thread callbacks, copy the arguments, post, and return.
- Serialize and coalesce per subscription on the asyncio side; tag work with revisions.
- Attach the bus watch from the GLib thread; drive watchdogs and reconnect backoff with GLib timeouts.

**Don't**

- Hold or call `Gst.*` objects from coroutines.
- Block on the other loop: no `.result()` across threads, no `run_coroutine_threadsafe(...).result()`, no `get_state(CLOCK_TIME_NONE)`.
- Do I/O, DB writes, JSON encoding or sleeps on the GLib thread.
- Put per-frame data on the lifecycle event queue.
- Assume a timed-out command did not run; make commands idempotent or self-rolling-back.
