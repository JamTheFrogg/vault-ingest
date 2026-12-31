"""Bringing an older, checkout-style install into the app's settings folder.

Such an install is a folder with `.env`, `companion.toml` and `state/` next to the code, and on Windows scheduled
tasks that start its watcher and companion at login. Three jobs, each on its own:

- `inspect(folder)`: what is there and what would be copied. Read-only. Nothing it returns holds a secret value.
- `apply(folder, home)`: copy `.env`, `companion.toml` and the phone import lists into the app's settings
  folder. The old folder is only read; a file already in the settings folder is kept as a backup copy first.
- `old_tasks()` / `disable_task(name)`: the old scheduled tasks. A task is ended and disabled, never deleted,
  and only one of the known names is ever touched.
"""
from __future__ import annotations

import datetime as dt
import html
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import tomllib
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Callable
from urllib.parse import urlsplit, urlunsplit

from dotenv import dotenv_values

from . import desktop
from .config import set_env_key

log = logging.getLogger("vault_ingest")

ENV, CONFIG = ".env", "companion.toml"
STATE_FILES = ("phone_imports.json", "phone_seen.json")       # the phone import ledger and its "left for later" list
# Folders an old checkout is usually in, under the user's home folder. They are offered, never taken silently.
LIKELY = ("vault-ingest", "Desktop/vault-ingest", "Desktop/Projects/vault-ingest", "Documents/vault-ingest",
          "Documents/Projects/vault-ingest", "Documents/GitHub/vault-ingest", "Projects/vault-ingest",
          "source/repos/vault-ingest", "code/vault-ingest", "dev/vault-ingest", "git/vault-ingest",
          "src/vault-ingest", "repos/vault-ingest")
SECRET = re.compile(r"KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL", re.I)
# The .env keys whose values may be shown on screen. Any other key is carried over and listed by name only.
SHOWN = ("VAULT_PATH", "LLM_MODE", "LLM_PROVIDER", "LLM_MODEL", "LOCAL_ENGINE", "LOCAL_MODEL", "BUILTIN_MODEL",
         "LOCAL_BASE_URL", "OPENAI_COMPAT_BASE_URL", "OLLAMA_BASE_URL", "NOTES_LANGUAGE", "TRANSCRIBE_LANGUAGE",
         "TRANSCRIBE_MODEL", "TRANSCRIBE_DEVICE", "ME_NAME", "TRANSCRIPT_SOURCE", "RECORDINGS_FOLDER", "PROMPTS_DIR")
PATH_KEYS = ("VAULT_PATH", "PROMPTS_DIR")                     # resolved against the old folder when relative
# Set by the desktop app for the engine it starts; a line of that name in an old .env must not replace them.
KEPT_FROM_APP = ("VAULT_INGEST_HOME", "VAULT_INGEST_TOKEN", "VAULT_INGEST_ENGINE")


class MigrateError(ValueError):
    """The folder cannot be imported; the message is shown to the user."""


# ------------------------------------------------------------------ reading the old folder
def read_env(path: Path) -> dict[str, str]:
    """The file's keys as the old install read them (python-dotenv), without touching this process's environment."""
    try:
        return {k: v or "" for k, v in dotenv_values(path).items() if k}
    except (OSError, UnicodeDecodeError):
        return {}


def is_absolute(raw: str) -> bool:
    """Absolute on Windows or on POSIX: `C:\\Users\\...` stays as written whichever system reads the file."""
    return raw.startswith("~") or PureWindowsPath(raw).is_absolute() or PurePosixPath(raw).is_absolute()


def resolve_in(folder: Path, raw: str) -> Path:
    """A path from the old .env. The old programs ran inside their folder, so a relative path starts there."""
    if is_absolute(raw):
        return Path(raw).expanduser()
    return (folder / desktop.expand_path(raw)).resolve()


def without_login(address: str) -> str:
    """An address safe to show: `http://user:secret@host/v1` loses its login part."""
    try:
        parts = urlsplit(address)
    except ValueError:
        return ""
    if not parts.hostname:
        return address if "@" not in address else ""
    host = parts.hostname + (f":{parts.port}" if parts.port else "")
    return urlunsplit((parts.scheme, host, parts.path, "", ""))


def ai_choice(env: dict[str, str]) -> dict:
    """Who writes the notes in that install, in the app's four names (`llama_server.engine_name` on a dict)."""
    mode = env.get("LLM_MODE", "").strip().strip("\"'").lower()
    provider = (env.get("LLM_PROVIDER") or "anthropic").strip().lower()
    if not mode:
        mode = "cloud" if provider == "anthropic" else "local"
    if mode != "local":
        return {"engine": "cloud", "model": env.get("LLM_MODEL") or None, "address": None,
                "has_key": bool(env.get("ANTHROPIC_API_KEY"))}
    local = (env.get("LOCAL_ENGINE") or "lmstudio").strip().lower()
    engine = {"server": "ollama"}.get(local, local)
    model = env.get("BUILTIN_MODEL" if engine == "builtin" else "LOCAL_MODEL") or None
    address = None if engine == "builtin" else without_login(env.get("LOCAL_BASE_URL") or "http://localhost:1234/v1")
    return {"engine": engine, "model": model, "address": address, "has_key": False}


def vault_counts(vault: Path, clients_dir: str = "Clients") -> dict:
    """Client folders and call notes in a vault, counted without opening a file."""
    clients = meetings = 0
    try:
        for entry in sorted((vault / clients_dir).iterdir()):
            if entry.is_dir() and not entry.name.startswith((".", "_")):
                clients += 1
                calls = entry / "Calls"
                if calls.is_dir():
                    meetings += sum(1 for f in calls.iterdir() if f.suffix.lower() == ".md")
    except OSError:
        pass
    return {"clients": clients, "meetings": meetings}


def _read_config(path: Path) -> tuple[dict | None, str | None]:
    """(the TOML as a dict, None), or (None, why the app could not start with this file)."""
    from .watcher_meetings import load_config

    try:
        with open(path, "rb") as handle:
            raw = tomllib.load(handle)
        load_config(path)                         # the same checks the engine makes when it starts
    except (OSError, tomllib.TOMLDecodeError) as e:
        return None, str(e)
    except SystemExit as e:
        return None, str(e)
    return raw, None


def _folder_bytes(path: Path) -> int:
    total = 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.path.getsize(os.path.join(root, name))
            except OSError:
                pass
    return total


def looks_like_install(folder: Path) -> bool:
    try:
        return (folder / ENV).is_file() and ((folder / CONFIG).is_file() or (folder / "vault_ingest").is_dir()
                                             or (folder / "state").is_dir())
    except OSError:
        return False


def candidates(user_home: Path | None = None, extra: list[Path] | None = None) -> list[Path]:
    """Folders that look like an old install: where the old scheduled tasks run (`extra`), then the usual places."""
    user_home = user_home or Path.home()
    found: list[Path] = []
    for folder in [*(extra or []), *(user_home / rel for rel in LIKELY)]:
        try:
            folder = folder.expanduser().resolve()
        except (OSError, RuntimeError):
            continue
        if folder not in found and looks_like_install(folder):
            found.append(folder)
    return found


def inspect(folder: str | Path) -> dict:
    """What an old install folder holds and what `apply` would copy. Never returns the value of a key that is
    not in `SHOWN`; API keys and the like appear by name only."""
    folder = Path(folder).expanduser()
    out: dict = {"folder": str(folder), "ok": False, "problem": None, "copies": [], "notes": [], "vault": None,
                 "ai": None, "phone": None, "recordings_folder": None, "ledger": None, "you": None,
                 "secrets": [], "other_keys": [], "models_bytes": 0}
    if not folder.is_dir():
        out["problem"] = "That folder does not exist."
        return out
    env_file = folder / ENV
    if not env_file.is_file():
        out["problem"] = ("There is no .env file in that folder, so it is not a vault-ingest folder with settings. "
                          "Choose the folder that holds .env and companion.toml.")
        return out
    env = read_env(env_file)
    raw_vault = env.get("VAULT_PATH", "").strip()
    if not raw_vault:
        out["problem"] = "The .env file in that folder has no VAULT_PATH, so there is no vault to bring over."
        return out
    vault = resolve_in(folder, raw_vault)
    exists = vault.is_dir()
    out["vault"] = {"path": str(vault) if not is_absolute(raw_vault) else raw_vault, "exists": exists,
                    **(vault_counts(vault) if exists else {"clients": 0, "meetings": 0})}
    if not exists:
        out["notes"].append("The vault folder named in the old settings is not there right now. The settings are "
                            "copied anyway; you choose the folder in the next step.")
    out["ai"] = ai_choice(env)
    out["you"] = {"name": env.get("ME_NAME") or None, "language": env.get("TRANSCRIBE_LANGUAGE") or None,
                  "notes_language": env.get("NOTES_LANGUAGE") or None}
    out["secrets"] = sorted(k for k, v in env.items() if v and SECRET.search(k))
    out["other_keys"] = sorted(k for k in env if k not in SHOWN and k not in out["secrets"])
    out["copies"].append({"name": ENV, "what": f"{len(env)} settings, among them the vault folder and who writes "
                                               "the notes"})
    for key in PATH_KEYS:
        if env.get(key) and not is_absolute(env[key]):
            out["notes"].append(f"{key} is written relative to the old folder; the copy gets the full path.")
    if env.get("PROMPTS_DIR"):
        out["notes"].append("PROMPTS_DIR keeps pointing at the prompts in its present place. Keep that folder.")

    config_file = folder / CONFIG
    raw = None
    if config_file.is_file():
        raw, why = _read_config(config_file)
        if raw is None:
            out["notes"].append(f"companion.toml is not copied because it cannot be read ({why}). "
                                "The app starts with its own default file.")
        else:
            out["copies"].append({"name": CONFIG, "what": "call detection rules, shortcuts, phone and recording folders"})
    else:
        out["notes"].append("No companion.toml in that folder. The app starts with its own default file.")
    if raw is not None:
        phone = raw.get("phone") or {}
        if phone:
            out["phone"] = {"enabled": bool(phone.get("enabled", True)), "device_name": str(phone.get("device_name") or ""),
                            "folder": str(phone.get("folder") or "")}
        recordings = desktop.pick_os_value((raw.get("meetily") or {}).get("recordings"), None)
        if recordings:
            out["recordings_folder"] = str(recordings)
    if env.get("RECORDINGS_FOLDER"):
        out["recordings_folder"] = env["RECORDINGS_FOLDER"]

    for name in STATE_FILES:
        path = folder / "state" / name
        if not path.is_file():
            continue
        try:
            files = json.loads(path.read_text(encoding="utf-8")).get("files")
            count = len(files) if isinstance(files, dict) else None
        except (OSError, ValueError, AttributeError):
            count = None
        if name == STATE_FILES[0]:
            out["ledger"] = {"recordings": count}
            what = "which phone recordings are already imported" + (f" ({count})" if count is not None else "")
        else:
            what = "phone recordings you left for later"
        out["copies"].append({"name": f"state/{name}", "what": what})
    if out["ledger"] is None:
        out["notes"].append("No phone import list in that folder. The app starts a new one.")
    for sub in ("models", "bin/llama"):
        if (folder / sub).is_dir():
            out["models_bytes"] += _folder_bytes(folder / sub)
    if out["models_bytes"]:
        out["notes"].append("Model files downloaded into the old folder are not copied. The AI step shows what "
                            "the app still needs.")
    out["ok"] = True
    return out


# ------------------------------------------------------------------ the copy
def _copy(src: Path, dest: Path) -> None:
    """Byte for byte, through a temp file in the target folder: a half-written copy never has the real name."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=dest.parent, prefix=f".{dest.name}.", suffix=".tmp")
    os.close(fd)
    try:
        shutil.copyfile(src, tmp)
        os.replace(tmp, dest)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def apply(folder: str | Path, home: str | Path, *, now: dt.datetime | None = None) -> dict:
    """Copy the old install's settings into `home`. The old folder is only read. A file that `home` already
    has is first copied to `home/state/backup-<time>/`. Returns names and counts, never a value from .env."""
    folder, home = Path(folder).expanduser(), Path(home)
    found = inspect(folder)
    if not found["ok"]:
        raise MigrateError(found["problem"])
    if folder.resolve() == home.resolve():
        raise MigrateError("That is the folder the app already keeps its settings in.")
    names = [c["name"] for c in found["copies"]]
    backup = home / "state" / f"backup-{(now or dt.datetime.now()):%Y%m%d-%H%M%S}"
    backed_up = []
    for name in names:
        target = home / name
        if target.is_file() and target.read_bytes() != (folder / name).read_bytes():
            _copy(target, backup / name)
            backed_up.append(name)
    for name in names:
        _copy(folder / name, home / name)
    env = read_env(home / ENV)
    for key in PATH_KEYS:
        if env.get(key) and not is_absolute(env[key]):
            set_env_key(home / ENV, key, str(resolve_in(folder, env[key])))
    log.info("Brought settings over from %s: %s%s.", folder, ", ".join(names),
             f" (kept the previous {', '.join(backed_up)} in {backup})" if backed_up else "")
    return {"folder": str(folder), "copied": names, "backed_up": backed_up, "backup": str(backup) if backed_up else None,
            "vault": found["vault"], "notes": found["notes"]}


def load_into_environment(env_file: Path) -> None:
    """After `apply`: this process reads the copied file's values, also over ones it loaded before."""
    for key, value in read_env(env_file).items():
        if key not in KEPT_FROM_APP:
            os.environ[key] = value


# ------------------------------------------------------------------ the old scheduled tasks (Windows)
# `conflict`: running it next to the app breaks something. Only these names are ever passed to schtasks.
OLD_TASKS = (
    {"name": "Meeting companion", "role": "companion", "conflict": True,
     "about": "The old program that notices calls. The app does this itself now, and only one of the two can "
              "run on a vault."},
    {"name": "Vault ingest watcher", "role": "watcher", "conflict": True,
     "about": "The old program that turns transcripts into notes. The app starts its own."},
    {"name": "Obsidian MCP server", "role": "mcp", "conflict": False,
     "about": "The search server your AI tools use today. Keep it until you have connected them to the app in "
              "Settings, Connect AI tools."},
    {"name": "LM Studio server", "role": "lmstudio", "conflict": False,
     "about": "Starts LM Studio's server at login. Still needed while LM Studio writes the notes."},
)
TASK_NAMES = tuple(t["name"] for t in OLD_TASKS)
Run = Callable[[list[str]], tuple[int, str]]


def run_schtasks(args: list[str]) -> tuple[int, str]:
    """(exit code, output) of one schtasks call. No window, no prompt it could wait on."""
    try:
        done = subprocess.run(["schtasks", *args], capture_output=True, stdin=subprocess.DEVNULL, timeout=30,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError) as e:
        return 1, str(e)
    # the console's code page on Windows: a user name with č in the task's folder still reads right
    text = (done.stdout + done.stderr).decode("oem" if desktop.IS_WINDOWS else "utf-8", errors="replace")
    return done.returncode, text


def _tag(xml: str, name: str) -> str | None:
    found = re.search(rf"<{name}>(.*?)</{name}>", xml, re.S)
    return html.unescape(found.group(1).strip()) if found else None


def read_task(name: str, run: Run | None = None) -> dict | None:
    """One task from `schtasks /Query /XML` (its tag names are the same in every Windows language); None when
    there is no such task."""
    code, xml = (run or run_schtasks)(["/Query", "/TN", name, "/XML"])
    if code != 0 or "<Task" not in xml:
        return None
    settings = re.search(r"<Settings>(.*?)</Settings>", xml, re.S)
    enabled = (_tag(settings.group(1), "Enabled") if settings else None) != "false"
    return {"name": name, "enabled": enabled, "command": _tag(xml, "Command"), "arguments": _tag(xml, "Arguments"),
            "folder": _tag(xml, "WorkingDirectory")}


def enable_command(name: str) -> str:
    return f'schtasks /Change /TN "{name}" /ENABLE'


def old_tasks(run: Run | None = None, *, windows: bool | None = None) -> list[dict]:
    """The old install's scheduled tasks that exist on this computer. Empty off Windows."""
    if not (desktop.IS_WINDOWS if windows is None else windows):
        return []
    rows = []
    for known in OLD_TASKS:
        task = read_task(known["name"], run)
        if task is not None:
            rows.append({**known, **task, "enable_command": enable_command(known["name"])})
    return rows


def task_folders(tasks: list[dict]) -> list[Path]:
    """Where the old watcher and companion run: the old install's folder."""
    return [Path(t["folder"]) for t in tasks if t.get("folder") and t["role"] in ("companion", "watcher")]


def disable_task(name: str, run: Run | None = None) -> dict:
    """End the task if it runs and switch it off. It stays in Task Scheduler and can be enabled again."""
    if name not in TASK_NAMES:
        raise ValueError(f"not one of vault-ingest's old tasks: {name!r}")
    run = run or run_schtasks
    if read_task(name, run) is None:
        return {"name": name, "found": False, "ended": False, "disabled": False, "error": "There is no such task."}
    ended = run(["/End", "/TN", name])[0] == 0            # fails when it is not running; that is fine
    code, text = run(["/Change", "/TN", name, "/DISABLE"])
    after = read_task(name, run)
    disabled = code == 0 and after is not None and not after["enabled"]
    error = None
    if not disabled:
        said = " ".join(text.split())[:300]
        error = (f"Windows did not switch it off{': ' + said if said else '.'} If it says access is denied, the "
                 "task was made by an administrator: open Task Scheduler as administrator, right-click the task "
                 "and choose Disable.")
    log.info("Old scheduled task %r: %s.", name, "disabled" if disabled else "could not be disabled")
    return {"name": name, "found": True, "ended": ended, "disabled": disabled, "error": error,
            "enable_command": enable_command(name)}
