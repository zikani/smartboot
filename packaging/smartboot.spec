# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for SmartBoot 2.0 (GUI + bundled resources + CLI)."""

from pathlib import Path

ROOT = Path(SPECPATH).resolve()

datas = [
    (str(ROOT / "res"), "res"),
]

hiddenimports = [
    "imaging.containers",
    "imaging.native_format",
    "imaging.windows_iso",
    "security.pki",
    "bootloader.offline_bundle",
]

# Desktop GUI executable
a_gui = Analysis(
    [str(ROOT / "main.py")],
    pathex=[str(ROOT), str(ROOT / "src")],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[str(ROOT / "packaging" / "hooks")],
    runtime_hooks=[],
    excludes=["tkinter"],
    noarchive=False,
)
pyz_gui = PYZ(a_gui.pure)
exe_gui = EXE(
    pyz_gui,
    a_gui.scripts,
    a_gui.binaries,
    a_gui.datas,
    [],
    name="SmartBoot",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=False,
    icon=str(ROOT / "res" / "icons" / "smartboot.ico") if (ROOT / "res" / "icons" / "smartboot.ico").is_file() else None,
)

# Headless scriptable CLI executable
a_cli = Analysis(
    [str(ROOT / "cli.py")],
    pathex=[str(ROOT), str(ROOT / "src")],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[str(ROOT / "packaging" / "hooks")],
    runtime_hooks=[],
    excludes=["PyQt6", "tkinter"],
    noarchive=False,
)
pyz_cli = PYZ(a_cli.pure)
exe_cli = EXE(
    pyz_cli,
    a_cli.scripts,
    a_cli.binaries,
    a_cli.datas,
    [],
    name="smartboot-cli",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=True,
)
