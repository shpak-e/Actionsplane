import { expect, test } from "./fixtures";

/**
 * Every tab, its heading, and text that appears only once its data has loaded: one per panel that
 * fetches its own. Docs is static, so it lists its own text.
 */
const TABS = [
  { tab: "Runs", heading: "Workflow runs", shows: ["#128"] },
  { tab: "Pipelines", heading: "Pipelines", shows: ["ci → deploy"] },
  { tab: "Cost", heading: "Cost & time", shows: ["nightly-build"] },
  { tab: "Security", heading: "Security posture", shows: ["actions/checkout@v4 is not pinned", "Open findings"] },
  { tab: "Drift", heading: "Workflow drift", shows: [".github/workflows/release.yml"] },
  { tab: "Radar", heading: "Deprecation radar", shows: ["ubuntu-22.04"] },
  { tab: "Advisories", heading: "Advisory watch", shows: ["GHSA-aaaa-bbbb-cccc"] },
  { tab: "Policy", heading: "Policy readiness", shows: ["use unpinned actions", "Requiring checks"] },
  { tab: "Campaigns", heading: "Campaigns", shows: ["Pin all actions"] },
  { tab: "Activity", heading: "Activity", shows: ["campaign:7"] },
  { tab: "Settings", heading: "Settings", shows: ["Platform alerts"] },
  { tab: "Docs", heading: "Documentation", shows: ["What ActionsPlane is"] },
];

test("every tab opens and shows its data", async ({ page }) => {
  await page.goto("/");
  const main = page.getByRole("main");
  await expect(main.getByRole("heading", { name: "Overview" })).toBeVisible();
  await expect(main.getByText("main #128")).toBeVisible();
  await expect(page.getByTitle(/^Live —/)).toBeVisible();

  const rail = page.getByRole("complementary", { name: "Sections" });
  // A new tab has to be added to the list above.
  await expect(rail.locator("nav").getByRole("button")).toHaveCount(TABS.length);

  for (const { tab, heading, shows } of TABS) {
    await test.step(tab, async () => {
      await rail.getByTitle(new RegExp(`^${tab} —`)).click();
      await expect(main.getByRole("heading", { name: heading, exact: true, level: 2 })).toBeVisible();
      for (const text of shows) await expect(main.getByText(text).first()).toBeVisible();
      await expect(main.getByText("Couldn’t load")).toHaveCount(0);
    });
  }
});
