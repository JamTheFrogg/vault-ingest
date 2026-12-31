"""The memory guard: vault-ingest must never make the computer unusable.

Three layers, for normal memory and for video memory:
1. before a model is loaded, `plan_chat` and `whisper_ram_problem` work out whether it fits;
2. while a model of ours is loaded, `MemoryGuard` reads the memory every two seconds and stops the work at once
   when the computer is about to run out, or already hardly responds;
3. a run that ended without a clean stop (a freeze, a forced restart) is noticed at the next start, so the same
   job does not freeze the computer again right after signing in.

A stop is a pause that lasts until the user resumes, also after a restart. The recording stays in the inbox.
Nothing here starts another program: a guard that costs memory would be part of the problem.
"""
from __future__ import annotations

import ctypes
import json
import logging
import os
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from . import perf
from .perf import gb

log = logging.getLogger("vault_ingest")

POLL_SECONDS = 2.0
SUSTAINED = 3                     # readings in a row before a stop, so a short spike does not count
CRITICAL_RAM_MB = 400             # one reading below this is enough
LAG_SECONDS = 5.0                 # the guard woke up this much too late: the computer hardly responds
LAG_MAX = 120.0                   # longer than this was sleep or hibernation, not a freeze
LAG_WINDOW = 90.0
OWN_RAM_MB = 1500                 # this process holds no model, so this much is a leak
OWN_HANDLES = 15000
MIN_CHAT_SHARE = 0.5              # with less than half of the model on the card, a smaller model is the answer
SPILL_OVERHEAD_MB = 600           # what a loaded model takes in normal memory besides its weights
WHISPER_RAM_CUDA_MB = 1500        # the speech-to-text process while the model is on the card
WHISPER_RAM_CPU_FACTOR = 1.15
KEY_RAM_FLOOR = "RAM_FLOOR_MB"
NOTE_NAME = "vault-ingest stopped.md"


# ------------------------------------------------------------------ reading the memory
@dataclass(frozen=True)
class Reading:
    ram_total: int | None = None
    ram_free: int | None = None
    commit_total: int | None = None      # Windows: memory plus page file; programs crash when it runs out
    commit_free: int | None = None
    vram_total: int | None = None
    vram_free: int | None = None
    own_ram: int | None = None
    own_handles: int | None = None

    def line(self) -> str:
        parts = []
        if self.ram_total and self.ram_free is not None:
            parts.append(f"memory: {gb(self.ram_free)} of {gb(self.ram_total)} free")
        if self.vram_total and self.vram_free is not None:
            parts.append(f"graphics card: {gb(self.vram_free)} of {gb(self.vram_total)} free")
        return "; ".join(parts) or "memory could not be read"


def _windows_commit() -> tuple[int | None, int | None]:
    class Status(ctypes.Structure):
        _fields_ = [("length", ctypes.c_ulong), ("load", ctypes.c_ulong)] + [
            (n, ctypes.c_ulonglong) for n in ("total_phys", "avail_phys", "total_page", "avail_page",
                                              "total_virtual", "avail_virtual", "avail_extended")]

    status = Status()
    status.length = ctypes.sizeof(Status)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
        return None, None
    return status.total_page // 2 ** 20, status.avail_page // 2 ** 20


def read_memory(vram: Callable[[], tuple[int | None, int | None]] | None = None) -> Reading:
    """Everything the guard looks at. A value that this system cannot give is None and is not judged."""
    values: dict = {}
    try:
        import psutil

        mem = psutil.virtual_memory()
        values["ram_total"], values["ram_free"] = mem.total // 2 ** 20, mem.available // 2 ** 20
        own = psutil.Process()
        values["own_ram"] = own.memory_info().rss // 2 ** 20
        if hasattr(own, "num_handles"):
            values["own_handles"] = own.num_handles()
    except Exception:  # noqa: BLE001  psutil is missing or refused
        log.debug("Memory could not be read", exc_info=True)
    if os.name == "nt":
        try:
            values["commit_total"], values["commit_free"] = _windows_commit()
        except Exception:  # noqa: BLE001
            log.debug("The commit charge could not be read", exc_info=True)
    if vram is not None:
        try:
            used, total = vram()
            if used is not None and total:
                values["vram_total"], values["vram_free"] = total, max(0, total - used)
        except Exception:  # noqa: BLE001
            log.debug("Video memory could not be read", exc_info=True)
    return Reading(**values)


# ------------------------------------------------------------------ limits
def ram_floor_mb(total: int | None, configured: str | int | None = None) -> int:
    """Normal memory that must stay free after a model is loaded: 8 % of what is built in, between 1 and 4 GB,
    unless RAM_FLOOR_MB says otherwise."""
    raw = os.environ.get(KEY_RAM_FLOOR) if configured is None else configured
    try:
        if raw not in (None, ""):
            return max(512, min(65536, int(float(raw))))
    except (TypeError, ValueError):
        log.debug("%s is not a number: %r", KEY_RAM_FLOOR, raw)
    return 2048 if not total else max(1024, min(4096, int(total * 0.08)))


def vram_stop_mb(total: int) -> int:
    """Below this the card is full: Windows starts moving video memory into normal memory, and everything on
    screen crawls. 6 % of the card, between 256 and 512 MB."""
    return max(256, min(512, int(total * 0.0625)))


def pressure(r: Reading) -> str | None:
    """What is running out while our model is loaded: ram | commit | vram | own | None."""
    if r.ram_free is not None and r.ram_free < ram_floor_mb(r.ram_total) // 2:
        return "ram"
    if r.commit_free is not None and r.commit_total and r.commit_free < max(1024, int(r.commit_total * 0.04)):
        return "commit"
    if r.vram_free is not None and r.vram_total and r.vram_free < vram_stop_mb(r.vram_total):
        return "vram"
    if (r.own_ram or 0) > OWN_RAM_MB or (r.own_handles or 0) > OWN_HANDLES:
        return "own"
    return None


def tight(r: Reading) -> bool:
    """Closer to the limits than is comfortable. Remembered in the run file, for the next start."""
    return bool((r.ram_free is not None and r.ram_free < ram_floor_mb(r.ram_total))
                or (r.vram_free is not None and r.vram_total and r.vram_free < 2 * vram_stop_mb(r.vram_total)))


# ------------------------------------------------------------------ before a load
@dataclass(frozen=True)
class ChatPlan:
    ok: bool
    gpu: str | None                      # for `lms load --gpu`: "max", a share such as "0.62", None = LM Studio decides
    why: str
    budget_mb: int | None = None         # the largest model file that would fit on the card whole


def plan_chat(*, size_mb: int | None, context: int, reading: Reading, vram_floor_mb: int,
              unified: bool = sys.platform == "darwin") -> ChatPlan:
    """Whether a chat model of this file size may be loaded, and how much of it goes on the card."""
    fixed = perf.CARD_OVERHEAD_MB + perf.context_mb(context)
    ram_room = None if reading.ram_free is None else reading.ram_free - ram_floor_mb(reading.ram_total)
    if ram_room is not None and ram_room < SPILL_OVERHEAD_MB:
        return ChatPlan(False, None, f"Only {gb(reading.ram_free or 0)} of memory is free on this computer, "
                                     "too little to load the model that writes the notes.")
    if reading.vram_total is None or reading.vram_free is None:
        # no readable NVIDIA card: LM Studio places the model itself. On a Mac graphics and programs share one
        # memory, so all of it counts; elsewhere the card may hold it, and the guard watches the load
        if unified and size_mb and ram_room is not None and size_mb + fixed > ram_room:
            return ChatPlan(False, None, f"The model needs about {gb(size_mb + fixed)}, and only "
                                         f"{gb(max(0, ram_room))} of memory can be used without slowing this "
                                         "computer down.", max(0, ram_room - fixed))
        return ChatPlan(True, None, "LM Studio decides where the model goes.")
    budget = reading.vram_free - vram_floor_mb - fixed
    if not size_mb:
        return ChatPlan(True, "max", "The size of the model is unknown; the guard watches the load.", max(0, budget))
    if size_mb <= budget:
        return ChatPlan(True, "max", f"The model fits on the graphics card with {gb(vram_floor_mb)} left free.", budget)
    share = max(0.0, budget / size_mb)
    if share < MIN_CHAT_SHARE:
        return ChatPlan(False, None, f"The model needs about {gb(size_mb + fixed)} of graphics memory. "
                                     f"{gb(reading.vram_free)} is free and {gb(vram_floor_mb)} has to stay free for "
                                     "the desktop.", max(0, budget))
    spill = int(size_mb * (1 - share)) + SPILL_OVERHEAD_MB
    if ram_room is not None and spill > ram_room:
        return ChatPlan(False, None, f"{round(share * 100)}% of the model fits on the graphics card, and there is not "
                                     "enough free memory for the rest.", max(0, budget))
    ratio = int(share * 100) / 100
    return ChatPlan(True, f"{ratio:.2f}", f"{round(ratio * 100)}% of the model goes on the graphics card, so "
                                          f"{gb(vram_floor_mb)} stays free. That is slower; a smaller model would "
                                          "fit whole.", budget)


def builtin_ram_problem(*, model_mb: int, share: float | None, reading: Reading, unified: bool) -> str | None:
    """Why the built-in engine must not load its model, or None. `share` is the part that goes on the card."""
    if reading.ram_free is None or model_mb <= 0 or (share is None and not unified):
        return None
    need = int(model_mb * (1.0 - (share or 0.0))) + SPILL_OVERHEAD_MB
    if reading.ram_free - need >= ram_floor_mb(reading.ram_total):
        return None
    return (f"The model needs about {gb(need)} of memory, and only {gb(reading.ram_free)} is free on this computer.")


def whisper_ram_problem(attempts: list[tuple[str, str]], model_name: str, reading: Reading) -> str | None:
    """Why speech to text must not start, or None. Judged for the first load it will try."""
    if reading.ram_free is None or not attempts:
        return None
    device, compute = attempts[0]
    need = WHISPER_RAM_CUDA_MB if device == "cuda" else int(perf.whisper_mb(model_name, compute) * WHISPER_RAM_CPU_FACTOR)
    if reading.ram_free - need >= ram_floor_mb(reading.ram_total):
        return None
    return (f"Speech to text needs about {gb(need)} of memory, and only {gb(reading.ram_free)} is free on this "
            "computer.")


def size_of(rows: list[dict], model_id: str) -> int | None:
    """MB of one model in `lms ls --json`."""
    want = (model_id or "").lower()
    for row in rows:
        names = {str(row.get(k) or "").lower() for k in ("modelKey", "id", "path", "identifier")}
        if want and want in names:
            try:
                return int(row["sizeBytes"]) // 2 ** 20 or None
            except (KeyError, TypeError, ValueError):
                return None
    return None


def smaller_model(rows: list[dict], budget_mb: int | None, current: str) -> str | None:
    """The largest chat model already on this computer that would fit on the card whole."""
    best: tuple[int, str] | None = None
    for row in rows:
        name = str(row.get("modelKey") or row.get("id") or "")
        size = size_of([row], name)
        if (not name or name.lower() == (current or "").lower() or not size or budget_mb is None or size > budget_mb
                or str(row.get("type") or "llm").lower() not in ("llm", "vlm")):
            continue
        if best is None or size > best[0]:
            best = (size, name)
    return best[1] if best else None


# ------------------------------------------------------------------ what the user is told
HEADLINES = {
    "ram": "this computer was running out of memory",
    "commit": "Windows was running out of memory for all programs",
    "vram": "the graphics card was full",
    "lag": "this computer hardly responded",
    "own": "vault-ingest itself was using too much memory",
    "plan": "the model is too big for what is free on this computer right now",
    "restart": "the last run ended with the computer short of memory",
    "repeat": "the last two runs were cut off",
}


def toast_text(cause: str) -> str:
    return (f"Stopped: {HEADLINES.get(cause, cause)}. Your recordings are safe. Click to see how to fix it, "
            "then resume.")


REASON_PREFIX = "Memory guard: "       # how a pause of ours looks in the shared state; the desktop app knows it too
THEN_RESUME = "Then resume:"


def reason_text(cause: str) -> str:
    return f"{REASON_PREFIX}{HEADLINES.get(cause, cause)}"


def stop_note(folder: Path, reason: str) -> str | None:
    """What the user can do about the stop the shared state names (`reason`), for the desktop app: the page without
    its title and with the app's own way to resume. None when the pause is not ours, or the page is missing or about another stop."""
    if not reason.startswith(REASON_PREFIX):
        return None
    try:
        text = (Path(folder) / NOTE_NAME).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    if f"**{reason[len(REASON_PREFIX):]}**" not in text:
        return None
    return text.partition("\n")[2].partition(THEN_RESUME)[0].strip() + "\n\nThen press **Resume** above."


def note_text(cause: str, *, job: str = "", detail: str = "", reading: Reading | None = None, model: str = "",
              suggestion: str | None = None, builtin: bool = False, vram_floor_mb: int = perf.DEFAULT_FLOOR_MB,
              when: str = "") -> str:
    """The page behind the notification: what happened, and what the user can do about it."""
    lines = ["# vault-ingest stopped itself", "",
             f"{when + ': ' if when else ''}**{HEADLINES.get(cause, cause)}**, so the work was stopped to keep the "
             "computer usable.", ""]
    if job:
        lines.append(f"- It was working on: {job}")
    if detail:
        lines.append(f"- {detail}")
    if reading is not None:
        lines.append(f"- Read at that moment: {reading.line()}")
    lines += ["- No recording is lost. What was not finished is still waiting.", "",
              "It stays stopped, also after a restart, until you resume it.", "", "## What you can do", ""]
    if cause == "own":
        lines.append("1. Quit vault-ingest and start it again. If this comes back, report it with `_System/ingest.log`.")
    else:
        use = f" `{suggestion}` is already on this computer and would fit." if suggestion else ""
        where = "Settings > AI engine" if builtin else "`LOCAL_MODEL` in the `.env` file"
        lines += [f"1. **Use a smaller model** for the notes ({where}).{use}" + (f" Now: `{model}`." if model else ""),
                  "2. **Close what uses memory or the graphics card**: games, video editors, animated wallpapers, "
                  "browser tabs.",
                  "3. **Use a smaller speech-to-text model** (`TRANSCRIBE_MODEL`, for example `large-v3-turbo` or `medium`).",
                  "4. **Let it work only while you are away**, or use an online model (`vault-ingest mode "
                  "cloud`). Online means the text of your calls leaves this computer.",
                  f"5. **Change what it leaves free**: `{perf.KEY_FLOOR}` for the graphics card (now {vram_floor_mb}) and "
                  f"`{KEY_RAM_FLOOR}` for memory. Lower values let it use more, and make a freeze more likely."]
    lines += ["", f"{THEN_RESUME} the tray icon > Resume, Ctrl+Alt+G, or `vault-ingest gpu resume`.", ""]
    return "\n".join(lines)


# ------------------------------------------------------------------ the run file
class RunFile:
    """`_System/guard-<role>.json`. It exists only while a model of ours is in use. One that is still there when
    vault-ingest starts belongs to a run that was cut off."""

    def __init__(self, folder: Path, role: str):
        self.path = Path(folder) / f"guard-{role}.json"
        self.count_path = Path(folder) / f"guard-{role}-cutoffs.json"

    def _load(self, path: Path) -> dict:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def _save(self, path: Path, data: dict) -> None:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(path.name + ".tmp")
            with open(tmp, "w", encoding="utf-8") as fh:
                fh.write(json.dumps(data, ensure_ascii=False))
                fh.flush()
                os.fsync(fh.fileno())        # it has to survive a computer that is switched off by force
            os.replace(tmp, path)
        except OSError:
            log.debug("Could not write %s", path, exc_info=True)

    def write(self, job: str, was_tight: bool, reading: Reading) -> None:
        self._save(self.path, {"pid": os.getpid(), "job": job, "tight": was_tight, "read": reading.line()})

    def finish(self) -> None:
        """The work ended and the model is gone: a clean end."""
        for path in (self.path, self.count_path):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                log.debug("Could not remove %s", path, exc_info=True)

    def cut_off(self) -> dict | None:
        """The run before this one, when it was cut off. `again` is True for the second one in a row."""
        if not self.path.is_file():
            return None
        data = self._load(self.path)
        count = int(self._load(self.count_path).get("count") or 0) + 1
        self._save(self.count_path, {"count": count})
        try:
            self.path.unlink(missing_ok=True)
        except OSError:
            log.debug("Could not remove %s", self.path, exc_info=True)
        return {"job": str(data.get("job") or ""), "tight": bool(data.get("tight")), "read": str(data.get("read") or ""),
                "again": count >= 2}


# ------------------------------------------------------------------ the watcher
class MemoryGuard:
    """Its own thread, separate from the check for games, because it must keep running while that one waits for
    LM Studio. `busy` names the job while a model of ours is loading or loaded, else None."""

    def __init__(self, *, read: Callable[[], Reading], busy: Callable[[], str | None],
                 stop_work: Callable[[str, Reading, str], None], run_file: RunFile,
                 clock: Callable[[], float] = time.monotonic):
        self._read, self._busy, self._stop_work, self.run_file, self._clock = read, busy, stop_work, run_file, clock
        self._bad: tuple[str, int] = ("", 0)
        self._lags: deque[float] = deque(maxlen=8)
        self._last: float | None = None
        self._was_busy = False
        self._tight = False
        self._written = ("", False)
        self._stopped = False
        self._quit = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._quit.clear()
        self._thread = threading.Thread(target=self._loop, name="memory-guard", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._quit.set()
        if self._was_busy:
            self.run_file.finish()
            self._was_busy = False

    def _loop(self) -> None:
        while not self._quit.wait(POLL_SECONDS):
            try:
                self.check()
            except Exception:  # noqa: BLE001  the guard itself must never die
                log.exception("Memory check failed")

    def check(self) -> str | None:
        """One look. Returns the cause when this look stopped the work."""
        now = self._clock()
        late = 0.0 if self._last is None else now - self._last - POLL_SECONDS
        self._last = now
        job = self._busy()
        if job is None:
            if self._was_busy:
                self.run_file.finish()
            self._was_busy, self._tight, self._bad, self._stopped = False, False, ("", 0), False
            self._written = ("", False)
            self._lags.clear()
            return None
        self._was_busy = True
        reading = self._read()
        self._tight = self._tight or tight(reading)
        if (job, self._tight) != self._written:
            self.run_file.write(job, self._tight, reading)
            self._written = (job, self._tight)
        if self._stopped:
            return None                              # already stopping; the model is on its way out
        cause = self._cause(reading, late, now)
        if cause is None:
            return None
        log.error("Memory guard: %s while working on %s (%s). Stopping.", HEADLINES[cause], job, reading.line())
        self._stop_work(cause, reading, job)
        self._stopped = True                         # only now: a stop that failed is tried again at the next look
        self._last = None                            # stopping takes a while; that is not a freeze
        return cause

    def _cause(self, reading: Reading, late: float, now: float) -> str | None:
        if LAG_SECONDS <= late < LAG_MAX:
            self._lags.append(now)
            if len([t for t in self._lags if now - t <= LAG_WINDOW]) >= 2:
                return "lag"
        bad = pressure(reading)
        if bad is None:
            self._bad = ("", 0)
            return None
        count = self._bad[1] + 1                     # any shortage counts, also when it changes from one to another
        self._bad = (bad, count)
        if reading.ram_free is not None and reading.ram_free < CRITICAL_RAM_MB:
            return "ram"
        return bad if count >= SUSTAINED else None
