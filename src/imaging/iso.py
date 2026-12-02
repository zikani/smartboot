"""Lightweight inspection of an ISO or raw disk image."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from pathlib import Path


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

    def describe(self) -> str:
        parts = ["ISO 9660" if self.kind is ImageKind.ISO9660 else "raw image"]
        if self.has_eltorito:
            parts.append("El Torito")
        if self.has_efi:
            parts.append("EFI boot file")
        if self.looks_like_windows:
            parts.append("Windows layout")
        return ", ".join(parts)


def probe_image(path: Path) -> ImageInfo:
    """Read the start of an image and report which boot styles it suggests."""
    if not path.is_file():
        raise ValueError(f"Image file not found: {path}")
    size = path.stat().st_size
    if size <= 0:
        raise ValueError("Image file is empty.")
    with path.open("rb") as handle:
        sample = handle.read(1024 * 1024)
    kind = ImageKind.RAW
    if len(sample) > 0x8005 and sample[0x8000] == 1 and sample[0x8001:0x8006] == b"CD001":
        kind = ImageKind.ISO9660
    upper = sample.upper()
    return ImageInfo(
        path=path,
        size=size,
        kind=kind,
        has_eltorito=b"EL TORITO SPECIFICATION" in sample,
        has_efi=(
            b"EFI/BOOT/" in upper
            or b"EFI\\BOOT\\" in upper
            or b"BOOTX64.EFI" in upper
            or b"BOOTAA64.EFI" in upper
        ),
        looks_like_windows=(
            b"BOOTMGR" in upper
            or b"SOURCES/BOOT.WIM" in upper
            or b"SOURCES\\BOOT.WIM" in upper
        ),
    )
