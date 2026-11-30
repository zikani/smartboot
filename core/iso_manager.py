"""
ISO Manager — Pure-Python ISO9660 / Joliet / El Torito / Hybrid / UDF analyzer,
extractor, and single-pass multi-hash checksum engine.
"""

from __future__ import annotations

import hashlib
import json
import os
import struct
import time
from typing import Callable, Dict, List, Optional, Tuple

from core.models import (
    ChecksumResult,
    FileSystemType,
    ISOInfo,
    PartitionScheme,
    TargetSystem,
    WriteMode,
)
from core.usb_manager import format_bytes
from utils.logger import default_logger as logger

SECTOR_SIZE = 2048
PVD_OFFSET = 16 * SECTOR_SIZE  # 0x8000

# Joliet UCS-2BE escape sequences in Supplementary Volume Descriptor bytes 88..120
_JOLIET_ESCAPES = (b"%/@", b"%/C", b"%/E")


class ISOManager:
    """Inspects bootable ISO/IMG images, computes checksums, and stores recent history."""

    SUPPORTED_EXTENSIONS = (".iso", ".img", ".bin", ".raw")
    MAX_HISTORY = 12

    def __init__(self, history_path: Optional[str] = None) -> None:
        self._history_path = history_path or self._default_history_path()

    @staticmethod
    def _default_history_path() -> str:
        cfg_root = os.environ.get("XDG_CONFIG_HOME") or os.path.join(
            os.path.expanduser("~"), ".config"
        )
        cfg_dir = os.path.join(cfg_root, "smartboot")
        try:
            os.makedirs(cfg_dir, exist_ok=True)
            return os.path.join(cfg_dir, "history.json")
        except OSError:
            import tempfile

            return os.path.join(tempfile.gettempdir(), "smartboot_history.json")

    def validate_image(self, path: str) -> Tuple[bool, str]:
        if not path:
            return False, "No image path provided."
        if not os.path.isfile(path):
            return False, f"File does not exist: {path}"
        size = os.path.getsize(path)
        if size < 512:
            return False, "File is too small to be a valid disk or ISO image (< 512 bytes)."
        ext = os.path.splitext(path)[1].lower()
        if ext and ext not in self.SUPPORTED_EXTENSIONS:
            return False, f"Unsupported image extension '{ext}'. Expected .iso or .img."
        return True, ""

    def inspect_image(self, path: str) -> ISOInfo:
        """Analyze an ISO or raw disk image by parsing real binary volume descriptors."""
        ok, err = self.validate_image(path)
        if not ok:
            raise ValueError(err)

        size_bytes = os.path.getsize(path)
        filename = os.path.basename(path)

        is_iso9660 = False
        is_joliet = False
        is_udf = False
        is_hybrid = False
        has_bios_boot = False
        has_efi_boot = False
        has_install_wim_over_4gb = False
        volume_label = ""
        publisher = ""
        application_id = ""
        detected_files: List[str] = []

        with open(path, "rb") as f:
            head = f.read(1024)
            if len(head) >= 512 and head[510:512] == b"\x55\xaa":
                for idx in range(4):
                    entry = head[446 + idx * 16 : 462 + idx * 16]
                    if len(entry) == 16:
                        ptype = entry[4]
                        sectors = struct.unpack("<I", entry[12:16])[0]
                        if ptype != 0 and sectors > 0:
                            is_hybrid = True
                            break
            if len(head) >= 520 and head[512:520] == b"EFI PART":
                is_hybrid = True

            root_lba = 0
            root_size = 0
            joliet_lba = 0
            joliet_size = 0
            boot_catalog_lba: Optional[int] = None

            if size_bytes >= PVD_OFFSET + SECTOR_SIZE:
                sector_idx = 16
                while sector_idx < 48:
                    offset = sector_idx * SECTOR_SIZE
                    if offset + SECTOR_SIZE > size_bytes:
                        break
                    f.seek(offset)
                    sec = f.read(SECTOR_SIZE)
                    if len(sec) < SECTOR_SIZE:
                        break

                    vd_type = sec[0]
                    ident = sec[1:6]

                    if ident == b"CD001":
                        if vd_type == 1:  # Primary Volume Descriptor
                            is_iso9660 = True
                            volume_label = sec[40:72].decode("ascii", errors="ignore").strip()
                            publisher = sec[318:446].decode("ascii", errors="ignore").strip()
                            application_id = sec[574:702].decode("ascii", errors="ignore").strip()
                            root_lba = struct.unpack("<I", sec[158:162])[0]
                            root_size = struct.unpack("<I", sec[166:170])[0]
                        elif vd_type == 2:  # Supplementary Volume Descriptor (check Joliet)
                            esc = sec[88:120]
                            if any(seq in esc for seq in _JOLIET_ESCAPES):
                                is_joliet = True
                                joliet_lba = struct.unpack("<I", sec[158:162])[0]
                                joliet_size = struct.unpack("<I", sec[166:170])[0]
                                j_label = sec[40:72].decode("utf-16-be", errors="ignore").strip("\x00 ")
                                if j_label:
                                    volume_label = j_label
                        elif vd_type == 0:  # El Torito Boot Record
                            boot_sys = sec[7:39].rstrip(b"\x00").decode("ascii", errors="ignore")
                            if "EL TORITO" in boot_sys.upper():
                                has_bios_boot = True
                                boot_catalog_lba = struct.unpack("<I", sec[71:75])[0]
                        elif vd_type == 255:
                            break
                    elif ident in (b"BEA01", b"NSR02", b"NSR03", b"TEA01"):
                        is_udf = True
                    else:
                        if is_iso9660:
                            break
                    sector_idx += 1

            # El Torito Boot Catalog
            if boot_catalog_lba and (boot_catalog_lba * SECTOR_SIZE + 128) <= size_bytes:
                f.seek(boot_catalog_lba * SECTOR_SIZE)
                catalog = f.read(SECTOR_SIZE)
                if len(catalog) >= 64 and catalog[0] == 0x01:
                    if catalog[1] == 0xEF:
                        has_efi_boot = True
                    for pos in range(32, len(catalog) - 31, 32):
                        rec = catalog[pos : pos + 32]
                        header_ind = rec[0]
                        if header_ind in (0x90, 0x91):
                            plat = rec[1]
                            if plat == 0xEF:
                                has_efi_boot = True
                            elif plat == 0x00:
                                has_bios_boot = True
                        elif header_ind == 0x88:
                            has_bios_boot = True

            # Walk Joliet directory tree if present, otherwise ISO9660
            use_lba = joliet_lba if (is_joliet and joliet_lba > 0) else root_lba
            use_size = joliet_size if (is_joliet and joliet_size > 0) else root_size
            file_sizes: Dict[str, int] = {}
            if (is_iso9660 or is_joliet) and use_lba > 0 and use_size > 0:
                file_sizes = self._walk_iso_dir(
                    f, use_lba, use_size, size_bytes, joliet=is_joliet, depth=3
                )
                detected_files = sorted(file_sizes.keys())
                for rel_path, fsize in file_sizes.items():
                    low = rel_path.lower()
                    if "/efi/boot/" in low or low.endswith("bootx64.efi"):
                        has_efi_boot = True
                    if ("sources/install.wim" in low or "sources/install.esd" in low) and fsize >= 4 * 1024 ** 3:
                        has_install_wim_over_4gb = True

        os_type, win_hint, persistence_capable, persistence_label = self._classify_os(
            filename=filename,
            volume_label=volume_label,
            application_id=application_id,
            publisher=publisher,
            files=detected_files,
            is_iso9660=is_iso9660,
            is_udf=is_udf,
            is_hybrid=is_hybrid,
        )

        rec_scheme, rec_target, rec_fs, rec_mode = self._compute_recommendations(
            os_type=os_type,
            size_bytes=size_bytes,
            has_bios_boot=has_bios_boot,
            has_efi_boot=has_efi_boot,
            has_install_wim_over_4gb=has_install_wim_over_4gb,
        )

        info = ISOInfo(
            path=path,
            filename=filename,
            size_bytes=size_bytes,
            size_display=format_bytes(size_bytes),
            os_type=os_type,
            volume_label=volume_label or os.path.splitext(filename)[0][:32],
            publisher=publisher,
            application_id=application_id,
            is_iso9660=is_iso9660,
            is_joliet=is_joliet,
            is_udf=is_udf,
            is_hybrid=is_hybrid,
            has_bios_boot=has_bios_boot,
            has_efi_boot=has_efi_boot,
            has_install_wim_over_4gb=has_install_wim_over_4gb,
            persistence_capable=persistence_capable,
            persistence_label=persistence_label,
            windows_version_hint=win_hint,
            recommended_scheme=rec_scheme,
            recommended_target=rec_target,
            recommended_fs=rec_fs,
            recommended_write_mode=rec_mode,
            detected_files=detected_files[:200],
        )
        logger.info(
            f"ISO inspected: {filename} ({info.size_display}, type={info.os_type}, "
            f"joliet={info.is_joliet}, hybrid={info.is_hybrid}, efi={info.has_efi_boot})"
        )
        return info

    @staticmethod
    def _decode_dir_name(raw_name: bytes, joliet: bool) -> str:
        if joliet:
            # Joliet names are UTF-16BE
            if len(raw_name) % 2 == 1:
                raw_name = raw_name[:-1]
            name = raw_name.decode("utf-16-be", errors="ignore").rstrip("\x00")
        else:
            name = raw_name.decode("ascii", errors="ignore")
        if ";" in name:
            name = name.split(";", 1)[0]
        return name.rstrip(".")

    def _walk_iso_dir(
        self,
        f,
        lba: int,
        dir_size: int,
        total_size: int,
        joliet: bool = False,
        prefix: str = "",
        depth: int = 3,
    ) -> Dict[str, int]:
        found: Dict[str, int] = {}
        if depth <= 0 or lba <= 0 or dir_size <= 0:
            return found
        offset = lba * SECTOR_SIZE
        if offset >= total_size:
            return found
        read_len = min(dir_size, 256 * 1024, total_size - offset)
        f.seek(offset)
        data = f.read(read_len)

        pos = 0
        subdirs: List[Tuple[str, int, int]] = []
        while pos < len(data):
            rec_len = data[pos]
            if rec_len == 0:
                next_sec = ((pos // SECTOR_SIZE) + 1) * SECTOR_SIZE
                if next_sec >= len(data):
                    break
                pos = next_sec
                continue
            if pos + rec_len > len(data) or rec_len < 34:
                break
            rec = data[pos : pos + rec_len]
            pos += rec_len

            ext_lba = struct.unpack("<I", rec[2:6])[0]
            ext_size = struct.unpack("<I", rec[10:14])[0]
            flags = rec[25]
            name_len = rec[32]
            if 33 + name_len > len(rec):
                continue
            raw_name = rec[33 : 33 + name_len]
            if raw_name in (b"\x00", b"\x01"):
                continue

            name = self._decode_dir_name(raw_name, joliet=joliet)
            if not name:
                continue

            rel = f"{prefix}/{name}"
            if flags & 0x02:
                subdirs.append((rel, ext_lba, ext_size))
            else:
                found[rel] = ext_size

        for sub_rel, sub_lba, sub_size in subdirs:
            found.update(
                self._walk_iso_dir(
                    f, sub_lba, sub_size, total_size, joliet=joliet, prefix=sub_rel, depth=depth - 1
                )
            )
        return found

    def _classify_os(
        self,
        filename: str,
        volume_label: str,
        application_id: str,
        publisher: str,
        files: List[str],
        is_iso9660: bool,
        is_udf: bool,
        is_hybrid: bool,
    ) -> Tuple[str, str, bool, str]:
        joined_meta = " ".join([filename, volume_label, application_id, publisher]).lower()
        lower_files = {p.lower() for p in files}

        has_win_files = any(
            ("/sources/install." in p or "/bootmgr" in p or "/sources/boot.wim" in p)
            for p in lower_files
        )
        if has_win_files or "windows" in joined_meta or "win10" in joined_meta or "win11" in joined_meta:
            hint = (
                "Windows 11"
                if ("win11" in joined_meta or "226" in joined_meta or "261" in joined_meta)
                else ("Windows 10" if "win10" in joined_meta else "Windows")
            )
            return "Windows", hint, False, "writable"

        if any(("kernel.sys" in p or "freedos" in p) for p in lower_files) or "freedos" in joined_meta:
            return "FreeDOS", "", False, "writable"

        linux_markers = (
            "/casper/",
            "/live/",
            "/isolinux/",
            "/syslinux/",
            "/boot/grub/",
            "vmlinuz",
            "initrd",
        )
        has_linux_files = any(any(m in p for m in linux_markers) for p in lower_files)
        linux_distros = (
            "ubuntu", "debian", "fedora", "arch", "mint", "kali", "manjaro",
            "opensuse", "centos", "rocky", "alma", "pop", "zorin", "linux",
        )
        if has_linux_files or any(d in joined_meta for d in linux_distros):
            is_debian_live = any("/live/" in p for p in lower_files) or "debian" in joined_meta or "kali" in joined_meta
            is_ubuntu_live = any("/casper/" in p for p in lower_files) or any(
                d in joined_meta for d in ("ubuntu", "mint", "pop", "zorin")
            )
            persistence = is_debian_live or is_ubuntu_live
            p_label = "persistence" if is_debian_live and not is_ubuntu_live else "writable"
            return "Linux", "", persistence, p_label

        if not is_iso9660 and not is_udf and is_hybrid:
            return "Raw Image", "", False, "writable"

        return "Generic", "", False, "writable"

    def _compute_recommendations(
        self,
        os_type: str,
        size_bytes: int,
        has_bios_boot: bool,
        has_efi_boot: bool,
        has_install_wim_over_4gb: bool,
    ) -> Tuple[PartitionScheme, TargetSystem, FileSystemType, WriteMode]:
        if os_type == "FreeDOS":
            return PartitionScheme.MBR, TargetSystem.BIOS, FileSystemType.FAT32, WriteMode.ISO

        if os_type == "Windows":
            fs = (
                FileSystemType.NTFS
                if (has_install_wim_over_4gb or size_bytes > 4 * 1024 ** 3)
                else FileSystemType.FAT32
            )
            if has_efi_boot:
                return PartitionScheme.GPT, TargetSystem.UEFI, fs, WriteMode.ISO
            return PartitionScheme.MBR, TargetSystem.BIOS, fs, WriteMode.ISO

        if os_type == "Linux":
            if has_efi_boot and has_bios_boot:
                scheme, target = PartitionScheme.MBR, TargetSystem.DUAL
            elif has_efi_boot:
                scheme, target = PartitionScheme.GPT, TargetSystem.UEFI
            else:
                scheme, target = PartitionScheme.MBR, TargetSystem.BIOS
            fs = FileSystemType.FAT32 if size_bytes <= 32 * 1024 ** 3 else FileSystemType.LARGE_FAT32
            return scheme, target, fs, WriteMode.ISO

        if os_type == "Raw Image":
            return PartitionScheme.MBR, TargetSystem.BIOS, FileSystemType.FAT32, WriteMode.DD

        return (
            PartitionScheme.GPT if has_efi_boot else PartitionScheme.MBR,
            TargetSystem.UEFI if has_efi_boot else TargetSystem.BIOS,
            FileSystemType.FAT32,
            WriteMode.ISO,
        )

    # ------------------------------------------------------------------
    # Multi-hash Checksum engine
    # ------------------------------------------------------------------

    def compute_all_checksums(
        self,
        path: str,
        progress_cb: Optional[Callable[[int, str], None]] = None,
        cancel_flag: Optional[Callable[[], bool]] = None,
    ) -> ChecksumResult:
        if not os.path.isfile(path):
            raise FileNotFoundError(f"File not found: {path}")

        total = os.path.getsize(path)
        h_md5 = hashlib.md5()
        h_sha1 = hashlib.sha1()
        h_sha256 = hashlib.sha256()
        h_sha512 = hashlib.sha512()

        chunk_size = 1024 * 1024
        processed = 0
        t0 = time.monotonic()

        with open(path, "rb") as f:
            while True:
                if cancel_flag and cancel_flag():
                    raise InterruptedError("Checksum calculation cancelled.")
                buf = f.read(chunk_size)
                if not buf:
                    break
                h_md5.update(buf)
                h_sha1.update(buf)
                h_sha256.update(buf)
                h_sha512.update(buf)
                processed += len(buf)
                if progress_cb and total > 0:
                    pct = min(99, int((processed * 100) / total))
                    elapsed = max(0.001, time.monotonic() - t0)
                    speed = processed / (1024 * 1024) / elapsed
                    progress_cb(pct, f"Hashing… {pct}% ({speed:.1f} MB/s)")

        elapsed = time.monotonic() - t0
        if progress_cb:
            progress_cb(100, f"Completed in {elapsed:.2f}s")

        return ChecksumResult(
            path=path,
            size_bytes=total,
            md5=h_md5.hexdigest(),
            sha1=h_sha1.hexdigest(),
            sha256=h_sha256.hexdigest(),
            sha512=h_sha512.hexdigest(),
            elapsed_seconds=elapsed,
        )

    # ------------------------------------------------------------------
    # Pure-Python ISO9660 / Joliet file extraction
    # ------------------------------------------------------------------

    def extract_iso9660(
        self,
        iso_path: str,
        dest_dir: str,
        progress_cb: Optional[Callable[[int, str], None]] = None,
        cancel_flag: Optional[Callable[[], bool]] = None,
    ) -> int:
        """
        Extract all files from an ISO9660 / Joliet image using pure Python.
        Prefers Joliet tree when present so long mixed-case filenames are preserved.
        """
        os.makedirs(dest_dir, exist_ok=True)
        total_size = os.path.getsize(iso_path)

        with open(iso_path, "rb") as f:
            root_lba = 0
            root_size = 0
            joliet = False

            for sector_idx in range(16, 48):
                offset = sector_idx * SECTOR_SIZE
                if offset + SECTOR_SIZE > total_size:
                    break
                f.seek(offset)
                sec = f.read(SECTOR_SIZE)
                if len(sec) < SECTOR_SIZE or sec[1:6] != b"CD001":
                    break
                vd_type = sec[0]
                if vd_type == 1 and root_lba == 0:
                    root_lba = struct.unpack("<I", sec[158:162])[0]
                    root_size = struct.unpack("<I", sec[166:170])[0]
                elif vd_type == 2 and any(seq in sec[88:120] for seq in _JOLIET_ESCAPES):
                    root_lba = struct.unpack("<I", sec[158:162])[0]
                    root_size = struct.unpack("<I", sec[166:170])[0]
                    joliet = True
                elif vd_type == 255:
                    break

            if root_lba <= 0:
                raise ValueError("Not a valid ISO9660/Joliet image.")

            entries = self._collect_iso_entries(f, root_lba, root_size, total_size, joliet=joliet)
            total_file_bytes = sum(sz for _, _, sz, is_dir in entries if not is_dir)
            written_bytes = 0
            files_count = 0

            for rel_path, ext_lba, ext_size, is_dir in entries:
                if cancel_flag and cancel_flag():
                    raise InterruptedError("ISO extraction cancelled.")
                safe_rel = rel_path.lstrip("/").replace("\\", "/")
                target = os.path.realpath(os.path.join(dest_dir, safe_rel))
                if not target.startswith(os.path.realpath(dest_dir) + os.sep):
                    continue

                if is_dir:
                    os.makedirs(target, exist_ok=True)
                    continue

                os.makedirs(os.path.dirname(target), exist_ok=True)
                remaining = ext_size
                f.seek(ext_lba * SECTOR_SIZE)
                with open(target, "wb") as out:
                    while remaining > 0:
                        if cancel_flag and cancel_flag():
                            raise InterruptedError("ISO extraction cancelled.")
                        chunk = f.read(min(1024 * 1024, remaining))
                        if not chunk:
                            break
                        out.write(chunk)
                        remaining -= len(chunk)
                        written_bytes += len(chunk)
                        if progress_cb and total_file_bytes > 0:
                            pct = min(99, int((written_bytes * 100) / total_file_bytes))
                            progress_cb(pct, f"Extracting {safe_rel}")
                files_count += 1

        if progress_cb:
            progress_cb(100, f"Extracted {files_count} files")
        return files_count

    def _collect_iso_entries(
        self, f, lba: int, dir_size: int, total_size: int, joliet: bool = False, prefix: str = ""
    ) -> List[Tuple[str, int, int, bool]]:
        items: List[Tuple[str, int, int, bool]] = []
        offset = lba * SECTOR_SIZE
        if offset >= total_size or dir_size <= 0:
            return items
        f.seek(offset)
        data = f.read(min(dir_size, total_size - offset))

        pos = 0
        subdirs: List[Tuple[str, int, int]] = []
        while pos < len(data):
            rec_len = data[pos]
            if rec_len == 0:
                next_sec = ((pos // SECTOR_SIZE) + 1) * SECTOR_SIZE
                if next_sec >= len(data):
                    break
                pos = next_sec
                continue
            if pos + rec_len > len(data) or rec_len < 34:
                break
            rec = data[pos : pos + rec_len]
            pos += rec_len

            ext_lba = struct.unpack("<I", rec[2:6])[0]
            ext_size = struct.unpack("<I", rec[10:14])[0]
            flags = rec[25]
            name_len = rec[32]
            if 33 + name_len > len(rec):
                continue
            raw_name = rec[33 : 33 + name_len]
            if raw_name in (b"\x00", b"\x01"):
                continue

            name = self._decode_dir_name(raw_name, joliet=joliet)
            if not name:
                continue

            rel = f"{prefix}/{name}"
            is_dir = bool(flags & 0x02)
            items.append((rel, ext_lba, ext_size, is_dir))
            if is_dir:
                subdirs.append((rel, ext_lba, ext_size))

        for srel, slba, ssize in subdirs:
            items.extend(
                self._collect_iso_entries(f, slba, ssize, total_size, joliet=joliet, prefix=srel)
            )
        return items

    def get_history(self) -> List[Dict[str, str]]:
        if not os.path.isfile(self._history_path):
            return []
        try:
            with open(self._history_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, list) else []
        except Exception:
            return []

    def add_to_history(self, path: str) -> None:
        if not path:
            return
        history = [h for h in self.get_history() if h.get("path") != path]
        history.insert(
            0,
            {
                "path": path,
                "filename": os.path.basename(path),
                "added_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            },
        )
        history = history[: self.MAX_HISTORY]
        try:
            os.makedirs(os.path.dirname(self._history_path), exist_ok=True)
            with open(self._history_path, "w", encoding="utf-8") as f:
                json.dump(history, f, indent=2)
        except OSError:
            pass

    def clear_history(self) -> None:
        try:
            if os.path.isfile(self._history_path):
                os.remove(self._history_path)
        except OSError:
            pass
