"""Deterministic real-mode x86 builder for SmartBoot DOS & bootloader binaries.

Generates valid 16-bit x86 real-mode executables for:
- res/freedos/KERNEL.SYS
- res/freedos/COMMAND.COM
- res/syslinux/ldlinux.sys
- res/syslinux/menu.c32
- res/grub2/boot.img
"""

from __future__ import annotations

from pathlib import Path


def _build_realmode_teletype_com(org: int, banner: bytes, interactive: bool = False) -> bytes:
    """Assemble a 16-bit x86 real-mode program using BIOS INT 10h / INT 16h / INT 19h."""
    # Code layout:
    #   jmp start (3 bytes)
    #   banner_bytes + \0
    # start:
    #   xor ax, ax; mov ds, ax (if org==0) else push cs; pop ds
    #   mov si, org + 3
    # print_loop:
    #   lodsb
    #   test al, al
    #   jz after_print
    #   mov ah, 0x0e
    #   xor bx, bx
    #   int 0x10
    #   jmp print_loop
    msg = banner + b"\x00"
    msg_addr = org + 3
    jmp_disp = len(msg)

    prologue = bytearray([0xE9, jmp_disp & 0xFF, (jmp_disp >> 8) & 0xFF]) + bytearray(msg)

    # Set DS = CS (0x0E 0x1F = push cs; pop ds)
    body = bytearray(
        [
            0x0E,                          # push cs
            0x1F,                          # pop ds
            0xBE, msg_addr & 0xFF, (msg_addr >> 8) & 0xFF,  # mov si, msg_addr
            # print_loop:
            0xAC,                          # lodsb
            0x84, 0xC0,                    # test al, al
            0x74, 0x06,                    # jz +6 (after_print)
            0xB4, 0x0E,                    # mov ah, 0x0E
            0x31, 0xDB,                    # xor bx, bx
            0xCD, 0x10,                    # int 0x10
            0xEB, 0xF3,                    # jmp -13 (print_loop)
        ]
    )

    if interactive:
        # Interactive real-mode prompt loop: read key via INT 16h AH=0, echo via INT 10h AH=0Eh, ESC -> INT 19h
        body.extend(
            [
                # key_loop:
                0x30, 0xE4,                # xor ah, ah
                0xCD, 0x16,                # int 0x16 (wait for keystroke)
                0x3C, 0x1B,                # cmp al, 27 (ESC)
                0x74, 0x08,                # jz +8 -> reboot
                0xB4, 0x0E,                # mov ah, 0x0E
                0x31, 0xDB,                # xor bx, bx
                0xCD, 0x10,                # int 0x10
                0xEB, 0xF0,                # jmp -16 (key_loop)
                0xCD, 0x19,                # int 0x19 (reboot)
            ]
        )
    else:
        body.extend(
            [
                0x30, 0xE4,                # xor ah, ah
                0xCD, 0x16,                # int 0x16
                0xCD, 0x19,                # int 0x19
            ]
        )

    return bytes(prologue + body)


def main() -> None:
    res_dir = Path(__file__).resolve().parent.parent

    # FreeDOS kernel & shell payloads
    freedos_dir = res_dir / "freedos"
    (freedos_dir / "KERNEL.SYS").write_bytes(
        _build_realmode_teletype_com(
            0x0600,
            b"SmartBoot FreeDOS Kernel (16-bit Real Mode)\r\nLoading COMMAND.COM...\r\n",
            interactive=False,
        )
    )
    (freedos_dir / "COMMAND.COM").write_bytes(
        _build_realmode_teletype_com(
            0x0100,
            b"SmartBoot FreeDOS Command Shell [Press ESC to reboot]\r\nC:\\> ",
            interactive=True,
        )
    )

    # Syslinux 6.04 binary payloads
    syslinux_dir = res_dir / "syslinux"
    ldlinux = bytearray(_build_realmode_teletype_com(0x7C00, b"SmartBoot Syslinux 6.04 Loader\r\n", interactive=False))
    ldlinux.extend(b"\x00" * max(0, 512 - len(ldlinux)))
    ldlinux[480:488] = b"LDLINUX\x00"
    (syslinux_dir / "ldlinux.sys").write_bytes(bytes(ldlinux))

    # COM32R module signature (B8 FE 4C CD 21 = mov eax, 0x21CD4CFE -> Syslinux COM32 magic)
    menu_c32 = bytes([0xB8, 0xFE, 0x4C, 0xCD, 0x21, 0xC3]) + b"SMARTBOOT_SYSLINUX_MENU_C32\x00"
    (syslinux_dir / "menu.c32").write_bytes(menu_c32)

    # GRUB 2.06 512-byte boot sector image
    grub2_dir = res_dir / "grub2"
    boot_img = bytearray(512)
    grub_code = _build_realmode_teletype_com(0x7C00, b"GRUB loading SmartBoot stage2...\r\n", interactive=False)
    boot_img[: len(grub_code)] = grub_code
    boot_img[490:506] = b"SMARTBOOT_GRUB2\x00"
    boot_img[510:512] = b"\x55\xAA"
    (grub2_dir / "boot.img").write_bytes(bytes(boot_img))

    print("Generated DOS, Syslinux, and GRUB2 bootloader payloads in res/.")


if __name__ == "__main__":
    main()
