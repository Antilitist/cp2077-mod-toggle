"""Stage zips listed in downloads/downloads_manifest.json.

Safe to run twice. Does not turn mods on. Does not touch the game folder.

If the manifest is missing, prints a clear message and does nothing.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from mod_engine import ArchiveError, ModEngineError, ModManager, sha256_file


REDSCRIPT_NOTE = (
    "redscript changes the game's script cache when the game starts; "
    "turning it off puts the original back"
)
REDSCRIPT_RESTORE = [
    [r"r6\cache\final.redscripts.bk", r"r6\cache\final.redscripts"]
]


def _top_folders(mod_dir: Path) -> str:
    if not mod_dir.is_dir():
        return ""
    names = []
    for child in sorted(mod_dir.iterdir(), key=lambda p: p.name.lower()):
        if child.name == "mod_meta.json":
            continue
        names.append(child.name)
    return ", ".join(names)


def run_stage(app_dir: Path) -> int:
    """Import every manifest entry. Returns 0 when all OK, else 1."""
    app_dir = Path(app_dir)
    manifest_path = app_dir / "downloads" / "downloads_manifest.json"
    if not manifest_path.is_file():
        print(r"No downloads\downloads_manifest.json found. Nothing to stage.")
        return 0
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"Could not read downloads_manifest.json. {exc}")
        return 1
    if not isinstance(data, list):
        print("downloads_manifest.json must be a list of mods.")
        return 1
    if len(data) == 0:
        print("downloads_manifest.json is empty. Nothing to stage.")
        return 0

    # Import does not need a real game. Keep any saved game path as-is.
    game_path = app_dir / "_no_game_"
    state_path = app_dir / "state.json"
    if state_path.is_file():
        try:
            saved = json.loads(state_path.read_text(encoding="utf-8"))
            if isinstance(saved, dict) and saved.get("game_path"):
                game_path = Path(saved["game_path"])
        except (OSError, json.JSONDecodeError):
            pass

    manager = ModManager(app_dir, game_path)
    # Do not rewrite state.json just because we constructed the manager.
    print(f"{'mod':<28} {'version':<12} {'files':>5}  {'top folders':<32}  problems")
    ok = 0
    failures: list[str] = []
    total = len(data)
    for entry in data:
        if not isinstance(entry, dict):
            failures.append("a manifest row is not an object")
            print(f"{'?':<28} {'':<12} {0:>5}  {'':<32}  bad manifest row")
            continue
        name = str(entry.get("name") or "").strip()
        version = str(entry.get("version") or "")
        file_field = entry.get("file") or ""
        url = str(entry.get("url") or "")
        expect = str(entry.get("sha256") or "").strip().lower()
        category = str(entry.get("category") or "")
        if not name:
            failures.append("a manifest row has no name")
            print(f"{'?':<28} {version:<12} {0:>5}  {'':<32}  no name")
            continue
        archive = Path(str(file_field))
        if not archive.is_absolute():
            archive = app_dir / "downloads" / str(file_field)
        problems: list[str] = []
        file_count = 0
        tops = ""
        if not archive.is_file():
            problems.append(f"file not found: {file_field}")
        elif not expect:
            problems.append("no sha256 in the manifest")
        else:
            digest = sha256_file(archive).lower()
            if digest != expect:
                problems.append("sha256 does not match")
            else:
                meta = {
                    "name": name,
                    "version": version,
                    "source": "GitHub",
                    "source_url": url,
                    "category": category,
                }
                if name.lower() == "redscript":
                    meta["restore_on_disable"] = REDSCRIPT_RESTORE
                    meta["notes"] = REDSCRIPT_NOTE
                try:
                    imported = manager.import_archive(archive, mod_name=name, meta=meta)
                    problems.extend(manager.validate_mod(imported))
                    file_count = len(manager._mod_files(imported))
                    tops = _top_folders(manager.mods_dir / imported)
                    for warning in manager.last_warnings:
                        if warning not in problems:
                            # Warnings are not failures. Show them in the problems column
                            # only when they are the fomod installer note, prefixed.
                            if "installer" in warning:
                                problems.append(warning)
                except (ArchiveError, ModEngineError) as exc:
                    problems.append(str(exc))
        shown = "none" if not problems else "; ".join(problems)
        # A fomod warning alone still counts as staged OK.
        hard = [p for p in problems if "installer" not in p]
        if hard:
            failures.append(f"{name}: {'; '.join(hard)}")
        else:
            ok += 1
        print(f"{name:<28} {version:<12} {file_count:>5}  {tops:<32}  {shown}")

    if failures:
        print("FAILURES:")
        for line in failures:
            print(f"- {line}")
    print(f"STAGED {ok}/{total} OK")
    return 0 if ok == total else 1


def main() -> int:
    return run_stage(Path(__file__).resolve().parent)


if __name__ == "__main__":
    sys.exit(main())
