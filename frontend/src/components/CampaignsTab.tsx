import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "../api";
import { useCampaign, useCampaignAction, useTargetDiff } from "../hooks/useCampaign";
import { useRepos } from "../hooks/useRepos";
import { useWriteGate } from "../hooks/useWriteGate";
import { relativeTime } from "../lib/format";
import { isRunning, plural, tally } from "../lib/campaign";
import { campaignStatusLabel, operationLabel, targetStatusLabel } from "../lib/labels";
import { CampaignProgress } from "./CampaignProgress";
import {
  DiffBlock,
  EmptyState,
  ErrorBanner,
  ExternalLink,
  IconArrowRight,
  IconDownload,
  IconExternal,
  IconLayers,
  IconRefresh,
  IconX,
  TableSkeleton,
} from "./ui";
import type { Campaign, CampaignTarget } from "../types";

/** Map a campaign/target status onto an existing badge palette class. */
function statusClass(status: string): string {
  if (["applied", "dry-run-ok", "pr-opened", "pr-merged"].includes(status)) return "ok";
  if (status === "failed" || status === "conflict") return "fail";
  if (["queued", "stopped", "pr-closed"].includes(status)) return "neutral";
  return "running";
}

function TargetRow({
  campaignId,
  target,
  repoName,
}: {
  campaignId: number;
  target: CampaignTarget;
  repoName: string;
}) {
  const [open, setOpen] = useState(false);
  const hasDiff = target.has_diff;
  const diff = useTargetDiff(campaignId, target.id, open && hasDiff);
  return (
    <div className="campaign-target">
      <button
        className="ct-head"
        onClick={() => hasDiff && setOpen((o) => !o)}
        style={{ cursor: hasDiff ? "pointer" : "default" }}
        aria-expanded={hasDiff ? open : undefined}
      >
        <span className="mono ct-repo">{repoName}</span>
        <span className="ct-right">
          {target.pr_url ? (
            <ExternalLink href={target.pr_url}>
              PR #{target.pr_number} <IconExternal />
            </ExternalLink>
          ) : target.error ? (
            <span className="ct-err mono" title={target.error}>
              {target.error.slice(0, 60)}
            </span>
          ) : hasDiff ? (
            <span className="ct-ok mono">{open ? "hide diff" : "view diff"}</span>
          ) : target.status === "dry-run-ok" ? (
            <span className="subtle mono">no change</span>
          ) : null}
          <span className={`badge ${statusClass(target.status)}`}>
            {targetStatusLabel(target.status)}
          </span>
        </span>
      </button>
      {open && hasDiff && diff.data && <DiffBlock text={diff.data} />}
      {open && hasDiff && diff.isPending && <p className="settings-hint ct-note">Loading the diff…</p>}
      {open && hasDiff && diff.isError && <ErrorBanner error={diff.error} />}
    </div>
  );
}

/** Verified-closed panel: did the merged PRs actually resolve the findings the campaign targeted?
 * Re-verify re-audits the target repos so the count reflects the current fleet state. */
function VerifiedClosed({
  v,
  onVerify,
  verifying,
  blockedReason,
  error,
}: {
  v: NonNullable<Campaign["verification"]>;
  onVerify: () => void;
  verifying: boolean;
  /** Why Re-verify can't run (no / read-only token), or null when it can. */
  blockedReason: string | null;
  error: string | null;
}) {
  const pct = v.targeted > 0 ? Math.round((v.resolved / v.targeted) * 100) : 0;
  const done = v.targeted > 0 && v.resolved === v.targeted;
  return (
    <div className={`card verified-panel${done ? " done" : ""}`}>
      <div className="verified-head">
        <div>
          <div className="verified-title">
            Verified closed{" "}
            <span className="verified-count mono">
              {v.resolved}/{v.targeted}
            </span>
          </div>
          <div className="verified-sub">
            findings this campaign targeted that a re-audit confirms are now resolved
          </div>
        </div>
        <button
          className="btn sm"
          onClick={onVerify}
          disabled={verifying || blockedReason != null}
          title={blockedReason ?? "Re-audit the target repos and refresh the count"}
        >
          <IconRefresh size={13} /> {verifying ? "Re-auditing…" : "Re-verify"}
        </button>
      </div>
      <div className="verified-bar">
        <span style={{ width: `${pct}%` }} className={done ? "done" : ""} />
      </div>
      {error && (
        <div className="toast err" style={{ marginTop: 8 }}>
          <IconX /> {error}
        </div>
      )}
      {v.by_repo.length > 1 && (
        <div className="verified-repos">
          {v.by_repo
            .slice()
            .sort((a, b) => b.targeted - a.targeted)
            .map((r) => (
              <div className="verified-repo" key={r.repo_id}>
                <span className="mono muted">{r.repo ?? `#${r.repo_id}`}</span>
                <span className={`mono ${r.resolved === r.targeted ? "ct-ok" : "subtle"}`}>
                  {r.resolved}/{r.targeted}
                </span>
              </div>
            ))}
        </div>
      )}
    </div>
  );
}

function CampaignDetail({ id, onClose }: { id: number; onClose: () => void }) {
  const { byId } = useRepos();
  const qc = useQueryClient();
  // Two different gates: export/verify only need an operator-role token (they don't touch GitHub),
  // while Apply also needs the server's bulk-edits opt-in — so each is disabled with its real reason.
  const operate = useWriteGate("operate");
  const gate = useWriteGate();
  const { data, isLoading, isError, error } = useCampaign(id);
  const apply = useCampaignAction(() => api.applyCampaign(id));
  const retry = useCampaignAction(() => api.retryCampaign(id));
  const stop = useCampaignAction(() => api.stopCampaign(id));

  const verify = useMutation({
    mutationFn: () => api.verifyCampaign(id),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["campaign", id] });
      qc.invalidateQueries({ queryKey: ["campaigns"] });
      for (const k of ["findings", "scorecard"]) qc.invalidateQueries({ queryKey: [k] });
    },
  });

  const exportEvidence = useMutation({ mutationFn: () => api.exportCampaignEvidence(id) });

  const targets = data?.targets ?? [];
  const t = data && tally(data);
  const merged = targets.filter((x) => x.status === "pr-merged").length;
  const again = t ? t.previewFailed + t.prFailed + t.neverPreviewed : 0;
  // Previewing again writes nothing, so only a failed PR needs the bulk-edits opt-in.
  const retryGate = t?.prFailed ? gate : operate;
  const asking = apply.isPending || retry.isPending || stop.isPending;
  const failedAsk = [apply, retry, stop].find((action) => action.isError);

  return (
    <section className="drift-page">
      <div className="content-head">
        <div style={{ display: "flex", alignItems: "center", gap: 14, minWidth: 0 }}>
          <button className="btn sm" onClick={onClose} title="Back to campaigns">
            <IconArrowRight className="flip" /> Back
          </button>
          <div style={{ minWidth: 0 }}>
            <h2>{data?.name ?? "Campaign"}</h2>
            <div className="sub">
              {data
                ? `${operationLabel(data.operation)} · ${targets.length} target${targets.length === 1 ? "" : "s"}`
                : "loading…"}
            </div>
          </div>
        </div>
        {data && (
          <div style={{ display: "flex", alignItems: "center", gap: 12 }}>
            <button
              className="btn sm"
              disabled={!operate.ok || exportEvidence.isPending}
              onClick={() => exportEvidence.mutate()}
              title={
                operate.reason ?? "Download a compliance evidence bundle (HTML + JSON + SHA-256 manifest)"
              }
            >
              <IconDownload size={13} /> {exportEvidence.isPending ? "Preparing…" : "Export evidence"}
            </button>
            <span className="subtle mono" style={{ fontSize: 11 }}>
              {relativeTime(data.created_at)}
            </span>
            <span className={`badge ${statusClass(data.status)}`}>{campaignStatusLabel(data.status)}</span>
          </div>
        )}
      </div>
      {exportEvidence.isError && (
        <div className="toast err">
          <IconX /> {(exportEvidence.error as Error).message}
        </div>
      )}

      {isError && !data ? (
        <ErrorBanner error={error} />
      ) : isLoading || !data || !t ? (
        <TableSkeleton rows={6} />
      ) : (
        <>
          <div className="campaign-detail-bar">
            <span className="muted">
              {t.ready} ready · {plural(t.opened, "PR")} opened
              {merged > 0 && ` · ${merged} merged`}
            </span>
            <div className="campaign-actions">
              {t.waiting > 0 && (
                <button
                  className="btn sm"
                  disabled={!operate.ok || asking}
                  onClick={() => stop.mutate(undefined)}
                  title={operate.reason ?? "Skip the repos that are still waiting. PRs that are already open stay open."}
                >
                  Stop
                </button>
              )}
              {again > 0 && !t.active && (
                <button
                  className="btn sm"
                  disabled={!retryGate.ok || asking}
                  onClick={() => retry.mutate(undefined)}
                  title={retryGate.reason ?? "Try these repos again, from the step that failed"}
                >
                  <IconRefresh size={13} />{" "}
                  {t.neverPreviewed ? `Try ${plural(again, "repo")} again` : `Retry ${again} failed`}
                </button>
              )}
              {t.ready > 0 && t.previewing === 0 && (
                <button
                  className="btn sm primary"
                  disabled={!gate.ok || asking}
                  onClick={() => apply.mutate(undefined)}
                  title={gate.reason ?? undefined}
                >
                  <IconArrowRight /> Open {plural(t.ready, "PR")}
                </button>
              )}
            </div>
          </div>
          <CampaignProgress
            campaign={data}
            stale={isError}
            hint="You can close this page, it keeps going."
          />
          {failedAsk && (
            <div className="toast err" role="alert">
              <IconX /> {failedAsk.error?.message}
            </div>
          )}

          {data.verification && (
            <VerifiedClosed
              v={data.verification}
              onVerify={() => verify.mutate()}
              verifying={verify.isPending}
              blockedReason={operate.reason}
              error={verify.isError ? (verify.error as Error).message : null}
            />
          )}

          <div className="campaign-target-list">
            {targets.map((x) => {
              const repo = byId.get(x.repo_id);
              const nm = repo ? `${repo.owner}/${repo.name}` : `#${x.repo_id}`;
              return <TargetRow key={x.id} campaignId={id} target={x} repoName={nm} />;
            })}
          </div>
        </>
      )}
    </section>
  );
}

export function CampaignsTab() {
  const [selected, setSelected] = useState<number | null>(null);
  const { data, isLoading, isError, error } = useQuery({
    queryKey: ["campaigns"],
    queryFn: api.campaigns,
    refetchInterval: ({ state }) => (state.data?.some((c) => isRunning(c.status)) ? 5_000 : false),
  });

  if (selected != null) {
    return <CampaignDetail id={selected} onClose={() => setSelected(null)} />;
  }

  const campaigns = data ?? [];

  return (
    <section>
      <div className="content-head">
        <div>
          <h2>Campaigns</h2>
          <div className="sub">
            Fleet-wide edit waves — each computes per-repo dry-run diffs, then opens reviewed PRs on
            confirm. Launch one from the Policy simulator, Deprecation Radar, or a security finding.
          </div>
        </div>
        {data && (
          <span className="subtle mono" style={{ fontSize: 11 }}>
            {campaigns.length} campaign{campaigns.length === 1 ? "" : "s"}
          </span>
        )}
      </div>

      {isError && !data ? (
        <ErrorBanner error={error} />
      ) : isLoading ? (
        <TableSkeleton />
      ) : campaigns.length === 0 ? (
        <EmptyState icon={<IconLayers size={34} />} title="No campaigns yet">
          Create a fix campaign from the Policy, Radar, or Security tab — it will appear here with its
          per-repo diffs and PR status.
        </EmptyState>
      ) : (
        <div className="table-wrap">
          <table>
            <thead>
              <tr>
                <th>Campaign</th>
                <th>Operation</th>
                <th>Targets</th>
                <th>Verified closed</th>
                <th>Status</th>
                <th>Created</th>
              </tr>
            </thead>
            <tbody>
              {campaigns.map((c) => (
                <tr className="row clickable" key={c.id} onClick={() => setSelected(c.id)}>
                  <td>
                    <span style={{ color: "var(--fg)", fontWeight: 500 }}>{c.name}</span>
                  </td>
                  <td className="muted" title={c.operation}>{operationLabel(c.operation)}</td>
                  <td className="muted">
                    {c.targets} repo{c.targets === 1 ? "" : "s"}
                    {c.opened > 0 && <span className="ct-ok mono"> · {c.opened} PR</span>}
                    {c.errored > 0 && <span className="ct-err mono"> · {c.errored} err</span>}
                  </td>
                  <td>
                    {c.targeted_findings > 0 ? (
                      <span
                        className={`badge ${c.resolved_findings === c.targeted_findings ? "ok" : "neutral"}`}
                        title="Findings resolved / targeted (verified by re-audit)"
                      >
                        {c.resolved_findings}/{c.targeted_findings} closed
                      </span>
                    ) : (
                      <span className="subtle mono">—</span>
                    )}
                  </td>
                  <td>
                    <span className={`badge ${statusClass(c.status)}`}>{campaignStatusLabel(c.status)}</span>
                  </td>
                  <td className="muted">{relativeTime(c.created_at)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}
