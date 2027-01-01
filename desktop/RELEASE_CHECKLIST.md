# Release checklist

## 1. Before tagging: run the full checks locally on `main`

Playwright UI checks run locally on macOS (not on GitHub Actions). Before
tagging a release on `main`, run:

```bash
desktop/scripts/release_check.sh
```

It runs `check_frontend`, `check_roles`, `check_providers`, `check_remote`,
`check_server_auth`, `check_generate_stream`, `check_series`, `check_imported`,
`check_timeline`, `check_retry_abort`, `smoke_backend`, `pytest`, and `check_ui`
(Playwright in Chromium, WebKit, and a 375×812 touch viewport), ending with
`RELEASE CHECK PASS` or `RELEASE CHECK FAIL` and printing the tested commit
hash. Nothing calls Vertex or the Gemini API; every check uses throwaway
libraries and ports 47901–47999.

For a quick backend/shell pass without Playwright during development, pass
`--no-ui` (always run the full `release_check.sh` without `--no-ui` before
tagging).

Only tag once the full run is green on a clean `main` commit. Pushing the
`v<version>` tag runs `desktop-release.yml`, which calls `.github/workflows/checks.yml`
(`frontend` + `backend` on Ubuntu) first: if it fails, nothing is built or
published and the Homebrew tap is not touched.

## 2. If the checks fail inside the release workflow

The tag exists but no release was made. Delete the tag on the remote and
locally, fix on `main`, re-run `desktop/scripts/release_check.sh` locally, then
tag again (example for `v0.2.22`):

```bash
git push origin :refs/tags/v0.2.22
git tag -d v0.2.22
# fix on main (PR, merge), then:
git switch main && git pull --ff-only
desktop/scripts/release_check.sh
git tag -a --cleanup=verbatim -F notes.md v0.2.22
git push origin v0.2.22
```

For local UI failures, the Playwright report, traces, screenshots, and videos
are saved in `e2e/playwright-report/` and `e2e/test-results/` (per-check logs
in `e2e/.release-check/`). Open a trace with `npx playwright show-trace trace.zip`
in `e2e/`.

## 3. Manual pass on the built app (≤ 2 minutes)

`check_ui` drives the web UI in a browser; it cannot drive the Tauri shell. On
the DMG build (or `desktop/build.sh` app), with a test library:

- [ ] Right-click an image (library tile, viewer): **no system image menu**
      (Copy Image / Download Image), only Imagen's menu.
- [ ] Context menu › **Download** saves the file (check `~/Downloads`).
- [ ] Context menu › **Copy image** (library and viewer): paste into
      Preview/Notes — it is the full-resolution original, not the thumbnail,
      and a JPEG/WebP keeps its format.
- [ ] Menu bar icon: the **popover** opens under the icon and shows status.
- [ ] **⌘W** hides the window and the app keeps running in the background
      (no Dock icon); reopening from the menu bar brings it back.
- [ ] With a generation running, **hold ⌘Q**: the HUD appears and the app
      quits only after holding; a short press does not quit.

## 4. Manual pass with a cloud library (built app)

Needs a test cloud server (never a production library) and an access token for
it.

- [ ] **Connect**: from the startup page and from Settings › Library, connect to
      the test server; "Cancel" on the startup form returns to the startup page.
- [ ] **Switch**: with a generation running in a local library, open the cloud
      library: the confirmation names the running count, and afterwards the app
      shows the cloud library. Switch back: no generation on the server stops,
      and Remote access returns to how it was.
- [ ] **Copy image** on a cloud image (library and viewer): paste into Preview;
      it is the full-resolution original in its own format.
- [ ] **Download** on a cloud image saves the original to `~/Downloads`.
- [ ] **⌘W** with a cloud generation running hides the window; reopening shows
      the finished result.
- [ ] **Offline start**: quit, turn the network off, start the app: "Can’t
      reach …" with a countdown; "Open another library…" goes to the startup
      page. Turn the network on: the library opens by itself.
- [ ] **Open in browser / Manage in browser** opens the server's address in the
      system browser.
- [ ] **Cached images**: clear the cache, then reopen an image; it downloads
      again.
- [ ] **Upload to cloud** (a synthetic local library, Settings › Storage): no
      entry without a saved cloud library; the first upload shows the counts and
      ends with "Upload finished"; right after, the row says "Up to date".
- [ ] **Upload new items**: add images locally; only they are counted. While it
      runs, close Settings and reopen: progress is still there. Cancel once,
      then upload again.
- [ ] **Upload interrupted**: quit the app during an upload; reopen: the row
      offers "Continue…" and finishing it leaves no duplicates in the cloud.
- [ ] **Upload append-only**: edit and delete an uploaded item locally, upload
      again: the cloud copy is unchanged.
- [ ] **Leave during an upload**: pick another library from the app menu's
      recent list and with "change library": a native warning says the upload
      will stop; Cancel keeps uploading.
- [ ] **One source per cloud library**: a second local library is refused and
      names the linked one; "Link this library instead" asks again and deletes
      nothing. A linked library moved to another folder is still accepted.
- [ ] **iCloud Drive library**: Settings › Library warns against opening it on
      two Macs; with an original not downloaded the upload skips it and says so.
