# SmartBoot

**SmartBoot 2.0** is a cross-platform Python and PyQt6 desktop application for formatting USB storage devices and creating bootable USB installation media on **Windows**, **Linux**, and **macOS**.

---

## Key Features

### Drive Properties
- **USB Device Detection**: Real hardware enumeration via Windows `Win32_DiskDrive`, Linux `lsblk`, and macOS `diskutil`, with system disk protection (`PhysicalDrive0`, `/dev/sda`, `/dev/disk0`).
- **Save Drive Backup**: Export an attached USB drive directly to a raw `.img` backup file.
- **Boot Selection & Split Image Picker**:
  - Supports **Disk or ISO image** (`.iso`, `.img`, `.dd`, `.bin`, plus compressed streams `.gz`, `.xz`, `.bz2`, `.zip`), **FreeDOS**, **MS-DOS**, **Syslinux 6.04**, **GRUB 2.06**, and **Non bootable**.
  - Drag-and-drop image loading, recent image history menu, and single-pass **MD5 / SHA1 / SHA256 / SHA512** checksum calculation & verification (`#`).
- **Contextual Options**:
  - **Image option** (*Standard Windows installation* or *Windows To Go*) automatically appears for Windows installation ISOs.
  - **Persistent partition size** slider (`writable` for Ubuntu-based live ISOs, `persistence` with `persistence.conf` for Debian-based live ISOs) automatically appears for Linux Live ISOs.
- **Partition Scheme & Target System**: `MBR`, `GPT`, or `Automatic` synchronized with `BIOS (or UEFI-CSM)`, `UEFI (non CSM)`, and `BIOS or UEFI`.
- **Advanced Drive Properties**:
  - *List USB Hard Drives*
  - *Add fixes for old BIOSes* (cylinder alignment and trailing compatibility partition)
  - *Use SmartBoot MBR with BIOS ID* (`0x80`, `0x81`, `0x82`)

### Format Options
- **Volume Label**: Automatically populated from ISO9660 / Joliet Primary Volume Descriptors and sanitized to match filesystem length rules.
- **Filesystems & Cluster Sizes**: `FAT32`, `Large FAT32`, `NTFS`, `exFAT`, `UDF`, `ext4`, `ext3`, `ext2` with cluster sizes from `512 bytes` up to `64 kilobytes`.
- **Advanced Format Options**:
  - *Quick format*
  - *Create extended label and icon files* (`autorun.inf` and `SmartBoot.ico`)
  - *Verify written image / files (SHA-256 read-back)*
  - *Check device for bad blocks* (`1` to `4` passes)

### Installation & Customization Dialogs
- **ISOHybrid Mode Prompt**: Choose between *ISO Image mode (Recommended)* and *DD Image mode* for hybrid images.
- **Windows User Experience (WUE)**: Generate `autounattend.xml` to bypass 4GB+ RAM / Secure Boot / TPM 2.0 checks, bypass online Microsoft account requirements, pre-create a local Administrator account, skip privacy prompts, and disable automatic BitLocker encryption.
- **Windows To Go & WIM Splitting**: Apply `install.wim` / `install.esd` with `wimlib-imagex` or `DISM` and offline SAN policy (`SanPolicy=4`), or automatically split >4 GiB `install.wim` files for FAT32 targets.
- **Live Log, Settings & Persistence**: Separate Log viewer (Save, Copy, Clear), Light/Dark themes, locale switcher, and persistent JSON settings (`settings.json`).

---

## Requirements

- **Python**: 3.10 or newer
- **GUI Framework**: `PyQt6 >= 6.4.0`
- **Privileges**: Administrator rights on Windows (auto-elevation prompt included) or `root` permissions on Linux/macOS to write directly to block devices.
- **Optional OS Tools**: `parted`, `dosfstools`, `ntfs-3g`, `7z`/`bsdtar`, `wimlib-imagex`/`dism`, `syslinux`, `grub-install`.

---

## Quick Start

### Install Dependencies & Run Desktop App

```bash
pip install -r requirements.txt
python3 main.py
```

### Run Headless via noVNC (Port 3000)

```bash
npm run dev
```

`server.mjs` starts `Xvfb :99`, `openbox`, `x11vnc`, `python3 main.py`, and `websockify` serving noVNC on port `3000`.

### Run Tests

```bash
python3 -m unittest discover -s tests -v
```

---

## Project Layout

```text
main.py                       # Application entry point & elevated CLI preset parser
requirements.txt              # Python dependencies (PyQt6>=6.4.0)
package.json / server.mjs     # Headless X11 + noVNC preview server
src/
├── bootloader/installer.py   # MBR bootstrap, PE/COFF EFI check, FreeDOS, Syslinux, GRUB2
├── gui/
│   ├── main_window.py        # SmartBoot compact PyQt6 UI & workflow orchestration
│   ├── dialogs.py            # Checksums, WriteMode, WindowsExperience, Log, Settings, About
│   ├── icons.py              # Vector SVG icon renderer
│   ├── settings.py           # Persistent JSON user preferences
│   ├── elevation.py          # Windows UAC relaunch helper
│   └── worker.py             # QThread workers (scan, probe, hash, write)
├── imaging/
│   ├── iso.py                # ISO9660/Joliet parser, pure-Python extractor & multi-hash engine
│   ├── compressed.py         # Streaming .gz/.xz/.bz2/.zip reader
│   ├── device.py             # Windows, Linux, and macOS raw block device backends
│   ├── formatter.py          # Partitioning, formatting, persistence, UEFI:NTFS, autorun.inf
│   └── writer.py             # DD/ISO pipeline, Windows To Go, WIM splitting, autounattend.xml
└── usb/devices.py            # Cross-platform real USB hardware enumeration
res/                          # Optional custom bootloader payloads & locales
docs/                         # Detailed Architecture, Usage, Development & FAQ guides
tests/                        # Automated unit test suite
```

---

## Documentation

- [Architecture Guide](docs/ARCHITECTURE.md)
- [User Guide](docs/USAGE.md)
- [Development Guide](docs/DEVELOPMENT.md)
- [FAQ](docs/FAQ.md)
