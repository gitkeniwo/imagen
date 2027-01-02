import { holdRequests } from "../uploads";
import type { Locator, Page } from "@playwright/test";
import { contextMenu, expect, test } from "../fixtures";
import { expectNoHorizontalScroll, libTile, shownLibTile } from "../ui";

// Phone layout (375×812, touch). Runs only in the "mobile" project.

async function touchPoint(target: Locator) {
  await target.scrollIntoViewIfNeeded();
  const box = (await target.boundingBox())!;
  return { x: box.x + box.width / 2, y: box.y + box.height / 2 };
}

/** A real touch long-press (Chromium CDP), so pointer events carry pointerType "touch". */
async function longPress(page: Page, target: Locator, ms = 700) {
  const { x, y } = await touchPoint(target);
  const cdp = await page.context().newCDPSession(page);
  await cdp.send("Input.dispatchTouchEvent", { type: "touchStart", touchPoints: [{ x, y }] });
  await page.waitForTimeout(ms);
  await cdp.send("Input.dispatchTouchEvent", { type: "touchEnd", touchPoints: [] });
  await cdp.detach();
}

async function tap(page: Page, target: Locator) {
  const { x, y } = await touchPoint(target);
  await page.touchscreen.tap(x, y);
}

interface TouchCdp {
  send(method: string, params?: unknown): Promise<unknown>;
  detach(): Promise<void>;
}

async function touchDown(page: Page, x: number, y: number): Promise<TouchCdp> {
  const cdp = (await page.context().newCDPSession(page)) as TouchCdp;
  await cdp.send("Input.dispatchTouchEvent", {
    type: "touchStart",
    touchPoints: [{ x, y }],
  });
  return cdp;
}

async function touchMove(cdp: TouchCdp, x: number, y: number) {
  await cdp.send("Input.dispatchTouchEvent", {
    type: "touchMove",
    touchPoints: [{ x, y }],
  });
}

async function touchUp(cdp: TouchCdp) {
  await cdp.send("Input.dispatchTouchEvent", { type: "touchEnd", touchPoints: [] });
  await cdp.detach();
}

test.beforeEach(async ({ page }) => {
  await page.goto("/");
  await expect(page.getByRole("navigation", { name: "Sections" })).toBeVisible();
  await expect((await shownLibTile(page, "landscape-alps.jpg"))).toBeVisible();
});

test("long-press a thumbnail enters multi-select", async ({ page }) => {
  await longPress(page, (await shownLibTile(page, "landscape-alps.jpg")));
  const selected = page.locator(".library-grid .lib-tile.selected");
  await expect(selected).toHaveCount(1);
  await expect(page.locator(".library-grid .lib-tile.selecting").first()).toBeVisible();
  // No viewer and no custom context menu from the long-press.
  await expect(page.locator(".viewer-overlay")).toHaveCount(0);
  await expect(contextMenu(page)).toHaveCount(0);
  // A second tap extends the selection.
  await tap(page, (await shownLibTile(page, "landscape-dunes.jpg")));
  await expect(selected).toHaveCount(2);
});

test("selection uses the floating bar above the tab bar; long-press a selected image opens the batch menu", async ({
  page,
}) => {
  await longPress(page, await shownLibTile(page, "landscape-alps.jpg"));
  await tap(page, await shownLibTile(page, "landscape-dunes.jpg"));
  const bar = page.getByRole("toolbar", { name: "Apply to selected" });
  await expect(bar).toContainText("2 selected");
  // The section tab bar stays; the selection bar sits above it.
  const tabs = page.getByRole("navigation", { name: "Sections" });
  await expect(tabs).toBeVisible();
  const barBox = (await bar.boundingBox())!;
  const tabsBox = (await tabs.boundingBox())!;
  expect(barBox.y + barBox.height).toBeLessThanOrEqual(tabsBox.y);

  await longPress(page, await shownLibTile(page, "landscape-dunes.jpg"));
  await expect(contextMenu(page)).toBeVisible();
  await expect(contextMenu(page).locator(".context-preview-text strong")).toHaveText("2 selected");
  await page.keyboard.press("Escape");

  await bar.getByRole("button", { name: "Cancel" }).tap();
  await expect(bar).toHaveCount(0);
  await expect(page.locator(".library-grid .lib-tile.selected")).toHaveCount(0);
});

test("double-tap in the viewer toggles full screen", async ({ page }) => {
  await tap(page, await shownLibTile(page, "landscape-alps.jpg"));
  const viewer = page.locator(".viewer-overlay");
  const info = viewer.getByRole("complementary", { name: "Image info" });
  const image = viewer.locator(".zoom-layer img");
  const doubleTap = async () => {
    const box = (await image.boundingBox())!;
    const x = box.x + box.width / 2;
    const y = box.y + box.height / 2;
    await page.touchscreen.tap(x, y);
    await page.touchscreen.tap(x, y);
  };
  await expect(info).toBeVisible();
  await doubleTap();
  await expect(info).toBeHidden();
  await page.screenshot({ path: test.info().outputPath("phone-full.png") });
  await doubleTap();
  await expect(info).toBeVisible();
});

test("the viewer drawer drags by its title block too", async ({ page }) => {
  await tap(page, await shownLibTile(page, "landscape-alps.jpg"));
  const viewer = page.locator(".viewer-overlay");
  const side = viewer.getByRole("complementary", { name: "Image info" });
  // The drawer is content-sized: let the record arrive before measuring.
  await page.waitForLoadState("networkidle");
  for (const part of [".viewer-name", ".viewer-meta"]) {
    const before = (await side.boundingBox())!.height;
    const box = (await viewer.locator(part).boundingBox())!;
    const x = box.x + 30;
    const y = box.y + box.height / 2;
    // Down first, so there is room whatever the content height is.
    const dy = part === ".viewer-name" ? 80 : -60;
    await page.mouse.move(x, y);
    await page.mouse.down();
    await page.mouse.move(x, y + dy, { steps: 5 });
    await page.mouse.up();
    expect(Math.abs(before - dy - (await side.boundingBox())!.height)).toBeLessThanOrEqual(2);
  }
});

test("tap opens the viewer; no hover preview is left behind", async ({ page }) => {
  await tap(page, (await shownLibTile(page, "landscape-alps.jpg")));
  const v = page.locator(".viewer-overlay");
  await expect(v).toBeVisible();
  await expect(v.getByRole("img", { name: "landscape-alps.jpg" })).toBeVisible();
  await page.getByRole("button", { name: "Close" }).first().click();
  await expect(v).toHaveCount(0);
  await page.waitForTimeout(800);
  await expect(page.locator(".hover-peek")).toHaveCount(0);

  // History input chips have hover previews on desktop; a tap must not leave one stuck.
  await page.getByRole("navigation", { name: "Sections" }).getByRole("button", { name: "History" }).click();
  await page.getByPlaceholder("Search prompt…").fill("Sneaker on dunes");
  const chip = page.getByRole("article").filter({ hasText: "Sneaker on dunes at golden hour" }).getByRole("button", {
    name: "landscape-dunes.jpg",
    exact: true,
  });
  await tap(page, chip);
  await expect(v).toBeVisible();
  await page.getByRole("button", { name: "Close" }).first().click();
  await expect(v).toHaveCount(0);
  await page.waitForTimeout(800);
  await expect(page.locator(".hover-peek")).toHaveCount(0);
  await expectNoHorizontalScroll(page);
});

test("no horizontal scrolling on the main sections", async ({ page }) => {
  const nav = page.getByRole("navigation", { name: "Sections" });
  await expectNoHorizontalScroll(page);
  for (const section of ["Generate", "History", "Library"]) {
    await nav.getByRole("button", { name: section, exact: true }).click();
    await page.waitForTimeout(300);
    await expectNoHorizontalScroll(page);
  }
});

test("the tab capsule stays inside a zoomed-in viewport", async ({ page }) => {
  // Page zoom narrows the CSS viewport while the phone layout stays active.
  await page.setViewportSize({ width: 300, height: 812 });
  const nav = page.getByRole("navigation", { name: "Sections" });
  await expect(nav).toBeVisible();

  const boxes = await nav.evaluate((element) => {
    const navBox = element.getBoundingClientRect();
    return {
      viewport: window.innerWidth,
      nav: { left: navBox.left, right: navBox.right },
      tabs: [...element.querySelectorAll("button")].map((button) => {
        const box = button.getBoundingClientRect();
        return { left: box.left, right: box.right };
      }),
    };
  });

  expect(boxes.nav.left).toBeGreaterThanOrEqual(0);
  expect(boxes.nav.right).toBeLessThanOrEqual(boxes.viewport);
  for (const tab of boxes.tabs) {
    expect(tab.left).toBeGreaterThanOrEqual(0);
    expect(tab.right).toBeLessThanOrEqual(boxes.viewport);
  }
  const labelsFit = await nav.locator(".phone-tab > span:not(.phone-badge)").evaluateAll((labels) =>
    labels.every((label) => label.scrollWidth <= label.clientWidth + 1),
  );
  expect(labelsFit).toBe(true);
});

test("phone scrubber expands into a capsule and local ruler only while dragging", async ({ page }) => {
  const scrollbar = page.getByRole("scrollbar", { name: "Browse position" });
  const thumb = page.locator(".lib-scrubber.phone .lib-scrubber-thumb");
  const ruler = page.locator(".lib-scrubber.phone .lib-phone-ruler");
  await expect(scrollbar).toBeVisible();
  await expect(page.locator(".lib-scrubber.phone .lib-scrubber-track")).toBeHidden();
  await expect(thumb).not.toHaveClass(/expanded/);

  const idle = (await thumb.boundingBox())!;
  expect(idle.width).toBeLessThan(8);
  const x = idle.x + idle.width / 2;
  const y = idle.y + idle.height / 2;
  const cdp = await touchDown(page, x, y);
  try {
    await page.waitForTimeout(80);
    await expect(thumb).not.toHaveClass(/expanded/);
    await touchMove(cdp, x, y + 24);
    await expect(thumb).toHaveClass(/expanded/);
    await expect(ruler).toHaveClass(/\bon\b/);
    await expect(page.locator(".lib-scrubber.phone .lib-phone-count")).toHaveText(/#\d+ of \d+/);
    await expect(scrollbar).toHaveAttribute("aria-valuetext", /#\d+ of \d+/);
    const currentTick = page.locator(".lib-phone-ruler-tick.current");
    await expect(currentTick).toHaveCount(1);
    await expect(currentTick).toHaveCSS("background-color", "rgb(79, 70, 229)");
    await expect(thumb).toHaveCSS("background-color", "rgba(255, 255, 255, 0.86)");
    await expect(page.locator(".lib-phone-grip")).toHaveCSS("background-color", "rgb(79, 70, 229)");

    const gutter = await page.evaluate(() => {
      const grid = document.querySelector(".library-vgrid")!.getBoundingClientRect();
      const card = document.querySelector(".phone-island")!.getBoundingClientRect();
      return [...document.querySelectorAll(".lib-phone-ruler-tick")].every((tick) => {
        const box = tick.getBoundingClientRect();
        return box.left >= grid.right - 0.5 && box.right <= card.right;
      });
    });
    expect(gutter).toBe(true);

    await page.emulateMedia({ colorScheme: "dark" });
    await expect(thumb).toHaveCSS("background-color", "rgba(30, 41, 59, 0.78)");
    await expect(page.locator(".lib-phone-grip")).toHaveCSS("background-color", "rgb(129, 140, 248)");
    await expect(currentTick).toHaveCSS("background-color", "rgb(165, 180, 252)");
    await expect(page.locator(".lib-phone-ruler-label").first()).toHaveCSS(
      "background-color",
      "rgb(30, 41, 59)",
    );

    await expect(thumb).toHaveCSS("width", "180px");
    const capsule = (await thumb.boundingBox())!;
    await touchMove(cdp, x, y + 30);
    const next = (await thumb.boundingBox())!;
    expect(capsule.width).toBeGreaterThan(174);
    expect(Math.abs(next.width - capsule.width)).toBeLessThan(0.5);
  } finally {
    await touchUp(cdp);
  }

  await expect(ruler).not.toHaveClass(/\bon\b/);
  await expect(thumb).toHaveClass(/expanded/);
  await page.waitForTimeout(850);
  await expect(thumb).not.toHaveClass(/expanded/);

  const scrubber = page.locator(".lib-scrubber.phone");
  await expect(scrubber).toHaveClass(/faded/, { timeout: 2600 });
  const scrolled = await page.evaluate(() => {
    const scroller = [...document.querySelectorAll<HTMLElement>(".phone-island-scroll")].find(
      (el) => el.scrollHeight > el.clientHeight + 20,
    );
    if (!scroller) return false;
    scroller.scrollTop += 80;
    return true;
  });
  expect(scrolled).toBe(true);
  await expect(scrubber).not.toHaveClass(/faded/);
});

test("long-pressing the phone scrubber opens Jump without a capsule flash", async ({ page }) => {
  await page.locator(".lib-scrubber.phone .lib-scrubber-thumb").evaluate((thumb) => {
    (window as unknown as { __capsuleFlashes: number }).__capsuleFlashes = 0;
    new MutationObserver(() => {
      if (thumb.classList.contains("expanded")) {
        (window as unknown as { __capsuleFlashes: number }).__capsuleFlashes += 1;
      }
    }).observe(thumb, { attributes: true, attributeFilter: ["class"] });
  });

  const scrollbar = page.getByRole("scrollbar", { name: "Browse position" });
  const box = (await scrollbar.boundingBox())!;
  const cdp = await touchDown(page, box.x + box.width / 2, box.y + box.height / 2);
  try {
    await page.waitForTimeout(520);
    await expect(page.locator(".lib-scrubber.phone .lib-scrubber-thumb")).not.toHaveClass(/expanded/);
    await expect(page.locator(".lib-phone-ruler.on")).toHaveCount(0);
    expect(
      await page.evaluate(
        () => (window as unknown as { __capsuleFlashes?: number }).__capsuleFlashes ?? 0,
      ),
    ).toBe(0);
  } finally {
    await touchUp(cdp);
  }
  await expect(page.getByRole("dialog", { name: "Jump to" })).toBeVisible();
  await expect(page.locator(".lib-scrubber.phone .lib-scrubber-thumb")).not.toHaveClass(/expanded/);
});

/** Month cells wholly inside the strip viewport. */
async function visibleMonths(page: Page) {
  const strip = page.locator(".jump-strip");
  const box = (await strip.boundingBox())!;
  return strip.locator(".jump-strip-month").evaluateAll(
    (els, viewport) =>
      els.filter((el) => {
        const r = el.getBoundingClientRect();
        return r.left >= viewport.x - 0.5 && r.right <= viewport.x + viewport.width + 0.5;
      }).length,
    box,
  );
}

/** aria-label ("March 2026 · 4") of the first month fully inside the strip's viewport. */
async function leftmostVisibleMonthLabel(page: Page) {
  const strip = page.locator(".jump-strip");
  const box = (await strip.boundingBox())!;
  return strip.locator(".jump-strip-month").evaluateAll(
    (els, viewport) =>
      els.find((el) => {
        const r = el.getBoundingClientRect();
        return r.left >= viewport.x - 0.5 && r.right <= viewport.x + viewport.width + 0.5;
      })?.getAttribute("aria-label") ?? "",
    box,
  );
}

test("tapping the position line opens a headless jump drawer with 7 whole months", async ({ page }) => {
  await page.locator(".lib-position").tap();
  const dialog = page.getByRole("dialog", { name: "Jump to" });
  await expect(dialog).toBeVisible();
  // No title row and no ✕; the sheet's aria-label still names the dialog.
  await expect(page.locator(".jump-sheet .sheet-head")).toHaveCount(0);
  await expect(page.locator(".jump-sheet").getByRole("button", { name: "Close" })).toHaveCount(0);
  await expect(page.locator(".jump-search-box input")).toHaveCSS("font-size", "16px");
  await expect(page.locator(".jump-strip")).toHaveCSS("scrollbar-width", "none");
  await expect.poll(() => visibleMonths(page)).toBe(7);
  // The leftmost month pins its year at the left edge of the strip, except for
  // January, which already names its year. The expected year comes from the
  // month actually shown, since the library's dates follow the clock.
  const leftmost = await leftmostVisibleMonthLabel(page);
  const year = leftmost.match(/\d{4}/)?.[0];
  expect(year, `year in "${leftmost}"`).toBeTruthy();
  // The app labels months in en-US or zh-CN (see timeline.ts formatMonthLong).
  const januaryLabels = ["en-US", "zh-CN"].map((loc) =>
    new Intl.DateTimeFormat(loc, { year: "numeric", month: "long" }).format(new Date(Number(year), 0, 1, 12)),
  );
  if (januaryLabels.some((label) => leftmost.startsWith(label))) {
    await expect(page.locator(".jump-strip-year-pin")).toHaveCount(0);
  } else {
    await expect(page.locator(".jump-strip-year-pin")).toHaveText(year!);
  }

  await page.getByRole("button", { name: "Cancel" }).tap();
  await expect(dialog).toHaveCount(0);
});

test("dragging the drawer handle down closes the jump drawer", async ({ page }) => {
  await page.locator(".lib-position").tap();
  const dialog = page.getByRole("dialog", { name: "Jump to" });
  await expect(dialog).toBeVisible();
  const grab = page.locator(".jump-sheet .sheet-grab");
  const { x, y } = await touchPoint(grab);
  const cdp = await touchDown(page, x, y);
  try {
    for (const dy of [30, 70, 120]) {
      await touchMove(cdp, x, y + dy);
      await page.waitForTimeout(40);
    }
  } finally {
    await touchUp(cdp);
  }
  await expect(dialog).toHaveCount(0);
});

test("tapping a day in the drawer jumps and closes it", async ({ page }) => {
  await page.locator(".lib-position").tap();
  const dialog = page.getByRole("dialog", { name: "Jump to" });
  await expect(dialog).toBeVisible();
  const current = page.locator(".jump-day.on");
  await expect(current).toHaveCount(1);
  await tap(page, current);
  await expect(dialog).toHaveCount(0);
  // The template library's only day starts at #1, so the jump lands at the top
  // even if sessionStorage had restored a scrolled position first.
  await expect(page.locator(".lib-position-range")).toContainText("1–");
});

test("typing turns the drawer into a results list and its go key jumps", async ({ page }) => {
  const res = await page.request.get("/api/images?limit=1");
  const { total } = await res.json();
  expect(total).toBeGreaterThan(10);

  await page.locator(".lib-position").tap();
  const dialog = page.getByRole("dialog", { name: "Jump to" });
  await expect(dialog).toBeVisible();
  const input = page.locator(".jump-search-box input");
  await input.tap();
  await input.fill("#10");

  await expect(page.locator(".jump-strip")).toHaveCount(0);
  await expect(page.locator(".jump-calendar")).toHaveCount(0);
  await expect(page.locator(".jump-result")).toHaveCount(1);
  await expect(page.locator(".jump-result")).toContainText("#10");
  await expect(page.locator(".jump-sheet")).toHaveClass(/jump-sheet-typing/);
  await expect(page.locator(".jump-result")).toHaveCSS("height", "52px");
  const sheet = (await page.locator(".jump-sheet").boundingBox())!;
  expect(sheet.y).toBeLessThanOrEqual(60);

  await input.press("Enter");
  await expect(dialog).toHaveCount(0);
  await expect(page.locator(".lib-position-range")).toContainText("9–");
});

async function stripRest(page: Page) {
  const strip = page.locator(".jump-strip");
  let previous = await strip.evaluate((el) => el.scrollLeft);
  let stable = 0;
  for (let i = 0; i < 60; i++) {
    await page.waitForTimeout(120);
    const current = await strip.evaluate((el) => el.scrollLeft);
    stable = Math.abs(current - previous) < 0.5 ? stable + 1 : 0;
    previous = current;
    if (stable >= 3) return current;
  }
  return previous;
}

test("a quick phone swipe carries momentum and snaps to a whole month", async ({ page }) => {
  // A three-year timeline (the template library only has today's images) so a
  // flick can legitimately travel more than three months.
  const response = await page.request.get("/api/images?limit=1");
  const { total } = await response.json();
  const days = [
    ["2024-01-10", 0],
    ["2024-06-05", 1],
    ["2025-01-15", 2],
    ["2025-06-10", 3],
    ["2025-12-20", 4],
    ["2026-03-14", 5],
    ["2026-06-15", 6],
    ["2026-11-08", 7],
  ].filter(([, index]) => (index as number) < total);
  const timeline = {
    days: days.map(([day, index]) => ({ day, count: 1, first_index: index })),
    runs: days.map(([day, index]) => [index, day]),
    total,
  };
  await page.route("**/api/images/timeline*", (route) => route.fulfill({ json: timeline }));
  await page.reload();
  await expect(page.getByRole("navigation", { name: "Sections" })).toBeVisible();
  await expect((await shownLibTile(page, "landscape-alps.jpg"))).toBeVisible();

  await page.locator(".lib-position").tap();
  const strip = page.locator(".jump-strip");
  await expect(strip).toBeVisible();
  await page.waitForTimeout(500);
  const box = (await strip.boundingBox())!;
  const cellW = box.width / 7;
  // Start at January 2024 so a swipe to the right has room to travel.
  await strip.evaluate((el) => {
    el.scrollLeft = 0;
  });
  await page.waitForTimeout(300);

  const cdp = await page.context().newCDPSession(page);
  await cdp.send("Input.synthesizeScrollGesture", {
    x: box.x + box.width / 2,
    y: box.y + box.height / 2,
    xDistance: -600,
    yDistance: 0,
    gestureSourceType: "touch",
    speed: 2000,
  });
  const resting = await stripRest(page);
  expect(resting).toBeGreaterThan(3 * cellW);
  expect(Math.abs(resting - Math.round(resting / cellW) * cellW)).toBeLessThan(1.5);

  // Pinned year follows the leftmost month after momentum/snap.
  const index = Math.round(resting / cellW);
  const cell = strip.locator(".jump-strip-month").nth(index);
  const label = (await cell.getAttribute("aria-label"))!;
  const year = label.match(/\d{4}/)![0];
  const pin = page.locator(".jump-strip-year-pin");
  if (await pin.count()) await expect(pin).toHaveText(year);
  else await expect(cell.locator(".jump-strip-year")).toHaveText(year);
});

async function expectJumpControls(page: Page, panel: Locator) {
  const position = panel.locator(".list-position");
  await expect(position).toBeVisible();
  await position.tap();
  const dialog = page.getByRole("dialog", { name: "Jump to" });
  await expect(dialog).toBeVisible();
  await dialog.getByRole("button", { name: "Cancel" }).tap();
  await expect(dialog).toHaveCount(0);
  // Let the closed sheet's touch sequence finish before starting a new press.
  await page.waitForTimeout(250);

  const scrollbar = panel.getByRole("scrollbar", { name: "Browse position" });
  await expect(scrollbar).toBeVisible();
  await longPress(page, scrollbar);
  await expect(dialog).toBeVisible();
  await dialog.getByRole("button", { name: "Cancel" }).tap();
  await expect(dialog).toHaveCount(0);
}

test("History has the shared position line and scrubber drawer", async ({ page }) => {
  const panel = page.locator(".phone-panel:not([hidden])");
  await page
    .getByRole("navigation", { name: "Sections" })
    .getByRole("button", { name: "History" })
    .click();
  await expect(panel.locator(".history-vgrid")).toBeVisible();
  await expectJumpControls(page, panel);
});

test("Favorites has the shared position line and scrubber drawer", async ({ page }) => {
  await page
    .getByRole("navigation", { name: "Sections" })
    .getByRole("button", { name: "More" })
    .click();
  await page.getByRole("button", { name: /Favorites/ }).click();
  const panel = page.locator(".phone-panel:not([hidden])");
  await expect(panel.locator(".favorites-vgrid")).toBeVisible();
  await expectJumpControls(page, panel);
});

test("Drafts has the shared position line and scrubber drawer", async ({ page }) => {
  await page
    .getByRole("navigation", { name: "Sections" })
    .getByRole("button", { name: "More" })
    .click();
  await page.getByRole("button", { name: /Drafts/ }).click();
  const panel = page.locator(".phone-panel:not([hidden])");
  await expect(panel.locator(".drafts-vgrid")).toBeVisible();
  await expectJumpControls(page, panel);
});

test.describe("tag chip long-press", () => {
  test.use({ freshLibrary: true });

  test("long-press opens the tag menu without toggling the filter; a tap still filters", async ({ page }) => {
    const chip = page.locator(".phone-tagscroll .tag-chip").filter({ hasText: /^产品/ }).first();
    await longPress(page, chip, 800);
    await expect(contextMenu(page)).toBeVisible();
    await expect(chip).not.toHaveClass(/\bon\b/);
    await contextMenu(page).getByRole("menuitem", { name: "Delete tag" }).click();
    await page.getByRole("button", { name: "Delete", exact: true }).click();
    await expect(page.locator(".phone-tagscroll .tag-chip").filter({ hasText: /^产品/ })).toHaveCount(0);

    const other = page.locator(".phone-tagscroll .tag-chip").nth(1);
    await tap(page, other);
    await expect(other).toHaveClass(/\bon\b/);
  });
});

test("uploads show a bar above the tabs that opens as a sheet", async ({ page }) => {
  const held = await holdRequests(page, "**/api/images");
  await page.locator(".phone-tab").filter({ hasText: "Generate" }).click();
  const png = Buffer.from(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4nGP4z8DwHwAFAAH/iZk9HQAAAABJRU5ErkJggg==",
    "base64",
  );
  await page.locator('.phone-panel:not([hidden]) input[type="file"]').first()
    .setInputFiles([{ name: "phone-up.png", mimeType: "image/png", buffer: png }]);

  const bar = page.locator(".upload-tray.phone");
  await expect(bar).toContainText("Uploading 0 / 1");
  const box = (await bar.boundingBox())!;
  const tabs = (await page.locator(".phone-tabs").boundingBox())!;
  expect(box.y + box.height).toBeLessThanOrEqual(tabs.y);
  // Nor over the composer's docked Generate bar.
  const dock = (await page.locator(".phone-dock").boundingBox())!;
  expect(box.y + box.height).toBeLessThanOrEqual(dock.y);
  await expectNoHorizontalScroll(page);

  await bar.getByRole("button", { name: "Show upload list" }).click();
  const sheet = page.getByRole("dialog", { name: "Uploads" });
  await expect(sheet).toBeInViewport({ ratio: 0.9 });
  await expect(sheet).toContainText("Keep this page open");
  await expect(sheet.locator(".upload-row")).toContainText("phone-up.png");
  await held.next();
  await expect(sheet).toContainText("Uploaded 1");
  await expect(page.locator(".upload-tray")).toHaveCount(0, { timeout: 8_000 });
});
