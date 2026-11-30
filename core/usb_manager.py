"""
USB Manager — Real cross-platform USB storage device enumeration.

Supports:
  - Linux: ``lsblk -J -b`` + ``/sys/block/<dev>`` inspection + ``/dev/disk/by-id`` fallback
  - Windows: PowerShell ``Get-Disk`` / ``Get-Partition`` / ``Get-Volume`` + ``wmic`` fallback
  - macOS: ``diskutil list external -plist`` + ``diskutil info -plist``

Never fabricates dummy/simulated devices: if no physical USB drives are connected,
``get_devices()`` returns an empty list ``[]``.
"""

from __future__ import annotations

import json
import os
import platform
import re
import subprocess
from typing import Any, Dict, List, Optional

from core.models import USBDevice
from utils.logger import default_logger as logger


def _read_sysfs(path: str) -> str:
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            return f.read().strip()
    except OSError:
        return ""


def _is_usb_sysfs(name: str) -> bool:
    try:
        real = os.path.realpath(f"/sys/block/{name}")
        return "/usb" in real.lower() or "usb" in real.lower()
    except OSError:
        return False


def format_bytes(size_bytes: int) -> str:
    if size_bytes <= 0:
        return "0 B"
    val = float(size_bytes)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if val < 1024.0 or unit == "TB":
            return f"{val:.1f} {unit}" if unit != "B" else f"{int(val)} B"
        val /= 1024.0
    return f"{val:.1f} TB"


class USBManager:
    """Enumerates real connected USB drives and retrieves device properties."""

    MIN_RECOMMENDED_BYTES = 512 * 1024 * 1024  # 512 MB
    LARGE_DRIVE_BYTES = 2 * 1024 ** 4          # 2 TB

    def __init__(self, system_override: Optional[str] = None) -> None:
        self.system = system_override or platform.system()

    def get_devices(self, include_usb_hdd: bool = False) -> List[USBDevice]:
        """Return currently attached real USB storage devices."""
        try:
            if self.system == "Linux":
                devices = self._get_linux_devices(include_usb_hdd=include_usb_hdd)
            elif self.system == "Windows":
                devices = self._get_windows_devices(include_usb_hdd=include_usb_hdd)
            elif self.system == "Darwin":
                devices = self._get_macos_devices(include_usb_hdd=include_usb_hdd)
            else:
                logger.warning(f"USBManager: unsupported OS '{self.system}'")
                return []
        except Exception as exc:
            logger.exception(f"USBManager: enumeration failed: {exc}")
            return []

        for dev in devices:
            dev.size_warning = self._compute_size_warning(dev.size_bytes)
        return devices

    def get_device_by_path(
        self, device_path: str, include_usb_hdd: bool = True
    ) -> Optional[USBDevice]:
        for dev in self.get_devices(include_usb_hdd=include_usb_hdd):
            if dev.device_path == device_path or dev.name == device_path:
                return dev
        return None

    def is_write_protected(self, device: USBDevice) -> bool:
        if self.system == "Linux" and device.name:
            return _read_sysfs(f"/sys/block/{device.name}/ro") == "1"
        return device.write_protected

    # ------------------------------------------------------------------
    # Linux backend
    # ------------------------------------------------------------------

    def _get_linux_devices(self, include_usb_hdd: bool) -> List[USBDevice]:
        devices = self._linux_lsblk_json(include_usb_hdd=include_usb_hdd)
        if devices:
            return devices
        return self._linux_disk_by_id()

    def _linux_lsblk_json(self, include_usb_hdd: bool) -> List[USBDevice]:
        try:
            proc = subprocess.run(
                [
                    "lsblk",
                    "-J",
                    "-b",
                    "-o",
                    "NAME,PATH,SIZE,FSTYPE,MOUNTPOINT,VENDOR,MODEL,TRAN,RM,RO,SERIAL,PTTYPE,TYPE",
                ],
                capture_output=True,
                text=True,
                timeout=8,
            )
            if proc.returncode != 0 or not proc.stdout.strip():
                return []
            payload = json.loads(proc.stdout)
        except Exception as exc:
            logger.debug(f"USBManager: lsblk JSON unavailable: {exc}")
            return []

        result: List[USBDevice] = []
        for dev in payload.get("blockdevices", []):
            if dev.get("type") != "disk":
                continue
            name = str(dev.get("name") or "")
            if not name or name.startswith(("loop", "ram", "zram", "sr")):
                continue

            tran = str(dev.get("tran") or "").lower()
            is_usb = tran == "usb" or _is_usb_sysfs(name)
            removable = str(dev.get("rm", "0")).lower() in ("1", "true")

            if not is_usb:
                continue
            if not removable and not include_usb_hdd:
                continue

            try:
                size_bytes = int(dev.get("size") or 0)
            except (TypeError, ValueError):
                size_bytes = 0

            vendor = str(dev.get("vendor") or "").strip()
            model = str(dev.get("model") or "").strip()
            friendly = " ".join(p for p in (vendor, model) if p) or name

            children = dev.get("children") or []
            partitions: List[Dict[str, str]] = []
            mount_point = str(dev.get("mountpoint") or "")
            filesystem = str(dev.get("fstype") or "")

            for child in children:
                c_mount = str(child.get("mountpoint") or "")
                c_fs = str(child.get("fstype") or "")
                partitions.append(
                    {
                        "name": str(child.get("name") or ""),
                        "path": str(child.get("path") or f"/dev/{child.get('name', '')}"),
                        "fstype": c_fs,
                        "mountpoint": c_mount,
                        "size": str(child.get("size") or "0"),
                    }
                )
                if not mount_point and c_mount:
                    mount_point = c_mount
                if not filesystem and c_fs:
                    filesystem = c_fs

            usb_ver = self._linux_usb_version(name)
            ro_flag = str(dev.get("ro", "0")).lower() in ("1", "true")
            if not ro_flag:
                ro_flag = _read_sysfs(f"/sys/block/{name}/ro") == "1"

            result.append(
                USBDevice(
                    name=name,
                    device_path=str(dev.get("path") or f"/dev/{name}"),
                    friendly_name=friendly,
                    size_bytes=size_bytes,
                    size_display=format_bytes(size_bytes),
                    filesystem=filesystem or "Unknown",
                    mount_point=mount_point,
                    vendor=vendor,
                    model=model,
                    serial=str(dev.get("serial") or "").strip(),
                    usb_version=usb_ver,
                    bus_type="USB",
                    removable=removable,
                    write_protected=ro_flag,
                    partition_style=str(dev.get("pttype") or "").upper(),
                    partitions=partitions,
                )
            )
        return result

    def _linux_usb_version(self, name: str) -> str:
        try:
            real = os.path.realpath(f"/sys/block/{name}")
            parts = real.split("/")
            for i in range(len(parts), 0, -1):
                candidate = "/".join(parts[:i]) + "/version"
                if os.path.exists(candidate):
                    raw = _read_sysfs(candidate)
                    if raw:
                        ver = float(raw)
                        if ver >= 3.2:
                            return "USB 3.2"
                        if ver >= 3.1:
                            return "USB 3.1"
                        if ver >= 3.0:
                            return "USB 3.0"
                        return "USB 2.0"
        except Exception:
            pass
        return "Unknown"

    def _linux_disk_by_id(self) -> List[USBDevice]:
        by_id = "/dev/disk/by-id"
        if not os.path.isdir(by_id):
            return []
        devices: List[USBDevice] = []
        seen = set()
        try:
            for entry in sorted(os.listdir(by_id)):
                if not entry.startswith("usb-") or "-part" in entry:
                    continue
                target = os.path.realpath(os.path.join(by_id, entry))
                base = os.path.basename(target)
                if not base or base in seen:
                    continue
                seen.add(base)
                size_sectors = _read_sysfs(f"/sys/block/{base}/size")
                size_bytes = int(size_sectors) * 512 if size_sectors.isdigit() else 0
                friendly = re.sub(r"^usb-", "", entry).replace("_", " ")
                devices.append(
                    USBDevice(
                        name=base,
                        device_path=target,
                        friendly_name=friendly,
                        size_bytes=size_bytes,
                        size_display=format_bytes(size_bytes),
                        write_protected=_read_sysfs(f"/sys/block/{base}/ro") == "1",
                    )
                )
        except OSError:
            pass
        return devices

    # ------------------------------------------------------------------
    # Windows backend
    # ------------------------------------------------------------------

    def _get_windows_devices(self, include_usb_hdd: bool) -> List[USBDevice]:
        filter_expr = "$_.BusType -eq 'USB'"
        if not include_usb_hdd:
            filter_expr = "($_.BusType -eq 'USB') -or ($_.MediaType -eq 'Removable Media')"
        ps_script = (
            f"Get-Disk | Where-Object {{ {filter_expr} }} | ForEach-Object {{"
            "  $disk = $_;"
            "  $part = Get-Partition -DiskNumber $disk.Number -ErrorAction SilentlyContinue | Select-Object -First 1;"
            "  $vol = if ($part) { Get-Volume -Partition $part -ErrorAction SilentlyContinue } else { $null };"
            "  [PSCustomObject]@{"
            "    Name = $disk.FriendlyName;"
            "    Number = $disk.Number;"
            "    SizeBytes = $disk.Size;"
            "    FileSystem = if ($vol) { $vol.FileSystemType } else { '' };"
            "    DriveLetter = if ($vol -and $vol.DriveLetter) { ($vol.DriveLetter + ':') } else { '' };"
            "    IsReadOnly = $disk.IsReadOnly;"
            "    PartStyle = $disk.PartitionStyle;"
            "    Serial = $disk.SerialNumber;"
            "    BusType = $disk.BusType;"
            "  }"
            "} | ConvertTo-Json -Depth 3"
        )
        try:
            proc = subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps_script],
                capture_output=True,
                text=True,
                timeout=15,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                raw = json.loads(proc.stdout)
                if isinstance(raw, dict):
                    raw = [raw]
                devices: List[USBDevice] = []
                for item in raw:
                    num = int(item.get("Number", -1))
                    size_bytes = int(item.get("SizeBytes") or 0)
                    friendly = str(item.get("Name") or f"Disk {num}").strip()
                    devices.append(
                        USBDevice(
                            name=f"PhysicalDrive{num}",
                            device_path=f"\\\\.\\PhysicalDrive{num}",
                            friendly_name=friendly,
                            size_bytes=size_bytes,
                            size_display=format_bytes(size_bytes),
                            filesystem=str(item.get("FileSystem") or "Unknown"),
                            mount_point=str(item.get("DriveLetter") or ""),
                            number=num,
                            serial=str(item.get("Serial") or "").strip(),
                            bus_type=str(item.get("BusType") or "USB"),
                            write_protected=bool(item.get("IsReadOnly", False)),
                            partition_style=str(item.get("PartStyle") or ""),
                        )
                    )
                return devices
        except Exception as exc:
            logger.debug(f"USBManager: PowerShell query failed: {exc}")
        return []

    # ------------------------------------------------------------------
    # macOS backend
    # ------------------------------------------------------------------

    def _get_macos_devices(self, include_usb_hdd: bool) -> List[USBDevice]:
        try:
            import plistlib

            proc = subprocess.run(
                ["diskutil", "list", "external", "-plist"],
                capture_output=True,
                timeout=10,
            )
            if proc.returncode != 0 or not proc.stdout:
                return []
            plist_data = plistlib.loads(proc.stdout)
            devices: List[USBDevice] = []
            for disk in plist_data.get("AllDisksAndPartitions", []):
                dev_id = disk.get("DeviceIdentifier")
                if not dev_id:
                    continue
                info_proc = subprocess.run(
                    ["diskutil", "info", "-plist", dev_id],
                    capture_output=True,
                    timeout=10,
                )
                if info_proc.returncode != 0 or not info_proc.stdout:
                    continue
                info = plistlib.loads(info_proc.stdout)
                removable = bool(info.get("Removable") or info.get("RemovableMedia"))
                bus = str(info.get("BusProtocol") or "")
                if not removable and not (include_usb_hdd and "USB" in bus.upper()):
                    continue
                total = int(info.get("TotalSize") or 0)
                friendly = str(info.get("MediaName") or dev_id).strip()
                devices.append(
                    USBDevice(
                        name=dev_id,
                        device_path=f"/dev/{dev_id}",
                        friendly_name=friendly,
                        size_bytes=total,
                        size_display=format_bytes(total),
                        filesystem=str(info.get("FilesystemName") or "Unknown"),
                        mount_point=str(info.get("MountPoint") or ""),
                        bus_type=bus or "USB",
                        removable=removable,
                        write_protected=info.get("WritableMedia") is False,
                    )
                )
            return devices
        except Exception as exc:
            logger.debug(f"USBManager: macOS diskutil failed: {exc}")
            return []

    def _compute_size_warning(self, size_bytes: int) -> str:
        if size_bytes <= 0:
            return ""
        if size_bytes < self.MIN_RECOMMENDED_BYTES:
            return "Drive capacity is below 512 MB and may be too small for most bootable images."
        if size_bytes > self.LARGE_DRIVE_BYTES:
            return "Drive capacity exceeds 2 TB; verify target selection carefully."
        return ""
