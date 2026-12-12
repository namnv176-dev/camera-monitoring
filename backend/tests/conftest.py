"""Shared test fixtures.

- A dedicated database (TEST_DATABASE_URL from backend/.env) is created if missing and migrated with Alembic.
- Each test runs inside one outer transaction that is rolled back at the end. Services still call
  session.commit(): with join_transaction_mode="create_savepoint" those commits only release a SAVEPOINT.
- `client` is an httpx AsyncClient on the ASGI app with the app lifespan running in the test event loop.
- `ws_messages` attaches a fake WebSocket to the real Hub and records everything broadcast to it.
"""

import asyncio
from collections.abc import AsyncIterator
from typing import Any

import asyncpg
import pytest
from alembic import command
from alembic.config import Config
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.config import BACKEND_DIR, get_settings
from app.db.session import get_session
from app.main import create_app

TEST_DB_URL = get_settings().test_database_url


async def _ensure_database(url: str) -> None:
    sa_url = make_url(url)
    dbname = sa_url.database
    conn = await asyncpg.connect(
        user=sa_url.username,
        password=sa_url.password,
        host=sa_url.host,
        port=sa_url.port or 5432,
        database="postgres",
    )
    try:
        exists = await conn.fetchval("SELECT 1 FROM pg_database WHERE datname = $1", dbname)
        if not exists:
            await conn.execute(f'CREATE DATABASE "{dbname}"')
    finally:
        await conn.close()


def _alembic_config(url: str) -> Config:
    cfg = Config(str(BACKEND_DIR / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", url)
    cfg.attributes["configure_logger"] = False
    return cfg


@pytest.fixture(scope="session")
async def test_engine() -> AsyncIterator[AsyncEngine]:
    await _ensure_database(TEST_DB_URL)
    cfg = _alembic_config(TEST_DB_URL)
    # env.py calls asyncio.run(); run it in a worker thread so it gets its own loop.
    await asyncio.to_thread(command.downgrade, cfg, "base")
    await asyncio.to_thread(command.upgrade, cfg, "head")
    engine = create_async_engine(TEST_DB_URL, poolclass=NullPool)
    yield engine
    await engine.dispose()


@pytest.fixture
async def db_session(test_engine: AsyncEngine) -> AsyncIterator[AsyncSession]:
    async with test_engine.connect() as conn:
        trans = await conn.begin()
        session = AsyncSession(
            bind=conn,
            join_transaction_mode="create_savepoint",
            expire_on_commit=False,
            autoflush=False,
        )
        try:
            yield session
        finally:
            await session.close()
            if trans.is_active:
                await trans.rollback()


@pytest.fixture
async def app(db_session: AsyncSession) -> AsyncIterator[FastAPI]:
    application = create_app()

    async def _override_session() -> AsyncIterator[AsyncSession]:
        yield db_session

    application.dependency_overrides[get_session] = _override_session
    async with application.router.lifespan_context(application):
        yield application


@pytest.fixture
async def client(app: FastAPI) -> AsyncIterator[AsyncClient]:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c


class FakeWebSocket:
    """Minimal stand-in for a connected client: records what the Hub sends."""

    def __init__(self) -> None:
        self.messages: list[dict[str, Any]] = []

    async def send_json(self, data: dict[str, Any]) -> None:
        self.messages.append(data)

    async def close(self) -> None:
        pass

    def of_type(self, msg_type: str) -> list[dict[str, Any]]:
        return [m for m in self.messages if m.get("type") == msg_type]


@pytest.fixture
def ws_messages(app: FastAPI) -> FakeWebSocket:
    fake = FakeWebSocket()
    app.state.hub._clients.add(fake)  # noqa: SLF001 - test hook
    return fake
