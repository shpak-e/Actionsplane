"""the regression check on pull requests

``repos.block_regressions`` makes the check fail instead of warn, and ``repos.regression_error``
says why a repo's pull requests can't be checked at all. ``campaign_findings.verified_at``
remembers that a campaign's fix was confirmed even if the finding comes back; it's filled in for
findings that are resolved today. Two tables: the check of each pull request, and the regressions
an operator accepted.

Revision ID: 0018_regression_check
Revises: 0017_campaign_targets_retry_at
Create Date: 2026-12-30
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "0018_regression_check"
down_revision: str | None = "0017_campaign_targets_retry_at"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "repos",
        sa.Column("block_regressions", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.add_column("repos", sa.Column("regression_error", sa.Text(), nullable=True))
    op.add_column(
        "campaign_findings", sa.Column("verified_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.execute(
        "UPDATE campaign_findings SET verified_at = audit_findings.resolved_at "
        "FROM audit_findings WHERE audit_findings.fingerprint = campaign_findings.fingerprint "
        "AND audit_findings.resolved_at IS NOT NULL"
    )
    op.create_table(
        "regression_checks",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("repo_id", sa.BigInteger(), sa.ForeignKey("repos.id"), nullable=False),
        sa.Column("pr_number", sa.BigInteger(), nullable=False),
        sa.Column("open", sa.Boolean(), nullable=False),
        sa.Column("requests", sa.Integer(), nullable=False),
        sa.Column("handled", sa.Integer(), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("retry_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("claimed_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("title", sa.Text(), nullable=True),
        sa.Column("url", sa.String(512), nullable=True),
        sa.Column("base_ref", sa.String(255), nullable=True),
        sa.Column("head_sha", sa.String(64), nullable=True),
        sa.Column("left_sha", sa.String(64), nullable=True),
        sa.Column("check_run_id", sa.BigInteger(), nullable=True),
        sa.Column("conclusion", sa.String(16), nullable=True),
        sa.Column("blocking", sa.Boolean(), nullable=True),
        sa.Column("protected", JSONB(), nullable=True),
        sa.Column("regressions", JSONB(), nullable=True),
        sa.Column("excused", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("checked_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("repo_id", "pr_number", name="uq_regression_check_pr"),
    )
    op.create_index("ix_regression_checks_open", "regression_checks", ["open", "repo_id"])
    op.create_table(
        "accepted_regressions",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("repo_id", sa.BigInteger(), sa.ForeignKey("repos.id"), nullable=False),
        sa.Column("pr_number", sa.BigInteger(), nullable=False),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("accepted_by", sa.String(255), nullable=False),
        sa.Column("accepted_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("repo_id", "pr_number", "fingerprint", name="uq_accepted_regression"),
    )


def downgrade() -> None:
    op.drop_table("accepted_regressions")
    op.drop_table("regression_checks")
    op.drop_column("campaign_findings", "verified_at")
    op.drop_column("repos", "regression_error")
    op.drop_column("repos", "block_regressions")
