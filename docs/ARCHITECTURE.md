# SmartBoot Architecture

SmartBoot separates the **PyQt6 desktop interface** (`src/gui/`), **non-blocking background workers** (`src/gui/worker.py`), **USB hardware discovery** (`src/usb/`), **storage & imaging engine** (`src/imaging/`), and **bootloader setup** (`src/bootloader/`). All disk operations execute off the UI thread so controls remain responsive and cancellation works safely at chunk boundaries.

---

## System Diagram

```text
main.py
  └─ gui.main_window.MainWindow
       ├─ SettingsStore                 -> $XDG_CONFIG_HOME/smartboot/settings.json
       ├─ DeviceScanThread              -> usb.devices.list_usb_devices(include_usb_hdd)
       ├─ IsoProbeThread                -> imaging.iso.probe_image()
       ├─ ChecksumThread (Dialogs)      -> imaging.iso.compute_checksums()
       └─ WriteThread                   -> imaging.writer.ImageWriter.run()
                                             ├─ imaging.device.open_device() (Win/Linux/macOS raw I/O)
                                             ├─ imaging.compressed.open_image_stream()
                                             ├─ imaging.formatter.DiskFormatter.format_device()
                                             ├─ imaging.iso.extract_iso_python() / 7z / bsdtar
                                             └─ bootloader.installer.BootloaderInstaller.install()
```

---

## Modules

### `src/gui/`
- **`main_window.py`**: Compact SmartBoot UI organized into *Drive Properties*, *Format Options*, *Status*, and bottom utility/action bar, plus drag-and-drop and keyboard shortcuts (`Ctrl+O`, `Ctrl+L`, `F5`, `Alt+F`, `Alt+E`).
- **`dialogs.py`**:
  - `ChecksumDialog`: Single-pass streaming MD5, SHA1, SHA256, SHA512 calculator and expected-digest matcher.
  - `WriteModeDialog`: ISO Image mode vs. DD Image mode selection for ISOHybrid files.
  - `WindowsExperienceDialog`: Collects Windows 10/11 setup customization flags.
  - `LogDialog`: Live log window with Save, Copy, and Clear controls.
  - `SettingsDialog` & `AboutDialog`: Theme, default expander state, and environment info.
- **`worker.py`**: `DeviceScanThread`, `IsoProbeThread`, `ChecksumThread`, and `WriteThread` with `threading.Event` cancellation.
- **`icons.py`**: Renders vector SVG icons (`QtSvg`) for toolbar and action buttons.
- **`settings.py`**: JSON serialization of preferences and recent image paths.
- **`elevation.py`**: Windows `ShellExecuteW(..., "runas", ...)` relaunch passing job arguments.

### `src/usb/`
- **`devices.py`**: Enumerates real physical USB drives (`Win32_DiskDrive` via PowerShell on Windows, `lsblk -J -b` on Linux, `diskutil list -plist` on macOS) with `include_usb_hdd` filtering and system-disk exclusion.

### `src/imaging/`
- **`compressed.py`**: Streaming decompression and preflight expanded-size verification context manager supporting `.gz`, `.bz2`, `.xz`, `.zst`, `.zip`, and `.vhd` images alongside uncompressed binaries.
- **`iso.py`**:
  - `probe_image()`: Parses MBR/GPT hybrid signatures, ISO9660 Primary Volume Descriptors, Joliet UCS-2BE descriptors, UDF markers, El Torito boot headers, Windows layout hints, and Ubuntu (`writable`) / Debian (`persistence`) live layouts.
  - `extract_iso_python()`: Hardened pure-Python ISO9660/Joliet file extractor enforcing canonical path validation, cycle/depth/size limits, and truncated-extent failure without root loop mounts.
  - `compute_checksums()`: Computes MD5, SHA1, SHA256, and SHA512 simultaneously in 1 MiB chunks.
- **`device.py`**: Implements `DeviceBackend` across Windows (`WindowsDeviceBackend` via `kernel32` + `DeviceIoControl` handle identity/length checks), Linux (`LinuxDeviceBackend` exclusive open before `wipefs`/`umount`), and macOS (`DarwinDeviceBackend` via `diskutil unmountDisk` + raw `/dev/rdiskN` `fstat`/size validation).
- **`formatter.py`**: Creates MBR/GPT partition tables with checked command execution and post-creation partition map verification, secondary `ext4` persistence partitions, verified `UEFI_NTFS` partitions (when an upstream image with `provenance.json` is present), `mkfs.*`/`diskpart`/`diskutil` filesystem formatting, and `autorun.inf` + `SmartBoot.ico`.
- **`safety.py`**: Resolves OS root, boot, EFI, and active executable/working-directory mounts to canonical whole-disk identities across Linux, macOS, and Windows and revalidates before destructive operations.
- **`writer.py`**: Orchestrates pre-flight checks, expanded-stream bounds, read-only default / explicitly-confirmed destructive bad-block scans, DD raw/compressed streaming, ISO-to-filesystem extraction, >4 GiB `install.wim` splitting, `autounattend.xml` generation, Windows To Go (`wimlib-imagex`/`dism` + `san_policy.xml`), and source-manifest/readability verification.

### `src/bootloader/`
- **`installer.py`**:
  - `build_mbr_boot_code()`: Constructs 440-byte x86 MBR bootstrap code configured with SmartBoot BIOS drive IDs (`0x80`–`0x82`) or loads `res/mbr/mbr.bin`.
  - `validate_pe_efi_binary()`: Validates PE/COFF (`MZ` + `PE\0\0`) UEFI boot binaries.
  - `install()`: Installs genuine host-supplied or upstream-verified FreeDOS, MS-DOS, Syslinux (`syslinux` + BIOS modules), GRUB 2.06 (`grub-install` / `grub2-install`), GRUB4DOS, ReactOS FreeLoader, and UEFI Shell payloads, failing closed if required binaries or tools are unavailable.

---

## Safety Model
- Resolves OS root, boot, and EFI mounts to canonical whole physical disks on Linux, macOS, and Windows and refuses any target disk or alias overlapping them.
- Acquires and validates raw opened handles (`st_rdev`, `IOCTL_STORAGE_GET_DEVICE_NUMBER`, size, whole-disk status) before destructive commands or sector writes.
- Validates paths and avoids `shell=True` across all subprocess invocations; honors cooperative cancellation without forceful thread termination during disk operations.
