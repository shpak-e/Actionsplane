import { defineConfig, devices } from "@playwright/test";

const PORT = 4179;

export default defineConfig({
  testDir: "e2e",
  fullyParallel: true,
  forbidOnly: !!process.env.CI,
  // No retries: with a mocked API nothing here should be flaky, so a flake is a bug to look at.
  retries: 0,
  reporter: process.env.CI ? [["list"], ["github"]] : "list",
  use: {
    baseURL: `http://localhost:${PORT}`,
    // 1280px is the narrowest width the UI supports in full.
    ...devices["Desktop Chrome"],
    viewport: { width: 1280, height: 720 },
    trace: "retain-on-failure",
  },
  // Serves the production build (`npm run test:e2e` builds first), on a port of its own and never an
  // already running server, which could be a dev server that forwards /api to a live backend.
  webServer: {
    command: `npx vite preview --config e2e/vite.config.ts --port ${PORT} --strictPort`,
    url: `http://localhost:${PORT}`,
    reuseExistingServer: false,
  },
});
