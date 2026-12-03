# Development

## Setup

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate
# Linux/macOS: source .venv/bin/activate
pip install -r requirements.txt
```

Run the app:

```bash
python main.py
```

## Verification

There is no test suite yet. Minimum checks before committing:

```bash
python -m compileall -q main.py src
python -c "import sys; sys.path.insert(0,'src'); import imaging.device, imaging.writer, imaging.iso, usb.devices, bootloader.installer, gui.worker, gui.main_window; print('imports ok')"
```

CI runs the same checks on Windows, Linux, and macOS
(see `.github/workflows/ci.yml`).

## Conventions

- Python 3.10+, `from __future__ import annotations` at the top of modules.
- GUI code stays in `src/gui/`; all disk access lives in `src/imaging/`
  and `src/usb/` so it can be unit-tested without Qt.
- Platform-specific code is isolated behind `sys.platform` checks
  (`imaging/device.py`, `usb/devices.py`).
- `res/` groups bootloader assets by type — add files under the
  matching folder rather than inventing new top-level directories.

## Adding a platform backend

1. Implement the `DeviceBackend` protocol (`seek`/`write`/`flush`/`close`)
   for the target OS in `src/imaging/device.py`.
2. Register it in `open_device()`.
3. Handle unmounting/dismissing mounted volumes inside `open()` —
   Windows uses `diskpart`; Linux will need `udisksctl`/`umount`,
   macOS `diskutil unmountDisk`.

## Testing disk writes safely

- On Linux, use a loop device (`losetup`) or a VM with a spare virtual
  disk — never test against a real drive.
- On Windows, a VHD or a sacrificial USB stick is the practical option.
- The `--dry-run` style path can be simulated by calling
  `probe_image()` and `BootloaderInstaller.plan()` without
  `open_device()`.
