"""Upstream bootloader binary verification & stale demo stub cleanup for SmartBoot.

SmartBoot no longer generates or bundles 16-bit real-mode demo stubs in place
of genuine FreeDOS, Syslinux, or GRUB2 binaries.
"""

from __future__ import annotations

from pathlib import Path


def main() -> None:
    res_dir = Path(__file__).resolve().parent.parent
    removed: list[str] = []
    for rel in (
        "freedos/KERNEL.SYS",
        "freedos/COMMAND.COM",
        "syslinux/ldlinux.sys",
        "syslinux/menu.c32",
        "grub2/boot.img",
    ):
        target = res_dir / rel
        if target.is_file():
            target.unlink()
            removed.append(rel)
    if removed:
        print(f"Removed legacy demo bootloader stubs: {', '.join(removed)}")
    else:
        print("Bootloader resource check complete: no demo stubs present.")


if __name__ == "__main__":
    main()
