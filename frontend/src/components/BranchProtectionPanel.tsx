import { useState } from "react";
import { useMutation, useQuery } from "@tanstack/react-query";
import { api, isUnconfigured } from "../api";
import { useWriteGate } from "../hooks/useWriteGate";
import { ErrorBanner, IconCheck, IconShield, IconX, TableSkeleton } from "./ui";
import type { BranchProtectionRow, DirectPushRow } from "../types";

/** Both reads here need a GitHub App. Without one that is a *configuration* state, not a failure —
 * so say what's missing instead of showing a red "couldn't load data". */
const NEEDS_APP =
  "Needs a GitHub App — branch protection and commit history are read from GitHub, so this panel " +
  "stays empty in offline and seeded modes.";

const STATUS_CLASS: Record<string, string> = {
  protected: "ok",
  partial: "running",
  unprotected: "fail",
  error: "neutral",
};

const STATUS_LABEL: Record<string, string> = {
  protected: "PR required",
  partial: "Partial",
  unprotected: "Unprotected",
  error: "Unreadable",
};

/** One repo's rules, phrased as the sentence an operator would say out loud. */
function protectionSummary(r: BranchProtectionRow): string {
  if (r.status === "error") return r.detail ?? "couldn't be read";
  const bits: string[] = [];
  if (r.requires_pull_request) {
    bits.push(
      r.required_approving_reviews > 0
        ? `pull request + ${r.required_approving_reviews} approval${r.required_approving_reviews === 1 ? "" : "s"}`
        : "pull request, no approval required",
    );
  }
  if (r.required_checks.length) bits.push(`checks: ${r.required_checks.join(", ")}`);
  if (r.blocks_force_push) bits.push("force-push blocked");
  if (r.legacy_protection && !r.rulesets) bits.push("legacy branch protection");
  return bits.length ? bits.join(" · ") : "anyone with write access can push straight to it";
}

/**
 * W7 read half — what actually protects the fleet's default branches, and what landed on them
 * anyway.
 *
 * The require-check panel below can *set* one ruleset; on its own that left the operator with no
 * way to see the starting state or confirm the result. The rollup reads the effective rules
 * (repo + inherited org rulesets + legacy protection), and the direct-push scan checks the claim
 * against reality by asking GitHub which recent commits were associated with a pull request.
 */
export function BranchProtectionPanel() {
  const [expanded, setExpanded] = useState(false);
  const protection = useQuery({
    queryKey: ["governance", "branch-protection"],
    queryFn: api.branchProtection,
    retry: false,
  });

  // On demand only: this one costs repos × (1 + sample) GitHub requests, so the server makes it
  // operator-only (it spends the installation's shared rate budget).
  const scan = useMutation({ mutationFn: () => api.directPushes(20) });
  const gate = useWriteGate("operate");

  const rollup = protection.data?.rollup;
  const rows = protection.data?.repos ?? [];
  const shown = expanded ? rows : rows.slice(0, 8);
  const offenders = (scan.data?.repos ?? []).filter((r) => r.direct_pushes > 0);

  return (
    <div className="card require-check">
      <div className="rule-name">Default-branch protection</div>
      <div className="rule-impact" style={{ marginBottom: 12 }}>
        The effective rules on each repo's default branch — including rules inherited from
        organization rulesets and legacy branch protection. Read-only.
      </div>

      {isUnconfigured(protection.error) ? (
        <p className="settings-hint">{NEEDS_APP}</p>
      ) : protection.isError ? (
        <ErrorBanner error={protection.error} />
      ) : protection.isLoading ? (
        <TableSkeleton rows={4} />
      ) : (
        rollup && (
          <>
            <div className="bp-rollup">
              <div className="stat">
                <span className="stat-label">PR required</span>
                <div className="stat-value ok">{rollup.protected}</div>
              </div>
              <div className="stat">
                <span className="stat-label">Partial</span>
                <div className="stat-value">{rollup.partial}</div>
              </div>
              <div className="stat">
                <span className="stat-label">Unprotected</span>
                <div className={`stat-value${rollup.unprotected > 0 ? " fail" : ""}`}>
                  {rollup.unprotected}
                </div>
              </div>
              <div className="stat">
                <span className="stat-label">Requiring checks</span>
                <div className="stat-value">{rollup.requiring_checks}</div>
              </div>
            </div>
            {rollup.errors > 0 && (
              <p className="settings-hint">
                {rollup.errors} repo{rollup.errors === 1 ? "" : "s"} couldn't be read — the rows below
                say why.
              </p>
            )}

            <ul className="rc-results bp-rows">
              {shown.map((r) => (
                <li key={r.repo_id}>
                  <span className="mono ct-name">{r.repo ?? `#${r.repo_id}`}</span>
                  <span className="bp-detail">{protectionSummary(r)}</span>
                  <span className={`badge ${STATUS_CLASS[r.status] ?? "neutral"}`}>
                    {STATUS_LABEL[r.status] ?? r.status}
                  </span>
                </li>
              ))}
            </ul>
            {rows.length > shown.length && (
              <button className="btn sm" onClick={() => setExpanded(true)}>
                Show all {rows.length} repos
              </button>
            )}
          </>
        )
      )}

      <div className="policy-divider" />

      <div className="rule-name">Did anything land without review?</div>
      <div className="rule-impact" style={{ marginBottom: 12 }}>
        Protection describes intent. This samples the most recent commits on each default branch and
        asks GitHub which of them were associated with a pull request — correct for merge, squash and
        rebase alike. A spot check, not a full history audit.
      </div>

      <button
        className="btn primary"
        onClick={() => scan.mutate()}
        disabled={!gate.ok || scan.isPending}
        title={gate.reason ?? undefined}
      >
        {scan.isPending ? "Scanning recent commits…" : "Scan for direct pushes"}
      </button>

      {isUnconfigured(scan.error) ? (
        <p className="settings-hint">{NEEDS_APP}</p>
      ) : (
        scan.isError && (
          <div className="toast err">
            <IconX /> {(scan.error as Error).message}
          </div>
        )
      )}

      {scan.data && (
        <>
          <div className="rule-impact" style={{ margin: "12px 0 4px" }}>
            {scan.data.rollup.direct_pushes === 0 ? (
              <>
                <IconCheck size={13} /> No direct pushes in the last{" "}
                <strong>{scan.data.rollup.commits_sampled}</strong> commits across{" "}
                <strong>{scan.data.rollup.scanned}</strong> repo
                {scan.data.rollup.scanned === 1 ? "" : "s"}.
              </>
            ) : (
              <>
                <IconShield size={13} /> <strong>{scan.data.rollup.direct_pushes}</strong> of{" "}
                {scan.data.rollup.commits_sampled} sampled commits reached a default branch without a
                pull request, across <strong>{scan.data.rollup.repos_with_direct_pushes}</strong> repo
                {scan.data.rollup.repos_with_direct_pushes === 1 ? "" : "s"}.
              </>
            )}
          </div>
          {offenders.length > 0 && (
            <ul className="rc-results bp-rows">
              {offenders.map((r: DirectPushRow) => (
                <li key={r.repo_id}>
                  <span className="mono ct-name">{r.repo ?? `#${r.repo_id}`}</span>
                  <span className="bp-detail">
                    {r.actors.map((a) => `${a.actor} (${a.commits})`).join(", ") || "—"}
                  </span>
                  <span className="ct-err mono">
                    {r.direct_pushes}/{r.sampled} direct
                  </span>
                </li>
              ))}
            </ul>
          )}
        </>
      )}
    </div>
  );
}
