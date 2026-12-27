"""Fido-style official Microsoft Windows 10/11 retail ISO resolver (HTTPS-only).

Mirrors Rufus's Fido PowerShell workflow using Microsoft's public Software Download
Connector API directly from Python with strict HTTPS redirect validation.
"""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass
from typing import Callable, Optional

from imaging.downloader import _StrictSchemeRedirectHandler

_USER_AGENT = "SmartBoot/2.0 (Fido-compatible Windows ISO Resolver)"
_ORG_ID = "y6jn8c31"
_PROFILE_ID = "606624d44113"
_CONNECTOR_BASE = "https://www.microsoft.com/software-download-connector/api"
_FINGERPRINT_URL = "https://vlscppe.microsoft.com/fp/tags"

_GUID_RE = re.compile(r"^[0-9a-fA-F-]{36}$")


@dataclass(frozen=True)
class WindowsRelease:
    os_name: str
    release: str
    edition_name: str
    product_edition_id: int
    arch: str = "x64"
    page_url: str = ""

    def label(self) -> str:
        return f"{self.os_name} {self.release} — {self.edition_name} ({self.arch})"


@dataclass(frozen=True)
class WindowsSkuOption:
    sku_id: str
    language: str
    localized_language: str


@dataclass(frozen=True)
class WindowsIsoLink:
    release: WindowsRelease
    language: str
    url: str
    expires_note: str = "Microsoft retail links expire after ~24 hours."


WINDOWS_RELEASE_CATALOG: tuple[WindowsRelease, ...] = (
    WindowsRelease(
        os_name="Windows 11",
        release="24H2 (x64)",
        edition_name="Multi-edition ISO",
        product_edition_id=3113,
        arch="x64",
        page_url="https://www.microsoft.com/en-us/software-download/windows11",
    ),
    WindowsRelease(
        os_name="Windows 11",
        release="24H2 (ARM64)",
        edition_name="Multi-edition ISO",
        product_edition_id=3132,
        arch="arm64",
        page_url="https://www.microsoft.com/en-us/software-download/windows11arm64",
    ),
    WindowsRelease(
        os_name="Windows 10",
        release="22H2 (x64/x86)",
        edition_name="Multi-edition ISO",
        product_edition_id=2618,
        arch="x64",
        page_url="https://www.microsoft.com/en-us/software-download/windows10ISO",
    ),
)


class WindowsIsoError(RuntimeError):
    """Raised when Microsoft's download connector refuses or fails a lookup."""


def _make_https_opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(_StrictSchemeRedirectHandler(allow_http=False))


def _default_http_get(url: str, *, referer: str = "", timeout: int = 20) -> str:
    opener = _make_https_opener()
    headers = {
        "User-Agent": _USER_AGENT,
        "Accept": "application/json,text/html;q=0.9,*/*;q=0.8",
    }
    if referer:
        headers["Referer"] = referer
    req = urllib.request.Request(url, headers=headers)
    try:
        with opener.open(req, timeout=timeout) as resp:
            return resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        raise WindowsIsoError(f"Microsoft endpoint returned HTTP {exc.code}: {exc.reason}") from exc
    except urllib.error.URLError as exc:
        raise WindowsIsoError(f"Network error contacting Microsoft: {exc.reason}") from exc


def register_session_id(
    session_id: Optional[str] = None,
    *,
    http_get: Callable[..., str] = _default_http_get,
) -> str:
    """Create and register a Fido-style session UUID with Microsoft's fingerprint endpoint."""
    sid = (session_id or str(uuid.uuid4())).lower()
    if not _GUID_RE.match(sid):
        raise ValueError(f"Invalid session UUID: {sid}")
    qs = urllib.parse.urlencode({"org_id": _ORG_ID, "session_id": sid})
    # Best-effort fingerprint ping; API calls will surface real errors if blocked.
    try:
        http_get(f"{_FINGERPRINT_URL}?{qs}", referer="https://www.microsoft.com/", timeout=10)
    except WindowsIsoError:
        pass
    return sid


def parse_sku_response(raw_json: str) -> list[WindowsSkuOption]:
    """Parse Microsoft getskuinformationbyproductedition JSON response into language options."""
    try:
        data = json.loads(raw_json)
    except json.JSONDecodeError as exc:
        raise WindowsIsoError("Received non-JSON response from Microsoft SKU endpoint.") from exc

    errors = data.get("Errors") or []
    if errors:
        msg = "; ".join(str(e.get("Value") or e) for e in errors if isinstance(e, dict)) or str(errors)
        raise WindowsIsoError(f"Microsoft rejected SKU request: {msg}")

    skus_raw = data.get("Skus") or []
    options: list[WindowsSkuOption] = []
    for item in skus_raw:
        if not isinstance(item, dict):
            continue
        sku_id = str(item.get("Id") or "").strip()
        lang = str(item.get("Language") or "").strip()
        loc_lang = str(item.get("LocalizedLanguage") or lang).strip()
        if sku_id and lang:
            options.append(WindowsSkuOption(sku_id=sku_id, language=lang, localized_language=loc_lang))
    if not options:
        raise WindowsIsoError("No downloadable Windows language SKUs were returned by Microsoft.")
    return options


def parse_download_link_response(raw_json: str, arch: str = "x64") -> str:
    """Parse Microsoft GetProductDownloadLinksBySku JSON response and return an HTTPS ISO URL."""
    try:
        data = json.loads(raw_json)
    except json.JSONDecodeError as exc:
        raise WindowsIsoError("Received non-JSON response from Microsoft download-link endpoint.") from exc

    errors = data.get("Errors") or []
    if errors:
        msg = "; ".join(str(e.get("Value") or e) for e in errors if isinstance(e, dict)) or str(errors)
        raise WindowsIsoError(
            f"Microsoft rejected download link request (possible rate-limit or Sentinel block): {msg}"
        )

    options = data.get("ProductDownloadOptions") or []
    target_arch = (arch or "x64").lower()
    chosen_url = ""
    for opt in options:
        if not isinstance(opt, dict):
            continue
        uri = str(opt.get("Uri") or "").strip()
        if not uri.lower().startswith("https://"):
            continue
        dl_type = str(opt.get("DownloadType") or opt.get("Name") or "").lower()
        if target_arch == "arm64" and "arm" in dl_type:
            chosen_url = uri
            break
        if target_arch == "x64" and ("64" in dl_type or "x64" in dl_type):
            chosen_url = uri
            break
        if not chosen_url:
            chosen_url = uri

    if not chosen_url:
        raise WindowsIsoError("No valid HTTPS ISO download link was returned by Microsoft.")
    return chosen_url


def fetch_windows_skus(
    release: WindowsRelease,
    *,
    session_id: Optional[str] = None,
    locale: str = "en-US",
    http_get: Callable[..., str] = _default_http_get,
) -> tuple[str, list[WindowsSkuOption]]:
    """Fetch available languages/SKUs for a Windows retail release."""
    sid = register_session_id(session_id, http_get=http_get)
    qs = urllib.parse.urlencode(
        {
            "profile": _PROFILE_ID,
            "productEditionId": str(release.product_edition_id),
            "SKU": "undefined",
            "friendlyFileName": "undefined",
            "Locale": locale,
            "sessionID": sid,
        }
    )
    url = f"{_CONNECTOR_BASE}/getskuinformationbyproductedition?{qs}"
    raw = http_get(url, referer=release.page_url or "https://www.microsoft.com/")
    return sid, parse_sku_response(raw)


def resolve_windows_download_link(
    release: WindowsRelease,
    sku: WindowsSkuOption,
    session_id: str,
    *,
    locale: str = "en-US",
    http_get: Callable[..., str] = _default_http_get,
) -> WindowsIsoLink:
    """Resolve a 24-hour signed HTTPS ISO download link from Microsoft for the chosen SKU."""
    qs = urllib.parse.urlencode(
        {
            "profile": _PROFILE_ID,
            "productEditionId": "undefined",
            "SKU": sku.sku_id,
            "friendlyFileName": "undefined",
            "Locale": locale,
            "sessionID": session_id,
        }
    )
    url = f"{_CONNECTOR_BASE}/GetProductDownloadLinksBySku?{qs}"
    raw = http_get(url, referer=release.page_url or "https://www.microsoft.com/")
    iso_url = parse_download_link_response(raw, arch=release.arch)
    return WindowsIsoLink(release=release, language=sku.localized_language or sku.language, url=iso_url)
