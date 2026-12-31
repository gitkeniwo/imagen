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
