"""Media layer: asyncio control plane <-> GLib/GStreamer data plane.

Design: docs/gstreamer_control_plane_threading.md. This package is imported lazily (only when
MEDIA_ENABLED is set) because bridge/engine need PyGObject, which only the Docker image provides.
errors, events and ops are pure Python and safe to import anywhere.
"""
