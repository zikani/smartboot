"""Streaming HTTP/HTTPS OS image downloader for SmartBoot."""

from __future__ import annotations

import os
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional


@dataclass(frozen=True)
class CatalogImage:
    """An official upstream OS/utility image entry for direct download."""

    name: str
    version: str
    arch: str
    url: str
    filename: str

    def display_label(self) -> str:
        return f"{self.name} {self.version} ({self.arch})"


OFFICIAL_ISO_CATALOG: tuple[CatalogImage, ...] = (
    CatalogImage(
        name="Ubuntu Desktop LTS",
        version="24.04.2",
        arch="x86_64",
        url="https://releases.ubuntu.com/24.04.2/ubuntu-24.04.2-desktop-amd64.iso",
        filename="ubuntu-24.04.2-desktop-amd64.iso",
    ),
    CatalogImage(
        name="Debian Live Standard",
        version="12.10.0",
        arch="amd64",
        url="https://cdimage.debian.org/debian-cd/current-live/amd64/iso-hybrid/debian-live-12.10.0-amd64-standard.iso",
        filename="debian-live-12.10.0-amd64-standard.iso",
    ),
    CatalogImage(
        name="FreeDOS LiveCD",
        version="1.3",
        arch="x86",
        url="https://www.ibiblio.org/pub/micro/pc-stuff/freedos/files/distributions/1.3/official/FD13-LiveCD.zip",
        filename="FD13-LiveCD.zip",
    ),
    CatalogImage(
        name="Fedora Workstation Live",
        version="41",
        arch="x86_64",
        url="https://download.fedoraproject.org/pub/fedora/linux/releases/41/Workstation/x86_64/iso/Fedora-Workstation-Live-x86_64-41-1.4.iso",
        filename="Fedora-Workstation-Live-x86_64-41-1.4.iso",
    ),
)


def download_image_file(
    url: str,
    dest_path: Path,
    progress_cb: Optional[Callable[[int, int], None]] = None,
    cancel_check: Optional[Callable[[], bool]] = None,
    timeout: int = 30,
) -> Path:
    """Download an ISO/disk image via HTTP/HTTPS in 64 KiB chunks cleanly with cancellation."""
    parsed = urllib.parse.urlparse(url.strip())
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"Unsupported or invalid download URL: {url}")

    dest_path = Path(dest_path)
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dest_path.with_name(f".{dest_path.name}.part")

    req = urllib.request.Request(
        url.strip(),
        headers={"User-Agent": "SmartBoot/2.0"},
    )
    downloaded = 0
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            content_len = resp.headers.get("Content-Length")
            total = int(content_len) if (content_len and content_len.isdigit()) else 0
            with tmp_path.open("wb") as out:
                while True:
                    if cancel_check and cancel_check():
                        raise InterruptedError("Download cancelled.")
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    out.write(chunk)
                    downloaded += len(chunk)
                    if progress_cb:
                        progress_cb(downloaded, total)
        os.replace(tmp_path, dest_path)
        return dest_path
    except Exception:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise
