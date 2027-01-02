import type { Page } from "@playwright/test";
import { contextMenu, expect, menuLabels, menuTitle, openApp, rightClick, test } from "../fixtures";
import { shownLibTile } from "../ui";

// Desktop implicit multi-select (Finder) and batch record editing. Changes
// records: every test starts from a fresh library copy.
test.use({ freshLibrary: true });

test.beforeEach(async ({ page }) => {
  await openApp(page);
});

const selectedTiles = (page: Page) => page.locator(".library-grid .lib-tile.selected");
const bar = (page: Page) => page.getByRole("toolbar", { name: "Apply to selected" });

type Img = { id: number; filename: string };

async function imageByName(page: Page, name: string): Promise<Img> {
  const body = await (await page.request.get(`/api/images?limit=200&q=${encodeURIComponent(name)}`)).json();
  const img = body.images.find((i: Img) => i.filename === name);
  expect(img, `image ${name}`).toBeTruthy();
  return img as Img;
}

async function latestRecord(page: Page, imageId: number) {
  return (await page.request.get(`/api/generations/by-output/${imageId}`)).json();
}

async function inputIds(page: Page, genId: number): Promise<number[]> {
  const g = await (await page.request.get(`/api/generations/${genId}`)).json();
  return g.inputs.map((i: Img) => i.id);
}

test("Cmd/Ctrl-click and Shift-click select without selection mode; a plain click and Esc clear", async ({ page }) => {
  const first = await shownLibTile(page, "poster-alps-4k.png");
  await first.click({ modifiers: ["ControlOrMeta"] });
  await expect(selectedTiles(page)).toHaveCount(1);
  const anchor = Number(await selectedTiles(page).first().getAttribute("data-index"));
  // No selection mode: tiles carry no checkboxes, the toolbar "Select" stays.
  await expect(page.locator(".library-grid .lib-tile.selecting")).toHaveCount(0);
  await expect(bar(page)).toContainText("1 selected");

  // Shift extends from the anchor through the clicked tile.
  const tiles = page.locator(".library-grid .lib-tile");
  await tiles.nth(3).click({ modifiers: ["Shift"] });
  const expected = Math.abs(3 - anchor) + 1;
  await expect(bar(page)).toContainText(`${expected} selected`);

  // Cmd/Ctrl-click a selected tile drops it.
  await tiles.nth(3).click({ modifiers: ["ControlOrMeta"] });
  await expect(bar(page)).toContainText(`${expected - 1} selected`);

  // A plain click with a selection only clears it — no viewer.
  await tiles.nth(5).click();
  await expect(selectedTiles(page)).toHaveCount(0);
  await expect(page.locator(".viewer-overlay")).toHaveCount(0);
  await expect(bar(page)).toHaveCount(0);

  // Esc clears too.
  await tiles.nth(1).click({ modifiers: ["ControlOrMeta"] });
  await expect(selectedTiles(page)).toHaveCount(1);
  await page.keyboard.press("Escape");
  await expect(selectedTiles(page)).toHaveCount(0);
});

test("Cmd/Ctrl+A selects the whole result", async ({ page }) => {
  const total = (await (await page.request.get("/api/images/ids?limit=1")).json()).total;
  await (await shownLibTile(page, "poster-alps-4k.png")).click({ modifiers: ["ControlOrMeta"] });
  await page.keyboard.press("ControlOrMeta+a");
  await expect(bar(page)).toContainText(`${total} selected`);
  // Not inside the search field.
  await page.keyboard.press("Escape");
  const search = page.getByPlaceholder("Search filename / tag…");
  await search.fill("x");
  await search.press("ControlOrMeta+a");
  await expect(bar(page)).toHaveCount(0);
});

test("the floating bar does not cover the last row", async ({ page }) => {
  await (await shownLibTile(page, "poster-alps-4k.png")).click({ modifiers: ["ControlOrMeta"] });
  await expect(bar(page)).toBeVisible();
  // Scroll to the very end: the last tile sits fully above the bar.
  await page.locator(".library-panel").press("End");
  await page.waitForTimeout(800);
  const lastTile = page.locator(".library-grid .lib-tile").last();
  const tileBox = (await lastTile.boundingBox())!;
  const barBox = (await bar(page).boundingBox())!;
  expect(tileBox.y + tileBox.height).toBeLessThanOrEqual(barBox.y + 1);
});

test("batch edit records: prompt append, inputs replace / append, images without records skipped", async ({ page }) => {
  const a = await imageByName(page, "poster-alps-4k.png");
  const bare = await imageByName(page, "texture-terrazzo.png");
  const input1 = await imageByName(page, "landscape-dunes.jpg");
  const before = await latestRecord(page, a.id);

  await (await shownLibTile(page, "poster-alps-4k.png")).click({ modifiers: ["ControlOrMeta"] });
  await (await shownLibTile(page, "texture-terrazzo.png")).click({ modifiers: ["ControlOrMeta"] });
  await rightClick(await shownLibTile(page, "texture-terrazzo.png"));
  expect(await menuTitle(page)).toBe("2 selected");
  await contextMenu(page).getByRole("menuitem", { name: "Edit records…" }).click();

  const dialog = page.getByRole("dialog", { name: "Edit records" });
  await expect(dialog).toContainText("1 images have no record and will be skipped.");
  // Prompt: append.
  await dialog.getByRole("button", { name: "Append", exact: true }).first().click();
  await dialog.getByRole("textbox", { name: "Prompt" }).fill("e2e-suffix");
  // Inputs: append one image dragged in from the library row type.
  await dialog.getByRole("button", { name: "Append", exact: true }).nth(1).click();
  await dialog.locator(".tray").evaluate((tray, row) => {
    const dt = new DataTransfer();
    dt.setData("application/x-imagen-image", JSON.stringify(row));
    for (const type of ["dragenter", "dragover", "drop"]) {
      tray.dispatchEvent(new DragEvent(type, { bubbles: true, cancelable: true, dataTransfer: dt }));
    }
  }, input1);
  await expect(dialog.locator(".tray img")).toHaveCount(1);

  await dialog.getByRole("button", { name: "Save 1" }).click();
  const confirm = page.getByRole("alertdialog").filter({ hasText: "will be skipped. Change the other 1 records?" });
  await confirm.getByRole("button", { name: "Save" }).click();
  await expect(page.locator(".toast-stack")).toContainText("Updated 1 records");

  const after = await latestRecord(page, a.id);
  expect(after.id).toBe(before.id);
  expect(after.prompt).toBe(`${before.prompt} e2e-suffix`);
  expect(after.model).toBe(before.model);
  const beforeInputs = before.inputs.map((i: Img) => i.id);
  const expectedInputs = beforeInputs.includes(input1.id) ? beforeInputs : [...beforeInputs, input1.id];
  expect(await inputIds(page, after.id)).toEqual(expectedInputs);
  expect(await latestRecord(page, bare.id)).toBeNull();

  // Replace: the same list on every record.
  await rightClick(await shownLibTile(page, "poster-alps-4k.png"));
  await contextMenu(page).getByRole("menuitem", { name: "Edit records…" }).click();
  const again = page.getByRole("dialog", { name: "Edit records" });
  await again.getByRole("button", { name: "Replace", exact: true }).nth(1).click();
  // Shared inputs seed the list; drop all but the new image.
  const chips = again.locator(".tray .chip");
  while ((await chips.count()) > 1) await chips.first().getByRole("button", { name: "Remove reference" }).click();
  await again.getByRole("button", { name: "Save 1" }).click();
  await page.getByRole("alertdialog").filter({ hasText: "will be skipped" }).getByRole("button", { name: "Save" }).click();
  await expect.poll(async () => (await inputIds(page, after.id)).length).toBe(1);
});

test("the selection bar moves the selection to the bin, and fits a narrow window", async ({ page }) => {
  const tiles = page.locator(".library-grid .lib-tile");
  const total = async () => (await (await page.request.get("/api/images?limit=1")).json()).total as number;
  const before = await total();
  await tiles.nth(0).click({ modifiers: ["ControlOrMeta"] });
  await tiles.nth(1).click({ modifiers: ["ControlOrMeta"] });
  const button = bar(page).getByRole("button", { name: "Move to Bin" });

  for (const width of [1280, 760, 640]) {
    await page.setViewportSize({ width, height: 800 });
    const outer = (await bar(page).boundingBox())!;
    const inner = (await button.boundingBox())!;
    expect(inner.x).toBeGreaterThanOrEqual(outer.x);
    expect(inner.x + inner.width).toBeLessThanOrEqual(outer.x + outer.width);
    expect(outer.x).toBeGreaterThanOrEqual(0);
    expect(outer.x + outer.width).toBeLessThanOrEqual(width);
  }

  await page.setViewportSize({ width: 1280, height: 800 });
  await button.click();
  await page.getByRole("alertdialog").getByRole("button", { name: "Move to Bin" }).click();
  await expect(bar(page)).toHaveCount(0);
  expect(await total()).toBe(before - 2);
});

test("Esc leaves selection mode wherever focus is, and the tag popover marks what was added", async ({ page }) => {
  await page.getByRole("button", { name: "Select", exact: true }).click();
  await expect(bar(page)).toBeVisible();
  await page.locator("body").click({ position: { x: 900, y: 5 } });
  await page.keyboard.press("Escape");
  await expect(bar(page)).toHaveCount(0);

  await (await shownLibTile(page, "poster-alps-4k.png")).click({ modifiers: ["ControlOrMeta"] });
  await bar(page).getByRole("button", { name: "Tags" }).click();
  const popover = page.getByRole("dialog", { name: "Tags" });
  await expect(popover).not.toHaveCSS("border-top-style", "none");
  const chip = popover.locator('.tag-chip[aria-pressed="false"]').first();
  const name = (await chip.innerText()).replace(/\s*\d+$/, "").trim();
  await chip.click();
  await expect(popover.locator('.tag-chip[aria-pressed="true"]').filter({ hasText: name })).toHaveCount(1);
  await page.screenshot({ path: test.info().outputPath("tag-popover.png") });

  // One Esc per layer: the popover first, then the selection.
  await page.keyboard.press("Escape");
  await expect(popover).toHaveCount(0);
  await expect(bar(page)).toContainText("1 selected");
  await page.keyboard.press("Escape");
  await expect(bar(page)).toHaveCount(0);
});

test("Esc in the full-screen library leaves the selection before closing the page", async ({ page }) => {
  await page.getByRole("button", { name: "Manage fullscreen" }).click();
  const manager = page.locator(".manager-overlay");
  await manager.locator(".lib-tile").first().click({ modifiers: ["ControlOrMeta"] });
  await expect(bar(page)).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(bar(page)).toHaveCount(0);
  await expect(manager).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(manager).toHaveCount(0);
});
