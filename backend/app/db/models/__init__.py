"""All ORM models. Importing this package registers every table on `Base.metadata`
(Alembic's `migrations/env.py` imports it for autogenerate)."""

from app.db.models.claim import Claim
from app.db.models.enums import (
    AgentRunStatus,
    ClaimStatus,
    EvidenceType,
    ReviewOutcome,
    RunStatus,
    Stance,
    Verdict,
    VideoStatus,
)
from app.db.models.evidence import EvidenceItem
from app.db.models.review import ReviewDecision
from app.db.models.verification import AgentRun, VerificationRun
from app.db.models.video import Video

__all__ = [
    "AgentRun",
    "AgentRunStatus",
    "Claim",
    "ClaimStatus",
    "EvidenceItem",
    "EvidenceType",
    "ReviewDecision",
    "ReviewOutcome",
    "RunStatus",
    "Stance",
    "Verdict",
    "VerificationRun",
    "Video",
    "VideoStatus",
]
