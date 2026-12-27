#!/usr/bin/env python3
"""Fetch, verify, and assemble pinned upstream UEFI:NTFS + efifs NTFS driver assets.

Downloads official standalone releases (NOT demo stubs), verifies exact pinned
SHA-256 digests and PE32+ EFI headers, writes ``THIRD_PARTY_NOTICES.md`` and
``provenance.json``, and builds a 1 MiB FAT16 ``uefi-ntfs.img`` image when
``mkfs.vfat``/``mtools`` are available (or stores verified EFI binaries in
``out_dir``).

Licensing note:
  - pbatard/uefi-ntfs v2.9 is licensed under GPL-2.0.
  - pbatard/efifs v1.13 is licensed under GPL-3.0.
Review license obligations before redistributing fetched binaries.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from bootloader.installer import validate_pe_efi_binary  # noqa: E402
from res.uefi.build_uefi_ntfs import verify_uefi_ntfs_upstream  # noqa: E402


@dataclass(frozen=True)
class PinnedAsset:
    name: str
    install_relpath: str
    url: str
    sha256: str
    version: str
    license_spdx: str
    component: str


PINNED_UEFI_NTFS_ASSETS: tuple[PinnedAsset, ...] = (
    PinnedAsset(
        name="bootx64_signed.efi",
        install_relpath="EFI/BOOT/BOOTX64.EFI",
        url="https://github.com/pbatard/uefi-ntfs/releases/download/v2.9/bootx64_signed.efi",
        sha256="be0ba052b0a76e0b27e5669b61de36c37502afb5399b53410dc970e042dc2939",
        version="v2.9",
        license_spdx="GPL-2.0",
        component="pbatard/uefi-ntfs",
    ),
    PinnedAsset(
        name="bootia32_signed.efi",
        install_relpath="EFI/BOOT/BOOTIA32.EFI",
        url="https://github.com/pbatard/uefi-ntfs/releases/download/v2.9/bootia32_signed.efi",
        sha256="b760f57adb5c2609038d9f880e3294892ec73cc7ea1fdd357298f8946b260145",
        version="v2.9",
        license_spdx="GPL-2.0",
        component="pbatard/uefi-ntfs",
    ),
    PinnedAsset(
        name="bootaa64_signed.efi",
        install_relpath="EFI/BOOT/BOOTAA64.EFI",
        url="https://github.com/pbatard/uefi-ntfs/releases/download/v2.9/bootaa64_signed.efi",
        sha256="b8746dff0f586363674a5a0e23a70b5e3fad914eb36c6bad47e0b748251289f0",
        version="v2.9",
        license_spdx="GPL-2.0",
        component="pbatard/uefi-ntfs",
    ),
    PinnedAsset(
        name="ntfs_x64.efi",
        install_relpath="EFI/Rufus/ntfs_x64.efi",
        url="https://github.com/pbatard/efifs/releases/download/v1.13/ntfs_x64.efi",
        sha256="202aeb2cc078693e9c03f3c0a64e8c6c44f2c75eded8a32ada5e1589753b3317",
        version="v1.13",
        license_spdx="GPL-3.0",
        component="pbatard/efifs",
    ),
    PinnedAsset(
        name="ntfs_ia32.efi",
        install_relpath="EFI/Rufus/ntfs_ia32.efi",
        url="https://github.com/pbatard/efifs/releases/download/v1.13/ntfs_ia32.efi",
        sha256="ca8832ad803cd3049fc6d35712791d79c8eb8036be3408580aff9422ad0db30a",
        version="v1.13",
        license_spdx="GPL-3.0",
        component="pbatard/efifs",
    ),
    PinnedAsset(
        name="ntfs_aa64.efi",
        install_relpath="EFI/Rufus/ntfs_aa64.efi",
        url="https://github.com/pbatard/efifs/releases/download/v1.13/ntfs_aa64.efi",
        sha256="a56a93d2ea6f97e3548fae54eddc806288443f8b7d7f61c741fc7857b5b60096",
        version="v1.13",
        license_spdx="GPL-3.0",
        component="pbatard/efifs",
    ),
)


class _HttpsOnlyRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urllib.parse.urlparse(newurl).scheme.lower() != "https":
            raise ValueError(f"Refusing insecure redirect to non-HTTPS URL: {newurl}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _download_verified(asset: PinnedAsset, dest_dir: Path, timeout: int = 30) -> Path:
    if urllib.parse.urlparse(asset.url).scheme.lower() != "https":
        raise ValueError(f"Asset URL must use HTTPS: {asset.url}")
    opener = urllib.request.build_opener(_HttpsOnlyRedirect())
    req = urllib.request.Request(asset.url, headers={"User-Agent": "SmartBoot/2.0"})
    with opener.open(req, timeout=timeout) as resp:
        raw = resp.read()

    actual_sha = hashlib.sha256(raw).hexdigest().lower()
    if actual_sha != asset.sha256.lower():
        raise ValueError(
            f"SHA-256 mismatch for {asset.name}: expected {asset.sha256}, got {actual_sha}"
        )

    out_path = dest_dir / asset.name
    out_path.write_bytes(raw)
    if not validate_pe_efi_binary(out_path):
        out_path.unlink(missing_ok=True)
        raise ValueError(f"Downloaded file {asset.name} is not a valid PE32+ EFI executable.")
    return out_path


def build_fat_uefi_ntfs_image(asset_paths: dict[str, Path], out_img: Path) -> bool:
    """Assemble a 1 MiB FAT16 uefi-ntfs.img using mkfs.vfat + mtools (Linux CI/host)."""
    mkfs = shutil.which("mkfs.vfat") or shutil.which("mkfs.fat")
    mmd = shutil.which("mmd")
    mcopy = shutil.which("mcopy")
    if not (mkfs and mmd and mcopy):
        return False

    out_img.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=str(out_img.parent), suffix=".img.tmp", delete=False) as tf:
        tmp_img = Path(tf.name)
    try:
        # 1 MiB zero-filled image formatted as FAT16 labeled UEFI_NTFS
        tmp_img.write_bytes(b"\x00" * (1024 * 1024))
        subprocess.run(
            [mkfs, "-F", "16", "-n", "UEFI_NTFS", str(tmp_img)],
            check=True,
            capture_output=True,
            text=True,
        )
        for rel_dir in ("::/EFI", "::/EFI/BOOT", "::/EFI/Rufus"):
            subprocess.run(
                [mmd, "-i", str(tmp_img), rel_dir],
                check=True,
                capture_output=True,
                text=True,
            )
        for asset in PINNED_UEFI_NTFS_ASSETS:
            src = asset_paths[asset.name]
            subprocess.run(
                [mcopy, "-i", str(tmp_img), str(src), f"::/{asset.install_relpath}"],
                check=True,
                capture_output=True,
                text=True,
            )
        tmp_img.replace(out_img)
        return True
    except Exception:
        tmp_img.unlink(missing_ok=True)
        raise


def write_notices_and_provenance(
    out_dir: Path,
    asset_paths: dict[str, Path],
    img_path: Path | None,
) -> Path:
    notices = (
        "# Third-Party Bootloader Notices (UEFI:NTFS Bundle)\n\n"
        "This directory contains verified upstream binaries fetched by `scripts/fetch_upstream_bootloaders.py`:\n\n"
        "- **pbatard/uefi-ntfs v2.9** — Licensed under **GPL-2.0** (`https://github.com/pbatard/uefi-ntfs/releases/tag/v2.9`)\n"
        "- **pbatard/efifs v1.13** — Licensed under **GPL-3.0** (`https://github.com/pbatard/efifs/releases/tag/v1.13`)\n\n"
        "Review GPL-2.0 and GPL-3.0 source-offer and redistribution obligations before distributing bundled binaries.\n"
    )
    (out_dir / "THIRD_PARTY_NOTICES.md").write_text(notices, encoding="utf-8")

    files_meta: dict[str, dict[str, object]] = {}
    for asset in PINNED_UEFI_NTFS_ASSETS:
        p = asset_paths[asset.name]
        files_meta[asset.name] = {
            "sha256": asset.sha256,
            "size": p.stat().st_size,
            "version": asset.version,
            "component": asset.component,
            "source_url": asset.url,
            "license": asset.license_spdx,
            "install_relpath": asset.install_relpath,
        }

    if img_path is not None and img_path.is_file():
        img_raw = img_path.read_bytes()
        img_sha = hashlib.sha256(img_raw).hexdigest()
        files_meta[img_path.name] = {
            "sha256": img_sha,
            "size": len(img_raw),
            "version": "uefi-ntfs-v2.9+efifs-v1.13",
            "component": "SmartBoot assembled FAT16 ESP",
            "source_url": "https://github.com/pbatard/uefi-ntfs/releases/tag/v2.9",
            "license": "GPL-2.0 AND GPL-3.0",
        }

    manifest = {
        "component": "uefi-ntfs",
        "version": "uefi-ntfs-v2.9+efifs-v1.13",
        "source_url": "https://github.com/pbatard/uefi-ntfs/releases/tag/v2.9",
        "license": "GPL-2.0 AND GPL-3.0",
        "files": files_meta,
    }
    prov_path = out_dir / "provenance.json"
    prov_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return prov_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Fetch pinned upstream UEFI:NTFS + efifs binaries and verify SHA-256 provenance."
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=ROOT / "res" / "uefi" / "upstream",
        help="Target upstream directory (default: res/uefi/upstream)",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Offline verify existing uefi-ntfs.img and provenance.json without downloading",
    )
    parser.add_argument(
        "--list",
        action="store_true",
        help="Print pinned upstream assets, URLs, licenses, and SHA-256 digests",
    )
    args = parser.parse_args(argv)

    if args.list:
        for a in PINNED_UEFI_NTFS_ASSETS:
            print(f"{a.component} {a.version} | {a.license_spdx} | {a.name} | {a.sha256}")
        return 0

    if args.check:
        ok, msg = verify_uefi_ntfs_upstream(args.out_dir)
        print(msg)
        return 0 if ok else 1

    out_dir = args.out_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    asset_paths: dict[str, Path] = {}
    for asset in PINNED_UEFI_NTFS_ASSETS:
        print(f"Downloading {asset.name} ({asset.component} {asset.version}, {asset.license_spdx})…")
        asset_paths[asset.name] = _download_verified(asset, out_dir)
        print(f"  Verified SHA-256 {asset.sha256[:16]}… + PE32+ EFI header")

    img_path = out_dir / "uefi-ntfs.img"
    built_img = build_fat_uefi_ntfs_image(asset_paths, img_path)
    prov = write_notices_and_provenance(out_dir, asset_paths, img_path if built_img else None)
    print(f"Wrote provenance manifest: {prov}")
    if built_img:
        ok, msg = verify_uefi_ntfs_upstream(out_dir)
        print(msg)
        return 0 if ok else 1
    print(
        "Note: mkfs.vfat/mtools not installed; verified EFI binaries were downloaded "
        "without assembling uefi-ntfs.img."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
