"""Status and category vocabularies for the core models.

Stored as VARCHAR plus a CHECK constraint (not native PostgreSQL ENUM types), so
adding a value later is a simple constraint change in a migration instead of an
`ALTER TYPE`, which cannot run inside a transaction on older servers.
"""

from enum import StrEnum

from sqlalchemy import Enum


class VideoStatus(StrEnum):
    UPLOADED = "uploaded"  # stored in object storage, not processed yet
    PROCESSING = "processing"  # audio/keyframe/transcript extraction running
    PROCESSED = "processed"  # media breakdown finished
    FAILED = "failed"  # media processing failed


class ClaimStatus(StrEnum):
    EXTRACTED = "extracted"  # pulled from speech/captions, not assessed yet
    NORMALIZED = "normalized"  # rewritten into structured form
    CHECK_WORTHY = "check_worthy"  # selected for verification
    NOT_CHECK_WORTHY = "not_check_worthy"  # opinion, satire, or not checkable


class RunStatus(StrEnum):
    """Lifecycle of a verification run."""

    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class AgentRunStatus(StrEnum):
    """Lifecycle of one agent/tool step inside a verification run."""

    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    SKIPPED = "skipped"  # the planner decided this step was not needed
    TIMED_OUT = "timed_out"


class Verdict(StrEnum):
    TRUE = "true"
    FALSE = "false"
    MISLEADING = "misleading"  # real content, misleading or out-of-context framing
    UNVERIFIED = "unverified"  # evidence too weak or conflicting to decide


class EvidenceType(StrEnum):
    TRANSCRIPT = "transcript"
    OCR_TEXT = "ocr_text"
    KEYFRAME = "keyframe"
    FACT_CHECK = "fact_check"
    NEWS_ARTICLE = "news_article"
    OFFICIAL_SOURCE = "official_source"
    REVERSE_SEARCH = "reverse_search"
    PROVENANCE = "provenance"
    VISUAL_CUE = "visual_cue"
    FORENSICS = "forensics"
    OTHER = "other"


class Stance(StrEnum):
    SUPPORTS = "supports"
    REFUTES = "refutes"
    NEUTRAL = "neutral"  # related but neither supports nor refutes


class ReviewOutcome(StrEnum):
    APPROVED = "approved"  # verdict published as generated
    EDITED = "edited"  # reviewer changed the verdict or summary
    REJECTED = "rejected"  # verdict not to be published


def str_enum(enum_cls: type[StrEnum], name: str) -> Enum:
    """VARCHAR + named CHECK constraint, storing the enum *values* ("completed")."""
    return Enum(
        enum_cls,
        name=name,
        native_enum=False,
        create_constraint=True,
        length=32,
        validate_strings=True,
        values_callable=lambda cls: [member.value for member in cls],
    )
