import { contextMenu, expect, menuLabels, menuTitle, openApp, rightClick, submenu, test } from "../fixtures";
import { shownLibTile } from "../ui";

// Changes tags: every test starts from a fresh library copy.
test.use({ freshLibrary: true });

test.beforeEach(async ({ page }) => {
  await openApp(page);
});

async function imageByName(page: import("@playwright/test").Page, name: string) {
  const body = await (await page.request.get(`/api/images?limit=200&q=${encodeURIComponent(name)}`)).json();
  const img = body.images.find((i: { filename: string }) => i.filename === name);
  expect(img, `image ${name}`).toBeTruthy();
  return img as { id: number; tags: { id: number; name: string }[] };
}

test("Finder right-click: a selected image opens the batch menu, an unselected one becomes the only selection", async ({
  page,
}) => {
  await page.getByRole("button", { name: "Select", exact: true }).click();
  await (await shownLibTile(page, "landscape-alps.jpg")).click();
  await (await shownLibTile(page, "landscape-dunes.jpg")).click();
  const selected = page.locator(".library-grid .lib-tile.selected");
  await expect(selected).toHaveCount(2);

  await rightClick((await shownLibTile(page, "landscape-dunes.jpg")));
  await expect(contextMenu(page)).toBeVisible();
  expect(await menuTitle(page)).toBe("2 selected");
  expect(await menuLabels(page)).toEqual(
    expect.arrayContaining(["Download", "Add tag", "Remove tag", "Edit records…", "Move to Bin"]),
  );
  // Esc closes the menu and keeps the selection.
  await page.keyboard.press("Escape");
  await expect(contextMenu(page)).toHaveCount(0);
  await expect(selected).toHaveCount(2);

  await rightClick((await shownLibTile(page, "texture-terrazzo.png")));
  expect(await menuTitle(page)).toBe("texture-terrazzo.png");
  await expect(selected).toHaveCount(1);
  await expect((await shownLibTile(page, "texture-terrazzo.png")).locator("xpath=ancestor::div[contains(@class,'lib-tile')]")).toHaveClass(/selected/);
});

test("new tag from the tag submenu lands on the image", async ({ page }) => {
  await rightClick((await shownLibTile(page, "landscape-alps.jpg")));
  await contextMenu(page).getByRole("menuitem", { name: "Tags" }).click();
  const sub = submenu(page);
  await expect(sub).toBeVisible();
  // Same shared row: the height must not change when the input appears.
  const before = await sub.locator(".context-tag-create").boundingBox();
  await sub.getByRole("menuitem", { name: "New tag…" }).click();
  expect((await sub.locator(".context-tag-create-row").boundingBox())?.height).toBe(before?.height);
  await sub.getByRole("textbox", { name: "New tag…" }).fill("e2e-alpine");
  await page.keyboard.press("Enter");
  await expect(contextMenu(page)).toHaveCount(0);

  await expect
    .poll(async () => (await imageByName(page, "landscape-alps.jpg")).tags.map((t) => t.name))
    .toContain("e2e-alpine");
  // The library chip row shows the new tag too.
  await expect(page.getByRole("button", { name: /^e2e-alpine/ }).first()).toBeVisible();
});

test("clicking the active tag clears the filter, expanded or collapsed", async ({ page }) => {
  const row = page.locator(".tag-filter-row");
  const chip = row.locator(".tag-chip").filter({ hasText: /^产品/ }).first();

  await chip.click();
  await expect(chip).toHaveClass(/\bon\b/);
  await chip.click();
  await expect(chip).not.toHaveClass(/\bon\b/);
  await expect(row.locator(".tag-chip.on")).toHaveText("All");

  await chip.click();
  await page.getByRole("button", { name: "Hide tags" }).click();
  await expect(row.getByText(/tags hidden/)).toBeVisible();
  await expect(chip).toHaveClass(/\bon\b/);
  await chip.click();
  await expect(row.locator(".tag-chip.on")).toHaveText("All");
});

test("blank space in the tag row expands and collapses it", async ({ page }) => {
  const row = page.locator(".tag-filter-row");
  const chips = row.locator(".tag-filter-chips");
  const hide = row.getByRole("button", { name: "Hide tags" });
  const show = row.getByRole("button", { name: "Show tags" });

  await expect(hide).toBeVisible();
  const clickBlank = async () => {
    const box = await chips.boundingBox();
    expect(box).toBeTruthy();
    await chips.click({ position: { x: box!.width - 4, y: box!.height / 2 } });
  };

  await clickBlank();
  await expect(show).toBeVisible();
  await expect(row.getByText(/tags hidden/)).toBeVisible();

  await clickBlank();
  await expect(hide).toBeVisible();
  await expect(row.getByText(/tags hidden/)).toHaveCount(0);
});

test("batch remove-tag lists only tags the selected images carry", async ({ page }) => {
  // The long-named upload has no tags; product-mug.webp carries only 产品.
  await page.getByRole("button", { name: "Select", exact: true }).click();
  await (await shownLibTile(page, /^a-very-long-filename/)).click();
  await (await shownLibTile(page, "product-mug.webp")).click();
  await rightClick((await shownLibTile(page, "product-mug.webp")));
  expect(await menuTitle(page)).toBe("2 selected");
  await contextMenu(page).getByRole("menuitem", { name: "Remove tag" }).click();
  const options = submenu(page).getByRole("menuitemcheckbox");
  await expect(options).toHaveCount(1);
  await expect(options.first()).toContainText("产品");

  // Removing it from the batch clears it from the image.
  await options.first().click();
  await expect
    .poll(async () => (await imageByName(page, "product-mug.webp")).tags.map((t) => t.name))
    .not.toContain("产品");
});

test("tag chip has no hover delete cross; right-click renames inline and shows duplicates as an error", async ({ page }) => {
  const row = page.locator(".tag-filter-row");
  await expect(row.locator(".tag-chip-del")).toHaveCount(0);
  const chip = row.locator(".tag-chip").filter({ hasText: /^产品/ }).first();
  const id = await page.evaluate(async () => {
    const body = await (await fetch("/api/tags")).json();
    const tags = Array.isArray(body) ? body : body.tags;
    return tags.find((t: { name: string }) => t.name === "产品").id as number;
  });
  await rightClick(chip);
  await contextMenu(page).getByRole("menuitem", { name: "Rename tag" }).click();
  const input = row.getByRole("textbox", { name: "Rename tag" });
  await expect(input).toBeFocused();
  await input.fill("e2e-renamed");
  await page.keyboard.press("Enter");
  await expect(row.locator(".tag-chip").filter({ hasText: /^e2e-renamed/ })).toBeVisible();
  const afterBody = await (await page.request.get("/api/tags")).json();
  const after = Array.isArray(afterBody) ? afterBody : afterBody.tags;
  expect(after.find((t: { id: number; name: string }) => t.id === id).name).toBe("e2e-renamed");

  // Duplicate name: stays unchanged and a toast explains.
  const other = row.locator(".tag-chip").filter({ hasText: /^(?!e2e-renamed|All)/ }).nth(0);
  const otherName = ((await other.textContent()) ?? "").replace(/\d+$/, "");
  const renamed = row.locator(".tag-chip").filter({ hasText: /^e2e-renamed/ });
  await rightClick(renamed);
  await contextMenu(page).getByRole("menuitem", { name: "Rename tag" }).click();
  await row.getByRole("textbox", { name: "Rename tag" }).fill(otherName);
  await page.keyboard.press("Enter");
  await expect(page.getByText(/already exists/)).toBeVisible();
  await expect(renamed).toBeVisible();
});

test("new tag from a tag chip menu: dashed row at the bottom creates a tag", async ({ page }) => {
  const row = page.locator(".tag-filter-row");
  const chip = row.locator(".tag-chip").filter({ hasText: /^产品/ }).first();
  await rightClick(chip);
  const menu = contextMenu(page);
  await expect(menu).toBeVisible();
  // The dashed new-tag row is the last thing in the menu, as in the Tags submenu.
  await expect(menu.getByRole("menuitem").last()).toHaveText(/New tag…/);
  await expect(menu.locator(".context-tag-create")).toHaveCount(1);

  // The menu has no thumbnail slot for a tag title: the title sits at the left.
  await expect(menu.locator(".context-preview-stack")).toHaveCount(0);

  // Switching the dashed row to its input keeps the same height.
  const before = await menu.locator(".context-tag-create").boundingBox();
  await menu.getByRole("menuitem", { name: "New tag…" }).click();
  const rowBox = await menu.locator(".context-tag-create-row").boundingBox();
  expect(rowBox?.height).toBe(before?.height);
  const input = menu.locator(".context-tag-create-row").getByRole("textbox", { name: "New tag…" });
  await expect(input).toBeFocused();
  await input.fill("e2e-from-chip");
  await page.keyboard.press("Enter");
  await expect(menu).toHaveCount(0);

  await expect(row.locator(".tag-chip").filter({ hasText: /^e2e-from-chip/ })).toBeVisible();
  const body = await (await page.request.get("/api/tags")).json();
  const tags = Array.isArray(body) ? body : body.tags;
  expect(tags.some((t: { name: string }) => t.name === "e2e-from-chip")).toBe(true);
});

test("keyboard: Shift+F10 on a tag chip opens the menu; delete confirms and clears the active filter", async ({ page }) => {
  const row = page.locator(".tag-filter-row");
  const chip = row.locator(".tag-chip").filter({ hasText: /^产品/ }).first();
  await chip.click();
  await expect(chip).toHaveClass(/\bon\b/);
  await chip.focus();
  await page.keyboard.press("Shift+F10");
  await expect(contextMenu(page)).toBeVisible();
  await contextMenu(page).getByRole("menuitem", { name: "Delete tag" }).click();
  await page.getByRole("button", { name: "Delete", exact: true }).click();
  await expect(row.locator(".tag-chip").filter({ hasText: /^产品/ })).toHaveCount(0);
  await expect(row.locator(".tag-chip.on")).toHaveText("All");
});
