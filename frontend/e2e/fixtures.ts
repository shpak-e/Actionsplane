import { test as base, expect } from "@playwright/test";
import { responses } from "./mocks";

const API = "/api/v1";

/**
 * `test` with a fake backend. Every test imported from here:
 *
 * - gets its API responses from `mocks.ts` (see `mocks` below), and is signed in as an admin;
 * - never reaches a real server: only the built app itself is loaded over the network;
 * - fails if the app makes a request nobody mocked, or throws an uncaught error.
 */
export const test = base.extend<{ mocks: Record<string, unknown>; problems: string[] }>({
  /** This test's API responses. Change an entry before `page.goto` to give the test other data. */
  mocks: async ({}, use) => use({ ...responses }),

  /** What went wrong behind the scenes so far. Anything left in here at the end fails the test. */
  problems: [
    async ({ context, baseURL, mocks }, use) => {
      const problems: string[] = [];
      // On the context, not the page, so that links opening a new tab are covered too.
      context.on("weberror", (e) => problems.push(`uncaught error: ${e.error().message}`));

      await context.addInitScript((origin) => {
        if (location.origin !== origin) return; // the blank page every tab starts on
        localStorage.setItem("actionsplane.operate_token", "e2e-token");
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
      }, baseURL);

      await context.route("**/*", async (route) => {
        const request = route.request();
        const url = new URL(request.url());
        if (url.origin === baseURL && !url.pathname.startsWith("/api/")) return route.continue();
        if (url.hostname === "fonts.googleapis.com") {
          return route.fulfill({ contentType: "text/css", body: "" });
        }
        const key = `${request.method()} ${url.pathname.replace(API, "")}`;
        if (url.origin === baseURL && key in mocks) {
          return route.fulfill({ json: mocks[key] });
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
