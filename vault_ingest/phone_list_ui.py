"""The "N new recordings" popup and the list window for phone recordings.

Both are extra windows of the client picker's Tk, so they live on its thread: every method the phone
monitor calls only posts to that thread. The client of a row is chosen in the client picker itself (same
client list, same search, same "new client" steps); its answer comes back through `picked`.
"""
from __future__ import annotations

import logging
import sys
from pathlib import Path

from .phone import (BULK_ALL, BULK_PREFIX, LATER_LABEL, PHONE_SKIP_LABEL, BulkRow, ListState, PickerNotReady,
                    choice_label)
from .picker_ui import ACCENT, BG, EDGE, FG, FIELD, FONT, MUTED, bottom_right, top_hwnd, work_area
from .sessions import Session, now_local

log = logging.getLogger("vault_ingest")

PROMPT_WIDTH, PROMPT_HEIGHT = 380, 168
LIST_WIDTH, LIST_HEIGHT = 980, 580
ROW_HINT = ("Tick the recordings to import and choose a client for each. "
            "A row without a client stays on the phone and is offered again next time.")


def prompt_text(count: int) -> str:
    return f"{count} new recordings on your phone"


def row_heading(row: BulkRow) -> str:
    text = f"{row.name} · {row.when.strftime('%Y-%m-%d %H:%M')}"
    return f"{text} · {row.length}" if row.length else text


def centered(left: int, top: int, right: int, bottom: int, width: int, height: int) -> tuple[int, int, int, int]:
    """(width, height, x, y) for a window in the middle of the work area, shrunk to fit a small screen."""
    width = max(520, min(width, right - left - 40))
    height = max(360, min(height, bottom - top - 40))
    return width, height, left + max(0, (right - left - width) // 2), top + max(0, (bottom - top - height) // 2)


class PhoneListUI:
    """`get_window` returns the client picker window once it is ready, otherwise None."""

    def __init__(self, get_window):
        self.get_window = get_window
        self.prompt_win = None
        self.list_win = None
        self.state: ListState | None = None
        self.respond_list = None
        self.importing = False
        self.finished = False
        self.widgets: dict[str, dict] = {}
        self.status_var = None
        self.controls: list = []

    # ---------------------------------------------------------------- called by the phone monitor (any thread)
    def _post(self, action, required: bool = False) -> None:
        window = self.get_window()
        if window is None or getattr(window, "failed", False):
            if required:
                raise PickerNotReady()
            return
        window.call(action)

    def prompt(self, count: int, respond) -> None:
        self._post(lambda root: self._show_prompt(root, count, respond), required=True)

    def close_prompt(self) -> None:
        self._post(lambda _root: self._destroy_prompt())

    def open_list(self, rows: list[BulkRow], respond) -> None:
        self._post(lambda root: self._show_list(root, rows, respond), required=True)

    def focus_list(self) -> None:
        self._post(lambda _root: self._raise(self.list_win))

    def progress(self, text: str) -> None:
        self._post(lambda _root: self._set_status(text))

    def finish(self, summary: str, details: list[str]) -> None:
        self._post(lambda _root: self._finish(summary, details))

    def busy(self) -> bool:
        """A popup or a list is on screen (for `vault-ingest phone import` without the companion)."""
        return self.prompt_win is not None or self.list_win is not None

    # ---------------------------------------------------------------- the picker answered for a row (Tk thread)
    def picked(self, session, action) -> None:
        if self.state is None or self.list_win is None or self.importing or self.finished:
            return
        for row in self.state.apply(str(getattr(session, "id", "")), action):
            self._sync_row(row)
        self._set_status(self.state.footer())
        self._raise(self.list_win)

    # ---------------------------------------------------------------- Tk thread only below
    def _font(self, size: int, weight: str = "normal"):
        return (FONT, size, weight)

    def _scale(self, root) -> float:
        """Windows display scaling. Fonts grow with it, so the window sizes (in pixels) must as well."""
        try:
            return max(1.0, min(2.5, float(root.winfo_fpixels("1i")) / 96.0))
        except Exception:  # noqa: BLE001
            return 1.0

    def _button(self, parent, text: str, command, primary: bool = False):
        import tkinter as tk

        bg = ACCENT if primary else FIELD
        button = tk.Button(parent, text=text, command=command, bg=bg, fg="#ffffff" if primary else FG,
                           activebackground=EDGE, activeforeground="#ffffff", relief="flat", borderwidth=0,
                           cursor="hand2", font=self._font(10, "bold" if primary else "normal"), padx=14, pady=5,
                           highlightthickness=0, disabledforeground=MUTED)
        return button

    def _raise(self, win, focus: bool = True) -> None:
        if win is None:
            return
        try:
            win.deiconify()
            win.lift()
            if focus:
                win.focus_force()
                if sys.platform == "win32":
                    import ctypes

                    win.update_idletasks()
                    ctypes.windll.user32.SetForegroundWindow(top_hwnd(win))
        except Exception:  # noqa: BLE001  the window is up even if focus is refused
            log.debug("Could not raise a phone window", exc_info=True)

    def _destroy_prompt(self) -> None:
        win, self.prompt_win = self.prompt_win, None
        if win is not None:
            try:
                win.destroy()
            except Exception:  # noqa: BLE001
                log.debug("Could not close the phone popup", exc_info=True)

    def _destroy_list(self) -> None:
        win, self.list_win = self.list_win, None
        self.state = None
        self.respond_list = None
        self.importing = False
        self.finished = False
        self.widgets = {}
        self.controls = []
        if win is not None:
            try:
                win.destroy()
            except Exception:  # noqa: BLE001
                log.debug("Could not close the phone list", exc_info=True)

    # ---- "N new recordings on your phone"
    def _show_prompt(self, root, count: int, respond) -> None:
        import tkinter as tk

        self._destroy_prompt()
        win = tk.Toplevel(root)
        win.withdraw()
        win.title("Phone recordings")
        win.resizable(False, False)
        win.configure(bg=BG)
        win.attributes("-topmost", True)

        def answer(value: str) -> None:
            if self.prompt_win is not win:
                return
            self._destroy_prompt()
            try:
                respond(value)
            except Exception:  # noqa: BLE001
                log.exception("Could not pass on the phone popup answer")

        win.protocol("WM_DELETE_WINDOW", lambda: answer("later"))
        tk.Label(win, text="PHONE", bg=BG, fg=ACCENT, font=self._font(8, "bold"), anchor="w").pack(
            fill="x", padx=16, pady=(14, 0))
        tk.Label(win, text=prompt_text(count), bg=BG, fg=FG, font=self._font(12, "bold"), anchor="w").pack(
            fill="x", padx=16, pady=(2, 0))
        scale = self._scale(root)
        width, height = int(PROMPT_WIDTH * scale), int(PROMPT_HEIGHT * scale)
        tk.Label(win, text="Choose which ones go into the vault and which client each one is for.", bg=BG,
                 fg=MUTED, font=self._font(9), anchor="w", justify="left", wraplength=width - 32).pack(
            fill="x", padx=16, pady=(4, 0))
        buttons = tk.Frame(win, bg=BG)
        buttons.pack(fill="x", side="bottom", padx=16, pady=(0, 14))
        choose = self._button(buttons, "Choose…", lambda: answer("choose"), primary=True)
        choose.pack(side="left")
        self._button(buttons, "Later", lambda: answer("later")).pack(side="left", padx=(8, 0))
        win.bind("<Return>", lambda _e: answer("choose"))
        win.bind("<Escape>", lambda _e: answer("later"))

        _left, _top, right, bottom = work_area(root)
        x, y = bottom_right(right, bottom, width, height)
        win.geometry(f"{width}x{height}+{x}+{y}")
        self.prompt_win = win
        self._raise(win)
        try:
            choose.focus_set()
        except Exception:  # noqa: BLE001
            log.debug("Could not focus the phone popup", exc_info=True)
        log.info("Phone popup shown: %s", prompt_text(count))

    # ---- the list
    def _show_list(self, root, rows: list[BulkRow], respond) -> None:
        import tkinter as tk

        self._destroy_prompt()
        self._destroy_list()
        self.state = ListState(rows)
        self.respond_list = respond
        win = tk.Toplevel(root)
        win.withdraw()
        win.title("Phone recordings")
        win.configure(bg=BG)
        win.protocol("WM_DELETE_WINDOW", self._close_list)      # no Esc here: it would throw the choices away
        scale = self._scale(root)
        left, top, right, bottom = work_area(root)
        width, height, x, y = centered(left, top, right, bottom, int(LIST_WIDTH * scale), int(LIST_HEIGHT * scale))

        head = tk.Frame(win, bg=BG)
        head.pack(fill="x", padx=18, pady=(16, 6))
        tk.Label(head, text="PHONE RECORDINGS", bg=BG, fg=ACCENT, font=self._font(8, "bold"), anchor="w").pack(fill="x")
        count = len(rows)
        tk.Label(head, text=f"{count} new recording{'s' if count != 1 else ''} on your phone", bg=BG, fg=FG,
                 font=self._font(13, "bold"), anchor="w").pack(fill="x", pady=(2, 0))
        tk.Label(head, text=ROW_HINT, bg=BG, fg=MUTED, font=self._font(9), anchor="w", justify="left",
                 wraplength=width - 60).pack(fill="x", pady=(4, 0))

        tools = tk.Frame(win, bg=BG)
        tools.pack(fill="x", padx=18, pady=(4, 6))
        all_on = self._button(tools, "Select all", lambda: self._tick_all(True))
        all_on.pack(side="left")
        all_off = self._button(tools, "Select none", lambda: self._tick_all(False))
        all_off.pack(side="left", padx=(8, 0))
        for_all = self._button(tools, "Client for all ticked…", self._pick_all)
        for_all.pack(side="left", padx=(8, 0))

        foot = tk.Frame(win, bg=BG)
        foot.pack(fill="x", side="bottom", padx=18, pady=(8, 16))
        self.status_var = tk.StringVar(value=self.state.footer())
        tk.Label(foot, textvariable=self.status_var, bg=BG, fg=FG, font=self._font(10), anchor="w", justify="left",
                 wraplength=width - int(320 * scale)).pack(side="left", fill="x", expand=True)
        close = self._button(foot, "Close", self._close_list)
        close.pack(side="right")
        go = self._button(foot, "Import", self._import, primary=True)
        go.pack(side="right", padx=(0, 8))

        body = tk.Frame(win, bg=BG, highlightthickness=1, highlightbackground=EDGE)
        body.pack(fill="both", expand=True, padx=18)
        canvas = tk.Canvas(body, bg=BG, highlightthickness=0, borderwidth=0)
        bar = tk.Scrollbar(body, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=bar.set)
        bar.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)
        grid = tk.Frame(canvas, bg=BG)
        inner = canvas.create_window((0, 0), window=grid, anchor="nw")
        grid.bind("<Configure>", lambda _e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>", lambda e: canvas.itemconfigure(inner, width=e.width))
        grid.columnconfigure(3, weight=2, minsize=150)
        grid.columnconfigure(5, weight=3, minsize=160)

        for column, text in enumerate(("", "Recorded", "Length", "File", "Client", "Title")):
            tk.Label(grid, text=text, bg=BG, fg=MUTED, font=self._font(9, "bold"), anchor="w").grid(
                row=0, column=column, sticky="we", padx=(10 if column == 0 else 6, 6), pady=(8, 4))
        self.widgets = {}
        self.controls = [all_on, all_off, for_all, go]
        for index, row in enumerate(self.state.rows, 1):
            self._build_row(grid, index, row)

        def wheel(event) -> None:
            if grid.winfo_height() <= canvas.winfo_height():
                return
            if getattr(event, "num", 0) in (4, 5):                       # X11 sends buttons, not a delta
                step = -1 if event.num == 4 else 1
            else:
                step = -1 if event.delta > 0 else 1
            canvas.yview_scroll(step * 2, "units")

        for sequence in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
            win.bind(sequence, wheel)

        win.geometry(f"{width}x{height}+{x}+{y}")
        win.minsize(min(width, 720), min(height, 360))
        self.list_win = win
        self._raise(win)
        log.info("Phone list shown (%d recording(s)).", count)

    def _build_row(self, grid, index: int, row: BulkRow) -> None:
        import tkinter as tk

        ticked = tk.BooleanVar(master=grid, value=row.ticked)
        title = tk.StringVar(master=grid, value=row.title)

        def toggled() -> None:
            row.ticked = bool(ticked.get())
            self._set_status(self.state.footer() if self.state is not None else "")

        def retitled(*_args) -> None:
            row.title = title.get()

        check = tk.Checkbutton(grid, variable=ticked, command=toggled, bg=BG, activebackground=BG, fg=FG,
                               activeforeground=FG, selectcolor=FIELD, highlightthickness=0, borderwidth=0,
                               cursor="hand2")
        check.grid(row=index, column=0, padx=(10, 2), pady=3)
        for column, text in ((1, row.when.strftime("%Y-%m-%d %H:%M")), (2, row.length or "—"), (3, row.name)):
            tk.Label(grid, text=text, bg=BG, fg=FG, font=self._font(10), anchor="w").grid(
                row=index, column=column, sticky="we", padx=6, pady=3)
        client = tk.Button(grid, text=choice_label(row.action), command=lambda: self._pick(row), bg=FIELD,
                           fg=MUTED, activebackground=EDGE, activeforeground="#ffffff", relief="flat", borderwidth=0,
                           cursor="hand2", font=self._font(10), anchor="w", width=26, padx=8, pady=3,
                           highlightthickness=0, disabledforeground=MUTED)
        client.grid(row=index, column=4, sticky="we", padx=6, pady=3)
        entry = tk.Entry(grid, textvariable=title, bg=FIELD, fg=FG, insertbackground=FG, relief="flat",
                         borderwidth=0, highlightthickness=1, highlightbackground=EDGE, highlightcolor=ACCENT,
                         font=self._font(10), disabledbackground=FIELD, disabledforeground=MUTED)
        entry.grid(row=index, column=5, sticky="we", padx=(6, 12), pady=3, ipady=3)
        title.trace_add("write", retitled)
        self.widgets[row.key] = {"ticked": ticked, "title": title, "client": client, "check": check, "entry": entry}
        self.controls += [check, client, entry]

    def _sync_row(self, row: BulkRow) -> None:
        parts = self.widgets.get(row.key)
        if not parts:
            return
        parts["ticked"].set(row.ticked)
        label = choice_label(row.action)
        parts["client"].configure(text=label, fg=MUTED if label == LATER_LABEL else FG)
        if parts["title"].get() != row.title:
            parts["title"].set(row.title)

    def _set_status(self, text: str) -> None:
        if self.status_var is not None and self.list_win is not None:
            self.status_var.set(text)

    def _tick_all(self, on: bool) -> None:
        if self.state is None or self.importing:
            return
        self.state.tick_all(on)
        for row in self.state.rows:
            self._sync_row(row)
        self._set_status(self.state.footer())

    def _ask_picker(self, session_id: str, name: str, heading: str, title: str) -> None:
        window = self.get_window()
        if window is None:
            self._set_status("The client picker is still starting. Try again in a few seconds.")
            return
        if getattr(window, "shown", False) and getattr(window.session, "app", None) not in (None, "Phone"):
            # the meeting picker wins: this click must not replace a meeting's popup
            self._set_status("A meeting popup is open. Answer or close it first, then choose the client here.")
            return
        session = Session(id=session_id, app="Phone", window_title=name, start=now_local(), call_title=title or None)
        window.show(session, activate=True, skip_label=PHONE_SKIP_LABEL, heading=heading, title=title,
                    hide_record=True)

    def _pick(self, row: BulkRow) -> None:
        if self.state is None or self.importing or self.finished:
            return
        self._ask_picker(BULK_PREFIX + row.key, row.name, row_heading(row), row.title or Path(row.name).stem)

    def _pick_all(self) -> None:
        if self.state is None or self.importing or self.finished:
            return
        count = len(self.state.ticked())
        if not count:
            self._set_status("Tick at least one recording first.")
            return
        self._ask_picker(BULK_ALL, f"{count} recordings", f"{count} ticked recording{'s' if count != 1 else ''}", "")

    def _import(self) -> None:
        if self.state is None or self.importing or self.finished or self.respond_list is None:
            return
        if not self.state.can_import():
            self._set_status("Nothing to import yet: choose a client for at least one ticked recording.")
            return
        self.importing = True
        for widget in self.controls:
            try:
                widget.configure(state="disabled")
            except Exception:  # noqa: BLE001
                pass
        self._set_status("Starting…")
        try:
            self.respond_list(list(self.state.rows))
        except Exception:  # noqa: BLE001
            log.exception("Could not start the phone import")
            self._set_status("Could not start the import. See the companion log.")

    def _close_list(self) -> None:
        """Before Import this is "later": nothing is written. During an import only the window goes away."""
        respond = self.respond_list
        tell = not self.importing and not self.finished
        self._destroy_list()
        if tell and respond is not None:
            try:
                respond(None)
            except Exception:  # noqa: BLE001
                log.exception("Could not pass on that the phone list was closed")

    def _finish(self, summary: str, details: list[str]) -> None:
        if self.list_win is None:
            return
        if not details:
            self._destroy_list()
            return
        self.importing = False
        self.finished = True
        self._set_status(summary + "\n" + "\n".join(f"Failed — {line}" for line in details))
        self._raise(self.list_win, focus=sys.platform == "win32")
