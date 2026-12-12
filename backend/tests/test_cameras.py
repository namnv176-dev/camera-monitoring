import uuid

import pytest
from httpx import AsyncClient

BODY = {"name": "Front", "path": "front", "rtsp_url": "rtsp://10.0.0.1:554", "fps": 15}


async def make(client: AsyncClient, **over):
    return await client.post("/api/cameras", json={**BODY, **over})


async def test_create_defaults(client: AsyncClient):
    r = await make(client)
    assert r.status_code == 201
    d = r.json()
    uuid.UUID(d["id"])
    assert d["resolution"] == "1280x720"
    assert d["enabled"] is True
    assert d["created_at"] and d["updated_at"]


@pytest.mark.parametrize(
    ("rtsp_url", "stored"),
    [
        ("rtsp://10.0.0.1:554", "rtsp://10.0.0.1:554"),
        ("rtsp://10.0.0.1:554/", "rtsp://10.0.0.1:554"),
        ("rtsps://user:pw@cam.local", "rtsps://user:pw@cam.local"),
    ],
)
async def test_source_url_joins_server_and_path(client: AsyncClient, rtsp_url, stored):
    d = (await make(client, rtsp_url=rtsp_url)).json()
    assert d["rtsp_url"] == stored
    assert d["source_url"] == f"{stored}/front"
    p = (await client.patch(f"/api/cameras/{d['id']}", json={"path": "gate"})).json()
    assert p["source_url"] == f"{stored}/gate"


async def test_get_and_list_filter(client: AsyncClient):
    a = (await make(client)).json()
    b = (await make(client, path="back", enabled=False)).json()
    assert (await client.get(f"/api/cameras/{a['id']}")).json() == a
    assert [c["id"] for c in (await client.get("/api/cameras")).json()] == [a["id"], b["id"]]
    on = (await client.get("/api/cameras", params={"enabled": "true"})).json()
    off = (await client.get("/api/cameras", params={"enabled": "false"})).json()
    assert [c["id"] for c in on] == [a["id"]]
    assert [c["id"] for c in off] == [b["id"]]


async def test_unknown_404(client: AsyncClient):
    u = uuid.uuid4()
    assert (await client.get(f"/api/cameras/{u}")).status_code == 404
    assert (await client.patch(f"/api/cameras/{u}", json={"fps": 5})).status_code == 404
    assert (await client.delete(f"/api/cameras/{u}")).status_code == 404
    assert (await client.get(f"/api/cameras/{u}/status")).status_code == 404


async def test_duplicate_path(client: AsyncClient):
    await make(client)
    assert (await make(client)).status_code == 409
    other = (await make(client, path="other")).json()
    r = await client.patch(f"/api/cameras/{other['id']}", json={"path": "front"})
    assert r.status_code == 409
    # session still usable after rollback
    assert (await client.get(f"/api/cameras/{other['id']}")).status_code == 200


@pytest.mark.parametrize(
    "over",
    [
        {"fps": 0},
        {"fps": 61},
        {"rtsp_url": "http://x/y"},
        {"rtsp_url": "rtsp://"},
        # rtsp_url is the server only; the stream name belongs in path.
        {"rtsp_url": "rtsp://127.0.0.1:8554/door"},
        {"rtsp_url": "rtsp://127.0.0.1:8554?x=1"},
        {"resolution": "2560x1440"},
        {"path": "a/b"},
        {"name": "   "},
        {"bogus": 1},
    ],
)
async def test_create_422(client: AsyncClient, over):
    assert (await make(client, **over)).status_code == 422


@pytest.mark.parametrize("over", [{"name": None}, {"fps": None}, {"enabled": None}, {"fps": 99}, {"x": 1}])
async def test_patch_422(client: AsyncClient, over):
    c = (await make(client)).json()
    assert (await client.patch(f"/api/cameras/{c['id']}", json=over)).status_code == 422


async def test_patch_partial(client: AsyncClient):
    c = (await make(client)).json()
    r = await client.patch(f"/api/cameras/{c['id']}", json={"fps": 30})
    assert r.status_code == 200
    d = r.json()
    assert d["fps"] == 30
    assert {k: d[k] for k in ("name", "path", "rtsp_url", "resolution", "enabled")} == {
        k: c[k] for k in ("name", "path", "rtsp_url", "resolution", "enabled")
    }
    assert d["updated_at"] >= c["updated_at"]


async def test_delete(client: AsyncClient):
    c = (await make(client)).json()
    r = await client.delete(f"/api/cameras/{c['id']}")
    assert r.status_code == 204
    assert r.content == b""
    assert (await client.get(f"/api/cameras/{c['id']}")).status_code == 404


async def test_status(client: AsyncClient):
    c = (await make(client)).json()
    r = await client.get(f"/api/cameras/{c['id']}/status")
    assert r.status_code == 200
    assert r.json()["state"] == "DISCONNECTED"
    assert r.json()["reconnect_count"] == 0
    await client.patch(f"/api/cameras/{c['id']}", json={"enabled": False})
    assert (await client.get(f"/api/cameras/{c['id']}/status")).json()["state"] == "DISABLED"


async def test_broadcasts(client: AsyncClient, ws_messages):
    c = (await make(client)).json()
    await client.patch(f"/api/cameras/{c['id']}", json={"fps": 20})
    await client.delete(f"/api/cameras/{c['id']}")
    msgs = ws_messages.of_type("camera_changed")
    assert [m["payload"]["action"] for m in msgs] == ["created", "updated", "deleted"]
    assert all(m["camera_id"] == c["id"] for m in msgs)


async def test_no_broadcast_on_conflict(client: AsyncClient, ws_messages):
    await make(client)
    assert len(ws_messages.of_type("camera_changed")) == 1
    assert (await make(client)).status_code == 409
    assert len(ws_messages.of_type("camera_changed")) == 1
