import { useMutation, useQueryClient } from "@tanstack/react-query";
import { api } from "../api";
import { useWriteGate } from "../hooks/useWriteGate";
import { relativeTime } from "../lib/format";
import { IconRefresh } from "./ui";

/** Offline-mode control: re-pull all configured repos from GitHub, then refresh every view.
 * The Sync action is a write, so the button appears only once an operate token is set (NEW-3) and
 * is disabled (with the reason) for a read-only token; the live/synced status stays visible either way. */
export function SyncButton({ syncedAt }: { syncedAt: string | null }) {
  const gate = useWriteGate("operate");
  const qc = useQueryClient();
  const m = useMutation({
    mutationFn: () => api.offlineSync(),
    onSuccess: () => {
      for (const k of ["repos", "runs", "findings", "scorecard", "drift", "mode"]) {
        qc.invalidateQueries({ queryKey: [k] });
      }
    },
  });

  return (
    <div style={{ display: "flex", alignItems: "center", gap: 10 }}>
      <span className="live">
        <span className="dot" />
        Offline
      </span>
      <span className="subtle" style={{ fontSize: 12 }}>
        {m.isError
          ? "sync failed"
          : syncedAt
            ? `synced ${relativeTime(syncedAt)}`
            : "not synced yet"}
      </span>
      {!gate.needsToken && (
        <button
          className="btn sm"
          onClick={() => m.mutate()}
          disabled={!gate.ok || m.isPending}
          title={gate.reason ?? "Re-fetch all offline repos from GitHub"}
        >
          <IconRefresh className={m.isPending ? "spin" : ""} />
          {m.isPending ? "Syncing…" : "Sync"}
        </button>
      )}
    </div>
  );
}
