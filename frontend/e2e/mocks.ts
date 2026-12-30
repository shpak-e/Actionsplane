import type {
  AdvisoryReport,
  AuditLogEntry,
  Binding,
  BranchProtectionReport,
  CampaignSummary,
  EventTicket,
  Finding,
  FleetCost,
  Identity,
  Mode,
  NotificationChannel,
  NotificationEvent,
  PipelineGraph,
  PipelineNode,
  RadarReport,
  Repo,
  Run,
  Scorecard,
  SimulationReport,
  Template,
  Workflow,
} from "../src/types";

/*
 * A small invented fleet: two repositories, one of them with problems.
 *
 * The types come from the app, so a change to src/types.ts that breaks these mocks fails
 * `npm run lint`. Nothing compares them with the Python API: when a response changes there, update
 * src/types.ts and this file together.
 */

const repos: Repo[] = [
  { id: 1, owner: "demo-org", name: "payments-api", default_branch: "main", watched: true, archived: false, block_regressions: false, regression_error: null },
  { id: 2, owner: "demo-org", name: "web-app", default_branch: "main", watched: true, archived: false, block_regressions: false, regression_error: null },
];

const workflows: Workflow[] = [
  { id: 11, repo_id: 1, path: ".github/workflows/ci.yml", name: "ci", state: "active" },
];

const runs: Run[] = [
  {
    id: 1001,
    repo_id: 1,
    workflow_id: 11,
    run_number: 128,
    head_branch: "main",
    head_sha: "0123456789abcdef0123456789abcdef01234567",
    event: "push",
    status: "completed",
    conclusion: "failure",
    created_at: "2026-01-05T10:00:00Z",
    started_at: "2026-01-05T10:00:05Z",
    completed_at: "2026-01-05T10:03:05Z",
    actor: "demo-user",
  },
];

export const finding: Finding = {
  id: 501,
  repo_id: 1,
  workflow_id: 11,
  path: ".github/workflows/ci.yml",
  finding_type: "unpinned_action",
  severity: "high",
  ref: "actions/checkout@v4",
  message: "actions/checkout@v4 is not pinned to a commit SHA",
  first_seen_at: "2026-01-04T00:00:00Z",
  last_seen_at: "2026-01-05T00:00:00Z",
  resolved_at: null,
};

const findings: Finding[] = [finding];

const scorecard: Scorecard = {
  repos: 2,
  open_findings: 1,
  by_severity: { high: 1 },
  by_type: { unpinned_action: 1 },
  score: 90,
};

const templates: Template[] = [{ id: 21, name: "release", version: 3 }];

const drift: Binding[] = [
  {
    id: 31,
    repo_id: 2,
    template_id: 21,
    path: ".github/workflows/release.yml",
    last_drift_check_at: "2026-01-05T00:30:00Z",
    drift_severity: "structural",
  },
];

export const radar: RadarReport = {
  as_of: "2026-01-05",
  workflows_scanned: 2,
  entries: [
    {
      id: "runner-ubuntu-22.04",
      kind: "runner",
      target: "ubuntu-22.04",
      replacement: "ubuntu-24.04",
      deadline: "2026-02-01",
      days_until: 27,
      status: "urgent",
      reference: "https://example.com/changelog",
      fix_operation: "swap-runs-on",
      workflows: 1,
      repos: 1,
      fixable_repo_ids: [2],
      samples: [],
    },
  ],
};

const advisories: AdvisoryReport = {
  as_of: "2026-01-05",
  advisories_known: 12,
  workflows_scanned: 2,
  entries: [
    {
      ghsa_id: "GHSA-aaaa-bbbb-cccc",
      package: "demo-org/unsafe-action",
      severity: "high",
      summary: "Invented advisory for the browser tests",
      url: "https://example.com/advisory",
      vulnerable_range: "< 2.0.0",
      first_patched: "2.0.0",
      published_at: "2026-01-02T00:00:00Z",
      workflows: 1,
      repos: 1,
      affected_repo_ids: [1],
      samples: [],
    },
  ],
};

const node = (id: string, repo: string, name: string): PipelineNode => ({
  id,
  repo,
  path: `.github/workflows/${name}.yml`,
  name,
  external: false,
  badges: [],
  status: "completed",
  conclusion: "success",
  run_id: null,
  run_number: null,
  failed_job: null,
  failed_step: null,
});

const pipelines: PipelineGraph = {
  nodes: [node("a", "demo-org/payments-api", "ci"), node("b", "demo-org/web-app", "deploy")],
  edges: [{ source: "a", target: "b", type: "triggers", heuristic: false }],
  pipelines: [["a", "b"]],
};

const cost: FleetCost = {
  window_days: 30,
  total_minutes: 420,
  rows: [
    {
      workflow_id: 11,
      repo: "demo-org/payments-api",
      name: "nightly-build",
      runs: 30,
      failures: 2,
      total_minutes: 420,
      avg_duration_s: 840,
      p95_duration_s: 1100,
      p95_queue_s: 12,
      last_run_at: "2026-01-05T02:00:00Z",
      suggestions: [],
    },
  ],
};

const policySimulation: SimulationReport = {
  policy_rules: ["require_sha_pinned"],
  workflows_evaluated: 2,
  workflows_violating: 1,
  repos_violating: 1,
  by_rule: [
    {
      rule: "require_sha_pinned",
      workflows: 1,
      repos: 1,
      fix_operation: "pin-shas",
      fixable_repo_ids: [1],
    },
  ],
  samples: [],
};

const branchProtection: BranchProtectionReport = {
  rollup: {
    repos: 2,
    scanned: 2,
    protected: 1,
    partial: 0,
    unprotected: 1,
    errors: 0,
    requiring_checks: 1,
  },
  repos: [],
};

const campaigns: CampaignSummary[] = [
  {
    id: 7,
    name: "Pin all actions",
    operation: "pin-shas",
    status: "applied",
    created_at: "2026-01-04T12:00:00Z",
    targets: 2,
    opened: 2,
    errored: 0,
    targeted_findings: 3,
    resolved_findings: 2,
  },
];

const auditLog: AuditLogEntry[] = [
  {
    id: 901,
    occurred_at: "2026-01-04T12:05:00Z",
    actor: "token:ci-admin",
    action: "campaign.apply",
    target: "campaign:7",
    detail: null,
  },
];

const notificationEvents: NotificationEvent[] = [
  { type: "run.failed", label: "Run failed", description: "A workflow run concluded as failure" },
];

const notificationChannels: NotificationChannel[] = [
  {
    id: 41,
    kind: "slack",
    name: "Platform alerts",
    events: ["run.failed"],
    enabled: true,
    created_at: "2026-01-01T00:00:00Z",
    target_hint: "hooks.slack.com",
  },
];

export const mode: Mode = {
  offline: false,
  live: true,
  mode: "app",
  bulk_edits_enabled: true,
  repos: [],
  synced_at: null,
};

const identity: Identity = { actor: "token:e2e", role: "admin" };
const eventTicket: EventTicket = { ticket: "e2e-ticket", expires_in: 60 };

/** An error response, for tests that need a call to fail. */
export class Failure {
  constructor(
    readonly status: number,
    readonly detail: string,
  ) {}
}

/** One canned JSON response per API call, keyed by `METHOD /path` without the /api/v1 prefix. */
export const responses: Record<string, unknown> = {
  "GET /mode": mode,
  "GET /access/me": identity,
  "POST /events/ticket": eventTicket,
  "GET /repos": repos,
  "GET /repos/1/workflows": workflows,
  "GET /repos/2/workflows": [],
  "GET /runs": runs,
  "GET /findings": { items: findings, total: findings.length },
  "GET /audit/scorecard": scorecard,
  "GET /drift": drift,
  "GET /regressions": [],
  "GET /templates": templates,
  "GET /deprecations/radar": radar,
  "GET /advisories/watch": advisories,
  "GET /pipelines": pipelines,
  "GET /metrics/fleet": cost,
  "POST /policy/simulate": policySimulation,
  "GET /governance/branch-protection": branchProtection,
  "GET /campaigns": campaigns,
  "GET /audit-log": auditLog,
  "GET /notifications/events": notificationEvents,
  "GET /notifications/channels": notificationChannels,
};
