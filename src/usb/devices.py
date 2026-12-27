"""Cross-platform listing of removable USB disks."""

from __future__ import annotations

import json
import plistlib
import subprocess
import sys
from dataclasses import dataclass


class UsbQueryError(RuntimeError):
    """The platform could not be asked which USB disks are attached."""


@dataclass(frozen=True)
class UsbDevice:
    """A removable disk the user can select as a target."""

    device_id: str
    description: str
    size: int
    model: str = ""
    vendor: str = ""
    serial: str = ""
    bus_type: str = ""
    removable: bool = True

    def label(self) -> str:
        return f"{self.description} — {format_size(self.size)} — {self.device_id}"

    def confirmation_token(self) -> str:
        """Short exact device identifier the user must type before destructive writes."""
        raw = (self.device_id or "").strip().rstrip("\\/")
        if not raw:
            return "CONFIRM"
        # Windows \\.\PhysicalDrive2 -> PhysicalDrive2; Linux /dev/sdb -> sdb
        if "\\" in raw:
            return raw.rsplit("\\", 1)[-1]
        if "/" in raw:
            return raw.rsplit("/", 1)[-1]
        return raw

    def detail_summary(self) -> str:
        """Multi-line diagnostic identity string for tooltips, logs, and confirmation cards."""
        model_text = " ".join(part for part in (self.vendor.strip(), (self.model or self.description).strip()) if part)
        serial_text = self.serial.strip() or "Unavailable"
        bus_text = self.bus_type.strip().upper() or "Unknown"
        rem_text = "Yes (Removable)" if self.removable else "No (Fixed / USB HDD)"
        return (
            f"Device ID: {self.device_id}\n"
            f"Model: {model_text or 'USB drive'}\n"
            f"Serial: {serial_text}\n"
            f"Bus: {bus_text}\n"
            f"Size: {format_size(self.size)} ({self.size:,} bytes)\n"
            f"Removable: {rem_text}"
        )


def format_size(size: int) -> str:
    if size <= 0:
        return "unknown size"
    gib = size / (1024 ** 3)
    if gib >= 1:
        return f"{gib:.1f} GB"
    return f"{size / (1024 ** 2):.0f} MB"


def list_usb_devices(include_usb_hdd: bool = False) -> list[UsbDevice]:
    """Return USB disks. System disks are not included."""
    if sys.platform == "win32":
        return _windows_devices(include_usb_hdd=include_usb_hdd)
    if sys.platform == "darwin":
        return _darwin_devices(include_usb_hdd=include_usb_hdd)
    if sys.platform.startswith("linux"):
        return _linux_devices(include_usb_hdd=include_usb_hdd)
    raise UsbQueryError(f"Unsupported platform: {sys.platform}")


def _run(args: list[str], *, binary: bool = False) -> str | bytes:
    kwargs: dict = {
        "timeout": 20,
        "stderr": subprocess.STDOUT,
    }
    if sys.platform == "win32":
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    if not binary:
        kwargs["text"] = True
        kwargs["encoding"] = "utf-8"
        kwargs["errors"] = "replace"
    try:
        return subprocess.check_output(args, **kwargs)
    except FileNotFoundError as exc:
        raise UsbQueryError(f"Command not found: {args[0]}") from exc
    except subprocess.TimeoutExpired as exc:
        raise UsbQueryError(f"Timed out while running {args[0]}") from exc
    except subprocess.CalledProcessError as exc:
        detail = exc.output
        if isinstance(detail, bytes):
            detail = detail.decode("utf-8", "replace")
        detail = (detail or "").strip()
        message = f"{args[0]} failed"
        if detail:
            message = f"{message}: {detail.splitlines()[-1]}"
        raise UsbQueryError(message) from exc


def _windows_devices(include_usb_hdd: bool = False) -> list[UsbDevice]:
    filter_expr = (
        "$_.InterfaceType -eq 'USB' -or $_.PNPDeviceID -like 'USB*'"
        if include_usb_hdd
        else "($_.InterfaceType -eq 'USB' -or $_.PNPDeviceID -like 'USB*') -and $_.MediaType -match 'Removable'"
    )
    script = (
        "Get-CimInstance Win32_DiskDrive | "
        f"Where-Object {{ {filter_expr} }} | "
        "Select-Object DeviceID, Model, Manufacturer, SerialNumber, InterfaceType, MediaType, Size | "
        "ConvertTo-Json -Compress"
    )
    raw = str(_run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script])).strip()
    if not raw:
        return []
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise UsbQueryError("Windows returned an unreadable disk list") from exc
    from imaging.safety import is_system_disk

    rows = payload if isinstance(payload, list) else [payload]
    devices: list[UsbDevice] = []
    for row in rows:
        device_id = str(row.get("DeviceID") or "").strip()
        if not device_id or is_system_disk(device_id, platform_override="win32"):
            continue
        model = str(row.get("Model") or "USB drive").strip()
        vendor = str(row.get("Manufacturer") or "").strip()
        serial = str(row.get("SerialNumber") or "").strip()
        bus_type = str(row.get("InterfaceType") or "USB").strip()
        media_type = str(row.get("MediaType") or "").strip()
        removable = "removable" in media_type.lower() if media_type else False
        devices.append(
            UsbDevice(
                device_id,
                model,
                _as_int(row.get("Size")),
                model=model,
                vendor=vendor,
                serial=serial,
                bus_type=bus_type,
                removable=removable,
            )
        )
    return devices


def _linux_devices(include_usb_hdd: bool = False) -> list[UsbDevice]:
    from imaging.safety import is_system_disk

    raw = str(
        _run(
            [
                "lsblk",
                "-J",
                "-b",
                "-o",
                "NAME,PATH,SIZE,TYPE,TRAN,RM,MODEL,VENDOR,SERIAL",
            ]
        )
    )
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise UsbQueryError("lsblk returned an unreadable disk list") from exc
    devices: list[UsbDevice] = []
    for row in payload.get("blockdevices") or []:
        if row.get("type") != "disk":
            continue
        removable = bool(row.get("rm"))
        tran = str(row.get("tran") or "").strip()
        usb = tran.lower() == "usb"
        if include_usb_hdd:
            if not (removable or usb):
                continue
        else:
            if not removable:
                continue
        device_id = str(row.get("path") or "")
        if not device_id or is_system_disk(device_id, platform_override="linux"):
            continue
        model_raw = str(row.get("model") or "").strip()
        vendor = str(row.get("vendor") or "").strip()
        serial = str(row.get("serial") or "").strip()
        description = model_raw or str(row.get("name") or "USB drive").strip()
        devices.append(
            UsbDevice(
                device_id,
                description,
                _as_int(row.get("size")),
                model=model_raw or description,
                vendor=vendor,
                serial=serial,
                bus_type=tran or ("usb" if usb else ""),
                removable=removable,
            )
        )
    return devices


def _darwin_devices(include_usb_hdd: bool = False) -> list[UsbDevice]:
    from imaging.safety import is_system_disk

    args = ["diskutil", "list", "-plist"] if include_usb_hdd else ["diskutil", "list", "-plist", "external"]
    raw = _run(args, binary=True)
    if not isinstance(raw, bytes):
        raw = raw.encode("utf-8")
    try:
        payload = plistlib.loads(raw)
    except Exception as exc:
        raise UsbQueryError("diskutil returned an unreadable disk list") from exc
    devices: list[UsbDevice] = []
    for row in payload.get("AllDisksAndPartitions") or []:
        identifier = str(row.get("DeviceIdentifier") or "")
        if not identifier:
            continue
        dev_path = f"/dev/{identifier}"
        if is_system_disk(dev_path, platform_override="darwin"):
            continue
        name = str(row.get("VolumeName") or identifier)
        devices.append(
            UsbDevice(
                dev_path,
                name,
                _as_int(row.get("Size")),
                model=name,
                bus_type="external" if not include_usb_hdd else "disk",
                removable=True,
            )
        )
    return devices


def _as_int(value: object) -> int:
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0
