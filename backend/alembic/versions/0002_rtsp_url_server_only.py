"""cameras.rtsp_url holds the RTSP server only; the stream URL is rtsp_url + "/" + path

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-12

Rows written under 0001 hold a full stream URL (rtsp://host:8554/door). The upgrade cuts each one back
to scheme://netloc. The URL's old path is dropped, not compared with cameras.path: where the two differed
the camera was already inconsistent (the UI showed one stream name, the ingest read another), and `path`
is the field the spec defines as the MediaMTX stream name, so it wins. Such rows are logged so the
operator can check them.

Done in Python rather than SQL because splitting a URL with credentials and IPv6 hosts correctly is
what urlsplit is for; the table holds one row per camera, so the row-by-row update costs nothing.
"""

import logging
from collections.abc import Sequence
from urllib.parse import urlsplit

import sqlalchemy as sa
from alembic import op

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

log = logging.getLogger("alembic.runtime.migration")

# Typed as String so "+" compiles to SQL "||" in downgrade.
cameras = sa.table(
    "cameras", sa.column("id", sa.Uuid()), sa.column("path", sa.String()), sa.column("rtsp_url", sa.String())
)


def upgrade() -> None:
    conn = op.get_bind()
    for row in conn.execute(sa.select(cameras.c.id, cameras.c.path, cameras.c.rtsp_url)).all():
        parts = urlsplit(row.rtsp_url)
        base = f"{parts.scheme}://{parts.netloc}"
        old_path = parts.path.strip("/")
        if old_path and old_path != row.path:
            log.warning(
                "camera %s: rtsp_url pointed at stream %r but path is %r; it now ingests %s/%s",
                row.id,
                old_path,
                row.path,
                base,
                row.path,
            )
        if base != row.rtsp_url:
            conn.execute(sa.update(cameras).where(cameras.c.id == row.id).values(rtsp_url=base))


def downgrade() -> None:
    # Rebuilds the full URL from path; exact for every row the upgrade did not warn about.
    op.execute(
        sa.update(cameras).values(rtsp_url=sa.func.rtrim(cameras.c.rtsp_url, "/") + "/" + cameras.c.path)
    )
