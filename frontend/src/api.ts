import { getOperateToken } from "./lib/auth";
import type {
  AdvisoryReport,
  ApiToken,
  ApiTokenCreated,
  AuditLogEntry,
  Binding,
  BranchProtectionReport,
  Campaign,
  CampaignSummary,
  CampaignTarget,
  DirectPushReport,
  DriftDetail,
  EventTicket,
  Finding,
  FleetCost,
  Identity,
  Job,
  Metrics,
  Mode,
  NotificationChannel,
  NotificationEvent,
  NotificationTest,
  OpenApiDoc,
  PipelineGraph,
  RadarReport,
  RegressionCheck,
  Repo,
  RequireCheckOut,
  Run,
  RuntimeReport,
  Scorecard,
  SimulationReport,
  Template,
  Workflow,
} from "./types";

const BASE = "/api/v1";

/**
 * An API failure that still carries its HTTP status.
 *
 * Callers need to tell "this install isn't wired for that" (503 — no GitHub App) apart from a real
 * failure: the first is a normal state on an offline/seeded install and deserves an explanation,
 * not a red "couldn't load data" banner. Sniffing the status out of the message text is fragile,
 * so it travels on the error.
 */
export class ApiError extends Error {
  readonly status: number;
  constructor(status: number, message: string) {
    super(message);
    this.name = "ApiError";
    this.status = status;
  }
}

/** True when the failure is the server saying "this capability isn't configured here". */
export function isUnconfigured(error: unknown): boolean {
  return error instanceof ApiError && error.status === 503;
}

/** True when the server wants a valid API token and didn't get one. */
export function isUnauthorized(error: unknown): boolean {
  return error instanceof ApiError && error.status === 401;
}

/**
 * Attach the operate token (if the user set one) as `Authorization: Bearer`. Sent on reads too:
 * when the server has a token configured it gates reads as well, so the dashboard needs it to load;
 * in tokenless "open" mode no token exists here and the header is simply omitted (review 4, NEW-3).
 */
function authHeaders(token = getOperateToken()): HeadersInit {
  return token ? { Authorization: `Bearer ${token}` } : {};
}

async function get<T>(path: string, token?: string): Promise<T> {
  const res = await fetch(`${BASE}${path}`, { headers: authHeaders(token) });
  if (!res.ok) {
    const detail = await res.json().catch(() => null);
    throw new ApiError(res.status, detail?.detail || `${res.status} ${res.statusText} for ${path}`);
  }
  return res.json() as Promise<T>;
}

async function post<T>(path: string, body?: unknown): Promise<T> {
  const headers: Record<string, string> = { ...(authHeaders() as Record<string, string>) };
  if (body !== undefined) headers["Content-Type"] = "application/json";
  const res = await fetch(`${BASE}${path}`, {
    method: "POST",
    headers,
    body: body !== undefined ? JSON.stringify(body) : undefined,
  });
  if (!res.ok) {
    const detail = await res.json().catch(() => null);
    throw new ApiError(res.status, detail?.detail || `${res.status} ${res.statusText}`);
  }
  return res.json() as Promise<T>;
}

async function patch<T>(path: string, body?: unknown): Promise<T> {
  const headers: Record<string, string> = { ...(authHeaders() as Record<string, string>) };
  if (body !== undefined) headers["Content-Type"] = "application/json";
  const res = await fetch(`${BASE}${path}`, {
    method: "PATCH",
    headers,
    body: body !== undefined ? JSON.stringify(body) : undefined,
  });
  if (!res.ok) {
    const detail = await res.json().catch(() => null);
    throw new ApiError(res.status, detail?.detail || `${res.status} ${res.statusText}`);
  }
  return res.json() as Promise<T>;
}

/**
 * Fetch a binary attachment and trigger a browser download. Unlike `get`, this reads the response
 * as a blob (not JSON) and honours the server's `Content-Disposition` filename, falling back to
 * `fallbackName`. Reuses `authHeaders()` so it works when the server has a token configured.
 */
async function download(path: string, fallbackName: string): Promise<void> {
  const res = await fetch(`${BASE}${path}`, { headers: authHeaders() });
  if (!res.ok) {
    const detail = await res.json().catch(() => null);
    throw new ApiError(res.status, detail?.detail || `${res.status} ${res.statusText}`);
  }
  const blob = await res.blob();
  const cd = res.headers.get("Content-Disposition") || "";
  const name = /filename="?([^"]+)"?/.exec(cd)?.[1] || fallbackName;
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = name;
  document.body.appendChild(a);
  a.click();
  a.remove();
  URL.revokeObjectURL(url);
}

async function del<T>(path: string): Promise<T> {
  const res = await fetch(`${BASE}${path}`, { method: "DELETE", headers: authHeaders() });
  if (!res.ok) {
    const detail = await res.json().catch(() => null);
    throw new ApiError(res.status, detail?.detail || `${res.status} ${res.statusText}`);
  }
  return res.json() as Promise<T>;
}

export const api = {
  repos: () => get<Repo[]>("/repos"),
  allRepos: () => get<Repo[]>("/repos?watched_only=false"),
  addRepo: (body: { owner: string; name: string }) => post<Repo>("/repos", body),
  removeRepo: (id: number) => del<{ status: string; repo_id: number }>(`/repos/${id}`),
  setRegressionBlocking: (id: number, enabled: boolean) =>
    post<Repo>(`/repos/${id}/regression-blocking`, { enabled }),
  regressions: () => get<RegressionCheck[]>("/regressions"),
  acceptRegression: (checkId: number, body: { fingerprint: string; reason: string }) =>
    post<RegressionCheck>(`/regressions/${checkId}/accept`, body),
  workflows: (repoId: number) => get<Workflow[]>(`/repos/${repoId}/workflows`),
  runs: (params: { repo_id?: number; workflow_id?: number; branch?: string; status?: string }) => {
    const q = new URLSearchParams();
    Object.entries(params).forEach(([k, v]) => v != null && q.set(k, String(v)));
    const qs = q.toString();
    return get<Run[]>(`/runs${qs ? `?${qs}` : ""}`);
  },
  jobs: (runId: number) => get<Job[]>(`/runs/${runId}/jobs`),
  metrics: (workflowId: number) => get<Metrics>(`/workflows/${workflowId}/metrics`),
  fleetCost: (days = 30) => get<FleetCost>(`/metrics/fleet?days=${days}`),
  findings: (params: {
    repo_id?: number;
    severity?: string;
    finding_type?: string;
    limit?: number;
    offset?: number;
  }) => {
    const q = new URLSearchParams();
    Object.entries(params).forEach(([k, v]) => v != null && q.set(k, String(v)));
    const qs = q.toString();
    // Paginated: { items, total } — total is the unpaginated count (see FindingsPage).
    return get<{ items: Finding[]; total: number }>(`/findings${qs ? `?${qs}` : ""}`);
  },
  scorecard: () => get<Scorecard>("/audit/scorecard"),
  drift: (repoId?: number) =>
    get<Binding[]>(`/drift${repoId != null ? `?repo_id=${repoId}` : ""}`),
  templates: () => get<Template[]>("/templates"),
  driftDetail: (bindingId: number) => get<DriftDetail>(`/drift/${bindingId}/detail`),
  rerun: (runId: number) => post<{ status: string }>(`/runs/${runId}/rerun`),
  mode: () => get<Mode>("/mode"),
  offlineSync: () => post<Mode>("/offline/sync"),
  pipelines: () => get<PipelineGraph>("/pipelines"),
  createCampaign: (body: {
    name: string;
    operation: string;
    repo_ids: number[];
    params?: Record<string, unknown> | null;
  }) => post<Campaign>("/campaigns", body),
  campaigns: () => get<CampaignSummary[]>("/campaigns"),
  // Without diffs, because it is polled while a campaign runs. campaignTarget has a repo's diff.
  campaign: (id: number) => get<Campaign>(`/campaigns/${id}?diffs=false`),
  campaignTarget: (id: number, targetId: number) =>
    get<CampaignTarget>(`/campaigns/${id}/targets/${targetId}`),
  // These answer at once; the work happens in the background (see useCampaign).
  applyCampaign: (id: number) => post<Campaign>(`/campaigns/${id}/apply`),
  retryCampaign: (id: number) => post<Campaign>(`/campaigns/${id}/retry`),
  stopCampaign: (id: number) => post<Campaign>(`/campaigns/${id}/stop`),
  verifyCampaign: (id: number) => post<Campaign>(`/campaigns/${id}/verify`),
  exportCampaignEvidence: (id: number) =>
    download(`/campaigns/${id}/export`, `campaign-${id}-evidence.zip`),
  simulatePolicy: (body: {
    require_sha_pinned: boolean;
    disallowed_triggers: string[];
    require_permissions: boolean;
  }) => post<SimulationReport>("/policy/simulate", body),
  radar: () => get<RadarReport>("/deprecations/radar"),
  // Reads each consumed action's action.yml from GitHub — on-demand only, never a mount-time query.
  actionRuntimes: () => get<RuntimeReport>("/deprecations/runtimes"),
  advisories: () => get<AdvisoryReport>("/advisories/watch"),
  me: () => get<Identity>("/access/me"),
  /** Resolves if the server accepts `token`, without saving it. */
  checkToken: (token: string) => get<Identity>("/access/me", token),
  // Minted with the normal bearer auth right before each SSE connect — see useEventStream.
  eventTicket: () => post<EventTicket>("/events/ticket"),
  apiTokens: () => get<ApiToken[]>("/access/tokens"),
  createApiToken: (body: { name: string; role: string }) =>
    post<ApiTokenCreated>("/access/tokens", body),
  deleteApiToken: (id: number) =>
    del<{ status: string; token_id: number }>(`/access/tokens/${id}`),
  requireCheck: (body: { check: string; repo_ids: number[] }) =>
    post<RequireCheckOut>("/governance/require-check", body),
  branchProtection: () => get<BranchProtectionReport>("/governance/branch-protection"),
  // Costs repos × (1 + sample) GitHub calls, so it is on-demand only — never a mount-time query.
  directPushes: (sample = 20) => get<DirectPushReport>(`/governance/direct-pushes?sample=${sample}`),
  notificationEvents: () => get<NotificationEvent[]>("/notifications/events"),
  notificationChannels: () => get<NotificationChannel[]>("/notifications/channels"),
  createChannel: (body: { kind: string; name: string; config: Record<string, string>; events: string[] }) =>
    post<NotificationChannel>("/notifications/channels", body),
  updateChannel: (
    id: number,
    body: { name?: string; config?: Record<string, string>; events?: string[]; enabled?: boolean },
  ) => patch<NotificationChannel>(`/notifications/channels/${id}`, body),
  deleteChannel: (id: number) => del<{ status: string; channel_id: number }>(`/notifications/channels/${id}`),
  testChannel: (id: number) => post<NotificationTest>(`/notifications/channels/${id}/test`),
  openapi: () => get<OpenApiDoc>("/meta/openapi"),
  auditLog: (params: { limit?: number; offset?: number } = {}) => {
    const q = new URLSearchParams();
    Object.entries(params).forEach(([k, v]) => v != null && q.set(k, String(v)));
    const qs = q.toString();
    return get<AuditLogEntry[]>(`/audit-log${qs ? `?${qs}` : ""}`);
  },
};
