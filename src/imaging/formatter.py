"""Cross-platform partitioning, formatting, persistence partitions, UEFI:NTFS helper, and autorun icon generation."""

from __future__ import annotations

import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from imaging.safety import (
    CanonicalDiskIdentity,
    assert_safe_target_device,
    get_mounted_sources_for_disk,
)
from resources import load_bytes_resource
from usb.devices import UsbDevice


class FormatCommandError(RuntimeError):
    """Structured failure from a checked partitioning/formatting command."""

    def __init__(
        self,
        stage: str,
        argv: list[str],
        returncode: int | None,
        stderr: str,
        *,
        partial_destructive: bool = False,
        message: str | None = None,
    ) -> None:
        self.stage = stage
        self.argv = list(argv)
        self.returncode = returncode
        self.stderr = stderr
        self.partial_destructive = partial_destructive
        summary = message or (
            f"[{stage}] command {argv!r} failed (exit={returncode}): {stderr.strip() or 'no error output'}"
        )
        if partial_destructive:
            summary = (
                f"{summary} [PARTIAL DESTRUCTIVE FAILURE: disk metadata on target may have been modified "
                "and formatting did NOT complete]"
            )
        super().__init__(summary)


@dataclass(frozen=True)
class PartitionRecord:
    number: int
    start_bytes: int
    end_bytes: int
    size_bytes: int
    fs_type: str


def _parse_parted_machine_table(output: str) -> tuple[str, list[PartitionRecord]]:
    """Parse `parted -s -m <dev> unit B print` output into (table_type, partitions)."""
    lines = [ln.strip() for ln in output.splitlines() if ln.strip() and ln.strip() != "BYT;"]
    table_type = ""
    records: list[PartitionRecord] = []
    for ln in lines:
        fields = ln.rstrip(";").split(":")
        if not fields:
            continue
        if fields[0].startswith("/dev/") and len(fields) >= 6:
            table_type = fields[5].strip().lower()
            continue
        if fields[0].isdigit() and len(fields) >= 5:
            def _b(val: str) -> int:
                cleaned = val.strip().rstrip("B")
                return int(cleaned)

            records.append(
                PartitionRecord(
                    number=int(fields[0]),
                    start_bytes=_b(fields[1]),
                    end_bytes=_b(fields[2]),
                    size_bytes=_b(fields[3]),
                    fs_type=fields[4].strip().lower(),
                )
            )
    return table_type, records


def _run_checked_command(
    stage: str,
    argv: list[str],
    *,
    timeout: int = 30,
    partial_destructive: bool = False,
    input_text: str | None = None,
    creationflags: int = 0,
) -> subprocess.CompletedProcess[str]:
    """Execute a subprocess command without shell, failing explicitly on missing tool, timeout, or non-zero exit."""
    exe = argv[0]
    if not os.path.isabs(exe) and shutil.which(exe) is None:
        raise FormatCommandError(
            stage,
            argv,
            None,
            f"Required executable not found: {exe}",
            partial_destructive=partial_destructive,
        )
    try:
        proc = subprocess.run(
            argv,
            input=input_text,
            capture_output=True,
            text=True,
            timeout=timeout,
            creationflags=creationflags,
        )
    except FileNotFoundError as exc:
        raise FormatCommandError(
            stage,
            argv,
            None,
            f"Executable not found: {exc}",
            partial_destructive=partial_destructive,
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise FormatCommandError(
            stage,
            argv,
            None,
            f"Command timed out after {timeout}s",
            partial_destructive=partial_destructive,
        ) from exc
    except OSError as exc:
        raise FormatCommandError(
            stage,
            argv,
            None,
            str(exc),
            partial_destructive=partial_destructive,
        ) from exc

    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise FormatCommandError(
            stage,
            argv,
            proc.returncode,
            detail,
            partial_destructive=partial_destructive,
        )
    return proc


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


def check_filesystem_support(
    filesystem: str,
    platform_override: Optional[str] = None,
) -> tuple[bool, str]:
    """Return (supported, reason) for formatting `filesystem` on the target host OS."""
    plat = platform_override or sys.platform
    fs = (filesystem or "").strip().upper()

    if plat == "win32":
        if fs in ("FAT", "FAT32", "LARGE FAT32", "NTFS", "EXFAT", "UDF", "REFS"):
            return True, ""
        if fs in ("EXT2", "EXT3", "EXT4"):
            return False, f"Unavailable on Windows: native {filesystem} formatting is not supported."
        return False, f"Unsupported filesystem on Windows: {filesystem}"

    if plat.startswith("linux"):
        if fs in ("FAT", "FAT32", "LARGE FAT32"):
            if shutil.which("mkfs.vfat") or shutil.which("mkfs.fat"):
                return True, ""
            return False, "Unavailable on Linux: install 'dosfstools' (mkfs.vfat) to format FAT/FAT32."
        if fs == "NTFS":
            if shutil.which("mkfs.ntfs"):
                return True, ""
            return False, "Unavailable on Linux: install 'ntfs-3g' (mkfs.ntfs) to format NTFS."
        if fs == "EXFAT":
            if shutil.which("mkfs.exfat"):
                return True, ""
            return False, "Unavailable on Linux: install 'exfatprogs' (mkfs.exfat) to format exFAT."
        if fs == "UDF":
            if shutil.which("mkudffs"):
                return True, ""
            return False, "Unavailable on Linux: install 'udftools' (mkudffs) to format UDF."
        if fs in ("EXT2", "EXT3", "EXT4"):
            tool = f"mkfs.{fs.lower()}"
            if shutil.which(tool):
                return True, ""
            return False, f"Unavailable on Linux: install 'e2fsprogs' ({tool}) to format {filesystem}."
        if fs == "REFS":
            return False, "Unavailable on Linux: ReFS formatting is only supported on Windows."
        return False, f"Unsupported filesystem on Linux: {filesystem}"

    if plat == "darwin":
        if fs in ("FAT", "FAT32", "LARGE FAT32", "EXFAT"):
            return True, ""
        return False, f"Unavailable on macOS: native {filesystem} formatting is not supported."

    return False, f"Unsupported platform '{plat}' for filesystem {filesystem}."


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
        expected_identity: CanonicalDiskIdentity | None = None,
    ) -> Path:
        """Partition and format target USB device, returning mounted volume path."""
        if uefi_ntfs_helper and not has_verified_uefi_ntfs_payload():
            raise RuntimeError(
                "UEFI:NTFS helper is incomplete/unsupported: no verified upstream NTFS EFI driver "
                "and chainloader image is bundled. Use FAT32 (large install.wim files are split automatically) "
                "or provide a verified res/uefi/upstream/uefi-ntfs.img with provenance.json."
            )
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
                expected_identity=expected_identity,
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
                expected_identity=expected_identity,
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
                expected_identity=expected_identity,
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
        *,
        expected_identity: CanonicalDiskIdentity | None = None,
    ) -> Path:
        # SB-01: Canonical OS/boot/EFI system-disk guard BEFORE any unmount or destructive step
        canonical = assert_safe_target_device(
            device,
            expected_identity=expected_identity,
            platform_override="linux",
        )
        dev = canonical.canonical_disk
        if not os.path.exists(dev):
            raise FileNotFoundError(f"Device node not found: {dev}")

        parted = shutil.which("parted")
        if not parted:
            raise RuntimeError("Linux formatting requires 'parted' to be installed.")

        sep = "p" if dev[-1].isdigit() else ""
        part1 = f"{dev}{sep}1"
        part2 = f"{dev}{sep}2"

        # Preflight-check formatter executable availability BEFORE wiping anything destructive
        fs_upper = filesystem.upper()
        mkfs_cmd = linux_mkfs_command(part1, filesystem, label, cluster_size, quick_format)
        use_in_process_fs: Optional[str] = None
        if not mkfs_cmd:
            if fs_upper in ("FAT32", "LARGE FAT32"):
                use_in_process_fs = "fat32"
                if log:
                    log(f"External mkfs.vfat not found; will format {part1} via built-in in-process FAT32 formatter.")
            elif fs_upper == "EXT2":
                use_in_process_fs = "ext2"
                if log:
                    log(f"External mkfs.ext2 not found; will format {part1} via built-in in-process ext2 formatter.")
            else:
                raise RuntimeError(f"Formatter tool for {filesystem} is not installed.")

        pt_label = "gpt" if scheme == "gpt" else "msdos"
        tail_mb = 2 if (fix_old_bios and pt_label == "msdos") or (uefi_ntfs_helper and filesystem.upper() == "NTFS") else 0
        has_persistence = (
            persistent_size_mb > 0
            and device.size > (persistent_size_mb + 256 + tail_mb) * 1024 * 1024
        )
        if has_persistence and not shutil.which("mkfs.ext4"):
            raise RuntimeError("Linux persistence partitioning requires 'mkfs.ext4' to be installed.")

        # Unmount busy partitions strictly checking every umount exit status
        for mounted_src in get_mounted_sources_for_disk(dev):
            _run_checked_command("unmount", ["umount", "-f", mounted_src], timeout=15)
        remaining_mounts = get_mounted_sources_for_disk(dev)
        if remaining_mounts:
            raise FormatCommandError(
                "unmount",
                ["umount", dev],
                1,
                f"Target remains mounted/busy: {', '.join(remaining_mounts)}",
            )

        # Destructive preparation & partitioning with checked runner (SB-03)
        wipefs_bin = shutil.which("wipefs")
        if wipefs_bin:
            _run_checked_command(
                "wipefs",
                [wipefs_bin, "-a", dev],
                timeout=20,
                partial_destructive=True,
            )

        if not quick_format:
            _run_checked_command(
                "dd_zero",
                ["dd", "if=/dev/zero", f"of={dev}", "bs=1M", "count=16", "conv=fsync"],
                timeout=60,
                partial_destructive=True,
            )

        # Revalidate canonical identity right before destructive partition table creation
        assert_safe_target_device(device, expected_identity=canonical, platform_override="linux")

        if log:
            log(f"Creating {pt_label.upper()} partition table on {dev}…")
        _run_checked_command(
            "mklabel",
            [parted, "-s", dev, "mklabel", pt_label],
            timeout=20,
            partial_destructive=True,
        )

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

        expected_part_nums: list[int] = [1]
        if has_persistence:
            p1_end = f"-{persistent_size_mb + tail_mb}MiB"
            p2_end = f"-{tail_mb}MiB" if tail_mb else "100%"
            _run_checked_command(
                "mkpart_primary",
                [parted, "-s", "-a", align, dev, "mkpart", "primary", fs_parted, "1MiB", p1_end],
                timeout=20,
                partial_destructive=True,
            )
            _run_checked_command(
                "mkpart_persistence",
                [parted, "-s", "-a", align, dev, "mkpart", "primary", "ext4", p1_end, p2_end],
                timeout=20,
                partial_destructive=True,
            )
            expected_part_nums.append(2)
        else:
            p1_end = f"-{tail_mb}MiB" if tail_mb else "100%"
            _run_checked_command(
                "mkpart_primary",
                [parted, "-s", "-a", align, dev, "mkpart", "primary", fs_parted, "1MiB", p1_end],
                timeout=20,
                partial_destructive=True,
            )

        if tail_mb:
            _run_checked_command(
                "mkpart_tail",
                [parted, "-s", "-a", "optimal", dev, "mkpart", "primary", "fat16", f"-{tail_mb}MiB", "100%"],
                timeout=20,
                partial_destructive=True,
            )
            expected_part_nums.append(3 if has_persistence else 2)

        flag = "esp" if pt_label == "gpt" else "boot"
        _run_checked_command(
            "set_flag",
            [parted, "-s", dev, "set", "1", flag, "on"],
            timeout=15,
            partial_destructive=True,
        )

        partprobe_bin = shutil.which("partprobe")
        if partprobe_bin:
            _run_checked_command(
                "partprobe",
                [partprobe_bin, dev],
                timeout=15,
                partial_destructive=True,
            )

        # Verify actual on-disk partition table layout BEFORE invoking any mkfs
        verified_parts = self._verify_linux_partition_table(
            dev=dev,
            parted=parted,
            expected_pt_label=pt_label,
            expected_part_nums=expected_part_nums,
        )

        if mkfs_cmd is not None:
            _run_checked_command(
                "mkfs_primary",
                mkfs_cmd,
                timeout=120,
                partial_destructive=True,
            )
        elif use_in_process_fs == "fat32":
            from imaging.native_format import format_fat32_in_process

            part_size = verified_parts[0].size_bytes
            summary = format_fat32_in_process(
                Path(part1),
                size_bytes=part_size,
                label=label,
                cluster_size=cluster_size,
            )
            if log:
                log(
                    f"In-process FAT32 formatted {part1} ({summary.total_bytes} bytes, "
                    f"cluster={summary.cluster_or_block_size}B, id={summary.volume_id})."
                )
        elif use_in_process_fs == "ext2":
            from imaging.native_format import format_ext2_in_process

            part_size = verified_parts[0].size_bytes
            summary = format_ext2_in_process(
                Path(part1),
                size_bytes=part_size,
                label=label,
            )
            if log:
                log(
                    f"In-process ext2 formatted {part1} ({summary.total_bytes} bytes, "
                    f"block={summary.cluster_or_block_size}B, uuid={summary.volume_id})."
                )

        if has_persistence:
            p_lbl = sanitize_volume_label(persistence_label or "writable", "ext4")
            _run_checked_command(
                "mkfs_persistence",
                ["mkfs.ext4", "-F", "-L", p_lbl, part2],
                timeout=120,
                partial_destructive=True,
            )
            if p_lbl == "persistence":
                tmp_p = Path(tempfile.mkdtemp(prefix="smartboot_pers_"))
                try:
                    _run_checked_command(
                        "mount_persistence",
                        ["mount", part2, str(tmp_p)],
                        timeout=15,
                        partial_destructive=True,
                    )
                    (tmp_p / "persistence.conf").write_text("/ union\n", encoding="utf-8")
                    _run_checked_command(
                        "umount_persistence",
                        ["umount", str(tmp_p)],
                        timeout=15,
                        partial_destructive=True,
                    )
                finally:
                    shutil.rmtree(tmp_p, ignore_errors=True)
        elif tail_mb > 0 and not has_persistence:
            tail_part = f"{dev}{sep}{expected_part_nums[-1]}"
            uefi_img = _load_verified_uefi_ntfs_image()
            if uefi_ntfs_helper:
                if not uefi_img:
                    raise FormatCommandError(
                        "write_uefi_ntfs",
                        [tail_part],
                        None,
                        "Verified upstream UEFI:NTFS driver/chainloader image is not available.",
                        partial_destructive=True,
                    )
                try:
                    with open(tail_part, "wb") as p2_out:
                        view = memoryview(uefi_img)
                        written = 0
                        while written < len(view):
                            n = p2_out.write(view[written:])
                            if n <= 0:
                                raise OSError("Short write writing UEFI:NTFS helper partition")
                            written += n
                        p2_out.flush()
                        os.fsync(p2_out.fileno())
                    if log:
                        log(f"Wrote verified UEFI:NTFS helper image ({len(uefi_img)} bytes) to {tail_part}.")
                except OSError as exc:
                    raise FormatCommandError(
                        "write_uefi_ntfs",
                        [tail_part],
                        None,
                        str(exc),
                        partial_destructive=True,
                    ) from exc
            else:
                vfat = shutil.which("mkfs.vfat") or shutil.which("mkfs.fat")
                if vfat:
                    _run_checked_command(
                        "mkfs_tail",
                        [vfat, "-F", "16", "-n", "UEFI_NTFS", tail_part],
                        timeout=30,
                        partial_destructive=True,
                    )

        mount_dir = Path(tempfile.mkdtemp(prefix="smartboot_mnt_"))
        try:
            _run_checked_command(
                "mount_target",
                ["mount", part1, str(mount_dir)],
                timeout=20,
                partial_destructive=True,
            )
        except Exception:
            shutil.rmtree(mount_dir, ignore_errors=True)
            raise
        return mount_dir

    @staticmethod
    def _verify_linux_partition_table(
        *,
        dev: str,
        parted: str,
        expected_pt_label: str,
        expected_part_nums: list[int],
    ) -> list[PartitionRecord]:
        """Re-read partition map with `parted -m` and verify table label, numbers, offsets, and sizes."""
        probe = _run_checked_command(
            "verify_partition_table",
            [parted, "-s", "-m", dev, "unit", "B", "print"],
            timeout=15,
            partial_destructive=True,
        )
        table_type, records = _parse_parted_machine_table(probe.stdout)
        if table_type != expected_pt_label:
            raise FormatCommandError(
                "verify_partition_table",
                [parted, "-s", "-m", dev, "unit", "B", "print"],
                0,
                f"Expected {expected_pt_label} partition table, found '{table_type or 'unknown'}'",
                partial_destructive=True,
            )
        by_num = {rec.number: rec for rec in records}
        missing = [n for n in expected_part_nums if n not in by_num]
        if missing:
            raise FormatCommandError(
                "verify_partition_table",
                [parted, "-s", "-m", dev, "unit", "B", "print"],
                0,
                f"Expected partition(s) {missing} missing on {dev}; present: {sorted(by_num.keys())}",
                partial_destructive=True,
            )
        prev_end = -1
        for num in expected_part_nums:
            rec = by_num[num]
            if rec.start_bytes < 0 or rec.size_bytes <= 0 or rec.end_bytes <= rec.start_bytes:
                raise FormatCommandError(
                    "verify_partition_table",
                    [parted, "-s", "-m", dev, "unit", "B", "print"],
                    0,
                    f"Invalid geometry on partition {num}: start={rec.start_bytes}, size={rec.size_bytes}",
                    partial_destructive=True,
                )
            if rec.start_bytes <= prev_end:
                raise FormatCommandError(
                    "verify_partition_table",
                    [parted, "-s", "-m", dev, "unit", "B", "print"],
                    0,
                    f"Overlapping/out-of-order partition {num} at {rec.start_bytes} (prev end {prev_end})",
                    partial_destructive=True,
                )
            prev_end = rec.end_bytes
        return [by_num[n] for n in expected_part_nums]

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
        *,
        expected_identity: CanonicalDiskIdentity | None = None,
    ) -> Path:
        canonical = assert_safe_target_device(
            device,
            expected_identity=expected_identity,
            platform_override="win32",
        )
        disk_num = canonical.disk_number
        if disk_num is None:
            raise ValueError(f"Cannot extract disk number from {device.device_id}")
        if (
            persistent_size_mb == 0
            and not fix_old_bios
            and not uefi_ntfs_helper
            and filesystem.upper() in ("FAT", "FAT32", "NTFS", "EXFAT", "REFS")
            and (filesystem.upper() != "FAT32" or device.size <= 32 * 1024**3)
        ):
            try:
                from imaging.native_format import format_windows_native_vds

                if log:
                    log(f"Formatting Disk {disk_num} ({filesystem}) via native Windows Storage/VDS API…")
                return format_windows_native_vds(
                    disk_num=disk_num,
                    scheme=scheme,
                    filesystem=filesystem,
                    label=label,
                    cluster_size=cluster_size,
                    quick_format=quick_format,
                )
            except Exception as exc:
                if log:
                    log(f"Native Storage/VDS format unavailable ({exc}); falling back to diskpart…")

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
        res = _run_checked_command(
            "diskpart",
            ["diskpart"],
            input_text=script,
            timeout=300,
            partial_destructive=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if "DiskPart has encountered an error" in (res.stdout or ""):
            raise FormatCommandError(
                "diskpart",
                ["diskpart"],
                res.returncode,
                res.stdout.strip(),
                partial_destructive=True,
            )

        ps = f"(Get-Partition -DiskNumber {disk_num} -PartitionNumber 1 | Select-Object -First 1).DriveLetter"
        dl = _run_checked_command(
            "query_drive_letter",
            ["powershell", "-NoProfile", "-Command", ps],
            timeout=15,
            partial_destructive=True,
        )
        letter = dl.stdout.strip()
        if not letter:
            raise FormatCommandError(
                "query_drive_letter",
                ["powershell", ps],
                0,
                "diskpart formatted the drive but no drive letter was assigned.",
                partial_destructive=True,
            )

        if need_helper and uefi_ntfs_helper:
            helper_ps = f"(Get-Partition -DiskNumber {disk_num} | Select-Object -Last 1).DriveLetter"
            hdl = _run_checked_command(
                "query_helper_letter",
                ["powershell", "-NoProfile", "-Command", helper_ps],
                timeout=15,
                partial_destructive=True,
            )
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
        *,
        expected_identity: CanonicalDiskIdentity | None = None,
    ) -> Path:
        canonical = assert_safe_target_device(
            device,
            expected_identity=expected_identity,
            platform_override="darwin",
        )
        cmd, has_helper = darwin_diskutil_command(
            device_id=canonical.canonical_disk,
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
            log(f"Formatting {canonical.canonical_disk} via diskutil…")
        _run_checked_command("diskutil", cmd, timeout=180, partial_destructive=True)
        if has_helper and uefi_ntfs_helper and Path("/Volumes/UEFI_NTFS").is_dir():
            _populate_uefi_helper_dir(Path("/Volumes/UEFI_NTFS"), log)
        return Path(f"/Volumes/{label}")


def _load_verified_uefi_ntfs_image(app_root: Optional[Path] = None) -> bytes:
    """Load verified upstream UEFI:NTFS image only if present with provenance.json and non-stub size."""
    import hashlib
    import json

    base = app_root or Path(__file__).resolve().parent.parent.parent
    img_path = base / "res" / "uefi" / "upstream" / "uefi-ntfs.img"
    prov_path = base / "res" / "uefi" / "upstream" / "provenance.json"
    if not img_path.is_file() or not prov_path.is_file():
        return b""
    try:
        raw = img_path.read_bytes()
        manifest = json.loads(prov_path.read_text(encoding="utf-8"))
        entry = (manifest.get("files") or {}).get("uefi-ntfs.img") or {}
        expected = str(entry.get("sha256") or "").strip().lower()
    except (OSError, json.JSONDecodeError):
        return b""
    if len(raw) < 256 * 1024 or b"SmartBoot UEFI:NTFS" in raw or len(expected) != 64:
        return b""
    if hashlib.sha256(raw).hexdigest().lower() != expected:
        return b""
    return raw


def has_verified_uefi_ntfs_payload(app_root: Optional[Path] = None) -> bool:
    return bool(_load_verified_uefi_ntfs_image(app_root))


def _populate_uefi_helper_dir(helper_root: Path, log: Optional[Callable[[str], None]] = None) -> None:
    """Verify upstream UEFI:NTFS helper directory rather than writing stub PE binaries."""
    efi_boot = helper_root / "EFI" / "BOOT"
    if not (efi_boot / "BOOTX64.EFI").is_file() and not (efi_boot / "BOOTAA64.EFI").is_file():
        raise RuntimeError(
            f"UEFI:NTFS helper partition at {helper_root} is missing genuine upstream EFI binaries."
        )
    if log:
        log(f"Verified UEFI:NTFS helper files at {helper_root}.")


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
