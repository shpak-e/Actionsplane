"""functional index on repos (lower(owner), lower(name)) — the slug lookup hot path

``get_repo_by_owner_name`` compares ``lower(owner)``/``lower(name)`` (GitHub slugs are
case-insensitive), and a plain b-tree on the raw columns cannot serve an expression predicate — so
every add-repo call, every offline-sync repo, and every ingest path that resolves a slug did a
sequential scan of ``repos``. Harmless at three repos, quadratic-feeling at fleet scale where a
sweep resolves hundreds of slugs per tick.

Built ``CONCURRENTLY`` on Postgres (outside a transaction, hence the autocommit block); a plain
create on sqlite, which supports expression indexes too.

Revision ID: 0016_repos_lower_slug_index
Revises: 0015_api_tokens
Create Date: 2026-07-26
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0016_repos_lower_slug_index"
down_revision: str | None = "0015_api_tokens"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_NAME = "ix_repos_lower_owner_name"
_DEFN = "repos (lower(owner), lower(name))"


def _is_postgres() -> bool:
    return op.get_bind().dialect.name == "postgresql"


def upgrade() -> None:
    if _is_postgres():
        with op.get_context().autocommit_block():
            op.execute(f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {_NAME} ON {_DEFN}")
    else:
        op.execute(f"CREATE INDEX IF NOT EXISTS {_NAME} ON {_DEFN}")


def downgrade() -> None:
    if _is_postgres():
        with op.get_context().autocommit_block():
            op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {_NAME}")
    else:
        op.execute(f"DROP INDEX IF EXISTS {_NAME}")
