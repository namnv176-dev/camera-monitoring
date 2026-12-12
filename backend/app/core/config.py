from functools import lru_cache
from pathlib import Path
from typing import Annotated

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

BACKEND_DIR = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    """Application settings, read from backend/.env (then real environment variables override)."""

    model_config = SettingsConfigDict(
        env_file=BACKEND_DIR / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = "orbro-backend"
    log_level: str = "INFO"

    database_url: str = "postgresql+asyncpg://orbro:orbro@127.0.0.1:5432/orbro"
    test_database_url: str = "postgresql+asyncpg://orbro:orbro@127.0.0.1:5432/orbro_test"
    db_pool_size: int = Field(default=10, ge=1)
    db_max_overflow: int = Field(default=10, ge=0)
    db_echo: bool = False

    cors_origins: Annotated[list[str], NoDecode] = Field(default_factory=list)

    metrics_interval_s: float = Field(default=1.0, gt=0, le=60)

    # Media layer (GstBridge + MediaService, docs/gstreamer_control_plane_threading.md).
    # Off by default: it needs PyGObject/GStreamer, which only the Docker image provides; host dev and
    # the plain test run keep working without them.
    media_enabled: bool = False
    media_call_timeout_s: float = Field(default=5.0, gt=0)
    # Rule 6: bound the GLib command queue so a reconnect storm is rejected instead of piling up.
    media_max_pending_commands: int = Field(default=256, ge=1)
    media_heartbeat_interval_ms: int = Field(default=500, ge=10)
    # Several heartbeat intervals, so one slow-but-finite command does not flap the state.
    media_stall_after_s: float = Field(default=3.0, gt=0)
    media_shutdown_timeout_s: float = Field(default=5.0, gt=0)

    @field_validator("cors_origins", mode="before")
    @classmethod
    def _split_origins(cls, v: object) -> object:
        if isinstance(v, str):
            return [o.strip() for o in v.split(",") if o.strip()]
        return v


@lru_cache
def get_settings() -> Settings:
    return Settings()
