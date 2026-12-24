"""Tests for the Launch CP2077 button helpers.

Mocks only. These tests never start Cyberpunk 2077 and never open a
steam:// link. os.startfile and subprocess.Popen are replaced with fakes.
The fake game lives under test_out\\.
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import shutil
import unittest
from pathlib import Path
from unittest.mock import patch

from mod_engine import APP_VERSION


APP = Path(__file__).resolve().parent
FAKE_ROOT = APP / "test_out" / "launch_button_v02"
STEAM_URI = "steam://rungameid/1091500"


def load_toggle():
    """Load the GUI module from its .pyw path on Windows and Linux."""
    path = APP / "cp_mod_toggle.pyw"
    loader = importlib.machinery.SourceFileLoader(
        "cp_mod_toggle_under_test", str(path)
    )
    spec = importlib.util.spec_from_loader(loader.name, loader)
    if spec is None:
        raise RuntimeError("Could not load cp_mod_toggle.pyw")
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


class LaunchButtonTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.toggle = load_toggle()
        cls.game = FAKE_ROOT / "game"
        exe = cls.game / "bin" / "x64" / "Cyberpunk2077.exe"
        exe.parent.mkdir(parents=True, exist_ok=True)
        exe.write_bytes(b"fake-exe-not-a-real-game")
        cls.missing = FAKE_ROOT / "missing_game"
        cls.missing.mkdir(parents=True, exist_ok=True)
        resolved = cls.game.resolve()
        test_root = str((APP / "test_out").resolve()).lower()
        if not str(resolved).lower().startswith(test_root):
            raise RuntimeError("fake game escaped test_out")
        game_text = str(resolved).replace("/", "\\").lower()
        if "steamlibrary" in game_text and "cyberpunk 2077" in game_text:
            raise RuntimeError("fake game points at a real Steam library game folder")

    @classmethod
    def tearDownClass(cls) -> None:
        if FAKE_ROOT.is_dir():
            shutil.rmtree(FAKE_ROOT)

    def test_app_version_is_1_0(self) -> None:
        self.assertEqual(APP_VERSION, "1.0")
        self.assertEqual(self.toggle.APP_VERSION, "1.0")

    def test_game_not_found_does_not_launch(self) -> None:
        calls = []

        def startfile(uri):
            calls.append(("startfile", uri))

        def popen(args, cwd=None):
            calls.append(("popen", args, cwd))

        action, message = self._act(
            self.missing, is_running=False, has_pending=False,
            startfile=startfile, popen=popen,
        )
        self.assertEqual(action, "error")
        self.assertEqual(
            message,
            "Game not found here. The folder needs bin\\x64\\Cyberpunk2077.exe.",
        )
        self.assertEqual(calls, [])

    def test_already_running_does_not_launch(self) -> None:
        calls = []

        def startfile(uri):
            calls.append(uri)

        def popen(args, cwd=None):
            calls.append((args, cwd))

        action, message = self._act(
            self.game, is_running=True, has_pending=True,
            startfile=startfile, popen=popen,
        )
        self.assertEqual(action, "running")
        self.assertEqual(message, "Cyberpunk 2077 is already running.")
        self.assertEqual(calls, [])

    def test_unapplied_changes_confirm_and_clean_launches(self) -> None:
        action, message = self.toggle.plan_launch(self.game, False, True)
        self.assertEqual(action, "confirm")
        self.assertEqual(message, "You have unapplied mod changes. Launch anyway?")

        action, message = self.toggle.plan_launch(self.game, False, False)
        self.assertEqual(action, "launch")

        calls = []

        def startfile(uri):
            calls.append(uri)

        outcome, _message = self._act(
            self.game, is_running=False, has_pending=True, confirm=False,
            startfile=startfile, popen=lambda *a, **k: calls.append("popen"),
        )
        self.assertEqual(outcome, "cancel")
        self.assertEqual(calls, [])

    def test_steam_uri_is_passed_to_startfile(self) -> None:
        seen = []

        def startfile(uri):
            seen.append(uri)

        def popen(args, cwd=None):
            raise AssertionError("Popen must not run when Steam succeeds")

        ok, method, message = self.toggle.launch_game(
            self.game, startfile=startfile, popen=popen
        )
        self.assertTrue(ok)
        self.assertEqual(method, "steam")
        self.assertEqual(message, "Launching Cyberpunk 2077...")
        self.assertEqual(seen, [STEAM_URI])

    def test_steam_uri_uses_patched_startfile(self) -> None:
        seen = []

        def fake_startfile(uri):
            seen.append(uri)

        def fake_popen(*args, **kwargs):
            raise AssertionError("patched Popen must not run when Steam succeeds")

        with patch.object(self.toggle.os, "startfile", fake_startfile, create=True):
            with patch.object(self.toggle.subprocess, "Popen", fake_popen):
                ok, method, _message = self.toggle.launch_game(self.game)
        self.assertTrue(ok)
        self.assertEqual(method, "steam")
        self.assertEqual(seen, [STEAM_URI])

    def test_exe_fallback_when_startfile_raises(self) -> None:
        def startfile(uri):
            raise OSError("steam uri failed")

        seen = []

        def popen(args, cwd=None):
            seen.append((list(args), cwd))
            return object()

        ok, method, message = self.toggle.launch_game(
            self.game, startfile=startfile, popen=popen
        )
        exe = self.game / "bin" / "x64" / "Cyberpunk2077.exe"
        self.assertTrue(ok)
        self.assertEqual(method, "exe")
        self.assertEqual(message, "Launching Cyberpunk 2077...")
        self.assertEqual(seen, [([str(exe)], str(exe.parent))])

    def test_exe_fallback_when_startfile_missing(self) -> None:
        seen = []

        def popen(args, cwd=None):
            seen.append((list(args), cwd))
            return object()

        with patch.object(self.toggle.os, "startfile", None, create=True):
            ok, method, _message = self.toggle.launch_game(
                self.game, startfile=None, popen=popen
            )
        exe = self.game / "bin" / "x64" / "Cyberpunk2077.exe"
        self.assertTrue(ok)
        self.assertEqual(method, "exe")
        self.assertEqual(seen, [([str(exe)], str(exe.parent))])

    def test_both_fail(self) -> None:
        def startfile(uri):
            raise OSError("steam uri failed")

        def popen(args, cwd=None):
            raise OSError("exe failed")

        ok, method, message = self.toggle.launch_game(
            self.game, startfile=startfile, popen=popen
        )
        self.assertFalse(ok)
        self.assertEqual(method, "failed")
        self.assertIn("Could not launch Cyberpunk 2077.", message)
        self.assertIn("steam uri failed", message)
        self.assertIn("exe failed", message)

    def test_launch_button_is_in_the_source(self) -> None:
        # Building the window would open the GUI. Check the source instead.
        source = (APP / "cp_mod_toggle.pyw").read_text(encoding="utf-8")
        self.assertIn('text="Launch CP2077"', source)
        self.assertIn("command=self._on_launch_game", source)
        self.assertIn('bg=GREEN', source)
        self.assertIn('fg="white"', source)
        self.assertIn("font=FONT_BOLD", source)

    def test_gui_has_no_hardcoded_personal_game_path(self) -> None:
        source = (APP / "cp_mod_toggle.pyw").read_text(encoding="utf-8")
        self.assertNotIn("X:" + "\\SteamLibrary", source)
        self.assertNotIn("X:" + "/SteamLibrary", source)
        self.assertNotIn("DEFAULT_GAME", source)
        self.assertIn("startup_game_path", source)

    def _act(
        self,
        folder,
        is_running,
        has_pending,
        startfile,
        popen,
        confirm=True,
    ):
        """Follow the same order as the Launch button, with fakes only."""
        action, message = self.toggle.plan_launch(folder, is_running, has_pending)
        if action in {"error", "running"}:
            return action, message
        if action == "confirm" and not confirm:
            return "cancel", self.toggle.CANCEL_LAUNCH_MESSAGE
        ok, method, detail = self.toggle.launch_game(
            folder, startfile=startfile, popen=popen
        )
        if not ok:
            return "failed", detail
        return action, detail if action == "launch" else method


if __name__ == "__main__":
    unittest.main()
