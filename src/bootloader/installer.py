"""Choose bootloader resources from the image and the partition scheme.

The resource folders under ``res/`` group bootloader assets by type
(``mbr``, ``uefi``, ``syslinux``, ``grub``, ``grub2``, ``freedos``, …).
Raw image writes rely on the bootloader embedded in the image itself;
these folders are used by the file-based install strategies.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from imaging.iso import ImageInfo
from usb.devices import UsbDevice


@dataclass(frozen=True)
class BootloaderPlan:
    scheme: str
    resources: tuple[Path, ...]
    summary: str


class BootloaderInstaller:
    def __init__(self, app_root: Path) -> None:
        self.res = app_root / "res"

    def plan(self, info: ImageInfo, scheme: str) -> BootloaderPlan:
        chosen = _choose_scheme(info, scheme)
        names: list[str] = []
        if chosen in {"mbr", "hybrid"}:
            names.append("mbr")
        if chosen in {"gpt", "hybrid"}:
            names.append("uefi")
        if info.kind.value == "iso9660" and not info.looks_like_windows:
            names.append("syslinux")
        resources = tuple(self.res / name for name in names)
        label = ", ".join(names) if names else "none"
        return BootloaderPlan(
            scheme=chosen,
            resources=resources,
            summary=f"Automatic bootloader: {chosen}. Resource folders: {label}.",
        )

    def apply(self, plan: BootloaderPlan, device: UsbDevice, log) -> None:
        log(plan.summary)
        for resource in plan.resources:
            if resource.is_dir():
                log(f"Bootloader source ready: {resource.name}")
            else:
                log(f"Bootloader source missing: {resource}")
        log(f"Bootloader for {device.device_id} comes from the written image; "
            "no extra bootloader files were installed.")


def _choose_scheme(info: ImageInfo, scheme: str) -> str:
    if scheme == "mbr":
        return "mbr"
    if scheme == "gpt":
        return "gpt"
    if info.has_efi and (info.has_eltorito or info.kind.value == "iso9660"):
        return "hybrid"
    if info.has_efi:
        return "gpt"
    return "mbr"
