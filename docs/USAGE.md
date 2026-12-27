# SmartBoot User Guide

## 1. Creating a Bootable USB Drive

1. **Device**: Connect your USB flash drive (or check *List USB Hard Drives* under *Show advanced drive properties* for USB HDDs/SSDs). Click the refresh button if needed.
2. **Boot selection**: Choose **Disk or ISO image (Please select)** and click **SELECT** (or drag and drop an `.iso`, `.img`, `.dd`, `.bin`, `.gz`, `.xz`, `.bz2`, `.zst`, `.zip`, or `.vhd` file onto the window). You can also pick **Non bootable** or external/host-supplied **FreeDOS**, **MS-DOS**, **Syslinux 4.07/6.04**, **GRUB 2.06**, **GRUB4DOS**, **ReactOS**, or **UEFI Shell** (when genuine upstream binaries/tools are present).
3. **Contextual Options**:
   - **Windows ISOs**: Choose between *Standard Windows installation* and *Windows To Go* in the **Image option** dropdown.
   - **Linux Live ISOs**: Drag the **Persistent partition size** slider to reserve ext4 persistent storage alongside the live system.
4. **Partition scheme & Target system**: Leave on SmartBoot's auto-detected values (`MBR` + `BIOS (or UEFI-CSM)` or `GPT` + `UEFI (non CSM)`), or adjust manually.
5. **Format Options**: Verify or edit the **Volume label**, **File system**, and **Cluster size**. Note: Bad-block scanning defaults to **Read-only scan (Safe)**; choosing **Destructive write test** permanently overwrites the entire drive.
6. **Start**: Click **START**. Confirm any ISOHybrid mode prompt or Windows User Experience customization options, verify the target device in the warning prompt, and monitor progress in **Status** or the **Log** window.

---

## 2. Verifying Image Checksums (`#`)

Click the **`#`** button next to `SELECT` (or choose *Compute checksums…* from the `▾` menu) to compute **MD5**, **SHA1**, **SHA256**, and **SHA512** hashes in a single pass. Paste an official publisher checksum into **Verify against expected checksum** to confirm integrity before writing.

---

## 3. Windows User Experience Customization

When writing a Windows ISO in standard ISO Image mode, SmartBoot prompts you to optionally generate `autounattend.xml` with:
- Bypass 4GB+ RAM, Secure Boot, and TPM 2.0 requirements
- Bypass online Microsoft account requirements (`BypassNRO`)
- Pre-create a local Administrator account
- Skip privacy/data collection prompts (`ProtectYourPC`)
- Disable automatic BitLocker device encryption (`PreventDeviceEncryption`)

---

## 4. Backing Up a USB Drive

Click the **diskette save icon** next to the **Device** selector to save the raw contents of an attached USB device to a `.img` image file.

---

## 5. Keyboard Shortcuts

| Shortcut | Action |
|---|---|
| `Ctrl+O` | Select disk or ISO image |
| `Ctrl+L` | Toggle Live Log window |
| `F5` | Refresh USB device list |
| `Alt+F` | Switch filesystem to `Large FAT32` |
| `Alt+E` | Set target system to `BIOS or UEFI` dual mode |
