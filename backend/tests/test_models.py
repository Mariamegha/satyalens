"""Core model metadata: tables, keys, nullability, types and constraints (no database)."""

import io
from enum import StrEnum
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import RelationshipProperty, configure_mappers
from sqlalchemy.schema import CreateTable

from app.db import models
from app.db.base import Base
from app.db.models import enums

BACKEND_DIR = Path(__file__).resolve().parents[1]
EXPECTED_TABLES = {
    "videos",
    "claims",
    "verification_runs",
    "agent_runs",
    "evidence_items",
    "review_decisions",
}

# (table, column) -> (referenced "table.column", ON DELETE)
EXPECTED_FKS = {
    ("claims", "video_id"): ("videos.id", "CASCADE"),
    ("verification_runs", "video_id"): ("videos.id", "CASCADE"),
    ("agent_runs", "verification_run_id"): ("verification_runs.id", "CASCADE"),
    ("evidence_items", "verification_run_id"): ("verification_runs.id", "CASCADE"),
    ("evidence_items", "claim_id"): ("claims.id", "CASCADE"),
    ("review_decisions", "verification_run_id"): ("verification_runs.id", "CASCADE"),
}

# Columns that must be nullable; every other column must be NOT NULL.
EXPECTED_NULLABLE = {
    "videos": {
        "duration_seconds",
        # F1.1 media metadata: NULL until the worker has inspected the stored video.
        "container_format",
        "width",
        "height",
        "video_codec",
        "frame_rate",
        "has_audio",
        "audio_codec",
        "media_inspected_at",
    },
    "claims": {"normalized_text", "language"},
    "verification_runs": {"started_at", "completed_at", "verdict", "confidence", "summary"},
    "agent_runs": {"error_type", "error_message", "started_at", "completed_at"},
    "evidence_items": {"claim_id", "source_url", "stance"},
    "review_decisions": {"reviewer_id", "notes"},
}

# (table, column) -> StrEnum the column stores
EXPECTED_ENUMS: dict[tuple[str, str], type[StrEnum]] = {
    ("videos", "status"): enums.VideoStatus,
    ("claims", "status"): enums.ClaimStatus,
    ("verification_runs", "status"): enums.RunStatus,
    ("verification_runs", "verdict"): enums.Verdict,
    ("agent_runs", "status"): enums.AgentRunStatus,
    ("evidence_items", "evidence_type"): enums.EvidenceType,
    ("evidence_items", "stance"): enums.Stance,
    ("review_decisions", "decision"): enums.ReviewOutcome,
}

JSONB_COLUMNS = {
    ("agent_runs", "input_metadata"),
    ("agent_runs", "output_metadata"),
    ("evidence_items", "metadata"),
}


def table(name: str) -> sa.Table:
    return Base.metadata.tables[name]


# ---------------------------------------------------------------- registration


def test_all_core_tables_are_registered() -> None:
    assert set(Base.metadata.tables) == EXPECTED_TABLES


def test_mappers_configure_without_errors() -> None:
    configure_mappers()  # resolves every relationship() string reference


def test_models_package_exports_every_model() -> None:
    mapped = {mapper.class_.__name__ for mapper in Base.registry.mappers}
    assert mapped <= set(models.__all__)


# ---------------------------------------------------------------- keys and types


@pytest.mark.parametrize("table_name", sorted(EXPECTED_TABLES))
def test_uuid_primary_key(table_name: str) -> None:
    pk = list(table(table_name).primary_key.columns)
    assert [c.name for c in pk] == ["id"]
    column = pk[0]
    assert isinstance(column.type, sa.UUID)
    assert column.default is not None  # Python-side uuid4
    assert column.server_default is not None
    assert "gen_random_uuid()" in str(column.server_default.arg)  # type: ignore[attr-defined]


@pytest.mark.parametrize("table_name", sorted(EXPECTED_TABLES))
def test_all_timestamps_are_timezone_aware(table_name: str) -> None:
    for column in table(table_name).columns:
        if isinstance(column.type, sa.DateTime):
            assert column.type.timezone is True, f"{table_name}.{column.name}"


@pytest.mark.parametrize("table_name", sorted(EXPECTED_TABLES))
def test_created_at_defaults_to_database_now(table_name: str) -> None:
    column = table(table_name).c.created_at
    assert column.nullable is False
    assert column.server_default is not None


def test_video_has_updated_at() -> None:
    column = table("videos").c.updated_at
    assert column.server_default is not None
    assert column.onupdate is not None


@pytest.mark.parametrize(("table_name", "column_name"), sorted(JSONB_COLUMNS))
def test_metadata_columns_are_jsonb_with_empty_default(table_name: str, column_name: str) -> None:
    column = table(table_name).c[column_name]
    assert isinstance(column.type, postgresql.JSONB)
    assert column.nullable is False
    assert column.server_default is not None
    assert "'{}'::jsonb" in str(column.server_default.arg)  # type: ignore[attr-defined]


def test_no_vector_or_binary_columns_yet() -> None:
    for tbl in Base.metadata.tables.values():
        for column in tbl.columns:
            assert "VECTOR" not in str(column.type).upper(), f"{tbl.name}.{column.name}"
            assert not isinstance(column.type, sa.LargeBinary), f"{tbl.name}.{column.name}"


# ---------------------------------------------------------------- relationships


def test_foreign_keys_and_delete_behaviour() -> None:
    found = {}
    for tbl in Base.metadata.tables.values():
        for fk in tbl.foreign_keys:
            found[(tbl.name, fk.parent.name)] = (fk.target_fullname, fk.ondelete)
    assert found == EXPECTED_FKS


@pytest.mark.parametrize(("table_name", "column_name"), sorted(EXPECTED_FKS))
def test_foreign_keys_are_indexed(table_name: str, column_name: str) -> None:
    indexes = table(table_name).indexes
    # An index whose first column is the FK makes joins and cascades cheap.
    assert any(next(iter(ix.columns)).name == column_name for ix in indexes)


@pytest.mark.parametrize(
    ("model", "attr", "target", "uselist"),
    [
        (models.Video, "claims", models.Claim, True),
        (models.Video, "verification_runs", models.VerificationRun, True),
        (models.Claim, "video", models.Video, False),
        (models.Claim, "evidence_items", models.EvidenceItem, True),
        (models.VerificationRun, "video", models.Video, False),
        (models.VerificationRun, "agent_runs", models.AgentRun, True),
        (models.VerificationRun, "evidence_items", models.EvidenceItem, True),
        (models.VerificationRun, "review_decisions", models.ReviewDecision, True),
        (models.AgentRun, "verification_run", models.VerificationRun, False),
        (models.EvidenceItem, "verification_run", models.VerificationRun, False),
        (models.EvidenceItem, "claim", models.Claim, False),
        (models.ReviewDecision, "verification_run", models.VerificationRun, False),
    ],
)
def test_relationships(model: type[Base], attr: str, target: type[Base], uselist: bool) -> None:
    rel = sa.inspect(model).relationships[attr]
    assert isinstance(rel, RelationshipProperty)
    assert rel.mapper.class_ is target
    assert rel.uselist is uselist
    # Async sessions cannot lazy-load; accidental lazy loads must fail loudly.
    assert rel.lazy == "raise"


@pytest.mark.parametrize(
    ("model", "attr"),
    [
        (models.Video, "claims"),
        (models.Video, "verification_runs"),
        (models.VerificationRun, "agent_runs"),
        (models.VerificationRun, "evidence_items"),
        (models.VerificationRun, "review_decisions"),
    ],
)
def test_owned_children_are_deleted_with_parent(model: type[Base], attr: str) -> None:
    rel = sa.inspect(model).relationships[attr]
    assert rel.cascade.delete and rel.cascade.delete_orphan
    assert rel.passive_deletes is True  # rely on ON DELETE CASCADE, no row-by-row loads


def test_a_video_can_have_many_verification_runs() -> None:
    # No uniqueness on video_id: re-checking a video adds another run.
    runs = table("verification_runs")
    unique_sets = [
        {c.name for c in con.columns}
        for con in runs.constraints
        if isinstance(con, sa.UniqueConstraint)
    ]
    assert {"video_id"} not in unique_sets
    assert not any(ix.unique for ix in runs.indexes)


# ---------------------------------------------------------------- nullability


@pytest.mark.parametrize("table_name", sorted(EXPECTED_TABLES))
def test_required_and_nullable_columns(table_name: str) -> None:
    nullable = {c.name for c in table(table_name).columns if c.nullable}
    assert nullable == EXPECTED_NULLABLE[table_name]


def test_verdict_and_confidence_stay_nullable_until_completion() -> None:
    runs = table("verification_runs")
    assert runs.c.verdict.nullable and runs.c.confidence.nullable
    checks = {
        str(con.name): str(con.sqltext)
        for con in runs.constraints
        if isinstance(con, sa.CheckConstraint)
    }
    rule = checks["ck_verification_runs_verdict_only_when_completed"]
    assert "status = 'completed'" in rule
    assert "verdict IS NULL AND confidence IS NULL" in rule


# ---------------------------------------------------------------- enums and constraints


@pytest.mark.parametrize(("table_name", "column_name"), sorted(EXPECTED_ENUMS))
def test_status_columns_are_checked_varchar(table_name: str, column_name: str) -> None:
    column_type = table(table_name).c[column_name].type
    assert isinstance(column_type, sa.Enum)
    assert column_type.native_enum is False  # VARCHAR + CHECK, no PG enum type
    assert column_type.create_constraint is True
    expected = [member.value for member in EXPECTED_ENUMS[(table_name, column_name)]]
    assert list(column_type.enums) == expected


def test_uniqueness_constraints() -> None:
    assert table("videos").c.storage_key.unique is True
    agent_uniques = [
        tuple(c.name for c in con.columns)
        for con in table("agent_runs").constraints
        if isinstance(con, sa.UniqueConstraint)
    ]
    assert ("verification_run_id", "agent_name", "attempt") in agent_uniques


@pytest.mark.parametrize("table_name", sorted(EXPECTED_TABLES))
def test_ddl_compiles_for_postgresql(table_name: str) -> None:
    dialect = postgresql.dialect()  # type: ignore[no-untyped-call]
    ddl = str(CreateTable(table(table_name)).compile(dialect=dialect))
    assert f"CREATE TABLE {table_name}" in ddl
    assert "TIMESTAMP WITH TIME ZONE" in ddl


# ---------------------------------------------------------------- migrations


def alembic_config(output: io.StringIO | None = None) -> Config:
    cfg = Config(str(BACKEND_DIR / "alembic.ini"), output_buffer=output)
    cfg.attributes["configure_logger"] = False
    return cfg


def test_single_linear_migration_history() -> None:
    script = ScriptDirectory.from_config(alembic_config())
    assert script.get_heads() == ["0003"]
    chain = [rev.revision for rev in script.walk_revisions()]
    assert chain == ["0003", "0002", "0001"]


def test_video_media_constraints() -> None:
    checks = {
        str(con.name): str(con.sqltext)
        for con in table("videos").constraints
        if isinstance(con, sa.CheckConstraint)
    }
    assert checks["ck_videos_width_positive"] == "width IS NULL OR width > 0"
    assert checks["ck_videos_height_positive"] == "height IS NULL OR height > 0"
    assert checks["ck_videos_frame_rate_positive"] == "frame_rate IS NULL OR frame_rate > 0"
    assert "media_inspected_at IS NULL" in checks["ck_videos_media_fields_set_when_inspected"]


def test_offline_migration_sql_creates_every_model_table() -> None:
    """Migrations and models agree on the table set (no database needed)."""
    buffer = io.StringIO()
    command.upgrade(alembic_config(buffer), "head", sql=True)
    sql = buffer.getvalue()

    for table_name in EXPECTED_TABLES:
        assert f"CREATE TABLE {table_name} (" in sql
    assert "CREATE EXTENSION IF NOT EXISTS vector" in sql


def test_application_never_creates_tables_itself() -> None:
    """Schema changes go through Alembic only."""
    offenders = [
        path.relative_to(BACKEND_DIR)
        for path in (BACKEND_DIR / "app").rglob("*.py")
        if ".create_all(" in path.read_text(encoding="utf-8")
    ]
    assert offenders == []
