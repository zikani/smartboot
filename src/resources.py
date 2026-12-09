"""Resource discovery, SHA-256 manifest verification, and dual loose/packed loading from ``res/``."""

from __future__ import annotations

import hashlib
import json
import sys
import zipfile
from pathlib import Path
from typing import Dict, Optional


DEFAULT_ROOT = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent.parent))


def get_res_dir(app_root: Optional[Path] = None) -> Path:
    return (app_root or DEFAULT_ROOT) / "res"


def get_resource_path(category: str, filename: str, app_root: Optional[Path] = None) -> Path:
    return get_res_dir(app_root) / category / filename


def _load_manifest(app_root: Optional[Path] = None) -> Dict[str, dict]:
    manifest = get_res_dir(app_root) / "manifest.json"
    if not manifest.is_file():
        return {}
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
        assets = data.get("assets")
        return assets if isinstance(assets, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def verify_resource_digest(rel_path: str, payload: bytes, app_root: Optional[Path] = None) -> bool:
    """Verify payload against res/manifest.json if the asset is listed there."""
    assets = _load_manifest(app_root)
    entry = assets.get(rel_path)
    if not entry:
        return True
    expected = str(entry.get("sha256") or "")
    if not expected:
        return True
    return hashlib.sha256(payload).hexdigest() == expected


def load_bytes_resource(
    category: str,
    filename: str,
    fallback: bytes = b"",
    app_root: Optional[Path] = None,
) -> bytes:
    """Load binary resource from loose ``res/`` file or packed ``res/smartboot.res`` archive."""
    rel = f"{category}/{filename}" if category else filename
    loose = get_resource_path(category, filename, app_root)
    if loose.is_file():
        try:
            data = loose.read_bytes()
            if verify_resource_digest(rel, data, app_root):
                return data
        except OSError:
            pass

    bundle = get_res_dir(app_root) / "smartboot.res"
    if bundle.is_file():
        try:
            with zipfile.ZipFile(bundle, "r") as zf:
                if rel in zf.namelist():
                    data = zf.read(rel)
                    if verify_resource_digest(rel, data, app_root):
                        return data
        except (OSError, zipfile.BadZipFile):
            pass

    return fallback


def load_text_resource(
    category: str,
    filename: str,
    fallback: str = "",
    app_root: Optional[Path] = None,
) -> str:
    raw = load_bytes_resource(category, filename, b"", app_root)
    if raw:
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            pass
    return fallback

