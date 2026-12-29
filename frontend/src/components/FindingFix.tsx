import { type CSSProperties, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { api } from "../api";
import { promptForToken } from "../lib/auth";
import { waitReason } from "../lib/campaign";
import { operationLabel } from "../lib/labels";
import { placePopover } from "../lib/popover";
import { lastRefusal, useCampaign, useCampaignAction, useTargetDiff } from "../hooks/useCampaign";
import { useWriteGate } from "../hooks/useWriteGate";
import {
  DiffBlock,
  ErrorBanner,
  ExternalLink,
  IconArrowRight,
  IconCheck,
  IconExternal,
  IconKey,
  IconX,
} from "./ui";
import type { Finding } from "../types";

/** Per-finding remediation. `op` names an implemented bulk-edit operation when one exists — those
 * findings get a previewed one-click fix; the rest show manual guidance (no automated fixer yet). */
const REMEDIATION: Record<string, { title: string; steps: string; op?: string }> = {
  unpinned_action: {
    title: "Pin to a commit SHA",
    steps:
      "Replace the tag/branch ref with the action's full 40-character commit SHA, so a moved tag can't change what runs.",
    op: "pin-shas",
  },
  unverified_publisher: {
    title: "Review the publisher",
    steps: "Prefer actions from GitHub-verified publishers, or pin to a reviewed commit SHA.",
  },
  missing_permissions: {
    title: "Set least-privilege permissions",
    steps:
      "Add a top-level permissions: block (e.g. contents: read) so GITHUB_TOKEN doesn't fall back to the repo default (often write-all).",
    op: "set-permissions",
  },
  broad_permissions: {
    title: "Narrow the permissions",
    steps: "Replace write-all / broad scopes with only the permissions the workflow actually uses.",
    op: "set-permissions",
  },
  deprecated_action: {
    title: "Upgrade the action",
    steps: "Bump the action to its current major version — the pinned one is deprecated.",
  },
  dangerous_secret_flow: {
    title: "Contain the secret",
    steps:
      "Don't expose secrets to pull_request-triggered steps or third-party actions that can exfiltrate them.",
  },
  missing_concurrency: {
    title: "Add a concurrency group",
    steps:
      "Add a concurrency: block with cancel-in-progress so overlapping runs on the same ref can't race.",
    op: "add-concurrency",
  },
  dangling_workflow_run: {
    title: "Fix the workflow_run reference",
    steps:
      "This workflow_run trigger names an upstream workflow that doesn't exist in the repo, so it never fires. Match the name: field of the intended upstream workflow exactly, or remove the trigger.",
  },
  missing_reusable_workflow: {
    title: "Restore the reusable workflow",
    steps:
      "This job calls a local reusable workflow file that isn't in the repo, so the job can't start. Add the missing .github/workflows file, or correct the uses: path.",
  },
};

/**
 * Per-finding remediation, on the same trust contract as every other write in the product:
 * **preview, then confirm**.
 *
 * This used to create the campaign and apply it in one mutation, so "Open fix PR" wrote to the
 * repo without ever showing what it would change — the same verb the Campaigns/Policy/Radar flows
 * used to mean "show me the diff first". Now "Preview fix" runs the dry-run (no GitHub writes), the
 * resulting diff is rendered with the shared `DiffBlock`, and the PR is only opened on an explicit
 * second click. The dry-run is itself an explicit click: it persists a campaign + audit row, so
 * merely opening the popover to read the guidance must not create one.
 */
export function FindingFix({ finding }: { finding: Finding }) {
  const [pos, setPos] = useState<CSSProperties | null>(null);
  const btnRef = useRef<HTMLButtonElement>(null);
  const gate = useWriteGate();

  const info = REMEDIATION[finding.finding_type] ?? {
    title: "Manual remediation",
    steps: "Review this finding and apply the appropriate fix in the workflow file.",
  };

  // Step 1 — dry run, on explicit "Preview fix". The worker computes the diff in the background and
  // writes nothing to GitHub, but it does persist a campaign (listed on the Campaigns tab).
  const preview = useCampaignAction(() =>
    api.createCampaign({
      name: `fix ${finding.finding_type} · repo ${finding.repo_id}`,
      operation: info.op as string,
      repo_ids: [finding.repo_id],
    }),
  );
  const campaignId = preview.data?.id ?? null;
  const latest = useCampaign(campaignId);
  const target = (latest.data ?? preview.data)?.targets[0];
  const diff = useTargetDiff(campaignId, target?.id ?? null, target?.has_diff ?? false);
  // Step 2 — the write, on explicit confirm. Retry repeats whichever step failed.
  const apply = useCampaignAction((id: number) => api.applyCampaign(id));
  const retry = useCampaignAction((id: number) => api.retryCampaign(id));

  const working = target != null && ["pending", "previewing"].includes(target.status);
  const opening = target != null && ["queued", "opening"].includes(target.status);
  const reason = latest.data ? waitReason(latest.data) : null;
  const refusal = lastRefusal(preview, apply, retry);

  // A FIXED-position popover, so the scrolling table can't clip it.
  function toggle() {
    if (pos) {
      setPos(null);
      return;
    }
    const r = btnRef.current?.getBoundingClientRect();
    if (r) setPos(placePopover(r, 420));
  }

  return (
    <>
      <button
        ref={btnRef}
        className={info.op ? "btn sm fix-cta" : "btn sm"}
        onClick={toggle}
        aria-expanded={pos != null}
        title={info.op ? "Preview the fix, then open a pull request" : "How to fix this finding"}
      >
        {info.op ? "Fix ▸" : "How to fix"}
      </button>

      {pos != null &&
        createPortal(
          <>
            <div className="fix-scrim" onClick={() => setPos(null)} />
            <div
              className="fix-pop fix-pop-wide"
              role="dialog"
              aria-label="How to fix"
              style={pos}
            >
              <div className="settings-label">{info.title}</div>
              <p className="settings-hint">{info.steps}</p>

              {info.op ? (
                <>
                  <p className="settings-hint subtle" style={{ marginTop: 2 }}>
                    Fix operation: <span className="mono">{operationLabel(info.op)}</span>
                  </p>

                  {!gate.ok ? (
                    <>
                      <p className="settings-hint subtle">{gate.reason}</p>
                      {gate.needsToken && (
                        <button className="btn sm primary" onClick={promptForToken}>
                          <IconKey /> Set operate token to fix
                        </button>
                      )}
                    </>
                  ) : (
                    <>
                      {/* Only offered when the write could actually go through — otherwise the
                          preview is a tease (and an orphan campaign). */}
                      {(!target || working) && (
                        <button
                          className="btn sm"
                          disabled={preview.isPending || working}
                          onClick={() => preview.mutate(undefined)}
                          title="Compute the exact diff (dry run — nothing is written to GitHub)"
                        >
                          {preview.isPending || working
                            ? "Working out the change…"
                            : preview.isError
                              ? "Retry preview"
                              : "Preview fix"}
                        </button>
                      )}
                      {target?.status === "dry-run-ok" && !target.has_diff && (
                        <p className="settings-hint">
                          Nothing to change in this repo. It may already be fixed.
                        </p>
                      )}
                      {diff.data && (
                        <>
                          <p className="settings-hint subtle">
                            Dry run — this is exactly what the pull request will change:
                          </p>
                          <DiffBlock text={diff.data} className="diff-pop" />
                        </>
                      )}
                      {target?.has_diff && diff.isPending && (
                        <p className="settings-hint">Loading the diff…</p>
                      )}
                      {diff.isError && (
                        <>
                          <ErrorBanner error={diff.error} />
                          <button
                            className="btn sm"
                            disabled={diff.isFetching}
                            onClick={() => void diff.refetch()}
                          >
                            Load the diff again
                          </button>
                        </>
                      )}
                      {diff.data && target && ["dry-run-ok", "stopped"].includes(target.status) && (
                        <button
                          className="btn sm primary"
                          disabled={apply.isPending}
                          onClick={() => apply.mutate(campaignId!)}
                          title="Open a pull request with the diff above"
                        >
                          <IconArrowRight /> Open fix PR
                        </button>
                      )}
                      {opening && (
                        <button className="btn sm primary" disabled>
                          Opening PR…
                        </button>
                      )}
                      {reason && <p className="settings-hint">{reason}</p>}
                      {(working || opening) && latest.isError && (
                        <p className="settings-hint" role="status">
                          Can't get the latest progress. Still trying…
                        </p>
                      )}
                      {target?.pr_url && (
                        <div className="toast ok">
                          <IconCheck />{" "}
                          <ExternalLink href={target.pr_url}>
                            PR #{target.pr_number} opened <IconExternal />
                          </ExternalLink>
                        </div>
                      )}
                      {target && (target.error || (target.status === "stopped" && !target.has_diff)) && (
                        <>
                          <div className="toast err">
                            <IconX /> {target.error ?? "The preview was stopped."}
                          </div>
                          <button
                            className="btn sm"
                            disabled={retry.isPending}
                            onClick={() => retry.mutate(campaignId!)}
                          >
                            Try again
                          </button>
                        </>
                      )}
                      {refusal && (
                        <div className="toast err">
                          <IconX /> {refusal}
                        </div>
                      )}
                    </>
                  )}
                </>
              ) : (
                <p className="settings-hint subtle">
                  No automated fixer for this type yet — apply the change manually in the workflow file.
                </p>
              )}
            </div>
          </>,
          document.body,
        )}
    </>
  );
}
