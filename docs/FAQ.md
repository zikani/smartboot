# Frequently Asked Questions

### Why does my USB drive not appear in the Device dropdown?
Ensure the drive is connected and click the Refresh icon (`↻`). If you are using a USB-connected hard drive or external SSD (non-removable media bit), expand **Show advanced drive properties** and check **List USB Hard Drives**. Any disk backing your OS root, boot, or EFI system partitions is always resolved canonically and excluded for safety.

### When should I choose ISO Image mode vs. DD Image mode?
For ISOHybrid images, **ISO Image mode (Recommended)** formats the drive normally, copies files, and allows features like Windows customization (`autounattend.xml`), FAT32 WIM splitting, and Linux persistence partitions. Use **DD Image mode** if a distribution fails to boot cleanly in ISO mode or requires an exact sector-by-sector replica.

### How does SmartBoot handle Windows ISOs with an `install.wim` larger than 4 GiB?
SmartBoot defaults to **FAT32** and automatically splits `install.wim` into FAT32-compatible `.swm` segments when `wimlib-imagex` or `dism` is installed. `UEFI:NTFS` is disabled unless you supply a verified upstream `res/uefi/upstream/uefi-ntfs.img` with `provenance.json`.

### How does Linux Live persistence work?
When a persistence-capable Ubuntu or Debian live ISO is loaded, SmartBoot reveals the **Persistent partition size** slider. During filesystem formatting, SmartBoot creates a secondary `ext4` partition labeled `writable` (Ubuntu) or `persistence` with a `/ union` `persistence.conf` file (Debian).

### What image formats are supported?
Uncompressed `.iso`, `.img`, `.dd`, and `.bin` images, as well as `.gz`, `.xz`, `.bz2`, `.zst`, `.zip`, and fixed `.vhd` disk images streamed with expanded-size capacity enforcement.
