# SmartBoot 2.0 Hardware & Boot Verification Matrix

This matrix tracks automated QEMU smoke tests and real physical USB validation across Windows and Linux hosts.

## 1. Automated Verification Commands

### Fetch & Verify Pinned Upstream UEFI:NTFS Binaries
SmartBoot pins upstream release digests for `pbatard/uefi-ntfs` (`v2.9`, GPL-2.0) and `pbatard/efifs` (`v1.13`, GPL-3.0) without silently committing third-party GPL-3.0 binaries into git:

```bash
python3 scripts/fetch_upstream_bootloaders.py --list
python3 scripts/fetch_upstream_bootloaders.py --out-dir res/uefi/upstream
python3 res/uefi/build_uefi_ntfs.py --verify --upstream-dir res/uefi/upstream
```

The fetcher enforces HTTPS-only redirects, verifies exact SHA-256 digests and PE/EFI headers, writes `provenance.json` and `THIRD_PARTY_NOTICES.md`, and assembles a 1 MiB FAT16 `uefi-ntfs.img` when `mkfs.vfat`, `mmd`, and `mcopy` are installed.

### Read-Only QEMU BIOS/UEFI Boot Check
Always runs with `-snapshot`, `readonly=on`, and `-nic none` so images and host disks are never modified:

```bash
# UEFI:NTFS image (Linux CI job runs this on ubuntu-latest)
python3 scripts/qemu_boot_check.py \
  --image /tmp/sb_upstream/uefi-ntfs.img \
  --mode uefi \
  --timeout 20 \
  --serial-log /tmp/qemu-uefi-serial.log

# Any ISO/IMG in both BIOS and UEFI modes
python3 scripts/qemu_boot_check.py --image path/to/image.iso --mode both --timeout 20
```

## 2. Host OS & Media Test Matrix

| Host OS | Media / Controller | Image Type | Layout / FS | Verify / Backup | Boot Target | Secure Boot | Status | Notes |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Linux (`ubuntu-latest` CI) | QEMU q35 raw disk | `uefi-ntfs.img` (v2.9 + efifs v1.13) | FAT16 ESP | SHA-256 provenance | UEFI (OVMF) | Off | Automated in CI | Serial log uploaded as `qemu-uefi-serial-log` |
| Linux (Ubuntu 24.04 / Debian 12) | USB 3.0 Flash (SanDisk / Kingston) | Ubuntu / Debian Live ISO | MBR / FAT32 or DD | SHA-256 manifest / DD read-back | BIOS & UEFI | On / Off | Manual | Confirm `blockdev --rereadpt` & udisks unmount |
| Linux (Fedora 41) | USB 3.1 Flash / SSD Enclosure | Fedora Workstation Live ISO | GPT / FAT32 + Persistence | SHA-256 manifest | UEFI | On | Manual | Verify `List USB Hard Drives` & typed token |
| Linux | USB 3.0 Flash | Backup to `.vhd.gz` / `.img.gz` | Any | `.sha256` sidecar | N/A | N/A | Manual | Confirm cancel removes `.part` temp file |
| Windows 11 23H2/24H2 | USB 3.0 Flash (FAT32 split) | Windows 11 ISO (`install.wim > 4 GiB`) | GPT / FAT32 | SHA-256 manifest | UEFI | On | Manual | Tests WIM splitting + `autounattend.xml` |
| Windows 11 23H2/24H2 | USB 3.0 Flash (UEFI:NTFS) | Windows 11 ISO | GPT / NTFS + UEFI:NTFS | SHA-256 manifest | UEFI | Off / On* | Manual | *Requires signed driver chain accepted by firmware |
| Windows 10 22H2 | USB 2.0 Flash | FreeDOS 1.3 / Syslinux | MBR / FAT32 | SHA-256 manifest | Legacy BIOS | N/A | Manual | Verify `0x80` SmartBoot MBR & USB 2.0 quirks |
| Windows 10/11 | USB HDD / NVMe Enclosure | Windows To Go / Compressed `.img.xz` | GPT / NTFS or DD | Compressed DD SHA-256 read-back | UEFI | Off | Manual | Verify fixed-disk warning banner in confirm dialog |

## 3. Known Controller & Firmware Quirks Checklist

- **USB-to-NVMe / UAS Enclosures**: Some Realtek/JMicron bridges report `removable=false`; enable *Show advanced drive properties → List USB Hard Drives* and double-check serial number before typing the confirmation token.
- **Large `install.wim` (> 4 GiB)**: When `UEFI:NTFS` is not fetched/verified, SmartBoot automatically defaults Windows ISOs to FAT32 (for `.swm` splitting) and warns before GPT + plain NTFS writes.
- **Slow USB 2.0 Drives**: Use the cancellable background backup worker (`.img.gz` or `.vhd.gz`) and verify the generated `<backup>.sha256` sidecar before reusing the drive.
- **Secure Boot & Third-Party NTFS Drivers**: Some OEM UEFI firmwares reject unsigned or older third-party NTFS drivers unless Secure Boot is disabled or the Microsoft UEFI CA / vendor shim trusts the signed loader.
- **Diagnostics Capture**: Open *Log → Export JSON…* after any failure to capture timestamped log entries, platform metadata, selected drive details, last image SHA-256, and bootloader provenance status.
