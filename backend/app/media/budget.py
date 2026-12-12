"""Encode budget and admission control (stream doc §4.4).

Per-track encoding makes cost linear in tracks, so the engine accounts for every track before it
touches the graph. Owned by MediaEngine and only used from the GLib thread, so it needs no lock.

Reconfiguration reserves only the *delta* (component-wise increase) while the old config is still
committed, and releases the old cost only when the change commits (stream doc §6.3 operational
rules). A concurrent subscribe therefore cannot take capacity a pending reconfigure already counted on.
"""

from dataclasses import dataclass

from app.media.config import MediaSettings
from app.media.errors import MediaBudgetExceededError
from app.media.events import TrackConfig


@dataclass(frozen=True, slots=True)
class Cost:
    pixel_rate: int = 0
    bitrate_kbps: int = 0
    encoders: int = 0

    @classmethod
    def of(cls, config: TrackConfig) -> "Cost":
        return cls(config.width * config.height * config.fps, config.bitrate_kbps, 1)

    def __add__(self, other: "Cost") -> "Cost":
        return Cost(
            self.pixel_rate + other.pixel_rate,
            self.bitrate_kbps + other.bitrate_kbps,
            self.encoders + other.encoders,
        )

    def increase_to(self, new: "Cost") -> "Cost":
        """Component-wise max(0, new - self): what a change needs on top of what is already held."""
        return Cost(
            max(0, new.pixel_rate - self.pixel_rate),
            max(0, new.bitrate_kbps - self.bitrate_kbps),
            max(0, new.encoders - self.encoders),
        )


@dataclass(slots=True)
class _Entry:
    session_id: str
    committed: Cost
    pending_delta: Cost | None = None
    pending_cost: Cost | None = None


class EncodeBudget:
    def __init__(self, settings: MediaSettings) -> None:
        self.limit = Cost(
            settings.budget_pixel_rate, settings.budget_bitrate_kbps, settings.max_encoder_sessions
        )
        self.max_tracks_per_session = settings.max_tracks_per_session
        self._entries: dict[str, _Entry] = {}

    # ---- queries -------------------------------------------------------------------------------

    def used(self) -> Cost:
        total = Cost()
        for e in self._entries.values():
            total = total + e.committed
            if e.pending_delta is not None:
                total = total + e.pending_delta
        return total

    def tracks_in(self, session_id: str) -> int:
        return sum(1 for e in self._entries.values() if e.session_id == session_id)

    def holds(self, key: str) -> bool:
        return key in self._entries

    def snapshot(self) -> dict[str, int]:
        used = self.used()
        return {
            "pixel_rate": used.pixel_rate,
            "pixel_rate_limit": self.limit.pixel_rate,
            "bitrate_kbps": used.bitrate_kbps,
            "bitrate_kbps_limit": self.limit.bitrate_kbps,
            "encoders": used.encoders,
            "encoders_limit": self.limit.encoders,
            "tracks": len(self._entries),
        }

    # ---- new track -------------------------------------------------------------------------------

    def reserve(self, key: str, session_id: str, config: TrackConfig) -> None:
        if key in self._entries:
            raise ValueError(f"budget already holds {key}")
        if self.tracks_in(session_id) >= self.max_tracks_per_session:
            raise MediaBudgetExceededError(
                f"session {session_id} already has {self.max_tracks_per_session} tracks"
            )
        cost = Cost.of(config)
        self._check(cost)
        self._entries[key] = _Entry(session_id, cost)

    def release(self, key: str) -> None:
        """Idempotent: cleanup paths (unsubscribe racing a disconnect) may call it more than once."""
        self._entries.pop(key, None)

    # ---- reconfigure -------------------------------------------------------------------------------

    def reserve_change(self, key: str, config: TrackConfig) -> None:
        entry = self._entries[key]
        if entry.pending_delta is not None:
            raise ValueError(f"{key} already has a pending change")
        new = Cost.of(config)
        delta = entry.committed.increase_to(new)
        self._check(delta)
        entry.pending_delta = delta
        entry.pending_cost = new

    def commit_change(self, key: str) -> None:
        entry = self._entries.get(key)
        if entry is None or entry.pending_cost is None:
            return
        entry.committed = entry.pending_cost
        entry.pending_delta = entry.pending_cost = None

    def rollback_change(self, key: str) -> None:
        entry = self._entries.get(key)
        if entry is not None:
            entry.pending_delta = entry.pending_cost = None

    # ---- helpers -------------------------------------------------------------------------------

    def _check(self, extra: Cost) -> None:
        used = self.used()
        after = used + extra
        if after.pixel_rate > self.limit.pixel_rate:
            raise MediaBudgetExceededError(
                f"encode budget exceeded: pixel rate {after.pixel_rate} > {self.limit.pixel_rate}"
            )
        if after.bitrate_kbps > self.limit.bitrate_kbps:
            raise MediaBudgetExceededError(
                f"egress budget exceeded: {after.bitrate_kbps} kbps > {self.limit.bitrate_kbps} kbps"
            )
        if after.encoders > self.limit.encoders:
            raise MediaBudgetExceededError(
                f"encoder sessions exceeded: {after.encoders} > {self.limit.encoders}"
            )
