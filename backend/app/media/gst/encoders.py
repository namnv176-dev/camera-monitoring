"""Pluggable H.264 encoders for TrackBin (stream doc §4.2, M6 of the implementation plan).

An encoder is a short chain of elements between the TrackBin's raw capsfilter and h264parse. It owns
the properties that differ between implementations (names, units, runtime mutability), so TrackBin
never assumes x264enc property names (stream doc §4.2 notes).
"""

import logging
import os
from typing import Protocol

from gi.repository import Gst

from app.media.config import MediaSettings
from app.media.events import TrackConfig

log = logging.getLogger(__name__)

VA_RENDER_NODE = "/dev/dri/renderD128"


class Encoder(Protocol):
    name: str
    # True if the encoder reinitializes by itself when its input caps change while PLAYING. x264enc does
    # (spike T0.2); an encoder that does not needs TrackBin.swap_encoder (stream doc §6.3).
    supports_caps_change: bool
    # Pixel format the TrackBin's converter produces for this encoder, so the conversion happens once
    # in videoconvertscale (which also scales) rather than in a second converter or not at all.
    raw_format: str
    # False if upstream force-key-unit (browser PLI) does not produce an IDR; recovery then waits for the
    # next GOP keyframe.
    honors_force_key_unit: bool

    def build(self, config: TrackConfig) -> list[Gst.Element]: ...
    def set_bitrate(self, elements: list[Gst.Element], kbps: int) -> None: ...


class X264Encoder:
    name = "x264"
    supports_caps_change = True
    raw_format = "I420"
    honors_force_key_unit = True

    def __init__(self, settings: MediaSettings) -> None:
        self._s = settings

    def build(self, config: TrackConfig) -> list[Gst.Element]:
        enc = _make("x264enc")
        Gst.util_set_object_arg(enc, "tune", "zerolatency")
        Gst.util_set_object_arg(enc, "speed-preset", "ultrafast")
        # Many encoders run concurrently (one per track); x264's default thread pool per encoder would
        # oversubscribe the CPU (stream doc §4.2 notes).
        enc.set_property("threads", self._s.encoder_threads)
        enc.set_property("bframes", 0)
        # key-int-max is not mutable in PLAYING; a 2 s GOP at the initial FPS. Joins and losses are covered
        # by PLI -> force-key-unit, so a longer GOP after an FPS drop only matters for passive recovery.
        enc.set_property("key-int-max", max(1, 2 * config.fps))
        enc.set_property("bitrate", config.bitrate_kbps)
        _set_min_force_key_unit_interval(enc, self._s)
        return [enc]

    def set_bitrate(self, elements: list[Gst.Element], kbps: int) -> None:
        # x264enc.bitrate is GST_PARAM_MUTABLE_PLAYING (verified by scripts/media/check_env.py).
        elements[-1].set_property("bitrate", kbps)


class VaH264Encoder:
    """Intel/AMD VA-API encoder (gst-plugins-bad `va`). Needs /dev/dri and a VA driver in the container.

    Experimental: measured on a Gen12 iGPU (iHD 24.1, Ubuntu's free build, no HuC firmware loaded) it
    falls short of the per-track contract in three ways (stream doc §8): only `cqp` rate control (no
    bitrate target), force-key-unit is ignored (PLI cannot produce an IDR), and output pauses ~3 s after
    a resolution change. `auto` therefore only picks it where it offers a bitrate-targeting mode.
    """

    name = "va"
    # The encoder reinitializes on new input caps (spike caps_change_va.py: new size after 20-71 ms).
    supports_caps_change = True
    # Measured: 10 PLI/s with no rate limit still gave only the GOP keyframes.
    honors_force_key_unit = False
    # VA encoders accept system memory only as NV12 (they upload it themselves).
    raw_format = "NV12"

    def __init__(self, settings: MediaSettings) -> None:
        self._s = settings
        self._factory = va_h264_factory() or "vah264enc"
        self._rate_control = _pick_rate_control(self._factory)
        if self._rate_control is None:
            log.warning("%s has no cbr/vbr rate control here; tracks will ignore bitrate_kbps", self._factory)

    def build(self, config: TrackConfig) -> list[Gst.Element]:
        enc = _make(self._factory)
        if self._rate_control is not None:
            Gst.util_set_object_arg(enc, "rate-control", self._rate_control)
            enc.set_property("bitrate", config.bitrate_kbps)
        enc.set_property("key-int-max", max(1, 2 * config.fps))
        enc.set_property("b-frames", 0)
        _set_min_force_key_unit_interval(enc, self._s)
        return [enc]

    def set_bitrate(self, elements: list[Gst.Element], kbps: int) -> None:
        # In cqp mode the property exists but is ignored; skipping it keeps the no-op explicit.
        if self._rate_control is not None:
            elements[-1].set_property("bitrate", kbps)


def make_encoder(settings: MediaSettings) -> Encoder:
    choice = settings.encoder.lower()
    if choice == "x264":
        return X264Encoder(settings)
    if choice == "va":
        if not va_available():
            raise RuntimeError("MEDIA_ENCODER=va but no VA H.264 encoder or render node is available")
        return VaH264Encoder(settings)
    if choice == "auto":
        factory = va_h264_factory() if va_available() else None
        if factory is not None and _pick_rate_control(factory) is not None:
            return VaH264Encoder(settings)
        log.info("VA-API encoder unavailable or without bitrate control; using x264")
        return X264Encoder(settings)
    raise ValueError(f"unknown encoder {settings.encoder!r} (expected x264, va or auto)")


def va_available() -> bool:
    # The `va` plugin only registers elements for devices it could open, so the factory lookup already
    # implies a working driver; the render-node check gives a clearer reason in the common Docker case.
    return os.path.exists(VA_RENDER_NODE) and va_h264_factory() is not None


def va_h264_factory() -> str | None:
    # vah264enc wraps the full (shader-assisted) entrypoint, vah264lpenc the low-power fixed-function one
    # (VDEnc). Which exists depends on the GPU and driver build: Ubuntu's free iHD driver ships only
    # VDEnc on Gen12, while the non-free build adds both. Both take the same properties for our use, so
    # the first one present wins.
    for factory in ("vah264enc", "vah264lpenc"):
        if Gst.ElementFactory.find(factory) is not None:
            return factory
    return None


def _pick_rate_control(factory: str) -> str | None:
    # The va plugin builds the rate-control enum per device from what the driver reports; VDEnc bitrate
    # control needs HuC firmware, and without it only "cqp" is listed. Bitrate per track is part of the
    # contract (stream doc §4.3), so cbr (steady for WebRTC pacing) is preferred over vbr.
    enc = Gst.ElementFactory.make(factory)
    pspec = enc.find_property("rate-control") if enc is not None else None
    if pspec is None:
        return None
    nicks = {v.value_nick for v in pspec.enum_class.__enum_values__.values()}
    return next((mode for mode in ("cbr", "vbr") if mode in nicks), None)


def _set_min_force_key_unit_interval(enc: Gst.Element, settings: MediaSettings) -> None:
    # GstVideoEncoder (1.18+) drops force-key-unit requests closer than this interval: browsers send PLI
    # on every loss burst, and each honoured PLI is an IDR-sized bitrate spike (stream doc §4.2 notes).
    if enc.find_property("min-force-key-unit-interval") is not None:
        enc.set_property(
            "min-force-key-unit-interval", int(settings.force_key_unit_min_interval_s * Gst.SECOND)
        )


def _make(factory: str, name: str | None = None) -> Gst.Element:
    el = Gst.ElementFactory.make(factory, name)
    if el is None:
        raise RuntimeError(f"GStreamer element {factory!r} is not available")
    return el
