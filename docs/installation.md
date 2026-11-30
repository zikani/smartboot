# Installation Guide

## Requirements

- **Python**: 3.10 or newer (tested on Python 3.11)
- **GUI Framework**: `PyQt5 >= 5.15.0` (with QtSvg support)

### Optional System Tools (for full hardware flashing on Linux)
- `util-linux` (`lsblk`, `wipefs`, `umount`, `mount`)
- `parted`
- `dosfstools` (`mkfs.vfat`), `ntfs-3g` (`mkfs.ntfs`), `exfatprogs` (`mkfs.exfat`), `e2fsprogs` (`mkfs.ext4`)
- `p7zip-full` (`7z`) or `libarchive-tools` (`bsdtar`) for UDF ISOs
- `syslinux` / `grub2` for BIOS/EFI bootloader installation

---

## Desktop Installation

### Linux (Debian / Ubuntu)

```bash
sudo apt-get update
sudo apt-get install -y python3-pip python3-pyqt5 python3-pyqt5.qtsvg parted dosfstools ntfs-3g exfatprogs p7zip-full
pip install -r requirements.txt
sudo python3 main.py
```

*(Root / `sudo` privileges are required on Linux to partition and format physical `/dev/sdX` block devices.)*

### Windows

1. Install Python 3.11+ from [python.org](https://www.python.org/downloads/).
2. Install dependencies and launch as Administrator:

```powershell
pip install -r requirements.txt
python main.py
```

### macOS

```bash
pip3 install -r requirements.txt
sudo python3 main.py
```

---

## Headless / Browser Preview via noVNC

In headless Linux containers without a physical monitor:

```bash
sudo apt-get install -y xvfb openbox x11vnc novnc websockify x11-utils
npm run dev
```

Open `http://localhost:3000/` in any browser to access the live SmartBoot GUI over noVNC.
