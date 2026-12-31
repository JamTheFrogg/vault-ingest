"""Keeping the computer usable while the AI works: the settings of Settings > Performance, the video memory
that always stays free, how long the user has been away, and low process priority.

Everything here is plain logic with no state of its own; `gpu.py` and `llama_server.py` apply it. The settings
are `.env` keys (the settings screen writes them one line at a time), read again whenever the file changes, so
`serve` and its `watch` child follow the same rules without a restart.
"""
from __future__ import annotations

import ctypes
import logging
import math
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

log = logging.getLogger("vault_ingest")

SMALL_CARD_MB = 8704              # "8 GB or less": a card sold as 8 GB reports 8188 to 8192 MiB
DEFAULT_FLOOR_MB = 2048           # video memory left for Windows, the browser and the desktop
MAX_FLOOR_MB = 16384
DEFAULT_IDLE_MINUTES = 3.0
FLOOR_TOLERANCE_MB = 96           # nvidia-smi rounds, and the desktop's own use moves by a few MB
MIN_CARD_BUDGET_MB = 1024         # below this a card holds too little of the model to be worth its start-up cost
MIN_CARD_SHARE = 0.15
CARD_OVERHEAD_MB = 400            # the CUDA context and work buffers of llama-server, besides weights and context
CONTEXT_MB_PER_1K = 110           # rough KV cache per 1,000 tokens of context; llama-server measures the real one
PROJECTOR_MARGIN = 1.1            # the image projector needs a little more than its file size
MAX_FLOOR_ATTEMPTS = 3            # loads with fewer layers before the model goes to the processor

# .env keys, as Settings > Performance writes them
KEY_FLOOR, KEY_IDLE, KEY_IDLE_MINUTES = "GPU_VRAM_FLOOR_MB", "GPU_IDLE_ONLY", "GPU_IDLE_MINUTES"
KEY_APPS, KEY_GAMES, KEY_FULLSCREEN = "GPU_PRIORITY_APPS", "GPU_GAMES", "GPU_FULLSCREEN"
KEY_VRAM, KEY_RESUME, KEY_NOTIFY = "GPU_VRAM_MB", "GPU_RESUME_SECONDS", "GPU_PAUSE_NOTIFY"
KEYS = (KEY_FLOOR, KEY_IDLE, KEY_IDLE_MINUTES, KEY_APPS, KEY_GAMES, KEY_FULLSCREEN, KEY_VRAM, KEY_RESUME, KEY_NOTIFY)
APP_SEPARATOR = "|"               # no Windows file name contains it


# ------------------------------------------------------------------ settings
@dataclass(frozen=True)
class Perf:
    floor_mb: int = DEFAULT_FLOOR_MB
    idle_only: bool | None = None          # None: by hardware, on for the built-in engine on a card of 8 GB or less
    idle_minutes: float = DEFAULT_IDLE_MINUTES
    notify: bool = False                   # a notification when an automatic pause starts or ends


def env_file(argv: list[str] | None = None) -> Path:
    """The .env this process reads: `--env <file>` on its command line (`serve` passes it on to `watch`), else
    the one in the data folder."""
    from .config import home

    argv = sys.argv if argv is None else argv
    for i, arg in enumerate(argv):
        if arg == "--env" and i + 1 < len(argv):
            return Path(argv[i + 1])
        if arg.startswith("--env="):
            return Path(arg.split("=", 1)[1])
    return home() / ".env"


def read_env(path: Path | None = None) -> dict[str, str]:
    """The performance keys: this process's environment, then the .env file as it is now (the file wins,
    because the settings screen may have changed it after this process started)."""
    values = {k: os.environ[k] for k in KEYS if k in os.environ}
    path = Path(path) if path is not None else env_file()
    try:
        from dotenv import dotenv_values

        if path.is_file():
            values.update({k: v for k, v in dotenv_values(path).items() if k in KEYS and v is not None})
    except Exception:  # noqa: BLE001  an unreadable .env must not stop the GPU guard
        log.debug("Could not read %s", path, exc_info=True)
    return values


def as_bool(raw: str | None) -> bool | None:
    text = (raw or "").strip().lower()
    if text in ("1", "true", "yes", "on"):
        return True
    if text in ("0", "false", "no", "off"):
        return False
    return None                              # empty, "auto" or unreadable: the default applies


def _number(raw: str | None, default: float, low: float, high: float) -> float:
    try:
        value = float(str(raw).strip())
    except (TypeError, ValueError):
        return default
    return default if math.isnan(value) else min(high, max(low, value))


def perf_from_env(values: dict[str, str]) -> Perf:
    return Perf(floor_mb=int(_number(values.get(KEY_FLOOR), DEFAULT_FLOOR_MB, 0, MAX_FLOOR_MB)),
                idle_only=as_bool(values.get(KEY_IDLE)),
                idle_minutes=_number(values.get(KEY_IDLE_MINUTES), DEFAULT_IDLE_MINUTES, 0.5, 240),
                notify=bool(as_bool(values.get(KEY_NOTIFY))))


def load_perf(path: Path | None = None) -> Perf:
    return perf_from_env(read_env(path))


def split_apps(raw: str | None) -> tuple[str, ...]:
    """`GPU_PRIORITY_APPS=Photoshop.exe|Resolve.exe` as names, in order, without repeats."""
    seen, names = set(), []
    for part in (raw or "").split(APP_SEPARATOR):
        name = part.strip()
        if name and name.lower() not in seen:
            seen.add(name.lower())
            names.append(name)
    return tuple(names)


def app_name(raw: str) -> str:
    """What the list keeps for a picked program: its file name. `C:\\Tools\\Editor\\Editor.exe` -> `Editor.exe`."""
    name = re.split(r"[\\/]", (raw or "").strip().strip('"'))[-1].strip()
    if not name or len(name) > 120 or any(c in name for c in '|\r\n<>:"?*') or name in (".", ".."):
        raise ValueError(f"not a program name: {raw!r}")
    return name


def idle_by_default(*, builtin: bool, vram_mb: int | None) -> bool:
    """Wait for an idle PC unless told otherwise: the built-in engine on a card of 8 GB or less."""
    return bool(builtin and vram_mb is not None and vram_mb <= SMALL_CARD_MB)


# ------------------------------------------------------------------ video memory that stays free
@dataclass(frozen=True)
class LoadPlan:
    """Where the built-in chat model goes. `layers` None lets llama-server choose as many layers as fit while
    `fit_target_mb` stays free; a number is exactly that many; device `cpu` is none at all."""
    device: str                    # gpu | cpu
    layers: int | None
    fit_target_mb: int
    projector_on_card: bool
    budget_mb: int | None          # what the model may take: free now minus the floor; None when unreadable
    share: float | None            # estimated part of the model that fits (1.0 = all of it)
    reason: str                    # one plain sentence, for the log and the screen

    @property
    def on_card(self) -> bool:
        return self.device == "gpu"


def gb(mb: float) -> str:
    return f"{mb / 1024:.1f} GB"


def context_mb(context: int) -> int:
    return int(max(0, context) / 1000 * CONTEXT_MB_PER_1K)


def plan_load(*, total_mb: int | None, used_mb: int | None, floor_mb: int, model_mb: int, projector_mb: int = 0,
              context: int = 8192, backend: str = "cuda") -> LoadPlan:
    """Decide, before anything is loaded, whether the chat model may use the card and how much of it.

    The model may take what is free now minus the floor. If that is too little to be useful, the model runs on
    the processor. Otherwise llama-server picks the layer count itself, told to leave the floor free
    (`--fit-target`); it does not count the image projector, so the projector's size is added to the margin,
    or the projector stays on the processor when the model does not fit whole.
    """
    floor_mb = max(0, int(floor_mb))
    if backend == "cpu":
        return LoadPlan("cpu", 0, 0, False, None, 0.0, "No graphics card is used; the model runs on the processor.")
    if total_mb is None or used_mb is None or total_mb <= 0:
        # AMD, Intel and Apple graphics: there is no nvidia-smi to read, so llama-server's own margin is the
        # only guard, and nothing can be checked afterwards
        return LoadPlan("gpu", None, floor_mb + int(projector_mb * PROJECTOR_MARGIN), True, None, None,
                        f"Video memory cannot be read on this system; the model is told to leave {gb(floor_mb)} free.")
    free = max(0, total_mb - used_mb)
    budget = free - floor_mb
    fixed = CARD_OVERHEAD_MB + context_mb(context)
    share = max(0.0, min(1.0, (budget - fixed) / model_mb)) if model_mb > 0 else 0.0
    if budget < MIN_CARD_BUDGET_MB or share < MIN_CARD_SHARE:
        return LoadPlan("cpu", 0, 0, False, budget, 0.0,
                        f"{gb(free)} of video memory is free and {gb(floor_mb)} stays free for the desktop, "
                        "so the model runs on the processor. That is slower.")
    whole = budget >= fixed + model_mb + projector_mb * PROJECTOR_MARGIN
    if whole:
        return LoadPlan("gpu", None, floor_mb + int(projector_mb * PROJECTOR_MARGIN), True, budget, 1.0,
                        f"The model fits on the graphics card with {gb(floor_mb)} left free for the desktop.")
    return LoadPlan("gpu", None, floor_mb, False, budget, share,
                    f"About {round(share * 100)}% of the model fits on the graphics card while {gb(floor_mb)} stays "
                    "free for the desktop; the rest runs on the processor. That is slower.")


def fewer_layers(*, total_mb: int, used_mb: int, floor_mb: int, offloaded: tuple[int, int] | None, model_mb: int,
                 ours_mb: int | None = None, tolerance_mb: int = FLOOR_TOLERANCE_MB) -> int | None:
    """After a load: None when the floor holds, or when nothing of the model is on the card (giving layers
    back cannot help then); else how many layers to load instead. 0 means the processor."""
    free = total_mb - used_mb
    if free >= floor_mb - tolerance_mb:
        return None
    if offloaded is None:
        # the server did not say how many layers it placed: if the load took card memory, take it all back
        return 0 if ours_mb is not None and ours_mb > tolerance_mb else None
    on_card, of = offloaded
    if on_card <= 0 or of <= 0:
        return None
    short = floor_mb - free
    # the smaller per-layer figure gives back more layers than needed rather than fewer
    per_layer = model_mb / of if model_mb > 0 else 0.0
    if ours_mb and ours_mb > 0:
        per_layer = min(per_layer, ours_mb / on_card) if per_layer > 0 else ours_mb / on_card
    give_back = math.ceil(short / max(per_layer, 1.0)) + 1
    return max(0, on_card - give_back)


def floor_holds(total_mb: int | None, used_mb: int | None, floor_mb: int,
                tolerance_mb: int = FLOOR_TOLERANCE_MB) -> bool | None:
    """None when the card cannot be read."""
    if total_mb is None or used_mb is None or total_mb <= 0:
        return None
    return total_mb - used_mb >= floor_mb - tolerance_mb


# What faster-whisper holds on the card while it transcribes, by model and number format. From the
# faster-whisper benchmarks (large: 4.8 GB as float16, 3.1 GB as int8), rounded up; an unknown model counts as large.
WHISPER_MB = (("turbo", 2700, 1800), ("distil", 2700, 1800), ("large", 4900, 3300), ("medium", 2700, 1800),
              ("small", 1400, 1000), ("base", 800, 600), ("tiny", 700, 500))


def whisper_mb(model_name: str, compute: str) -> int:
    name = (model_name or "").lower()
    row = next((r for r in WHISPER_MB if r[0] in name), WHISPER_MB[2])
    return row[1] if compute == "float16" else row[2]


def plan_whisper(attempts: list[tuple[str, str]], *, total_mb: int | None, used_mb: int | None, floor_mb: int,
                 model_name: str, seen_mb: dict | None = None) -> tuple[list[tuple[str, str]], str | None]:
    """The (device, number format) loads Whisper may try, in order, and one sentence when the floor changed
    them. A card load is kept only when it leaves the floor free; when none does, Whisper runs on the
    processor, also when the card was asked for by name."""
    if total_mb is None or used_mb is None or total_mb <= 0 or not any(dev == "cuda" for dev, _ in attempts):
        return list(attempts), None
    budget = total_mb - used_mb - floor_mb
    seen_mb = seen_mb or {}
    kept = []
    for dev, compute in attempts:
        need = max(whisper_mb(model_name, compute), int(seen_mb.get((model_name, compute), 0)))
        if dev != "cuda" or need <= budget:
            kept.append((dev, compute))
    if kept == list(attempts):
        return kept, None
    if not any(dev == "cuda" for dev, _ in kept):
        kept = [(d, c) for d, c in kept if d != "cuda"] or [("cpu", "int8")]
        return kept, (f"{gb(max(0, total_mb - used_mb))} of video memory is free and {gb(floor_mb)} stays free for "
                      "the desktop, so speech to text runs on the processor. That is slower.")
    return kept, (f"Speech to text uses the smaller number format so {gb(floor_mb)} of video memory stays free "
                  "for the desktop.")


# ------------------------------------------------------------------ low priority
BELOW_NORMAL_PRIORITY_CLASS = 0x00004000
NICE = 10


def background_flags(os_name: str | None = None) -> int:
    """`creationflags` for a worker process: no console window, and on Windows below-normal priority, so the
    desktop and whatever the user is doing always go first."""
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    if (os_name or os.name) == "nt":
        flags |= BELOW_NORMAL_PRIORITY_CLASS
    return flags


def lower_priority(pid: int, os_name: str | None = None) -> bool:
    """Unix: nice the process (Windows got its priority class when it was created). True when it is now low."""
    if (os_name or os.name) == "nt":
        return True
    try:
        os.setpriority(os.PRIO_PROCESS, int(pid), NICE)
        return True
    except (OSError, AttributeError, ValueError) as e:
        log.info("Could not lower the priority of process %s: %s", pid, e)
        return False


# ------------------------------------------------------------------ how long the user has been away
def idle_seconds() -> float | None:
    """Seconds since the last key press or mouse movement on this computer, or None when this system has no way
    to tell (then work is not held back, and the settings screen says so)."""
    try:
        if sys.platform == "win32":
            return _idle_windows()
        if sys.platform == "darwin":
            return _idle_macos()
        return _idle_linux()
    except Exception:  # noqa: BLE001  a missing library or a desktop without the service
        log.debug("Idle time is not available", exc_info=True)
        return None


def idle_source() -> str | None:
    """Which of the system's services answers, for the settings screen: None when none does."""
    if idle_seconds() is None:
        return None
    if sys.platform == "win32":
        return "windows"
    if sys.platform == "darwin":
        return "macos"
    return _LINUX_SOURCE or "linux"


def _idle_windows() -> float | None:
    class LASTINPUTINFO(ctypes.Structure):
        _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]

    info = LASTINPUTINFO()
    info.cbSize = ctypes.sizeof(LASTINPUTINFO)
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    if not user32.GetLastInputInfo(ctypes.byref(info)):
        return None
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetTickCount.restype = ctypes.c_uint
    return tick_gap(kernel32.GetTickCount(), info.dwTime) / 1000.0


def tick_gap(now: int, then: int) -> int:
    """Milliseconds between two 32-bit tick counts; the counter starts again from 0 every 49.7 days."""
    return (int(now) - int(then)) & 0xFFFFFFFF


def _idle_macos() -> float | None:
    # CGEventSourceSecondsSinceLastEventType(kCGEventSourceStateCombinedSessionState, kCGAnyInputEventType)
    lib = ctypes.CDLL("/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices")
    fn = lib.CGEventSourceSecondsSinceLastEventType
    fn.restype = ctypes.c_double
    fn.argtypes = [ctypes.c_int32, ctypes.c_uint32]
    seconds = float(fn(0, 0xFFFFFFFF))
    return seconds if seconds >= 0 else None


_LINUX_SOURCE: str | None = None
MUTTER = ["gdbus", "call", "--session", "--dest", "org.gnome.Mutter.IdleMonitor", "--object-path",
          "/org/gnome/Mutter/IdleMonitor/Core", "--method", "org.gnome.Mutter.IdleMonitor.GetIdletime"]


def parse_mutter(text: str) -> float | None:
    """`(uint64 4211,)` from GNOME's idle monitor, in milliseconds."""
    match = re.search(r"uint64\s+(\d+)", text or "")
    return int(match.group(1)) / 1000.0 if match else None


def _idle_linux(run: Callable | None = None, which: Callable = shutil.which) -> float | None:
    """GNOME (Wayland and X11) through its idle monitor, else the X screen-saver extension. Other Wayland
    desktops have no common way to ask, so the answer there is None."""
    global _LINUX_SOURCE
    if _LINUX_SOURCE in (None, "gnome") and which("gdbus"):
        try:
            proc = (run or subprocess.run)(MUTTER, capture_output=True, text=True, timeout=3, stdin=subprocess.DEVNULL)
            seconds = parse_mutter(proc.stdout) if proc.returncode == 0 else None
        except (OSError, subprocess.TimeoutExpired):
            seconds = None
        if seconds is not None:
            _LINUX_SOURCE = "gnome"
            return seconds
    if os.environ.get("DISPLAY"):
        seconds = _idle_x11()
        if seconds is not None:
            _LINUX_SOURCE = "x11"
            return seconds
    return None


def _idle_x11() -> float | None:
    class XScreenSaverInfo(ctypes.Structure):
        _fields_ = [("window", ctypes.c_ulong), ("state", ctypes.c_int), ("kind", ctypes.c_int),
                    ("til_or_since", ctypes.c_ulong), ("idle", ctypes.c_ulong), ("eventMask", ctypes.c_ulong)]

    try:
        x11, xss = ctypes.CDLL("libX11.so.6"), ctypes.CDLL("libXss.so.1")
    except OSError:
        return None
    x11.XOpenDisplay.restype = ctypes.c_void_p
    x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
    x11.XDefaultRootWindow.restype = ctypes.c_ulong
    x11.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
    x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
    xss.XScreenSaverAllocInfo.restype = ctypes.POINTER(XScreenSaverInfo)
    xss.XScreenSaverQueryInfo.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(XScreenSaverInfo)]
    display = x11.XOpenDisplay(None)
    if not display:
        return None
    try:
        info = xss.XScreenSaverAllocInfo()
        if not info or not xss.XScreenSaverQueryInfo(display, x11.XDefaultRootWindow(display), info):
            return None
        seconds = info.contents.idle / 1000.0
        x11.XFree.argtypes = [ctypes.c_void_p]
        x11.XFree(info)
        return seconds
    finally:
        x11.XCloseDisplay(display)
