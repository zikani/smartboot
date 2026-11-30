"""
Disk Formatter — Cross-platform partitioning, filesystem formatting, bad-block scan,
and Rufus-compatible extended label/autorun creation.
"""

from __future__ import annotations

import os
import platform
import re
import shutil
import struct
import subprocess
import tempfile
import time
from typing import Callable, List, Optional, Tuple

from core.models import (
    BadBlockReport,
    FileSystemType,
    FormatOptions,
    PartitionScheme,
    TargetSystem,
    USBDevice,
)
from utils.logger import default_logger as logger


_SAFE_LINUX_DEV_RE = re.compile(r"^/dev/(sd[a-z]+|nvme\d+n\d+|mmcblk\d+|vd[a-z]+)$")


def sanitize_volume_label(label: str, filesystem: FileSystemType) -> str:
    """Sanitize volume label according to target filesystem length and character limits."""
    cleaned = re.sub(r'[\\/:*?"<>|]+', "_", (label or "SMARTBOOT").strip())
    if not cleaned:
        cleaned = "SMARTBOOT"
    if filesystem in (FileSystemType.FAT32, FileSystemType.LARGE_FAT32):
        return cleaned.upper()[:11]
    if filesystem == FileSystemType.EXFAT:
        return cleaned[:15]
    if filesystem in (FileSystemType.EXT2, FileSystemType.EXT3, FileSystemType.EXT4):
        return cleaned[:16]
    return cleaned[:32]


class DiskFormatter:
    """Manages disk partitioning, formatting, bad-block checks, and extended labels."""

    def __init__(self, system_override: Optional[str] = None) -> None:
        self.system = system_override or platform.system()

    def get_supported_filesystems(self) -> List[FileSystemType]:
        if self.system == "Windows":
            return [
                FileSystemType.FAT32,
                FileSystemType.LARGE_FAT32,
                FileSystemType.NTFS,
                FileSystemType.EXFAT,
                FileSystemType.UDF,
            ]
        if self.system == "Linux":
            return [
                FileSystemType.FAT32,
                FileSystemType.LARGE_FAT32,
                FileSystemType.NTFS,
                FileSystemType.EXFAT,
                FileSystemType.UDF,
                FileSystemType.EXT4,
                FileSystemType.EXT3,
                FileSystemType.EXT2,
            ]
        if self.system == "Darwin":
            return [
                FileSystemType.FAT32,
                FileSystemType.EXFAT,
                FileSystemType.APFS,
                FileSystemType.HFS_PLUS,
            ]
        return [FileSystemType.FAT32]

    # ------------------------------------------------------------------
    # Bad-block scan
    # ------------------------------------------------------------------

    def check_bad_blocks(
        self,
        device_path: str,
        passes: int = 1,
        progress_cb: Optional[Callable[[int, str], None]] = None,
        cancel_flag: Optional[Callable[[], bool]] = None,
    ) -> BadBlockReport:
        """
        Perform non-destructive aligned read verification across the block device or file.
        """
        passes = max(1, min(4, int(passes)))
        if not device_path or not os.path.exists(device_path):
            return BadBlockReport(
                device_path=device_path,
                passes_completed=0,
                bytes_scanned=0,
                bad_sectors=0,
                elapsed_seconds=0.0,
                passed=False,
                message=f"Device path does not exist: {device_path}",
            )

        t0 = time.monotonic()
        bad_sectors = 0
        bytes_scanned = 0
        passes_completed = 0
        chunk_size = 512 * 1024  # 512 KiB

        try:
            # Determine device size via seek-to-end (works for block devs and files)
            with open(device_path, "rb") as f:
                f.seek(0, os.SEEK_END)
                total_size = f.tell()

                for p in range(passes):
                    if cancel_flag and cancel_flag():
                        raise InterruptedError("Bad-block check cancelled.")
                    f.seek(0)
                    offset = 0
                    while True:
                        if cancel_flag and cancel_flag():
                            raise InterruptedError("Bad-block check cancelled.")
                        try:
                            buf = f.read(chunk_size)
                        except OSError as read_err:
                            logger.warning(
                                f"BadBlock: read error at offset {offset}: {read_err}"
                            )
                            bad_sectors += max(1, chunk_size // 512)
                            offset += chunk_size
                            if total_size and offset >= total_size:
                                break
                            f.seek(offset)
                            continue

                        if not buf:
                            break
                        offset += len(buf)
                        bytes_scanned += len(buf)
                        if progress_cb and total_size > 0:
                            overall = int(
                                ((p + offset / total_size) / passes) * 100
                            )
                            progress_cb(
                                min(99, overall),
                                f"Bad-block check pass {p + 1}/{passes} ({overall}%)",
                            )
                    passes_completed += 1
        except InterruptedError as exc:
            return BadBlockReport(
                device_path=device_path,
                passes_completed=passes_completed,
                bytes_scanned=bytes_scanned,
                bad_sectors=bad_sectors,
                elapsed_seconds=time.monotonic() - t0,
                passed=False,
                message=str(exc),
            )
        except OSError as exc:
            return BadBlockReport(
                device_path=device_path,
                passes_completed=passes_completed,
                bytes_scanned=bytes_scanned,
                bad_sectors=bad_sectors,
                elapsed_seconds=time.monotonic() - t0,
                passed=False,
                message=f"Cannot open device for bad-block scan: {exc}",
            )

        elapsed = time.monotonic() - t0
        if progress_cb:
            progress_cb(100, f"Bad-block scan complete ({bad_sectors} bad sectors)")
        return BadBlockReport(
            device_path=device_path,
            passes_completed=passes_completed,
            bytes_scanned=bytes_scanned,
            bad_sectors=bad_sectors,
            elapsed_seconds=elapsed,
            passed=(bad_sectors == 0),
            message="No bad blocks detected." if bad_sectors == 0 else f"Found {bad_sectors} bad sectors.",
        )

    # ------------------------------------------------------------------
    # Partitioning & formatting
    # ------------------------------------------------------------------

    def format_disk(
        self,
        device: USBDevice,
        options: FormatOptions,
        persistent_size_mb: int = 0,
        progress_cb: Optional[Callable[[int, str], None]] = None,
        cancel_flag: Optional[Callable[[], bool]] = None,
    ) -> Tuple[bool, str, str]:
        """
        Partition and format the target device.

        Returns ``(success, mount_path_or_drive, error_message)``.
        """
        if device.write_protected:
            return False, "", "Target device is write-protected."

        label = sanitize_volume_label(options.volume_label, options.filesystem)
        if progress_cb:
            progress_cb(5, f"Preparing {device.device_path} ({options.partition_scheme.value})…")

        if options.bad_block_check:
            report = self.check_bad_blocks(
                device.device_path,
                passes=options.bad_block_passes,
                progress_cb=lambda pct, msg: progress_cb(5 + int(pct * 0.35), msg) if progress_cb else None,
                cancel_flag=cancel_flag,
            )
            if not report.passed:
                return False, "", report.message

        if cancel_flag and cancel_flag():
            return False, "", "Operation cancelled."

        if self.system == "Linux":
            ok, mount_path, err = self._format_linux(
                device, options, label, persistent_size_mb, progress_cb
            )
        elif self.system == "Windows":
            ok, mount_path, err = self._format_windows(
                device, options, label, progress_cb
            )
        elif self.system == "Darwin":
            ok, mount_path, err = self._format_macos(
                device, options, label, progress_cb
            )
        else:
            return False, "", f"Unsupported OS: {self.system}"

        if ok and mount_path and options.extended_label_icon:
            self.write_extended_label_files(mount_path, label)

        if ok and progress_cb:
            progress_cb(100, f"Formatted {device.device_path} as {options.filesystem.value}")
        return ok, mount_path, err

    # ------------------------------------------------------------------
    # Linux formatting
    # ------------------------------------------------------------------

    def _format_linux(
        self,
        device: USBDevice,
        options: FormatOptions,
        label: str,
        persistent_size_mb: int,
        progress_cb: Optional[Callable[[int, str], None]],
    ) -> Tuple[bool, str, str]:
        dev_path = device.device_path
        if not _SAFE_LINUX_DEV_RE.match(dev_path):
            return False, "", f"Refusing unsafe or non-block device path: {dev_path}"
        if not os.path.exists(dev_path):
            return False, "", f"Device node not found: {dev_path}"

        # Unmount any mounted partitions first
        for part in device.partitions:
            mp = part.get("mountpoint")
            pp = part.get("path")
            if mp:
                subprocess.run(["umount", "-f", mp], capture_output=True, timeout=15)
            elif pp:
                subprocess.run(["umount", "-f", pp], capture_output=True, timeout=15)
        subprocess.run(["umount", "-f", dev_path], capture_output=True, timeout=15)

        if progress_cb:
            progress_cb(45, f"Writing {options.partition_scheme.value} partition table…")

        # Wipe old signatures if wipefs exists
        if shutil.which("wipefs"):
            subprocess.run(["wipefs", "-a", dev_path], capture_output=True, timeout=20)

        if not options.quick_format:
            if progress_cb:
                progress_cb(50, "Zeroing first 16 MiB of device…")
            subprocess.run(
                ["dd", "if=/dev/zero", f"of={dev_path}", "bs=1M", "count=16", "conv=fsync"],
                capture_output=True,
                timeout=60,
            )

        pt_label = "gpt" if options.partition_scheme == PartitionScheme.GPT else "msdos"
        parted = shutil.which("parted")
        if not parted:
            return False, "", "Required tool 'parted' is not installed on this Linux system."

        r = subprocess.run(
            [parted, "-s", dev_path, "mklabel", pt_label],
            capture_output=True,
            text=True,
            timeout=20,
        )
        if r.returncode != 0:
            return False, "", f"parted mklabel failed: {r.stderr.strip()}"

        fs_parted = {
            FileSystemType.FAT32: "fat32",
            FileSystemType.LARGE_FAT32: "fat32",
            FileSystemType.NTFS: "ntfs",
            FileSystemType.EXFAT: "ntfs",
            FileSystemType.UDF: "ntfs",
            FileSystemType.EXT4: "ext4",
            FileSystemType.EXT3: "ext3",
            FileSystemType.EXT2: "ext2",
        }.get(options.filesystem, "fat32")

        if persistent_size_mb > 0 and device.size_bytes > (persistent_size_mb + 256) * 1024 * 1024:
            p1_end = f"-{persistent_size_mb}MiB"
            mk1 = subprocess.run(
                [parted, "-s", "-a", "optimal", dev_path, "mkpart", "primary", fs_parted, "1MiB", p1_end],
                capture_output=True,
                text=True,
                timeout=20,
            )
            mk2 = subprocess.run(
                [parted, "-s", "-a", "optimal", dev_path, "mkpart", "primary", "ext4", p1_end, "100%"],
                capture_output=True,
                text=True,
                timeout=20,
            )
            if mk1.returncode != 0 or mk2.returncode != 0:
                return False, "", f"Failed creating persistent partitions: {mk1.stderr} {mk2.stderr}"
        else:
            mk1 = subprocess.run(
                [parted, "-s", "-a", "optimal", dev_path, "mkpart", "primary", fs_parted, "1MiB", "100%"],
                capture_output=True,
                text=True,
                timeout=20,
            )
            if mk1.returncode != 0:
                return False, "", f"parted mkpart failed: {mk1.stderr.strip()}"

        # Set boot / ESP flag
        flag = "esp" if options.partition_scheme == PartitionScheme.GPT else "boot"
        subprocess.run([parted, "-s", dev_path, "set", "1", flag, "on"], capture_output=True, timeout=15)
        if shutil.which("partprobe"):
            subprocess.run(["partprobe", dev_path], capture_output=True, timeout=15)
        time.sleep(1.0)

        part1 = f"{dev_path}p1" if dev_path[-1].isdigit() else f"{dev_path}1"
        part2 = f"{dev_path}p2" if dev_path[-1].isdigit() else f"{dev_path}2"
        if not os.path.exists(part1):
            return False, "", f"Partition node did not appear: {part1}"

        if progress_cb:
            progress_cb(75, f"Formatting {part1} as {options.filesystem.value}…")

        cmd = self._linux_mkfs_cmd(part1, options.filesystem, label, options.cluster_size, options.quick_format)
        if not cmd:
            return False, "", f"Filesystem formatter tool for {options.filesystem.value} not installed."

        fmt_proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        if fmt_proc.returncode != 0:
            return False, "", f"Format failed: {fmt_proc.stderr.strip() or fmt_proc.stdout.strip()}"

        if persistent_size_mb > 0 and os.path.exists(part2) and shutil.which("mkfs.ext4"):
            subprocess.run(
                ["mkfs.ext4", "-F", "-L", "casper-rw", part2],
                capture_output=True,
                timeout=120,
            )

        mount_dir = tempfile.mkdtemp(prefix="smartboot_mnt_")
        mnt = subprocess.run(["mount", part1, mount_dir], capture_output=True, text=True, timeout=20)
        if mnt.returncode != 0:
            return False, "", f"Formatted {part1}, but mount failed: {mnt.stderr.strip()}"

        return True, mount_dir, ""

    def _linux_mkfs_cmd(
        self,
        part: str,
        fs: FileSystemType,
        label: str,
        cluster_size: Optional[int],
        quick: bool,
    ) -> Optional[List[str]]:
        if fs in (FileSystemType.FAT32, FileSystemType.LARGE_FAT32):
            tool = shutil.which("mkfs.vfat") or shutil.which("mkfs.fat")
            if not tool:
                return None
            cmd = [tool, "-F", "32", "-n", label]
            if cluster_size and cluster_size >= 512:
                sectors_per_cluster = max(1, min(128, cluster_size // 512))
                cmd.extend(["-s", str(sectors_per_cluster)])
            cmd.append(part)
            return cmd

        if fs == FileSystemType.NTFS:
            tool = shutil.which("mkfs.ntfs")
            if not tool:
                return None
            cmd = [tool, "-L", label]
            if quick:
                cmd.append("-f")
            if cluster_size:
                cmd.extend(["-c", str(cluster_size)])
            cmd.append(part)
            return cmd

        if fs == FileSystemType.EXFAT:
            tool = shutil.which("mkfs.exfat")
            if not tool:
                return None
            return [tool, "-n", label, part]

        if fs == FileSystemType.UDF:
            tool = shutil.which("mkudffs")
            if not tool:
                return None
            return [tool, "--label", label, part]

        if fs in (FileSystemType.EXT4, FileSystemType.EXT3, FileSystemType.EXT2):
            tool = shutil.which(f"mkfs.{fs.value}")
            if not tool:
                return None
            return [tool, "-F", "-L", label, part]

        return None

    # ------------------------------------------------------------------
    # Windows formatting
    # ------------------------------------------------------------------

    def _format_windows(
        self,
        device: USBDevice,
        options: FormatOptions,
        label: str,
        progress_cb: Optional[Callable[[int, str], None]],
    ) -> Tuple[bool, str, str]:
        if device.number < 0:
            return False, "", "Invalid Windows disk number."

        fs_map = {
            FileSystemType.FAT32: "fat32",
            FileSystemType.LARGE_FAT32: "fat32",
            FileSystemType.NTFS: "ntfs",
            FileSystemType.EXFAT: "exfat",
            FileSystemType.UDF: "udf",
        }
        fs_arg = fs_map.get(options.filesystem, "fat32")
        quick_kw = " quick" if options.quick_format else ""
        unit_kw = f" unit={options.cluster_size}" if options.cluster_size else ""
        convert_cmd = "convert gpt" if options.partition_scheme == PartitionScheme.GPT else "convert mbr"
        active_cmd = "active\n" if options.partition_scheme == PartitionScheme.MBR else ""

        script = (
            f"select disk {device.number}\n"
            "clean\n"
            f"{convert_cmd}\n"
            "create partition primary\n"
            "select partition 1\n"
            f"{active_cmd}"
            f'format fs={fs_arg} label="{label}"{unit_kw}{quick_kw}\n'
            "assign\n"
            "exit\n"
        )

        if progress_cb:
            progress_cb(60, f"Running diskpart on Disk {device.number}…")

        with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False, encoding="utf-8") as tf:
            tf.write(script)
            script_path = tf.name

        try:
            proc = subprocess.run(
                ["diskpart", "/s", script_path],
                capture_output=True,
                text=True,
                timeout=300,
            )
            if proc.returncode != 0:
                return False, "", f"diskpart failed: {proc.stderr.strip() or proc.stdout.strip()}"

            # Query assigned drive letter
            ps = (
                f"(Get-Partition -DiskNumber {device.number} | "
                "Where-Object { $_.DriveLetter } | Select-Object -First 1).DriveLetter"
            )
            dl_proc = subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps],
                capture_output=True,
                text=True,
                timeout=15,
            )
            letter = dl_proc.stdout.strip()
            mount_path = f"{letter}:\\" if letter else device.mount_point
            return True, mount_path, ""
        finally:
            try:
                os.remove(script_path)
            except OSError:
                pass

    # ------------------------------------------------------------------
    # macOS formatting
    # ------------------------------------------------------------------

    def _format_macos(
        self,
        device: USBDevice,
        options: FormatOptions,
        label: str,
        progress_cb: Optional[Callable[[int, str], None]],
    ) -> Tuple[bool, str, str]:
        fs_map = {
            FileSystemType.FAT32: "MS-DOS FAT32",
            FileSystemType.EXFAT: "ExFAT",
            FileSystemType.APFS: "APFS",
            FileSystemType.HFS_PLUS: "JHFS+",
        }
        fs_arg = fs_map.get(options.filesystem, "MS-DOS FAT32")
        scheme_arg = "GPTFormat" if options.partition_scheme == PartitionScheme.GPT else "MBRFormat"

        if progress_cb:
            progress_cb(60, f"Formatting {device.device_path} via diskutil…")

        proc = subprocess.run(
            ["diskutil", "eraseDisk", fs_arg, label, scheme_arg, device.device_path],
            capture_output=True,
            text=True,
            timeout=180,
        )
        if proc.returncode != 0:
            return False, "", f"diskutil failed: {proc.stderr.strip()}"
        return True, f"/Volumes/{label}", ""

    # ------------------------------------------------------------------
    # Extended label & icon (Rufus autorun.inf + SmartBoot.ico)
    # ------------------------------------------------------------------

    @staticmethod
    def write_extended_label_files(mount_dir: str, label: str) -> None:
        """Create Rufus-style autorun.inf and SmartBoot.ico on the target volume root."""
        if not mount_dir or not os.path.isdir(mount_dir):
            return
        try:
            autorun_path = os.path.join(mount_dir, "autorun.inf")
            with open(autorun_path, "w", encoding="utf-8") as f:
                f.write("[Autorun]\r\n")
                f.write(f"Label={label}\r\n")
                f.write("Icon=SmartBoot.ico\r\n")

            ico_path = os.path.join(mount_dir, "SmartBoot.ico")
            with open(ico_path, "wb") as f:
                f.write(_build_minimal_ico())
        except OSError as exc:
            logger.debug(f"Could not write extended label files: {exc}")


def _build_minimal_ico() -> bytes:
    """Build a valid 16x16 32-bit RGBA Windows .ico icon for the USB drive."""
    w, h = 16, 16
    # ICONDIR (6 bytes) + ICONDIRENTRY (16 bytes)
    header = struct.pack("<HHH", 0, 1, 1)
    bmp_header = struct.pack("<IIIHHIIIIII", 40, w, h * 2, 1, 32, 0, w * h * 4, 0, 0, 0, 0)
    pixels = bytearray()
    for y in range(h):
        for x in range(w):
            # Simple blue rounded badge (#1565C0 -> BGRA)
            in_badge = 2 <= x <= 13 and 2 <= y <= 13
            if in_badge:
                pixels.extend(b"\xC0\x65\x15\xFF")
            else:
                pixels.extend(b"\x00\x00\x00\x00")
    and_mask = b"\x00" * (h * 4)
    image_data = bmp_header + bytes(pixels) + and_mask
    entry = struct.pack("<BBBBHHII", w, h, 0, 0, 1, 32, len(image_data), 22)
    return header + entry + image_data
