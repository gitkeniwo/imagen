import { type ChildProcess, execFileSync, spawn } from "node:child_process";
import fs from "node:fs";
import net from "node:net";
import path from "node:path";
import { expect, test } from "@playwright/test";
import { LOG_DIR, REPO, RUN_DIR, pythonCommand } from "../paths";

const SCREENSHOT_DIR = path.join(REPO, "e2e", ".cloud-screenshots");
const SETUP_CODE = "test-setup-code-1234567890";

async function findFreeCloudPort(): Promise<number> {
  for (let port = 47940; port <= 47969; port++) {
    const free = await new Promise<boolean>((resolve) => {
      const srv = net.createServer();
      srv.once("error", () => resolve(false));
      srv.listen(port, "127.0.0.1", () => {
        srv.close(() => resolve(true));
      });
    });
    if (free) return port;
  }
  throw new Error("No free port in 47940-47969");
}

async function stopProc(proc: ChildProcess | null) {
  if (!proc || proc.exitCode !== null) return;
  const exited = new Promise<void>((resolve) => proc.once("exit", () => resolve()));
  proc.kill("SIGTERM");
  const timer = setTimeout(() => proc.kill("SIGKILL"), 5_000);
  await exited;
  clearTimeout(timer);
}

test.describe("Cloud web UI", () => {
  let proc: ChildProcess | null = null;
  let dataDir = "";
  let baseUrl = "";
  let logFile = "";

  test.beforeAll(async () => {
    fs.mkdirSync(RUN_DIR, { recursive: true });
    fs.mkdirSync(LOG_DIR, { recursive: true });
    fs.mkdirSync(SCREENSHOT_DIR, { recursive: true });

    const port = await findFreeCloudPort();
    dataDir = fs.mkdtempSync(path.join(RUN_DIR, "cloud-web-"));
    logFile = path.join(LOG_DIR, `cloud-web-${port}.log`);
    const out = fs.openSync(logFile, "w");

    const [cmd, ...pre] = pythonCommand();
    proc = spawn(
      cmd,
      [
        ...pre,
        path.join(REPO, "desktop", "scripts", "e2e_cloud_backend.py"),
        "--port",
        String(port),
        "--data-dir",
        dataDir,
        "--setup-code",
        SETUP_CODE,
      ],
      {
        cwd: REPO,
        stdio: ["ignore", out, out],
        env: { ...process.env },
      },
    );
    fs.closeSync(out);

    baseUrl = `http://localhost:${port}`;
    const deadline = Date.now() + 30_000;
    for (;;) {
      if (proc.exitCode !== null) {
        const tail = fs.existsSync(logFile) ? fs.readFileSync(logFile, "utf8") : "";
        throw new Error(`cloud backend exited (${proc.exitCode}):\n${tail}`);
      }
      try {
        const res = await fetch(`http://127.0.0.1:${port}/api/health`);
        if (res.ok) break;
      } catch {
        /* waiting for uvicorn */
      }
      if (Date.now() > deadline) {
        await stopProc(proc);
        throw new Error(`cloud backend on ${port} timed out; see ${logFile}`);
      }
      await new Promise((r) => setTimeout(r, 150));
    }
  });

  test.afterAll(async () => {
    await stopProc(proc);
    if (dataDir && fs.existsSync(dataDir)) {
      execFileSync("/usr/bin/trash", [dataDir]);
    }
  });

  test("setup, passkey sign-in, access, storage, limits, D18, and responsive states", async ({
    page,
  }) => {
    const pageErrors: string[] = [];
    page.on("pageerror", (err) => pageErrors.push(err.message));

    const cdp = await page.context().newCDPSession(page);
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

    // 1. Unauthenticated visit to `/` redirects to `/login` -> `/setup`.
    await page.goto(`${baseUrl}/`);
    await expect(page).toHaveURL(/\/setup$/);
    await expect(page.getByRole("heading", { name: "Enter the setup code" })).toBeVisible();

    // 2. Complete all 3 setup steps.
    await page.locator("#setup-code").fill(SETUP_CODE);
    await page.getByRole("button", { name: "Continue" }).click();

    await expect(page.getByRole("heading", { name: "Add a passkey" })).toBeVisible();
    await page.locator("#setup-passkey-name").fill("MacBook Pro");
    await page.getByRole("button", { name: "Add" }).click();
    await expect(page.locator(".rm-chip.ok", { hasText: "Added" })).toBeVisible();
    await page.screenshot({ path: path.join(SCREENSHOT_DIR, "setup.png") });
    await page.getByRole("button", { name: "Continue" }).click();

    await expect(page.getByRole("heading", { name: "Save your recovery code" })).toBeVisible();
    await page.getByRole("button", { name: "Copy" }).click();
    await page.getByRole("checkbox").check();
    await page.getByRole("button", { name: "Open library" }).click();

    // Lands in the app.
    await expect(page).toHaveURL(`${baseUrl}/`);
    await expect(page.getByRole("tab", { name: "Library" })).toBeVisible();

    // Verify D18: disabled Generate button + clear banner without key input link.
    await expect(
      page.locator(".notice", { hasText: "This server is not configured for image generation" }),
    ).toBeVisible();
    await expect(page.getByRole("button", { name: "Generate", exact: true })).toBeDisabled();
    await expect(page.locator(".provider-missing-link")).toHaveCount(0);

    // Verify CloudIndicator pill & popover.
    const cloudPill = page.locator("header.topbar .rm-pill");
    await expect(cloudPill).toBeVisible();
    await cloudPill.click();
    const pop = page.locator(".rm-pop");
    await expect(pop).toBeVisible();
    await expect(pop).toContainText(baseUrl);
    await expect(pop).toContainText("Signed in with a passkey");
    await expect(pop).toContainText("Online");
    await page.waitForTimeout(250);
    await page.screenshot({ path: path.join(SCREENSHOT_DIR, "home.png") });

    // 3. Sign out -> `/login` -> passkey sign-in -> lands in app.
    await pop.getByRole("button", { name: "Sign out" }).click();
    await expect(page).toHaveURL(/\/login$/);
    await expect(page.getByRole("heading", { name: "Sign in" })).toBeVisible();
    await page.screenshot({ path: path.join(SCREENSHOT_DIR, "login.png") });

    await page.getByRole("button", { name: "Continue with passkey" }).click();
    await expect(page).toHaveURL(`${baseUrl}/`);
    await expect(page.getByRole("tab", { name: "Library" })).toBeVisible();

    // 4. Settings: default section is Storage, Library nav item is hidden.
    await page.getByRole("button", { name: "Settings" }).click();
    const settings = page.getByRole("dialog", { name: "Settings" });
    await expect(settings).toBeVisible();
    await expect(settings.getByRole("button", { name: "Library" })).toHaveCount(0);
    await expect(settings.getByRole("button", { name: "Storage" })).toHaveAttribute(
      "aria-current",
      "page",
    );

    // 5. Settings › Storage: bucket, last4, backup info, test connection, rename library.
    await expect(settings).toContainText("imagen-media");
    await expect(settings).toContainText("1234");
    await expect(settings).toContainText("Backups are kept in the same bucket.");
    await settings.getByRole("button", { name: "Test connection" }).click();
    await expect(settings).toContainText("Connection works");
    await settings.locator(".settings-body").evaluate((el) => {
      el.scrollTop = 0;
    });
    await page.screenshot({ path: path.join(SCREENSHOT_DIR, "storage.png") });

    await settings.getByRole("button", { name: "Rename" }).click();
    const renameDialog = page.getByRole("dialog", { name: "Rename library" });
    await expect(renameDialog).toBeVisible();
    await renameDialog.locator("#cloud-library-name-input").fill("Studio cloud");
    await renameDialog.getByRole("button", { name: "Save" }).click();
    await expect(renameDialog).toBeHidden();
    await expect(settings).toContainText("Studio cloud");
    await expect(page.locator("header.topbar .rm-pill")).toContainText("Studio cloud");

    // 6. Settings › Cloud access: last passkey delete disabled, create & revoke token.
    await settings.getByRole("button", { name: "Cloud access" }).click();
    await expect(settings).toContainText("MacBook Pro");
    await expect(settings.getByRole("button", { name: "Remove" })).toBeDisabled();
    await page.screenshot({ path: path.join(SCREENSHOT_DIR, "access.png") });

    await settings.getByRole("button", { name: "New token" }).click();
    const newTokenDialog = page.getByRole("dialog", { name: "New access token" });
    await expect(newTokenDialog).toBeVisible();
    await newTokenDialog.locator("#new-token-name").fill("Mac mini");
    await newTokenDialog.getByRole("button", { name: "Create token" }).click();

    const revealDialog = page.getByRole("dialog", { name: "Copy your token now" });
    await expect(revealDialog).toBeVisible();
    await expect(revealDialog.locator(".cloud-token-value")).toContainText("img_");
    await page.screenshot({ path: path.join(SCREENSHOT_DIR, "new-token.png") });
    await revealDialog.getByRole("button", { name: "Done" }).click();
    await expect(revealDialog).toBeHidden();

    await expect(settings).toContainText("Mac mini");
    await settings.getByRole("button", { name: "Revoke" }).click();
    const confirmDialog = page.getByRole("alertdialog");
    await expect(confirmDialog).toBeVisible();
    await confirmDialog.getByRole("button", { name: "Revoke" }).click();
    await expect(settings).toContainText("No access tokens yet.");

    // 7. Settings › Providers: daily limit card & edit daily limit.
    await settings.getByRole("button", { name: "Providers" }).click();
    await expect(settings).toContainText("Cloud generation limits");
    await expect(settings).toContainText("0 of 100 used today");
    await expect(settings).toContainText("At the same time");
    const limitInput = settings.getByLabel("Generations per day");
    await expect(limitInput).toHaveValue("100");
    await limitInput.fill("42");
    await limitInput.press("Enter");
    await expect(settings).toContainText("0 of 42 used today");
    await page.screenshot({ path: path.join(SCREENSHOT_DIR, "limits.png") });

    await settings.getByRole("button", { name: "Close" }).click();
    await expect(settings).toBeHidden();

    // 8. Connection reconnecting -> recovery refresh.
    let sessionFails = 0;
    let imagesFetchCount = 0;
    await page.route("**/api/images?*", async (route) => {
      imagesFetchCount += 1;
      await route.continue();
    });
    await page.route("**/api/session", async (route) => {
      if (sessionFails > 0) {
        sessionFails -= 1;
        await route.abort("failed");
        return;
      }
      await route.continue();
    });

    // Simulate a dropped link during a session heartbeat by reloading or triggering visibilitychange.
    sessionFails = 2;
    await page.evaluate(() => {
      Object.defineProperty(document, "visibilityState", { value: "visible", configurable: true });
      document.dispatchEvent(new Event("visibilitychange"));
    });
    await expect(page.locator("header.topbar .rm-pill")).toContainText("Reconnecting…");
    const countBeforeRecovery = imagesFetchCount;
    // Let the next retry succeed and verify recovery triggers list refresh.
    sessionFails = 0;
    await expect(page.locator("header.topbar .rm-pill")).toContainText("Studio cloud", {
      timeout: 10_000,
    });
    await expect.poll(() => imagesFetchCount).toBeGreaterThan(countBeforeRecovery);
    await page.unroute("**/api/session");
    await page.unroute("**/api/images?*");

    // 9. Queue states: waiting for slot and 429 daily_limit pause without auto-retry.
    await page.route("**/api/providers", async (route) => {
      const res = await route.fetch();
      const body = await res.json();
      body.providers = body.providers.map((p: { id: string; enabled: boolean; configured: boolean }) =>
        p.id === "vertex" ? { ...p, enabled: true, configured: true } : p,
      );
      await route.fulfill({ json: body });
    });

    let generateCalls = 0;
    let firstTaskId = "";
    await page.route("**/api/generate", async (route) => {
      generateCalls += 1;
      const body = route.request().postDataJSON() as { clientTaskId: string; prompt: string };
      if (generateCalls === 1) {
        firstTaskId = body.clientTaskId;
        await route.fulfill({
          status: 202,
          json: { accepted: true, clientTaskId: firstTaskId },
        });
        return;
      }
      if (generateCalls === 2) {
        await route.fulfill({
          status: 429,
          json: {
            detail: "daily_limit",
            used: 42,
            limit: 42,
            resets_at: new Date(Date.now() + 2 * 3600_000).toISOString(),
          },
        });
        return;
      }
      await route.fulfill({
        status: 202,
        json: { accepted: true, clientTaskId: body.clientTaskId },
      });
    });

    await page.route("**/api/generate/wait?*", async (route) => {
      if (firstTaskId) {
        await route.fulfill({
          json: {
            revision: 1,
            results: {},
            progress: { [firstTaskId]: { phase: "waiting" } },
            unknown: [],
          },
        });
        return;
      }
      await route.fulfill({ json: { revision: 1, results: {}, progress: {}, unknown: [] } });
    });

    await page.reload();
    await expect(page.getByRole("button", { name: "Generate", exact: true })).toBeVisible();

    // Set undo send to 0s so queue submits immediately.
    await page.getByRole("button", { name: "Settings" }).click();
    await expect(settings).toBeVisible();
    await settings.getByRole("button", { name: "Preferences" }).click();
    await settings.getByLabel("Send delay (seconds)").fill("0");
    await settings.getByRole("button", { name: "Close" }).click();

    const prompt = page.getByRole("textbox", { name: "Prompt" });
    await prompt.fill("Task one waiting");
    await page.getByRole("button", { name: "Generate", exact: true }).click();
    await expect(page.locator(".queue")).toContainText("Waiting for slot");

    await prompt.fill("Task two hits limit");
    await page.getByRole("button", { name: "Generate", exact: true }).click();
    await expect(page.locator(".queue")).toContainText("Daily limit reached");
    await expect(page.locator(".queue")).toContainText("42 of 42 used today.");
    await expect(page.locator(".queue")).toContainText("Unsubmitted items in this queue are lost on refresh.");

    // Ensure no auto-retry happens while paused.
    const callsAtPause = generateCalls;
    await page.waitForTimeout(1500);
    expect(generateCalls).toBe(callsAtPause);

    // Clicking Continue submits manually.
    await page.getByRole("button", { name: "Continue" }).click();
    await expect.poll(() => generateCalls).toBe(callsAtPause + 1);

    await page.unroute("**/api/generate/wait?*");
    await page.unroute("**/api/generate");
    await page.unroute("**/api/providers");

    // 10. Dark mode + 375px phone viewport smoke check (no overflow or errors).
    await page.emulateMedia({ colorScheme: "dark" });
    await page.setViewportSize({ width: 375, height: 812 });
    await expect(page.locator(".phone-shell")).toBeVisible();
    await expect(page.locator(".phone-panel:not([hidden]) .phone-head .rm-pill")).toContainText(
      "Studio cloud",
    );

    expect(pageErrors).toEqual([]);
  });
});
