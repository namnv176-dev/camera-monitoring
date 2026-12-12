# ruff: noqa  -- throwaway M0 spike script, kept as evidence for docs §8; not production code.
"""T0.3 + T0.5 spikes over an in-process webrtcbin loopback.

T0.3: add 2 tracks -> negotiate; release one sink pad -> renegotiate; add one again. Record m-lines,
      MIDs and directions at each step, and whether media keeps flowing on the surviving track.
T0.5: which profile-level-id ends up in the offer, can it be pinned (x264 level option), does 1080p30
      decode, and does a mid-stream resolution change through webrtcbin trigger renegotiation.
"""

import sys

import gi

gi.require_version("Gst", "1.0")
from gi.repository import GLib, Gst  # noqa: E402

from loopback import Receiver, Sender, m_lines, pump, track_desc, wait_for  # noqa: E402


def setup():
    pipe = Gst.Pipeline.new("spike")
    recv = Receiver(pipe)
    send = Sender(pipe, recv)
    pipe.set_state(Gst.State.PLAYING)
    return pipe, send, recv


def dump(title, send):
    print(f"  [{title}] offers={len(send.offers)} transceivers={send.mids()}")
    if send.offers:
        for m in m_lines(send.offers[-1]):
            print(f"      {m}")


def spike_lifecycle(ctx) -> None:
    print("=== T0.3 transceiver lifecycle")
    pipe, send, recv = setup()
    b1, p1 = send.add_track(track_desc("ball", 640, 360, 15))
    b2, p2 = send.add_track(track_desc("smpte", 320, 240, 10))
    ok = wait_for(ctx, lambda: len(recv.frames) >= 2 and all(len(v) > 5 for v in recv.frames.values()), 10)
    print(f"  2 tracks flowing: {ok}; per-mid fps={ {m: recv.stats(m)[0] for m in recv.frames} }")
    dump("after add 2", send)

    mid2 = p2.get_property("transceiver").get_property("mid")
    # Remove track 2: unlink, release the request pad, drop the bin.
    b2.set_state(Gst.State.NULL)
    b2.get_static_pad("src").unlink(p2)
    send.webrtc.release_request_pad(p2)
    pipe.remove(b2)
    n_offers = len(send.offers)
    pump(ctx, 3)
    print(f"  after release: new offer fired automatically: {len(send.offers) > n_offers}")
    dump("after release", send)
    fps_mid2_after = recv.stats(mid2, 1.0)[0]
    mid1 = p1.get_property("transceiver").get_property("mid")
    print(
        f"  released mid={mid2} fps(last 1s)={fps_mid2_after:.1f}; surviving mid={mid1} fps={recv.stats(mid1)[0]:.1f}"
    )

    # Force a renegotiation explicitly to see what the m-line becomes.
    send._negotiate()
    wait_for(ctx, lambda: len(send.offers) > n_offers and not send.negotiating, 5)
    dump("after explicit renegotiate", send)

    b3, p3 = send.add_track(track_desc("snow", 320, 180, 5))
    wait_for(ctx, lambda: not send.negotiating and len(send.offers) > n_offers + 1, 5)
    pump(ctx, 3)
    mid3 = p3.get_property("transceiver").get_property("mid")
    print(
        f"  re-added track mid={mid3} fps={recv.stats(mid3)[0]:.1f}, surviving fps={recv.stats(mid1)[0]:.1f}"
    )
    dump("after re-add", send)
    pipe.set_state(Gst.State.NULL)


def spike_level(ctx) -> None:
    print("=== T0.5 H.264 level + resolution change via webrtcbin")
    variants = (
        ("x264 default, no plid", "", ""),
        ("rtp caps plid=42e028", "", ",profile-level-id=(string)42e028,packetization-mode=(string)1"),
    )
    for label, extra, rtp_extra in variants:
        pipe, send, recv = setup()
        b, p = send.add_track(track_desc("ball", 640, 360, 15, extra_enc=extra, rtp_extra=rtp_extra))
        wait_for(ctx, lambda: len(recv.frames) >= 1 and all(len(v) > 5 for v in recv.frames.values()), 10)
        mid = p.get_property("transceiver").get_property("mid")
        plid = [ln for ln in send.offers[-1].splitlines() if ln.startswith("a=fmtp")]
        print(f"  [{label}] first frame ok: {bool(recv.frames.get(mid))} size={recv.stats(mid)[1]}")
        print(f"  [{label}] offer: {plid}")
        n_off = len(send.offers)
        # Change to 1080p30 mid-stream on the same transceiver.
        cf = b.get_by_name("cf")
        # The test source is 640x360; videoconvertscale upscales here only to exercise a 1080p30 encode.
        cf.set_property(
            "caps", Gst.Caps.from_string("video/x-raw,format=I420,width=1920,height=1080,framerate=30/1")
        )
        pump(ctx, 3)
        fps, size = recv.stats(mid, 2.0)
        pay_caps = b.get_by_name("pay").get_static_pad("src").get_current_caps().to_string()
        plid_now = [kv for kv in pay_caps.split(", ") if kv.startswith("profile-level-id")]
        print(
            f"  [{label}] after change to 1080p30: recv size={size} fps={fps:.1f} "
            f"renegotiations={len(send.offers) - n_off} payloader {plid_now}"
        )
        pipe.set_state(Gst.State.NULL)


def main() -> int:
    Gst.init(None)
    ctx = GLib.MainContext.default()
    spike_lifecycle(ctx)
    spike_level(ctx)
    return 0


if __name__ == "__main__":
    sys.exit(main())
