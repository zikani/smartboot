#!/usr/bin/env bash
set -euo pipefail

# Build a Linux AppDir (and AppImage if appimagetool is installed) for SmartBoot 2.0.
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
APPDIR="$ROOT/dist/SmartBoot.AppDir"

echo "Building SmartBoot GUI + CLI with PyInstaller..."
pyinstaller --noconfirm --clean "$ROOT/packaging/smartboot.spec"

rm -rf "$APPDIR"
mkdir -p "$APPDIR/usr/bin" "$APPDIR/usr/share/applications" "$APPDIR/usr/share/icons/hicolor/256x256/apps"
cp "$ROOT/dist/SmartBoot" "$APPDIR/usr/bin/SmartBoot"
cp "$ROOT/dist/smartboot-cli" "$APPDIR/usr/bin/smartboot-cli"
cp "$ROOT/packaging/linux/smartboot.desktop" "$APPDIR/smartboot.desktop"
cp "$ROOT/packaging/linux/smartboot.desktop" "$APPDIR/usr/share/applications/smartboot.desktop"

if [ -f "$ROOT/res/icons/smartboot.png" ]; then
  cp "$ROOT/res/icons/smartboot.png" "$APPDIR/smartboot.png"
  cp "$ROOT/res/icons/smartboot.png" "$APPDIR/usr/share/icons/hicolor/256x256/apps/smartboot.png"
fi

cat > "$APPDIR/AppRun" <<'EOF'
#!/usr/bin/env bash
HERE="$(dirname "$(readlink -f "$0")")"
if [ "${1:-}" = "--cli" ]; then
  shift
  exec "$HERE/usr/bin/smartboot-cli" "$@"
fi
exec "$HERE/usr/bin/SmartBoot" "$@"
EOF
chmod +x "$APPDIR/AppRun"

if command -v appimagetool >/dev/null 2>&1; then
  appimagetool "$APPDIR" "$ROOT/dist/SmartBoot-2.0.0-x86_64.AppImage"
  echo "Created $ROOT/dist/SmartBoot-2.0.0-x86_64.AppImage"
else
  echo "Prepared AppDir at $APPDIR (install appimagetool to produce .AppImage)."
fi
