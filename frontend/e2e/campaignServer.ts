import type { Campaign, CampaignTarget } from "../src/types";

export const DIFF = "--- a/ci.yml\n+++ b/ci.yml\n-      - uses: actions/checkout@v4\n+      - uses: actions/checkout@abc123";

export function target(over: Partial<CampaignTarget> = {}): CampaignTarget {
  return {
    id: 1,
    repo_id: 1,
    status: "pending",
    pr_number: null,
    pr_url: null,
    diff_preview: null,
    has_diff: false,
    error: null,
    retry_at: null,
    ...over,
  };
}

/**
 * Stands in for the server and its worker: serves campaign 7 as `server.campaign`, which a test
 * moves along by hand, and records what the page asked for in `server.asked`.
 */
export function campaignServer(mocks: Record<string, unknown>, status: string, targets: CampaignTarget[]) {
  const server = {
    asked: [] as string[],
    campaign: {
      id: 7,
      name: "Pin all actions",
      operation: "pin-shas",
      status,
      created_at: "2026-01-05T00:00:00Z",
      targets,
      worker_seen: true,
      verification: null,
    } as Campaign,
    /** What the server answers to a request, and what the campaign looks like from then on. */
    on(action: string, status: string, targets: CampaignTarget[]) {
      const path = action === "create" ? "POST /campaigns" : `POST /campaigns/7/${action}`;
      mocks[path] = () => {
        server.asked.push(action);
        server.now(status, targets);
        return server.campaign;
      };
    },
    now(status: string, targets: CampaignTarget[]) {
      server.campaign = { ...server.campaign, status, targets };
    },
  };
  mocks["GET /campaigns/7"] = () => server.campaign;
  for (let id = 1; id <= 40; id++) {
    mocks[`GET /campaigns/7/targets/${id}`] = () => target({ id, diff_preview: DIFF, has_diff: true });
  }
  return server;
}
