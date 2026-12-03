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


def list_locales(app_root: Optional[Path] = None) -> Dict[str, Path]:
    """Return mapping of locale display name -> JSON path under res/loc/ (loose or packed)."""
    locales: Dict[str, Path] = {}
    loc_dir = get_res_dir(app_root) / "loc"
    if loc_dir.is_dir():
        for path in sorted(loc_dir.glob("*.json")):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                name = str(data.get("name") or path.stem)
                locales[name] = path
            except (OSError, json.JSONDecodeError):
                continue

    bundle = get_res_dir(app_root) / "smartboot.res"
    if bundle.is_file():
        try:
            with zipfile.ZipFile(bundle, "r") as zf:
                for member in sorted(zf.namelist()):
                    if member.startswith("loc/") and member.endswith(".json"):
                        data = json.loads(zf.read(member).decode("utf-8"))
                        name = str(data.get("name") or Path(member).stem)
                        locales.setdefault(name, get_res_dir(app_root) / member)
        except (OSError, zipfile.BadZipFile, json.JSONDecodeError, UnicodeDecodeError):
            pass
    return locales


def load_locale(name_or_code: str, app_root: Optional[Path] = None) -> Dict[str, str]:
    """Load translation key/value dictionary from res/loc/ or smartboot.res."""
    direct = load_text_resource("loc", f"{name_or_code}.json", "", app_root)
    if direct:
        try:
            return {k: str(v) for k, v in json.loads(direct).items()}
        except json.JSONDecodeError:
            return {}

    for name, path in list_locales(app_root).items():
        if name == name_or_code or path.stem == name_or_code:
            raw = load_text_resource("loc", path.name, "", app_root)
            if raw:
                try:
                    return {k: str(v) for k, v in json.loads(raw).items()}
                except json.JSONDecodeError:
                    return {}
    return {}
