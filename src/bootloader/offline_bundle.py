"""Offline bootloader bundle manager with SHA-256 provenance, stub rejection, and safe archive import/export."""

from __future__ import annotations

import hashlib
import json
import shutil
import tarfile
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from bootloader.installer import _is_stub_payload, validate_pe_efi_binary

BUNDLE_MANIFEST_NAME = "bundle_manifest.json"
DEFAULT_BUNDLE_REL_DIR = Path("res") / "bootloaders" / "offline"
_NOTICES_NAME = "THIRD_PARTY_NOTICES.md"

_REQUIRED_MIN_SIZES = {
    "uefi-ntfs.img": 256 * 1024,
    "KERNEL.SYS": 16 * 1024,
    "COMMAND.COM": 16 * 1024,
    "grldr": 32 * 1024,
    "freeldr.sys": 16 * 1024,
}


@dataclass(frozen=True)
class BundleVerifyResult:
    valid: bool
    bundle_dir: Path
    verified_files: tuple[str, ...]
    errors: tuple[str, ...]


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            buf = fh.read(1024 * 1024)
            if not buf:
                break
            h.update(buf)
    return h.hexdigest().lower()


def offline_bundle_dir(app_root: Path) -> Path:
    return Path(app_root) / DEFAULT_BUNDLE_REL_DIR


def verify_offline_bundle(bundle_dir: Path) -> BundleVerifyResult:
    """Verify an offline bootloader bundle directory against its SHA-256 manifest and license metadata."""
    bundle_dir = Path(bundle_dir)
    manifest_path = bundle_dir / BUNDLE_MANIFEST_NAME
    if not manifest_path.is_file():
        return BundleVerifyResult(False, bundle_dir, (), (f"Missing {BUNDLE_MANIFEST_NAME} in {bundle_dir}",))
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return BundleVerifyResult(False, bundle_dir, (), (f"Invalid {BUNDLE_MANIFEST_NAME}: {exc}",))

    files = manifest.get("files")
    if not isinstance(files, dict) or not files:
        return BundleVerifyResult(False, bundle_dir, (), ("Bundle manifest has no files.",))

    verified: list[str] = []
    errors: list[str] = []
    base_resolved = bundle_dir.resolve()

    for rel, meta in files.items():
        if not isinstance(meta, dict):
            errors.append(f"Invalid metadata entry for {rel}")
            continue
        rel_path = Path(rel)
        if rel_path.is_absolute() or ".." in rel_path.parts:
            errors.append(f"Unsafe relative path in manifest: {rel}")
            continue
        file_path = (bundle_dir / rel_path).resolve()
        try:
            file_path.relative_to(base_resolved)
        except ValueError:
            errors.append(f"Path escapes bundle directory: {rel}")
            continue
        if not file_path.is_file():
            errors.append(f"Missing bundle file: {rel}")
            continue

        expected_sha = str(meta.get("sha256") or "").strip().lower()
        license_spdx = str(meta.get("license") or "").strip()
        source_url = str(meta.get("source_url") or "").strip()
        if len(expected_sha) != 64:
            errors.append(f"Missing/invalid SHA-256 for {rel}")
            continue
        if not license_spdx:
            errors.append(f"Missing license SPDX identifier for {rel}")
            continue
        if source_url and not source_url.startswith("https://"):
            errors.append(f"Non-HTTPS source_url for {rel}: {source_url}")
            continue

        raw = file_path.read_bytes()
        min_sz = _REQUIRED_MIN_SIZES.get(file_path.name, 1)
        if _is_stub_payload(raw, min_size=min_sz):
            errors.append(f"Rejected stub or undersized payload: {rel}")
            continue
        if file_path.suffix.lower() == ".efi" and not validate_pe_efi_binary(file_path):
            errors.append(f"Invalid PE/EFI binary header: {rel}")
            continue
        actual_sha = hashlib.sha256(raw).hexdigest().lower()
        if actual_sha != expected_sha:
            errors.append(f"SHA-256 mismatch for {rel}: expected {expected_sha}, got {actual_sha}")
            continue
        verified.append(rel)

    return BundleVerifyResult(
        valid=(len(errors) == 0 and len(verified) > 0),
        bundle_dir=bundle_dir,
        verified_files=tuple(verified),
        errors=tuple(errors),
    )


def export_offline_bundle(
    source_dir: Path,
    archive_path: Path,
    *,
    entries: dict[str, dict[str, str]],
) -> Path:
    """Create a verified `.tar.gz` offline bootloader bundle with manifest and notices."""
    source_dir = Path(source_dir)
    archive_path = Path(archive_path)
    archive_path.parent.mkdir(parents=True, exist_ok=True)

    manifest_files: dict[str, dict[str, object]] = {}
    for rel, meta in entries.items():
        fp = source_dir / rel
        if not fp.is_file():
            raise FileNotFoundError(f"Cannot export missing file: {fp}")
        manifest_files[rel] = {
            "sha256": _sha256_file(fp),
            "size": fp.stat().st_size,
            "license": meta.get("license", ""),
            "component": meta.get("component", ""),
            "version": meta.get("version", ""),
            "source_url": meta.get("source_url", ""),
        }

    manifest_bytes = json.dumps(
        {
            "schema": "smartboot-offline-bundle-v1",
            "files": manifest_files,
        },
        indent=2,
    ).encode("utf-8")

    with tarfile.open(archive_path, "w:gz") as tf:
        import io

        info = tarfile.TarInfo(name=BUNDLE_MANIFEST_NAME)
        info.size = len(manifest_bytes)
        tf.addfile(info, io.BytesIO(manifest_bytes))

        for rel in manifest_files:
            tf.add(source_dir / rel, arcname=rel)

        notices = source_dir / _NOTICES_NAME
        if notices.is_file():
            tf.add(notices, arcname=_NOTICES_NAME)

    return archive_path


def _safe_extract_tar(archive_path: Path, dest_dir: Path) -> None:
    dest_resolved = dest_dir.resolve()
    with tarfile.open(archive_path, "r:*") as tf:
        for member in tf.getmembers():
            if member.issym() or member.islnk():
                raise ValueError(f"Refusing symlink/hardlink in offline bundle: {member.name}")
            target = (dest_dir / member.name).resolve()
            try:
                target.relative_to(dest_resolved)
            except ValueError as exc:
                raise ValueError(f"Archive path escapes destination: {member.name}") from exc
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
            elif member.isfile():
                target.parent.mkdir(parents=True, exist_ok=True)
                extracted = tf.extractfile(member)
                if extracted is None:
                    continue
                with extracted, target.open("wb") as out:
                    shutil.copyfileobj(extracted, out)


def import_offline_bundle(source: Path, dest_bundle_dir: Path) -> BundleVerifyResult:
    """Safely verify and install an offline bootloader bundle (`.tar.gz` or directory) into `dest_bundle_dir`."""
    import tempfile

    source = Path(source)
    dest_bundle_dir = Path(dest_bundle_dir)
    if not source.exists():
        raise FileNotFoundError(f"Offline bundle not found: {source}")

    with tempfile.TemporaryDirectory(prefix="smartboot_bundle_stage_") as tmp:
        stage = Path(tmp) / "bundle"
        if source.is_dir():
            shutil.copytree(source, stage)
        else:
            stage.mkdir(parents=True, exist_ok=True)
            _safe_extract_tar(source, stage)

        result = verify_offline_bundle(stage)
        if not result.valid:
            raise ValueError("Offline bundle verification failed: " + "; ".join(result.errors))

        if dest_bundle_dir.exists():
            shutil.rmtree(dest_bundle_dir)
        dest_bundle_dir.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(stage, dest_bundle_dir)

    return verify_offline_bundle(dest_bundle_dir)


def find_bundle_file(app_root: Path, filename: str) -> Optional[Path]:
    """Return path to a verified offline bundle file if present."""
    bdir = offline_bundle_dir(app_root)
    if not bdir.is_dir():
        return None
    res = verify_offline_bundle(bdir)
    if not res.valid:
        return None
    for rel in res.verified_files:
        cand = bdir / rel
        if cand.name.lower() == filename.lower() and cand.is_file():
            return cand
    return None
