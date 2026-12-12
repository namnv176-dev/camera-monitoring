"""Tunables of the media data plane (stream doc §4.3–§4.4, §6), read from MEDIA_* environment variables.

A frozen dataclass instead of fields on app.core.config.Settings: the media layer must stay a
self-contained package (it may move into a worker process, threading doc §7), and everything here has
a working default so the app wiring only has to construct MediaEngine(bridge).

The budget defaults are placeholders sized for a few 720p tracks per core; scripts/media/bench.py
measures the real ceiling on the target machine and these values should be set from its output.
"""

import dataclasses
import os
from dataclasses import dataclass

ENV_PREFIX = "MEDIA_"


@dataclass(frozen=True, slots=True)
class MediaSettings:
    # ---- ingest / decode ----
    decoder: str = "avdec_h264"
    decoder_threads: int = 2
    rtsp_protocols: str = "tcp"
    rtsp_latency_ms: int = 200
    # No decoded frame for this long => RECONNECTING. Also bounds the initial connect.
    no_frame_timeout_s: float = 5.0
    watchdog_interval_ms: int = 1000
    backoff_initial_s: float = 1.0
    backoff_max_s: float = 30.0
    # After this many failed attempts in a row the source is reported DISCONNECTED; retries continue at
    # backoff_max_s so a camera that comes back later is picked up without operator action.
    disconnected_after_attempts: int = 5

    # ---- encode ----
    encoder: str = "x264"  # x264 | va | auto
    encoder_threads: int = 2
    payload_type: int = 96
    # Ceiling negotiated in SDP; runtime resolution changes never renegotiate, so every config a track
    # may switch to must fit it (stream doc §5).
    h264_level: str = "4.0"
    force_key_unit_min_interval_s: float = 1.0
    track_stall_s: float = 3.0
    # A caps change that is not observed at the encoder output within this time is rolled back.
    reconfigure_timeout_s: float = 3.0
    # An offer without an answer for this long is abandoned so later changes can renegotiate.
    negotiation_timeout_s: float = 15.0
    # A connected session that receives nothing from the browser (no RTCP RR, transport-cc feedback or
    # DTLS) for this long is reported DISCONNECTED. ICE alone never notices a vanished peer quickly:
    # libnice keepalives are 25 s apart and need no reply. Browsers send RTCP about every second.
    session_silence_timeout_s: float = 6.0
    # Per-buffer probes on two pads per track; cheap, but bench can turn it off to measure the overhead.
    measure_encode_latency: bool = True
    min_bitrate_kbps: int = 100
    max_bitrate_kbps: int = 8000
    allowed_fps: tuple[int, ...] = (1, 5, 10, 15, 20, 25, 30)
    min_dimension: int = 32

    # ---- admission (stream doc §4.4) ----
    # Σ width*height*fps over active tracks. From scripts/media/bench.py (stream doc §9.3) on the target
    # i5-1145G7 with x264 and 4 warm 1080p sources: the last sustained points were ~430-440 Mpx/s
    # (8 x 1080p30 at 43% CPU, 32 x 720p15 at 78%; per-pixel cost rises with many small, scaled
    # tracks), and 16 x 1080p30 (857 Mpx/s) fell to 80% of target fps at 92% CPU. 400 Mpx/s keeps the
    # worst measured mix under ~75% CPU, leaving room for the control plane. Re-measure on new hardware.
    budget_pixel_rate: int = 400_000_000
    budget_bitrate_kbps: int = 200_000
    max_encoder_sessions: int = 64
    max_tracks_per_session: int = 16

    @classmethod
    def from_env(cls, environ: dict[str, str] | None = None, **overrides: object) -> "MediaSettings":
        env = os.environ if environ is None else environ
        values: dict[str, object] = {}
        # Only known fields are read; app.core.config.Settings owns the other MEDIA_* variables.
        for f in dataclasses.fields(cls):
            raw = env.get(ENV_PREFIX + f.name.upper())
            if raw is not None:
                values[f.name] = _coerce(f.type, raw, f.name)
        values.update(overrides)
        return cls(**values)


def _coerce(type_: object, raw: str, name: str) -> object:
    text = str(type_)
    try:
        if text in ("bool", "<class 'bool'>"):
            if raw.strip().lower() in ("1", "true", "yes", "on"):
                return True
            if raw.strip().lower() in ("0", "false", "no", "off"):
                return False
            raise ValueError("expected a boolean")
        if text in ("int", "<class 'int'>"):
            return int(raw)
        if text in ("float", "<class 'float'>"):
            return float(raw)
        if text.startswith("tuple"):
            return tuple(int(x) for x in raw.split(",") if x.strip())
    except ValueError as exc:
        raise ValueError(f"{ENV_PREFIX}{name.upper()}={raw!r}: {exc}") from exc
    return raw
