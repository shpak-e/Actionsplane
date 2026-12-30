import { useState } from "react";
import { useInfiniteQuery, useQuery } from "@tanstack/react-query";
import { api } from "../api";
import { useRepos } from "../hooks/useRepos";
import { EmptyState, ErrorBanner, IconShield, ScoreRing, SeverityPill, TableSkeleton } from "./ui";
import { FindingFix } from "./FindingFix";
import { RegressionsPanel } from "./RegressionsPanel";
import type { Finding } from "../types";

const PAGE_SIZE = 100;

const SEVERITIES: [string, string][] = [
  ["", "All severities"],
  ["critical", "Critical"],
  ["high", "High"],
  ["medium", "Medium"],
  ["low", "Low"],
  ["info", "Info"],
];
const SEV_ORDER = ["critical", "high", "medium", "low", "info"];
const SEV_COLOR: Record<string, string> = {
  critical: "var(--sev-critical)",
  high: "var(--sev-high)",
  medium: "var(--sev-medium)",
  low: "var(--sev-low)",
  info: "var(--sev-info)",
};

export function SecurityTab({
  repoId,
  onSelectRepo,
}: {
  repoId: number | null;
  onSelectRepo?: (id: number) => void;
}) {
  const [severity, setSeverity] = useState("");
  const { byId } = useRepos();
  const { data: scorecard } = useQuery({ queryKey: ["scorecard"], queryFn: api.scorecard });
  const findingsQuery = useInfiniteQuery({
    queryKey: ["findings", repoId, severity],
    queryFn: ({ pageParam }) =>
      api.findings({
        repo_id: repoId ?? undefined,
        severity: severity || undefined,
        limit: PAGE_SIZE,
        offset: pageParam,
      }),
    initialPageParam: 0,
    getNextPageParam: (last, pages) => {
      const next = pages.length * PAGE_SIZE;
      return next < last.total ? next : undefined;
    },
  });
  const { data: findingPages, isLoading, isError, error } = findingsQuery;
  // An audit between two page loads shifts the offsets, so a row can appear on both pages.
  const findings = [
    ...new Map(findingPages?.pages.flatMap((p) => p.items).map((f) => [f.id, f])).values(),
  ];
  const matching = findingPages?.pages.at(-1)?.total ?? 0;
  // Hide the Reference column entirely when no finding carries one (it was all "—").
  const showRef = findings.some((f) => f.ref);
  // Repo column is only useful in the org-wide view (a single repo makes it redundant).
  const showRepo = repoId == null;

  const total = scorecard
    ? Object.values(scorecard.by_severity).reduce((a, b) => a + b, 0)
    : 0;

  return (
    <section>
      <div className="content-head">
        <div>
          <h2>Security posture</h2>
          <div className="sub">
            Supply-chain &amp; hygiene findings across {repoId ? "this repository" : "the org"}
          </div>
        </div>
        <label className="field">
          Severity
          <select className="input" value={severity} onChange={(e) => setSeverity(e.target.value)}>
            {SEVERITIES.map(([v, l]) => (
              <option key={v} value={v}>
                {l}
              </option>
            ))}
          </select>
        </label>
      </div>

      <RegressionsPanel repoId={repoId} />

      {scorecard && (
        <div className="card scorecard">
          <ScoreRing score={scorecard.score} />
          <div className="scorecard-stats">
            <div className="stat">
              <span className="stat-label">Open findings</span>
              <div className="stat-value">{scorecard.open_findings}</div>
            </div>
            <div className="stat">
              <span className="stat-label">High / Critical</span>
              <div
                className={`stat-value${
                  (scorecard.by_severity.high ?? 0) + (scorecard.by_severity.critical ?? 0) > 0
                    ? " fail"
                    : ""
                }`}
              >
                {(scorecard.by_severity.high ?? 0) + (scorecard.by_severity.critical ?? 0)}
              </div>
            </div>
            <div className="stat">
              <span className="stat-label">Repositories</span>
              <div className="stat-value">{scorecard.repos}</div>
            </div>

            {total > 0 && (
              <>
                <div
                  className="sevbar"
                  role="img"
                  aria-label={
                    "Severity mix: " +
                    SEV_ORDER.filter((s) => (scorecard.by_severity[s] ?? 0) > 0)
                      .map((s) => `${scorecard.by_severity[s]} ${s}`)
                      .join(", ")
                  }
                >
                  {SEV_ORDER.map((s) => {
                    const n = scorecard.by_severity[s] ?? 0;
                    return n > 0 ? (
                      <span
                        key={s}
                        style={{ width: `${(n / total) * 100}%`, background: SEV_COLOR[s] }}
                        title={`${s}: ${n}`}
                      />
                    ) : null;
                  })}
                </div>
                <div className="sevbar-legend">
                  {SEV_ORDER.filter((s) => (scorecard.by_severity[s] ?? 0) > 0).map((s) => (
                    <span key={s}>
                      <span className="dot" style={{ background: SEV_COLOR[s] }} />
                      {s} · {scorecard.by_severity[s]}
                    </span>
                  ))}
                </div>
              </>
            )}
          </div>
        </div>
      )}

      {isError && findings.length === 0 ? (
        <ErrorBanner error={error} />
      ) : isLoading ? (
        <TableSkeleton />
      ) : findings.length === 0 ? (
        <EmptyState icon={<IconShield size={34} />} title="No open findings">
          Clean — or no audit has run yet. ActionsPlane audits watched repositories automatically
          on a schedule and after every push.
        </EmptyState>
      ) : (
        <div className="table-wrap">
          <table>
            <thead>
              <tr>
                <th>Severity</th>
                {showRepo && <th>Repository</th>}
                <th>Path</th>
                {showRef && <th>Reference</th>}
                <th>Finding</th>
                <th>Fix</th>
              </tr>
            </thead>
            <tbody>
              {findings.map((f: Finding) => {
                const repo = byId.get(f.repo_id);
                const repoName = repo ? `${repo.owner}/${repo.name}` : `#${f.repo_id}`;
                return (
                  <tr className="row" key={f.id}>
                    <td>
                      <SeverityPill severity={f.severity} />
                    </td>
                    {showRepo && (
                      <td className="muted">
                        {onSelectRepo ? (
                          <button
                            className="link-cell"
                            onClick={() => onSelectRepo(f.repo_id)}
                            title="Filter to this repository"
                          >
                            {repoName}
                          </button>
                        ) : (
                          repoName
                        )}
                      </td>
                    )}
                    <td className="mono">{f.path ?? "—"}</td>
                    {showRef && <td className="mono">{f.ref ?? "—"}</td>}
                    <td>
                      {f.message}
                      <div className="subtle" style={{ fontSize: 11 }}>
                        {f.finding_type.replace(/_/g, " ")}
                      </div>
                    </td>
                    <td className="actions">
                      <FindingFix finding={f} />
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
          <div className="table-more">
            <span className="muted">
              Showing {findings.length} of {matching} findings
            </span>
            {findingsQuery.hasNextPage && (
              <button
                className="btn"
                onClick={() => findingsQuery.fetchNextPage()}
                disabled={findingsQuery.isFetchingNextPage}
              >
                {findingsQuery.isFetchingNextPage ? "Loading…" : "Load more"}
              </button>
            )}
            {isError && <ErrorBanner error={error} />}
          </div>
        </div>
      )}
    </section>
  );
}
