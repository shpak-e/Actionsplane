import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "../api";
import { promptForToken } from "../lib/auth";
import { rulesUrl } from "../lib/github";
import { useWriteGate } from "../hooks/useWriteGate";
import { ConfirmDialog } from "./ConfirmDialog";
import { EmptyState, ErrorBanner, ExternalLink, IconCheck, IconRepo, IconX, TableSkeleton } from "./ui";
import type { Repo } from "../types";

export function ReposTab() {
  const qc = useQueryClient();
  const gate = useWriteGate("operate");
  const [spec, setSpec] = useState("");
  const [removing, setRemoving] = useState<Repo | null>(null);
  const [blocking, setBlocking] = useState<Repo | null>(null);

  const { data: repos = [], isPending, isError, error } = useQuery({
    queryKey: ["allRepos"],
    queryFn: api.allRepos,
  });

  function refresh() {
    return Promise.all(
      ["repos", "allRepos", "scorecard"].map((k) => qc.invalidateQueries({ queryKey: [k] })),
    );
  }

  const add = useMutation({
    mutationFn: (value: string) => {
      const cleaned = value.trim().replace(/^https?:\/\/github\.com\//i, "").replace(/\.git$/, "");
      const [owner, name] = cleaned.split("/");
      if (!owner || !name) throw new Error('Enter a repository as "owner/name".');
      return api.addRepo({ owner, name });
    },
    onSuccess: () => {
      setSpec("");
      void refresh();
    },
  });

  const remove = useMutation({
    mutationFn: (id: number) => api.removeRepo(id),
    onSuccess: async () => {
      await refresh();
      setRemoving(null);
    },
  });

  const setBlock = useMutation({
    mutationFn: ({ repo, enabled }: { repo: Repo; enabled: boolean }) =>
      api.setRegressionBlocking(repo.id, enabled),
    onSuccess: async () => {
      await Promise.all([refresh(), qc.invalidateQueries({ queryKey: ["regressions"] })]);
      setBlocking(null);
    },
  });

  const watched = repos.filter((r) => r.watched);
  const removed = repos.filter((r) => !r.watched);
  const ordered = [...watched, ...removed];

  return (
    <section>
      <div className="content-head">
        <div>
          <h2>Repositories</h2>
          <div className="sub">
            {watched.length} watched
            {removed.length > 0 && ` · ${removed.length} removed`} in the fleet
          </div>
        </div>
      </div>

      {gate.ok ? (
        <form
          className="repo-add"
          onSubmit={(e) => {
            e.preventDefault();
            if (spec.trim()) add.mutate(spec);
          }}
        >
          <IconRepo className="repo-add-icon" />
          <input
            className="settings-input repo-add-input"
            placeholder="owner/name  ·  add a repository to the fleet"
            value={spec}
            onChange={(e) => setSpec(e.target.value)}
            autoComplete="off"
          />
          <button className="btn primary" type="submit" disabled={add.isPending || !spec.trim()}>
            {add.isPending ? "Adding…" : "Add repo"}
          </button>
        </form>
      ) : (
        <div className="error-banner" style={{ marginBottom: 16 }}>
          {gate.needsToken ? (
            <>
              <button className="link-cell" onClick={promptForToken}>
                {gate.reason}
              </button>{" "}
              Adding or removing repositories needs an operator token.
            </>
          ) : (
            gate.reason
          )}
        </div>
      )}

      {add.isError && (
        <div className="toast err" style={{ marginBottom: 16 }}>
          <IconX /> {(add.error as Error).message}
        </div>
      )}

      {setBlock.isError && !blocking && (
        <div className="toast err" style={{ marginBottom: 16 }}>
          <IconX /> {setBlock.error.message}
        </div>
      )}

      {isError ? (
        <ErrorBanner error={error} />
      ) : isPending ? (
        <TableSkeleton />
      ) : ordered.length === 0 ? (
        <EmptyState icon={<IconRepo size={34} />} title="No repositories">
          Install the GitHub App on some repos, or add one above by <span className="mono">owner/name</span>.
        </EmptyState>
      ) : (
        <div className="table-wrap">
          <table>
            <thead>
              <tr>
                <th>Repository</th>
                <th>Default branch</th>
                <th>Status</th>
                <th title="What happens when a pull request brings back a problem that a campaign already fixed">
                  Regression check
                </th>
                <th aria-label="actions" />
              </tr>
            </thead>
            <tbody>
              {ordered.map((r: Repo) => (
                <tr className="row" key={r.id}>
                  <td>
                    <span className="mono" style={{ color: "var(--fg)" }}>
                      <span className="subtle">{r.owner}/</span>
                      {r.name}
                    </span>
                  </td>
                  <td className="mono muted">{r.default_branch}</td>
                  <td>
                    {r.watched ? (
                      <span className="badge ok">
                        <IconCheck /> watched
                      </span>
                    ) : (
                      <span className="badge neutral">removed</span>
                    )}
                  </td>
                  <td>
                    {r.watched && (
                      <>
                        {r.block_regressions ? "Blocks" : "Warns"}
                        {gate.ok && (
                          <button
                            className="link-cell regression-switch"
                            disabled={setBlock.isPending}
                            onClick={() => {
                              setBlock.reset();
                              if (r.block_regressions) setBlock.mutate({ repo: r, enabled: false });
                              else setBlocking(r);
                            }}
                          >
                            {r.block_regressions ? "Only warn" : "Block instead"}
                          </button>
                        )}
                        {r.regression_error && (
                          <div className="regression-error">Not working: {r.regression_error}</div>
                        )}
                      </>
                    )}
                  </td>
                  <td className="actions">
                    {gate.ok &&
                      (r.watched ? (
                        <button
                          className="btn sm"
                          onClick={() => {
                            remove.reset();
                            setRemoving(r);
                          }}
                        >
                          Remove
                        </button>
                      ) : (
                        <button
                          className="btn sm primary"
                          onClick={() => add.mutate(`${r.owner}/${r.name}`)}
                          disabled={add.isPending}
                          title="Re-add to the watched fleet"
                        >
                          Re-add
                        </button>
                      ))}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      {removing && (
        <ConfirmDialog
          title={`Remove ${removing.owner}/${removing.name}?`}
          confirmLabel="Remove repository"
          busyLabel="Removing…"
          busy={remove.isPending}
          error={remove.error}
          onConfirm={() => remove.mutate(removing.id)}
          onCancel={() => setRemoving(null)}
        >
          <p>
            ActionsPlane stops auditing this repository and stops tracking its open campaign pull
            requests. Nothing changes on GitHub, and you can re-add it at any time.
          </p>
          {removing.block_regressions && (
            <p>
              First, <ExternalLink href={rulesUrl(removing)}>on GitHub</ExternalLink>, stop requiring
              the ActionsPlane regression check. Otherwise its pull requests wait for a check that
              never comes.
            </p>
          )}
        </ConfirmDialog>
      )}

      {blocking && (
        <ConfirmDialog
          title={`Block pull requests in ${blocking.owner}/${blocking.name}?`}
          confirmLabel="Turn on blocking"
          busyLabel="Turning on…"
          busy={setBlock.isPending}
          error={setBlock.error}
          onConfirm={() => setBlock.mutate({ repo: blocking, enabled: true })}
          onCancel={() => setBlocking(null)}
        >
          <p>
            The check will fail when a pull request brings back a problem that a campaign already
            fixed here. An operator can still accept a single one, with a reason.
          </p>
          <p>
            To stop the merge, GitHub must also require the check. In the{" "}
            <ExternalLink href={rulesUrl(blocking)}>repository's rules</ExternalLink>, require{" "}
            <strong>ActionsPlane regression check</strong> and choose your ActionsPlane GitHub App as
            its source, so that nothing else can pass for it. New pull requests then can't be merged
            while ActionsPlane is down.
          </p>
          {blocking.regression_error && (
            <p>
              <strong>The check isn't working here right now:</strong> {blocking.regression_error}
            </p>
          )}
        </ConfirmDialog>
      )}
    </section>
  );
}
