import uuid
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import (
    CheckConstraint,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, CreatedAtMixin, UUIDPrimaryKeyMixin
from app.db.models.enums import AgentRunStatus, RunStatus, Verdict, str_enum

if TYPE_CHECKING:
    from app.db.models.evidence import EvidenceItem
    from app.db.models.review import ReviewDecision
    from app.db.models.video import Video


class VerificationRun(UUIDPrimaryKeyMixin, CreatedAtMixin, Base):
    """One end-to-end check of a video. A video can be re-checked: many runs per video."""

    __tablename__ = "verification_runs"
    __table_args__ = (
        CheckConstraint(
            "confidence IS NULL OR (confidence >= 0 AND confidence <= 1)",
            name="confidence_between_0_and_1",
        ),
        # A verdict and confidence only exist once the run has completed.
        CheckConstraint(
            "status = 'completed' OR (verdict IS NULL AND confidence IS NULL)",
            name="verdict_only_when_completed",
        ),
        CheckConstraint(
            "completed_at IS NULL OR started_at IS NULL OR completed_at >= started_at",
            name="completed_after_started",
        ),
        # "Latest run for this video" is the common lookup.
        Index("ix_verification_runs_video_id_created_at", "video_id", "created_at"),
    )

    video_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("videos.id", ondelete="CASCADE"))
    status: Mapped[RunStatus] = mapped_column(
        str_enum(RunStatus, "run_status"),
        default=RunStatus.PENDING,
        server_default=RunStatus.PENDING.value,
        index=True,
    )
    started_at: Mapped[datetime | None]
    completed_at: Mapped[datetime | None]
    verdict: Mapped[Verdict | None] = mapped_column(str_enum(Verdict, "verdict"))
    confidence: Mapped[float | None] = mapped_column(Float)  # calibrated probability, 0..1
    summary: Mapped[str | None] = mapped_column(Text)

    video: Mapped["Video"] = relationship(back_populates="verification_runs", lazy="raise")
    agent_runs: Mapped[list["AgentRun"]] = relationship(
        back_populates="verification_run",
        cascade="all, delete-orphan",
        passive_deletes=True,
        lazy="raise",
        order_by="AgentRun.created_at",
    )
    evidence_items: Mapped[list["EvidenceItem"]] = relationship(
        back_populates="verification_run",
        cascade="all, delete-orphan",
        passive_deletes=True,
        lazy="raise",
    )
    review_decisions: Mapped[list["ReviewDecision"]] = relationship(
        back_populates="verification_run",
        cascade="all, delete-orphan",
        passive_deletes=True,
        lazy="raise",
        order_by="ReviewDecision.created_at",
    )


class AgentRun(UUIDPrimaryKeyMixin, CreatedAtMixin, Base):
    """One agent/tool step inside a verification run (one row per attempt)."""

    __tablename__ = "agent_runs"
    __table_args__ = (
        UniqueConstraint(
            "verification_run_id",
            "agent_name",
            "attempt",
            name="uq_agent_runs_run_agent_attempt",
        ),
        CheckConstraint("attempt >= 1", name="attempt_positive"),
        CheckConstraint(
            "completed_at IS NULL OR started_at IS NULL OR completed_at >= started_at",
            name="completed_after_started",
        ),
    )

    verification_run_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("verification_runs.id", ondelete="CASCADE"), index=True
    )
    agent_name: Mapped[str] = mapped_column(String(64))  # e.g. "claim", "provenance"
    attempt: Mapped[int] = mapped_column(Integer, default=1, server_default=text("1"))
    status: Mapped[AgentRunStatus] = mapped_column(
        str_enum(AgentRunStatus, "agent_run_status"),
        default=AgentRunStatus.PENDING,
        server_default=AgentRunStatus.PENDING.value,
    )
    # Small JSON summaries (parameters, counts, model names, object keys), never
    # secrets, credentials or large payloads; big artefacts go to object storage.
    input_metadata: Mapped[dict[str, Any]] = mapped_column(
        default=dict, server_default=text("'{}'::jsonb")
    )
    output_metadata: Mapped[dict[str, Any]] = mapped_column(
        default=dict, server_default=text("'{}'::jsonb")
    )
    # Sanitised for storage: an error class and a short message without stack
    # traces, connection strings or credentials.
    error_type: Mapped[str | None] = mapped_column(String(128))
    error_message: Mapped[str | None] = mapped_column(Text)
    started_at: Mapped[datetime | None]
    completed_at: Mapped[datetime | None]

    verification_run: Mapped["VerificationRun"] = relationship(
        back_populates="agent_runs", lazy="raise"
    )
