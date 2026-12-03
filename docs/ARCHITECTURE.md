# Architecture

## Overview

SmartBoot is a small PyQt6 application. The GUI never touches disks
directly — all hardware access happens on background `QThread`s so the
interface stays responsive.

```
main.py
  └─ gui.main_window.MainWindow
       ├─ DeviceScanThread  → usb.devices.list_usb_devices()
       └─ WriteThread       → imaging.writer.ImageWriter.run()
                                ├─ imaging.iso.probe_image()
                                ├─ imaging.device.open_device()
                                │     └─ WindowsDeviceBackend (raw write)
                                └─ bootloader.installer.BootloaderInstaller
```

## Modules

### `src/gui/`

- `main_window.py` — main window, device/image pickers, scheme selector,
  progress bar, log pane, and the erase confirmation dialog.
- `worker.py` — `DeviceScanThread` (enumerates USB drives) and
  `WriteThread` (runs the writer pipeline). `WriteThread` accepts a
  `threading.Event` so the UI can cancel mid-write.

### `src/usb/`

- `devices.py` — `UsbDevice` dataclass plus `list_usb_devices()`, which
  shells out to platform tools:
  - Windows: PowerShell `Get-CimInstance Win32_DiskDrive` (USB only,
    `PHYSICALDRIVE0` excluded)
  - Linux: `lsblk -J`
  - macOS: `diskutil list -plist external`

### `src/imaging/`

- `iso.py` — `probe_image()` inspects the first MiB of an image and
  reports `ImageKind` (ISO9660 vs raw), El Torito, EFI boot files, and
  Windows-install layout hints.
- `device.py` — raw-device abstraction.
  - `DeviceBackend` protocol: `seek`, `write`, `flush`, `close`.
  - `WindowsDeviceBackend` uses `ctypes` against `kernel32`
    (`CreateFileW`, `WriteFile`, `SetFilePointerEx`, `FlushFileBuffers`)
    and runs `diskpart` (`attributes disk clear readonly` + `clean`)
    to dismount volumes before opening `\\.\PhysicalDriveN`.
  - `open_device()` is the platform factory; Linux/macOS currently raise
    `DeviceError`.
- `writer.py` — `ImageWriter.run()` orchestrates a write:
  1. cancel check → system-disk refusal → image probe
  2. size check (image must fit on the device)
  3. open backend, stream the image in `CHUNK_SIZE` (4 MiB) chunks,
     reporting percent progress and honoring cancellation
  4. flush, close, then ask `BootloaderInstaller` for the plan

### `src/bootloader/`

- `installer.py` — `BootloaderInstaller.plan()` picks a scheme
  (`mbr`, `gpt`, or `hybrid`) from the user's choice and the probe
  result, then maps it to resource folders under `res/`. `apply()`
  currently logs which resources exist; file-based installation is
  implemented by later strategies.

## Write strategies

| Strategy | Status | Behavior |
|---|---|---|
| `raw` | Windows only | Streams image bytes to the physical drive. Correct for hybrid ISOs and `.img`/`.dd` files that carry their own partition table and bootloader. |
| `iso→filesystem` | planned | Partition the drive, format FAT32/NTFS, copy ISO contents, install bootloader files from `res/`. Needed for standard Windows install ISOs. |

## Safety model

- `PhysicalDrive0`/`/dev/sda`/`disk0` are always refused.
- The UI requires an explicit confirmation before any write.
- `diskpart clean` runs before opening the device so mounted volumes
  cannot block the write.
- Cancellation is checked before every chunk write.

## Resource tree (`res/`)

Bootloader-relevant folders:

- `mbr/` — MBR boot code
- `uefi/` — UEFI:NTFS helper image and bootloaders
- `syslinux/` — `ldlinux` binaries and COM32 modules
- `grub/`, `grub2/` — GRUB4DOS / GRUB2 boot records
- `freedos/` — FreeDOS kernel for Windows-To-Go style media

Support folders (`icons/`, `loc/`, `md5/`, `scripts/`, `setup/`,
`hogger/`) are reserved for UI assets, scripts, and packaging helpers.
