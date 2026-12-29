import type { Campaign, CampaignTarget } from "../types";

/** What a campaign's repos add up to, for deciding what to show and which actions to offer. */
export interface CampaignTally {
  /** Repos still being previewed or waiting for it. */
  previewing: number;
  /** Repos whose PR is being opened or waiting for it. */
  opening: number;
  /** Waiting for either, so Stop still has something to stop. */
  waiting: number;
  /** Previewed, with changes, and no PR yet. */
  ready: number;
  opened: number;
  previewFailed: number;
  prFailed: number;
  /** Stopped before they were previewed. */
  neverPreviewed: number;
  /** The worker isn't done, so the page has to keep asking. */
  active: boolean;
}

export function tally({ status, targets }: Campaign): CampaignTally {
  const count = (test: (t: CampaignTarget) => boolean) => targets.filter(test).length;
  const previewing = count((t) => t.status === "pending" || t.status === "previewing");
  const opening = count((t) => t.status === "queued" || t.status === "opening");
  return {
    previewing,
    opening,
    waiting: count((t) => t.status === "pending" || t.status === "queued"),
    ready: count((t) => (t.status === "dry-run-ok" || t.status === "stopped") && t.has_diff),
    opened: count((t) => t.pr_url != null),
    previewFailed: count((t) => t.status === "failed"),
    prFailed: count((t) => t.status === "conflict"),
    neverPreviewed: count((t) => t.status === "stopped" && !t.has_diff),
    active: isRunning(status) || previewing + opening > 0,
  };
}

/** For the campaign list, which has no repos to look at. */
export function isRunning(status: string): boolean {
  return status === "pending" || status === "applying";
}

/** When work continues if GitHub's rate limit is holding up everything that is left, else null. */
export function rateLimitedUntil({ targets }: Campaign): Date | null {
  const left = targets.filter((t) => ["pending", "previewing", "queued", "opening"].includes(t.status));
  const times = left.map((t) => (t.retry_at ? new Date(t.retry_at).getTime() : 0));
  const next = Math.min(...times);
  return left.length > 0 && next > Date.now() ? new Date(next) : null;
}

export function plural(n: number, noun: string): string {
  return `${n} ${noun}${n === 1 ? "" : "s"}`;
}
