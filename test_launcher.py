"""Checks for the Windows launcher script. Does not start the GUI."""

from __future__ import annotations

import unittest
from pathlib import Path


APP = Path(__file__).resolve().parent
BAT = APP / "Cyberpunk Mod Toggle.bat"


class LauncherTests(unittest.TestCase):
    def test_bat_accepts_python_310_plus(self) -> None:
        text = BAT.read_text(encoding="utf-8")
        self.assertNotIn("pyw -3.10", text)
        self.assertNotIn("-3.10", text)
        self.assertIn("pyw -3", text)
        self.assertIn("pythonw", text)
        self.assertIn("sys.version_info >= (3, 10)", text)
        self.assertIn("Python 3.10 or newer", text)
        self.assertIn("cp_mod_toggle.pyw", text)


if __name__ == "__main__":
    unittest.main()
