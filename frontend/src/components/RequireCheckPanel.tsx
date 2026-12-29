import { useState } from "react";
import { useMutation } from "@tanstack/react-query";
import { api, ApiError } from "../api";
import { useRepos } from "../hooks/useRepos";
import { useWriteGate } from "../hooks/useWriteGate";
import { ConfirmDialog } from "./ConfirmDialog";
import { IconCheck, IconX } from "./ui";
import type { Repo, RequireCheckOut } from "../types";

/**
 * The server changes the repositories one by one within a single request. If that request breaks off,
 * some may be done already. A 4xx or a 503 (no GitHub App) is refused before the first one.
 */
function explain(error: Error): Error {
  const refused = error instanceof ApiError && (error.status < 500 || error.status === 503);
  if (refused) return error;
  return new Error(
    `${error.message}. Some repositories may already have been changed, so check their rulesets on ` +
      "GitHub before you try again.",
  );
}

/**
 * W7 — require a status check across the fleet. Unlike everything else, this is a *direct* GitHub
 * write (a branch ruleset), not a PR, so it's gated + optional: it needs the App's
 * administration:write permission, and per-repo failures (permission not granted) show inline.
 */
export function RequireCheckPanel() {
  const [check, setCheck] = useState("");
  // Fixed when the dialog opens: what gets sent is exactly what was shown, even if the repo list
  // refreshes meanwhile.
  const [asking, setAsking] = useState<{ check: string; repos: Repo[] } | null>(null);
  const gate = useWriteGate();
  const { repos } = useRepos();
  // Kept apart from the mutation, so asking again and cancelling doesn't clear it.
  const [res, setRes] = useState<RequireCheckOut | null>(null);

  const m = useMutation({
    mutationFn: (ask: { check: string; repos: Repo[] }) =>
      api.requireCheck({ check: ask.check, repo_ids: ask.repos.map((r) => r.id) }),
    onSuccess: (result) => {
      setRes(result);
      setAsking(null);
    },
  });
  const error = m.error && explain(m.error);
  const ok = res?.results.filter((r) => r.status === "required").length ?? 0;

  return (
    <div className="card require-check">
      <div className="rule-name">Enforce a required check across the fleet</div>
      <div className="rule-impact" style={{ marginBottom: 12 }}>
        Adds a branch ruleset requiring this check on each repo's default branch. A direct GitHub
        write (not a PR) — needs the App's <span className="mono">administration:write</span>{" "}
        permission; repos without it are reported below.
      </div>

      <div className="rc-form">
        <input
          className="settings-input"
          value={check}
          onChange={(e) => setCheck(e.target.value)}
          aria-label="Check name"
          placeholder="check name (e.g. build)"
        />
        <button
          className="btn primary"
          disabled={!gate.ok || !check.trim() || repos.length === 0}
          onClick={() => {
            m.reset();
            setAsking({ check: check.trim(), repos });
          }}
          title={gate.reason ?? ""}
        >
          Require across {repos.length} repo{repos.length === 1 ? "" : "s"}
        </button>
      </div>

      {gate.reason && <p className="settings-hint">{gate.reason}</p>}

      {error && !asking && (
        <div className="toast err" role="alert">
          <IconX /> {error.message}
        </div>
      )}
      {asking && (
        <ConfirmDialog
          title={`Require "${asking.check}" on ${asking.repos.length} ${asking.repos.length === 1 ? "repository" : "repositories"}?`}
          confirmLabel="Require check"
          busyLabel="Applying…"
          busy={m.isPending}
          error={error}
          onConfirm={() => m.mutate(asking)}
          onCancel={() => setAsking(null)}
        >
          <p>
            This changes GitHub right away, without a pull request. Nothing can be merged or pushed
            to the default branch until a check with this exact name passes. In a repository that
            never runs it, that blocks every change.
          </p>
          <ul className="confirm-list mono">
            {asking.repos.map((r) => (
              <li key={r.id}>
                {r.owner}/{r.name}
              </li>
            ))}
          </ul>
          <p>To undo it, delete the new ruleset in each repository's settings on GitHub.</p>
        </ConfirmDialog>
      )}

      {res && (
        <>
          <div className="rule-impact" style={{ margin: "10px 0 4px" }}>
            Required <strong>{res.check}</strong> on {ok} of {res.results.length} repos.
          </div>
          <ul className="rc-results">
            {res.results.map((r) => (
              <li key={r.repo_id}>
                <span className="mono ct-name">{r.repo ?? `#${r.repo_id}`}</span>
                {r.status === "required" ? (
                  <span className="ct-ok mono">
                    <IconCheck size={12} /> required
                  </span>
                ) : (
                  <span className="ct-err mono">{r.detail}</span>
                )}
              </li>
            ))}
          </ul>
        </>
      )}
    </div>
  );
}
