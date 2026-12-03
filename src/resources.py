"""Helpers for discovering and reading bundled assets from the ``res/`` directory."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Dict, Optional


DEFAULT_ROOT = Path(__file__).resolve().parent.parent


def get_res_dir(app_root: Optional[Path] = None) -> Path:
    return (app_root or DEFAULT_ROOT) / "res"


def get_resource_path(category: str, filename: str, app_root: Optional[Path] = None) -> Path:
    return get_res_dir(app_root) / category / filename


def load_text_resource(
    category: str,
    filename: str,
    fallback: str = "",
    app_root: Optional[Path] = None,
) -> str:
    p = get_resource_path(category, filename, app_root)
    if p.is_file():
        try:
            return p.read_text(encoding="utf-8")
        except OSError:
            pass
    return fallback


def load_bytes_resource(
    category: str,
    filename: str,
    fallback: bytes = b"",
    app_root: Optional[Path] = None,
) -> bytes:
    p = get_resource_path(category, filename, app_root)
    if p.is_file():
        try:
            return p.read_bytes()
        except OSError:
            pass
    return fallback


def list_locales(app_root: Optional[Path] = None) -> Dict[str, Path]:
    """Return mapping of locale display name -> JSON translation file under res/loc/."""
    loc_dir = get_res_dir(app_root) / "loc"
    locales: Dict[str, Path] = {}
    if not loc_dir.is_dir():
        return locales
    for path in sorted(loc_dir.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            name = str(data.get("name") or path.stem)
            locales[name] = path
        except (OSError, json.JSONDecodeError):
            continue
    return locales


def load_locale(name_or_code: str, app_root: Optional[Path] = None) -> Dict[str, str]:
    """Load translation key/value dictionary from res/loc/ matching display name or filename."""
    loc_dir = get_res_dir(app_root) / "loc"
    if not loc_dir.is_dir():
        return {}
    direct = loc_dir / f"{name_or_code}.json"
    if direct.is_file():
        try:
            return {k: str(v) for k, v in json.loads(direct.read_text(encoding="utf-8")).items()}
        except (OSError, json.JSONDecodeError):
            return {}
    for _, path in list_locales(app_root).items():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if data.get("name") == name_or_code or path.stem == name_or_code:
                return {k: str(v) for k, v in data.items()}
        except (OSError, json.JSONDecodeError):
            continue
    return {}
