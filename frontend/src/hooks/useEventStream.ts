import { useCallback, useEffect, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { api, ApiError } from "../api";
import { useOperateToken } from "../lib/auth";
import type { LiveEnvelope } from "../types";

const STREAM_URL = "/api/v1/events/stream";
const BACKOFF_BASE_MS = 1_000;
const BACKOFF_MAX_MS = 30_000;

/**
 * Subscribe to the backend SSE stream and invalidate the relevant React Query caches when a
 * live run/job update arrives — sub-second dashboard refresh without polling (plan §5.1).
 *
 * Auth: EventSource can't send `Authorization`, so before *every* connection attempt we mint a
 * single-use, ~60s ticket via `POST /events/ticket` (normal bearer auth) and pass it as
 * `?ticket=`. In open mode the ticket is null and we connect bare. Because a ticket is spent on
 * first use, the browser's built-in auto-retry would replay a dead ticket and 401 forever — so on
 * any `onerror` we close the source ourselves and reconnect with a fresh ticket, on capped
 * exponential backoff with jitter (1s → 30s), reset once a connection opens. The stream itself
 * 401s on a bad/spent ticket and 503s when the server's subscriber cap is full; both just look
 * like an error here and back off.
 *
 * If minting the ticket is refused (401/403 — no/bad token), retrying can't help: we stay
 * disconnected until the token changes (the effect is keyed on it) or the user hits `reconnect()`.
 * Otherwise we also skip the backoff wait when the tab becomes visible again or the browser
 * reports it's back online — the moments a stale stream is most likely and a user is watching.
 */
export function useEventStream(): { connected: boolean; reconnect: () => void } {
  const queryClient = useQueryClient();
  const token = useOperateToken();
  const [connected, setConnected] = useState(false);
  const [nonce, setNonce] = useState(0);
  const connectedRef = useRef(false);

  // A fresh effect run = a clean slate (backoff reset, auth-stop lifted).
  const reconnect = useCallback(() => setNonce((n) => n + 1), []);

  useEffect(() => {
    let disposed = false;
    let source: EventSource | null = null;
    let retryTimer: ReturnType<typeof setTimeout> | null = null;
    let attempt = 0;
    let connecting = false; // a ticket request is in flight
    let authStopped = false; // the ticket was refused — wait for a token change / manual reconnect

    const setLive = (live: boolean) => {
      connectedRef.current = live;
      setConnected(live);
    };

    // Coalesce a burst of live ticks into at most one invalidation pass per window, scoped to the
    // repos/runs actually touched — a webhook storm on one repo shouldn't refetch every dashboard
    // query (the old code invalidated ["runs"]/["jobs"] wholesale on every single tick). Only
    // *active* queries refetch; passive ones are just marked stale.
    const FLUSH_MS = 2000;
    let flushTimer: ReturnType<typeof setTimeout> | null = null;
    const touchedRepos = new Set<number>();
    const touchedRuns = new Set<number>();
    let runsUnscoped = false; // a run tick with no repo_id → refresh the "all repos" view to be safe
    let jobsUnscoped = false;

    const flush = () => {
      flushTimer = null;
      if (touchedRepos.size || runsUnscoped) {
        queryClient.invalidateQueries({
          queryKey: ["runs"],
          refetchType: "active",
          predicate: (q) => {
            const repoId = q.queryKey[1] as number | null;
            return repoId == null || touchedRepos.has(repoId); // "all repos" grid always cares
          },
        });
      }
      if (touchedRuns.size || jobsUnscoped) {
        queryClient.invalidateQueries({
          queryKey: ["jobs"],
          refetchType: "active",
          predicate: (q) => jobsUnscoped || touchedRuns.has(q.queryKey[1] as number),
        });
      }
      touchedRepos.clear();
      touchedRuns.clear();
      runsUnscoped = false;
      jobsUnscoped = false;
    };

    const onUpdate = (e: Event) => {
      try {
        const env = JSON.parse((e as MessageEvent).data) as LiveEnvelope;
        if (env.kind === "run") {
          if (typeof env.data.repo_id === "number") touchedRepos.add(env.data.repo_id);
          else runsUnscoped = true;
        } else if (env.kind === "job") {
          if (typeof env.data.run_id === "number") touchedRuns.add(env.data.run_id);
          else jobsUnscoped = true;
        }
      } catch {
        return; // ignore malformed ticks; the REST read model is the source of truth
      }
      if (flushTimer == null) flushTimer = setTimeout(flush, FLUSH_MS);
    };

    const clearRetry = () => {
      if (retryTimer != null) clearTimeout(retryTimer);
      retryTimer = null;
    };

    const scheduleRetry = () => {
      if (disposed || authStopped || retryTimer != null) return;
      const ceiling = Math.min(BACKOFF_MAX_MS, BACKOFF_BASE_MS * 2 ** attempt);
      attempt += 1;
      // Equal jitter: wait between half and all of the ceiling, so a server restart doesn't get
      // every open tab reconnecting in lockstep.
      const delay = ceiling / 2 + Math.random() * (ceiling / 2);
      retryTimer = setTimeout(() => {
        retryTimer = null;
        void connect();
      }, delay);
    };

    const connect = async () => {
      if (disposed || connecting || authStopped) return;
      clearRetry();
      source?.close();
      source = null;
      connecting = true;

      let ticket: string | null;
      try {
        ({ ticket } = await api.eventTicket());
      } catch (err) {
        connecting = false;
        if (disposed) return;
        setLive(false);
        if (err instanceof ApiError && (err.status === 401 || err.status === 403)) {
          authStopped = true; // a retry would be refused the same way
          return;
        }
        scheduleRetry(); // network blip / server down — back off and try again
        return;
      }
      connecting = false;
      if (disposed) return; // unmounted (or token changed) while minting — the ticket just expires

      const es = new EventSource(ticket ? `${STREAM_URL}?ticket=${encodeURIComponent(ticket)}` : STREAM_URL);
      source = es;
      es.onopen = () => {
        attempt = 0;
        setLive(true);
      };
      es.onerror = () => {
        // Close it ourselves: the browser's own retry would reuse this (now spent) ticket.
        es.close();
        if (source === es) source = null;
        setLive(false);
        scheduleRetry();
      };
      es.addEventListener("update", onUpdate);
    };

    // Skip the backoff wait when the tab is refocused or the network returns and the stream is
    // down. Not after an auth refusal — only a token change or the manual button lifts that.
    const revive = () => {
      if (connectedRef.current || authStopped || connecting) return;
      if (source?.readyState === EventSource.CONNECTING) return; // already mid-handshake
      if (document.visibilityState === "visible" || navigator.onLine) void connect();
    };
    const onVisible = () => {
      if (document.visibilityState === "visible") revive();
    };
    document.addEventListener("visibilitychange", onVisible);
    window.addEventListener("online", revive);
    window.addEventListener("focus", revive);

    setLive(false);
    void connect();

    return () => {
      disposed = true;
      clearRetry();
      if (flushTimer != null) clearTimeout(flushTimer);
      document.removeEventListener("visibilitychange", onVisible);
      window.removeEventListener("online", revive);
      window.removeEventListener("focus", revive);
      source?.close();
      source = null;
    };
    // `token` is a dependency on purpose: a new identity needs a new ticket (and a clean backoff).
  }, [queryClient, nonce, token]);

  return { connected, reconnect };
}
