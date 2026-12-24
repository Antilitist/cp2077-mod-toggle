# Cyberpunk 2077 Mod Toggle

A simple on/off switch for Cyberpunk 2077 mods. Stage a zip, tick the mods you want, then apply. Turning a mod off puts the game files back.

By Antilitist and the Grok Bot crew.

## Features

- Turn staged mods on or off without a full mod manager
- Import `.zip` files from the window
- Stage a folder of downloads from the command line
- Detect two mods that write the same game file
- Back up any original game file a mod replaces, and restore it when the mod goes off
- Keep a mod's own settings while it is off, and put them back when it goes on
- Leave files that still belong to other enabled mods
- Launch the game from the window
- Find a Steam, GOG, or Epic install on Windows, or let you pick the folder

## Requirements

- Windows
- Cyberpunk 2077
- Python 3.10 or newer, with tkinter (the official Windows installer includes it)
- 7-Zip only if you import `.7z` or `.rar` files. `.zip` works with Python alone

No pip packages are required.

## Quick start

1. Install Python 3.10 or newer from [python.org](https://www.python.org/downloads/). Tick **Add python.exe to PATH**.
2. Download or clone this repository.
3. Double-click `Cyberpunk Mod Toggle.bat`.
4. If the game folder is empty or wrong, click **Browse...** and pick the folder that contains `bin\x64\Cyberpunk2077.exe`.
5. Click **Import Zip(s)...**, tick the mods you want, then click **Apply Changes**.

The window title shows the app version.

## Game folder

On first start the tool looks for Cyberpunk 2077 in this order:

1. The `game_path` already saved in `state.json`
2. Steam libraries from `libraryfolders.vdf`, including the usual Steam install folder
3. Common GOG install locations and the GOG registry path
4. Epic Games Launcher manifests and the usual Epic folder

If nothing is found, the path box stays empty and the folder picker opens. A saved path is kept even when that drive is unplugged.

The label turns green when `bin\x64\Cyberpunk2077.exe` is in the chosen folder.

## GUI

- **Search mods** filters the list.
- Click a row, press Space, or double-click to mark a mod on `[X]` or off `[ ]`.
- Orange **Not applied yet** means the mark changed and the game is untouched.
- **Apply Changes** copies files on and takes files off. Close the game first.
- **Enable All** / **Disable All (Clean Game)** mark every mod, then ask whether to apply now.
- **Refresh** reloads the staged mods folder.
- **Open Mods Folder** opens `mods\`.
- **Launch CP2077** starts the game through Steam, or the exe if Steam cannot. If you have unapplied marks, it asks first. If the game is already running, it says so and does not start a second copy.

Colors:

- Green: on in the game
- Grey: off
- Red: conflict with another mod
- Orange: marked, not applied yet

## Command line

Stage every zip listed in `downloads\downloads_manifest.json`:

```bat
py -3 stage_downloads.py
```

The manifest is a JSON list. Each row needs `name`, `file`, and `sha256`. Optional fields: `version`, `url`, `category`.

```json
[
  {
    "name": "redscript",
    "version": "0.5.27",
    "file": "redscript.zip",
    "url": "https://example.invalid/redscript",
    "sha256": "…",
    "category": "script"
  }
]
```

Staging does not turn mods on and does not touch the game folder. Safe to run twice.

Run the tests (they use fake games under `test_out\`):

```bat
py -3 -m unittest
```

## How toggling works

Each imported mod is unpacked into `mods\<name>\`. Files must land in `archive`, `bin`, `r6`, `red4ext`, `engine`, `mods`, or `tools`.

**Apply Changes** turns marked-off mods off first, then turns marked-on mods on.

When a mod goes **on**:

1. If a game file is already there and this tool is not already tracking it, that file is copied to `backups\<mod>\`.
2. The mod files are copied into the game.
3. Settings saved the last time this mod was off are copied back.

When a mod goes **off**:

1. Changed settings that belong to this mod are saved under `configs\<mod>\`.
2. Only the files this mod deployed are removed. A file another enabled mod still uses stays in the game.
3. Backups of replaced game files are put back.
4. Empty folders this mod created are removed when nothing else is using them.

Shared folders such as `red4ext` and `red4ext\plugins` stay while other enabled mods still have files there.

`state.json` records what is on, which files were deployed, and the game folder. v0.3 state files still load.

## Conflicts

Two mods conflict when they would write the same game path. Paths are compared without regard to case.

The tool will not turn the second mod on until the first is off. A disabled mod that shares a file with an enabled mod is shown in red.

## Folders next to the tool

| Folder | What it holds |
| --- | --- |
| `mods\` | Staged mods, ready to turn on |
| `downloads\` | Zip files and `downloads_manifest.json` |
| `configs\` | Settings kept while a mod is off |
| `backups\` | Original game files a mod replaced |
| `test_out\` | Fake games used by the tests |

## FAQ

**Does this download mods?**  
No. Import zips you already have.

**Do I need Vortex, MO2, or 7-Zip?**  
No. 7-Zip is only needed for `.7z` and `.rar`.

**What about FOMOD installers?**  
They are not run. The tool warns you to check the files.

**Can I close the game from this tool?**  
No. Close Cyberpunk 2077 yourself before Apply Changes.

**What happens to redscript?**  
The game rewrites the script cache while redscript is on. Turning redscript off puts the original cache back when that restore pair is in the mod metadata. `stage_downloads.py` adds that pair for a mod named `redscript`.

**Will this work with an old `state.json`?**  
Yes. v0.3 state files stay valid.

**Where did my settings go?**  
Look in `configs\<mod>\`. They return the next time that mod is turned on.

## License

MIT. See [LICENSE](LICENSE).
