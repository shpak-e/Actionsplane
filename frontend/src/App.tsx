import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { api, isUnauthorized } from "./api";
import { NavRail, type RailTab } from "./components/NavRail";
import { RepoTree, type WorkflowSel } from "./components/RepoTree";
import { DashboardTab } from "./components/DashboardTab";
import { RunGrid } from "./components/RunGrid";
import { RunDetail } from "./components/RunDetail";
import { SecurityTab } from "./components/SecurityTab";
import { DriftTab } from "./components/DriftTab";
import { PipelinesTab } from "./components/PipelinesTab";
import { CostTab } from "./components/CostTab";
import { PolicyTab } from "./components/PolicyTab";
import { RadarTab } from "./components/RadarTab";
import { AdvisoriesTab } from "./components/AdvisoriesTab";
import { CampaignsTab } from "./components/CampaignsTab";
import { ActivityTab } from "./components/ActivityTab";
import { SettingsTab, type SettingsSection } from "./components/SettingsTab";
import { ConnectScreen } from "./components/ConnectScreen";
import { DocsTab } from "./components/DocsTab";
import { SyncButton } from "./components/SyncButton";
import { SettingsMenu } from "./components/SettingsMenu";
import {
  BrandActivity,
  BrandAdvisory,
  BrandCampaigns,
  BrandCost,
  BrandDrift,
  BrandPipelines,
  BrandPolicy,
  BrandRadar,
  BrandDocs,
  BrandRuns,
  BrandSecurity,
  BrandSettings,
  IconKey,
  IconRefresh,
  IconRepo,
  IconX,
} from "./components/ui";
import { useEventStream } from "./hooks/useEventStream";
import { useIdentity } from "./hooks/useIdentity";
import { useMode } from "./hooks/useMode";
import { useRepos } from "./hooks/useRepos";
import { useTheme } from "./hooks/useTheme";
import { promptForToken, useHasOperateToken } from "./lib/auth";
import type { Mode, Run } from "./types";

/**
 * Where this install's data comes from (UI-3). Without it, a demo/seeded database is
 * indistinguishable from a live fleet — the screens look identical, so an operator can read
 * seeded findings as their own. Also states whether writes are enabled at all, since that is
 * the other thing that silently changes what every Fix button will do.
 */
const MODE_BADGE: Record<string, { label: string; className: string; hint: string }> = {
  app: {
    label: "App",
    className: "mode-badge github-app",
    hint: "Live fleet — a GitHub App is installed; runs arrive by webhook.",
  },
  offline: {
    label: "Offline",
    className: "mode-badge offline",
    hint: "No GitHub App — a fixed repo list is pulled read-only when you press Sync.",
  },
  seeded: {
    label: "Seeded",
    className: "mode-badge seeded",
    hint: "Demo data. No GitHub App and no offline repo list are configured, so nothing here reflects a real fleet.",
  },
};

function ModeBadge({ mode }: { mode: Mode }) {
  const info = MODE_BADGE[mode.mode];
  if (!info) return null;
  const writes = mode.bulk_edits_enabled ? "Writes enabled." : "Writes disabled on this server.";
  return (
    <span className={info.className} title={`${info.hint} ${writes}`}>
      {info.label}
      {!mode.bulk_edits_enabled && <span className="mode-badge-ro">read-only</span>}
    </span>
  );
}

type Tab =
  | "home"
  | "runs"
  | "security"
  | "policy"
  | "radar"
  | "advisories"
  | "drift"
  | "pipelines"
  | "cost"
  | "campaigns"
  | "activity"
  | "settings"
  | "docs";

export default function App() {
  const [repoId, setRepoId] = useState<number | null>(null);
  const [workflow, setWorkflow] = useState<WorkflowSel>(null);
  const [tab, setTab] = useState<Tab>("home");
  const [settingsSection, setSettingsSection] = useState<SettingsSection>("notifications");
  const [selectedRun, setSelectedRun] = useState<Run | null>(null);
  const [firstRunDismissed, setFirstRunDismissed] = useState(false);
  const { connected, reconnect } = useEventStream();
  const { data: mode } = useMode();
  const { theme, toggle } = useTheme();
  const hasToken = useHasOperateToken();
  const { error: identityError } = useIdentity();
  const { repos, byId, isSuccess: reposLoaded } = useRepos();

  // Cached (shared with the tabs) — drive the attention badges on the rail.
  const { data: scorecard } = useQuery({ queryKey: ["scorecard"], queryFn: api.scorecard });
  const { data: driftBindings } = useQuery({ queryKey: ["drift", null], queryFn: () => api.drift() });
  const { data: radar } = useQuery({ queryKey: ["radar"], queryFn: api.radar });
  const { data: advisories } = useQuery({ queryKey: ["advisories"], queryFn: api.advisories });

  const driftCount = (driftBindings ?? []).filter(
    (b) => b.drift_severity && !["identical", "minor"].includes(b.drift_severity),
  ).length;
  const radarCount = (radar?.entries ?? []).filter(
    (e) => e.status === "overdue" || e.status === "urgent",
  ).length;
  const advisoryCount = (advisories?.entries ?? []).filter(
    (e) => e.severity === "critical" || e.severity === "high",
  ).length;

  const tabs: RailTab<Tab>[] = [
    {
      id: "runs",
      label: "Runs",
      icon: <BrandRuns size={22} />,
      group: "Observe",
      hint: "Live workflow-run history across the fleet",
    },
    {
      id: "pipelines",
      label: "Pipelines",
      icon: <BrandPipelines size={22} />,
      group: "Observe",
      hint: "How workflows trigger and call each other across repos",
    },
    {
      id: "cost",
      label: "Cost",
      icon: <BrandCost size={22} />,
      group: "Observe",
      hint: "Longest-running & most-expensive workflows (Actions minutes)",
    },
    {
      id: "security",
      label: "Security",
      icon: <BrandSecurity size={22} />,
      group: "Audit",
      hint: "Supply-chain & hygiene findings, with one-click fixes",
      count: scorecard?.open_findings,
    },
    {
      id: "drift",
      label: "Drift",
      icon: <BrandDrift size={22} />,
      group: "Audit",
      hint: "How far a workflow has diverged from its canonical template",
      count: driftCount,
    },
    {
      id: "radar",
      label: "Radar",
      icon: <BrandRadar size={22} />,
      group: "Audit",
      hint: "Upcoming GitHub deprecations you must migrate before a deadline",
      count: radarCount,
    },
    {
      id: "advisories",
      label: "Advisories",
      icon: <BrandAdvisory size={22} />,
      group: "Audit",
      hint: "Security advisories (GHSA) affecting actions your fleet uses",
      count: advisoryCount,
    },
    {
      id: "policy",
      label: "Policy",
      icon: <BrandPolicy size={22} />,
      group: "Audit",
      hint: "Simulate a ruleset against the fleet before you enforce it",
    },
    {
      id: "campaigns",
      label: "Campaigns",
      icon: <BrandCampaigns size={22} />,
      group: "Act",
      hint: "Fleet-wide edit waves — dry-run diffs, then reviewed PRs",
    },
    {
      id: "activity",
      label: "Activity",
      icon: <BrandActivity size={22} />,
      group: "Act",
      hint: "Audit trail — every write ActionsPlane made to your fleet",
    },
    {
      id: "settings",
      label: "Settings",
      icon: <BrandSettings size={22} />,
      group: "Manage",
      hint: "Notifications, repositories, and access control",
    },
    {
      id: "docs",
      label: "Docs",
      icon: <BrandDocs size={22} />,
      group: "Manage",
      hint: "Usage guide and API reference",
    },
  ];

  // Selecting a repo/workflow updates the scope of whatever tab you're on — it never yanks you to
  // another tab (the workflow filter applies to Runs; on Security/Drift it scopes by the repo).
  function selectRepo(id: number | null) {
    setRepoId(id);
    setWorkflow(null);
  }
  function selectWorkflow(wfRepoId: number, wf: WorkflowSel) {
    setRepoId(wfRepoId);
    setWorkflow(wf);
  }

  function openRepoSettings() {
    setSettingsSection("repositories");
    setTab("settings");
  }

  if (isUnauthorized(identityError)) return <ConnectScreen onReconnect={reconnect} />;

  // The repo tree only scopes the repo-centric tabs; the fleet-wide tabs (Radar, Policy,
  // Pipelines, Campaigns, Repos) ignore a selection, so we hide it there rather than show an
  // always-on panel that does nothing on those views.
  const showTree = tab === "runs" || tab === "security" || tab === "drift";
  const scopedRepo = showTree && repoId != null ? byId.get(repoId) : undefined;
  const scopeName = scopedRepo ? `${scopedRepo.owner}/${scopedRepo.name}` : null;

  // First-run nudge: writes are gated on an operate token, and the fleet is empty until repos are
  // added. Rather than leave every Fix button disabled with a dead tooltip, point the way. Waits for
  // the repo list, so a slow or failed load is never described as an empty fleet.
  const noRepos = reposLoaded && repos.length === 0;
  const showFirstRun = !firstRunDismissed && reposLoaded && (!hasToken || noRepos);

  return (
    <div className="app">
      <NavRail
        tabs={tabs}
        active={tab}
        onSelect={setTab}
        theme={theme}
        onToggleTheme={toggle}
        homeId="home"
      />

      <div className="workspace">
        <header className="topbar">
          <div className="brand">
            <div>
              <h1>actionsplane</h1>
              <div className="tagline">Observe · Audit · Fix — Actions fleet</div>
            </div>
          </div>

          {mode && <ModeBadge mode={mode} />}

          {scopeName && (
            <span className="scope-chip" title="This view is filtered to one repository">
              <IconRepo size={12} /> {scopeName}
              <button
                onClick={() => selectRepo(null)}
                aria-label="Clear repository scope"
                title="Clear scope — show the whole fleet"
              >
                <IconX size={11} />
              </button>
            </span>
          )}

          <div className="topbar-spacer" />

          {mode?.offline ? (
            <SyncButton syncedAt={mode.synced_at} />
          ) : connected ? (
            <span className="live on" title="Live — receiving run updates as they happen">
              <span className="dot" />
              Live
            </span>
          ) : (
            <button
              className="live reconnect"
              onClick={reconnect}
              title="Live updates dropped — click to reconnect now (data still loads on refresh)"
            >
              <span className="dot" />
              Reconnect
              <IconRefresh size={12} />
            </button>
          )}

          <SettingsMenu />
        </header>

        {showFirstRun && (
          <div className="firstrun">
            <span className="firstrun-msg">
              {noRepos ? (
                <>
                  No repositories yet. {hasToken ? "Add" : "Set an operate token, then add"} them in{" "}
                  <button className="link-cell" onClick={openRepoSettings}>
                    Settings → Repositories
                  </button>
                  .
                </>
              ) : (
                "To open fix PRs and run campaigns, set an operate token."
              )}
            </span>
            {!hasToken && (
              <button className="btn sm primary" onClick={promptForToken}>
                <IconKey size={13} /> Set operate token
              </button>
            )}
            <button
              className="firstrun-close"
              onClick={() => setFirstRunDismissed(true)}
              aria-label="Dismiss"
              title="Dismiss"
            >
              <IconX size={13} />
            </button>
          </div>
        )}

        <div className={showTree ? "body" : "body no-tree"}>
          {showTree && (
            <RepoTree
              selectedRepoId={repoId}
              selectedWorkflow={workflow}
              onSelectRepo={selectRepo}
              onSelectWorkflow={selectWorkflow}
              onAddRepos={openRepoSettings}
            />
          )}
          <main className="content">
            {tab === "home" && <DashboardTab onNavigate={(t) => setTab(t as Tab)} />}
            {tab === "runs" && (
              <RunGrid
                repoId={repoId}
                workflow={workflow}
                onClearWorkflow={() => setWorkflow(null)}
                onSelect={setSelectedRun}
                selectedRunId={selectedRun?.id ?? null}
              />
            )}
            {tab === "security" && <SecurityTab repoId={repoId} onSelectRepo={selectRepo} />}
            {tab === "policy" && <PolicyTab />}
            {tab === "radar" && <RadarTab />}
            {tab === "advisories" && <AdvisoriesTab />}
            {tab === "drift" && <DriftTab repoId={repoId} />}
            {tab === "pipelines" && <PipelinesTab />}
            {tab === "cost" && <CostTab />}
            {tab === "campaigns" && <CampaignsTab />}
            {tab === "activity" && <ActivityTab />}
            {tab === "settings" && (
              <SettingsTab section={settingsSection} onSection={setSettingsSection} />
            )}
            {tab === "docs" && <DocsTab />}
          </main>
        </div>
      </div>

      {selectedRun && <RunDetail run={selectedRun} onClose={() => setSelectedRun(null)} />}
    </div>
  );
}
