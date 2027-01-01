import type { Page } from "@playwright/test";
import { expect, openApp, test } from "../fixtures";
import { shownLibTile } from "../ui";

// A dialog asked for on a full-screen page must open above that page, not
// behind it. Playwright's click fails when something else covers the button.
test.use({ freshLibrary: true });

const manager = (page: Page) => page.locator(".library-manager");
const confirm = (page: Page) => page.getByRole("alertdialog");

test("delete forever and empty bin confirm on top of the full-screen bin", async ({ page }) => {
  await openApp(page);
  const list = await (await page.request.get("/api/images?limit=2")).json();
  for (const img of list.images) await page.request.delete(`/api/images/${img.id}`);
  await page.reload();
  await page.getByRole("button", { name: /^Recycle bin/ }).click();

  await manager(page).locator(".bin-purge").first().click();
  await confirm(page).getByRole("button", { name: "Cancel" }).click();
  await expect(confirm(page)).toHaveCount(0);

  await manager(page).getByRole("button", { name: "Empty bin" }).click();
  await expect(confirm(page)).toBeVisible();
  // Escape answers the dialog only; the page underneath stays.
  await page.keyboard.press("Escape");
  await expect(confirm(page)).toHaveCount(0);
  await expect(manager(page)).toBeVisible();

  await manager(page).getByRole("button", { name: "Empty bin" }).click();
  await confirm(page).getByRole("button", { name: "Empty bin" }).click();
  await expect(manager(page).locator(".bin-purge")).toHaveCount(0);
});

test("record and draft dialogs open on top of the full-screen manager", async ({ page }) => {
  await openApp(page);
  await page.getByRole("button", { name: "Manage fullscreen" }).click();

  await manager(page).getByRole("tab", { name: /^History/ }).click();
  await manager(page).getByRole("button", { name: "Duplicate as new record" }).first().click();
  const record = page.locator(".import-modal");
  await record.getByRole("button", { name: "Cancel" }).click();
  await expect(record).toHaveCount(0);

  await manager(page).getByRole("tab", { name: /^Drafts/ }).click();
  await manager(page).getByRole("button", { name: /New draft/ }).first().click();
  const draft = page.locator(".draft-editor-modal");
  await draft.getByRole("button", { name: /library/i }).first().click();
  const picker = page.locator(".picker-overlay");
  await picker.locator(".manager-close").click();
  await expect(picker).toHaveCount(0);
  await draft.getByRole("button", { name: "Cancel" }).click();
  await expect(draft).toHaveCount(0);
  await expect(manager(page)).toBeVisible();
});

test("dialogs asked for inside the image viewer open on top of it", async ({ page }) => {
  await openApp(page);
  await (await shownLibTile(page, "poster-alps-4k.png")).click();
  const viewer = page.locator(".viewer-overlay");
  await viewer.getByRole("button", { name: "More", exact: true }).click();
  await page.getByRole("menuitem", { name: "Edit note & tags" }).click();
  const record = page.locator(".import-modal");
  await record.getByRole("button", { name: "Cancel" }).click();
  await expect(record).toHaveCount(0);
  await expect(viewer).toBeVisible();
});
