"""Sliding-window rates for the watchdog's stats (FPS, kbit/s).

The watchdog ticks every 100 ms-1 s; a rate from a single tick interval is quantized to whole frames
(e.g. 2 or 3 frames per 100 ms reads as 20 or 30 FPS for a 25 FPS stream). Rates are therefore taken
over the oldest sample still inside the window, which smooths that out without per-frame work.
"""

from collections import deque


class RateMeter:
    def __init__(self, window_s: float = 1.0) -> None:
        self._window_s = window_s
        self._samples: deque[tuple[float, tuple[int, ...]]] = deque()

    def update(self, now: float, *counters: int) -> tuple[float, ...]:
        """Record the current counter values and return their per-second rates over the window."""
        self._samples.append((now, counters))
        # Keep one sample at or beyond the window edge so the span covers the full window.
        while len(self._samples) > 2 and now - self._samples[1][0] >= self._window_s:
            self._samples.popleft()
        t0, base = self._samples[0]
        dt = now - t0
        if dt <= 0:
            return tuple(0.0 for _ in counters)
        return tuple((c - b) / dt for c, b in zip(counters, base, strict=True))
