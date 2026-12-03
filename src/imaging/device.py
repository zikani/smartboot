"""Platform raw-device backends for Windows, Linux, and macOS."""

from __future__ import annotations

import ctypes
import os
import re
import shutil
import subprocess
import sys
from ctypes import wintypes
from pathlib import Path
from typing import Optional, Protocol

from usb.devices import UsbDevice

CHUNK_SIZE = 4 * 1024 * 1024

GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
FILE_SHARE_READ = 0x00000001
FILE_SHARE_WRITE = 0x00000002
OPEN_EXISTING = 3
FILE_ATTRIBUTE_NORMAL = 0x00000080
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

_SAFE_LINUX_DEV_RE = re.compile(r"^/dev/(sd[a-z]+|nvme\d+n\d+|mmcblk\d+|vd[a-z]+|loop\d+)$")
_SAFE_DARWIN_DEV_RE = re.compile(r"^/dev/r?disk\d+$")


class DeviceError(RuntimeError):
    """The target device could not be opened or written."""


class DeviceBackend(Protocol):
    def seek(self, offset: int) -> None: ...
    def write(self, data: bytes) -> None: ...
    def read(self, size: int) -> bytes: ...
    def flush(self) -> None: ...
    def close(self) -> None: ...


class LinuxDeviceBackend:
    """Raw read/write access to a Linux block device or loop device."""

    def __init__(self, device: UsbDevice) -> None:
        self.device = device
        self._path = device.device_id.strip()
        self._fd: int | None = None

    def open(self) -> None:
        if not sys.platform.startswith("linux"):
            raise DeviceError("Linux backend requires Linux.")
        if not _SAFE_LINUX_DEV_RE.match(self._path):
            raise DeviceError(f"Refusing unsafe device path: {self._path}")
        if self._path == "/dev/sda":
            raise DeviceError("Refusing the system disk: /dev/sda")
        if not os.path.exists(self._path):
            raise DeviceError(f"Device node does not exist: {self._path}")

        self._unmount_all()
        if shutil.which("wipefs"):
            subprocess.run(["wipefs", "-a", self._path], capture_output=True, timeout=20)

        flags = os.O_RDWR | getattr(os, "O_SYNC", 0)
        try:
            self._fd = os.open(self._path, flags)
        except PermissionError as exc:
            raise DeviceError(
                f"Permission denied opening {self._path}. Run SmartBoot as root (sudo)."
            ) from exc
        except OSError as exc:
            raise DeviceError(f"Cannot open {self._path}: {exc}") from exc

    def _unmount_all(self) -> None:
        for idx in range(1, 16):
            sep = "p" if self._path[-1].isdigit() else ""
            part = f"{self._path}{sep}{idx}"
            if os.path.exists(part):
                subprocess.run(["umount", "-f", part], capture_output=True, timeout=15)
        subprocess.run(["umount", "-f", self._path], capture_output=True, timeout=15)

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
            subprocess.run(["blockdev", "--rereadpt", self._path], capture_output=True, timeout=15)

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

    def __init__(self, device: UsbDevice) -> None:
        self.device = device
        raw = device.device_id.strip()
        if raw.startswith("/dev/disk"):
            raw = raw.replace("/dev/disk", "/dev/rdisk", 1)
        self._path = raw
        self._block_path = raw.replace("/dev/rdisk", "/dev/disk", 1)
        self._fd: int | None = None

    def open(self) -> None:
        if sys.platform != "darwin":
            raise DeviceError("macOS backend requires macOS.")
        if not _SAFE_DARWIN_DEV_RE.match(self._path) or self._block_path == "/dev/disk0":
            raise DeviceError(f"Refusing unsafe or system macOS device: {self._path}")
        subprocess.run(
            ["diskutil", "unmountDisk", "force", self._block_path],
            capture_output=True,
            timeout=30,
        )
        try:
            self._fd = os.open(self._path, os.O_RDWR)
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

    def __init__(self, device: UsbDevice) -> None:
        self.device = device
        self._path = _normalize_device_path(device.device_id)
        self._handle: int | None = None

    def open(self) -> None:
        if sys.platform != "win32":
            raise DeviceError("Windows backend requires Windows.")
        disk_number = _disk_number(self._path)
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
        # Check processes referencing drive letters if present in description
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
    before = detect_device_locks(device, app_root)
    released = 0
    details: list[str] = []

    if sys.platform == "win32":
        m = _disk_number(_normalize_device_path(device.device_id))
        if m is not None and m != 0:
            try:
                _dismount_disk(m)
                released += max(1, len(before))
                details.append(f"Dismounted Windows PhysicalDrive{m}")
            except DeviceError as exc:
                details.append(str(exc))
        return released, details

    if sys.platform == "darwin":
        blk = device.device_id.strip().replace("/dev/rdisk", "/dev/disk", 1)
        if _SAFE_DARWIN_DEV_RE.match(blk) and blk != "/dev/disk0" and shutil.which("diskutil"):
            proc = subprocess.run(["diskutil", "unmountDisk", "force", blk], capture_output=True, text=True, timeout=20)
            if proc.returncode == 0:
                released += max(1, len(before))
                details.append(f"Unmounted {blk}")
        return released, details

    path = device.device_id.strip()
    if not _SAFE_LINUX_DEV_RE.match(path) or path == "/dev/sda" or not os.path.exists(path):
        return 0, [f"No releasable mount/handle found for {path}"]

    sep = "p" if path[-1].isdigit() else ""
    for i in range(1, 16):
        part = f"{path}{sep}{i}"
        if os.path.exists(part) and shutil.which("umount"):
            subprocess.run(["umount", "-f", part], capture_output=True, timeout=10)
    if shutil.which("umount"):
        subprocess.run(["umount", "-f", path], capture_output=True, timeout=10)
    if before and shutil.which("fuser"):
        proc = subprocess.run(["fuser", "-km", path], capture_output=True, text=True, timeout=10)
        if proc.returncode == 0:
            released += len(before)
            details.append(f"Released processes locking {path}")
    after = detect_device_locks(device, app_root)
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


def open_device(device: UsbDevice) -> DeviceBackend:
    if sys.platform == "win32":
        backend = WindowsDeviceBackend(device)
        backend.open()
        return backend
    if sys.platform.startswith("linux"):
        backend = LinuxDeviceBackend(device)
        backend.open()
        return backend
    if sys.platform == "darwin":
        backend = DarwinDeviceBackend(device)
        backend.open()
        return backend
    raise DeviceError(f"Unsupported platform: {sys.platform}")
