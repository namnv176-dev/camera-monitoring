from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


class HealthService:
    def __init__(self, session: AsyncSession, media_state: str = "disabled") -> None:
        self.session = session
        # disabled | new | running | stalled | stopped. Reported, not failed on: a stalled media engine
        # leaves REST/WS fully usable, which is the point of running it on its own thread.
        self.media_state = media_state

    async def check(self) -> dict[str, str]:
        await self.session.execute(text("SELECT 1"))
        return {"status": "ok", "db": "ok", "media": self.media_state}
