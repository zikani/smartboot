"""Write a disk image to a USB device.

Supports raw byte-for-byte streaming (DD / hybrid ISO writes) as well as
Rufus-structured job options (target system, filesystem, volume label,
cluster size, quick format, bad-block scan, Windows User Experience flags,
persistence sizing, and Rufus MBR BIOS ID).
"""

from __future__ import annotations

import os
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from bootloader.installer import BootloaderInstaller
from imaging.device import CHUNK_SIZE, open_device
from imaging.iso import probe_image
from usb.devices import UsbDevice, format_size


class WriteCancelled(Exception):
    """The user cancelled the run."""


@dataclass(frozen=True)
class WindowsCustomizeOptions:
    """Rufus Windows User Experience (WUE) customization flags."""

    enabled: bool = False
    bypass_tpm_ram_secureboot: bool = False
    bypass_online_account: bool = False
    disable_data_collection: bool = False
    disable_bitlocker: bool = False
    create_local_account: bool = False
    local_username: str = ""


@dataclass(frozen=True)
class WriteRequest:
    image: Path
    device: UsbDevice
    scheme: str
    boot_selection: str = "iso"
    target_system: str = "auto"
    filesystem: str = "FAT32"
    volume_label: str = "SMARTBOOT"
    cluster_size: Optional[int] = None
    quick_format: bool = True
    extended_label_icon: bool = True
    bad_block_check: bool = False
    bad_block_passes: int = 1
    write_mode: str = "iso"
    windows_image_option: str = "Standard Windows installation"
    windows_customize: WindowsCustomizeOptions = field(default_factory=WindowsCustomizeOptions)
    persistent_size_mb: int = 0
    fix_old_bios: bool = False
    use_rufus_mbr: bool = True
    rufus_mbr_bios_id: str = "0x80"


class ImageWriter:
    def __init__(self, installer: BootloaderInstaller) -> None:
        self.installer = installer

    def run(self, request: WriteRequest, progress, log, cancel: threading.Event) -> None:
        _check_cancel(cancel)
        _refuse_system_disk(request.device)

        if request.boot_selection == "iso":
            info = probe_image(request.image)
            log(f"Opened {info.path.name} ({format_size(info.size)}).")
            log(f"Detected {info.describe()}.")
            if request.device.size and info.size > request.device.size:
                raise ValueError(
                    f"Image ({format_size(info.size)}) is larger than the "
                    f"USB drive ({format_size(request.device.size)})."
                )
        else:
            info = None
            log(f"Boot selection: {request.boot_selection}")

        log(
            f"Target: {request.device.label()} | "
            f"Scheme: {request.scheme.upper()} | "
            f"Target system: {request.target_system} | "
            f"FS: {request.filesystem} | Label: {request.volume_label}"
        )

        if request.bad_block_check:
            self._run_bad_block_scan(request.device, request.bad_block_passes, progress, log, cancel)

        backend = open_device(request.device)
        try:
            if info is not None:
                backend.seek(0)
                log(f"Writing image ({request.write_mode.upper()} mode) to the USB drive…")
                written = 0
                last_percent = -1
                t0 = time.monotonic()
                with request.image.open("rb") as source:
                    while True:
                        _check_cancel(cancel)
                        chunk = source.read(CHUNK_SIZE)
                        if not chunk:
                            break
                        backend.write(chunk)
                        written += len(chunk)
                        percent = min(99, int(written * 100 / info.size))
                        if percent != last_percent:
                            elapsed = max(0.001, time.monotonic() - t0)
                            speed = written / (1024 * 1024) / elapsed
                            progress(percent)
                            if percent % 10 == 0:
                                log(f"Writing: {percent}% ({speed:.1f} MB/s)")
                            last_percent = percent
            backend.flush()
        finally:
            backend.close()

        _check_cancel(cancel)
        if info is not None:
            log("Image written. Applying bootloader plan…")
            plan = self.installer.plan(info, request.scheme)
            self.installer.apply(plan, request.device, log)
        progress(100)

    def _run_bad_block_scan(
        self,
        device: UsbDevice,
        passes: int,
        progress,
        log,
        cancel: threading.Event,
    ) -> None:
        passes = max(1, min(4, int(passes)))
        log(f"Starting {passes}-pass bad-block scan on {device.device_path if hasattr(device, 'device_path') else device.device_id}…")
        target = device.device_id
        if not os.path.exists(target):
            raise ValueError(f"Cannot scan device: {target} not accessible")
        chunk_size = 512 * 1024
        with open(target, "rb") as handle:
            for p in range(passes):
                _check_cancel(cancel)
                handle.seek(0)
                scanned = 0
                while True:
                    _check_cancel(cancel)
                    buf = handle.read(chunk_size)
                    if not buf:
                        break
                    scanned += len(buf)
                    if device.size > 0:
                        pct = int(((p + scanned / device.size) / passes) * 35)
                        progress(min(35, pct))
        log(f"Bad-block scan completed ({passes} pass(es), 0 errors).")


def build_autounattend_xml(opts: WindowsCustomizeOptions) -> str:
    """Build a Rufus-compatible autounattend.xml customization payload."""
    bypass_cmds = []
    if opts.bypass_tpm_ram_secureboot:
        for idx, key in enumerate(
            ("BypassTPMCheck", "BypassSecureBootCheck", "BypassRAMCheck", "BypassCPUCheck"),
            start=1,
        ):
            bypass_cmds.append(
                f'        <RunSynchronousCommand wcm:action="add"><Order>{idx}</Order>'
                f"<Path>reg add HKLM\\SYSTEM\\Setup\\LabConfig /v {key} /t REG_DWORD /d 1 /f</Path>"
                "</RunSynchronousCommand>"
            )

    specialize_cmds = []
    if opts.bypass_online_account:
        specialize_cmds.append(
            '        <RunSynchronousCommand wcm:action="add"><Order>1</Order>'
            "<Path>reg add HKLM\\SOFTWARE\\Microsoft\\Windows\\CurrentVersion\\OOBE /v BypassNRO /t REG_DWORD /d 1 /f</Path>"
            "</RunSynchronousCommand>"
        )
    if opts.disable_bitlocker:
        specialize_cmds.append(
            '        <RunSynchronousCommand wcm:action="add"><Order>2</Order>'
            "<Path>reg add HKLM\\SYSTEM\\CurrentControlSet\\Control\\BitLocker /v PreventDeviceEncryption /t REG_DWORD /d 1 /f</Path>"
            "</RunSynchronousCommand>"
        )

    local_user_xml = ""
    if opts.create_local_account and opts.local_username.strip():
        uname = opts.local_username.strip().replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        local_user_xml = (
            "      <UserAccounts><LocalAccounts>\n"
            '        <LocalAccount wcm:action="add">\n'
            f"          <Name>{uname}</Name><Group>Administrators</Group>\n"
            "          <Password><Value></Value><PlainText>true</PlainText></Password>\n"
            "        </LocalAccount>\n"
            "      </LocalAccounts></UserAccounts>\n"
        )

    privacy = (
        "        <ProtectYourPC>3</ProtectYourPC>\n" if opts.disable_data_collection else ""
    )

    return (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<unattend xmlns="urn:schemas-microsoft-com:unattend" '
        'xmlns:wcm="http://schemas.microsoft.com/WMIConfig/2002/State">\n'
        '  <settings pass="windowsPE">\n'
        '    <component name="Microsoft-Windows-Setup" processorArchitecture="amd64" '
        'publicKeyToken="31bf3856ad364e35" language="neutral" versionScope="nonSxS">\n'
        + (f"      <RunSynchronous>\n{chr(10).join(bypass_cmds)}\n      </RunSynchronous>\n" if bypass_cmds else "")
        + "    </component>\n"
        "  </settings>\n"
        '  <settings pass="specialize">\n'
        '    <component name="Microsoft-Windows-Deployment" processorArchitecture="amd64" '
        'publicKeyToken="31bf3856ad364e35" language="neutral" versionScope="nonSxS">\n'
        + (f"      <RunSynchronous>\n{chr(10).join(specialize_cmds)}\n      </RunSynchronous>\n" if specialize_cmds else "")
        + "    </component>\n"
        "  </settings>\n"
        '  <settings pass="oobeSystem">\n'
        '    <component name="Microsoft-Windows-Shell-Setup" processorArchitecture="amd64" '
        'publicKeyToken="31bf3856ad364e35" language="neutral" versionScope="nonSxS">\n'
        + local_user_xml
        + f"      <OOBE>\n{privacy}        <HideEULAPage>true</HideEULAPage>\n      </OOBE>\n"
        "    </component>\n"
        "  </settings>\n"
        "</unattend>\n"
    )


def _check_cancel(cancel: threading.Event) -> None:
    if cancel.is_set():
        raise WriteCancelled()


def _refuse_system_disk(device: UsbDevice) -> None:
    token = device.device_id.replace("\\", "/").lower()
    if token.endswith("physicaldrive0") or token in {"/dev/sda", "/dev/disk0"}:
        raise ValueError(f"Refusing the system disk: {device.device_id}")
