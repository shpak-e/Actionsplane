import type { Page } from "@playwright/test";
import type { RegressionCheck } from "../src/types";
import { expect, test } from "./fixtures";
import { Failure } from "./mocks";

const check: RegressionCheck = {
  id: 81,
  repo_id: 1,
  owner: "demo-org",
  name: "payments-api",
  pr_number: 42,
  title: "Upgrade the build",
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
      path: ".github/workflows/ci.yml",
      ref: "actions/checkout@v5",
      message: "`actions/checkout@v5` is tag-pinned; tags are mutable — pin to a full commit SHA.",
      accepted: null,
    },
  ],
};
const accepted = {
  accepted_by: "token:ci-admin",
  accepted_at: "2026-01-05T01:00:00Z",
  reason: "The vendor needs it",
};

const panel = (page: Page) =>
  page.getByRole("region", { name: "Pull requests that bring back a fixed problem" });

async function openSecurity(page: Page) {
  await page.goto("/");
  await page.getByTitle(/^Security —/).click();
}

async function openRepos(page: Page) {
  await page.goto("/");
  await page.getByTitle(/^Settings —/).click();
  await page.getByRole("main").getByRole("button", { name: "Repositories" }).click();
}

test("Security shows nothing about regressions when there are none", async ({ page }) => {
  await openSecurity(page);
  await expect(page.getByRole("main").getByText("Open findings")).toBeVisible();
  await expect(panel(page)).toHaveCount(0);
});

test("a blocked pull request is released by accepting its regression with a reason", async ({
  page,
  mocks,
}) => {
  let state: RegressionCheck = check;
  const sent: unknown[] = [];
  mocks["GET /regressions"] = () => {
    const now = state;
    // The worker finishes after the page has asked once.
    if (now.updating) state = { ...now, updating: false, conclusion: "success" };
    return [now];
  };
  mocks["POST /regressions/81/accept"] = (request: { postDataJSON(): unknown }) => {
    sent.push(request.postDataJSON());
    state = {
      ...check,
      updating: true,
      regressions: [{ ...check.regressions[0], accepted }],
    };
    return state;
  };
  await openSecurity(page);

  await expect(panel(page).getByText("Blocked")).toBeVisible();
  const link = panel(page).getByRole("link", { name: /demo-org\/payments-api#42/ });
  await expect(link).toHaveAttribute("href", check.url!);
  await expect(panel(page)).toContainText("actions/checkout@v5");

  await panel(page).getByRole("button", { name: "Accept" }).click();
  const dialog = page.getByRole("dialog", { name: "Accept this regression?" });
  await expect(dialog).toContainText("only in this pull request");
  const confirm = dialog.getByRole("button", { name: "Accept regression" });
  await expect(confirm).toBeDisabled();
  await dialog.getByLabel("Reason").fill("   ");
  await expect(confirm).toBeDisabled();
  await dialog.getByLabel("Reason").fill("The vendor needs it");
  await confirm.click();

  await expect(dialog).toBeHidden();
  expect(sent).toEqual([{ fingerprint: "f1", reason: "The vendor needs it" }]);
  await expect(panel(page)).toContainText("The vendor needs it");
  await expect(panel(page).getByRole("button", { name: "Accept" })).toHaveCount(0);
  await expect(panel(page).getByText("Accepted", { exact: true })).toBeVisible({ timeout: 10_000 });
});

test("a failed accept keeps the reason and says why", async ({ page, mocks }) => {
  mocks["GET /regressions"] = [check];
  mocks["POST /regressions/81/accept"] = new Failure(404, "this pull request no longer has that regression");
  await openSecurity(page);
  await panel(page).getByRole("button", { name: "Accept" }).click();
  const dialog = page.getByRole("dialog");
  await dialog.getByLabel("Reason").fill("because");
  await dialog.getByRole("button", { name: "Accept regression" }).click();
  await expect(dialog.getByRole("alert")).toContainText("no longer has that regression");
  await expect(dialog.getByLabel("Reason")).toHaveValue("because");
});

test("a warning, and a check that couldn't run, are told apart from a block", async ({ page, mocks }) => {
  mocks["GET /regressions"] = [
    { ...check, blocking: false, conclusion: "neutral" },
    {
      ...check,
      id: 82,
      pr_number: 43,
      title: null,
      url: null,
      conclusion: null,
      regressions: [],
      updating: true, // a failed check is always due again
      error: "GitHub answered 502: Bad Gateway",
    },
  ] satisfies RegressionCheck[];
  await openSecurity(page);
  await expect(panel(page).getByText("Warning", { exact: true })).toBeVisible();
  await expect(panel(page).getByText("Not checked")).toBeVisible();
  await expect(panel(page)).toContainText("GitHub answered 502: Bad Gateway. ActionsPlane keeps trying.");
  await expect(panel(page).getByText("Blocked")).toHaveCount(0);
});

test("a failure to load the list is not shown as no regressions", async ({ page, mocks }) => {
  mocks["GET /regressions"] = new Failure(403, "nope");
  await openSecurity(page);
  await expect(page.getByRole("main").getByText("nope")).toBeVisible();
});

test("a viewer sees regressions but can't accept them", async ({ page, mocks }) => {
  mocks["GET /access/me"] = { actor: "token:v", role: "viewer" };
  mocks["GET /regressions"] = [check];
  await openSecurity(page);
  await expect(panel(page).getByText("Blocked")).toBeVisible();
  await expect(panel(page).getByRole("button", { name: "Accept" })).toBeDisabled();
});

test("turning on blocking explains GitHub's own setting first", async ({ page, mocks }) => {
  const sent: unknown[] = [];
  const repos = mocks["GET /repos"] as { id: number; block_regressions: boolean }[];
  mocks["POST /repos/1/regression-blocking"] = (request: { postDataJSON(): { enabled: boolean } }) => {
    sent.push(request.postDataJSON());
    const saved = { ...repos[0], block_regressions: request.postDataJSON().enabled };
    mocks["GET /repos"] = [saved, repos[1]];
    return saved;
  };
  await openRepos(page);
  const row = page.getByRole("row", { name: /payments-api/ });
  await expect(row).toContainText("Warns");

  await row.getByRole("button", { name: "Block instead" }).click();
  const dialog = page.getByRole("dialog", { name: /^Block pull requests in demo-org\/payments-api/ });
  await expect(dialog).toContainText("ActionsPlane regression check");
  await expect(dialog).toContainText("choose your ActionsPlane GitHub App as its source");
  await expect(dialog).toContainText("while ActionsPlane is down");
  await expect(dialog.getByRole("link")).toHaveAttribute(
    "href",
    "https://github.com/demo-org/payments-api/settings/rules",
  );
  expect(sent).toEqual([]);
  await dialog.getByRole("button", { name: "Turn on blocking" }).click();

  await expect(row).toContainText("Blocks");
  await row.getByRole("button", { name: "Only warn" }).click();
  await expect(row).toContainText("Warns");
  expect(sent).toEqual([{ enabled: true }, { enabled: false }]);
});

test("a repository whose pull requests can't be checked says why", async ({ page, mocks }) => {
  const repos = mocks["GET /repos"] as object[];
  const why = "The GitHub App can't post checks.";
  mocks["GET /repos"] = [{ ...repos[0], regression_error: why }, repos[1]];
  await openRepos(page);
  await expect(page.getByRole("row", { name: /payments-api/ })).toContainText(`Not working: ${why}`);
  await expect(page.getByRole("row", { name: /web-app/ })).not.toContainText("Not working");
  await page.getByRole("row", { name: /payments-api/ }).getByRole("button", { name: "Block instead" }).click();
  await expect(page.getByRole("dialog")).toContainText(why);
});

test("choosing a repository shows only its pull requests", async ({ page, mocks }) => {
  mocks["GET /regressions"] = [check, { ...check, id: 90, repo_id: 2, name: "web-app", pr_number: 7 }];
  await openSecurity(page);
  await expect(panel(page)).toContainText("web-app#7");
  await expect(panel(page)).toContainText("payments-api#42");
  await page.getByRole("button", { name: "demo-org/web-app", exact: true }).click();
  await expect(panel(page)).toContainText("web-app#7");
  await expect(panel(page)).not.toContainText("payments-api#42");
});

test("Activity shows who accepted a regression and why", async ({ page, mocks }) => {
  mocks["GET /audit-log"] = [
    {
      id: 1,
      at: "2026-01-05T01:00:00Z",
      actor: "token:ci-admin",
      action: "regression.accept",
      target: "demo-org/payments-api#42",
      detail: { reason: "The vendor needs it", finding_type: "unpinned_action" },
    },
  ];
  await page.goto("/");
  await page.getByTitle(/^Activity —/).click();
  const main = page.getByRole("main");
  await expect(main).toContainText("token:ci-admin");
  await expect(main).toContainText("The vendor needs it");
});

test("removing a repository that blocks warns about GitHub's required check", async ({ page, mocks }) => {
  const repos = mocks["GET /repos"] as object[];
  mocks["GET /repos"] = [{ ...repos[0], block_regressions: true }];
  await openRepos(page);
  await page.getByRole("row", { name: /payments-api/ }).getByRole("button", { name: "Remove" }).click();
  await expect(page.getByRole("dialog")).toContainText("stop requiring the ActionsPlane regression check");
});
