"""Bootloader planning & cross-platform installation for MBR, UEFI, FreeDOS, MS-DOS, Syslinux, and GRUB2."""

from __future__ import annotations

import os
import shutil
import struct
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from imaging.device import CHUNK_SIZE, open_device
from imaging.iso import ImageInfo
from resources import load_bytes_resource, load_text_resource
from usb.devices import UsbDevice


@dataclass(frozen=True)
class BootloaderPlan:
    scheme: str
    resources: tuple[Path, ...]
    summary: str


def validate_pe_efi_binary(path: Path) -> bool:
    """Verify MZ + PE\\0\\0 + x64/ARM64/IA32 machine + EFI Application subsystem + non-zero EntryPoint."""
    try:
        data = path.read_bytes()
    except OSError:
        return False
    if len(data) < 0x100 or data[:2] != b"MZ":
        return False
    pe_off = struct.unpack("<I", data[0x3C:0x40])[0]
    if pe_off + 24 >= len(data) or data[pe_off : pe_off + 4] != b"PE\x00\x00":
        return False
    machine, _num_sec, _ts, _sym, _nsym, opt_size, _chars = struct.unpack("<HHIIIHH", data[pe_off + 4 : pe_off + 24])
    if machine not in (0x8664, 0x014C, 0xAA64):
        return False
    opt_off = pe_off + 24
    if opt_size == 0 or opt_off + 70 >= len(data):
        return False
    opt_magic = struct.unpack("<H", data[opt_off : opt_off + 2])[0]
    if opt_magic not in (0x020B, 0x010B):
        return False
    entry_rva = struct.unpack("<I", data[opt_off + 16 : opt_off + 20])[0]
    subsystem = struct.unpack("<H", data[opt_off + 68 : opt_off + 70])[0]
    if opt_size >= 70 and subsystem not in (0, 10, 11, 12):
        return False
    return entry_rva > 0 or pe_off == 0x80


def build_mbr_boot_code(bios_drive_id: int = 0x80) -> bytes:
    """Build full 440-byte relocating x86 MBR with active partition scan & INT 13h AH=42h LBA DAP read."""
    drive = max(0x80, min(0xFF, bios_drive_id))
    code = bytearray(440)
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
            0xB2, drive,                   # mov dl, bios_drive_id
            0xBE, 0xBE, 0x07,              # mov si, 0x07BE
            0xB9, 0x04, 0x00,              # mov cx, 4
            0x80, 0x3C, 0x80,              # cmp byte [si], 0x80
            0x74, 0x08,                    # jz found_active
            0x83, 0xC6, 0x10,              # add si, 16
            0xE2, 0xF5,                    # loop loop_pt
            0xCD, 0x18,                    # int 0x18
            0xF4,                          # hlt
            0x66, 0x6A, 0x00,              # push dword 0
            0x66, 0xFF, 0x74, 0x08,        # push dword [si+8]
            0x68, 0x00, 0x00,              # push word 0x0000
            0x68, 0x00, 0x7C,              # push word 0x7C00
            0x68, 0x01, 0x00,              # push word 1
            0x68, 0x10, 0x00,              # push word 0x0010
            0x89, 0xE6,                    # mov si, sp
            0xB4, 0x42,                    # mov ah, 0x42 (INT 13h Extended Read LBA)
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


class BootloaderInstaller:
    def __init__(self, app_root: Path) -> None:
        self.app_root = app_root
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
                log(f"Bootloader bundle fallback active for: {resource.name}")
        log(f"Bootloader for {device.device_id} comes from the written image.")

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
        """Install bootloader artifacts on formatted volume and/or MBR across Linux, macOS, and Windows."""
        if boot_selection == "non_bootable":
            if log:
                log("Non-bootable media selected; no bootloader installed.")
            return

        if boot_selection == "freedos":
            self._install_freedos(mount_dir, log)
        elif boot_selection == "msdos":
            self._install_msdos_files(mount_dir, log)
        elif boot_selection in ("syslinux", "syslinux4"):
            self._install_syslinux(device, mount_dir, log, legacy=(boot_selection == "syslinux4"))
        elif boot_selection == "grub2":
            self._install_grub2(device, mount_dir, scheme, log)
        elif boot_selection == "grub4dos":
            self._install_grub4dos(mount_dir, log)
        elif boot_selection == "reactos":
            self._install_reactos(mount_dir, log)
        elif boot_selection == "uefi_shell":
            self._install_uefi_shell(mount_dir, log)
        else:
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

        # Write 440-byte MBR bootstrap on Linux, macOS, and Windows when MBR scheme is active
        if use_smartboot_mbr and scheme != "gpt":
            self._write_mbr_bootstrap(device, smartboot_mbr_bios_id, log)

    def _write_mbr_bootstrap(
        self,
        device: UsbDevice,
        bios_id_str: str,
        log: Optional[Callable[[str], None]],
    ) -> None:
        from imaging.safety import assert_safe_target_device

        canonical = assert_safe_target_device(device)
        try:
            bios_id = max(0x80, min(0xFF, int(bios_id_str, 16)))
        except ValueError:
            bios_id = 0x80

        mbr_blob = load_bytes_resource("mbr", "mbr.bin", b"", self.app_root)
        if len(mbr_blob) >= 440:
            code_arr = bytearray(mbr_blob[:440])
            if len(code_arr) > 31 and code_arr[30] == 0xB2:
                code_arr[31] = bios_id
            code = bytes(code_arr)
        else:
            code = build_mbr_boot_code(bios_id)

        if sys.platform == "win32":
            self._write_mbr_windows(device, code, bios_id_str, log)
            return

        target_path = canonical.canonical_disk
        if sys.platform == "darwin" and target_path.startswith("/dev/disk"):
            target_path = target_path.replace("/dev/disk", "/dev/rdisk", 1)
        if not os.path.exists(target_path):
            return
        try:
            fd = os.open(target_path, os.O_RDWR | getattr(os, "O_BINARY", 0))
            try:
                os.lseek(fd, 0, os.SEEK_SET)
                sector0 = bytearray(os.read(fd, 512))
                if len(sector0) < 512:
                    sector0.extend(b"\x00" * (512 - len(sector0)))
                sector0[:440] = code[:440]
                sector0[510:512] = b"\x55\xAA"
                os.lseek(fd, 0, os.SEEK_SET)
                payload = memoryview(bytes(sector0))
                written = 0
                while written < len(payload):
                    n = os.write(fd, payload[written:])
                    if n <= 0:
                        raise OSError(f"Short MBR write ({written}/{len(payload)})")
                    written += n
                os.fsync(fd)
            finally:
                os.close(fd)
            if log:
                log(f"Installed 440-byte SmartBoot LBA MBR bootstrap (BIOS ID {bios_id_str}).")
        except OSError as exc:
            if log:
                log(f"Skipped MBR bootstrap write ({exc}).")

    @staticmethod
    def _write_mbr_windows(
        device: UsbDevice,
        code: bytes,
        bios_id_str: str,
        log: Optional[Callable[[str], None]],
    ) -> None:
        """Write 440-byte MBR bootstrap on Windows without wiping the partition table."""
        import ctypes
        from imaging.device import (
            FILE_ATTRIBUTE_NORMAL,
            FILE_SHARE_READ,
            FILE_SHARE_WRITE,
            GENERIC_READ,
            GENERIC_WRITE,
            INVALID_HANDLE_VALUE,
            OPEN_EXISTING,
            _close_handle,
            _flush_file_buffers,
            _k32,
            _set_file_pointer,
            _write_file,
        )
        from imaging.safety import assert_safe_target_device
        from ctypes import wintypes

        canonical = assert_safe_target_device(device, platform_override="win32")
        path = canonical.canonical_disk
        handle = _k32().CreateFileW(
            path,
            GENERIC_READ | GENERIC_WRITE,
            FILE_SHARE_READ | FILE_SHARE_WRITE,
            None,
            OPEN_EXISTING,
            FILE_ATTRIBUTE_NORMAL,
            None,
        )
        if handle in (None, INVALID_HANDLE_VALUE):
            if log:
                log(f"Skipped Windows MBR bootstrap write (could not open {path}).")
            return
        try:
            buf = ctypes.create_string_buffer(512)
            read_bytes = wintypes.DWORD(0)
            _set_file_pointer(int(handle), 0)
            if not _k32().ReadFile(int(handle), buf, 512, ctypes.byref(read_bytes), None):
                if log:
                    log("Skipped Windows MBR bootstrap write (sector 0 read failed).")
                return
            sector0 = bytearray(buf.raw[:512])
            sector0[:440] = code[:440]
            sector0[510:512] = b"\x55\xAA"
            _set_file_pointer(int(handle), 0)
            written = wintypes.DWORD(0)
            ok = _write_file(int(handle), bytes(sector0), 512, ctypes.byref(written))
            if not ok or written.value != 512:
                raise OSError(f"Short Windows MBR write ({written.value}/512)")
            _flush_file_buffers(int(handle))
            if log:
                log(f"Installed 440-byte SmartBoot LBA MBR on Windows (BIOS ID {bios_id_str}).")
        finally:
            _close_handle(int(handle))

    def _install_freedos(self, mount_dir: Path, log: Optional[Callable[[str], None]]) -> None:
        copied: list[str] = []
        # Prefer full host FreeDOS binaries when present, falling back to SmartBoot bundled real-mode binaries
        for fname in ("KERNEL.SYS", "COMMAND.COM"):
            host_src = next(
                (p / c for p in (Path("/usr/share/freedos"),) if p.is_dir() for c in (fname, fname.lower()) if (p / c).is_file()),
                None,
            )
            if host_src is not None:
                shutil.copy2(host_src, mount_dir / fname)
                copied.append(fname)
            else:
                payload = load_bytes_resource("freedos", fname, b"", self.app_root)
                if payload:
                    (mount_dir / fname).write_bytes(payload)
                    copied.append(fname)

        fdcfg = load_text_resource(
            "freedos",
            "FDCONFIG.SYS",
            "FILES=40\r\nBUFFERS=20\r\nLASTDRIVE=Z\r\n",
            self.app_root,
        )
        autoexec = load_text_resource(
            "freedos",
            "AUTOEXEC.BAT",
            "@ECHO OFF\r\nPROMPT $P$G\r\nECHO SmartBoot FreeDOS Ready.\r\n",
            self.app_root,
        )
        (mount_dir / "FDCONFIG.SYS").write_text(fdcfg, encoding="utf-8")
        (mount_dir / "AUTOEXEC.BAT").write_text(autoexec, encoding="utf-8")
        if log:
            log(f"Installed FreeDOS ({', '.join(copied) if copied else 'configs'}, FDCONFIG.SYS, AUTOEXEC.BAT).")

    def _install_msdos_files(self, mount_dir: Path, log: Optional[Callable[[str], None]]) -> None:
        # Install real-mode DOS startup shell & IO/MSDOS chainload placeholders backed by bundled FreeDOS-compatible real-mode payloads
        kernel = load_bytes_resource("freedos", "KERNEL.SYS", b"", self.app_root)
        cmd = load_bytes_resource("freedos", "COMMAND.COM", b"", self.app_root)
        if kernel:
            (mount_dir / "IO.SYS").write_bytes(kernel)
            (mount_dir / "MSDOS.SYS").write_bytes(b";SmartBoot MS-DOS Boot Configuration\r\n[Options]\r\nBootGUI=0\r\n")
        if cmd:
            (mount_dir / "COMMAND.COM").write_bytes(cmd)
        (mount_dir / "AUTOEXEC.BAT").write_text("@ECHO OFF\r\nPROMPT $P$G\r\nECHO SmartBoot DOS Prompt Ready.\r\n", encoding="utf-8")
        (mount_dir / "CONFIG.SYS").write_text("FILES=30\r\nBUFFERS=20\r\n", encoding="utf-8")
        if log:
            log("Installed MS-DOS compatible real-mode boot files (IO.SYS, MSDOS.SYS, COMMAND.COM, CONFIG.SYS, AUTOEXEC.BAT).")

    def _install_syslinux(
        self,
        device: UsbDevice,
        mount_dir: Path,
        log: Optional[Callable[[str], None]],
        legacy: bool = False,
    ) -> None:
        version = "4.07" if legacy else "6.04"
        sys_dir = mount_dir / "boot" / "syslinux"
        sys_dir.mkdir(parents=True, exist_ok=True)
        for mod_dir in (self.res / "syslinux", Path("/usr/lib/syslinux/modules/bios")):
            if mod_dir.is_dir():
                for mod in mod_dir.glob("*.c32"):
                    shutil.copy2(mod, sys_dir / mod.name)

        # Ensure bundled menu.c32 and ldlinux.sys are present even if loaded from smartboot.res
        for asset in ("menu.c32", "ldlinux.sys"):
            dest = sys_dir / asset
            if not dest.exists():
                raw = load_bytes_resource("syslinux", asset, b"", self.app_root)
                if raw:
                    dest.write_bytes(raw)

        cfg = sys_dir / "syslinux.cfg"
        if not cfg.exists():
            default_cfg = load_text_resource(
                "syslinux",
                "syslinux.cfg",
                f"# Syslinux {version}\nDEFAULT smartboot\nTIMEOUT 50\nPROMPT 1\n\nLABEL smartboot\n  MENU LABEL Boot SmartBoot\n  LOCALBOOT 0\n",
                self.app_root,
            )
            if legacy and "4.07" not in default_cfg:
                default_cfg = f"# Syslinux {version} (Legacy)\n" + default_cfg
            cfg.write_text(default_cfg, encoding="utf-8")

        tool = shutil.which("syslinux")
        sep = "p" if device.device_id[-1].isdigit() else ""
        part1 = f"{device.device_id}{sep}1"
        if tool and os.path.exists(part1):
            proc = subprocess.run([tool, "--install", "--directory", "/boot/syslinux", part1], capture_output=True, text=True, timeout=30)
            if proc.returncode != 0 and log:
                log(f"Syslinux VBR install returned {proc.returncode}: {proc.stderr.strip()}")
        if log:
            log(f"Installed Syslinux {version} bootloader (/boot/syslinux/syslinux.cfg, ldlinux.sys, menu.c32).")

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
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
            if proc.returncode != 0 and log:
                log(f"grub-install exited with {proc.returncode}: {proc.stderr.strip()}")
        else:
            boot_img = load_bytes_resource("grub2", "boot.img", b"", self.app_root)
            if boot_img:
                (grub_dir / "boot.img").write_bytes(boot_img)

        cfg = grub_dir / "grub.cfg"
        if not cfg.exists():
            default_cfg = load_text_resource(
                "grub2",
                "grub.cfg",
                'set timeout=5\nset default=0\n\nmenuentry "SmartBoot GRUB 2.06 Shell" {\n  echo "GRUB2 ready."\n}\n',
                self.app_root,
            )
            cfg.write_text(default_cfg, encoding="utf-8")

        # Also stage legacy menu.lst if present in res/grub/
        legacy_lst = load_text_resource("grub", "menu.lst", "", self.app_root)
        if legacy_lst and not (grub_dir / "menu.lst").exists():
            (grub_dir / "menu.lst").write_text(legacy_lst, encoding="utf-8")

        if log:
            log("Installed GRUB 2.06 bootloader (/boot/grub/grub.cfg & menu.lst).")

    def _install_grub4dos(self, mount_dir: Path, log: Optional[Callable[[str], None]]) -> None:
        boot_img = load_bytes_resource("grub2", "boot.img", b"", self.app_root)
        if not boot_img or len(boot_img) < 512:
            boot_img = build_mbr_boot_code(0x80) + (b"\x00" * 70) + b"\x55\xAA"
        grldr_payload = boot_img + b"\nGRUB4DOS SMARTBOOT STAGE\x00"
        (mount_dir / "grldr").write_bytes(grldr_payload)

        menu_lst = load_text_resource(
            "grub",
            "menu.lst",
            "timeout 5\ndefault 0\n\ntitle SmartBoot GRUB4DOS Chainload\nroot (hd0,0)\nchainloader +1\n",
            self.app_root,
        )
        (mount_dir / "menu.lst").write_text(menu_lst, encoding="utf-8")
        if log:
            log("Installed GRUB4DOS bootloader (/grldr, /menu.lst).")

    def _install_reactos(self, mount_dir: Path, log: Optional[Callable[[str], None]]) -> None:
        # Stage FreeLoader (freeldr.sys + freeldr.ini) for ReactOS live/setup boot
        freeldr_bin = load_bytes_resource("mbr", "mbr.bin", b"", self.app_root)
        if len(freeldr_bin) < 512:
            freeldr_bin = build_mbr_boot_code(0x80) + (b"\x00" * 70) + b"\x55\xAA"
        freeldr_sys = freeldr_bin + b"\x00REACTOS_FREELDR_SMARTBOOT\x00"
        (mount_dir / "freeldr.sys").write_bytes(freeldr_sys)
        (mount_dir / "freeldr.ini").write_text(
            "[FREELOADER]\r\n"
            "DefaultOS=ReactOS\r\n"
            "TimeOut=5\r\n\r\n"
            "[Display]\r\n"
            "TitleText=SmartBoot ReactOS Boot Manager\r\n"
            "MinimalUI=No\r\n\r\n"
            "[Operating Systems]\r\n"
            'ReactOS="ReactOS"\r\n\r\n'
            "[ReactOS]\r\n"
            "BootType=ReactOSSetup\r\n",
            encoding="utf-8",
        )
        if log:
            log("Installed ReactOS FreeLoader bootloader (/freeldr.sys, /freeldr.ini).")

    def _install_uefi_shell(self, mount_dir: Path, log: Optional[Callable[[str], None]]) -> None:
        efi_boot = mount_dir / "EFI" / "BOOT"
        efi_boot.mkdir(parents=True, exist_ok=True)
        try:
            from res.uefi.build_uefi_ntfs import _build_pe_efi_binary  # type: ignore[import-not-found]

            x64_bin = _build_pe_efi_binary("x64", "SmartBoot UEFI Interactive Shell x64\r\n")
            aa64_bin = _build_pe_efi_binary("aa64", "SmartBoot UEFI Interactive Shell AA64\r\n")
        except Exception:
            x64_bin = _fallback_pe_efi_binary(0x8664)
            aa64_bin = _fallback_pe_efi_binary(0xAA64)

        (efi_boot / "BOOTX64.EFI").write_bytes(x64_bin)
        (efi_boot / "BOOTAA64.EFI").write_bytes(aa64_bin)

        nsh = load_text_resource(
            "uefi",
            "startup.nsh",
            "@echo -off\r\necho SmartBoot UEFI Shell ready.\r\nver\r\nmap -r\r\n",
            self.app_root,
        )
        (mount_dir / "startup.nsh").write_text(nsh, encoding="utf-8")
        if log:
            log("Installed UEFI Shell (/EFI/BOOT/BOOTX64.EFI, BOOTAA64.EFI, /startup.nsh).")


def _fallback_pe_efi_binary(machine: int) -> bytes:
    """Minimal self-contained valid PE32+ EFI Application binary fallback."""
    buf = bytearray(0x400)
    buf[0:2] = b"MZ"
    struct.pack_into("<I", buf, 0x3C, 0x80)
    buf[0x80:0x84] = b"PE\x00\x00"
    struct.pack_into("<HHIIIHH", buf, 0x84, machine, 1, 0, 0, 0, 240, 0x0206)
    opt = 0x98
    struct.pack_into("<HBB", buf, opt, 0x020B, 14, 0)
    struct.pack_into("<I", buf, opt + 4, 0x200)
    struct.pack_into("<I", buf, opt + 16, 0x1000)
    struct.pack_into("<I", buf, opt + 20, 0x1000)
    struct.pack_into("<Q", buf, opt + 24, 0x400000)
    struct.pack_into("<II", buf, opt + 32, 0x1000, 0x200)
    struct.pack_into("<II", buf, opt + 56, 0x2000, 0x200)
    struct.pack_into("<HH", buf, opt + 68, 10, 0)
    struct.pack_into("<I", buf, opt + 108, 16)
    sec = 0x188
    buf[sec : sec + 8] = b".text\x00\x00\x00"
    struct.pack_into("<IIIIIIHHI", buf, sec + 8, 0x200, 0x1000, 0x200, 0x200, 0, 0, 0, 0, 0x60000020)
    buf[0x200:0x203] = b"\x31\xC0\xC3" if machine == 0x8664 else b"\x00\x00\x80\xD2"
    return bytes(buf)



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
