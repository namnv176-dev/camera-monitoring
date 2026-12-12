"""Track Config Policy (stream doc §4.3): turn a requested TrackConfig into one the graph can serve.

Pure Python so every rule is unit-testable without GStreamer. The order of the rules matters:
codec check -> derive missing dimension -> clamp to source -> clamp to camera ceiling -> clamp to H.264
level (frame size) -> FPS (camera ceiling, source, level throughput, then snap) -> even dimensions -> bitrate.
"""

import math
from dataclasses import dataclass, replace

from app.media.config import MediaSettings
from app.media.errors import InvalidTrackConfigError
from app.media.events import TrackConfig

SUPPORTED_CODECS = ("H264",)


@dataclass(frozen=True, slots=True)
class SourceInfo:
    """Native format of a source, read from the decoder's negotiated caps."""

    width: int
    height: int
    fps_num: int
    fps_den: int

    @property
    def fps(self) -> float:
        return self.fps_num / self.fps_den if self.fps_den else 0.0


@dataclass(frozen=True, slots=True)
class H264Level:
    name: str
    level_idc: int
    max_mbps: int  # macroblocks per second (ITU-T H.264 Table A-1)
    max_fs: int  # macroblocks per frame

    @property
    def profile_level_id(self) -> str:
        # Constrained Baseline: profile_idc 0x42 with constraint_set0+1 (0xe0) is what every browser
        # decodes in hardware and software; the level byte is the negotiated ceiling.
        return f"42e0{self.level_idc:02x}"


H264_LEVELS = {
    "3.0": H264Level("3.0", 30, 40_500, 1_620),
    "3.1": H264Level("3.1", 31, 108_000, 3_600),
    "3.2": H264Level("3.2", 32, 216_000, 5_120),
    "4.0": H264Level("4.0", 40, 245_760, 8_192),
    "4.1": H264Level("4.1", 41, 245_760, 8_192),
    "4.2": H264Level("4.2", 42, 522_240, 8_704),
    "5.0": H264Level("5.0", 50, 589_824, 22_080),
    "5.1": H264Level("5.1", 51, 983_040, 36_864),
}

# UI defaults only (stream doc §4.3); explicit parameters are accepted as long as they pass the policy.
PRESETS = {
    "LOW": TrackConfig(width=640, height=360, fps=5, bitrate_kbps=400),
    "MEDIUM": TrackConfig(width=1280, height=720, fps=15, bitrate_kbps=1200),
    "HIGH": TrackConfig(width=1920, height=1080, fps=30, bitrate_kbps=2500),
}

_DEFAULT_ASPECT = 16 / 9


def level_for(settings: MediaSettings) -> H264Level:
    try:
        return H264_LEVELS[settings.h264_level]
    except KeyError as exc:
        raise ValueError(f"unsupported H.264 level {settings.h264_level!r}") from exc


def macroblocks(width: int, height: int) -> int:
    return math.ceil(width / 16) * math.ceil(height / 16)


class TrackConfigPolicy:
    def __init__(self, settings: MediaSettings) -> None:
        self._s = settings
        self.level = level_for(settings)

    def normalize(self, req: TrackConfig, source: SourceInfo | None) -> TrackConfig:
        """Return the effective config. Raises InvalidTrackConfigError only when nothing can be served."""
        codec = req.codec.upper()
        if codec not in SUPPORTED_CODECS:
            raise InvalidTrackConfigError(f"codec {req.codec!r} is not supported (supported: H264)")

        width, height = self._derive_dimensions(req.width, req.height, source)
        if source is not None and source.width > 0 and source.height > 0:
            # Never upscale: scale both sides by the same factor so the requested aspect is kept.
            factor = min(1.0, source.width / width, source.height / height)
            width, height = width * factor, height * factor
        if req.max_width > 0 and req.max_height > 0:
            # Camera ceiling: fit inside the box by one factor, like the source clamp, so a 4:3 source
            # under a 16:9 ceiling stays 4:3 rather than being stretched to the box.
            factor = min(1.0, req.max_width / width, req.max_height / height)
            width, height = width * factor, height * factor

        # Frame-size ceiling of the negotiated level (e.g. 4.0 caps a frame at 8192 MB ~ 2048x1024ish).
        mbs = macroblocks(math.ceil(width), math.ceil(height))
        if mbs > self.level.max_fs:
            factor = math.sqrt(self.level.max_fs / mbs)
            width, height = width * factor, height * factor
        width, height = self._even(width), self._even(height)
        # Rounding up macroblocks can still overshoot by one row/column; shrink until it fits.
        while macroblocks(width, height) > self.level.max_fs:
            width, height = self._even(width - 16), self._even(height - 9)

        requested_fps = min(req.fps, req.max_fps) if req.max_fps > 0 else req.fps
        fps = self._fps(requested_fps, source, macroblocks(width, height))
        bitrate = self._bitrate(req.bitrate_kbps, width, height, fps)
        # The ceiling is dropped from the result: the engine compares effective configs to skip no-op
        # changes, and a ceiling that moved without changing the output must stay a no-op.
        return replace(
            req,
            width=width,
            height=height,
            fps=fps,
            bitrate_kbps=bitrate,
            codec=codec,
            max_width=0,
            max_height=0,
            max_fps=0,
        )

    # ---- rules -----------------------------------------------------------------------------------

    def _derive_dimensions(self, width: int, height: int, source: SourceInfo | None) -> tuple[float, float]:
        if width < 0 or height < 0:
            raise InvalidTrackConfigError("width/height must not be negative")
        aspect = (
            source.width / source.height
            if source and source.width > 0 and source.height > 0
            else _DEFAULT_ASPECT
        )
        if width == 0 and height == 0:
            if source and source.width > 0:
                return float(source.width), float(source.height)
            return 1280.0, 720.0
        if width == 0:
            return height * aspect, float(height)
        if height == 0:
            return float(width), width / aspect
        return float(width), float(height)

    def _even(self, value: float) -> int:
        # 4:2:0 chroma subsampling needs even dimensions; flooring keeps us under the clamps above.
        return max(self._s.min_dimension, int(value) // 2 * 2)

    def _fps(self, requested: int, source: SourceInfo | None, mbs_per_frame: int) -> int:
        fps = max(1, requested)
        if source is not None and source.fps > 0:
            # the TrackBin videorate only drops frames, so a track can never be faster than its source.
            # round() keeps 29.97 sources at 30; the TrackBin then passes the source rate through.
            fps = min(fps, max(1, round(source.fps)))
        level_fps = self.level.max_mbps // max(1, mbs_per_frame)
        fps = min(fps, max(1, level_fps))
        allowed = sorted(self._s.allowed_fps)
        snapped = [f for f in allowed if f <= fps]
        return snapped[-1] if snapped else allowed[0]

    def _bitrate(self, requested: int, width: int, height: int, fps: int) -> int:
        if requested <= 0:
            requested = default_bitrate_kbps(width, height, fps)
        return max(self._s.min_bitrate_kbps, min(self._s.max_bitrate_kbps, requested))


def default_bitrate_kbps(width: int, height: int, fps: int) -> int:
    """Bitrate when the client leaves it to us: the preset table, scaled by FPS relative to 15."""
    pixels = width * height
    if pixels <= 640 * 360:
        base = 400
    elif pixels <= 1280 * 720:
        base = 1200
    else:
        base = 2500
    scale = min(2.0, max(0.5, fps / 15))
    return int(base * scale)


def framerate_fraction(fps: int, source: SourceInfo | None) -> tuple[int, int]:
    """Framerate to put in the TrackBin caps.

    When the effective FPS equals the (rounded) source rate, use the source's exact fraction: asking
    a videorate that only drops frames cannot turn a 30000/1001 source into 30/1 (30 > 29.97).
    """
    # fps_num == 0 is a variable-rate source (many RTSP cameras send framerate=0/1). Passing 0/1 through
    # would make videorate emit variable-rate buffers without durations, which aborts the whole process
    # on GStreamer 1.24 (gstvideorate.c assertion, seen with MediaMTX streams).
    if source is not None and source.fps_num > 0 and source.fps_den and fps >= round(source.fps):
        return source.fps_num, source.fps_den
    return fps, 1
