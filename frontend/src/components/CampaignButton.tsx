import { type CSSProperties, useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { api } from "../api";
import { promptForToken } from "../lib/auth";
import { plural, tally } from "../lib/campaign";
import { operationLabel, targetStatusLabel } from "../lib/labels";
import { placePopover } from "../lib/popover";
import { lastRefusal, useCampaign, useCampaignAction } from "../hooks/useCampaign";
import { useRepos } from "../hooks/useRepos";
import { useWriteGate } from "../hooks/useWriteGate";
import { CampaignProgress } from "./CampaignProgress";
import { ExternalLink, IconArrowRight, IconCheck, IconExternal, IconX } from "./ui";

/**
 * Fleet remediation: on an explicit "Preview" click create a campaign (computes the dry-run diff,
 * no GitHub writes), show the per-repo preview, then open PRs on explicit confirm. Shared by the
 * Policy simulator and the Deprecation Radar so a fixable rule/entry becomes a reviewed PR wave.
 *
 * Opening the popover alone creates nothing — a dry run still persists a campaign + audit row, so
 * it must be a deliberate click, not a side effect of looking.
 */
export function CampaignButton({
  name,
  operation,
  repoIds,
  params,
  label = "Create fix campaign",
}: {
  name: string;
  operation: string;
  repoIds: number[];
  params?: Record<string, unknown> | null;
  label?: string;
}) {
  const [pos, setPos] = useState<CSSProperties | null>(null);
  const btnRef = useRef<HTMLButtonElement>(null);
  const gate = useWriteGate();
  const { byId } = useRepos();

  // Identity of what a dry run would target. The parent re-renders with new repoIds/params as the
  // user edits a policy or the radar refreshes; a preview computed for the old inputs must not be
  // shown (or applied) for the new ones.
  const inputsKey = JSON.stringify([name, operation, repoIds, params ?? null]);

  const create = useCampaignAction(
    // The key rides along as the mutation variable so `create.variables` records which inputs the
    // result belongs to; the closure reads the same render's values.
    (_key: string) => api.createCampaign({ name, operation, repo_ids: repoIds, params }),
  );
  const apply = useCampaignAction((id: number) => api.applyCampaign(id));
  const retry = useCampaignAction((id: number) => api.retryCampaign(id));

  // Inputs changed → drop the old preview/apply result (the guard below covers the render before
  // this effect runs).
  const { reset: resetCreate } = create;
  const { reset: resetApply } = apply;
  const { reset: resetRetry } = retry;
  useEffect(() => {
    resetCreate();
    resetApply();
    resetRetry();
  }, [inputsKey, resetCreate, resetApply, resetRetry]);

  const fresh = create.variables === inputsKey;
  const created = fresh ? create.data : undefined;
  const latest = useCampaign(created?.id ?? null);
  const campaign = created && (latest.data ?? created);
  const t = campaign && tally(campaign);
  const failed = t ? t.previewFailed + t.prFailed : 0;
  const refusal = lastRefusal(apply, retry);

  function open() {
    const r = btnRef.current?.getBoundingClientRect();
    if (r) setPos(placePopover(r, 340));
  }

  return (
    <>
      <button
        ref={btnRef}
        className="btn sm primary"
        onClick={() => (gate.needsToken ? promptForToken() : pos ? setPos(null) : open())}
        // A server with bulk edits off (or a read-only token) will never get the write accepted,
        // so say so here rather than let the click fail with a 403 after the dry run has run.
        disabled={repoIds.length === 0 || gate.disabledOnServer || gate.readOnly}
        title={
          gate.reason
            ? gate.reason
            : repoIds.length === 0
              ? "No fixable repos"
              : `${label} across ${repoIds.length} repo(s) · ${operationLabel(operation)}`
        }
      >
        {label}
      </button>

      {pos != null &&
        createPortal(
          <>
            <div className="fix-scrim" onClick={() => setPos(null)} />
            <div className="fix-pop campaign-pop" role="dialog" style={pos}>
              <div className="settings-label">
                {operationLabel(operation)} · {repoIds.length} repo{repoIds.length === 1 ? "" : "s"}
              </div>

              {!campaign && (
                <>
                  <p className="settings-hint">
                    Preview computes the per-repo diffs as a dry run — nothing is written to GitHub
                    until you confirm.
                  </p>
                  <button
                    className="btn sm"
                    disabled={create.isPending || repoIds.length === 0}
                    onClick={() => create.mutate(inputsKey)}
                  >
                    {create.isPending
                      ? "Starting the preview…"
                      : fresh && create.isError
                        ? "Retry preview"
                        : "Preview changes"}
                  </button>
                </>
              )}
              {fresh && create.isError && (
                <div className="toast err">
                  <IconX /> {(create.error as Error).message}
                </div>
              )}

              {campaign && t && (
                <>
                  {t.active ? (
                    <CampaignProgress
                      campaign={campaign}
                      stale={latest.isError}
                      hint="It keeps going if you close this. Follow it on the Campaigns tab."
                    />
                  ) : (
                    t.opened + t.prFailed === 0 && (
                      <p className="settings-hint">
                        {t.ready} of {plural(campaign.targets.length, "repo")} have changes to apply
                        {t.previewFailed > 0 && `, ${t.previewFailed} couldn't be previewed`}.
                      </p>
                    )
                  )}
                  <ul className="campaign-targets">
                    {campaign.targets.map((t) => {
                      const repo = byId.get(t.repo_id);
                      const nm = repo ? `${repo.owner}/${repo.name}` : `#${t.repo_id}`;
                      return (
                        <li key={t.id}>
                          <span className="mono ct-name">{nm}</span>
                          {t.pr_url ? (
                            <ExternalLink href={t.pr_url}>
                              PR #{t.pr_number} <IconExternal />
                            </ExternalLink>
                          ) : t.status !== "dry-run-ok" ? (
                            <span className="subtle mono">
                              {targetStatusLabel(t.status)}
                            </span>
                          ) : t.has_diff ? (
                            <span className="ct-ok mono">ready</span>
                          ) : (
                            <span className="subtle mono">no change</span>
                          )}
                          {t.error && <span className="ct-err">{t.error}</span>}
                        </li>
                      );
                    })}
                  </ul>

                  {t.ready > 0 && !t.active && (
                    <button
                      className="btn sm primary"
                      disabled={apply.isPending || !gate.ok}
                      title={gate.reason ?? undefined}
                      onClick={() => apply.mutate(campaign.id)}
                    >
                      <IconArrowRight /> Open {plural(t.ready, "PR")}
                    </button>
                  )}
                  {!t.active && t.opened + t.prFailed > 0 && (
                    <div className={`toast ${t.prFailed ? "err" : "ok"}`}>
                      {t.prFailed ? <IconX /> : <IconCheck />} {plural(t.opened, "PR")} opened
                      {t.prFailed > 0 && `, ${t.prFailed} failed`}
                    </div>
                  )}
                  {failed > 0 && !t.active && (
                    <button
                      className="btn sm"
                      disabled={retry.isPending || !gate.ok}
                      title={gate.reason ?? undefined}
                      onClick={() => retry.mutate(campaign.id)}
                    >
                      Retry {failed} failed
                    </button>
                  )}
                  {refusal && (
                    <div className="toast err">
                      <IconX /> {refusal}
                    </div>
                  )}
                </>
              )}
            </div>
          </>,
          document.body,
        )}
    </>
  );
}
