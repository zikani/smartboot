"""Platform raw-device backends for Windows, Linux, and macOS."""

from __future__ import annotations

import ctypes
import errno
import os
import re
import shutil
import stat
import struct
import subprocess
import sys
from ctypes import wintypes
from pathlib import Path
from typing import Optional, Protocol

from imaging.safety import (
    CanonicalDiskIdentity,
    UnsafeTargetError,
    assert_safe_target_device,
    get_mounted_sources_for_disk,
    major_minor,
)
from usb.devices import UsbDevice

CHUNK_SIZE = 4 * 1024 * 1024

GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
FILE_SHARE_READ = 0x00000001
FILE_SHARE_WRITE = 0x00000002
OPEN_EXISTING = 3
FILE_ATTRIBUTE_NORMAL = 0x00000080
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
_BLKGETSIZE64 = 0x80081272


class DeviceError(RuntimeError):
    """The target device could not be opened or written."""


class DeviceBackend(Protocol):
    def seek(self, offset: int) -> None: ...
    def write(self, data: bytes) -> None: ...
    def read(self, size: int) -> bytes: ...
    def flush(self) -> None: ...
    def close(self) -> None: ...


def _query_fd_size_bytes(fd: int, is_blk: bool) -> int:
    if is_blk:
        try:
            import fcntl

            buf = bytearray(8)
            fcntl.ioctl(fd, _BLKGETSIZE64, buf, True)
            size = struct.unpack("<Q", buf)[0]
            if size > 0:
                return int(size)
        except Exception:
            pass
    cur = os.lseek(fd, 0, os.SEEK_CUR)
    end = os.lseek(fd, 0, os.SEEK_END)
    os.lseek(fd, cur, os.SEEK_SET)
    return int(end)


class LinuxDeviceBackend:
    """Raw read/write access to a Linux block device or backing file."""

    def __init__(
        self,
        device: UsbDevice,
        *,
        expected_identity: CanonicalDiskIdentity | None = None,
    ) -> None:
        self.device = device
        self._path = device.device_id.strip()
        self._expected_identity = expected_identity
        self._canonical: CanonicalDiskIdentity | None = None
        self._fd: int | None = None

    def open(self) -> None:
        if not sys.platform.startswith("linux"):
            raise DeviceError("Linux backend requires Linux.")

        # SB-01: Canonical OS/boot/EFI system-disk guard BEFORE any inspection or commands
        canonical = assert_safe_target_device(
            self.device,
            expected_identity=self._expected_identity,
            platform_override="linux",
        )
        self._canonical = canonical
        self._path = canonical.canonical_disk

        try:
            st = os.stat(self._path)
        except FileNotFoundError as exc:
            raise DeviceError(f"Device node does not exist: {self._path}") from exc
        except OSError as exc:
            raise DeviceError(f"Cannot inspect device {self._path}: {exc}") from exc

        is_blk = stat.S_ISBLK(st.st_mode)
        if not canonical.is_backing_file and not is_blk:
            raise DeviceError(f"Refusing non-block device path: {self._path}")

        # SB-02: Acquire exclusive raw handle BEFORE any destructive wipefs command
        flags = os.O_RDWR | getattr(os, "O_EXCL", 0) | getattr(os, "O_SYNC", 0) | getattr(os, "O_BINARY", 0)
        fd: int | None = None
        try:
            fd = os.open(self._path, flags)
        except PermissionError as exc:
            raise DeviceError(
                f"Permission denied opening {self._path}. Run SmartBoot as root (sudo)."
            ) from exc
        except OSError as exc:
            mounted = get_mounted_sources_for_disk(self._path)
            if exc.errno == errno.EBUSY and mounted:
                self._unmount_all(mounted)
                try:
                    fd = os.open(self._path, flags)
                except PermissionError as pexc:
                    raise DeviceError(
                        f"Permission denied opening {self._path}. Run SmartBoot as root (sudo)."
                    ) from pexc
                except OSError as exc2:
                    raise DeviceError(f"Cannot open {self._path} exclusively: {exc2}") from exc2
            else:
                raise DeviceError(f"Cannot open {self._path}: {exc}") from exc

        self._fd = fd
        try:
            self._validate_open_handle(canonical, is_blk=is_blk)

            # Ensure no mounted partitions remain before wiping signatures
            mounted = get_mounted_sources_for_disk(self._path)
            if mounted:
                self._unmount_all(mounted)

            # Revalidate identity immediately prior to destructive wipefs
            assert_safe_target_device(
                self.device,
                expected_identity=canonical,
                platform_override="linux",
            )

            wipefs_bin = shutil.which("wipefs")
            if wipefs_bin:
                try:
                    res = subprocess.run(
                        [wipefs_bin, "-a", self._path],
                        capture_output=True,
                        text=True,
                        timeout=20,
                    )
                except subprocess.TimeoutExpired as exc:
                    raise DeviceError(f"wipefs timed out on {self._path}") from exc
                except OSError as exc:
                    raise DeviceError(f"Failed to execute wipefs on {self._path}: {exc}") from exc
                if res.returncode != 0:
                    detail = (res.stderr or res.stdout or "").strip()
                    raise DeviceError(
                        f"wipefs -a failed on {self._path} (exit {res.returncode}): {detail}"
                    )
        except Exception:
            self.close()
            raise

    def _validate_open_handle(self, canonical: CanonicalDiskIdentity, *, is_blk: bool) -> None:
        self._require_fd()
        fd_st = os.fstat(self._fd)
        if not canonical.is_backing_file:
            if not stat.S_ISBLK(fd_st.st_mode):
                raise DeviceError(f"Opened handle for {self._path} is no longer a block device.")
            if canonical.major_minor is not None:
                actual_mm = major_minor(fd_st.st_rdev)
                if actual_mm != canonical.major_minor:
                    raise DeviceError(
                        f"Open handle device identity mismatch on {self._path}: "
                        f"expected {canonical.major_minor}, got {actual_mm}."
                    )
        size = _query_fd_size_bytes(self._fd, is_blk=is_blk)
        if size <= 0 and self.device.size > 0:
            raise DeviceError(f"Target {self._path} reported zero usable bytes.")

    def _unmount_all(self, mounted_sources: list[str] | None = None) -> None:
        targets = mounted_sources if mounted_sources is not None else get_mounted_sources_for_disk(self._path)
        for mnt_src in targets:
            try:
                res = subprocess.run(["umount", "-f", mnt_src], capture_output=True, text=True, timeout=15)
            except subprocess.TimeoutExpired as exc:
                raise DeviceError(f"Timed out unmounting {mnt_src}") from exc
            except OSError as exc:
                raise DeviceError(f"Failed running umount for {mnt_src}: {exc}") from exc
            if res.returncode != 0:
                detail = (res.stderr or res.stdout or "").strip()
                raise DeviceError(f"Failed to unmount busy target {mnt_src} (exit {res.returncode}): {detail}")

        remaining = get_mounted_sources_for_disk(self._path)
        if remaining:
            raise DeviceError(f"Target {self._path} remains mounted/busy: {', '.join(remaining)}")

    def seek(self, offset: int) -> None:
        self._require_fd()
        os.lseek(self._fd, offset, os.SEEK_SET)

    def write(self, data: bytes) -> None:
        self._require_fd()
        view = memoryview(data)
        total = len(view)
        written = 0
        while written < total:
            n = os.write(self._fd, view[written:])
            if n <= 0:
                raise DeviceError(f"Short write on {self._path} at {written}/{total}")
            written += n

    def read(self, size: int) -> bytes:
        self._require_fd()
        return os.read(self._fd, size)

    def flush(self) -> None:
        self._require_fd()
        os.fsync(self._fd)
        if shutil.which("blockdev"):
            res = subprocess.run(["blockdev", "--rereadpt", self._path], capture_output=True, text=True, timeout=15)
            if res.returncode != 0:
                detail = (res.stderr or res.stdout or "").strip()
                raise DeviceError(f"blockdev --rereadpt failed on {self._path}: {detail}")

    def close(self) -> None:
        if self._fd is not None:
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = None

    def _require_fd(self) -> None:
        if self._fd is None:
            raise DeviceError(f"Device {self._path} is not open")


class DarwinDeviceBackend:
    """Raw read/write access to a macOS /dev/rdiskN device."""

    def __init__(
        self,
        device: UsbDevice,
        *,
        expected_identity: CanonicalDiskIdentity | None = None,
    ) -> None:
        self.device = device
        self._expected_identity = expected_identity
        raw = device.device_id.strip()
        if raw.startswith("/dev/disk"):
            raw = raw.replace("/dev/disk", "/dev/rdisk", 1)
        self._path = raw
        self._block_path = raw.replace("/dev/rdisk", "/dev/disk", 1)
        self._fd: int | None = None

    def open(self) -> None:
        if sys.platform != "darwin":
            raise DeviceError("macOS backend requires macOS.")

        canonical = assert_safe_target_device(
            self.device,
            expected_identity=self._expected_identity,
            platform_override="darwin",
        )
        self._block_path = canonical.canonical_disk
        self._path = canonical.canonical_disk.replace("/dev/disk", "/dev/rdisk", 1)

        try:
            res = subprocess.run(
                ["diskutil", "unmountDisk", "force", self._block_path],
                capture_output=True,
                text=True,
                timeout=30,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise DeviceError(f"Failed unmounting {self._block_path}: {exc}") from exc
        if res.returncode != 0:
            detail = (res.stderr or res.stdout or "").strip()
            raise DeviceError(f"diskutil unmountDisk failed on {self._block_path}: {detail}")

        flags = os.O_RDWR | getattr(os, "O_EXLOCK", 0)
        try:
            self._fd = os.open(self._path, flags)
        except OSError as exc:
            raise DeviceError(f"Cannot open {self._path}: {exc}") from exc

    def seek(self, offset: int) -> None:
        if self._fd is None:
            raise DeviceError("Device not open")
        os.lseek(self._fd, offset, os.SEEK_SET)

    def write(self, data: bytes) -> None:
        if self._fd is None:
            raise DeviceError("Device not open")
        view = memoryview(data)
        written = 0
        while written < len(view):
            n = os.write(self._fd, view[written:])
            if n <= 0:
                raise DeviceError("Write failed on macOS raw disk")
            written += n

    def read(self, size: int) -> bytes:
        if self._fd is None:
            raise DeviceError("Device not open")
        return os.read(self._fd, size)

    def flush(self) -> None:
        if self._fd is not None:
            os.fsync(self._fd)

    def close(self) -> None:
        if self._fd is not None:
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = None


class WindowsDeviceBackend:
    """Raw read/write access to \\\\.\\PhysicalDriveN."""

    def __init__(
        self,
        device: UsbDevice,
        *,
        expected_identity: CanonicalDiskIdentity | None = None,
    ) -> None:
        self.device = device
        self._expected_identity = expected_identity
        self._path = _normalize_device_path(device.device_id)
        self._handle: int | None = None

    def open(self) -> None:
        if sys.platform != "win32":
            raise DeviceError("Windows backend requires Windows.")
        canonical = assert_safe_target_device(
            self.device,
            expected_identity=self._expected_identity,
            platform_override="win32",
        )
        self._path = canonical.canonical_disk
        disk_number = canonical.disk_number
        if disk_number is None:
            raise DeviceError(f"Cannot determine disk number for {self._path}")
        _dismount_disk(disk_number)
        handle = _k32().CreateFileW(
            self._path,
            GENERIC_READ | GENERIC_WRITE,
            FILE_SHARE_READ | FILE_SHARE_WRITE,
            None,
            OPEN_EXISTING,
            FILE_ATTRIBUTE_NORMAL,
            None,
        )
        if handle in (None, INVALID_HANDLE_VALUE):
            raise DeviceError(
                f"Cannot open {self._path} for writing. "
                "Run SmartBoot as administrator."
            )
        self._handle = int(handle)

    def seek(self, offset: int) -> None:
        self._require_handle()
        if not _set_file_pointer(self._handle, offset):
            raise DeviceError(f"Seek failed on {self._path} at offset {offset}")

    def write(self, data: bytes) -> None:
        self._require_handle()
        total = len(data)
        written_total = 0
        while written_total < total:
            chunk = data[written_total : written_total + 0xFFFFFFFF]
            written = wintypes.DWORD(0)
            ok = _write_file(self._handle, chunk, len(chunk), ctypes.byref(written))
            if not ok or written.value == 0:
                raise DeviceError(
                    f"Write failed on {self._path} after {written_total} bytes"
                )
            written_total += written.value

    def read(self, size: int) -> bytes:
        self._require_handle()
        buf = ctypes.create_string_buffer(size)
        read_bytes = wintypes.DWORD(0)
        ok = bool(_k32().ReadFile(self._handle, buf, size, ctypes.byref(read_bytes), None))
        if not ok:
            raise DeviceError(f"Read failed on {self._path}")
        return buf.raw[: read_bytes.value]

    def flush(self) -> None:
        self._require_handle()
        if not _flush_file_buffers(self._handle):
            raise DeviceError(f"Flush failed on {self._path}")

    def close(self) -> None:
        if self._handle not in (None, INVALID_HANDLE_VALUE):
            _close_handle(self._handle)
        self._handle = None

    def _require_handle(self) -> None:
        if self._handle is None or self._handle == INVALID_HANDLE_VALUE:
            raise DeviceError(f"Device {self._path} is not open")


_kernel32 = None


def _k32():
    global _kernel32
    if _kernel32 is None:
        _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        _kernel32.CreateFileW.restype = wintypes.HANDLE
        _kernel32.CreateFileW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.LPVOID,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.HANDLE,
        ]
        _kernel32.WriteFile.restype = wintypes.BOOL
        _kernel32.WriteFile.argtypes = [
            wintypes.HANDLE,
            ctypes.c_char_p,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
            wintypes.LPVOID,
        ]
        _kernel32.ReadFile.restype = wintypes.BOOL
        _kernel32.ReadFile.argtypes = [
            wintypes.HANDLE,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
            wintypes.LPVOID,
        ]
        _kernel32.SetFilePointerEx.restype = wintypes.BOOL
        _kernel32.SetFilePointerEx.argtypes = [
            wintypes.HANDLE,
            ctypes.c_longlong,
            ctypes.POINTER(ctypes.c_longlong),
            wintypes.DWORD,
        ]
        _kernel32.FlushFileBuffers.restype = wintypes.BOOL
        _kernel32.FlushFileBuffers.argtypes = [wintypes.HANDLE]
        _kernel32.CloseHandle.restype = wintypes.BOOL
        _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    return _kernel32


def _write_file(handle: int, data, length: int, written) -> bool:
    return bool(_k32().WriteFile(handle, data, length, written, None))


def _set_file_pointer(handle: int, offset: int) -> bool:
    new_pos = ctypes.c_longlong(0)
    return bool(_k32().SetFilePointerEx(handle, offset, ctypes.byref(new_pos), 0))


def _flush_file_buffers(handle: int) -> bool:
    return bool(_k32().FlushFileBuffers(handle))


def _close_handle(handle: int) -> bool:
    return bool(_k32().CloseHandle(handle))


def _normalize_device_path(device_id: str) -> str:
    path = device_id.strip()
    if path.startswith("\\\\?\\"):
        return path
    if not path.startswith("\\\\.\\"):
        path = "\\\\.\\" + path.lstrip("\\")
    return path


def _disk_number(path: str) -> int | None:
    match = re.search(r"PHYSICALDRIVE(\d+)", path, re.IGNORECASE)
    if match:
        return int(match.group(1))
    match = re.search(r"Harddisk(\d+)", path, re.IGNORECASE)
    if match:
        return int(match.group(1))
    return None


def _dismount_disk(disk_number: int) -> None:
    script = (
        f"select disk {disk_number}\n"
        "attributes disk clear readonly\n"
        "clean\n"
        "exit\n"
    )
    try:
        result = subprocess.run(
            ["diskpart"],
            input=script,
            capture_output=True,
            text=True,
            timeout=120,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except FileNotFoundError as exc:
        raise DeviceError("diskpart not found; cannot prepare the USB drive") from exc
    except subprocess.TimeoutExpired as exc:
        raise DeviceError("diskpart timed out while preparing the USB drive") from exc
    output = ((result.stdout or "") + (result.stderr or "")).strip()
    if result.returncode != 0 or "DiskPart has encountered an error" in output:
        raise DeviceError(f"diskpart failed to prepare disk {disk_number}:\n{output}")


def detect_device_locks(device: UsbDevice, app_root: Optional[Path] = None) -> list[str]:
    """Inspect open handles/processes referencing the target block device."""
    locks: list[str] = []
    if sys.platform == "win32":
        from resources import get_resource_path

        ps1 = get_resource_path("hogger", "lock_check.ps1", app_root)
        m = re.search(r"\b([A-Z]):", device.description)
        if ps1.is_file() and m:
            try:
                proc = subprocess.run(
                    ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(ps1), "-DriveLetter", m.group(1)],
                    capture_output=True,
                    text=True,
                    timeout=10,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                out = (proc.stdout or "").strip()
                if out:
                    locks.append(out)
            except (OSError, subprocess.SubprocessError):
                pass
        return locks

    for tool_args in (["lsof", "-t", device.device_id], ["fuser", "-m", device.device_id]):
        if shutil.which(tool_args[0]):
            try:
                proc = subprocess.run(tool_args, capture_output=True, text=True, timeout=5)
                pids = (proc.stdout or "").strip()
                if pids:
                    locks.append(f"{tool_args[0]}: {pids}")
            except (OSError, subprocess.SubprocessError):
                pass
    return locks


def release_device_locks(device: UsbDevice, app_root: Optional[Path] = None) -> tuple[int, list[str]]:
    """Attempt to release open handles/mounts on the target removable device."""
    try:
        canonical = assert_safe_target_device(device)
    except UnsafeTargetError as exc:
        return 0, [str(exc)]

    before = detect_device_locks(device, app_root)
    released = 0
    details: list[str] = []

    if sys.platform == "win32":
        m = canonical.disk_number
        if m is not None:
            try:
                _dismount_disk(m)
                released += max(1, len(before))
                details.append(f"Dismounted Windows PhysicalDrive{m}")
            except DeviceError as exc:
                details.append(str(exc))
        return released, details

    if sys.platform == "darwin":
        blk = canonical.canonical_disk
        if shutil.which("diskutil"):
            proc = subprocess.run(["diskutil", "unmountDisk", "force", blk], capture_output=True, text=True, timeout=20)
            if proc.returncode == 0:
                released += max(1, len(before))
                details.append(f"Unmounted {blk}")
            else:
                details.append(f"Unmount failed for {blk}: {(proc.stderr or proc.stdout).strip()}")
        return released, details

    path = canonical.canonical_disk
    if not os.path.exists(path):
        return 0, [f"No releasable mount/handle found for {path}"]

    mounted = get_mounted_sources_for_disk(path)
    umount_bin = shutil.which("umount")
    for mnt_src in mounted:
        if not umount_bin:
            details.append(f"umount binary not available; cannot unmount {mnt_src}")
            continue
        proc = subprocess.run([umount_bin, "-f", mnt_src], capture_output=True, text=True, timeout=10)
        if proc.returncode == 0:
            released += 1
            details.append(f"Unmounted {mnt_src}")
        else:
            details.append(f"Failed to unmount {mnt_src} (exit {proc.returncode}): {(proc.stderr or proc.stdout).strip()}")

    if before and shutil.which("fuser"):
        proc = subprocess.run(["fuser", "-km", path], capture_output=True, text=True, timeout=10)
        if proc.returncode == 0:
            released += len(before)
            details.append(f"Released processes locking {path}")
    after = detect_device_locks(device, app_root)
    remaining_mounts = get_mounted_sources_for_disk(path)
    if remaining_mounts:
        details.append(f"Target remains mounted/busy: {', '.join(remaining_mounts)}")
    if not details:
        details.append(f"Active locks remaining: {len(after)}")
    return released, details


def is_admin() -> bool:
    if sys.platform != "win32":
        return os.geteuid() == 0 if hasattr(os, "geteuid") else False
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def open_device(
    device: UsbDevice,
    *,
    expected_identity: CanonicalDiskIdentity | None = None,
) -> DeviceBackend:
    if sys.platform == "win32":
        backend = WindowsDeviceBackend(device, expected_identity=expected_identity)
        backend.open()
        return backend
    if sys.platform.startswith("linux"):
        backend = LinuxDeviceBackend(device, expected_identity=expected_identity)
        backend.open()
        return backend
    if sys.platform == "darwin":
        backend = DarwinDeviceBackend(device, expected_identity=expected_identity)
        backend.open()
        return backend
    raise DeviceError(f"Unsupported platform: {sys.platform}")
