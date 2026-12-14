"""Log context for media sources, shared by the engine (GLib thread) and MediaService (asyncio).

Gi-free so both sides format a camera the same way: one greppable `key=value` fragment that operators can
filter on (`path=door`) without looking up the camera id first.
"""

import uuid
from urllib.parse import urlsplit, urlunsplit


def redact_url(url: str) -> str:
    """The URL with any password in its userinfo replaced by `***`.

    Camera URLs commonly embed credentials (rtsp://user:pass@host/...). Logs are shipped and retained far
    more widely than the database, so the password never goes there; the user name stays because it helps
    tell two accounts on the same camera apart.
    """
    try:
        parts = urlsplit(url)
    except ValueError:
        # A malformed URL could still carry a password; never echo text we could not take apart.
        return "<unparseable url>"
    if "@" not in parts.netloc:
        return url
    userinfo, _, hostport = parts.netloc.rpartition("@")
    user, sep, _password = userinfo.partition(":")
    netloc = f"{user}:***@{hostport}" if sep else f"{user}@{hostport}"
    return urlunsplit(parts._replace(netloc=netloc))


def source_ref(source_id: uuid.UUID | str, path: str | None, url: str | None) -> str:
    return f"path={path or '-'} url={redact_url(url) if url else '-'} source={source_id}"
