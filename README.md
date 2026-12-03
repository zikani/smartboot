# SmartBoot

SmartBoot is a Python/PyQt6 desktop application for creating bootable USB
drives from ISO and raw disk images.

## Features

- Graphical drive and image selection with live progress and logging
- USB device enumeration on Windows, Linux, and macOS
- Image probing for ISO9660, El Torito, EFI, and Windows install media
- MBR/GPT partition-scheme selection (automatic, MBR, GPT)
- Raw byte-for-byte image writing on Windows (hybrid ISOs and `.img`/`.dd`)
- Cancellation support and system-disk protection
- Organized `res/` resource tree for bootloader assets

## Requirements

- Python 3.10 or newer
- PyQt6 (`pip install -r requirements.txt`)
- **Windows:** administrator rights are required to write to physical drives

## Usage

```bash
pip install -r requirements.txt
python main.py
```

1. Click **Browse** and select an image (`.iso`, `.img`, or `.dd`).
2. Click **Refresh** to scan for USB drives, then pick the target drive.
3. Choose a partition scheme (Automatic is recommended).
4. Click **Start** and confirm the erase warning.

> **Warning:** writing erases the entire USB drive. The application refuses
> the system disk, but always double-check the selected device.

## Project layout

```
main.py                  Application entry point
requirements.txt         Python dependencies
src/
  gui/                   PyQt6 main window and worker threads
  imaging/               Image probing, device backends, and the write pipeline
  usb/                   Cross-platform USB device enumeration
  bootloader/            Bootloader resource planning/installation
res/                     Bootloader and support resources
  mbr/  uefi/  syslinux/  grub/  grub2/  freedos/
  hogger/  icons/  loc/  md5/  scripts/  setup/
docs/                    Additional documentation
.github/workflows/       CI definitions
```

## Current status

The Windows raw-write path is functional: the image is streamed directly to
the physical drive after `diskpart` prepares it. Raw writes are correct for
hybrid ISOs (e.g. most Linux distribution images) and pre-built `.img`/`.dd`
files that already contain a partition table and bootloader.

Still in progress:

- ISO-to-FAT32/NTFS file-copy strategy for non-hybrid images such as
  standard Windows install media
- Linux and macOS raw-device backends
- Populating `res/` with real bootloader binaries (syslinux, GRUB, UEFI:NTFS)
- Post-write verification

See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for internals and
[docs/DEVELOPMENT.md](docs/DEVELOPMENT.md) for how to work on the project.
