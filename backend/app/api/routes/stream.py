"""Stream routes: add / reconfigure / remove one camera's track in the client's WebRTC session.

The session is opened by WS /ws (its `session` message carries the id); every track added here rides
the same peer connection. Thin HTTP layer, all logic lives in StreamService.
"""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Response, status

from app.api.deps import get_stream_service
from app.schemas.stream import StreamSubscribe, StreamTrackRead, StreamUpdate, StreamUpdateRead
from app.services.streams import StreamService

router = APIRouter(prefix="/stream", tags=["stream"])

StreamServiceDep = Annotated[StreamService, Depends(get_stream_service)]


@router.post("/{camera_id}", response_model=StreamTrackRead, status_code=status.HTTP_201_CREATED)
async def subscribe(camera_id: uuid.UUID, data: StreamSubscribe, service: StreamServiceDep):
    return await service.subscribe(camera_id, data)


@router.patch("/{camera_id}", response_model=StreamUpdateRead)
async def update_track(camera_id: uuid.UUID, data: StreamUpdate, service: StreamServiceDep):
    return await service.update(camera_id, data)


@router.delete("/{camera_id}", status_code=status.HTTP_204_NO_CONTENT)
async def unsubscribe(
    camera_id: uuid.UUID,
    session_id: Annotated[str, Query(min_length=1, max_length=64)],
    service: StreamServiceDep,
) -> Response:
    await service.unsubscribe(camera_id, session_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
