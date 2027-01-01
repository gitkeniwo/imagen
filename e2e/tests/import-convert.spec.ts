import type { Page } from "@playwright/test";
import { contextMenu, expect, menuLabels, openApp, rightClick, sidebarTab, test } from "../fixtures";
import { shownLibTile, sidebar } from "../ui";

// Drag-to-import (left panel) and Uploaded ⇄ Imported conversion. Changes
// the library: every test starts from a fresh copy.
test.use({ freshLibrary: true });

test.beforeEach(async ({ page }) => {
  await openApp(page);
});

type Img = { id: number; filename: string; tags: { id: number; name: string }[] };

async function imageByName(page: Page, name: string): Promise<Img> {
  const body = await (await page.request.get(`/api/images?limit=200&q=${encodeURIComponent(name)}`)).json();
  const img = body.images.find((i: Img) => i.filename === name);
  expect(img, `image ${name}`).toBeTruthy();
  return img as Img;
}

async function recordKind(page: Page, id: number): Promise<string> {
  const body = await (await page.request.get(`/api/images/records?ids=${id}`)).json();
  return body.items[0].kind;
}

const toasts = (page: Page) => page.locator(".toast-stack");

/**
 * Drags files from "outside" onto `selector`: a fresh PNG (new to the
 * library) plus the bytes of an existing image, through synthetic drag
 * events carrying a real DataTransfer, like the OS would deliver them.
 * `phase` stops after dragover to inspect the overlay.
 */
async function dragFiles(page: Page, selector: string, existingId: number, phase: "drop" | "over") {
  await page.evaluate(
    async ({ selector, existingId, phase }) => {
      const canvas = document.createElement("canvas");
      canvas.width = 9;
      canvas.height = 7;
      const ctx = canvas.getContext("2d")!;
      ctx.fillStyle = `rgb(${Date.now() % 255}, 120, 33)`;
      ctx.fillRect(0, 0, 9, 7);
      ctx.fillStyle = "#fff";
      ctx.fillRect(2, 2, 3, 1);
      const fresh = await new Promise<Blob>((done) => canvas.toBlob((b) => done(b!), "image/png"));
      const dup = await (await fetch(`/api/images/${existingId}/file`)).blob();
      const dt = new DataTransfer();
      dt.items.add(new File([fresh], "dropped-new.png", { type: "image/png" }));
      dt.items.add(new File([dup], "dropped-dup.png", { type: dup.type || "image/png" }));
      const target = document.querySelector(selector)!;
      const r = target.getBoundingClientRect();
      const at = { clientX: r.left + r.width / 2, clientY: r.top + r.height / 2 };
      const fire = (type: string) =>
        target.dispatchEvent(
          new DragEvent(type, { bubbles: true, cancelable: true, dataTransfer: dt, ...at }),
        );
      fire("dragenter");
      fire("dragover");
      if (phase === "drop") fire("drop");
    },
    { selector, existingId, phase },
  );
}

test("files dropped on the left panel import as Imported with the selected tag; existing ones are skipped", async ({
  page,
}) => {
  const existing = await imageByName(page, "texture-terrazzo.png");
  // Select a tag chip: the overlay names it and the import applies it.
  await page.locator(".tag-filter-row .tag-chip").filter({ hasText: /^风格参考/ }).first().click();

  await dragFiles(page, "aside.side-panel .side-scroll", existing.id, "over");
  const overlay = sidebar(page).locator(".side-import-drop");
  await expect(overlay).toContainText("Drop to import as Imported (+ tag 风格参考)");
  // The composer's page-wide drop box stays down while the file is over the left panel.
  await expect(page.locator(".file-drop-target")).toHaveCount(0);

  await dragFiles(page, "aside.side-panel .side-scroll", existing.id, "drop");
  await expect(toasts(page)).toContainText("Imported 1, skipped 1 already in the library");
  await expect(overlay).toHaveCount(0);

  const created = await imageByName(page, "dropped-new.png");
  expect(await recordKind(page, created.id)).toBe("imported");
  expect(created.tags.map((t) => t.name)).toEqual(["风格参考"]);
  // The skipped file changed nothing.
  expect(await recordKind(page, existing.id)).toBe("none");
  expect((await imageByName(page, "texture-terrazzo.png")).tags).toEqual(existing.tags);

  // Its bare record shows in History, filed now with no prompt.
  const hist = await (await page.request.get(`/api/generations/by-output/${created.id}`)).json();
  expect(hist.source).toBe("manual");
  expect(hist.prompt).toBe("");
  expect(hist.model).toBe("gemini-3-pro-image");
  expect(Math.abs(Date.parse(hist.created_at) - Date.now())).toBeLessThan(5 * 60_000);
});

test("a multi-file drop keeps Finder's order in the newest-first Library", async ({ page }) => {
  await page.evaluate(async () => {
    const dt = new DataTransfer();
    for (let i = 1; i <= 3; i++) {
      const canvas = document.createElement("canvas");
      canvas.width = 9;
      canvas.height = 7;
      const ctx = canvas.getContext("2d")!;
      ctx.fillStyle = `rgb(${i * 60}, 40, 90)`;
      ctx.fillRect(0, 0, 9, 7);
      const blob = await new Promise<Blob>((done) => canvas.toBlob((b) => done(b!), "image/png"));
      dt.items.add(new File([blob], `dropped-order-${i}.png`, { type: "image/png" }));
    }
    const target = document.querySelector("aside.side-panel .side-scroll")!;
    const r = target.getBoundingClientRect();
    const at = { clientX: r.left + r.width / 2, clientY: r.top + r.height / 2 };
    const fire = (type: string) =>
      target.dispatchEvent(
        new DragEvent(type, { bubbles: true, cancelable: true, dataTransfer: dt, ...at }),
      );
    fire("dragenter");
    fire("dragover");
    fire("drop");
  });
  await expect(toasts(page)).toContainText("Imported 3");
  const body = await (
    await page.request.get("/api/images?limit=50&q=dropped-order-")
  ).json();
  expect(body.images.map((i: Img) => i.filename)).toEqual([
    "dropped-order-1.png",
    "dropped-order-2.png",
    "dropped-order-3.png",
  ]);
});

test("a drop on the input tray keeps the same order in the tray and in the Library", async ({ page }) => {
  await page.evaluate(async () => {
    const dt = new DataTransfer();
    for (let i = 1; i <= 3; i++) {
      const canvas = document.createElement("canvas");
      canvas.width = 9;
      canvas.height = 7;
      const ctx = canvas.getContext("2d")!;
      ctx.fillStyle = `rgb(40, ${i * 60}, 90)`;
      ctx.fillRect(0, 0, 9, 7);
      const blob = await new Promise<Blob>((done) => canvas.toBlob((b) => done(b!), "image/png"));
      dt.items.add(new File([blob], `tray-order-${i}.png`, { type: "image/png" }));
    }
    const target = document.querySelector(".main-col .tray")!;
    const r = target.getBoundingClientRect();
    const at = { clientX: r.left + r.width / 2, clientY: r.top + r.height / 2 };
    const fire = (type: string) =>
      target.dispatchEvent(
        new DragEvent(type, { bubbles: true, cancelable: true, dataTransfer: dt, ...at }),
      );
    fire("dragenter");
    fire("dragover");
    fire("drop");
  });
  const chips = page.locator(".main-col .tray .chip img");
  await expect(chips).toHaveCount(3);
  for (const n of [1, 2, 3]) {
    await expect(chips.nth(n - 1)).toHaveAttribute("alt", new RegExp(`tray-order-${n}`));
  }
  const body = await (
    await page.request.get("/api/images?limit=50&q=tray-order-")
  ).json();
  expect(body.images.map((i: Img) => i.filename)).toEqual([
    "tray-order-1.png",
    "tray-order-2.png",
    "tray-order-3.png",
  ]);
});

test("a file dragged over the right panel raises the composer drop box, not the import overlay", async ({ page }) => {
  const existing = await imageByName(page, "texture-terrazzo.png");
  await dragFiles(page, ".main-col .main-panel", existing.id, "over");
  await expect(page.locator(".file-drop-target")).toBeVisible();
  await expect(sidebar(page).locator(".side-import-drop")).toHaveCount(0);
  await page.evaluate(() => window.dispatchEvent(new Event("dragend")));
  await expect(page.locator(".file-drop-target")).toHaveCount(0);
});

test("History page imports without a tag", async ({ page }) => {
  await sidebarTab(page, "History");
  const existing = await imageByName(page, "texture-terrazzo.png");
  await dragFiles(page, "aside.side-panel .side-scroll", existing.id, "over");
  await expect(sidebar(page).locator(".side-import-drop")).toContainText("Drop to import as Imported");
  await dragFiles(page, "aside.side-panel .side-scroll", existing.id, "drop");
  await expect(toasts(page)).toContainText("Imported 1, skipped 1");
  const created = await imageByName(page, "dropped-new.png");
  expect(created.tags).toEqual([]);
});

test("convert an upload to Imported and back, with Undo", async ({ page }) => {
  const img = await imageByName(page, "texture-terrazzo.png");
  expect(await recordKind(page, img.id)).toBe("none");

  await rightClick(await shownLibTile(page, "texture-terrazzo.png"));
  await contextMenu(page).getByRole("menuitem", { name: "Convert to Imported" }).click();
  await expect(toasts(page)).toContainText("Converted 1 to Imported.");
  await expect.poll(() => recordKind(page, img.id)).toBe("imported");

  await rightClick(await shownLibTile(page, "texture-terrazzo.png"));
  const labels = await menuLabels(page);
  expect(labels).toEqual(expect.arrayContaining(["Edit note & tags", "Duplicate as new record", "Convert to Uploaded"]));
  expect(labels).not.toContain("Convert to Imported");
  await contextMenu(page).getByRole("menuitem", { name: "Convert to Uploaded" }).click();
  const toast = toasts(page).locator("div").filter({ hasText: "Converted 1 to Uploaded." }).last();
  await expect(toast).toBeVisible();
  await expect.poll(() => recordKind(page, img.id)).toBe("none");

  await toast.getByRole("button", { name: "Undo" }).click();
  await expect.poll(() => recordKind(page, img.id)).toBe("imported");
});

test("in-app images offer no conversion", async ({ page }) => {
  await rightClick(await shownLibTile(page, "poster-alps-4k.png"));
  const labels = await menuLabels(page);
  expect(labels).not.toContain("Convert to Imported");
  expect(labels).not.toContain("Convert to Uploaded");
});

test("Create record… opens the record form with the image as output", async ({ page }) => {
  await rightClick(await shownLibTile(page, "texture-terrazzo.png"));
  await contextMenu(page).getByRole("menuitem", { name: "Create record…" }).click();
  const dialog = page.getByRole("dialog").last();
  await expect(dialog).toBeVisible();
  await expect(dialog.locator("img").first()).toBeVisible();
  await page.keyboard.press("Escape");
});

test("batch menu converts the selection", async ({ page }) => {
  const a = await imageByName(page, "texture-terrazzo.png");
  const b = await imageByName(page, "texture-confetti.webp");
  await page.getByRole("button", { name: "Select", exact: true }).click();
  await (await shownLibTile(page, "texture-terrazzo.png")).click();
  await (await shownLibTile(page, "texture-confetti.webp")).click();
  // Right-click a selected tile: the batch menu (Finder).
  await rightClick(await shownLibTile(page, "texture-confetti.webp"));
  await contextMenu(page).getByRole("menuitem", { name: "Convert to Imported" }).click();
  await expect(toasts(page)).toContainText("Converted 2 to Imported.");
  await expect.poll(() => recordKind(page, a.id)).toBe("imported");
  expect(await recordKind(page, b.id)).toBe("imported");
});
