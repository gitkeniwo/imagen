import type { Page, Route } from "@playwright/test";
import { expect, openApp, test } from "../fixtures";
import { dropNewFiles, holdRequests } from "../uploads";

// The upload tray: progress, partial failure and retry, cancel, and the
// leave-page guard. Changes the library: every test starts from a fresh copy.
test.use({ freshLibrary: true });

const PANEL = "aside.side-panel .side-scroll";
const IMPORT = "**/api/images/import";

test.beforeEach(async ({ page }) => {
  await openApp(page);
});

const tray = (page: Page) => page.locator(".upload-tray");
const rows = (page: Page) => tray(page).locator(".upload-row");

/** Whether closing or reloading the page would ask first. */
const guarded = (page: Page) =>
  page.evaluate(() => {
    const event = new Event("beforeunload", { cancelable: true });
    window.dispatchEvent(event);
    return event.defaultPrevented;
  });

async function names(page: Page, q: string): Promise<string[]> {
  const body = await (await page.request.get(`/api/images?limit=50&q=${q}`)).json();
  return body.images.map((i: { filename: string }) => i.filename);
}

test("a slow import goes up one file at a time, guards the page and fades out", async ({ page }) => {
  expect(await guarded(page)).toBe(false);
  const held = await holdRequests(page, IMPORT);
  await dropNewFiles(page, PANEL, ["up-1.png", "up-2.png", "up-3.png"]);

  await expect(tray(page)).toContainText("Uploading 0 / 3");
  expect(await guarded(page)).toBe(true);
  // Collapsed by default; one request in flight at a time.
  await expect(rows(page)).toHaveCount(0);
  await tray(page).getByRole("button", { name: "Show upload list" }).click();
  await expect(rows(page)).toHaveCount(3);
  await expect(rows(page).filter({ hasText: "Waiting" })).toHaveCount(2);
  expect(held.count()).toBe(1);

  await held.next();
  await expect(tray(page)).toContainText("Uploading 1 / 3");
  await expect(rows(page).filter({ hasText: "Done" })).toHaveCount(1);
  await held.next();
  await held.next();

  await expect(tray(page)).toContainText("Imported 3");
  expect(await guarded(page)).toBe(false);
  await expect(tray(page)).toHaveCount(0, { timeout: 8_000 });
  // The tray reported it, so no toast repeats it; Finder's order is kept.
  await expect(page.locator(".toast-stack")).not.toContainText("Imported");
  expect(await names(page, "up-")).toEqual(["up-1.png", "up-2.png", "up-3.png"]);
});

test("one failed file leaves the others alone and can be retried", async ({ page }) => {
  let seen = 0;
  await page.route(IMPORT, async (route: Route) => {
    if (++seen === 2) return route.fulfill({ status: 500, json: { detail: "boom" } });
    await route.continue();
  });
  await dropNewFiles(page, PANEL, ["fail-1.png", "fail-2.png", "fail-3.png"]);

  // A failure shows the tray at once and keeps it.
  await expect(tray(page)).toContainText("Imported 2 · 1 failed");
  await page.waitForTimeout(4_500);
  await expect(tray(page)).toBeVisible();
  expect(await guarded(page)).toBe(false);
  expect(await names(page, "fail-")).toHaveLength(2);

  await tray(page).getByRole("button", { name: "Show upload list" }).click();
  const failed = rows(page).filter({ hasText: "Failed" });
  await expect(failed).toHaveCount(1);
  await failed.getByRole("button", { name: "Retry", exact: true }).click();
  await expect(tray(page)).toContainText("Imported 3");
  await expect(tray(page)).toHaveCount(0, { timeout: 8_000 });
  expect(await names(page, "fail-")).toHaveLength(3);
});

test("failed files can be dismissed", async ({ page }) => {
  await page.route(IMPORT, (route) => route.abort("connectionfailed"));
  await dropNewFiles(page, PANEL, ["gone-1.png"]);
  await expect(tray(page)).toContainText("1 failed");
  await tray(page).getByRole("button", { name: "Dismiss" }).click();
  await expect(tray(page)).toHaveCount(0);
});

test("cancelling drops what has not uploaded", async ({ page }) => {
  const held = await holdRequests(page, IMPORT);
  await dropNewFiles(page, PANEL, ["stop-1.png", "stop-2.png", "stop-3.png"]);
  await expect(tray(page)).toContainText("Uploading 0 / 3");
  await held.next();
  await expect(tray(page)).toContainText("Uploading 1 / 3");
  await tray(page).getByRole("button", { name: "Cancel rest" }).click();

  await expect(tray(page)).toContainText("Imported 1 · 2 cancelled");
  expect(await guarded(page)).toBe(false);
  await expect(tray(page)).toHaveCount(0, { timeout: 8_000 });
  // Upload order is back to front, so the last file is the one that made it.
  expect(await names(page, "stop-")).toEqual(["stop-3.png"]);
});

test("reference images fill in drop order after a slow upload, in their own workspace", async ({ page }) => {
  const held = await holdRequests(page, "**/api/images");
  await dropNewFiles(page, ".main-col .composer-card, .main-col .tray", ["ref-1.png", "ref-2.png"]);
  await expect(tray(page)).toContainText("Uploading 0 / 2");
  await held.next();
  await held.next();
  await expect(tray(page)).toContainText("Uploaded 2");
  const chips = page.locator(".main-col .tray .chip img");
  await expect(chips).toHaveCount(2);
  await expect(chips.nth(0)).toHaveAttribute("alt", /ref-1/);
  await expect(chips.nth(1)).toHaveAttribute("alt", /ref-2/);
});

test("the row of the file being sent shows how far it is", async ({ page, browserName }) => {
  test.skip(browserName !== "chromium", "upload throttling needs CDP");
  const cdp = await page.context().newCDPSession(page);
  await cdp.send("Network.enable");
  await cdp.send("Network.emulateNetworkConditions", {
    offline: false,
    latency: 0,
    downloadThroughput: -1,
    uploadThroughput: 400 * 1024,
  });
  await dropNewFiles(page, PANEL, ["big.png"], 700);
  await tray(page).getByRole("button", { name: "Show upload list" }).click();
  const state = rows(page).locator(".upload-state");
  await expect(state).toHaveText(/^[1-9]\d?%$/);
  await expect(tray(page).getByRole("progressbar")).toHaveAttribute("aria-valuenow", /^[1-9]\d?$/);
  await expect(tray(page)).toContainText("Imported 1", { timeout: 20_000 });
});
