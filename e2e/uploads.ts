import type { Page, Route } from "@playwright/test";

/**
 * Drops freshly generated PNGs (new to the library) on `selector`, through
 * synthetic drag events carrying a real DataTransfer. `size` is the side of a
 * noise image: 700 is about 2 MB.
 */
export async function dropNewFiles(page: Page, selector: string, names: string[], size = 8) {
  await page.evaluate(
    async ({ selector, names, size }) => {
      const dt = new DataTransfer();
      for (const name of names) {
        const canvas = document.createElement("canvas");
        canvas.width = canvas.height = size;
        const ctx = canvas.getContext("2d")!;
        const data = ctx.createImageData(size, size);
        for (let i = 0; i < data.data.length; i++) {
          data.data[i] = i % 4 === 3 ? 255 : Math.floor(Math.random() * 256);
        }
        ctx.putImageData(data, 0, 0);
        const blob = await new Promise<Blob>((done) => canvas.toBlob((b) => done(b!), "image/png"));
        dt.items.add(new File([blob], name, { type: "image/png" }));
      }
      const target = document.querySelector(selector)!;
      const r = target.getBoundingClientRect();
      const at = { clientX: r.left + r.width / 2, clientY: r.top + r.height / 2 };
      for (const type of ["dragenter", "dragover", "drop"]) {
        target.dispatchEvent(new DragEvent(type, { bubbles: true, cancelable: true, dataTransfer: dt, ...at }));
      }
    },
    { selector, names, size },
  );
}

/** Holds matching POSTs until `next()` lets the oldest one through. */
export async function holdRequests(page: Page, url: string) {
  const held: Route[] = [];
  let seen = 0;
  await page.route(url, (route) => {
    if (route.request().method() !== "POST") return route.continue();
    seen++;
    held.push(route);
  });
  return {
    /** Requests that reached the network so far. */
    count: () => seen,
    async next() {
      const deadline = Date.now() + 5_000;
      while (!held.length) {
        if (Date.now() > deadline) throw new Error(`no held request for ${url}`);
        await page.waitForTimeout(50);
      }
      await held.shift()!.continue();
    },
  };
}
