"""TrackConfigPolicy (stream doc §4.3) and MediaSettings. Pure Python: no GStreamer needed."""

import pytest

from app.media.config import MediaSettings
from app.media.errors import InvalidTrackConfigError
from app.media.events import TrackConfig
from app.media.policy import (
    H264_LEVELS,
    PRESETS,
    SourceInfo,
    TrackConfigPolicy,
    framerate_fraction,
    macroblocks,
)

SRC_1080P30 = SourceInfo(1920, 1080, 30000, 1001)
SRC_720P25 = SourceInfo(1280, 720, 25, 1)
SRC_800X600 = SourceInfo(800, 600, 15, 1)


def policy(**overrides) -> TrackConfigPolicy:
    return TrackConfigPolicy(MediaSettings(**overrides))


def cfg(w, h, fps, kbps=1000, codec="H264") -> TrackConfig:
    return TrackConfig(width=w, height=h, fps=fps, bitrate_kbps=kbps, codec=codec)


# ---- MediaSettings --------------------------------------------------------------------------------


def test_settings_defaults_and_env_override():
    default = MediaSettings.from_env({})
    assert default.h264_level == "4.0" and default.encoder == "x264"
    s = MediaSettings.from_env(
        {
            "MEDIA_ENCODER": "va",
            "MEDIA_BUDGET_PIXEL_RATE": "123",
            "MEDIA_ALLOWED_FPS": "5,10",
            "MEDIA_NO_FRAME_TIMEOUT_S": "2.5",
            "MEDIA_ENABLED": "true",
        }
    )
    assert (s.encoder, s.budget_pixel_rate, s.allowed_fps, s.no_frame_timeout_s) == ("va", 123, (5, 10), 2.5)


def test_settings_reject_bad_number():
    with pytest.raises(ValueError, match="MEDIA_RTSP_LATENCY_MS"):
        MediaSettings.from_env({"MEDIA_RTSP_LATENCY_MS": "fast"})


# ---- rule 1: never upscale beyond the source ------------------------------------------------------


@pytest.mark.parametrize(
    ("req", "src", "expected"),
    [
        (cfg(3840, 2160, 30), SRC_1080P30, (1920, 1080)),
        (cfg(1920, 1080, 15), SRC_720P25, (1280, 720)),
        (cfg(1280, 720, 15), SRC_1080P30, (1280, 720)),  # downscale is untouched
        (cfg(1600, 1200, 15), SRC_800X600, (800, 600)),  # 4:3 kept while clamping
    ],
)
def test_never_upscale(req, src, expected):
    out = policy().normalize(req, src)
    assert (out.width, out.height) == expected


# ---- rule 2: FPS never above the source -----------------------------------------------------------


@pytest.mark.parametrize(
    ("fps", "src", "expected"),
    [(60, SRC_1080P30, 30), (30, SRC_720P25, 25), (30, SRC_800X600, 15), (10, SRC_1080P30, 10)],
)
def test_fps_clamped_to_source(fps, src, expected):
    assert policy().normalize(cfg(640, 360, fps), src).fps == expected


# ---- rule 3: even dimensions ------------------------------------------------------------------------


@pytest.mark.parametrize(("w", "h"), [(641, 361), (427, 241), (333, 187)])
def test_dimensions_are_even(w, h):
    out = policy().normalize(cfg(w, h, 10), SRC_1080P30)
    assert out.width % 2 == 0 and out.height % 2 == 0
    assert w - 1 <= out.width <= w and h - 1 <= out.height <= h


# ---- rule 4: derive a missing dimension from the source aspect ---------------------------------------


@pytest.mark.parametrize(
    ("w", "h", "src", "expected"),
    [(640, 0, SRC_1080P30, (640, 360)), (0, 480, SRC_800X600, (640, 480)), (0, 0, SRC_720P25, (1280, 720))],
)
def test_missing_dimension_derived_from_aspect(w, h, src, expected):
    out = policy().normalize(cfg(w, h, 10), src)
    assert abs(out.width - expected[0]) <= 2 and abs(out.height - expected[1]) <= 2


def test_no_source_and_no_size_defaults_to_720p():
    out = policy().normalize(cfg(0, 0, 10), None)
    assert (out.width, out.height) == (1280, 720)


# ---- camera ceiling (camera fps / resolution) --------------------------------------------------------


def capped(w, h, fps, box=(1280, 720), max_fps=0) -> TrackConfig:
    return TrackConfig(w, h, fps, 1000, max_width=box[0], max_height=box[1], max_fps=max_fps)


@pytest.mark.parametrize(
    ("req", "src", "expected"),
    [
        (capped(0, 0, 15), SRC_1080P30, (1280, 720)),  # "source size" fitted into the box
        (capped(1920, 1080, 15, box=(640, 360)), SRC_1080P30, (640, 360)),
        (capped(0, 0, 15, box=(640, 360)), SRC_800X600, (480, 360)),  # 4:3 kept, not stretched
        (capped(640, 360, 15), SRC_1080P30, (640, 360)),  # below the ceiling: untouched
    ],
)
def test_camera_ceiling_caps_size_keeping_aspect(req, src, expected):
    out = policy().normalize(req, src)
    assert (out.width, out.height) == expected


def test_camera_ceiling_caps_fps_and_is_not_part_of_the_result():
    out = policy().normalize(capped(0, 0, 30, max_fps=10), SRC_1080P30)
    assert out.fps == 10
    assert (out.max_width, out.max_height, out.max_fps) == (0, 0, 0)
    # Same output with or without a ceiling that does not bind: the engine sees no change.
    assert policy().normalize(capped(640, 360, 10, max_fps=30), SRC_1080P30) == policy().normalize(
        cfg(640, 360, 10), SRC_1080P30
    )


# ---- rule 5: H.264 level ceiling (stream doc §5) ------------------------------------------------------


def test_level_31_caps_1080p_frame_size():
    lvl = H264_LEVELS["3.1"]
    out = policy(h264_level="3.1").normalize(cfg(1920, 1080, 30), SRC_1080P30)
    assert macroblocks(out.width, out.height) <= lvl.max_fs
    assert macroblocks(out.width, out.height) * out.fps <= lvl.max_mbps
    assert abs(out.width / out.height - 16 / 9) < 0.05


def test_level_40_allows_1080p30():
    out = policy().normalize(PRESETS["HIGH"], SRC_1080P30)
    assert (out.width, out.height, out.fps) == (1920, 1080, 30)


def test_level_throughput_reduces_fps():
    # 1280x720 = 3600 MB; level 3.0 max 40500 MB/s and 1620 MB/frame -> size shrinks, fps must fit too.
    lvl = H264_LEVELS["3.0"]
    out = policy(h264_level="3.0").normalize(cfg(1280, 720, 30), SRC_1080P30)
    assert macroblocks(out.width, out.height) <= lvl.max_fs
    assert macroblocks(out.width, out.height) * out.fps <= lvl.max_mbps


def test_profile_level_id():
    assert H264_LEVELS["4.0"].profile_level_id == "42e028"
    assert H264_LEVELS["3.1"].profile_level_id == "42e01f"


def test_unknown_level_rejected():
    with pytest.raises(ValueError, match="level"):
        policy(h264_level="9.9")


# ---- rule 6: snap FPS to the allowed set ---------------------------------------------------------------


@pytest.mark.parametrize(("fps", "expected"), [(12, 10), (29, 25), (3, 1), (0, 1), (30, 30)])
def test_fps_snaps_down(fps, expected):
    assert policy().normalize(cfg(640, 360, fps), SRC_1080P30).fps == expected


# ---- rule 7: bitrate bounds and default ---------------------------------------------------------------


@pytest.mark.parametrize(("kbps", "expected"), [(10, 100), (100_000, 8000), (1500, 1500)])
def test_bitrate_clamped(kbps, expected):
    assert policy().normalize(cfg(1280, 720, 15, kbps), SRC_1080P30).bitrate_kbps == expected


def test_bitrate_default_follows_preset_table():
    assert policy().normalize(cfg(1280, 720, 15, 0), SRC_1080P30).bitrate_kbps == 1200
    assert policy().normalize(cfg(640, 360, 5, 0), SRC_1080P30).bitrate_kbps == 200  # 400 * 0.5 (fps 5)


# ---- codec ---------------------------------------------------------------------------------------------


def test_unsupported_codec_rejected():
    with pytest.raises(InvalidTrackConfigError, match="VP8"):
        policy().normalize(cfg(640, 360, 10, codec="VP8"), SRC_1080P30)


def test_negative_size_rejected():
    with pytest.raises(InvalidTrackConfigError):
        policy().normalize(cfg(-1, 360, 10), SRC_1080P30)


def test_codec_case_normalized():
    assert policy().normalize(cfg(640, 360, 10, codec="h264"), SRC_1080P30).codec == "H264"


# ---- framerate fraction for the capsfilter ----------------------------------------------------------------


def test_framerate_fraction_never_passes_variable_rate_through():
    vfr = SourceInfo(1920, 1080, 0, 1)
    assert framerate_fraction(10, vfr) == (10, 1)
    assert framerate_fraction(30, vfr) == (30, 1)


def test_framerate_fraction_passes_ntsc_source_rate_through():
    assert framerate_fraction(30, SRC_1080P30) == (30000, 1001)
    assert framerate_fraction(15, SRC_1080P30) == (15, 1)
    assert framerate_fraction(25, SRC_720P25) == (25, 1)
    assert framerate_fraction(10, None) == (10, 1)
