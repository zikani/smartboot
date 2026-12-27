"""Hardened streaming HTTPS/HTTP OS image downloader with SHA-256 verification."""

from __future__ import annotations

import hashlib
import os
import re
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")


@dataclass(frozen=True)
class CatalogImage:
    """An official upstream OS/utility image entry for direct download."""

    name: str
    version: str
    arch: str
    url: str
    filename: str
    expected_sha256: str = ""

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


class _StrictSchemeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Reject insecure HTTPS -> HTTP downgrade redirects unless allow_http is enabled."""

    def __init__(self, allow_http: bool) -> None:
        super().__init__()
        self._allow_http = allow_http

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        scheme = urllib.parse.urlparse(newurl).scheme.lower()
        if scheme == "https":
            return super().redirect_request(req, fp, code, msg, headers, newurl)
        if scheme == "http" and self._allow_http:
            return super().redirect_request(req, fp, code, msg, headers, newurl)
        raise ValueError(f"Refused insecure redirect to non-HTTPS URL: {newurl}")


def normalize_sha256(value: str) -> str:
    """Validate and normalize an optional SHA-256 hex digest string."""
    cleaned = (value or "").strip().lower()
    if cleaned.startswith("sha256:"):
        cleaned = cleaned[7:].strip()
    if not cleaned:
        return ""
    if not _SHA256_RE.match(cleaned):
        raise ValueError("Expected SHA-256 must be a 64-character hexadecimal digest.")
    return cleaned


def download_image_file(
    url: str,
    dest_path: Path,
    progress_cb: Optional[Callable[[int, int], None]] = None,
    cancel_check: Optional[Callable[[], bool]] = None,
    timeout: int = 30,
    *,
    allow_http: bool = False,
    expected_sha256: str = "",
    sha256_out: Optional[dict[str, str]] = None,
) -> Path:
    """Download an ISO/disk image in 64 KiB chunks with HTTPS-by-default and SHA-256 verification."""
    clean_url = url.strip()
    parsed = urllib.parse.urlparse(clean_url)
    scheme = parsed.scheme.lower()
    if not parsed.netloc or scheme not in ("http", "https"):
        raise ValueError(f"Unsupported or invalid download URL: {url}")
    if scheme == "http" and not allow_http:
        raise ValueError(
            "Plain HTTP downloads are disabled by default for security. "
            "Use HTTPS or explicitly opt in to allow insecure HTTP."
        )

    expected = normalize_sha256(expected_sha256)

    dest_path = Path(dest_path)
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dest_path.with_name(f".{dest_path.name}.part")

    opener = urllib.request.build_opener(_StrictSchemeRedirectHandler(allow_http=allow_http))
    req = urllib.request.Request(
        clean_url,
        headers={"User-Agent": "SmartBoot/2.0"},
    )
    downloaded = 0
    hasher = hashlib.sha256()
    try:
        with opener.open(req, timeout=timeout) as resp:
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
                    hasher.update(chunk)
                    downloaded += len(chunk)
                    if progress_cb:
                        progress_cb(downloaded, total)

        actual = hasher.hexdigest().lower()
        if expected and actual != expected:
            raise ValueError(
                f"Download SHA-256 verification failed: expected {expected}, got {actual}."
            )
        if sha256_out is not None:
            sha256_out["sha256"] = actual
            sha256_out["verified"] = "true" if expected else "false"

        os.replace(tmp_path, dest_path)
        return dest_path
    except Exception:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise
