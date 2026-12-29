import React from "react";
import ReactDOM from "react-dom/client";
import { MutationCache, QueryCache, QueryClient, QueryClientProvider } from "@tanstack/react-query";
import App from "./App";
import { ApiError, isUnauthorized } from "./api";
import { getOperateToken, onOperateTokenChange } from "./lib/auth";
import "./styles.css";

/**
 * The saved token stopped working while the app was open: look the identity up again, which brings up
 * the connect screen (App.tsx). Skipped if that lookup is running, or was itself refused.
 */
function onApiError(error: Error) {
  const queryKey = ["me", getOperateToken()];
  const me = queryClient.getQueryState(queryKey);
  if (!isUnauthorized(error) || me?.status === "pending" || isUnauthorized(me?.error)) return;
  void queryClient.invalidateQueries({ queryKey }, { cancelRefetch: false });
}

const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      staleTime: 10_000,
      refetchOnWindowFocus: false,
      // The server's refusals (4xx) don't change on a retry; retrying only delays the message.
      retry: (failures, error) =>
        !(error instanceof ApiError && error.status < 500) && failures < 3,
    },
  },
  queryCache: new QueryCache({ onError: onApiError }),
  mutationCache: new MutationCache({ onError: onApiError }),
});

// A token change is an identity change: everything cached was fetched (and authorised) as someone
// else, so drop it rather than keep showing it. Inactive queries are removed outright; active ones
// are reset to empty and refetched with the new token (resetQueries also cancels in-flight fetches
// started under the old one). Fires for cross-tab changes too — the token store syncs via `storage`.
// The live stream reconnects on its own: useEventStream keys its connection on the token.
onOperateTokenChange(() => {
  queryClient.removeQueries({ type: "inactive" });
  void queryClient.resetQueries();
});

ReactDOM.createRoot(document.getElementById("root")!).render(
  <React.StrictMode>
    <QueryClientProvider client={queryClient}>
      <App />
    </QueryClientProvider>
  </React.StrictMode>,
);
