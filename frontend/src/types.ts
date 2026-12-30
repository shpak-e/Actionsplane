export interface Repo {
  id: number;
  owner: string;
  name: string;
  default_branch: string;
  watched: boolean;
  archived: boolean;
  /** The regression check fails on a pull request instead of warning. */
  block_regressions: boolean;
  /** Why this repo's pull requests can't be checked at all. */
  regression_error: string | null;
}

export interface Regression {
  fingerprint: string;
  finding_type: string;
  severity: string;
  path: string;
  ref: string | null;
  message: string;
  accepted: { accepted_by: string; accepted_at: string; reason: string } | null;
}

/** The regression check of one open pull request. */
export interface RegressionCheck {
  id: number;
  repo_id: number;
  owner: string;
  name: string;
  pr_number: number;
  title: string | null;
  url: string | null;
  blocking: boolean;
  conclusion: string | null;
  checked_at: string | null;
  /** It's about to run again, so the rest may be out of date. */
  updating: boolean;
  error: string | null;
  regressions: Regression[];
}

export interface Workflow {
  id: number;
  repo_id: number;
  path: string;
  name: string | null;
  state: string;
}

export interface Run {
  id: number;
  repo_id: number;
  workflow_id: number | null;
  run_number: number;
  head_branch: string | null;
  head_sha: string | null;
  event: string | null;
  status: string | null;
  conclusion: string | null;
  created_at: string | null;
  started_at: string | null;
  completed_at: string | null;
  actor: string | null;
}

export interface Step {
  name: string | null;
  status: string | null;
  conclusion: string | null;
  number: number | null;
}

export interface Job {
  id: number;
  run_id: number;
  name: string | null;
  status: string | null;
  conclusion: string | null;
  started_at: string | null;
  completed_at: string | null;
  runner_name: string | null;
  runner_group: string | null;
  steps: Step[];
}

export interface Metrics {
  runs: number;
  successes: number;
  failures: number;
  success_rate: number | null;
  p50_duration_s: number | null;
  p95_duration_s: number | null;
  p95_queue_s: number | null;
  flake_rate: number | null;
}

export interface LiveEnvelope {
  kind: "run" | "job";
  // Slim payload from the backend bus (build_envelope): just enough to scope a cache invalidation.
  data: {
    id?: number;
    repo_id?: number;
    run_id?: number;
    workflow_id?: number;
    status?: string;
    conclusion?: string;
    head_branch?: string;
  };
}

/** `POST /events/ticket` — a single-use, short-lived credential for the SSE stream (EventSource
 * can't send `Authorization`). `ticket` is null in open mode: connect with no query param. */
export interface EventTicket {
  ticket: string | null;
  expires_in: number;
}

export interface Finding {
  id: number;
  repo_id: number;
  workflow_id: number | null;
  path: string | null;
  finding_type: string;
  severity: string;
  ref: string | null;
  message: string;
  first_seen_at: string;
  last_seen_at: string;
  resolved_at: string | null;
}

export interface Scorecard {
  repos: number;
  open_findings: number;
  by_severity: Record<string, number>;
  by_type: Record<string, number>;
  score: number;
}

export interface NotificationEvent {
  type: string;
  label: string;
  description: string;
}

export interface AuditLogEntry {
  id: number;
  occurred_at: string;
  actor: string;
  action: string;
  target: string | null;
  detail: Record<string, unknown> | null;
}

export interface CostSuggestion {
  kind: string; // queue | failures | duration | share
  severity: string; // info | warn
  message: string;
  fix_operation: string | null;
}

export interface FleetCostRow {
  workflow_id: number;
  repo: string | null;
  name: string;
  runs: number;
  failures: number;
  total_minutes: number;
  avg_duration_s: number | null;
  p95_duration_s: number | null;
  p95_queue_s: number | null;
  last_run_at: string | null;
  suggestions: CostSuggestion[];
}

export interface FleetCost {
  window_days: number;
  total_minutes: number;
  rows: FleetCostRow[];
}

export interface OpenApiParameter {
  name: string;
  in: string;
  required?: boolean;
  schema?: { type?: string };
}

export interface OpenApiOperation {
  summary?: string;
  description?: string;
  tags?: string[];
  parameters?: OpenApiParameter[];
  requestBody?: { content?: Record<string, unknown> };
  responses?: Record<string, { description?: string }>;
}

export interface OpenApiDoc {
  info?: { title?: string; version?: string };
  paths: Record<string, Record<string, OpenApiOperation>>;
}

export interface NotificationChannel {
  id: number;
  kind: string; // slack | webhook | email
  name: string;
  events: string[];
  enabled: boolean;
  created_at: string | null;
  target_hint: string | null;
}

export interface NotificationTest {
  status: string; // "sent" | "error"
  detail: string | null;
}

export interface Template {
  id: number;
  name: string;
  version: number;
}

export interface Binding {
  id: number;
  repo_id: number;
  template_id: number;
  path: string;
  last_drift_check_at: string | null;
  drift_severity: string | null;
}

export interface DriftDetail {
  binding_id: number;
  repo: string;
  path: string;
  template: string;
  severity: string;
  changes: string[];
  canonical_yaml: string;
  candidate_yaml: string;
}

export interface Mode {
  offline: boolean;
  live: boolean;
  /** Where fleet data comes from: "app" (GitHub App) | "offline" (repo list) | "seeded" (demo). */
  mode: string;
  /** Server-side write gate (ACTIONSPLANE_BULK_EDITS_ENABLED) — see `useWriteGate`. */
  bulk_edits_enabled: boolean;
  repos: string[];
  synced_at: string | null;
}

export interface RuleImpact {
  rule: string;
  workflows: number;
  repos: number;
  fix_operation: string | null;
  fixable_repo_ids: number[];
}

export interface SimulationReport {
  policy_rules: string[];
  workflows_evaluated: number;
  workflows_violating: number;
  repos_violating: number;
  by_rule: RuleImpact[];
  samples: Array<Record<string, unknown>>;
}

export interface RadarEntry {
  id: string;
  kind: string;
  target: string;
  replacement: string;
  deadline: string | null;
  days_until: number | null;
  status: string;
  reference: string;
  fix_operation: string | null;
  workflows: number;
  repos: number;
  fixable_repo_ids: number[];
  samples: Array<Record<string, unknown>>;
}

export interface RadarReport {
  as_of: string;
  workflows_scanned: number;
  entries: RadarEntry[];
}

export interface RuntimeImpact {
  action: string;
  ref: string;
  using: string;
  replacement: string;
  status: string; // removed | deprecated
  deadline: string | null;
  days_until: number | null;
  reference: string;
  /** The composite action that pulls this one in, when the workflow never names it directly. */
  transitive_via: string | null;
  workflows: number;
  repos: number;
  affected_repo_ids: number[];
  samples: Array<Record<string, unknown>>;
}

export interface RuntimeReport {
  as_of: string;
  actions_scanned: number;
  actions_total: number;
  workflows_scanned: number;
  unresolved: number;
  entries: RuntimeImpact[];
}

export interface AdvisoryImpact {
  ghsa_id: string;
  package: string;
  severity: string;
  summary: string;
  url: string;
  vulnerable_range: string | null;
  first_patched: string | null;
  published_at: string | null;
  workflows: number;
  repos: number;
  affected_repo_ids: number[];
  samples: Array<Record<string, unknown>>;
}

export interface AdvisoryReport {
  as_of: string;
  advisories_known: number;
  workflows_scanned: number;
  entries: AdvisoryImpact[];
}

export interface Identity {
  actor: string;
  role: string;
}

export interface ApiToken {
  id: number;
  name: string;
  role: string;
  prefix: string;
  created_by: string | null;
  created_at: string | null;
}

export interface ApiTokenCreated {
  token: ApiToken;
  secret: string;
}

export interface RequireCheckResult {
  repo_id: number;
  repo: string | null;
  status: string;
  detail: string | null;
  ruleset_id: number | null;
}

export interface RequireCheckOut {
  check: string;
  results: RequireCheckResult[];
}

export interface BranchProtectionRow {
  repo_id: number;
  repo: string | null;
  branch: string;
  status: string; // protected | partial | unprotected | error
  detail: string | null;
  protected: boolean;
  requires_pull_request: boolean;
  required_approving_reviews: number;
  required_checks: string[];
  blocks_force_push: boolean;
  rulesets: number;
  legacy_protection: boolean;
}

export interface BranchProtectionReport {
  rollup: {
    repos: number;
    scanned: number;
    protected: number;
    partial: number;
    unprotected: number;
    errors: number;
    requiring_checks: number;
  };
  repos: BranchProtectionRow[];
}

export interface DirectPushRow {
  repo_id: number;
  repo: string | null;
  branch: string;
  status: string; // ok | error
  detail: string | null;
  sampled: number;
  direct_pushes: number;
  via_pull_request: number;
  actors: Array<{ actor: string; commits: number }>;
  samples: Array<{ sha: string; author: string | null; message: string | null; committed_at: string | null }>;
}

export interface DirectPushReport {
  sample_size: number;
  rollup: {
    repos: number;
    scanned: number;
    repos_with_direct_pushes: number;
    direct_pushes: number;
    commits_sampled: number;
    errors: number;
  };
  repos: DirectPushRow[];
}

export interface CampaignTarget {
  id: number;
  repo_id: number;
  status: string;
  pr_number: number | null;
  pr_url: string | null;
  /** Null when the server left it out: check `has_diff`, and load it with `api.campaignTarget`. */
  diff_preview: string | null;
  has_diff: boolean;
  error: string | null;
  /** Set while GitHub's rate limit holds this repo back. */
  retry_at: string | null;
}

export interface CampaignRepoProgress {
  repo_id: number;
  repo: string | null;
  targeted: number;
  resolved: number;
}

export interface CampaignVerification {
  targeted: number;
  resolved: number;
  by_repo: CampaignRepoProgress[];
  by_type: Record<string, { targeted: number; resolved: number }>;
}

export interface Campaign {
  id: number;
  name: string;
  operation: string;
  status: string;
  created_at: string | null;
  targets: CampaignTarget[];
  /** False when it is waiting for a background worker and none is running. */
  worker_seen: boolean;
  verification: CampaignVerification | null;
}

export interface CampaignSummary {
  id: number;
  name: string;
  operation: string;
  status: string;
  created_at: string | null;
  targets: number;
  opened: number;
  errored: number;
  targeted_findings: number;
  resolved_findings: number;
}

export interface PipelineNode {
  id: string;
  repo: string;
  path: string;
  name: string;
  external: boolean;
  badges: string[];
  status: string | null;
  conclusion: string | null;
  run_id: number | null;
  run_number: number | null;
  failed_job: string | null;
  failed_step: string | null;
}

export interface PipelineEdge {
  source: string;
  target: string;
  type: string; // triggers | calls | opens-pr | dispatch
  heuristic: boolean;
}

export interface PipelineGraph {
  nodes: PipelineNode[];
  edges: PipelineEdge[];
  pipelines: string[][];
}
