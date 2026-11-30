# SmartBoot User Guide

This guide walks through every section of SmartBoot's Rufus-style interface.

---

## 1. Drive Properties

### Device
Select your target USB flash drive from the **Device** dropdown. Click the refresh icon (`F5`) if you plugged in a drive after launching SmartBoot.

> **Note:** If no physical USB storage device is attached, SmartBoot displays `No USB devices detected` and keeps **START** disabled.

### Boot selection
Choose what to write to the drive:
- **Disk or ISO image (Please select)**: Click **SELECT** or drag and drop an `.iso`, `.img`, `.bin`, or `.raw` file onto the window.
- **FreeDOS**: Formats the drive as bootable FreeDOS (`FAT32` + `MBR` + `AUTOEXEC.BAT`).
- **Non bootable**: Partitions and formats the drive for general storage without installing a bootloader.
- **Syslinux 6.04 / GRUB 2.06**: Installs a standalone bootloader for custom boot environments.

### Checksums (`#`)
Once an image is selected, click the **`#`** button next to **SELECT** to compute **MD5**, **SHA1**, **SHA256**, and **SHA512** hashes in one pass and verify against an official expected checksum.

### Image option (Windows ISOs)
Automatically appears when a Windows installation ISO is detected:
- **Standard Windows installation**: Creates standard bootable Windows installation media.
- **Windows To Go**: Configures options for portable Windows execution.

### Persistent partition size (Linux Live ISOs)
Automatically appears for persistence-capable Linux Live ISOs (such as Ubuntu, Linux Mint, Debian Live, Kali). Drag the slider or enter a size in MB to create a `casper-rw` ext4 persistence partition.

### Partition scheme & Target system
- **MBR + BIOS (or UEFI-CSM)**: Best for legacy BIOS systems and Dual boot ISOHybrids.
- **GPT + UEFI (non CSM)**: Recommended for modern UEFI systems and Windows 11.
- **BIOS or UEFI (Dual)**: Configures both MBR BIOS boot and EFI boot support.

### Advanced drive properties (`▸ Show advanced drive properties`)
- **List USB Hard Drives**: Includes non-removable USB HDDs/SSDs in the device list.
- **Add fixes for old BIOSes**: Applies legacy-BIOS compatibility partitioning adjustments.
- **Use Rufus MBR with BIOS ID**: Selects the MBR boot drive ID (`0x80`, `0x81`, or `0x82`).

---

## 2. Format Options

- **Volume label**: Automatically populated from the ISO Volume Descriptor and trimmed/sanitized for the selected filesystem.
- **File system**: `FAT32`, `Large FAT32`, `NTFS`, `exFAT`, `UDF`, `ext4`, `ext3`, `ext2` (filtered by host OS and boot mode).
- **Cluster size**: Leave on `Default` unless targeting specific firmware constraints.

### Advanced format options (`▸ Show advanced format options`)
- **Quick format**: Skips zero-filling the start of the disk (enabled by default).
- **Create extended label and icon files**: Writes `autorun.inf` and `SmartBoot.ico` to the drive root.
- **Verify written files after creation**: Reads back written files / DD blocks to catch silent corruption.
- **Check device for bad blocks**: Runs 1–4 non-destructive read passes across the drive before formatting.

---

## 3. Starting Creation & Prompts

1. Click **START**.
2. **ISOHybrid prompt** (if applicable): Choose **Write in ISO Image mode (Recommended)** for file-level extraction, or **Write in DD Image mode** for raw bit-for-bit imaging.
3. **Windows User Experience** (for Windows ISOs in ISO mode): Optionally generate `autounattend.xml` to bypass TPM 2.0 / Secure Boot / 4GB+ RAM checks, skip Microsoft Account login (`BypassNRO`), skip privacy prompts, disable BitLocker auto-encryption, or create a local admin account.
4. Confirm the **Data Loss Warning** dialog to begin writing. Progress, speed, and stage updates appear in the **Status** bar and **Log** window (`Ctrl+L`).
