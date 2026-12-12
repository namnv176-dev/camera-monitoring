from enum import StrEnum


class Resolution(StrEnum):
    """Supported encode resolutions (largest: 1920x1080)."""

    R240P = "426x240"
    R360P = "640x360"
    R480P = "854x480"
    R720P = "1280x720"
    R1080P = "1920x1080"


class ChannelState(StrEnum):
    """Runtime state of a camera channel (see docs/architecture.md state machine)."""

    CONNECTING = "CONNECTING"
    CONNECTED = "CONNECTED"
    RECONNECTING = "RECONNECTING"
    RESTARTING = "RESTARTING"
    DISCONNECTED = "DISCONNECTED"
    DISABLED = "DISABLED"
