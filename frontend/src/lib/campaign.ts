import { clockTime } from "./format";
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

/** From about here on the server's write limit sets the pace (executor/pacing.py). */
const PACED_FROM = 12;

/** Why an unfinished campaign isn't moving, or is moving slowly. Null when it's simply working. */
export function waitReason({ status, targets, worker_seen }: Campaign): string | null {
  const left = targets.filter((t) => ["pending", "previewing", "queued", "opening"].includes(t.status));
  if (left.length === 0) return null;
  if (!worker_seen) {
    return "The background worker isn't running, so nothing will happen until it's started.";
  }
  const next = Math.min(...left.map((t) => (t.retry_at ? new Date(t.retry_at).getTime() : 0)));
  if (next > Date.now()) {
    return `GitHub's rate limit is used up. Continues at ${clockTime(new Date(next))}.`;
  }
  const queued = left.filter((t) => t.status === "queued").length;
  const opening = left.some((t) => t.status === "opening");
  if (status !== "stopped" && queued > 0 && (!opening || queued >= PACED_FROM)) {
    return "Waiting its turn: GitHub's limits allow about 140 PRs an hour.";
  }
  return null;
}

export function plural(n: number, noun: string): string {
  return `${n} ${noun}${n === 1 ? "" : "s"}`;
}
