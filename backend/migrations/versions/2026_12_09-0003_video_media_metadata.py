"""video media metadata

Adds the metadata the worker extracts with ffprobe (F1.1) to `videos`. Every
column is nullable: existing rows and new uploads stay NULL until the worker has
inspected the stored object, which it records in `media_inspected_at`.
`duration_seconds` already exists and is reused, not duplicated.

Additive only (no data rewrite), so it is safe on a table with rows.

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-09 21:54:37.477507

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "0003"
down_revision: str | Sequence[str] | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

CHECKS = {
    # Names follow the naming convention: ck_<table>_<name>.
    "ck_videos_width_positive": "width IS NULL OR width > 0",
    "ck_videos_height_positive": "height IS NULL OR height > 0",
    "ck_videos_frame_rate_positive": "frame_rate IS NULL OR frame_rate > 0",
    "ck_videos_media_fields_set_when_inspected": (
        "media_inspected_at IS NULL"
        " OR (width IS NOT NULL AND height IS NOT NULL AND has_audio IS NOT NULL)"
    ),
}


def upgrade() -> None:
    op.add_column("videos", sa.Column("container_format", sa.String(length=64), nullable=True))
    op.add_column("videos", sa.Column("width", sa.Integer(), nullable=True))
    op.add_column("videos", sa.Column("height", sa.Integer(), nullable=True))
    op.add_column("videos", sa.Column("video_codec", sa.String(length=32), nullable=True))
    op.add_column("videos", sa.Column("frame_rate", sa.Float(), nullable=True))
    op.add_column("videos", sa.Column("has_audio", sa.Boolean(), nullable=True))
    op.add_column("videos", sa.Column("audio_codec", sa.String(length=32), nullable=True))
    op.add_column(
        "videos",
        sa.Column("media_inspected_at", postgresql.TIMESTAMP(timezone=True), nullable=True),
    )
    for name, condition in CHECKS.items():
        op.create_check_constraint(op.f(name), "videos", condition)


def downgrade() -> None:
    for name in reversed(CHECKS):
        op.drop_constraint(op.f(name), "videos", type_="check")
    op.drop_column("videos", "media_inspected_at")
    op.drop_column("videos", "audio_codec")
    op.drop_column("videos", "has_audio")
    op.drop_column("videos", "frame_rate")
    op.drop_column("videos", "video_codec")
    op.drop_column("videos", "height")
    op.drop_column("videos", "width")
    op.drop_column("videos", "container_format")
