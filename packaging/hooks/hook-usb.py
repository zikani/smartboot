"""Local PyInstaller hook overriding pyinstaller-hooks-contrib's hook-usb.py.

SmartBoot uses its own ``src/usb`` package rather than ``pyusb``, so the
upstream ``hook-usb.py`` (which executes ``import usb.core``) must not run.
"""

hiddenimports = ["usb.devices"]
