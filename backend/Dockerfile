# Backend runtime with GStreamer + PyGObject.
#
# Ubuntu 24.04 rather than a python:* image: the media layer needs PyGObject and GStreamer typelibs,
# and the distro ships them built against each other (python3-gi + gir1.2-*). Installing pygobject
# from PyPI instead would need a compiler and girepository/cairo headers in the image, and its
# version would drift from the system typelibs it loads at runtime.
FROM ubuntu:24.04

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

# Plugins beyond what GstBridge itself needs (it only uses GLib) are installed now because this image
# is also the runtime for the MediaEngine graph: rtspsrc (good), webrtcbin + GstWebRTC/GstSdp typelibs
# (bad), x264enc (ugly), avdec_h264 (libav), ICE transport (nice).
RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates \
        python3.12 \
        python3-gi \
        gir1.2-glib-2.0 \
        gir1.2-gstreamer-1.0 \
        gir1.2-gst-plugins-base-1.0 \
        gir1.2-gst-plugins-bad-1.0 \
        gstreamer1.0-tools \
        gstreamer1.0-plugins-base \
        gstreamer1.0-plugins-good \
        gstreamer1.0-plugins-bad \
        gstreamer1.0-plugins-ugly \
        gstreamer1.0-libav \
        gstreamer1.0-nice \
    && rm -rf /var/lib/apt/lists/*

# Intel VA-API driver for the optional hardware encoder (MEDIA_ENCODER=va|auto). The `va` GStreamer plugin
# is already in plugins-bad but registers no elements without a driver. Its own layer so the plugin layer
# above stays cached. It is inert unless /dev/dri is mapped in (docker-compose.va.yml). Ubuntu's free iHD
# build exposes only the low-power (VDEnc) H.264 entrypoint, i.e. vah264lpenc; see app/media/gst/encoders.py.
RUN apt-get update && apt-get install -y --no-install-recommends \
        intel-media-va-driver \
        vainfo \
    && rm -rf /var/lib/apt/lists/*

COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /usr/local/bin/

# Pin uv to the distro interpreter (the one python3-gi is built for) and never download another.
# The venv lives outside /app so the dev bind mount of ./backend (which may contain a host .venv
# built for a different Python) does not shadow it.
ENV UV_PYTHON=/usr/bin/python3.12 \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_LINK_MODE=copy \
    PATH=/opt/venv/bin:$PATH

# --system-site-packages exposes the apt-installed `gi` module inside the venv; everything else
# still comes from uv.lock.
RUN uv venv --system-site-packages /opt/venv

WORKDIR /app

# Dependencies first so source edits do not invalidate this layer. The dev group is included because
# this image is also used to run pytest/ruff (make be-docker-test).
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --group dev --no-install-project

COPY . .

EXPOSE 8000
CMD ["uv", "run", "--no-sync", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", "8000"]
