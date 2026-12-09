"""Detailed inspection, pure-Python ISO9660/Joliet extraction, and checksums."""

from __future__ import annotations

import hashlib
import os
import struct
import time
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Callable, Optional

from imaging.compressed import is_compressed_image, open_image_stream

SECTOR_SIZE = 2048
_JOLIET_ESCAPES = (b"%/@", b"%/C", b"%/E")


class ImageKind(Enum):
    ISO9660 = "iso9660"
    RAW = "raw"


@dataclass(frozen=True)
class ImageInfo:
    path: Path
    size: int
    kind: ImageKind
    has_eltorito: bool
    has_efi: bool
    looks_like_windows: bool
    volume_label: str = ""
    is_hybrid: bool = False
    is_udf: bool = False
    is_joliet: bool = False
    is_compressed: bool = False
    persistence_capable: bool = False
    persistence_label: str = "writable"
    has_large_wim: bool = False

    def describe(self) -> str:
        parts = ["ISO 9660" if self.kind is ImageKind.ISO9660 else "raw image"]
        if self.is_compressed:
            parts.append("compressed stream")
        if self.is_joliet:
            parts.append("Joliet")
        if self.is_hybrid:
            parts.append("ISOHybrid")
        if self.has_eltorito:
            parts.append("El Torito")
        if self.has_efi:
            parts.append("EFI boot file")
        if self.looks_like_windows:
            parts.append("Windows layout")
        elif self.persistence_capable:
            parts.append(f"Linux Live ({self.persistence_label})")
        return ", ".join(parts)


@dataclass(frozen=True)
class ChecksumResult:
    path: Path
    size: int
    md5: str
    sha1: str
    sha256: str
    sha512: str
    elapsed_seconds: float


def probe_image(path: Path) -> ImageInfo:
    """Inspect ISO9660/Joliet volume descriptors, MBR/GPT hybrid headers, El Torito, and OS layout."""
    if not path.is_file():
        raise ValueError(f"Image file not found: {path}")
    disk_size = path.stat().st_size
    if disk_size <= 0:
        raise ValueError("Image file is empty.")

    compressed = is_compressed_image(path)
    with open_image_stream(path) as (handle, stream_size):
        sample = handle.read(2 * 1024 * 1024)
        effective_size = stream_size if stream_size > 0 else disk_size

    kind = ImageKind.RAW
    volume_label = ""
    is_hybrid = False
    is_udf = False
    is_joliet = False
    has_eltorito = b"EL TORITO SPECIFICATION" in sample

    # Detect Hybrid MBR/GPT partition table in sector 0 / sector 1
    if len(sample) >= 512 and sample[510:512] == b"\x55\xaa":
        for idx in range(4):
            entry = sample[446 + idx * 16 : 462 + idx * 16]
            if len(entry) == 16:
                ptype = entry[4]
                sectors = struct.unpack("<I", entry[12:16])[0]
                if ptype != 0 and sectors > 0:
                    is_hybrid = True
                    break
    if len(sample) >= 520 and sample[512:520] == b"EFI PART":
        is_hybrid = True

    # Walk ISO9660 / UDF descriptors starting at sector 16 (0x8000)
    if len(sample) >= 0x8000 + SECTOR_SIZE:
        for sec in range(16, 48):
            off = sec * SECTOR_SIZE
            if off + SECTOR_SIZE > len(sample):
                break
            block = sample[off : off + SECTOR_SIZE]
            ident = block[1:6]
            vd_type = block[0]
            if ident == b"CD001":
                if vd_type == 1:
                    kind = ImageKind.ISO9660
                    pvd_label = block[40:72].decode("ascii", errors="ignore").strip()
                    if pvd_label:
                        volume_label = pvd_label
                elif vd_type == 2:
                    esc = block[88:120]
                    if any(seq in esc for seq in _JOLIET_ESCAPES):
                        is_joliet = True
                        j_label = block[40:72].decode("utf-16-be", errors="ignore").strip("\x00 ")
                        if j_label:
                            volume_label = j_label
                elif vd_type == 0:
                    if b"EL TORITO" in block[7:39].upper():
                        has_eltorito = True
                elif vd_type == 255:
                    break
            elif ident in (b"BEA01", b"NSR02", b"NSR03", b"TEA01"):
                is_udf = True

    upper = sample.upper()
    has_efi = (
        b"EFI/BOOT/" in upper
        or b"EFI\\BOOT\\" in upper
        or b"BOOTX64.EFI" in upper
        or b"BOOTAA64.EFI" in upper
    )
    looks_like_windows = (
        b"BOOTMGR" in upper
        or b"SOURCES/BOOT.WIM" in upper
        or b"SOURCES\\BOOT.WIM" in upper
        or b"SOURCES/INSTALL.WIM" in upper
        or b"SOURCES/INSTALL.ESD" in upper
    )
    low_name = path.name.lower()
    is_debian_live = b"/LIVE/" in upper or "debian" in low_name or "kali" in low_name
    persistence_capable = not looks_like_windows and (
        b"/CASPER/" in upper
        or b"CASPER" in upper
        or is_debian_live
        or any(d in low_name for d in ("ubuntu", "mint", "pop", "zorin"))
    )
    persistence_label = "persistence" if is_debian_live else "writable"
    has_large_wim = looks_like_windows and effective_size > 4 * 1024 ** 3

    if not volume_label:
        volume_label = path.stem[:32]

    return ImageInfo(
        path=path,
        size=effective_size,
        kind=kind,
        has_eltorito=has_eltorito,
        has_efi=has_efi,
        looks_like_windows=looks_like_windows,
        volume_label=volume_label,
        is_hybrid=is_hybrid,
        is_udf=is_udf,
        is_joliet=is_joliet,
        is_compressed=compressed,
        persistence_capable=persistence_capable,
        persistence_label=persistence_label,
        has_large_wim=has_large_wim,
    )


def _collect_iso_entries(f, iso_size: int) -> tuple[bool, int, list[tuple[str, int, int]]]:
    """Locate ISO9660/Joliet root descriptor and enumerate (rel_path, lba, size) files."""
    root_lba = 0
    root_size = 0
    joliet_lba = 0
    joliet_size = 0
    for sec in range(16, 48):
        off = sec * SECTOR_SIZE
        if off + SECTOR_SIZE > iso_size:
            break
        f.seek(off)
        block = f.read(SECTOR_SIZE)
        if len(block) < SECTOR_SIZE:
            break
        if block[1:6] == b"CD001":
            if block[0] == 1:
                root_lba = struct.unpack("<I", block[158:162])[0]
                root_size = struct.unpack("<I", block[166:170])[0]
            elif block[0] == 2 and any(seq in block[88:120] for seq in _JOLIET_ESCAPES):
                joliet_lba = struct.unpack("<I", block[158:162])[0]
                joliet_size = struct.unpack("<I", block[166:170])[0]
            elif block[0] == 255:
                break

    use_joliet = joliet_lba > 0 and joliet_size > 0
    start_lba = joliet_lba if use_joliet else root_lba
    start_size = joliet_size if use_joliet else root_size
    if start_lba <= 0 or start_size <= 0:
        return False, 0, []

    files: list[tuple[str, int, int]] = []
    dirs: list[str] = []

    def collect(lba: int, size: int, rel_prefix: str) -> None:
        if (lba * SECTOR_SIZE + size) > iso_size:
            return
        f.seek(lba * SECTOR_SIZE)
        data = f.read(size)
        pos = 0
        while pos < len(data):
            rec_len = data[pos]
            if rec_len == 0:
                pos = ((pos // SECTOR_SIZE) + 1) * SECTOR_SIZE
                continue
            if pos + rec_len > len(data):
                break
            rec = data[pos : pos + rec_len]
            pos += rec_len
            if len(rec) < 34:
                continue
            child_lba = struct.unpack("<I", rec[2:6])[0]
            child_size = struct.unpack("<I", rec[10:14])[0]
            flags = rec[25]
            name_len = rec[32]
            raw_name = rec[33 : 33 + name_len]
            if raw_name in (b"\x00", b"\x01"):
                continue
            if use_joliet:
                if len(raw_name) % 2 == 1:
                    raw_name = raw_name[:-1]
                name = raw_name.decode("utf-16-be", errors="ignore").rstrip("\x00")
            else:
                name = raw_name.decode("ascii", errors="ignore")
            if ";" in name:
                name = name.split(";", 1)[0]
            name = name.strip("/\\")
            if not name or ".." in name.split("/"):
                continue
            rel = f"{rel_prefix}/{name}" if rel_prefix else name
            if flags & 0x02:
                dirs.append(rel)
                collect(child_lba, child_size, rel)
            else:
                files.append((rel, child_lba, child_size))

    collect(start_lba, start_size, "")
    return True, start_lba, files


def build_iso_file_manifest(
    iso_path: Path,
    cancel_check: Optional[Callable[[], bool]] = None,
) -> dict[str, str]:
    """Compute expected {rel_posix_path: sha256_hex} directly from an ISO9660/Joliet source image."""
    if not iso_path.is_file():
        return {}
    iso_size = iso_path.stat().st_size
    manifest: dict[str, str] = {}
    with iso_path.open("rb") as f:
        ok, _start_lba, files = _collect_iso_entries(f, iso_size)
        if not ok:
            return {}
        for rel, lba, fsize in files:
            if cancel_check and cancel_check():
                raise InterruptedError("ISO manifest scan cancelled.")
            h = hashlib.sha256()
            f.seek(lba * SECTOR_SIZE)
            remaining = fsize
            while remaining > 0:
                if cancel_check and cancel_check():
                    raise InterruptedError("ISO manifest scan cancelled.")
                chunk = f.read(min(1024 * 1024, remaining))
                if not chunk:
                    break
                h.update(chunk)
                remaining -= len(chunk)
            manifest[rel] = h.hexdigest()
    return manifest


def extract_iso_python(
    iso_path: Path,
    dest_dir: Path,
    progress_cb: Optional[Callable[[int, str], None]] = None,
    cancel_check: Optional[Callable[[], bool]] = None,
    manifest_out: Optional[dict[str, str]] = None,
) -> tuple[bool, str]:
    """Pure-Python ISO9660/Joliet extractor requiring no external tools or loop mounts."""
    if not iso_path.is_file():
        return False, f"ISO not found: {iso_path}"
    dest_dir.mkdir(parents=True, exist_ok=True)
    iso_size = iso_path.stat().st_size

    with iso_path.open("rb") as f:
        ok, _start_lba, files_to_extract = _collect_iso_entries(f, iso_size)
        if not ok:
            return False, "No valid ISO9660/Joliet root directory found."

        total_bytes = sum(item[2] for item in files_to_extract) or 1
        written = 0
        for rel, lba, fsize in files_to_extract:
            if cancel_check and cancel_check():
                return False, "ISO extraction cancelled."
            out_path = dest_dir / rel
            out_path.parent.mkdir(parents=True, exist_ok=True)
            f.seek(lba * SECTOR_SIZE)
            remaining = fsize
            h = hashlib.sha256() if manifest_out is not None else None
            with out_path.open("wb") as out:
                while remaining > 0:
                    if cancel_check and cancel_check():
                        return False, "ISO extraction cancelled."
                    chunk = f.read(min(1024 * 1024, remaining))
                    if not chunk:
                        break
                    out.write(chunk)
                    if h is not None:
                        h.update(chunk)
                    remaining -= len(chunk)
                    written += len(chunk)
            if h is not None and manifest_out is not None:
                manifest_out[rel] = h.hexdigest()
            if progress_cb:
                pct = min(98, int((written * 100) / total_bytes))
                progress_cb(pct, f"Extracting {rel}… {pct}%")

    return True, f"Extracted {len(files_to_extract)} files via built-in ISO9660/Joliet reader."


def compute_checksums(
    path: Path,
    progress_cb: Callable[[int, str], None] | None = None,
    cancel_check: Callable[[], bool] | None = None,
) -> ChecksumResult:
    """Compute MD5, SHA1, SHA256, and SHA512 in a single streaming pass."""
    if not path.is_file():
        raise ValueError(f"Image file not found: {path}")
    total = path.stat().st_size
    md5 = hashlib.md5()
    sha1 = hashlib.sha1()
    sha256 = hashlib.sha256()
    sha512 = hashlib.sha512()

    t0 = time.monotonic()
    read_bytes = 0
    chunk_size = 1024 * 1024
    with path.open("rb") as handle:
        while True:
            if cancel_check and cancel_check():
                raise InterruptedError("Checksum calculation cancelled.")
            buf = handle.read(chunk_size)
            if not buf:
                break
            md5.update(buf)
            sha1.update(buf)
            sha256.update(buf)
            sha512.update(buf)
            read_bytes += len(buf)
            if progress_cb and total > 0:
                pct = min(99, int((read_bytes * 100) / total))
                progress_cb(pct, f"Hashing… {pct}%")

    elapsed = time.monotonic() - t0
    if progress_cb:
        progress_cb(100, f"Computed in {elapsed:.2f} s")
    return ChecksumResult(
        path=path,
        size=total,
        md5=md5.hexdigest(),
        sha1=sha1.hexdigest(),
        sha256=sha256.hexdigest(),
        sha512=sha512.hexdigest(),
        elapsed_seconds=elapsed,
    )
