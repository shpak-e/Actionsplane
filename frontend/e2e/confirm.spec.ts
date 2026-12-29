import type { Page } from "@playwright/test";
import { expect, test } from "./fixtures";
import { Failure } from "./mocks";

/** Every write the app sends, as "METHOD /path". The two POSTs that only read don't count. */
function recordWrites(page: Page) {
  const writes: string[] = [];
  page.on("request", (r) => {
    const call = `${r.method()} ${new URL(r.url()).pathname.replace("/api/v1", "")}`;
    if (r.method() !== "GET" && !["POST /events/ticket", "POST /policy/simulate"].includes(call)) {
      writes.push(call);
    }
  });
  return writes;
}

const openTab = async (page: Page, tab: string) => {
  await page.goto("/");
  await page.getByRole("complementary", { name: "Sections" }).getByTitle(new RegExp(`^${tab} —`)).click();
};

const openSettings = async (page: Page, section: string) => {
  await openTab(page, "Settings");
  await page.getByRole("main").getByRole("button", { name: section }).click();
};

const token = {
  id: 61,
  name: "deploy-bot",
  role: "operator",
  prefix: "ap_12345",
  created_at: "2026-01-01T00:00:00Z",
  created_by: "env:operate",
};

/** The actions that need a confirmation, and what each dialog has to say. */
const ACTIONS = [
  {
    what: "removing an alert channel",
    open: (page: Page) => openSettings(page, "Notifications"),
    button: "Remove",
    title: 'Remove "Platform alerts"?',
    says: "stop going to this channel",
    confirm: "Remove channel",
    write: "DELETE /notifications/channels/41",
  },
  {
    what: "revoking a token",
    open: (page: Page) => openSettings(page, "API access"),
    button: "Revoke",
    title: 'Revoke "deploy-bot"?',
    says: "can't be undone",
    confirm: "Revoke token",
    write: "DELETE /access/tokens/61",
  },
  {
    what: "removing a repository",
    open: (page: Page) => openSettings(page, "Repositories"),
    button: "Remove",
    title: "Remove demo-org/payments-api?",
    says: "stops tracking its open campaign pull requests",
    confirm: "Remove repository",
    write: "DELETE /repos/1",
  },
];

for (const { what, open, button, title, says, confirm, write } of ACTIONS) {
  test(`${what} asks first`, async ({ page, mocks }) => {
    mocks["GET /access/tokens"] = [token];
    mocks[write] = new Failure(500, "the server said no");
    const writes = recordWrites(page);
    await open(page);

    const start = page.getByRole("main").getByRole("button", { name: button, exact: true }).first();
    const dialog = page.getByRole("dialog", { name: title });
    await start.click();
    await expect(dialog).toContainText(says);

    // Cancel is the safe default, so a stray Enter changes nothing.
    await expect(dialog.getByRole("button", { name: "Cancel" })).toBeFocused();
    await page.keyboard.press("Enter");
    await expect(dialog).toBeHidden();
    await expect(start).toBeFocused();

    await start.click();
    await page.keyboard.press("Escape");
    await expect(dialog).toBeHidden();
    expect(writes).toEqual([]);

    // A failure stays on screen, and trying again works.
    await start.click();
    await dialog.getByRole("button", { name: confirm }).click();
    await expect(dialog).toContainText("the server said no");
    mocks[write] = {};
    await dialog.getByRole("button", { name: confirm }).click();
    await expect(dialog).toBeHidden();
    expect(writes).toEqual([write, write]);
  });
}

test("requiring a check across repositories shows the exact name and repos first", async ({ page, mocks }) => {
  let sent: unknown;
  mocks["POST /governance/require-check"] = (request: { postDataJSON(): unknown }) => {
    sent = request.postDataJSON();
    return {
      check: "unit tests",
      results: [
        { repo_id: 1, repo: "demo-org/payments-api", status: "required", ruleset_id: 5 },
        { repo_id: 2, repo: "demo-org/web-app", status: "error", detail: "GitHub returned 422" },
      ],
    };
  };
  const writes = recordWrites(page);
  await openTab(page, "Policy");

  const name = page.getByRole("textbox", { name: "Check name" });
  const start = page.getByRole("button", { name: "Require across 2 repos" });
  await expect(name).toHaveValue("");
  await expect(start).toBeDisabled();

  await name.fill(" unit tests ");
  await start.click();
  const dialog = page.getByRole("dialog", { name: 'Require "unit tests" on 2 repositories?' });
  await expect(dialog.getByRole("listitem")).toHaveText(["demo-org/payments-api", "demo-org/web-app"]);
  await expect(dialog).toContainText("blocks every change");
  await dialog.getByRole("button", { name: "Cancel" }).click();
  await expect(dialog).toBeHidden();
  expect(writes).toEqual([]);

  await start.click();
  await dialog.getByRole("button", { name: "Require check" }).click();
  await expect(dialog).toBeHidden();
  expect(sent).toEqual({ check: "unit tests", repo_ids: [1, 2] });

  // The result keeps naming the check that was required, whatever is typed next.
  await name.fill("something else");
  const main = page.getByRole("main");
  await expect(main).toContainText("Required unit tests on 1 of 2 repos.");

  // Asking again and cancelling keeps it: nowhere else says which repositories failed, and why.
  await start.click();
  await page.keyboard.press("Escape");
  await expect(main).toContainText("GitHub returned 422");
});

test("a check that may have been applied to some repositories says so", async ({ page, mocks }) => {
  mocks["POST /governance/require-check"] = new Failure(504, "504 Gateway Time-out");
  await openTab(page, "Policy");
  await page.getByRole("textbox", { name: "Check name" }).fill("build");
  await page.getByRole("button", { name: "Require across 2 repos" }).click();
  const dialog = page.getByRole("dialog");
  await dialog.getByRole("button", { name: "Require check" }).click();
  await expect(dialog.getByRole("alert")).toContainText("may already have been changed");
  await dialog.getByRole("button", { name: "Cancel" }).click();
  await expect(page.getByRole("main").getByRole("alert")).toContainText("504 Gateway Time-out");
});

test("the dialog stays until a running action has finished", async ({ page, mocks }) => {
  let finish = () => {};
  mocks["DELETE /repos/1"] = () =>
    new Promise((resolve) => {
      finish = () => resolve(new Failure(500, "the server said no"));
    });
  await openSettings(page, "Repositories");
  await page.getByRole("main").getByRole("button", { name: "Remove", exact: true }).first().click();
  const dialog = page.getByRole("dialog");
  await dialog.getByRole("button", { name: "Remove repository" }).click();
  await expect(dialog.getByRole("button", { name: "Removing…" })).toBeVisible();
  // Browsers let a page block only the first few Escapes.
  for (let i = 0; i < 6; i++) await page.keyboard.press("Escape");
  await expect(dialog).toBeVisible();
  finish();
  await expect(dialog).toContainText("the server said no");
});

test("with many repositories, the dialog fits the screen and Cancel is still the default", async ({ page, mocks }) => {
  await page.setViewportSize({ width: 390, height: 640 });
  mocks["GET /repos"] = Array.from({ length: 60 }, (_, i) => ({
    id: i + 1,
    owner: "demo-org",
    name: `a-service-with-quite-a-long-repository-name-${i + 1}`,
    default_branch: "main",
    watched: true,
    archived: false,
  }));
  await openTab(page, "Policy");
  await page.getByRole("textbox", { name: "Check name" }).fill("build");
  await page.getByRole("button", { name: "Require across 60 repos" }).click();

  const dialog = page.getByRole("dialog", { name: 'Require "build" on 60 repositories?' });
  await expect(dialog).toBeInViewport({ ratio: 1 });
  await expect(dialog.getByRole("button", { name: "Require check" })).toBeInViewport({ ratio: 1 });
  await expect(dialog.getByRole("button", { name: "Cancel" })).toBeFocused();
});
