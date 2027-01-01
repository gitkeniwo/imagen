#!/usr/bin/env bash
# Build Imagen.app: frontend -> PyInstaller backend -> Tauri bundle.
#
# Usage (from anywhere):
#   desktop/build.sh          # app only
#   desktop/build.sh --dmg    # app + Imagen_<version>_aarch64.dmg
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
export MACOSX_DEPLOYMENT_TARGET=15.0
DO_DMG=0

case "${1:-}" in
  "") ;;
  --dmg) DO_DMG=1 ;;
  *) echo "usage: $0 [--dmg]" >&2; exit 2 ;;
esac

echo "==> version consistency"
python3 "$ROOT/desktop/scripts/check_versions.py"

# Cargo.toml patches wry with vendor/wry (drag-and-drop abort fix). If tauri
# ever needs another wry version, Cargo silently falls back to crates.io and
# only warns "patch was not used"; fail instead so the fix is ported or dropped.
check_wry_patch() {
  if awk '/^\[\[package\]\]/{w=0} /^name = "wry"$/{w=1} w && /^source = /{bad=1} END{exit !bad}' \
    "$ROOT/desktop/src-tauri/Cargo.lock"; then
    echo "FAIL: wry comes from crates.io, not desktop/src-tauri/vendor/wry." >&2
    echo "      Port the collect_paths fix to the new wry version, or remove" >&2
    echo "      vendor/wry and [patch.crates-io] if upstream no longer unwraps." >&2
    exit 1
  fi
}

echo "==> vendored wry patch in use"
check_wry_patch

echo "==> frontend dialog check"
"$ROOT/desktop/scripts/check_frontend.sh"

echo "==> frontend (npm ci && npm run build)"
(cd "$ROOT/frontend" && npm ci && npm run build)

echo "==> backend (PyInstaller onedir)"
rm -rf "$ROOT/desktop/src-tauri/resources/imagen-backend"
# The app must not ship test or cloud-server packages: uv installs the `dev`
# group by default, and its test tools pull in boto3.
(cd "$ROOT/backend" && uv sync --group desktop --no-dev --frozen && \
  uv run --no-sync pyinstaller ../desktop/imagen-backend.spec \
    --distpath ../desktop/src-tauri/resources \
    --workpath ./build-desktop --noconfirm)
for pkg in boto3 botocore; do
  if [ -e "$ROOT/desktop/src-tauri/resources/imagen-backend/_internal/$pkg" ]; then
    echo "FAIL: $pkg ended up in the packaged backend" >&2
    exit 1
  fi
done

echo "==> Tauri bundle (aarch64-apple-darwin, app only)"
(cd "$ROOT/desktop" && npm ci && npx tauri build --target aarch64-apple-darwin --bundles app)
check_wry_patch

APP="$ROOT/desktop/src-tauri/target/aarch64-apple-darwin/release/bundle/macos/Imagen.app"
VERSION="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["version"])' \
  "$ROOT/desktop/src-tauri/tauri.conf.json")"
echo "==> built: $APP"

echo "==> bundled frontend matches frontend/dist"
BUNDLED_DIST="$APP/Contents/Resources/imagen-backend/_internal/frontend_dist"
[ -d "$BUNDLED_DIST" ] || { echo "FAIL: $BUNDLED_DIST missing" >&2; exit 1; }
diff -r "$ROOT/frontend/dist" "$BUNDLED_DIST" \
  || { echo "FAIL: bundled frontend differs from frontend/dist (stale build?)" >&2; exit 1; }

du -sh "$APP"

if [ "$DO_DMG" = "1" ]; then
  echo "==> DMG (Imagen_${VERSION}_aarch64.dmg)"
  STAGE="$(mktemp -d "${TMPDIR:-/tmp}/imagen-dmg-stage.XXXXXX")"
  MOUNT="$(mktemp -d "${TMPDIR:-/tmp}/imagen-dmg-mount.XXXXXX")"
  OUT_DIR="$ROOT/desktop/src-tauri/target/aarch64-apple-darwin/release/bundle/dmg"
  DMG="$OUT_DIR/Imagen_${VERSION}_aarch64.dmg"
  mkdir -p "$OUT_DIR"

  cleanup_dmg() {
    if mount | grep -q "on $MOUNT "; then
      hdiutil detach "$MOUNT" >/dev/null 2>&1 || true
    fi
    rm -rf "$STAGE" "$MOUNT"
  }
  trap cleanup_dmg EXIT

  ditto "$APP" "$STAGE/Imagen.app"
  ln -s /Applications "$STAGE/Applications"

  hdiutil create -volname Imagen -srcfolder "$STAGE" -ov -format UDZO "$DMG" >/dev/null

  echo "==> verify"
  hdiutil verify "$DMG" | tail -2

  hdiutil attach -readonly -nobrowse -mountpoint "$MOUNT" "$DMG" >/dev/null
  MOUNTED_APP="$MOUNT/Imagen.app"
  [ -d "$MOUNTED_APP" ] || { echo "FAIL: Imagen.app missing from DMG" >&2; exit 1; }
  [ -L "$MOUNT/Applications" ] || { echo "FAIL: Applications symlink missing from DMG" >&2; exit 1; }

  SIGN="$(codesign -dv "$MOUNTED_APP" 2>&1 | sed -n 's/^Signature=//p' | head -1)"
  [ "$SIGN" = "adhoc" ] || { echo "FAIL: signature=$SIGN" >&2; exit 1; }
  ARCHS="$(lipo -archs "$MOUNTED_APP/Contents/MacOS/Imagen")"
  [ "$ARCHS" = "arm64" ] || { echo "FAIL: archs=$ARCHS" >&2; exit 1; }
  MIN="$(/usr/libexec/PlistBuddy -c 'Print :LSMinimumSystemVersion' \
    "$MOUNTED_APP/Contents/Info.plist")"
  [ "$MIN" = "15.0" ] || { echo "FAIL: LSMinimumSystemVersion=$MIN" >&2; exit 1; }
  echo "DMG self-check: signature=adhoc archs=$ARCHS minimum=$MIN app=$(du -sh "$MOUNTED_APP" | awk '{print $1}')"

  hdiutil detach "$MOUNT" >/dev/null
  trap - EXIT
  rm -rf "$STAGE" "$MOUNT"

  echo "DMG: $DMG"
  echo "DMG size: $(du -h "$DMG" | awk '{print $1}')"
  echo "DMG sha256: $(shasum -a 256 "$DMG" | awk '{print $1}')"
fi
