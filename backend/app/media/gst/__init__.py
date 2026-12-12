"""Engine-private GStreamer building blocks (SourceBin, TrackBin, PeerSession, encoders, ingest).

Only MediaEngine and the modules in this package may import Gst (threading doc §4.2); the boundary is
enforced by tests/media/test_import_boundaries.py. Everything here runs on the GLib thread except the
pad-probe and signal callbacks, which follow threading doc §3.2 rule 4: copy arguments, post, return.
"""

import gi

gi.require_version("Gst", "1.0")
gi.require_version("GstVideo", "1.0")
gi.require_version("GstWebRTC", "1.0")
gi.require_version("GstSdp", "1.0")
