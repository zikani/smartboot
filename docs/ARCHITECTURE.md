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
- **`compressed.py`**: Streaming decompression context manager supporting `.gz`, `.bz2`, `.xz`, and `.zip` images alongside uncompressed binaries.
- **`iso.py`**:
  - `probe_image()`: Parses MBR/GPT hybrid signatures, ISO9660 Primary Volume Descriptors, Joliet UCS-2BE descriptors, UDF markers, El Torito boot headers, Windows layout hints, and Ubuntu (`writable`) / Debian (`persistence`) live layouts.
  - `extract_iso_python()`: Pure-Python recursive ISO9660/Joliet file extractor requiring no external archive tools or root loop mounts.
  - `compute_checksums()`: Computes MD5, SHA1, SHA256, and SHA512 simultaneously in 1 MiB chunks.
- **`device.py`**: Implements `DeviceBackend` across Windows (`WindowsDeviceBackend` via `kernel32`), Linux (`LinuxDeviceBackend` with `umount`/`wipefs`/`os.O_SYNC`/`blockdev`), and macOS (`DarwinDeviceBackend` via `diskutil unmountDisk` + `/dev/rdiskN`).
- **`formatter.py`**: Creates MBR/GPT partition tables, old-BIOS cylinder-aligned partitions, secondary `ext4` persistence partitions, `UEFI_NTFS` FAT16 helper partitions, `mkfs.*`/`diskpart`/`diskutil` filesystem formatting, and `autorun.inf` + `SmartBoot.ico`.
- **`writer.py`**: Orchestrates pre-flight checks, bad-block scans, DD raw/compressed streaming, ISO-to-filesystem extraction, >4 GiB `install.wim` splitting, `autounattend.xml` generation, Windows To Go (`wimlib-imagex`/`dism` + `san_policy.xml`), and SHA-256 post-write verification.

### `src/bootloader/`
- **`installer.py`**:
  - `build_mbr_boot_code()`: Constructs 440-byte x86 MBR bootstrap code configured with SmartBoot BIOS drive IDs (`0x80`–`0x82`) or loads custom payloads from `res/mbr/`.
  - `validate_pe_efi_binary()`: Validates PE/COFF (`MZ` + `PE\0\0`) UEFI boot binaries.
  - `install()`: Configures FreeDOS (`FDCONFIG.SYS`, `AUTOEXEC.BAT`), MS-DOS (`CONFIG.SYS`), Syslinux 6.04 (`syslinux.cfg` + COM32 modules), and GRUB 2.06 (`grub-install` / `grub.cfg`).

---

## Safety Model
- Refuses known system disk targets (`PhysicalDrive0`, `/dev/sda`, `/dev/disk0`) in both writer and device backends.
- Validates Linux/macOS device paths with strict regular expressions before passing arguments to external utilities without shell interpolation.
- Requires explicit confirmation before erasing target media and honors cancellation cleanly between chunk reads/writes.
