"""initial: verify pgvector extension

Baseline migration. It creates no application tables. It proves the migration
workflow end to end and guarantees the `vector` extension (pgvector) exists, which
later migrations need for embedding columns.

- Fails with a clear message if the server does not ship pgvector at all.
- Otherwise runs `CREATE EXTENSION IF NOT EXISTS vector` (a no-op when the
  docker-compose init script already created it).

Revision ID: 0001
Revises:
Create Date: 2026-12-09 16:37:34.909810

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import context, op

# revision identifiers, used by Alembic.
revision: str = "0001"
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Ensure pgvector is installed in this database."""
    # With `--sql` (offline) there is no connection to inspect; just emit the DDL.
    if not context.is_offline_mode():
        available = (
            op.get_bind()
            .execute(sa.text("SELECT 1 FROM pg_available_extensions WHERE name = 'vector'"))
            .scalar()
        )
        if available is None:
            raise RuntimeError(
                "PostgreSQL extension 'vector' (pgvector) is not available on this server. "
                "Use the pgvector/pgvector image from infra/docker-compose.yml or install "
                "pgvector, then rerun the migration."
            )
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")


def downgrade() -> None:
    """Deliberately keeps the extension.

    Dropping `vector` would fail or destroy data once any table uses it, and the
    docker-compose init script installs it independently of migrations anyway.
    """
