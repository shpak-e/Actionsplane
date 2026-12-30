import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "../api";
import { useWriteGate } from "../hooks/useWriteGate";
import { relativeTime } from "../lib/format";
import { findingTypeLabel } from "../lib/labels";
import { ConfirmDialog } from "./ConfirmDialog";
import { ErrorBanner, ExternalLink } from "./ui";
import type { Regression, RegressionCheck } from "../types";

const TITLE = "Pull requests that bring back a fixed problem";

/** What the check says right now, in one word. */
function state(check: RegressionCheck): { label: string; tone: string } {
  // A check that failed is due again too, but it may take a while.
  if (check.error) return { label: "Not checked", tone: "running" };
  if (check.updating) return { label: "Updating…", tone: "neutral" };
  if (check.conclusion === "failure") return { label: "Blocked", tone: "fail" };
  if (check.conclusion === "neutral") return { label: "Warning", tone: "running" };
  return { label: "Accepted", tone: "ok" };
}

/** Open pull requests the regression check found something in. Nothing at all when there are none. */
export function RegressionsPanel({ repoId }: { repoId: number | null }) {
  const qc = useQueryClient();
  const gate = useWriteGate("operate");
  const [accepting, setAccepting] = useState<{ check: RegressionCheck; row: Regression } | null>(null);
  const [reason, setReason] = useState("");
  const { data = [], error } = useQuery({
    queryKey: ["regressions"],
    queryFn: api.regressions,
    // The worker posts the new answer on GitHub within seconds of a change.
    refetchInterval: (q) => (q.state.data?.some((c) => c.updating && !c.error) ? 3_000 : 60_000),
  });

  const accept = useMutation({
    mutationFn: ({ check, row }: { check: RegressionCheck; row: Regression }) =>
      api.acceptRegression(check.id, { fingerprint: row.fingerprint, reason: reason.trim() }),
    onSuccess: async (saved) => {
      // A refresh that is already on its way would bring the old answer back.
      await qc.cancelQueries({ queryKey: ["regressions"] });
      qc.setQueryData<RegressionCheck[]>(["regressions"], (all) =>
        all?.map((c) => (c.id === saved.id ? saved : c)),
      );
      void qc.invalidateQueries({ queryKey: ["audit-log"] });
      setAccepting(null);
    },
  });

  const checks = repoId == null ? data : data.filter((c) => c.repo_id === repoId);
  if (checks.length === 0) return error ? <ErrorBanner error={error} /> : null;

  return (
    <section className="card regressions" aria-label={TITLE}>
      <h3>{TITLE}</h3>
      {error && <ErrorBanner error={error} />}
      {checks.map((check) => {
        const { label, tone } = state(check);
        const name = `${check.owner}/${check.name}#${check.pr_number}`;
        return (
          <div className="regression-pr" key={check.id}>
            <div className="regression-head">
              <span className={`badge ${tone}`}>{label}</span>
              {check.url ? (
                <ExternalLink href={check.url}>
                  {name} {check.title}
                </ExternalLink>
              ) : (
                <span>{name}</span>
              )}
            </div>
            {check.error && <p className="regression-error">{check.error}{/[.!?]$/.test(check.error) ? "" : "."} ActionsPlane keeps trying.</p>}
            <ul>
              {check.regressions.map((row) => (
                <li key={row.fingerprint}>
                  <div className="regression-what">
                    <span>{findingTypeLabel(row.finding_type)}</span>
                    {row.ref && <span className="mono">{row.ref}</span>}
                    <span className="mono subtle">{row.path}</span>
                    {row.accepted && (
                      <span className="subtle">
                        Accepted by {row.accepted.accepted_by} {relativeTime(row.accepted.accepted_at)}:{" "}
                        {row.accepted.reason}
                      </span>
                    )}
                  </div>
                  {!row.accepted && (
                    <button
                      className="btn sm"
                      disabled={!gate.ok}
                      title={gate.reason ?? "Let this one through, with a reason"}
                      onClick={() => {
                        accept.reset();
                        setReason("");
                        setAccepting({ check, row });
                      }}
                    >
                      Accept
                    </button>
                  )}
                </li>
              ))}
            </ul>
          </div>
        );
      })}

      {accepting && (
        <ConfirmDialog
          title="Accept this regression?"
          confirmLabel="Accept regression"
          busyLabel="Accepting…"
          busy={accept.isPending}
          confirmDisabled={!reason.trim()}
          error={accept.error}
          onConfirm={() => accept.mutate(accepting)}
          onCancel={() => setAccepting(null)}
        >
          <p>
            <span className="mono">{accepting.row.ref ?? accepting.row.path}</span> is let through,
            only in this pull request. Any other regression still counts.
          </p>
          <label className="field-label">
            Reason
            <textarea
              className="settings-input"
              rows={3}
              maxLength={1000}
              value={reason}
              onChange={(e) => setReason(e.target.value)}
            />
          </label>
          <p>Your name and the reason are saved in Activity. They aren't shown on GitHub.</p>
        </ConfirmDialog>
      )}
    </section>
  );
}
