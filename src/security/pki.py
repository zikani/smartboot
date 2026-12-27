"""Secure Boot, PE Authenticode digest, UEFI DBX revocation, and SBAT auditing (Rufus pki.c parity)."""

from __future__ import annotations

import ctypes
import hashlib
import json
import struct
import sys
import tempfile
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Iterable, Optional

from imaging.iso import extract_iso_python, probe_image

# UEFI signature list type GUIDs
EFI_CERT_SHA256_GUID = uuid.UUID("c1c41626-504c-4092-aca9-41f936934328").bytes_le
EFI_CERT_X509_GUID = uuid.UUID("a5c059a1-94e4-4aa7-87b5-ab155c2bf072").bytes_le

_MACHINE_NAMES = {
    0x014C: "IA32",
    0x8664: "x64",
    0xAA64: "ARM64",
    0x5064: "RISCV64",
}

# Well-known Microsoft / UEFI DBX revoked EFI Authenticode SHA-256 digests (subset of public UEFI Forum DBX)
# Source reference: https://uefi.org/revocationlistfile
BUILTIN_REVOKED_DBX_SHA256: frozenset[str] = frozenset(
    {
        "80b4d96931bf0d02fd91a61e19d14f1da452e66db2408ca8604d411f92659f0a",
        "f52f83a3fa9cfbd6920f722824dbe4034534d25b8507246b3b957dac6e1bce7a",
        "c5d9d8a186e2c82d09afaa2a6f7f2e73870d3e64f72c4e08ef67796a840f0fbd",
        "363384d14d1f2e0b7815626484c459ad57a318ef4396266048d058c5a19bbf76",
        "e6ca68e94146629af03f69c2f86e6bef62f930b37c6fbcc878b78df98c0334e5",
        "45c7c8ae750acfbb48fc37527d6412dd644daed8913ccd8a24c94d856967df8e",
        "7869a68b4340e657d506187b33a8b5669a32f98f1d452c5f93055c92b9f08a6f",
    }
)

# Minimum safe SBAT generations (reference: Microsoft August 2024 UEFI SBAT advisory / shim policy)
DEFAULT_MIN_SBAT_GENERATIONS: dict[str, int] = {
    "sbat": 1,
    "shim": 4,
    "grub": 4,
}


@dataclass(frozen=True)
class SbatEntry:
    component: str
    generation: int
    vendor: str = ""
    package: str = ""
    version: str = ""
    url: str = ""


@dataclass
class EfiAuditReport:
    path: str
    valid_pe: bool
    architecture: str = "unknown"
    pe_format: str = "unknown"
    subsystem: int = 0
    authenticode_sha256: str = ""
    file_sha256: str = ""
    has_security_directory: bool = False
    signature_bytes: int = 0
    signature_type: str = ""
    os_trust_verified: Optional[bool] = None
    dbx_revoked: bool = False
    sbat_entries: list[dict[str, object]] = field(default_factory=list)
    sbat_status: str = "absent"
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


def compute_authenticode_sha256(data: bytes) -> tuple[str, int, int, int, int, bool, int, int]:
    """Compute Authenticode PE SHA-256 digest excluding CheckSum and Security Directory.

    Returns (digest_hex, machine, opt_magic, subsystem, pe_off, has_sig, sig_off, sig_size).
    """
    if len(data) < 0x40 or data[:2] != b"MZ":
        raise ValueError("Not a valid MZ/PE binary.")
    pe_off = struct.unpack_from("<I", data, 0x3C)[0]
    if pe_off + 24 > len(data) or data[pe_off : pe_off + 4] != b"PE\x00\x00":
        raise ValueError("Missing PE signature.")

    machine, num_sections, _ts, _sym, _nsym, opt_size, _chars = struct.unpack_from("<HHIIIHH", data, pe_off + 4)
    opt_off = pe_off + 24
    if opt_size < 68 or opt_off + opt_size > len(data):
        raise ValueError("Invalid PE optional header size.")

    opt_magic = struct.unpack_from("<H", data, opt_off)[0]
    if opt_magic == 0x020B:  # PE32+
        checksum_off = opt_off + 64
        subsystem = struct.unpack_from("<H", data, opt_off + 68)[0] if opt_size >= 70 else 0
        num_dirs_off = opt_off + 108
        dd_off = opt_off + 112
        header_size_off = opt_off + 60
    elif opt_magic == 0x010B:  # PE32
        checksum_off = opt_off + 64
        subsystem = struct.unpack_from("<H", data, opt_off + 68)[0] if opt_size >= 70 else 0
        num_dirs_off = opt_off + 92
        dd_off = opt_off + 96
        header_size_off = opt_off + 60
    else:
        raise ValueError(f"Unsupported PE optional header magic: 0x{opt_magic:04x}")

    size_of_headers = struct.unpack_from("<I", data, header_size_off)[0]
    num_dirs = struct.unpack_from("<I", data, num_dirs_off)[0] if num_dirs_off + 4 <= opt_off + opt_size else 0

    has_sig = False
    sec_dir_off = 0
    sig_off = 0
    sig_size = 0
    if num_dirs > 4 and dd_off + 5 * 8 <= opt_off + opt_size:
        sec_dir_off = dd_off + 4 * 8
        sig_off, sig_size = struct.unpack_from("<II", data, sec_dir_off)
        if sig_off > 0 and sig_size > 0 and sig_off + sig_size <= len(data):
            has_sig = True

    # Per Microsoft PE/COFF Authenticode specification:
    # Hash [0 .. checksum_off), skip 4-byte CheckSum,
    # hash [checksum_off+4 .. sec_dir_off), skip 8-byte Security DataDir entry,
    # hash [sec_dir_off+8 .. size_of_headers), then sections sorted by PointerToRawData,
    # then remaining trailing bytes excluding the certificate table.
    h = hashlib.sha256()
    if sec_dir_off:
        h.update(data[0:checksum_off])
        h.update(data[checksum_off + 4 : sec_dir_off])
        h.update(data[sec_dir_off + 8 : min(size_of_headers, len(data))])
    else:
        h.update(data[0:checksum_off])
        h.update(data[checksum_off + 4 : min(size_of_headers, len(data))])

    sec_table_off = opt_off + opt_size
    sections: list[tuple[int, int]] = []
    for idx in range(num_sections):
        entry_off = sec_table_off + idx * 40
        if entry_off + 40 > len(data):
            break
        raw_size, raw_ptr = struct.unpack_from("<II", data, entry_off + 16)
        if raw_size > 0 and raw_ptr > 0:
            sections.append((raw_ptr, raw_size))
    sections.sort(key=lambda item: item[0])

    sum_of_bytes = min(size_of_headers, len(data))
    for raw_ptr, raw_size in sections:
        end = min(raw_ptr + raw_size, len(data))
        if end > raw_ptr:
            h.update(data[raw_ptr:end])
            sum_of_bytes += end - raw_ptr

    extra_end = sig_off if has_sig else len(data)
    if extra_end > sum_of_bytes:
        h.update(data[sum_of_bytes:extra_end])

    return h.hexdigest().lower(), machine, opt_magic, subsystem, pe_off, has_sig, sig_off, sig_size


def extract_sbat_entries(data: bytes) -> list[SbatEntry]:
    """Extract and parse embedded `.sbat` section CSV rows from a PE/EFI binary."""
    if len(data) < 0x40 or data[:2] != b"MZ":
        return []
    pe_off = struct.unpack_from("<I", data, 0x3C)[0]
    if pe_off + 24 > len(data) or data[pe_off : pe_off + 4] != b"PE\x00\x00":
        return []
    _machine, num_sections, _ts, _sym, _nsym, opt_size, _chars = struct.unpack_from("<HHIIIHH", data, pe_off + 4)
    sec_table_off = pe_off + 24 + opt_size
    sbat_raw = b""
    for idx in range(num_sections):
        entry_off = sec_table_off + idx * 40
        if entry_off + 40 > len(data):
            break
        name = data[entry_off : entry_off + 8].rstrip(b"\x00").decode("ascii", errors="ignore").lower()
        if name == ".sbat":
            virt_size = struct.unpack_from("<I", data, entry_off + 8)[0]
            raw_size, raw_ptr = struct.unpack_from("<II", data, entry_off + 16)
            take = min(raw_size, virt_size) if virt_size > 0 else raw_size
            sbat_raw = data[raw_ptr : min(raw_ptr + take, len(data))]
            break

    if not sbat_raw:
        return []
    text = sbat_raw.rstrip(b"\x00").decode("utf-8", errors="replace")
    entries: list[SbatEntry] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 2:
            continue
        try:
            gen = int(parts[1])
        except ValueError:
            continue
        entries.append(
            SbatEntry(
                component=parts[0].lower(),
                generation=gen,
                vendor=parts[2] if len(parts) > 2 else "",
                package=parts[3] if len(parts) > 3 else "",
                version=parts[4] if len(parts) > 4 else "",
                url=parts[5] if len(parts) > 5 else "",
            )
        )
    return entries


def parse_uefi_signature_list_sha256(esl_bytes: bytes) -> set[str]:
    """Parse UEFI EFI_SIGNATURE_LIST binary records and extract revoked SHA-256 hashes."""
    digests: set[str] = set()
    offset = 0
    total = len(esl_bytes)
    while offset + 28 <= total:
        sig_type = esl_bytes[offset : offset + 16]
        list_size, hdr_size, sig_size = struct.unpack_from("<III", esl_bytes, offset + 16)
        if list_size < 28 or offset + list_size > total:
            break
        data_off = offset + 28 + hdr_size
        list_end = offset + list_size
        if sig_type == EFI_CERT_SHA256_GUID and sig_size >= 48:
            pos = data_off
            while pos + sig_size <= list_end:
                digest = esl_bytes[pos + 16 : pos + 48]
                digests.add(digest.hex().lower())
                pos += sig_size
        offset = list_end
    return digests


def load_host_dbx_sha256() -> set[str]:
    """Load DBX SHA-256 revocations from built-in policy and Linux efivars when readable."""
    revoked = set(BUILTIN_REVOKED_DBX_SHA256)
    if sys.platform.startswith("linux"):
        efivars = Path("/sys/firmware/efi/efivars")
        if efivars.is_dir():
            for match in efivars.glob("dbx-*"):
                try:
                    raw = match.read_bytes()
                except OSError:
                    continue
                # First 4 bytes of Linux efivars file are EFI variable attributes
                if len(raw) > 32:
                    revoked.update(parse_uefi_signature_list_sha256(raw[4:]))
    return revoked


def _win_verify_trust(path: Path) -> Optional[bool]:
    """Run Windows WinVerifyTrust Authenticode validation when running on Windows."""
    if sys.platform != "win32":
        return None
    try:
        wintrust = ctypes.windll.wintrust  # type: ignore[attr-defined]
        WINTRUST_ACTION_GENERIC_VERIFY_V2 = (
            ctypes.c_ubyte * 16
        ).from_buffer_copy(uuid.UUID("00AAC56B-CD44-11d0-8CC2-00C04FC295EE").bytes_le)

        class WINTRUST_FILE_INFO(ctypes.Structure):
            _fields_ = [
                ("cbStruct", ctypes.c_uint32),
                ("pcwszFilePath", ctypes.c_wchar_p),
                ("hFile", ctypes.c_void_p),
                ("pgKnownSubject", ctypes.c_void_p),
            ]

        class WINTRUST_DATA(ctypes.Structure):
            _fields_ = [
                ("cbStruct", ctypes.c_uint32),
                ("pPolicyCallbackData", ctypes.c_void_p),
                ("pSIPClientData", ctypes.c_void_p),
                ("dwUIChoice", ctypes.c_uint32),
                ("fdwRevocationChecks", ctypes.c_uint32),
                ("dwUnionChoice", ctypes.c_uint32),
                ("pFile", ctypes.POINTER(WINTRUST_FILE_INFO)),
                ("dwStateAction", ctypes.c_uint32),
                ("hWVTStateData", ctypes.c_void_p),
                ("pwszURLReference", ctypes.c_wchar_p),
                ("dwProvFlags", ctypes.c_uint32),
                ("dwUIContext", ctypes.c_uint32),
            ]

        fi = WINTRUST_FILE_INFO(
            cbStruct=ctypes.sizeof(WINTRUST_FILE_INFO),
            pcwszFilePath=str(path),
            hFile=None,
            pgKnownSubject=None,
        )
        wd = WINTRUST_DATA(
            cbStruct=ctypes.sizeof(WINTRUST_DATA),
            pPolicyCallbackData=None,
            pSIPClientData=None,
            dwUIChoice=2,           # WTD_UI_NONE
            fdwRevocationChecks=0,  # WTD_REVOKE_NONE (offline-safe)
            dwUnionChoice=1,        # WTD_CHOICE_FILE
            pFile=ctypes.pointer(fi),
            dwStateAction=0,
            hWVTStateData=None,
            pwszURLReference=None,
            dwProvFlags=0,
            dwUIContext=0,
        )
        res = wintrust.WinVerifyTrust(None, ctypes.byref(WINTRUST_ACTION_GENERIC_VERIFY_V2), ctypes.byref(wd))
        return res == 0
    except Exception:
        return None


def _parse_win_certificate_type(data: bytes, sig_off: int, sig_size: int) -> str:
    if sig_off + 8 > len(data) or sig_size < 8:
        return "invalid"
    _length, _rev, cert_type = struct.unpack_from("<IHH", data, sig_off)
    return {
        0x0001: "X.509",
        0x0002: "PKCS#7 (Authenticode)",
        0x0004: "TS_STACK_SIGNED",
    }.get(cert_type, f"type=0x{cert_type:04x}")


def audit_efi_binary(
    path: Path,
    *,
    dbx_hashes: Optional[Iterable[str]] = None,
    sbat_policy: Optional[dict[str, int]] = None,
) -> EfiAuditReport:
    """Audit a PE/EFI binary for Authenticode structure, SHA-256 digest, DBX revocation, and SBAT."""
    path = Path(path)
    data = path.read_bytes()
    file_sha = hashlib.sha256(data).hexdigest().lower()
    report = EfiAuditReport(path=str(path), valid_pe=False, file_sha256=file_sha)

    try:
        auth_sha, machine, opt_magic, subsystem, _pe_off, has_sig, sig_off, sig_size = compute_authenticode_sha256(data)
    except ValueError as exc:
        report.warnings.append(str(exc))
        return report

    report.valid_pe = True
    report.architecture = _MACHINE_NAMES.get(machine, f"0x{machine:04x}")
    report.pe_format = "PE32+" if opt_magic == 0x020B else "PE32"
    report.subsystem = subsystem
    report.authenticode_sha256 = auth_sha
    report.has_security_directory = has_sig
    report.signature_bytes = sig_size if has_sig else 0
    if has_sig:
        report.signature_type = _parse_win_certificate_type(data, sig_off, sig_size)
        report.os_trust_verified = _win_verify_trust(path)
        if report.os_trust_verified is False:
            report.warnings.append("Windows WinVerifyTrust reported untrusted or invalid signature.")
    else:
        report.warnings.append("Binary is unsigned (no PE Security Directory); may fail under Secure Boot.")

    if subsystem != 10:
        report.warnings.append(f"PE subsystem is {subsystem} (expected 10 = EFI Application).")

    active_dbx = {d.lower() for d in dbx_hashes} if dbx_hashes is not None else load_host_dbx_sha256()
    if auth_sha in active_dbx or file_sha in active_dbx:
        report.dbx_revoked = True
        report.warnings.append("REVOKED: Digest matches UEFI DBX revocation list.")

    policy = sbat_policy if sbat_policy is not None else DEFAULT_MIN_SBAT_GENERATIONS
    sbat_entries = extract_sbat_entries(data)
    if sbat_entries:
        report.sbat_entries = [asdict(e) for e in sbat_entries]
        outdated = []
        for entry in sbat_entries:
            min_gen = policy.get(entry.component)
            if min_gen is not None and entry.generation < min_gen:
                outdated.append(f"{entry.component}={entry.generation} < {min_gen}")
        if outdated:
            report.sbat_status = "revoked"
            report.warnings.append("SBAT REVOKED: " + ", ".join(outdated))
        else:
            report.sbat_status = "ok"

    return report


def audit_image_or_directory(
    target: Path,
    *,
    dbx_hashes: Optional[Iterable[str]] = None,
    sbat_policy: Optional[dict[str, int]] = None,
) -> list[EfiAuditReport]:
    """Audit a single `.efi` binary, a directory tree, or an ISO9660 image for Secure Boot posture."""
    target = Path(target)
    if target.is_file():
        if target.suffix.lower() == ".efi":
            return [audit_efi_binary(target, dbx_hashes=dbx_hashes, sbat_policy=sbat_policy)]
        info = probe_image(target)
        if info.kind.value == "iso9660":
            with tempfile.TemporaryDirectory(prefix="smartboot_pki_") as tmp:
                out = Path(tmp)
                extract_iso_python(target, out)
                return audit_image_or_directory(out, dbx_hashes=dbx_hashes, sbat_policy=sbat_policy)
        return [audit_efi_binary(target, dbx_hashes=dbx_hashes, sbat_policy=sbat_policy)]

    reports: list[EfiAuditReport] = []
    if target.is_dir():
        for efi_file in sorted(p for p in target.rglob("*") if p.is_file() and p.suffix.lower() == ".efi"):
            reports.append(audit_efi_binary(efi_file, dbx_hashes=dbx_hashes, sbat_policy=sbat_policy))
    return reports


def export_audit_report_json(reports: list[EfiAuditReport], dest_path: Path) -> Path:
    dest_path = Path(dest_path)
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "audited_count": len(reports),
        "revoked_count": sum(1 for r in reports if r.dbx_revoked or r.sbat_status == "revoked"),
        "unsigned_count": sum(1 for r in reports if r.valid_pe and not r.has_security_directory),
        "reports": [r.to_dict() for r in reports],
    }
    dest_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return dest_path
