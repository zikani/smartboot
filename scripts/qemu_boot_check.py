#!/usr/bin/env python3
"""Cross-platform QEMU BIOS/UEFI boot verification helper for SmartBoot images.

Works on Linux and Windows. Always mounts the image read-only with ``-snapshot``
and ``-nic none`` so source images and host disks are never modified.
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

_DEFAULT_OVMF_CANDIDATES = (
    # Linux
    "/usr/share/OVMF/OVMF_CODE.fd",
    "/usr/share/OVMF/OVMF_CODE_4M.fd",
    "/usr/share/edk2/ovmf/OVMF_CODE.fd",
    "/usr/share/edk2/x64/OVMF_CODE.fd",
    "/usr/share/qemu/OVMF.fd",
    # Windows
    r"C:\Program Files\qemu\share\edk2-x86_64-code.fd",
    r"C:\Program Files\qemu\share\OVMF_CODE.fd",
)

_BOOT_SUCCESS_MARKERS = (
    "freedos",
    "syslinux",
    "isolinux",
    "gnu grub",
    "grub>",
    "uefi interactive shell",
    "shell>",
    "booting ",
    "linux version",
    "ubuntu",
    "debian",
    "windows boot manager",
    "uefi:ntfs",
    "uefi-ntfs",
    "ntfs",
)

_BOOT_FAILURE_MARKERS = (
    "no bootable device",
    "boot failed: not a bootable disk",
    "could not read from the boot disk",
    "failed to load ldlinux",
)


def find_qemu_binary() -> str | None:
    return shutil.which("qemu-system-x86_64") or shutil.which("qemu-system-x86_64.exe")


def find_ovmf_firmware(explicit: Path | None = None) -> Path | None:
    if explicit is not None:
        return explicit if explicit.is_file() else None
    env_ovmf = os.environ.get("SMARTBOOT_OVMF_PATH", "").strip()
    if env_ovmf:
        p = Path(env_ovmf)
        if p.is_file():
            return p
    for cand in _DEFAULT_OVMF_CANDIDATES:
        p = Path(cand)
        if p.is_file():
            return p
    return None


def build_qemu_command(
    qemu_bin: str,
    image_path: Path,
    *,
    mode: str,
    memory_mb: int = 512,
    ovmf_code: Path | None = None,
    serial_log: Path | None = None,
) -> list[str]:
    """Construct safe read-only QEMU command line for BIOS or UEFI boot check."""
    if mode not in ("bios", "uefi"):
        raise ValueError(f"Unsupported boot mode: {mode}")
    if mode == "uefi" and ovmf_code is None:
        raise ValueError("UEFI boot verification requires OVMF firmware code image.")

    img_str = str(image_path.resolve())
    is_iso = image_path.suffix.lower() == ".iso"
    drive_spec = f"file={img_str},format=raw,readonly=on,media={'cdrom' if is_iso else 'disk'}"

    cmd = [
        qemu_bin,
        "-machine",
        "q35",
        "-m",
        str(max(256, int(memory_mb))),
        "-display",
        "none",
        "-no-reboot",
        "-nic",
        "none",
        "-snapshot",
        "-drive",
        drive_spec,
        "-boot",
        "d" if is_iso else "c",
    ]
    if mode == "uefi" and ovmf_code is not None:
        cmd.extend(["-drive", f"if=pflash,format=raw,readonly=on,file={ovmf_code}"])

    if serial_log is not None:
        cmd.extend(["-serial", f"file:{serial_log}"])
    else:
        cmd.extend(["-serial", "stdio"])
    return cmd


def classify_boot_output(text: str) -> tuple[bool, str]:
    """Inspect captured firmware/serial output for boot success or failure signals."""
    lower = (text or "").lower()
    for fail in _BOOT_FAILURE_MARKERS:
        if fail in lower:
            return False, f"Detected firmware boot failure marker: '{fail}'"
    for ok in _BOOT_SUCCESS_MARKERS:
        if ok in lower:
            return True, f"Detected boot progress marker: '{ok}'"
    return False, "No definitive boot success or failure marker observed within timeout."


def run_boot_check(
    image_path: Path,
    *,
    mode: str = "bios",
    timeout_sec: int = 20,
    memory_mb: int = 512,
    ovmf_code: Path | None = None,
    serial_log: Path | None = None,
    dry_run: bool = False,
) -> int:
    if not image_path.is_file():
        print(f"ERROR: Image not found: {image_path}", file=sys.stderr)
        return 1

    qemu_bin = find_qemu_binary()
    if qemu_bin is None:
        if dry_run:
            qemu_bin = "qemu-system-x86_64"
        else:
            print(
                "ERROR: qemu-system-x86_64 is not installed.\n"
                "Install QEMU (Linux: 'sudo apt install qemu-system-x86 ovmf' | "
                "Windows: 'winget install SoftwareFreedomConservancy.QEMU').",
                file=sys.stderr,
            )
            return 2

    modes = ("bios", "uefi") if mode == "both" else (mode,)
    overall_ok = True

    for m in modes:
        fw = find_ovmf_firmware(ovmf_code) if m == "uefi" else None
        if m == "uefi" and fw is None:
            if dry_run:
                fw = Path("OVMF_CODE.fd")
            else:
                print(
                    "ERROR: UEFI mode requires OVMF firmware (set SMARTBOOT_OVMF_PATH or install 'ovmf').",
                    file=sys.stderr,
                )
                return 2

        log_file = serial_log
        temp_dir = None
        if log_file is None and not dry_run:
            temp_dir = tempfile.TemporaryDirectory(prefix=f"smartboot_qemu_{m}_")
            log_file = Path(temp_dir.name) / f"serial_{m}.log"

        cmd = build_qemu_command(
            qemu_bin,
            image_path,
            mode=m,
            memory_mb=memory_mb,
            ovmf_code=fw,
            serial_log=log_file,
        )
        print(f"[{m.upper()}] {' '.join(cmd)}")
        if dry_run:
            continue

        try:
            try:
                proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_sec)
                combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
            except subprocess.TimeoutExpired as exc:
                combined = ((exc.stdout or "") if isinstance(exc.stdout, str) else "") + "\n" + (
                    (exc.stderr or "") if isinstance(exc.stderr, str) else ""
                )
            if log_file is not None and log_file.is_file():
                combined += "\n" + log_file.read_text(encoding="utf-8", errors="replace")

            ok, detail = classify_boot_output(combined)
            print(f"[{m.upper()}] {'PASS' if ok else 'INCONCLUSIVE/FAIL'}: {detail}")
            if not ok:
                overall_ok = False
        finally:
            if temp_dir is not None:
                temp_dir.cleanup()

    return 0 if overall_ok else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verify SmartBoot bootable images in read-only QEMU.")
    parser.add_argument("--image", type=Path, required=True, help="Path to ISO, IMG, or raw disk image")
    parser.add_argument("--mode", choices=("bios", "uefi", "both"), default="both", help="Firmware mode to test")
    parser.add_argument("--timeout", type=int, default=20, help="Seconds to wait per boot mode")
    parser.add_argument("--memory", type=int, default=512, help="Guest RAM in MB")
    parser.add_argument("--ovmf", type=Path, default=None, help="Explicit path to OVMF_CODE.fd")
    parser.add_argument("--serial-log", type=Path, default=None, help="Optional path to save serial console log")
    parser.add_argument("--dry-run", action="store_true", help="Print QEMU commands without launching VM")
    args = parser.parse_args(argv)

    return run_boot_check(
        args.image,
        mode=args.mode,
        timeout_sec=args.timeout,
        memory_mb=args.memory,
        ovmf_code=args.ovmf,
        serial_log=args.serial_log,
        dry_run=args.dry_run,
    )


if __name__ == "__main__":
    sys.exit(main())
