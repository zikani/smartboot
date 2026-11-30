# Frequently Asked Questions (FAQ)

### Why does SmartBoot show "No USB devices detected"?
SmartBoot enumerates **only real physical USB storage devices** attached to the operating system (`lsblk` on Linux, `Get-Disk` on Windows, `diskutil` on macOS). It never populates simulated or dummy drives. In cloud containers or VMs without USB passthrough, the device list will remain empty.

### When should I choose ISO Image mode vs. DD Image mode?
- **ISO Image mode (Recommended)**: Formats the USB drive cleanly, extracts the ISO files, allows custom `autounattend.xml` / persistence / `autorun.inf`, and leaves the drive readable as standard storage.
- **DD Image mode**: Copies the image byte-for-byte directly to the block device. Use this for hybrid ISOs or raw `.img` files that fail to boot in ISO mode.

### Why did SmartBoot select NTFS instead of FAT32 for my Windows ISO?
Modern Windows 10/11 ISOs contain a `/sources/install.wim` file larger than 4 GiB, which exceeds FAT32's maximum single-file size limit. SmartBoot detects this automatically from the ISO9660 directory tree and recommends **NTFS**.

### How does the Windows User Experience customization work?
When enabled, SmartBoot writes an `autounattend.xml` file to the root of the USB installer with official Windows Setup `RunSynchronous` commands (`LabConfig` bypass flags, `BypassNRO`, `PreventDeviceEncryption`) and `OOBE` settings.

### How can I verify an ISO before flashing?
Select the ISO and click the **`#`** button next to **SELECT** (or `Tools → Compute Checksums…`). SmartBoot hashes the file in a single streaming pass to produce MD5, SHA1, SHA256, and SHA512 digests and compares against any expected hash you paste.
