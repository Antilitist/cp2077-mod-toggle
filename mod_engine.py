"""Cyberpunk 2077 Mod Toggle engine (v1.0).

All mod on/off work lives here. No tkinter. The GUI and the command-line
helpers call this module.

A staged mod is a folder under ``mods/<name>/`` whose files use paths
relative to the game root (``bin``, ``r6``, ``archive``, and so on).
``mod_meta.json`` is bookkeeping and is never copied into the game.

``state.json`` records what is currently deployed. It is written by
saving a temp file and then ``os.replace`` so a crash cannot leave a
half-written state file.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import traceback
import zipfile
from datetime import datetime
from pathlib import Path

try:
    import winreg
except ImportError:  # Linux CI and other non-Windows hosts
    winreg = None


APP_VERSION = "1.0"

# Top-level folders that may be copied into the game root.
ALLOWED_TOP = ("archive", "bin", "r6", "red4ext", "engine", "mods", "tools")
ALLOWED_TOP_SET = set(ALLOWED_TOP)

# Folders whose presence marks "this directory is the game root".
GAME_ROOT_MARKERS = ALLOWED_TOP_SET

JUNK_DIRS = {"__macosx", "fomod", ".git"}
JUNK_FILES = {".ds_store", "thumbs.db", "desktop.ini"}

# User-settings files we keep when a mod is turned off.
CONFIG_EXTS = {
    ".json",
    ".ini",
    ".toml",
    ".yaml",
    ".yml",
    ".cfg",
    ".txt",
    ".xml",
    ".sqlite3",
    ".db",
    ".sqlite",
    ".lua-data",
}
CONFIG_NAMES = {"db.sqlite3", "settings.json", "config.json"}

# These folders under configs/<mod>/ are parking spots, not live settings.
CONFIG_BUCKETS = {"_generated", "_changed"}

# Folders many mods share. Disable must not scan one of these as a whole
# when it looks for files the user or the game added. Compared with norm_key().
SHARED_SCAN_DIRS = frozenset({
    "archive",
    "archive\\pc",
    "archive\\pc\\mod",
    "bin",
    "bin\\x64",
    "bin\\x64\\plugins",
    "bin\\x64\\plugins\\cyber_engine_tweaks",
    "bin\\x64\\plugins\\cyber_engine_tweaks\\mods",
    "engine",
    "engine\\config",
    "engine\\tools",
    "r6",
    "r6\\cache",
    "r6\\config",
    "r6\\scripts",
    "r6\\tweaks",
    "r6\\input",
    "red4ext",
    "red4ext\\plugins",
    "red4ext\\logs",
})

# Files dropped directly in these folders belong to the game, not one mod,
# unless this mod deployed that exact file.
DIRECT_PARK_BLOCK = frozenset({
    "red4ext\\logs",
    "r6\\cache",
})

FOMOD_WARNING = "has an installer, check files"
GAME_EXE_REL = Path("bin") / "x64" / "Cyberpunk2077.exe"


class ModEngineError(Exception):
    """Plain-language error. Safe to show to the user."""


class ConflictError(ModEngineError):
    """Two mods want to write the same game file."""


class GamePathError(ModEngineError):
    """The game folder does not look like Cyberpunk 2077."""


class ArchiveError(ModEngineError):
    """The zip / 7z / rar could not be imported."""


def find_7zip() -> str | None:
    """Return 7z.exe on PATH or in the default 7-Zip folder, else None."""
    for cand in ("7z", "7z.exe"):
        found = shutil.which(cand)
        if found:
            return found
    default = Path(r"C:\Program Files\7-Zip\7z.exe")
    if default.is_file():
        return str(default)
    return None


def sha256_file(path: Path) -> str:
    """SHA-256 hex digest of a file."""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def folder_fingerprint(root: Path) -> str:
    """Hash of every file and every folder under ``root``.

    Empty folders change the hash. Used to prove a mock game was put
    back exactly, with no leftover empty folders.
    """
    root = Path(root)
    digest = hashlib.sha256()
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort(key=str.lower)
        filenames.sort(key=str.lower)
        rel_dir = os.path.relpath(dirpath, root).replace("\\", "/").lower()
        digest.update(b"D ")
        digest.update(rel_dir.encode("utf-8", "surrogateescape"))
        digest.update(b"\n")
        for filename in filenames:
            file_path = Path(dirpath) / filename
            rel = os.path.relpath(file_path, root).replace("\\", "/").lower()
            digest.update(b"F ")
            digest.update(rel.encode("utf-8", "surrogateescape"))
            digest.update(b" ")
            digest.update(sha256_file(file_path).encode("ascii"))
            digest.update(b"\n")
    return digest.hexdigest()


def create_mock_game(game_path: Path) -> None:
    """Build a tiny fake Cyberpunk folder for tests.

    Refuses any path that is not under a ``test_out`` folder so this
    helper cannot be pointed at a real install by mistake.
    """
    game_path = Path(game_path)
    resolved = str(game_path.resolve()).replace("/", "\\").lower()
    if "test_out" not in resolved:
        raise GamePathError("Mock game folders must live under test_out.")
    if "steamlibrary" in resolved and "cyberpunk" in resolved:
        raise GamePathError("Refusing to build a mock inside a real game folder.")
    files = {
        "bin/x64/Cyberpunk2077.exe": b"FAKE_CYBERPUNK2077_EXE\n",
        "r6/config/inputUserMappings.xml": b"<mappings>vanilla</mappings>\n",
        "r6/cache/final.redscripts": b"VANILLA_REDSCRIPTS\n",
        "engine/config/base/general.ini": b"[General]\nvanilla=1\n",
        "archive/pc/content/basegame.archive": b"FAKE_BASEGAME_ARCHIVE\n",
    }
    for rel, data in files.items():
        dest = game_path.joinpath(*rel.split("/"))
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)


def norm_rel(rel) -> str:
    """Normalize a game-relative path to ``a\\b\\c`` and reject escapes."""
    text = str(rel).replace("/", "\\").strip()
    if text.startswith("\\\\") or (len(text) >= 2 and text[1] == ":"):
        raise ModEngineError(f"Unsafe path: {rel}")
    while text.startswith(".\\"):
        text = text[2:]
    text = text.lstrip("\\")
    parts = []
    for part in text.split("\\"):
        if part in ("", "."):
            continue
        if part == "..":
            raise ModEngineError(f"Unsafe path: {rel}")
        parts.append(part)
    if not parts:
        raise ModEngineError(f"Unsafe path: {rel}")
    return "\\".join(parts)


def norm_key(rel) -> str:
    """Case-insensitive key for a game-relative path (Windows rules)."""
    return norm_rel(rel).lower()


def join_under(root, rel) -> Path:
    """Join a stored ``a\\b\\c`` relative path under ``root``.

    ``state.json`` always stores Windows-style separators. Splitting on
    ``\\`` keeps backup, snapshot, and game joins correct on Linux CI
    as well as on Windows.
    """
    return Path(root).joinpath(*norm_rel(rel).split("\\"))


def _is_config_file(path: Path) -> bool:
    name = path.name.lower()
    if name in CONFIG_NAMES:
        return True
    if path.suffix.lower() in CONFIG_EXTS:
        return True
    return False


def _is_junk_dir(name: str) -> bool:
    return name.lower() in JUNK_DIRS or name.startswith(".")


def _is_junk_file(name: str) -> bool:
    return name.lower() in JUNK_FILES


def _copy_bytes(src: Path, dest: Path) -> None:
    """Copy file bytes without ``shutil.copy2``.

    Rollback uses this so a test can make ``shutil.copy2`` fail without
    also breaking the undo path.
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    with open(src, "rb") as source, open(dest, "wb") as target:
        shutil.copyfileobj(source, target)
    try:
        shutil.copystat(src, dest)
    except OSError:
        pass


def _inside(root: Path, candidate: Path) -> bool:
    root_abs = os.path.abspath(root)
    cand_abs = os.path.abspath(candidate)
    try:
        common = os.path.commonpath([root_abs, cand_abs])
    except ValueError:
        return False
    return os.path.normcase(common) == os.path.normcase(root_abs)


def _sanitize_mod_name(name: str) -> str:
    text = str(name).strip()
    if not text:
        raise ArchiveError("Mod name is empty.")
    # If the caller passed a file name, keep the stem only when it looks
    # like an archive. Folder names may contain dots (mod version text).
    bad = set('<>:"/\\|?*')
    cleaned = []
    for char in text:
        if char in bad or ord(char) < 32:
            cleaned.append("_")
        else:
            cleaned.append(char)
    out = "".join(cleaned).strip().rstrip(". ")
    if not out or out in {".", ".."}:
        raise ArchiveError("Mod name is not safe.")
    return out


def _default_meta(name: str) -> dict:
    return {
        "name": name,
        "version": "",
        "source": "",
        "source_url": "",
        "category": "",
        "notes": "",
        "restore_on_disable": [],
        "warnings": [],
    }


class _Journal:
    """Undo log for one enable. Steps run in reverse on failure."""

    def __init__(self) -> None:
        self._steps: list[tuple] = []

    def undo_unlink(self, path: Path) -> None:
        self._steps.append(("unlink", Path(path)))

    def undo_rmdir(self, path: Path) -> None:
        self._steps.append(("rmdir", Path(path)))

    def undo_restore(self, dest: Path, backup: Path) -> None:
        self._steps.append(("restore", Path(dest), Path(backup)))

    def undo_write_back(self, dest: Path, snapshot: Path | None) -> None:
        snap = None if snapshot is None else Path(snapshot)
        self._steps.append(("write_back", Path(dest), snap))

    def rollback(self) -> None:
        for step in reversed(self._steps):
            kind = step[0]
            try:
                if kind == "unlink":
                    path = step[1]
                    if path.is_file():
                        path.unlink()
                elif kind == "rmdir":
                    path = step[1]
                    if path.is_dir() and not any(path.iterdir()):
                        path.rmdir()
                elif kind == "restore":
                    dest, backup = step[1], step[2]
                    if backup.is_file():
                        _copy_bytes(backup, dest)
                elif kind == "write_back":
                    dest, snap = step[1], step[2]
                    if snap is None:
                        if dest.is_file():
                            dest.unlink()
                    elif snap.is_file():
                        _copy_bytes(snap, dest)
            except OSError:
                pass

    def commit(self) -> None:
        self._steps.clear()


class _Snap:
    """Copies files before a disable so the disable can be undone."""

    def __init__(self, base: Path) -> None:
        self.base = Path(base)
        if self.base.exists():
            shutil.rmtree(self.base)
        self.base.mkdir(parents=True)
        self.items: list[tuple[Path, str, bool, Path | None]] = []
        self._n = 0
        self._seen: set[tuple[str, str]] = set()
        self.dirs: list[tuple[Path, str]] = []

    def watch(self, root: Path, rel: str) -> None:
        rel = norm_rel(rel)
        key = (os.path.normcase(str(root)), rel.lower())
        if key in self._seen:
            return
        self._seen.add(key)
        target = join_under(root, rel)
        existed = target.is_file()
        snap_path = None
        if existed:
            self._n += 1
            snap_path = self.base / f"f{self._n}"
            _copy_bytes(target, snap_path)
        self.items.append((Path(root), rel, existed, snap_path))

    def watch_tree(self, root: Path, rel_dir: str) -> None:
        base = join_under(root, rel_dir)
        if not base.is_dir():
            return
        self.dirs.append((Path(root), norm_rel(rel_dir)))
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames.sort(key=str.lower)
            rel_here = norm_rel(Path(dirpath).relative_to(root))
            if norm_key(rel_here) != norm_key(rel_dir):
                self.dirs.append((Path(root), rel_here))
            for filename in filenames:
                file_path = Path(dirpath) / filename
                rel = norm_rel(file_path.relative_to(root))
                self.watch(root, rel)

    def restore(self) -> None:
        # Put directories back first so file copies have a home.
        for root, rel in self.dirs:
            path = join_under(root, rel)
            if not path.exists():
                try:
                    path.mkdir(parents=True, exist_ok=True)
                except OSError:
                    pass
        for root, rel, existed, snap_path in self.items:
            dest = join_under(root, rel)
            try:
                if existed and snap_path is not None and snap_path.is_file():
                    _copy_bytes(snap_path, dest)
                elif not existed and dest.is_file():
                    dest.unlink()
            except OSError:
                pass

    def discard(self) -> None:
        shutil.rmtree(self.base, ignore_errors=True)


STEAM_APP_ID = "1091500"
GOG_GAME_ID = "1423049311"
GAME_FOLDER_NAMES = ("Cyberpunk 2077", "Cyberpunk2077")


def game_folder_is_valid(path) -> bool:
    """True when ``path`` contains ``bin/x64/Cyberpunk2077.exe``."""
    if path is None:
        return False
    text = str(path).strip()
    if not text:
        return False
    try:
        return (Path(text) / GAME_EXE_REL).is_file()
    except OSError:
        return False


def parse_steam_libraryfolders(text: str) -> list[Path]:
    """Return library roots listed in a Steam ``libraryfolders.vdf`` file."""
    found: list[Path] = []
    seen: set[str] = set()

    def add(raw: str) -> None:
        cleaned = raw.replace("\\\\", "\\").strip()
        if not cleaned:
            return
        key = cleaned.lower()
        if key in seen:
            return
        seen.add(key)
        found.append(Path(cleaned))

    for match in re.finditer(r'"path"\s+"([^"]+)"', text, flags=re.IGNORECASE):
        add(match.group(1))
    # Older VDFs stored the library path as the value of a numeric key.
    for match in re.finditer(
        r'"\d+"\s+"((?:[A-Za-z]:|\\\\|/)[^"]+)"',
        text,
    ):
        add(match.group(1))
    return found


def _unique_paths(paths: list[Path]) -> list[Path]:
    out: list[Path] = []
    seen: set[str] = set()
    for path in paths:
        try:
            key = os.path.normcase(os.path.abspath(path))
        except OSError:
            key = os.path.normcase(str(path))
        if key in seen:
            continue
        seen.add(key)
        out.append(path)
    return out


def _registry_string(hive, subkey: str, name: str) -> str | None:
    if winreg is None:
        return None
    try:
        with winreg.OpenKey(hive, subkey) as handle:
            value, _kind = winreg.QueryValueEx(handle, name)
    except OSError:
        return None
    text = str(value).strip()
    return text or None


def default_steam_roots() -> list[Path]:
    """Steam install folders from the registry and common locations."""
    roots: list[Path] = []
    if winreg is not None:
        for hive, subkey, name in (
            (winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam", "SteamPath"),
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Valve\Steam", "InstallPath"),
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Valve\Steam", "InstallPath"),
        ):
            value = _registry_string(hive, subkey, name)
            if value:
                roots.append(Path(value))
    if os.name == "nt":
        program_x86 = os.environ.get("PROGRAMFILES(X86)") or r"C:\Program Files (x86)"
        program = os.environ.get("PROGRAMFILES") or r"C:\Program Files"
        roots.append(Path(program_x86) / "Steam")
        roots.append(Path(program) / "Steam")
    else:
        home = Path.home()
        roots.append(home / ".steam" / "steam")
        roots.append(home / ".local" / "share" / "Steam")
    return _unique_paths(roots)


def steam_library_roots(steam_roots: list[Path] | None = None) -> list[Path]:
    """Steam install folder plus every library in ``libraryfolders.vdf``."""
    libraries: list[Path] = []
    for steam_root in steam_roots if steam_roots is not None else default_steam_roots():
        libraries.append(Path(steam_root))
        for vdf in (
            Path(steam_root) / "steamapps" / "libraryfolders.vdf",
            Path(steam_root) / "config" / "libraryfolders.vdf",
        ):
            if not vdf.is_file():
                continue
            try:
                text = vdf.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            libraries.extend(parse_steam_libraryfolders(text))
    return _unique_paths(libraries)


def _gog_candidates_from_registry() -> list[Path]:
    found: list[Path] = []
    if winreg is None:
        return found
    for hive, subkey in (
        (winreg.HKEY_LOCAL_MACHINE, rf"SOFTWARE\WOW6432Node\GOG.com\Games\{GOG_GAME_ID}"),
        (winreg.HKEY_LOCAL_MACHINE, rf"SOFTWARE\GOG.com\Games\{GOG_GAME_ID}"),
    ):
        for name in ("path", "PATH", "exe"):
            value = _registry_string(hive, subkey, name)
            if not value:
                continue
            path = Path(value)
            if path.suffix.lower() == ".exe":
                # GOG sometimes stores the exe path.
                if path.parent.name.lower() == "x64" and path.parent.parent.name.lower() == "bin":
                    found.append(path.parent.parent.parent)
                else:
                    found.append(path.parent)
            else:
                found.append(path)
    return found


def default_gog_candidates() -> list[Path]:
    found = _gog_candidates_from_registry()
    if os.name == "nt":
        program_x86 = os.environ.get("PROGRAMFILES(X86)") or r"C:\Program Files (x86)"
        program = os.environ.get("PROGRAMFILES") or r"C:\Program Files"
        for base in (
            Path(program_x86) / "GOG Galaxy" / "Games",
            Path(program) / "GOG Galaxy" / "Games",
            Path(r"C:\GOG Games"),
            Path(program) / "GOG Games",
        ):
            for name in GAME_FOLDER_NAMES:
                found.append(base / name)
    return _unique_paths(found)


def default_epic_manifest_dirs() -> list[Path]:
    dirs: list[Path] = []
    if os.name == "nt":
        program_data = os.environ.get("PROGRAMDATA") or r"C:\ProgramData"
        dirs.append(Path(program_data) / "Epic" / "EpicGamesLauncher" / "Data" / "Manifests")
    return dirs


def epic_install_candidates(manifest_dirs: list[Path] | None = None) -> list[Path]:
    """Install folders recorded in Epic Games Launcher ``.item`` manifests."""
    found: list[Path] = []
    dirs = manifest_dirs if manifest_dirs is not None else default_epic_manifest_dirs()
    for folder in dirs:
        if not Path(folder).is_dir():
            continue
        try:
            items = list(Path(folder).glob("*.item"))
        except OSError:
            continue
        for item in items:
            try:
                data = json.loads(item.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError, UnicodeDecodeError):
                continue
            if not isinstance(data, dict):
                continue
            blob = " ".join(
                str(data.get(key) or "")
                for key in (
                    "DisplayName",
                    "AppName",
                    "MandatoryAppFolderName",
                    "InstallLocation",
                    "CatalogNamespace",
                )
            ).lower()
            if "cyberpunk" not in blob:
                continue
            location = str(data.get("InstallLocation") or "").strip()
            if location:
                found.append(Path(location))
    if os.name == "nt":
        program = os.environ.get("PROGRAMFILES") or r"C:\Program Files"
        for name in GAME_FOLDER_NAMES:
            found.append(Path(program) / "Epic Games" / name)
    return _unique_paths(found)


def detect_cyberpunk_install(
    *,
    steam_roots: list[Path] | None = None,
    gog_candidates: list[Path] | None = None,
    epic_manifest_dirs: list[Path] | None = None,
    extra_candidates: list[Path] | None = None,
) -> Path | None:
    """Find a Cyberpunk 2077 folder from Steam, GOG, and Epic locations.

    Returns the first folder that contains ``bin/x64/Cyberpunk2077.exe``.
    Optional arguments keep unit tests on a fake tree under ``test_out``.
    """
    candidates: list[Path] = []
    if extra_candidates:
        candidates.extend(Path(path) for path in extra_candidates)
    for library in steam_library_roots(steam_roots):
        for name in GAME_FOLDER_NAMES:
            candidates.append(library / "steamapps" / "common" / name)
            candidates.append(library / name)
    candidates.extend(
        Path(path) for path in (gog_candidates if gog_candidates is not None else default_gog_candidates())
    )
    candidates.extend(epic_install_candidates(epic_manifest_dirs))
    for candidate in _unique_paths(candidates):
        if game_folder_is_valid(candidate):
            return candidate
    return None


def read_saved_game_path(app_dir) -> str | None:
    """Return ``game_path`` from ``state.json`` when the user already saved one."""
    state_file = Path(app_dir) / "state.json"
    if not state_file.is_file():
        return None
    try:
        data = json.loads(state_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    saved = data.get("game_path")
    if saved is None:
        return None
    text = str(saved).strip()
    return text or None


def startup_game_path(app_dir) -> str:
    """Saved path if present, else an auto-detected install, else empty.

    An empty string means the window should ask the user to pick a folder.
    A saved path is kept even when that folder is missing right now, so a
    disconnected drive does not wipe the user's choice.
    """
    saved = read_saved_game_path(app_dir)
    if saved:
        return saved
    found = detect_cyberpunk_install()
    if found is not None:
        return str(found)
    return ""


class ModManager:
    """Stage mods and turn them on or off inside one game folder.

    Parameters
    ----------
    app_dir:
        Folder that holds ``mods``, ``configs``, ``backups``, ``state.json``
        and ``toggle_log.txt``.
    game_path:
        Cyberpunk 2077 root. Enable and disable refuse to run unless
        ``bin/x64/Cyberpunk2077.exe`` is in this folder. Importing a zip
        does not need the game folder to be valid.
    """

    def __init__(self, app_dir, game_path) -> None:
        self.app_dir = Path(app_dir)
        self.game_path = Path(game_path)
        self.mods_dir = self.app_dir / "mods"
        self.downloads_dir = self.app_dir / "downloads"
        self.configs_dir = self.app_dir / "configs"
        self.backups_dir = self.app_dir / "backups"
        self.state_path = self.app_dir / "state.json"
        self.log_path = self.app_dir / "toggle_log.txt"
        self.work_dir = self.app_dir / "_work"
        for folder in (
            self.mods_dir,
            self.downloads_dir,
            self.configs_dir,
            self.backups_dir,
            self.work_dir,
        ):
            folder.mkdir(parents=True, exist_ok=True)
        self.last_warnings: list[str] = []
        self._names_cache: list[str] | None = None
        self._staged_cache: dict[str, list[tuple[str, Path]]] | None = None
        self._owner_index: dict[str, str] | None = None
        self._enabled_keys: dict[str, set[str]] | None = None
        self._defer_save = False
        self.state = self._load_state()

    def _invalidate_staged_cache(self) -> None:
        self._names_cache = None
        self._staged_cache = None

    def _invalidate_owner_index(self) -> None:
        self._owner_index = None
        self._enabled_keys = None

    # ------------------------------------------------------------------
    # State, log, paths
    # ------------------------------------------------------------------

    def _load_state(self) -> dict:
        data = None
        if self.state_path.is_file():
            try:
                data = json.loads(self.state_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                self._log(f"state.json could not be read ({exc}). Starting fresh in memory.")
                data = None
        if not isinstance(data, dict):
            data = {}
        data.setdefault("app_version", APP_VERSION)
        data.setdefault("game_path", str(self.game_path))
        mods = data.get("mods")
        if not isinstance(mods, dict):
            mods = {}
        data["mods"] = mods
        self._invalidate_owner_index()
        return data

    def _save_state(self) -> None:
        """Write ``state.json`` by temp file + ``os.replace``."""
        if self._defer_save:
            return
        self.state["app_version"] = APP_VERSION
        self.state["game_path"] = str(self.game_path)
        payload = json.dumps(self.state, indent=2, ensure_ascii=False) + "\n"
        tmp = self.state_path.with_name(f".state.{os.getpid()}.tmp")
        try:
            tmp.write_text(payload, encoding="utf-8", newline="\n")
            os.replace(tmp, self.state_path)
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass

    def _log(self, message: str) -> None:
        stamp = datetime.now().isoformat(timespec="seconds")
        line = f"{stamp} {message}\n"
        try:
            with open(self.log_path, "a", encoding="utf-8", newline="\n") as handle:
                handle.write(line)
        except OSError:
            pass

    def set_game_path(self, game_path) -> None:
        """Point at a game folder and remember it in ``state.json``."""
        self.game_path = Path(game_path)
        self.state["game_path"] = str(self.game_path)
        self._save_state()
        self._log(f"game folder set to {self.game_path}")

    def game_is_valid(self) -> bool:
        """True when ``bin/x64/Cyberpunk2077.exe`` is in the game folder."""
        return (self.game_path / GAME_EXE_REL).is_file()

    def _require_game(self) -> None:
        if not self.game_is_valid():
            raise GamePathError(
                "Game not found here. The folder needs bin\\x64\\Cyberpunk2077.exe."
            )

    def _game_join(self, rel) -> Path:
        rel_str = norm_rel(rel)
        path = self.game_path.joinpath(*rel_str.split("\\"))
        if not _inside(self.game_path, path):
            raise ModEngineError(f"Path escapes the game folder: {rel}")
        return path

    def _assert_inside_game(self, path: Path) -> None:
        if not _inside(self.game_path, path):
            raise ModEngineError(f"Path escapes the game folder: {path}")

    def _mod_folder(self, name: str) -> Path:
        path = self.mods_dir / name
        if not _inside(self.mods_dir, path):
            raise ModEngineError(f"Mod name escapes the mods folder: {name}")
        return path

    # ------------------------------------------------------------------
    # Mod listing and metadata
    # ------------------------------------------------------------------

    def _mod_names(self) -> list[str]:
        if self._names_cache is not None:
            return list(self._names_cache)
        if not self.mods_dir.is_dir():
            self._names_cache = []
            return []
        names = []
        for child in self.mods_dir.iterdir():
            if child.is_dir() and not child.name.startswith("."):
                names.append(child.name)
        names.sort(key=str.lower)
        self._names_cache = names
        return list(names)

    def _existing_mod(self, name: str) -> str:
        raw = str(name).strip()
        for have in self._mod_names():
            if have.lower() == raw.lower():
                return have
        raise ModEngineError(f'No mod named "{raw}".')

    def _read_meta(self, name: str) -> dict:
        path = self._mod_folder(name) / "mod_meta.json"
        meta = _default_meta(name)
        if path.is_file():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                loaded = None
            if isinstance(loaded, dict):
                meta.update(loaded)
        meta["name"] = name
        if not isinstance(meta.get("warnings"), list):
            meta["warnings"] = []
        if not isinstance(meta.get("restore_on_disable"), list):
            meta["restore_on_disable"] = []
        return meta

    def _write_meta(self, folder: Path, meta: dict) -> None:
        path = folder / "mod_meta.json"
        path.write_text(
            json.dumps(meta, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
            newline="\n",
        )

    def is_enabled(self, name: str) -> bool:
        """True when state says this mod is currently deployed."""
        try:
            canonical = self._existing_mod(name)
        except ModEngineError:
            canonical = str(name)
        info = self.state.get("mods", {}).get(canonical) or {}
        return bool(info.get("enabled"))

    def _mod_files(self, name: str) -> list[tuple[str, Path]]:
        """Return ``(relative path, source file)`` for files we deploy.

        ``mod_meta.json`` is skipped. Paths are game-root relative.
        Results are cached until the staged-mod list is refreshed.
        """
        if self._staged_cache is not None and name in self._staged_cache:
            return list(self._staged_cache[name])
        root = self._mod_folder(name)
        found: list[tuple[str, Path]] = []
        if root.is_dir():
            for dirpath, dirnames, filenames in os.walk(root):
                dirnames[:] = [d for d in dirnames if not _is_junk_dir(d)]
                for filename in filenames:
                    if _is_junk_file(filename):
                        continue
                    src = Path(dirpath) / filename
                    rel = src.relative_to(root)
                    if rel.parts == ("mod_meta.json",):
                        continue
                    try:
                        rel_str = norm_rel(rel)
                    except ModEngineError:
                        continue
                    found.append((rel_str, src))
            found.sort(key=lambda item: item[0].lower())
        if self._staged_cache is None:
            self._staged_cache = {}
        self._staged_cache[name] = found
        return list(found)

    def _conflict_rel_paths(self, name: str) -> list[str]:
        """Relative paths used for conflict checks.

        Enabled mods reuse the deployed file list already stored in
        ``state.json``. Disabled mods (and old state entries with no
        deployed list) fall back to the staged folder, which is cached.
        """
        info = self.state.get("mods", {}).get(name) or {}
        deployed = info.get("deployed") if info.get("enabled") else None
        if isinstance(deployed, list) and deployed:
            paths: list[str] = []
            seen: set[str] = set()
            for entry in deployed:
                if not isinstance(entry, dict):
                    continue
                raw = entry.get("path")
                if not raw:
                    continue
                try:
                    rel = norm_rel(raw)
                    key = rel.lower()
                except ModEngineError:
                    continue
                if key in seen:
                    continue
                seen.add(key)
                paths.append(rel)
            if paths:
                return paths
        return [rel for rel, _src in self._mod_files(name)]

    def validate_mod(self, name: str) -> list[str]:
        """Return a list of problems. An empty list means the mod looks OK.

        Problems include: the mod is missing, it has no files, or a
        top-level folder is not one of the allowed game-root folders
        (archive, bin, r6, red4ext, engine, mods, tools).
        """
        problems: list[str] = []
        try:
            canonical = self._existing_mod(name)
        except ModEngineError:
            return [f'No mod named "{name}".']
        root = self._mod_folder(canonical)
        if not root.is_dir():
            return [f'No mod named "{name}".']
        files = self._mod_files(canonical)
        if not files:
            problems.append("no files")
        try:
            children = list(root.iterdir())
        except OSError as exc:
            problems.append(f"cannot read mod folder ({exc})")
            return problems
        for child in children:
            if child.name == "mod_meta.json":
                continue
            if _is_junk_file(child.name) or _is_junk_dir(child.name):
                continue
            if child.name.lower() not in ALLOWED_TOP_SET:
                kind = "folder" if child.is_dir() else "file"
                problems.append(
                    f"top-level {kind} not in the allowed game-root list: {child.name}"
                )
        for rel, _src in files:
            top = rel.split("\\", 1)[0]
            if top.lower() not in ALLOWED_TOP_SET:
                problems.append(f"top-level folder not in the allowed game-root list: {top}")
        # De-duplicate, keep order.
        unique: list[str] = []
        for item in problems:
            if item not in unique:
                unique.append(item)
        return unique

    def list_mods(self) -> list[dict]:
        """List staged mods.

        Each dict has: name, version, source, category, enabled, status
        (``Enabled``, ``Disabled``, or ``Conflict``), file_count, and
        conflicts_with (other mod names).

        A mod is ``Conflict`` when it is off but shares a file with a mod
        that is on, or when two mods that are both on share a file.
        """
        # Refresh may follow a manual drop into mods\, so rescan folders once.
        self._invalidate_staged_cache()
        sharing = self._sharing_map()
        rows = []
        for name in self._mod_names():
            meta = self._read_meta(name)
            enabled = self.is_enabled(name)
            others = sharing.get(name, set())
            active_others = set()
            for other in others:
                other_on = self.is_enabled(other)
                if enabled and other_on:
                    active_others.add(other)
                elif (not enabled) and other_on:
                    active_others.add(other)
            if active_others:
                status = "Conflict"
            elif enabled:
                status = "Enabled"
            else:
                status = "Disabled"
            rows.append(
                {
                    "name": name,
                    "version": str(meta.get("version") or ""),
                    "source": str(meta.get("source") or ""),
                    "category": str(meta.get("category") or ""),
                    "enabled": enabled,
                    "status": status,
                    "file_count": len(self._mod_files(name)),
                    "conflicts_with": sorted(active_others, key=str.lower),
                }
            )
        return rows

    def _sharing_map(self) -> dict[str, set[str]]:
        """Map each mod to other mods that deploy the same relative path."""
        owners: dict[str, list[str]] = {}
        for name in self._mod_names():
            seen_in_mod: set[str] = set()
            for rel in self._conflict_rel_paths(name):
                key = norm_key(rel)
                if key in seen_in_mod:
                    continue
                seen_in_mod.add(key)
                owners.setdefault(key, []).append(name)
        sharing: dict[str, set[str]] = {name: set() for name in self._mod_names()}
        for names in owners.values():
            unique = list(dict.fromkeys(names))
            if len(unique) < 2:
                continue
            for name in unique:
                for other in unique:
                    if other != name:
                        sharing.setdefault(name, set()).add(other)
        return sharing

    def conflicts(self, also=None) -> dict:
        """Return ``{path: [mod names]}`` for files claimed by 2+ mods.

        Only mods that are enabled are counted. ``also`` is an optional
        list of extra mod names to treat as about-to-be-enabled (used
        when checking a turn-on before it happens).

        Paths are compared without case, the Windows way.
        """
        active: set[str] = set()
        known = {name.lower(): name for name in self._mod_names()}
        for name in self._mod_names():
            if self.is_enabled(name):
                active.add(name)
        if also:
            extras = also
            if isinstance(also, dict):
                extras = [key for key, value in also.items() if value]
            for item in extras:
                canonical = known.get(str(item).lower())
                if canonical:
                    active.add(canonical)
        owners: dict[str, list[tuple[str, str]]] = {}
        for name in sorted(active, key=str.lower):
            seen_in_mod: set[str] = set()
            for rel in self._conflict_rel_paths(name):
                key = norm_key(rel)
                if key in seen_in_mod:
                    continue
                seen_in_mod.add(key)
                owners.setdefault(key, []).append((name, rel))
        result: dict[str, list[str]] = {}
        for items in owners.values():
            names: list[str] = []
            display = items[0][1]
            for name, _rel in items:
                if name not in names:
                    names.append(name)
            if len(names) >= 2:
                result[display] = names
        return result

    def _format_conflicts(self, conf: dict) -> str:
        bits = ["These mods use the same file. Turn one of them off."]
        for path, names in conf.items():
            bits.append(f"{path}: {', '.join(names)}")
        return " ".join(bits)

    # ------------------------------------------------------------------
    # Import
    # ------------------------------------------------------------------

    def import_archive(self, archive_path, mod_name: str | None = None, meta: dict | None = None) -> str:
        """Unpack an archive into ``mods/<mod_name>/``.

        Detects the game root inside the archive (the shallowest folder
        that contains ``bin``, ``r6``, ``red4ext``, ``archive``, ``engine``,
        ``mods``, or ``tools``). A zip that wraps everything in one extra
        folder is handled. A zip that only holds loose ``*.archive`` /
        ``*.xl`` files is placed under ``archive/pc/mod/``.

        ``mod_meta.json`` is written from ``meta`` merged onto the defaults.
        Re-import replaces the staged files only when the mod is off.

        Returns the mod name. Warnings (for example a fomod installer)
        are stored on ``self.last_warnings`` and in the log.
        """
        archive = Path(archive_path)
        if not archive.is_file():
            raise ArchiveError(f"Cannot find archive: {archive}")
        if mod_name is None or str(mod_name).strip() == "":
            mod_name = archive.stem
        name = _sanitize_mod_name(str(mod_name))
        self.last_warnings = []

        existing = None
        for have in self._mod_names():
            if have.lower() == name.lower():
                existing = have
                break
        if existing and self.is_enabled(existing):
            raise ModEngineError(
                f'Turn off "{existing}" before importing it again.'
            )
        if existing:
            name = existing

        work_parent = self.work_dir / "import"
        work_parent.mkdir(parents=True, exist_ok=True)
        tmp = Path(tempfile.mkdtemp(prefix="import_", dir=str(work_parent)))
        try:
            raw = tmp / "raw"
            raw.mkdir()
            self._extract_archive(archive, raw)
            warnings = self._collect_warnings(raw)
            stage = tmp / "stage"
            stage.mkdir()
            self._build_stage(raw, stage, warnings)
            if not any(stage.rglob("*")):
                raise ArchiveError("Could not find game folders in this zip")
            files_found = [p for p in stage.rglob("*") if p.is_file()]
            if not files_found:
                raise ArchiveError("Could not find game folders in this zip")
            self.last_warnings = list(warnings)
            for warning in warnings:
                self._log(f'import "{name}": {warning}')
            self._swap_in_stage(name, stage, meta, warnings)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        self._invalidate_staged_cache()
        self._log(f'import "{name}" from {archive.name}')
        return name

    def _swap_in_stage(self, name: str, stage: Path, meta: dict | None, warnings: list[str]) -> None:
        incoming = self.mods_dir / f".{name}.incoming"
        if incoming.exists():
            shutil.rmtree(incoming)
        shutil.copytree(stage, incoming)
        merged = _default_meta(name)
        old_folder = self._mod_folder(name)
        if old_folder.is_dir():
            old_meta_path = old_folder / "mod_meta.json"
            if old_meta_path.is_file():
                try:
                    old_meta = json.loads(old_meta_path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    old_meta = None
                if isinstance(old_meta, dict):
                    merged.update(old_meta)
        if meta:
            for key, value in meta.items():
                if value is not None:
                    merged[key] = value
        merged["name"] = name
        warn_list = list(merged.get("warnings") or [])
        if not isinstance(warn_list, list):
            warn_list = [str(warn_list)]
        for warning in warnings:
            if warning not in warn_list:
                warn_list.append(warning)
        merged["warnings"] = warn_list
        if not isinstance(merged.get("restore_on_disable"), list):
            merged["restore_on_disable"] = []
        self._write_meta(incoming, merged)

        dest = self._mod_folder(name)
        if dest.exists():
            if self.is_enabled(name):
                shutil.rmtree(incoming, ignore_errors=True)
                raise ModEngineError(f'Turn off "{name}" before importing it again.')
            backup = self.mods_dir / f".{name}.previous"
            if backup.exists():
                shutil.rmtree(backup)
            dest.rename(backup)
            try:
                incoming.rename(dest)
            except OSError:
                backup.rename(dest)
                raise
            shutil.rmtree(backup, ignore_errors=True)
        else:
            incoming.rename(dest)

    def _extract_archive(self, archive: Path, dest: Path) -> None:
        ext = archive.suffix.lower()
        if ext == ".zip":
            self._extract_zip(archive, dest)
        elif ext in {".7z", ".rar"}:
            self._extract_with_7zip(archive, dest)
        else:
            raise ArchiveError(
                f"Cannot open {archive.name}. Use a .zip file, or a .7z / .rar if 7-Zip is installed."
            )
        self._reject_escaped_files(dest)

    def _extract_zip(self, archive: Path, dest: Path) -> None:
        try:
            zf = zipfile.ZipFile(archive)
        except zipfile.BadZipFile as exc:
            raise ArchiveError(f"{archive.name} is not a valid zip file.") from exc
        with zf:
            # Check every name before writing anything.
            planned = []
            for info in zf.infolist():
                target = self._safe_member_path(dest, info.filename)
                planned.append((info, target))
            for info, target in planned:
                raw = info.filename.replace("\\", "/")
                if target == dest or raw.endswith("/") or info.is_dir():
                    if target != dest:
                        target.mkdir(parents=True, exist_ok=True)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info, "r") as source, open(target, "wb") as handle:
                    shutil.copyfileobj(source, handle)

    def _extract_with_7zip(self, archive: Path, dest: Path) -> None:
        exe = find_7zip()
        if not exe:
            # Exact wording is part of the tool's contract.
            raise ArchiveError("7z not supported, please unzip it first")
        dest.mkdir(parents=True, exist_ok=True)
        flags = 0
        if os.name == "nt":
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            proc = subprocess.run(
                [exe, "x", "-y", f"-o{dest}", str(archive)],
                capture_output=True,
                text=True,
                creationflags=flags,
            )
        except OSError as exc:
            raise ArchiveError("7z not supported, please unzip it first") from exc
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip().splitlines()
            tail = detail[-1] if detail else "7-Zip failed"
            raise ArchiveError(
                f"7-Zip could not open {archive.name}. {tail}. You can unzip it yourself and import the .zip."
            )

    def _safe_member_path(self, dest: Path, filename: str) -> Path:
        raw = str(filename).replace("\\", "/")
        if raw.startswith("/") or (len(raw) >= 2 and raw[1] == ":"):
            raise ArchiveError(
                f"Unsafe path in this zip (zip-slip). Nothing was imported: {filename}"
            )
        parts = []
        for part in raw.split("/"):
            if part in ("", "."):
                continue
            if part == "..":
                raise ArchiveError(
                    f"Unsafe path in this zip (zip-slip). Nothing was imported: {filename}"
                )
            parts.append(part)
        target = dest.joinpath(*parts) if parts else dest
        if not _inside(dest, target):
            raise ArchiveError(
                f"Unsafe path in this zip (zip-slip). Nothing was imported: {filename}"
            )
        return target

    def _reject_escaped_files(self, dest: Path) -> None:
        dest_abs = os.path.abspath(dest)
        for dirpath, dirnames, filenames in os.walk(dest):
            for filename in filenames:
                path = Path(dirpath) / filename
                if not _inside(dest, path):
                    raise ArchiveError(
                        f"Unsafe path in this zip (zip-slip). Nothing was imported: {path}"
                    )
            # Also reject a directory that climbed out.
            if os.path.normcase(os.path.abspath(dirpath)) != os.path.normcase(dest_abs):
                if not _inside(dest, Path(dirpath)):
                    raise ArchiveError(
                        "Unsafe path in this zip (zip-slip). Nothing was imported."
                    )

    def _collect_warnings(self, root: Path) -> list[str]:
        warnings: list[str] = []
        for dirpath, dirnames, filenames in os.walk(root):
            for dirname in dirnames:
                if dirname.lower() == "fomod":
                    if FOMOD_WARNING not in warnings:
                        warnings.append(FOMOD_WARNING)
            for filename in filenames:
                if filename.lower() == ".ds_store":
                    continue
        return warnings

    def _build_stage(self, extracted: Path, stage: Path, warnings: list[str]) -> None:
        game_root = self._find_game_root(extracted)
        if game_root is not None:
            self._copy_allowed_tree(game_root, stage, warnings)
            if any(p.is_file() for p in stage.rglob("*")):
                return
            # Markers were empty. Fall through to the loose-archive rule
            # only when the archive really is just .archive / .xl files.
        loose, others = self._collect_loose(extracted)
        if loose and not others:
            dest_dir = stage / "archive" / "pc" / "mod"
            dest_dir.mkdir(parents=True, exist_ok=True)
            used: set[str] = set()
            for src in loose:
                filename = src.name
                if filename.lower() in used:
                    filename = f"{src.parent.name}_{src.name}"
                used.add(filename.lower())
                shutil.copy2(src, dest_dir / filename)
            return
        raise ArchiveError("Could not find game folders in this zip")

    def _find_game_root(self, extracted: Path) -> Path | None:
        """Shallowest folder that directly contains a real game-root marker."""
        candidates: list[tuple[int, int, Path]] = []
        for dirpath, dirnames, _filenames in os.walk(extracted):
            # Do not walk into junk. A __MACOSX/bin folder must not win.
            kept = []
            marker_dirs = []
            for dirname in list(dirnames):
                if _is_junk_dir(dirname):
                    continue
                kept.append(dirname)
                if dirname.lower() in GAME_ROOT_MARKERS:
                    child = Path(dirpath) / dirname
                    if self._dir_has_real_files(child):
                        marker_dirs.append(dirname)
            dirnames[:] = kept
            if not marker_dirs:
                continue
            rel = Path(dirpath).relative_to(extracted)
            depth = 0 if str(rel) == "." else len(rel.parts)
            candidates.append((depth, -len(marker_dirs), Path(dirpath)))
        if not candidates:
            return None
        candidates.sort(key=lambda item: (item[0], item[1], str(item[2]).lower()))
        return candidates[0][2]

    def _dir_has_real_files(self, path: Path) -> bool:
        for dirpath, dirnames, filenames in os.walk(path):
            dirnames[:] = [d for d in dirnames if not _is_junk_dir(d)]
            for filename in filenames:
                if not _is_junk_file(filename) and filename != "mod_meta.json":
                    return True
        return False

    def _copy_allowed_tree(self, game_root: Path, stage: Path, warnings: list[str]) -> None:
        try:
            children = list(game_root.iterdir())
        except OSError as exc:
            raise ArchiveError(f"Could not read the archive ({exc}).") from exc
        for child in children:
            if _is_junk_dir(child.name) or _is_junk_file(child.name):
                continue
            if child.name == "mod_meta.json":
                continue
            if child.is_dir() and child.name.lower() in ALLOWED_TOP_SET:
                self._copy_filtered(child, stage / child.name)
            elif child.is_file() and child.suffix.lower() in {".archive", ".xl"}:
                dest = stage / "archive" / "pc" / "mod" / child.name
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(child, dest)
            else:
                note = f"skipped {child.name}"
                if note not in warnings:
                    warnings.append(note)

    def _copy_filtered(self, src: Path, dest: Path) -> None:
        for dirpath, dirnames, filenames in os.walk(src):
            dirnames[:] = [d for d in dirnames if not _is_junk_dir(d)]
            rel = Path(dirpath).relative_to(src)
            target_dir = dest if str(rel) == "." else dest.joinpath(*rel.parts)
            for filename in filenames:
                if _is_junk_file(filename) or filename == "mod_meta.json":
                    continue
                target_dir.mkdir(parents=True, exist_ok=True)
                shutil.copy2(Path(dirpath) / filename, target_dir / filename)

    def _collect_loose(self, extracted: Path) -> tuple[list[Path], list[Path]]:
        loose: list[Path] = []
        others: list[Path] = []
        doc_names = {"readme", "license", "licence", "changelog"}
        for dirpath, dirnames, filenames in os.walk(extracted):
            dirnames[:] = [d for d in dirnames if not _is_junk_dir(d)]
            for filename in filenames:
                if _is_junk_file(filename):
                    continue
                path = Path(dirpath) / filename
                suffix = path.suffix.lower()
                stem = path.stem.lower()
                if suffix in {".archive", ".xl"}:
                    loose.append(path)
                elif suffix in {".txt", ".md", ".url"} and (
                    stem in doc_names or stem.startswith("readme")
                ):
                    continue
                else:
                    others.append(path)
        return loose, others

    # ------------------------------------------------------------------
    # Enable / disable
    # ------------------------------------------------------------------

    def enable(self, name: str, force: bool = False, skip_conflict_check: bool = False) -> str:
        """Copy one mod into the game.

        Refuses when another enabled mod already deploys the same path,
        unless ``force`` is True. The v0.1 window never forces.
        ``skip_conflict_check`` is used by :meth:`apply` after one bulk
        conflict scan, so turning on hundreds of mods does not rescan
        every staged folder for each mod.

        An existing game file that this tool does not already track is
        backed up under ``backups/<mod>/`` before it is replaced.

        If a copy fails part way, files already placed by this call are
        removed and backups are put back.
        """
        self._require_game()
        name = self._existing_mod(name)
        if self.is_enabled(name):
            self._log(f'enable "{name}": already on')
            return name
        problems = self.validate_mod(name)
        if problems:
            raise ModEngineError(f'Cannot turn on "{name}". ' + " ".join(problems))
        files = self._mod_files(name)
        if not files:
            raise ModEngineError(f'Cannot turn on "{name}". It has no files.')
        if not force and not skip_conflict_check:
            conf = self.conflicts(also=[name])
            mine = {path: names for path, names in conf.items() if name in names}
            if mine:
                raise ConflictError(self._format_conflicts(mine))

        journal = _Journal()
        created: list[str] = []
        created_keys: set[str] = set()
        deployed: list[dict] = []
        old_entry = self.state.get("mods", {}).get(name)
        try:
            for rel, src in files:
                target = self._game_join(rel)
                self._assert_inside_game(target)
                self._ensure_dirs(target.parent, created, created_keys, journal)
                backup_rel = None
                backup_path = None
                if target.exists():
                    if target.is_dir():
                        raise ModEngineError(
                            f'Cannot turn on "{name}". A folder is in the way of {rel}.'
                        )
                    owner = self._owner_of(rel)
                    if owner and owner.lower() != name.lower() and not force:
                        raise ConflictError(
                            f'Cannot turn on "{name}". "{owner}" already uses {rel}.'
                        )
                    backup_path = join_under(self.backups_dir / name, rel)
                    if not _inside(self.backups_dir, backup_path):
                        raise ModEngineError(f"Unsafe backup path: {rel}")
                    backup_path.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(target, backup_path)
                    journal.undo_unlink(backup_path)
                    backup_rel = rel
                try:
                    shutil.copy2(src, target)
                except Exception:
                    # copy2 may have left a partial or replaced file.
                    if backup_path is not None and backup_path.is_file():
                        _copy_bytes(backup_path, target)
                    elif backup_path is None and target.is_file():
                        try:
                            target.unlink()
                        except OSError:
                            pass
                    raise
                digest = sha256_file(target)
                if backup_path is not None:
                    journal.undo_restore(target, backup_path)
                else:
                    journal.undo_unlink(target)
                deployed.append(
                    {"path": rel, "sha256": digest, "backup": backup_rel}
                )
            restored = self._restore_saved_configs(name, created, created_keys, journal)
            now = datetime.now().isoformat(timespec="seconds")
            self.state.setdefault("mods", {})[name] = {
                "enabled": True,
                "deployed": deployed,
                "created_dirs": created,
                "enabled_at": now,
            }
            self._save_state()
            self._consume_configs(name, restored)
            journal.commit()
            self._index_enabled_mod(name)
            self._log(f'enable "{name}": {len(deployed)} files on')
            return name
        except ModEngineError:
            journal.rollback()
            self._restore_state_entry(name, old_entry)
            self._invalidate_owner_index()
            self._log(f'enable "{name}": failed, rolled back')
            raise
        except Exception as exc:
            journal.rollback()
            self._restore_state_entry(name, old_entry)
            self._invalidate_owner_index()
            self._log(
                f'enable "{name}": failed, rolled back\n{traceback.format_exc()}'
            )
            raise ModEngineError(
                f'Could not turn on "{name}". The game folder was put back. '
                "Details are in toggle_log.txt."
            ) from exc

    def _restore_state_entry(self, name: str, old_entry) -> None:
        if old_entry is None:
            self.state.get("mods", {}).pop(name, None)
        else:
            self.state.setdefault("mods", {})[name] = old_entry

    def _rebuild_owner_index(self) -> None:
        """Index deployed paths from ``state.json`` for O(1) owner lookups."""
        owner_index: dict[str, str] = {}
        enabled_keys: dict[str, set[str]] = {}
        for name, info in self.state.get("mods", {}).items():
            if not isinstance(info, dict) or not info.get("enabled"):
                continue
            keys: set[str] = set()
            for entry in info.get("deployed") or []:
                if not isinstance(entry, dict):
                    continue
                try:
                    key = norm_key(entry.get("path", ""))
                except ModEngineError:
                    continue
                keys.add(key)
                owner_index[key] = name
            enabled_keys[name] = keys
        self._owner_index = owner_index
        self._enabled_keys = enabled_keys

    def _ensure_owner_index(self) -> None:
        if self._owner_index is None or self._enabled_keys is None:
            self._rebuild_owner_index()

    def _index_enabled_mod(self, name: str) -> None:
        """Add one enabled mod to the owner index without a full rebuild."""
        if self._owner_index is None or self._enabled_keys is None:
            return
        info = self.state.get("mods", {}).get(name) or {}
        keys: set[str] = set()
        for entry in info.get("deployed") or []:
            if not isinstance(entry, dict):
                continue
            try:
                key = norm_key(entry.get("path", ""))
            except ModEngineError:
                continue
            keys.add(key)
            self._owner_index[key] = name
        self._enabled_keys[name] = keys

    def _unindex_mod(self, name: str) -> None:
        """Drop one mod from the owner index without a full rebuild."""
        if self._owner_index is None or self._enabled_keys is None:
            return
        keys = self._enabled_keys.pop(name, set())
        for key in keys:
            if self._owner_index.get(key) == name:
                del self._owner_index[key]

    def _owner_of(self, rel: str) -> str | None:
        self._ensure_owner_index()
        try:
            key = norm_key(rel)
        except ModEngineError:
            return None
        assert self._owner_index is not None
        return self._owner_index.get(key)

    def _other_enabled_file_keys(self, name: str) -> set[str]:
        """Paths deployed by enabled mods other than ``name``.

        Keys are ``norm_key`` values. The mod being turned on or off is
        left out, even if its state entry is still marked enabled.
        """
        self._ensure_owner_index()
        skip = str(name).lower()
        keys: set[str] = set()
        assert self._enabled_keys is not None
        for other, owned in self._enabled_keys.items():
            if str(other).lower() == skip:
                continue
            keys.update(owned)
        return keys

    def _folder_key_is_shared(self, key: str, other_keys: set[str]) -> bool:
        """True when ``key`` must not be scanned as one mod's own folder.

        Hard-coded roots (red4ext, red4ext\\plugins, archive\\pc\\mod, and
        the rest of SHARED_SCAN_DIRS) are always shared. A folder is also
        shared when another enabled mod deployed a file inside it, or when
        it is an ancestor of a folder that mod deployed into.
        """
        if not key or key in SHARED_SCAN_DIRS:
            return True
        prefix = key + "\\"
        for owned in other_keys:
            if owned == key or owned.startswith(prefix):
                return True
        return False

    def _folder_is_shared(self, rel_dir: str, other_keys: set[str]) -> bool:
        try:
            key = norm_key(rel_dir)
        except ModEngineError:
            return True
        return self._folder_key_is_shared(key, other_keys)

    def _dir_holds_other_enabled(self, folder: Path, other_keys: set[str]) -> bool:
        """True when an enabled mod other than the one we are changing owns a file here."""
        try:
            rel = folder.relative_to(self.game_path)
            key = norm_key(rel)
        except (ValueError, ModEngineError):
            return True
        if not key:
            return True
        prefix = key + "\\"
        for owned in other_keys:
            if owned == key or owned.startswith(prefix):
                return True
        return False

    def _private_root_of_file(self, rel: str, other_keys: set[str]) -> str | None:
        """Highest private folder that contains ``rel``, if it has one.

        A file that lives directly in a shared folder (red4ext\\config.ini)
        has no private root. A file in red4ext\\plugins\\ACU\\ does.
        """
        try:
            key = norm_key(rel)
        except ModEngineError:
            return None
        if "\\" not in key:
            return None
        root = None
        parts: list[str] = []
        for part in key.split("\\")[:-1]:
            parts.append(part)
            folder = "\\".join(parts)
            if self._folder_key_is_shared(folder, other_keys):
                root = None
                continue
            if root is None:
                root = folder
        return root

    def _saved_file_is_own(
        self,
        key: str,
        own_keys: set[str],
        private_roots: list[str],
    ) -> bool:
        """True when a saved config path belongs to this mod.

        Staged files count. So do extra files under a private folder of
        this mod (a settings file the game wrote next to the mod). Files
        parked by the v0.2 shared-folder bug do not.
        """
        if key in own_keys:
            return True
        for root in private_roots:
            if key.startswith(root + "\\"):
                return True
        return False

    def _blocked_extra_park(self, key: str, deployed_keys: dict) -> bool:
        """True for loose files sitting directly in red4ext\\logs or r6\\cache."""
        if key in deployed_keys:
            return False
        parent = key.rsplit("\\", 1)[0] if "\\" in key else ""
        return parent in DIRECT_PARK_BLOCK

    def _ensure_dirs(
        self,
        directory: Path,
        created: list[str],
        created_keys: set[str],
        journal: _Journal,
    ) -> None:
        directory = Path(directory)
        if directory == Path(self.game_path) or os.path.normcase(
            os.path.abspath(directory)
        ) == os.path.normcase(os.path.abspath(self.game_path)):
            return
        self._assert_inside_game(directory)
        try:
            rel = directory.relative_to(self.game_path)
        except ValueError as exc:
            raise ModEngineError(f"Path escapes the game folder: {directory}") from exc
        current = self.game_path
        for part in rel.parts:
            current = current / part
            if current.exists():
                if not current.is_dir():
                    raise ModEngineError(
                        f"A file is in the way of folder {current.relative_to(self.game_path)}."
                    )
                continue
            current.mkdir()
            rel_str = norm_rel(current.relative_to(self.game_path))
            key = norm_key(rel_str)
            if key not in created_keys:
                created_keys.add(key)
                created.append(rel_str)
            journal.undo_rmdir(current)

    def _snapshot_file(self, path: Path) -> Path:
        snap_dir = self.work_dir / "snap"
        snap_dir.mkdir(parents=True, exist_ok=True)
        handle = tempfile.NamedTemporaryFile(prefix="snap_", dir=str(snap_dir), delete=False)
        handle.close()
        snap = Path(handle.name)
        _copy_bytes(path, snap)
        return snap

    def _restore_saved_configs(
        self,
        name: str,
        created: list[str],
        created_keys: set[str],
        journal: _Journal,
    ) -> list[Path]:
        """Copy saved settings back over the game, after the mod files.

        ``_generated`` (logs) and ``_changed`` (non-settings edits) stay
        in the configs folder. They are not put back into the game.
        Returns the config files that were copied, so they can be removed
        after a successful enable.

        A file owned by another enabled mod is left alone. A saved file
        that is not this mod's own file (for example a copy the v0.2
        disable bug parked under this mod) is skipped too.
        """
        root = self.configs_dir / name
        restored: list[Path] = []
        if not root.is_dir():
            return restored
        other_keys = self._other_enabled_file_keys(name)
        own_keys: set[str] = set()
        private_roots: list[str] = []
        seen_roots: set[str] = set()
        for rel, _src in self._mod_files(name):
            try:
                own_keys.add(norm_key(rel))
            except ModEngineError:
                continue
            private = self._private_root_of_file(rel, other_keys)
            if private and private not in seen_roots:
                seen_roots.add(private)
                private_roots.append(private)
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in CONFIG_BUCKETS]
            for filename in list(filenames):
                src = Path(dirpath) / filename
                rel = src.relative_to(root)
                try:
                    rel_str = norm_rel(rel)
                    key = norm_key(rel_str)
                except ModEngineError:
                    continue
                if key in other_keys:
                    self._log(
                        f'enable "{name}": skipped saved file {rel_str} '
                        "(another mod is using it)"
                    )
                    continue
                if not self._saved_file_is_own(key, own_keys, private_roots):
                    self._log(
                        f'enable "{name}": skipped saved file {rel_str} '
                        "(not this mod's file)"
                    )
                    continue
                dest = self._game_join(rel_str)
                self._assert_inside_game(dest)
                self._ensure_dirs(dest.parent, created, created_keys, journal)
                if dest.exists() and dest.is_file():
                    snap = self._snapshot_file(dest)
                    journal.undo_write_back(dest, snap)
                else:
                    journal.undo_write_back(dest, None)
                shutil.copy2(src, dest)
                restored.append(src)
        return restored

    def _consume_configs(self, name: str, restored_files: list[Path]) -> None:
        """Remove settings we just put back. Leave ``_generated`` / ``_changed``."""
        for path in restored_files:
            try:
                if path.is_file():
                    path.unlink()
            except OSError as exc:
                self._log(f'enable "{name}": could not clear saved config {path} ({exc})')
        root = self.configs_dir / name
        if not root.is_dir():
            return
        dirs: list[Path] = []
        for dirpath, dirnames, _filenames in os.walk(root):
            # Do not prune inside the parking folders.
            if CONFIG_BUCKETS.intersection(Path(dirpath).relative_to(root).parts):
                dirnames[:] = []
                continue
            dirnames[:] = [d for d in dirnames]
            dirs.append(Path(dirpath))
        for folder in sorted(dirs, key=lambda p: len(p.parts), reverse=True):
            if folder == root:
                continue
            try:
                folder.rmdir()
            except OSError:
                pass
        try:
            root.rmdir()
        except OSError:
            pass

    def disable(self, name: str) -> str:
        """Take one mod back out of the game.

        Order of work:

        (a) Save this mod's own settings. A deployed file whose bytes
            changed is kept when it looks like settings. New settings and
            logs are kept only from a folder that belongs to this mod
            alone. Shared folders (red4ext, archive\\pc\\mod, and the
            other common roots) are not scanned. A file deployed by
            another mod that is still on is never moved or copied away.
        (b) Delete only the files this mod deployed. If another enabled
            mod deploys that same path, the file stays in the game. A
            changed file that is not settings is saved under
            ``configs/<mod>/_changed`` first.
        (c) Put ``backups/<mod>/`` files back, unless that path belongs
            to another enabled mod.
        (d) Apply ``restore_on_disable`` pairs from ``mod_meta.json``
            (redscript's script-cache ``.bk`` file), unless the source or
            the target belongs to another enabled mod.
        (e) Remove folders this enable created, deepest first, and only
            with ``rmdir`` when they are truly empty. A shared folder that
            still holds another enabled mod is left in place. Empty
            parents of files we removed are removed the same way, so a
            shared folder can disappear once the last mod that used it
            is turned off.

        If a step fails, files this call changed are put back.
        """
        self._require_game()
        name = self._existing_mod(name)
        if not self.is_enabled(name):
            self._log(f'disable "{name}": already off')
            return name
        info = self.state.get("mods", {}).get(name) or {}
        old_state = json.loads(json.dumps(self.state))
        snap = _Snap(self.work_dir / f"disable_{name}")
        try:
            self._watch_for_disable(snap, name, info)
            self._disable_body(name, info)
            self._save_state()
            snap.discard()
            self._unindex_mod(name)
            self._log(f'disable "{name}": off')
            return name
        except ModEngineError:
            self.state = old_state
            snap.restore()
            self._invalidate_owner_index()
            self._log(f'disable "{name}": failed, rolled back')
            raise
        except Exception as exc:
            self.state = old_state
            snap.restore()
            self._invalidate_owner_index()
            self._log(
                f'disable "{name}": failed, rolled back\n{traceback.format_exc()}'
            )
            raise ModEngineError(
                f'Could not turn off "{name}". The game folder was put back. '
                "Details are in toggle_log.txt."
            ) from exc

    def _watch_for_disable(self, snap: _Snap, name: str, info: dict) -> None:
        for entry in info.get("deployed") or []:
            try:
                snap.watch(self.game_path, entry["path"])
            except ModEngineError:
                continue
            if entry.get("backup"):
                snap.watch(self.backups_dir / name, entry["backup"])
        for rel_dir in info.get("created_dirs") or []:
            try:
                snap.watch_tree(self.game_path, rel_dir)
            except ModEngineError:
                continue
        meta = self._read_meta(name)
        for pair in meta.get("restore_on_disable") or []:
            if not isinstance(pair, (list, tuple)) or len(pair) != 2:
                continue
            for rel in pair:
                try:
                    path = self._game_join(rel)
                except ModEngineError:
                    continue
                if path.is_file():
                    snap.watch(self.game_path, rel)
                else:
                    # Watch as "did not exist" so a file we create is removed
                    # if we have to undo.
                    snap.watch(self.game_path, rel)

    def _disable_body(self, name: str, info: dict) -> None:
        meta = self._read_meta(name)
        deployed = list(info.get("deployed") or [])
        created = list(info.get("created_dirs") or [])
        deployed_keys = {}
        for entry in deployed:
            try:
                deployed_keys[norm_key(entry["path"])] = entry
            except ModEngineError:
                continue
        other_keys = self._other_enabled_file_keys(name)

        # (a) Keep this mod's own settings before anything is deleted.
        removed = self._park_user_files(
            name, deployed, created, deployed_keys, other_keys
        )

        # (b) Remove only files we deployed. Leave a path another enabled
        # mod also deploys.
        for entry in deployed:
            try:
                rel_key = norm_key(entry["path"])
                target = self._game_join(entry["path"])
            except ModEngineError:
                continue
            if rel_key in other_keys:
                self._log(
                    f'disable "{name}": left {entry["path"]} in the game '
                    "(another mod still uses it)"
                )
                continue
            self._assert_inside_game(target)
            if not target.is_file():
                continue
            try:
                current = sha256_file(target)
            except OSError:
                current = None
            changed = current != entry.get("sha256")
            if changed and not _is_config_file(target):
                parked = self._park_file(
                    name, entry["path"], target, "_changed", other_keys=other_keys
                )
                if parked is None:
                    continue
            target.unlink()
            removed.append(entry["path"])

        # (c) Put vanilla / user backups back.
        for entry in deployed:
            backup_rel = entry.get("backup")
            if not backup_rel:
                continue
            try:
                if norm_key(entry["path"]) in other_keys:
                    self._log(
                        f'disable "{name}": did not restore backup over '
                        f'{entry["path"]} (another mod still uses it)'
                    )
                    continue
                backup_path = (self.backups_dir / name).joinpath(
                    *norm_rel(backup_rel).split("\\")
                )
                dest = self._game_join(entry["path"])
            except ModEngineError:
                continue
            if not backup_path.is_file():
                self._log(f'disable "{name}": backup missing for {entry["path"]}')
                continue
            if not _inside(self.backups_dir, backup_path):
                raise ModEngineError(f"Unsafe backup path: {backup_rel}")
            self._assert_inside_game(dest)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(backup_path, dest)
            backup_path.unlink()
        self._prune_empty_dirs(self.backups_dir / name)

        # (d) restore_on_disable pairs (redscript cache .bk and similar).
        for pair in meta.get("restore_on_disable") or []:
            if not isinstance(pair, (list, tuple)) or len(pair) != 2:
                self._log(f'disable "{name}": skipped a bad restore_on_disable pair')
                continue
            backup_rel, target_rel = pair[0], pair[1]
            try:
                src_key = norm_key(backup_rel)
                dest_key = norm_key(target_rel)
                src = self._game_join(backup_rel)
                dest = self._game_join(target_rel)
            except ModEngineError as exc:
                self._log(f'disable "{name}": restore skipped ({exc})')
                continue
            if src_key in other_keys or dest_key in other_keys:
                self._log(
                    f'disable "{name}": skipped restore_on_disable for {target_rel} '
                    "(another mod still uses it)"
                )
                continue
            self._assert_inside_game(src)
            self._assert_inside_game(dest)
            if not src.is_file():
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            if dest.exists() and dest.is_file():
                dest.unlink()
            shutil.move(str(src), str(dest))
            self._log(
                f'disable "{name}": restore_on_disable moved {backup_rel} over {target_rel}'
            )

        # (e) Empty folders we created, deepest first. Also empty folders
        # the game made inside those, which did not exist before enable.
        # rmdir only: a folder that still has files (or another enabled
        # mod's deployed path) stays.
        self._remove_created_dirs(created, other_keys)
        self._prune_empty_parents(removed, other_keys)

        self.state.setdefault("mods", {})[name] = {
            "enabled": False,
            "deployed": [],
            "created_dirs": [],
            "enabled_at": None,
        }

    def _park_user_files(
        self,
        name: str,
        deployed: list[dict],
        created: list[str],
        deployed_keys: dict,
        other_keys: set[str],
    ) -> list[str]:
        """Save this mod's own changed settings and private-folder extras.

        Returns game-relative paths that were removed from the game so
        empty parents can be cleaned up. Shared folders are not walked.
        """
        removed: list[str] = []
        for entry in deployed:
            try:
                rel_key = norm_key(entry["path"])
                target = self._game_join(entry["path"])
            except ModEngineError:
                continue
            if rel_key in other_keys:
                continue
            if not target.is_file():
                continue
            try:
                current = sha256_file(target)
            except OSError:
                continue
            if current == entry.get("sha256"):
                continue
            if _is_config_file(target):
                self._park_file(
                    name, entry["path"], target, None, other_keys=other_keys
                )

        seen = set(deployed_keys)
        for rel_dir in created:
            if self._folder_is_shared(rel_dir, other_keys):
                continue
            try:
                base = self._game_join(rel_dir)
            except ModEngineError:
                continue
            if not base.is_dir():
                continue
            extras: list[Path] = []
            for dirpath, dirnames, filenames in os.walk(base):
                kept_names: list[str] = []
                for dirname in dirnames:
                    if _is_junk_dir(dirname):
                        continue
                    child = Path(dirpath) / dirname
                    try:
                        child_rel = norm_rel(child.relative_to(self.game_path))
                    except (ModEngineError, ValueError):
                        continue
                    if self._folder_is_shared(child_rel, other_keys):
                        continue
                    kept_names.append(dirname)
                dirnames[:] = kept_names
                for filename in filenames:
                    extras.append(Path(dirpath) / filename)
            for file_path in extras:
                if not file_path.is_file():
                    continue
                try:
                    rel = norm_rel(file_path.relative_to(self.game_path))
                except (ModEngineError, ValueError):
                    continue
                key = norm_key(rel)
                if key in seen or key in other_keys:
                    continue
                if self._blocked_extra_park(key, deployed_keys):
                    continue
                seen.add(key)
                self._assert_inside_game(file_path)
                if not self._is_under_created(rel, created):
                    continue
                if _is_config_file(file_path):
                    parked = self._park_file(
                        name, rel, file_path, None, other_keys=other_keys
                    )
                    if parked is None:
                        continue
                    file_path.unlink()
                    removed.append(rel)
                else:
                    parked = self._park_file(
                        name,
                        rel,
                        file_path,
                        "_generated",
                        move=True,
                        other_keys=other_keys,
                    )
                    if parked is not None:
                        removed.append(rel)
        return removed

    def _is_under_created(self, rel: str, created: list[str]) -> bool:
        key = norm_key(rel)
        for rel_dir in created:
            try:
                prefix = norm_key(rel_dir)
            except ModEngineError:
                continue
            if key == prefix or key.startswith(prefix + "\\"):
                return True
        return False

    def _park_file(
        self,
        name: str,
        rel: str,
        src: Path,
        bucket: str | None,
        move: bool = False,
        other_keys: set[str] | None = None,
    ) -> Path | None:
        """Copy or move ``src`` under configs/<mod>/.

        Returns None without touching ``src`` when another enabled mod
        owns this path. Callers must not delete the game file in that case.
        """
        rel_str = norm_rel(rel)
        if other_keys is not None and norm_key(rel_str) in other_keys:
            self._log(
                f'disable "{name}": left {rel_str} in the game '
                "(another mod still uses it)"
            )
            return None
        parts = rel_str.split("\\")
        dest_root = self.configs_dir / name
        if bucket:
            dest_root = dest_root / bucket
        dest = dest_root.joinpath(*parts)
        if not _inside(self.configs_dir, dest):
            raise ModEngineError(f"Unsafe config path: {rel}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.exists():
            dest.unlink()
        if move:
            shutil.move(str(src), str(dest))
        else:
            shutil.copy2(src, dest)
        return dest

    def _remove_created_dirs(self, created: list[str], other_keys: set[str] | None = None) -> None:
        """Remove empty folders this mod created. ``rmdir`` only, never ``rmtree``."""
        if other_keys is None:
            other_keys = set()
        bases: list[Path] = []
        for rel in created:
            try:
                path = self._game_join(rel)
            except ModEngineError:
                continue
            self._assert_inside_game(path)
            if path.is_dir():
                bases.append(path)
        all_dirs: list[Path] = []
        seen: set[str] = set()
        for base in bases:
            for dirpath, _dirnames, _filenames in os.walk(base):
                folder = Path(dirpath)
                key = os.path.normcase(str(folder))
                if key in seen:
                    continue
                seen.add(key)
                all_dirs.append(folder)
        game_key = os.path.normcase(os.path.abspath(self.game_path))
        all_dirs.sort(key=lambda p: len(p.parts), reverse=True)
        for folder in all_dirs:
            if os.path.normcase(os.path.abspath(folder)) == game_key:
                continue
            self._assert_inside_game(folder)
            # Only folders under a directory this mod created.
            if not any(_inside(base, folder) for base in bases):
                continue
            if self._dir_holds_other_enabled(folder, other_keys):
                continue
            try:
                folder.rmdir()
            except OSError:
                pass

    def _prune_empty_parents(self, rels: list[str], other_keys: set[str]) -> None:
        """``rmdir`` empty parents of files we removed.

        Stops at the game root, at a folder that is not empty, and at a
        folder that still holds another enabled mod's files. This cleans
        a shared folder after the last mod that used it is turned off,
        even when an earlier mod was the one that created it.
        """
        game_key = os.path.normcase(os.path.abspath(self.game_path))
        for rel in rels:
            try:
                path = self._game_join(rel)
            except ModEngineError:
                continue
            if path.exists():
                continue
            parent = path.parent
            while True:
                parent_key = os.path.normcase(os.path.abspath(parent))
                if parent_key == game_key:
                    break
                if not _inside(self.game_path, parent):
                    break
                # A deeper cleanup may already have removed this folder.
                # Keep walking so an empty shared parent still goes away.
                if not parent.exists():
                    parent = parent.parent
                    continue
                if not parent.is_dir():
                    break
                if self._dir_holds_other_enabled(parent, other_keys):
                    break
                self._assert_inside_game(parent)
                try:
                    parent.rmdir()
                except OSError:
                    break
                parent = parent.parent

    def _prune_empty_dirs(self, root: Path) -> None:
        if not root.is_dir():
            return
        dirs: list[Path] = []
        for dirpath, _dirnames, _filenames in os.walk(root):
            dirs.append(Path(dirpath))
        dirs.sort(key=lambda p: len(p.parts), reverse=True)
        for folder in dirs:
            if folder == root.parent:
                continue
            try:
                folder.rmdir()
            except OSError:
                pass

    def verify(self, name: str) -> list[str]:
        """Return deployed files that are missing or whose bytes changed.

        An empty list means every file this mod put in the game is still
        there and still matches the recorded SHA-256. Settings copied back
        on top of a mod file count as changed, which is expected.
        """
        self._require_game()
        name = self._existing_mod(name)
        info = self.state.get("mods", {}).get(name) or {}
        problems: list[str] = []
        if not info.get("enabled"):
            return problems
        for entry in info.get("deployed") or []:
            rel = entry.get("path")
            try:
                target = self._game_join(rel)
            except ModEngineError as exc:
                problems.append(str(exc))
                continue
            if not target.is_file():
                problems.append(f"missing: {rel}")
                continue
            try:
                digest = sha256_file(target)
            except OSError as exc:
                problems.append(f"missing: {rel} ({exc})")
                continue
            if digest != entry.get("sha256"):
                problems.append(f"changed: {rel}")
        return problems

    def apply(self, changes: dict) -> dict:
        """Turn mods on and off to match ``changes``.

        ``changes`` maps a mod name to ``True`` (on) or ``False`` (off).
        Mods left out of the dict stay as they are. Mods are turned off
        first, then turned on. If the final set would write the same file
        from two mods, nothing is changed and ``ConflictError`` is raised.

        Returns a dict with ``turned_on`` and ``turned_off`` name lists.
        """
        self._require_game()
        if not isinstance(changes, dict):
            raise ModEngineError("Pass a dict of mod name to true or false.")
        known = {name.lower(): name for name in self._mod_names()}
        normalized: dict[str, bool] = {}
        for key, value in changes.items():
            canonical = known.get(str(key).lower())
            if not canonical:
                raise ModEngineError(f'No mod named "{key}".')
            normalized[canonical] = bool(value)

        final_on: list[str] = []
        for name in self._mod_names():
            if name in normalized:
                want = normalized[name]
            else:
                want = self.is_enabled(name)
            if want:
                final_on.append(name)

        conf = self._conflict_among(final_on)
        if conf:
            raise ConflictError(self._format_conflicts(conf))
        for name in final_on:
            if self.is_enabled(name):
                continue
            problems = self.validate_mod(name)
            if problems:
                raise ModEngineError(f'Cannot turn on "{name}". ' + " ".join(problems))

        turned_off: list[str] = []
        turned_on: list[str] = []
        self._defer_save = True
        try:
            for name in self._mod_names():
                want = normalized[name] if name in normalized else self.is_enabled(name)
                if self.is_enabled(name) and not want:
                    self.disable(name)
                    turned_off.append(name)
            for name in self._mod_names():
                want = normalized[name] if name in normalized else self.is_enabled(name)
                if want and not self.is_enabled(name):
                    # Bulk conflict scan already ran against the final on-set.
                    self.enable(name, skip_conflict_check=True)
                    turned_on.append(name)
        except Exception:
            self._defer_save = False
            self._save_state()
            raise
        self._defer_save = False
        self._save_state()
        self._log(
            f"apply: on {len(turned_on)}, off {len(turned_off)}"
        )
        return {"turned_on": turned_on, "turned_off": turned_off}

    def set_enabled_many(self, changes: dict) -> dict:
        """Turn each named mod on or off. Same as :meth:`apply`."""
        return self.apply(changes)

    def _conflict_among(self, names: list[str]) -> dict:
        owners: dict[str, list[tuple[str, str]]] = {}
        active = []
        known = {name.lower(): name for name in self._mod_names()}
        for name in names:
            canonical = known.get(str(name).lower())
            if canonical and canonical not in active:
                active.append(canonical)
        for name in active:
            seen: set[str] = set()
            for rel in self._conflict_rel_paths(name):
                key = norm_key(rel)
                if key in seen:
                    continue
                seen.add(key)
                owners.setdefault(key, []).append((name, rel))
        result = {}
        for items in owners.values():
            mods: list[str] = []
            display = items[0][1]
            for name, _rel in items:
                if name not in mods:
                    mods.append(name)
            if len(mods) >= 2:
                result[display] = mods
        return result

    def enable_all(self) -> dict:
        """Turn every staged mod on. Refuses if two of them share a file."""
        changes = {name: True for name in self._mod_names()}
        return self.apply(changes)

    def disable_all(self) -> dict:
        """Turn every mod off. This is the clean-game action."""
        changes = {name: False for name in self._mod_names()}
        return self.apply(changes)
