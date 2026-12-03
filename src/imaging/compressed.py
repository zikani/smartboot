"""Streaming decompression and Fixed VHD container support for SmartBoot (.gz, .xz, .bz2, .zst, .zip, .vhd)."""

from __future__ import annotations

import bz2
import contextlib
import gzip
import lzma
import shutil
import struct
import subprocess
import uuid
import zipfile
from pathlib import Path
from typing import BinaryIO, Iterator


COMPRESSED_EXTENSIONS = (".gz", ".xz", ".bz2", ".zst", ".zip", ".vhd")


def is_compressed_image(path: Path) -> bool:
    return path.suffix.lower() in COMPRESSED_EXTENSIONS


def build_vhd_footer(disk_size_bytes: int) -> bytes:
    """Build a valid 512-byte Connectix Fixed VHD footer with CHS geometry and checksum."""
    size = max(512, disk_size_bytes - (disk_size_bytes % 512))
    total_sectors = size // 512

    # Standard Microsoft VHD CHS calculation
    if total_sectors > 65535 * 16 * 255:
        total_sectors = 65535 * 16 * 255
    if total_sectors >= 65535 * 16 * 63:
        spt = 255
        heads = 16
        cyls = total_sectors // (spt * heads)
    else:
        spt = 17
        cyls_times_heads = total_sectors // spt
        heads = max(4, (cyls_times_heads + 1023) // 1024)
        if cyls_times_heads >= heads * 1024 or heads > 16:
            spt = 31
            heads = 16
            cyls_times_heads = total_sectors // spt
        if cyls_times_heads >= heads * 1024:
            spt = 63
            heads = 16
            cyls_times_heads = total_sectors // spt
        cyls = max(1, cyls_times_heads // heads)

    footer = bytearray(512)
    footer[0:8] = b"conectix"
    struct.pack_into(">I", footer, 8, 0x00000002)     # Features (reserved)
    struct.pack_into(">I", footer, 12, 0x00010000)    # File Format Version 1.0
    struct.pack_into(">Q", footer, 16, 0xFFFFFFFFFFFFFFFF)  # Data Offset (Fixed Disk)
    struct.pack_into(">I", footer, 24, 0)             # TimeStamp
    footer[28:32] = b"smbt"                           # Creator Application
    struct.pack_into(">I", footer, 32, 0x00020000)    # Creator Version 2.0
    footer[36:40] = b"Wi2k"                           # Creator Host OS
    struct.pack_into(">QQ", footer, 40, size, size)   # Original Size, Current Size
    struct.pack_into(">HBB", footer, 56, min(65535, cyls), heads, spt)
    struct.pack_into(">I", footer, 60, 2)             # Disk Type = 2 (Fixed hard disk)
    footer[68:84] = uuid.uuid4().bytes

    # One's-complement 32-bit checksum over all 512 bytes with checksum field [64:68] == 0
    total = sum(footer)
    struct.pack_into(">I", footer, 64, (~total) & 0xFFFFFFFF)
    return bytes(footer)


class _BoundedBinaryReader:
    """File-like wrapper exposing only the first `limit` bytes of an underlying stream."""

    def __init__(self, inner: BinaryIO, limit: int) -> None:
        self._inner = inner
        self._limit = limit
        self._pos = 0

    def read(self, n: int = -1) -> bytes:
        rem = max(0, self._limit - self._pos)
        if n is None or n < 0:
            to_read = rem
        else:
            to_read = min(n, rem)
        if to_read == 0:
            return b""
        data = self._inner.read(to_read)
        self._pos += len(data)
        return data

    def close(self) -> None:
        self._inner.close()


@contextlib.contextmanager
def open_image_stream(path: Path) -> Iterator[tuple[BinaryIO, int]]:
    """Open an uncompressed, compressed, or Fixed VHD image stream yielding (file_obj, estimated_size)."""
    ext = path.suffix.lower()
    if ext == ".gz":
        with gzip.open(path, "rb") as gz:
            yield gz, 0
        return
    if ext == ".bz2":
        with bz2.open(path, "rb") as bz:
            yield bz, 0
        return
    if ext == ".xz":
        with lzma.open(path, "rb") as xz:
            yield xz, 0
        return
    if ext == ".zst":
        zstd_bin = shutil.which("zstd")
        if zstd_bin:
            proc = subprocess.Popen([zstd_bin, "-dc", str(path)], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            try:
                assert proc.stdout is not None
                yield proc.stdout, 0  # type: ignore[misc]
            finally:
                proc.terminate()
                proc.wait(timeout=5)
            return
        raise RuntimeError("Decompressing .zst images requires 'zstd' installed in PATH.")
    if ext == ".vhd":
        fsize = path.stat().st_size
        with path.open("rb") as raw:
            if fsize > 512:
                raw.seek(fsize - 512)
                tail = raw.read(512)
                raw.seek(0)
                if tail[:8] == b"conectix":
                    yield _BoundedBinaryReader(raw, fsize - 512), fsize - 512  # type: ignore[misc]
                    return
            yield raw, fsize
        return
    if ext == ".zip":
        with zipfile.ZipFile(path, "r") as zf:
            members = [
                m for m in zf.infolist()
                if not m.is_dir() and m.filename.lower().endswith((".iso", ".img", ".dd", ".bin", ".raw", ".vhd"))
            ]
            target = members[0] if members else next((m for m in zf.infolist() if not m.is_dir()), None)
            if target is None:
                raise ValueError(f"No image file found inside archive: {path.name}")
            with zf.open(target, "r") as member_stream:
                yield member_stream, target.file_size
        return

    with path.open("rb") as raw:
        yield raw, path.stat().st_size
