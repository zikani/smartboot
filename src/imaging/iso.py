"""Detailed inspection, pure-Python ISO9660/Joliet extraction, and checksums."""

from __future__ import annotations

import hashlib
import re
import struct
import time
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Callable, Optional

from imaging.compressed import is_compressed_image, open_image_stream

SECTOR_SIZE = 2048
_JOLIET_ESCAPES = (b"%/@", b"%/C", b"%/E")

MAX_ISO_DEPTH = 64
MAX_ISO_RECORDS = 100_000
MAX_ISO_FILE_BYTES = 16 * 1024 ** 3
MAX_ISO_TOTAL_BYTES = 64 * 1024 ** 3
_WINDOWS_RESERVED_NAMES = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)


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
    size_known: bool = True
    container_size: int = 0

    def describe(self) -> str:
        parts = ["ISO 9660" if self.kind is ImageKind.ISO9660 else "raw image"]
        if self.is_compressed:
            parts.append("compressed stream" if self.size_known else "compressed stream (expanded size unverified)")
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
        size_known = stream_size > 0
        effective_size = stream_size if size_known else 0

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
    check_size = effective_size if size_known else disk_size
    has_large_wim = looks_like_windows and check_size > 4 * 1024 ** 3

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
        size_known=size_known,
        container_size=disk_size,
    )


def _validate_iso_entry_name(raw_name: str) -> str:
    """Validate and sanitize a single ISO9660/Joliet entry name, failing closed on traversal or reserved names."""
    if "\x00" in raw_name or any(ord(ch) < 0x20 for ch in raw_name):
        raise ValueError(f"Unsafe control or NUL byte in ISO entry name: {raw_name!r}")

    name = raw_name.split(";", 1)[0] if ";" in raw_name else raw_name
    if not name:
        raise ValueError("Empty ISO entry name.")

    if name.startswith(("/", "\\")):
        raise ValueError(f"Refusing absolute/UNC path in ISO entry: {raw_name!r}")

    # Normalize to canonical forward slash before component inspection
    canonical = name.replace("\\", "/")
    if re.match(r"^[A-Za-z]:", canonical) or ":" in canonical:
        raise ValueError(f"Refusing drive prefix or colon in ISO entry: {raw_name!r}")
    if "/" in canonical:
        raise ValueError(f"Refusing path separator inside ISO entry name: {raw_name!r}")
    if canonical in (".", ".."):
        raise ValueError(f"Refusing traversal segment in ISO entry: {raw_name!r}")
    if canonical.endswith((".", " ")):
        raise ValueError(f"Refusing trailing dot/space in ISO entry name: {raw_name!r}")

    stem = canonical.split(".", 1)[0].upper()
    if stem in _WINDOWS_RESERVED_NAMES:
        raise ValueError(f"Refusing reserved OS device filename in ISO entry: {raw_name!r}")
    return canonical


def _collect_iso_entries(
    f,
    iso_size: int,
    *,
    max_depth: int = MAX_ISO_DEPTH,
    max_records: int = MAX_ISO_RECORDS,
    max_file_bytes: int = MAX_ISO_FILE_BYTES,
    max_total_bytes: int = MAX_ISO_TOTAL_BYTES,
) -> tuple[bool, int, list[tuple[str, int, int]]]:
    """Locate ISO9660/Joliet root descriptor and safely enumerate (rel_path, lba, size) files."""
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
    visited_dir_lbas: set[int] = set()
    seen_rel_paths: set[str] = set()
    record_count = 0
    total_file_bytes = 0

    def _validate_extent(lba: int, size: int, label: str, *, allow_zero_lba: bool = False) -> None:
        if lba < 0 or size < 0:
            raise ValueError(f"Negative ISO extent on {label}: lba={lba}, size={size}")
        if size > 0 and lba == 0 and not allow_zero_lba:
            raise ValueError(f"Invalid LBA 0 for non-empty ISO entry {label}")
        if (lba * SECTOR_SIZE + size) > iso_size:
            raise ValueError(
                f"Out-of-bounds ISO extent for {label}: "
                f"{lba * SECTOR_SIZE + size} > image size {iso_size}"
            )

    def collect(lba: int, size: int, rel_prefix: str, depth: int) -> None:
        nonlocal record_count, total_file_bytes
        if depth > max_depth:
            raise ValueError(f"ISO directory recursion depth exceeded limit ({max_depth}).")
        _validate_extent(lba, size, rel_prefix or "<root>")
        if size > max_file_bytes:
            raise ValueError(f"ISO directory extent exceeds size cap ({size} > {max_file_bytes}).")
        if lba in visited_dir_lbas:
            raise ValueError(f"ISO directory cycle or repeated directory extent detected at LBA {lba}.")
        visited_dir_lbas.add(lba)

        f.seek(lba * SECTOR_SIZE)
        data = f.read(size)
        if len(data) < size:
            raise ValueError(
                f"Truncated ISO directory extent at LBA {lba}: expected {size} bytes, got {len(data)}."
            )
        pos = 0
        while pos < len(data):
            rec_len = data[pos]
            if rec_len == 0:
                pos = ((pos // SECTOR_SIZE) + 1) * SECTOR_SIZE
                continue
            if rec_len < 34:
                raise ValueError(f"Malformed ISO directory record length ({rec_len} < 34) at pos {pos}.")
            if pos + rec_len > len(data):
                raise ValueError(
                    f"Malformed ISO directory record exceeds extent bounds ({pos + rec_len} > {len(data)})."
                )
            rec = data[pos : pos + rec_len]
            pos += rec_len
            child_lba = struct.unpack("<I", rec[2:6])[0]
            child_size = struct.unpack("<I", rec[10:14])[0]
            flags = rec[25]
            name_len = rec[32]
            if 33 + name_len > rec_len:
                raise ValueError(
                    f"Malformed ISO directory record: identifier length {name_len} exceeds record length {rec_len}."
                )
            raw_name = rec[33 : 33 + name_len]
            if raw_name in (b"\x00", b"\x01"):
                continue

            record_count += 1
            if record_count > max_records:
                raise ValueError(f"ISO directory record count exceeded limit ({max_records}).")

            if use_joliet:
                if len(raw_name) % 2 == 1:
                    raw_name = raw_name[:-1]
                decoded = raw_name.decode("utf-16-be", errors="strict").rstrip("\x00")
            else:
                decoded = raw_name.decode("ascii", errors="strict")

            name = _validate_iso_entry_name(decoded)
            rel = f"{rel_prefix}/{name}" if rel_prefix else name
            if rel in seen_rel_paths:
                raise ValueError(f"Duplicate ISO path entry detected: {rel}")
            seen_rel_paths.add(rel)

            if flags & 0x02:
                collect(child_lba, child_size, rel, depth + 1)
            else:
                _validate_extent(child_lba, child_size, rel)
                if child_size > max_file_bytes:
                    raise ValueError(
                        f"ISO file '{rel}' exceeds per-file size cap ({child_size} > {max_file_bytes})."
                    )
                total_file_bytes += child_size
                if total_file_bytes > max_total_bytes:
                    raise ValueError(
                        f"ISO total expanded size exceeded cap ({total_file_bytes} > {max_total_bytes})."
                    )
                files.append((rel, child_lba, child_size))

    collect(start_lba, start_size, "", 0)
    return True, start_lba, files


def _resolve_extraction_path(dest_root: Path, rel: str) -> Path:
    parts = rel.split("/")
    if not parts or any(p in ("", ".", "..") or "\\" in p or ":" in p for p in parts):
        raise ValueError(f"Refusing unsafe extraction relative path: {rel!r}")
    candidate = (dest_root / Path(*parts)).resolve()
    if candidate == dest_root or not candidate.is_relative_to(dest_root):
        raise ValueError(f"ISO extraction path escapes target root: {rel!r}")
    return candidate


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
                    raise ValueError(
                        f"Truncated ISO file extent while hashing '{rel}': "
                        f"expected {fsize} bytes, got {fsize - remaining}."
                    )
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
    dest_root = dest_dir.resolve()
    iso_size = iso_path.stat().st_size

    try:
        with iso_path.open("rb") as f:
            ok, _start_lba, files_to_extract = _collect_iso_entries(f, iso_size)
            if not ok:
                return False, "No valid ISO9660/Joliet root directory found."

            total_bytes = sum(item[2] for item in files_to_extract) or 1
            written = 0
            for rel, lba, fsize in files_to_extract:
                if cancel_check and cancel_check():
                    return False, "ISO extraction cancelled."
                out_path = _resolve_extraction_path(dest_root, rel)
                out_path.parent.mkdir(parents=True, exist_ok=True)
                f.seek(lba * SECTOR_SIZE)
                remaining = fsize
                h = hashlib.sha256() if manifest_out is not None else None
                try:
                    with out_path.open("wb") as out:
                        while remaining > 0:
                            if cancel_check and cancel_check():
                                raise InterruptedError("ISO extraction cancelled.")
                            chunk = f.read(min(1024 * 1024, remaining))
                            if not chunk:
                                raise ValueError(
                                    f"Truncated ISO file extent for '{rel}': "
                                    f"expected {fsize} bytes, got {fsize - remaining}."
                                )
                            out.write(chunk)
                            if h is not None:
                                h.update(chunk)
                            remaining -= len(chunk)
                            written += len(chunk)
                except Exception:
                    out_path.unlink(missing_ok=True)
                    raise
                if h is not None and manifest_out is not None:
                    manifest_out[rel] = h.hexdigest()
                if progress_cb:
                    pct = min(98, int((written * 100) / total_bytes))
                    progress_cb(pct, f"Extracting {rel}… {pct}%")
    except InterruptedError as exc:
        return False, str(exc)
    except (ValueError, UnicodeDecodeError) as exc:
        return False, f"ISO extraction rejected unsafe or malformed image: {exc}"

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
