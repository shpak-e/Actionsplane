import type { Page } from "@playwright/test";
import { expect, test } from "./fixtures";
import { Failure, finding } from "./mocks";

/* Messages that claim something only when it is true. */

const openTab = async (page: Page, tab: string) => {
  await page.goto("/");
  await page.getByRole("complementary", { name: "Sections" }).getByTitle(new RegExp(`^${tab} —`)).click();
};

/** What the server answers when `evaluated` workflows were checked and `violating` broke the rule. */
const simulation = (evaluated: number, violating: number) => ({
  policy_rules: ["require_sha_pinned"],
  workflows_evaluated: evaluated,
  workflows_violating: violating,
  repos_violating: violating,
  // The server lists every selected rule, including those nothing breaks.
  by_rule: [
    {
      rule: "require_sha_pinned",
      workflows: violating,
      repos: violating,
      fix_operation: "pin-shas",
      fixable_repo_ids: violating ? [1] : [],
    },
  ],
  samples: [],
});

test("nothing checked is not reported as compliant", async ({ page, mocks }) => {
  mocks["POST /policy/simulate"] = simulation(0, 0);
  await openTab(page, "Policy");
  const main = page.getByRole("main");
  await expect(main.getByText("Nothing checked yet")).toHaveCount(1);

  await main.getByRole("button", { name: "Simulate policy" }).click();
  await expect(main.getByText("Nothing checked yet")).toHaveCount(2);
  await expect(main.getByText(/SHA-pinned ✓|already compliant/)).toHaveCount(0);
});

test("a compliant fleet is reported as compliant, with the number checked", async ({ page, mocks }) => {
  mocks["POST /policy/simulate"] = simulation(12, 0);
  await openTab(page, "Policy");
  const main = page.getByRole("main");
  await expect(main.getByText("Every action in the fleet is SHA-pinned")).toBeVisible();
  await expect(main.getByText("12 workflows checked")).toBeVisible();

  await main.getByRole("button", { name: "Simulate policy" }).click();
  await expect(main.getByText("Fleet is already compliant")).toBeVisible();
  await expect(main.getByText("breaks 0")).toHaveCount(0);

  // The answer was for the rules as they were, so changing one takes it away.
  await main.getByLabel("Require a top-level permissions block").uncheck();
  await expect(main.getByText("Fleet is already compliant")).toHaveCount(0);
});

test("going offline is not reported as nothing checked", async ({ page, context }) => {
  await page.goto("/");
  await expect(page.getByRole("main").getByText("main #128")).toBeVisible();
  await context.setOffline(true);
  await page.getByRole("complementary", { name: "Sections" }).getByTitle(/^Policy —/).click();
  await expect(page.getByText("Checking SHA-pin readiness…")).toBeVisible();
  await expect(page.getByText("Nothing checked yet")).toHaveCount(0);
});

test("a channel that can't be switched off says so", async ({ page, mocks }) => {
  mocks["PATCH /notifications/channels/41"] = new Failure(500, "the server said no");
  await openTab(page, "Settings");
  await page.getByRole("button", { name: "Disable" }).click();
  await expect(page.getByRole("main").getByRole("alert")).toContainText("the server said no");
});

test("workflows that fail to load are not reported as missing", async ({ page, mocks }) => {
  mocks["GET /repos/1/workflows"] = new Failure(403, "no access");
  await openTab(page, "Runs");
  await page.getByTitle("demo-org/payments-api").first().click();
  await expect(page.locator(".wf-list")).toHaveText("couldn’t load workflows");
});

test("a failed role lookup is not reported as having no token", async ({ page, mocks }) => {
  mocks["GET /access/me"] = new Failure(502, "bad gateway");
  await openTab(page, "Settings");
  await page.getByRole("button", { name: "API access" }).click();
  await expect(page.getByRole("main")).toContainText("bad gateway");
  await expect(page.getByText("You are currently")).toHaveCount(0);
});

test("a simulation offers a fix only for the rules that something breaks", async ({ page, mocks }) => {
  const report = simulation(12, 3);
  report.by_rule.push({
    rule: "require_permissions",
    workflows: 0,
    repos: 0,
    fix_operation: "set-permissions",
    fixable_repo_ids: [],
  });
  mocks["POST /policy/simulate"] = report;
  await openTab(page, "Policy");
  const main = page.getByRole("main");
  await main.getByRole("button", { name: "Simulate policy" }).click();
  await expect(main.getByText("breaks nothing")).toBeVisible();
  await expect(main.getByRole("button", { name: /^Fix/ })).toHaveCount(1);
});

test("a simulation needs at least one rule", async ({ page }) => {
  await openTab(page, "Policy");
  const main = page.getByRole("main");
  await main.getByLabel("Require SHA-pinned actions").uncheck();
  await main.getByLabel("Require a top-level permissions block").uncheck();
  await main.getByLabel("Disallowed triggers").fill(" , ");
  await expect(main.getByRole("button", { name: "Simulate policy" })).toBeDisabled();
});

test("the button says whether the app can make the fix", async ({ page, mocks }) => {
  const items = [finding, { ...finding, id: 502, finding_type: "dangerous_secret_flow", message: "a secret leaks" }];
  mocks["GET /findings"] = { items, total: items.length };
  await openTab(page, "Security");
  const row = (text: string) => page.getByRole("main").getByRole("row").filter({ hasText: text });
  await expect(row(finding.message).getByRole("button", { name: /fix/i })).toHaveText("Fix ▸");
  await expect(row("a secret leaks").getByRole("button", { name: /fix/i })).toHaveText("How to fix");
});

test.describe("copying a new token", () => {
  const SECRET = "ap_shown-only-once";
  const createToken = async (page: Page, mocks: Record<string, unknown>) => {
    mocks["GET /access/tokens"] = [];
    mocks["POST /access/tokens"] = { token: { id: 62, name: "ci", role: "operator" }, secret: SECRET };
    await openTab(page, "Settings");
    await page.getByRole("button", { name: "API access" }).click();
    await page.getByPlaceholder(/^Token name/).fill("ci");
    await page.getByRole("button", { name: "Create token" }).click();
    await expect(page.getByText(SECRET)).toBeVisible();
  };

  test("says Copied once it is on the clipboard", async ({ page, mocks, context }) => {
    await context.grantPermissions(["clipboard-read", "clipboard-write"]);
    await createToken(page, mocks);
    await page.getByRole("button", { name: "Copy" }).click();
    await expect(page.getByRole("button", { name: "Copied" })).toBeVisible();
    expect(await page.evaluate(() => navigator.clipboard.readText())).toBe(SECRET);
  });

  // Browsers have no clipboard on plain-HTTP addresses other than localhost, or can refuse it.
  for (const [why, clipboard] of [
    ["missing", "undefined"],
    ["refused", "{ writeText: () => Promise.reject(new Error('refused')) }"],
  ]) {
    test(`with the clipboard ${why}, selects the token instead`, async ({ page, mocks }) => {
      await page.addInitScript(
        `Object.defineProperty(navigator, "clipboard", { value: ${clipboard} })`,
      );
      await createToken(page, mocks);
      await page.getByRole("button", { name: "Copy" }).click();
      await expect(page.getByText(/press Ctrl\+C/)).toBeVisible();
      await expect(page.getByRole("button", { name: "Copied" })).toHaveCount(0);
      expect(await page.evaluate(() => getSelection()?.toString())).toBe(SECRET);
    });
  }
});
