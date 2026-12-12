"""WebSocket /ws: one per client. Snapshot + server push via Hub, and the WebRTC signaling of the
client's single peer connection (app.realtime.signaling)."""

from typing import Annotated

from fastapi import APIRouter, Depends, WebSocket, WebSocketDisconnect

from app.api.deps import get_hub, get_media_service, get_signaling
from app.realtime.hub import Hub
from app.realtime.signaling import SignalingRegistry, handle_client_message

router = APIRouter()


@router.websocket("/ws")
async def ws_endpoint(
    ws: WebSocket,
    hub: Annotated[Hub, Depends(get_hub)],
    signaling: Annotated[SignalingRegistry, Depends(get_signaling)],
) -> None:
    await hub.connect(ws)
    session = signaling.open(ws)
    try:
        while True:
            raw = await ws.receive_text()
            # Looked up per message: the media service is created by the lifespan and may be absent.
            await handle_client_message(raw, session, get_media_service(ws))
    except WebSocketDisconnect:
        pass
    finally:
        hub.disconnect(ws)
        await signaling.close(session, get_media_service(ws))
