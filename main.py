"""Launch SmartBoot."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
sys.path.insert(0, str(ROOT / "src"))

from gui.main_window import run


def _preset_from_argv() -> dict:
    """Parse the arguments used by the self-elevation relaunch."""
    preset: dict[str, object] = {}
    args = sys.argv[1:]
    index = 0
    while index < len(args):
        arg = args[index]
        if arg == "--autostart":
            preset["autostart"] = True
        elif arg in {"--image", "--device", "--scheme"} and index + 1 < len(args):
            preset[arg[2:]] = args[index + 1]
            index += 1
        index += 1
    return preset


def _run_smoke_test() -> int:
    """Non-interactive frozen-bundle sanity check verifying local usb/imaging/resources imports."""
    import usb.devices as usb_devices
    from bootloader.installer import BootloaderInstaller
    from imaging.safety import get_system_disk_identities
    from resources import load_bytes_resource

    assert hasattr(usb_devices, "list_usb_devices"), "Missing local usb.devices.list_usb_devices"
    assert not hasattr(usb_devices, "core"), "Unexpected third-party pyusb namespace pollution"
    _ = usb_devices.list_usb_devices(include_usb_hdd=False)
    mbr = load_bytes_resource("mbr", "mbr.bin", app_root=ROOT)
    assert len(mbr) == 440, f"Unexpected bundled mbr.bin size: {len(mbr)}"
    _ = BootloaderInstaller(ROOT).has_verified_uefi_ntfs()
    _ = get_system_disk_identities()
    print(f"SmartBoot smoke test OK ({usb_devices.__file__})")
    return 0


def main() -> int:
    if "--help" in sys.argv[1:] or "-h" in sys.argv[1:]:
        print("Usage: SmartBoot [--image PATH] [--device ID] [--scheme mbr|gpt|auto] [--autostart] [--smoke-test]")
        return 0
    if "--smoke-test" in sys.argv[1:]:
        return _run_smoke_test()
    return run(ROOT, _preset_from_argv())


if __name__ == "__main__":
    raise SystemExit(main())
