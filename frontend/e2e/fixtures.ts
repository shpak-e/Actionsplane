import { test as base, expect } from "@playwright/test";
import { Failure, responses } from "./mocks";

const API = "/api/v1";

/**
 * `test` with a fake backend. Every test imported from here:
 *
 * - gets its API responses from `mocks.ts` (see `mocks` below), and is signed in as an admin;
 * - never reaches a real server: only the built app itself is loaded over the network;
 * - fails if the app makes a request nobody mocked, or throws an uncaught error.
 */
export const test = base.extend<{
  token: string;
  mocks: Record<string, unknown>;
  problems: string[];
}>({
  /** The API token saved in the browser. `test.use({ token: "" })` starts without one. */
  token: ["e2e-token", { option: true }],

  /**
   * This test's API responses. Change an entry before `page.goto` to give the test other data. An
   * entry can be a `Failure`, or a function of the request that returns either (or a promise of it).
   */
  mocks: async ({}, use) => use({ ...responses }),

  /** What went wrong behind the scenes so far. Anything left in here at the end fails the test. */
  problems: [
    async ({ context, baseURL, mocks, token }, use) => {
      const problems: string[] = [];
      // On the context, not the page, so that links opening a new tab are covered too.
      context.on("weberror", (e) => problems.push(`uncaught error: ${e.error().message}`));

      await context.addInitScript(({ origin, token }) => {
        if (location.origin !== origin) return; // the blank page every tab starts on
        if (token) localStorage.setItem("actionsplane.operate_token", token);
        // Live updates: a stream that connects and stays open. A mocked response would end at once
        // and send the app into its reconnect loop.
        class OpenEventSource extends EventTarget {
          static readonly CONNECTING = 0;
          static readonly OPEN = 1;
          static readonly CLOSED = 2;
          readyState = OpenEventSource.CONNECTING;
          onopen: (() => void) | null = null;
          onerror: (() => void) | null = null;
          constructor(readonly url: string) {
            super();
            setTimeout(() => {
              if (this.readyState === OpenEventSource.CLOSED) return;
              this.readyState = OpenEventSource.OPEN;
              this.onopen?.();
            });
          }
          close() {
            this.readyState = OpenEventSource.CLOSED;
          }
        }
        Object.assign(window, { EventSource: OpenEventSource });
      }, { origin: baseURL, token });

      await context.route("**/*", async (route) => {
        const request = route.request();
        const url = new URL(request.url());
        if (url.origin === baseURL && !url.pathname.startsWith("/api/")) return route.continue();
        if (url.hostname === "fonts.googleapis.com") {
          return route.fulfill({ contentType: "text/css", body: "" });
        }
        const key = `${request.method()} ${url.pathname.replace(API, "")}`;
        if (url.origin === baseURL && key in mocks) {
          const mock = mocks[key];
          const reply = typeof mock === "function" ? await mock(request) : mock;
          return reply instanceof Failure
            ? route.fulfill({ status: reply.status, json: { detail: reply.detail } })
            : route.fulfill({ json: reply });
        }
        problems.push(`request with no mock: ${request.method()} ${request.url()}`);
        return route.abort();
      });

      await use(problems);

      expect(problems, "the app made unmocked requests or threw").toEqual([]);
    },
    { auto: true },
  ],
});

export { expect };
