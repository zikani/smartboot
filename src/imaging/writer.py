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
from imaging.compressed import is_compressed_image, open_image_stream, preflight_stream_size
from imaging.containers import apply_ffu_image, apply_wim_image, describe_container_image
from imaging.device import CHUNK_SIZE, detect_device_locks, open_device
from imaging.formatter import DiskFormatter
from imaging.iso import ImageKind, build_iso_file_manifest, extract_iso_python, probe_image
from imaging.safety import (
    CanonicalDiskIdentity,
    UnsafeTargetError,
    assert_safe_target_device,
)
from resources import load_text_resource
from usb.devices import UsbDevice, format_size

FAT32_MAX_FILE = 4 * 1024 * 1024 * 1024 - 1
DESTRUCTIVE_BAD_BLOCK_TOKEN = "CONFIRM_DESTRUCTIVE_BAD_BLOCK_WRITE"


class WriteCancelled(Exception):
    """The user cancelled the run."""

    def __init__(self, message: str = "Cancelled.", *, last_offset: int | None = None) -> None:
        self.last_offset = last_offset
        super().__init__(message)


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
    bad_block_mode: str = "read_only"  # "read_only" (safe default) or "destructive_write"
    bad_block_destructive_confirm: str = ""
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


def _write_all_fd(fd: int, data: bytes) -> int:
    """Write the complete buffer to fd, failing explicitly on any short/zero write."""
    view = memoryview(data)
    total = len(view)
    written = 0
    while written < total:
        n = os.write(fd, view[written:])
        if n <= 0:
            raise OSError(f"Short write: wrote {written}/{total} bytes")
        written += n
    return written


def _read_exact_fd(fd: int, size: int) -> bytes:
    """Read up to exact size bytes across partial reads."""
    chunks: list[bytes] = []
    remaining = size
    while remaining > 0:
        buf = os.read(fd, remaining)
        if not buf:
            break
        chunks.append(buf)
        remaining -= len(buf)
    return b"".join(chunks)


def _run_cancellable(
    cmd: list[str],
    *,
    cancel: threading.Event,
    timeout: int = 3600,
    creationflags: int = 0,
) -> subprocess.CompletedProcess[str]:
    """Run a subprocess while polling cancel every 100ms and terminating child immediately on cancel."""
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=creationflags,
    )
    out_chunks: list[str] = []
    err_chunks: list[str] = []

    def _drain(stream, bucket: list[str]) -> None:
        if stream is None:
            return
        try:
            bucket.append(stream.read())
        finally:
            try:
                stream.close()
            except OSError:
                pass

    t_out = threading.Thread(target=_drain, args=(proc.stdout, out_chunks), daemon=True)
    t_err = threading.Thread(target=_drain, args=(proc.stderr, err_chunks), daemon=True)
    t_out.start()
    t_err.start()

    deadline = time.monotonic() + timeout
    while proc.poll() is None:
        if cancel.is_set():
            try:
                proc.terminate()
                proc.wait(timeout=1.5)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=2.0)
                except Exception:
                    pass
            t_out.join(timeout=1.0)
            t_err.join(timeout=1.0)
            raise WriteCancelled(f"Cancelled during subprocess {os.path.basename(cmd[0])}.")
        if time.monotonic() > deadline:
            try:
                proc.terminate()
                proc.wait(timeout=1.5)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=2.0)
                except Exception:
                    pass
            t_out.join(timeout=1.0)
            t_err.join(timeout=1.0)
            raise subprocess.TimeoutExpired(cmd, timeout)
        time.sleep(0.05)

    t_out.join(timeout=5.0)
    t_err.join(timeout=5.0)
    return subprocess.CompletedProcess(
        cmd,
        proc.returncode if proc.returncode is not None else -1,
        "".join(out_chunks),
        "".join(err_chunks),
    )


class ImageWriter:
    def __init__(self, installer: BootloaderInstaller, formatter: Optional[DiskFormatter] = None) -> None:
        self.installer = installer
        self.formatter = formatter or DiskFormatter()

    def run(self, request: WriteRequest, progress, log, cancel: threading.Event) -> None:
        _check_cancel(cancel)
        # SB-01: Canonical OS/boot/EFI system-disk identity check BEFORE any operation
        initial_identity = assert_safe_target_device(request.device)
        target_capacity = initial_identity.disk_size or request.device.size or 0

        info = None
        expected_dd_size = 0
        if request.boot_selection == "iso":
            info = probe_image(request.image)
            if info.size_known:
                log(f"Opened {info.path.name} ({format_size(info.size)}).")
                expected_dd_size = info.size
            else:
                log(
                    f"Opened {info.path.name} (compressed container {format_size(info.container_size)}; "
                    "expanded size unknown until preflight scan)."
                )
            log(f"Detected {info.describe()}.")
            try:
                container_desc = describe_container_image(request.image)
                if container_desc:
                    log(f"Container metadata: {container_desc}")
            except Exception as exc:
                log(f"Container metadata inspection skipped: {exc}")

            if info.size_known and target_capacity > 0 and info.size > target_capacity:
                raise ValueError(
                    f"Image ({format_size(info.size)}) is larger than the "
                    f"USB drive ({format_size(target_capacity)})."
                )

            # SB-09: Preflight expanded compressed stream size BEFORE opening the target destructively
            if is_compressed_image(request.image) or not info.size_known:
                try:
                    expanded_size = preflight_stream_size(
                        request.image,
                        max_bytes=target_capacity if target_capacity > 0 else None,
                        cancel_check=cancel.is_set,
                    )
                except InterruptedError as exc:
                    raise WriteCancelled("Preflight expanded-size scan cancelled.") from exc
                expected_dd_size = expanded_size
                log(f"Preflight verified expanded stream size: {format_size(expanded_size)} ({expanded_size} bytes).")
                if target_capacity > 0 and expanded_size > target_capacity:
                    raise ValueError(
                        f"Expanded image ({format_size(expanded_size)}) exceeds target capacity "
                        f"({format_size(target_capacity)})."
                    )
        else:
            log(f"Boot selection: {request.boot_selection}")

        log(
            f"Target: {request.device.label()} (canonical {initial_identity.canonical_disk}) | "
            f"Scheme: {request.scheme.upper()} | Target: {request.target_system} | "
            f"FS: {request.filesystem} | Label: {request.volume_label}"
        )

        if request.bad_block_check:
            assert_safe_target_device(request.device, expected_identity=initial_identity)
            is_destructive = request.bad_block_mode == "destructive_write"
            self._run_bad_block_scan(
                request.device,
                request.bad_block_passes,
                progress,
                log,
                cancel,
                destructive=is_destructive,
                confirmation_token=request.bad_block_destructive_confirm,
                expected_identity=initial_identity,
            )

        if request.force_zero_wipe:
            assert_safe_target_device(request.device, expected_identity=initial_identity)
            if not zero_mbr_gpt_sectors(request.device, log, expected_identity=initial_identity):
                raise RuntimeError("Pre-format MBR/GPT zero wipe failed verification.")
            progress(5)

        locks = detect_device_locks(request.device)
        if locks:
            log(f"Notice — processes holding handles on target: {'; '.join(locks)}")

        use_raw_dd = (
            request.boot_selection == "iso"
            and info is not None
            and (request.write_mode == "dd" or info.kind is ImageKind.RAW or is_compressed_image(request.image))
        )

        # Revalidate canonical device identity immediately before entering write pipeline
        assert_safe_target_device(request.device, expected_identity=initial_identity)

        img_ext = request.image.suffix.lower() if request.boot_selection == "iso" else ""
        if img_ext == ".ffu":
            if initial_identity.disk_number is None:
                raise RuntimeError("Direct FFU deployment is only supported on Windows PhysicalDrive targets.")
            log(f"Applying FFU image {request.image.name} to PhysicalDrive{initial_identity.disk_number}…")
            progress(20)
            tool = apply_ffu_image(request.image, initial_identity.disk_number)
            log(f"FFU image applied via {tool}.")
            progress(100)
            return

        if use_raw_dd and info is not None:
            self._write_raw_dd(
                request,
                expected_dd_size,
                progress,
                log,
                cancel,
                expected_identity=initial_identity,
            )
            if info is not None:
                plan = self.installer.plan(info, request.scheme)
                self.installer.apply(plan, request.device, log)
        else:
            self._write_filesystem_mode(request, info, progress, log, cancel, expected_identity=initial_identity)

        progress(100)

    def _write_raw_dd(
        self,
        request: WriteRequest,
        expected_size: int,
        progress: Callable[[int], None],
        log: Callable[[str], None],
        cancel: threading.Event,
        *,
        expected_identity: CanonicalDiskIdentity | None = None,
    ) -> None:
        canonical = assert_safe_target_device(request.device, expected_identity=expected_identity)
        backend = open_device(request.device, expected_identity=expected_identity)
        target_capacity = (
            getattr(backend, "capacity_bytes", None)
            or canonical.disk_size
            or request.device.size
            or 0
        )
        written = 0
        is_compressed = is_compressed_image(request.image)
        write_hasher = hashlib.sha256() if request.verify_after_write else None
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
                    # SB-09: Independent per-chunk capacity guard before every destructive write
                    if target_capacity > 0 and written + len(chunk) > target_capacity:
                        raise ValueError(
                            f"Raw image stream exceeded target device capacity ({target_capacity} bytes) "
                            f"at offset {written} bytes (next chunk {len(chunk)} bytes); "
                            f"stopped before out-of-range write (partial_written={written} bytes)."
                        )
                    backend.write(chunk)
                    if write_hasher is not None:
                        write_hasher.update(chunk)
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

            if request.verify_after_write and write_hasher is not None:
                _check_cancel(cancel)
                expected_sha = write_hasher.hexdigest()
                readback_hasher = hashlib.sha256()
                backend.seek(0)
                verified = 0
                if not is_compressed:
                    log("Verifying raw DD sectors byte-for-byte + SHA-256 against source image…")
                    with request.image.open("rb") as orig:
                        while verified < written:
                            _check_cancel(cancel)
                            to_read = min(CHUNK_SIZE, written - verified)
                            src_b = orig.read(to_read)
                            dst_b = backend.read(len(src_b))
                            if src_b != dst_b:
                                raise ValueError(f"DD verification mismatch near offset {verified}")
                            readback_hasher.update(dst_b)
                            verified += len(src_b)
                else:
                    log("Verifying compressed raw DD write via re-streamed bytes + SHA-256 read-back…")
                    with open_image_stream(request.image) as (re_source, _):
                        while verified < written:
                            _check_cancel(cancel)
                            to_read = min(CHUNK_SIZE, written - verified)
                            src_b = re_source.read(to_read)
                            if not src_b:
                                raise ValueError(
                                    f"Compressed DD verification stream ended early at offset {verified} "
                                    f"(expected {written} bytes)."
                                )
                            dst_b = backend.read(len(src_b))
                            if src_b != dst_b:
                                raise ValueError(
                                    f"Compressed DD verification mismatch near offset {verified}"
                                )
                            readback_hasher.update(dst_b)
                            verified += len(src_b)
                actual_sha = readback_hasher.hexdigest()
                if actual_sha != expected_sha:
                    raise ValueError(
                        f"DD SHA-256 read-back mismatch: expected {expected_sha}, got {actual_sha}."
                    )
                label = "Compressed DD" if is_compressed else "DD"
                log(f"{label} read-back verification passed ({verified} bytes, SHA-256 {actual_sha[:16]}…).")
        finally:
            backend.close()

    def _write_filesystem_mode(
        self,
        request: WriteRequest,
        info,
        progress: Callable[[int], None],
        log: Callable[[str], None],
        cancel: threading.Event,
        *,
        expected_identity: CanonicalDiskIdentity | None = None,
    ) -> None:
        assert_safe_target_device(request.device, expected_identity=expected_identity)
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
            expected_identity=expected_identity,
        )
        source_manifest: dict[str, str] = {}
        mount_active_err: BaseException | None = None
        try:
            _check_cancel(cancel)
            if request.boot_selection == "iso" and info is not None:
                if request.image.suffix.lower() in (".wim", ".esd"):
                    log(f"Applying Windows image {request.image.name} (index 1) to {mount_dir}…")
                    tool = apply_wim_image(request.image, 1, mount_dir)
                    log(f"Applied {request.image.name} via {tool}.")
                    source_manifest = build_tree_manifest(mount_dir)
                elif request.windows_image_option == "Windows To Go":
                    self._deploy_windows_to_go(request.image, mount_dir, progress, log, cancel)
                    source_manifest = build_tree_manifest(mount_dir)
                else:
                    self._extract_iso_to_mount(
                        request.image,
                        mount_dir,
                        progress,
                        log,
                        cancel,
                        manifest_out=source_manifest,
                    )
                    if request.filesystem in ("FAT32", "Large FAT32"):
                        self._split_large_wim_if_needed(mount_dir, log, cancel=cancel, manifest=source_manifest)

                if request.windows_customize.enabled:
                    xml_path = mount_dir / "autounattend.xml"
                    xml_bytes = build_autounattend_xml(request.windows_customize).encode("utf-8")
                    xml_path.write_bytes(xml_bytes)
                    source_manifest["autounattend.xml"] = hashlib.sha256(xml_bytes).hexdigest()
                    log("Wrote Windows User Experience autounattend.xml.")
                    if request.windows_customize.bypass_tpm_ram_secureboot:
                        cmd_txt = load_text_resource("setup", "in_place_bypass.cmd")
                        if cmd_txt:
                            cmd_bytes = cmd_txt.encode("utf-8")
                            (mount_dir / "SmartBoot_InPlace_Upgrade.cmd").write_bytes(cmd_bytes)
                            source_manifest["SmartBoot_InPlace_Upgrade.cmd"] = hashlib.sha256(cmd_bytes).hexdigest()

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
                cancel=cancel,
            )

            if request.verify_after_write:
                _check_cancel(cancel)
                expected = source_manifest if source_manifest else None
                count, total_b = verify_written_tree(
                    mount_dir,
                    cancel.is_set,
                    expected_hashes=expected,
                    require_manifest=bool(request.boot_selection == "iso" and source_manifest),
                )
                if expected:
                    log(f"Verified {count} files ({format_size(total_b)}) against source SHA-256 digests.")
                else:
                    log(f"Verified readability of {count} files ({format_size(total_b)}) on target volume.")
        except BaseException as exc:
            mount_active_err = exc
            raise
        finally:
            if os.name == "posix" and os.path.ismount(str(mount_dir)):
                subprocess.run(["sync"], capture_output=True, timeout=30)
                um = subprocess.run(["umount", str(mount_dir)], capture_output=True, text=True, timeout=20)
                if um.returncode != 0:
                    err_msg = f"Failed to unmount target staging mount {mount_dir}: {(um.stderr or um.stdout).strip()}"
                    log(err_msg)
                    if mount_active_err is None:
                        raise RuntimeError(err_msg)
                shutil.rmtree(mount_dir, ignore_errors=True)

    def _extract_iso_to_mount(
        self,
        iso_path: Path,
        mount_dir: Path,
        progress: Callable[[int], None],
        log: Callable[[str], None],
        cancel: threading.Event,
        *,
        manifest_out: Optional[dict[str, str]] = None,
    ) -> None:
        seven_z = shutil.which("7z") or shutil.which("7zz")
        bsdtar = shutil.which("bsdtar")
        if seven_z:
            log("Extracting ISO files using 7z…")
            proc = _run_cancellable(
                [seven_z, "x", "-y", f"-o{mount_dir}", str(iso_path)],
                cancel=cancel,
                timeout=3600,
            )
            if proc.returncode != 0:
                raise RuntimeError(f"7z extraction failed: {proc.stderr.strip()}")
            if manifest_out is not None:
                manifest_out.update(build_iso_file_manifest(iso_path, cancel_check=cancel.is_set))
            progress(82)
            return
        if bsdtar:
            log("Extracting ISO files using bsdtar…")
            proc = _run_cancellable(
                [bsdtar, "-xf", str(iso_path), "-C", str(mount_dir)],
                cancel=cancel,
                timeout=3600,
            )
            if proc.returncode != 0:
                raise RuntimeError(f"bsdtar extraction failed: {proc.stderr.strip()}")
            if manifest_out is not None:
                manifest_out.update(build_iso_file_manifest(iso_path, cancel_check=cancel.is_set))
            progress(82)
            return

        log("Extracting ISO files via built-in pure-Python ISO9660/Joliet reader…")
        ok, msg = extract_iso_python(
            iso_path,
            mount_dir,
            progress_cb=lambda pct, _: progress(30 + int(pct * 0.5)),
            cancel_check=cancel.is_set,
            manifest_out=manifest_out,
        )
        if not ok:
            if "cancelled" in msg.lower():
                raise WriteCancelled(msg)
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
                proc = _run_cancellable(
                    [wimlib, "apply", str(wim), "1", str(mount_dir)],
                    cancel=cancel,
                    timeout=3600,
                )
                if proc.returncode != 0:
                    raise RuntimeError(f"wimlib-imagex apply failed: {proc.stderr.strip()}")
            elif dism:
                log("Applying Windows To Go image via DISM…")
                proc = _run_cancellable(
                    [dism, "/Apply-Image", f"/ImageFile:{wim}", "/Index:1", f"/ApplyDir:{mount_dir}"],
                    cancel=cancel,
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
                bproc = _run_cancellable(
                    [bcdboot, str(win_dir), "/s", str(mount_dir), "/f", "ALL"],
                    cancel=cancel,
                    timeout=60,
                )
                if bproc.returncode != 0:
                    detail = (bproc.stderr or bproc.stdout or "").strip()
                    raise RuntimeError(f"bcdboot failed (exit {bproc.returncode}): {detail}")
            log("Configured Windows To Go + offline SAN policy (SanPolicy=4).")
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    @staticmethod
    def _split_large_wim_if_needed(
        mount_dir: Path,
        log: Callable[[str], None],
        *,
        cancel: Optional[threading.Event] = None,
        manifest: Optional[dict[str, str]] = None,
    ) -> None:
        ev = cancel or threading.Event()
        for wim in list(mount_dir.rglob("*")):
            if wim.is_file() and wim.name.lower() == "install.wim" and wim.stat().st_size > FAT32_MAX_FILE:
                swm = wim.with_suffix(".swm")
                wimlib = shutil.which("wimlib-imagex") or shutil.which("wimsplit")
                dism = shutil.which("dism") or shutil.which("dism.exe")
                split_ok = False
                if wimlib:
                    proc = _run_cancellable(
                        [wimlib, "split", str(wim), str(swm), "3800"],
                        cancel=ev,
                        timeout=1800,
                    )
                    split_ok = proc.returncode == 0
                elif dism:
                    proc = _run_cancellable(
                        [dism, "/Split-Image", f"/ImageFile:{wim}", f"/SWMFile:{swm}", "/FileSize:3800"],
                        cancel=ev,
                        timeout=1800,
                    )
                    split_ok = proc.returncode == 0
                if split_ok:
                    rel_wim = wim.relative_to(mount_dir).as_posix()
                    wim.unlink()
                    if manifest is not None:
                        manifest.pop(rel_wim, None)
                        for part_swm in wim.parent.glob("install*.swm"):
                            manifest[part_swm.relative_to(mount_dir).as_posix()] = _sha256_file(part_swm)
                    log("Split >4 GiB install.wim into FAT32-compatible .swm parts.")

    def _run_bad_block_scan(
        self,
        device: UsbDevice,
        passes: int,
        progress: Callable[[int], None],
        log: Callable[[str], None],
        cancel: threading.Event,
        *,
        destructive: bool = False,
        confirmation_token: str = "",
        confirm_cb: Optional[Callable[[], bool]] = None,
        expected_identity: CanonicalDiskIdentity | None = None,
    ) -> int:
        """Scan target blocks. Non-destructive read-only by default; destructive mode requires explicit token."""
        assert_safe_target_device(device, expected_identity=expected_identity)

        if destructive:
            if confirmation_token != DESTRUCTIVE_BAD_BLOCK_TOKEN:
                raise UnsafeTargetError(
                    "Destructive write bad-block test refused: explicit confirmation token is required. "
                    "Target sectors will be permanently overwritten and CANNOT be restored."
                )
            if confirm_cb is not None and not confirm_cb():
                raise WriteCancelled("Destructive write bad-block test declined before starting.")

        patterns = (0x00, 0xFF, 0x55, 0xAA)
        passes = max(1, min(4, int(passes)))
        target = device.device_id
        if not os.path.exists(target):
            raise ValueError(f"Cannot scan device: {target} not accessible")

        chunk_size = 512 * 1024
        bad_blocks = 0

        binary_flag = getattr(os, "O_BINARY", 0)
        if destructive:
            fd = os.open(target, os.O_RDWR | binary_flag)
            mode_label = "DESTRUCTIVE write-read-verify"
            log(
                f"WARNING: Running {passes}-pass {mode_label} scan on {target}. "
                "All existing data in scanned sectors is permanently overwritten and will NOT be restored."
            )
        else:
            fd = os.open(target, os.O_RDONLY | binary_flag)
            mode_label = "non-destructive read-only"
            log(f"Running {passes}-pass {mode_label} bad-block scan on {target}…")

        last_completed_offset = 0
        try:
            end_pos = os.lseek(fd, 0, os.SEEK_END)
            total_size = device.size or end_pos
            for p in range(passes):
                if cancel.is_set():
                    msg = (
                        f"Bad-block {mode_label} scan cancelled at pass {p + 1}/{passes}, "
                        f"last completed offset {last_completed_offset} bytes."
                    )
                    log(msg)
                    raise WriteCancelled(msg, last_offset=last_completed_offset)

                pattern_byte = patterns[p % len(patterns)]
                os.lseek(fd, 0, os.SEEK_SET)
                offset = 0
                while True:
                    if cancel.is_set():
                        msg = (
                            f"Bad-block {mode_label} scan cancelled at pass {p + 1}/{passes}, "
                            f"last completed offset {last_completed_offset} bytes."
                        )
                        log(msg)
                        raise WriteCancelled(msg, last_offset=last_completed_offset)

                    if total_size > 0 and offset >= total_size:
                        break
                    to_check = chunk_size if total_size <= 0 else min(chunk_size, total_size - offset)
                    if to_check <= 0:
                        break

                    if destructive:
                        expected = bytes([pattern_byte]) * to_check
                        try:
                            os.lseek(fd, offset, os.SEEK_SET)
                            written = _write_all_fd(fd, expected)
                            os.fsync(fd)
                            os.lseek(fd, offset, os.SEEK_SET)
                            actual = _read_exact_fd(fd, written)
                        except OSError as exc:
                            raise OSError(
                                f"I/O failure during destructive scan on {target} at offset {offset} "
                                f"(last completed offset {last_completed_offset} bytes): {exc}"
                            ) from exc
                        if len(actual) != written or actual != expected:
                            bad_blocks += 1
                            raise ValueError(
                                f"Bad block detected on {target} at offset {offset} "
                                f"(pass {p + 1}, pattern 0x{pattern_byte:02X}, "
                                f"last completed offset {last_completed_offset} bytes)."
                            )
                        step = written
                    else:
                        try:
                            actual = os.read(fd, to_check)
                        except OSError as exc:
                            raise OSError(
                                f"Read error detected on {target} at offset {offset} "
                                f"(last completed offset {last_completed_offset} bytes): {exc}"
                            ) from exc
                        if not actual:
                            break
                        step = len(actual)

                    offset += step
                    last_completed_offset = offset
                    if total_size > 0:
                        pct = int(((p + offset / total_size) / passes) * 25)
                        progress(min(25, pct))
        finally:
            os.close(fd)

        log(f"Bad-block {mode_label} scan passed ({passes} pass(es), {bad_blocks} bad block(s)).")
        return last_completed_offset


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


def _sha256_file(path: Path, cancel_check: Optional[Callable[[], bool]] = None) -> tuple[str, int]:
    h = hashlib.sha256()
    total = 0
    with path.open("rb") as f:
        while True:
            if cancel_check and cancel_check():
                raise WriteCancelled()
            buf = f.read(1024 * 1024)
            if not buf:
                break
            h.update(buf)
            total += len(buf)
    return h.hexdigest(), total


def build_tree_manifest(root_dir: Path, cancel_check: Optional[Callable[[], bool]] = None) -> dict[str, str]:
    """Compute {rel_posix_path: sha256_hex} over all regular files under root_dir."""
    manifest: dict[str, str] = {}
    for p in sorted(root_dir.rglob("*")):
        if cancel_check and cancel_check():
            raise WriteCancelled()
        if p.is_file():
            digest, _ = _sha256_file(p, cancel_check)
            manifest[p.relative_to(root_dir).as_posix()] = digest
    return manifest


def verify_written_tree(
    mount_dir: Path,
    cancel_check: Optional[Callable[[], bool]] = None,
    *,
    expected_hashes: Optional[dict[str, str]] = None,
    source_dir: Optional[Path] = None,
    require_manifest: bool = False,
) -> tuple[int, int]:
    """Verify destination files against expected source SHA-256 digests when available, or check readability."""
    if expected_hashes is None and source_dir is not None:
        expected_hashes = build_tree_manifest(source_dir, cancel_check=cancel_check)

    if require_manifest and not expected_hashes:
        raise ValueError("Source-to-target verification requires an authoritative source digest manifest.")

    count = 0
    total_bytes = 0

    if expected_hashes is not None:
        # Case-insensitive fallback lookup handles FAT/ISO filename casing differences cleanly
        rel_lookup: dict[str, Path] = {}
        for p in sorted(mount_dir.rglob("*")):
            if p.is_file():
                rel_posix = p.relative_to(mount_dir).as_posix()
                rel_lookup[rel_posix] = p
                rel_lookup.setdefault(rel_posix.lower(), p)

        for rel_path, expected_digest in sorted(expected_hashes.items()):
            if cancel_check and cancel_check():
                raise WriteCancelled()
            target_file = mount_dir / rel_path
            if not target_file.is_file():
                target_file = rel_lookup.get(rel_path) or rel_lookup.get(rel_path.lower())
            if target_file is None or not target_file.is_file():
                raise ValueError(f"Source-to-target verification failed: missing destination file '{rel_path}'.")
            actual_digest, nbytes = _sha256_file(target_file, cancel_check)
            if actual_digest != expected_digest.lower():
                raise ValueError(
                    f"Source-to-target SHA-256 mismatch on '{rel_path}': "
                    f"expected {expected_digest.lower()}, got {actual_digest}."
                )
            total_bytes += nbytes
            count += 1
        return count, total_bytes

    # Fallback read-only check when no manifest applies (e.g. bootloader-only modes)
    for p in sorted(mount_dir.rglob("*")):
        if cancel_check and cancel_check():
            raise WriteCancelled()
        if p.is_file():
            _, nbytes = _sha256_file(p, cancel_check)
            total_bytes += nbytes
            count += 1
    return count, total_bytes


def zero_mbr_gpt_sectors(
    device: UsbDevice,
    log: Optional[Callable[[str], None]] = None,
    *,
    expected_identity: CanonicalDiskIdentity | None = None,
) -> bool:
    """Zero primary MBR/GPT header (first 1 MiB) and backup GPT tail (last 64 KiB) with read-back verification."""
    canonical = assert_safe_target_device(device, expected_identity=expected_identity)
    target = canonical.canonical_disk
    if not os.path.exists(target):
        if log:
            log(f"MBR/GPT zero wipe failed (target unavailable: {target}).")
        return False

    head_target_len = 1024 * 1024
    tail_target_len = 64 * 1024
    try:
        fd = os.open(target, os.O_RDWR | getattr(os, "O_BINARY", 0))
        try:
            end_pos = os.lseek(fd, 0, os.SEEK_END)
            if end_pos <= 0:
                if log:
                    log(f"MBR/GPT zero wipe failed (zero-length target: {target}).")
                return False

            head_len = min(head_target_len, end_pos)
            zero_head = b"\x00" * head_len
            os.lseek(fd, 0, os.SEEK_SET)
            written_head = _write_all_fd(fd, zero_head)
            if written_head != head_len:
                raise OSError(f"Short write on head sectors: {written_head}/{head_len}")

            tail_off: int | None = None
            zero_tail = b"\x00" * tail_target_len
            if end_pos > tail_target_len + head_len:
                tail_off = end_pos - tail_target_len
                os.lseek(fd, tail_off, os.SEEK_SET)
                written_tail = _write_all_fd(fd, zero_tail)
                if written_tail != tail_target_len:
                    raise OSError(f"Short write on tail sectors: {written_tail}/{tail_target_len}")

            os.fsync(fd)

            # Read back every zeroed byte range to verify zeros actually reached the device
            os.lseek(fd, 0, os.SEEK_SET)
            actual_head = _read_exact_fd(fd, head_len)
            if len(actual_head) != head_len or actual_head != zero_head:
                raise OSError(f"Head zero read-back verification failed ({len(actual_head)}/{head_len} bytes).")

            if tail_off is not None:
                os.lseek(fd, tail_off, os.SEEK_SET)
                actual_tail = _read_exact_fd(fd, tail_target_len)
                if len(actual_tail) != tail_target_len or actual_tail != zero_tail:
                    raise OSError(
                        f"Tail zero read-back verification failed ({len(actual_tail)}/{tail_target_len} bytes)."
                    )
        finally:
            os.close(fd)
        if log:
            log(f"Zeroed and verified MBR & primary/backup GPT sectors on {target}.")
        return True
    except OSError as exc:
        if log:
            log(f"MBR/GPT zero wipe failed ({exc}).")
        return False


def _detect_bcp47_locale() -> str:
    """Detect current host locale formatted as BCP-47 (e.g. 'en-US') for autounattend.xml."""
    try:
        lang, _enc = locale.getlocale()
    except Exception:
        lang = None
    if not lang:
        lang = os.environ.get("LC_ALL") or os.environ.get("LANG") or ""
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


def _refuse_system_disk(device: UsbDevice) -> CanonicalDiskIdentity:
    return assert_safe_target_device(device)
