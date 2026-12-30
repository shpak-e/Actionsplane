/** Human-friendly labels for the raw bulk-edit operation names (e.g. "set-permissions"). */
export const OPERATION_LABEL: Record<string, string> = {
  "pin-shas": "Pin actions to SHAs",
  "set-permissions": "Set least-privilege permissions",
  "swap-runs-on": "Update runner image",
  "bump-action-version": "Upgrade action version",
  "add-concurrency": "Add a concurrency group",
  "inject-step": "Add a step",
  "sync-template": "Sync to canonical template",
};

const CAMPAIGN_STATUS_LABEL: Record<string, string> = {
  pending: "Previewing",
  "dry-run-ok": "Ready",
  applying: "Opening PRs",
  applied: "Applied",
  stopped: "Stopped",
  failed: "Failed",
};

/** One repo of a campaign. The same word can mean something else for the campaign as a whole. */
const TARGET_STATUS_LABEL: Record<string, string> = {
  pending: "Waiting",
  previewing: "Previewing",
  "dry-run-ok": "Ready",
  queued: "Waiting",
  opening: "Opening PR",
  "pr-opened": "PR opened",
  "pr-merged": "PR merged",
  "pr-closed": "PR closed",
  failed: "Preview failed",
  conflict: "PR failed",
  stopped: "Stopped",
};

const spaced = (raw: string) => raw.replace(/-/g, " ");

export const campaignStatusLabel = (status: string) =>
  CAMPAIGN_STATUS_LABEL[status] ?? spaced(status);

export const targetStatusLabel = (status: string) => TARGET_STATUS_LABEL[status] ?? spaced(status);

export function operationLabel(op: string): string {
  return OPERATION_LABEL[op] ?? op.replace(/-/g, " ");
}

const FINDING_TYPE_LABEL: Record<string, string> = {
  unpinned_action: "Unpinned action",
  missing_permissions: "No permissions set",
  broad_permissions: "Broad permissions",
  deprecated_action: "Deprecated action",
  missing_concurrency: "No concurrency setting",
  unreadable_workflow: "Couldn't be checked",
};

export const findingTypeLabel = (type: string) =>
  FINDING_TYPE_LABEL[type] ?? type.replace(/_/g, " ");
