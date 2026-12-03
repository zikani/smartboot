"""Detailed inspection and checksum computation for ISO and raw disk images."""

from __future__ import annotations

import hashlib
import struct
import time
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Callable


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
    persistence_capable: bool = False
    has_large_wim: bool = False

    def describe(self) -> str:
        parts = ["ISO 9660" if self.kind is ImageKind.ISO9660 else "raw image"]
        if self.is_hybrid:
            parts.append("ISOHybrid")
        if self.has_eltorito:
            parts.append("El Torito")
        if self.has_efi:
            parts.append("EFI boot file")
        if self.looks_like_windows:
            parts.append("Windows layout")
        elif self.persistence_capable:
            parts.append("Linux Live")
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
    """Inspect ISO9660 volume descriptors, MBR/GPT hybrid headers, El Torito, and OS layout."""
    if not path.is_file():
        raise ValueError(f"Image file not found: {path}")
    size = path.stat().st_size
    if size <= 0:
        raise ValueError("Image file is empty.")

    with path.open("rb") as handle:
        sample = handle.read(2 * 1024 * 1024)

    kind = ImageKind.RAW
    volume_label = ""
    is_hybrid = False
    is_udf = False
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
    if len(sample) >= 0x8000 + 2048:
        for sec in range(16, 48):
            off = sec * 2048
            if off + 2048 > len(sample):
                break
            block = sample[off : off + 2048]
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
                    if any(seq in esc for seq in (b"%/@", b"%/C", b"%/E")):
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
    persistence_capable = not looks_like_windows and (
        b"/CASPER/" in upper
        or b"CASPER" in upper
        or b"/LIVE/" in upper
        or any(d in low_name for d in ("ubuntu", "debian", "mint", "kali", "pop", "zorin"))
    )
    has_large_wim = looks_like_windows and size > 4 * 1024 ** 3

    if not volume_label:
        volume_label = path.stem[:32]

    return ImageInfo(
        path=path,
        size=size,
        kind=kind,
        has_eltorito=has_eltorito,
        has_efi=has_efi,
        looks_like_windows=looks_like_windows,
        volume_label=volume_label,
        is_hybrid=is_hybrid,
        is_udf=is_udf,
        persistence_capable=persistence_capable,
        has_large_wim=has_large_wim,
    )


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
