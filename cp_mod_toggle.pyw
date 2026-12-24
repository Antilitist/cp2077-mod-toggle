"""Cyberpunk 2077 Mod Toggle window.

Plain, roomy on/off list for mods. Nothing is copied into the game
until you press Apply Changes. Tracebacks go to toggle_log.txt, not
into the window.
"""

from __future__ import annotations

import os
import subprocess
import traceback
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from pathlib import Path

from mod_engine import APP_VERSION, ModEngineError, ModManager, startup_game_path


APP_DIR = Path(__file__).resolve().parent
NO_GAME_PLACEHOLDER = APP_DIR / "_no_game_"

FONT = ("Segoe UI", 12)
FONT_BOLD = ("Segoe UI", 12, "bold")
FONT_HEADER = ("Segoe UI", 22, "bold")
BG = "#f7f3e8"
FG = "#1a1a1a"
GREEN = "#1b7f3a"
RED = "#c62828"
ORANGE = "#e65100"
GREY = "#666666"


STEAM_RUN_URI = "steam://rungameid/1091500"
NOT_FOUND_MESSAGE = (
    "Game not found here. The folder needs bin\\x64\\Cyberpunk2077.exe."
)
ALREADY_RUNNING_MESSAGE = "Cyberpunk 2077 is already running."
PENDING_LAUNCH_MESSAGE = "You have unapplied mod changes. Launch anyway?"
CANCEL_LAUNCH_MESSAGE = "Launch cancelled. Click Apply Changes first."
LAUNCHING_MESSAGE = "Launching Cyberpunk 2077..."


def game_exe_path(game_folder) -> Path:
    """Path of Cyberpunk2077.exe inside a game folder. Does not launch it."""
    return Path(game_folder) / "bin" / "x64" / "Cyberpunk2077.exe"


def plan_launch(game_folder, is_running: bool, has_pending: bool) -> tuple[str, str]:
    """Choose what Launch should do. No tkinter and no process is started.

    Returns ``(action, message)``. ``action`` is ``error``, ``running``,
    ``confirm``, or ``launch``.
    """
    if not game_exe_path(game_folder).is_file():
        return "error", NOT_FOUND_MESSAGE
    if is_running:
        return "running", ALREADY_RUNNING_MESSAGE
    if has_pending:
        return "confirm", PENDING_LAUNCH_MESSAGE
    return "launch", LAUNCHING_MESSAGE


def launch_game(game_folder, startfile=None, popen=None) -> tuple[bool, str, str]:
    """Start the game through Steam, then the exe if Steam cannot.

    ``startfile`` and ``popen`` are injected so callers can pass fakes.
    When they are left out, the real ``os.startfile`` and ``subprocess.Popen``
    are looked up at call time. Returns ``(ok, method, message)``.
    ``method`` is ``steam``, ``exe``, or ``failed``. This never kills a process.
    """
    if startfile is None:
        startfile = getattr(os, "startfile", None)
    if popen is None:
        popen = subprocess.Popen

    steam_problem = "os.startfile missing"
    if startfile is not None:
        try:
            startfile(STEAM_RUN_URI)
            return True, "steam", LAUNCHING_MESSAGE
        except Exception as exc:
            steam_problem = str(exc) or exc.__class__.__name__

    exe = game_exe_path(game_folder)
    try:
        popen([str(exe)], cwd=str(exe.parent))
    except Exception as exc:
        game_problem = str(exc) or exc.__class__.__name__
        return (
            False,
            "failed",
            "Could not launch Cyberpunk 2077. "
            f"Steam failed ({steam_problem}). Game failed ({game_problem}).",
        )
    return True, "exe", LAUNCHING_MESSAGE


def game_is_running() -> bool:
    """True when Cyberpunk2077.exe is in the task list. Never kills it."""
    flags = 0
    if os.name == "nt":
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        result = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq Cyberpunk2077.exe", "/NH"],
            capture_output=True,
            text=True,
            timeout=20,
            creationflags=flags,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return "cyberpunk2077.exe" in (result.stdout or "").lower()


class ModToggleApp(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title(f"Cyberpunk 2077 Mod Toggle v{APP_VERSION}")
        self.configure(bg=BG)
        self.geometry("980x680")
        self.minsize(820, 520)

        saved_path = startup_game_path(APP_DIR)
        manager_path = saved_path if saved_path else str(NO_GAME_PLACEHOLDER)

        self.mm = ModManager(APP_DIR, manager_path)
        self.path_var = tk.StringVar(value=saved_path)
        self.search_var = tk.StringVar(value="")
        self.pending: dict[str, bool] = {}
        self.mods: list[dict] = []

        self._build()
        self.reload(keep_pending=False)
        self.update_game_label()
        if not saved_path:
            self.set_status("Pick the Cyberpunk 2077 folder. Use Browse...")
            self.after(200, self.browse)

    def _build(self) -> None:
        self.columnconfigure(0, weight=1)
        self.rowconfigure(3, weight=1)

        header = tk.Label(
            self,
            text=f"Cyberpunk 2077 Mod Toggle  v{APP_VERSION}",
            font=FONT_HEADER,
            bg=BG,
            fg=FG,
            anchor="w",
        )
        header.grid(row=0, column=0, sticky="ew", padx=16, pady=(14, 8))

        path_row = tk.Frame(self, bg=BG)
        path_row.grid(row=1, column=0, sticky="ew", padx=16, pady=4)
        path_row.columnconfigure(1, weight=1)
        tk.Label(path_row, text="Game folder:", font=FONT, bg=BG, fg=FG).grid(
            row=0, column=0, padx=(0, 8)
        )
        entry = tk.Entry(path_row, textvariable=self.path_var, font=FONT)
        entry.grid(row=0, column=1, sticky="ew", ipady=4)
        entry.bind("<KeyRelease>", lambda _e: self.update_game_label())
        entry.bind("<FocusOut>", lambda _e: self._remember_path())
        tk.Button(
            path_row,
            text="Browse...",
            font=FONT,
            command=self.browse,
            padx=10,
            pady=4,
        ).grid(row=0, column=2, padx=8)
        self.game_label = tk.Label(path_row, text="", font=FONT_BOLD, bg=BG)
        self.game_label.grid(row=0, column=3, padx=(4, 0))

        search_row = tk.Frame(self, bg=BG)
        search_row.grid(row=2, column=0, sticky="ew", padx=16, pady=(8, 4))
        search_row.columnconfigure(1, weight=1)
        tk.Label(search_row, text="Search mods:", font=FONT, bg=BG, fg=FG).grid(
            row=0, column=0, padx=(0, 8)
        )
        search = tk.Entry(search_row, textvariable=self.search_var, font=FONT)
        search.grid(row=0, column=1, sticky="ew", ipady=4)
        search.bind("<KeyRelease>", lambda _e: self.refresh_tree())

        style = ttk.Style(self)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure("Mods.Treeview", font=FONT, rowheight=34, background="#fffdf8")
        style.configure("Mods.Treeview.Heading", font=FONT_BOLD)

        tree_frame = tk.Frame(self, bg=BG)
        tree_frame.grid(row=3, column=0, sticky="nsew", padx=16, pady=8)
        tree_frame.rowconfigure(0, weight=1)
        tree_frame.columnconfigure(0, weight=1)
        columns = ("on", "name", "version", "source", "status")
        self.tree = ttk.Treeview(
            tree_frame,
            columns=columns,
            show="headings",
            style="Mods.Treeview",
            selectmode="browse",
        )
        self.tree.heading("on", text="On")
        self.tree.heading("name", text="Mod name")
        self.tree.heading("version", text="Version")
        self.tree.heading("source", text="Source")
        self.tree.heading("status", text="Status")
        self.tree.column("on", width=70, anchor="center", stretch=False)
        self.tree.column("name", width=320, anchor="w")
        self.tree.column("version", width=110, anchor="w")
        self.tree.column("source", width=140, anchor="w")
        self.tree.column("status", width=160, anchor="w")
        self.tree.tag_configure("enabled", foreground=GREEN)
        self.tree.tag_configure("disabled", foreground=GREY)
        self.tree.tag_configure("conflict", foreground=RED)
        self.tree.tag_configure("pending", foreground=ORANGE)
        scroll = ttk.Scrollbar(tree_frame, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        scroll.grid(row=0, column=1, sticky="ns")
        self._click_job = None
        self.tree.bind("<Button-1>", self._on_click)
        self.tree.bind("<Double-1>", self._on_double)
        self.tree.bind("<space>", self._on_space)
        self.tree.bind("<Return>", self._on_space)

        buttons = tk.Frame(self, bg=BG)
        buttons.grid(row=4, column=0, sticky="ew", padx=12, pady=6)
        labels = [
            ("Import Zip(s)...", self.import_zips),
            ("Enable All", self.enable_all),
            ("Disable All (Clean Game)", self.disable_all),
            ("Apply Changes", self.apply_changes),
            ("Refresh", self.on_refresh),
            ("Open Mods Folder", self.open_mods_folder),
        ]
        for text, command in labels:
            tk.Button(
                buttons,
                text=text,
                font=FONT,
                command=command,
                padx=10,
                pady=6,
            ).pack(side="left", padx=4, pady=4)
        tk.Button(
            buttons,
            text="Launch CP2077",
            font=FONT_BOLD,
            command=self._on_launch_game,
            padx=12,
            pady=6,
            bg=GREEN,
            fg="white",
            activebackground="#166432",
            activeforeground="white",
        ).pack(side="left", padx=4, pady=4)

        self.status = tk.Label(
            self,
            text="Ready.",
            font=FONT,
            bg="#efe8d6",
            fg=FG,
            anchor="w",
            padx=12,
            pady=8,
        )
        self.status.grid(row=5, column=0, sticky="ew")

    def set_status(self, text: str) -> None:
        self.status.configure(text=text)

    def update_game_label(self) -> None:
        folder = Path(self.path_var.get().strip())
        exe = folder / "bin" / "x64" / "Cyberpunk2077.exe"
        if exe.is_file():
            self.game_label.configure(text="Game found", fg=GREEN)
        else:
            self.game_label.configure(text="Game not found here", fg=RED)

    def _remember_path(self) -> None:
        text = self.path_var.get().strip()
        if not text:
            return
        if Path(text) != self.mm.game_path:
            try:
                self.mm.set_game_path(text)
            except ModEngineError as exc:
                self._show_error(exc)
        self.update_game_label()

    def browse(self) -> None:
        start = self.path_var.get().strip()
        initial = start if start and Path(start).is_dir() else None
        chosen = filedialog.askdirectory(initialdir=initial)
        if not chosen:
            return
        self.path_var.set(chosen)
        self._remember_path()

    def reload(self, keep_pending: bool) -> None:
        try:
            self.mm.state = self.mm._load_state()
            self.mods = self.mm.list_mods()
        except ModEngineError as exc:
            self._show_error(exc)
            return
        names = {mod["name"] for mod in self.mods}
        if not keep_pending:
            self.pending = {mod["name"]: bool(mod["enabled"]) for mod in self.mods}
        else:
            for mod in self.mods:
                self.pending.setdefault(mod["name"], bool(mod["enabled"]))
            for key in list(self.pending):
                if key not in names:
                    del self.pending[key]
        self.refresh_tree()

    def refresh_tree(self) -> None:
        query = self.search_var.get().strip().lower()
        for item in self.tree.get_children():
            self.tree.delete(item)
        for mod in self.mods:
            blob = " ".join(
                [
                    mod["name"],
                    mod.get("version") or "",
                    mod.get("source") or "",
                    mod.get("category") or "",
                ]
            ).lower()
            if query and query not in blob:
                continue
            desired = self.pending.get(mod["name"], bool(mod["enabled"]))
            actual = bool(mod["enabled"])
            if desired != actual:
                status = "Not applied yet"
                tag = "pending"
            elif mod["status"] == "Conflict":
                status = "Conflict"
                tag = "conflict"
            elif actual:
                status = "Enabled"
                tag = "enabled"
            else:
                status = "Disabled"
                tag = "disabled"
            mark = "[X]" if desired else "[ ]"
            self.tree.insert(
                "",
                "end",
                iid=mod["name"],
                values=(mark, mod["name"], mod.get("version") or "", mod.get("source") or "", status),
                tags=(tag,),
            )

    def _row_at(self, event) -> str:
        if self.tree.identify("region", event.x, event.y) not in {"cell", "tree"}:
            return ""
        return self.tree.identify_row(event.y)

    def _on_click(self, event) -> None:
        row = self._row_at(event)
        if not row:
            return
        # A double-click sends two presses. Wait briefly so it flips once.
        if self._click_job is not None:
            self.after_cancel(self._click_job)
            self._click_job = None
            return
        self._click_job = self.after(220, lambda name=row: self._toggle_from_click(name))

    def _toggle_from_click(self, name: str) -> None:
        self._click_job = None
        self.toggle(name)

    def _on_double(self, event) -> str:
        if self._click_job is not None:
            self.after_cancel(self._click_job)
            self._click_job = None
        row = self._row_at(event)
        if row:
            self.toggle(row)
        return "break"

    def _on_space(self, event) -> str:
        row = self.tree.focus()
        if row:
            self.toggle(row)
        return "break"

    def toggle(self, name: str) -> None:
        if name not in self.pending:
            return
        self.pending[name] = not self.pending[name]
        self.refresh_tree()
        self.set_status("Change is waiting. Press Apply Changes when you are ready.")

    def _diff(self) -> tuple[list[str], list[str]]:
        turn_on = []
        turn_off = []
        actual = {mod["name"]: bool(mod["enabled"]) for mod in self.mods}
        for name, desired in self.pending.items():
            if name not in actual:
                continue
            if desired and not actual[name]:
                turn_on.append(name)
            elif actual[name] and not desired:
                turn_off.append(name)
        return turn_on, turn_off

    def enable_all(self) -> None:
        for mod in self.mods:
            self.pending[mod["name"]] = True
        self.refresh_tree()
        if messagebox.askyesno("Enable All", "Apply now?"):
            self.apply_changes()
        else:
            self.set_status("All mods are marked ON. Not applied yet.")

    def disable_all(self) -> None:
        for mod in self.mods:
            self.pending[mod["name"]] = False
        self.refresh_tree()
        if messagebox.askyesno("Disable All", "Apply now?"):
            self.apply_changes()
        else:
            self.set_status("All mods are marked OFF. Not applied yet.")

    def apply_changes(self) -> None:
        self._remember_path()
        self.update_game_label()
        if not self.mm.game_is_valid():
            self._show_error(
                "Game not found here. Pick the folder that contains bin\\x64\\Cyberpunk2077.exe."
            )
            return
        turn_on, turn_off = self._diff()
        if not turn_on and not turn_off:
            self.set_status("Nothing to change.")
            messagebox.showinfo("Apply Changes", "Nothing to change.")
            return
        if game_is_running():
            self._show_error(
                "Cyberpunk 2077 is running. Close the game, then press Apply Changes. "
                "This tool will not close the game for you."
            )
            return
        question = f"Turn ON: {len(turn_on)} mods, Turn OFF: {len(turn_off)} mods. Go?"
        if not messagebox.askyesno("Apply Changes", question):
            self.set_status("Cancelled. No changes.")
            return
        changes = {name: self.pending[name] for name in list(turn_on) + list(turn_off)}
        try:
            self.mm.apply(changes)
        except ModEngineError as exc:
            self._show_error(exc)
            self.reload(keep_pending=True)
            return
        except Exception as exc:  # noqa: BLE001 - show plain text, log the rest
            self._log_unexpected(exc)
            self._show_error(
                "Something went wrong. The game folder was left as safe as possible. "
                "Details are in toggle_log.txt."
            )
            self.reload(keep_pending=True)
            return
        self.reload(keep_pending=False)
        on_count = sum(1 for mod in self.mods if mod["enabled"])
        problems = 0
        try:
            for mod in self.mods:
                if mod["enabled"]:
                    problems += len(self.mm.verify(mod["name"]))
        except ModEngineError:
            problems = 0
        text = f"Done. {on_count} mods ON. {problems} problems."
        self.set_status(text)
        messagebox.showinfo("Apply Changes", text)

    def import_zips(self) -> None:
        paths = filedialog.askopenfilenames(
            title="Pick mod archives",
            filetypes=[
                ("Mod archives", "*.zip *.7z *.rar"),
                ("Zip", "*.zip"),
                ("All files", "*.*"),
            ],
        )
        if not paths:
            return
        imported = []
        problems = []
        warnings = []
        for path in paths:
            try:
                name = self.mm.import_archive(path)
                imported.append(name)
                for warning in self.mm.last_warnings:
                    warnings.append(f"{name}: {warning}")
                issues = self.mm.validate_mod(name)
                for issue in issues:
                    problems.append(f"{name}: {issue}")
            except ModEngineError as exc:
                problems.append(f"{Path(path).name}: {exc}")
            except Exception as exc:  # noqa: BLE001
                self._log_unexpected(exc)
                problems.append(
                    f"{Path(path).name}: could not import. Details are in toggle_log.txt."
                )
        self.reload(keep_pending=True)
        bits = [f"Imported {len(imported)} mods."]
        if warnings:
            bits.append("Check: " + "; ".join(warnings))
        if problems:
            bits.append("Problems: " + "; ".join(problems))
        text = " ".join(bits)
        self.set_status(text)
        messagebox.showinfo("Import", text)

    def on_refresh(self) -> None:
        self._remember_path()
        self.reload(keep_pending=True)
        self.update_game_label()
        self.set_status(f"{len(self.mods)} mods in the list.")

    def _has_unapplied_changes(self) -> bool:
        actual = {mod["name"]: bool(mod["enabled"]) for mod in self.mods}
        for name, desired in self.pending.items():
            if name in actual and bool(desired) != actual[name]:
                return True
        return False

    def _on_launch_game(self) -> None:
        folder = self.path_var.get().strip()
        action, message = plan_launch(
            folder, game_is_running(), self._has_unapplied_changes()
        )
        if action == "error":
            self._show_error(message)
            return
        if action == "running":
            self.set_status(message)
            messagebox.showinfo("Launch CP2077", message)
            return
        if action == "confirm":
            if not messagebox.askyesno("Launch CP2077", message):
                self.set_status(CANCEL_LAUNCH_MESSAGE)
                return
        ok, _method, detail = launch_game(folder)
        if not ok:
            self._show_error(detail)
            return
        self.set_status(LAUNCHING_MESSAGE)

    def open_mods_folder(self) -> None:
        folder = self.mm.mods_dir
        folder.mkdir(parents=True, exist_ok=True)
        try:
            os.startfile(folder)  # type: ignore[attr-defined]
        except OSError as exc:
            self._show_error(f"Could not open the mods folder. {exc}")

    def _show_error(self, exc) -> None:
        if isinstance(exc, BaseException) and not isinstance(exc, ModEngineError):
            text = str(exc) or "Something went wrong."
        else:
            text = str(exc)
        self.set_status(text)
        messagebox.showerror("Problem", text)

    def _log_unexpected(self, exc: BaseException) -> None:
        try:
            self.mm._log(
                "ERROR in the window\n" + "".join(traceback.format_exception(exc))
            )
        except Exception:
            pass


def main() -> None:
    app = ModToggleApp()
    app.mainloop()


if __name__ == "__main__":
    main()
