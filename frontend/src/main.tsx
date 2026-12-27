import React from "react";
import ReactDOM from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import App from "./App";
import { onOperateTokenChange } from "./lib/auth";
import "./styles.css";

const queryClient = new QueryClient({
  defaultOptions: { queries: { staleTime: 10_000, refetchOnWindowFocus: false } },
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
