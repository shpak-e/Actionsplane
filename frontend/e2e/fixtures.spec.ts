import { test } from "./fixtures";

// `test.fail` passes only when the test fails, so these prove that the checks in fixtures.ts still
// catch what they're meant to. Without them, a broken check would look the same as a clean app.

test.fail("a request with no mock fails the test", async ({ page }) => {
  await page.goto("/");
  await page.evaluate(() => fetch("/api/v1/nobody-mocked-this").catch(() => {}));
});

test.fail("an uncaught error in the app fails the test", async ({ page }) => {
  await page.goto("/");
  const thrown = page.waitForEvent("pageerror");
  await page.evaluate(() => {
    setTimeout(() => {
      throw new Error("deliberate");
    });
  });
  await thrown;
});
