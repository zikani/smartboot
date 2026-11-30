# SmartBoot

**A cross-platform, Rufus-inspired bootable USB media creator built with Python and PyQt5.**

SmartBoot mirrors the clean, proven layout and workflow of **Rufus** while supporting **Linux**, **Windows**, and **macOS** from a unified codebase. It performs real binary ISO9660 / El Torito / Hybrid / UDF inspection, streaming multi-hash checksum verification, MBR & GPT partitioning, ISO & DD imaging, Windows User Experience customization, Linux live persistence, and non-destructive bad-block scanning.

---

## Key Features

### Rufus-Structured UI
- **Drive Properties**:
  - Real-time USB device detection (`lsblk` + `sysfs` on Linux, PowerShell `Get-Disk` on Windows, `diskutil` on macOS) — zero dummy or simulated devices.
  - **Boot selection**: *Disk or ISO image*, *FreeDOS*, *Non bootable*, *Syslinux 6.04*, and *GRUB 2.06*, with drag-and-drop and recent image history.
  - **Dynamic contextual rows**:
    - *Image option* (*Standard Windows installation* / *Windows To Go*) when a Windows ISO is loaded.
    - *Persistent partition size* slider (`casper-rw` ext4 partition) when a persistence-capable Linux Live ISO is loaded.
  - **Partition scheme & Target system**: `MBR` / `GPT` synced automatically with `BIOS (or UEFI-CSM)`, `UEFI (non CSM)`, and `BIOS or UEFI (Dual)`.
  - **Advanced drive properties** expander: *List USB Hard Drives*, *Add fixes for old BIOSes*, and *Use Rufus MBR with BIOS ID* (`0x80`–`0x82`).
- **Format Options**:
  - *Volume label* auto-populated from the ISO Primary Volume Descriptor and sanitized per filesystem.
  - *File system* (`FAT32`, `Large FAT32`, `NTFS`, `exFAT`, `UDF`, `ext4`/`ext3`/`ext2`, `APFS`/`HFS+`) and *Cluster size* (`Default` through `64 KB`).
  - **Advanced format options** expander: *Quick format*, *Create extended label and icon files* (`autorun.inf` + `SmartBoot.ico`), *Verify written files*, and *Check device for bad blocks* (`1–4 Passes`).
- **Rufus Dialogs**:
  - **ISOHybrid Mode Prompt**: Lets you choose between *ISO Image mode (Recommended)* and *DD Image mode*.
  - **Windows User Experience**: Generates `autounattend.xml` to bypass 4GB+ RAM / TPM 2.0 / Secure Boot checks, remove online Microsoft account requirements, disable telemetry & BitLocker auto-encryption, and create a local administrator account.
  - **Checksums (`#`)**: Single-pass streaming **MD5**, **SHA1**, **SHA256**, and **SHA512** computation with copy buttons and expected-hash verification.
  - **Live Application Log**: Real-time log viewer with Save, Copy, and Clear controls.

---

## Project Structure

```text
smartboot/
├── main.py                       # CLI / PyQt5 entry point
├── package.json                  # noVNC dev/start/build scripts for web preview
├── server.mjs                    # Xvfb + Openbox + x11vnc + noVNC supervisor
├── requirements.txt              # Python dependencies (PyQt5>=5.15.0)
├── core/
│   ├── models.py                 # Typed dataclasses & Rufus workflow enums
│   ├── usb_manager.py            # Real OS-level USB block device enumeration
│   ├── iso_manager.py            # Binary ISO9660/El Torito/Hybrid parser, extractor & hash engine
│   ├── disk_formatter.py         # Partitioning, mkfs/diskpart/diskutil, bad-block scan, autorun
│   ├── image_writer.py           # DD raw writer, multi-backend ISO extractor, autounattend.xml
│   └── boot_sector/
│       ├── base.py               # MBR bootstrap builder & PE/COFF UEFI validator
│       ├── linux.py              # Syslinux, GRUB2 & MBR/EFI backend
│       ├── windows.py            # bootsect.exe & EFI backend
│       ├── macos.py              # bless & MBR/EFI backend
│       └── manager.py            # Cross-platform BootSectorManager dispatcher
├── gui/
│   ├── main_window.py            # Rufus-structured PyQt5 main window
│   ├── dialogs.py                # Checksums, WriteMode, WindowsExperience, Log, About
│   └── worker.py                 # Non-blocking QThread workers
├── resources/
│   └── icons.py                  # Vector SVG icon renderer
├── utils/
│   └── logger.py                 # Rotating file + GUI callback logger
├── tests/                        # Unit test suite (binary ISO, DD, formatter, GUI)
└── docs/                         # Detailed architecture, usage, installation & FAQ docs
```

---

## Quick Start

### Desktop (Linux / Windows / macOS)

```bash
pip install -r requirements.txt
python3 main.py
```

### Headless Container via noVNC (Port 3000)

```bash
npm run dev
```

`server.mjs` launches `Xvfb :99`, `openbox`, `x11vnc`, `python3 main.py`, and `websockify` serving `/usr/share/novnc` on `0.0.0.0:3000`.

### Running Tests

```bash
python3 -m unittest discover -s tests -v
```

---

## Documentation

- [Architecture Guide](docs/architecture.md)
- [User Guide](docs/usage.md)
- [Installation Guide](docs/installation.md)
- [FAQ](docs/faq.md)
- [Changelog](docs/changelog.md)
- [Contributing](docs/contributing.md)

---

## License

MIT License.
