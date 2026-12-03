"""Cross-platform partitioning, formatting, persistence partitions, UEFI:NTFS helper, and autorun icon generation."""

from __future__ import annotations

import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Callable, Optional

from resources import load_bytes_resource
from usb.devices import UsbDevice

_SAFE_LINUX_DEV_RE = re.compile(r"^/dev/(sd[a-z]+|nvme\d+n\d+|mmcblk\d+|vd[a-z]+)$")


def sanitize_volume_label(label: str, filesystem: str) -> str:
    """Sanitize volume label per target filesystem specification."""
    cleaned = re.sub(r'[\\/:*?"<>|]+', "_", (label or "SMARTBOOT").strip()) or "SMARTBOOT"
    fs = filesystem.upper()
    if fs in ("FAT32", "LARGE FAT32", "FAT"):
        return cleaned.upper()[:11]
    if fs == "EXFAT":
        return cleaned[:15]
    if fs in ("EXT2", "EXT3", "EXT4"):
        return cleaned[:16]
    return cleaned[:32]


def linux_mkfs_command(
    part: str,
    filesystem: str,
    label: str,
    cluster_size: Optional[int] = None,
    quick_format: bool = True,
) -> Optional[list[str]]:
    """Build safe argv list for Linux mkfs.* without invoking a shell."""
    fs = filesystem.upper()
    if fs == "FAT":
        tool = shutil.which("mkfs.vfat") or shutil.which("mkfs.fat")
        if not tool:
            return None
        cmd = [tool, "-F", "16", "-n", label]
        if cluster_size and cluster_size >= 512:
            spc = max(1, min(128, cluster_size // 512))
            cmd.extend(["-s", str(spc)])
        cmd.append(part)
        return cmd
    if fs in ("FAT32", "LARGE FAT32"):
        tool = shutil.which("mkfs.vfat") or shutil.which("mkfs.fat")
        if not tool:
            return None
        cmd = [tool, "-F", "32", "-n", label]
        if cluster_size and cluster_size >= 512:
            spc = max(1, min(128, cluster_size // 512))
            cmd.extend(["-s", str(spc)])
        cmd.append(part)
        return cmd
    if fs == "NTFS":
        tool = shutil.which("mkfs.ntfs")
        if not tool:
            return None
        cmd = [tool, "-L", label]
        if quick_format:
            cmd.append("-f")
        if cluster_size:
            cmd.extend(["-c", str(cluster_size)])
        cmd.append(part)
        return cmd
    if fs == "EXFAT":
        tool = shutil.which("mkfs.exfat")
        return [tool, "-n", label, part] if tool else None
    if fs == "UDF":
        tool = shutil.which("mkudffs")
        return [tool, "--label", label, part] if tool else None
    if fs in ("EXT2", "EXT3", "EXT4"):
        tool = shutil.which(f"mkfs.{fs.lower()}")
        return [tool, "-F", "-L", label, part] if tool else None
    return None


def build_minimal_ico() -> bytes:
    """Build a valid 16x16 32-bit RGBA Windows .ico icon for SmartBoot extended label files."""
    w, h = 16, 16
    header = struct.pack("<HHH", 0, 1, 1)
    bmp_header = struct.pack("<IIIHHIIIIII", 40, w, h * 2, 1, 32, 0, w * h * 4, 0, 0, 0, 0)
    pixels = bytearray()
    for y in range(h):
        for x in range(w):
            if 2 <= x <= 13 and 2 <= y <= 13:
                pixels.extend(b"\xD8\x65\x00\xFF")
            else:
                pixels.extend(b"\x00\x00\x00\x00")
    image_data = bmp_header + bytes(pixels) + (b"\x00" * (h * 4))
    entry = struct.pack("<BBBBHHII", w, h, 0, 0, 1, 32, len(image_data), 22)
    return header + entry + image_data


def write_extended_label_files(mount_dir: Path, label: str) -> None:
    """Create SmartBoot autorun.inf and SmartBoot.ico at the target volume root."""
    if not mount_dir.is_dir():
        return
    try:
        (mount_dir / "autorun.inf").write_text(
            f"[Autorun]\r\nLabel={label}\r\nIcon=SmartBoot.ico\r\n",
            encoding="utf-8",
        )
        ico_bytes = load_bytes_resource("icons", "smartboot.ico") or build_minimal_ico()
        (mount_dir / "SmartBoot.ico").write_bytes(ico_bytes)
    except OSError:
        pass


class DiskFormatter:
    """Cross-platform disk partitioning & formatting orchestrator."""

    def __init__(self, platform_override: Optional[str] = None) -> None:
        self.platform = platform_override or sys.platform

    def format_device(
        self,
        device: UsbDevice,
        scheme: str,
        filesystem: str,
        volume_label: str,
        cluster_size: Optional[int] = None,
        quick_format: bool = True,
        extended_label_icon: bool = True,
        persistent_size_mb: int = 0,
        persistence_label: str = "writable",
        fix_old_bios: bool = False,
        uefi_ntfs_helper: bool = False,
        log: Optional[Callable[[str], None]] = None,
    ) -> Path:
        """Partition and format target USB device, returning mounted volume path."""
        label = sanitize_volume_label(volume_label, filesystem)
        if self.platform.startswith("linux"):
            mnt = self._format_linux(
                device,
                scheme,
                filesystem,
                label,
                cluster_size,
                quick_format,
                persistent_size_mb,
                persistence_label,
                fix_old_bios,
                uefi_ntfs_helper,
                log,
            )
        elif self.platform == "win32":
            mnt = self._format_windows(
                device,
                scheme,
                filesystem,
                label,
                cluster_size,
                quick_format,
                persistent_size_mb,
                persistence_label,
                fix_old_bios,
                uefi_ntfs_helper,
                log,
            )
        elif self.platform == "darwin":
            mnt = self._format_darwin(
                device,
                scheme,
                filesystem,
                label,
                persistent_size_mb,
                persistence_label,
                fix_old_bios,
                uefi_ntfs_helper,
                log,
            )
        else:
            raise RuntimeError(f"Unsupported platform for formatting: {self.platform}")

        if extended_label_icon:
            write_extended_label_files(mnt, label)
        return mnt

    def _format_linux(
        self,
        device: UsbDevice,
        scheme: str,
        filesystem: str,
        label: str,
        cluster_size: Optional[int],
        quick_format: bool,
        persistent_size_mb: int,
        persistence_label: str,
        fix_old_bios: bool,
        uefi_ntfs_helper: bool,
        log: Optional[Callable[[str], None]],
    ) -> Path:
        dev = device.device_id
        if not _SAFE_LINUX_DEV_RE.match(dev) or dev == "/dev/sda":
            raise ValueError(f"Refusing unsafe device path: {dev}")
        if not os.path.exists(dev):
            raise FileNotFoundError(f"Device node not found: {dev}")

        parted = shutil.which("parted")
        if not parted:
            raise RuntimeError("Linux formatting requires 'parted' to be installed.")

        sep = "p" if dev[-1].isdigit() else ""
        for i in range(1, 16):
            p = f"{dev}{sep}{i}"
            if os.path.exists(p):
                subprocess.run(["umount", "-f", p], capture_output=True, timeout=15)
        subprocess.run(["umount", "-f", dev], capture_output=True, timeout=15)

        if shutil.which("wipefs"):
            subprocess.run(["wipefs", "-a", dev], capture_output=True, timeout=20)
        if not quick_format:
            subprocess.run(
                ["dd", "if=/dev/zero", f"of={dev}", "bs=1M", "count=16", "conv=fsync"],
                capture_output=True,
                timeout=60,
            )

        pt_label = "gpt" if scheme == "gpt" else "msdos"
        if log:
            log(f"Creating {pt_label.upper()} partition table on {dev}…")
        r = subprocess.run([parted, "-s", dev, "mklabel", pt_label], capture_output=True, text=True, timeout=20)
        if r.returncode != 0:
            raise RuntimeError(f"parted mklabel failed: {r.stderr.strip()}")

        fs_parted = {
            "FAT": "fat16",
            "FAT32": "fat32",
            "Large FAT32": "fat32",
            "NTFS": "ntfs",
            "ext4": "ext4",
            "ext3": "ext3",
            "ext2": "ext2",
        }.get(filesystem, "fat32")
        align = "cylinder" if (fix_old_bios and pt_label == "msdos") else "optimal"
        tail_mb = 2 if (fix_old_bios and pt_label == "msdos") or (uefi_ntfs_helper and filesystem.upper() == "NTFS") else 0

        has_persistence = (
            persistent_size_mb > 0
            and device.size > (persistent_size_mb + 256 + tail_mb) * 1024 * 1024
        )
        if has_persistence:
            p1_end = f"-{persistent_size_mb + tail_mb}MiB"
            p2_end = f"-{tail_mb}MiB" if tail_mb else "100%"
            subprocess.run([parted, "-s", "-a", align, dev, "mkpart", "primary", fs_parted, "1MiB", p1_end], capture_output=True, timeout=20)
            subprocess.run([parted, "-s", "-a", align, dev, "mkpart", "primary", "ext4", p1_end, p2_end], capture_output=True, timeout=20)
        else:
            p1_end = f"-{tail_mb}MiB" if tail_mb else "100%"
            subprocess.run([parted, "-s", "-a", align, dev, "mkpart", "primary", fs_parted, "1MiB", p1_end], capture_output=True, timeout=20)

        if tail_mb:
            subprocess.run([parted, "-s", "-a", "optimal", dev, "mkpart", "primary", "fat16", f"-{tail_mb}MiB", "100%"], capture_output=True, timeout=20)

        flag = "esp" if pt_label == "gpt" else "boot"
        subprocess.run([parted, "-s", dev, "set", "1", flag, "on"], capture_output=True, timeout=15)
        if shutil.which("partprobe"):
            subprocess.run(["partprobe", dev], capture_output=True, timeout=15)
        time.sleep(1.0)

        part1 = f"{dev}{sep}1"
        part2 = f"{dev}{sep}2"
        cmd = linux_mkfs_command(part1, filesystem, label, cluster_size, quick_format)
        if not cmd:
            raise RuntimeError(f"Formatter tool for {filesystem} is not installed.")
        fmt = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        if fmt.returncode != 0:
            raise RuntimeError(f"Format failed: {fmt.stderr.strip() or fmt.stdout.strip()}")

        if has_persistence and os.path.exists(part2) and shutil.which("mkfs.ext4"):
            p_lbl = (persistence_label or "writable")[:16]
            subprocess.run(["mkfs.ext4", "-F", "-L", p_lbl, part2], capture_output=True, timeout=120)
            if p_lbl == "persistence":
                tmp_p = Path(tempfile.mkdtemp(prefix="smartboot_pers_"))
                try:
                    if subprocess.run(["mount", part2, str(tmp_p)], capture_output=True, timeout=15).returncode == 0:
                        (tmp_p / "persistence.conf").write_text("/ union\n", encoding="utf-8")
                        subprocess.run(["umount", str(tmp_p)], capture_output=True, timeout=15)
                finally:
                    shutil.rmtree(tmp_p, ignore_errors=True)
        elif tail_mb > 0 and not has_persistence and os.path.exists(part2):
            uefi_img = load_bytes_resource("uefi", "uefi-ntfs.img")
            if uefi_ntfs_helper and uefi_img and len(uefi_img) >= 512:
                try:
                    with open(part2, "wb") as p2_out:
                        p2_out.write(uefi_img)
                        p2_out.flush()
                        os.fsync(p2_out.fileno())
                    if log:
                        log(f"Wrote UEFI:NTFS helper image ({len(uefi_img)} bytes) to {part2}.")
                except OSError as exc:
                    if log:
                        log(f"Could not write UEFI:NTFS image to {part2}: {exc}")
            else:
                vfat = shutil.which("mkfs.vfat") or shutil.which("mkfs.fat")
                if vfat:
                    subprocess.run([vfat, "-F", "16", "-n", "UEFI_NTFS", part2], capture_output=True, timeout=30)

        mount_dir = Path(tempfile.mkdtemp(prefix="smartboot_mnt_"))
        mnt = subprocess.run(["mount", part1, str(mount_dir)], capture_output=True, text=True, timeout=20)
        if mnt.returncode != 0:
            raise RuntimeError(f"Formatted {part1}, but mount failed: {mnt.stderr.strip()}")
        return mount_dir

    def _format_windows(
        self,
        device: UsbDevice,
        scheme: str,
        filesystem: str,
        label: str,
        cluster_size: Optional[int],
        quick_format: bool,
        persistent_size_mb: int = 0,
        persistence_label: str = "writable",
        fix_old_bios: bool = False,
        uefi_ntfs_helper: bool = False,
        log: Optional[Callable[[str], None]] = None,
    ) -> Path:
        m = re.search(r"PHYSICALDRIVE(\d+)", device.device_id, re.IGNORECASE)
        if not m:
            raise ValueError(f"Cannot extract disk number from {device.device_id}")
        disk_num = int(m.group(1))
        script, need_helper = windows_diskpart_script(
            disk_num=disk_num,
            device_size=device.size,
            scheme=scheme,
            filesystem=filesystem,
            label=label,
            cluster_size=cluster_size,
            quick_format=quick_format,
            persistent_size_mb=persistent_size_mb,
            persistence_label=persistence_label,
            fix_old_bios=fix_old_bios,
            uefi_ntfs_helper=uefi_ntfs_helper,
        )
        if log:
            log(f"Running diskpart on Disk {disk_num} ({filesystem})…")
        res = subprocess.run(
            ["diskpart"],
            input=script,
            capture_output=True,
            text=True,
            timeout=300,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if res.returncode != 0:
            raise RuntimeError(f"diskpart failed: {res.stderr.strip() or res.stdout.strip()}")

        ps = f"(Get-Partition -DiskNumber {disk_num} -PartitionNumber 1 | Select-Object -First 1).DriveLetter"
        dl = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True, timeout=15)
        letter = dl.stdout.strip()
        if not letter:
            raise RuntimeError("diskpart formatted the drive but no drive letter was assigned.")

        if need_helper and uefi_ntfs_helper:
            helper_ps = f"(Get-Partition -DiskNumber {disk_num} | Select-Object -Last 1).DriveLetter"
            hdl = subprocess.run(["powershell", "-NoProfile", "-Command", helper_ps], capture_output=True, text=True, timeout=15)
            h_letter = hdl.stdout.strip()
            if h_letter and h_letter != letter:
                _populate_uefi_helper_dir(Path(f"{h_letter}:\\"), log)
        return Path(f"{letter}:\\")

    def _format_darwin(
        self,
        device: UsbDevice,
        scheme: str,
        filesystem: str,
        label: str,
        persistent_size_mb: int = 0,
        persistence_label: str = "writable",
        fix_old_bios: bool = False,
        uefi_ntfs_helper: bool = False,
        log: Optional[Callable[[str], None]] = None,
    ) -> Path:
        cmd, has_helper = darwin_diskutil_command(
            device_id=device.device_id,
            device_size=device.size,
            scheme=scheme,
            filesystem=filesystem,
            label=label,
            persistent_size_mb=persistent_size_mb,
            persistence_label=persistence_label,
            fix_old_bios=fix_old_bios,
            uefi_ntfs_helper=uefi_ntfs_helper,
        )
        if log:
            log(f"Formatting {device.device_id} via diskutil…")
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
        if res.returncode != 0:
            raise RuntimeError(f"diskutil failed: {res.stderr.strip()}")
        if has_helper and uefi_ntfs_helper and Path("/Volumes/UEFI_NTFS").is_dir():
            _populate_uefi_helper_dir(Path("/Volumes/UEFI_NTFS"), log)
        return Path(f"/Volumes/{label}")


def _populate_uefi_helper_dir(helper_root: Path, log: Optional[Callable[[str], None]] = None) -> None:
    """Populate a mounted FAT16/FAT12 UEFI:NTFS helper volume from SmartBoot resources."""
    efi_boot = helper_root / "EFI" / "BOOT"
    efi_boot.mkdir(parents=True, exist_ok=True)
    # Extract PE32+ EFI stubs and startup.nsh from res/uefi/build_uefi_ntfs / startup.nsh
    try:
        from res.uefi.build_uefi_ntfs import _build_pe_efi_binary  # type: ignore[import-not-found]

        (efi_boot / "BOOTX64.EFI").write_bytes(_build_pe_efi_binary("x64"))
        (efi_boot / "BOOTAA64.EFI").write_bytes(_build_pe_efi_binary("aa64"))
    except Exception:
        pass
    nsh = load_bytes_resource("uefi", "startup.nsh", b"@echo -off\r\necho SmartBoot UEFI:NTFS ready.\r\n")
    (helper_root / "startup.nsh").write_bytes(nsh)
    if log:
        log(f"Populated UEFI:NTFS helper files at {helper_root}.")


def windows_diskpart_script(
    disk_num: int,
    device_size: int,
    scheme: str,
    filesystem: str,
    label: str,
    cluster_size: Optional[int] = None,
    quick_format: bool = True,
    persistent_size_mb: int = 0,
    persistence_label: str = "writable",
    fix_old_bios: bool = False,
    uefi_ntfs_helper: bool = False,
) -> tuple[str, bool]:
    """Generate a Windows diskpart script supporting persistence and UEFI:NTFS / old-BIOS helper partitions."""
    fs_arg = {
        "FAT": "fat",
        "FAT32": "fat32",
        "Large FAT32": "fat32",
        "NTFS": "ntfs",
        "exFAT": "exfat",
        "UDF": "udf",
        "ReFS": "refs",
    }.get(filesystem, "fat32")
    quick_kw = " quick" if quick_format else ""
    unit_kw = f" unit={cluster_size}" if cluster_size else ""
    convert_cmd = "convert gpt" if scheme == "gpt" else "convert mbr"
    active_cmd = "active\n" if scheme != "gpt" else ""

    tail_mb = 2 if (fix_old_bios and scheme != "gpt") or (uefi_ntfs_helper and filesystem.upper() == "NTFS") else 0
    has_persistence = persistent_size_mb > 0 and device_size > (persistent_size_mb + 256 + tail_mb) * 1024 * 1024
    total_mb = max(0, device_size // (1024 * 1024))
    has_sized_p1 = total_mb > 256 and (has_persistence or tail_mb > 0)

    lines = [
        f"select disk {disk_num}",
        "attributes disk clear readonly",
        "clean",
        convert_cmd,
    ]
    if has_sized_p1:
        p1_mb = max(256, total_mb - (persistent_size_mb if has_persistence else 0) - tail_mb - 4)
        lines.append(f"create partition primary size={p1_mb}")
    else:
        lines.append("create partition primary")

    lines.extend(
        [
            "select partition 1",
            *([active_cmd.strip()] if active_cmd else []),
            f'format fs={fs_arg} label="{label}"{unit_kw}{quick_kw}',
            "assign",
        ]
    )

    if has_persistence:
        p_lbl = sanitize_volume_label(persistence_label or "writable", "exFAT")
        lines.extend(
            [
                f"create partition primary size={persistent_size_mb}",
                f'format fs=exfat label="{p_lbl}"{quick_kw}',
                "assign",
            ]
        )

    if tail_mb > 0:
        lines.extend(
            [
                f"create partition primary size={tail_mb}",
                f'format fs=fat label="UEFI_NTFS"{quick_kw}',
                "assign",
            ]
        )

    lines.append("exit")
    return "\n".join(lines) + "\n", tail_mb > 0


def darwin_diskutil_command(
    device_id: str,
    device_size: int,
    scheme: str,
    filesystem: str,
    label: str,
    persistent_size_mb: int = 0,
    persistence_label: str = "writable",
    fix_old_bios: bool = False,
    uefi_ntfs_helper: bool = False,
) -> tuple[list[str], bool]:
    """Build macOS diskutil argv supporting single and multi-partition layouts."""
    fs_arg = {"FAT32": "MS-DOS FAT32", "Large FAT32": "MS-DOS FAT32", "exFAT": "ExFAT"}.get(filesystem, "MS-DOS FAT32")
    scheme_arg = "GPTFormat" if scheme == "gpt" else "MBRFormat"
    tail_mb = 2 if (fix_old_bios and scheme != "gpt") or (uefi_ntfs_helper and filesystem.upper() == "NTFS") else 0
    has_persistence = persistent_size_mb > 0 and device_size > (persistent_size_mb + 256 + tail_mb) * 1024 * 1024
    total_mb = max(0, device_size // (1024 * 1024))

    if (has_persistence or tail_mb > 0) and total_mb > 256:
        p1_mb = max(256, total_mb - (persistent_size_mb if has_persistence else 0) - tail_mb - 4)
        cmd = ["diskutil", "partitionDisk", device_id, scheme_arg, fs_arg, label, f"{p1_mb}M"]
        if has_persistence:
            p_lbl = sanitize_volume_label(persistence_label or "writable", "exFAT")
            cmd.extend(["ExFAT", p_lbl, f"{persistent_size_mb}M"])
        if tail_mb > 0:
            cmd.extend(["MS-DOS FAT16", "UEFI_NTFS", f"{tail_mb}M"])
        return cmd, tail_mb > 0

    return ["diskutil", "eraseDisk", fs_arg, label, scheme_arg, device_id], False
