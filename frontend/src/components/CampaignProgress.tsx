import { plural, rateLimitedUntil, tally } from "../lib/campaign";
import { clockTime } from "../lib/format";
import type { Campaign } from "../types";

/** From here on the server's write limit is what sets the pace (executor/pacing.py). */
const PACED_FROM = 12;

/** How far the worker has got, and why it's waiting if it is. Renders nothing once it's done. */
export function CampaignProgress({
  campaign,
  stale,
  hint,
}: {
  campaign: Campaign;
  /** The last update failed, so this may be behind. */
  stale: boolean;
  /** Reassurance that leaving is fine, in words that fit where this is shown. */
  hint: string;
}) {
  const t = tally(campaign);
  if (!t.active) return null;

  const stopping = campaign.status === "stopped";
  // Previews cover every repo; PRs only the ones that had something to change.
  const total = t.previewing ? campaign.targets.length : t.opening + t.opened + t.prFailed;
  const done = total - (t.previewing || t.opening);
  const label = stopping
    ? `Stopping after the ${plural(t.previewing + t.opening, "repo")} in progress`
    : t.previewing
      ? `Previewed ${done} of ${plural(total, "repo")}`
      : `Opening PRs: ${done} of ${total} done`;

  const until = rateLimitedUntil(campaign);
  const reason = until
    ? `GitHub's rate limit is used up. Continues at ${clockTime(until)}.`
    : t.opening >= PACED_FROM && !stopping
      ? "GitHub limits how fast PRs can be opened: about 140 an hour."
      : null;

  return (
    <div className="campaign-progress">
      <div className="cp-label">{label}</div>
      <div
        className="verified-bar"
        role="progressbar"
        aria-label="Campaign progress"
        aria-valuemin={0}
        aria-valuemax={total}
        aria-valuenow={done}
        aria-valuetext={label}
      >
        <span style={{ width: `${total ? (done / total) * 100 : 0}%` }} />
      </div>
      {reason && <p className="settings-hint">{reason}</p>}
      {stale ? (
        <p className="settings-hint" role="status">
          Can't get the latest progress. Still trying…
        </p>
      ) : (
        <p className="settings-hint">{hint}</p>
      )}
    </div>
  );
}
