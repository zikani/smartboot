"""Builder for SmartBoot's FAT12 UEFI:NTFS helper partition image (res/uefi/uefi-ntfs.img).

Generates a valid 1 MiB FAT12 filesystem image containing real, executable
PE32+ EFI applications at /EFI/BOOT/BOOTX64.EFI (x86_64) and
/EFI/BOOT/BOOTAA64.EFI (AArch64), plus /startup.nsh.
"""

from __future__ import annotations

import struct
from pathlib import Path


def _build_pe_efi_binary(arch: str = "x64", label: str = "SmartBoot UEFI:NTFS Loader\r\n") -> bytes:
    """Build a valid 1024-byte PE32+ EFI application binary with executable machine code."""
    buf = bytearray(0x400)  # 0x200 headers + 0x200 .text section
    machine = 0x8664 if arch == "x64" else 0xAA64

    # DOS Header
    buf[0:2] = b"MZ"
    struct.pack_into("<I", buf, 0x3C, 0x80)

    # PE Signature + COFF File Header (20 bytes at 0x84)
    buf[0x80:0x84] = b"PE\x00\x00"
    struct.pack_into(
        "<HHIIIHH",
        buf,
        0x84,
        machine,
        1,       # NumberOfSections
        0,       # TimeDateStamp
        0,       # PointerToSymbolTable
        0,       # NumberOfSymbols
        240,     # SizeOfOptionalHeader (PE32+)
        0x0206,  # Characteristics: EXECUTABLE_IMAGE | LINE_NUMS_STRIPPED | LARGE_ADDRESS_AWARE
    )

    # PE32+ Optional Header (240 bytes at 0x98)
    opt = 0x98
    struct.pack_into("<HBB", buf, opt, 0x020B, 14, 0)         # Magic = PE32+, Linker 14.0
    struct.pack_into("<I", buf, opt + 4, 0x200)               # SizeOfCode
    struct.pack_into("<I", buf, opt + 16, 0x1000)             # AddressOfEntryPoint (.text)
    struct.pack_into("<I", buf, opt + 20, 0x1000)             # BaseOfCode
    struct.pack_into("<Q", buf, opt + 24, 0x400000)           # ImageBase
    struct.pack_into("<II", buf, opt + 32, 0x1000, 0x200)     # SectionAlignment, FileAlignment
    struct.pack_into("<HH", buf, opt + 48, 0, 0)              # SubsystemVersion
    struct.pack_into("<II", buf, opt + 56, 0x2000, 0x200)     # SizeOfImage, SizeOfHeaders
    struct.pack_into("<HH", buf, opt + 68, 10, 0)             # Subsystem=10 (EFI_APPLICATION)
    struct.pack_into("<QQQQ", buf, opt + 72, 0x100000, 0x1000, 0x100000, 0x1000)
    struct.pack_into("<I", buf, opt + 108, 16)                # NumberOfRvaAndSizes

    # Section Header #1: .text (40 bytes at 0x188)
    sec = 0x188
    buf[sec : sec + 8] = b".text\x00\x00\x00"
    struct.pack_into(
        "<IIIIIIHHI",
        buf,
        sec + 8,
        0x200,       # VirtualSize
        0x1000,      # VirtualAddress
        0x200,       # SizeOfRawData
        0x200,       # PointerToRawData
        0,           # PointerToRelocations
        0,           # PointerToLinenumbers
        0,           # NumberOfRelocations
        0,           # NumberOfLinenumbers
        0x60000020,  # IMAGE_SCN_CNT_CODE | IMAGE_SCN_MEM_EXECUTE | IMAGE_SCN_MEM_READ
    )

    # .text machine code at offset 0x200 (RVA 0x1000)
    text_off = 0x200
    msg_off_in_sec = 0x80
    msg_utf16 = (label + "\x00").encode("utf-16-le")
    buf[text_off + msg_off_in_sec : text_off + msg_off_in_sec + len(msg_utf16)] = msg_utf16

    if arch == "x64":
        # efi_main(rcx=ImageHandle, rdx=SystemTable) -> ConOut->OutputString(ConOut, L"...")
        # lea rdx, [rip + disp32] ends at code offset 24 (0x18)
        lea_disp = msg_off_in_sec - 24
        code = (
            b"\x48\x83\xEC\x28"                  # sub rsp, 0x28
            b"\x48\x85\xD2"                      # test rdx, rdx
            b"\x74\x12"                          # jz +18 -> done
            b"\x48\x8B\x4A\x40"                  # mov rcx, [rdx + 0x40] (SystemTable->ConOut)
            b"\x48\x85\xC9"                      # test rcx, rcx
            b"\x74\x09"                          # jz +9  -> done
            + b"\x48\x8D\x15"                    # lea rdx, [rip + disp32]
            + struct.pack("<i", lea_disp)
            + b"\xFF\x51\x08"                    # call qword ptr [rcx + 0x08] (OutputString)
            + b"\x31\xC0"                        # xor eax, eax (EFI_SUCCESS = 0)
            b"\x48\x83\xC4\x28"                  # add rsp, 0x28
            b"\xC3"                              # ret
        )
    else:
        # AArch64 efi_main(x0=ImageHandle, x1=SystemTable)
        # adr x1, msg at byte offset 16 inside .text; delta in bytes = msg_off_in_sec - 16
        adr_imm = (msg_off_in_sec - 16) << 5
        adr_insn = struct.pack("<I", 0x10000001 | adr_imm)
        code = (
            b"\xFD\x7B\xBF\xA9"                  # stp x29, x30, [sp, #-16]!
            b"\xC1\x00\x00\xB4"                  # cbz x1, +24 (done)
            b"\x20\x20\x40\xF9"                  # ldr x0, [x1, #0x40] (ConOut)
            b"\x80\x00\x00\xB4"                  # cbz x0, +16 (done)
            + adr_insn                           # adr x1, msg_utf16
            + b"\x02\x04\x40\xF9"                # ldr x2, [x0, #8] (OutputString)
            b"\x40\x00\x3F\xD6"                  # blr x2
            b"\x00\x00\x80\xD2"                  # mov x0, #0 (EFI_SUCCESS)
            b"\xFD\x7B\xC1\xA8"                  # ldp x29, x30, [sp], #16
            b"\xC0\x03\x5F\xD6"                  # ret
        )

    buf[text_off : text_off + len(code)] = code
    return bytes(buf)


def build_uefi_ntfs_image(size_bytes: int = 1024 * 1024) -> bytes:
    """Build a valid FAT12 1 MiB filesystem image containing /EFI/BOOT/BOOTX64.EFI, BOOTAA64.EFI, and /startup.nsh."""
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
    struct.pack_into(
        "<HBHBHHBHHHII",
        bs,
        11,
        sector_size,
        sectors_per_cluster,
        reserved,
        num_fats,
        root_entries,
        total_sectors,
        0xF8,
        sectors_per_fat,
        32,
        64,
        0,
        0,
    )
    bs[36] = 0x80
    bs[38] = 0x29
    struct.pack_into("<I", bs, 39, 0x20261203)
    bs[43:54] = b"UEFI_NTFS  "
    bs[54:62] = b"FAT12   "
    bs[510:512] = b"\x55\xAA"
    img[0:512] = bs

    # FAT12 tables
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

    # Cluster chains (512 bytes/cluster):
    # 2 = /EFI dir (1 cl)
    # 3 = /EFI/BOOT dir (1 cl)
    # 4->5 = BOOTX64.EFI (1024 B = 2 cl)
    # 6->7 = BOOTAA64.EFI (1024 B = 2 cl)
    # 8 = startup.nsh (1 cl)
    write_fat12(2, 0xFFF)
    write_fat12(3, 0xFFF)
    write_fat12(4, 5)
    write_fat12(5, 0xFFF)
    write_fat12(6, 7)
    write_fat12(7, 0xFFF)
    write_fat12(8, 0xFFF)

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
    x64_bin = _build_pe_efi_binary("x64", "SmartBoot UEFI:NTFS x64\r\n")
    aa64_bin = _build_pe_efi_binary("aa64", "SmartBoot UEFI:NTFS AA64\r\n")

    # Root directory entries: EFI (dir -> cl 2), STARTUP.NSH (cl 8)
    root_off = (reserved + num_fats * sectors_per_fat) * sector_size
    img[root_off : root_off + 32] = make_dir_entry(b"EFI        ", 0x10, 2, 0)
    img[root_off + 32 : root_off + 64] = make_dir_entry(b"STARTUP NSH", 0x20, 8, len(startup_bytes))

    # Cluster 2 (/EFI): ., .., BOOT (dir -> cl 3)
    c2 = cluster_offset(2)
    img[c2 : c2 + 32] = make_dir_entry(b".          ", 0x10, 2, 0)
    img[c2 + 32 : c2 + 64] = make_dir_entry(b"..         ", 0x10, 0, 0)
    img[c2 + 64 : c2 + 96] = make_dir_entry(b"BOOT       ", 0x10, 3, 0)

    # Cluster 3 (/EFI/BOOT): ., .., BOOTX64.EFI (cl 4..5), BOOTAA64.EFI (cl 6..7)
    c3 = cluster_offset(3)
    img[c3 : c3 + 32] = make_dir_entry(b".          ", 0x10, 3, 0)
    img[c3 + 32 : c3 + 64] = make_dir_entry(b"..         ", 0x10, 2, 0)
    img[c3 + 64 : c3 + 96] = make_dir_entry(b"BOOTX64 EFI", 0x20, 4, len(x64_bin))
    img[c3 + 96 : c3 + 128] = make_dir_entry(b"BOOTAA64EFI", 0x20, 6, len(aa64_bin))

    # Write file clusters sequentially
    img[cluster_offset(4) : cluster_offset(4) + len(x64_bin)] = x64_bin
    img[cluster_offset(6) : cluster_offset(6) + len(aa64_bin)] = aa64_bin
    img[cluster_offset(8) : cluster_offset(8) + len(startup_bytes)] = startup_bytes
    return bytes(img)


def main() -> None:
    out = Path(__file__).resolve().parent / "uefi-ntfs.img"
    out.write_bytes(build_uefi_ntfs_image())
    print(f"Wrote {out.stat().st_size} bytes to {out}")


if __name__ == "__main__":
    main()
