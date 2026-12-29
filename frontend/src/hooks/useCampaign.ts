import { useEffect, useRef } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "../api";
import { tally } from "../lib/campaign";
import type { Campaign } from "../types";

const POLL_MS = 2_000;

/** One campaign, kept up to date for as long as the worker is busy with it. */
export function useCampaign(id: number | null) {
  const qc = useQueryClient();
  const query = useQuery({
    queryKey: ["campaign", id],
    queryFn: () => api.campaign(id!),
    enabled: id != null,
    refetchInterval: ({ state }) => (state.data && tally(state.data).active ? POLL_MS : false),
  });

  // The list has its own copy of the status.
  const active = query.data ? tally(query.data).active : false;
  const wasActive = useRef(active);
  useEffect(() => {
    if (wasActive.current && !active) void qc.invalidateQueries({ queryKey: ["campaigns"] });
    wasActive.current = active;
  }, [active, qc]);

  return query;
}

/**
 * Asks the server to start or stop work on a campaign. It answers at once with the campaign as it is
 * now, which goes straight into `useCampaign`, so every view of it switches over together.
 */
export function useCampaignAction<Input>(ask: (input: Input) => Promise<Campaign>) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ask,
    onSuccess: async (campaign) => {
      const queryKey = ["campaign", campaign.id];
      // A poll sent before this request would put the old state back, and stop the polling.
      await qc.cancelQueries({ queryKey });
      qc.setQueryData(queryKey, campaign);
      void qc.invalidateQueries({ queryKey: ["campaigns"] });
    },
  });
}

/**
 * Why the last thing the person asked for was refused. Only the last one: an older refusal says
 * nothing about what is on the screen now.
 */
export function lastRefusal(
  ...actions: { submittedAt: number; isError: boolean; error: Error | null }[]
): string | null {
  const last = actions.reduce((a, b) => (b.submittedAt > a.submittedAt ? b : a));
  return last.isError ? (last.error?.message ?? null) : null;
}

/** A repo's diff, loaded when it's needed: a big campaign has too many to send with every poll. */
export function useTargetDiff(campaignId: number | null, targetId: number | null, wanted: boolean) {
  return useQuery({
    queryKey: ["campaign-diff", campaignId, targetId],
    queryFn: () => api.campaignTarget(campaignId!, targetId!),
    enabled: wanted && campaignId != null && targetId != null,
    staleTime: Infinity, // a preview's diff doesn't change
    select: (target) => target.diff_preview,
  });
}
