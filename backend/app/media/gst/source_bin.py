"""SourceBin: one camera = one replaceable ingest + one persistent Raw Tee (stream doc §4.1, ADR-01/02).

Not a Gst.Bin itself: the ingest (a Gst.Bin) and the tee are added straight to the pipeline so TrackBins
link to tee pads in the same hierarchy, without request ghost pads. The Python object is the unit of
ownership; the tee is what TrackBins attach to, and it survives every reconnect (spike T0.4).

Reconnect/backoff state is driven by MediaEngine's watchdog tick on the GLib thread (threading doc
§4.7); this class only keeps the counters the probes update and performs the graph changes.
"""

import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass

from gi.repository import Gst

from app.core.enums import ChannelState
from app.media.config import MediaSettings
from app.media.gst.ingest import IngestFactory, PostToGlib
from app.media.logfmt import source_ref
from app.media.policy import SourceInfo
from app.media.rates import RateMeter


@dataclass(slots=True)
class SourceCounters:
    ingest_frames: int = 0
    decoded_frames: int = 0
    last_frame: float = 0.0  # time.monotonic() of the last decoded frame


class SourceBin:
    def __init__(
        self,
        source_id: uuid.UUID,
        url: str,
        *,
        pipeline: Gst.Pipeline,
        settings: MediaSettings,
        ingest_factory: IngestFactory,
        post_to_glib: PostToGlib,
        on_ingest_ended: Callable[[uuid.UUID, int, str], None] | None = None,
        path: str | None = None,
    ) -> None:
        self.source_id = source_id
        self.url = url
        # Camera path, for logs only: the engine addresses sources by id and never derives behavior from it.
        self.path = path
        self.counters = SourceCounters()
        self.info: SourceInfo | None = None
        self.ingest: Gst.Bin | None = None
        self._pipeline = pipeline
        self._settings = settings
        self._factory = ingest_factory
        self._post = post_to_glib
        self._on_ingest_ended = on_ingest_ended

        # Reconnect bookkeeping, owned by the engine's watchdog (GLib thread only).
        self.state = ChannelState.CONNECTING
        self.attempt = 0
        self.attempt_started = 0.0
        self.retry_at: float | None = None
        self.disconnected_reported = False
        # Turns the probe counters into FPS on each watchdog tick.
        self.rates = RateMeter()

        self.tee = Gst.ElementFactory.make("tee", f"rawtee-{source_id}")
        # Sources stay warm without viewers (ADR-01); with no branch linked the tee must not error.
        self.tee.set_property("allow-not-linked", True)
        pipeline.add(self.tee)
        tee_sink = self.tee.get_static_pad("sink")
        self._tee_probes = [
            tee_sink.add_probe(Gst.PadProbeType.BUFFER, self._on_decoded),
            tee_sink.add_probe(Gst.PadProbeType.EVENT_DOWNSTREAM, self._on_event),
        ]
        self.tee.sync_state_with_parent()

    @property
    def ref(self) -> str:
        return source_ref(self.source_id, self.path, self.url)

    # ---- ingest lifecycle (GLib thread) ----------------------------------------------------------------

    def start_ingest(self) -> None:
        """Build a fresh ingest in front of the tee. Any previous one must be stopped first."""
        ingest = self._factory(self.url, self._settings, self._post)
        ingest.set_name(f"ingest-{self.source_id}-{self.attempt}")
        self._pipeline.add(ingest)
        parse = ingest.get_by_name("parse")
        if parse is not None:
            parse.get_static_pad("src").add_probe(Gst.PadProbeType.BUFFER, self._on_ingest)
        if ingest.get_static_pad("src").link(self.tee.get_static_pad("sink")) != Gst.PadLinkReturn.OK:
            self._pipeline.remove(ingest)
            raise RuntimeError(f"failed to link ingest of source {self.source_id} to its tee")
        self.ingest = ingest
        self.attempt_started = time.monotonic()
        ingest.sync_state_with_parent()

    def stop_ingest(self) -> None:
        """Remove the ingest without EOS so the tee and the TrackBins behind it never see end-of-stream."""
        ingest, self.ingest = self.ingest, None
        if ingest is None:
            return
        src = ingest.get_static_pad("src")
        peer = src.get_peer()
        if peer is not None:
            src.unlink(peer)
        # NULL from the GLib thread is bounded: rtspsrc/videotestsrc stop their tasks synchronously. A
        # decoder hung in native code would block here; the bridge heartbeat reports that (threading §6).
        ingest.set_state(Gst.State.NULL)
        self._pipeline.remove(ingest)

    def owns(self, obj: Gst.Object) -> bool:
        return obj is self.tee or (self.ingest is not None and obj.has_as_ancestor(self.ingest))

    # ---- branches ---------------------------------------------------------------------------------------

    def acquire_tee_pad(self) -> Gst.Pad:
        pad = self.tee.request_pad_simple("src_%u")
        if pad is None:
            raise RuntimeError(f"tee of source {self.source_id} refused a new src pad")
        return pad

    def release_tee_pad(self, pad: Gst.Pad) -> None:
        # tee serializes pad release against its streaming thread internally, so a branch can be detached
        # while frames flow without blocking siblings (stream doc §6.2).
        peer = pad.get_peer()
        if peer is not None:
            pad.unlink(peer)
        self.tee.release_request_pad(pad)

    def destroy(self) -> None:
        self.stop_ingest()
        self.tee.set_state(Gst.State.NULL)
        self._pipeline.remove(self.tee)
        # The probes hold bound methods of this SourceBin while it holds the tee: a cycle through C that
        # Python's GC cannot see, which kept every removed source's tee alive (same as TrackBin.dispose).
        tee_sink = self.tee.get_static_pad("sink")
        for probe_id in self._tee_probes:
            tee_sink.remove_probe(probe_id)
        self._tee_probes.clear()

    # ---- probes (streaming thread) ---------------------------------------------------------------------

    def _on_ingest(self, _pad: Gst.Pad, _info: Gst.PadProbeInfo) -> Gst.PadProbeReturn:
        self.counters.ingest_frames += 1
        return Gst.PadProbeReturn.OK

    def _on_decoded(self, _pad: Gst.Pad, _info: Gst.PadProbeInfo) -> Gst.PadProbeReturn:
        c = self.counters
        c.decoded_frames += 1
        c.last_frame = time.monotonic()
        return Gst.PadProbeReturn.OK

    def _on_event(self, _pad: Gst.Pad, info: Gst.PadProbeInfo) -> Gst.PadProbeReturn:
        event = info.get_event()
        if event.type == Gst.EventType.EOS:
            # rtspsrc sends EOS when the camera/server ends the session. Through the tee it would reach
            # every TrackBin and webrtcbin pad, which then refuse all data from the rebuilt ingest
            # (measured: frames never resumed after a MediaMTX publisher kick). The tee outlives every
            # ingest, so EOS stops here and the engine treats it as a failed attempt right away.
            if self._on_ingest_ended is not None:
                self._post(self._on_ingest_ended, self.source_id, self.attempt, "end of stream from camera")
            return Gst.PadProbeReturn.DROP
        if event.type == Gst.EventType.CAPS:
            s = event.parse_caps().get_structure(0)
            ok_w, w = s.get_int("width")
            ok_h, h = s.get_int("height")
            ok_f, num, den = s.get_fraction("framerate")
            if ok_w and ok_h:
                # A single reference swap: readers on the GLib thread see either the old or the new info.
                self.info = SourceInfo(w, h, num if ok_f else 0, den if ok_f and den else 1)
        return Gst.PadProbeReturn.OK
