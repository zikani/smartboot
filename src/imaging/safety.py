"""Canonical system-disk identity resolution and target safety guards (SB-01)."""

from __future__ import annotations

import ctypes
import json
import os
import plistlib
import posixpath
import re
import shutil
import stat
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Optional

from usb.devices import UsbDevice


def makedev(major: int, minor: int) -> int:
    """Portable Linux device number builder (works on Windows where os.makedev is absent)."""
    if hasattr(os, "makedev"):
        return os.makedev(major, minor)
    return ((major & 0xFFF) << 8) | (minor & 0xFF) | ((minor & 0xFFFFF00) << 12) | ((major & ~0xFFF) << 32)


def major_minor(rdev: int) -> tuple[int, int]:
    """Portable device (major, minor) extractor (works on Windows where os.major/os.minor are absent)."""
    if hasattr(os, "major") and hasattr(os, "minor"):
        return (os.major(rdev), os.minor(rdev))
    maj = ((rdev >> 8) & 0xFFF) | ((rdev >> 32) & ~0xFFF)
    min_ = (rdev & 0xFF) | ((rdev >> 12) & 0xFFFFF00)
    return (maj, min_)

_LINUX_WHOLE_DISK_RE = re.compile(r"^/dev/(sd[a-z]+|nvme\d+n\d+|mmcblk\d+|vd[a-z]+|loop\d+)$")
_LINUX_PART_RE = re.compile(
    r"^/dev/(?:(sd[a-z]+|vd[a-z]+)\d+|(nvme\d+n\d+|mmcblk\d+|loop\d+)p\d+)$"
)
_DARWIN_DEV_RE = re.compile(r"^/dev/(?:r)?(disk\d+)(?:s\d+)?$")
_WIN_DISK_RE = re.compile(r"^(?:\\\\[.?]\\)?PHYSICALDRIVE(\d+)$", re.IGNORECASE)

_CRITICAL_POSIX_MOUNT_POINTS = ("/", "/boot", "/boot/efi", "/efi")
_CRITICAL_DARWIN_MOUNT_POINTS = (
    "/",
    "/System/Volumes/Data",
    "/System/Volumes/Preboot",
    "/System/Volumes/VM",
    "/boot",
    "/Volumes/EFI",
)


class UnsafeTargetError(ValueError):
    """Raised when a target device is a system disk, unresolved, ambiguous, or mutated."""


@dataclass(frozen=True)
class CanonicalDiskIdentity:
    """Canonical whole-disk identity across Linux, macOS, and Windows."""

    platform: str
    canonical_disk: str
    realpath: str
    major_minor: tuple[int, int] | None = None
    disk_number: int | None = None
    disk_size: int | None = None
    is_partition: bool = False
    is_backing_file: bool = False
    source: str = "direct"

    def overlaps(self, other: CanonicalDiskIdentity) -> bool:
        if self.platform != other.platform:
            return False
        if self.canonical_disk and other.canonical_disk:
            if self.platform == "win32":
                if self.canonical_disk.lower() == other.canonical_disk.lower():
                    return True
            elif self.canonical_disk == other.canonical_disk:
                return True
        if self.realpath and other.realpath and self.realpath == other.realpath:
            return True
        if self.major_minor is not None and self.major_minor == other.major_minor:
            return True
        if self.disk_number is not None and self.disk_number == other.disk_number:
            return True
        return False


# ---------------------------------------------------------------------------
# Mockable OS query primitives (never touch real drives during tests)
# ---------------------------------------------------------------------------


def _run_cmd(args: list[str], *, binary: bool = False, timeout: int = 10) -> tuple[int, str | bytes, str]:
    kwargs: dict = {"capture_output": True, "timeout": timeout}
    if sys.platform == "win32":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    if not binary:
        kwargs["text"] = True
        kwargs["encoding"] = "utf-8"
        kwargs["errors"] = "replace"
    try:
        proc = subprocess.run(args, **kwargs)
        out = proc.stdout if proc.stdout is not None else (b"" if binary else "")
        err = proc.stderr if proc.stderr is not None else ""
        if isinstance(err, bytes):
            err = err.decode("utf-8", "replace")
        return proc.returncode, out, err
    except (OSError, subprocess.SubprocessError) as exc:
        return 127, (b"" if binary else ""), str(exc)


def _read_proc_mounts() -> list[tuple[str, str]]:
    """Return [(source, mount_point), ...] from /proc/mounts."""
    mounts_file = Path("/proc/mounts")
    if not mounts_file.is_file():
        return []
    rows: list[tuple[str, str]] = []
    try:
        for line in mounts_file.read_text(encoding="utf-8", errors="replace").splitlines():
            parts = line.split()
            if len(parts) >= 2:
                src = parts[0].replace("\\040", " ")
                mp = parts[1].replace("\\040", " ")
                rows.append((src, mp))
    except OSError:
        return []
    return rows


def _realpath(path: str) -> str:
    if (os.name == "nt" or sys.platform == "win32") and (path == "/dev" or path.startswith("/dev/")):
        return posixpath.normpath(path)
    return os.path.realpath(path)


def _stat_path(path: str) -> os.stat_result | None:
    try:
        return os.stat(path)
    except OSError:
        return None


def _lsblk_parents(dev_path: str) -> list[str]:
    """Return underlying whole-disk /dev/<name> parents using `lsblk -s -J`."""
    if not shutil.which("lsblk"):
        return []
    rc, out, _ = _run_cmd(["lsblk", "-s", "-J", "-o", "NAME,PATH,TYPE", dev_path], timeout=8)
    if rc != 0 or not isinstance(out, str) or not out.strip():
        return []
    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        return []

    found: list[str] = []

    def walk(nodes: list[dict]) -> None:
        for node in nodes:
            children = node.get("children") or []
            if node.get("type") == "disk":
                p = str(node.get("path") or "").strip()
                if not p and node.get("name"):
                    p = f"/dev/{node['name']}"
                if p and p not in found:
                    found.append(p)
            if children:
                walk(children)

    walk(data.get("blockdevices") or [])
    return found


def _sysfs_resolve_linux_parents(dev_name: str, seen: set[str] | None = None) -> list[str]:
    """Walk sysfs slaves/partition topology to physical disk name(s)."""
    if seen is None:
        seen = set()
    if not dev_name or dev_name in seen:
        return []
    seen.add(dev_name)

    blk_dir = Path("/sys/class/block") / dev_name
    if not blk_dir.exists():
        return []

    slaves_dir = blk_dir / "slaves"
    if slaves_dir.is_dir():
        slave_entries = sorted(p.name for p in slaves_dir.iterdir())
        if slave_entries:
            parents: list[str] = []
            for sname in slave_entries:
                for p in _sysfs_resolve_linux_parents(sname, seen):
                    if p not in parents:
                        parents.append(p)
            return parents

    if (blk_dir / "partition").exists():
        try:
            parent_dir = os.path.realpath(str(blk_dir)).rsplit("/", 2)[-2]
            if parent_dir and parent_dir != "block":
                return _sysfs_resolve_linux_parents(parent_dir, seen) or [f"/dev/{parent_dir}"]
        except IndexError:
            pass

    if re.match(r"^(sd[a-z]+|nvme\d+n\d+|mmcblk\d+|vd[a-z]+|loop\d+)$", dev_name):
        return [f"/dev/{dev_name}"]
    return []


def _sysfs_dev_from_rdev(major: int, minor: int) -> str | None:
    link = Path(f"/sys/dev/block/{major}:{minor}")
    if not link.exists():
        return None
    target = os.path.realpath(str(link))
    return Path(target).name


def _sysfs_read_int(path: Path) -> int | None:
    try:
        return int(path.read_text(encoding="ascii").strip())
    except (OSError, ValueError):
        return None


def _is_backing_file(raw_path: str, real: str) -> bool:
    """Allow explicit non-device regular image files used as virtual USB backing files in tests."""
    norm = raw_path.strip().replace("\\", "/")
    real_norm = real.strip().replace("\\", "/")
    if norm.startswith("/dev/") or norm.startswith("//./") or norm.startswith("//?/"):
        return False
    if real_norm.startswith("/dev/") or real_norm.startswith("//./") or real_norm.startswith("//?/"):
        return False
    if _WIN_DISK_RE.match(raw_path.strip()):
        return False
    st = _stat_path(real)
    return st is not None and stat.S_ISREG(st.st_mode)


def _is_linux_backing_file(raw_path: str, real: str) -> bool:
    return _is_backing_file(raw_path, real)


def _strip_linux_partition(path: str) -> tuple[str | None, bool]:
    if _LINUX_WHOLE_DISK_RE.match(path):
        return path, False
    m = _LINUX_PART_RE.match(path)
    if m:
        whole = m.group(1) or m.group(2)
        return f"/dev/{whole}", True
    return None, False


def _resolve_linux_target(device_id: str, expected_size: int | None = None) -> CanonicalDiskIdentity:
    raw = device_id.strip()
    if not raw:
        raise UnsafeTargetError("Target device path is empty.")

    real = _realpath(raw)
    if _is_linux_backing_file(raw, real):
        st = _stat_path(real)
        size = st.st_size if st else expected_size
        return CanonicalDiskIdentity(
            platform="linux",
            canonical_disk=real,
            realpath=real,
            major_minor=None,
            disk_size=size,
            is_partition=False,
            is_backing_file=True,
            source="backing_file",
        )

    if not raw.startswith("/dev/") and not real.startswith("/dev/"):
        raise UnsafeTargetError(f"Refusing non-block / unresolved target path: {device_id}")

    st = _stat_path(real)
    if st is not None and not stat.S_ISBLK(st.st_mode):
        raise UnsafeTargetError(f"Refusing non-block target device: {device_id}")

    rdev_mm: tuple[int, int] | None = None
    if st is not None and stat.S_ISBLK(st.st_mode):
        rdev_mm = major_minor(st.st_rdev)

    # Resolve parent disks via lsblk or sysfs first so symlinks, dm-crypt, and LVM map cleanly.
    candidates: list[str] = []
    lsblk_disks = _lsblk_parents(real)
    if lsblk_disks:
        candidates = lsblk_disks
    else:
        dev_name = Path(real).name
        if rdev_mm is not None:
            sys_name = _sysfs_dev_from_rdev(*rdev_mm)
            if sys_name:
                dev_name = sys_name
        candidates = _sysfs_resolve_linux_parents(dev_name)

    if len(candidates) > 1:
        raise UnsafeTargetError(
            f"Refusing ambiguous target {device_id}: maps to multiple physical disks ({', '.join(candidates)})."
        )

    if len(candidates) == 1:
        canon = _realpath(candidates[0])
        whole_check, _ = _strip_linux_partition(canon)
        if not whole_check:
            raise UnsafeTargetError(f"Refusing unresolved canonical parent {canon} for {device_id}")
        is_part = canon != real
        part_whole, regex_is_part = _strip_linux_partition(real)
        if regex_is_part or (part_whole and part_whole != real):
            is_part = True
        if is_part:
            raise UnsafeTargetError(f"Refusing partition target {device_id} (must target whole disk {canon}).")

        canon_st = _stat_path(canon)
        canon_mm = (
            major_minor(canon_st.st_rdev)
            if (canon_st is not None and stat.S_ISBLK(canon_st.st_mode))
            else rdev_mm
        )
        sys_size = _sysfs_read_int(Path("/sys/class/block") / Path(canon).name / "size")
        disk_size = (sys_size * 512) if sys_size is not None else expected_size
        return CanonicalDiskIdentity(
            platform="linux",
            canonical_disk=canon,
            realpath=canon,
            major_minor=canon_mm,
            disk_size=disk_size,
            is_partition=False,
            source="topology",
        )

    # Fallback pattern normalization ONLY for recognized whole-disk /dev/* paths when offline
    whole, is_part = _strip_linux_partition(real)
    if not whole:
        raise UnsafeTargetError(f"Refusing unresolved Linux target path: {device_id}")
    if is_part:
        raise UnsafeTargetError(f"Refusing partition target {device_id} (must target whole disk {whole}).")
    if real.startswith("/dev/dm-") or real.startswith("/dev/mapper/"):
        raise UnsafeTargetError(f"Refusing unresolvable device-mapper target: {device_id}")

    return CanonicalDiskIdentity(
        platform="linux",
        canonical_disk=whole,
        realpath=whole,
        major_minor=rdev_mm,
        disk_size=expected_size,
        is_partition=False,
        source="regex",
    )


def _resolve_linux_source_to_disks(src: str, mount_point: str) -> list[CanonicalDiskIdentity]:
    """Resolve a Linux mount source or mountpoint stat to underlying whole physical disks."""
    resolved_src = src.strip()
    if resolved_src.startswith("UUID="):
        resolved_src = f"/dev/disk/by-uuid/{resolved_src[5:]}"
    elif resolved_src.startswith("PARTUUID="):
        resolved_src = f"/dev/disk/by-partuuid/{resolved_src[9:]}"
    elif resolved_src.startswith("LABEL="):
        resolved_src = f"/dev/disk/by-label/{resolved_src[6:]}"

    disks: list[CanonicalDiskIdentity] = []
    if resolved_src.startswith("/dev/"):
        real = _realpath(resolved_src)
        lsblk_disks = _lsblk_parents(real)
        if not lsblk_disks:
            st = _stat_path(real)
            dev_name = Path(real).name
            if st is not None and stat.S_ISBLK(st.st_mode):
                sys_name = _sysfs_dev_from_rdev(*major_minor(st.st_rdev))
                if sys_name:
                    dev_name = sys_name
            lsblk_disks = _sysfs_resolve_linux_parents(dev_name)
        if not lsblk_disks:
            whole, _ = _strip_linux_partition(real)
            if whole:
                lsblk_disks = [whole]
        for d in lsblk_disks:
            d_real = _realpath(d)
            st = _stat_path(d_real)
            mm = major_minor(st.st_rdev) if (st and stat.S_ISBLK(st.st_mode)) else None
            disks.append(
                CanonicalDiskIdentity(
                    platform="linux",
                    canonical_disk=d_real,
                    realpath=d_real,
                    major_minor=mm,
                    source="mount",
                )
            )
    if not disks:
        st_mp = _stat_path(mount_point)
        if st_mp is not None:
            maj, min_ = major_minor(st_mp.st_dev)
            if maj > 0:
                sys_name = _sysfs_dev_from_rdev(maj, min_)
                if sys_name:
                    for d in _sysfs_resolve_linux_parents(sys_name):
                        d_real = _realpath(d)
                        st = _stat_path(d_real)
                        mm = major_minor(st.st_rdev) if (st and stat.S_ISBLK(st.st_mode)) else None
                        disks.append(
                            CanonicalDiskIdentity(
                                platform="linux",
                                canonical_disk=d_real,
                                realpath=d_real,
                                major_minor=mm,
                                source="st_dev",
                            )
                        )
    return disks


def _critical_linux_paths() -> set[str]:
    paths = set(_CRITICAL_POSIX_MOUNT_POINTS)
    for extra in (sys.executable, os.getcwd()):
        if extra:
            paths.add(extra)
    return paths


def _matching_mount_sources_linux(mounts: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """Find mount entries backing /, /boot, /boot/efi, /efi, sys.executable, and CWD."""
    if not mounts:
        return []
    by_mp = {mp: src for src, mp in mounts}
    matched: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()

    for mp in _CRITICAL_POSIX_MOUNT_POINTS:
        if mp in by_mp and (by_mp[mp], mp) not in seen:
            seen.add((by_mp[mp], mp))
            matched.append((by_mp[mp], mp))

    # Longest-prefix mount match for executable and current working directory
    mount_points_sorted = sorted((mp for _, mp in mounts), key=len, reverse=True)
    for path_str in (sys.executable, os.getcwd()):
        if not path_str:
            continue
        norm = os.path.realpath(path_str)
        for mp in mount_points_sorted:
            if mp == "/" or norm == mp or norm.startswith(mp.rstrip("/") + "/"):
                src = by_mp.get(mp, "")
                if src and (src, mp) not in seen:
                    seen.add((src, mp))
                    matched.append((src, mp))
                break
    return matched


# ---------------------------------------------------------------------------
# macOS resolution helpers
# ---------------------------------------------------------------------------


def _diskutil_info_plist(target: str) -> dict | None:
    if not shutil.which("diskutil"):
        return None
    rc, out, _ = _run_cmd(["diskutil", "info", "-plist", target], binary=True, timeout=10)
    if rc != 0 or not out:
        return None
    try:
        raw = out if isinstance(out, bytes) else out.encode("utf-8")
        return plistlib.loads(raw)
    except Exception:
        return None


def _resolve_darwin_target(device_id: str, expected_size: int | None = None) -> CanonicalDiskIdentity:
    raw = device_id.strip()
    if not raw:
        raise UnsafeTargetError("Target device path is empty.")
    real = _realpath(raw)
    if _is_backing_file(raw, real):
        st = _stat_path(real)
        return CanonicalDiskIdentity(
            platform="darwin",
            canonical_disk=real,
            realpath=real,
            disk_size=st.st_size if st else expected_size,
            is_partition=False,
            is_backing_file=True,
            source="backing_file",
        )
    m = _DARWIN_DEV_RE.match(raw)
    if not m:
        raise UnsafeTargetError(f"Refusing unsafe or unresolved macOS device: {device_id}")
    if re.search(r"disk\d+s\d+$", raw):
        raise UnsafeTargetError(f"Refusing macOS partition target: {device_id}")

    canon = f"/dev/{m.group(1)}"
    disk_size = expected_size
    info = _diskutil_info_plist(canon)
    if info:
        if info.get("WholeDisk") is False or (
            info.get("ParentWholeDisk") and str(info["ParentWholeDisk"]) != m.group(1)
        ):
            parent = info.get("ParentWholeDisk") or m.group(1)
            raise UnsafeTargetError(
                f"Refusing macOS non-whole-disk target {device_id} (parent: /dev/{parent})."
            )
        if info.get("TotalSize"):
            disk_size = int(info["TotalSize"])
        # If synthesized APFS container disk maps to multiple physical stores, treat as ambiguous
        stores = info.get("APFSPhysicalStores") or []
        if isinstance(stores, list) and len(stores) > 1:
            raise UnsafeTargetError(f"Refusing multi-store APFS container {device_id}.")

    return CanonicalDiskIdentity(
        platform="darwin",
        canonical_disk=canon,
        realpath=canon,
        disk_size=disk_size,
        is_partition=False,
        source="diskutil" if info else "regex",
    )


def _resolve_darwin_system_disks() -> list[CanonicalDiskIdentity]:
    disks: list[CanonicalDiskIdentity] = []
    seen: set[str] = set()
    for mp in _CRITICAL_DARWIN_MOUNT_POINTS:
        info = _diskutil_info_plist(mp)
        if not info:
            continue
        parents: list[str] = []
        if info.get("ParentWholeDisk"):
            parents.append(str(info["ParentWholeDisk"]))
        for store in info.get("APFSPhysicalStores") or []:
            if isinstance(store, dict) and store.get("APFSPhysicalStore"):
                s_info = _diskutil_info_plist(f"/dev/{store['APFSPhysicalStore']}")
                if s_info and s_info.get("ParentWholeDisk"):
                    parents.append(str(s_info["ParentWholeDisk"]))
                else:
                    sm = re.match(r"^(disk\d+)", str(store["APFSPhysicalStore"]))
                    if sm:
                        parents.append(sm.group(1))
        for p in parents:
            canon = f"/dev/{p}"
            if canon not in seen:
                seen.add(canon)
                disks.append(CanonicalDiskIdentity(platform="darwin", canonical_disk=canon, realpath=canon, source="diskutil"))
    return disks


# ---------------------------------------------------------------------------
# Windows resolution helpers
# ---------------------------------------------------------------------------


def _win32_volume_disk_numbers(drive_letter: str) -> list[int]:
    """Query IOCTL_VOLUME_GET_VOLUME_DISK_EXTENTS for all physical disk numbers backing a volume."""
    if sys.platform != "win32":
        return []
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    clean_letter = drive_letter.rstrip(":\\/")
    vol_path = f"\\\\.\\{clean_letter}:"
    handle = k32.CreateFileW(vol_path, 0, 3, None, 3, 0x80, None)
    if handle in (None, ctypes.c_void_p(-1).value):
        return []
    try:
        # VOLUME_DISK_EXTENTS: DWORD NumberOfDiskExtents + array of DISK_EXTENT (24 bytes each)
        buf = ctypes.create_string_buffer(4096)
        returned = ctypes.c_ulong(0)
        IOCTL_VOLUME_GET_VOLUME_DISK_EXTENTS = 0x00560000
        ok = bool(k32.DeviceIoControl(handle, IOCTL_VOLUME_GET_VOLUME_DISK_EXTENTS, None, 0, buf, len(buf), ctypes.byref(returned), None))
        if not ok or returned.value < 16:
            return []
        import struct

        count = struct.unpack_from("<I", buf.raw, 0)[0]
        nums: list[int] = []
        for idx in range(min(count, 64)):
            off = 8 + idx * 24
            if off + 4 <= returned.value:
                dnum = struct.unpack_from("<I", buf.raw, off)[0]
                if dnum not in nums:
                    nums.append(dnum)
        return nums
    finally:
        k32.CloseHandle(handle)


def _powershell_windows_system_disks() -> list[int]:
    if not shutil.which("powershell"):
        return []
    script = (
        "Get-Disk | Where-Object { $_.IsSystem -or $_.IsBoot } | "
        "Select-Object -ExpandProperty Number | ConvertTo-Json -Compress"
    )
    rc, out, _ = _run_cmd(["powershell", "-NoProfile", "-NonInteractive", "-Command", script], timeout=10)
    if rc != 0 or not isinstance(out, str) or not out.strip():
        return []
    try:
        parsed = json.loads(out)
        vals = parsed if isinstance(parsed, list) else [parsed]
        return [int(v) for v in vals if v is not None]
    except Exception:
        return []


def _resolve_windows_target(device_id: str, expected_size: int | None = None) -> CanonicalDiskIdentity:
    raw = device_id.strip()
    if not raw:
        raise UnsafeTargetError("Target device path is empty.")
    real = _realpath(raw)
    if _is_backing_file(raw, real):
        st = _stat_path(real)
        return CanonicalDiskIdentity(
            platform="win32",
            canonical_disk=real,
            realpath=real,
            disk_size=st.st_size if st else expected_size,
            is_partition=False,
            is_backing_file=True,
            source="backing_file",
        )
    m = _WIN_DISK_RE.match(raw)
    if not m:
        raise UnsafeTargetError(f"Refusing unsafe or unresolved Windows target: {device_id}")
    dnum = int(m.group(1))
    canon = f"\\\\.\\PhysicalDrive{dnum}"
    return CanonicalDiskIdentity(
        platform="win32",
        canonical_disk=canon,
        realpath=canon,
        disk_number=dnum,
        disk_size=expected_size,
        source="win32",
    )


def _resolve_windows_system_disks() -> list[CanonicalDiskIdentity]:
    nums: set[int] = {0}
    letters: set[str] = set()
    for env_key in ("SystemDrive", "SystemRoot", "windir", "USERPROFILE"):
        val = os.environ.get(env_key, "")
        if len(val) >= 2 and val[1] == ":":
            letters.add(val[0].upper())
    for p in (sys.executable, os.getcwd()):
        if len(p) >= 2 and p[1] == ":":
            letters.add(p[0].upper())

    for letter in sorted(letters):
        for n in _win32_volume_disk_numbers(letter):
            nums.add(n)

    for n in _powershell_windows_system_disks():
        nums.add(n)

    return [
        CanonicalDiskIdentity(
            platform="win32",
            canonical_disk=f"\\\\.\\PhysicalDrive{n}",
            realpath=f"\\\\.\\PhysicalDrive{n}",
            disk_number=n,
            source="win32",
        )
        for n in sorted(nums)
    ]


# ---------------------------------------------------------------------------
# Public Unified Guard API
# ---------------------------------------------------------------------------


def _detect_target_platform(device_id: str, platform_override: str | None = None) -> str:
    if platform_override:
        if platform_override.startswith("linux"):
            return "linux"
        return platform_override
    stripped = device_id.strip()
    low = stripped.lower().replace("/", "\\")
    if "physicaldrive" in low or low.startswith("\\\\.\\") or low.startswith("\\\\?\\"):
        return "win32"
    if re.match(r"^/dev/r?disk\d+(?:s\d+)?$", stripped):
        return "darwin"
    if re.match(r"^/dev/(sd[a-z]+|nvme\d+n\d+|mmcblk\d+|vd[a-z]+|loop\d+|dm-\d+|mapper/|disk/)", stripped):
        return "linux"
    if sys.platform == "win32":
        return "win32"
    if sys.platform == "darwin":
        return "darwin"
    return "linux"


def resolve_canonical_disk(
    device_id: str,
    *,
    expected_size: int | None = None,
    platform_override: str | None = None,
) -> CanonicalDiskIdentity:
    plat = _detect_target_platform(device_id, platform_override)
    if plat == "win32":
        return _resolve_windows_target(device_id, expected_size=expected_size)
    if plat == "darwin":
        return _resolve_darwin_target(device_id, expected_size=expected_size)
    return _resolve_linux_target(device_id, expected_size=expected_size)


def get_system_disk_identities(platform_override: str | None = None) -> list[CanonicalDiskIdentity]:
    """Return canonical physical disk identities containing OS root, boot, EFI, or executable volumes."""
    plat = platform_override or sys.platform
    if plat.startswith("linux"):
        disks: list[CanonicalDiskIdentity] = []
        seen: set[str] = set()
        mounts = _read_proc_mounts()
        for src, mp in _matching_mount_sources_linux(mounts):
            for ident in _resolve_linux_source_to_disks(src, mp):
                if ident.canonical_disk not in seen:
                    seen.add(ident.canonical_disk)
                    disks.append(ident)
        if not disks:
            disks.append(
                CanonicalDiskIdentity(platform="linux", canonical_disk="/dev/sda", realpath="/dev/sda", source="baseline")
            )
        return disks

    if plat == "darwin":
        disks = []
        seen = set()
        for ident in _resolve_darwin_system_disks():
            if ident.canonical_disk not in seen:
                seen.add(ident.canonical_disk)
                disks.append(ident)
        if not disks:
            disks.append(
                CanonicalDiskIdentity(platform="darwin", canonical_disk="/dev/disk0", realpath="/dev/disk0", source="baseline")
            )
        return disks

    if plat == "win32":
        return _resolve_windows_system_disks()

    return []


def is_system_disk(device_id: str, *, platform_override: str | None = None) -> bool:
    """Return True if device_id resolves to or overlaps any protected OS/boot/EFI system disk."""
    try:
        target = resolve_canonical_disk(device_id, platform_override=platform_override)
    except UnsafeTargetError:
        return True
    if target.is_backing_file:
        return False
    for sys_ident in get_system_disk_identities(platform_override=target.platform):
        if target.overlaps(sys_ident):
            return True
    return False


def assert_safe_target_device(
    device: UsbDevice | str,
    *,
    expected_identity: CanonicalDiskIdentity | None = None,
    platform_override: str | None = None,
) -> CanonicalDiskIdentity:
    """Resolve and validate that target is non-system, unambiguous, and unchanged."""
    dev_id = device.device_id if isinstance(device, UsbDevice) else str(device)
    dev_size = device.size if isinstance(device, UsbDevice) else None

    target = resolve_canonical_disk(
        dev_id,
        expected_size=dev_size,
        platform_override=platform_override,
    )

    if not target.is_backing_file:
        system_disks = get_system_disk_identities(platform_override=target.platform)
        for sys_ident in system_disks:
            if target.overlaps(sys_ident):
                raise UnsafeTargetError(
                    f"Refusing the system/boot/EFI disk: {dev_id} "
                    f"(resolved canonical parent {target.canonical_disk})."
                )

    if expected_identity is not None:
        if (
            target.platform != expected_identity.platform
            or target.canonical_disk != expected_identity.canonical_disk
            or target.realpath != expected_identity.realpath
            or (
                expected_identity.major_minor is not None
                and target.major_minor is not None
                and target.major_minor != expected_identity.major_minor
            )
            or (
                expected_identity.disk_number is not None
                and target.disk_number != expected_identity.disk_number
            )
        ):
            raise UnsafeTargetError(
                f"Target device identity changed unexpectedly for {dev_id}: "
                f"expected {expected_identity.canonical_disk}, got {target.canonical_disk}."
            )

    return target


def get_mounted_sources_for_disk(canonical_disk: str, mounts: Optional[list[tuple[str, str]]] = None) -> list[str]:
    """Return mounted partition/device source paths belonging to canonical_disk."""
    rows = mounts if mounts is not None else _read_proc_mounts()
    if not rows:
        return []
    canon_real = _realpath(canonical_disk)
    sep = "p" if canon_real[-1].isdigit() else ""
    matched: list[str] = []
    for src, _mp in rows:
        if not src.startswith("/dev/"):
            continue
        src_real = _realpath(src)
        if src_real == canon_real or re.match(
            rf"^{re.escape(canon_real)}{re.escape(sep)}\d+$", src_real
        ):
            if src_real not in matched:
                matched.append(src_real)
    return matched
