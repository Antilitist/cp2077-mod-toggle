"""Automated tests for the mod engine.

Every test builds its own fake game under test_out and its own app
folder. The real mods folder and the real game are not used.
"""

from __future__ import annotations

import hashlib
import io
import json
import shutil
import unittest
import zipfile
from contextlib import redirect_stdout
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import mod_engine
from mod_engine import (
    APP_VERSION,
    ArchiveError,
    ConflictError,
    GamePathError,
    ModEngineError,
    ModManager,
    create_mock_game,
    folder_fingerprint,
    sha256_file,
)
from mock_deploy_all import run_mock_deploy
from stage_downloads import REDSCRIPT_NOTE, run_stage


APP = Path(__file__).resolve().parent
VANILLA_FILES = [
    "bin/x64/Cyberpunk2077.exe",
    "r6/config/inputUserMappings.xml",
    "r6/cache/final.redscripts",
    "engine/config/base/general.ini",
    "archive/pc/content/basegame.archive",
]


def _write_zip(path: Path, files: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as archive:
        for name, data in files.items():
            archive.writestr(str(name).replace("\\", "/"), data)


def _file_hashes(root: Path, rels: list[str]) -> dict[str, str]:
    out = {}
    for rel in rels:
        out[rel] = sha256_file(root.joinpath(*rel.split("/")))
    return out


class ModEngineTests(unittest.TestCase):
    def setUp(self) -> None:
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        self.base = APP / "test_out" / f"unittest_{stamp}_{self._testMethodName}"
        self.game = self.base / "game"
        self.app_dir = self.base / "app"
        create_mock_game(self.game)
        self.mm = ModManager(self.app_dir, self.game)
        self.vanilla_hashes = _file_hashes(self.game, VANILLA_FILES)
        self.start_tree = folder_fingerprint(self.game)
        # These tests must never point at the real install.
        game_text = str(self.game).lower()
        self.assertIn("test_out", game_text)
        self.assertNotIn("steamlibrary", game_text)

    def _import(self, name: str, files: dict, meta: dict | None = None) -> str:
        archive = self.base / "zips" / f"{name}.zip"
        _write_zip(archive, files)
        return self.mm.import_archive(archive, mod_name=name, meta=meta)

    def _rows(self) -> dict[str, dict]:
        return {row["name"]: row for row in self.mm.list_mods()}

    def _assert_vanilla_same(self) -> None:
        now = _file_hashes(self.game, VANILLA_FILES)
        self.assertEqual(self.vanilla_hashes, now)

    # 1 -----------------------------------------------------------------
    def test_01_import_game_root_at_top(self) -> None:
        self._import(
            "hello",
            {
                "bin/x64/plugins/hello/init.lua": b"print(1)\n",
                "r6/scripts/hello/x.reds": b"// reds\n",
                "readme.txt": b"hi\n",
                "__MACOSX/bin/x64/plugins/hello/init.lua": b"JUNK\n",
                ".DS_Store": b"ds\n",
                "fomod/ModuleConfig.xml": b"<config/>\n",
            },
        )
        row = self._rows()["hello"]
        self.assertEqual(row["file_count"], 2)
        self.assertEqual(row["status"], "Disabled")
        self.assertFalse(row["enabled"])
        self.assertEqual(self.mm.validate_mod("hello"), [])
        root = self.app_dir / "mods" / "hello"
        self.assertEqual((root / "bin/x64/plugins/hello/init.lua").read_bytes(), b"print(1)\n")
        self.assertTrue((root / "r6/scripts/hello/x.reds").is_file())
        self.assertFalse((root / "readme.txt").exists())
        self.assertFalse((root / "fomod").exists())
        self.assertFalse(any(path.name.lower() == ".ds_store" for path in root.rglob("*")))
        self.assertFalse(any(path.name == "__MACOSX" for path in root.rglob("*")))
        self.assertTrue(any("has an installer, check files" in item for item in self.mm.last_warnings))
        meta = json.loads((root / "mod_meta.json").read_text(encoding="utf-8"))
        self.assertEqual(meta["name"], "hello")
        self.assertIn("has an installer, check files", meta["warnings"])

    # 2 -----------------------------------------------------------------
    def test_02_import_wrapped_in_one_folder(self) -> None:
        self._import(
            "wrapped",
            {
                "CoolMod/archive/pc/mod/cool.archive": b"ARCH",
                "CoolMod/engine/config/cool.ini": b"x=1\n",
            },
        )
        root = self.app_dir / "mods" / "wrapped"
        self.assertEqual((root / "archive/pc/mod/cool.archive").read_bytes(), b"ARCH")
        self.assertEqual((root / "engine/config/cool.ini").read_bytes(), b"x=1\n")
        self.assertFalse((root / "CoolMod").exists())
        self.assertEqual(self.mm.validate_mod("wrapped"), [])
        self.assertEqual(self._rows()["wrapped"]["file_count"], 2)

    # 3 -----------------------------------------------------------------
    def test_03_import_loose_archive_files(self) -> None:
        self._import(
            "loose",
            {
                "MyCar.archive": b"car-bytes",
                "extra.xl": b"xl-bytes",
            },
        )
        root = self.app_dir / "mods" / "loose"
        self.assertEqual((root / "archive/pc/mod/MyCar.archive").read_bytes(), b"car-bytes")
        self.assertEqual((root / "archive/pc/mod/extra.xl").read_bytes(), b"xl-bytes")
        self.assertEqual(self.mm.validate_mod("loose"), [])

        archive = self.base / "zips" / "mystery.zip"
        _write_zip(archive, {"notes/helper.dll": b"nope"})
        with self.assertRaises(ArchiveError) as caught:
            self.mm.import_archive(archive, mod_name="mystery")
        self.assertIn("Could not find game folders in this zip", str(caught.exception))

    # 4 -----------------------------------------------------------------
    def test_04_zip_slip_is_rejected(self) -> None:
        archive = self.base / "zips" / "slip.zip"
        archive.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(archive, "w") as zf:
            zf.writestr("bin/x64/plugins/ok/a.txt", b"ok")
            zf.writestr(zipfile.ZipInfo("../slip_evil.txt"), b"pwned")
        with self.assertRaises(ArchiveError) as caught:
            self.mm.import_archive(archive, mod_name="slip")
        self.assertIn("zip-slip", str(caught.exception).lower())
        self.assertFalse(any(path.name == "slip_evil.txt" for path in self.base.rglob("*")))
        self.assertNotIn("slip", self._rows())

        absolute = self.base / "zips" / "abs.zip"
        with zipfile.ZipFile(absolute, "w") as zf:
            zf.writestr(zipfile.ZipInfo("C:/Users/Public/cp_slip_evil.txt"), b"pwned")
        with self.assertRaises(ArchiveError):
            self.mm.import_archive(absolute, mod_name="abs")
        self.assertFalse(any(path.name == "cp_slip_evil.txt" for path in self.base.rglob("*")))

    # 5 -----------------------------------------------------------------
    def test_05_enable_records_files_and_sha256(self) -> None:
        payload = b"hello-alpha\n"
        self._import("alpha", {"bin/x64/plugins/alpha/init.lua": payload})
        self.mm.enable("alpha")
        game_file = self.game / "bin/x64/plugins/alpha/init.lua"
        self.assertEqual(game_file.read_bytes(), payload)
        expect = hashlib.sha256(payload).hexdigest()
        self.assertEqual(sha256_file(game_file), expect)
        disk = json.loads((self.app_dir / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(disk["app_version"], APP_VERSION)
        entry = disk["mods"]["alpha"]
        self.assertTrue(entry["enabled"])
        self.assertEqual(len(entry["deployed"]), 1)
        self.assertIsNone(entry["deployed"][0]["backup"])
        self.assertEqual(entry["deployed"][0]["sha256"], expect)
        self.assertEqual(entry["deployed"][0]["path"].replace("/", "\\").lower(),
                         r"bin\x64\plugins\alpha\init.lua")
        created = [item.replace("/", "\\").lower() for item in entry["created_dirs"]]
        self.assertIn(r"bin\x64\plugins", created)
        self.assertIn(r"bin\x64\plugins\alpha", created)
        self.assertNotIn("bin", created)
        self.assertNotIn(r"bin\x64", created)
        self.assertTrue(entry["enabled_at"])
        self.assertEqual(list(self.app_dir.glob(".state.*.tmp")), [])
        self.assertEqual(self.mm.verify("alpha"), [])
        self._assert_vanilla_same()

    # 6 -----------------------------------------------------------------
    def test_06_disable_removes_only_mod_files(self) -> None:
        self._import(
            "adder",
            {"bin/x64/plugins/adder/init.lua": b"add me\n"},
        )
        self.mm.enable("adder")
        extra = self.game / "r6/config/user_extra.json"
        extra.write_text('{"keep": true}\n', encoding="utf-8")
        extra_hash = sha256_file(extra)
        self.mm.disable("adder")
        self.assertFalse((self.game / "bin/x64/plugins/adder/init.lua").exists())
        self.assertFalse((self.game / "bin/x64/plugins").exists())
        self.assertTrue((self.game / "bin/x64/Cyberpunk2077.exe").is_file())
        self._assert_vanilla_same()
        self.assertTrue(extra.is_file())
        self.assertEqual(sha256_file(extra), extra_hash)
        self.assertFalse(self.mm.is_enabled("adder"))
        disk = json.loads((self.app_dir / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(disk["mods"]["adder"]["deployed"], [])
        self.assertEqual(disk["mods"]["adder"]["created_dirs"], [])

    # 7 -----------------------------------------------------------------
    def test_07_vanilla_file_is_backed_up_and_restored(self) -> None:
        vanilla = (self.game / "r6/config/inputUserMappings.xml").read_bytes()
        mod_bytes = b"<mappings>MODDED</mappings>\n"
        self.assertNotEqual(vanilla, mod_bytes)
        self._import("mapper", {"r6/config/inputUserMappings.xml": mod_bytes})
        self.mm.enable("mapper")
        target = self.game / "r6/config/inputUserMappings.xml"
        self.assertEqual(target.read_bytes(), mod_bytes)
        backup = self.app_dir / "backups" / "mapper" / "r6/config/inputUserMappings.xml"
        self.assertTrue(backup.is_file())
        self.assertEqual(backup.read_bytes(), vanilla)
        entry = self.mm.state["mods"]["mapper"]["deployed"][0]
        self.assertIsNotNone(entry["backup"])
        self.mm.disable("mapper")
        self.assertEqual(target.read_bytes(), vanilla)
        self.assertEqual(sha256_file(target), self.vanilla_hashes["r6/config/inputUserMappings.xml"])
        self.assertFalse(backup.exists())
        self._assert_vanilla_same()

    # 8 -----------------------------------------------------------------
    def test_08_conflict_refuses_second_enable(self) -> None:
        self._import("mod_a", {"archive/pc/mod/same.archive": b"AAA"})
        self._import("mod_b", {"archive/pc/mod/same.archive": b"BBB"})
        self.mm.enable("mod_a")
        after_a = folder_fingerprint(self.game)
        with self.assertRaises(ConflictError):
            self.mm.enable("mod_b")
        self.assertEqual(folder_fingerprint(self.game), after_a)
        self.assertEqual((self.game / "archive/pc/mod/same.archive").read_bytes(), b"AAA")
        rows = self._rows()
        self.assertEqual(rows["mod_a"]["status"], "Enabled")
        self.assertEqual(rows["mod_b"]["status"], "Conflict")
        self.assertIn("mod_a", rows["mod_b"]["conflicts_with"])
        self.assertFalse(rows["mod_b"]["enabled"])
        self.assertEqual(self.mm.conflicts(), {})
        overlapped = self.mm.conflicts(also=["mod_b"])
        self.assertTrue(overlapped)
        self.assertTrue(any("mod_b" in names and "mod_a" in names for names in overlapped.values()))
        with self.assertRaises(ConflictError):
            self.mm.enable_all()
        self.assertEqual(folder_fingerprint(self.game), after_a)
        self.assertTrue(self.mm.is_enabled("mod_a"))
        self.assertFalse(self.mm.is_enabled("mod_b"))

        self._import("mod_c", {"Archive/PC/Mod/Same.archive": b"CCC"})
        with self.assertRaises(ConflictError):
            self.mm.enable("mod_c")
        self.assertEqual(self._rows()["mod_c"]["status"], "Conflict")
        self.assertEqual((self.game / "archive/pc/mod/same.archive").read_bytes(), b"AAA")

    # 9 -----------------------------------------------------------------
    def test_09_config_is_kept_and_restored(self) -> None:
        self._import(
            "demo",
            {
                "bin/x64/plugins/cet/mods/demo/init.lua": b"-- demo\n",
                "bin/x64/plugins/cet/mods/demo/settings.json": b'{"a": 1}\n',
            },
        )
        self.mm.enable("demo")
        folder = self.game / "bin/x64/plugins/cet/mods/demo"
        settings = folder / "settings.json"
        settings.write_bytes(b'{"a": 2}\n')
        (folder / "db.sqlite3").write_bytes(b"SQLITE user")
        (folder / "debug.log").write_bytes(b"log line\n")
        self.mm.disable("demo")
        self.assertEqual(folder_fingerprint(self.game), self.start_tree)
        self._assert_vanilla_same()
        saved_settings = (
            self.app_dir / "configs" / "demo" / "bin/x64/plugins/cet/mods/demo/settings.json"
        )
        saved_db = self.app_dir / "configs" / "demo" / "bin/x64/plugins/cet/mods/demo/db.sqlite3"
        saved_log = (
            self.app_dir / "configs" / "demo" / "_generated" / "bin/x64/plugins/cet/mods/demo/debug.log"
        )
        self.assertEqual(saved_settings.read_bytes(), b'{"a": 2}\n')
        self.assertEqual(saved_db.read_bytes(), b"SQLITE user")
        self.assertEqual(saved_log.read_bytes(), b"log line\n")
        self.assertFalse(settings.exists())
        self.mm.enable("demo")
        self.assertEqual(settings.read_bytes(), b'{"a": 2}\n')
        self.assertEqual((folder / "db.sqlite3").read_bytes(), b"SQLITE user")
        self.assertFalse((folder / "debug.log").exists())
        self.assertTrue(saved_log.is_file())
        self.assertTrue((folder / "init.lua").is_file())

    # 10 ----------------------------------------------------------------
    def test_10_restore_on_disable_puts_redscript_cache_back(self) -> None:
        cache = self.game / "r6/cache/final.redscripts"
        original = cache.read_bytes()
        self._import(
            "redscript",
            {"r6/scripts/redscript/dummy.reds": b"// tool\n"},
            meta={
                "version": "0.5",
                "restore_on_disable": [
                    [r"r6\cache\final.redscripts.bk", r"r6\cache\final.redscripts"]
                ],
                "notes": "test",
            },
        )
        self.mm.enable("redscript")
        self.assertEqual(cache.read_bytes(), original)
        (self.game / "r6/cache/final.redscripts.bk").write_bytes(original)
        cache.write_bytes(b"compiled-by-redscript")
        self.mm.disable("redscript")
        self.assertEqual(cache.read_bytes(), original)
        self.assertFalse((self.game / "r6/cache/final.redscripts.bk").exists())
        self.assertFalse((self.game / "r6/scripts").exists())
        log = (self.app_dir / "toggle_log.txt").read_text(encoding="utf-8")
        self.assertIn("restore_on_disable", log)
        self.assertIn("final.redscripts", log)
        self._assert_vanilla_same()
        self.assertEqual(folder_fingerprint(self.game), self.start_tree)

    # 11 ----------------------------------------------------------------
    def test_11_enable_all_disable_all_restores_tree(self) -> None:
        poked = self.game / "zzz_empty"
        poked.mkdir()
        self.assertNotEqual(folder_fingerprint(self.game), self.start_tree)
        poked.rmdir()
        self.assertEqual(folder_fingerprint(self.game), self.start_tree)

        self._import("adder", {"bin/x64/plugins/adder/a.txt": b"added\n"})
        self._import(
            "replacer",
            {"engine/config/base/general.ini": b"[General]\nvanilla=0\nmod=1\n"},
        )
        self._import("archiver", {"archive/pc/mod/extra.archive": b"EXTRA"})
        self.mm.enable_all()
        self.assertTrue((self.game / "bin/x64/plugins/adder/a.txt").is_file())
        self.assertNotEqual(
            (self.game / "engine/config/base/general.ini").read_bytes(),
            b"[General]\nvanilla=1\n",
        )
        self.assertTrue((self.game / "archive/pc/mod/extra.archive").is_file())
        for name in ("adder", "replacer", "archiver"):
            self.assertEqual(self.mm.verify(name), [])
            self.assertTrue(self.mm.is_enabled(name))
        self.assertEqual(self.mm.conflicts(), {})
        self.mm.disable_all()
        for name in ("adder", "replacer", "archiver"):
            self.assertFalse(self.mm.is_enabled(name))
        self.assertEqual(folder_fingerprint(self.game), self.start_tree)
        self._assert_vanilla_same()
        self.assertFalse((self.game / "bin/x64/plugins").exists())
        self.assertFalse((self.game / "archive/pc/mod").exists())

    # 12 ----------------------------------------------------------------
    def test_12_refuse_when_exe_missing(self) -> None:
        bad_game = self.base / "no_exe"
        bad_game.mkdir()
        (bad_game / "bin").mkdir()
        mm = ModManager(self.base / "app_bad", bad_game)
        archive = self.base / "zips" / "needs_game.zip"
        _write_zip(archive, {"bin/x64/plugins/needs/a.txt": b"x"})
        mm.import_archive(archive, mod_name="needs")
        with self.assertRaises(GamePathError) as caught:
            mm.enable("needs")
        self.assertIn("Cyberpunk2077.exe", str(caught.exception))
        self.assertFalse((bad_game / "bin/x64/plugins").exists())

    # 13 ----------------------------------------------------------------
    def test_13_rollback_when_copy_fails(self) -> None:
        self._import(
            "roll",
            {
                "bin/x64/plugins/roll/a.txt": b"A",
                "bin/x64/plugins/roll/b.txt": b"B",
            },
        )
        real_copy = mod_engine.shutil.copy2
        calls = {"n": 0}

        def boom(src, dst, *args, **kwargs):
            calls["n"] += 1
            if calls["n"] >= 2:
                raise OSError("simulated disk failure")
            return real_copy(src, dst, *args, **kwargs)

        with patch("mod_engine.shutil.copy2", boom):
            with self.assertRaises(ModEngineError):
                self.mm.enable("roll")
        self.assertGreaterEqual(calls["n"], 2)
        self.assertEqual(folder_fingerprint(self.game), self.start_tree)
        self.assertFalse(self.mm.is_enabled("roll"))
        self.assertFalse((self.game / "bin/x64/plugins/roll/a.txt").exists())
        self.assertFalse((self.game / "bin/x64/plugins").exists())
        self._assert_vanilla_same()
        disk = self.app_dir / "state.json"
        if disk.is_file():
            state = json.loads(disk.read_text(encoding="utf-8"))
            info = state.get("mods", {}).get("roll") or {}
            self.assertFalse(info.get("enabled"))

    # 14 ----------------------------------------------------------------
    def test_14_state_survives_reload(self) -> None:
        payload = b"persist-me\n"
        self._import("persist", {"engine/tools/persist/tool.txt": payload})
        self.mm.enable("persist")
        first = json.loads(json.dumps(self.mm.state["mods"]["persist"]))
        again = ModManager(self.app_dir, self.game)
        self.assertTrue(again.is_enabled("persist"))
        row = {item["name"]: item for item in again.list_mods()}["persist"]
        self.assertEqual(row["status"], "Enabled")
        second = again.state["mods"]["persist"]
        self.assertEqual(first["deployed"], second["deployed"])
        self.assertEqual(first["created_dirs"], second["created_dirs"])
        self.assertEqual(first["enabled"], second["enabled"])
        game_file = self.game / "engine/tools/persist/tool.txt"
        self.assertEqual(sha256_file(game_file), second["deployed"][0]["sha256"])
        again.disable("persist")
        third = ModManager(self.app_dir, self.game)
        self.assertFalse(third.is_enabled("persist"))
        self.assertEqual(folder_fingerprint(self.game), self.start_tree)

    # extras ------------------------------------------------------------
    def test_7z_and_rar_need_7zip(self) -> None:
        seven = self.base / "pack.7z"
        seven.write_bytes(b"not a real archive")
        rar = self.base / "pack.rar"
        rar.write_bytes(b"not a real archive")
        with patch("mod_engine.find_7zip", return_value=None):
            with self.assertRaises(ArchiveError) as caught_7z:
                self.mm.import_archive(seven, mod_name="seven")
            with self.assertRaises(ArchiveError) as caught_rar:
                self.mm.import_archive(rar, mod_name="rarred")
        self.assertIn("7z not supported, please unzip it first", str(caught_7z.exception))
        self.assertIn("7z not supported, please unzip it first", str(caught_rar.exception))

    def test_reimport_only_when_off(self) -> None:
        self._import("again", {"bin/x64/plugins/again/a.txt": b"one"})
        self.mm.enable("again")
        archive = self.base / "zips" / "again2.zip"
        _write_zip(archive, {"bin/x64/plugins/again/a.txt": b"two"})
        with self.assertRaises(ModEngineError):
            self.mm.import_archive(archive, mod_name="again")
        self.assertEqual((self.game / "bin/x64/plugins/again/a.txt").read_bytes(), b"one")
        self.mm.disable("again")
        self.mm.import_archive(archive, mod_name="again")
        staged = self.app_dir / "mods" / "again" / "bin/x64/plugins/again/a.txt"
        self.assertEqual(staged.read_bytes(), b"two")
        self.assertFalse(self.mm.is_enabled("again"))

    def test_stage_missing_empty_and_redscript(self) -> None:
        bare = self.base / "stage_missing"
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            code = run_stage(bare)
        self.assertEqual(code, 0)
        self.assertIn(r"No downloads\downloads_manifest.json found. Nothing to stage.", buffer.getvalue())

        empty = self.base / "stage_empty"
        (empty / "downloads").mkdir(parents=True)
        (empty / "downloads" / "downloads_manifest.json").write_text("[]\n", encoding="utf-8")
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            code = run_stage(empty)
        self.assertEqual(code, 0)
        self.assertIn("empty", buffer.getvalue().lower())

        app = self.base / "stage_app"
        downloads = app / "downloads"
        downloads.mkdir(parents=True)
        payload = {"r6/scripts/redscript/dummy.reds": b"// rs\n"}
        archive = downloads / "redscript.zip"
        _write_zip(archive, payload)
        digest = sha256_file(archive)
        manifest = [
            {
                "name": "redscript",
                "version": "0.5.27",
                "file": "redscript.zip",
                "url": "https://example.invalid/redscript",
                "sha256": digest.upper(),
                "category": "script",
            }
        ]
        (downloads / "downloads_manifest.json").write_text(
            json.dumps(manifest), encoding="utf-8"
        )
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            code = run_stage(app)
        text = buffer.getvalue()
        self.assertEqual(code, 0, text)
        self.assertIn("STAGED 1/1 OK", text)
        meta = json.loads((app / "mods" / "redscript" / "mod_meta.json").read_text(encoding="utf-8"))
        self.assertEqual(meta["notes"], REDSCRIPT_NOTE)
        self.assertEqual(meta["source"], "GitHub")
        self.assertEqual(meta["version"], "0.5.27")
        self.assertEqual(meta["category"], "script")
        self.assertEqual(
            meta["restore_on_disable"],
            [[r"r6\cache\final.redscripts.bk", r"r6\cache\final.redscripts"]],
        )
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            code = run_stage(app)
        self.assertEqual(code, 0, buffer.getvalue())
        self.assertIn("STAGED 1/1 OK", buffer.getvalue())

        bad = self.base / "stage_bad"
        (bad / "downloads").mkdir(parents=True)
        bad_zip = bad / "downloads" / "redscript.zip"
        shutil.copyfile(archive, bad_zip)
        bad_manifest = [dict(manifest[0], sha256="0" * 64)]
        (bad / "downloads" / "downloads_manifest.json").write_text(
            json.dumps(bad_manifest), encoding="utf-8"
        )
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            code = run_stage(bad)
        self.assertEqual(code, 1)
        self.assertIn("STAGED 0/1 OK", buffer.getvalue())
        self.assertIn("sha256 does not match", buffer.getvalue())
        self.assertFalse((bad / "mods" / "redscript").exists())

    def test_mock_deploy_pass_on_temp_mods(self) -> None:
        source = self.base / "source_app"
        mm = ModManager(source, self.base / "unused_game")
        red_zip = self.base / "zips" / "rs.zip"
        _write_zip(red_zip, {"r6/scripts/redscript/dummy.reds": b"// rs\n"})
        mm.import_archive(
            red_zip,
            mod_name="redscript",
            meta={
                "version": "0.5",
                "restore_on_disable": [
                    [r"r6\cache\final.redscripts.bk", r"r6\cache\final.redscripts"]
                ],
            },
        )
        sleeves = self.base / "zips" / "sleeves.zip"
        _write_zip(
            sleeves,
            {"bin/x64/plugins/cyber_engine_tweaks/mods/BetterSleeves/init.lua": b"-- sleeves\n"},
        )
        mm.import_archive(sleeves, mod_name="BetterSleeves", meta={"version": "1"})
        real_mods = APP / "mods"
        before_real = [p.name for p in real_mods.iterdir()] if real_mods.is_dir() else []
        real_state = APP / "state.json"
        state_existed = real_state.exists()
        state_sha = sha256_file(real_state) if state_existed else None
        state_mtime = real_state.stat().st_mtime if state_existed else None
        proof = self.base / "mock_deploy_proof_v01.txt"
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            code = run_mock_deploy(source, self.base / "mock_all_case", proof)
        text = proof.read_text(encoding="utf-8")
        self.assertEqual(code, 0, text)
        self.assertTrue(text.strip().endswith("MOCK DEPLOY PASS"), text)
        self.assertIn(r"No downloads\downloads_manifest.json found. Nothing to stage.", text)
        self.assertIn("tree identical: True", text)
        self.assertIn("conflicts: 0", text)
        self.assertIn("verify problems: 0", text)
        self.assertIn("saved config:", text)
        after_real = [p.name for p in real_mods.iterdir()] if real_mods.is_dir() else []
        self.assertEqual(before_real, after_real)
        if state_existed:
            self.assertTrue(real_state.exists())
            self.assertEqual(sha256_file(real_state), state_sha)
            self.assertEqual(real_state.stat().st_mtime, state_mtime)
        else:
            self.assertFalse(real_state.exists())

    def _enable_shared_red4ext_family(self) -> None:
        """Stage mods that share red4ext\\ and turn them on, ACU first."""
        self._import(
            "ACU",
            {
                "red4ext/plugins/ACU/acu_rs.dll": b"ACU-DLL-BYTES",
                "red4ext/plugins/ACU/strings.json": b'{"strings": "orig"}\n',
                "bin/x64/plugins/cyber_engine_tweaks/mods/AppearanceChangeUnlocker/init.lua": b"-- acu cet\n",
                "r6/scripts/appearanceChangeUnlocker/x.reds": b"// acu reds\n",
            },
        )
        self._import(
            "RED4ext",
            {
                "red4ext/RED4ext.dll": b"RED4EXT-DLL",
                "red4ext/config.ini": b"config=1\n",
                "red4ext/LICENSE.txt": b"RED4ext license\n",
                "bin/x64/winmm.dll": b"WINMM-PROXY",
            },
        )
        self._import(
            "ArchiveXL",
            {
                "red4ext/plugins/ArchiveXL/ArchiveXL.dll": b"ARCHIVEXL-DLL",
                "red4ext/plugins/ArchiveXL/Bundle/x.xl": b"AXL-BUNDLE",
            },
        )
        self._import(
            "TweakXL",
            {
                "red4ext/plugins/TweakXL/TweakXL.dll": b"TWEAKXL-DLL",
            },
        )
        self._import(
            "Codeware",
            {
                "red4ext/plugins/Codeware/Codeware.dll": b"CODEWARE-DLL",
                "red4ext/plugins/Codeware/Data/KnownHashes.txt": b"hash-a\nhash-b\n",
            },
        )
        for name in ("ACU", "RED4ext", "ArchiveXL", "TweakXL", "Codeware"):
            self.mm.enable(name)

    def _protected_red4ext_bytes(self) -> dict[str, bytes]:
        rels = [
            "red4ext/RED4ext.dll",
            "red4ext/config.ini",
            "red4ext/LICENSE.txt",
            "bin/x64/winmm.dll",
            "red4ext/plugins/ArchiveXL/ArchiveXL.dll",
            "red4ext/plugins/ArchiveXL/Bundle/x.xl",
            "red4ext/plugins/ArchiveXL/ArchiveXL-test.log",
            "red4ext/plugins/TweakXL/TweakXL.dll",
            "red4ext/plugins/Codeware/Codeware.dll",
            "red4ext/plugins/Codeware/Data/KnownHashes.txt",
            "red4ext/logs/red4ext-test.log",
            "red4ext/logs/acu_rs-test.log",
        ]
        found = {}
        for rel in rels:
            path = self.game.joinpath(*rel.split("/"))
            self.assertTrue(path.is_file(), rel)
            found[rel] = path.read_bytes()
        return found

    def _plant_shared_runtime_files(self) -> None:
        """Files the game would write while those mods are on."""
        logs = self.game / "red4ext" / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        (logs / "red4ext-test.log").write_bytes(b"red4ext log\n")
        (logs / "acu_rs-test.log").write_bytes(b"acu log line\n")
        acu = self.game / "red4ext" / "plugins" / "ACU"
        (acu / "acu_cache.json").write_bytes(b'{"cache": 1}\n')
        (acu / "acu_runtime.log").write_bytes(b"acu private log\n")
        axl = self.game / "red4ext" / "plugins" / "ArchiveXL"
        (axl / "ArchiveXL-test.log").write_bytes(b"axl runtime log\n")
        strings = acu / "strings.json"
        strings.write_bytes(b'{"strings": "edited"}\n')

    # 15 ----------------------------------------------------------------
    def test_15_disable_does_not_take_other_mods_under_shared_red4ext(self) -> None:
        self._enable_shared_red4ext_family()
        created = [
            item.replace("/", "\\").lower()
            for item in self.mm.state["mods"]["ACU"]["created_dirs"]
        ]
        self.assertIn("red4ext", created)
        self.assertIn("red4ext\\plugins", created)
        self._plant_shared_runtime_files()
        protected = self._protected_red4ext_bytes()

        self.mm.disable("ACU")

        for rel, data in protected.items():
            path = self.game.joinpath(*rel.split("/"))
            self.assertTrue(path.is_file(), rel)
            self.assertEqual(path.read_bytes(), data, rel)
        for rel in (
            "red4ext/plugins/ACU/acu_rs.dll",
            "red4ext/plugins/ACU/strings.json",
            "red4ext/plugins/ACU/acu_cache.json",
            "red4ext/plugins/ACU/acu_runtime.log",
            "bin/x64/plugins/cyber_engine_tweaks/mods/AppearanceChangeUnlocker/init.lua",
            "r6/scripts/appearanceChangeUnlocker/x.reds",
        ):
            self.assertFalse(self.game.joinpath(*rel.split("/")).exists(), rel)
        self.assertFalse(self.mm.is_enabled("ACU"))
        for name in ("RED4ext", "ArchiveXL", "TweakXL", "Codeware"):
            self.assertTrue(self.mm.is_enabled(name), name)

        cfg = self.app_dir / "configs" / "ACU"
        saved = sorted(
            path.relative_to(cfg).as_posix()
            for path in cfg.rglob("*")
            if path.is_file()
        )
        self.assertEqual(
            saved,
            [
                "_generated/red4ext/plugins/ACU/acu_runtime.log",
                "red4ext/plugins/ACU/acu_cache.json",
                "red4ext/plugins/ACU/strings.json",
            ],
        )
        self.assertEqual(
            (cfg / "red4ext/plugins/ACU/strings.json").read_bytes(),
            b'{"strings": "edited"}\n',
        )
        self.assertEqual(
            (cfg / "red4ext/plugins/ACU/acu_cache.json").read_bytes(),
            b'{"cache": 1}\n',
        )
        self.assertEqual(
            (cfg / "_generated/red4ext/plugins/ACU/acu_runtime.log").read_bytes(),
            b"acu private log\n",
        )
        for rel in saved:
            lowered = rel.lower()
            self.assertNotIn("red4ext/logs", lowered)
            self.assertNotIn("red4ext.dll", lowered)
            self.assertNotIn("archivexl", lowered)
            self.assertNotIn("tweakxl", lowered)
            self.assertNotIn("codeware", lowered)
            self.assertNotIn("winmm", lowered)
            self.assertNotIn("license.txt", lowered)
            self.assertFalse(lowered.endswith("config.ini"))

    # 16 ----------------------------------------------------------------
    def test_16_reenable_does_not_overwrite_other_mods(self) -> None:
        self._enable_shared_red4ext_family()
        self._plant_shared_runtime_files()
        protected = self._protected_red4ext_bytes()
        self.mm.disable("ACU")

        cfg = self.app_dir / "configs" / "ACU"
        poison = {
            cfg / "red4ext" / "RED4ext.dll": b"POISON-RED4EXT",
            cfg / "red4ext" / "config.ini": b"POISON-INI",
            cfg / "red4ext" / "plugins" / "ArchiveXL" / "ArchiveXL.dll": b"POISON-AXL",
            cfg / "red4ext" / "plugins" / "Codeware" / "Data" / "Stolen.yaml": b"POISON-YAML",
            cfg / "red4ext" / "logs" / "red4ext-test.log": b"POISON-LOG",
            cfg / "_generated" / "red4ext" / "plugins" / "TweakXL" / "TweakXL.dll": b"POISON-GEN",
        }
        for path, data in poison.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)

        self.mm.enable("ACU")

        for rel, data in protected.items():
            path = self.game.joinpath(*rel.split("/"))
            self.assertTrue(path.is_file(), rel)
            self.assertEqual(path.read_bytes(), data, rel)
        self.assertFalse(
            (self.game / "red4ext/plugins/Codeware/Data/Stolen.yaml").exists()
        )
        self.assertEqual(
            (self.game / "red4ext/plugins/ACU/strings.json").read_bytes(),
            b'{"strings": "edited"}\n',
        )
        self.assertEqual(
            (self.game / "red4ext/plugins/ACU/acu_cache.json").read_bytes(),
            b'{"cache": 1}\n',
        )
        self.assertEqual(
            (self.game / "red4ext/plugins/ACU/acu_rs.dll").read_bytes(),
            b"ACU-DLL-BYTES",
        )
        self.assertEqual(
            (
                self.game
                / "bin/x64/plugins/cyber_engine_tweaks/mods/AppearanceChangeUnlocker/init.lua"
            ).read_bytes(),
            b"-- acu cet\n",
        )
        self.assertEqual(
            (self.game / "r6/scripts/appearanceChangeUnlocker/x.reds").read_bytes(),
            b"// acu reds\n",
        )
        self.assertFalse((self.game / "red4ext/plugins/ACU/acu_runtime.log").exists())
        for name in ("RED4ext", "ArchiveXL", "TweakXL", "Codeware"):
            self.assertTrue(self.mm.is_enabled(name), name)
            self.assertEqual(self.mm.verify(name), [])

    # 17 ----------------------------------------------------------------
    def test_17_private_cet_folder_still_saves_settings(self) -> None:
        self._import(
            "cet_owner",
            {
                "bin/x64/plugins/cyber_engine_tweaks/mods/CetOwner/init.lua": b"-- owner\n",
                "bin/x64/plugins/cyber_engine_tweaks/mods/CetOwner/settings.json": b'{"v": 1}\n',
            },
        )
        self._import(
            "cet_other",
            {
                "bin/x64/plugins/cyber_engine_tweaks/mods/CetOther/init.lua": b"-- other\n",
                "bin/x64/plugins/cyber_engine_tweaks/mods/CetOther/settings.json": b'{"v": 9}\n',
            },
        )
        self.mm.enable("cet_owner")
        self.mm.enable("cet_other")
        created = [
            item.replace("/", "\\").lower()
            for item in self.mm.state["mods"]["cet_owner"]["created_dirs"]
        ]
        self.assertIn("bin\\x64\\plugins\\cyber_engine_tweaks\\mods", created)
        owner_dir = (
            self.game / "bin/x64/plugins/cyber_engine_tweaks/mods/CetOwner"
        )
        other_dir = (
            self.game / "bin/x64/plugins/cyber_engine_tweaks/mods/CetOther"
        )
        (owner_dir / "settings.json").write_bytes(b'{"v": 2}\n')
        (owner_dir / "debug.log").write_bytes(b"owner-log\n")
        stray = self.game / "bin/x64/plugins/cyber_engine_tweaks/mods/stray.json"
        stray.write_bytes(b'{"stray": true}\n')
        other_settings = (other_dir / "settings.json").read_bytes()
        other_lua = (other_dir / "init.lua").read_bytes()

        self.mm.disable("cet_owner")

        self.assertFalse((owner_dir / "settings.json").exists())
        self.assertFalse((owner_dir / "init.lua").exists())
        self.assertFalse((owner_dir / "debug.log").exists())
        self.assertEqual((other_dir / "settings.json").read_bytes(), other_settings)
        self.assertEqual((other_dir / "init.lua").read_bytes(), other_lua)
        self.assertEqual(stray.read_bytes(), b'{"stray": true}\n')
        saved = (
            self.app_dir
            / "configs"
            / "cet_owner"
            / "bin/x64/plugins/cyber_engine_tweaks/mods/CetOwner/settings.json"
        )
        saved_log = (
            self.app_dir
            / "configs"
            / "cet_owner"
            / "_generated"
            / "bin/x64/plugins/cyber_engine_tweaks/mods/CetOwner/debug.log"
        )
        self.assertEqual(saved.read_bytes(), b'{"v": 2}\n')
        self.assertEqual(saved_log.read_bytes(), b"owner-log\n")
        cfg = self.app_dir / "configs" / "cet_owner"
        for path in cfg.rglob("*"):
            if path.is_file():
                rel = path.relative_to(cfg).as_posix().lower()
                self.assertNotIn("cetother", rel)
                self.assertNotIn("stray.json", rel)

        self.mm.enable("cet_owner")
        self.assertEqual((owner_dir / "settings.json").read_bytes(), b'{"v": 2}\n')
        self.assertEqual((owner_dir / "init.lua").read_bytes(), b"-- owner\n")
        self.assertFalse((owner_dir / "debug.log").exists())
        self.assertEqual((other_dir / "settings.json").read_bytes(), other_settings)
        self.assertEqual((other_dir / "init.lua").read_bytes(), other_lua)
        self.assertEqual(stray.read_bytes(), b'{"stray": true}\n')

    def test_18_v03_state_json_still_loads(self) -> None:
        payload = b"from-v03\n"
        self._import("legacy", {"engine/tools/legacy/tool.txt": payload})
        self.mm.enable("legacy")
        disk = json.loads((self.app_dir / "state.json").read_text(encoding="utf-8"))
        disk["app_version"] = "0.3"
        (self.app_dir / "state.json").write_text(
            json.dumps(disk, indent=2) + "\n", encoding="utf-8"
        )
        again = ModManager(self.app_dir, self.game)
        self.assertTrue(again.is_enabled("legacy"))
        row = {item["name"]: item for item in again.list_mods()}["legacy"]
        self.assertEqual(row["status"], "Enabled")
        self.assertEqual(row["file_count"], 1)
        again.disable("legacy")
        self.assertEqual(folder_fingerprint(self.game), self.start_tree)
        saved = json.loads((self.app_dir / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["app_version"], APP_VERSION)

    def test_19_large_modlist_conflicts_and_bulk_apply_are_fast(self) -> None:
        import time

        count = 520
        files_each = 9
        for index in range(count):
            name = f"bulk_{index:04d}"
            folder = self.app_dir / "mods" / name
            for part in range(files_each):
                dest = folder / "archive" / "pc" / "mod" / f"{name}_{part}.archive"
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(f"{name}-{part}".encode("ascii"))
            (folder / "mod_meta.json").write_text(
                json.dumps({"name": name, "version": "1", "warnings": []}) + "\n",
                encoding="utf-8",
            )
        self.mm._invalidate_staged_cache()

        started = time.perf_counter()
        rows = self.mm.list_mods()
        list_s = time.perf_counter() - started
        self.assertEqual(len(rows), count)

        started = time.perf_counter()
        self.mm.enable("bulk_0000")
        enable_s = time.perf_counter() - started
        self.assertTrue(self.mm.is_enabled("bulk_0000"))

        started = time.perf_counter()
        result = self.mm.apply({f"bulk_{index:04d}": True for index in range(count)})
        apply_s = time.perf_counter() - started
        self.assertEqual(len(result["turned_on"]), count - 1)

        started = time.perf_counter()
        self.assertEqual(self.mm.conflicts(), {})
        conflict_s = time.perf_counter() - started

        started = time.perf_counter()
        rows = self.mm.list_mods()
        list_enabled_s = time.perf_counter() - started
        self.assertEqual(len(rows), count)
        self.assertTrue(all(row["enabled"] for row in rows))

        # Original 500+ loadouts spent ~6s in each of these scans.
        self.assertLess(list_s, 2.5, f"list_mods took {list_s:.3f}s")
        self.assertLess(list_enabled_s, 2.5, f"list_mods with all on took {list_enabled_s:.3f}s")
        self.assertLess(conflict_s, 2.5, f"conflicts took {conflict_s:.3f}s")
        self.assertLess(enable_s, 2.5, f"enable took {enable_s:.3f}s")
        # Copying thousands of files is disk-bound. The old O(N^2) apply
        # spent minutes rescanning folders; this budget still catches that.
        self.assertLess(apply_s, 30.0, f"bulk apply took {apply_s:.3f}s")

        self.mm.disable_all()
        self.assertEqual(folder_fingerprint(self.game), self.start_tree)

    def test_20_sources_have_no_personal_game_path(self) -> None:
        banned = ("X:" + "\\SteamLibrary", "X:" + "/SteamLibrary")
        for name in (
            "mod_engine.py",
            "cp_mod_toggle.pyw",
            "stage_downloads.py",
            "mock_deploy_all.py",
            "Cyberpunk Mod Toggle.bat",
        ):
            text = (APP / name).read_text(encoding="utf-8")
            for needle in banned:
                self.assertNotIn(needle, text, name)


if __name__ == "__main__":
    import sys

    verbosity = 2 if any(arg in sys.argv for arg in ("-v", "--verbose")) else 1
    result = unittest.main(verbosity=verbosity, exit=False).result
    ran = result.testsRun
    if result.wasSuccessful():
        print(f"ALL PASS ({ran} tests)", flush=True)
        sys.exit(0)
    failed = len(result.failures) + len(result.errors)
    print(f"FAILURES ({failed} of {ran} tests)", flush=True)
    sys.exit(1)
