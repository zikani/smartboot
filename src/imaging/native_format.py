"""In-process pure-Python FAT32 & ext2 formatters plus native Windows VDS/Storage API helper.

Matches Rufus's `format_fat32.c`, `format_ext.c`, and Windows VDS disk/volume management
without requiring external `mkfs.vfat`, `mkfs.ext2`, or brittle `diskpart` text parsing.
"""

from __future__ import annotations

import json
import os
import re
import struct
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

FAT32_MIN_SECTORS = 65525 + 64
FAT32_RESERVED_SECTORS = 32


@dataclass(frozen=True)
class FormatSummary:
    filesystem: str
    target: str
    total_bytes: int
    cluster_or_block_size: int
    volume_label: str
    volume_id: str
    method: str


def _pick_fat32_sectors_per_cluster(total_sectors: int, explicit_cluster_size: Optional[int]) -> int:
    if explicit_cluster_size and explicit_cluster_size >= 512:
        spc = max(1, min(128, explicit_cluster_size // 512))
        if spc & (spc - 1) == 0:
            return spc
    # Microsoft FAT32 cluster table (512 B sectors)
    size_mb = total_sectors // 2048
    if size_mb <= 260:
        return 1
    if size_mb <= 8192:
        return 8
    if size_mb <= 16384:
        return 16
    if size_mb <= 32768:
        return 32
    return 64


def _clean_fat_label(label: str) -> bytes:
    cleaned = re.sub(r'[\\/:*?"<>|]+', "_", (label or "NO NAME").strip().upper())[:11]
    if not cleaned:
        cleaned = "NO NAME"
    return cleaned.encode("ascii", errors="replace").ljust(11, b" ")


def format_fat32_in_process(
    target: Path,
    *,
    size_bytes: Optional[int] = None,
    label: str = "SMARTBOOT",
    cluster_size: Optional[int] = None,
    volume_serial: Optional[int] = None,
) -> FormatSummary:
    """Write a standards-compliant FAT32 filesystem (BPB, FSInfo, backups, FAT1/2, root dir) in-process."""
    target = Path(target)
    bps = 512
    if size_bytes is None:
        size_bytes = target.stat().st_size
    total_sectors = int(size_bytes) // bps
    if total_sectors < FAT32_MIN_SECTORS:
        raise ValueError(
            f"Target too small for FAT32 ({size_bytes} bytes; minimum ~33 MiB / {FAT32_MIN_SECTORS} sectors)."
        )

    spc = _pick_fat32_sectors_per_cluster(total_sectors, cluster_size)
    num_fats = 2
    reserved = FAT32_RESERVED_SECTORS

    # Standard Microsoft FAT32 size formula
    tmp_val1 = total_sectors - reserved
    tmp_val2 = (256 * spc) + num_fats
    tmp_val2 //= 2
    fat_sz = (tmp_val1 + (tmp_val2 - 1)) // tmp_val2

    data_sectors = total_sectors - (reserved + num_fats * fat_sz)
    total_clusters = data_sectors // spc
    if total_clusters < 65525:
        raise ValueError(
            f"Cluster count {total_clusters} is below FAT32 minimum (65525); reduce cluster size or enlarge target."
        )

    serial = int(volume_serial if volume_serial is not None else (uuid.uuid4().int & 0xFFFFFFFF))
    lbl_bytes = _clean_fat_label(label)

    # Sector 0: Boot Sector + BPB + EBR
    bs = bytearray(bps)
    bs[0:3] = b"\xEB\x58\x90"
    bs[3:11] = b"MSWIN4.1"
    struct.pack_into("<H", bs, 11, bps)                 # BPB_BytsPerSec
    struct.pack_into("<B", bs, 13, spc)                 # BPB_SecPerClus
    struct.pack_into("<H", bs, 14, reserved)            # BPB_RsvdSecCnt
    struct.pack_into("<B", bs, 16, num_fats)            # BPB_NumFATs
    struct.pack_into("<H", bs, 17, 0)                   # BPB_RootEntCnt (0 for FAT32)
    struct.pack_into("<H", bs, 19, 0)                   # BPB_TotSec16 (0 for FAT32)
    struct.pack_into("<B", bs, 21, 0xF8)                # BPB_Media (Fixed/USB disk)
    struct.pack_into("<H", bs, 22, 0)                   # BPB_FATSz16 (0 for FAT32)
    struct.pack_into("<H", bs, 24, 63)                  # BPB_SecPerTrk
    struct.pack_into("<H", bs, 26, 255)                 # BPB_NumHeads
    struct.pack_into("<I", bs, 28, 0)                   # BPB_HiddSec
    struct.pack_into("<I", bs, 32, total_sectors)       # BPB_TotSec32
    struct.pack_into("<I", bs, 36, fat_sz)              # BPB_FATSz32
    struct.pack_into("<H", bs, 40, 0)                   # BPB_ExtFlags
    struct.pack_into("<H", bs, 42, 0)                   # BPB_FSVer
    struct.pack_into("<I", bs, 44, 2)                   # BPB_RootClus
    struct.pack_into("<H", bs, 48, 1)                   # BPB_FSInfo
    struct.pack_into("<H", bs, 50, 6)                   # BPB_BkBootSec
    struct.pack_into("<B", bs, 64, 0x80)                # BS_DrvNum
    struct.pack_into("<B", bs, 66, 0x29)                # BS_BootSig
    struct.pack_into("<I", bs, 67, serial)              # BS_VolID
    bs[71:82] = lbl_bytes                               # BS_VolLab
    bs[82:90] = b"FAT32   "                             # BS_FilSysType
    bs[510:512] = b"\x55\xAA"

    # Sector 1: FSInfo
    fsi = bytearray(bps)
    struct.pack_into("<I", fsi, 0, 0x41615252)          # FSI_LeadSig
    struct.pack_into("<I", fsi, 484, 0x61417272)        # FSI_StrucSig
    struct.pack_into("<I", fsi, 488, max(0, total_clusters - 1))  # FSI_Free_Count
    struct.pack_into("<I", fsi, 492, 3)                 # FSI_Nxt_Free
    struct.pack_into("<I", fsi, 508, 0xAA550000)        # FSI_TrailSig

    # FAT start entries (cluster 0, cluster 1, root cluster 2 = EOC)
    fat_head = struct.pack("<III", 0x0FFFFFF8, 0x0FFFFFFF, 0x0FFFFFFF)
    zero_buf = b"\x00" * (1024 * 1024)

    # Root directory volume label entry (attribute 0x08)
    root_cluster = bytearray(spc * bps)
    root_cluster[0:11] = lbl_bytes
    root_cluster[11] = 0x08

    mode = "r+b" if target.exists() else "w+b"
    with target.open(mode) as fh:
        # Ensure backing file is sized if creating new image
        if mode == "w+b":
            fh.truncate(total_sectors * bps)
        # Reserved region zeroed first (sectors 0..31)
        fh.seek(0)
        fh.write(b"\x00" * (reserved * bps))
        # Primary boot sector + FSInfo
        fh.seek(0)
        fh.write(bs)
        fh.write(fsi)
        # Backup boot sector + FSInfo (sectors 6 & 7)
        fh.seek(6 * bps)
        fh.write(bs)
        fh.write(fsi)

        # Initialize FAT1 & FAT2
        for fat_idx in range(num_fats):
            fat_start = (reserved + fat_idx * fat_sz) * bps
            fat_bytes = fat_sz * bps
            fh.seek(fat_start)
            remaining = fat_bytes
            while remaining > 0:
                chunk = min(len(zero_buf), remaining)
                fh.write(zero_buf[:chunk])
                remaining -= chunk
            fh.seek(fat_start)
            fh.write(fat_head)

        # Root directory (cluster 2)
        data_start = (reserved + num_fats * fat_sz) * bps
        fh.seek(data_start)
        fh.write(root_cluster)
        fh.flush()
        os.fsync(fh.fileno())

    ok, msg = verify_fat32_boot_sector(target)
    if not ok:
        raise RuntimeError(f"In-process FAT32 verification failed: {msg}")

    return FormatSummary(
        filesystem="FAT32",
        target=str(target),
        total_bytes=total_sectors * bps,
        cluster_or_block_size=spc * bps,
        volume_label=lbl_bytes.decode("ascii").strip(),
        volume_id=f"{serial:08X}",
        method="in_process_fat32",
    )


def verify_fat32_boot_sector(target: Path) -> tuple[bool, str]:
    """Validate FAT32 boot sector signature, BPB, FSInfo, and backup boot sector."""
    try:
        with Path(target).open("rb") as fh:
            bs = fh.read(512)
            fsi = fh.read(512)
            fh.seek(6 * 512)
            bk = fh.read(512)
    except OSError as exc:
        return False, str(exc)
    if len(bs) < 512 or bs[510:512] != b"\x55\xAA":
        return False, "Missing 0x55AA boot signature."
    if bs[82:90] != b"FAT32   ":
        return False, "BS_FilSysType is not 'FAT32   '."
    if len(fsi) < 512 or struct.unpack_from("<I", fsi, 0)[0] != 0x41615252:
        return False, "Invalid FSInfo lead signature."
    if bk != bs:
        return False, "Backup boot sector (sector 6) does not match sector 0."
    return True, "Valid FAT32 boot sector, FSInfo, and backup sector."


def format_ext2_in_process(
    target: Path,
    *,
    size_bytes: Optional[int] = None,
    label: str = "SMARTBOOT",
    block_size: int = 4096,
) -> FormatSummary:
    """Write a minimal genuine ext2 (rev 1) filesystem in-process without external `mkfs.ext2`."""
    target = Path(target)
    if block_size not in (1024, 2048, 4096):
        block_size = 4096
    if size_bytes is None:
        size_bytes = target.stat().st_size
    total_blocks = int(size_bytes) // block_size
    if total_blocks < 128:
        raise ValueError(f"Target too small for ext2 ({size_bytes} bytes; minimum {128 * block_size} bytes).")

    inodes_count = max(128, min(total_blocks // 4, 8192))
    inode_size = 128
    inode_table_blocks = (inodes_count * inode_size + block_size - 1) // block_size
    first_data_block = 1 if block_size == 1024 else 0

    sb_block = 1 if block_size == 1024 else 0
    bgdt_block = sb_block + 1
    block_bitmap_block = bgdt_block + 1
    inode_bitmap_block = block_bitmap_block + 1
    inode_table_block = inode_bitmap_block + 1
    first_free_data_block = inode_table_block + inode_table_blocks
    root_dir_block = first_free_data_block
    lost_found_block = first_free_data_block + 1
    used_blocks = lost_found_block + 1 - first_data_block
    if used_blocks >= total_blocks:
        raise ValueError("Target too small for ext2 metadata layout.")

    free_blocks = total_blocks - first_data_block - used_blocks
    used_inodes = 11  # reserved 1..10 + lost+found (11)
    free_inodes = inodes_count - used_inodes
    now = int(time.time())
    fs_uuid = uuid.uuid4()
    vol_name = label.encode("utf-8", errors="ignore")[:16]

    # Superblock (1024 bytes at byte offset 1024)
    sb = bytearray(1024)
    struct.pack_into("<I", sb, 0, inodes_count)            # s_inodes_count
    struct.pack_into("<I", sb, 4, total_blocks)            # s_blocks_count
    struct.pack_into("<I", sb, 8, max(0, total_blocks // 20))  # s_r_blocks_count
    struct.pack_into("<I", sb, 12, free_blocks)            # s_free_blocks_count
    struct.pack_into("<I", sb, 16, free_inodes)            # s_free_inodes_count
    struct.pack_into("<I", sb, 20, first_data_block)       # s_first_data_block
    log_bs = {1024: 0, 2048: 1, 4096: 2}[block_size]
    struct.pack_into("<I", sb, 24, log_bs)                 # s_log_block_size
    struct.pack_into("<I", sb, 28, log_bs)                 # s_log_frag_size
    struct.pack_into("<I", sb, 32, total_blocks)           # s_blocks_per_group (single group)
    struct.pack_into("<I", sb, 36, total_blocks)           # s_frags_per_group
    struct.pack_into("<I", sb, 40, inodes_count)           # s_inodes_per_group
    struct.pack_into("<I", sb, 44, now)                    # s_mtime
    struct.pack_into("<I", sb, 48, now)                    # s_wtime
    struct.pack_into("<H", sb, 52, 0)                      # s_mnt_count
    struct.pack_into("<H", sb, 54, 0xFFFF)                 # s_max_mnt_count
    struct.pack_into("<H", sb, 56, 0xEF53)                 # s_magic
    struct.pack_into("<H", sb, 58, 1)                      # s_state = EXT2_VALID_FS
    struct.pack_into("<H", sb, 60, 1)                      # s_errors = continue
    struct.pack_into("<I", sb, 76, 1)                      # s_rev_level = EXT2_DYNAMIC_REV
    struct.pack_into("<I", sb, 84, 11)                     # s_first_ino
    struct.pack_into("<H", sb, 88, inode_size)             # s_inode_size
    struct.pack_into("<I", sb, 96, 0x0002)                 # s_feature_incompat = FILETYPE
    sb[104:120] = fs_uuid.bytes                            # s_uuid
    sb[120 : 120 + len(vol_name)] = vol_name               # s_volume_name

    # Block Group Descriptor (32 bytes)
    bgd = bytearray(32)
    struct.pack_into(
        "<IIIHHH",
        bgd,
        0,
        block_bitmap_block,
        inode_bitmap_block,
        inode_table_block,
        min(0xFFFF, free_blocks),
        min(0xFFFF, free_inodes),
        2,  # root + lost+found directories
    )

    # Block bitmap
    bmap = bytearray(block_size)
    for b in range(used_blocks):
        bmap[b >> 3] |= 1 << (b & 7)

    # Inode bitmap (bits 0..10 set -> inodes 1..11)
    imap = bytearray(block_size)
    for i in range(used_inodes):
        imap[i >> 3] |= 1 << (i & 7)

    # Inode table
    itable = bytearray(inode_table_blocks * block_size)

    def _write_inode(ino: int, mode: int, links: int, size: int, data_blk: int) -> None:
        off = (ino - 1) * inode_size
        struct.pack_into("<HHII", itable, off, mode, 0, size, now)
        struct.pack_into("<II", itable, off + 12, now, now)
        struct.pack_into("<HH", itable, off + 24, 0, links)
        struct.pack_into("<I", itable, off + 28, block_size // 512)
        struct.pack_into("<I", itable, off + 40, data_blk)

    _write_inode(2, 0x41ED, 3, block_size, root_dir_block)          # / (0755 dir)
    _write_inode(11, 0x41C0, 2, block_size, lost_found_block)       # /lost+found (0700 dir)

    def _dirent(ino: int, name: bytes, ftype: int, rec_len: int) -> bytes:
        hdr = struct.pack("<IHBB", ino, rec_len, len(name), ftype)
        return (hdr + name).ljust(rec_len, b"\x00")

    root_dir = bytearray()
    root_dir += _dirent(2, b".", 2, 12)
    root_dir += _dirent(2, b"..", 2, 12)
    root_dir += _dirent(11, b"lost+found", 2, block_size - 24)

    lf_dir = bytearray()
    lf_dir += _dirent(11, b".", 2, 12)
    lf_dir += _dirent(2, b"..", 2, block_size - 12)

    file_mode = "r+b" if target.exists() else "w+b"
    with target.open(file_mode) as fh:
        if file_mode == "w+b":
            fh.truncate(total_blocks * block_size)
        fh.seek(0)
        fh.write(b"\x00" * (min(2, total_blocks) * block_size))
        fh.seek(1024)
        fh.write(sb)
        fh.seek(bgdt_block * block_size)
        fh.write(bgd)
        fh.seek(block_bitmap_block * block_size)
        fh.write(bmap)
        fh.seek(inode_bitmap_block * block_size)
        fh.write(imap)
        fh.seek(inode_table_block * block_size)
        fh.write(itable)
        fh.seek(root_dir_block * block_size)
        fh.write(root_dir)
        fh.seek(lost_found_block * block_size)
        fh.write(lf_dir)
        fh.flush()
        os.fsync(fh.fileno())

    ok, msg = verify_ext2_superblock(target)
    if not ok:
        raise RuntimeError(f"In-process ext2 verification failed: {msg}")

    return FormatSummary(
        filesystem="ext2",
        target=str(target),
        total_bytes=total_blocks * block_size,
        cluster_or_block_size=block_size,
        volume_label=vol_name.decode("utf-8", errors="ignore"),
        volume_id=str(fs_uuid),
        method="in_process_ext2",
    )


def verify_ext2_superblock(target: Path) -> tuple[bool, str]:
    """Validate ext2 magic number (`0xEF53`), revision, and block size."""
    try:
        with Path(target).open("rb") as fh:
            fh.seek(1024)
            sb = fh.read(1024)
    except OSError as exc:
        return False, str(exc)
    if len(sb) < 1024:
        return False, "Superblock truncated."
    magic = struct.unpack_from("<H", sb, 56)[0]
    if magic != 0xEF53:
        return False, f"Invalid ext2 magic: 0x{magic:04x} (expected 0xef53)."
    log_bs = struct.unpack_from("<I", sb, 24)[0]
    if log_bs not in (0, 1, 2):
        return False, f"Unsupported ext2 block size shift: {log_bs}"
    return True, f"Valid ext2 superblock (block_size={1024 << log_bs})."


# ----------------------------------------------------------------------
# Native Windows VDS / Storage API formatting helper (structured JSON)
# ----------------------------------------------------------------------


def build_vds_storage_script(
    disk_num: int,
    scheme: str,
    filesystem: str,
    label: str,
    *,
    cluster_size: Optional[int] = None,
    quick_format: bool = True,
) -> str:
    """Build a structured PowerShell Storage/VDS script that avoids localized diskpart text scraping."""
    part_style = "GPT" if scheme.lower() == "gpt" else "MBR"
    fs_map = {
        "FAT": "FAT",
        "FAT32": "FAT32",
        "LARGE FAT32": "FAT32",
        "NTFS": "NTFS",
        "EXFAT": "exFAT",
        "REFS": "ReFS",
    }
    win_fs = fs_map.get(filesystem.upper(), "FAT32")
    safe_label = (label or "SMARTBOOT").replace("'", "''")
    alloc_arg = f" -AllocationUnitSize {int(cluster_size)}" if cluster_size else ""
    full_flag = " -Full" if not quick_format else ""
    active_stmt = "$part | Set-Partition -IsActive $true;" if part_style == "MBR" else ""

    return (
        "$ErrorActionPreference = 'Stop'; "
        f"$disk = Get-Disk -Number {int(disk_num)}; "
        "if ($disk.IsSystem -or $disk.IsBoot) { throw 'Refused to format OS/boot disk via Storage/VDS API.' }; "
        f"Clear-Disk -Number {int(disk_num)} -RemoveData -RemoveOEM -Confirm:$false; "
        f"Initialize-Disk -Number {int(disk_num)} -PartitionStyle {part_style} -ErrorAction SilentlyContinue; "
        f"$part = New-Partition -DiskNumber {int(disk_num)} -UseMaximumSize -AssignDriveLetter; "
        f"{active_stmt} "
        f"$vol = Format-Volume -Partition $part -FileSystem {win_fs} -NewFileSystemLabel '{safe_label}'{alloc_arg}{full_flag} -Confirm:$false; "
        "@{ DriveLetter = $part.DriveLetter; FileSystem = $vol.FileSystem; Label = $vol.FileSystemLabel; Size = $vol.Size } | ConvertTo-Json -Compress"
    )


def format_windows_native_vds(
    disk_num: int,
    scheme: str,
    filesystem: str,
    label: str,
    *,
    cluster_size: Optional[int] = None,
    quick_format: bool = True,
    timeout: int = 300,
) -> Path:
    """Format a validated Windows disk via native Storage/VDS API returning its drive root Path."""
    if sys.platform != "win32":
        raise RuntimeError("Windows VDS/Storage formatting is only available on Windows hosts.")
    script = build_vds_storage_script(
        disk_num,
        scheme,
        filesystem,
        label,
        cluster_size=cluster_size,
        quick_format=quick_format,
    )
    proc = subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True,
        text=True,
        timeout=timeout,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if proc.returncode != 0:
        raise RuntimeError(f"Windows VDS/Storage format failed: {(proc.stderr or proc.stdout).strip()}")
    data = json.loads((proc.stdout or "{}").strip())
    letter = str(data.get("DriveLetter") or "").strip().rstrip(":")
    if not letter:
        raise RuntimeError("Windows VDS/Storage format succeeded but returned no drive letter.")
    return Path(f"{letter}:\\")
