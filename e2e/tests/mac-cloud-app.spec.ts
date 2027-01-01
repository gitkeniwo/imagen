// The Mac app's cloud library UI, against a local desktop backend, the local
// gateway and a fake cloud server (moto). Everything lives in a temp folder
// and only this file's processes are stopped.
import { type ChildProcess, execFileSync, spawn } from "node:child_process";
import fs from "node:fs";
import http from "node:http";
import net from "node:net";
import path from "node:path";
import { type Browser, type BrowserContext, expect, type Page, test } from "@playwright/test";
import { LOG_DIR, REPO, RUN_DIR, pythonCommand } from "../paths";

const SHOTS = path.join(REPO, "e2e", ".cloud-screenshots", "p6");
const UPLOAD_SHOTS = path.join(REPO, "e2e", ".cloud-screenshots", "p7");
const BINDING_SHOTS = path.join(REPO, "e2e", ".cloud-screenshots", "p7b2");
const SETUP_CODE = "test-setup-code-1234567890";
const PY = ["desktop", "scripts", "e2e_cloud_backend.py"];

// 47920-47927 belong to the worker backends of the other projects.
const used = new Set<number>();
async function freePort(): Promise<number> {
  for (let port = 47928; port <= 47939; port++) {
    if (used.has(port)) continue;
    const free = await new Promise<boolean>((resolve) => {
      const srv = net.createServer();
      srv.once("error", () => resolve(false));
      srv.listen(port, "127.0.0.1", () => srv.close(() => resolve(true)));
    });
    if (free) {
      used.add(port);
      return port;
    }
  }
  throw new Error("No free port in 47928-47939");
}

const procs: ChildProcess[] = [];

async function stop(proc: ChildProcess | null) {
  if (!proc || proc.exitCode !== null || proc.signalCode !== null) return;
  const exited = new Promise<void>((resolve) => proc.once("exit", () => resolve()));
  proc.kill("SIGTERM");
  const timer = setTimeout(() => proc.kill("SIGKILL"), 5_000);
  await exited;
  clearTimeout(timer);
}

async function start(
  name: string,
  args: string[],
  env: Record<string, string>,
  port: number,
): Promise<ChildProcess> {
  const logFile = path.join(LOG_DIR, `mac-cloud-${name}.log`);
  const out = fs.openSync(logFile, "w");
  const [cmd, ...pre] = pythonCommand();
  const clean = { ...process.env } as Record<string, string>;
  for (const key of Object.keys(clean)) if (key.startsWith("IMAGEN_") && !key.startsWith("IMAGEN_E2E")) delete clean[key];
  const proc = spawn(cmd, [...pre, ...args], {
    cwd: path.join(REPO, "backend"),
    stdio: ["ignore", out, out],
    env: { ...clean, ...env },
  });
  fs.closeSync(out);
  procs.push(proc);
  const deadline = Date.now() + 30_000;
  for (;;) {
    if (proc.exitCode !== null) throw new Error(`${name} exited:\n${fs.readFileSync(logFile, "utf8")}`);
    try {
      if ((await fetch(`http://127.0.0.1:${port}/api/health`)).ok) return proc;
    } catch {
      /* starting */
    }
    if (Date.now() > deadline) throw new Error(`${name} timed out; see ${logFile}`);
    await new Promise((r) => setTimeout(r, 150));
  }
}

// The Mac reaches the server through this, so the link can be cut and restored
// while the server (and its fake bucket) keeps running.
function makeLink(port: number, target: number) {
  const sockets = new Set<net.Socket>();
  let server: http.Server | null = null;
  // Originals beyond the first `free` of an upload are held back, to watch it run.
  let held = { free: 0, ms: 0 };
  const hold = (free: number, ms: number) => {
    held = { free, ms };
  };
  const up = () =>
    new Promise<void>((resolve, reject) => {
      server = http.createServer((req, res) => {
        // The server only answers to its public host.
        const headers = { ...req.headers, host: `localhost:${target}` };
        if (headers.origin) headers.origin = `http://localhost:${target}`;
        const upstream = http.request(
          { host: "127.0.0.1", port: target, method: req.method, path: req.url, headers },
          (reply) => {
            res.writeHead(reply.statusCode ?? 502, reply.headers);
            reply.pipe(res);
          },
        );
        upstream.on("error", () => res.destroy());
        const slow = held.ms > 0 && req.method === "PUT" && !!req.url?.includes("/blob/") && held.free-- <= 0;
        setTimeout(() => req.pipe(upstream), slow ? held.ms : 0);
      });
      server.on("connection", (socket) => {
        sockets.add(socket);
        socket.on("close", () => sockets.delete(socket));
      });
      server.once("error", reject);
      server.listen(port, "127.0.0.1", () => resolve());
    });
  const down = async () => {
    const closing = server;
    server = null;
    const closed = closing && new Promise<void>((resolve) => closing.close(() => resolve()));
    for (const socket of sockets) socket.destroy();
    await closed;
  };
  return { up, down, hold };
}

// The shell is not here: record imagen-action navigations instead.
async function recordActions(context: BrowserContext) {
  await context.addInitScript(() => {
    const nav = (window as unknown as { navigation: EventTarget }).navigation;
    nav.addEventListener("navigate", (event) => {
      const url = (event as unknown as { destination: { url: string } }).destination.url;
      if (!url.startsWith("imagen-action:")) return;
      event.preventDefault();
      const list = JSON.parse(sessionStorage.getItem("e2e-actions") || "[]");
      list.push(url);
      sessionStorage.setItem("e2e-actions", JSON.stringify(list));
    });
  });
}
const actions = (page: Page): Promise<string[]> =>
  page.evaluate(() => JSON.parse(sessionStorage.getItem("e2e-actions") || "[]"));

async function appPage(browser: Browser, dark = false) {
  const context = await browser.newContext({
    viewport: { width: 1440, height: 900 },
    deviceScaleFactor: 2,
    locale: "en-US",
    colorScheme: dark ? "dark" : "light",
    permissions: ["clipboard-read", "clipboard-write"],
  });
  await recordActions(context);
  const page = await context.newPage();
  const errors: string[] = [];
  page.on("pageerror", (err) => errors.push(err.message));
  return { context, page, errors };
}

const shot = async (page: Page, name: string) => {
  await page.waitForTimeout(250);
  await page.screenshot({ path: path.join(SHOTS, `${name}.png`) });
};

const settingsOf = (page: Page) => page.getByRole("dialog", { name: "Settings" });

async function openSettings(page: Page, section: "Library" | "Storage" | "Remote access") {
  // Without a provider the button reads "Set up providers".
  await page.getByRole("button", { name: /^(Settings|Set up providers)$/ }).click();
  const settings = settingsOf(page);
  await expect(settings).toBeVisible();
  await settings.getByRole("button", { name: section, exact: true }).click();
  return settings;
}

test.describe("Mac app cloud libraries", () => {
  test.describe.configure({ mode: "serial" });
  test.setTimeout(120_000);

  let root = "";
  let link: ReturnType<typeof makeLink>;
  let macUrl = "";
  let cloudPort = 0;
  let localUrl = "";
  let localPort = 0;
  let local: ChildProcess | null = null;
  let gatewayPort = 0;
  let gatewayUrl = "";
  let gateway: ChildProcess | null = null;
  let cloudUrl = "";
  let token = "";
  let tokenId = "";
  let libraryId = "";
  let admin: BrowserContext;
  let adminPage: Page;

  const dirs = () => ({
    IMAGEN_CLOUD_PATH: path.join(root, "mac", "cloud.json"),
    IMAGEN_CACHE_DIR: path.join(root, "mac", "cache"),
    IMAGEN_SECRETS_PATH: path.join(root, "mac", "secrets.json"),
    IMAGEN_UI_PATH: path.join(root, "mac", "ui.json"),
    IMAGEN_GATEWAY_ALLOW_HTTP: "1",
  });

  const startGateway = async (id: string) => {
    await stop(gateway);
    gateway = await start(
      "gateway",
      ["-m", "app.desktop"],
      { ...dirs(), IMAGEN_LIBRARY_MODE: "cloud", IMAGEN_CLOUD_ID: id, IMAGEN_PORT: String(gatewayPort) },
      gatewayPort,
    );
  };

  // The desktop backend on a folder under the temp root, as after a switch.
  const startLocal = async (folder: string) => {
    await stop(local);
    local = await start(
      "local",
      ["-m", "app.desktop"],
      { ...dirs(), IMAGEN_DATA_DIR: path.join(root, folder), IMAGEN_LIBRARY_MODE: "auto", IMAGEN_PORT: String(localPort) },
      localPort,
    );
  };

  async function createToken(name: string) {
    const res = await adminPage.request.post(`${cloudUrl}/api/auth/tokens`, {
      data: { name },
      headers: { Origin: cloudUrl },
    });
    expect(res.ok()).toBeTruthy();
    const body = await res.json();
    return { token: body.token as string, id: String(body.id ?? body.item?.id) };
  }

  test.beforeAll(async ({ browser }) => {
    fs.mkdirSync(RUN_DIR, { recursive: true });
    fs.mkdirSync(LOG_DIR, { recursive: true });
    fs.mkdirSync(SHOTS, { recursive: true });
    fs.mkdirSync(UPLOAD_SHOTS, { recursive: true });
    fs.mkdirSync(BINDING_SHOTS, { recursive: true });
    root = fs.mkdtempSync(path.join(RUN_DIR, "mac-cloud-"));
    fs.mkdirSync(path.join(root, "mac"));

    cloudPort = await freePort();
    localPort = await freePort();
    gatewayPort = await freePort();
    cloudUrl = `http://localhost:${cloudPort}`;
    localUrl = `http://127.0.0.1:${localPort}`;
    gatewayUrl = `http://127.0.0.1:${gatewayPort}`;
    await start(
      "server",
      [path.join(REPO, ...PY), "--port", String(cloudPort), "--data-dir", path.join(root, "server"), "--setup-code", SETUP_CODE],
      {},
      cloudPort,
    );
    const linkPort = await freePort();
    link = makeLink(linkPort, cloudPort);
    await link.up();
    // 127.0.0.1, so no second address family is tried.
    macUrl = `http://127.0.0.1:${linkPort}`;

    // The owner in a browser: passkey setup, a token for the Mac, some images.
    admin = await browser.newContext();
    adminPage = await admin.newPage();
    const cdp = await admin.newCDPSession(adminPage);
    await cdp.send("WebAuthn.enable");
    await cdp.send("WebAuthn.addVirtualAuthenticator", {
      options: {
        protocol: "ctap2",
        transport: "internal",
        hasResidentKey: true,
        hasUserVerification: true,
        isUserVerified: true,
      },
    });
    await adminPage.goto(`${cloudUrl}/setup`);
    await adminPage.locator("#setup-code").fill(SETUP_CODE);
    await adminPage.getByRole("button", { name: "Continue" }).click();
    await adminPage.locator("#setup-passkey-name").fill("Browser");
    await adminPage.getByRole("button", { name: "Add" }).click();
    await expect(adminPage.locator(".rm-chip.ok", { hasText: "Added" })).toBeVisible();
    await adminPage.getByRole("button", { name: "Continue" }).click();
    await adminPage.getByRole("checkbox").check();
    await adminPage.getByRole("button", { name: "Open library" }).click();
    await expect(adminPage.getByRole("tab", { name: "Library" })).toBeVisible();

    // Synthetic gradients drawn in the page; no real pictures anywhere.
    for (let i = 1; i <= 12; i++) {
      const b64 = await adminPage.evaluate((n) => {
        const canvas = document.createElement("canvas");
        canvas.width = canvas.height = 720;
        const ctx = canvas.getContext("2d")!;
        const fill = ctx.createLinearGradient(0, 0, 0, 720);
        fill.addColorStop(0, `hsl(${n * 47}, 35%, 30%)`);
        fill.addColorStop(1, `hsl(${n * 47 + 60}, 55%, 65%)`);
        ctx.fillStyle = fill;
        ctx.fillRect(0, 0, 720, 720);
        return canvas.toDataURL("image/png").split(",")[1];
      }, i);
      const res = await adminPage.request.post(`${cloudUrl}/api/images`, {
        headers: { Origin: cloudUrl },
        multipart: {
          files: {
            name: `seed-${String(i).padStart(2, "0")}.png`,
            mimeType: "image/png",
            buffer: Buffer.from(b64, "base64"),
          },
        },
      });
      expect(res.ok(), await res.text()).toBeTruthy();
    }
    const named = await adminPage.request.patch(`${cloudUrl}/api/storage/name`, {
      data: { name: "Studio cloud" },
      headers: { Origin: cloudUrl },
    });
    expect(named.ok(), await named.text()).toBeTruthy();
    ({ token, id: tokenId } = await createToken("MacBook Pro"));

    fs.writeFileSync(
      dirs().IMAGEN_UI_PATH,
      JSON.stringify({
        version: 1,
        recent_libraries: [
          { path: path.join(root, "Archive"), opened_at: Math.floor(Date.now() / 1000) - 3 * 86400 },
        ],
      }),
    );
    fs.mkdirSync(path.join(root, "Archive"));
    fs.writeFileSync(path.join(root, "Archive", "app.db"), "");
    await startLocal("Studio");
  });

  test.afterAll(async () => {
    await admin?.close();
    await link?.down();
    for (const proc of procs) await stop(proc);
    if (root && fs.existsSync(root)) execFileSync("/usr/bin/trash", [root]);
  });

  test("connect from a local library, then the switch confirmation", async ({ browser }) => {
    const { context, page, errors } = await appPage(browser);
    await page.goto(localUrl);
    const settings = await openSettings(page, "Library");
    await settings.getByRole("button", { name: /Connect to cloud/ }).click();
    const dialog = page.getByRole("dialog", { name: "Connect to a cloud library" });
    await expect(dialog).toBeVisible();

    // Bad address, unreachable, not Imagen, bad token, app too old, then ok.
    const address = dialog.getByLabel("Address");
    const secret = dialog.getByLabel("Access token");
    const check = dialog.getByRole("button", { name: /Check (connection|again)/ });
    await expect(check).toBeDisabled();
    await address.fill("ftp://nope");
    await secret.fill("img_wrong");
    await check.click();
    await expect(dialog).toContainText("https://");
    await address.fill("http://127.0.0.1:1");
    await check.click();
    await expect(dialog).toContainText("Couldn’t reach the server");
    await address.fill(localUrl);
    await check.click();
    await expect(dialog).toContainText("isn’t an Imagen cloud server");
    await address.fill(macUrl);
    await check.click();
    await expect(dialog).toContainText("this token isn’t valid");
    await shot(page, "ConnectStates-unauthorized");

    for (const status of ["app_too_old", "server_too_old"]) {
      await page.route("**/api/cloud-libraries/check", (route) =>
        route.fulfill({
          json: {
            status,
            library_id: null,
            library_name: null,
            api_version: status === "app_too_old" ? 2 : 3,
            server_api_version: status === "app_too_old" ? 3 : 2,
          },
        }),
      );
      await secret.fill(`img_${status}`);
      await check.click();
      if (status === "app_too_old") {
        await expect(dialog).toContainText("Update Imagen on this Mac first.");
        await shot(page, "ConnectStates-app-too-old");
        await expect(dialog.getByRole("button", { name: "Copy download link" })).toBeVisible();
      } else {
        await expect(dialog).toContainText("Update the server first.");
      }
      await page.unroute("**/api/cloud-libraries/check");
    }

    await secret.fill(token);
    // Editing a field clears the previous result.
    await expect(dialog.locator(".cl-result")).toHaveCount(0);
    await shot(page, "ConnectCloud");
    await check.click();
    await expect(dialog.locator(".cl-result.ok")).toContainText("Studio cloud · 12 images · 0 history");
    await shot(page, "ConnectStates-ok");
    await dialog.getByRole("button", { name: "Save for later" }).click();
    await expect(dialog).toBeHidden();
    await expect(settings).toBeVisible();

    const row = settings.locator(".settings-recent-row", { hasText: "Studio cloud" });
    await expect(row).toContainText("Cloud");
    await expect(row).toContainText(new URL(macUrl).host);
    await expect(settings.locator(".settings-recent-row")).toHaveCount(2);
    await shot(page, "Main");

    libraryId = (await (await page.request.get(`${localUrl}/api/cloud-libraries`)).json())[0].id;

    // Escape closes only the confirmation.
    await page.route("**/api/desktop/activity", (route) =>
      route.fulfill({ json: { generating: 2, queued_local: 0, lang: "en" } }),
    );
    await row.getByRole("button", { name: "Open", exact: true }).click();
    const confirm = page.getByRole("alertdialog");
    await expect(confirm).toContainText("Open “Studio cloud”?");
    await expect(confirm).toContainText("2 generations running on this Mac will stop");
    await expect(confirm).toContainText("Remote access pauses");
    await shot(page, "SwitchDialogs-to-cloud");
    await page.keyboard.press("Escape");
    await expect(confirm).toBeHidden();
    await expect(settings).toBeVisible();
    expect(await actions(page)).toEqual([]);
    await row.getByRole("button", { name: "Open", exact: true }).click();
    await confirm.getByRole("button", { name: "Stop them and open" }).click();
    await expect.poll(() => actions(page)).toEqual([`imagen-action://open-cloud/${libraryId}`]);

    // Local recents go to the shell directly, as before.
    await settings
      .locator(".settings-recent-row", { hasText: "Archive" })
      .getByRole("button", { name: "Open", exact: true })
      .click();
    await expect.poll(() => actions(page)).toContain("imagen-action://open-recent/0");

    // Local storage page.
    await settings.getByRole("button", { name: "Storage", exact: true }).click();
    await expect(settings).toContainText("On this Mac");
    await expect(settings).toContainText("Daily database backups");
    await expect(settings).toContainText("Cached cloud images");
    await shot(page, "StorageLocal");

    // /connect on a running backend shows the same form.
    await page.goto(`${localUrl}/connect`);
    await expect(page.getByRole("dialog", { name: "Connect to a cloud library" })).toBeVisible();
    await page.getByRole("button", { name: "Cancel" }).click();
    await expect.poll(() => actions(page)).toContain("imagen-action://cancel-connect");
    expect(errors).toEqual([]);
    await context.close();
  });

  test("the startup page's gateway without a library", async ({ browser }) => {
    await startGateway("");
    const { context, page, errors } = await appPage(browser);
    await page.goto(`${gatewayUrl}/connect`);
    const dialog = page.getByRole("dialog", { name: "Connect to a cloud library" });
    await dialog.getByRole("button", { name: "Cancel" }).click();
    await expect.poll(() => actions(page)).toEqual(["imagen-action://cancel-connect"]);
    await dialog.getByLabel("Address").fill(macUrl);
    await dialog.getByLabel("Access token").fill(token);
    await dialog.getByRole("button", { name: "Check connection" }).click();
    await dialog.getByRole("button", { name: "Open library" }).click();
    await expect.poll(() => actions(page)).toContain(`imagen-action://open-cloud/${libraryId}`);
    expect(errors).toEqual([]);
    await context.close();
  });

  test("cloud library open: pill, storage, cache and paused remote access", async ({ browser }) => {
    await startGateway(libraryId);
    const { context, page, errors } = await appPage(browser);
    await page.goto(gatewayUrl);
    const pill = page.locator("header.topbar .rm-pill");
    await expect(pill).toContainText("Studio cloud");
    const tiles = page.locator(".side-col img, aside img");
    await expect(tiles.first()).toBeVisible();
    // Open originals once so the cache holds both kinds.
    const images = await (await page.request.get(`${gatewayUrl}/api/images?limit=12`)).json();
    for (const image of images.items ?? images.images) {
      expect((await page.request.get(`${gatewayUrl}/api/images/${image.id}/file?v=${String(image.sha256).slice(0, 16)}`)).ok()).toBeTruthy();
    }
    await shot(page, "PillStates-online");

    // /connect on a connected gateway is the same form.
    await page.goto(`${gatewayUrl}/connect`);
    await page.getByRole("dialog", { name: "Connect to a cloud library" }).getByRole("button", { name: "Cancel" }).click();
    await expect.poll(() => actions(page)).toContain("imagen-action://cancel-connect");
    await page.goto(gatewayUrl);

    await pill.click();
    const pop = page.locator(".rm-pop");
    await expect(pop).toContainText("Token “MacBook Pro”");
    await expect(pop).toContainText("Images kept on this Mac");
    await expect(pop).toContainText("Remote access on this Mac is paused");
    await expect(pop.getByRole("button", { name: "Sign out" })).toHaveCount(0);
    await shot(page, "MacCloud");
    await pop.getByRole("button", { name: "Access settings" }).click();

    const settings = settingsOf(page);
    await expect(settings).toContainText("Other devices connect to it directly");
    await expect(settings).toContainText("Token “MacBook Pro”");
    await shot(page, "RemotePaused");
    await settings.getByRole("button", { name: "Manage in browser" }).click();
    await expect.poll(() => actions(page)).toContain("imagen-action://open-cloud-web");

    await settings.getByRole("button", { name: "Storage", exact: true }).click();
    await expect(settings).toContainText("Private bucket · imagen-media");
    await expect(settings).toContainText("Cached images");
    await expect(settings).toContainText("12 images");
    await shot(page, "StorageCloudApp");

    await settings.getByRole("button", { name: "Manage…" }).click();
    await expect(settings.getByRole("heading", { name: "Cached images" })).toBeVisible();
    const slider = settings.getByRole("slider", { name: "Maximum size" });
    await expect(slider).toHaveAttribute("aria-valuetext", "2 GB");
    await shot(page, "CacheManage");

    await slider.focus();
    await page.keyboard.press("ArrowRight");
    await expect(slider).toHaveAttribute("aria-valuetext", "5 GB");
    await expect
      .poll(async () => (await (await page.request.get(`${gatewayUrl}/api/cloud-cache`)).json()).settings.limit_gb)
      .toBe(5);
    await page.keyboard.press("End");
    await expect(slider).toHaveAttribute("aria-valuetext", "No limit");
    await settings.getByRole("button", { name: "Never" }).or(settings.getByRole("radio", { name: "Never" })).click();
    await expect
      .poll(async () => (await (await page.request.get(`${gatewayUrl}/api/cloud-cache`)).json()).settings.max_idle_days)
      .toBeNull();

    const originals = settings.getByRole("checkbox", { name: /Original images/ });
    const thumbs = settings.getByRole("checkbox", { name: /Thumbnails/ });
    const clear = settings.getByRole("button", { name: /^Clear \d/ });
    await originals.uncheck();
    await thumbs.uncheck();
    await expect(clear).toBeDisabled();
    await originals.check();
    await clear.click();
    await expect(page.getByText(/^Freed /)).toBeVisible();
    await expect(page.getByRole("alertdialog")).toHaveCount(0);
    await settings.getByRole("button", { name: "Back to Storage" }).click();
    await expect(settings).toContainText("Private bucket");

    // Library section: the open library, and back to a folder on this Mac.
    await settings.getByRole("button", { name: "Library", exact: true }).click();
    await expect(settings.locator(".settings-lib-card")).toContainText(new URL(macUrl).host);
    await expect(settings.locator(".settings-recent-row", { hasText: "Studio cloud" })).toHaveCount(0);
    await settings
      .locator(".settings-recent-row", { hasText: "Archive" })
      .getByRole("button", { name: "Open", exact: true })
      .click();
    const confirm = page.getByRole("alertdialog");
    await expect(confirm).toContainText("Open “Archive” on this Mac?");
    await expect(confirm).toContainText("Remote access comes back on");
    await shot(page, "SwitchDialogs-to-local");
    await confirm.getByRole("button", { name: "Open library" }).click();
    await expect.poll(() => actions(page)).toContain("imagen-action://open-recent/0");
    expect(errors).toEqual([]);
    await context.close();
  });

  test("pill states, token replacement and the unreachable page", async ({ browser }) => {
    const { context, page } = await appPage(browser);
    await page.goto(gatewayUrl);
    const pill = page.locator("header.topbar .rm-pill");
    await expect(pill).toContainText("Studio cloud");
    const heartbeat = () =>
      page.evaluate(() => {
        Object.defineProperty(document, "visibilityState", { value: "visible", configurable: true });
        document.dispatchEvent(new Event("visibilitychange"));
      });

    await page.route("**/api/session", (route) =>
      route.fulfill({
        status: 409,
        json: { detail: "cloud_version_mismatch", app_api_version: 2, server_api_version: 3 },
      }),
    );
    await heartbeat();
    await expect(pill).toContainText("Update needed");
    await shot(page, "PillStates-update");
    await page.unroute("**/api/session");
    await heartbeat();
    await expect(pill).toContainText("Studio cloud");

    // Revoke for real: the gateway answers cloud_token_invalid, not 401.
    const revoked = await adminPage.request.delete(`${cloudUrl}/api/auth/tokens/${tokenId}`, {
      headers: { Origin: cloudUrl },
    });
    expect(revoked.ok()).toBeTruthy();
    await heartbeat();
    await expect(pill).toContainText("Sign in again");
    await shot(page, "PillStates-sign-in");
    await expect(page).toHaveURL(`${gatewayUrl}/`);
    await pill.click();
    const dialog = page.getByRole("dialog", { name: /Replace the token/ });
    ({ token, id: tokenId } = await createToken("MacBook Pro"));
    await dialog.getByLabel("Access token").fill("img_wrong");
    await dialog.getByRole("button", { name: "Replace token" }).click();
    await expect(dialog).toContainText("this token isn’t valid");
    await dialog.getByLabel("Access token").fill(token);
    await dialog.getByRole("button", { name: "Replace token" }).click();
    await expect(dialog).toBeHidden();
    await expect(pill).toContainText("Studio cloud");

    await link.down();
    await heartbeat();
    await expect(pill).toContainText("Reconnecting…");
    await shot(page, "PillStates-reconnecting");
    await expect(pill).toContainText("Offline · Retry", { timeout: 45_000 });
    await shot(page, "PillStates-offline");

    await page.reload();
    await expect(page.getByRole("heading", { name: "Can’t reach Studio cloud" })).toBeVisible();
    await expect(page.locator(".cl-gate-status")).toContainText(/Trying again in \d+ s/);
    await shot(page, "CloudUnreachable");
    await page.getByRole("button", { name: "Open another library…" }).click();
    await expect.poll(() => actions(page)).toContain("imagen-action://change-library");

    await link.up();
    await page.getByRole("button", { name: "Try now" }).click();
    await expect(pill).toContainText("Studio cloud");
    await context.close();
  });

  test("generating pill, dark mode and the remove confirmation", async ({ browser }) => {
    const { context, page } = await appPage(browser, true);
    await page.route("**/api/providers", async (route) => {
      const res = await route.fetch();
      const body = await res.json();
      body.providers = body.providers.map((p: { id: string }) =>
        p.id === "vertex" ? { ...p, enabled: true, configured: true } : p,
      );
      await route.fulfill({ json: body });
    });
    await page.route("**/api/generate", (route) => {
      const body = route.request().postDataJSON() as { clientTaskId: string };
      return route.fulfill({ status: 202, json: { accepted: true, clientTaskId: body.clientTaskId } });
    });
    await page.route("**/api/generate/wait?*", () => {
      /* stays running */
    });
    const reports: { queued: number; running: number }[] = [];
    page.on("request", (req) => {
      if (req.method() === "PUT" && req.url().endsWith("/api/desktop/client")) reports.push(req.postDataJSON());
    });
    await page.goto(gatewayUrl);
    const prompt = page.getByRole("textbox", { name: /prompt/i }).or(page.locator("textarea")).first();
    await prompt.fill("synthetic test prompt");
    const generate = page.getByRole("button", { name: "Generate", exact: true });
    await generate.click();
    await generate.click();
    await expect(page.locator("header.topbar .rm-pill")).toContainText("2");
    // Both were submitted to the server, so neither holds back quitting.
    await expect.poll(() => reports.at(-1)).toMatchObject({ queued: 0, running: 2 });
    await shot(page, "PillStates-generating-dark");

    const settings = await openSettings(page, "Storage");
    await settings.getByRole("button", { name: "Manage…" }).click();
    await shot(page, "CacheManage-dark");
    await context.close();

    await stop(gateway);
    const local = await appPage(browser);
    await local.page.goto(localUrl);
    const localSettings = await openSettings(local.page, "Library");
    await localSettings.getByRole("button", { name: "More actions for “Studio cloud”" }).click();
    await local.page.getByRole("menuitem", { name: "Remove from this Mac…" }).click();
    const confirm = local.page.getByRole("alertdialog");
    await expect(confirm).toContainText("Remove “Studio cloud” from this Mac?");
    await expect(confirm).toContainText("revoke it on the server");
    await shot(local.page, "SwitchDialogs-remove");
    await confirm.getByRole("button", { name: "Remove" }).click();
    await expect(localSettings.locator(".settings-recent-row", { hasText: "Studio cloud" })).toHaveCount(0);
    await local.context.close();
  });

  // Synthetic gradients added to the local library, as in the cloud seed above.
  async function addLocalImages(page: Page, from: number, to: number) {
    const ids: number[] = [];
    for (let i = from; i <= to; i++) {
      const b64 = await page.evaluate((n) => {
        const canvas = document.createElement("canvas");
        canvas.width = canvas.height = 720;
        const ctx = canvas.getContext("2d")!;
        const fill = ctx.createLinearGradient(0, 0, 720, 720);
        fill.addColorStop(0, `hsl(${n * 29}, 60%, 35%)`);
        fill.addColorStop(1, `hsl(${n * 29 + 90}, 40%, 75%)`);
        ctx.fillStyle = fill;
        ctx.fillRect(0, 0, 720, 720);
        return canvas.toDataURL("image/png").split(",")[1];
      }, i);
      const res = await page.request.post(`${localUrl}/api/images`, {
        multipart: {
          files: { name: `local-${i}.png`, mimeType: "image/png", buffer: Buffer.from(b64, "base64") },
        },
      });
      expect(res.ok(), await res.text()).toBeTruthy();
      const body = await res.json();
      ids.push((body.items ?? body.images ?? body)[0].id);
    }
    return ids;
  }

  const addRecords = async (page: Page, imageIds: number[]) => {
    const res = await page.request.post(`${localUrl}/api/images/convert`, {
      data: { imageIds, to: "imported" },
    });
    expect(res.ok(), await res.text()).toBeTruthy();
  };

  const cloudImages = async () =>
    (await (await adminPage.request.get(`${cloudUrl}/api/images/ids`)).json()).ids.length as number;

  const bindingShot = async (page: Page, name: string) => {
    await page.waitForTimeout(350);
    await page.screenshot({ path: path.join(BINDING_SHOTS, `${name}.png`) });
  };

  const uploadShot = async (page: Page, name: string) => {
    await page.waitForTimeout(350);
    await page.screenshot({ path: path.join(UPLOAD_SHOTS, `${name}.png`) });
  };

  test("upload to the cloud: first, nothing new, cancel, new items and skipped", async ({ browser }) => {
    const { context, page, errors } = await appPage(browser);
    await page.goto(localUrl);

    // No saved cloud library (the previous test removed it): no entry at all.
    let settings = await openSettings(page, "Storage");
    await expect(settings).toContainText("Daily database backups");
    await expect(settings).not.toContainText("Upload to");

    const added = await page.request.post(`${localUrl}/api/cloud-libraries`, {
      data: { url: macUrl, token },
    });
    expect(added.ok(), await added.text()).toBeTruthy();
    await addRecords(page, (await addLocalImages(page, 1, 3)).slice(0, 2));
    const before = await cloudImages();

    // The cloud library before anything was uploaded from a Mac.
    await adminPage.setViewportSize({ width: 1440, height: 900 });
    await adminPage.goto(cloudUrl);
    await adminPage.evaluate(() => localStorage.setItem("imagen-lang", "en"));
    await adminPage.reload();
    await adminPage.getByRole("button", { name: "Settings" }).click();
    await expect(settingsOf(adminPage)).toContainText("Nothing uploaded yet");
    await bindingShot(adminPage, "web-storage-empty");

    await page.reload();
    settings = await openSettings(page, "Storage");
    const row = settings.locator(".rm-row", { hasText: "Upload to Studio cloud" });
    await expect(row).toContainText("Never uploaded. Copy this library to Studio cloud");
    await row.getByRole("button", { name: "Upload…" }).click();
    let dialog = page.getByRole("dialog", { name: "Upload “Studio” to the cloud" });
    await expect(dialog).toContainText("Uploads 3 images and all history");
    await expect(dialog).toContainText("don’t carry over");
    await expect(dialog).toContainText("one-way copy, from this Mac to the cloud");
    await expect(dialog).toContainText("is linked to the library “Studio”");
    await expect(dialog.getByRole("combobox", { name: "To" })).toBeVisible();
    await bindingShot(page, "first-upload-confirm");
    await uploadShot(page, "CopyToCloud-first");
    await page.keyboard.press("Escape");
    await expect(dialog).toBeHidden();
    await expect(settings).toBeVisible();

    await row.getByRole("button", { name: "Upload…" }).click();
    await dialog.getByRole("button", { name: "Upload", exact: true }).click();
    const done = page.getByRole("dialog", { name: "Upload finished" });
    await expect(done).toContainText("3 images and 2 records", { timeout: 30_000 });
    await expect(done).toContainText("All images arrived and were checked.");
    expect(await cloudImages()).toBe(before + 3);
    await done.getByRole("button", { name: "Done" }).click();

    // Again: nothing is new.
    await expect(row).toContainText(/Last uploaded \w+ \d+ from .+\. Up to date\./);
    await expect(row.getByRole("button", { name: "Up to date" })).toBeDisabled();
    await uploadShot(page, "StorageLocal-up-to-date");

    // New items, then watch the upload, leave it running and cancel it.
    await addRecords(page, await addLocalImages(page, 4, 12));
    await page.reload();
    settings = await openSettings(page, "Storage");
    await expect(row).toContainText("9 new images and 9 new records not uploaded yet");
    await bindingShot(page, "row-new-items");
    await uploadShot(page, "StorageLocal");
    await row.getByRole("button", { name: "Upload new…" }).click();
    dialog = page.getByRole("dialog", { name: "Upload new items" });
    await expect(dialog).toContainText("9 images and 9 records");
    await expect(dialog).toContainText("stay as they are");
    await expect(dialog).toContainText("don’t carry over");
    await uploadShot(page, "CopyToCloud-incremental");
    link.hold(5, 8_000);
    await dialog.getByRole("button", { name: "Upload 18 items" }).click();
    const running = page.getByRole("dialog", { name: "Uploading to Studio cloud…" });
    await expect(running).toContainText("5 of 9 images");
    await uploadShot(page, "CopyToCloud-running");

    await running.getByRole("button", { name: "Run in background" }).click();

    // Leaving the library now would stop the upload: every way out says so.
    await settings.getByRole("button", { name: "Library", exact: true }).click();
    const leave = page.getByRole("alertdialog");
    await settings.getByRole("button", { name: /Open existing/ }).click();
    await expect(leave).toContainText("The upload will stop");
    await bindingShot(page, "switch-while-uploading");
    await leave.getByRole("button", { name: "Cancel" }).click();
    await settings
      .locator(".settings-recent-row", { hasText: "Archive" })
      .getByRole("button", { name: "Open", exact: true })
      .click();
    await expect(leave).toContainText("The upload will stop");
    await leave.getByRole("button", { name: "Cancel" }).click();
    expect((await actions(page)).filter((a) => /open-(library|recent)/.test(a))).toEqual([]);
    await settings.getByRole("button", { name: "Close" }).click();
    await expect(settings).toBeHidden();
    settings = await openSettings(page, "Storage");
    await expect(row).toContainText("Uploading… 5 of 9 images");
    await row.getByRole("button", { name: "Show progress" }).click();
    await running.getByRole("button", { name: "Cancel", exact: true }).click();
    const cancelled = page.getByRole("dialog", { name: "Upload cancelled" });
    await expect(cancelled).toBeVisible({ timeout: 30_000 });
    expect(await cloudImages()).toBe(before + 3);
    link.hold(0, 0);

    await cancelled.getByRole("button", { name: "Upload again" }).click();
    await dialog.getByRole("button", { name: "Upload 18 items" }).click();
    await expect(done).toContainText("9 images and 9 records", { timeout: 30_000 });
    expect(await cloudImages()).toBe(before + 12);
    await uploadShot(page, "CopyToCloud-done");
    await done.getByRole("button", { name: "Open Studio cloud" }).click();
    const confirm = page.getByRole("alertdialog");
    await confirm.getByRole("button", { name: "Open library" }).click();
    await expect.poll(() => actions(page)).toContain(`imagen-action://open-cloud/${libraryId}`);

    // An original that is gone is reported, not silently left out.
    await addLocalImages(page, 13, 13);
    const images = path.join(root, "Studio", "images");
    const newest = fs
      .readdirSync(images)
      .map((file) => path.join(images, file))
      .sort((a, b) => fs.statSync(b).mtimeMs - fs.statSync(a).mtimeMs)[0];
    execFileSync("/usr/bin/trash", [newest]);
    await page.reload();
    settings = await openSettings(page, "Storage");
    await expect(row).toContainText("1 image wasn’t uploaded");
    // The check names the missing original; nothing to refresh.
    await settings.locator(".rm-row", { hasText: "Refresh edited originals" })
      .getByRole("button", { name: "Check…" }).click();
    const checked = page.getByRole("dialog", { name: "Refresh edited originals" });
    await expect(checked).toContainText("All originals match their records.", { timeout: 30_000 });
    await expect(checked).toContainText("can’t be refreshed: 1");
    await uploadShot(page, "Storage-refresh-originals");
    await checked.getByRole("button", { name: "Close", exact: true }).last().click();

    // An unreachable server says so and can be retried.
    await link.down();
    await page.reload();
    settings = await openSettings(page, "Storage");
    await expect(row).toContainText("Couldn’t reach the server");
    await link.up();
    await row.getByRole("button", { name: "Try again" }).click();
    await expect(page.getByRole("dialog", { name: "Upload new items" })).toContainText("wasn’t uploaded");
    // The list is folded, and names the file and why.
    const retry = page.getByRole("dialog", { name: "Upload new items" });
    await retry.getByRole("button", { name: "Show list (1)" }).click();
    await expect(retry.locator(".cu-skipped li")).toContainText("Original missing");
    await uploadShot(page, "CopyToCloud-skipped-list");
    expect(errors).toEqual([]);
    await context.close();
  });

  test("one library per cloud library: moved, refused, linked instead, merged", async ({ browser }) => {
    const { context, page, errors } = await appPage(browser);
    const openStorage = async () => {
      await page.goto(localUrl);
      return openSettings(page, "Storage");
    };
    const rowIn = (settings: ReturnType<typeof settingsOf>) =>
      settings.locator(".rm-row", { hasText: "Upload to Studio cloud" });
    const finish = async () => {
      const done = page.getByRole("dialog", { name: "Upload finished" });
      await expect(done).toBeVisible({ timeout: 30_000 });
      await done.getByRole("button", { name: "Done" }).click();
    };

    // The same library in another folder (another Mac) is still the linked one.
    await stop(local);
    fs.renameSync(path.join(root, "Studio"), path.join(root, "Studio moved"));
    await startLocal("Studio moved");
    let settings = await openStorage();
    await expect(rowIn(settings)).toContainText(/Last uploaded \w+ \d+ from /);
    await expect(rowIn(settings)).not.toContainText("is linked to");

    // A different library is refused, and told who is linked.
    await startLocal("Second");
    await addLocalImages(page, 20, 21);
    settings = await openStorage();
    const row = rowIn(settings);
    await expect(row).toContainText("Studio cloud is linked to “Studio”.");
    await bindingShot(page, "row-linked-elsewhere");
    await row.getByRole("button", { name: "Details…" }).click();
    const refused = page.getByRole("dialog", { name: "Linked to another library" });
    await expect(refused).toContainText("only takes uploads from the library “Studio” (computer: ");
    await bindingShot(page, "refused");
    const before = await cloudImages();
    await refused.getByRole("button", { name: "Cancel" }).click();
    expect(await cloudImages()).toBe(before);

    // Linking needs a second yes.
    await row.getByRole("button", { name: "Details…" }).click();
    await refused.getByRole("button", { name: "Link this library instead" }).click();
    const confirm = page.getByRole("alertdialog");
    await expect(confirm).toContainText("Nothing in the cloud is deleted");
    await bindingShot(page, "link-confirm");
    await confirm.getByRole("button", { name: "Link", exact: true }).click();
    const first = page.getByRole("dialog", { name: "Upload “Second” to the cloud" });
    await expect(first).toContainText("is linked to the library “Second”");
    await first.getByRole("button", { name: "Upload", exact: true }).click();
    await finish();
    expect(await cloudImages()).toBe(before + 2);

    // The cloud library in a browser: who uploads, and the switch.
    await adminPage.setViewportSize({ width: 1440, height: 900 });
    await adminPage.goto(cloudUrl);
    await adminPage.evaluate(() => localStorage.setItem("imagen-lang", "en"));
    await adminPage.reload();
    await adminPage.getByRole("button", { name: "Settings" }).click();
    const web = settingsOf(adminPage);
    await expect(web).toContainText(/Uploaded from: Second · .+ · \w+ \d+/);
    await expect(web).toContainText("They never go back to any Mac.");
    const limit = web.getByRole("switch", { name: "Accept one local library only" });
    await expect(limit).toHaveAttribute("aria-checked", "true");
    await bindingShot(adminPage, "web-storage");
    await limit.click();
    await expect(limit).toHaveAttribute("aria-checked", "false");
    await expect(web).toContainText("uploads from several libraries are merged");

    // With the limit off, another library is warned that it merges.
    await startLocal("Third");
    await addLocalImages(page, 22, 22);
    settings = await openStorage();
    await expect(rowIn(settings)).toContainText("Never uploaded.");
    await rowIn(settings).getByRole("button", { name: "Upload…" }).click();
    const third = page.getByRole("dialog", { name: "Upload “Third” to the cloud" });
    await expect(third).toContainText("already has uploads from the library “Second”");
    await expect(third).not.toContainText("is linked to the library");
    await bindingShot(page, "merge-warning");
    await third.getByRole("button", { name: "Upload", exact: true }).click();
    await finish();
    expect(await cloudImages()).toBe(before + 3);
    expect(errors).toEqual([]);
    await context.close();

    // The Mac app with the cloud library open shows the same, and can turn it on.
    await startGateway(libraryId);
    const app = await appPage(browser, true);
    await app.page.goto(gatewayUrl);
    const cloudSettings = await openSettings(app.page, "Storage");
    await expect(cloudSettings).toContainText("Uploaded from: Third");
    const inApp = cloudSettings.getByRole("switch", { name: "Accept one local library only" });
    await inApp.click();
    await expect(inApp).toHaveAttribute("aria-checked", "true");
    await inApp.scrollIntoViewIfNeeded();
    await bindingShot(app.page, "app-cloud-storage-dark");
    await app.context.close();

    // A library in iCloud Drive is flagged, and so are originals not downloaded.
    const icloud = await appPage(browser);
    await icloud.page.route("**/api/settings/library", async (route) => {
      const res = await route.fetch();
      await route.fulfill({ response: res, json: { ...(await res.json()), icloud: true } });
    });
    await startLocal("Third");
    await addLocalImages(icloud.page, 23, 23);
    const images = path.join(root, "Third", "images");
    const newest = fs
      .readdirSync(images)
      .map((file) => path.join(images, file))
      .sort((a, b) => fs.statSync(b).mtimeMs - fs.statSync(a).mtimeMs)[0];
    execFileSync("/usr/bin/trash", [newest]);
    await icloud.page.goto(localUrl);
    const library = await openSettings(icloud.page, "Library");
    await expect(library).toContainText("Don’t open it on two Macs at the same time.");
    await bindingShot(icloud.page, "library-icloud");
    await library.getByRole("button", { name: "Storage", exact: true }).click();
    await expect(rowIn(library)).toContainText("may not have been downloaded from iCloud");
    expect(icloud.errors).toEqual([]);
    await icloud.context.close();
  });
});
