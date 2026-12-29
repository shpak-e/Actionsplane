import type { Page } from "@playwright/test";
import { campaignServer, target } from "./campaignServer";
import { expect, test } from "./fixtures";
import type { SimulationReport } from "../src/types";
import { Failure } from "./mocks";

/*
 * Campaigns run in the background: the page asks, then follows along until the worker is done.
 */

const ready = { status: "dry-run-ok", has_diff: true };
const opened = (n: number) => ({
  status: "pr-opened",
  has_diff: true,
  pr_number: n,
  pr_url: `https://github.com/demo-org/repo/pull/${n}`,
});

async function openCampaign(page: Page) {
  await page.goto("/");
  await page.getByTitle(/^Campaigns —/).click();
  await page.getByRole("cell", { name: "Pin all actions" }).click();
}

test.describe("campaign page", () => {
  test("follows the preview until it is done", async ({ page, mocks }) => {
    const server = campaignServer(mocks, "pending", [
      target({ id: 1, ...ready }),
      target({ id: 2, repo_id: 2, status: "previewing" }),
      target({ id: 3, repo_id: 3 }),
    ]);
    await openCampaign(page);
    const progress = page.getByRole("progressbar");
    await expect(progress).toHaveAttribute("aria-valuetext", "Previewed 1 of 3 repos");
    await expect(page.getByText("You can close this page, it keeps going.")).toBeVisible();
    await expect(page.getByRole("button", { name: /^Open/ })).toHaveCount(0);

    server.now("dry-run-ok", [1, 2, 3].map((id) => target({ id, repo_id: id, ...ready })));
    await expect(page.getByRole("button", { name: "Open 3 PRs" })).toBeVisible();
    await expect(progress).toHaveCount(0);
  });

  test("shows PRs being opened, then the links", async ({ page, mocks }) => {
    const server = campaignServer(mocks, "dry-run-ok", [
      target({ id: 1, ...ready }),
      target({ id: 2, repo_id: 2, ...ready }),
    ]);
    server.on("apply", "applying", [
      target({ id: 1, has_diff: true, status: "opening" }),
      target({ id: 2, repo_id: 2, has_diff: true, status: "queued" }),
    ]);
    await openCampaign(page);
    await page.getByRole("button", { name: "Open 2 PRs" }).click();
    await expect(page.getByRole("progressbar")).toHaveAttribute("aria-valuetext", "Opening PRs: 0 of 2 done");
    await expect(page.getByRole("button", { name: /^Open/ })).toHaveCount(0);

    server.now("applied", [target({ id: 1, ...opened(11) }), target({ id: 2, repo_id: 2, ...opened(12) })]);
    await expect(page.getByRole("link", { name: "PR #12" })).toBeVisible();
    await expect(page.getByRole("progressbar")).toHaveCount(0);
    expect(server.asked).toEqual(["apply"]);
  });

  test("a poll that answers after Stop doesn't undo it", async ({ page, mocks }) => {
    const running = [target({ status: "opening", has_diff: true }), target({ id: 2, repo_id: 2, status: "queued", has_diff: true })];
    const server = campaignServer(mocks, "applying", running);
    server.on("stop", "stopped", [target(opened(11)), target({ id: 2, repo_id: 2, status: "stopped", has_diff: true })]);
    await openCampaign(page);
    const old = server.campaign;
    let answer = () => {};
    const polled = new Promise<void>((started) => {
      mocks["GET /campaigns/7"] = async () => {
        started();
        await new Promise<void>((resolve) => (answer = resolve));
        return old;
      };
    });
    await polled;
    await page.getByRole("button", { name: "Stop", exact: true }).click();
    await expect(page.getByRole("button", { name: "Open 1 PR" })).toBeVisible();
    answer();
    await page.waitForTimeout(500);
    await expect(page.getByRole("progressbar")).toHaveCount(0);
  });

  test("says how long GitHub's rate limit holds it up", async ({ page, mocks }) => {
    const retry_at = new Date(Date.now() + 25 * 60_000).toISOString();
    campaignServer(mocks, "applying", [
      target({ id: 1, ...opened(11) }),
      target({ id: 2, repo_id: 2, status: "queued", has_diff: true, retry_at }),
    ]);
    await openCampaign(page);
    await expect(page.getByText(/^GitHub's rate limit is used up\. Continues at \d/)).toBeVisible();
  });

  test("explains the pace of a big campaign", async ({ page, mocks }) => {
    campaignServer(mocks, "applying", Array.from({ length: 40 }, (_, i) =>
      target({ id: i + 1, repo_id: i + 1, status: "queued", has_diff: true }),
    ));
    await openCampaign(page);
    await expect(page.getByText(/about 140 PRs an hour/)).toBeVisible();
  });

  test("says so when no worker is running", async ({ page, mocks }) => {
    const server = campaignServer(mocks, "pending", [target()]);
    server.campaign.worker_seen = false;
    await openCampaign(page);
    await expect(page.getByText(/The background worker isn't running/)).toBeVisible();
    await expect(page.getByText(/keeps going/)).toHaveCount(0);
  });

  test("shows only the latest refusal", async ({ page, mocks }) => {
    const server = campaignServer(mocks, "applied", [
      target({ id: 1, ...ready }),
      target({ id: 2, repo_id: 2, status: "conflict", has_diff: true, error: "Oops" }),
    ]);
    mocks["POST /campaigns/7/apply"] = new Failure(503, "first refusal");
    mocks["POST /campaigns/7/retry"] = new Failure(403, "second refusal");
    await openCampaign(page);
    await page.getByRole("button", { name: "Open 1 PR" }).click();
    await expect(page.getByText("first refusal")).toBeVisible();
    await page.getByRole("button", { name: "Retry 1 failed" }).click();
    await expect(page.getByText("second refusal")).toBeVisible();
    await expect(page.getByText("first refusal")).toHaveCount(0);
    server.on("retry", "applying", [target({ id: 2, repo_id: 2, status: "opening", has_diff: true })]);
    await page.getByRole("button", { name: "Retry 1 failed" }).click();
    await expect(page.getByRole("progressbar")).toBeVisible();
    await expect(page.getByText("second refusal")).toHaveCount(0);
  });

  test("Stop keeps the opened PRs and offers the rest again", async ({ page, mocks }) => {
    const server = campaignServer(mocks, "applying", [
      target({ id: 1, ...opened(11) }),
      target({ id: 2, repo_id: 2, status: "queued", has_diff: true }),
    ]);
    server.on("stop", "stopped", [
      target({ id: 1, ...opened(11) }),
      target({ id: 2, repo_id: 2, status: "stopped", has_diff: true }),
    ]);
    await openCampaign(page);
    await page.getByRole("button", { name: "Stop", exact: true }).click();
    await expect(page.getByRole("button", { name: "Open 1 PR" })).toBeVisible();
    await expect(page.getByRole("link", { name: "PR #11" })).toBeVisible();
    await expect(page.getByRole("button", { name: "Stop", exact: true })).toHaveCount(0);
  });

  test("a stopped campaign is followed until its last PR is open", async ({ page, mocks }) => {
    const waiting = target({ id: 2, repo_id: 2, status: "stopped", has_diff: true });
    const server = campaignServer(mocks, "stopped", [target({ status: "opening", has_diff: true }), waiting]);
    await openCampaign(page);
    await expect(page.getByText("view diff").first()).toBeVisible();
    server.now("stopped", [target(opened(11)), waiting]);
    await expect(page.getByRole("link", { name: "PR #11" })).toBeVisible();
  });

  test("Retry failed tries only the failed repos again", async ({ page, mocks }) => {
    const failed = target({ id: 2, repo_id: 2, status: "conflict", has_diff: true, error: "GitHub answered 502: Bad gateway" });
    const server = campaignServer(mocks, "applied", [target({ id: 1, ...opened(11) }), failed]);
    server.on("retry", "applying", [
      target({ id: 1, ...opened(11) }),
      target({ id: 2, repo_id: 2, status: "queued", has_diff: true }),
    ]);
    await openCampaign(page);
    await expect(page.getByText("GitHub answered 502: Bad gateway")).toBeVisible();
    await page.getByRole("button", { name: "Retry 1 failed" }).click();
    await expect(page.getByText("GitHub answered 502: Bad gateway")).toHaveCount(0);
    expect(server.asked).toEqual(["retry"]);
  });

  test("loads a repo's diff when it is opened", async ({ page, mocks }) => {
    campaignServer(mocks, "dry-run-ok", [target(ready)]);
    await openCampaign(page);
    await page.getByText("view diff").click();
    await expect(page.getByText("actions/checkout@abc123")).toBeVisible();
  });

  test("a diff that can't be loaded says so", async ({ page, mocks }) => {
    campaignServer(mocks, "dry-run-ok", [target(ready)]);
    mocks["GET /campaigns/7/targets/1"] = new Failure(404, "campaign target not found");
    await openCampaign(page);
    await page.getByText("view diff").click();
    await expect(page.getByText("campaign target not found")).toBeVisible();
  });
});

test.describe("fixing one finding", () => {
  async function openFix(page: Page) {
    await page.goto("/");
    await page.getByTitle(/^Security —/).click();
    await page.getByRole("button", { name: "Fix ▸" }).first().click();
    return page.getByRole("dialog", { name: "How to fix" });
  }

  test("waits for the diff, then for the PR", async ({ page, mocks }) => {
    const server = campaignServer(mocks, "pending", []);
    server.on("create", "pending", [target()]);
    server.on("apply", "applying", [target({ status: "queued", has_diff: true })]);
    const dialog = await openFix(page);
    await dialog.getByRole("button", { name: "Preview fix" }).click();
    await expect(dialog.getByRole("button", { name: "Working out the change…" })).toBeDisabled();

    server.now("dry-run-ok", [target(ready)]);
    await expect(dialog.getByText("actions/checkout@abc123")).toBeVisible();
    await dialog.getByRole("button", { name: "Open fix PR" }).click();
    await expect(dialog.getByRole("button", { name: "Opening PR…" })).toBeDisabled();

    server.now("applied", [target(opened(11))]);
    await expect(dialog.getByRole("link", { name: "PR #11 opened" })).toBeVisible();
    expect(server.asked).toEqual(["create", "apply"]);
  });

  test("a failed preview is retried in the same campaign", async ({ page, mocks }) => {
    const server = campaignServer(mocks, "pending", []);
    server.on("create", "failed", [target({ status: "failed", error: "GitHub answered 500: Oops" })]);
    server.on("retry", "pending", [target()]);
    const dialog = await openFix(page);
    await dialog.getByRole("button", { name: "Preview fix" }).click();
    await expect(dialog.getByText("GitHub answered 500: Oops")).toBeVisible();
    await dialog.getByRole("button", { name: "Try again" }).click();
    server.now("dry-run-ok", [target(ready)]);
    await expect(dialog.getByRole("button", { name: "Open fix PR" })).toBeVisible();
    expect(server.asked).toEqual(["create", "retry"]);
  });

  test("a PR that couldn't be opened can be tried again", async ({ page, mocks }) => {
    const server = campaignServer(mocks, "pending", []);
    server.on("create", "dry-run-ok", [target(ready)]);
    server.on("apply", "failed", [target({ status: "conflict", has_diff: true, error: "GitHub answered 502: Bad gateway" })]);
    server.on("retry", "applied", [target(opened(11))]);
    const dialog = await openFix(page);
    await dialog.getByRole("button", { name: "Preview fix" }).click();
    await dialog.getByRole("button", { name: "Open fix PR" }).click();
    await expect(dialog.getByText("GitHub answered 502: Bad gateway")).toBeVisible();
    await dialog.getByRole("button", { name: "Try again" }).click();
    await expect(dialog.getByRole("link", { name: "PR #11 opened" })).toBeVisible();
  });

  test("a diff that didn't load can be loaded again", async ({ page, mocks }) => {
    const server = campaignServer(mocks, "pending", []);
    server.on("create", "dry-run-ok", [target(ready)]);
    const healthy = mocks["GET /campaigns/7/targets/1"];
    mocks["GET /campaigns/7/targets/1"] = new Failure(404, "campaign target not found");
    const dialog = await openFix(page);
    await dialog.getByRole("button", { name: "Preview fix" }).click();
    await expect(dialog.getByText("campaign target not found")).toBeVisible();
    await expect(dialog.getByRole("button", { name: "Open fix PR" })).toHaveCount(0); // nobody saw the change
    mocks["GET /campaigns/7/targets/1"] = healthy;
    await dialog.getByRole("button", { name: "Load the diff again" }).click();
    await expect(dialog.getByRole("button", { name: "Open fix PR" })).toBeVisible();
  });

  test("nothing to change is not an error", async ({ page, mocks }) => {
    const server = campaignServer(mocks, "pending", []);
    server.on("create", "dry-run-ok", [target({ status: "dry-run-ok" })]);
    const dialog = await openFix(page);
    await dialog.getByRole("button", { name: "Preview fix" }).click();
    await expect(dialog.getByText(/Nothing to change in this repo/)).toBeVisible();
    await expect(dialog.getByRole("button", { name: /Open|Try again/ })).toHaveCount(0);
  });

  test("keeps saying so while the server can't be reached", async ({ page, mocks }) => {
    const server = campaignServer(mocks, "pending", []);
    server.on("create", "pending", [target()]);
    const dialog = await openFix(page);
    const healthy = mocks["GET /campaigns/7"];
    mocks["GET /campaigns/7"] = new Failure(403, "nope");
    await dialog.getByRole("button", { name: "Preview fix" }).click();
    await expect(dialog.getByText(/Can't get the latest progress/)).toBeVisible();
    server.now("dry-run-ok", [target(ready)]);
    mocks["GET /campaigns/7"] = healthy;
    await expect(dialog.getByRole("button", { name: "Open fix PR" })).toBeVisible();
    await expect(dialog.getByText(/Can't get the latest progress/)).toHaveCount(0);
  });
});

test("a fix campaign from the radar follows preview and PRs", async ({ page, mocks }) => {
  const server = campaignServer(mocks, "pending", []);
  server.on("create", "pending", [target({ id: 1, ...ready }), target({ id: 2, repo_id: 2 })]);
  server.on("apply", "applying", [
    target({ id: 1, status: "opening", has_diff: true }),
    target({ id: 2, repo_id: 2, status: "queued", has_diff: true }),
  ]);
  await page.goto("/");
  await page.getByTitle(/^Radar —/).click();
  await page.getByRole("main").getByRole("button", { name: "Fix" }).first().click();
  const dialog = page.getByRole("dialog");
  await dialog.getByRole("button", { name: "Preview changes" }).click();
  await expect(dialog.getByRole("progressbar")).toHaveAttribute("aria-valuetext", "Previewed 1 of 2 repos");
  await expect(dialog.getByRole("button", { name: /^Open/ })).toHaveCount(0);

  server.now("dry-run-ok", [target({ id: 1, ...ready }), target({ id: 2, repo_id: 2, ...ready })]);
  await dialog.getByRole("button", { name: "Open 2 PRs" }).click();
  await expect(dialog.getByRole("progressbar")).toHaveAttribute("aria-valuetext", "Opening PRs: 0 of 2 done");
  await expect(dialog.getByText("It keeps going if you close this. Follow it on the Campaigns tab.")).toBeVisible();

  server.now("applied", [
    target({ id: 1, ...opened(11) }),
    target({ id: 2, repo_id: 2, status: "conflict", has_diff: true, error: "GitHub answered 502: Bad gateway" }),
  ]);
  await expect(dialog.getByText("1 PR opened, 1 failed")).toBeVisible();
  await expect(dialog.getByRole("button", { name: "Retry 1 failed" })).toBeVisible();
});

test("a preview is dropped when the repos it was made for change", async ({ page, mocks }) => {
  const server = campaignServer(mocks, "pending", []);
  server.on("create", "dry-run-ok", [target(ready)]);
  await page.clock.install();
  await page.goto("/");
  await page.getByTitle(/^Policy —/).click();
  await page.getByRole("button", { name: "Pin the fleet" }).click();
  const dialog = page.getByRole("dialog");
  await dialog.getByRole("button", { name: "Preview changes" }).click();
  await expect(dialog.getByRole("button", { name: "Open 1 PR" })).toBeVisible();

  const before = mocks["POST /policy/simulate"] as SimulationReport;
  const by_rule = before.by_rule.map((rule) => ({ ...rule, fixable_repo_ids: [1, 2] }));
  mocks["POST /policy/simulate"] = { ...before, by_rule };
  // Coming back online loads anything older than ten seconds again.
  await page.clock.fastForward(11_000);
  await page.evaluate(() => ["offline", "online"].forEach((e) => window.dispatchEvent(new Event(e))));
  await expect(dialog.getByText("2 repos")).toBeVisible();
  await expect(dialog.getByRole("button", { name: /^Open/ })).toHaveCount(0);
  await expect(dialog.getByRole("button", { name: "Preview changes" })).toBeVisible();
});

test("the campaign list keeps up with a running campaign", async ({ page, mocks }) => {
  const [row] = mocks["GET /campaigns"] as object[];
  mocks["GET /campaigns"] = [{ ...row, status: "applying", opened: 0 }];
  await page.goto("/");
  await page.getByTitle(/^Campaigns —/).click();
  await expect(page.getByText("Opening PRs", { exact: true })).toBeVisible();
  mocks["GET /campaigns"] = [{ ...row, status: "applied", opened: 2 }];
  await expect(page.getByText("Applied", { exact: true })).toBeVisible({ timeout: 10_000 });
});
