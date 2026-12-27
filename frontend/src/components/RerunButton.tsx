import { useMutation, useQueryClient } from "@tanstack/react-query";
import { api } from "../api";
import { useWriteGate } from "../hooks/useWriteGate";
import { IconCheck, IconRefresh } from "./ui";

/**
 * Re-run a workflow on GitHub via the backend. Compact icon by default; `withLabel` renders the
 * full button used in the run drawer. Errors (e.g. App not configured, missing actions:write
 * scope) surface in the tooltip and turn the control red.
 *
 * Hidden entirely until an operate token is set (via the header key menu): without one the write
 * would fail closed 401/403, so a dead button is worse than none (review 4, NEW-3). A token that
 * authenticates but can't write (viewer role) gets a disabled button that says why instead.
 */
export function RerunButton({ runId, withLabel = false }: { runId: number; withLabel?: boolean }) {
  const gate = useWriteGate("operate");
  const qc = useQueryClient();
  const m = useMutation({
    mutationFn: () => api.rerun(runId),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["runs"] }),
  });

  if (gate.needsToken) return null;

  const title = gate.reason
    ? gate.reason
    : m.isError
      ? `Re-run failed: ${(m.error as Error).message}`
      : "Re-run this workflow on GitHub (needs the App + actions:write)";
  const label = m.isPending ? "Re-running…" : m.isSuccess ? "Requested" : "Re-run";

  return (
    <button
      className={`${withLabel ? "btn sm" : "icon-btn"}${m.isError ? " fail" : ""}`}
      style={m.isError ? { color: "var(--fail)", borderColor: "var(--fail-border)" } : undefined}
      onClick={(e) => {
        e.stopPropagation();
        m.mutate();
      }}
      disabled={!gate.ok || m.isPending}
      title={title}
      aria-label="Re-run workflow"
    >
      {m.isSuccess ? <IconCheck /> : <IconRefresh className={m.isPending ? "spin" : ""} />}
      {withLabel && label}
    </button>
  );
}
