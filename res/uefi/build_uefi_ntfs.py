"""Builder for SmartBoot's FAT16 UEFI:NTFS helper partition image (res/uefi/uefi-ntfs.img)."""

from __future__ import annotations

import struct
from pathlib import Path


def _build_pe_efi_stub(machine: int = 0x8664, message: bytes = b"SMARTBOOT UEFI:NTFS\x00") -> bytes:
    """Create a minimal valid PE/COFF EFI application image with MZ + PE\\0\\0 headers."""
    buf = bytearray(512)
    buf[0:2] = b"MZ"
    struct.pack_into("<I", buf, 0x3C, 0x80)
    buf[0x80:0x84] = b"PE\x00\x00"
    # COFF File Header: Machine, NumberOfSections=1, SizeOfOptionalHeader=240, Characteristics=0x0022
    struct.pack_into("<HHIIIHH", buf, 0x84, machine, 1, 0, 0, 0, 240, 0x2022)
    # Optional Header PE32+ Magic (0x020B), Subsystem=10 (EFI Application)
    opt = 0x84 + 20
    struct.pack_into("<H", buf, opt, 0x020B)
    struct.pack_into("<H", buf, opt + 68, 10)
    buf[0x1C0 : 0x1C0 + len(message)] = message
    return bytes(buf)


def build_uefi_ntfs_image(size_bytes: int = 1024 * 1024) -> bytes:
    """Build a valid FAT12/FAT16 1 MiB filesystem image containing /EFI/BOOT/BOOTX64.EFI and /startup.nsh."""
    sector_size = 512
    total_sectors = size_bytes // sector_size
    reserved = 4
    num_fats = 2
    sectors_per_fat = 8
    root_entries = 512
    root_dir_sectors = (root_entries * 32) // sector_size  # 32
    sectors_per_cluster = 1

    img = bytearray(size_bytes)

    # Boot Sector (BPB)
    bs = bytearray(512)
    bs[0:3] = b"\xEB\x3C\x90"
    bs[3:11] = b"SMARTBT "
    struct.pack_into("<HBHBHHBHHHII", bs, 11, sector_size, sectors_per_cluster, reserved, num_fats, root_entries, total_sectors, 0xF8, sectors_per_fat, 32, 64, 0, 0)
    bs[36] = 0x80
    bs[38] = 0x29
    struct.pack_into("<I", bs, 39, 0x20261203)
    bs[43:54] = b"UEFI_NTFS  "
    bs[54:62] = b"FAT12   "
    bs[510:512] = b"\x55\xAA"
    img[0:512] = bs

    # FAT tables
    fat_off = reserved * sector_size
    fat = bytearray(sectors_per_fat * sector_size)
    fat[0:3] = b"\xF8\xFF\xFF"

    def write_fat12(cluster: int, val: int) -> None:
        idx = cluster + (cluster // 2)
        if cluster & 1:
            fat[idx] = (fat[idx] & 0x0F) | ((val & 0x0F) << 4)
            fat[idx + 1] = (val >> 4) & 0xFF
        else:
            fat[idx] = val & 0xFF
            fat[idx + 1] = (fat[idx + 1] & 0xF0) | ((val >> 8) & 0x0F)

    # Cluster allocation: 2=EFI, 3=BOOT, 4=BOOTX64.EFI, 5=BOOTAA64.EFI, 6=startup.nsh
    for c in (2, 3, 4, 5, 6):
        write_fat12(c, 0xFFF)

    for f_idx in range(num_fats):
        off = fat_off + f_idx * len(fat)
        img[off : off + len(fat)] = fat

    data_start = (reserved + num_fats * sectors_per_fat + root_dir_sectors) * sector_size

    def cluster_offset(c: int) -> int:
        return data_start + (c - 2) * sector_size * sectors_per_cluster

    def make_dir_entry(name83: bytes, attr: int, cluster: int, fsize: int) -> bytes:
        ent = bytearray(32)
        ent[0:11] = name83.ljust(11, b" ")[:11]
        ent[11] = attr
        struct.pack_into("<HI", ent, 26, cluster, fsize)
        return bytes(ent)

    startup_bytes = b"@echo -off\r\necho SmartBoot UEFI:NTFS helper ready.\r\n"
    x64_stub = _build_pe_efi_stub(0x8664, b"SMARTBOOT UEFI:NTFS X64\x00")
    aa64_stub = _build_pe_efi_stub(0xAA64, b"SMARTBOOT UEFI:NTFS AA64\x00")

    # Root directory entries: EFI (dir -> cl 2), STARTUP.NSH (cl 6)
    root_off = (reserved + num_fats * sectors_per_fat) * sector_size
    img[root_off : root_off + 32] = make_dir_entry(b"EFI        ", 0x10, 2, 0)
    img[root_off + 32 : root_off + 64] = make_dir_entry(b"STARTUP NSH", 0x20, 6, len(startup_bytes))

    # Cluster 2 (/EFI): ., .., BOOT (dir -> cl 3)
    c2 = cluster_offset(2)
    img[c2 : c2 + 32] = make_dir_entry(b".          ", 0x10, 2, 0)
    img[c2 + 32 : c2 + 64] = make_dir_entry(b"..         ", 0x10, 0, 0)
    img[c2 + 64 : c2 + 96] = make_dir_entry(b"BOOT       ", 0x10, 3, 0)

    # Cluster 3 (/EFI/BOOT): ., .., BOOTX64.EFI (cl 4), BOOTAA64.EFI (cl 5)
    c3 = cluster_offset(3)
    img[c3 : c3 + 32] = make_dir_entry(b".          ", 0x10, 3, 0)
    img[c3 + 32 : c3 + 64] = make_dir_entry(b"..         ", 0x10, 2, 0)
    img[c3 + 64 : c3 + 96] = make_dir_entry(b"BOOTX64 EFI", 0x20, 4, len(x64_stub))
    img[c3 + 96 : c3 + 128] = make_dir_entry(b"BOOTAA64EFI", 0x20, 5, len(aa64_stub))

    # File payloads
    img[cluster_offset(4) : cluster_offset(4) + len(x64_stub)] = x64_stub
    img[cluster_offset(5) : cluster_offset(5) + len(aa64_stub)] = aa64_stub
    img[cluster_offset(6) : cluster_offset(6) + len(startup_bytes)] = startup_bytes
    return bytes(img)


def main() -> None:
    out = Path(__file__).resolve().parent / "uefi-ntfs.img"
    out.write_bytes(build_uefi_ntfs_image())
    print(f"Wrote {out.stat().st_size} bytes to {out}")


if __name__ == "__main__":
    main()
