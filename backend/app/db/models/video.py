from typing import TYPE_CHECKING

from sqlalchemy import BigInteger, CheckConstraint, Float, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin
from app.db.models.enums import VideoStatus, str_enum

if TYPE_CHECKING:
    from app.db.models.claim import Claim
    from app.db.models.verification import VerificationRun


class Video(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A submitted video. The bytes live in object storage; only the key is stored here."""

    __tablename__ = "videos"
    __table_args__ = (
        CheckConstraint("size_bytes >= 0", name="size_bytes_non_negative"),
        CheckConstraint(
            "duration_seconds IS NULL OR duration_seconds >= 0",
            name="duration_non_negative",
        ),
    )
    # Fetch server-generated created_at/updated_at with RETURNING on INSERT and UPDATE,
    # so they never need a lazy (async-unsafe) reload.
    __mapper_args__ = {"eager_defaults": True}

    original_filename: Mapped[str] = mapped_column(String(512))
    storage_key: Mapped[str] = mapped_column(Text, unique=True)  # object key in the media bucket
    mime_type: Mapped[str] = mapped_column(String(127))
    size_bytes: Mapped[int] = mapped_column(BigInteger)
    duration_seconds: Mapped[float | None] = mapped_column(Float)  # known after processing
    status: Mapped[VideoStatus] = mapped_column(
        str_enum(VideoStatus, "video_status"),
        default=VideoStatus.UPLOADED,
        server_default=VideoStatus.UPLOADED.value,
        index=True,
    )

    claims: Mapped[list["Claim"]] = relationship(
        back_populates="video",
        cascade="all, delete-orphan",
        passive_deletes=True,
        lazy="raise",
    )
    verification_runs: Mapped[list["VerificationRun"]] = relationship(
        back_populates="video",
        cascade="all, delete-orphan",
        passive_deletes=True,
        lazy="raise",
        order_by="VerificationRun.created_at",
    )
