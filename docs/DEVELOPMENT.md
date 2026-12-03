# Development Guide

## Setup

```bash
python3 -m venv .venv
# Windows: .venv\Scripts\activate
# Linux/macOS: source .venv/bin/activate
pip install -r requirements.txt
```

Run the desktop app:

```bash
python3 main.py
```

Or launch the headless X11 + noVNC web preview on port `3000`:

```bash
npm run dev
```

---

## Verification & Testing

Run the automated unit test suite:

```bash
python3 -m unittest discover -s tests -v
```

Compile and verify all module imports:

```bash
python3 -m compileall -q main.py src
python3 -c "import sys; sys.path.insert(0,'src'); import imaging.device, imaging.compressed, imaging.formatter, imaging.writer, imaging.iso, usb.devices, bootloader.installer, gui.worker, gui.icons, gui.settings, gui.dialogs, gui.main_window; print('all imports ok')"
```

---

## Conventions

- Target Python 3.10+ with `from __future__ import annotations`.
- Keep GUI widgets in `src/gui/` and disk, ISO, USB, and formatting logic in `src/imaging/`, `src/usb/`, and `src/bootloader/` so backend modules remain unit-testable without Qt.
- Never pass `shell=True` to `subprocess.run`; always pass explicit argument lists and validate block device paths.
- Store custom bootloader binaries under `res/<type>/` (`mbr/`, `uefi/`, `syslinux/`, `grub2/`, `freedos/`).
