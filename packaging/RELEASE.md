# SmartBoot 2.0 Release & Packaging Guide

> **Scope note:** Development-only preview tooling is **not** part of SmartBoot release builds or installers.

## Prerequisites
- Python 3.10+ with `PyQt6>=6.5` and `pyinstaller>=6.0`.
- Optional: `zstandard>=0.22` (for `.zst` streaming) and `py7zr>=0.21` (for pure-Python `.7z` support).
- Windows installers: Inno Setup 6 (`iscc`).
- Linux AppImages: `appimagetool`.

## Build Executables (GUI + CLI)
```bash
pyinstaller --noconfirm --clean packaging/smartboot.spec
```
Outputs:
- `dist/SmartBoot` (or `dist/SmartBoot.exe`) — Desktop GUI
- `dist/smartboot-cli` (or `dist/smartboot-cli.exe`) — Scriptable headless CLI

## Windows Installer
```powershell
iscc packaging\windows\smartboot.iss
```
Produces `dist\installer\SmartBoot-2.0.0-Setup-x64.exe` with optional `smartboot-cli` PATH registration.

## Linux AppImage
```bash
chmod +x packaging/linux/build_appimage.sh
./packaging/linux/build_appimage.sh
```
Produces `dist/SmartBoot.AppDir` and (when `appimagetool` is installed) `dist/SmartBoot-2.0.0-x86_64.AppImage`.
Run the bundled CLI with `./SmartBoot-2.0.0-x86_64.AppImage --cli --help`.

## Offline Bootloader Bundles
Third-party GPL-3.0 binaries (such as `pbatard/efifs`) are **not** committed to git.
To ship an offline-ready bootloader bundle alongside a release:
1. Run `python3 scripts/fetch_upstream_bootloaders.py --fetch` on a clean build runner to download pinned SHA-256-verified assets.
2. Export with `python3 cli.py bundle export res/uefi/upstream smartboot-offline-bootloaders.tar.gz`.
3. Users can verify/import the bundle via **Bootloader Status → Import Offline Bundle…** or `smartboot-cli bundle import`.

## Release Checklist
- [ ] Run `python3 -m unittest discover -s tests -v`
- [ ] Run `python3 scripts/qemu_boot_check.py` (CI Linux job)
- [ ] Verify `smartboot-cli bootloader-status --json` and `smartboot-cli list-devices --json`
- [ ] Sign Windows executables/installer if a code-signing certificate is configured
