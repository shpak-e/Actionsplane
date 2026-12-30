"""ORM models mirroring the data-model sketch in plan §7.

Event-sourced run history: every workflow_run / workflow_job event is stored with its raw
JSONB payload; fast metrics come from materialised views (defined in migrations, not here).
This module defines the core relational tables only — enough to scaffold Phase 1 migrations.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    false,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from actionsplane.db.base import Base


class Installation(Base):
    __tablename__ = "github_installations"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)  # GitHub installation id
    account_login: Mapped[str] = mapped_column(String(255))
    account_type: Mapped[str] = mapped_column(String(32))  # User | Organization
    installed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))

    repos: Mapped[list[Repo]] = relationship(back_populates="installation")


class Repo(Base):
    __tablename__ = "repos"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)  # GitHub repo id
    installation_id: Mapped[int] = mapped_column(ForeignKey("github_installations.id"))
    owner: Mapped[str] = mapped_column(String(255))
    name: Mapped[str] = mapped_column(String(255))
    default_branch: Mapped[str] = mapped_column(String(255), default="main")
    watched: Mapped[bool] = mapped_column(Boolean, default=True)
    archived: Mapped[bool] = mapped_column(Boolean, default=False)
    # The regression check fails instead of warning. Only an operator changes it.
    block_regressions: Mapped[bool] = mapped_column(default=False, server_default=false())
    # Why the last sweep couldn't check this repo's pull requests.
    regression_error: Mapped[str | None] = mapped_column(Text, nullable=True)

    installation: Mapped[Installation] = relationship(back_populates="repos")


class Workflow(Base):
    __tablename__ = "workflows"

    id: Mapped[int] = mapped_column(
        BigInteger().with_variant(Integer, "sqlite"), primary_key=True, autoincrement=True
    )
    repo_id: Mapped[int] = mapped_column(ForeignKey("repos.id"))
    path: Mapped[str] = mapped_column(String(512))
    name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    state: Mapped[str] = mapped_column(String(32), default="active")
    last_modified_sha: Mapped[str | None] = mapped_column(String(64), nullable=True)
    parsed_ast: Mapped[dict | None] = mapped_column(JSONB, nullable=True)


class WorkflowRun(Base):
    __tablename__ = "workflow_runs"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)  # GitHub run id
    repo_id: Mapped[int] = mapped_column(ForeignKey("repos.id"))
    workflow_id: Mapped[int | None] = mapped_column(ForeignKey("workflows.id"), nullable=True)
    run_number: Mapped[int] = mapped_column(BigInteger)
    head_branch: Mapped[str | None] = mapped_column(String(255), nullable=True)
    head_sha: Mapped[str | None] = mapped_column(String(64), nullable=True)
    event: Mapped[str | None] = mapped_column(String(64), nullable=True)
    status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    conclusion: Mapped[str | None] = mapped_column(String(32), nullable=True)
    created_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # GitHub's run `updated_at` — monotonic across state transitions. Gates the upsert so a
    # late, out-of-order webhook redelivery can't regress a fresher row (see upsert_run).
    updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    actor: Mapped[str | None] = mapped_column(String(255), nullable=True)
    run_attempt: Mapped[int] = mapped_column(BigInteger, default=1)
    # Deferred (review §5 H1): the raw webhook JSONB is written on every event but never read back
    # through the ORM — nulling it in retention and pruning uses SQL predicates, not attribute
    # access. Deferring keeps it off every ``SELECT`` of a run, which otherwise dragged MBs of dead
    # payload into hot list/metrics queries. No run query undefers it (nothing reads it).
    raw_payload: Mapped[dict | None] = mapped_column(JSONB, nullable=True, deferred=True)


class AuditFinding(Base):
    __tablename__ = "audit_findings"

    id: Mapped[int] = mapped_column(
        BigInteger().with_variant(Integer, "sqlite"), primary_key=True, autoincrement=True
    )
    repo_id: Mapped[int] = mapped_column(ForeignKey("repos.id"))
    workflow_id: Mapped[int | None] = mapped_column(ForeignKey("workflows.id"), nullable=True)
    finding_type: Mapped[str] = mapped_column(String(64))  # see models.enums.FindingType
    severity: Mapped[str] = mapped_column(String(16))
    path: Mapped[str | None] = mapped_column(String(512), nullable=True)  # workflow file path
    ref: Mapped[str | None] = mapped_column(String(512), nullable=True)  # the uses: string, etc.
    message: Mapped[str] = mapped_column(Text)
    # stable dedup key = sha256(repo_id:path:finding_type:ref); one row per distinct finding
    fingerprint: Mapped[str] = mapped_column(String(64), unique=True)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class WorkflowJob(Base):
    __tablename__ = "workflow_jobs"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)  # GitHub job id
    run_id: Mapped[int] = mapped_column(ForeignKey("workflow_runs.id"))
    name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    conclusion: Mapped[str | None] = mapped_column(String(32), nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    runner_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    runner_group: Mapped[str | None] = mapped_column(String(255), nullable=True)
    labels: Mapped[list | None] = mapped_column(JSONB, nullable=True)
    # Deferred (review §5 H1). The job step list lives in here, so the two queries that feed the
    # failing-step / step-tree UI (``list_jobs``, ``list_failing_jobs``) explicitly ``undefer`` it;
    # every other job query skips the heavy JSONB.
    raw_payload: Mapped[dict | None] = mapped_column(JSONB, nullable=True, deferred=True)


class WorkflowTemplate(Base):
    __tablename__ = "workflow_templates"

    id: Mapped[int] = mapped_column(
        BigInteger().with_variant(Integer, "sqlite"), primary_key=True, autoincrement=True
    )
    name: Mapped[str] = mapped_column(String(255))  # e.g. "ci.yml"
    canonical_yaml: Mapped[str] = mapped_column(Text)  # raw YAML; parsed to AST on demand
    version: Mapped[int] = mapped_column(BigInteger, default=1)


class TemplateBinding(Base):
    __tablename__ = "template_bindings"

    id: Mapped[int] = mapped_column(
        BigInteger().with_variant(Integer, "sqlite"), primary_key=True, autoincrement=True
    )
    repo_id: Mapped[int] = mapped_column(ForeignKey("repos.id"))
    template_id: Mapped[int] = mapped_column(ForeignKey("workflow_templates.id"))
    path: Mapped[str] = mapped_column(String(512))  # which workflow file maps to the template
    last_drift_check_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    drift_severity: Mapped[str | None] = mapped_column(String(16), nullable=True)


class Campaign(Base):
    __tablename__ = "campaigns"

    id: Mapped[int] = mapped_column(
        BigInteger().with_variant(Integer, "sqlite"), primary_key=True, autoincrement=True
    )
    name: Mapped[str] = mapped_column(String(255))
    operation: Mapped[str] = mapped_column(String(64))  # e.g. pin-shas, set-permissions
    params: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    created_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(32), default="pending")
    # Someone asked for PRs, and the worker isn't done with that round yet.
    opening_prs: Mapped[bool] = mapped_column(default=False, server_default=false())


class CampaignTarget(Base):
    __tablename__ = "campaign_targets"
    # The worker looks for due targets every minute, across all campaigns.
    __table_args__ = (Index("ix_campaign_targets_status", "status", "campaign_id"),)

    id: Mapped[int] = mapped_column(
        BigInteger().with_variant(Integer, "sqlite"), primary_key=True, autoincrement=True
    )
    campaign_id: Mapped[int] = mapped_column(ForeignKey("campaigns.id"))
    repo_id: Mapped[int] = mapped_column(ForeignKey("repos.id"))
    status: Mapped[str] = mapped_column(String(32), default="pending")
    pr_number: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    pr_url: Mapped[str | None] = mapped_column(String(512), nullable=True)
    diff_preview: Mapped[str | None] = mapped_column(Text, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    # While waiting: not before this time (GitHub's rate limit). While running: when to assume the
    # worker died and hand the repo to another one.
    retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Times in a row a worker died while working on this repo.
    interruptions: Mapped[int] = mapped_column(Integer, default=0, server_default="0")


class CampaignFinding(Base):
    """A finding a campaign set out to close — snapshot at campaign-create time (verified-closed,
    D2/P1). The campaign records the fingerprints of the open findings its operation targets; after
    its PRs merge and the repo is re-audited, a targeted finding whose ``audit_findings`` row is now
    ``resolved_at``-stamped counts as verified-closed. That join is how the campaign shows
    "resolved 41/47" — proof the fix actually landed, not just that a PR opened."""

    __tablename__ = "campaign_findings"

    id: Mapped[int] = mapped_column(
        BigInteger().with_variant(Integer, "sqlite"), primary_key=True, autoincrement=True
    )
    campaign_id: Mapped[int] = mapped_column(ForeignKey("campaigns.id"))
    repo_id: Mapped[int] = mapped_column(ForeignKey("repos.id"))
    # The targeted finding's stable fingerprint (audit_findings.fingerprint). Not an FK: a finding
    # row could in principle be pruned, and we still want the snapshot to survive for the count.
    fingerprint: Mapped[str] = mapped_column(String(64))
    finding_type: Mapped[str] = mapped_column(String(64))
    severity: Mapped[str] = mapped_column(String(16))
    # When an audit first confirmed it was gone. Stays set if the finding comes back later, so one
    # regression that gets through doesn't end the protection against the next.
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    __table_args__ = (
        UniqueConstraint("campaign_id", "fingerprint", name="uq_campaign_fingerprint"),
    )


class RegressionCheck(Base):
    """The regression check of one pull request: what it last said, and whether it's due again."""

    __tablename__ = "regression_checks"
    __table_args__ = (
        UniqueConstraint("repo_id", "pr_number", name="uq_regression_check_pr"),
        # The worker looks for due checks every minute.
        Index("ix_regression_checks_open", "open", "repo_id"),
    )

    id: Mapped[int] = mapped_column(
        BigInteger().with_variant(Integer, "sqlite"), primary_key=True, autoincrement=True
    )
    repo_id: Mapped[int] = mapped_column(ForeignKey("repos.id"))
    pr_number: Mapped[int] = mapped_column(BigInteger)
    open: Mapped[bool] = mapped_column(default=True)
    # Due while ``requests`` is ahead of ``handled``. A request that arrives during a check leaves
    # it due, so the check runs once more.
    requests: Mapped[int] = mapped_column(Integer, default=1)
    handled: Mapped[int] = mapped_column(Integer, default=0)
    attempts: Mapped[int] = mapped_column(Integer, default=0)  # failures in a row
    retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # When to assume the worker running it died.
    claimed_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)  # why the last try failed

    # What the last finished check saw and said. All null until there was one.
    title: Mapped[str | None] = mapped_column(Text, nullable=True)
    url: Mapped[str | None] = mapped_column(String(512), nullable=True)
    base_ref: Mapped[str | None] = mapped_column(String(255), nullable=True)
    head_sha: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # The commit it was at before (or when it closed), until other PRs there are asked for again.
    left_sha: Mapped[str | None] = mapped_column(String(64), nullable=True)
    check_run_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    conclusion: Mapped[str | None] = mapped_column(String(16), nullable=True)
    blocking: Mapped[bool | None] = mapped_column(nullable=True)
    protected: Mapped[list | None] = mapped_column(JSONB, nullable=True)  # finding types
    regressions: Mapped[list | None] = mapped_column(JSONB, nullable=True)
    # Something was left out because the base branch has the same problem at the moment.
    excused: Mapped[bool] = mapped_column(default=False, server_default=false())
    checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class AcceptedRegression(Base):
    """One regression an operator let through, in one pull request."""

    __tablename__ = "accepted_regressions"
    __table_args__ = (
        UniqueConstraint("repo_id", "pr_number", "fingerprint", name="uq_accepted_regression"),
    )

    id: Mapped[int] = mapped_column(
        BigInteger().with_variant(Integer, "sqlite"), primary_key=True, autoincrement=True
    )
    repo_id: Mapped[int] = mapped_column(ForeignKey("repos.id"))
    pr_number: Mapped[int] = mapped_column(BigInteger)
    fingerprint: Mapped[str] = mapped_column(String(64))
    reason: Mapped[str] = mapped_column(Text)
    accepted_by: Mapped[str] = mapped_column(String(255))
    accepted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class WorkflowRelation(Base):
    """Per-workflow cross-workflow relation facts (triggers/calls/emits), persisted during a
    sweep so the Pipelines graph builds without re-fetching files. One row per (repo, path)."""

    __tablename__ = "workflow_relations"
    __table_args__ = (UniqueConstraint("repo_id", "path", name="uq_workflow_relations_repo_path"),)

    id: Mapped[int] = mapped_column(
        BigInteger().with_variant(Integer, "sqlite"), primary_key=True, autoincrement=True
    )
    repo_id: Mapped[int] = mapped_column(ForeignKey("repos.id"))
    path: Mapped[str] = mapped_column(String(512))
    name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    descriptor: Mapped[dict] = mapped_column(JSONB)


class ProcessedDelivery(Base):
    __tablename__ = "processed_deliveries"

    # X-GitHub-Delivery is a UUID — at-least-once delivery dedup key (review-2 #1 fix).
    delivery_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    event_type: Mapped[str | None] = mapped_column(String(64), nullable=True)
    seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class WriteAuditLog(Base):
    """Append-only who/what/when trail for every write operation (plan §8, Phase 5.2).

    One row per mutation (campaign create/apply, run re-run, SARIF upload, offline sync, …).
    ``actor`` is the token label that performed it ("operate" | "read" | "worker"); ``detail``
    carries the operation-specific evidence (PR URLs, repo ids, analysis URL). Never updated or
    deleted by application code — the repository layer only exposes insert + list.
    """

    __tablename__ = "write_audit_log"

    id: Mapped[int] = mapped_column(
        BigInteger().with_variant(Integer, "sqlite"), primary_key=True, autoincrement=True
    )
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    actor: Mapped[str] = mapped_column(String(64))
    action: Mapped[str] = mapped_column(String(64))  # e.g. campaign.apply, run.rerun
    target: Mapped[str | None] = mapped_column(String(512), nullable=True)  # repo/campaign/run id
    detail: Mapped[dict | None] = mapped_column(JSONB, nullable=True)


class Lease(Base):
    """Named, TTL'd lease so cron sweeps stay single-flight at worker replicas > 1 (Phase 5.3).

    Claimed via an atomic conditional upsert (see ``repository.claim_lease``): the row is taken
    iff it is free, expired, or already held by the claimant. Portable across PG/sqlite — no
    advisory locks, no Redis dependency in the correctness path.
    """

    __tablename__ = "leases"

    name: Mapped[str] = mapped_column(String(64), primary_key=True)  # e.g. "sweep:reconcile"
    holder: Mapped[str] = mapped_column(String(255))  # host:pid of the claiming worker
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class NotificationChannel(Base):
    """A destination alerts are routed to (Slack / generic webhook / email) plus which event
    types it subscribes to. Secrets (webhook URL, recipient) live in ``config``; the API masks
    them on read."""

    __tablename__ = "notification_channels"

    id: Mapped[int] = mapped_column(
        BigInteger().with_variant(Integer, "sqlite"), primary_key=True, autoincrement=True
    )
    kind: Mapped[str] = mapped_column(String(16))  # slack | webhook | email
    name: Mapped[str] = mapped_column(String(255))
    config: Mapped[dict] = mapped_column(JSONB)  # {"url": ...} | {"to": ...}
    events: Mapped[list] = mapped_column(JSONB)  # subscribed event-type strings
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class NotificationSent(Base):
    """Idempotency ledger so an event fires an alert exactly once (a finding re-seen every audit,
    a deprecation still urgent every sweep). Keyed by a stable per-event key."""

    __tablename__ = "notification_sent"

    event_key: Mapped[str] = mapped_column(String(255), primary_key=True)
    sent_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class ApiToken(Base):
    """A named API token with a role (RBAC, roadmap #10). The token secret is never stored — only
    its SHA-256 hash (``token_hash``, unique) — so a leaked DB row can't be replayed; ``prefix`` is
    a short non-secret fragment shown in the UI to tell tokens apart. ``role`` is one of
    viewer/operator/admin. These sit alongside the legacy env tokens (``ACTIONSPLANE_API_TOKEN`` →
    admin, ``ACTIONSPLANE_API_READ_TOKEN`` → viewer), which keep working unchanged."""

    __tablename__ = "api_tokens"

    id: Mapped[int] = mapped_column(
        BigInteger().with_variant(Integer, "sqlite"), primary_key=True, autoincrement=True
    )
    name: Mapped[str] = mapped_column(String(255))
    role: Mapped[str] = mapped_column(String(16))  # viewer | operator | admin
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    prefix: Mapped[str] = mapped_column(String(16))  # non-secret display fragment
    created_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class Advisory(Base):
    """A GitHub security advisory (GHSA) for the ``actions`` ecosystem, polled from the global
    advisory DB (roadmap #7). One row per ``(ghsa_id, package)`` — a single advisory can name
    several affected actions, and the advisory-watch matcher joins ``package`` against the action
    refs the fleet actually uses (``workflow_relations.descriptor['uses']``). Refreshed by the
    daily ``advisory_watch_sweep``; ``fetched_at`` records the last poll that saw it."""

    __tablename__ = "advisories"

    id: Mapped[int] = mapped_column(
        BigInteger().with_variant(Integer, "sqlite"), primary_key=True, autoincrement=True
    )
    ghsa_id: Mapped[str] = mapped_column(String(64))  # e.g. GHSA-xxxx-xxxx-xxxx
    package: Mapped[str] = mapped_column(String(255))  # affected action, owner/repo
    severity: Mapped[str] = mapped_column(String(16))  # low | medium | high | critical
    summary: Mapped[str] = mapped_column(String(512))
    url: Mapped[str] = mapped_column(String(512))
    vulnerable_range: Mapped[str | None] = mapped_column(String(255), nullable=True)
    first_patched: Mapped[str | None] = mapped_column(String(64), nullable=True)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    __table_args__ = (UniqueConstraint("ghsa_id", "package", name="uq_advisory_ghsa_package"),)
