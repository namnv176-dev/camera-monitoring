"""Media test configuration.

The `rtsp` marker selects tests that need real cameras from MediaMTX (`make up && make stream start N=4`).
They are skipped, not failed, when MediaMTX does not serve the paths, so `make be-docker-test` stays
green on a machine without the streams. The marker is registered here, not in pyproject.toml, to keep
the media test setup inside the media package.
"""

import json
import os
import urllib.request

import pytest

MEDIAMTX_API = os.environ.get("MEDIAMTX_API", "http://127.0.0.1:9997")
RTSP_BASE = os.environ.get("RTSP_BASE", "rtsp://127.0.0.1:8554")


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers", "rtsp: needs live RTSP paths from MediaMTX (make up && make stream start)"
    )


def live_rtsp_paths() -> list[str]:
    try:
        with urllib.request.urlopen(f"{MEDIAMTX_API}/v3/paths/list", timeout=1) as resp:  # noqa: S310
            data = json.load(resp)
    except (OSError, ValueError):
        return []
    return sorted(p["name"] for p in data.get("items", []) if p.get("ready"))


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    rtsp_items = [i for i in items if "rtsp" in i.keywords]
    if not rtsp_items:
        return
    paths = live_rtsp_paths()
    if len(paths) >= 2:
        return
    skip = pytest.mark.skip(reason=f"needs >= 2 live MediaMTX paths, found {paths} (make stream start N=4)")
    for item in rtsp_items:
        item.add_marker(skip)
