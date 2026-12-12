"""Media-layer errors.

Plain exceptions rather than HTTPException: the same contract must work over the WebSocket today and
over an IPC bridge to a worker process later (doc §7), so the transport mapping (e.g. 503) belongs to
the API layer, not here.
"""


class MediaError(Exception):
    """Base class for every error raised by the media layer."""


class MediaUnavailableError(MediaError):
    """The engine does not accept commands: not started, stopping/stopped, or its GLib thread stalled."""


class MediaBusyError(MediaError):
    """Too many commands are queued for the GLib thread (doc §3.2 rule 6)."""


class SubscriptionClosedError(MediaError):
    """An operation targeted a subscription that is closing or closed."""


class SubscriptionNotFoundError(MediaError):
    """No subscription with that id exists."""


class InvalidTrackConfigError(MediaError):
    """A requested track configuration cannot be served at all (e.g. an unsupported codec)."""


class MediaBudgetExceededError(MediaError):
    """Admission control rejected a subscribe/reconfigure: the worker's encode budget is exhausted."""


class SourceNotFoundError(MediaError):
    """No source with that id is registered in the engine."""


class SessionNotFoundError(MediaError):
    """No WebRTC session with that id exists."""
