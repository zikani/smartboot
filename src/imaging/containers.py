"""Inspect and handle WIM/ESD, VHDX, FFU, and 7z disk/OS container formats (Rufus wim.c/vhd.c/bled parity)."""

from __future__ import annotations

import shutil
import struct
import subprocess
import uuid
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

WIM_MAGIC = b"MSWIM\x00\x00\x00"
VHDX_MAGIC = b"vhdxfile"
VHDX_HEADER_MAGIC = b"head"
VHDX_REGION_MAGIC = b"regi"
VHDX_METADATA_MAGIC = b"metadata"
FFU_SECURITY_MAGIC = b"SignedImage "
FFU_IMAGE_MAGIC = b"ImageFlash  "
SEVENZ_MAGIC = b"7z\xbc\xaf\x27\x1c"

# VHDX well-known GUIDs (little-endian wire format)
_VHDX_REGION_METADATA_GUID = uuid.UUID("8B7CA206-4790-4B9A-B8FE-575F050F886E").bytes_le
_VHDX_META_FILE_PARAMS_GUID = uuid.UUID("CAA16737-FA36-4D43-B3B6-33F0AA44E76B").bytes_le
_VHDX_META_VIRTUAL_SIZE_GUID = uuid.UUID("2FA54224-CD1B-4876-B211-5DBED83BF4B8").bytes_le
_VHDX_META_LOGICAL_SECTOR_GUID = uuid.UUID("8141BF1D-A96F-4709-BA47-F233A8FAAB5F").bytes_le
_VHDX_META_PHYSICAL_SECTOR_GUID = uuid.UUID("CDA348C7-445D-4471-9CC9-E9885251C556").bytes_le

_WIM_COMPRESSION_NAMES = {
    0: "NONE",
    1: "XPRESS",
    2: "LZX",
    3: "LZMS",
}


@dataclass(frozen=True)
class WimImageEntry:
    index: int
    name: str
    description: str = ""
    architecture: str = ""
    version: str = ""
    total_bytes: int = 0


@dataclass
class WimInfo:
    path: str
    version: int
    image_count: int
    compression: str
    flags: int
    guid: str
    xml_offset: int
    xml_size: int
    images: list[WimImageEntry] = field(default_factory=list)


@dataclass(frozen=True)
class VhdxInfo:
    path: str
    virtual_disk_size: int
    logical_sector_size: int
    physical_sector_size: int
    block_size: int
    is_fixed: bool
    has_parent: bool


@dataclass(frozen=True)
class FfuInfo:
    path: str
    chunk_size_kb: int
    catalog_size: int
    hash_table_size: int
    manifest_length: int
    manifest_text: str = ""
    store_version: int = 0
    block_size_bytes: int = 0
    sector_size_bytes: int = 0
    platform_id: str = ""


def _parse_wim_xml(xml_bytes: bytes) -> list[WimImageEntry]:
    if not xml_bytes:
        return []
    text = xml_bytes.decode("utf-16-le", errors="ignore").lstrip("\ufeff").strip()
    if not text.startswith("<"):
        text = xml_bytes.decode("utf-8", errors="ignore").lstrip("\ufeff").strip()
    if not text:
        return []
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        return []
    entries: list[WimImageEntry] = []
    for img in root.findall(".//IMAGE"):
        idx_raw = img.attrib.get("INDEX", "0")
        try:
            idx = int(idx_raw)
        except ValueError:
            idx = len(entries) + 1
        name = (img.findtext("NAME") or img.findtext("DISPLAYNAME") or f"Image {idx}").strip()
        desc = (img.findtext("DESCRIPTION") or img.findtext("DISPLAYDESCRIPTION") or "").strip()
        total_raw = (img.findtext("TOTALBYTES") or "0").strip()
        try:
            total_bytes = int(total_raw)
        except ValueError:
            total_bytes = 0
        arch = (img.findtext(".//WINDOWS/ARCH") or "").strip()
        ver_parts = [
            (img.findtext(".//WINDOWS/VERSION/MAJOR") or "").strip(),
            (img.findtext(".//WINDOWS/VERSION/MINOR") or "").strip(),
            (img.findtext(".//WINDOWS/VERSION/BUILD") or "").strip(),
        ]
        version = ".".join(p for p in ver_parts if p)
        entries.append(
            WimImageEntry(
                index=idx,
                name=name,
                description=desc,
                architecture=arch,
                version=version,
                total_bytes=total_bytes,
            )
        )
    return entries


def inspect_wim(path: Path) -> WimInfo:
    """Parse a WIM/ESD binary header (`MSWIM\\0\\0\\0`) and embedded UTF-16LE XML manifest."""
    path = Path(path)
    with path.open("rb") as fh:
        hdr = fh.read(208)
        if len(hdr) < 104 or hdr[:8] != WIM_MAGIC:
            raise ValueError(f"Not a valid WIM/ESD file: {path.name}")
        _hdr_size, version, flags = struct.unpack_from("<III", hdr, 8)
        wim_guid = str(uuid.UUID(bytes_le=hdr[24:40]))
        _part_num, _total_parts, image_count = struct.unpack_from("<HHI", hdr, 40)
        # Offset/size of XML data resource header: starts at byte 72 (24 bytes: size_and_flags u64, offset u64, orig_size u64)
        xml_size_flags, xml_offset, xml_orig_size = struct.unpack_from("<QQQ", hdr, 72)
        xml_size = xml_size_flags & 0x00FFFFFFFFFFFFFF
        if flags & 0x00020000:
            comp_name = _WIM_COMPRESSION_NAMES[1]
        elif flags & 0x00040000:
            comp_name = _WIM_COMPRESSION_NAMES[2]
        elif flags & 0x00080000:
            comp_name = _WIM_COMPRESSION_NAMES[3]
        else:
            comp_name = _WIM_COMPRESSION_NAMES[0]

        xml_bytes = b""
        read_len = min(xml_size or xml_orig_size, 4 * 1024 * 1024)
        if xml_offset > 0 and read_len > 0:
            fh.seek(xml_offset)
            xml_bytes = fh.read(read_len)

    return WimInfo(
        path=str(path),
        version=version,
        image_count=image_count,
        compression=comp_name,
        flags=flags,
        guid=wim_guid,
        xml_offset=xml_offset,
        xml_size=xml_size,
        images=_parse_wim_xml(xml_bytes),
    )


def apply_wim_image(wim_path: Path, index: int, dest_dir: Path, *, timeout: int = 1800) -> str:
    """Apply a WIM/ESD image index using `wimlib-imagex` (preferred) or Windows `dism`."""
    wim_path = Path(wim_path)
    dest_dir = Path(dest_dir)
    if not wim_path.is_file():
        raise FileNotFoundError(f"WIM/ESD not found: {wim_path}")
    dest_dir.mkdir(parents=True, exist_ok=True)
    wimlib = shutil.which("wimlib-imagex")
    if wimlib:
        cmd = [wimlib, "apply", str(wim_path), str(int(index)), str(dest_dir)]
    else:
        dism = shutil.which("dism") or shutil.which("dism.exe")
        if not dism:
            raise RuntimeError("Applying WIM/ESD images requires 'wimlib-imagex' or Windows 'dism'.")
        cmd = [dism, "/Apply-Image", f"/ImageFile:{wim_path}", f"/Index:{int(index)}", f"/ApplyDir:{dest_dir}"]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if proc.returncode != 0:
        raise RuntimeError(f"WIM apply failed (exit {proc.returncode}): {(proc.stderr or proc.stdout).strip()}")
    return cmd[0]


def split_wim_image(wim_path: Path, out_prefix: Path, *, part_size_mb: int = 3800, timeout: int = 1800) -> list[Path]:
    """Split a large install.wim into FAT32-safe .swm chunks via `wimlib-imagex` or `dism`."""
    wim_path = Path(wim_path)
    out_prefix = Path(out_prefix)
    out_prefix.parent.mkdir(parents=True, exist_ok=True)
    wimlib = shutil.which("wimlib-imagex")
    if wimlib:
        cmd = [wimlib, "split", str(wim_path), str(out_prefix), str(int(part_size_mb))]
    else:
        dism = shutil.which("dism") or shutil.which("dism.exe")
        if not dism:
            raise RuntimeError("Splitting WIM images requires 'wimlib-imagex' or Windows 'dism'.")
        cmd = [dism, "/Split-Image", f"/ImageFile:{wim_path}", f"/SWMFile:{out_prefix}", f"/FileSize:{int(part_size_mb)}"]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if proc.returncode != 0:
        raise RuntimeError(f"WIM split failed (exit {proc.returncode}): {(proc.stderr or proc.stdout).strip()}")
    stem = out_prefix.stem
    return sorted(out_prefix.parent.glob(f"{stem}*.swm"))


def inspect_vhdx(path: Path) -> VhdxInfo:
    """Parse VHDX (`vhdxfile`) region and metadata tables to extract virtual disk geometry."""
    path = Path(path)
    with path.open("rb") as fh:
        ident = fh.read(512)
        if len(ident) < 8 or ident[:8] != VHDX_MAGIC:
            raise ValueError(f"Not a valid VHDX file: {path.name}")

        # Region table 1 sits at offset 192 KiB (0x30000); region table 2 at 256 KiB (0x40000)
        metadata_offset = 0
        metadata_length = 0
        for reg_off in (0x30000, 0x40000):
            fh.seek(reg_off)
            reg_hdr = fh.read(16)
            if len(reg_hdr) < 16 or reg_hdr[:4] != VHDX_REGION_MAGIC:
                continue
            _checksum, entry_count, _reserved = struct.unpack_from("<III", reg_hdr, 4)
            entries_raw = fh.read(min(entry_count, 2048) * 32)
            for idx in range(min(entry_count, len(entries_raw) // 32)):
                e_off = idx * 32
                guid = entries_raw[e_off : e_off + 16]
                file_off, length, _required = struct.unpack_from("<QII", entries_raw, e_off + 16)
                if guid == _VHDX_REGION_METADATA_GUID:
                    metadata_offset = file_off
                    metadata_length = length
                    break
            if metadata_offset:
                break

        if not metadata_offset:
            raise ValueError(f"VHDX metadata region not found in {path.name}")

        fh.seek(metadata_offset)
        meta_hdr = fh.read(32)
        if len(meta_hdr) < 32 or meta_hdr[:8] != VHDX_METADATA_MAGIC:
            raise ValueError(f"Invalid VHDX metadata signature in {path.name}")
        _reserved, item_count = struct.unpack_from("<HH", meta_hdr, 8)
        items_raw = fh.read(min(item_count, 2048) * 32)

        virtual_size = 0
        logical_sector = 512
        physical_sector = 4096
        block_size = 0
        is_fixed = False
        has_parent = False

        for idx in range(min(item_count, len(items_raw) // 32)):
            e_off = idx * 32
            guid = items_raw[e_off : e_off + 16]
            item_off, item_len, _flags = struct.unpack_from("<III", items_raw, e_off + 16)
            if item_off + item_len > max(metadata_length, item_off + item_len):
                continue
            fh.seek(metadata_offset + item_off)
            item_data = fh.read(item_len)
            if guid == _VHDX_META_VIRTUAL_SIZE_GUID and len(item_data) >= 8:
                virtual_size = struct.unpack_from("<Q", item_data, 0)[0]
            elif guid == _VHDX_META_LOGICAL_SECTOR_GUID and len(item_data) >= 4:
                logical_sector = struct.unpack_from("<I", item_data, 0)[0]
            elif guid == _VHDX_META_PHYSICAL_SECTOR_GUID and len(item_data) >= 4:
                physical_sector = struct.unpack_from("<I", item_data, 0)[0]
            elif guid == _VHDX_META_FILE_PARAMS_GUID and len(item_data) >= 8:
                block_size, file_flags = struct.unpack_from("<II", item_data, 0)
                is_fixed = bool(file_flags & 0x01)
                has_parent = bool(file_flags & 0x02)

    return VhdxInfo(
        path=str(path),
        virtual_disk_size=virtual_size,
        logical_sector_size=logical_sector,
        physical_sector_size=physical_sector,
        block_size=block_size,
        is_fixed=is_fixed,
        has_parent=has_parent,
    )


def inspect_ffu(path: Path) -> FfuInfo:
    """Parse a Microsoft Full Flash Update (`.ffu`) security header, image header, and XML manifest."""
    path = Path(path)
    with path.open("rb") as fh:
        sec_hdr = fh.read(32)
        if len(sec_hdr) < 32 or sec_hdr[4:16] != FFU_SECURITY_MAGIC:
            raise ValueError(f"Not a valid FFU file (missing 'SignedImage ' magic): {path.name}")
        sec_size = struct.unpack_from("<I", sec_hdr, 0)[0]
        chunk_kb, _alg_id, catalog_size, hash_table_size = struct.unpack_from("<IIII", sec_hdr, 16)
        sec_aligned = ((sec_size + catalog_size + hash_table_size + chunk_kb * 1024 - 1) // (chunk_kb * 1024)) * (chunk_kb * 1024) if chunk_kb > 0 else sec_size + catalog_size + hash_table_size

        # Try exact header offset first, then fallback to scanning first 4 MiB for 'ImageFlash  '
        fh.seek(sec_aligned)
        img_hdr = fh.read(24)
        if len(img_hdr) < 24 or img_hdr[4:16] != FFU_IMAGE_MAGIC:
            fh.seek(0)
            probe = fh.read(min(4 * 1024 * 1024, path.stat().st_size))
            pos = probe.find(FFU_IMAGE_MAGIC)
            if pos < 4:
                raise ValueError(f"FFU image header ('ImageFlash  ') not found in {path.name}")
            fh.seek(pos - 4)
            img_hdr = fh.read(24)

        _img_hdr_size, manifest_len, chunk_size_bytes = struct.unpack_from("<I12xII", img_hdr, 0)
        manifest_bytes = fh.read(min(manifest_len, 2 * 1024 * 1024))
        manifest_text = manifest_bytes.decode("utf-8", errors="replace").strip()

        platform_id = ""
        sector_size = 0
        if manifest_text:
            for ln in manifest_text.splitlines():
                if "=" in ln:
                    k, v = ln.split("=", 1)
                    if k.strip().lower() == "deviceplatformid" and not platform_id:
                        platform_id = v.strip()
                    elif k.strip().lower() == "sectorsize":
                        try:
                            sector_size = int(v.strip())
                        except ValueError:
                            pass

    return FfuInfo(
        path=str(path),
        chunk_size_kb=chunk_kb,
        catalog_size=catalog_size,
        hash_table_size=hash_table_size,
        manifest_length=manifest_len,
        manifest_text=manifest_text,
        block_size_bytes=chunk_size_bytes or (chunk_kb * 1024),
        sector_size_bytes=sector_size,
        platform_id=platform_id,
    )


def apply_ffu_image(ffu_path: Path, target_disk_num: int, *, timeout: int = 1800) -> str:
    """Apply an FFU image to a physical disk on Windows using `dism /Apply-Ffu`."""
    dism = shutil.which("dism") or shutil.which("dism.exe")
    if not dism:
        raise RuntimeError("Applying FFU images requires Windows 'dism' with FFU support.")
    cmd = [
        dism,
        "/Apply-Ffu",
        f"/ImageFile:{ffu_path}",
        f"/ApplyDrive:\\\\.\\PhysicalDrive{int(target_disk_num)}",
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if proc.returncode != 0:
        raise RuntimeError(f"FFU apply failed (exit {proc.returncode}): {(proc.stderr or proc.stdout).strip()}")
    return cmd[0]


def is_7z_archive(path: Path) -> bool:
    try:
        with Path(path).open("rb") as fh:
            return fh.read(6) == SEVENZ_MAGIC
    except OSError:
        return False


def list_7z_members(path: Path) -> list[str]:
    """List archive members inside a `.7z` file using `py7zr`, `7z`/`7zz`, or `bsdtar`."""
    path = Path(path)
    try:
        import py7zr  # type: ignore[import-not-found]

        with py7zr.SevenZipFile(path, mode="r") as archive:
            return list(archive.getnames())
    except ImportError:
        pass

    sevenz = shutil.which("7z") or shutil.which("7zz")
    if sevenz:
        proc = subprocess.run([sevenz, "l", "-ba", str(path)], capture_output=True, text=True, timeout=30)
        if proc.returncode != 0:
            raise RuntimeError(f"7z listing failed: {proc.stderr.strip()}")
        names = []
        for line in proc.stdout.splitlines():
            parts = line.split(None, 5)
            if len(parts) >= 6:
                names.append(parts[5].strip())
        return names

    bsdtar = shutil.which("bsdtar")
    if bsdtar:
        proc = subprocess.run([bsdtar, "-tf", str(path)], capture_output=True, text=True, timeout=30)
        if proc.returncode != 0:
            raise RuntimeError(f"bsdtar listing failed: {proc.stderr.strip()}")
        return [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]

    raise RuntimeError("Reading .7z archives requires '7z', '7zz', 'bsdtar', or 'py7zr'.")


def pick_primary_7z_member(members: list[str]) -> Optional[str]:
    preferred = [
        m for m in members
        if not m.endswith("/") and m.lower().endswith((".iso", ".img", ".dd", ".bin", ".raw", ".vhd", ".vhdx"))
    ]
    if preferred:
        return preferred[0]
    files = [m for m in members if not m.endswith("/")]
    return files[0] if files else None


def inspect_container_image(path: Path) -> Optional[dict]:
    """Return a JSON-serializable summary dict for WIM/ESD, VHDX, FFU, or 7z images, else None."""
    p = Path(path)
    ext = p.suffix.lower()
    if ext in (".wim", ".esd", ".swm"):
        info = inspect_wim(p)
        return {
            "container_type": ext.lstrip(".").upper(),
            "compression": info.compression,
            "image_count": info.image_count,
            "boot_index": info.boot_index,
            "images": [
                {
                    "index": im.index,
                    "name": im.name,
                    "architecture": im.architecture,
                    "version": im.version,
                    "total_bytes": im.total_bytes,
                }
                for im in info.images
            ],
        }
    if ext == ".vhdx":
        info = inspect_vhdx(p)
        return {
            "container_type": "VHDX",
            "virtual_disk_size": info.virtual_disk_size,
            "logical_sector_size": info.logical_sector_size,
            "physical_sector_size": info.physical_sector_size,
            "block_size": info.block_size,
            "is_fixed": info.is_fixed,
            "has_parent": info.has_parent,
        }
    if ext == ".ffu":
        info = inspect_ffu(p)
        return {
            "container_type": "FFU",
            "chunk_size_kb": info.chunk_size_kb,
            "block_size_bytes": info.block_size_bytes,
            "sector_size_bytes": info.sector_size_bytes,
            "platform_id": info.platform_id,
            "manifest_length": info.manifest_length,
        }
    if ext == ".7z" or is_7z_archive(p):
        members: list[str] = []
        primary: Optional[str] = None
        note = ""
        try:
            members = list_7z_members(p)
            primary = pick_primary_7z_member(members)
        except Exception as exc:
            note = str(exc)
        return {
            "container_type": "7Z",
            "member_count": len(members),
            "primary_member": primary,
            "members": members[:50],
            "note": note,
        }
    return None


def describe_container_image(path: Path) -> Optional[str]:
    """Return a concise single-line description of a container image for GUI/CLI display."""
    data = inspect_container_image(path)
    if not data:
        return None
    ctype = data["container_type"]
    if ctype in ("WIM", "ESD", "SWM"):
        first = data["images"][0]["name"] if data["images"] else "unnamed"
        return f"{ctype} ({data['compression']}, {data['image_count']} edition(s): {first})"
    if ctype == "VHDX":
        kind = "fixed" if data["is_fixed"] else "dynamic"
        gb = data["virtual_disk_size"] / (1024**3)
        return f"VHDX ({kind}, {gb:.2f} GiB virtual, {data['logical_sector_size']}B sectors)"
    if ctype == "FFU":
        plat = data["platform_id"] or "generic"
        return f"FFU (platform={plat}, chunk={data['chunk_size_kb']} KiB, sector={data['sector_size_bytes'] or 512}B)"
    if ctype == "7Z":
        if data["primary_member"]:
            return f"7z archive ({data['member_count']} file(s), primary: {data['primary_member']})"
        return f"7z archive ({data['note'] or 'ready'})"
    return None

