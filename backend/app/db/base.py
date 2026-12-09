"""Declarative base and column conventions shared by all ORM models and by Alembic.

Conventions (see docs/adr/0002-core-data-model.md):
- Primary keys are UUIDs, generated in Python (`uuid.uuid4`) and, as a fallback for
  raw SQL inserts, by PostgreSQL (`gen_random_uuid()`).
- Timestamps are `TIMESTAMP WITH TIME ZONE`, set by the database clock (`now()`).
- `dict[str, Any]` columns are JSONB.
- Model modules are imported in `app.db.models`, which `migrations/env.py` imports,
  so Alembic autogenerate always sees every table.
"""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import MetaData, func, text
from sqlalchemy.dialects.postgresql import JSONB, TIMESTAMP, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

# Deterministic constraint names, so Alembic can generate, compare and drop them
# reliably instead of relying on database-generated names.
NAMING_CONVENTION = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)

    type_annotation_map = {
        uuid.UUID: UUID(as_uuid=True),
        datetime: TIMESTAMP(timezone=True),
        dict[str, Any]: JSONB,
    }


class UUIDPrimaryKeyMixin:
    id: Mapped[uuid.UUID] = mapped_column(
        primary_key=True,
        default=uuid.uuid4,
        server_default=text("gen_random_uuid()"),
    )


class CreatedAtMixin:
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class TimestampMixin(CreatedAtMixin):
    # onupdate is applied by the ORM on UPDATE; raw SQL updates must set it themselves.
    updated_at: Mapped[datetime] = mapped_column(server_default=func.now(), onupdate=func.now())
