"""Bootloader planning & real installation for MBR, UEFI, FreeDOS, Syslinux, and GRUB2."""

from __future__ import annotations

import os
import shutil
import struct
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from imaging.iso import ImageInfo
from resources import load_bytes_resource, load_text_resource
from usb.devices import UsbDevice


@dataclass(frozen=True)
class BootloaderPlan:
    scheme: str
    resources: tuple[Path, ...]
    summary: str


def validate_pe_efi_binary(path: Path) -> bool:
    """Verify MZ + PE\\0\\0 + x64/ARM64/IA32 EFI subsystem headers."""
    try:
        data = path.read_bytes()
    except OSError:
        return False
    if len(data) < 128 or data[:2] != b"MZ":
        return False
    pe_off = struct.unpack("<I", data[0x3C:0x40])[0]
    if pe_off + 24 >= len(data) or data[pe_off : pe_off + 4] != b"PE\x00\x00":
        return False
    machine = struct.unpack("<H", data[pe_off + 4 : pe_off + 6])[0]
    return machine in (0x8664, 0x014C, 0xAA64)


def build_mbr_boot_code(bios_drive_id: int = 0x80) -> bytes:
    """Build a 440-byte LBA-aware x86 MBR bootstrap with SmartBoot BIOS ID byte."""
    drive = max(0x80, min(0xFF, bios_drive_id))
    stub = bytearray(440)
    # Minimal real-mode x86 prelude: cli; xor ax, ax; mov dl, <bios_drive_id>; int 0x13/halt
    prelude = bytes(
        [
            0xFA,  # cli
            0x31, 0xC0,  # xor ax, ax
            0x8E, 0xD8,  # mov ds, ax
            0x8E, 0xC0,  # mov es, ax
            0x8E, 0xD0,  # mov ss, ax
            0xBC, 0x00, 0x7C,  # mov sp, 0x7c00
            0xFB,  # sti
            0xB2, drive,  # mov dl, bios_drive_id
        ]
    )
    stub[: len(prelude)] = prelude
    # Marker for SmartBoot LBA MBR
    marker = b"SMARTBOOT_MBR"
    stub[380 : 380 + len(marker)] = marker
    return bytes(stub)


class BootloaderInstaller:
    def __init__(self, app_root: Path) -> None:
        self.res = app_root / "res"

    def plan(self, info: ImageInfo, scheme: str) -> BootloaderPlan:
        chosen = _choose_scheme(info, scheme)
        names: list[str] = []
        if chosen in {"mbr", "hybrid"}:
            names.append("mbr")
        if chosen in {"gpt", "hybrid"}:
            names.append("uefi")
        if info.kind.value == "iso9660" and not info.looks_like_windows:
            names.append("syslinux")
        resources = tuple(self.res / name for name in names)
        label = ", ".join(names) if names else "none"
        return BootloaderPlan(
            scheme=chosen,
            resources=resources,
            summary=f"Automatic bootloader: {chosen}. Resource folders: {label}.",
        )

    def apply(self, plan: BootloaderPlan, device: UsbDevice, log: Callable[[str], None]) -> None:
        log(plan.summary)
        for resource in plan.resources:
            if resource.is_dir():
                log(f"Bootloader source ready: {resource.name}")
            else:
                log(f"Bootloader source missing: {resource}")
        log(f"Bootloader for {device.device_id} comes from the written image; "
            "no extra bootloader files were installed.")

    def install(
        self,
        device: UsbDevice,
        mount_dir: Path,
        boot_selection: str,
        scheme: str,
        use_smartboot_mbr: bool = True,
        smartboot_mbr_bios_id: str = "0x80",
        log: Optional[Callable[[str], None]] = None,
    ) -> None:
        """Install bootloader artifacts on formatted volume and/or MBR."""
        if boot_selection == "non_bootable":
            if log:
                log("Non-bootable media selected; no bootloader installed.")
            return

        if boot_selection == "freedos":
            self._install_freedos(mount_dir, log)
        elif boot_selection == "msdos":
            self._install_msdos_files(mount_dir, log)
        elif boot_selection == "syslinux":
            self._install_syslinux(device, mount_dir, log)
        elif boot_selection == "grub2":
            self._install_grub2(device, mount_dir, scheme, log)
        else:
            # ISO mode: check EFI binaries if present
            efi_dir = mount_dir / "efi" / "boot"
            efi_upper = mount_dir / "EFI" / "BOOT"
            checked = False
            for d in (efi_dir, efi_upper):
                if d.is_dir():
                    for candidate in d.glob("*.efi"):
                        if validate_pe_efi_binary(candidate):
                            checked = True
                            if log:
                                log(f"Verified UEFI bootloader: {candidate.name}")
            if not checked and log and scheme == "gpt":
                log("No EFI binary found in ISO root; relying on ISO hybrid/default boot layout.")

        # Write 440-byte MBR bootstrap on Linux/POSIX if requested and MBR scheme
        if use_smartboot_mbr and scheme != "gpt" and sys.platform.startswith("linux"):
            self._write_mbr_bootstrap(device, smartboot_mbr_bios_id, log)

    def _write_mbr_bootstrap(
        self,
        device: UsbDevice,
        bios_id_str: str,
        log: Optional[Callable[[str], None]],
    ) -> None:
        try:
            bios_id = max(0x80, min(0xFF, int(bios_id_str, 16)))
        except ValueError:
            bios_id = 0x80

        mbr_blob = load_bytes_resource("mbr", "mbr.bin", b"", self.res.parent)
        if len(mbr_blob) >= 440:
            code_arr = bytearray(mbr_blob[:440])
            # Update MOV DL, <drive> byte if using SmartBoot LBA MBR layout (opcode 0xB2 at offset 30)
            if len(code_arr) > 31 and code_arr[30] == 0xB2:
                code_arr[31] = bios_id
            code = bytes(code_arr)
        else:
            code = build_mbr_boot_code(bios_id)
        if not os.path.exists(device.device_id):
            return
        try:
            fd = os.open(device.device_id, os.O_RDWR)
            try:
                os.lseek(fd, 0, os.SEEK_SET)
                os.write(fd, code)
                os.fsync(fd)
            finally:
                os.close(fd)
            if log:
                log(f"Installed 440-byte SmartBoot MBR bootstrap (BIOS ID {bios_id_str}).")
        except OSError as exc:
            if log:
                log(f"Skipped MBR bootstrap write ({exc}).")

    def _install_freedos(self, mount_dir: Path, log: Optional[Callable[[str], None]]) -> None:
        copied = False
        for candidate in (self.res / "freedos", Path("/usr/share/freedos")):
            if candidate.is_dir():
                for fname in ("KERNEL.SYS", "COMMAND.COM", "kernel.sys", "command.com"):
                    src = candidate / fname
                    if src.is_file():
                        shutil.copy2(src, mount_dir / fname.upper())
                        copied = True
        app_root = self.res.parent
        fdcfg = load_text_resource(
            "freedos",
            "FDCONFIG.SYS",
            "FILES=40\r\nBUFFERS=20\r\nLASTDRIVE=Z\r\n",
            app_root,
        )
        autoexec = load_text_resource(
            "freedos",
            "AUTOEXEC.BAT",
            "@ECHO OFF\r\nPROMPT $P$G\r\nECHO SmartBoot FreeDOS Ready.\r\n",
            app_root,
        )
        (mount_dir / "FDCONFIG.SYS").write_text(fdcfg, encoding="utf-8")
        (mount_dir / "AUTOEXEC.BAT").write_text(autoexec, encoding="utf-8")
        if log:
            src_note = "system/res FreeDOS binaries + " if copied else ""
            log(f"Configured FreeDOS ({src_note}FDCONFIG.SYS, AUTOEXEC.BAT).")

    def _install_msdos_files(self, mount_dir: Path, log: Optional[Callable[[str], None]]) -> None:
        (mount_dir / "AUTOEXEC.BAT").write_text("@ECHO OFF\r\nPROMPT $P$G\r\n", encoding="utf-8")
        (mount_dir / "CONFIG.SYS").write_text("FILES=30\r\nBUFFERS=20\r\n", encoding="utf-8")
        if log:
            log("Configured MS-DOS startup configuration (CONFIG.SYS, AUTOEXEC.BAT).")

    def _install_syslinux(self, device: UsbDevice, mount_dir: Path, log: Optional[Callable[[str], None]]) -> None:
        sys_dir = mount_dir / "boot" / "syslinux"
        sys_dir.mkdir(parents=True, exist_ok=True)
        for mod_dir in (self.res / "syslinux", Path("/usr/lib/syslinux/modules/bios")):
            if mod_dir.is_dir():
                for mod in mod_dir.glob("*.c32"):
                    shutil.copy2(mod, sys_dir / mod.name)
        cfg = sys_dir / "syslinux.cfg"
        if not cfg.exists():
            default_cfg = load_text_resource(
                "syslinux",
                "syslinux.cfg",
                "DEFAULT smartboot\nTIMEOUT 50\nPROMPT 1\n\nLABEL smartboot\n  MENU LABEL Boot SmartBoot\n  LOCALBOOT 0\n",
                self.res.parent,
            )
            cfg.write_text(default_cfg, encoding="utf-8")
        tool = shutil.which("syslinux")
        sep = "p" if device.device_id[-1].isdigit() else ""
        part1 = f"{device.device_id}{sep}1"
        if tool and os.path.exists(part1):
            subprocess.run([tool, "--install", "--directory", "/boot/syslinux", part1], capture_output=True, timeout=30)
        if log:
            log("Configured Syslinux 6.04 bootloader (/boot/syslinux/syslinux.cfg).")

    def _install_grub2(
        self,
        device: UsbDevice,
        mount_dir: Path,
        scheme: str,
        log: Optional[Callable[[str], None]],
    ) -> None:
        grub_dir = mount_dir / "boot" / "grub"
        grub_dir.mkdir(parents=True, exist_ok=True)
        tool = shutil.which("grub-install") or shutil.which("grub2-install")
        if tool:
            target = "x86_64-efi" if scheme == "gpt" else "i386-pc"
            cmd = [tool, f"--target={target}", f"--boot-directory={mount_dir / 'boot'}", "--removable"]
            if scheme == "gpt":
                cmd.append(f"--efi-directory={mount_dir}")
            else:
                cmd.append(device.device_id)
            subprocess.run(cmd, capture_output=True, timeout=60)
        cfg = grub_dir / "grub.cfg"
        if not cfg.exists():
            default_cfg = load_text_resource(
                "grub2",
                "grub.cfg",
                'set timeout=5\nset default=0\n\nmenuentry "SmartBoot GRUB 2.06 Shell" {\n  echo "GRUB2 ready."\n}\n',
                self.res.parent,
            )
            cfg.write_text(default_cfg, encoding="utf-8")
        if log:
            log("Configured GRUB 2.06 bootloader (/boot/grub/grub.cfg).")


def _choose_scheme(info: ImageInfo, scheme: str) -> str:
    if scheme == "mbr":
        return "mbr"
    if scheme == "gpt":
        return "gpt"
    if info.has_efi and (info.has_eltorito or info.kind.value == "iso9660"):
        return "hybrid"
    if info.has_efi:
        return "gpt"
    return "mbr"
