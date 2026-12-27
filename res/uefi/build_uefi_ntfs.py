"""UEFI:NTFS provenance verification & stale demo image cleanup for SmartBoot.

UEFI:NTFS requires a verified upstream NTFS EFI filesystem driver and
chainloader binary in ``res/uefi/upstream/uefi-ntfs.img`` accompanied by
``res/uefi/upstream/provenance.json`` containing ``sha256``, ``source_url``,
and ``license`` metadata. SmartBoot never generates or ships a stub PE
message payload as a replacement.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

_MIN_REAL_UEFI_NTFS_IMG_BYTES = 256 * 1024
_STUB_MARKER = b"SmartBoot UEFI:NTFS"


def verify_uefi_ntfs_upstream(upstream_dir: Path) -> tuple[bool, str]:
    """Validate upstream uefi-ntfs.img and provenance.json metadata + SHA-256."""
    img_path = upstream_dir / "uefi-ntfs.img"
    prov_path = upstream_dir / "provenance.json"
    if not img_path.is_file():
        return False, f"Missing upstream image: {img_path}"
    if not prov_path.is_file():
        return False, f"Missing provenance manifest: {prov_path}"
    raw = img_path.read_bytes()
    if len(raw) < _MIN_REAL_UEFI_NTFS_IMG_BYTES:
        return False, f"Upstream image too small ({len(raw)} < {_MIN_REAL_UEFI_NTFS_IMG_BYTES} bytes)."
    if _STUB_MARKER in raw:
        return False, "Rejected stub payload containing SmartBoot demo marker."

    try:
        manifest = json.loads(prov_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return False, f"Invalid provenance.json: {exc}"

    entry = (manifest.get("files") or {}).get(img_path.name)
    if not isinstance(entry, dict):
        return False, f"provenance.json missing files['{img_path.name}'] entry."

    expected_sha = str(entry.get("sha256") or "").strip().lower()
    if len(expected_sha) != 64:
        return False, "provenance.json missing valid 64-char SHA-256 digest."

    source_url = str(entry.get("source_url") or manifest.get("source_url") or "").strip()
    license_name = str(entry.get("license") or manifest.get("license") or "").strip()
    if not source_url.startswith(("https://", "http://")):
        return False, "provenance.json missing valid http(s) source_url."
    if not license_name:
        return False, "provenance.json missing license field."

    actual_sha = hashlib.sha256(raw).hexdigest().lower()
    if actual_sha != expected_sha:
        return False, f"SHA-256 mismatch: expected {expected_sha}, got {actual_sha}."

    return True, f"Verified {img_path.name} ({len(raw)} bytes, SHA-256 {actual_sha})."


def write_provenance(
    img_path: Path,
    *,
    upstream_dir: Path,
    source_url: str,
    version: str,
    license_name: str,
) -> Path:
    """Copy or pin an authentic upstream uefi-ntfs.img and write provenance.json."""
    if not img_path.is_file():
        raise FileNotFoundError(f"Image not found: {img_path}")
    raw = img_path.read_bytes()
    if len(raw) < _MIN_REAL_UEFI_NTFS_IMG_BYTES or _STUB_MARKER in raw:
        raise ValueError("Refusing to write provenance for a stub or undersized UEFI:NTFS image.")
    if not source_url.startswith(("https://", "http://")):
        raise ValueError("source_url must start with https:// or http://")
    if not license_name.strip():
        raise ValueError("license must not be empty")

    upstream_dir.mkdir(parents=True, exist_ok=True)
    dst_img = upstream_dir / "uefi-ntfs.img"
    if img_path.resolve() != dst_img.resolve():
        dst_img.write_bytes(raw)
    digest = hashlib.sha256(raw).hexdigest()
    manifest = {
        "component": "uefi-ntfs",
        "version": version.strip() or "unknown",
        "source_url": source_url.strip(),
        "license": license_name.strip(),
        "files": {
            "uefi-ntfs.img": {
                "sha256": digest,
                "size": len(raw),
                "source_url": source_url.strip(),
                "license": license_name.strip(),
            }
        },
    }
    prov_path = upstream_dir / "provenance.json"
    prov_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return prov_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="SmartBoot UEFI:NTFS provenance & cleanup helper")
    parser.add_argument("--verify", action="store_true", help="Verify res/uefi/upstream/uefi-ntfs.img against provenance.json")
    parser.add_argument("--upstream-dir", type=Path, default=None, help="Override upstream directory")
    parser.add_argument("--generate-provenance", type=Path, default=None, help="Pin an authentic uefi-ntfs.img with provenance.json")
    parser.add_argument("--source-url", default="", help="Upstream HTTPS URL for provenance metadata")
    parser.add_argument("--version", default="unknown", help="Upstream version string")
    parser.add_argument("--license", dest="license_name", default="", help="License identifier (e.g. GPL-2.0-or-later)")
    args = parser.parse_args(argv)

    res_dir = Path(__file__).resolve().parent
    upstream_dir = args.upstream_dir or (res_dir / "upstream")

    if args.generate_provenance is not None:
        prov = write_provenance(
            args.generate_provenance,
            upstream_dir=upstream_dir,
            source_url=args.source_url,
            version=args.version,
            license_name=args.license_name,
        )
        print(f"Wrote provenance manifest: {prov}")
        return 0

    if args.verify:
        ok, msg = verify_uefi_ntfs_upstream(upstream_dir)
        print(msg)
        return 0 if ok else 1

    stub = res_dir / "uefi-ntfs.img"
    if stub.is_file():
        raw = stub.read_bytes()
        if len(raw) < _MIN_REAL_UEFI_NTFS_IMG_BYTES or _STUB_MARKER in raw:
            stub.unlink()
            print(f"Removed incomplete stub image: {stub}")
            return 0
    print("UEFI:NTFS check complete (no stub image generated).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
