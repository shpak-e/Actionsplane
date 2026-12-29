import { type FormEvent, useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { api, isUnauthorized } from "../api";
import { getOperateToken, setOperateToken, useHasOperateToken } from "../lib/auth";
import { IconKey, IconX } from "./ui";

/**
 * Replaces the whole app while the server refuses to show anything without a valid token. A token
 * is checked before it is saved, so a wrong one gets an answer here instead of an app full of errors.
 * `onReconnect` restarts live updates, which stop when the server refuses the token.
 */
export function ConnectScreen({ onReconnect }: { onReconnect: () => void }) {
  const [draft, setDraft] = useState("");
  const [notSaved, setNotSaved] = useState(false);
  const hadToken = useHasOperateToken();
  const qc = useQueryClient();

  const connect = useMutation({
    mutationFn: (token: string) => api.checkToken(token),
    onSuccess: (_, token) => {
      // Saving a different token reloads everything (see main.tsx). Saving the same one doesn't.
      if (token === getOperateToken()) {
        void qc.resetQueries();
        onReconnect();
      } else {
        setOperateToken(token);
        setNotSaved(getOperateToken() !== token);
      }
    },
  });

  function submit(e: FormEvent) {
    e.preventDefault();
    const token = draft.trim();
    if (token) connect.mutate(token);
  }

  return (
    <main className="connect">
      <form className="card connect-card" onSubmit={submit}>
        <IconKey size={28} />
        <h1>Connect with a token</h1>
        <p>
          {hadToken
            ? "This server no longer accepts the saved token. Enter another one to continue."
            : "This ActionsPlane server needs an API token, even to view data."}
        </p>
        <label className="settings-label" htmlFor="connect-token">
          API token
        </label>
        <input
          id="connect-token"
          type="password"
          className="settings-input"
          value={draft}
          autoComplete="off"
          autoFocus
          onChange={(e) => setDraft(e.target.value)}
        />
        {notSaved && !connect.isError && (
          <div className="toast err" role="alert">
            <IconX /> The token works, but your browser blocked saving it. Allow this site to store
            data, then try again.
          </div>
        )}
        {connect.isError && (
          <div className="toast err" role="alert">
            <IconX />{" "}
            {isUnauthorized(connect.error)
              ? "The server didn't accept that token."
              : `Couldn't check the token: ${connect.error.message}`}
          </div>
        )}
        <button className="btn primary" type="submit" disabled={!draft.trim() || connect.isPending}>
          {connect.isPending ? "Connecting…" : "Connect"}
        </button>
        <p className="settings-hint">
          An admin can create one in Settings → API access, or use the server's{" "}
          <code>ACTIONSPLANE_API_TOKEN</code>. It is stored only in this browser.
        </p>
      </form>
    </main>
  );
}
