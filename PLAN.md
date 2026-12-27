# SmartBoot 2.0 Implementation Plan

This document tracks SmartBoot 2.0 feature parity work against upstream Rufus (`pbatard/rufus`).

> **Scope note:** Development-only preview tooling is **not** part of the SmartBoot application and will not be shipped or deployed.

## Completed Baseline
- Compact PyQt6 desktop UI with light/dark themes, drag-and-drop, contextual Windows/persistence panels, shortcuts (`Alt+F/E/B/W/Z`), and OS-aware capability gating with tooltips.
- Hardened safety engine (`SB-01`..`SB-17`): canonical OS/boot/EFI/APFS disk protection, exclusive device open ordering, checked command execution, partition-table verification, read-only default bad-block scan, and typed confirmation tokens.
- Streaming compressed image writes (`.gz`, `.bz2`, `.xz`, `.zst`, `.zip`, `.vhd`) with expanded-size guards and post-write SHA-256 read-back verification.
- Cancellable background drive backup worker (`.img`, `.vhd`, `.img.gz`, `.vhd.gz`) with atomic `.part` writes and `.sha256` sidecars.
- Hardened HTTPS-only ISO downloader with downgrade redirect protection and SHA-256 verification.
- Timestamped rotating session logs, structured JSON diagnostic export, and `BootloaderStatusDialog`.
- Automated CI test/build matrix (Ubuntu & Windows), read-only QEMU BIOS/UEFI boot verification job, and hardware validation matrix (`docs/HARDWARE_MATRIX.md`).

## Active Implementation Tracks

### 1. Native Win32 & In-Process Formatting (`fat32` / `ext2fs` / `vds`)
- **Module:** `src/imaging/native_format.py` (integrated into `src/imaging/formatter.py`)
- Pure-Python in-process **FAT32** formatter (BPB, FSInfo, backup boot sector, FAT1/FAT2, root directory label entry, boot-sector verifier) — works without external `mkfs.vfat` or `diskpart`.
- Pure-Python in-process **ext2** formatter (rev 1 superblock, block group descriptor table, bitmaps, inode table, `/` and `/lost+found`, superblock verifier) — works without external `e2fsprogs`.
- Native Windows **VDS / Storage API** formatting script generator and runner (`Initialize-Disk`, `New-Partition`, `Format-Volume` with structured JSON output) replacing fragile localized `diskpart` stdout scraping where available, with safe fallback to `diskpart`.

### 2. WIM / VHDX / FFU / 7z Container Support
- **Modules:** `src/imaging/containers.py`, `src/imaging/compressed.py`
- **WIM / ESD (`MSWIM`):** Binary header parser, compression type detection (`NONE`/`XPRESS`/`LZX`/`LZMS`), embedded UTF-16LE XML index reader, and checked `wimlib-imagex`/`dism` apply & split wrappers.
- **VHDX (`vhdxfile`):** Header/region/metadata parser reading `VirtualDiskSize`, sector sizes, fixed vs. dynamic parameters, and streaming payload support (plus `qemu-img` fallback for dynamic/differencing VHDX).
- **FFU (`SignedImage ` / `ImageFlash  `):** v1/v2 security header, image header, and manifest parser with store geometry inspection.
- **7z (`.7z`):** Archive detection and streaming extraction via `7z`/`7zz`/`bsdtar`/`py7zr` honoring expanded-size bomb guards (`SB-09`).

### 3. Secure Boot / DBX / SBAT Signature Auditing (`pki.c` parity)
- **Modules:** `src/security/pki.py`, `SecureBootAuditDialog` in `src/gui/dialogs.py`
- Pure-Python PE32/PE32+ header & Authenticode `WIN_CERTIFICATE` parser computing true Authenticode PE SHA-256 digests (excluding CheckSum and Security Directory).
- UEFI `EFI_SIGNATURE_LIST` (`.bin` ESL) DBX parser + bundled known-revoked DBX digest database + Linux `/sys/firmware/efi/efivars/dbx-*` reader.
- `.sbat` section parser and minimum-generation revocation policy evaluator.
- Windows `WinVerifyTrust` ctypes hook when running on `win32`.
- In-app `SecureBootAuditDialog` for inspecting `.efi` files, ISOs, or mounted folders with JSON export.

### 4. Fido-Style Windows 10/11 Retail ISO Fetching
- **Modules:** `src/imaging/windows_iso.py`, integrated into `DownloadIsoDialog`
- Pure-Python HTTPS-only Microsoft retail ISO resolver (OS → Release → Edition → Language → Architecture) using strict redirect handling and explicit rate-limit/expiry error handling.
- Direct integration in `DownloadIsoDialog` alongside the static Linux/FreeDOS catalog and custom HTTPS URL mode.

### 5. Offline Bundled Bootloader Manager
- **Modules:** `src/bootloader/offline_bundle.py`, integrated into `BootloaderInstaller` and `BootloaderStatusDialog`
- Provenance-tracked offline bundle manifest covering `uefi_ntfs` (`v2.9` GPL-2.0), `efifs` (`v1.13` GPL-3.0), `freedos`, `syslinux`, `grub2`, `grub4dos`, `reactos`, and `uefi_shell`.
- Export/import/verify workflow for SHA-256-verified offline bootloader bundle archives (`.tar.gz` or directory) preserving `THIRD_PARTY_NOTICES.md` and `provenance.json`, rejecting stubs, and keeping third-party GPL-3.0 binaries out of git commits.
- One-click **Import Offline Bundle…** in `BootloaderStatusDialog`.
