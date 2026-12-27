import { ApiError } from "../api";
import { useHasOperateToken } from "../lib/auth";
import { useIdentity } from "./useIdentity";
import { useMode } from "./useMode";

export interface WriteGate {
  /** True when the write can actually be attempted. */
  ok: boolean;
  /** Why it can't, phrased for a tooltip. Null when `ok`. */
  reason: string | null;
  /** The blocker is a missing (or rejected) operate token — the caller should offer `promptForToken()`. */
  needsToken: boolean;
  /** The blocker is the server-side `ACTIONSPLANE_BULK_EDITS_ENABLED` gate (not fixable here). */
  disabledOnServer: boolean;
  /** The blocker is the token's role: it authenticates, but as a viewer (RBAC). */
  readOnly: boolean;
  /**
   * A token is set but its role hasn't resolved yet. `ok` is optimistically true meanwhile (so
   * buttons don't flash disabled on load); callers that would *fetch* an operator-only endpoint
   * should also wait on this, so a viewer never fires the request just to get a 403 banner.
   */
  pending: boolean;
}

/**
 * What a write needs beyond an operator-level token:
 * - `"pr"` — opens PRs / writes repo contents or rulesets (campaigns, fix PRs, require-check), so
 *   it also needs the server's bulk-edits opt-in;
 * - `"operate"` — any other operator-only action (re-run, sync, repos, notification channels,
 *   campaign export/verify, the activity trail), which only needs the role.
 */
export type WriteScope = "pr" | "operate";

/**
 * The single answer to "can this browser perform that write right now?".
 *
 * Three independent gates guard every write: the server's `ACTIONSPLANE_BULK_EDITS_ENABLED` opt-in
 * (PR-opening writes only), the operate token this browser holds, and that token's RBAC role
 * (viewer < operator < admin, from `/access/me`). Checking all three up front lets the control
 * disable itself *with the reason* instead of failing with a post-click 401/403 — the user can tell
 * "no token" from "read-only token" from "a server that will never accept the write".
 *
 * Server-side enforcement is unchanged (`require_configured_operate`, `executor.campaigns`,
 * `governance.service` still refuse); this is presentation only.
 */
export function useWriteGate(scope: WriteScope = "pr"): WriteGate {
  const hasToken = useHasOperateToken();
  const { data: mode } = useMode();
  const { role, canWrite, isPending: identityPending, error: identityError } = useIdentity();

  const blocked = (reason: string, extra: Partial<WriteGate>): WriteGate => ({
    ok: false,
    reason,
    needsToken: false,
    disabledOnServer: false,
    readOnly: false,
    pending: false,
    ...extra,
  });

  // Until /mode resolves, assume writes are allowed: the token gate still applies, and flashing
  // "disabled on this server" on every load would be a worse lie than a brief optimistic enable.
  const disabledOnServer = scope === "pr" && (mode ? !mode.bulk_edits_enabled : false);

  if (disabledOnServer) {
    return blocked(
      "Bulk edits are disabled on this server — set ACTIONSPLANE_BULK_EDITS_ENABLED=true and " +
        "grant the App contents+workflows write access to open PRs.",
      { disabledOnServer: true },
    );
  }
  if (!hasToken) {
    return blocked(
      scope === "pr" ? "Set an operate token to open pull requests." : "Set an operate token first.",
      { needsToken: true },
    );
  }
  if (identityError instanceof ApiError && identityError.status === 401) {
    return blocked("The server rejected this operate token — update it in the key menu.", {
      needsToken: true,
    });
  }
  if (role && !canWrite) {
    return blocked(
      `Your token is read-only (${role}) — writes need an operator or admin token.`,
      { readOnly: true },
    );
  }
  // Role unresolved (still loading, or /access/me failed for a non-auth reason): stay optimistic —
  // the server still refuses a write the role can't make.
  return {
    ok: true,
    reason: null,
    needsToken: false,
    disabledOnServer: false,
    readOnly: false,
    pending: !role && identityPending,
  };
}
