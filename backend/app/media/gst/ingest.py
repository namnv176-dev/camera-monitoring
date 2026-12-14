"""Ingest chains: the replaceable front half of a SourceBin (everything before the Raw Tee).

An ingest is a Gst.Bin with one always-present ghost src pad that outputs decoded raw video. It is
rebuilt on every reconnect or URL change while the tee behind it stays (validated in spike T0.4), so it
must never send EOS downstream: the engine removes it by unlinking and setting it to NULL.

Optional child named "parse": its src pad is where the SourceBin counts ingest (pre-decode) frames.
"""

import logging
from collections.abc import Callable
from urllib.parse import parse_qs, urlsplit

from gi.repository import Gst

from app.media.config import MediaSettings
from app.media.logfmt import redact_url

log = logging.getLogger(__name__)

# Hop from a streaming thread to the GLib thread (GstBridge.run_on_glib).
PostToGlib = Callable[..., None]
IngestFactory = Callable[[str, MediaSettings, PostToGlib], Gst.Bin]


def default_ingest_factory(url: str, settings: MediaSettings, post_to_glib: PostToGlib) -> Gst.Bin:
    scheme = urlsplit(url).scheme.lower()
    if scheme in ("rtsp", "rtsps", "rtspt"):
        return build_rtsp_ingest(url, settings, post_to_glib)
    if scheme == "test":
        return build_test_ingest(url)
    raise ValueError(f"unsupported source URL scheme {scheme!r}")


def build_rtsp_ingest(url: str, settings: MediaSettings, post_to_glib: PostToGlib) -> Gst.Bin:
    """rtspsrc -> rtph264depay -> h264parse -> decoder, H.264 video only (stream doc §4.1)."""
    bin_ = Gst.Bin.new(None)
    src = _make("rtspsrc")
    src.set_property("location", url)
    src.set_property("latency", settings.rtsp_latency_ms)
    # Drop packets that would arrive later than the jitter-buffer latency instead of building delay
    # (ADR-09: prefer latency over completeness).
    src.set_property("drop-on-latency", True)
    Gst.util_set_object_arg(src, "protocols", settings.rtsp_protocols)

    depay = _make("rtph264depay")
    parse = _make("h264parse", "parse")
    decoder = _make(settings.decoder, "decoder")
    if decoder.find_property("max-threads") is not None:
        # Frame threading delays output by one frame per thread; a small fixed count bounds both the
        # added latency and the thread count when many sources decode in one process.
        decoder.set_property("max-threads", settings.decoder_threads)
    for el in (src, depay, parse, decoder):
        bin_.add(el)
    if not (depay.link(parse) and parse.link(decoder)):
        raise RuntimeError("failed to link the RTSP ingest chain")
    bin_.add_pad(Gst.GhostPad.new("src", decoder.get_static_pad("src")))

    depay_sink = depay.get_static_pad("sink")

    def on_pad_added(_src: Gst.Element, pad: Gst.Pad) -> None:
        # Streaming thread. Only the first H.264 video stream is used; audio/metadata pads stay unlinked
        # (rtspsrc tolerates that per stream).
        caps = pad.get_current_caps() or pad.query_caps(None)
        st = caps.get_structure(0) if caps and caps.get_size() else None
        if st is None or st.get_string("media") != "video" or st.get_string("encoding-name") != "H264":
            return
        # A buffer pushed into a still-unlinked pad returns NOT_LINKED and kills the stream (spike
        # findings), so block here and link on the GLib thread (threading doc rule 4).
        probe_id = pad.add_probe(Gst.PadProbeType.BLOCK_DOWNSTREAM, _keep_blocked)
        post_to_glib(_link_and_unblock, pad, depay_sink, probe_id, redact_url(url))

    src.connect("pad-added", on_pad_added)
    return bin_


def _keep_blocked(_pad: Gst.Pad, _info: Gst.PadProbeInfo) -> Gst.PadProbeReturn:
    return Gst.PadProbeReturn.OK


def _link_and_unblock(pad: Gst.Pad, sink: Gst.Pad, probe_id: int, url: str) -> None:
    if not sink.is_linked():
        result = pad.link(sink)
        if result != Gst.PadLinkReturn.OK:
            log.warning("rtspsrc pad %s link failed: %s url=%s", pad.get_name(), result.value_nick, url)
    pad.remove_probe(probe_id)


def build_test_ingest(url: str, *, pattern: str | None = None) -> Gst.Bin:
    """test://<pattern>?width=..&height=..&fps=..: a live synthetic camera for tests, harness and bench.

    The valve lets tests simulate a camera that stops sending frames without an error (the watchdog
    path) by setting drop=true on the element named "valve".
    """
    parts = urlsplit(url)
    q = {k: v[-1] for k, v in parse_qs(parts.query).items()}
    pattern = pattern or parts.netloc or "smpte"
    w, h, fps = int(q.get("width", 1280)), int(q.get("height", 720)), int(q.get("fps", 25))
    bin_ = Gst.Bin.new(None)
    src = _make("videotestsrc")
    src.set_property("is-live", True)
    Gst.util_set_object_arg(src, "pattern", pattern)
    caps = _make("capsfilter")
    caps.set_property("caps", Gst.Caps.from_string(f"video/x-raw,width={w},height={h},framerate={fps}/1"))
    valve = _make("valve", "valve")
    valve.set_property("drop", q.get("stalled", "0") == "1")
    for el in (src, caps, valve):
        bin_.add(el)
    if not (src.link(caps) and caps.link(valve)):
        raise RuntimeError("failed to link the test ingest chain")
    bin_.add_pad(Gst.GhostPad.new("src", valve.get_static_pad("src")))
    return bin_


def _make(factory: str, name: str | None = None) -> Gst.Element:
    el = Gst.ElementFactory.make(factory, name)
    if el is None:
        raise RuntimeError(f"GStreamer element {factory!r} is not available")
    return el
