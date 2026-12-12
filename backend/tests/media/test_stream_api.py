"""Stream API over the real engine: two cameras added through StreamService share one peer connection.

The DB is replaced by a lookup of in-memory cameras (the DB checks have their own tests in
tests/test_stream.py); everything from StreamService down to webrtcbin, and back through the signaling
registry, is real. The browser is the FakeBrowser's receiving webrtcbin.
"""

import uuid
from types import SimpleNamespace

import pytest

pytest.importorskip("gi")

from app.core.enums import ChannelState  # noqa: E402
from app.media.events import SourceStateEvent  # noqa: E402
from app.realtime.signaling import SignalingRegistry  # noqa: E402
from app.schemas.stream import StreamSubscribe  # noqa: E402
from app.services.streams import StreamService  # noqa: E402
from tests.conftest import FakeWebSocket  # noqa: E402
from tests.media._gst_util import make_test_url, media_stack, new_source_id  # noqa: E402
from tests.media._util import eventually  # noqa: E402


class _Cameras:
    """Stands in for AsyncSession.get(Camera, id)."""

    def __init__(self, ids: list[uuid.UUID]) -> None:
        # The widest ceiling the schema allows, so the camera config never clamps what these tests ask for.
        self._cams = {i: SimpleNamespace(id=i, enabled=True, fps=60, resolution="1920x1080") for i in ids}

    async def get(self, _model, camera_id):
        return self._cams.get(camera_id)


async def test_two_cameras_one_peer_connection():
    async with media_stack() as st:
        cams = []
        for pattern in ("ball", "smpte"):
            sid = new_source_id()
            await st.service.add_source(sid, make_test_url(pattern, 1280, 720, 25))
            cams.append(sid)
        for sid in cams:
            await eventually(
                lambda s=sid: st.of(SourceStateEvent, source_id=s, state=ChannelState.CONNECTED), 5
            )

        registry = SignalingRegistry()
        browser_route = st.service._signal_router  # noqa: SLF001

        async def route(event):
            # Production routes to the client's /ws; the FakeBrowser stands in for the browser behind it.
            await registry.route(event)
            await browser_route(event)

        st.service._signal_router = route  # noqa: SLF001
        ws = FakeWebSocket()
        session = registry.open(ws)
        streams = StreamService(_Cameras(cams), st.service, registry)

        tracks = [
            await streams.subscribe(cam, StreamSubscribe(session_id=session.session_id, fps=10))
            for cam in cams
        ]
        assert {t.session_id for t in tracks} == {session.session_id}
        subs = [t.subscription_id for t in tracks]

        await eventually(lambda: session.session_id in st.browser.peers, 5)
        peer = st.browser.peer(session.session_id)

        def mapped():
            # The latest offer the client saw maps both tracks to distinct m-lines of one SDP.
            offers = [m for m in ws.of_type("signal") if "sdp" in m["payload"]]
            if not offers:
                return None
            mapping = offers[-1]["payload"]["mid_mapping"]
            return mapping if set(mapping) == set(subs) else None

        await eventually(lambda: mapped() is not None, 10)
        mapping = mapped()
        assert len(set(mapping.values())) == 2
        for sub in subs:
            await eventually(lambda s=sub: peer.frame_count(mapping[s]) >= 5, 10)
        assert len(st.browser.peers) == 1  # one peer connection for both cameras

        await streams.unsubscribe(cams[0], session.session_id)
        before = peer.frame_count(mapping[subs[1]])
        await eventually(lambda: peer.frame_count(mapping[subs[1]]) >= before + 5, 10)
        assert list(session.tracks) == [cams[1]]

        await registry.close(session, st.service)
        snapshot = await st.snapshot()
        assert not snapshot["sessions"]
