"""WebSocket fan-out hub. One instance per app (created in lifespan, stored on app.state)."""

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import WebSocket
from fastapi.encoders import jsonable_encoder

log = logging.getLogger(__name__)

SnapshotProvider = Callable[[], Any | Awaitable[Any]]

SEND_TIMEOUT_S = 2.0


class Hub:
    def __init__(self) -> None:
        self._clients: set[WebSocket] = set()
        self._snapshot_providers: dict[str, SnapshotProvider] = {}

    @property
    def client_count(self) -> int:
        return len(self._clients)

    def register_snapshot_provider(self, key: str, provider: SnapshotProvider) -> None:
        """Contribute payload[key] to the 'snapshot' message sent on connect."""
        self._snapshot_providers[key] = provider

    async def build_snapshot(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"status": {}, "stats": {}, "metrics": None}
        for key, provider in self._snapshot_providers.items():
            value = provider()
            if asyncio.iscoroutine(value):
                value = await value
            payload[key] = value
        return payload

    async def connect(self, ws: WebSocket) -> None:
        await ws.accept()
        self._clients.add(ws)
        await self.send(ws, {"type": "snapshot", "payload": await self.build_snapshot()})

    def disconnect(self, ws: WebSocket) -> None:
        self._clients.discard(ws)

    async def send(self, ws: WebSocket, message: dict[str, Any]) -> None:
        await ws.send_json(jsonable_encoder(message))

    async def broadcast(self, message: dict[str, Any]) -> None:
        """Send to every client; drop clients that fail or are too slow."""
        if not self._clients:
            return
        data = jsonable_encoder(message)
        clients = list(self._clients)
        results = await asyncio.gather(
            *(asyncio.wait_for(ws.send_json(data), SEND_TIMEOUT_S) for ws in clients),
            return_exceptions=True,
        )
        for ws, result in zip(clients, results, strict=True):
            if isinstance(result, BaseException):
                log.debug("dropping ws client: %r", result)
                self._clients.discard(ws)

    async def close_all(self) -> None:
        for ws in list(self._clients):
            with contextlib.suppress(Exception):  # best effort on shutdown
                await ws.close()
        self._clients.clear()
