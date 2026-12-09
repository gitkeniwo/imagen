import { expect, openApp, test } from "../fixtures";
import { submitPrompt, queueCard } from "../queue";

// Browsers allow ~6 HTTP/1.1 connections per origin. Running generations must
// not hold one each (they did: a streaming POST per task), or two tabs with
// five tasks each block every other request until a generation finishes.

test("ten running generations in two tabs neither queue in the browser nor stall the page", async ({
  page,
  context,
}) => {
  await context.addInitScript(() => {
    localStorage.setItem("imagen-undo-send-seconds", "0");
    localStorage.setItem("imagen-max-concurrency", "5");
  });
  const other = await context.newPage();
  await openApp(other);
  await openApp(page);

  for (const [tab, name] of [[other, "B"], [page, "A"]] as const) {
    for (let i = 1; i <= 5; i++) await submitPrompt(tab, `e2e conn ${name}${i} [slow]`);
  }

  // Every task reached the backend (page.request is outside the browser's pool).
  await expect
    .poll(async () => (await (await page.request.get("/api/desktop/activity")).json()).generating, {
      timeout: 20_000,
    })
    .toBe(10);

  // The page still has free connections: an API call and fresh thumbnails load
  // right away instead of waiting for a slow (60 s) generation to finish.
  const timing = await page.evaluate(async () => {
    const t0 = performance.now();
    await (await fetch(`/api/health?probe=${Math.random()}`)).text();
    const health = performance.now() - t0;
    const ids = ((await (await fetch("/api/images?limit=12")).json()).images as { id: number }[]).map(
      (img) => img.id,
    );
    const t1 = performance.now();
    await Promise.all(
      ids.map(
        (id) =>
          new Promise((resolve) => {
            const im = new Image();
            im.onload = im.onerror = resolve;
            im.src = `/api/images/${id}/thumb?probe=${Math.random()}`;
          }),
      ),
    );
    return { health, thumbs: performance.now() - t1 };
  });
  expect(timing.health).toBeLessThan(3_000);
  expect(timing.thumbs).toBeLessThan(5_000);

  // Cancel reaches a detached task and its final state comes back.
  const card = queueCard(page, "e2e conn A1 [slow]");
  await card.getByRole("button", { name: "Cancel", exact: true }).click();
  await expect(card.locator(".hcard-status-label")).toHaveText("Cancelled", { timeout: 20_000 });
});
