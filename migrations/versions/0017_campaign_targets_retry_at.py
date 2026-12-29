"""campaigns that run in the background: retry_at, interruptions, opening_prs

Campaigns now run in the worker, which claims one repo at a time from this table. ``retry_at`` holds
a rate-limited repo back until GitHub accepts requests again, and doubles as the claim's expiry so a
repo whose worker died is picked up again. ``interruptions`` counts how often that happened, so a
repo that crashes every worker is eventually given up on. ``campaigns.opening_prs`` marks a round of
PRs that isn't finished, so its end is noticed exactly once.

Revision ID: 0017_campaign_targets_retry_at
Revises: 0016_repos_lower_slug_index
Create Date: 2026-12-29
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0017_campaign_targets_retry_at"
down_revision: str | None = "0016_repos_lower_slug_index"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "campaigns",
        sa.Column("opening_prs", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.add_column(
        "campaign_targets", sa.Column("retry_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column(
        "campaign_targets",
        sa.Column("interruptions", sa.Integer(), nullable=False, server_default="0"),
    )
    op.create_index("ix_campaign_targets_status", "campaign_targets", ["status", "campaign_id"])


def downgrade() -> None:
    op.drop_index("ix_campaign_targets_status", table_name="campaign_targets")
    op.drop_column("campaign_targets", "interruptions")
    op.drop_column("campaign_targets", "retry_at")
    op.drop_column("campaigns", "opening_prs")
