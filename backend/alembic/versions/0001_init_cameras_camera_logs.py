"""init cameras and camera_logs

Revision ID: 0001
Revises:
Create Date: 2026-12-11
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0001"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

RESOLUTIONS = ("426x240", "640x360", "854x480", "1280x720", "1920x1080")
STATES = ("CONNECTING", "CONNECTED", "RECONNECTING", "RESTARTING", "DISCONNECTED", "DISABLED")


def _in(values: tuple[str, ...]) -> str:
    return ", ".join(f"'{v}'" for v in values)


def upgrade() -> None:
    op.create_table(
        "cameras",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("path", sa.String(64), nullable=False),
        sa.Column("rtsp_url", sa.String(1024), nullable=False),
        sa.Column("fps", sa.SmallInteger(), nullable=False),
        sa.Column("resolution", sa.String(16), server_default="1280x720", nullable=False),
        sa.Column("enabled", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("fps BETWEEN 1 AND 60", name=op.f("ck_cameras_fps_range")),
        sa.CheckConstraint(f"resolution IN ({_in(RESOLUTIONS)})", name=op.f("ck_cameras_resolution_enum")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_cameras")),
        sa.UniqueConstraint("path", name=op.f("uq_cameras_path")),
    )
    op.create_table(
        "camera_logs",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("camera_id", sa.Uuid(), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("raw_log", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint(f"state IN ({_in(STATES)})", name=op.f("ck_camera_logs_state_enum")),
        sa.ForeignKeyConstraint(
            ["camera_id"],
            ["cameras.id"],
            name=op.f("fk_camera_logs_camera_id_cameras"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_camera_logs")),
    )
    op.create_index(
        "ix_camera_logs_camera_id_created_at",
        "camera_logs",
        ["camera_id", sa.text("created_at DESC")],
    )


def downgrade() -> None:
    op.drop_index("ix_camera_logs_camera_id_created_at", table_name="camera_logs")
    op.drop_table("camera_logs")
    op.drop_table("cameras")
