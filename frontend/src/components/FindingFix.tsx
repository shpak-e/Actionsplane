import { useRef, useState } from "react";
import { createPortal } from "react-dom";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { api } from "../api";
import { promptForToken } from "../lib/auth";
import { operationLabel } from "../lib/labels";
import { useWriteGate } from "../hooks/useWriteGate";
import {
  DiffBlock,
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
  const [pos, setPos] = useState<{ top: number; left: number } | null>(null);
  const btnRef = useRef<HTMLButtonElement>(null);
  const gate = useWriteGate();
  const qc = useQueryClient();

  const info = REMEDIATION[finding.finding_type] ?? {
    title: "Manual remediation",
    steps: "Review this finding and apply the appropriate fix in the workflow file.",
  };

  // Step 1 — dry run, on explicit "Preview fix". Creating a campaign computes the diff server-side
  // and writes nothing to GitHub, but it does persist a campaign (listed on the Campaigns tab).
  const preview = useMutation({
    mutationFn: () =>
      api.createCampaign({
        name: `fix ${finding.finding_type} · repo ${finding.repo_id}`,
        operation: info.op as string,
        repo_ids: [finding.repo_id],
      }),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["campaigns"] }),
  });
  // Step 2 — the write, on explicit confirm.
  const apply = useMutation({
    mutationFn: (id: number) => api.applyCampaign(id),
    onSuccess: () => {
      for (const k of ["findings", "scorecard", "campaigns"]) qc.invalidateQueries({ queryKey: [k] });
    },
  });

  const target = (apply.data ?? preview.data)?.targets.find((t) => t.repo_id === finding.repo_id);
  const diff = preview.data?.targets.find((t) => t.repo_id === finding.repo_id)?.diff_preview ?? null;
  const canApply = !!diff && !apply.data;

  // Anchor a FIXED-position popover to the button so the table's overflow:hidden can't clip it.
  function toggle() {
    if (pos) {
      setPos(null);
      return;
    }
    const r = btnRef.current?.getBoundingClientRect();
    if (!r) return;
    const width = 420;
    const left = Math.max(8, Math.min(r.right - width, window.innerWidth - width - 8));
    const opensUp = r.bottom + 320 > window.innerHeight;
    const top = opensUp ? Math.max(8, r.top - 8) : r.bottom + 6;
    setPos({ top, left });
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
        Fix{info.op ? " ▸" : ""}
      </button>

      {pos != null &&
        createPortal(
          <>
            <div className="fix-scrim" onClick={() => setPos(null)} />
            <div
              className="fix-pop fix-pop-wide"
              role="dialog"
              aria-label="How to fix"
              style={{ top: pos.top, left: pos.left }}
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
                      {!preview.data && (
                        <button
                          className="btn sm"
                          disabled={preview.isPending}
                          onClick={() => preview.mutate()}
                          title="Compute the exact diff (dry run — nothing is written to GitHub)"
                        >
                          {preview.isPending
                            ? "Computing dry-run diff…"
                            : preview.isError
                              ? "Retry preview"
                              : "Preview fix"}
                        </button>
                      )}
                      {preview.isError && (
                        <div className="toast err">
                          <IconX /> {(preview.error as Error).message}
                        </div>
                      )}
                      {preview.data && !diff && (
                        <div className="toast err">
                          <IconX />{" "}
                          {target?.error ?? "Nothing to change in this repo — the dry run produced no diff."}
                        </div>
                      )}
                      {diff && (
                        <>
                          <p className="settings-hint subtle">
                            Dry run — this is exactly what the pull request will change:
                          </p>
                          <DiffBlock text={diff} className="diff-pop" />
                        </>
                      )}
                      {canApply && (
                        <button
                          className="btn sm primary"
                          disabled={apply.isPending}
                          onClick={() => apply.mutate(preview.data!.id)}
                          title="Open a pull request with the diff above"
                        >
                          <IconArrowRight /> {apply.isPending ? "Opening PR…" : "Open fix PR"}
                        </button>
                      )}
                      {apply.isError && (
                        <div className="toast err">
                          <IconX /> {(apply.error as Error).message}
                        </div>
                      )}
                      {apply.data && target?.pr_url && (
                        <div className="toast ok">
                          <IconCheck />{" "}
                          <ExternalLink href={target.pr_url}>
                            PR #{target.pr_number} opened <IconExternal />
                          </ExternalLink>
                        </div>
                      )}
                      {apply.data && !target?.pr_url && (
                        <div className="toast err">
                          <IconX /> {target?.error ?? "No PR was opened (nothing to change, or a conflict)."}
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
