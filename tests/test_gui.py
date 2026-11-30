"""Headless PyQt6 GUI smoke tests for MainWindow and dialogs."""

import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtWidgets import QApplication
from gui.main_window import MainWindow


class TestGUI(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._app = QApplication.instance() or QApplication([])

    def test_main_window_constructs(self) -> None:
        win = MainWindow()
        self.assertIn("SmartBoot", win.windowTitle())
        self.assertFalse(win.start_btn.isEnabled())
        win.close()


if __name__ == "__main__":
    unittest.main()
