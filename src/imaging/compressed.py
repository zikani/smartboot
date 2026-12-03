"""Streaming decompression support (Rufus 'bled' equivalent) for .gz, .xz, .bz2, .zip images."""

from __future__ import annotations

import bz2
import contextlib
import gzip
import lzma
import zipfile
from pathlib import Path
from typing import BinaryIO, Iterator


COMPRESSED_EXTENSIONS = (".gz", ".xz", ".bz2", ".zip")


def is_compressed_image(path: Path) -> bool:
    return path.suffix.lower() in COMPRESSED_EXTENSIONS


@contextlib.contextmanager
def open_image_stream(path: Path) -> Iterator[tuple[BinaryIO, int]]:
    """Open an uncompressed or compressed image stream yielding (file_obj, estimated_size)."""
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
    if ext == ".zip":
        with zipfile.ZipFile(path, "r") as zf:
            members = [
                m for m in zf.infolist()
                if not m.is_dir() and m.filename.lower().endswith((".iso", ".img", ".dd", ".bin", ".raw"))
            ]
            target = members[0] if members else next((m for m in zf.infolist() if not m.is_dir()), None)
            if target is None:
                raise ValueError(f"No image file found inside archive: {path.name}")
            with zf.open(target, "r") as member_stream:
                yield member_stream, target.file_size
        return

    with path.open("rb") as raw:
        yield raw, path.stat().st_size
