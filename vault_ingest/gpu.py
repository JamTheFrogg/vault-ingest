"""LM Studio chat-model lifecycle, GPU pause, and game detection.

The inbox watcher and the meeting companion are separate processes. They share
`_System/gpu-state.json`. Only the configured chat model is loaded and unloaded.
Embedding models (bge-m3 and the rest) are left alone.
"""
from __future__ import annotations

import atexit
import datetime as dt
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable, Iterable

import httpx

from . import guard, perf
from .nvml import Nvml, NvmlError
from .config import is_local_url

log = logging.getLogger("vault_ingest")

STATE_NAME = "gpu-state.json"


def paused_now(settings) -> bool:
    """True when the shared pause file says work should stop. Used to catch a hold that won a race."""
    path = Path(settings.system) / STATE_NAME
    if not path.is_file():
        return False
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return bool(isinstance(data, dict) and data.get("paused"))


def pid_alive(pid: int) -> bool:
    """True when `pid` is still a running process. Never uses os.kill (that stops a Windows process)."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if pid == os.getpid():
        return True
    try:
        import psutil
    except ImportError:
        return True
    return bool(psutil.pid_exists(pid))


TTL_SECONDS = 120
MEETING_FRESH_SECONDS = 180
SMI_FALLBACK_SECONDS = 60         # without NVML, the background check may start nvidia-smi this often at most
WHISPER_CHECK_AFTER = 30          # seconds into a transcription before the free video memory is measured
WHISPER_CHECK_EVERY = 20
HOLD_UNLOAD_SECONDS = 45          # a note waiting for the user to leave gives the card back after this long
RUN_NOW_GRACE_SECONDS = 90        # "Run now" ends this long after the last waiting job is done
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
FULLSCREEN_VRAM_MB = 500          # a fullscreen window is a game only above this much of its own GPU memory
SERVER_START_TIMEOUT = 60
SERVER_START_FAILED = "LM Studio could not be started"
_TEXT = {"encoding": "utf-8", "errors": "replace"}


def timeout_label(timeout) -> str:
    if isinstance(timeout, (int, float)):
        return f"{float(timeout):.0f}s"
    read = getattr(timeout, "read", None)
    if isinstance(read, (int, float)):
        return f"{float(read):.0f}s"
    return str(timeout)


def run_external(argv, *, timeout: float, label: str, run: Callable | None = None):
    """One external command. Logs before and after. Output is UTF-8, so a stray byte cannot kill the reader thread."""
    log.info("Starting %s (timeout %s)", label, timeout_label(timeout))
    runner = run or subprocess.run
    try:
        proc = runner(list(argv), capture_output=True, timeout=timeout, stdin=subprocess.DEVNULL,
                      creationflags=_NO_WINDOW, **_TEXT)
    except subprocess.TimeoutExpired:
        log.info("Finished %s: timed out after %s", label, timeout_label(timeout))
        raise
    except OSError as e:
        log.info("Finished %s: %s", label, e)
        raise
    log.info("Finished %s: exit %s", label, proc.returncode)
    return proc


def http_call(method: str, url: str, *, timeout, label: str | None = None, client=None, quiet: bool = False, **kw):
    """One HTTP call. Logs before and after, including a timeout or a connection error. `quiet`: for a check that
    repeats, only in a verbose log."""
    label = label or f"HTTP {method} {url}"
    level = logging.DEBUG if quiet else logging.INFO
    log.log(level, "Starting %s (timeout %s)", label, timeout_label(timeout))
    try:
        if client is not None:
            response = client.request(method, url, timeout=timeout, **kw)
        else:
            kw.setdefault("trust_env", not is_local_url(url))     # see LOCAL_NO_PROXY
            response = httpx.request(method, url, timeout=timeout, **kw)
    except httpx.TimeoutException as e:
        log.log(level, "Finished %s: timed out (%s)", label, e)
        raise
    except httpx.HTTPError as e:
        log.log(level, "Finished %s: %s", label, e)
        raise
    log.log(level, "Finished %s: %s", label, response.status_code)
    return response

PATH_MARKERS = (
    "\\steamapps\\common\\",
    "\\Epic Games\\",
    "\\GOG Galaxy\\Games\\",
    "\\XboxGames\\",
)
DEFAULT_NAMES = ("ProjectZomboid64.exe",)
# Programs that live in a game's folder but are not the game: crash reporters and anti-cheat services keep
# running after the game is closed, and must not pause the GPU or mute call detection.
DEFAULT_HELPERS = (
    "crashpad_handler.exe", "crashpad_handler", "UnityCrashHandler64.exe", "UnityCrashHandler32.exe",
    "CrashReportClient.exe", "CrashReporter.exe", "CrashHandler.exe", "BugSplatHD64.exe",
    "EasyAntiCheat.exe", "EasyAntiCheat_EOS.exe", "start_protected_game.exe", "BEService.exe",
    "BEService_x64.exe", "service.exe", "steamerrorreporter.exe", "steamerrorreporter64.exe",
    "wallpaper32.exe", "wallpaper64.exe", "webwallpaper32.exe", "webwallpaper64.exe",     # Wallpaper Engine
    "wallpaperservice32.exe", "ui32.exe", "UE4PrereqSetup_x64.exe", "vc_redist.x64.exe", "dxsetup.exe",
)
DEFAULT_FULLSCREEN_IGNORE = (
    "chrome.exe", "msedge.exe", "brave.exe", "firefox.exe", "opera.exe",
    "zoom.exe", "ms-teams.exe", "teams.exe", "meetily.exe",
    "code.exe", "cursor.exe", "obsidian.exe",
)

_current: "ModelManager | None" = None


class GpuInterrupted(Exception):
    """The GPU was taken back. The job goes to the front of its queue and nothing is written."""


def current_manager() -> "ModelManager | None":
    return _current


def activate(manager: "ModelManager | None") -> None:
    global _current
    _current = manager


# ------------------------------------------------------------------ busy rules
@dataclass(frozen=True)
class GpuRules:
    poll_seconds: float = 5.0
    resume_after_seconds: float = 60.0
    vram_mb: int = 3000
    hotkey: str = "ctrl+alt+g"
    path_markers: tuple[str, ...] = PATH_MARKERS
    names: frozenset[str] = field(default_factory=lambda: frozenset(n.lower() for n in DEFAULT_NAMES))
    helpers: frozenset[str] = field(default_factory=lambda: frozenset(n.lower() for n in DEFAULT_HELPERS))
    fullscreen_ignore: frozenset[str] = field(
        default_factory=lambda: frozenset(n.lower() for n in DEFAULT_FULLSCREEN_IGNORE))
    # The user's own list ("These apps come first"). Not part of `names`: the game check of call detection
    # reads `names`, and an app listed here must not turn a call into "game voice chat".
    priority_apps: tuple[str, ...] = ()
    games: bool = True                # pause for games (`path_markers`, `names`)
    fullscreen: bool = True           # pause for a fullscreen app that uses the GPU


def rules_from_toml(raw: dict | None) -> GpuRules:
    raw = raw or {}
    defaults = GpuRules()
    names = raw.get("names")
    ignore = raw.get("fullscreen_ignore")
    paths = raw.get("paths")
    helpers = raw.get("helpers")
    return GpuRules(
        priority_apps=tuple(str(n) for n in raw.get("priority_apps") or ()),
        games=bool(raw.get("games", defaults.games)),
        fullscreen=bool(raw.get("fullscreen", defaults.fullscreen)),
        poll_seconds=float(raw.get("poll_seconds", defaults.poll_seconds)),
        resume_after_seconds=float(raw.get("resume_after_seconds", defaults.resume_after_seconds)),
        vram_mb=int(raw.get("vram_mb", defaults.vram_mb)),
        hotkey=str(raw.get("hotkey", defaults.hotkey) or ""),
        path_markers=tuple(paths) if paths else defaults.path_markers,
        names=frozenset(str(n).lower() for n in names) if names else defaults.names,
        # on top of the built-in list: a companion.toml copied by an older version must not bring back a false game
        helpers=defaults.helpers | frozenset(str(n).lower() for n in helpers or ()),
        fullscreen_ignore=frozenset(str(n).lower() for n in ignore) if ignore else defaults.fullscreen_ignore,
    )


def rules_with_env(rules: GpuRules, values: dict[str, str]) -> GpuRules:
    """`rules` (companion.toml) with what Settings > Performance wrote to .env on top."""
    import dataclasses

    changes: dict = {}
    if perf.KEY_APPS in values:
        changes["priority_apps"] = perf.split_apps(values[perf.KEY_APPS])
    for key, name in ((perf.KEY_GAMES, "games"), (perf.KEY_FULLSCREEN, "fullscreen")):
        flag = perf.as_bool(values.get(key))
        if flag is not None:
            changes[name] = flag
    for key, name, cast in ((perf.KEY_VRAM, "vram_mb", int), (perf.KEY_RESUME, "resume_after_seconds", float)):
        try:
            if key in values and float(values[key]) >= 0:
                changes[name] = cast(float(values[key]))
        except ValueError:
            pass
    return dataclasses.replace(rules, **changes) if changes else rules


@dataclass(frozen=True)
class Proc:
    pid: int
    name: str
    exe: str


@dataclass(frozen=True)
class Foreground:
    process: str
    covers_screen: bool


@dataclass(frozen=True)
class BusyHit:
    label: str
    kind: str          # path | name | app | fullscreen | vram

    def reason(self) -> str:
        """What the status area shows after "Paused: "."""
        if self.kind == "vram":
            return "other apps are using the graphics card"
        return f"{self.label} is running"

    def paused_text(self) -> str:
        if self.kind == "vram":
            return "Paused: the GPU is busy - GPU freed"
        return f"Paused: {self.label} is running - GPU freed"


def _norm_path(path: str) -> str:
    return path.replace("/", "\\").lower()


def detect_busy(procs: Iterable[Proc], foreground: Foreground | None, other_vram_mb: int | None,
                ours_loaded: bool, rules: GpuRules, foreground_vram_mb: int | None = None, *,
                for_pause: bool = False) -> BusyHit | None:
    """The GPU counts as busy when a game, a fullscreen app on the GPU, or someone else's VRAM says so.

    `for_pause` is the pause decision: the user's own app list and switches apply. Without it this is the game
    check of call detection, which only ever asks "is a game running" and ignores both."""
    from .desktop import proc_key

    helpers = {proc_key(h) for h in rules.helpers}
    names = {proc_key(n) for n in rules.names}
    apps = {proc_key(n) for n in rules.priority_apps} if for_pause else set()
    games = rules.games or not for_pause
    procs = list(procs)
    for proc in procs:                                    # the user's list first: its name is the clearer reason
        name = proc_key(proc.name or Path(proc.exe or "").name)
        if name and name in apps:
            return BusyHit(proc.name or Path(proc.exe).name, "app")
    for proc in procs if games else ():
        exe = _norm_path(proc.exe or "")
        name = proc_key(proc.name or Path(proc.exe or "").name)
        if name in helpers:
            continue
        for marker in rules.path_markers:
            if _norm_path(marker) in exe:
                return BusyHit(proc.name or Path(proc.exe).name or "a game", "path")
        if name and name in names:
            return BusyHit(proc.name, "name")
    if foreground is not None and foreground.covers_screen and (rules.fullscreen or not for_pause):
        if proc_key(foreground.process) not in {proc_key(n) for n in rules.fullscreen_ignore}:
            # A maximized everyday window is not a game. The process also has to be using the GPU.
            if foreground_vram_mb is not None and foreground_vram_mb > FULLSCREEN_VRAM_MB:
                return BusyHit(foreground.process or "a fullscreen app", "fullscreen")
    if not ours_loaded and other_vram_mb is not None and rules.vram_mb > 0 and other_vram_mb > rules.vram_mb:
        return BusyHit("the GPU", "vram")
    return None


def list_processes() -> list[Proc]:
    try:
        import psutil
    except ImportError:
        return []
    found = []
    for proc in psutil.process_iter(["pid", "name", "exe"]):
        info = proc.info or {}
        found.append(Proc(int(info.get("pid") or 0), str(info.get("name") or ""), str(info.get("exe") or "")))
    return found


SYSTEM_FOLDERS = ("\\windows\\", "/usr/lib/", "/usr/libexec/", "/system/library/", "/sbin/", "/usr/sbin/")


def running_apps(procs: Iterable[Proc], window_pids: set[int] | None = None,
                 skip: Iterable[str] = ()) -> list[dict]:
    """The programs to pick from for "These apps come first": one row per name, those with a window first.
    System services and this app's own processes are left out; a program can still be added by its file."""
    from .desktop import proc_key

    hidden = {proc_key(n) for n in skip} | {"", "vault-ingest", "llama-server", "python", "pythonw", "system",
                                            "system idle process", "registry"}
    rows: dict[str, dict] = {}
    for proc in procs:
        name = proc.name or Path(proc.exe or "").name
        key = proc_key(name)
        if key in hidden or proc.pid in (0, os.getpid()):
            continue
        exe = proc.exe or ""
        if not exe or any(marker in _norm_path(exe) or marker in exe.lower() for marker in SYSTEM_FOLDERS):
            continue
        window = bool(window_pids and proc.pid in window_pids)
        row = rows.setdefault(key, {"name": name, "exe": exe, "window": window})
        row["window"] = row["window"] or window
    return sorted(rows.values(), key=lambda r: (not r["window"], r["name"].lower()))


def foreground_window() -> Foreground | None:
    """True when the foreground window covers its monitor (fullscreen or borderless)."""
    if os.name != "nt":
        return None
    try:
        import ctypes
        from ctypes import wintypes
    except ImportError:
        return None
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    hwnd = user32.GetForegroundWindow()
    if not hwnd:
        return None
    if user32.IsIconic(hwnd):
        return None
    rect = wintypes.RECT()
    if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
        return None
    MONITOR_DEFAULTTONEAREST = 2
    monitor = user32.MonitorFromWindow(hwnd, MONITOR_DEFAULTTONEAREST)

    class MONITORINFO(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT),
                    ("rcWork", wintypes.RECT), ("dwFlags", wintypes.DWORD)]

    info = MONITORINFO()
    info.cbSize = ctypes.sizeof(MONITORINFO)
    if not user32.GetMonitorInfoW(monitor, ctypes.byref(info)):
        return None
    mon = info.rcMonitor
    slack = 8
    covers = (rect.left <= mon.left + slack and rect.top <= mon.top + slack
              and rect.right >= mon.right - slack and rect.bottom >= mon.bottom - slack)
    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    name = ""
    try:
        import psutil
        name = psutil.Process(pid.value).name()
    except Exception:  # noqa: BLE001
        name = ""
    return Foreground(name, bool(covers))


# ------------------------------------------------------------------ pause file
@dataclass
class GpuState:
    paused: bool = False
    reason: str = ""
    manual: bool = False
    until: float | None = None
    inbox: int = 0
    recordings: int = 0
    phase: str = "idle"          # idle | processing | paused
    transcribing: bool = False
    transcribing_pid: int = 0
    chat_pid: int = 0            # the process that has the chat model on the card (or is loading it)
    wait: str = ""               # why work waits although nothing is paused: "idle" = until the PC is idle,
                                 # "memory" = until other programs leave enough RAM free
    run_now: bool = False        # "Run now": what is waiting runs despite the idle rule or an automatic pause
    load_note: str = ""          # where the last model load went and why (card, part of it, processor)

    @property
    def waiting(self) -> int:
        return int(self.inbox) + int(self.recordings)

    def to_json(self) -> dict:
        return asdict(self)

    @classmethod
    def from_json(cls, data: dict) -> "GpuState":
        known = {f.name for f in cls.__dataclass_fields__.values()}  # type: ignore[attr-defined]
        return cls(**{k: v for k, v in data.items() if k in known})


class GpuStateStore:
    """`_System/gpu-state.json`, shared by the watcher, the companion, and the CLI."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self._thread = threading.RLock()

    @contextmanager
    def _exclusive(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = self.path.with_name(self.path.name + ".lock")
        fh = open(lock_path, "a+b")
        try:
            if fh.seek(0, os.SEEK_END) == 0:
                fh.write(b"\0")
                fh.flush()
            fh.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
            else:
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fh.seek(0)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        finally:
            fh.close()

    def _read(self) -> GpuState:
        if not self.path.is_file():
            return GpuState()
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return GpuState()
        if not isinstance(data, dict):
            return GpuState()
        return GpuState.from_json(data)

    def _write(self, state: GpuState) -> None:
        payload = json.dumps(state.to_json(), ensure_ascii=False, indent=2) + "\n"
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(payload, encoding="utf-8")
        for attempt in range(5):              # Windows refuses it while another process is reading the file
            try:
                os.replace(tmp, self.path)
                return
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.05)

    def load(self) -> GpuState:
        with self._thread, self._exclusive():
            return self._read()

    def update(self, **fields) -> GpuState:
        with self._thread, self._exclusive():
            state = self._read()
            for key, value in fields.items():
                if not hasattr(state, key):
                    raise AttributeError(key)
                setattr(state, key, value)
            if state.paused:
                state.phase = "paused"
            self._write(state)
            return state

    def claim_pause(self, *, reason: str, manual: bool, until: float | None) -> bool:
        """True when this call is the one that should toast and write the digest."""
        with self._thread, self._exclusive():
            state = self._read()
            changed = not (state.paused and state.reason == reason and state.manual == manual
                           and state.until == until)
            state.paused = True
            state.reason = reason
            state.manual = manual
            state.until = until
            state.phase = "paused"
            self._write(state)
            return changed

    def claim_auto_resume(self) -> bool:
        with self._thread, self._exclusive():
            state = self._read()
            if not state.paused or state.manual:
                return False
            state.paused = False
            state.reason = ""
            state.until = None
            state.phase = "idle"
            self._write(state)
            return True

    def force_resume(self) -> bool:
        with self._thread, self._exclusive():
            state = self._read()
            changed = state.paused or state.manual
            state.paused = False
            state.manual = False
            state.reason = ""
            state.until = None
            if state.phase == "paused":
                state.phase = "idle"
            self._write(state)
            return changed

    # ---- one model on the card at a time: Whisper and the chat model each claim it here, under the file lock
    def claim_chat(self, pid: int) -> str | None:
        """Take the card for the chat model. None when taken; else why not: `paused` or `transcription`."""
        with self._thread, self._exclusive():
            state = self._read()
            if state.paused:
                return "paused"
            if state.transcribing and pid_alive(state.transcribing_pid):
                return "transcription"
            if state.transcribing or state.chat_pid != pid:
                state.transcribing, state.transcribing_pid, state.chat_pid = False, 0, pid
                self._write(state)
            return None

    def release_chat(self, pid: int) -> None:
        if not self.path.is_file():
            return
        with self._thread, self._exclusive():
            state = self._read()
            if state.chat_pid == pid:
                state.chat_pid = 0
                self._write(state)

    def chat_owner(self) -> int:
        """The live process that holds the card for the chat model, or 0. A dead owner is cleared."""
        if not self.path.is_file():
            return 0
        state = self.load()
        if not state.chat_pid:
            return 0
        if pid_alive(state.chat_pid):
            return state.chat_pid
        self.release_chat(state.chat_pid)
        return 0

    def claim_transcription(self, pid: int) -> bool:
        """Take the card for Whisper. False while another live process has the chat model on it. This
        process's own chat model does not stand in the way: the caller unloads it before Whisper loads."""
        with self._thread, self._exclusive():
            state = self._read()
            if state.chat_pid and state.chat_pid != pid and pid_alive(state.chat_pid):
                return False
            state.transcribing, state.transcribing_pid = True, pid
            self._write(state)
            return True

    def transcription_active(self) -> bool:
        """True while a live process has said Whisper is running. A dead owner pid clears the flag."""
        if not self.path.is_file():
            return False
        state = self.load()
        if not state.transcribing:
            return False
        if pid_alive(state.transcribing_pid):
            return True
        self.update(transcribing=False, transcribing_pid=0)
        return False

    def clear_expired_hold(self, now: float) -> bool:
        """Drop a timed manual hold whose clock has run out. True when it was cleared."""
        with self._thread, self._exclusive():
            state = self._read()
            if not (state.manual and state.until is not None and now >= state.until):
                return False
            state.paused = False
            state.manual = False
            state.reason = ""
            state.until = None
            state.phase = "idle"
            self._write(state)
            return True


def transcribing_now(settings) -> bool:
    """True when a live process has a Whisper child running. Shared via gpu-state.json."""
    return GpuStateStore(Path(settings.system) / STATE_NAME).transcription_active()


def mark_transcribing(settings, active: bool) -> None:
    """Publish or clear the shared Whisper flag. The owner pid is this process. Raises `GpuInterrupted` when
    another process has the chat model on the card: the two never hold it together."""
    store = GpuStateStore(Path(settings.system) / STATE_NAME)
    if active:
        if not store.claim_transcription(os.getpid()):
            raise GpuInterrupted("a note is being written")
        return
    if not store.path.is_file():
        return
    state = store.load()
    if state.transcribing_pid in (0, os.getpid()):
        store.update(transcribing=False, transcribing_pid=0)


def meeting_active(meetings_dir: Path, *, now: dt.datetime | None = None,
                   fresh_seconds: float = MEETING_FRESH_SECONDS) -> bool:
    """A companion session with no end time, seen recently, means a meeting is in progress."""
    folder = Path(meetings_dir)
    if not folder.is_dir():
        return False
    now = now or dt.datetime.now().astimezone()
    for path in folder.glob("*.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict) or data.get("end"):
            continue
        stamp = data.get("last_seen") or data.get("start")
        if not stamp:
            return True
        try:
            seen = dt.datetime.fromisoformat(str(stamp))
        except ValueError:
            return True
        if seen.tzinfo is None:
            seen = seen.astimezone()
        if abs((now - seen).total_seconds()) <= fresh_seconds:
            return True
    return False


# ------------------------------------------------------------------ LM Studio models
def _model_id(row: dict) -> str:
    return str(row.get("id") or row.get("modelKey") or row.get("identifier") or row.get("key") or "")


def is_embedding(row: dict) -> bool:
    kind = str(row.get("type") or row.get("model_type") or "").lower()
    if kind in ("embeddings", "embedding"):
        return True
    blob = " ".join(str(row.get(k) or "") for k in ("id", "identifier", "modelKey", "key", "path")).lower()
    return "embed" in blob or "bge-m3" in blob


def is_chat(row: dict) -> bool:
    if is_embedding(row):
        return False
    kind = str(row.get("type") or row.get("model_type") or "").lower()
    return kind in ("", "llm", "vlm")


def _loaded(row: dict) -> bool:
    return str(row.get("state") or row.get("status") or "").lower() in ("loaded", "running")


def _number(value) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def gpu_offload_detail(row: dict) -> str | None:
    """How this loaded model is using the GPU, or None when it looks CPU-only / unknown."""
    for key in ("gpuLayers", "gpu_layers", "gpuOffloadedLayers"):
        if key in row and _number(row[key]) > 0:
            return f"{row[key]} GPU layers"
    for key in ("gpuOffloadRatio", "gpu_offload", "gpu_ratio"):
        if key in row and _number(row[key]) > 0:
            return f"GPU offload {row[key]}"
    return None


def embedding_offenders(rows: Iterable[dict]) -> list[tuple[str, str]]:
    found = []
    for row in rows:
        if not isinstance(row, dict) or not is_embedding(row):
            continue
        if not _loaded(row) and "state" in row and str(row.get("state")).lower() not in ("loaded", "running"):
            # `lms ps` only lists loaded models and often has no state field
            if "state" in row or "status" in row:
                continue
        detail = gpu_offload_detail(row)
        if detail:
            found.append((_model_id(row) or "embedding", detail))
    return found


def choose_chat_model(configured: str, models: list[dict]) -> str | None:
    configured = (configured or "auto").strip()
    chats = [m for m in models if is_chat(m) and _model_id(m)]
    if configured.lower() != "auto":
        return configured
    loaded = [m for m in chats if _loaded(m)]
    if loaded:
        return _model_id(loaded[0])
    if chats:
        return _model_id(chats[0])
    return None


def fits_in_dedicated(used: int | None, total: int | None) -> bool | None:
    """True when the card still has dedicated memory free. None when nvidia-smi gave no numbers."""
    if used is None or total is None or total <= 0:
        return None
    return used < total


def parse_vram_mb(text: str) -> int | None:
    for line in (text or "").splitlines():
        match = re.search(r"(\d+)", line)
        if match:
            return int(match.group(1))
    return None


def parse_compute_apps(text: str) -> list[tuple[str, str, int]]:
    """pid, process name, and MB from `nvidia-smi --query-compute-apps` csv."""
    rows = []
    for line in (text or "").splitlines():
        parts = [p.strip().strip('"') for p in line.split(",")]
        if len(parts) < 3:
            continue
        pid, mem = parts[0], parts[-1]
        name = ",".join(parts[1:-1]).strip()
        match = re.search(r"(\d+)", mem)
        if not pid or not match:
            continue
        rows.append((pid, name or "?", int(match.group(1))))
    return rows


def embedding_status(rows: Iterable[dict]) -> str:
    """One status line. GPU layers come from the row; otherwise the model is on CPU."""
    grouped: dict[str, list[dict]] = {}
    for row in rows:
        if not isinstance(row, dict) or not is_embedding(row):
            continue
        mid = _model_id(row)
        if mid:
            grouped.setdefault(mid, []).append(row)
    parts = []
    for mid, group in grouped.items():
        loaded = any(_loaded(r) or ("state" not in r and "status" not in r) for r in group)
        if not loaded:
            continue
        detail = next((gpu_offload_detail(r) for r in group if gpu_offload_detail(r)), None)
        parts.append(f"{mid} ({detail})" if detail else f"{mid} (on CPU)")
    if not parts:
        return "Embedding: none loaded"
    return "Embedding: " + ", ".join(parts)


def parse_other_vram_mb(text: str, own_pids: set[int]) -> int:
    total = 0
    for line in (text or "").splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 2:
            continue
        try:
            pid = int(parts[0])
            used = int(re.search(r"(\d+)", parts[-1]).group(1))  # type: ignore[union-attr]
        except (TypeError, ValueError, AttributeError):
            continue
        if pid not in own_pids:
            total += used
    return total


class WorkGate:
    """Set by the guard (or the hotkey) so an in-flight LM Studio request or Whisper pass stops."""

    def __init__(self):
        self.cancel = threading.Event()
        self._clients: list = []
        self._lock = threading.Lock()
        # Set by GpuService. Called between two model requests, the one point where a note can wait without
        # losing work: it returns when the work may go on, and may take as long as the user is at the PC.
        self.hold: Callable[[], None] | None = None

    def bind(self, client) -> None:
        with self._lock:
            if client not in self._clients:
                self._clients.append(client)

    def trip(self) -> None:
        self.cancel.set()
        with self._lock:
            clients = list(self._clients)
        for client in clients:
            try:
                client.close()
            except Exception:  # noqa: BLE001
                log.debug("Could not close the LM Studio client", exc_info=True)

    def clear(self) -> None:
        self.cancel.clear()

    def check(self, wait: bool = True) -> None:
        if self.cancel.is_set():
            raise GpuInterrupted("GPU hold")
        if wait and self.hold is not None:
            self.hold()
            if self.cancel.is_set():
                raise GpuInterrupted("GPU hold")


def make_manager(settings, **kw) -> "ModelManager":
    """The model manager for this engine: llama-server for the built-in one, else LM Studio's `lms`."""
    if settings.effective_mode == "local" and getattr(settings, "local_engine", "lmstudio") == "builtin":
        from .llama_server import LlamaServerManager
        return LlamaServerManager(settings, **kw)
    return ModelManager(settings, **{k: v for k, v in kw.items() if k not in ("root", "catalogue")})


def finish_chat(manager: "ModelManager", *, more_waiting: bool, interrupted: bool) -> None:
    """Drop the chat model after a failed job, an interrupt, or the last job in the queue."""
    if interrupted or not more_waiting:
        manager.unload_chat()


class ModelManager:
    """Load and unload the one chat model this tool is allowed to touch."""

    def __init__(self, settings, *, run: Callable | None = None, which: Callable | None = None,
                 models_fn: Callable[[], list[dict]] | None = None,
                 ps_fn: Callable[[], list[dict]] | None = None,
                 nvidia: Callable[[list[str]], str | None] | None = None):
        self.s = settings
        self._run = run or subprocess.run
        self._which = which or shutil.which
        self._models_fn = models_fn
        self._ps_fn = ps_fn
        self._nvidia = nvidia
        self._nvml = Nvml() if run is None and nvidia is None else None
        self._smi_cache: dict[str, tuple[float, str | None]] = {}
        self._loaded_id: str | None = None
        self._held = False                 # we loaded it (or decided to keep it) for this process
        self.whisper_active = False
        self.gate: WorkGate | None = None
        self._exit_hook: Callable[[], None] | None = None
        self.loading = False               # a model is being loaded right now
        self.job = ""                      # what the work is for, in the guard's messages
        self._told_unreachable = False     # LM Studio did not answer the last startup check, and the log says so
        # set by GpuService: stop for good and tell the user. Without it (one-off commands) the job fails with the text
        self.refuse: Callable[[str, str, guard.Reading, str | None], None] | None = None
        self._catalogue_rows: list[dict] | None = None
        self.perf: Callable[[], perf.Perf] = perf.load_perf      # the floor, read when a model is about to load
        self._whisper_seen: dict = {}      # (model, number format) -> MB Whisper really took, once measured
        self._whisper_watch: dict | None = None

    @property
    def managing(self) -> bool:
        return (self.s.effective_mode == "local" and bool(getattr(self.s, "local_manage_models", True))
                and getattr(self.s, "local_engine", "lmstudio") != "server")

    def ours_loaded(self) -> bool:
        if self.whisper_active:
            return True
        if not self.managing:
            return False
        if self._loaded_id and self._is_loaded(self._loaded_id):
            return True
        return False

    # ---- GPU numbers: NVML in this process, nvidia-smi only when NVML does not work
    def _nvidia_text(self, args: list[str], *, polling: bool = False) -> str | None:
        """`polling` is for the check that repeats all day: it must not start a process every time."""
        if self._nvidia is not None:
            return self._nvidia(args)
        if self._nvml is not None:
            try:
                return self._nvml.query(args)
            except NvmlError as e:
                log.debug("NVML: %s", e)
        if not polling:
            return self._smi_text(args)
        now = time.monotonic()
        cached = self._smi_cache.get(args[0])
        if cached is None or now - cached[0] >= SMI_FALLBACK_SECONDS:
            cached = (now, self._smi_text(args))
            self._smi_cache[args[0]] = cached
        return cached[1]

    def _smi_text(self, args: list[str]) -> str | None:
        exe = self._which("nvidia-smi")
        if not exe:
            return None
        label = "nvidia-smi " + " ".join(args[:1])
        try:
            proc = run_external([exe, *args], timeout=15, label=label, run=self._run)
        except (OSError, subprocess.TimeoutExpired) as e:
            log.info("nvidia-smi failed: %s", e)
            return None
        if proc.returncode != 0:
            return None
        return proc.stdout or ""

    def vram_of(self, process_name: str) -> int | None:
        """Dedicated GPU memory of one process, or None when nvidia-smi did not list it."""
        text = self._nvidia_text(["--query-compute-apps=pid,process_name,used_gpu_memory",
                                  "--format=csv,noheader,nounits"], polling=True)
        if text is None:
            return None
        want = (process_name or "").lower()
        best = None
        for _pid, name, mb in parse_compute_apps(text):
            if Path(name).name.lower() == want or name.lower() == want:
                best = mb if best is None else max(best, mb)
        return best

    def vram_mb(self) -> int | None:
        used, _total = self.vram_used_total()
        return used

    def vram_used_total(self, *, polling: bool = False) -> tuple[int | None, int | None]:
        """(used, total) MB of the card; with several cards, of the largest one (the one the models go to)."""
        text = self._nvidia_text(["--query-gpu=memory.used,memory.total", "--format=csv,noheader,nounits"],
                                 polling=polling)
        if not text:
            return None, None
        cards = []
        for line in text.splitlines():
            parts = [p.strip() for p in line.split(",")]
            try:
                cards.append((int(parts[0]), int(parts[1])))
            except (ValueError, IndexError):
                continue
        if not cards:
            return parse_vram_mb(text), None
        return max(cards, key=lambda c: c[1])

    # ---- the video memory that stays free
    def _store(self) -> GpuStateStore:
        return GpuStateStore(Path(self.s.system) / STATE_NAME)

    def note_load(self, text: str) -> None:
        """Where a model went and why, for the log and (through gpu-state.json) the status on screen."""
        log.info("%s", text)
        try:
            self._store().update(load_note=text)
        except OSError:
            log.debug("Could not save the load note", exc_info=True)

    def keep_floor(self) -> None:
        """Between two model requests: give video memory back when other apps took some since the load.
        Only the built-in engine places its own model; LM Studio decides for itself."""

    def whisper_attempts(self, attempts: list[tuple[str, str]], model_name: str) -> list[tuple[str, str]]:
        """The Whisper loads that leave the floor free, decided from what is free right now. Called after the
        chat model is unloaded and before Whisper starts."""
        used, total = self.vram_used_total()
        floor = self.perf().floor_mb
        kept, why = perf.plan_whisper(list(attempts), total_mb=total, used_mb=used, floor_mb=floor,
                                      model_name=model_name, seen_mb=self._whisper_seen)
        if why:
            self.note_load(why)
        on_card = bool(kept) and kept[0][0] == "cuda" and used is not None
        self._whisper_watch = {"model": model_name, "compute": kept[0][1], "before": used, "floor": floor,
                               "next": time.time() + WHISPER_CHECK_AFTER} if on_card else None
        return kept

    def whisper_done(self) -> None:
        self._whisper_watch = None

    def whisper_floor_broken(self, now: float | None = None) -> bool:
        """Polled while Whisper runs on the card. True when less than the floor is free: the caller stops the
        transcription, and the next try plans with what Whisper really took."""
        watch = self._whisper_watch
        now = time.time() if now is None else now
        if watch is None or now < watch["next"]:
            return False
        watch["next"] = now + WHISPER_CHECK_EVERY
        used, total = self.vram_used_total()
        if perf.floor_holds(total, used, watch["floor"]) is not False:
            return False
        took = max(0, used - watch["before"])
        self._whisper_seen[(watch["model"], watch["compute"])] = took + perf.FLOOR_TOLERANCE_MB
        self._whisper_watch = None
        self.note_load(f"Speech to text left only {perf.gb(total - used)} of video memory free; "
                       f"{perf.gb(watch['floor'])} must stay free, so it starts again in a smaller form.")
        return True

    # ---- the memory guard
    @property
    def in_use(self) -> bool:
        """A model of ours is loading or loaded. Answers from memory: the guard asks every two seconds."""
        return self.loading or self.whisper_active or self._held

    def read_memory(self, *, polling: bool = False) -> guard.Reading:
        return guard.read_memory(lambda: self.vram_used_total(polling=polling))

    def _refuse(self, why: str, reading: guard.Reading, suggestion: str | None = None) -> None:
        """This does not fit: stop until the user changed something, instead of trying it on them."""
        log.warning("Memory guard: %s Not loading it.", why)
        if self.refuse is None:
            from .llm import LLMUnavailable
            raise LLMUnavailable(f"{why} Use a smaller model, or close programs that use memory.")
        self.refuse("plan", why, reading, suggestion)
        raise GpuInterrupted("memory")

    def catalogue_rows(self) -> list[dict]:
        """`lms ls --json`: the models on this computer with their sizes. [] when `lms` cannot say."""
        if self._catalogue_rows is None:
            exe = self._which("lms")
            try:
                proc = run_external([exe, "ls", "--json"], timeout=30, label="lms ls", run=self._run) if exe else None
                data = json.loads(proc.stdout or "[]") if proc is not None and proc.returncode == 0 else []
            except (OSError, subprocess.TimeoutExpired, ValueError, TypeError):
                data = []
            self._catalogue_rows = [r for r in data if isinstance(r, dict)] if isinstance(data, list) else []
        return self._catalogue_rows

    def check_whisper_ram(self, attempts: list[tuple[str, str]], model_name: str) -> None:
        reading = self.read_memory()
        why = guard.whisper_ram_problem(attempts, model_name, reading)
        if why:
            self._refuse(why, reading)

    def _gpu_share(self, model_id: str, context: int) -> list[str]:
        """The `--gpu` part of `lms load`, decided from what is free right now."""
        reading = self.read_memory()
        rows = self.catalogue_rows()
        plan = guard.plan_chat(size_mb=guard.size_of(rows, model_id), context=context, reading=reading,
                               vram_floor_mb=self.perf().floor_mb)
        if not plan.ok:
            self._refuse(plan.why, reading, guard.smaller_model(rows, plan.budget_mb, model_id))
        log.info("%s", plan.why)
        return ["--gpu", plan.gpu] if plan.gpu else []

    def other_vram_mb(self) -> int | None:
        text = self._nvidia_text(["--query-compute-apps=pid,used_gpu_memory", "--format=csv,noheader,nounits"], polling=True)
        if text is None:
            return None
        return parse_other_vram_mb(text, {os.getpid()})

    def log_vram(self, when: str) -> None:
        used = self.vram_mb()
        if used is None:
            log.info("VRAM %s: nvidia-smi unavailable", when)
        else:
            log.info("VRAM %s: %d MB", when, used)

    def log_dedicated(self, when: str) -> None:
        """Dedicated used/total, then every compute app holding some of it."""
        used, total = self.vram_used_total()
        if used is None:
            log.info("Dedicated VRAM %s: nvidia-smi unavailable", when)
        elif total is None:
            log.info("Dedicated VRAM %s: %d MB", when, used)
        else:
            log.info("Dedicated VRAM %s: %d / %d MB", when, used, total)
        self.log_gpu_processes(when)

    def log_gpu_processes(self, when: str) -> None:
        text = self._nvidia_text(["--query-compute-apps=pid,process_name,used_gpu_memory",
                                  "--format=csv,noheader,nounits"])
        if text is None:
            log.info("GPU processes %s: nvidia-smi unavailable", when)
            return
        apps = parse_compute_apps(text)
        if not apps:
            log.info("GPU processes %s: none", when)
            return
        detail = "; ".join(f"{name} pid {pid} {mb} MB" for pid, name, mb in apps)
        log.info("GPU processes %s: %s", when, detail)

    def log_embedding_placement(self) -> None:
        """Say whether each loaded embedding model is on the CPU. A GPU one gets the existing warning."""
        rows = list(self.list_models()) + list(self.ps())
        offenders = {mid for mid, _detail in embedding_offenders(rows)}
        seen: set[str] = set()
        for row in rows:
            if not isinstance(row, dict) or not is_embedding(row):
                continue
            mid = _model_id(row)
            if not mid or mid in seen:
                continue
            loaded = _loaded(row) or ("state" not in row and "status" not in row)
            if not loaded:
                continue
            seen.add(mid)
            if mid not in offenders:
                log.info("Embedding %s is on CPU.", mid)
        self.check_embeddings()

    # ---- lms / REST
    def _lms(self, *args: str, timeout: float = 180):
        exe = self._which("lms")
        if not exe:
            from .llm import LLMUnavailable
            raise LLMUnavailable("The `lms` command is not on PATH, so the chat model cannot be managed.")
        label = "lms " + " ".join(args)
        try:
            proc = run_external([exe, *args], timeout=timeout, label=label, run=self._run)
        except (OSError, subprocess.TimeoutExpired) as e:
            from .llm import LLMUnavailable
            raise LLMUnavailable(f"`lms {' '.join(args)}` failed: {e}") from e
        out = " ".join(((proc.stdout or "") + " " + (proc.stderr or "")).split())[-400:]
        if proc.returncode != 0:
            from .llm import LLMUnavailable
            raise LLMUnavailable(f"`lms {' '.join(args)}` exited {proc.returncode}: {out}")
        if out:
            log.info("lms %s: %s", args[0], out)
        return proc

    def _root(self) -> str:
        base = (self.s.openai_compat_base_url or "http://localhost:1234/v1").rstrip("/")
        return re.sub(r"/v1$", "", base)

    def list_models(self) -> list[dict]:
        if self._models_fn is not None:
            return list(self._models_fn())
        url = f"{self._root()}/api/v0/models"
        try:
            response = http_call("GET", url, timeout=10, label="LM Studio model list")
        except httpx.HTTPError as e:
            log.info("LM Studio model list is not reachable: %s", e)
            return []
        if response.status_code != 200:
            return []
        try:
            data = response.json().get("data") or []
        except ValueError:
            return []
        return [m for m in data if isinstance(m, dict)]

    def ps(self) -> list[dict]:
        if self._ps_fn is not None:
            return list(self._ps_fn())
        exe = self._which("lms")
        if not exe:
            return []
        try:
            proc = run_external([exe, "ps", "--json"], timeout=30, label="lms ps", run=self._run)
        except (OSError, subprocess.TimeoutExpired):
            return []
        if proc.returncode != 0:
            return []
        try:
            data = json.loads(proc.stdout or "[]")
        except ValueError:
            return []
        if isinstance(data, dict):
            data = data.get("models") or data.get("data") or []
        return [m for m in data if isinstance(m, dict)] if isinstance(data, list) else []

    def server_reachable(self, timeout: float = 3, *, quiet: bool = False) -> bool:
        """True when port 1234 answers. A missing server is not an error."""
        if self._models_fn is not None:
            return True
        try:
            http_call("GET", f"{self._root()}/api/v0/models", timeout=timeout, label="LM Studio port 1234", quiet=quiet)
            return True
        except httpx.HTTPError:
            return False

    def ensure_server(self) -> None:
        if self.server_reachable():
            return
        log.info("LM Studio server is not reachable; trying `lms server start`.")
        try:
            self._lms("server", "start", timeout=SERVER_START_TIMEOUT)
        except Exception as e:  # noqa: BLE001  start can time out or exit non-zero
            from .llm import LLMUnavailable
            raise LLMUnavailable(SERVER_START_FAILED) from e
        deadline = time.time() + 30
        while time.time() < deadline:
            if self.server_reachable():
                log.info("LM Studio server is up.")
                return
            time.sleep(1)
        from .llm import LLMUnavailable
        raise LLMUnavailable(SERVER_START_FAILED)

    def _is_loaded(self, model_id: str, models: list[dict] | None = None) -> bool:
        rows = self.list_models() if models is None else models
        want = model_id.lower()
        return any(_loaded(m) and _model_id(m).lower() == want for m in rows)

    def _wait_until(self, model_id: str, loaded: bool, timeout: float = 120) -> bool:
        deadline = time.time() + timeout
        while True:
            if self._is_loaded(model_id) == loaded:
                return True
            if time.time() >= deadline:
                return False
            time.sleep(0.5)

    def _register_exit(self) -> None:
        if self._exit_hook is not None:
            return

        def hook() -> None:
            try:
                self.unload_chat()
            except Exception:  # noqa: BLE001
                log.debug("atexit unload failed", exc_info=True)

        self._exit_hook = hook
        atexit.register(hook)

    def managed_loaded_ids(self, models: list[dict] | None = None) -> list[str]:
        rows = self.list_models() if models is None else models
        configured = (self.s.llm_model or "auto").strip()
        found = []
        for row in rows:
            if not is_chat(row) or not _loaded(row):
                continue
            mid = _model_id(row)
            if not mid:
                continue
            if configured.lower() != "auto" and mid != configured:
                continue
            found.append(mid)
        return found

    def ensure_loaded(self) -> str | None:
        """Start the server if needed and load the chat model. No-op when management is off."""
        if not self.managing:
            return None
        if self.gate is not None:
            self.gate.check(wait=False)
        # the card is taken for the chat model here, under the file lock, so Whisper cannot start beside it
        why = self._store().claim_chat(os.getpid())
        if why:
            log.info("Not loading the chat model (%s).", why)
            raise GpuInterrupted(why)
        if self._held and self._loaded_id and self._is_loaded(self._loaded_id):
            log.info("Chat model %s is already loaded.", self._loaded_id)
            return self._loaded_id
        self.loading = True
        try:
            self.ensure_server()
            models = self.list_models()
            model_id = choose_chat_model(self.s.llm_model, models)
            if not model_id:
                from .llm import NoModelLoaded
                raise NoModelLoaded("Load a model in LM Studio (Developer tab) and start the server.")
            context = int(getattr(self.s, "local_context", 8192) or 8192)
            self.log_embedding_placement()
            self.log_dedicated("before load")
            share = self._gpu_share(model_id, context)
            # One slot: LM Studio's default of 4 copies the KV cache and, at 16k, spilled this 8 GB card.
            self._lms("load", model_id, *share, "--context-length", str(context),
                      "--parallel", "1", timeout=300)
        except BaseException:
            self.loading = False
            self._store().release_chat(os.getpid())       # nothing was loaded: the card is free for Whisper
            raise
        if not self._wait_until(model_id, True):
            log.warning("`lms load %s` finished, but the model did not report state=loaded.", model_id)
        self._loaded_id = model_id
        self._held = True
        self.loading = False
        self._register_exit()
        self.log_vram("after load")
        log.info("Chat model %s is ready (context %d, parallel 1).", model_id, context)
        if self.gate is not None and self.gate.cancel.is_set():
            self.unload_chat()
            raise GpuInterrupted("GPU hold")
        return model_id

    def unload_chat(self) -> None:
        """Unload the chat model we manage. Embeddings are never unloaded. Safe to call twice."""
        if not self.managing:
            return
        self._store().release_chat(os.getpid())
        if not self.server_reachable():
            log.info("LM Studio is not running; skipping unload.")
            self._loaded_id = None
            self._held = False
            return
        targets = []
        if self._loaded_id:
            targets.append(self._loaded_id)
        else:
            targets.extend(self.managed_loaded_ids())
        if not targets:
            self._held = False
            self._loaded_id = None
            return
        for model_id in targets:
            if not self._is_loaded(model_id):
                log.info("Chat model %s is not loaded.", model_id)
                continue
            log.info("Unloading chat model %s.", model_id)
            try:
                self._lms("unload", model_id)
            except Exception:  # noqa: BLE001
                log.warning("Could not unload chat model %s", model_id, exc_info=True)
                continue
            self._wait_until(model_id, False, timeout=60)
            self.log_vram("after unload")
        self._loaded_id = None
        self._held = False

    def check_embeddings(self) -> None:
        rows = list(self.list_models()) + list(self.ps())
        for model_id, detail in embedding_offenders(rows):
            log.warning(
                "Embedding model %s is using the GPU (%s). It should stay on the CPU. "
                "Fix: lms unload %s && lms load %s --gpu off",
                model_id, detail, model_id, model_id)

    def startup_cleanup(self) -> bool:
        """Unload a leftover chat model. False when LM Studio could not be reached, so the caller can try later."""
        if not self.server_reachable(quiet=self._told_unreachable):
            if not self._told_unreachable:        # tried again every 30 seconds: one line, not three per try
                log.info("LM Studio is not reachable; the startup check is repeated quietly until it is.")
            self._told_unreachable = True
            return False
        self._told_unreachable = False
        try:
            self.check_embeddings()
        except Exception:  # noqa: BLE001
            log.debug("Could not check embedding GPU placement", exc_info=True)
        if not self.managing:
            return True
        for model_id in self.managed_loaded_ids():
            log.info("Unloading leftover chat model %s (no job is running).", model_id)
            self._loaded_id = model_id
            self.unload_chat()
        return True

    def close(self) -> None:
        try:
            self.unload_chat()
        finally:
            if self._exit_hook is not None:
                atexit.unregister(self._exit_hook)
                self._exit_hook = None


# ------------------------------------------------------------------ guard, tray, toasts
def show_toast(text: str, on_click: Callable[[], None] | None = None, *,
               open_path: str | None = None, click_file: str | None = None) -> None:
    """Toast from a child process. `open_path` is opened on click; `click_file` is created on click."""
    del on_click  # clicks are handled in the child so this process never loads winrt
    try:
        subprocess.Popen(
            [sys.executable, "-m", "vault_ingest.notify", text[:200], open_path or "", click_file or ""],
            creationflags=_NO_WINDOW, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception as e:  # noqa: BLE001
        log.info("Toast unavailable (%s): %s", e, text)


def append_digest(vault, system: Path, title: str) -> None:
    path = Path(system) / "digest.md"
    stamp = dt.datetime.now().astimezone().replace(microsecond=0).strftime("%Y-%m-%d %H:%M")
    entry = f"## {stamp} — {title}\n"
    if path.is_file():
        text = path.read_text(encoding="utf-8").rstrip() + "\n\n" + entry
    else:
        text = ("# Ingest digest\n\nCalls moved after they were processed, "
                "and GPU pause/resume events.\n\n" + entry)
    if not text.endswith("\n"):
        text += "\n"
    if vault is not None:
        vault.write(path, text)
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def _icon_image(color: tuple[int, int, int]):
    from PIL import Image, ImageDraw
    image = Image.new("RGB", (64, 64), (0, 0, 0))
    draw = ImageDraw.Draw(image)
    draw.ellipse((8, 8, 56, 56), fill=color)
    return image


class GpuService:
    """Polls for a busy GPU, pauses both queues, and unloads what this process loaded."""

    def __init__(self, settings, rules: GpuRules, vault, *, is_companion: bool = False,
                 detect: Callable[[], BusyHit | None] | None = None,
                 meetings_dir: Path | None = None, env_file: Path | None = None,
                 idle: Callable[[], float | None] | None = None):
        self.s = settings
        self.rules = rules
        self._toml_rules = rules                         # as companion.toml has them; .env is applied on top
        self.env_file = Path(env_file) if env_file is not None else None
        self._env_stamp: tuple | None = None
        self.perf = perf.Perf()
        self._idle = idle or perf.idle_seconds
        self._idle_read: tuple[float, float | None] | None = None
        self._card: tuple[float, int | None] | None = None
        self._run_now_idle_since: float | None = None
        self._clock: Callable[[], float] = time.time
        self._sleep: Callable[[float], None] = time.sleep
        self.vault = vault
        self.is_companion = is_companion
        self.gate = WorkGate()
        self.manager = self.bind(make_manager(settings))
        self.memory = guard.MemoryGuard(
            read=lambda: self.manager.read_memory(polling=True), busy=self._memory_job, stop_work=self._memory_stop,
            run_file=guard.RunFile(Path(settings.system), "companion" if is_companion else "watcher"))
        self.gate.hold = self.safe_point
        self.store = GpuStateStore(Path(settings.system) / STATE_NAME)
        self.meetings_dir = Path(meetings_dir) if meetings_dir is not None else Path(settings.system) / "meetings"
        self._detect = detect
        self._idle_since: float | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._icon = None
        self._icons: dict = {}
        self._hotkeys = None
        self.own_ui = False
        self.server_checked = False
        # True once the chat model was unloaded for the current pause. Every later tick of the same pause
        # skips the unload (it used to hit LM Studio twice every few seconds for the whole pause).
        self._freed = False
        # (label, action, default) items the companion puts at the top of the tray menu; `default` runs on click
        self.extra_menu: list[tuple[str, Callable[[], None], bool]] = []
        self.reload(force=True)

    def bind(self, manager: ModelManager) -> ModelManager:
        """Connect a model manager to this service: the pause gate, the settings, and what to do when a model does
        not fit. A manager without them would load past the memory limits, or fail without telling anyone."""
        manager.gate, manager.perf, manager.refuse = self.gate, lambda: self.perf, self._memory_refused
        return manager

    # ---- Settings > Performance
    def reload(self, force: bool = False) -> bool:
        """Read the performance settings again when the .env file changed. `serve` and `watch` both do this
        on every check, so a change on the settings screen reaches both within seconds."""
        path = self.env_file or perf.env_file()
        try:
            stat = path.stat()
            stamp = (stat.st_mtime_ns, stat.st_size)
        except OSError:
            stamp = None
        if not force and stamp == self._env_stamp:
            return False
        self._env_stamp = stamp
        values = perf.read_env(path)
        self.rules = rules_with_env(self._toml_rules, values)
        self.perf = perf.perf_from_env(values)
        return True

    def card_mb(self) -> int | None:
        """Total video memory, asked once (and again after a minute while nvidia-smi gave nothing)."""
        now = time.monotonic()
        if self._card is None or (self._card[1] is None and now - self._card[0] > 60):
            self._card = (now, self.manager.vram_used_total()[1])
        return self._card[1]

    def idle_only(self) -> bool:
        """Whether work waits for an idle PC: the setting, else on for the built-in engine on a small card."""
        if self.perf.idle_only is not None:
            return self.perf.idle_only
        builtin = self.s.effective_mode == "local" and getattr(self.s, "local_engine", "lmstudio") == "builtin"
        return perf.idle_by_default(builtin=builtin, vram_mb=self.card_mb() if builtin else None)

    def idle_for(self) -> float | None:
        """Seconds since the user last touched keyboard or mouse; None when this system cannot tell."""
        now = time.monotonic()
        if self._idle_read is None or now - self._idle_read[0] >= 2:
            try:
                value = self._idle()
            except Exception:  # noqa: BLE001
                log.debug("Idle check failed", exc_info=True)
                value = None
            self._idle_read = (now, value)
        return self._idle_read[1]

    def idle_wait(self, state: GpuState | None = None) -> bool:
        """True while new work has to wait because the user is at the PC. Never when the system cannot tell."""
        if not self.idle_only():
            return False
        if (state or self.store.load()).run_now:
            return False
        away = self.idle_for()
        return away is not None and away < self.perf.idle_minutes * 60

    def safe_point(self) -> None:
        """Between two model requests (the work gate calls this before each one): nothing is half done here."""
        if self.manager.managing:
            self.manager.keep_floor()
        self.hold_for_idle()

    def hold_for_idle(self) -> None:
        """When the user has come back the note waits at the safe point, with nothing lost; after a short
        while it gives the card back, and when the PC is idle again it loads the model and goes on. A pause
        (or "Run now") ends the wait at once."""
        if not self.manager.managing or not self.idle_wait():
            return
        log.info("You are back at the PC: the note waits here until the PC is idle again.")
        started, freed = self._clock(), False
        while self.idle_wait():
            if self.gate.cancel.is_set() or self._stop.is_set():
                return                                    # the gate turns a pause into GpuInterrupted
            if not freed and self._clock() - started >= HOLD_UNLOAD_SECONDS:
                log.info("Still waiting: the chat model is unloaded so the card is free meanwhile.")
                self.manager.unload_chat()
                freed = True
            self._sleep(2)
        if freed:
            while self.store.transcription_active() and not self.gate.cancel.is_set():
                self._sleep(2)                            # Whisper took the card meanwhile; it goes first
            self.manager.ensure_loaded()
        log.info("The PC is idle again: the note goes on.")

    def run_now(self) -> GpuState:
        """What is waiting runs now, despite the idle rule or an automatic pause, until the queue is empty.
        A pause by hand is not lifted: Resume does that."""
        state = self.store.update(run_now=True, wait="")
        self._run_now_idle_since = None
        log.info("Run now: waiting work starts although the PC is in use.")
        if state.paused and not state.manual:
            self._auto_resume()
        return self.store.load()

    def _tend(self, now: float) -> None:
        """End "Run now" once nothing is left to run, and say in the shared state why work is waiting."""
        state = self.store.load()
        if state.run_now:
            busy = state.waiting > 0 or state.phase == "processing" or state.transcribing
            if busy:
                self._run_now_idle_since = None
            elif self._run_now_idle_since is None:
                self._run_now_idle_since = now
            elif now - self._run_now_idle_since >= RUN_NOW_GRACE_SECONDS:
                log.info("Run now is over: nothing is waiting.")
                self._run_now_idle_since = None
                state = self.store.update(run_now=False)
        want = self._waits_for(state)
        if state.wait != want:
            self.store.update(wait=want)

    def _waits_for(self, state: GpuState) -> str:
        if state.paused or state.waiting <= 0:
            return ""
        ours = (state.phase == "processing" or state.transcribing or self.manager.in_use
                or (state.chat_pid and pid_alive(state.chat_pid)))
        if not ours and self.manager.managing and self._short_of_memory():     # with a model of ours loaded this
            return "memory"                                                    # says nothing about other programs
        return "idle" if self.idle_wait(state) else ""

    # ---- memory guard
    def _memory_job(self) -> str | None:
        """The name of the running job while a model of ours is in use, for the guard."""
        if not self.manager.in_use:
            return None
        return self.manager.job or ("speech to text" if self.manager.whisper_active else "a call note")

    def _memory_hold(self, cause: str, *, detail: str = "", job: str = "", reading: guard.Reading | None = None,
                     suggestion: str | None = None) -> None:
        """Pause until the user resumes, unload, and say why. The pause is on disk, so it survives a restart."""
        text = guard.note_text(
            cause, job=job, detail=detail, reading=reading, model=str(self.s.llm_model or ""), suggestion=suggestion,
            builtin=getattr(self.s, "local_engine", "lmstudio") == "builtin",
            vram_floor_mb=self.manager.perf().floor_mb,
            when=dt.datetime.now().astimezone().strftime("%Y-%m-%d %H:%M"))
        # the pause first: when the computer is about to freeze, everything after this line may come too late
        try:
            self.store.claim_pause(reason=guard.reason_text(cause), manual=True, until=None)
        finally:
            self.gate.trip()                  # the running job stops also when the pause could not be saved
        note = Path(self.s.system) / guard.NOTE_NAME
        try:
            note.parent.mkdir(parents=True, exist_ok=True)
            note.write_text(text, encoding="utf-8")
        except OSError:
            log.exception("Could not write %s", note)
        log.warning("%s", guard.toast_text(cause))
        show_toast(guard.toast_text(cause), open_path=str(note))
        self._freed = False
        self._free_once()
        self._paint("paused")
        try:
            append_digest(self.vault, self.s.system, guard.reason_text(cause))
        except Exception:  # noqa: BLE001
            log.exception("Could not append the stop to the digest")

    def _memory_stop(self, cause: str, reading: guard.Reading, job: str) -> None:
        self._memory_hold(cause, job=job, reading=reading)

    def _memory_refused(self, cause: str, why: str, reading: guard.Reading, suggestion: str | None) -> None:
        self._memory_hold(cause, detail=why, job=self.manager.job, reading=reading, suggestion=suggestion)

    def _check_last_run(self) -> None:
        """A run file from a process that is gone: the last run was cut off while a model was loaded. When the
        computer was short of memory then, or this is the second time in a row, the job is not started again."""
        last = self.memory.run_file.cut_off()
        if last is None:
            return
        log.warning("The last run was cut off while working on %s (%s).", last["job"] or "a call", last["read"])
        if last["tight"] or last["again"]:
            self._memory_hold("restart" if last["tight"] else "repeat", job=last["job"],
                              detail=f"Last reading before that: {last['read']}")

    def start(self, *, tray: bool = False) -> None:
        activate(self.manager)
        self._check_last_run()
        self.memory.start()
        try:
            self.server_checked = bool(self.manager.startup_cleanup())
        except Exception:  # noqa: BLE001
            log.exception("Could not clean up a leftover chat model")
            self.server_checked = False
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="gpu-guard", daemon=True)
        self._thread.start()
        if tray:
            self.claim_ui()

    def stop(self) -> None:
        self._stop.set()
        self.memory.stop()
        try:
            self.manager.close()
        except Exception:  # noqa: BLE001
            log.exception("Could not unload the chat model while stopping")
        if current_manager() is self.manager:
            activate(None)
        self._drop_tray(announce=False)

    def retry_startup_cleanup(self) -> bool:
        """One more leftover-model check. Stops for good once LM Studio has answered."""
        if self.server_checked:
            return True
        try:
            self.server_checked = bool(self.manager.startup_cleanup())
        except Exception:  # noqa: BLE001
            log.exception("Could not clean up a leftover chat model")
            self.server_checked = False
        return self.server_checked

    def start_blocked(self, now: dt.datetime | None = None) -> str | None:
        """Why a new GPU job must wait, or None when it may start. Does not cancel a running job."""
        if self.store.transcription_active():
            return "transcription"
        state = self.store.load()
        if state.paused:
            return state.reason or "paused"
        if meeting_active(self.meetings_dir, now=now):
            return "meeting"
        if self.manager.managing and self._short_of_memory():
            return "memory"
        if state.chat_pid and state.chat_pid != os.getpid() and pid_alive(state.chat_pid):
            return "note"                                 # the other engine process has the chat model on the card
        if self.idle_wait(state):
            return "idle"
        return None

    def _short_of_memory(self) -> bool:
        """Other programs already use the memory. Nothing of ours runs, so this only waits and tells nobody."""
        reading = guard.read_memory()
        return reading.ram_free is not None and reading.ram_free < guard.ram_floor_mb(reading.ram_total)

    def set_counts(self, *, inbox: int | None = None, recordings: int | None = None,
                   phase: str | None = None) -> None:
        fields = {}
        if inbox is not None:
            fields["inbox"] = inbox
        if recordings is not None:
            fields["recordings"] = recordings
        if phase is not None:
            fields["phase"] = phase
        if fields:
            state = self.store.update(**fields)
            self._paint(state.phase)

    def detect(self) -> BusyHit | None:
        if self._detect is not None:
            return self._detect()
        try:
            procs = list_processes()
            # Cheap check first: a known game process answers without asking nvidia-smi
            # (running nvidia-smi every few seconds during a game can itself cause hitches).
            quick = detect_busy(procs, None, None, True, self.rules, for_pause=True)
            if quick is not None:
                return quick
            foreground = foreground_window()
            foreground_vram = self.manager.vram_of(foreground.process) if foreground and foreground.process else None
            ours = self.manager.ours_loaded() or self.store.transcription_active()
            return detect_busy(procs, foreground, self.manager.other_vram_mb(),
                               ours, self.rules, foreground_vram_mb=foreground_vram, for_pause=True)
        except Exception:  # noqa: BLE001
            log.exception("GPU busy check failed")
            return None

    def tick(self, now: float | None = None) -> None:
        now = time.time() if now is None else now
        if not self.is_companion and self.own_ui and _companion_running(self.s.system / "companion.lock"):
            self._drop_tray(announce=True)
        self.reload()
        self._tend(now)
        if self.store.clear_expired_hold(now):
            log.info("The one-hour GPU hold ended.")
            self.gate.clear()
            self._idle_since = None
            if self.detect() is None:
                waiting = self.store.load().waiting
                self._announce(f"Resumed processing ({waiting} calls waiting)")
                self._paint("idle")
                return
        state = self.store.load()
        if state.manual and state.paused:
            self.gate.trip()
            self._free_once()
            self._paint("paused")
            return
        hit = None if state.run_now else self.detect()    # "Run now" overrides the rules, not a pause by hand
        if hit is not None:
            self._idle_since = None
            self._pause(hit.paused_text(), manual=False, until=None, reason=hit.reason())
            return
        state = self.store.load()
        if state.paused and not state.manual:
            if self._idle_since is None:
                self._idle_since = now
                log.info("GPU is free; processing resumes in %.0f seconds if it stays free.",
                         self.rules.resume_after_seconds)
            elif now - self._idle_since >= self.rules.resume_after_seconds:
                self._auto_resume()
            return
        self._idle_since = None
        if not state.paused:
            self._freed = False
            self.gate.clear()
            self._paint(state.phase if state.phase != "paused" else "idle")

    def free(self, *, hours: float | None) -> None:
        until = None if hours is None else time.time() + hours * 3600
        reason = "until you resume" if hours is None else "for 1 hour"
        text = "Paused: GPU held until you resume" if hours is None else "Paused: GPU held for 1 hour"
        self.store.update(run_now=False, wait="")
        self._pause(text, manual=True, until=until, reason=reason)

    def resume(self) -> None:
        self._freed = False
        waiting = self.store.load().waiting
        changed = self.store.force_resume()
        self._idle_since = None
        self.gate.clear()
        self._paint("idle")
        if changed:
            self._announce(f"Resumed processing ({waiting} calls waiting)")

    def toggle(self) -> None:
        if self.store.load().paused:
            self.resume()
        else:
            self.free(hours=None)

    def status_lines(self) -> list[str]:
        return format_status(self.manager, self.store.load())

    def _pause(self, text: str, *, manual: bool, until: float | None, reason: str | None = None) -> None:
        why = reason if reason is not None else text
        changed = self.store.claim_pause(reason=why, manual=manual, until=until)
        self.gate.trip()
        if changed:
            self._freed = False
        self._free_once()
        self._paint("paused")
        if changed:
            self._announce(text, auto=not manual)

    def _free_once(self) -> None:
        """Unload the chat model once per pause, not on every poll."""
        if self._freed:
            return
        try:
            self.manager.unload_chat()
        except Exception:  # noqa: BLE001
            log.exception("Could not unload the chat model while pausing")
        self._freed = True

    def _auto_resume(self) -> None:
        waiting = self.store.load().waiting
        if not self.store.claim_auto_resume():
            self.gate.clear()
            return
        self._idle_since = None
        self.gate.clear()
        self._paint("idle")
        self._announce(f"Resumed processing ({waiting} calls waiting)", auto=True)

    def _announce(self, text: str, *, auto: bool = False) -> None:
        """Log and digest always. The notification only for what the user did by hand, unless they asked for
        one on automatic pauses too: the usual cause is a game, the worst moment for a notification."""
        log.info("%s", text)
        if not auto or self.perf.notify:
            show_toast(text)
        try:
            append_digest(self.vault, self.s.system, text)
        except Exception:  # noqa: BLE001
            log.exception("Could not append the GPU event to the digest")

    def _loop(self) -> None:
        while not self._stop.wait(self.rules.poll_seconds):
            try:
                self.tick()
            except Exception:  # noqa: BLE001
                log.exception("GPU check failed")

    def claim_ui(self) -> bool:
        """One tray icon and one pause hotkey. The companion wins when it is running."""
        if not self.is_companion and _companion_running(self.s.system / "companion.lock"):
            return False
        self.own_ui = True
        self.start_tray()
        return True

    def attach_hotkey(self, start_hotkeys) -> None:
        if not self.own_ui or not self.rules.hotkey or self._hotkeys is not None:
            return
        self._hotkeys = start_hotkeys({self.rules.hotkey: self.toggle})

    def _tray_actions(self) -> list[tuple[str, Callable[[], None], bool] | None]:
        """The menu, top to bottom. None is a separator."""
        items: list = list(self.extra_menu)
        if items:
            items.append(None)
        items += [("Free GPU for 1 hour", lambda: self.free(hours=1), False),
                  ("Free GPU until I resume", lambda: self.free(hours=None), False),
                  ("Resume", self.resume, False),
                  ("Status", lambda: show_toast(" | ".join(self.status_lines())), False)]
        return items

    def _start_child_tray(self) -> None:
        """macOS and Linux: the icon runs in a helper process (macOS only allows it on a main thread)."""
        from .ui_child import ChildUI

        actions = self._tray_actions()
        spec_items: list = []
        by_id: dict[str, Callable[[], None]] = {}
        for i, item in enumerate(actions):
            if item is None:
                spec_items.append("-")
                continue
            label, action, default = item
            by_id[str(i)] = action
            spec_items.append({"id": str(i), "label": label, "default": default})

        def on_event(kind: str, item_id: str) -> None:
            action = by_id.get(item_id)
            if kind == "click" and action is not None:
                threading.Thread(target=self._safe, args=(action,), name="tray-action", daemon=True).start()

        try:
            self._icon = ChildUI("tray", {"title": "Vault ingest", "icon": "idle", "items": spec_items}, on_event)
        except Exception as e:  # noqa: BLE001
            log.warning("No tray icon (%s). Install pystray, and on Linux a tray: "
                        "libayatana-appindicator or a desktop with a system tray.", e)
            self._icon = None
            return
        self._icons = {"idle": "idle", "processing": "processing", "paused": "paused"}
        log.info("Tray icon is up. Hotkey %s toggles pause.", self.rules.hotkey or "(off)")

    def start_tray(self) -> None:
        if self._icon is not None:
            return
        if sys.platform != "win32":
            self._start_child_tray()
            return
        try:
            import pystray
        except ImportError:
            log.warning("pystray is not installed, so there is no tray icon. Run: pip install pystray")
            return
        try:
            self._icons = {
                "idle": _icon_image((120, 120, 120)),
                "processing": _icon_image((70, 130, 220)),
                "paused": _icon_image((220, 160, 40)),
            }
        except Exception as e:  # noqa: BLE001
            log.warning("Could not draw the tray icon: %s", e)
            return
        def run(action):
            def handler(_icon, _item):
                threading.Thread(target=self._safe, args=(action,), name="tray-action", daemon=True).start()
            return handler

        extra = [pystray.MenuItem(label, run(action), default=default) for label, action, default in self.extra_menu]
        if extra:
            extra.append(pystray.Menu.SEPARATOR)
        menu = pystray.Menu(
            *extra,
            pystray.MenuItem("Free GPU for 1 hour", lambda _icon, _item: self.free(hours=1)),
            pystray.MenuItem("Free GPU until I resume", lambda _icon, _item: self.free(hours=None)),
            pystray.MenuItem("Resume", lambda _icon, _item: self.resume()),
            pystray.MenuItem("Status", lambda _icon, _item: show_toast(" | ".join(self.status_lines()))),
        )
        self._icon = pystray.Icon("vault-ingest", self._icons["idle"], "Vault ingest", menu=menu)
        threading.Thread(target=self._icon.run, name="vault-ingest-tray", daemon=True).start()
        log.info("Tray icon is up. Hotkey %s toggles pause.", self.rules.hotkey or "(off)")

    @staticmethod
    def _safe(action: Callable[[], None]) -> None:
        try:
            action()
        except Exception:  # noqa: BLE001
            log.exception("Tray action failed")

    def _drop_tray(self, *, announce: bool) -> None:
        had_icon = self._icon is not None
        self.own_ui = False
        if self._hotkeys is not None:
            try:
                self._hotkeys.stop()
            except Exception:  # noqa: BLE001
                log.debug("Could not stop the pause hotkey", exc_info=True)
            self._hotkeys = None
        if self._icon is not None:
            try:
                self._icon.stop()
            except Exception:  # noqa: BLE001
                log.debug("Could not stop the tray icon", exc_info=True)
            self._icon = None
        if announce and had_icon:
            log.info("The meeting companion has the tray icon.")

    def _paint(self, phase: str) -> None:
        if self._icon is None or phase not in self._icons:
            return
        if hasattr(self._icon, "send"):                     # helper-process tray (macOS, Linux)
            self._icon.send(f"icon {phase}")
            self._icon.send(f"title Vault ingest — {phase}")
            return
        try:
            self._icon.icon = self._icons[phase]
            self._icon.title = f"Vault ingest — {phase}"
        except Exception:  # noqa: BLE001
            log.debug("Could not update the tray icon", exc_info=True)


def format_status(manager: ModelManager, state: GpuState) -> list[str]:
    try:
        models = manager.list_models()
    except Exception:  # noqa: BLE001
        models = []
    loaded = manager.managed_loaded_ids(models)
    configured = (manager.s.llm_model or "auto").strip()
    if loaded:
        chat = ", ".join(loaded) + " (loaded)"
    elif configured.lower() == "auto":
        chat = "none loaded"
    else:
        chat = f"{configured} (not loaded)"
    try:
        extra = manager.ps()
    except Exception:  # noqa: BLE001
        extra = []
    vram = manager.vram_mb()
    if state.paused and state.manual and state.until is None:
        why = f"yes — {state.reason} (until you resume)"
    elif state.paused and state.manual and state.until is not None:
        left = max(0, int(state.until - time.time()))
        why = f"yes — {state.reason} ({left // 60} min left)"
    elif state.paused:
        why = f"yes — {state.reason} (resumes 60s after the GPU is free)"
    else:
        why = "no"
    lines = [
        f"Chat model: {chat}",
        embedding_status(list(models) + list(extra)),
        f"VRAM: {vram if vram is not None else 'unknown'} MB",
        f"Queue: {state.inbox} inbox, {state.recordings} recordings",
        f"Paused: {why}",
        f"Phase: {state.phase}",
    ]
    return lines


def _companion_running(lock_path: Path) -> bool:
    if not lock_path.is_file():
        return False
    try:
        pid = int(lock_path.read_text(encoding="utf-8").split()[0])
    except (OSError, ValueError, IndexError):
        return False
    if pid == os.getpid():
        return False
    try:
        import psutil
        if not psutil.pid_exists(pid):
            return False
        cmd = " ".join(psutil.Process(pid).cmdline()).lower()
    except Exception:  # noqa: BLE001
        return False
    return "companion" in cmd


def open_service(settings, vault, *, is_companion: bool) -> GpuService:
    rules = GpuRules()
    try:
        from .watcher_meetings import DEFAULT_CONFIG, load_config
        if DEFAULT_CONFIG.is_file():
            rules = load_config().gpu
    except SystemExit as e:
        log.warning("%s", e)
    except Exception:  # noqa: BLE001
        log.exception("Could not read GPU rules from companion.toml")
    return GpuService(settings, rules, vault, is_companion=is_companion)
