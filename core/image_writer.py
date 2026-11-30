"""
Image Writer — ISO/Joliet extraction, DD raw block writing, Windows WUE customization,
Windows To Go deployment, WIM >4GB splitting for FAT32, and integrity verification.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import tempfile
import time
from typing import Callable, Optional, Tuple

from core.iso_manager import ISOManager
from core.models import (
    FileSystemType,
    WindowsCustomizeOptions,
    WindowsImageOption,
)
from utils.logger import default_logger as logger


class ImageWriter:
    """Handles ISO extraction, DD imaging, Windows To Go, WIM splitting, and verification."""

    CHUNK_SIZE = 1024 * 1024  # 1 MiB
    FAT32_MAX_FILE = 4 * 1024 * 1024 * 1024 - 1

    def __init__(self) -> None:
        self._cancelled = False
        self._iso_manager = ISOManager()

    def cancel(self) -> None:
        self._cancelled = True

    def reset(self) -> None:
        self._cancelled = False

    # ------------------------------------------------------------------
    # DD Image Mode (raw block write)
    # ------------------------------------------------------------------

    def write_dd_image(
        self,
        image_path: str,
        target_device_path: str,
        progress_cb: Optional[Callable[[int, str], None]] = None,
        verify: bool = False,
    ) -> Tuple[bool, str]:
        self.reset()
        if not os.path.isfile(image_path):
            return False, f"Image file not found: {image_path}"
        if not target_device_path or not os.path.exists(target_device_path):
            return False, f"Target device not found: {target_device_path}"

        total_bytes = os.path.getsize(image_path)
        written = 0
        t0 = time.monotonic()

        try:
            with open(image_path, "rb") as src, open(target_device_path, "wb") as dst:
                while True:
                    if self._cancelled:
                        return False, "DD write cancelled by user."
                    buf = src.read(self.CHUNK_SIZE)
                    if not buf:
                        break
                    dst.write(buf)
                    written += len(buf)
                    if progress_cb and total_bytes > 0:
                        pct = min(98, int((written * 100) / total_bytes))
                        elapsed = max(0.001, time.monotonic() - t0)
                        mb_s = written / (1024 * 1024) / elapsed
                        progress_cb(pct, f"DD write: {pct}% ({mb_s:.1f} MB/s)")
                dst.flush()
                os.fsync(dst.fileno())
        except OSError as exc:
            return False, f"DD write failed: {exc}"

        if verify and not self._cancelled:
            ok, msg = self._verify_raw_device(image_path, target_device_path, total_bytes, progress_cb)
            if not ok:
                return False, msg

        if progress_cb:
            progress_cb(100, "DD image write completed.")
        return True, "DD image written successfully."

    def _verify_raw_device(
        self,
        image_path: str,
        target_device_path: str,
        total_bytes: int,
        progress_cb: Optional[Callable[[int, str], None]],
    ) -> Tuple[bool, str]:
        checked = 0
        try:
            with open(image_path, "rb") as src, open(target_device_path, "rb") as dst:
                while checked < total_bytes:
                    if self._cancelled:
                        return False, "Verification cancelled."
                    to_read = min(self.CHUNK_SIZE, total_bytes - checked)
                    a = src.read(to_read)
                    b = dst.read(to_read)
                    if a != b:
                        return False, f"Verification mismatch near byte offset {checked}."
                    checked += len(a)
                    if progress_cb and total_bytes > 0:
                        pct = int((checked * 100) / total_bytes)
                        progress_cb(pct, f"Verifying DD image… {pct}%")
            return True, "Verification passed."
        except OSError as exc:
            return False, f"Verification read error: {exc}"

    # ------------------------------------------------------------------
    # ISO Image Mode (Standard or Windows To Go)
    # ------------------------------------------------------------------

    def write_iso_files(
        self,
        iso_path: str,
        mount_dir: str,
        target_fs: FileSystemType = FileSystemType.FAT32,
        windows_image_option: WindowsImageOption = WindowsImageOption.STANDARD,
        progress_cb: Optional[Callable[[int, str], None]] = None,
        windows_customize: Optional[WindowsCustomizeOptions] = None,
    ) -> Tuple[bool, str]:
        self.reset()
        if not os.path.isfile(iso_path):
            return False, f"ISO not found: {iso_path}"
        if not mount_dir or not os.path.isdir(mount_dir):
            return False, f"Target mount directory does not exist: {mount_dir}"

        if windows_image_option == WindowsImageOption.WINDOWS_TO_GO:
            ok, msg = self._deploy_windows_to_go(iso_path, mount_dir, progress_cb)
            if not ok:
                return False, msg
        else:
            ok, msg = self._extract_via_best_backend(iso_path, mount_dir, progress_cb)
            if not ok:
                return False, msg

            if target_fs in (FileSystemType.FAT32, FileSystemType.LARGE_FAT32) and not self._cancelled:
                ok_split, split_msg = self._split_large_wim_if_needed(mount_dir, progress_cb)
                if not ok_split:
                    return False, split_msg

        if windows_customize and windows_customize.enabled and not self._cancelled:
            self.apply_windows_customization(mount_dir, windows_customize)

        return True, "ISO files written successfully."

    def _deploy_windows_to_go(
        self,
        iso_path: str,
        mount_dir: str,
        progress_cb: Optional[Callable[[int, str], None]],
    ) -> Tuple[bool, str]:
        """
        Deploy Windows To Go by extracting/locating install.wim|esd and applying
        the Windows image onto ``mount_dir`` using ``wimlib-imagex`` or ``dism``.
        """
        tmp_extract = tempfile.mkdtemp(prefix="smartboot_wtg_")
        try:
            if progress_cb:
                progress_cb(10, "Extracting Windows installation image for Windows To Go…")
            ok, msg = self._extract_via_best_backend(
                iso_path,
                tmp_extract,
                progress_cb=lambda p, m: progress_cb(10 + int(p * 0.4), m) if progress_cb else None,
            )
            if not ok:
                return False, msg

            wim_path = self._find_install_wim(tmp_extract)
            if not wim_path:
                return False, "Windows To Go requires /sources/install.wim or install.esd in the ISO."

            wimlib = shutil.which("wimlib-imagex") or shutil.which("wimapply")
            dism = shutil.which("dism") or shutil.which("dism.exe")

            if wimlib:
                if progress_cb:
                    progress_cb(55, f"Applying Windows image via {os.path.basename(wimlib)}…")
                proc = subprocess.run(
                    [wimlib, "apply", wim_path, "1", mount_dir],
                    capture_output=True,
                    text=True,
                    timeout=3600,
                )
                if proc.returncode != 0:
                    return False, f"wimlib-imagex apply failed: {proc.stderr.strip()}"
            elif dism:
                if progress_cb:
                    progress_cb(55, "Applying Windows image via DISM…")
                proc = subprocess.run(
                    [dism, "/Apply-Image", f"/ImageFile:{wim_path}", "/Index:1", f"/ApplyDir:{mount_dir}"],
                    capture_output=True,
                    text=True,
                    timeout=3600,
                )
                if proc.returncode != 0:
                    return False, f"DISM failed: {proc.stderr.strip() or proc.stdout.strip()}"
            else:
                return (
                    False,
                    "Windows To Go requires 'wimlib-imagex' (Linux/macOS) or 'dism.exe' (Windows).",
                )

            # Configure SAN policy for offline portable Windows boot
            self.write_wtg_san_policy(mount_dir)
            bcdboot = shutil.which("bcdboot") or shutil.which("bcdboot.exe")
            win_dir = os.path.join(mount_dir, "Windows")
            if bcdboot and os.path.isdir(win_dir):
                subprocess.run(
                    [bcdboot, win_dir, "/s", mount_dir, "/f", "ALL"],
                    capture_output=True,
                    timeout=60,
                )
            if progress_cb:
                progress_cb(100, "Windows To Go image applied.")
            return True, "Windows To Go deployed."
        finally:
            shutil.rmtree(tmp_extract, ignore_errors=True)

    @staticmethod
    def write_wtg_san_policy(mount_dir: str) -> str:
        """Write Rufus-compatible SAN policy preventing internal disks from auto-mounting."""
        panther_dir = os.path.join(mount_dir, "Windows", "System32", "Sysprep")
        os.makedirs(panther_dir, exist_ok=True)
        san_xml = os.path.join(panther_dir, "san_policy.xml")
        content = """<?xml version="1.0" encoding="utf-8"?>
<unattend xmlns="urn:schemas-microsoft-com:unattend">
  <settings pass="offlineServicing">
    <component name="Microsoft-Windows-PartitionManager" processorArchitecture="amd64" publicKeyToken="31bf3856ad364e35" language="neutral" versionScope="nonSxS">
      <SanPolicy>4</SanPolicy>
    </component>
  </settings>
</unattend>
"""
        with open(san_xml, "w", encoding="utf-8") as f:
            f.write(content)
        return san_xml

    @staticmethod
    def _find_install_wim(root_dir: str) -> Optional[str]:
        for dirpath, _, files in os.walk(root_dir):
            for fname in files:
                if fname.lower() in ("install.wim", "install.esd"):
                    return os.path.join(dirpath, fname)
        return None

    def _split_large_wim_if_needed(
        self,
        mount_dir: str,
        progress_cb: Optional[Callable[[int, str], None]],
    ) -> Tuple[bool, str]:
        wim_path = self._find_install_wim(mount_dir)
        if not wim_path or os.path.getsize(wim_path) <= self.FAT32_MAX_FILE:
            return True, ""

        wimlib = shutil.which("wimlib-imagex") or shutil.which("wimsplit")
        if not wimlib:
            return (
                False,
                "install.wim exceeds 4 GiB FAT32 limit and 'wimlib-imagex' is not installed to split it.",
            )

        if progress_cb:
            progress_cb(90, "Splitting >4 GiB WIM into FAT32-compatible .swm chunks…")

        swm_base = os.path.splitext(wim_path)[0] + ".swm"
        cmd = (
            [wimlib, "split", wim_path, swm_base, "3800"]
            if "imagex" in os.path.basename(wimlib)
            else [wimlib, wim_path, swm_base, "3800"]
        )
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
        if proc.returncode != 0:
            return False, f"WIM split failed: {proc.stderr.strip()}"
        try:
            os.remove(wim_path)
        except OSError:
            pass
        return True, ""

    def _extract_via_best_backend(
        self,
        iso_path: str,
        mount_dir: str,
        progress_cb: Optional[Callable[[int, str], None]],
    ) -> Tuple[bool, str]:
        seven_z = shutil.which("7z") or shutil.which("7zz")
        if seven_z:
            if progress_cb:
                progress_cb(10, "Extracting ISO with 7z…")
            proc = subprocess.run(
                [seven_z, "x", "-y", f"-o{mount_dir}", iso_path],
                capture_output=True,
                text=True,
                timeout=1800,
            )
            if proc.returncode == 0:
                if progress_cb:
                    progress_cb(100, "ISO extracted via 7z.")
                return True, ""

        bsdtar = shutil.which("bsdtar")
        if bsdtar:
            if progress_cb:
                progress_cb(10, "Extracting ISO with bsdtar…")
            proc = subprocess.run(
                [bsdtar, "-xf", iso_path, "-C", mount_dir],
                capture_output=True,
                text=True,
                timeout=1800,
            )
            if proc.returncode == 0:
                if progress_cb:
                    progress_cb(100, "ISO extracted via bsdtar.")
                return True, ""

        try:
            count = self._iso_manager.extract_iso9660(
                iso_path,
                mount_dir,
                progress_cb=progress_cb,
                cancel_flag=lambda: self._cancelled,
            )
            if count > 0:
                return True, ""
        except InterruptedError:
            return False, "ISO extraction cancelled."
        except Exception as exc:
            logger.debug(f"Pure-Python ISO9660/Joliet fallback note: {exc}")

        if shutil.which("mount") and os.name == "posix":
            tmp_src = tempfile.mkdtemp(prefix="smartboot_iso_")
            try:
                mnt = subprocess.run(
                    ["mount", "-o", "loop,ro", iso_path, tmp_src],
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                if mnt.returncode == 0:
                    self._copy_tree(tmp_src, mount_dir, progress_cb)
                    return True, ""
            finally:
                subprocess.run(["umount", tmp_src], capture_output=True, timeout=15)
                shutil.rmtree(tmp_src, ignore_errors=True)

        return False, "Failed to extract ISO with 7z, bsdtar, pure-Python ISO9660, or loop mount."

    def _copy_tree(
        self,
        src_root: str,
        dst_root: str,
        progress_cb: Optional[Callable[[int, str], None]],
    ) -> None:
        all_files = []
        total_bytes = 0
        for root, _, files in os.walk(src_root):
            for name in files:
                sp = os.path.join(root, name)
                try:
                    sz = os.path.getsize(sp)
                except OSError:
                    sz = 0
                all_files.append((sp, os.path.relpath(sp, src_root), sz))
                total_bytes += sz

        copied = 0
        for sp, rel, sz in all_files:
            if self._cancelled:
                raise InterruptedError("Copy cancelled.")
            dp = os.path.join(dst_root, rel)
            os.makedirs(os.path.dirname(dp), exist_ok=True)
            shutil.copy2(sp, dp)
            copied += sz
            if progress_cb and total_bytes > 0:
                pct = min(99, int((copied * 100) / total_bytes))
                progress_cb(pct, f"Copying {rel}")

    def verify_written_tree(
        self,
        mount_dir: str,
        progress_cb: Optional[Callable[[int, str], None]] = None,
    ) -> Tuple[int, int]:
        """
        Read-verify every written file on ``mount_dir`` by streaming SHA-256 reads.
        Returns ``(files_verified, error_count)``.
        """
        if not mount_dir or not os.path.isdir(mount_dir):
            return 0, 1
        paths = []
        for root, _, files in os.walk(mount_dir):
            for fname in files:
                paths.append(os.path.join(root, fname))

        verified = 0
        errors = 0
        total = max(1, len(paths))
        for idx, fpath in enumerate(paths):
            if self._cancelled:
                break
            try:
                h = hashlib.sha256()
                with open(fpath, "rb") as f:
                    while True:
                        chunk = f.read(self.CHUNK_SIZE)
                        if not chunk:
                            break
                        h.update(chunk)
                verified += 1
            except OSError:
                errors += 1
            if progress_cb:
                pct = int(((idx + 1) * 100) / total)
                progress_cb(pct, f"Verifying files ({idx + 1}/{total})…")
        return verified, errors

    @staticmethod
    def apply_windows_customization(mount_dir: str, opts: WindowsCustomizeOptions) -> str:
        """Generate Rufus-compatible autounattend.xml on the target root."""
        oobe_cmds = []
        pe_cmds = []

        if opts.bypass_tpm_ram_secureboot:
            for key_name in (
                "BypassTPMCheck",
                "BypassSecureBootCheck",
                "BypassRAMCheck",
                "BypassStorageCheck",
                "BypassCPUCheck",
            ):
                pe_cmds.append(
                    f'reg add "HKLM\\SYSTEM\\Setup\\LabConfig" /v {key_name} /t REG_DWORD /d 1 /f'
                )

        if opts.bypass_online_account:
            oobe_cmds.append(
                'reg add "HKLM\\SOFTWARE\\Microsoft\\Windows\\CurrentVersion\\OOBE" /v BypassNRO /t REG_DWORD /d 1 /f'
            )

        if opts.disable_bitlocker:
            oobe_cmds.append(
                'reg add "HKLM\\SYSTEM\\CurrentControlSet\\Control\\BitLocker" /v PreventDeviceEncryption /t REG_DWORD /d 1 /f'
            )

        if opts.create_local_account and opts.local_username.strip():
            safe_user = "".join(
                c for c in opts.local_username.strip() if c.isalnum() or c in ("_", "-")
            )[:20]
            if safe_user:
                oobe_cmds.append(f'net user "{safe_user}" "" /add')
                oobe_cmds.append(f'net localgroup Administrators "{safe_user}" /add')

        def _render_sync_commands(cmds, start_order=1):
            blocks = []
            for idx, cmd in enumerate(cmds, start=start_order):
                escaped = cmd.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
                blocks.append(
                    f"""        <RunSynchronousCommand wcm:action="add">
          <Order>{idx}</Order>
          <Path>{escaped}</Path>
        </RunSynchronousCommand>"""
                )
            return "\n".join(blocks)

        pe_xml = ""
        if pe_cmds:
            pe_xml = f"""  <settings pass="windowsPE">
    <component name="Microsoft-Windows-Setup" processorArchitecture="amd64" publicKeyToken="31bf3856ad364e35" language="neutral" versionScope="nonSxS" xmlns:wcm="http://schemas.microsoft.com/WMIConfig/2002/State">
      <RunSynchronous>
{_render_sync_commands(pe_cmds)}
      </RunSynchronous>
    </component>
  </settings>"""

        skip_oobe = "<HideEULAPage>true</HideEULAPage>"
        if opts.disable_data_collection:
            skip_oobe += (
                "\n        <ProtectYourPC>3</ProtectYourPC>"
                "\n        <HideWirelessSetupInOOBE>true</HideWirelessSetupInOOBE>"
            )

        specialize_xml = ""
        if oobe_cmds:
            specialize_xml = f"""  <settings pass="specialize">
    <component name="Microsoft-Windows-Deployment" processorArchitecture="amd64" publicKeyToken="31bf3856ad364e35" language="neutral" versionScope="nonSxS" xmlns:wcm="http://schemas.microsoft.com/WMIConfig/2002/State">
      <RunSynchronous>
{_render_sync_commands(oobe_cmds)}
      </RunSynchronous>
    </component>
  </settings>"""

        xml_content = f"""<?xml version="1.0" encoding="utf-8"?>
<unattend xmlns="urn:schemas-microsoft-com:unattend">
{pe_xml}
{specialize_xml}
  <settings pass="oobeSystem">
    <component name="Microsoft-Windows-Shell-Setup" processorArchitecture="amd64" publicKeyToken="31bf3856ad364e35" language="neutral" versionScope="nonSxS">
      <OOBE>
        {skip_oobe}
      </OOBE>
    </component>
  </settings>
</unattend>
"""
        out_path = os.path.join(mount_dir, "autounattend.xml")
        with open(out_path, "w", encoding="utf-8") as f:
            f.write(xml_content)
        logger.info(f"Generated Windows customization file: {out_path}")
        return out_path
