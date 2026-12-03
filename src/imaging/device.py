"""Platform raw-device backends.

Windows is implemented first. The backend opens the physical drive, writes
sectors sequentially, and supports seeking for later partition-table edits.
"""

from __future__ import annotations

import ctypes
import os
import re
import subprocess
import sys
from ctypes import wintypes
from typing import Protocol

from usb.devices import UsbDevice

CHUNK_SIZE = 4 * 1024 * 1024

GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
FILE_SHARE_READ = 0x00000001
FILE_SHARE_WRITE = 0x00000002
OPEN_EXISTING = 3
FILE_ATTRIBUTE_NORMAL = 0x00000080
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value


class DeviceError(RuntimeError):
    """The target device could not be opened or written."""


class DeviceBackend(Protocol):
    def seek(self, offset: int) -> None: ...
    def write(self, data: bytes) -> None: ...
    def flush(self) -> None: ...
    def close(self) -> None: ...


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
            GENERIC_WRITE,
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
        raise DeviceError("Linux raw writes are not implemented yet.")
    if sys.platform == "darwin":
        raise DeviceError("macOS raw writes are not implemented yet.")
    raise DeviceError(f"Unsupported platform: {sys.platform}")
