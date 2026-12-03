"""Write and customize USB bootable media (DD streaming, compressed streams, ISO extraction,
Windows User Experience autounattend.xml, Windows To Go, WIM splitting, and verification).
"""

from __future__ import annotations

import hashlib
import locale
import os
import shutil
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

from bootloader.installer import BootloaderInstaller
from imaging.compressed import is_compressed_image, open_image_stream
from imaging.device import CHUNK_SIZE, detect_device_locks, open_device
from imaging.formatter import DiskFormatter
from imaging.iso import ImageKind, extract_iso_python, probe_image
from resources import load_text_resource
from usb.devices import UsbDevice, format_size

FAT32_MAX_FILE = 4 * 1024 * 1024 * 1024 - 1


class WriteCancelled(Exception):
    """The user cancelled the run."""


@dataclass(frozen=True)
class WindowsCustomizeOptions:
    """SmartBoot Windows User Experience (WUE) customization flags."""

    enabled: bool = False
    bypass_tpm_ram_secureboot: bool = False
    bypass_online_account: bool = False
    disable_data_collection: bool = False
    disable_bitlocker: bool = False
    create_local_account: bool = False
    local_username: str = ""
    same_region: bool = False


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
    use_smartboot_mbr: bool = True
    smartboot_mbr_bios_id: str = "0x80"
    verify_after_write: bool = False
    uefi_ntfs_helper: bool = False
    force_zero_wipe: bool = False


class ImageWriter:
    def __init__(self, installer: BootloaderInstaller, formatter: Optional[DiskFormatter] = None) -> None:
        self.installer = installer
        self.formatter = formatter or DiskFormatter()

    def run(self, request: WriteRequest, progress, log, cancel: threading.Event) -> None:
        _check_cancel(cancel)
        _refuse_system_disk(request.device)

        info = None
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
            log(f"Boot selection: {request.boot_selection}")

        log(
            f"Target: {request.device.label()} | Scheme: {request.scheme.upper()} | "
            f"Target: {request.target_system} | FS: {request.filesystem} | Label: {request.volume_label}"
        )

        if request.bad_block_check:
            self._run_bad_block_scan(request.device, request.bad_block_passes, progress, log, cancel)

        if request.force_zero_wipe:
            if zero_mbr_gpt_sectors(request.device, log):
                progress(5)

        locks = detect_device_locks(request.device)
        if locks:
            log(f"Notice — processes holding handles on target: {'; '.join(locks)}")

        use_raw_dd = (
            request.boot_selection == "iso"
            and info is not None
            and (request.write_mode == "dd" or info.kind is ImageKind.RAW or is_compressed_image(request.image))
        )

        if use_raw_dd and info is not None:
            self._write_raw_dd(request, info.size, progress, log, cancel)
            if info is not None:
                plan = self.installer.plan(info, request.scheme)
                self.installer.apply(plan, request.device, log)
        else:
            self._write_filesystem_mode(request, info, progress, log, cancel)

        progress(100)

    def _write_raw_dd(
        self,
        request: WriteRequest,
        expected_size: int,
        progress: Callable[[int], None],
        log: Callable[[str], None],
        cancel: threading.Event,
    ) -> None:
        backend = open_device(request.device)
        written = 0
        try:
            backend.seek(0)
            log(f"Writing raw DD image ({request.image.name}) to USB drive…")
            last_percent = -1
            t0 = time.monotonic()
            with open_image_stream(request.image) as (source, stream_size):
                total = stream_size or expected_size
                while True:
                    _check_cancel(cancel)
                    chunk = source.read(CHUNK_SIZE)
                    if not chunk:
                        break
                    backend.write(chunk)
                    written += len(chunk)
                    if total > 0:
                        percent = min(98, int(written * 100 / total))
                        if percent != last_percent:
                            elapsed = max(0.001, time.monotonic() - t0)
                            speed = written / (1024 * 1024) / elapsed
                            progress(percent)
                            if percent % 10 == 0:
                                log(f"DD write: {percent}% ({speed:.1f} MB/s)")
                            last_percent = percent
            backend.flush()

            if request.verify_after_write and not is_compressed_image(request.image):
                _check_cancel(cancel)
                log("Verifying raw DD sectors against source image…")
                backend.seek(0)
                verified = 0
                with request.image.open("rb") as orig:
                    while verified < written:
                        _check_cancel(cancel)
                        to_read = min(CHUNK_SIZE, written - verified)
                        src_b = orig.read(to_read)
                        dst_b = backend.read(len(src_b))
                        if src_b != dst_b:
                            raise ValueError(f"DD verification mismatch near offset {verified}")
                        verified += len(src_b)
                log("DD sector verification passed.")
        finally:
            backend.close()

    def _write_filesystem_mode(
        self,
        request: WriteRequest,
        info,
        progress: Callable[[int], None],
        log: Callable[[str], None],
        cancel: threading.Event,
    ) -> None:
        resolved_scheme = "gpt" if (request.scheme == "auto" and info and info.has_efi and not info.has_eltorito) else request.scheme
        if resolved_scheme == "auto":
            resolved_scheme = "gpt" if (info and info.looks_like_windows and info.has_efi) else "mbr"

        progress(25)
        mount_dir = self.formatter.format_device(
            device=request.device,
            scheme=resolved_scheme,
            filesystem=request.filesystem,
            volume_label=request.volume_label,
            cluster_size=request.cluster_size,
            quick_format=request.quick_format,
            extended_label_icon=request.extended_label_icon,
            persistent_size_mb=request.persistent_size_mb,
            persistence_label=info.persistence_label if info else "writable",
            fix_old_bios=request.fix_old_bios,
            uefi_ntfs_helper=request.uefi_ntfs_helper,
            log=log,
        )
        try:
            _check_cancel(cancel)
            if request.boot_selection == "iso" and info is not None:
                if request.windows_image_option == "Windows To Go":
                    self._deploy_windows_to_go(request.image, mount_dir, progress, log, cancel)
                else:
                    self._extract_iso_to_mount(request.image, mount_dir, progress, log, cancel)
                    if request.filesystem in ("FAT32", "Large FAT32"):
                        self._split_large_wim_if_needed(mount_dir, log)

                if request.windows_customize.enabled:
                    xml_path = mount_dir / "autounattend.xml"
                    xml_path.write_text(build_autounattend_xml(request.windows_customize), encoding="utf-8")
                    log("Wrote Windows User Experience autounattend.xml.")
                    if request.windows_customize.bypass_tpm_ram_secureboot:
                        cmd_txt = load_text_resource("setup", "in_place_bypass.cmd")
                        if cmd_txt:
                            (mount_dir / "SmartBoot_InPlace_Upgrade.cmd").write_text(cmd_txt, encoding="utf-8")

            _check_cancel(cancel)
            progress(88)
            self.installer.install(
                device=request.device,
                mount_dir=mount_dir,
                boot_selection=request.boot_selection,
                scheme=resolved_scheme,
                use_smartboot_mbr=request.use_smartboot_mbr,
                smartboot_mbr_bios_id=request.smartboot_mbr_bios_id,
                log=log,
            )

            if request.verify_after_write:
                _check_cancel(cancel)
                count, total_b = verify_written_tree(mount_dir, cancel.is_set)
                log(f"Verified {count} files ({format_size(total_b)}) on target volume.")
        finally:
            if os.name == "posix" and os.path.ismount(str(mount_dir)):
                subprocess.run(["sync"], capture_output=True, timeout=30)
                subprocess.run(["umount", str(mount_dir)], capture_output=True, timeout=20)
                shutil.rmtree(mount_dir, ignore_errors=True)

    def _extract_iso_to_mount(
        self,
        iso_path: Path,
        mount_dir: Path,
        progress: Callable[[int], None],
        log: Callable[[str], None],
        cancel: threading.Event,
    ) -> None:
        seven_z = shutil.which("7z") or shutil.which("7zz")
        bsdtar = shutil.which("bsdtar")
        if seven_z:
            log("Extracting ISO files using 7z…")
            proc = subprocess.run(
                [seven_z, "x", "-y", f"-o{mount_dir}", str(iso_path)],
                capture_output=True,
                text=True,
                timeout=3600,
            )
            if proc.returncode != 0:
                raise RuntimeError(f"7z extraction failed: {proc.stderr.strip()}")
            progress(82)
            return
        if bsdtar:
            log("Extracting ISO files using bsdtar…")
            proc = subprocess.run(
                [bsdtar, "-xf", str(iso_path), "-C", str(mount_dir)],
                capture_output=True,
                text=True,
                timeout=3600,
            )
            if proc.returncode != 0:
                raise RuntimeError(f"bsdtar extraction failed: {proc.stderr.strip()}")
            progress(82)
            return

        log("Extracting ISO files via built-in pure-Python ISO9660/Joliet reader…")
        ok, msg = extract_iso_python(
            iso_path,
            mount_dir,
            progress_cb=lambda pct, _: progress(30 + int(pct * 0.5)),
            cancel_check=cancel.is_set,
        )
        if not ok:
            raise RuntimeError(msg)
        log(msg)

    def _deploy_windows_to_go(
        self,
        iso_path: Path,
        mount_dir: Path,
        progress: Callable[[int], None],
        log: Callable[[str], None],
        cancel: threading.Event,
    ) -> None:
        tmp_dir = Path(tempfile.mkdtemp(prefix="smartboot_wtg_"))
        try:
            self._extract_iso_to_mount(iso_path, tmp_dir, progress, log, cancel)
            wim = next(
                (p for p in tmp_dir.rglob("*") if p.is_file() and p.name.lower() in ("install.wim", "install.esd")),
                None,
            )
            if wim is None:
                raise RuntimeError("Windows To Go requires install.wim or install.esd inside the ISO.")
            wimlib = shutil.which("wimlib-imagex") or shutil.which("wimapply")
            dism = shutil.which("dism") or shutil.which("dism.exe")
            if wimlib:
                log(f"Applying Windows To Go image via {os.path.basename(wimlib)}…")
                proc = subprocess.run([wimlib, "apply", str(wim), "1", str(mount_dir)], capture_output=True, text=True, timeout=3600)
                if proc.returncode != 0:
                    raise RuntimeError(f"wimlib-imagex apply failed: {proc.stderr.strip()}")
            elif dism:
                log("Applying Windows To Go image via DISM…")
                proc = subprocess.run(
                    [dism, "/Apply-Image", f"/ImageFile:{wim}", "/Index:1", f"/ApplyDir:{mount_dir}"],
                    capture_output=True,
                    text=True,
                    timeout=3600,
                )
                if proc.returncode != 0:
                    raise RuntimeError(f"DISM failed: {proc.stderr.strip() or proc.stdout.strip()}")
            else:
                raise RuntimeError("Windows To Go requires 'wimlib-imagex' or 'dism.exe'.")

            write_wtg_san_policy(mount_dir)
            bcdboot = shutil.which("bcdboot") or shutil.which("bcdboot.exe")
            win_dir = mount_dir / "Windows"
            if bcdboot and win_dir.is_dir():
                subprocess.run([bcdboot, str(win_dir), "/s", str(mount_dir), "/f", "ALL"], capture_output=True, timeout=60)
            log("Configured Windows To Go + offline SAN policy (SanPolicy=4).")
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    @staticmethod
    def _split_large_wim_if_needed(mount_dir: Path, log: Callable[[str], None]) -> None:
        for wim in mount_dir.rglob("*"):
            if wim.is_file() and wim.name.lower() == "install.wim" and wim.stat().st_size > FAT32_MAX_FILE:
                swm = wim.with_suffix(".swm")
                wimlib = shutil.which("wimlib-imagex") or shutil.which("wimsplit")
                dism = shutil.which("dism") or shutil.which("dism.exe")
                if wimlib:
                    proc = subprocess.run([wimlib, "split", str(wim), str(swm), "3800"], capture_output=True, text=True, timeout=1800)
                    if proc.returncode == 0:
                        wim.unlink()
                        log("Split >4 GiB install.wim into FAT32-compatible .swm parts.")
                elif dism:
                    proc = subprocess.run(
                        [dism, "/Split-Image", f"/ImageFile:{wim}", f"/SWMFile:{swm}", "/FileSize:3800"],
                        capture_output=True,
                        text=True,
                        timeout=1800,
                    )
                    if proc.returncode == 0:
                        wim.unlink()
                        log("Split >4 GiB install.wim via DISM.")

    def _run_bad_block_scan(
        self,
        device: UsbDevice,
        passes: int,
        progress: Callable[[int], None],
        log: Callable[[str], None],
        cancel: threading.Event,
    ) -> None:
        patterns = (0x00, 0xFF, 0x55, 0xAA)
        passes = max(1, min(4, int(passes)))
        target = device.device_id
        if not os.path.exists(target):
            raise ValueError(f"Cannot scan device: {target} not accessible")

        chunk_size = 512 * 1024
        bad_blocks = 0

        # Prefer read-write pattern test (write pattern -> fsync -> read back -> verify)
        try:
            fd = os.open(target, os.O_RDWR)
            writable = True
        except OSError:
            fd = os.open(target, os.O_RDONLY)
            writable = False

        mode_label = "write-read-verify" if writable else "read-only verify"
        log(f"Running {passes}-pass bad-block {mode_label} scan on {target}…")

        try:
            total_size = device.size or os.lseek(fd, 0, os.SEEK_END)
            for p in range(passes):
                _check_cancel(cancel)
                pattern_byte = patterns[p % len(patterns)]
                os.lseek(fd, 0, os.SEEK_SET)
                offset = 0
                while True:
                    _check_cancel(cancel)
                    if total_size > 0 and offset >= total_size:
                        break
                    to_check = chunk_size if total_size <= 0 else min(chunk_size, total_size - offset)
                    if to_check <= 0:
                        break

                    if writable:
                        expected = bytes([pattern_byte]) * to_check
                        os.lseek(fd, offset, os.SEEK_SET)
                        written = os.write(fd, expected)
                        if written <= 0:
                            break
                        os.fsync(fd)
                        os.lseek(fd, offset, os.SEEK_SET)
                        actual = os.read(fd, written)
                        if actual != expected[: len(actual)]:
                            bad_blocks += 1
                            raise ValueError(
                                f"Bad block detected on {target} at offset {offset} (pass {p + 1}, pattern 0x{pattern_byte:02X})."
                            )
                        step = written
                    else:
                        actual = os.read(fd, to_check)
                        if not actual:
                            break
                        step = len(actual)

                    offset += step
                    if total_size > 0:
                        pct = int(((p + offset / total_size) / passes) * 25)
                        progress(min(25, pct))
        finally:
            os.close(fd)

        log(f"Bad-block {mode_label} scan passed ({passes} pass(es), {bad_blocks} bad block(s)).")


def write_wtg_san_policy(mount_dir: Path) -> Path:
    """Write SmartBoot SAN policy preventing internal disks from auto-mounting."""
    panther_dir = mount_dir / "Windows" / "System32" / "Sysprep"
    panther_dir.mkdir(parents=True, exist_ok=True)
    san_xml = panther_dir / "san_policy.xml"
    san_xml.write_text(
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<unattend xmlns="urn:schemas-microsoft-com:unattend">\n'
        '  <settings pass="offlineServicing">\n'
        '    <component name="Microsoft-Windows-PartitionManager" processorArchitecture="amd64" '
        'publicKeyToken="31bf3856ad364e35" language="neutral" versionScope="nonSxS">\n'
        "      <SanPolicy>4</SanPolicy>\n"
        "    </component>\n"
        "  </settings>\n"
        "</unattend>\n",
        encoding="utf-8",
    )
    return san_xml


def verify_written_tree(mount_dir: Path, cancel_check: Optional[Callable[[], bool]] = None) -> tuple[int, int]:
    """Read back every written file under mount_dir and verify readability via SHA-256."""
    count = 0
    total_bytes = 0
    for p in mount_dir.rglob("*"):
        if cancel_check and cancel_check():
            raise WriteCancelled()
        if p.is_file():
            h = hashlib.sha256()
            with p.open("rb") as f:
                while True:
                    buf = f.read(1024 * 1024)
                    if not buf:
                        break
                    h.update(buf)
                    total_bytes += len(buf)
            count += 1
    return count, total_bytes


def zero_mbr_gpt_sectors(device: UsbDevice, log: Optional[Callable[[str], None]] = None) -> bool:
    """Zero primary MBR/GPT header (first 1 MiB) and backup GPT tail sectors (last 64 KiB)."""
    _refuse_system_disk(device)
    target = device.device_id
    if not os.path.exists(target):
        if log:
            log(f"Skipped MBR/GPT zero wipe (target unavailable: {target}).")
        return False
    zero_1m = b"\x00" * (1024 * 1024)
    zero_tail = b"\x00" * (64 * 1024)
    try:
        fd = os.open(target, os.O_RDWR)
        try:
            end_pos = os.lseek(fd, 0, os.SEEK_END)
            head_len = min(len(zero_1m), end_pos) if end_pos > 0 else len(zero_1m)
            os.lseek(fd, 0, os.SEEK_SET)
            os.write(fd, zero_1m[:head_len])
            if end_pos > len(zero_tail) + head_len:
                os.lseek(fd, end_pos - len(zero_tail), os.SEEK_SET)
                os.write(fd, zero_tail)
            os.fsync(fd)
        finally:
            os.close(fd)
        if log:
            log(f"Zeroed MBR & primary/backup GPT sectors on {target}.")
        return True
    except OSError as exc:
        if log:
            log(f"MBR/GPT zero wipe skipped ({exc}).")
        return False


def _detect_bcp47_locale() -> str:
    """Detect current host locale formatted as BCP-47 (e.g. 'en-US') for autounattend.xml."""
    try:
        lang, _enc = locale.getlocale()
    except Exception:
        lang = None
    if not lang:
        try:
            lang = locale.getdefaultlocale()[0]  # type: ignore[deprecated]
        except Exception:
            lang = None
    if not lang or lang.upper() in ("C", "POSIX"):
        return "en-US"
    cleaned = lang.split(".")[0].replace("_", "-")
    parts = cleaned.split("-")
    if len(parts) >= 2 and len(parts[0]) == 2 and len(parts[1]) == 2:
        return f"{parts[0].lower()}-{parts[1].upper()}"
    return "en-US"


def build_autounattend_xml(opts: WindowsCustomizeOptions) -> str:
    """Build a SmartBoot autounattend.xml customization payload."""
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

    privacy = "        <ProtectYourPC>3</ProtectYourPC>\n" if opts.disable_data_collection else ""
    region_xml = ""
    if opts.same_region:
        tag = _detect_bcp47_locale()
        region_xml = (
            '    <component name="Microsoft-Windows-International-Core" processorArchitecture="amd64" '
            'publicKeyToken="31bf3856ad364e35" language="neutral" versionScope="nonSxS">\n'
            f"      <InputLocale>{tag}</InputLocale>\n"
            f"      <SystemLocale>{tag}</SystemLocale>\n"
            f"      <UILanguage>{tag}</UILanguage>\n"
            f"      <UserLocale>{tag}</UserLocale>\n"
            "    </component>\n"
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
        + region_xml
        + '    <component name="Microsoft-Windows-Shell-Setup" processorArchitecture="amd64" '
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
