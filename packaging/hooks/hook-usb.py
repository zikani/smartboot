"""Local PyInstaller hook overriding pyinstaller-hooks-contrib's hook-usb.py.

SmartBoot uses its own ``src/usb`` package rather than ``pyusb``, so the
upstream ``hook-usb.py`` (which executes ``import usb.core``) must not run
and external ``pyusb`` submodules are explicitly excluded.
"""

hiddenimports = ["usb.devices"]
excludedimports = [
    "usb.core",
    "usb.backend",
    "usb.backend.libusb0",
    "usb.backend.libusb1",
    "usb.backend.openusb",
    "usb.util",
    "usb._objfinalizer",
]
binaries = []
datas = []
