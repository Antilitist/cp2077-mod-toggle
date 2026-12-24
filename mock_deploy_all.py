"""Prove enable-all / disable-all on a fake game folder.

Copies the staged mods (read-only: the original mods folder is not
changed) into a temp app under test_out, turns them all on, then all
off, and checks the fake game matches the start byte for byte.

Never uses the real Cyberpunk install. If downloads_manifest.json is
missing, says so in plain words. An empty mods folder still passes:
nothing is deployed and the fake game does not change.
"""

from __future__ import annotations

import json
import shutil
import sys
import traceback
from datetime import datetime
from pathlib import Path

from mod_engine import (
    ALLOWED_TOP_SET,
    ModEngineError,
    ModManager,
    create_mock_game,
    folder_fingerprint,
    norm_rel,
)


def _manifest_note(source_app: Path) -> str | None:
    manifest = source_app / "downloads" / "downloads_manifest.json"
    if not manifest.is_file():
        return r"No downloads\downloads_manifest.json found. Nothing to stage."
    return None


def _mods_fingerprint(mods_dir: Path) -> str | None:
    if not mods_dir.is_dir():
        return None
    return folder_fingerprint(mods_dir)


def run_mock_deploy(source_app: Path, work_root: Path, proof_path: Path) -> int:
    """Run the proof. Write the log to ``proof_path``. Return 0 on pass."""
    source_app = Path(source_app)
    work_root = Path(work_root)
    proof_path = Path(proof_path)
    lines: list[str] = []

    def say(text: str = "") -> None:
        lines.append(text)
        print(text)

    status = "MOCK DEPLOY FAIL"
    try:
        resolved_work = str(work_root).replace("/", "\\").lower()
        if "test_out" not in resolved_work:
            raise ModEngineError("Mock deploy work folder must be under test_out.")
        if "steamlibrary" in resolved_work and "cyberpunk" in resolved_work:
            raise ModEngineError("Refusing to use a real game folder.")

        note = _manifest_note(source_app)
        if note:
            say(note)

        source_mods = source_app / "mods"
        before_mods = _mods_fingerprint(source_mods)

        game = work_root / "game"
        temp_app = work_root / "app"
        if game.exists():
            shutil.rmtree(game)
        if temp_app.exists():
            shutil.rmtree(temp_app)
        temp_app.mkdir(parents=True)
        create_mock_game(game)

        dest_mods = temp_app / "mods"
        if source_mods.is_dir():
            shutil.copytree(source_mods, dest_mods)
        else:
            dest_mods.mkdir(parents=True)
            say("No mods folder in the app. Using an empty mod list.")

        manager = ModManager(temp_app, game)
        start_hash = folder_fingerprint(game)
        say(f"mock game: {game}")
        say(f"start hash: {start_hash}")

        names = manager._mod_names()
        say(f"staged mods copied: {len(names)}")
        if not names:
            say("No staged mods. Mock game was not changed.")

        result = manager.enable_all()
        say(f"enable_all turned on: {', '.join(result['turned_on']) or '(none)'}")

        deployed_count = 0
        bad_tops: list[str] = []
        for name in manager._mod_names():
            info = manager.state.get("mods", {}).get(name) or {}
            for entry in info.get("deployed") or []:
                deployed_count += 1
                try:
                    top = norm_rel(entry["path"]).split("\\", 1)[0].lower()
                except ModEngineError:
                    bad_tops.append(str(entry.get("path")))
                    continue
                if top not in ALLOWED_TOP_SET:
                    bad_tops.append(entry["path"])
        conf = manager.conflicts()
        say(f"files deployed: {deployed_count}")
        say(f"conflicts: {len(conf)}")
        if conf:
            for path, mods in conf.items():
                say(f"  conflict {path}: {', '.join(mods)}")

        verify_problems = 0
        for name in manager._mod_names():
            issues = manager.verify(name)
            verify_problems += len(issues)
            if issues:
                say(f"verify {name}: {'; '.join(issues)}")
        say(f"verify problems: {verify_problems}")
        if bad_tops:
            say("bad top folders: " + "; ".join(bad_tops))

        # Simulate the game writing a settings file inside a folder a mod
        # created, and (when redscript is staged) rewriting the script cache.
        config_marker = b'{"mock_user": true}\n'
        config_written = False
        preferred = (
            game
            / "bin"
            / "x64"
            / "plugins"
            / "cyber_engine_tweaks"
            / "mods"
            / "BetterSleeves"
        )
        config_home = None
        if preferred.is_dir():
            config_home = preferred / "data"
        else:
            for name in manager._mod_names():
                info = manager.state.get("mods", {}).get(name) or {}
                for rel_dir in info.get("created_dirs") or []:
                    candidate = game.joinpath(*str(rel_dir).split("\\"))
                    if candidate.is_dir():
                        config_home = candidate
                        break
                if config_home is not None:
                    break
        if config_home is not None:
            config_path = config_home / "config.json"
            # Prefer the documented BetterSleeves path when that folder exists.
            if preferred.is_dir():
                config_path = preferred / "data" / "config.json"
            config_path.parent.mkdir(parents=True, exist_ok=True)
            config_path.write_bytes(config_marker)
            config_written = True
            say(f"simulated game config: {config_path}")
        else:
            say("no mod-created folder, skipped config simulation")

        redscript_done = False
        for name in manager._mod_names():
            meta_path = manager.mods_dir / name / "mod_meta.json"
            if not meta_path.is_file():
                continue
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            pairs = meta.get("restore_on_disable") or []
            hits = False
            for pair in pairs:
                if isinstance(pair, (list, tuple)) and any(
                    "final.redscripts" in str(part).lower() for part in pair
                ):
                    hits = True
            if hits and manager.is_enabled(name):
                cache = game / "r6" / "cache" / "final.redscripts"
                original = cache.read_bytes()
                backup = game / "r6" / "cache" / "final.redscripts.bk"
                backup.write_bytes(original)
                cache.write_bytes(b"REDSCRIPT_COMPILED\n")
                redscript_done = True
                say(f"simulated redscript cache via mod {name}")
                break
        if not redscript_done:
            say("redscript restore pair not staged, skipped cache simulation")

        manager.disable_all()
        say("disable_all done")
        end_hash = folder_fingerprint(game)
        say(f"end hash:   {end_hash}")
        same = start_hash == end_hash
        say(f"tree identical: {same}")

        config_saved = False
        if config_written:
            configs = temp_app / "configs"
            if configs.is_dir():
                for found in configs.rglob("config.json"):
                    if found.is_file() and found.read_bytes() == config_marker:
                        # Must be the saved user file, not a parked log.
                        config_saved = True
                        say(f"saved config: {found}")
                        break
            if not config_saved:
                say("config file was not saved under configs\\")

        after_mods = _mods_fingerprint(source_mods)
        mods_untouched = before_mods == after_mods
        say(f"original mods folder unchanged: {mods_untouched}")

        problems = []
        if len(conf) != 0:
            problems.append("conflicts were not 0")
        if verify_problems != 0:
            problems.append("verify problems were not 0")
        if bad_tops:
            problems.append("a deployed path is outside the allowed top folders")
        if not same:
            problems.append("mock game is not identical to the start")
        if config_written and not config_saved:
            problems.append("the simulated config was not saved")
        if not mods_untouched:
            problems.append("the original mods folder changed")

        if problems:
            say("PROBLEMS:")
            for item in problems:
                say(f"- {item}")
            status = "MOCK DEPLOY FAIL"
        else:
            status = "MOCK DEPLOY PASS"
    except Exception as exc:  # noqa: BLE001 - proof must record the failure
        say("ERROR: " + str(exc))
        say(traceback.format_exc())
        status = "MOCK DEPLOY FAIL"

    say(status)
    proof_path.parent.mkdir(parents=True, exist_ok=True)
    proof_path.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    return 0 if status == "MOCK DEPLOY PASS" else 1


def main() -> int:
    app = Path(__file__).resolve().parent
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    work = app / "test_out" / f"mock_all_{stamp}"
    proof = app / "mock_deploy_proof_v01.txt"
    return run_mock_deploy(app, work, proof)


if __name__ == "__main__":
    sys.exit(main())
