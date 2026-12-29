import { expect, test } from "./fixtures";

// The checks in fixtures.ts are only worth something if they notice problems. These tests cause one
// on purpose, look at what was reported, then clear it so that the test itself can pass.

test("a request with no mock is reported", async ({ page, problems, baseURL }) => {
  await page.goto("/");
  await page.evaluate(() => fetch("/api/v1/nobody-mocked-this").catch(() => {}));
  expect(problems.splice(0)).toEqual([
    `request with no mock: GET ${baseURL}/api/v1/nobody-mocked-this`,
  ]);
});

test("an uncaught error in the app is reported", async ({ page, problems }) => {
  await page.goto("/");
  await page.evaluate(() => {
    setTimeout(() => {
      throw new Error("deliberate");
    });
  });
  await expect.poll(() => problems).toEqual(["uncaught error: deliberate"]);
  problems.splice(0);
});

test("a new tab can't reach another site", async ({ page, problems }) => {
  await page.goto("/");
  // Nothing listens on this port, so nothing is contacted even if the check breaks.
  await page.evaluate(() => void window.open("http://localhost:9/", "_blank"));
  await expect.poll(() => problems).toEqual(["request with no mock: GET http://localhost:9/"]);
  problems.splice(0);
});

// `test.fail` passes only when the test fails, which here can only come from the check at the end.
test.fail("a reported problem fails the test", ({ problems }) => {
  problems.push("deliberate");
});
