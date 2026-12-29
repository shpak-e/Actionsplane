"""Shared enumerations used across the audit, drift, and campaign engines."""

from __future__ import annotations

from enum import StrEnum


class PinState(StrEnum):
    """How an ``uses:`` reference is pinned. Ordered loosely worst -> best for risk."""

    UNPINNED = "unpinned"  # uses: actions/checkout  (no ref at all)
    BRANCH_PINNED = "branch"  # uses: actions/checkout@main
    TAG_PINNED = "tag"  # uses: actions/checkout@v4
    SHA_PINNED = "sha"  # uses: actions/checkout@<40-hex>
    # A tag backed by a GitHub *immutable release* (GA 2025-10): the tag is protected — it can't be
    # moved or deleted — so it's tamper-proof like a SHA, but still human-readable and
    # Dependabot-updatable. Only assigned when proven immutable via the API (never guessed).
    IMMUTABLE = "immutable"  # uses: actions/checkout@v4  where v4 is an immutable release
    LOCAL = "local"  # uses: ./.github/actions/foo  (same-repo, no pinning needed)
    DOCKER = "docker"  # uses: docker://alpine:3.20
    UNKNOWN_REF = "unknown"  # @stable, @release-2024 — could be mutable; assume worst


class Severity(StrEnum):
    INFO = "info"
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


class FindingType(StrEnum):
    UNPINNED_ACTION = "unpinned_action"
    UNVERIFIED_PUBLISHER = "unverified_publisher"
    MISSING_PERMISSIONS = "missing_permissions"
    BROAD_PERMISSIONS = "broad_permissions"
    DEPRECATED_ACTION = "deprecated_action"
    DANGEROUS_SECRET_FLOW = "dangerous_secret_flow"
    MISSING_CONCURRENCY = "missing_concurrency"
    # Dangling references — a workflow points at something that doesn't exist in the repo, so the
    # trigger/call silently never fires (a real, invisible failure mode). Detected at the repo level
    # (needs the full set of the repo's workflows), not per-workflow.
    DANGLING_WORKFLOW_RUN = "dangling_workflow_run"
    MISSING_REUSABLE_WORKFLOW = "missing_reusable_workflow"


class DriftSeverity(StrEnum):
    IDENTICAL = "identical"
    MINOR = "minor"  # whitespace / comment-only
    CONTENT_DRIFT = "content"  # values differ, structure same
    STRUCTURAL_DRIFT = "structural"  # jobs/steps added or removed


class TargetStatus(StrEnum):
    """Where one repo of a campaign stands. ``executor/campaign_queue.py`` moves it, except for the
    PR's own fate (merged, closed, reopened), which the reconcile sweep records."""

    PENDING = "pending"  # waiting for its preview
    PREVIEWING = "previewing"
    DRY_RUN_OK = "dry-run-ok"  # previewed; a person decides what happens next
    QUEUED = "queued"  # waiting for its PR to be opened
    OPENING = "opening"
    PR_OPENED = "pr-opened"
    PR_MERGED = "pr-merged"
    PR_CLOSED = "pr-closed"
    FAILED = "failed"  # the preview failed
    CONFLICT = "conflict"  # the PR couldn't be opened
    STOPPED = "stopped"  # was waiting when someone pressed Stop


class CampaignStatus(StrEnum):
    """A campaign's own state, worked out from its targets."""

    PENDING = "pending"  # previews are still running
    DRY_RUN_OK = "dry-run-ok"
    APPLYING = "applying"
    APPLIED = "applied"
    STOPPED = "stopped"
    FAILED = "failed"  # every repo failed
