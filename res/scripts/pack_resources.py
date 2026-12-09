"""Pack all assets under res/ into a compressed SmartBoot resource bundle (res/smartboot.res)
and generate a SHA-256 integrity manifest (res/manifest.json).
"""

from __future__ import annotations

import hashlib
import io
import json
import zipfile
from pathlib import Path


def pack_resources(res_dir: Path | None = None) -> tuple[Path, Path]:
    root = Path(__file__).resolve().parent.parent.parent
    rdir = res_dir or (root / "res")
    bundle_path = rdir / "smartboot.res"
    manifest_path = rdir / "manifest.json"

    entries: dict[str, dict[str, object]] = {}
    mem = io.BytesIO()

    with zipfile.ZipFile(mem, mode="w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for file_path in sorted(rdir.rglob("*")):
            if not file_path.is_file():
                continue
            rel = file_path.relative_to(rdir).as_posix()
            if (
                rel in {"smartboot.res", "manifest.json"}
                or rel.startswith("loc/")
                or rel == "loc"
                or rel.endswith(".pyc")
                or "__pycache__" in rel
            ):
                continue
            raw = file_path.read_bytes()
            sha256 = hashlib.sha256(raw).hexdigest()
            entries[rel] = {"size": len(raw), "sha256": sha256}
            zf.writestr(rel, raw)

    bundle_path.write_bytes(mem.getvalue())
    manifest_path.write_text(
        json.dumps({"format": "smartboot-res-v1", "count": len(entries), "assets": entries}, indent=2),
        encoding="utf-8",
    )
    return bundle_path, manifest_path


if __name__ == "__main__":
    bundle, manifest = pack_resources()
    print(f"Packed {bundle} ({bundle.stat().st_size} bytes) and {manifest}")
