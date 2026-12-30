"""API response models — the read-model shapes the UI/CLI consume."""

from __future__ import annotations

import re
from datetime import datetime

from pydantic import BaseModel, field_validator, model_validator

# A campaign operation name flows into a git ref (refs/heads/actionsplane/<op>-<id>), PR titles,
# and commit messages, so constrain it to a safe charset before it ever reaches those (review §4
# L-1). Registry-membership (is this an operation we actually implement?) is checked at the
# endpoint, where the OPERATIONS registry is already imported.
_OPERATION_RE = re.compile(r"^[A-Za-z0-9._-]+$")


class IdentityOut(BaseModel):
    """Who the caller is, for the UI to reflect their role (RBAC, roadmap #10)."""

    actor: str
    role: str


class SseTicketOut(BaseModel):
    """A single-use ticket for opening the SSE stream (``EventSource`` can't send a header).
    ``ticket`` is null in tokenless open mode, where the stream needs no credential."""

    ticket: str | None
    expires_in: int


class ApiTokenOut(BaseModel):
    """A named API token, minus its secret (only a non-secret prefix is ever returned)."""

    id: int
    name: str
    role: str
    prefix: str
    created_by: str | None = None
    created_at: datetime | None = None


class ApiTokenCreate(BaseModel):
    name: str
    role: str

    @field_validator("name")
    @classmethod
    def _name_nonempty(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("token name is required")
        return v.strip()[:255]


class ApiTokenCreated(BaseModel):
    """The create response: the stored metadata plus the plaintext secret, shown exactly once."""

    token: ApiTokenOut
    secret: str


class RepoOut(BaseModel):
    id: int
    owner: str
    name: str
    default_branch: str
    watched: bool
    archived: bool
    block_regressions: bool = False
    regression_error: str | None = None  # why its pull requests can't be checked


class RegressionBlockingIn(BaseModel):
    enabled: bool


class AcceptedOut(BaseModel):
    """Who let a regression through, and why."""

    model_config = {"from_attributes": True}

    accepted_by: str
    accepted_at: datetime
    reason: str


class RegressionOut(BaseModel):
    fingerprint: str
    finding_type: str
    severity: str
    path: str
    ref: str | None = None
    message: str
    accepted: AcceptedOut | None = None


class RegressionCheckOut(BaseModel):
    """The regression check of one open pull request."""

    id: int
    repo_id: int
    owner: str
    name: str
    pr_number: int
    title: str | None = None
    url: str | None = None
    blocking: bool
    conclusion: str | None = None  # success | neutral (warned) | failure (blocked)
    checked_at: datetime | None = None
    updating: bool = False  # it's about to run again, so the rest may be out of date
    error: str | None = None  # why the last try didn't work
    regressions: list[RegressionOut] = []


class AcceptRegressionIn(BaseModel):
    fingerprint: str
    reason: str

    @field_validator("reason")
    @classmethod
    def _reason_given(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("a reason is required")
        if len(v) > 1000:
            raise ValueError("the reason can be at most 1000 characters")
        return v.strip()


# owner/name land in GitHub API paths and git refs, so constrain to the charset GitHub actually
# permits for owners and repo names before they reach any of those.
_REPO_PART_RE = re.compile(r"^[A-Za-z0-9._-]+$")


class RepoAddIn(BaseModel):
    """Add (or re-watch) a repository by owner/name."""

    owner: str
    name: str

    @field_validator("owner", "name")
    @classmethod
    def _charset(cls, v: str) -> str:
        v = v.strip()
        if not v or not _REPO_PART_RE.match(v):
            raise ValueError("owner/name must match ^[A-Za-z0-9._-]+$")
        return v


class WorkflowOut(BaseModel):
    id: int
    repo_id: int
    path: str
    name: str | None
    state: str


class RunOut(BaseModel):
    id: int
    repo_id: int
    workflow_id: int | None
    run_number: int
    head_branch: str | None
    head_sha: str | None
    event: str | None
    status: str | None
    conclusion: str | None
    created_at: datetime | None
    started_at: datetime | None
    completed_at: datetime | None
    actor: str | None


class MetricsOut(BaseModel):
    runs: int
    successes: int
    failures: int
    success_rate: float | None
    p50_duration_s: float | None
    p95_duration_s: float | None
    p95_queue_s: float | None
    flake_rate: float | None


class CostSuggestionOut(BaseModel):
    """One cost/time optimization suggestion for a workflow (Cost view)."""

    kind: str  # queue | failures | duration | share
    severity: str  # info | warn
    message: str
    fix_operation: str | None = None  # implemented bulk-edit op that addresses it, if any


class FleetCostRow(BaseModel):
    """Per-workflow cost/time rollup across the fleet (for the Cost view)."""

    workflow_id: int
    repo: str | None
    name: str
    runs: int
    failures: int
    total_minutes: float  # sum of run durations — the compute-cost proxy
    avg_duration_s: float | None
    p95_duration_s: float | None
    p95_queue_s: float | None
    last_run_at: datetime | None
    suggestions: list[CostSuggestionOut] = []


class FleetCostOut(BaseModel):
    window_days: int
    total_minutes: float  # fleet total over the window
    rows: list[FleetCostRow]


class StepOut(BaseModel):
    """One step within a job (from GitHub's job ``steps`` array — the failed-step locus)."""

    name: str | None = None
    status: str | None = None
    conclusion: str | None = None
    number: int | None = None


class JobOut(BaseModel):
    id: int
    run_id: int
    name: str | None
    status: str | None
    conclusion: str | None
    started_at: datetime | None
    completed_at: datetime | None
    runner_name: str | None
    runner_group: str | None
    steps: list[StepOut] = []


class FindingOut(BaseModel):
    id: int
    repo_id: int
    workflow_id: int | None
    path: str | None
    finding_type: str
    severity: str
    ref: str | None
    message: str
    first_seen_at: datetime
    last_seen_at: datetime
    resolved_at: datetime | None


class FindingsPage(BaseModel):
    """A paginated slice of open findings plus the unpaginated total (review 3, P1.4)."""

    items: list[FindingOut]
    total: int


class ScorecardOut(BaseModel):
    repos: int
    open_findings: int
    by_severity: dict[str, int]
    by_type: dict[str, int]
    score: int


class PolicySimulateIn(BaseModel):
    """A proposed policy/ruleset to simulate against the fleet (W2). All rules default off."""

    require_sha_pinned: bool = False
    disallowed_triggers: list[str] = []
    require_permissions: bool = False


class RuleImpactOut(BaseModel):
    rule: str
    workflows: int
    repos: int
    fix_operation: str | None
    fixable_repo_ids: list[int]


class SimulationReportOut(BaseModel):
    policy_rules: list[str]
    workflows_evaluated: int
    workflows_violating: int
    repos_violating: int
    by_rule: list[RuleImpactOut]
    samples: list[dict]


class RadarEntryOut(BaseModel):
    id: str
    kind: str
    target: str
    replacement: str
    deadline: str | None
    days_until: int | None
    status: str
    reference: str
    fix_operation: str | None
    workflows: int
    repos: int
    fixable_repo_ids: list[int]
    samples: list[dict]


class RadarReportOut(BaseModel):
    as_of: str
    workflows_scanned: int
    entries: list[RadarEntryOut]


class AdvisoryImpactOut(BaseModel):
    """One GHSA advisory that names an action the fleet uses (advisory watch, roadmap #7)."""

    ghsa_id: str
    package: str
    severity: str
    summary: str
    url: str
    vulnerable_range: str | None
    first_patched: str | None
    published_at: str | None
    workflows: int
    repos: int
    affected_repo_ids: list[int]
    samples: list[dict]


class AdvisoryReportOut(BaseModel):
    as_of: str
    advisories_known: int  # total advisories in the stored inventory
    workflows_scanned: int
    entries: list[AdvisoryImpactOut]


class SarifIngestIn(BaseModel):
    """A SARIF 2.1.0 document from an external scanner (zizmor/poutine/Scorecard) to ingest (D1)."""

    sarif: dict


class SarifIngestOut(BaseModel):
    ingested: int
    resolved: int
    tools: list[str]


class TemplateOut(BaseModel):
    id: int
    name: str
    version: int


class BindingOut(BaseModel):
    id: int
    repo_id: int
    template_id: int
    path: str
    last_drift_check_at: datetime | None
    drift_severity: str | None


class RequireCheckIn(BaseModel):
    """Require a status check on the default branch of each listed repo (W7)."""

    check: str
    repo_ids: list[int]

    @field_validator("check")
    @classmethod
    def _check_nonempty(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("check name is required")
        return v


class RequireCheckResult(BaseModel):
    repo_id: int
    repo: str | None = None
    status: str  # "required" | "error"
    detail: str | None = None
    ruleset_id: int | None = None


class BranchProtectionRow(BaseModel):
    """One repo's effective default-branch protection (W7 read)."""

    repo_id: int
    repo: str | None = None
    branch: str
    status: str  # protected | partial | unprotected | error
    detail: str | None = None
    protected: bool = False
    requires_pull_request: bool = False
    required_approving_reviews: int = 0
    required_checks: list[str] = []
    blocks_force_push: bool = False
    rulesets: int = 0
    legacy_protection: bool = False


class BranchProtectionRollup(BaseModel):
    repos: int
    scanned: int
    protected: int
    partial: int
    unprotected: int
    errors: int
    requiring_checks: int


class BranchProtectionOut(BaseModel):
    rollup: BranchProtectionRollup
    repos: list[BranchProtectionRow]


class DirectPushCommit(BaseModel):
    sha: str
    author: str | None = None
    message: str | None = None
    committed_at: str | None = None


class DirectPushActor(BaseModel):
    actor: str
    commits: int


class DirectPushRow(BaseModel):
    """One repo's direct-push spot check: commits on the default branch with no associated PR."""

    repo_id: int
    repo: str | None = None
    branch: str
    status: str  # ok | error
    detail: str | None = None
    sampled: int = 0
    direct_pushes: int = 0
    via_pull_request: int = 0
    actors: list[DirectPushActor] = []
    samples: list[DirectPushCommit] = []


class DirectPushRollup(BaseModel):
    repos: int
    scanned: int
    repos_with_direct_pushes: int
    direct_pushes: int
    commits_sampled: int
    errors: int


class DirectPushOut(BaseModel):
    sample_size: int
    rollup: DirectPushRollup
    repos: list[DirectPushRow]


class RuntimeImpactOut(BaseModel):
    """One consumed action still declaring a deprecated ``runs.using`` runtime (N4)."""

    action: str
    ref: str
    using: str
    replacement: str
    status: str  # removed | deprecated
    deadline: str | None = None
    days_until: int | None = None
    reference: str
    transitive_via: str | None = None
    workflows: int
    repos: int
    affected_repo_ids: list[int] = []
    samples: list[dict] = []


class RuntimeReportOut(BaseModel):
    as_of: str
    actions_scanned: int
    actions_total: int
    workflows_scanned: int
    unresolved: int
    entries: list[RuntimeImpactOut]


class RequireCheckOut(BaseModel):
    check: str
    results: list[RequireCheckResult]


class DriftDetailOut(BaseModel):
    """Recomputed drift diff for one binding — change list plus both YAMLs for a side-by-side."""

    binding_id: int
    repo: str
    path: str
    template: str
    severity: str
    changes: list[str]
    canonical_yaml: str
    candidate_yaml: str


class TemplateCreate(BaseModel):
    name: str
    canonical_yaml: str


class BindingCreate(BaseModel):
    template_id: int
    path: str


class CampaignCreate(BaseModel):
    name: str
    operation: str = "pin-shas"
    repo_ids: list[int]
    # Operation parameters (W3): e.g. set-permissions {"permissions": {...}}, swap-runs-on
    # {"from","to"}, bump-action-version {"action","to"}. pin-shas ignores this.
    params: dict | None = None

    @field_validator("operation")
    @classmethod
    def _operation_charset(cls, v: str) -> str:
        if not _OPERATION_RE.match(v):
            raise ValueError("operation must match ^[A-Za-z0-9._-]+$")
        return v

    @field_validator("repo_ids")
    @classmethod
    def _dedupe_repo_ids(cls, v: list[int]) -> list[int]:
        # A repeated id would create a duplicate target and a duplicate PR attempt.
        v = list(dict.fromkeys(v))
        if not v:
            raise ValueError("a campaign needs at least one repo")
        if len(v) > 5000:
            raise ValueError("at most 5000 repo_ids per campaign")
        return v

    @model_validator(mode="after")
    def _operation_params(self) -> CampaignCreate:
        # Fail at create time with a 422, not later as N failed targets after a dry-run.
        if self.operation == "inject-step":
            from actionsplane.executor.operations import validate_inject_step

            validate_inject_step((self.params or {}).get("step"))
        return self


class CampaignTargetOut(BaseModel):
    id: int
    repo_id: int
    status: str
    pr_number: int | None
    pr_url: str | None
    diff_preview: str | None
    has_diff: bool  # true even when the diff itself was left out
    error: str | None
    retry_at: datetime | None = None  # set while a waiting repo is held back by GitHub's rate limit


class CampaignRepoProgress(BaseModel):
    repo_id: int
    repo: str | None = None
    targeted: int
    resolved: int


class CampaignVerification(BaseModel):
    """Verified-closed rollup (D2/P1): of the findings this campaign targeted, how many a re-audit
    has since confirmed resolved. ``targeted == 0`` means the operation isn't finding-backed."""

    targeted: int
    resolved: int
    by_repo: list[CampaignRepoProgress] = []
    by_type: dict[str, dict[str, int]] = {}


class CampaignOut(BaseModel):
    id: int
    name: str
    operation: str
    status: str
    created_at: datetime | None = None
    targets: list[CampaignTargetOut] = []
    # False when the campaign is waiting for a background worker and none is running.
    worker_seen: bool = True
    verification: CampaignVerification | None = None


class CampaignSummaryOut(BaseModel):
    """Lightweight campaign row for the Campaigns list (counts instead of full target diffs)."""

    id: int
    name: str
    operation: str
    status: str
    created_at: datetime | None = None
    targets: int  # total target repos
    opened: int  # targets that reached an opened PR
    errored: int  # targets that failed
    targeted_findings: int = 0  # findings the op set out to close (verified-closed loop)
    resolved_findings: int = 0  # …of those, how many a re-audit has confirmed resolved


class NotificationChannelIn(BaseModel):
    """Create an alert channel. ``config`` holds the destination: ``{"url": ...}`` for
    slack/webhook, ``{"to": ...}`` for email. ``events`` are the event types it subscribes to."""

    kind: str  # slack | webhook | email
    name: str
    config: dict
    events: list[str] = []

    @field_validator("kind")
    @classmethod
    def _kind(cls, v: str) -> str:
        if v not in ("slack", "webhook", "email"):
            raise ValueError("kind must be one of: slack, webhook, email")
        return v

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("name is required")
        return v


class NotificationChannelUpdate(BaseModel):
    name: str | None = None
    config: dict | None = None
    events: list[str] | None = None
    enabled: bool | None = None


class NotificationChannelOut(BaseModel):
    id: int
    kind: str
    name: str
    events: list[str]
    enabled: bool
    created_at: datetime | None = None
    target_hint: str | None = None  # masked destination (e.g. "hooks.slack.com/…/abc")


class NotificationEventOut(BaseModel):
    type: str
    label: str
    description: str


class NotificationTestOut(BaseModel):
    status: str  # "sent" | "error"
    detail: str | None = None


class AuditLogEntryOut(BaseModel):
    """One row of the append-only write-operation audit trail (plan §8, Phase 5.2)."""

    id: int
    occurred_at: datetime
    actor: str
    action: str
    target: str | None
    detail: dict | None


class ModeOut(BaseModel):
    """How this install is wired: where fleet data comes from, and whether writes are enabled.

    ``mode`` is the one-word summary the UI badges (UI-3) so an operator can tell at a glance
    whether they are looking at a live fleet or demo data:

    * ``app``     — a GitHub App is configured; webhooks + live SSE updates.
    * ``offline`` — no App; a fixed repo list is pulled read-only on Sync.
    * ``seeded``  — neither; whatever is in the DB (typically ``scripts/seed_local.py`` demo data).

    ``bulk_edits_enabled`` mirrors the server-side write gate so the UI can disable Apply *with a
    reason* instead of letting the click fail with a 403 (the campaign/governance services enforce
    it regardless — this field is presentation only).
    """

    offline: bool
    live: bool
    mode: str
    bulk_edits_enabled: bool
    repos: list[str] = []
    synced_at: datetime | None = None


class PipelineNode(BaseModel):
    id: str
    repo: str
    path: str
    name: str
    external: bool
    badges: list[str] = []
    # latest observed run for this workflow (None for external/unobserved nodes)
    status: str | None = None  # queued | in_progress | completed
    conclusion: str | None = None  # success | failure | cancelled | …
    run_id: int | None = None
    run_number: int | None = None
    failed_job: str | None = None  # when conclusion=failure: the job that failed
    failed_step: str | None = None  # …and the step within it


class PipelineEdge(BaseModel):
    source: str
    target: str
    type: str  # triggers | calls | opens-pr | dispatch
    heuristic: bool


class PipelineGraphOut(BaseModel):
    """Fleet-wide cross-workflow trigger/dependency graph + connected components."""

    nodes: list[PipelineNode]
    edges: list[PipelineEdge]
    pipelines: list[list[str]]  # node ids grouped into connected components, largest first
