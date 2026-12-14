"""MediaEngine: owner of the GStreamer graph. Every public method runs on the GLib thread via GstBridge.call.

This module and the private package app.media.gst are the only places that import Gst (threading doc
§4.2). The engine holds the pipeline, the SourceBins (stream doc §4.1), TrackBins (§4.2), webrtcbin
sessions (§5) and the encode budget (§4.4), and implements the lifecycles of §6:

- subscribe (§6.1): policy + budget first, then build the TrackBin, link it downstream into the
  session's webrtcbin and set it PLAYING, and only then link it to the Raw Tee, so no buffer ever
  enters a half-built or non-playing branch (which would return FLUSHING into the tee).
- unsubscribe (§6.2): release the tee pad, stop and remove the TrackBin, park the webrtcbin slot.
- session close: release the tee pads, stop the webrtcbin, then stop the TrackBins (see _close_session).
- output gate: a TrackBin drops its RTP until its session is CONNECTED and has an answer covering the
  track's m-line (see build_track and _open_gates).
- reconfigure (§6.3): bitrate via the encoder property; FPS/resolution via the raw capsfilter, committed
  when the new caps are seen at the encoder output and rolled back on timeout.
- source failure (threading doc §4.7): watchdog tick + reconnect backoff on GLib timeouts, rebuilding
  only the ingest in front of the persistent tee.

Commands are idempotent or roll back on their own, because a timed-out bridge.call may still run.
"""

import dataclasses
import logging
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import gi

gi.require_version("Gst", "1.0")
from gi.repository import GLib, Gst  # noqa: E402 - require_version must run before the import

from app.core.enums import ChannelState  # noqa: E402
from app.media.bridge import GstBridge  # noqa: E402
from app.media.budget import EncodeBudget  # noqa: E402
from app.media.config import MediaSettings  # noqa: E402
from app.media.errors import (  # noqa: E402
    SessionNotFoundError,
    SourceNotFoundError,
    SubscriptionNotFoundError,
)
from app.media.events import (  # noqa: E402
    EngineErrorEvent,
    SessionStateEvent,
    SourceStateEvent,
    TrackConfig,
    TrackStateEvent,
)
from app.media.gst.encoders import make_encoder  # noqa: E402
from app.media.gst.ingest import IngestFactory, default_ingest_factory  # noqa: E402
from app.media.gst.session import PeerSession, Slot  # noqa: E402
from app.media.gst.source_bin import SourceBin  # noqa: E402
from app.media.gst.track_bin import TrackBin  # noqa: E402
from app.media.logfmt import source_ref  # noqa: E402
from app.media.policy import TrackConfigPolicy, framerate_fraction  # noqa: E402
from app.media.protocol import MediaEngineProtocol  # noqa: E402, F401 - re-exported for callers
from app.media.rates import RateMeter  # noqa: E402

log = logging.getLogger(__name__)

_initialized = False


def init_gstreamer() -> str:
    """Gst.init once, on the main thread, before any GStreamer use (doc §5 step 1).

    Doubles as a startup smoke check: a missing typelib fails here, at boot, not on the first viewer.
    """
    global _initialized
    if not _initialized:
        Gst.init(None)
        _initialized = True
    return Gst.version_string()


@dataclass(slots=True)
class _PendingChange:
    revision: int
    target: TrackConfig
    previous: TrackConfig
    deadline: float


@dataclass(slots=True)
class _Track:
    subscription_id: str
    session_id: str
    source_id: uuid.UUID
    bin: TrackBin
    slot: Slot
    tee_pad: Any  # Gst.Pad, or None once isolated after an error
    config: TrackConfig
    config_revision: int = 0
    state: str = "ATTACHING"
    # The first negotiation_revision whose offer is guaranteed to include this track.
    min_revision: int = 0
    pending: _PendingChange | None = None
    stalled: bool = False
    observed: tuple[int, int, int, int] | None = None  # w, h, fps_num, fps_den at the encoder output
    rates: RateMeter = field(default_factory=RateMeter)
    out_fps: float = 0.0
    out_kbps: float = 0.0


class MediaEngine:
    def __init__(
        self,
        bridge: GstBridge,
        settings: MediaSettings | None = None,
        *,
        ingest_factory: IngestFactory | None = None,
    ) -> None:
        self._bridge = bridge
        self.settings = settings or MediaSettings.from_env()
        self._ingest_factory = ingest_factory or default_ingest_factory
        self._policy = TrackConfigPolicy(self.settings)
        self.budget = EncodeBudget(self.settings)
        self._encoder = None
        self._pipeline: Gst.Pipeline | None = None
        self._bus: Gst.Bus | None = None
        self._bus_handler: int | None = None
        self._tick_id: int | None = None
        self._sources: dict[uuid.UUID, SourceBin] = {}
        self._tracks: dict[str, _Track] = {}
        self._sessions: dict[str, PeerSession] = {}
        # Pending reconnect timers per source; the token invalidates a timer after remove/update.
        self._retry_tokens: dict[uuid.UUID, int] = {}
        self.started = False

    # ---- helpers ---------------------------------------------------------------------------------------

    def _post(self, fn: Callable[..., Any], *args: Any) -> None:
        self._bridge.run_on_glib(fn, *args)

    def _emit(self, event: Any) -> None:
        self._bridge.post_event(event)

    @property
    def pipeline(self) -> Gst.Pipeline:
        if self._pipeline is None:
            raise RuntimeError("media engine is not started")
        return self._pipeline

    # ---- lifecycle -------------------------------------------------------------------------------------

    def start(self) -> None:
        self._bridge.assert_glib_thread()
        if self.started:
            return
        self._encoder = make_encoder(self.settings)
        self._pipeline = Gst.Pipeline.new("media")
        self._bus = self._pipeline.get_bus()
        # Called here, on the GLib thread, so the watch attaches to the default context this thread
        # iterates (threading doc rule 8).
        self._bus.add_signal_watch()
        self._bus_handler = self._bus.connect(
            "message", self._bridge.guard(self._on_bus_message, scope="bus")
        )
        # A live pipeline returns NO_PREROLL/ASYNC here; never wait for it (rule 3).
        self._pipeline.set_state(Gst.State.PLAYING)
        self._tick_id = GLib.timeout_add(self.settings.watchdog_interval_ms, self._tick)
        self.started = True

    def teardown(self) -> None:
        """Idempotent. Sessions first (they own TrackBins), then sources, then the pipeline."""
        self._bridge.assert_glib_thread()
        if not self.started:
            return
        for session_id in list(self._sessions):
            self._close_session(session_id)
        for sub in list(self._tracks):  # tracks whose session vanished; normally none
            self._remove_track(sub)
        for source_id in list(self._sources):
            self._remove_source(source_id)
        if self._tick_id is not None:
            GLib.source_remove(self._tick_id)
            self._tick_id = None
        self.pipeline.set_state(Gst.State.NULL)
        if self._bus is not None:
            if self._bus_handler is not None:
                self._bus.disconnect(self._bus_handler)
            self._bus.remove_signal_watch()
        self._bus = self._bus_handler = None
        self._pipeline = None
        self.started = False

    # ---- sources ------------------------------------------------------------------------------------

    def add_source(self, source_id: uuid.UUID, rtsp_url: str, path: str | None = None) -> None:
        self._bridge.assert_glib_thread()
        existing = self._sources.get(source_id)
        if existing is not None:
            if path is not None:
                existing.path = path
            if existing.url != rtsp_url:
                self.update_source(source_id, rtsp_url, path)
            return
        source = SourceBin(
            source_id,
            rtsp_url,
            pipeline=self.pipeline,
            settings=self.settings,
            ingest_factory=self._ingest_factory,
            post_to_glib=self._post,
            on_ingest_ended=self._on_ingest_ended,
            path=path,
        )
        self._sources[source_id] = source
        log.info("source added: %s", source.ref)
        self._report_source(source, ChannelState.CONNECTING)
        self._start_attempt(source)

    def update_source(self, source_id: uuid.UUID, rtsp_url: str, path: str | None = None) -> None:
        """Hot-apply a new URL: rebuild only the ingest; tee, tracks and sessions stay (spike T0.4)."""
        self._bridge.assert_glib_thread()
        source = self._get_source(source_id)
        previous = source.ref
        if path is not None:
            source.path = path
        if source.url == rtsp_url and source.ingest is not None:
            return
        source.url = rtsp_url
        log.info("source URL changed: %s (was %s)", source.ref, previous)
        self._cancel_retry(source_id)
        source.stop_ingest()
        source.attempt = 0
        source.disconnected_reported = False
        source.state = ChannelState.RESTARTING
        self._report_source(source, ChannelState.RESTARTING, "source URL changed")
        self._start_attempt(source)

    def remove_source(self, source_id: uuid.UUID) -> None:
        self._bridge.assert_glib_thread()
        self._remove_source(source_id)

    def _remove_source(self, source_id: uuid.UUID) -> None:
        source = self._sources.get(source_id)
        if source is None:
            return
        # Tracks cannot outlive their source; their sessions stay and the clients are told why.
        for sub, track in list(self._tracks.items()):
            if track.source_id == source_id:
                self._remove_track(sub, final_state="FAILED", message="source removed")
        self._cancel_retry(source_id)
        source.destroy()
        del self._sources[source_id]
        self._bridge.clear_stats(str(source_id))
        log.info("source removed: %s", source.ref)

    def _report_source(self, source: SourceBin, state: ChannelState, message: str | None = None) -> None:
        """Emit a source state change and log it with the camera's path and URL.

        The event feeds status and camera_logs, which only carry the camera id; the log line is what an
        operator greps by path or URL when a camera misbehaves, so every transition gets one.
        """
        self._emit(SourceStateEvent(source.source_id, state, message=message))
        level = _LOG_LEVEL_BY_STATE.get(state, logging.INFO)
        log.log(level, "source %s: %s%s", state.value, source.ref, f" ({message})" if message else "")

    def _source_ref(self, source_id: uuid.UUID) -> str:
        source = self._sources.get(source_id)
        return source.ref if source is not None else source_ref(source_id, None, None)

    def _get_source(self, source_id: uuid.UUID) -> SourceBin:
        source = self._sources.get(source_id)
        if source is None:
            raise SourceNotFoundError(f"source {source_id} is not registered")
        return source

    def _start_attempt(self, source: SourceBin) -> None:
        try:
            source.start_ingest()
        except Exception as exc:  # a bad URL scheme or missing element: retry later like any failure
            self._fail_attempt(source, f"ingest build failed: {exc}")

    def _fail_attempt(self, source: SourceBin, message: str) -> None:
        """One connection attempt failed (error or no frame in time): stop the ingest and back off."""
        source.stop_ingest()
        delay = min(self.settings.backoff_max_s, self.settings.backoff_initial_s * (2**source.attempt))
        source.attempt += 1
        if source.state in (ChannelState.CONNECTED, ChannelState.CONNECTING, ChannelState.RESTARTING):
            source.state = ChannelState.RECONNECTING
            self._report_source(source, ChannelState.RECONNECTING, message)
        elif source.attempt >= self.settings.disconnected_after_attempts and not source.disconnected_reported:
            # Keep retrying at the capped backoff; DISCONNECTED tells operators it is not a blip.
            source.state = ChannelState.DISCONNECTED
            source.disconnected_reported = True
            self._report_source(source, ChannelState.DISCONNECTED, message)
        log.warning(
            "source attempt %d failed: %s (%s); retry in %.1fs",
            source.attempt,
            source.ref,
            message,
            delay,
        )
        self._schedule_retry(source, delay)

    def _on_ingest_ended(self, source_id: uuid.UUID, attempt: int, message: str) -> None:
        """GLib thread (posted by the tee's EOS probe). Ignore an EOS from an attempt already replaced."""
        source = self._sources.get(source_id)
        if source is not None and source.attempt == attempt and source.ingest is not None:
            self._fail_attempt(source, message)

    def _schedule_retry(self, source: SourceBin, delay_s: float) -> None:
        token = self._retry_tokens.get(source.source_id, 0) + 1
        self._retry_tokens[source.source_id] = token
        source.retry_at = time.monotonic() + delay_s
        # A dedicated timeout (not the 1 s tick) keeps retries on the backoff schedule.
        GLib.timeout_add(max(1, int(delay_s * 1000)), self._retry, source.source_id, token)

    def _cancel_retry(self, source_id: uuid.UUID) -> None:
        self._retry_tokens[source_id] = self._retry_tokens.get(source_id, 0) + 1
        source = self._sources.get(source_id)
        if source is not None:
            source.retry_at = None

    def _retry(self, source_id: uuid.UUID, token: int) -> bool:
        try:
            source = self._sources.get(source_id)
            if source is not None and self._retry_tokens.get(source_id) == token and source.ingest is None:
                source.retry_at = None
                self._start_attempt(source)
        except Exception:
            log.exception("reconnect failed: %s", self._source_ref(source_id))
        return GLib.SOURCE_REMOVE

    # ---- tracks -------------------------------------------------------------------------------------------

    def build_track(
        self, subscription_id: str, session_id: str, source_id: uuid.UUID, config: TrackConfig
    ) -> dict[str, Any]:
        self._bridge.assert_glib_thread()
        existing = self._tracks.get(subscription_id)
        if existing is not None:  # a retried command after a bridge timeout: already built
            return {"effective_config": existing.config}
        source = self._get_source(source_id)
        effective = self._policy.normalize(config, source.info)
        self.budget.reserve(subscription_id, session_id, effective)

        session = self._sessions.get(session_id)
        created_session = session is None
        track_bin = slot = tee_pad = None
        self._emit(TrackStateEvent(subscription_id, "ATTACHING", session_id=session_id, effective=effective))
        try:
            if session is None:
                session = self._new_session(session_id)
            slot = session.acquire_slot(subscription_id)
            track_bin = TrackBin(
                subscription_id,
                effective,
                source.info,
                settings=self.settings,
                encoder=self._encoder,
                profile_level_id=self._policy.level.profile_level_id,
                post_to_glib=self._post,
                on_output_caps=self._on_output_caps,
                ssrc=slot.ssrc,
                timestamp_offset=slot.timestamp_offset,
                seqnum_offset=slot.next_seqnum,
            )
            # Output stays gated until _open_gates, for two reasons. (1) Until DTLS sets the SRTP key,
            # webrtcbin's transportsendbin parks every RTP buffer behind a blocking probe, and the pushing
            # thread keeps the stream locks of all the pads it came through. A peer that never finishes
            # DTLS (browser gone mid-handshake) parks this TrackBin's thread for good: the track stalls,
            # and stopping the TrackBin later waits on those locks forever, freezing the GLib thread
            # (observed on the dev stack). (2) Packets of an SSRC the receiver has not seen in an applied
            # offer are routed to the first bundled m-line and stay there (measured: 3 of 4 rapid
            # subscribes showed another camera). Nothing is lost by dropping: the peer could not use these
            # packets yet. Installed before the tee link so no buffer can slip past.
            track_bin.hold_output()
            self.pipeline.add(track_bin.bin)
            # Downstream first (stream doc §6.1 step 4), then PLAYING, then upstream: once the tee pad
            # is linked, frames flow straight into a branch that is complete and running.
            _check_link(track_bin.src_pad.link(slot.pad), "TrackBin -> webrtcbin")
            track_bin.bin.sync_state_with_parent()
            tee_pad = source.acquire_tee_pad()
            _check_link(tee_pad.link(track_bin.sink_pad), "tee -> TrackBin")
        except Exception as exc:
            self._rollback_build(source, session, created_session, track_bin, slot, tee_pad)
            self.budget.release(subscription_id)
            self._emit(TrackStateEvent(subscription_id, "FAILED", session_id=session_id, message=str(exc)))
            raise

        track = _Track(
            subscription_id=subscription_id,
            session_id=session_id,
            source_id=source_id,
            bin=track_bin,
            slot=slot,
            tee_pad=tee_pad,
            config=effective,
            state="NEGOTIATING",
            min_revision=session.revision + 1,
        )
        self._tracks[subscription_id] = track
        self._emit(
            TrackStateEvent(subscription_id, "NEGOTIATING", 0, session_id=session_id, effective=effective)
        )
        session.request_negotiation()
        return {"effective_config": effective}

    def _rollback_build(self, source, session, created_session, track_bin, slot, tee_pad) -> None:
        if tee_pad is not None:
            source.release_tee_pad(tee_pad)
        if track_bin is not None:
            track_bin.bin.set_state(Gst.State.NULL)
            if slot is not None and track_bin.src_pad.is_linked():
                track_bin.src_pad.unlink(slot.pad)
            if track_bin.bin.get_parent() is not None:
                self.pipeline.remove(track_bin.bin)
            track_bin.dispose()
        if session is not None and slot is not None:
            session.park_slot(slot)
        if created_session and session is not None:
            self._close_session(session.session_id)

    def remove_track(self, subscription_id: str) -> None:
        self._bridge.assert_glib_thread()
        self._remove_track(subscription_id)

    def _remove_track(
        self,
        subscription_id: str,
        *,
        final_state: str = "CLOSED",
        message: str | None = None,
    ) -> None:
        track = self._tracks.pop(subscription_id, None)
        if track is None:  # idempotent: unsubscribe racing a disconnect (stream doc §6.2)
            return
        self._detach_track_input(track)
        self._stop_track_bin(track)
        session = self._sessions.get(track.session_id)
        if session is not None:
            # No offer: a parked slot keeps its SDP unchanged (see session.Slot / PeerSession docstring),
            # and the client that unsubscribed already knows the track is gone.
            session.park_slot(track.slot)
        self._finish_track(track, final_state, message)

    def _detach_track_input(self, track: _Track) -> None:
        source = self._sources.get(track.source_id)
        if track.tee_pad is not None and source is not None:
            source.release_tee_pad(track.tee_pad)
            track.tee_pad = None

    def _stop_track_bin(self, track: _Track) -> None:
        track.bin.bin.set_state(Gst.State.NULL)
        track.slot.next_seqnum = track.bin.next_seqnum()
        if track.bin.src_pad.is_linked():
            track.bin.src_pad.unlink(track.slot.pad)
        self.pipeline.remove(track.bin.bin)
        track.bin.dispose()

    def _finish_track(self, track: _Track, final_state: str, message: str | None) -> None:
        self.budget.release(track.subscription_id)
        self._emit(
            TrackStateEvent(
                track.subscription_id,
                final_state,
                track.config_revision,
                message=message,
                session_id=track.session_id,
            )
        )

    def apply_track_config(self, subscription_id: str, config: TrackConfig, revision: int) -> TrackConfig:
        self._bridge.assert_glib_thread()
        track = self._tracks.get(subscription_id)
        if track is None:
            raise SubscriptionNotFoundError(f"track {subscription_id} does not exist")
        source = self._sources.get(track.source_id)
        effective = self._policy.normalize(config, source.info if source else None)
        if track.pending is not None:
            # A newer request supersedes an unconfirmed one: keep what is already applied as the base.
            self.budget.commit_change(subscription_id)
            track.config = track.pending.target
            track.pending = None
        current = track.config
        if effective == current:
            track.config_revision = revision
            self._emit(self._track_event(track, "ACTIVE"))
            return effective
        self.budget.reserve_change(subscription_id, effective)
        try:
            if effective.bitrate_kbps != current.bitrate_kbps:
                track.bin.set_bitrate(effective.bitrate_kbps)
            caps_changed = (effective.width, effective.height, effective.fps) != (
                current.width,
                current.height,
                current.fps,
            )
            if caps_changed:
                track.pending = _PendingChange(
                    revision, effective, current, time.monotonic() + self.settings.reconfigure_timeout_s
                )
                track.state = "RECONFIGURING"
                self._emit(self._track_event(track, "RECONFIGURING", revision=revision, effective=effective))
                track.bin.set_caps(effective, source.info if source else None)
            else:
                # Bitrate-only: no keyframe, no caps change, nothing to observe (stream doc §6.3).
                self.budget.commit_change(subscription_id)
                track.config, track.config_revision = effective, revision
                self._emit(self._track_event(track, "ACTIVE"))
        except Exception:
            self.budget.rollback_change(subscription_id)
            track.pending = None
            track.bin.set_bitrate(current.bitrate_kbps)
            track.bin.set_caps(current, source.info if source else None)
            raise
        return effective

    def _on_output_caps(self, subscription_id: str, width: int, height: int, num: int, den: int) -> None:
        """GLib thread (posted by the TrackBin caps probe): commit a pending change once it is visible."""
        track = self._tracks.get(subscription_id)
        if track is None:
            return
        track.observed = (width, height, num, den)
        pending = track.pending
        if pending is None:
            return
        source = self._sources.get(track.source_id)
        want = framerate_fraction(pending.target.fps, source.info if source else None)
        if (width, height) == (pending.target.width, pending.target.height) and num * want[1] == want[
            0
        ] * den:
            self.budget.commit_change(subscription_id)
            track.config, track.config_revision, track.pending = pending.target, pending.revision, None
            track.state = "ACTIVE"
            self._emit(self._track_event(track, "ACTIVE"))

    def _track_event(self, track: _Track, state: str, **kw: Any) -> TrackStateEvent:
        return TrackStateEvent(
            track.subscription_id,
            state,
            kw.get("revision", track.config_revision),
            message=kw.get("message"),
            session_id=track.session_id,
            effective=kw.get("effective", track.config),
        )

    # ---- sessions / signaling ------------------------------------------------------------------------

    def _new_session(self, session_id: str) -> PeerSession:
        session = PeerSession(
            session_id,
            pipeline=self.pipeline,
            post_to_glib=self._post,
            post_event=self._emit,
            negotiation_timeout_s=self.settings.negotiation_timeout_s,
            silence_timeout_s=self.settings.session_silence_timeout_s,
            on_media_ready=self._open_gates,
        )
        self._sessions[session_id] = session
        return session

    def _open_gates(self, session_id: str) -> None:
        """GLib thread: let each track of the session send once the peer can route and decrypt it."""
        session = self._sessions.get(session_id)
        if session is None or not session.transport_ready:
            return
        for track in self._tracks.values():
            if track.session_id == session_id and session.answered_revision >= track.min_revision:
                track.bin.release_output()

    def set_remote_description(self, session_id: str, sdp: str, negotiation_revision: int) -> bool:
        self._bridge.assert_glib_thread()
        session = self._sessions.get(session_id)
        if session is None:
            raise SessionNotFoundError(f"session {session_id} does not exist")
        return session.set_remote_description(sdp, negotiation_revision)

    def add_ice_candidate(self, session_id: str, mline_index: int, candidate: str) -> None:
        self._bridge.assert_glib_thread()
        session = self._sessions.get(session_id)
        if session is None:
            raise SessionNotFoundError(f"session {session_id} does not exist")
        session.add_ice_candidate(mline_index, candidate)

    def close_session(self, session_id: str) -> None:
        self._bridge.assert_glib_thread()
        self._close_session(session_id)

    def _close_session(self, session_id: str) -> None:
        session = self._sessions.pop(session_id, None)
        if session is None:
            return
        tracks = [t for t in self._tracks.values() if t.session_id == session_id]
        for track in tracks:
            del self._tracks[track.subscription_id]
            self._detach_track_input(track)
        # webrtcbin stops before the TrackBins, not after. A TrackBin streaming thread may be waiting inside
        # webrtcbin (the pre-DTLS block, or any other downstream wait) while holding its pads' stream locks;
        # stopping the TrackBin first then waits on those locks with nothing left to release them. Stopping
        # webrtcbin flushes its sink pads and removes the DTLS block, so such a thread returns FLUSHING and
        # the TrackBins stop at once. The output gate in build_track avoids the wait in the first place;
        # this order keeps teardown safe from any downstream wait the gate does not cover.
        session.stop()
        for track in tracks:
            self._stop_track_bin(track)
            self._finish_track(track, "CLOSED", None)
        session.close()

    # ---- introspection (tests, bench, harness) -----------------------------------------------------------

    def snapshot(self) -> dict[str, Any]:
        """Plain-data view of the graph; never returns Gst objects (threading doc §2)."""
        self._bridge.assert_glib_thread()
        pipeline = self._pipeline
        return {
            "elements": _count_elements(pipeline) if pipeline is not None else 0,
            "sources": {
                str(sid): {
                    "state": s.state.value,
                    "attempt": s.attempt,
                    "info": None
                    if s.info is None
                    else (s.info.width, s.info.height, s.info.fps_num, s.info.fps_den),
                    "tee_pads": len(s.tee.srcpads),
                    "has_ingest": s.ingest is not None,
                }
                for sid, s in self._sources.items()
            },
            "tracks": {
                sub: {
                    "session_id": t.session_id,
                    "source_id": str(t.source_id),
                    "state": t.state,
                    "stalled": t.stalled,
                    "config": t.config,
                    "config_revision": t.config_revision,
                    "mid": t.slot.transceiver.get_property("mid"),
                    "observed": t.observed,
                    "out_fps": t.out_fps,
                    "out_kbps": t.out_kbps,
                    **t.bin.stats(),
                }
                for sub, t in self._tracks.items()
            },
            "sessions": {
                sid: {
                    "revision": s.revision,
                    "answered_revision": s.answered_revision,
                    "phase": s.phase,
                    "offers_sent": s.offers_sent,
                    "slots": len(s.slots),
                    "active_tracks": s.active_tracks(),
                    "connection_state": s.connection_state,
                }
                for sid, s in self._sessions.items()
            },
            "budget": self.budget.snapshot(),
        }

    # ---- bus ---------------------------------------------------------------------------------------------

    def _on_bus_message(self, _bus: Gst.Bus, msg: Gst.Message) -> None:
        if msg.type == Gst.MessageType.ERROR:
            err, debug = msg.parse_error()
            self._on_error(msg.src, f"{err.message} ({msg.src.get_name() if msg.src else '?'})", debug)
        elif msg.type == Gst.MessageType.WARNING:
            warn, _debug = msg.parse_warning()
            log.warning(
                "gstreamer warning from %s on %s: %s",
                msg.src.get_name() if msg.src else "?",
                self._owner_ref(msg.src),
                warn.message,
            )
        elif msg.type == Gst.MessageType.LATENCY and self._pipeline is not None:
            # Live sources and tracks come and go; redistribute latency when an element asks for it.
            self._pipeline.recalculate_latency()

    def _owner_ref(self, obj: Gst.Object | None) -> str:
        """Which camera, track or session a GStreamer object belongs to, for log lines."""
        if obj is None:
            return "pipeline"
        for source in self._sources.values():
            if source.owns(obj):
                return source.ref
        for track in self._tracks.values():
            if obj.has_as_ancestor(track.bin.bin):
                source = self._source_ref(track.source_id)
                return f"track={track.subscription_id} session={track.session_id} {source}"
        for session in self._sessions.values():
            if session.owns(obj):
                return f"session={session.session_id}"
        return "pipeline"

    def _on_error(self, src: Gst.Object | None, message: str, debug: str | None) -> None:
        log.warning("gstreamer error on %s: %s | %s", self._owner_ref(src), message, debug)
        if src is None:
            self._emit(EngineErrorEvent("pipeline", message))
            return
        for source in self._sources.values():
            if source.owns(src):
                if source.ingest is not None and src is not source.tee:
                    self._fail_attempt(source, message)
                else:
                    self._emit(EngineErrorEvent("source", message, ref=str(source.source_id)))
                return
        for track in self._tracks.values():
            if src.has_as_ancestor(track.bin.bin):
                self._isolate_track(track, message)
                return
        for session in self._sessions.values():
            if session.owns(src):
                self._emit(SessionStateEvent(session.session_id, "FAILED", message=message))
                self._emit(EngineErrorEvent("session", message, ref=session.session_id))
                return
        self._emit(EngineErrorEvent("pipeline", message))

    def _isolate_track(self, track: _Track, message: str) -> None:
        """Detach a failed track from its tee at once: a branch returning an error flow would make the tee
        (and with it the source and every sibling track) stop. The entry stays until remove_track."""
        source = self._sources.get(track.source_id)
        if track.tee_pad is not None and source is not None:
            source.release_tee_pad(track.tee_pad)
            track.tee_pad = None
        track.state = "FAILED"
        self._emit(self._track_event(track, "FAILED", message=message))

    # ---- watchdog tick (GLib timeout) -------------------------------------------------------------------

    def _tick(self) -> bool:
        # Never let an exception remove this timeout: it is the only thing driving reconnects and stats.
        try:
            self._tick_once(time.monotonic())
        except Exception as exc:
            log.exception("media watchdog tick failed")
            self._emit(EngineErrorEvent("watchdog", f"{type(exc).__name__}: {exc}"))
        return GLib.SOURCE_CONTINUE

    def _tick_once(self, now: float) -> None:
        timeout = self.settings.no_frame_timeout_s
        for source in list(self._sources.values()):
            if source.ingest is None:
                continue  # waiting for a retry timer
            last = source.counters.last_frame
            if source.state is ChannelState.CONNECTED:
                if now - last > timeout:
                    self._fail_attempt(source, f"no frame for {timeout:g}s")
            elif last >= source.attempt_started and last > 0:
                source.state = ChannelState.CONNECTED
                source.attempt = 0
                source.disconnected_reported = False
                self._report_source(source, ChannelState.CONNECTED)
            elif now - source.attempt_started > timeout:
                self._fail_attempt(source, f"no frame within {timeout:g}s of connecting")

        for track in self._tracks.values():
            self._tick_track(track, now)
        for session in self._sessions.values():
            session.check_timeout(now)
            session.check_liveness(now)
        self._publish_stats(now)

    def _tick_track(self, track: _Track, now: float) -> None:
        c = track.bin.counters
        fps, bytes_per_s = track.rates.update(now, c.frames, c.bytes)
        track.out_fps = round(fps, 2)
        track.out_kbps = round(bytes_per_s * 8 / 1000, 1)

        session = self._sessions.get(track.session_id)
        if (
            track.state == "NEGOTIATING"
            and session is not None
            and session.answered_revision >= track.min_revision
            # The output gate opens only then: before it, nothing reaches the browser.
            and session.transport_ready
            and c.last_out > 0
        ):
            track.state = "ACTIVE"
            self._emit(self._track_event(track, "ACTIVE"))

        if track.pending is not None and now > track.pending.deadline:
            pending, track.pending = track.pending, None
            self.budget.rollback_change(track.subscription_id)
            source = self._sources.get(track.source_id)
            track.bin.set_caps(pending.previous, source.info if source else None)
            track.bin.set_bitrate(pending.previous.bitrate_kbps)
            track.state = "ACTIVE"
            self._emit(
                self._track_event(
                    track,
                    "ACTIVE",
                    message=f"config rev {pending.revision} not applied in time; previous config kept",
                )
            )

        if track.state == "ACTIVE":
            stalled = c.last_out > 0 and now - c.last_out > self.settings.track_stall_s
            if stalled != track.stalled:
                track.stalled = stalled
                self._emit(self._track_event(track, "ACTIVE", message="stalled" if stalled else None))

    def _publish_stats(self, now: float) -> None:
        wall_now = time.time()
        for source in self._sources.values():
            c = source.counters
            ingest_fps, decode_fps = source.rates.update(now, c.ingest_frames, c.decoded_frames)
            info = source.info
            if (
                info is not None
                and info.fps_num == 0
                and source.state == ChannelState.CONNECTED
                and now - source.attempt_started >= _VFR_SETTLE_S
                and decode_fps >= 1
            ):
                # Variable-rate caps give policy no ceiling, so a track could ask for more frames than the
                # camera delivers; videorate would pad the gap with duplicates that cost encode time and
                # bitrate but carry no motion. Use the measured rate instead.
                source.info = dataclasses.replace(info, fps_num=round(decode_fps), fps_den=1)
                log.info(
                    "source has variable-rate caps; using measured %s fps: %s", round(decode_fps), source.ref
                )
            tracks = [t for t in self._tracks.values() if t.source_id == source.source_id]
            # The probe stamps frames with time.monotonic() (cheap, immune to clock steps); clients need
            # wall-clock epoch ms, so convert here, once per tick, instead of calling time.time() per frame.
            last_frame_at = int((wall_now - (now - c.last_frame)) * 1000) if c.last_frame > 0 else None
            self._bridge.publish_stats(
                str(source.source_id),
                {
                    # Sources without a separate parser (test ingest) count decoded frames as ingest.
                    "ingest_fps": round(ingest_fps if c.ingest_frames else decode_fps, 2),
                    "decode_fps": round(decode_fps, 2),
                    "out_fps": {t.subscription_id: t.out_fps for t in tracks},
                    "out_kbps": {t.subscription_id: t.out_kbps for t in tracks},
                    "last_frame_at": last_frame_at,
                },
            )


# A decode rate over the 1 s window is trustworthy once the source has been connected this long.
_VFR_SETTLE_S = 2.0

# Source transitions an operator should notice stand out by level, so a log filter on WARNING and above
# shows outages without the routine CONNECTING/CONNECTED churn.
_LOG_LEVEL_BY_STATE = {
    ChannelState.RECONNECTING: logging.WARNING,
    ChannelState.RESTARTING: logging.WARNING,
    ChannelState.DISCONNECTED: logging.ERROR,
}


def _check_link(result: Gst.PadLinkReturn, what: str) -> None:
    if result != Gst.PadLinkReturn.OK:
        raise RuntimeError(f"link {what} failed: {result.value_nick}")


def _count_elements(bin_: Gst.Bin) -> int:
    total = 0
    it = bin_.iterate_recurse()
    while True:
        res, _el = it.next()
        if res == Gst.IteratorResult.OK:
            total += 1
        elif res == Gst.IteratorResult.RESYNC:
            it.resync()
            total = 0
        else:
            return total
