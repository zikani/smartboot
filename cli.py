#!/usr/bin/env python3
"""Scriptable headless CLI entrypoint for SmartBoot 2.0 (zero Qt dependency).

Subcommands:
  list-devices       List detected removable USB drives with metadata & confirmation token
  inspect            Inspect an ISO, IMG, WIM, ESD, VHDX, FFU, 7z, or compressed image
  audit-efi          Audit EFI binaries, ISO images, or directories for DBX/SBAT revocations
  hash               Compute MD5, SHA1, SHA256, and SHA512 digests of a file
  fetch-windows      List Windows retail releases or resolve an HTTPS download link (Fido-style)
  bootloader-status  Show bootloader, UEFI:NTFS provenance, and offline bundle status
  bundle             Verify, export, or import an offline bootloader bundle (.tar.gz)
  write              Write/format a target USB drive (requires --confirm <token> unless --dry-run)
"""

from __future__ import annotations

import argparse
import json
import sys
import threading
from pathlib import Path
from typing import Optional

APP_ROOT = Path(__file__).resolve().parent
SRC_DIR = APP_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))


def _emit(payload: object, *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, default=str))
    elif isinstance(payload, str):
        print(payload)
    else:
        print(json.dumps(payload, indent=2, default=str))


def _cmd_list_devices(args: argparse.Namespace) -> int:
    from usb.devices import list_usb_devices

    devices = list_usb_devices(include_usb_hdd=args.include_hdd)
    rows = [
        {
            "device_id": d.device_id,
            "description": d.description,
            "size": d.size,
            "label": d.label(),
            "detail_summary": d.detail_summary(),
            "confirmation_token": d.confirmation_token(),
        }
        for d in devices
    ]
    if args.json:
        _emit({"devices": rows}, as_json=True)
        return 0
    if not rows:
        print("No removable USB drives detected.")
        return 0
    for r in rows:
        print(f"{r['device_id']}  |  {r['label']}  |  confirm={r['confirmation_token']}")
    return 0


def _cmd_inspect(args: argparse.Namespace) -> int:
    from imaging.containers import describe_container_image, inspect_container_image
    from imaging.iso import probe_image

    target = Path(args.image)
    if not target.is_file():
        print(f"Error: file not found: {target}", file=sys.stderr)
        return 2

    info = probe_image(target)
    payload: dict = {
        "path": str(target),
        "kind": info.kind.value,
        "description": info.describe(),
        "size": info.size,
        "size_known": info.size_known,
        "container_size": info.container_size,
        "volume_label": info.volume_label,
        "has_efi": info.has_efi,
        "has_eltorito": info.has_eltorito,
        "is_hybrid": info.is_hybrid,
        "looks_like_windows": info.looks_like_windows,
        "has_large_wim": info.has_large_wim,
        "container": inspect_container_image(target),
        "container_summary": describe_container_image(target),
    }
    if args.audit_secureboot:
        from security.pki import audit_image_or_directory

        reports = audit_image_or_directory(target)
        payload["secureboot_audit"] = [r.to_dict() for r in reports]
        payload["secureboot_revoked_count"] = sum(
            1 for r in reports if r.dbx_revoked or r.sbat_status == "revoked"
        )

    if args.json:
        _emit(payload, as_json=True)
    else:
        print(f"File:        {target.name}")
        print(f"Detected:    {info.describe()}")
        print(f"Label:       {info.volume_label}")
        if payload["container_summary"]:
            print(f"Container:   {payload['container_summary']}")
        if args.audit_secureboot:
            print(
                f"Secure Boot: {len(payload['secureboot_audit'])} EFI file(s), "
                f"{payload['secureboot_revoked_count']} revoked"
            )
    return 0


def _cmd_audit_efi(args: argparse.Namespace) -> int:
    from security.pki import audit_image_or_directory, parse_uefi_signature_list_sha256

    target = Path(args.target)
    if not target.exists():
        print(f"Error: path not found: {target}", file=sys.stderr)
        return 2

    dbx_hashes: Optional[set[str]] = None
    if args.dbx:
        dbx_path = Path(args.dbx)
        dbx_hashes = parse_uefi_signature_list_sha256(dbx_path.read_bytes())

    reports = audit_image_or_directory(target, dbx_hashes=dbx_hashes)
    revoked = [r for r in reports if r.dbx_revoked or r.sbat_status == "revoked"]
    payload = {
        "target": str(target),
        "total": len(reports),
        "revoked_count": len(revoked),
        "reports": [r.to_dict() for r in reports],
    }
    if args.json:
        _emit(payload, as_json=True)
    else:
        print(f"Audited {len(reports)} EFI binary(ies) under {target}: {len(revoked)} revoked.")
        for r in reports:
            status = "REVOKED" if (r.dbx_revoked or r.sbat_status == "revoked") else "OK"
            print(f"  [{status}] {Path(r.path).name} ({r.architecture}, sbat={r.sbat_status}, dbx={r.dbx_revoked})")
    return 1 if (args.fail_on_revoked and revoked) else 0


def _cmd_hash(args: argparse.Namespace) -> int:
    from imaging.iso import compute_checksums

    target = Path(args.path)
    if not target.is_file():
        print(f"Error: file not found: {target}", file=sys.stderr)
        return 2
    res = compute_checksums(target)
    if args.algo:
        key = args.algo.lower()
        val = getattr(res, key)
        if args.json:
            _emit({"path": str(target), key: val}, as_json=True)
        else:
            print(val)
        return 0
    payload = {
        "path": str(target),
        "md5": res.md5,
        "sha1": res.sha1,
        "sha256": res.sha256,
        "sha512": res.sha512,
    }
    _emit(payload, as_json=args.json)
    return 0


def _cmd_fetch_windows(args: argparse.Namespace) -> int:
    from imaging.windows_iso import (
        WINDOWS_RELEASE_CATALOG,
        fetch_windows_skus,
        resolve_windows_download_link,
    )

    if args.list_releases or not args.release:
        rows = [
            {
                "id": str(r.product_edition_id),
                "os": r.os_name,
                "release": r.release,
                "edition": r.edition_name,
                "arch": r.arch,
                "label": r.label(),
            }
            for r in WINDOWS_RELEASE_CATALOG
        ]
        _emit({"releases": rows}, as_json=args.json)
        return 0

    rel = next(
        (
            r for r in WINDOWS_RELEASE_CATALOG
            if str(r.product_edition_id) == str(args.release) or r.release.lower() == str(args.release).lower()
        ),
        None,
    )
    if rel is None:
        print(f"Error: unknown release '{args.release}'. Use --list-releases.", file=sys.stderr)
        return 2

    sid, skus = fetch_windows_skus(rel)
    if not skus:
        print("Error: Microsoft returned no SKUs for this release.", file=sys.stderr)
        return 1
    chosen = next(
        (s for s in skus if args.lang.lower() in s.language.lower() or args.lang.lower() in s.localized_language.lower()),
        skus[0],
    )
    resolved = resolve_windows_download_link(rel, chosen, sid)
    payload = {
        "release": rel.label(),
        "language": chosen.localized_language,
        "architecture": resolved.architecture,
        "url": resolved.url,
        "expires_note": "Microsoft download links expire after ~24 hours.",
    }
    _emit(payload, as_json=args.json)
    return 0


def _cmd_bootloader_status(args: argparse.Namespace) -> int:
    from bootloader.installer import BootloaderInstaller

    installer = BootloaderInstaller(APP_ROOT)
    report = {
        "provenance": installer.verify_provenance_report(),
        "offline_bundle": installer.offline_bundle_status(),
    }
    _emit(report, as_json=args.json)
    return 0


def _cmd_bundle(args: argparse.Namespace) -> int:
    from bootloader.offline_bundle import (
        export_offline_bundle,
        import_offline_bundle,
        offline_bundle_dir,
        verify_offline_bundle,
    )

    if args.bundle_action == "verify":
        target = Path(args.path) if args.path else offline_bundle_dir(APP_ROOT)
        res = verify_offline_bundle(target)
        _emit(res.to_dict(), as_json=args.json)
        return 0 if res.valid else 1
    if args.bundle_action == "export":
        src = Path(args.source)
        out = Path(args.output)
        manifest = export_offline_bundle(src, out, entries={})
        _emit({"archive": str(out), "entries": manifest}, as_json=args.json)
        return 0
    if args.bundle_action == "import":
        archive = Path(args.archive)
        dest = Path(args.dest) if args.dest else offline_bundle_dir(APP_ROOT)
        res = import_offline_bundle(archive, dest)
        _emit(res.to_dict(), as_json=args.json)
        return 0 if res.valid else 1
    return 2


def _cmd_write(args: argparse.Namespace) -> int:
    from bootloader.installer import BootloaderInstaller
    from imaging.writer import ImageWriter, WriteRequest
    from usb.devices import list_usb_devices

    image = Path(args.image)
    if not image.is_file():
        print(f"Error: image not found: {image}", file=sys.stderr)
        return 2

    devices = list_usb_devices(include_usb_hdd=args.include_hdd)
    dev = next((d for d in devices if d.device_id == args.device), None)
    if dev is None:
        print(f"Error: target device '{args.device}' not found among removable USB drives.", file=sys.stderr)
        return 2

    req = WriteRequest(
        image=image,
        device=dev,
        scheme=args.scheme,
        boot_selection="iso",
        filesystem=args.filesystem,
        volume_label=args.label,
        quick_format=not args.full_format,
        write_mode=args.mode,
        verify_after_write=args.verify,
    )
    if args.dry_run:
        _emit(
            {
                "dry_run": True,
                "device": dev.device_id,
                "confirmation_token_required": dev.confirmation_token(),
                "image": str(image),
                "scheme": req.scheme,
                "filesystem": req.filesystem,
                "label": req.volume_label,
                "write_mode": req.write_mode,
                "verify_after_write": req.verify_after_write,
            },
            as_json=args.json,
        )
        return 0

    expected_token = dev.confirmation_token()
    if args.confirm != expected_token:
        print(
            f"Refused destructive write: pass --confirm {expected_token!r} to confirm erasing {dev.label()}.",
            file=sys.stderr,
        )
        return 3

    writer = ImageWriter(BootloaderInstaller(APP_ROOT))
    logs: list[str] = []

    def _log(msg: str) -> None:
        logs.append(msg)
        if not args.json:
            print(msg)

    def _prog(pct: int) -> None:
        if not args.json and pct % 20 == 0:
            print(f"[{pct}%]", flush=True)

    writer.run(req, _prog, _log, threading.Event())
    if args.json:
        _emit({"ok": True, "device": dev.device_id, "image": str(image), "log": logs}, as_json=True)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="smartboot-cli", description="SmartBoot 2.0 scriptable CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    p_ld = sub.add_parser("list-devices", help="List detected removable USB drives")
    p_ld.add_argument("--include-hdd", action="store_true", help="Include USB hard drives")
    p_ld.add_argument("--json", action="store_true")
    p_ld.set_defaults(func=_cmd_list_devices)

    p_in = sub.add_parser("inspect", help="Inspect an image or container file")
    p_in.add_argument("image")
    p_in.add_argument("--audit-secureboot", action="store_true")
    p_in.add_argument("--json", action="store_true")
    p_in.set_defaults(func=_cmd_inspect)

    p_au = sub.add_parser("audit-efi", help="Audit EFI binaries/ISOs for DBX/SBAT revocations")
    p_au.add_argument("target")
    p_au.add_argument("--dbx", help="Path to UEFI dbx EFI_SIGNATURE_LIST binary")
    p_au.add_argument("--fail-on-revoked", action="store_true", help="Exit non-zero if any binary is revoked")
    p_au.add_argument("--json", action="store_true")
    p_au.set_defaults(func=_cmd_audit_efi)

    p_ha = sub.add_parser("hash", help="Compute file digests")
    p_ha.add_argument("path")
    p_ha.add_argument("--algo", choices=["md5", "sha1", "sha256", "sha512"])
    p_ha.add_argument("--json", action="store_true")
    p_ha.set_defaults(func=_cmd_hash)

    p_fw = sub.add_parser("fetch-windows", help="Resolve official Windows retail ISO HTTPS links")
    p_fw.add_argument("--list-releases", action="store_true")
    p_fw.add_argument("--release", help="Release ID from --list-releases")
    p_fw.add_argument("--lang", default="English")
    p_fw.add_argument("--arch", default="x64", choices=["x64", "arm64"])
    p_fw.add_argument("--json", action="store_true")
    p_fw.set_defaults(func=_cmd_fetch_windows)

    p_bs = sub.add_parser("bootloader-status", help="Show bootloader & offline bundle status")
    p_bs.add_argument("--json", action="store_true")
    p_bs.set_defaults(func=_cmd_bootloader_status)

    p_bn = sub.add_parser("bundle", help="Manage offline bootloader bundles")
    bn_sub = p_bn.add_subparsers(dest="bundle_action", required=True)
    b_ver = bn_sub.add_parser("verify")
    b_ver.add_argument("path", nargs="?")
    b_ver.add_argument("--json", action="store_true")
    b_exp = bn_sub.add_parser("export")
    b_exp.add_argument("source")
    b_exp.add_argument("output")
    b_exp.add_argument("--json", action="store_true")
    b_imp = bn_sub.add_parser("import")
    b_imp.add_argument("archive")
    b_imp.add_argument("dest", nargs="?")
    b_imp.add_argument("--json", action="store_true")
    p_bn.set_defaults(func=_cmd_bundle)

    p_wr = sub.add_parser("write", help="Write/format a USB drive (requires --confirm token)")
    p_wr.add_argument("--image", required=True)
    p_wr.add_argument("--device", required=True)
    p_wr.add_argument("--scheme", default="auto", choices=["auto", "mbr", "gpt"])
    p_wr.add_argument("--filesystem", default="FAT32")
    p_wr.add_argument("--label", default="SMARTBOOT")
    p_wr.add_argument("--mode", default="iso", choices=["iso", "dd"])
    p_wr.add_argument("--full-format", action="store_true")
    p_wr.add_argument("--verify", action="store_true")
    p_wr.add_argument("--include-hdd", action="store_true")
    p_wr.add_argument("--confirm", default="")
    p_wr.add_argument("--dry-run", action="store_true")
    p_wr.add_argument("--json", action="store_true")
    p_wr.set_defaults(func=_cmd_write)

    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
