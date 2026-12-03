"""Deterministic builder for SmartBoot's 440-byte LBA-capable x86 MBR bootstrap (res/mbr/mbr.bin)."""

from __future__ import annotations

from pathlib import Path


def assemble_lba_mbr(bios_drive_id: int = 0x80) -> bytes:
    """Assemble a 440-byte x86 MBR that searches the 4 partition entries for 0x80
    and performs an INT 13h AH=42h LBA read of the VBR to 0000:7C00h.
    """
    drive = max(0x80, min(0xFF, bios_drive_id))
    code = bytearray(440)

    # Relocate self from 0000:7C00 -> 0000:0600, scan PT at 0x07BE, LBA read VBR to 0x7C00
    insns = bytes(
        [
            0xFA,                          # cli
            0x31, 0xC0,                    # xor ax, ax
            0x8E, 0xD8,                    # mov ds, ax
            0x8E, 0xC0,                    # mov es, ax
            0x8E, 0xD0,                    # mov ss, ax
            0xBC, 0x00, 0x7C,              # mov sp, 0x7C00
            0xFB,                          # sti
            0xBE, 0x00, 0x7C,              # mov si, 0x7C00
            0xBF, 0x00, 0x06,              # mov di, 0x0600
            0xB9, 0x00, 0x01,              # mov cx, 0x0100 (256 words)
            0xFC,                          # cld
            0xF3, 0xA5,                    # rep movsw
            0xEA, 0x1E, 0x06, 0x00, 0x00,  # jmp far 0x0000:0x061E
            # At 0x061E: scan 4 partition entries starting at 0x07BE
            0xB2, drive,                   # mov dl, bios_drive_id
            0xBE, 0xBE, 0x07,              # mov si, 0x07BE
            0xB9, 0x04, 0x00,              # mov cx, 4
            # loop_pt (offset 0x26):
            0x80, 0x3C, 0x80,              # cmp byte [si], 0x80 (bootable flag)
            0x74, 0x08,                    # jz found_active (+8 -> 0x33)
            0x83, 0xC6, 0x10,              # add si, 16
            0xE2, 0xF5,                    # loop loop_pt
            0xCD, 0x18,                    # int 0x18 (no active partition fallback)
            0xF4,                          # hlt
            # found_active (offset 0x33): build 16-byte DAP on stack and INT 13h AH=42h
            0x66, 0x6A, 0x00,              # push dword 0 (LBA high)
            0x66, 0xFF, 0x74, 0x08,        # push dword [si+8] (LBA start low)
            0x68, 0x00, 0x00,              # push word 0x0000 (segment)
            0x68, 0x00, 0x7C,              # push word 0x7C00 (offset)
            0x68, 0x01, 0x00,              # push word 1 (sector count)
            0x68, 0x10, 0x00,              # push word 0x0010 (DAP size=16)
            0x89, 0xE6,                    # mov si, sp
            0xB4, 0x42,                    # mov ah, 0x42 (Extended Read LBA)
            0xCD, 0x13,                    # int 0x13
            0x83, 0xC4, 0x10,              # add sp, 16
            0x72, 0xE1,                    # jc halt_err
            0xEA, 0x00, 0x7C, 0x00, 0x00,  # jmp far 0x0000:0x7C00
        ]
    )
    code[: len(insns)] = insns
    sig = b"SMARTBOOT_MBR_LBA_V2"
    code[400 : 400 + len(sig)] = sig
    return bytes(code)


def main() -> None:
    out = Path(__file__).resolve().parent / "mbr.bin"
    out.write_bytes(assemble_lba_mbr(0x80))
    print(f"Wrote {len(out.read_bytes())}-byte LBA MBR to {out}")


if __name__ == "__main__":
    main()
