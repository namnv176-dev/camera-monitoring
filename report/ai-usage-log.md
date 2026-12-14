# AI Usage Log

This log summarizes decisions and consequential exchanges from the project's Claude Code and Codex sessions, 2026-12-10 to 2026-12-14. Candidate exchanges are paraphrased from Vietnamese.

## 1. Tools and models

| Tool | Version | Model | Used for |
|---|---|---|---|
| Claude Code, VS Code extension | 2.1.339–2.1.346 | Claude Opus 5.5 (`claude-opus-5-5`) | Design review, planning, media engine implementation, debugging, benchmarks and documentation |
| Claude Code, VS Code extension | 2.1.339–2.1.346 | Claude Sonnet 5.5 (`claude-sonnet-5-5`) | Scoped backend and frontend implementation |
| Codex CLI, run by Claude Code in read-only mode | 0.174.0 | `gpt-6.2-sol`, high reasoning effort | Backend security review |
| Codex, VS Code extension | 0.176.0-alpha.10, 0.177.4 | `gpt-6.2-sol`, high reasoning effort | Second opinions on streaming issues, signaling design and submission requirements |

The candidate specified Vietnamese for discussion and English for code, docs and commits. Comments explain decisions and trade-offs. [CLAUDE.md](../CLAUDE.md)

## 2. How AI was used

The candidate wrote the initial design and set the implementation scope. Opus turned the design into tasks with measurable acceptance criteria and built the foundation. Sonnet handled scoped tasks, and Codex provided an independent review. The candidate reviewed changes to the architecture, integration and submission before accepting them.

## 3. Main conversations

### 3.1 Camera ingest and per-tile output (2026-12-10, Opus, session `ede59606`)

- **Candidate** brought a [draft design](../design-system-idea.txt) with on-demand GStreamer workers and asked for an architecture review.
- **AI** proposed keeping ingest active for every enabled camera so health and reconnects could be tracked without viewers. It proposed routing signaling through the backend and splitting output at a `tee`. Transcoding would support independent FPS and reduce bandwidth per tile.
- **Decision** The candidate accepted always-on ingest and per-viewer transcoding and asked AI to document the architecture with Mermaid diagrams.

### 3.2 Deployment scope (2026-12-10, Opus, session `58a5697d`)

- **Candidate** compared centralizing signaling in the backend with serving it from individual stream workers.
- **AI** identified the changes needed to move beyond one host, including stream placement and shared state. Both signaling layouts would send media directly from the streamer to the browser.
- **Decision** The candidate scoped the assessment to one host, documented a path to 80+ channels and moved from SQLite to PostgreSQL in the next session.

### 3.3 Backend plan and independent review (2026-12-11, Opus + Sonnet + Codex, session `65feb54c`)

- **Candidate** set the route and service boundaries. Routes validate requests, inject the DB session and delegate. Services own business logic and commits. The plan also adopted `.env` configuration, standard resolution choices up to 1920×1080, and structured camera logs for state transitions, with camera ID or path filters and offset pagination.
- **AI** implemented the revised plan and ran the backend suite, which passed 75 tests. Codex performed a read-only security review.

### 3.4 Multi-track WebRTC and GLib threading (2026-12-11, Opus, sessions `4696996a`, `a768cdaa`)

- **Candidate** chose one `webrtcbin` per browser tab, dynamic subscriptions and a dedicated encoder per track so each tile could control its own FPS and resolution. The candidate also proposed running the GLib main loop on a dedicated thread with asynchronous dispatch to and from asyncio.
- **AI** specified `GLib.idle_add` with a future for commands and `call_soon_threadsafe` for replies. The GLib thread owns graph mutations. The plan uses an encode budget to bound per-track costs.
- **Decision** The candidate accepted the single-process trade-off. A native GStreamer hang can affect all streams. [Threading design](../docs/gstreamer_control_plane_threading.md) · [Architecture limitations](../docs/architecture.md#12-limitations-and-known-gaps)

### 3.5 Media engine acceptance criteria (2026-12-11 → 2026-12-12, Opus, session `05a0a252`)

- **Candidate** limited implementation to the media layer and set the acceptance criteria. Four RTSP cameras, two sessions and eight tracks had to run for 10 minutes with FPS within ±10%, zero bus errors and less than 20 MB of RSS growth.
- **AI** ran spikes that identified FPS control and backpressure issues around `videorate`, reconfiguration and converter QoS. The suite passed 186 tests. RSS still grew by 21.4 MB and 33.5 MB in two runs, and the growth also appeared with plain `gst-launch` decoding.
- **Decision** The candidate accepted x264 as the default given the host's VA-API limitations.

### 3.6 Signaling implementation correction (2026-12-12, Opus, session `c3ed5887`)

- **AI** wired signaling with one WebSocket and peer connection per camera, departing from the agreed design.
- **Candidate** directed AI to restore one peer connection for all tracks in a tab and to validate camera state in the database before calling the streamer.
- **AI** switched to one `/ws` per tab and used REST to manage track subscriptions. An integration test with real `webrtcbin` confirmed that two cameras shared one peer connection.

### 3.7 RTSP URL and stream path (2026-12-12, Opus, session `c0906c7a`)

- **AI** traced the RTSP 400 response to a missing stream path in the URL sent to MediaMTX.
- **Decision** The candidate confirmed that the server address and camera path should be stored separately. AI added a migration and validation for a server-only `rtsp_url`, then derived the source URL by appending `path`.

### 3.8 Backend refactor and branch scope (2026-12-12, Opus, session `bf756c07`)

- **Candidate** scoped the work to simplifying the backend while preserving behavior and passing tests, then approved implementation on the `refactor` branch.
- **AI** estimated a 45–50% reduction. The refactor reduced the backend by 17.7% (5,340 to 4,396 lines), with 221 tests passing.
- **Decision** The candidate reverted an AI fast-forward of `main` and kept the refactor on its own branch.

### 3.9 Session teardown deadlock (2026-12-14, Opus, session `b445ccc6`)

- **Candidate** identified camera enable/disable as the trigger and asked AI to check both the ingest and output paths.
- **AI** traced the stall to output teardown. A track was waiting on DTLS while holding pad locks, and the GLib thread blocked while stopping that track.
- **Fix** AI stopped `webrtcbin` first and gated track output until the peer connected and the track's m-line was answered. The track starts on a keyframe before being marked active. A regression test covered teardown. The first fix failed the four-track routing test, and the final fix passed all six reruns. Commit `cc2bf8b`.

### 3.10 ICE ordering after browser reload (2026-12-14, Opus, session `9ac83957`)

- **AI** found that local ICE candidates could reach the browser before the first SDP offer. It buffered them on the server until the offer was published and added a regression test for a 3×3 grid. Commit `90acccc`.
- **Decision** The candidate asked Opus and Codex to evaluate moving to browser-generated offers and kept the server-offer design.

### 3.11 Reconnect documentation and accepted gaps (2026-12-14, Opus, session `e4239cff`)

- **Candidate** kept the existing retry behavior and asked AI to align the docs with the implementation.
- **AI** corrected the documented timing. The first retry after the camera is marked Disconnected waits 16 seconds, and subsequent retries wait 30 seconds.
- **Decision** The candidate deferred client limits and kept Redis out of the single-host setup. The gap is documented as L15. [Architecture limitations](../docs/architecture.md#12-limitations-and-known-gaps)

### 3.12 Submission review (2026-12-14, Opus, sessions `3ab722f4`, `5e342957`)

- **Candidate** set a two-page target for the report and specified which supporting materials should accompany it in `report/`. The candidate cross-checked the submission requirements with Codex before asking AI to assemble the package.
- **AI** condensed the report and design docs, checked cross-file links and identified missing submission materials.

## 4. What the candidate verified or edited personally

- Reviewed Codex's five backend security findings against the code, reassessed their severity and tracked them as technical debt. [Security review](../docs/tech-debt.md)
- Asked Codex for an independent assessment of the session stall before accepting the teardown fix (§3.9).
- Kept the failed 20 MB RSS target visible in the report. The report scopes end-to-end latency measurements to four tiles and identifies 32-source testing as outstanding. [Assessment report](report.md)
