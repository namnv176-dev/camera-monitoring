"""EncodeBudget (stream doc §4.4). Pure Python."""

import random

import pytest

from app.media.budget import Cost, EncodeBudget
from app.media.config import MediaSettings
from app.media.errors import MediaBudgetExceededError
from app.media.events import TrackConfig

P720_15 = TrackConfig(1280, 720, 15, 1200)
P360_5 = TrackConfig(640, 360, 5, 400)


def budget(**kw) -> EncodeBudget:
    base = {
        "budget_pixel_rate": 2 * 1280 * 720 * 15,
        "budget_bitrate_kbps": 10_000,
        "max_encoder_sessions": 10,
        "max_tracks_per_session": 10,
    }
    base.update(kw)
    return EncodeBudget(MediaSettings(**base))


def test_reserve_until_pixel_rate_exhausted():
    b = budget()
    b.reserve("a", "s1", P720_15)
    b.reserve("b", "s1", P720_15)
    with pytest.raises(MediaBudgetExceededError, match="pixel rate"):
        b.reserve("c", "s2", P720_15)
    assert b.used() == Cost(2 * 1280 * 720 * 15, 2400, 2)


def test_bitrate_and_encoder_limits():
    with pytest.raises(MediaBudgetExceededError, match="egress"):
        budget(budget_bitrate_kbps=1000).reserve("a", "s", P720_15)
    b = budget(max_encoder_sessions=1)
    b.reserve("a", "s", P360_5)
    with pytest.raises(MediaBudgetExceededError, match="encoder sessions"):
        b.reserve("b", "s", P360_5)


def test_tracks_per_session_limit():
    b = budget(max_tracks_per_session=2)
    b.reserve("a", "s1", P360_5)
    b.reserve("b", "s1", P360_5)
    with pytest.raises(MediaBudgetExceededError, match="session s1"):
        b.reserve("c", "s1", P360_5)
    b.reserve("d", "s2", P360_5)  # other sessions are unaffected


def test_release_is_idempotent_and_returns_to_zero():
    b = budget()
    b.reserve("a", "s", P720_15)
    b.release("a")
    b.release("a")
    assert b.used() == Cost()


def test_change_reserves_only_the_delta_and_commits():
    b = budget()
    b.reserve("a", "s", P720_15)
    b.reserve("b", "s", P360_5)
    bigger = TrackConfig(1280, 720, 15, 2000)
    b.reserve_change("b", bigger)
    # old cost of b still counted + only the increase on top
    used = b.used()
    assert used.pixel_rate == 1280 * 720 * 15 + 1280 * 720 * 15
    b.commit_change("b")
    assert b.used() == Cost.of(P720_15) + Cost.of(bigger)


def test_change_over_budget_rejected_and_old_config_kept():
    b = budget()
    b.reserve("a", "s", P720_15)
    b.reserve("b", "s", P720_15)
    with pytest.raises(MediaBudgetExceededError):
        b.reserve_change("b", TrackConfig(1920, 1080, 30, 2500))
    assert b.used() == Cost.of(P720_15) + Cost.of(P720_15)


def test_rollback_change():
    b = budget()
    b.reserve("a", "s", P360_5)
    b.reserve_change("a", P720_15)
    b.rollback_change("a")
    assert b.used() == Cost.of(P360_5)
    b.commit_change("a")  # nothing pending: no-op
    assert b.used() == Cost.of(P360_5)


def test_downgrade_needs_no_extra_capacity():
    b = budget(budget_pixel_rate=1280 * 720 * 15)
    b.reserve("a", "s", P720_15)
    b.reserve_change("a", P360_5)  # delta is zero even though the budget is full
    b.commit_change("a")
    assert b.used() == Cost.of(P360_5)


def test_random_operations_never_exceed_limits():
    rng = random.Random(1706)
    b = budget(budget_pixel_rate=4 * 1280 * 720 * 15, budget_bitrate_kbps=6000, max_encoder_sessions=6)
    configs = [P360_5, P720_15, TrackConfig(1920, 1080, 30, 2500), TrackConfig(426, 240, 10, 150)]
    keys = [f"k{i}" for i in range(12)]
    for _ in range(1000):
        key = rng.choice(keys)
        op = rng.choice(["reserve", "release", "change", "commit", "rollback"])
        try:
            if op == "reserve" and not b.holds(key):
                b.reserve(key, rng.choice(["s1", "s2"]), rng.choice(configs))
            elif op == "release":
                b.release(key)
            elif op == "change" and b.holds(key):
                b.reserve_change(key, rng.choice(configs))
            elif op == "commit":
                b.commit_change(key)
            elif op == "rollback":
                b.rollback_change(key)
        except (MediaBudgetExceededError, ValueError):
            pass
        used = b.used()
        assert used.pixel_rate <= b.limit.pixel_rate
        assert used.bitrate_kbps <= b.limit.bitrate_kbps
        assert used.encoders <= b.limit.encoders
        assert min(used.pixel_rate, used.bitrate_kbps, used.encoders) >= 0
    for key in keys:
        b.release(key)
    assert b.used() == Cost()
