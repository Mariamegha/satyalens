import uuid
from typing import TYPE_CHECKING

from sqlalchemy import ForeignKey, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, CreatedAtMixin, UUIDPrimaryKeyMixin
from app.db.models.enums import ReviewOutcome, str_enum

if TYPE_CHECKING:
    from app.db.models.verification import VerificationRun


class ReviewDecision(UUIDPrimaryKeyMixin, CreatedAtMixin, Base):
    """A human fact-checker's decision on a run. Append-only: several decisions per
    run form the review history; the latest one is the current decision."""

    __tablename__ = "review_decisions"

    verification_run_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("verification_runs.id", ondelete="CASCADE"), index=True
    )
    # Free-form until authentication exists; the auth phase will link it to users.
    reviewer_id: Mapped[str | None] = mapped_column(String(128))
    decision: Mapped[ReviewOutcome] = mapped_column(str_enum(ReviewOutcome, "review_outcome"))
    notes: Mapped[str | None] = mapped_column(Text)

    verification_run: Mapped["VerificationRun"] = relationship(
        back_populates="review_decisions", lazy="raise"
    )
