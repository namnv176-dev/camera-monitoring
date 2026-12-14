"""PeerSession: one webrtcbin = one browser RTCPeerConnection carrying N tracks (stream doc §5, ADR-03).

Server is always the offerer. Negotiation is serialized per session: at most one offer is waiting for
its answer; changes that arrive meanwhile set `dirty` and produce exactly one follow-up offer.

Sink pads are never released on unsubscribe. Releasing leaves the transceiver and m-line behind and the
next request creates a new one, so m-lines would grow with churn (spike T0.3). Instead a pad is parked and
the next track of the session reuses it: the m-line count is bounded by the peak number of concurrent
tracks, and the browser keeps its receiver (no new ontrack, stream doc §5).

A parked slot stays sendonly and simply carries no packets; each m-line is one continuous RTP stream
(fixed SSRC and timestamp offset, continued sequence numbers) across the tracks that use it. Flipping the
transceiver to inactive was tried and rejected: the receiving webrtcbin then deactivates the output of
that SSRC's chain but keeps the SSRC, so when the slot is reused the first packet hits a flushing pad, the
FLUSHING return stops the shared ICE source task, and every track of the session freezes without any
error (measured with the FakeBrowser). Keeping the direction also means unsubscribe needs no offer.
"""

import logging
import random
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from gi.repository import Gst, GstSdp, GstWebRTC

from app.media.events import IceCandidateEvent, SdpOfferEvent, SessionStateEvent

log = logging.getLogger(__name__)

PostToGlib = Callable[..., None]
PostEvent = Callable[[object], None]

_SENDONLY = GstWebRTC.WebRTCRTPTransceiverDirection.SENDONLY

_SESSION_STATE = {
    GstWebRTC.WebRTCPeerConnectionState.NEW: "NEW",
    GstWebRTC.WebRTCPeerConnectionState.CONNECTING: "NEGOTIATING",
    GstWebRTC.WebRTCPeerConnectionState.CONNECTED: "CONNECTED",
    GstWebRTC.WebRTCPeerConnectionState.DISCONNECTED: "DISCONNECTED",
    GstWebRTC.WebRTCPeerConnectionState.FAILED: "FAILED",
    GstWebRTC.WebRTCPeerConnectionState.CLOSED: "CLOSED",
}


@dataclass(slots=True)
class Slot:
    pad: Gst.Pad
    transceiver: GstWebRTC.WebRTCRTPTransceiver
    subscription_id: str | None = None
    # One RTP stream identity per m-line for the slot's lifetime, continued by every track parked into it.
    # A fresh random SSRC per TrackBin makes rtpbin on both ends allocate per-source state (RTPSource,
    # RTX storage, jitterbuffer) on every subscribe that only times out much later (measured: ~35 KB
    # retained per subscribe/unsubscribe cycle). Reusing the SSRC in turn requires the sequence number to
    # continue, or SRTP replay protection drops the new track's packets; RTP timestamps continue on their
    # own because they derive from the shared pipeline running time plus this fixed offset.
    # 0xFFFFFFFF / -1 are excluded: rtpbasepayload treats them as "pick a random value".
    ssrc: int = field(default_factory=lambda: random.randint(1, 0xFFFFFFFE))
    timestamp_offset: int = field(default_factory=lambda: random.randint(0, 0xFFFFFFFE))
    next_seqnum: int = field(default_factory=lambda: random.randint(0, 0xFFFF))


class PeerSession:
    def __init__(
        self,
        session_id: str,
        *,
        pipeline: Gst.Pipeline,
        post_to_glib: PostToGlib,
        post_event: PostEvent,
        negotiation_timeout_s: float,
        silence_timeout_s: float = 6.0,
        on_media_ready: Callable[[str], None] | None = None,
    ) -> None:
        self.session_id = session_id
        # Called on the GLib thread whenever more tracks may be able to send: on the first CONNECTED and
        # after every applied answer. The engine decides per track (see MediaEngine._open_gates).
        self._on_media_ready = on_media_ready
        self._pipeline = pipeline
        self._post = post_to_glib
        self._post_event = post_event
        self._negotiation_timeout_s = negotiation_timeout_s
        self._silence_timeout_s = silence_timeout_s
        # Liveness: monotonic time of the last packet from the browser, written by a probe on the
        # transport's nicesrc (streaming thread, a single float store) and read by the watchdog tick.
        self.last_inbound = 0.0
        self._silent = False
        self._inbound_probes: list[tuple[Gst.Pad, int]] = []
        self.slots: list[Slot] = []

        # Negotiation state (GLib thread only).
        self.revision = 0  # negotiation_revision of the latest offer
        self.answered_revision = 0
        self.phase = "idle"  # idle | creating | awaiting_answer
        self.phase_since = 0.0
        self.dirty = False
        self.offers_sent = 0
        self.closed = False
        self._stopped = False
        self.connection_state = "NEW"
        # True from the first CONNECTED on. CONNECTED needs both ICE and DTLS, and DTLS is what lifts
        # transportsendbin's RTP block; that block never comes back, so a later DISCONNECTED does not reset
        # this. The engine keeps TrackBin output gated until then.
        self.transport_ready = False
        # Candidates must not reach the client before the session's first offer: the browser can add a
        # remote candidate only to a peer connection that has applied an offer, so it drops earlier ones,
        # and webrtcbin gathers once per session, so nothing replaces them (ICE then stays `new` for good).
        # Gathering starts on set-local-description, but the offer then still waits for the GLib thread
        # while candidates leave webrtcbin's thread directly; a burst of subscribes (a page reload) delays
        # the offer enough for every candidate to overtake it. Until the first offer is out, candidates are
        # therefore routed through the GLib thread and held here.
        # `_offer_published` is read on webrtcbin's thread without a lock (a bool load is atomic under the
        # GIL). It is set only after the offer event is queued, so a candidate that sees True is queued
        # behind the offer; one that sees False takes the GLib path and is held or queued behind it.
        self._offer_published = False
        self._held_candidates: list[tuple[int, str]] = []

        self.webrtc = Gst.ElementFactory.make("webrtcbin", f"webrtc-{session_id}")
        if self.webrtc is None:
            raise RuntimeError("webrtcbin is not available")
        self.webrtc.set_property("bundle-policy", GstWebRTC.WebRTCBundlePolicy.MAX_BUNDLE)
        pipeline.add(self.webrtc)
        self.webrtc.connect("on-negotiation-needed", self._on_negotiation_needed)
        self.webrtc.connect("on-ice-candidate", self._on_ice_candidate)
        self.webrtc.connect("notify::connection-state", self._on_connection_state)
        self.webrtc.sync_state_with_parent()

    # ---- slots ------------------------------------------------------------------------------------------

    def acquire_slot(self, subscription_id: str) -> Slot:
        """A parked slot if one exists, otherwise a new sink pad (and transceiver/m-line)."""
        for slot in self.slots:
            if slot.subscription_id is None:
                slot.subscription_id = subscription_id
                return slot
        pad = self.webrtc.request_pad_simple("sink_%u")
        if pad is None:
            raise RuntimeError(f"webrtcbin of session {self.session_id} refused a new sink pad")
        transceiver = pad.get_property("transceiver")
        # One-way video server -> browser (stream doc §1.2).
        transceiver.set_property("direction", _SENDONLY)
        slot = Slot(pad, transceiver, subscription_id)
        self.slots.append(slot)
        return slot

    def park_slot(self, slot: Slot) -> None:
        """Keep the pad and m-line (still sendonly, now silent) for the next track of this session."""
        slot.subscription_id = None

    def active_tracks(self) -> int:
        return sum(1 for s in self.slots if s.subscription_id is not None)

    def owns(self, obj: Gst.Object) -> bool:
        return obj is self.webrtc or obj.has_as_ancestor(self.webrtc)

    # ---- negotiation (GLib thread) ------------------------------------------------------------------------

    def request_negotiation(self) -> None:
        if self.closed:
            return
        if self.phase != "idle":
            self.dirty = True
            return
        self.dirty = False
        self.phase = "creating"
        self.phase_since = time.monotonic()
        self.revision += 1
        revision = self.revision
        promise = Gst.Promise.new_with_change_func(self._on_offer_created, revision)
        self.webrtc.emit("create-offer", None, promise)

    def _on_offer_created(self, promise: Gst.Promise, revision: int) -> None:
        # webrtcbin thread. The reply and its SDP die with the promise, so copy the text before hopping.
        reply = promise.get_reply()
        if reply is None or reply.has_field("error"):
            err = reply.get_value("error") if reply is not None else None
            self._post(self._offer_failed, revision, str(err.message if err else "no reply"))
            return
        text = reply.get_value("offer").sdp.as_text()
        self._post(self._set_local, revision, text)

    def _offer_failed(self, revision: int, message: str) -> None:
        if revision != self.revision:
            return
        log.error("create-offer failed for session %s: %s", self.session_id, message)
        self.phase = "idle"
        self._post_event(
            SessionStateEvent(self.session_id, "FAILED", message=f"create-offer failed: {message}")
        )

    def _set_local(self, revision: int, sdp_text: str) -> None:
        if self.closed or revision != self.revision:
            return
        offer = _description(GstWebRTC.WebRTCSDPType.OFFER, sdp_text)
        promise = Gst.Promise.new_with_change_func(self._on_local_set, revision, sdp_text)
        self.webrtc.emit("set-local-description", offer, promise)

    def _on_local_set(self, _promise: Gst.Promise, revision: int, sdp_text: str) -> None:
        self._post(self._publish_offer, revision, sdp_text)

    def _publish_offer(self, revision: int, sdp_text: str) -> None:
        if self.closed or revision != self.revision:
            return
        mids = _offer_mids(sdp_text)
        mapping: dict[str, str] = {}
        for index, slot in enumerate(self.slots):
            if slot.subscription_id is None:
                continue
            # The MID is read, never derived from the pad name (stream doc §5). webrtcbin 1.24 fills
            # transceiver.mid only once an answer is applied, so for a first offer the offer's own m-lines
            # are the source: their order is the transceiver order, which is the slot order because this
            # side always offers and never releases a sink pad.
            mid = slot.transceiver.get_property("mid") or (mids[index] if index < len(mids) else None)
            if mid is not None:
                mapping[slot.subscription_id] = mid
        self.phase = "awaiting_answer"
        self.phase_since = time.monotonic()
        self.offers_sent += 1
        self._post_event(SdpOfferEvent(self.session_id, sdp_text, mapping, revision))
        if not self._offer_published:
            held, self._held_candidates = self._held_candidates, []
            for mline_index, candidate in held:
                self._post_event(IceCandidateEvent(self.session_id, mline_index, candidate))
            self._offer_published = True

    def set_remote_description(self, sdp_text: str, negotiation_revision: int) -> bool:
        """Apply the browser's answer. Returns False (and changes nothing) for a stale revision."""
        if self.closed or self.phase != "awaiting_answer" or negotiation_revision != self.revision:
            log.info(
                "ignoring answer rev %s for session %s (current rev %s, phase %s)",
                negotiation_revision,
                self.session_id,
                self.revision,
                self.phase,
            )
            return False
        answer = _description(GstWebRTC.WebRTCSDPType.ANSWER, sdp_text)
        promise = Gst.Promise.new_with_change_func(self._on_remote_set, negotiation_revision)
        self.webrtc.emit("set-remote-description", answer, promise)
        return True

    def _on_remote_set(self, _promise: Gst.Promise, revision: int) -> None:
        self._post(self._negotiation_done, revision)

    def _negotiation_done(self, revision: int) -> None:
        if self.closed or revision != self.revision:
            return
        self.answered_revision = revision
        self.phase = "idle"
        if self._on_media_ready is not None:
            self._on_media_ready(self.session_id)
        if self.dirty:
            self.request_negotiation()

    def check_timeout(self, now: float) -> bool:
        """Abandon an offer that never got an answer so later changes are not stuck behind it."""
        if self.phase == "idle" or now - self.phase_since < self._negotiation_timeout_s:
            return False
        log.warning("session %s: no answer for offer rev %s; re-offering", self.session_id, self.revision)
        self.phase = "idle"
        self.dirty = False
        self.request_negotiation()
        return True

    def add_ice_candidate(self, mline_index: int, candidate: str) -> None:
        if not self.closed:
            self.webrtc.emit("add-ice-candidate", mline_index, candidate)

    def stop(self) -> None:
        """Set webrtcbin to NULL; idempotent. Split from close() so the engine can stop the transport
        before the TrackBins feeding it (see MediaEngine._close_session)."""
        if self._stopped:
            return
        self._stopped = True
        self.webrtc.set_state(Gst.State.NULL)

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        self._held_candidates.clear()
        self.stop()
        # The probes hold a bound method of this object: drop them so the cycle through C is broken.
        for pad, probe_id in self._inbound_probes:
            pad.remove_probe(probe_id)
        self._inbound_probes.clear()
        self._pipeline.remove(self.webrtc)
        self._post_event(SessionStateEvent(self.session_id, "CLOSED"))

    # ---- signals (webrtcbin threads) -------------------------------------------------------------------

    def _on_negotiation_needed(self, _webrtc: Gst.Element) -> None:
        self._post(self._negotiation_needed)

    def _negotiation_needed(self) -> None:
        # The engine already requests an offer for every graph change it makes, and its own `dirty` flag
        # covers changes during an in-flight offer. This signal usually echoes such a change while that
        # offer is being created; honoring it then costs one redundant offer/answer round per change
        # (measured: 3 offers per subscribe+unsubscribe instead of 2). webrtcbin re-evaluates the need
        # when signaling returns to stable, so a genuine need it detects mid-negotiation is not lost.
        if self.phase == "idle":
            self.request_negotiation()

    def _on_ice_candidate(self, _webrtc: Gst.Element, mline_index: int, candidate: str) -> None:
        # Pure data, no graph work: straight to asyncio (threading doc §4.2) once the first offer is out;
        # before that, through the GLib thread so it cannot overtake the offer (see _offer_published).
        if self._offer_published:
            self._post_event(IceCandidateEvent(self.session_id, mline_index, candidate))
        else:
            self._post(self._candidate_before_offer, mline_index, candidate)

    def _candidate_before_offer(self, mline_index: int, candidate: str) -> None:
        if self.closed:
            return
        if self._offer_published:  # the offer went out while this candidate waited for the GLib thread
            self._post_event(IceCandidateEvent(self.session_id, mline_index, candidate))
        else:
            self._held_candidates.append((mline_index, candidate))

    def _on_connection_state(self, webrtc: Gst.Element, _pspec: object) -> None:
        state = _SESSION_STATE.get(webrtc.get_property("connection-state"), "NEW")
        self._post(self._set_connection_state, state)

    def _set_connection_state(self, state: str, message: str | None = None) -> None:
        if state != self.connection_state and not self.closed:
            self.connection_state = state
            self._post_event(SessionStateEvent(self.session_id, state, message=message))
        if state == "CONNECTED" and not self.closed:
            self._watch_inbound()
            if not self.transport_ready:
                self.transport_ready = True
                if self._on_media_ready is not None:
                    self._on_media_ready(self.session_id)

    # ---- liveness (GLib thread, except the probe) --------------------------------------------------------

    def _watch_inbound(self) -> None:
        """Count packets arriving from the browser; the transport exists once ICE has connected."""
        if self._inbound_probes:
            return
        self.last_inbound = time.monotonic()
        it = self.webrtc.iterate_recurse()
        while True:
            res, element = it.next()
            if res != Gst.IteratorResult.OK:
                break
            factory = element.get_factory()
            if factory is not None and factory.get_name() == "nicesrc":
                pad = element.get_static_pad("src")
                probe = pad.add_probe(
                    Gst.PadProbeType.BUFFER | Gst.PadProbeType.BUFFER_LIST, self._on_inbound
                )
                self._inbound_probes.append((pad, probe))

    def _on_inbound(self, _pad: Gst.Pad, _info: Gst.PadProbeInfo) -> Gst.PadProbeReturn:
        self.last_inbound = time.monotonic()
        return Gst.PadProbeReturn.OK

    def check_liveness(self, now: float) -> None:
        if self.closed or not self._inbound_probes:
            return
        silent_for = now - self.last_inbound
        if not self._silent and silent_for > self._silence_timeout_s:
            self._silent = True
            self._set_connection_state(
                "DISCONNECTED", f"no packets from the peer for {silent_for:.1f}s (RTCP/DTLS silent)"
            )
        elif self._silent and silent_for <= self._silence_timeout_s:
            self._silent = False
            self._set_connection_state("CONNECTED", "peer packets resumed")


def _offer_mids(sdp_text: str) -> list[str | None]:
    """a=mid of each m-section, in m-line order (None for a section without one)."""
    mids: list[str | None] = []
    for line in sdp_text.splitlines():
        if line.startswith("m="):
            mids.append(None)
        elif line.startswith("a=mid:") and mids:
            mids[-1] = line[len("a=mid:") :].strip()
    return mids


def _description(kind: GstWebRTC.WebRTCSDPType, text: str) -> GstWebRTC.WebRTCSessionDescription:
    res, msg = GstSdp.SDPMessage.new_from_text(text)
    if res != GstSdp.SDPResult.OK:
        raise ValueError("invalid SDP")
    return GstWebRTC.WebRTCSessionDescription.new(kind, msg)
