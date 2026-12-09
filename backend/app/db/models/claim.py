import uuid
from typing import TYPE_CHECKING

from sqlalchemy import ForeignKey, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, CreatedAtMixin, UUIDPrimaryKeyMixin
from app.db.models.enums import ClaimStatus, str_enum

if TYPE_CHECKING:
    from app.db.models.evidence import EvidenceItem
    from app.db.models.video import Video


class Claim(UUIDPrimaryKeyMixin, CreatedAtMixin, Base):
    """A factual claim made in a video (spoken, captioned or on screen)."""

    __tablename__ = "claims"

    video_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("videos.id", ondelete="CASCADE"), index=True
    )
    original_text: Mapped[str] = mapped_column(Text)
    normalized_text: Mapped[str | None] = mapped_column(Text)
    language: Mapped[str | None] = mapped_column(String(16))  # BCP 47 tag, e.g. "hi", "en-IN"
    status: Mapped[ClaimStatus] = mapped_column(
        str_enum(ClaimStatus, "claim_status"),
        default=ClaimStatus.EXTRACTED,
        server_default=ClaimStatus.EXTRACTED.value,
    )

    video: Mapped["Video"] = relationship(back_populates="claims", lazy="raise")
    # Deleting a claim deletes evidence about it (mirrors ON DELETE CASCADE). No
    # delete-orphan: evidence is owned by its verification run, not by the claim.
    evidence_items: Mapped[list["EvidenceItem"]] = relationship(
        back_populates="claim",
        cascade="save-update, merge, delete",
        passive_deletes=True,
        lazy="raise",
    )
