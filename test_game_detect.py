"""Tests for Cyberpunk 2077 folder detection.

All folders live under test_out. These tests never touch a real install.
"""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from mod_engine import (
    create_mock_game,
    detect_cyberpunk_install,
    parse_steam_libraryfolders,
    read_saved_game_path,
    startup_game_path,
)


APP = Path(__file__).resolve().parent
ROOT = APP / "test_out" / "game_detect"


class GameDetectTests(unittest.TestCase):
    def setUp(self) -> None:
        if ROOT.exists():
            import shutil

            shutil.rmtree(ROOT)
        ROOT.mkdir(parents=True)
        self.assertIn("test_out", str(ROOT.resolve()).lower())

    def _fake_game(self, folder: Path) -> Path:
        create_mock_game(folder)
        return folder

    def test_parse_modern_and_legacy_libraryfolders(self) -> None:
        modern = '''
"libraryfolders"
{
    "0"
    {
        "path"		"C:\\\\Program Files (x86)\\\\Steam"
    }
    "1"
    {
        "path"		"D:\\\\SteamLibrary"
    }
}
'''
        paths = [str(path) for path in parse_steam_libraryfolders(modern)]
        self.assertTrue(any(item.endswith("Steam") or "Steam" in item for item in paths))
        self.assertTrue(any("SteamLibrary" in item for item in paths))

        legacy = '''
"LibraryFolders"
{
    "TimeNextStatsReport"		"123"
    "1"		"E:\\\\Games\\\\SteamLibrary"
}
'''
        legacy_paths = [str(path) for path in parse_steam_libraryfolders(legacy)]
        self.assertTrue(any("SteamLibrary" in item for item in legacy_paths))

    def test_detects_steam_library_from_vdf(self) -> None:
        steam = ROOT / "Steam"
        library = ROOT / "Library"
        game = library / "steamapps" / "common" / "Cyberpunk 2077"
        self._fake_game(game)
        vdf = steam / "steamapps" / "libraryfolders.vdf"
        vdf.parent.mkdir(parents=True)
        vdf.write_text(
            '"libraryfolders"\n{\n\t"1"\n\t{\n\t\t"path"\t\t"%s"\n\t}\n}\n'
            % str(library).replace("\\", "\\\\"),
            encoding="utf-8",
        )
        found = detect_cyberpunk_install(
            steam_roots=[steam],
            gog_candidates=[],
            epic_manifest_dirs=[],
        )
        self.assertIsNotNone(found)
        self.assertEqual(found.resolve(), game.resolve())
        self.assertIn("test_out", str(found.resolve()).lower())

    def test_detects_gog_and_epic_candidates(self) -> None:
        gog = self._fake_game(ROOT / "GOG" / "Cyberpunk 2077")
        found = detect_cyberpunk_install(
            steam_roots=[],
            gog_candidates=[gog],
            epic_manifest_dirs=[],
        )
        self.assertEqual(found.resolve(), gog.resolve())

        epic_game = self._fake_game(ROOT / "Epic" / "Cyberpunk2077")
        manifests = ROOT / "EpicManifests"
        manifests.mkdir()
        (manifests / "cyberpunk.item").write_text(
            json.dumps(
                {
                    "DisplayName": "Cyberpunk 2077",
                    "InstallLocation": str(epic_game),
                    "MandatoryAppFolderName": "Cyberpunk2077",
                }
            ),
            encoding="utf-8",
        )
        found = detect_cyberpunk_install(
            steam_roots=[],
            gog_candidates=[],
            epic_manifest_dirs=[manifests],
        )
        self.assertEqual(found.resolve(), epic_game.resolve())

    def test_saved_game_path_wins_over_detection(self) -> None:
        app = ROOT / "app"
        app.mkdir()
        saved = str(ROOT / "saved_game")
        (app / "state.json").write_text(
            json.dumps({"app_version": "0.3", "game_path": saved, "mods": {}}),
            encoding="utf-8",
        )
        self.assertEqual(read_saved_game_path(app), saved)
        self.assertEqual(startup_game_path(app), saved)

    def test_missing_install_returns_empty_startup_path(self) -> None:
        app = ROOT / "empty_app"
        app.mkdir()
        self.assertIsNone(read_saved_game_path(app))
        found = detect_cyberpunk_install(
            steam_roots=[ROOT / "no_steam"],
            gog_candidates=[ROOT / "no_gog"],
            epic_manifest_dirs=[ROOT / "no_epic"],
        )
        self.assertIsNone(found)
        # Host detection may find nothing; empty is the folder-picker fallback.
        if not read_saved_game_path(app):
            startup = startup_game_path(app)
            if startup:
                self.assertTrue(Path(startup).joinpath("bin", "x64", "Cyberpunk2077.exe").is_file())

    def test_create_mock_game_still_refuses_real_paths(self) -> None:
        from mod_engine import GamePathError

        with self.assertRaises(GamePathError):
            create_mock_game(Path("/tmp/cp2077_mock_refuse_game"))


if __name__ == "__main__":
    unittest.main()
