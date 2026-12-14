"""A session's ICE candidates never reach the client before its first offer.

A browser can only add a remote candidate to a peer connection that has applied the offer, and the
frontend creates its RTCPeerConnection when that offer arrives. Candidates that overtake the first offer
are dropped there, and webrtcbin gathers only once per session, so nothing ever replaces them: the
browser has no remote candidate, ICE stays `new`, and every tile ends in a negotiation timeout.

Candidates used to overtake the offer because they leave webrtcbin's thread straight for asyncio, while
the offer first waits for the GLib thread. Reproduced on the dev stack by reloading a 3x3 grid: nine
subscribes kept the GLib thread busy, and all 24 candidates reached the browser before the offer. The test
recreates that delay deterministically by holding the first offer back until gathering has finished.
"""

import time

import pytest

gi = pytest.importorskip("gi")
gi.require_version("GstWebRTC", "1.0")

from gi.repository import GLib, GstWebRTC  # noqa: E402

from app.core.enums import ChannelState  # noqa: E402
from app.media.events import (  # noqa: E402
    IceCandidateEvent,
    SdpOfferEvent,
    SessionStateEvent,
    SourceStateEvent,
    TrackConfig,
    TrackStateEvent,
)
from app.media.gst.session import PeerSession  # noqa: E402
from tests.media._gst_util import make_test_url, media_stack, new_source_id  # noqa: E402
from tests.media._util import eventually  # noqa: E402

LOW = TrackConfig(640, 360, 15, 500)
_GATHER_LIMIT_S = 3.0


def _delay_first_offer_until_gathered(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Publish each session's first offer only once webrtcbin has gathered every candidate.

    Stands in for a GLib thread that is busy with other subscribes when the offer is ready. Returns the
    sessions whose offer was actually held, so the test can check the delay took effect.
    """
    original = PeerSession._publish_offer  # noqa: SLF001
    held: list[str] = []

    def publish(self: PeerSession, revision: int, sdp_text: str) -> None:
        if self.session_id in held:
            original(self, revision, sdp_text)
            return
        held.append(self.session_id)
        deadline = time.monotonic() + _GATHER_LIMIT_S

        def poll() -> bool:
            state = self.webrtc.get_property("ice-gathering-state")
            if state != GstWebRTC.WebRTCICEGatheringState.COMPLETE and time.monotonic() < deadline:
                return GLib.SOURCE_CONTINUE
            original(self, revision, sdp_text)
            return GLib.SOURCE_REMOVE

        GLib.timeout_add(20, poll)

    monkeypatch.setattr(PeerSession, "_publish_offer", publish)
    return held


async def test_candidates_follow_the_first_offer_when_the_offer_is_late(monkeypatch):
    held = _delay_first_offer_until_gathered(monkeypatch)
    async with media_stack() as st:
        sid = new_source_id()
        await st.service.add_source(sid, make_test_url("ball", 1280, 720, 25))
        await eventually(lambda: st.of(SourceStateEvent, source_id=sid, state=ChannelState.CONNECTED), 5)
        await eventually(lambda: st.engine._sources[sid].info is not None, 5)  # noqa: SLF001

        sub = await st.service.subscribe("s1", sid, LOW)
        await eventually(lambda: st.of(SdpOfferEvent, session_id="s1"), _GATHER_LIMIT_S + 2)
        await eventually(lambda: st.of(TrackStateEvent, subscription_id=sub, state="ACTIVE"), 10)

        signals = [
            e for e in st.events if isinstance(e, SdpOfferEvent | IceCandidateEvent) and e.session_id == "s1"
        ]
        first_offer = next(i for i, e in enumerate(signals) if isinstance(e, SdpOfferEvent))
        early = [e.candidate for e in signals[:first_offer]]
        print(f"held={held} signals={len(signals)} candidates before the first offer={len(early)}")
        assert held == ["s1"]
        assert early == []
        assert any(isinstance(e, IceCandidateEvent) and e.candidate for e in signals[first_offer:])
        assert st.of(SessionStateEvent, session_id="s1", state="CONNECTED")
