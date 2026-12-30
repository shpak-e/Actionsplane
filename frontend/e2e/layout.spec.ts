import type { Page } from "@playwright/test";
import type { Campaign, DriftDetail, Finding, Mode, RegressionCheck } from "../src/types";
import { target } from "./campaignServer";
import { expect, test } from "./fixtures";
import { finding, mode, radar } from "./mocks";

/*
 * Can a person reach everything with a mouse?
 *
 * Playwright scrolls by script when it clicks, even inside areas cut off by `overflow: hidden`,
 * where nobody else can. So these tests turn the mouse wheel and then check what is in view.
 */

const LAPTOPS = [
  { width: 1280, height: 720 },
  { width: 1366, height: 768 },
  { width: 1440, height: 900 },
];

/** Enough findings to fill any of these screens, as wide as real ones get. */
const manyFindings: Finding[] = Array.from({ length: 40 }, (_, i) => ({
  ...finding,
  id: 600 + i,
  path: ".github/workflows/build-and-publish-container-images.yml",
  ref: "docker/setup-buildx-action@v3",
  message: `docker/setup-buildx-action@v3 is pinned to a mutable tag, not a commit SHA (${i + 1})`,
}));

const longDiff = Array.from(
  { length: 80 },
  (_, i) => `-      - uses: docker/setup-buildx-action@v3 # ${i}\n+      - uses: docker/setup-buildx-action@${"a".repeat(40)}`,
).join("\n");

const preview: Campaign = {
  id: 70,
  name: "fix",
  operation: "pin-shas",
  status: "dry-run-ok",
  created_at: "2026-01-05T00:00:00Z",
  targets: [
    target({ id: 1, status: "dry-run-ok", diff_preview: longDiff, has_diff: true }),
  ],
  worker_seen: true,
  verification: null,
};

const regression: RegressionCheck = {
  id: 81,
  repo_id: 1,
  owner: "demo-org",
  name: "payments-api",
  pr_number: 42,
  title: "Build and publish the container images with the new shared setup action",
  url: "https://github.com/demo-org/payments-api/pull/42",
  blocking: true,
  conclusion: "failure",
  checked_at: "2026-01-05T00:00:00Z",
  updating: false,
  error: null,
  regressions: [
    {
      fingerprint: "f1",
      finding_type: "unpinned_action",
      severity: "medium",
      path: ".github/workflows/build-and-publish-container-images.yml",
      ref: "docker/setup-buildx-action@v3",
      message: "",
      accepted: null,
    },
    {
      fingerprint: "f2",
      finding_type: "unpinned_action",
      severity: "medium",
      path: ".github/workflows/build-and-publish-container-images.yml",
      ref: "docker/build-push-action@v5",
      message: "",
      accepted: {
        accepted_by: "token:ci-admin",
        accepted_at: "2026-01-05T01:00:00Z",
        reason: "The vendor only signs tags, and the team pins it again after the release",
      },
    },
  ],
};

/**
 * Boxes whose content overflows them and can't be scrolled to. Text shortened with an ellipsis is
 * left out, because it's meant to be cut.
 */
function cutOff(page: Page): Promise<string[]> {
  return page.evaluate(() =>
    [...document.querySelectorAll<HTMLElement>("body *")]
      .filter((el) => {
        const { overflowX, overflowY, textOverflow } = getComputedStyle(el);
        if (textOverflow === "ellipsis") return false;
        return (
          (overflowX === "hidden" && el.scrollWidth > el.clientWidth + 1) ||
          (overflowY === "hidden" && el.scrollHeight > el.clientHeight + 1)
        );
      })
      .map((el) => el.className),
  );
}

test.beforeEach(({ mocks }) => {
  mocks["GET /findings"] = { items: manyFindings, total: manyFindings.length };
  mocks["GET /regressions"] = [regression];
  mocks["POST /campaigns"] = preview;
  mocks["GET /campaigns/70/targets/1"] = preview.targets[0];
});

for (const viewport of LAPTOPS) {
  test.describe(`${viewport.width}x${viewport.height}`, () => {
    test.use({ viewport });

    test("the whole navigation rail can be reached", async ({ page }) => {
      await page.goto("/");
      const rail = page.getByRole("complementary", { name: "Sections" });
      await expect(rail.getByRole("button", { name: "Toggle theme" })).toBeInViewport({ ratio: 1 });

      await rail.getByTitle(/^Runs —/).hover();
      await page.mouse.wheel(0, 3000);
      await expect(rail.getByTitle(/^Docs —/)).toBeInViewport({ ratio: 1 });
    });

    test("the last finding and its Fix button can be reached", async ({ page }) => {
      await page.goto("/");
      await page.getByTitle(/^Security —/).click();
      const rows = page.getByRole("main").getByRole("row");
      await expect(rows).toHaveCount(manyFindings.length + 1);
      await expect(rows.nth(1).getByRole("button", { name: /^Fix/ })).toBeInViewport({ ratio: 1 });

      await page.getByRole("main").hover();
      await page.mouse.wheel(0, 20_000);
      await expect(rows.last()).toBeInViewport({ ratio: 1 });
      await expect(rows.last().getByRole("button", { name: /^Fix/ })).toBeInViewport({ ratio: 1 });
    });

    test("a fix with a long diff stays on screen, from the first row to the last", async ({ page }) => {
      await page.goto("/");
      await page.getByTitle(/^Security —/).click();
      const rows = page.getByRole("main").getByRole("row");
      await expect(rows).toHaveCount(manyFindings.length + 1);

      const checkRow = async (row: typeof rows) => {
        await row.getByRole("button", { name: /^Fix/ }).click();
        const dialog = page.getByRole("dialog");
        await expect(dialog).toBeInViewport({ ratio: 1 });
        await dialog.getByRole("button", { name: "Preview fix" }).click();
        const open = dialog.getByRole("button", { name: "Open fix PR" });
        await expect(open).toBeAttached();
        await expect(dialog).toBeInViewport({ ratio: 1 });
        await dialog.getByText("Dry run —").hover();
        await page.mouse.wheel(0, 3000);
        await expect(open).toBeInViewport({ ratio: 1 });
        await page.mouse.click(5, 5); // outside, to close it
        await expect(dialog).toHaveCount(0);
      };

      await checkRow(rows.nth(1));
      await page.getByRole("main").hover();
      await page.mouse.wheel(0, 20_000);
      await expect(rows.last()).toBeInViewport({ ratio: 1 });
      await checkRow(rows.last());
    });
  });
}

test("a campaign popover on the last row stays on screen", async ({ page, mocks }) => {
  mocks["GET /deprecations/radar"] = {
    ...radar,
    entries: Array.from({ length: 30 }, (_, i) => ({ ...radar.entries[0], id: `entry-${i}` })),
  };
  mocks["POST /campaigns"] = {
    ...preview,
    targets: Array.from({ length: 40 }, (_, i) => ({ ...preview.targets[0], id: i, repo_id: i })),
  };
  await page.goto("/");
  await page.getByTitle(/^Radar —/).click();
  const last = page.getByRole("main").getByRole("row").last();
  await expect(last).toBeAttached();
  // Bring the last row to the bottom edge, where there is no room below its button.
  await last.evaluate((row) => row.scrollIntoView({ block: "end" }));
  await last.getByRole("button", { name: "Fix" }).click();
  const dialog = page.getByRole("dialog");
  await expect(dialog).toBeInViewport({ ratio: 1 });
  await dialog.getByRole("button", { name: "Preview changes" }).click();
  await expect(dialog.getByRole("button", { name: "Open 40 PRs" })).toBeInViewport({ ratio: 1 });
  await expect(dialog).toBeInViewport({ ratio: 1 });
});

for (const width of [390, 768, 1280]) {
  test(`nothing is cut off on any tab, ${width}px wide`, async ({ page }) => {
    await page.setViewportSize({ width, height: 800 });
    await page.goto("/");
    const tabs = page.getByRole("complementary", { name: "Sections" }).locator("nav").getByRole("button");
    await expect(tabs).not.toHaveCount(0);

    for (const tab of await tabs.all()) {
      await tab.click();
      const name = await tab.innerText();
      await expect(page.locator(".skeleton")).toHaveCount(0);
      expect.soft(await cutOff(page), name).toEqual([]);
    }
  });

  test(`nothing is cut off in detail views and offline mode, ${width}px wide`, async ({ page, mocks }) => {
    mocks["GET /mode"] = {
      ...mode,
      offline: true,
      mode: "offline",
      bulk_edits_enabled: false,
      synced_at: "2026-01-05T00:00:00Z",
    } satisfies Mode;
    mocks["GET /drift/31/detail"] = {
      binding_id: 31,
      repo: "demo-org/web-app",
      path: ".github/workflows/release.yml",
      template: "release",
      severity: "structural",
      changes: ["job 'publish' was removed"],
      canonical_yaml: "jobs:\n  publish:\n    runs-on: ubuntu-24.04\n",
      candidate_yaml: "jobs:\n  build:\n    runs-on: ubuntu-24.04\n",
    } satisfies DriftDetail;
    mocks["GET /campaigns/7"] = {
      ...preview,
      id: 7,
      targets: [
        {
          ...preview.targets[0],
          status: "conflict",
          error: "Client error '409 Conflict' for url 'https://api.github.com/repos/demo-org/payments-api'",
        },
      ],
    } satisfies Campaign;
    await page.setViewportSize({ width, height: 800 });
    await page.goto("/");

    await expect(page.getByRole("button", { name: "Sync" })).toBeInViewport({ ratio: 1 });
    await page.locator(".settings").getByRole("button").click();
    await expect(page.getByRole("dialog", { name: "Operate API token" })).toBeInViewport({ ratio: 1 });
    await page.mouse.click(5, 795); // outside, to close it

    await page.getByTitle(/^Drift —/).click();
    await page.getByRole("cell", { name: ".github/workflows/release.yml" }).click();
    const diff = page.locator(".diff-page");
    await expect(diff).toBeVisible();
    expect((await diff.boundingBox())?.width).toBeGreaterThan(200);
    expect.soft(await cutOff(page), "drift detail").toEqual([]);

    await page.getByTitle(/^Campaigns —/).click();
    await page.getByRole("cell", { name: "Pin all actions" }).click();
    const repo = page.locator(".campaign-target");
    await expect(repo.getByText("demo-org/payments-api", { exact: true })).toBeInViewport({ ratio: 1 });
    await expect(repo.locator(".badge")).toBeInViewport({ ratio: 1 });
    expect.soft(await cutOff(page), "campaign detail").toEqual([]);
  });
}

test("the rail fits a 1440x900 screen without scrolling", async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto("/");
  await expect(page.getByTitle(/^Docs —/)).toBeInViewport({ ratio: 1 });
});

test("the App badge fits in the top bar", async ({ page }) => {
  await page.goto("/");
  const badge = await page.getByTitle(/^Live fleet —/).boundingBox();
  expect(badge?.height).toBeLessThan(30);
});

test("on a narrow window, tables scroll sideways to their last column", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto("/");
  await page.getByTitle(/^Security —/).click();
  const rows = page.getByRole("main").getByRole("row");
  await expect(rows).toHaveCount(manyFindings.length + 1);
  await rows.nth(1).scrollIntoViewIfNeeded();
  await rows.nth(1).getByRole("cell").first().hover();
  await page.mouse.wheel(3000, 0);
  await expect(rows.nth(1).getByRole("button", { name: /^Fix/ })).toBeInViewport({ ratio: 1 });
});
