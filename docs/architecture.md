# SmartBoot Architecture

SmartBoot follows a clean layered architecture separating the **PyQt6 Rufus-style GUI**, **QThread asynchronous workers**, and **cross-platform core storage/imaging backends**.

---

## 1. Architectural Overview

```text
+-------------------------------------------------------------------+
|                        gui/main_window.py                         |
|  Drive Properties | Format Options | Status | Bottom Action Bar   |
+-------------------+---------------------------+-------------------+
                    |                           |
                    v                           v
         +--------------------+      +----------------------+
         |   gui/dialogs.py   |      |    gui/worker.py     |
         | Checksums, WUE,    |      | DeviceRefreshWorker  |
         | WriteMode, Log     |      | IsoInspectWorker     |
         +--------------------+      | ChecksumWorker       |
                                     | CreationWorker       |
                                     +----------+-----------+
                                                |
     +------------------+-----------------------+-------------------+
     v                  v                       v                   v
+-----------+   +---------------+   +-------------------+   +---------------+
|USBManager |   |  ISOManager   |   |   DiskFormatter   |   |  ImageWriter  |
|lsblk/sysfs|   |ISO9660/ElTorito   |parted/diskpart/   |   |DD raw / 7z /  |
|PS/diskutil|   |Hybrid/UDF/Hash|   |diskutil/badblocks |   |bsdtar / PyISO |
+-----------+   +---------------+   +-------------------+   +-------+-------+
                                                                    |
                                                                    v
                                                        +-----------------------+
                                                        |  BootSectorManager    |
                                                        | Linux / Win / macOS   |
                                                        +-----------------------+
```

---

## 2. Core Modules

### `core/models.py`
Defines immutable/typed domain structures shared across GUI and backend layers:
- Enums: `BootSelection`, `PartitionScheme`, `TargetSystem`, `FileSystemType`, `WriteMode`, `WindowsImageOption`.
- Dataclasses: `USBDevice`, `ISOInfo`, `WindowsCustomizeOptions`, `FormatOptions`, `WriteJobOptions`, `ChecksumResult`, `BadBlockReport`.

### `core/usb_manager.py`
Enumerates **only real physical hardware** (never fabricates dummy drives):
- **Linux**: Invokes `lsblk -J -b -o ...`, inspects `/sys/block/<name>` (`ro`, `usb` subsystem, USB `version`), and falls back to `/dev/disk/by-id/usb-*`. Respects `include_usb_hdd` to mirror Rufus's *List USB Hard Drives* setting.
- **Windows**: Runs PowerShell `Get-Disk` / `Get-Partition` / `Get-Volume` over `BusType -eq 'USB'` or removable media.
- **macOS**: Parses `diskutil list external -plist` and `diskutil info -plist`.

### `core/iso_manager.py`
Pure-Python binary parser & extractor:
1. **Hybrid MBR/GPT inspection**: Reads sectors 0–1 to detect bootable partition entries (`0x55AA`) or `EFI PART`.
2. **Volume Descriptors**: Scans starting at sector `16` (`0x8000`) for ISO9660 Primary Volume Descriptors (`CD001`), El Torito Boot Records, and UDF descriptors (`BEA01` / `NSR02` / `NSR03`).
3. **El Torito Boot Catalog**: Reads platform IDs (`0x00` x86 BIOS, `0xEF` UEFI).
4. **Directory Tree Walker**: Walks ISO9660 directory records up to depth 3 to identify `/sources/install.wim`, `/efi/boot/bootx64.efi`, `/casper/`, `/live/`, `/isolinux/`, and `KERNEL.SYS` without requiring root loop mounts.
5. **Streaming Multi-Hash Engine**: Computes MD5, SHA1, SHA256, and SHA512 simultaneously in 1 MiB chunks with throughput and cancellation support.

### `core/disk_formatter.py`
- Validates device nodes (`_SAFE_LINUX_DEV_RE` on Linux) and sanitizes volume labels per filesystem rules (`11` uppercase chars for FAT32, `15` for exFAT, `16` for ext*, `32` for NTFS/UDF).
- Performs optional multi-pass aligned read verification (`check_bad_blocks`).
- Creates MBR or GPT partition tables, optional secondary `casper-rw` ext4 persistence partitions, formats filesystems, and writes `autorun.inf` + `SmartBoot.ico`.

### `core/image_writer.py`
- **DD Image Mode**: Writes raw 1 MiB aligned blocks with `os.fsync` and optional byte-for-byte verification.
- **ISO Image Mode**: Uses `7z`, `bsdtar`, built-in pure-Python ISO9660 extraction, or loop-mount copy.
- **Windows User Experience**: Writes `autounattend.xml` (`windowsPE`, `specialize`, and `oobeSystem` passes) for TPM/RAM/SecureBoot bypass, `BypassNRO`, `PreventDeviceEncryption`, and optional local admin creation.

### `core/boot_sector/`
- `base.py`: Generates 440-byte x86 MBR bootstrap code and validates PE/COFF (`MZ` + `PE\0\0`) EFI binaries.
- `linux.py`, `windows.py`, `macos.py`: Platform-specific Syslinux, GRUB2, `bootsect.exe`, `bless`, and MBR installers coordinated by `BootSectorManager`.

---

## 3. Creation Pipeline (`CreationWorker`)

1. **Pre-flight**: Checks write protection and verifies image size <= target device capacity.
2. **Format**: Optional bad-block scan → unmount → wipe signatures → create MBR/GPT + optional persistence partition → format filesystem → extended label files.
3. **Write Image**: Either DD raw write or ISO file extraction (+ `autounattend.xml` if configured).
4. **Boot Sector**: Installs BIOS, UEFI, Dual, Syslinux, GRUB2, or FreeDOS bootloader.
5. **Verify & Cleanup**: Optional read verification, `sync`, and temporary mount cleanup.
