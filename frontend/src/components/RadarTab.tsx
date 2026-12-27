import { useMutation, useQuery } from "@tanstack/react-query";
import { api, isUnconfigured } from "../api";
import { useWriteGate } from "../hooks/useWriteGate";
import { CampaignButton } from "./CampaignButton";
import { EmptyState, ErrorBanner, ExternalLink, IconLayers, TableSkeleton } from "./ui";
import type { RadarEntry, RuntimeImpact } from "../types";

const STATUS_CLASS: Record<string, string> = {
  overdue: "critical",
  urgent: "high",
  upcoming: "low",
  "no-date": "info",
};

/** Build the W3 op params from a radar entry's target/replacement. */
function paramsFor(e: RadarEntry): Record<string, unknown> | null {
  if (e.fix_operation === "swap-runs-on") return { from: e.target, to: e.replacement };
  if (e.fix_operation === "bump-action-version") {
    return { action: e.target.split("@")[0], to: e.replacement.split("@")[1] ?? e.replacement };
  }
  return null;
}

function countdown(days: number | null): string {
  if (days == null) return "—";
  if (days < 0) return `${Math.abs(days)}d overdue`;
  if (days === 0) return "today";
  return `${days}d left`;
}

/**
 * N4 — the transitive half of the radar.
 *
 * The table above reads what your *workflows* declare. It cannot see the thing that actually
 * breaks a job when GitHub retires a Node runtime: the `runs.using` inside each consumed action's
 * own `action.yml`. A fully SHA-pinned workflow on a current runner still dies the day Node 20 goes
 * if the action it pins is a node20 action. This reads those actions (and one level into composite
 * actions, which is the case nobody can see from their own repo).
 *
 * On demand, because unlike the rest of the radar it costs one GitHub read per distinct action.
 */
function ActionRuntimes() {
  const scan = useMutation({ mutationFn: () => api.actionRuntimes() });
  // Operator-only on the server: each inspected action spends the shared GitHub rate budget.
  const gate = useWriteGate("operate");
  const report = scan.data;
  const entries = report?.entries ?? [];
  const truncated = report ? report.actions_total > report.actions_scanned : false;

  return (
    <div className="card require-check" style={{ marginTop: 22 }}>
      <div className="rule-name">Action runtimes (transitive)</div>
      <div className="rule-impact" style={{ marginBottom: 12 }}>
        Reads the <span className="mono">runs.using</span> declared inside every action your fleet
        consumes — including actions reached only through a composite action, which your workflow
        never names. This is the deprecation you cannot see from your own YAML.
      </div>

      <button
        className="btn primary"
        onClick={() => scan.mutate()}
        disabled={!gate.ok || scan.isPending}
        title={gate.reason ?? undefined}
      >
        {scan.isPending ? "Reading action metadata…" : "Scan consumed actions"}
      </button>

      {isUnconfigured(scan.error) ? (
        <p className="settings-hint">
          Needs a GitHub App — each consumed action's <span className="mono">action.yml</span> is read
          from GitHub, so this scan is unavailable in offline and seeded modes.
        </p>
      ) : (
        scan.isError && <ErrorBanner error={scan.error} />
      )}

      {report && (
        <>
          <div className="rule-impact" style={{ margin: "12px 0 6px" }}>
            Inspected <strong>{report.actions_scanned}</strong> of {report.actions_total} distinct
            action{report.actions_total === 1 ? "" : "s"} across {report.workflows_scanned} workflows
            {report.unresolved > 0 && <> · {report.unresolved} unreadable</>}
            {truncated && <> · capped, re-run with a higher limit for the rest</>}.
          </div>

          {entries.length === 0 ? (
            <p className="settings-hint">
              No consumed action declares a deprecated runtime. {report.unresolved > 0 && (
                <>
                  ({report.unresolved} action{report.unresolved === 1 ? "" : "s"} couldn't be read —
                  private or renamed — so they're unknown, not cleared.)
                </>
              )}
            </p>
          ) : (
            <ul className="rc-results bp-rows">
              {entries.map((e: RuntimeImpact) => (
                <li key={`${e.action}@${e.ref}|${e.transitive_via ?? ""}`}>
                  <span className="mono ct-name">{e.action}</span>
                  <span className="bp-detail">
                    <span className="mono">{e.using}</span> → {e.replacement}
                    {e.transitive_via && <> · via {e.transitive_via}</>} ·{" "}
                    <ExternalLink href={e.reference}>changelog</ExternalLink>
                  </span>
                  <span className="muted" style={{ fontSize: 11 }}>
                    {e.workflows} wf · {e.repos} repo{e.repos === 1 ? "" : "s"}
                  </span>
                  <span className={`sev ${e.status === "removed" ? "critical" : "high"}`}>
                    {e.status === "removed" ? "removed" : countdown(e.days_until)}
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

export function RadarTab() {
  const { data, isLoading, isError, error } = useQuery({
    queryKey: ["radar"],
    queryFn: api.radar,
  });
  const entries = data?.entries ?? [];

  return (
    <section>
      <div className="content-head">
        <div>
          <h2>Deprecation radar</h2>
          <div className="sub">
            Dated GitHub deprecations joined against your fleet — deadline-sorted, with one-click
            migrations.
          </div>
        </div>
        {data && (
          <span className="subtle mono" style={{ fontSize: 11 }}>
            {data.workflows_scanned} workflows scanned
          </span>
        )}
      </div>

      {isError ? (
        <ErrorBanner error={error} />
      ) : isLoading ? (
        <TableSkeleton />
      ) : entries.length === 0 ? (
        <EmptyState icon={<IconLayers size={34} />} title="Nothing deprecated in range">
          No workflow in the fleet hits a known runner-image or action-version deprecation.
        </EmptyState>
      ) : (
        <div className="table-wrap">
          <table>
            <thead>
              <tr>
                <th>Deadline</th>
                <th>Deprecation</th>
                <th>Replacement</th>
                <th>Impact</th>
                <th aria-label="fix" />
              </tr>
            </thead>
            <tbody>
              {entries.map((e: RadarEntry) => (
                <tr className="row" key={e.id}>
                  <td>
                    <span className={`sev ${STATUS_CLASS[e.status] ?? "info"}`}>
                      {countdown(e.days_until)}
                    </span>
                    <div className="subtle mono" style={{ fontSize: 10, marginTop: 3 }}>
                      {e.deadline ?? "no date"}
                    </div>
                  </td>
                  <td>
                    <span className="mono" style={{ color: "var(--fg)" }}>
                      {e.target}
                    </span>
                    <div className="subtle" style={{ fontSize: 11 }}>
                      <ExternalLink href={e.reference}>changelog</ExternalLink>
                    </div>
                  </td>
                  <td className="mono muted">{e.replacement}</td>
                  <td className="muted">
                    {e.workflows} workflow{e.workflows === 1 ? "" : "s"} · {e.repos} repo
                    {e.repos === 1 ? "" : "s"}
                  </td>
                  <td className="actions">
                    {e.fix_operation ? (
                      <CampaignButton
                        name={`Migrate ${e.target} → ${e.replacement}`}
                        operation={e.fix_operation}
                        repoIds={e.fixable_repo_ids}
                        params={paramsFor(e)}
                        label="Fix"
                      />
                    ) : (
                      <span className="subtle" style={{ fontSize: 12 }}>
                        manual
                      </span>
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      <ActionRuntimes />
    </section>
  );
}
