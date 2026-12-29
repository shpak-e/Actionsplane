import type { Request } from "@playwright/test";
import { expect, test } from "./fixtures";
import { Failure } from "./mocks";

/* What someone sees when the server wants a token, or has no repositories yet. */

/** Makes every call answer 401 unless it carries a token that is in `valid`. */
function requireToken(mocks: Record<string, unknown>, valid: Set<string>) {
  for (const [call, reply] of Object.entries(mocks)) {
    mocks[call] = (request: Request) =>
      valid.has(request.headers()["authorization"] ?? "")
        ? reply
        : new Failure(401, "missing or invalid API token");
  }
}

test.describe("without a saved token", () => {
  test.use({ token: "" });

  test("a server that needs a token shows one screen that asks for it", async ({ page, mocks }) => {
    requireToken(mocks, new Set(["Bearer good"]));
    await page.goto("/");
    await expect(page.getByRole("heading", { name: "Connect with a token" })).toBeVisible({ timeout: 1000 });
    await expect(page.getByText(/Couldn’t load|Repos tab|No repositories/)).toHaveCount(0);

    const input = page.getByLabel("API token");
    await expect(input).toBeFocused();
    await input.fill("bad");
    await page.keyboard.press("Enter");
    await expect(page.getByRole("alert")).toContainText("didn't accept that token");
    expect(await page.evaluate(() => localStorage.getItem("actionsplane.operate_token"))).toBeNull();

    await input.fill(" good ");
    await page.getByRole("button", { name: "Connect" }).click();
    await expect(page.getByRole("main").getByText("main #128")).toBeVisible();
  });

  test("a server that can't be reached is not blamed on the token", async ({ page, mocks }) => {
    requireToken(mocks, new Set());
    await page.goto("/");
    await page.getByLabel("API token").fill("good");
    mocks["GET /access/me"] = new Failure(502, "bad gateway");
    await page.getByRole("button", { name: "Connect" }).click();
    await expect(page.getByRole("alert")).toContainText("Couldn't check the token: bad gateway");
  });

  test("a browser that can't save the token says so", async ({ page, mocks }) => {
    requireToken(mocks, new Set(["Bearer good"]));
    await page.addInitScript(() => {
      Storage.prototype.setItem = () => {
        throw new DOMException("blocked", "SecurityError");
      };
    });
    await page.goto("/");
    await page.getByLabel("API token").fill("good");
    await page.getByRole("button", { name: "Connect" }).click();
    await expect(page.getByRole("alert")).toContainText("your browser blocked saving it");
  });

  test("a server that needs no token opens normally", async ({ page }) => {
    await page.goto("/");
    await expect(page.getByRole("main").getByText("main #128")).toBeVisible();
    await expect(page.getByText("To open fix PRs and run campaigns, set an operate token.")).toBeVisible();
  });
});

test("a token that is revoked while the app is open leads to the connect screen", async ({ page, mocks }) => {
  const valid = new Set(["Bearer e2e-token"]);
  requireToken(mocks, valid);
  await page.goto("/");
  await expect(page.getByRole("main").getByText("main #128")).toBeVisible();

  valid.clear();
  // Any tab that Home hasn't already loaded the data for.
  await page.getByRole("complementary", { name: "Sections" }).getByTitle(/^Cost —/).click();
  await expect(page.getByRole("heading", { name: "Connect with a token" })).toBeVisible();
  await expect(page.getByText("no longer accepts the saved token")).toBeVisible();

  // The same token works again, for example after the server's settings were corrected.
  valid.add("Bearer e2e-token");
  await page.getByLabel("API token").fill("e2e-token");
  await page.getByRole("button", { name: "Connect" }).click();
  await expect(page.getByRole("main").getByText("nightly-build")).toBeVisible();
});

test("live updates resume after connecting again with the same token", async ({ page, mocks }) => {
  const valid = new Set<string>();
  requireToken(mocks, valid);
  await page.goto("/");
  await expect(page.getByText("no longer accepts the saved token")).toBeVisible();
  valid.add("Bearer e2e-token");
  await page.getByLabel("API token").fill("e2e-token");
  await page.getByRole("button", { name: "Connect" }).click();
  await expect(page.getByTitle(/^Live —/)).toBeVisible();
});

test("a change refused for a revoked token leads to the connect screen", async ({ page, mocks }) => {
  const valid = new Set(["Bearer e2e-token"]);
  mocks["DELETE /notifications/channels/41"] = {};
  requireToken(mocks, valid);
  await page.goto("/");
  await page.getByRole("complementary", { name: "Sections" }).getByTitle(/^Settings —/).click();
  await page.getByRole("button", { name: "Remove" }).click();
  valid.clear();
  await page.getByRole("button", { name: "Remove channel" }).click();
  await expect(page.getByRole("heading", { name: "Connect with a token" })).toBeVisible();
});

test("a refused request shows its error at once", async ({ page, mocks }) => {
  let calls = 0;
  mocks["GET /metrics/fleet"] = () => {
    calls++;
    return new Failure(403, "operators only");
  };
  await page.goto("/");
  await page.getByRole("complementary", { name: "Sections" }).getByTitle(/^Cost —/).click();
  await expect(page.getByRole("main").getByText("operators only")).toBeVisible({ timeout: 900 });
  expect(calls).toBe(1);
});

test("with no repositories, the app links to where they are added", async ({ page, mocks }) => {
  mocks["GET /repos"] = [];
  await page.goto("/");
  const heading = page.getByRole("main").getByRole("heading", { name: "Repositories", exact: true });

  await page.getByText(/^No repositories yet/).getByRole("button", { name: "Settings → Repositories" }).click();
  await expect(heading).toBeVisible();

  await page.getByRole("complementary", { name: "Sections" }).getByTitle(/^Runs —/).click();
  await page.locator(".sidebar").getByRole("button", { name: "Settings → Repositories" }).click();
  await expect(heading).toBeVisible();
});

test("a repository list that fails to load is not reported as empty", async ({ page, mocks }) => {
  mocks["GET /repos"] = new Failure(403, "no access");
  await page.goto("/");
  await page.getByRole("complementary", { name: "Sections" }).getByTitle(/^Runs —/).click();
  await expect(page.locator(".sidebar")).toContainText("Couldn’t load repositories");
  await expect(page.getByText(/No repositories yet/)).toHaveCount(0);
});
