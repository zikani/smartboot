"""
SmartBoot — Entry Point.
"""

from __future__ import annotations

import argparse
import os
import sys

_ROOT = os.path.abspath(os.path.dirname(__file__))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from core.version import __app_name__, __version__


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="smartboot",
        description="SmartBoot — Rufus-inspired bootable USB media creator",
    )
    parser.add_argument("--version", action="store_true", help="Print version and exit")
    args, qt_args = parser.parse_known_args(argv)

    if args.version:
        print(f"{__app_name__} {__version__}")
        return 0

    from PyQt5.QtCore import Qt
    from PyQt5.QtWidgets import QApplication
    from gui.main_window import MainWindow

    try:
        QApplication.setAttribute(Qt.AA_EnableHighDpiScaling, True)
        QApplication.setAttribute(Qt.AA_UseHighDpiPixmaps, True)
    except AttributeError:
        pass

    app = QApplication([sys.argv[0], *qt_args])
    app.setApplicationName(__app_name__)
    app.setApplicationVersion(__version__)
    app.setOrganizationName(__app_name__)

    window = MainWindow()
    window.show()
    return app.exec_()


if __name__ == "__main__":
    sys.exit(main())
