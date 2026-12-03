# SmartBoot

**SmartBoot 2.0** is a cross-platform Python and PyQt6 desktop application for formatting USB storage devices and creating bootable USB installation media on **Windows**, **Linux**, and **macOS**.

---

## Download Built Apps

Pre-built standalone binaries are compiled automatically on every tagged release by the [Release Workflow](.github/workflows/release.yml) (`push` to tag `v*.*.*`) and on every push/PR by the [CI Build Workflow](.github/workflows/ci.yml).

> **GitHub Repository URL**: Replace `<owner>/<repo>` below with your GitHub repository path (for example `https://github.com/<owner>/<repo>`).

### Latest Release Downloads

- **All Releases & Release Notes**: `https://github.com/<owner>/<repo>/releases`
- **Latest Release Tag**: `https://github.com/<owner>/<repo>/releases/latest`
- **Automated CI Build Artifacts**: `https://github.com/<owner>/<repo>/actions/workflows/ci.yml`

| Platform | Package | Direct Release Asset URL (`v2.0.0` example) | Checksum |
| :--- | :--- | :--- | :--- |
| **Windows (x64)** | Standalone `.exe` | [`SmartBoot-v2.0.0-windows-x86_64.exe`](https://github.com/<owner>/<repo>/releases/download/v2.0.0/SmartBoot-v2.0.0-windows-x86_64.exe) | [`.sha256`](https://github.com/<owner>/<repo>/releases/download/v2.0.0/SmartBoot-v2.0.0-windows-x86_64.exe.sha256) |
| **Windows (Portable)** | `.zip` (`.exe` + `smartboot.ini` + bypass script) | [`SmartBoot-v2.0.0-windows-x86_64-portable.zip`](https://github.com/<owner>/<repo>/releases/download/v2.0.0/SmartBoot-v2.0.0-windows-x86_64-portable.zip) | [`.sha256`](https://github.com/<owner>/<repo>/releases/download/v2.0.0/SmartBoot-v2.0.0-windows-x86_64-portable.zip.sha256) |
| **Linux (x64)** | Compressed binary (`.tar.gz`) | [`SmartBoot-v2.0.0-linux-x86_64.tar.gz`](https://github.com/<owner>/<repo>/releases/download/v2.0.0/SmartBoot-v2.0.0-linux-x86_64.tar.gz) | [`.sha256`](https://github.com/<owner>/<repo>/releases/download/v2.0.0/SmartBoot-v2.0.0-linux-x86_64.tar.gz.sha256) |
| **macOS (Apple Silicon)** | App bundle (`.zip` / `SmartBoot.app`) | [`SmartBoot-v2.0.0-macos-arm64.zip`](https://github.com/<owner>/<repo>/releases/download/v2.0.0/SmartBoot-v2.0.0-macos-arm64.zip) | [`.sha256`](https://github.com/<owner>/<repo>/releases/download/v2.0.0/SmartBoot-v2.0.0-macos-arm64.zip.sha256) |
| **All Platforms** | Combined SHA-256 checksums | [`SHA256SUMS.txt`](https://github.com/<owner>/<repo>/releases/download/v2.0.0/SHA256SUMS.txt) | — |

### Trigger a New Release Build

```bash
git tag v2.0.0
git push origin v2.0.0
```

You can also trigger a release build manually from **Actions -> SmartBoot Build & Release -> Run workflow**.

---

## Key Features

### Drive Properties
- **USB Device Detection & Lock Checks**: Real hardware enumeration via Windows `Win32_DiskDrive`, Linux `lsblk`, and macOS `diskutil`, open-handle lock detection (`res/hogger/lock_check.ps1`, `lsof`, `fuser`), and strict system disk protection (`PhysicalDrive0`, `/dev/sda`, `/dev/disk0`).
- **Save Drive Backup**: Export an attached USB drive directly to a raw `.img` backup file.
- **Boot Selection & Split Image Picker**:
  - Supports **Disk or ISO image** (`.iso`, `.img`, `.dd`, `.bin`, plus compressed streams `.gz`, `.xz`, `.bz2`, `.zip`), **FreeDOS**, **MS-DOS**, **Syslinux 6.04**, **GRUB 2.06**, and **Non bootable**.
  - Drag-and-drop image loading, recent image history menu, and single-pass **MD5 / SHA1 / SHA256 / SHA512** checksum calculation & verification (`#`).
- **Contextual Options**:
  - **Image option** (*Standard Windows installation* or *Windows To Go*) automatically appears for Windows installation ISOs.
  - **Persistent partition size** slider (`writable` for Ubuntu-based live ISOs, `persistence` with `persistence.conf` for Debian-based live ISOs) automatically appears for Linux Live ISOs across Linux, Windows, and macOS formatters.
- **Partition Scheme, MBR & UEFI:NTFS**:
  - `MBR`, `GPT`, or `Automatic` synchronized with `BIOS (or UEFI-CSM)`, `UEFI (non CSM)`, and `BIOS or UEFI`.
  - Cross-platform 440-byte relocating LBA MBR (`INT 13h AH=42h`, `res/mbr/mbr.bin`) preserving sector-0 partition tables, plus executable x64/ARM64 PE32+ UEFI:NTFS helper image (`res/uefi/uefi-ntfs.img`).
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
  - *Check device for bad blocks* (`1` to `4` passes of `0x00`, `0xFF`, `0x55`, `0xAA` write-read-verify checks)

### Customization, Bundled Resources & Localization
- **ISOHybrid Mode Prompt**: Choose between *ISO Image mode (Recommended)* and *DD Image mode* for hybrid images.
- **Windows User Experience (WUE)**: Generate `autounattend.xml` and `SmartBoot_InPlace_Upgrade.cmd` (`res/setup/in_place_bypass.cmd`) to bypass 4GB+ RAM / Secure Boot / TPM 2.0 checks, bypass online Microsoft account requirements, pre-create a local Administrator account, skip privacy prompts, and disable automatic BitLocker encryption.
- **Windows To Go & WIM Splitting**: Apply `install.wim` / `install.esd` with `wimlib-imagex` or `DISM` and offline SAN policy (`SanPolicy=4`), or automatically split >4 GiB `install.wim` files for FAT32 targets.
- **Resource Bundle & Portable INI**: Dual loose `res/` and packed `res/smartboot.res` loading verified against `res/manifest.json` SHA-256 digests, plus portable `smartboot.ini` overrides.
- **Live Log, Settings & Localization**: Full UI & dialog translations (`en-US`, `de-DE`, `fr-FR`, `es-ES`), Light/Dark themes, Live Log viewer (Save, Copy, Clear), and persistent JSON settings (`settings.json`).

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

### Build Resource Bundle & Executable Locally

```bash
python3 res/mbr/build_mbr.py
python3 res/uefi/build_uefi_ntfs.py
python3 res/freedos/build_dos.py
python3 res/scripts/pack_resources.py

pip install pyinstaller pillow
pyinstaller --noconfirm --clean --windowed --onefile --name SmartBoot --paths src --icon res/icons/smartboot.ico --add-data "res:res" --hidden-import res.uefi.build_uefi_ntfs main.py
```

*(On Windows cmd/PowerShell, use `--add-data "res;res"`.)*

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
main.py                       # Application entry point, frozen _MEIPASS & CLI preset parser
requirements.txt              # Python dependencies (PyQt6>=6.4.0)
package.json / server.mjs     # Headless X11 + noVNC preview server
.github/workflows/
├── ci.yml                    # Cross-platform test matrix & PyInstaller CI builds
└── release.yml               # Tagged release packager, SHA256SUMS.txt & GitHub Release publisher
src/
├── resources.py              # Dual loose res/ and packed smartboot.res loader + SHA-256 verifier
├── bootloader/installer.py   # Cross-platform LBA MBR, PE32+ EFI check, FreeDOS, Syslinux, GRUB2
├── gui/
│   ├── main_window.py        # SmartBoot compact PyQt6 UI & workflow orchestration
│   ├── dialogs.py            # Localized Checksums, WriteMode, WUE, Log, Settings, About dialogs
│   ├── icons.py              # Vector SVG icon renderer
│   ├── settings.py           # JSON preferences + portable smartboot.ini support
│   ├── elevation.py          # Windows UAC relaunch helper
│   └── worker.py             # QThread workers (scan, probe, hash, write)
├── imaging/
│   ├── iso.py                # ISO9660/Joliet parser, pure-Python extractor & multi-hash engine
│   ├── compressed.py         # Streaming .gz/.xz/.bz2/.zip reader
│   ├── device.py             # Windows, Linux, and macOS raw block backends + lock detection
│   ├── formatter.py          # Multi-partition formatting, persistence, UEFI:NTFS, autorun.inf
│   └── writer.py             # DD/ISO pipeline, WTG, WIM split, autounattend.xml, bad-block scan
└── usb/devices.py            # Cross-platform real USB hardware enumeration
res/                          # Deterministic binary builders, smartboot.res, manifest.json & locales
docs/                         # Detailed Architecture, Usage, Development & FAQ guides
tests/                        # Automated unit test suite
```

---

## Documentation

- [Architecture Guide](docs/ARCHITECTURE.md)
- [User Guide](docs/USAGE.md)
- [Development Guide](docs/DEVELOPMENT.md)
- [FAQ](docs/FAQ.md)
