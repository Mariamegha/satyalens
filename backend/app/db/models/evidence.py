import uuid
from typing import TYPE_CHECKING, Any

from sqlalchemy import ForeignKey, Text, text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, CreatedAtMixin, UUIDPrimaryKeyMixin
from app.db.models.enums import EvidenceType, Stance, str_enum

if TYPE_CHECKING:
    from app.db.models.claim import Claim
    from app.db.models.verification import VerificationRun


class EvidenceItem(UUIDPrimaryKeyMixin, CreatedAtMixin, Base):
    """A piece of evidence gathered during a run, about one claim or the whole video."""

    __tablename__ = "evidence_items"

    verification_run_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("verification_runs.id", ondelete="CASCADE"), index=True
    )
    # NULL when the evidence is about the video as a whole (e.g. footage provenance).
    claim_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("claims.id", ondelete="CASCADE"), index=True
    )
    evidence_type: Mapped[EvidenceType] = mapped_column(str_enum(EvidenceType, "evidence_type"))
    source_url: Mapped[str | None] = mapped_column(Text)  # URL or internal reference
    content: Mapped[str] = mapped_column(Text)  # quoted text or description
    stance: Mapped[Stance | None] = mapped_column(str_enum(Stance, "stance"))
    # Attribute is `meta` because `metadata` is reserved by SQLAlchemy's declarative
    # base; the column itself is named "metadata".
    meta: Mapped[dict[str, Any]] = mapped_column(
        "metadata", default=dict, server_default=text("'{}'::jsonb")
    )

    verification_run: Mapped["VerificationRun"] = relationship(
        back_populates="evidence_items", lazy="raise"
    )
    claim: Mapped["Claim | None"] = relationship(back_populates="evidence_items", lazy="raise")
