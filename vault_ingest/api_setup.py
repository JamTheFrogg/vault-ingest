"""First-run setup, Settings > General and bringing an old install over: the `/setup/*` and `/settings/general`
routes of `vault-ingest serve`, and the stand-in that answers them while no vault is chosen.

Where setup stands is kept in `<settings folder>/state/setup.json`, so closing the app mid-way comes back to
the same step. A settings folder that has a vault and no such file is an install from before the app had
setup; it is never asked to go through it.
"""
from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import threading
from pathlib import Path

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse, StreamingResponse
from starlette.routing import Route

from . import __version__, desktop, migrate
from .app import Events, ShellLink
from .cli import _pid_alive, _read_job
from .config import DEFAULT_ENV_FILE, SetupNeeded, home, load_settings, set_env_key
from .sessions import iso, now_local, parse_iso

log = logging.getLogger("vault_ingest")

STEPS = ("welcome", "migrate", "vault", "you", "sound", "ai", "test", "done")
NEEDS_VAULT = ("you", "sound", "ai", "test", "done")          # these talk to the running engine
LAYOUT = ("00_Inbox", "Clients", "_System")                   # the three folders the app adds to a vault
FOLDERS = ("vault", "settings", "models", "recordings", "logs")
# The system's own page where the microphone is allowed for desktop apps; Linux has no such page.
MICROPHONE_PAGE = {"windows": "ms-settings:privacy-microphone",
                   "macos": "x-apple.systempreferences:com.apple.preference.security?Privacy_Microphone"}
TEST_SECONDS = 10
TEST_STOP_AFTER = TEST_SECONDS + 5                           # the app stops it at 10 s; this is for a closed window
TEST_CLIENT, TEST_TITLE = "Test", "Setup test"
NAME = re.compile(r"[^\\/:*?\"<>|\r\n]{1,60}")
# What Whisper can be told to listen for (auto-detect is refused by `transcribe.whisper_options`).
LANGUAGES = {
    "en": "English", "bs": "Bosnian", "hr": "Croatian", "sr": "Serbian", "sl": "Slovenian", "mk": "Macedonian",
    "de": "German", "fr": "French", "es": "Spanish", "it": "Italian", "pt": "Portuguese", "nl": "Dutch",
    "pl": "Polish", "cs": "Czech", "sk": "Slovak", "hu": "Hungarian", "ro": "Romanian", "bg": "Bulgarian",
    "sq": "Albanian", "el": "Greek", "tr": "Turkish", "ru": "Russian", "uk": "Ukrainian", "be": "Belarusian",
    "sv": "Swedish", "da": "Danish", "no": "Norwegian", "nn": "Norwegian Nynorsk", "fi": "Finnish",
    "et": "Estonian", "lv": "Latvian", "lt": "Lithuanian", "is": "Icelandic", "fo": "Faroese", "ca": "Catalan",
    "gl": "Galician", "eu": "Basque", "oc": "Occitan", "br": "Breton", "cy": "Welsh", "mt": "Maltese",
    "lb": "Luxembourgish", "la": "Latin", "ar": "Arabic", "he": "Hebrew", "yi": "Yiddish", "fa": "Persian",
    "ps": "Pashto", "ur": "Urdu", "hi": "Hindi", "bn": "Bengali", "pa": "Punjabi", "gu": "Gujarati",
    "mr": "Marathi", "ne": "Nepali", "si": "Sinhala", "ta": "Tamil", "te": "Telugu", "kn": "Kannada",
    "ml": "Malayalam", "as": "Assamese", "sa": "Sanskrit", "sd": "Sindhi", "zh": "Chinese", "yue": "Cantonese",
    "ja": "Japanese", "ko": "Korean", "vi": "Vietnamese", "th": "Thai", "lo": "Lao", "km": "Khmer",
    "my": "Burmese", "bo": "Tibetan", "id": "Indonesian", "ms": "Malay", "jw": "Javanese", "su": "Sundanese",
    "tl": "Tagalog", "mi": "Maori", "haw": "Hawaiian", "hy": "Armenian", "ka": "Georgian", "az": "Azerbaijani",
    "kk": "Kazakh", "uz": "Uzbek", "tk": "Turkmen", "tg": "Tajik", "tt": "Tatar", "ba": "Bashkir",
    "mn": "Mongolian", "sw": "Swahili", "af": "Afrikaans", "am": "Amharic", "so": "Somali", "ha": "Hausa",
    "yo": "Yoruba", "sn": "Shona", "ln": "Lingala", "mg": "Malagasy", "ht": "Haitian Creole",
}


class Refused(Exception):
    """A request that cannot be done; `status` is the HTTP code, the message goes to the user."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


# ------------------------------------------------------------------ where setup stands
class SetupState:
    """`state/setup.json` in the settings folder. Missing: setup was never started here."""

    def __init__(self, folder: Path):
        self.path = Path(folder) / "state" / "setup.json"
        self._lock = threading.Lock()

    def load(self) -> dict | None:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def save(self, **changes) -> dict:
        with self._lock:
            data = {"step": "welcome", "done": False, "sound": None, "migrated": None, "test": None,
                    **(self.load() or {}), **changes}
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".setup-", suffix=".json")
            try:
                with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                    handle.write(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
                os.replace(tmp, self.path)
            except BaseException:
                if os.path.exists(tmp):
                    os.unlink(tmp)
                raise
            return data


# ------------------------------------------------------------------ the vault folder
def default_vault() -> Path:
    return Path.home() / "Documents" / "Vault"


def check_vault(raw: str, settings_folder: Path) -> dict:
    """What choosing this folder would mean. Reads only; `problem` says why it cannot be the vault."""
    out = {"path": raw, "exists": False, "empty": True, "obsidian": False, "clients": 0, "meetings": 0,
           "adds": list(LAYOUT), "problem": None}
    text = raw.strip()
    if not text or "\n" in text or "\r" in text:
        return {**out, "problem": "Choose a folder."}
    path = Path(text).expanduser()
    if not path.is_absolute():
        return {**out, "problem": "Give the full path of the folder, for example " + str(default_vault()) + "."}
    try:
        path = path.resolve()
        out["path"] = str(path)
        if path.exists() and not path.is_dir():
            return {**out, "problem": "That is a file. Choose a folder."}
        if path == Path.home().resolve() or path.parent == path:
            return {**out, "problem": "Choose a folder of its own for the notes, not your whole home folder or a "
                                      "whole drive."}
        inside = settings_folder.resolve()
        if path == inside or inside in path.parents:
            return {**out, "problem": "That is where the app keeps its own settings. Choose another folder."}
        out["exists"] = path.is_dir()
        base = path
        while not base.exists() and base.parent != base:
            base = base.parent
        if not os.access(base, os.W_OK):
            return {**out, "problem": f"The app is not allowed to write in {base}."}
        if out["exists"]:
            out["empty"] = not any(path.iterdir())
            out["obsidian"] = (path / ".obsidian").is_dir()
            out["adds"] = [name for name in LAYOUT if not (path / name).is_dir()]
            out.update(migrate.vault_counts(path))
    except OSError as e:
        return {**out, "problem": f"That folder cannot be read: {e.strerror or e}."}
    return out


def use_vault(raw: str, create: bool, settings_folder: Path, env_file: Path) -> Path:
    """Make the folder (when asked) and the three folders the app works in, then write VAULT_PATH."""
    found = check_vault(raw, settings_folder)
    if found["problem"]:
        raise Refused(found["problem"])
    path = Path(found["path"])
    if not found["exists"] and not create:
        raise Refused("That folder does not exist yet. Choose to create it, or pick another one.")
    try:
        for name in LAYOUT:
            (path / name).mkdir(parents=True, exist_ok=True)
    except OSError as e:
        raise Refused(f"The folder could not be made: {e.strerror or e}.") from e
    set_env_key(env_file, "VAULT_PATH", str(path))
    return path


# ------------------------------------------------------------------ the engine's stand-in before a vault exists
class FirstRun:
    """What `serve` runs while no vault is chosen: an ASGI app with `/status` (it says `needs_setup`), `/events`
    and the `/setup/*` routes. Once a vault is set it starts the real engine in this process and hands every
    later request to it, on the same port and with the same token."""

    def __init__(self, args, token: str, why: SetupNeeded, *, open_for=None, folder: Path | None = None,
                 env_file: Path | None = None):
        from .server import APP_ORIGINS, TokenAuth

        self.args, self.token = args, token
        self.problem, self.vault = why.problem, why.vault        # unset | missing | locked | error
        self.message: str | None = None
        self.data_dir = Path(folder or home())
        self.env_file = Path(env_file or getattr(args, "env", None) or DEFAULT_ENV_FILE)
        self.events = Events()
        from .server import shell_line            # one write per line, see there

        self.link = ShellLink(shell_line if getattr(args, "parent_pid", None) else None)
        self.engine = None
        self.lister = None
        self._open_for = open_for
        self._lock = threading.Lock()

        from starlette.middleware import Middleware
        from starlette.middleware.cors import CORSMiddleware
        from starlette.middleware.trustedhost import TrustedHostMiddleware

        self.app = Starlette(
            routes=[Route("/status", self._status), Route("/events", self._events), *routes(self)],
            middleware=[Middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1"]),
                        Middleware(CORSMiddleware, allow_origins=APP_ORIGINS, allow_methods=["GET", "POST", "PATCH"],
                                   allow_headers=["Authorization", "Content-Type"]),
                        Middleware(TokenAuth, token=token)])

    async def __call__(self, scope, receive, send):
        await self.app(scope, receive, send)

    # ---- what `serve` asks of an engine
    def start(self, lister) -> None:
        from .cli import setup_logging

        self.lister = lister
        setup_logging(self.data_dir / "logs" / "setup.log", getattr(self.args, "verbose", False))
        log.info("No notes folder yet (%s): waiting for setup in the app. Settings folder: %s",
                 "the one in the settings is not there" if self.problem == "missing" else "none chosen", self.data_dir)

    def stop(self) -> None:
        self.events.close()
        if self.engine is not None:
            self.engine.stop()

    def on_shell(self, line: str) -> None:
        if self.engine is not None:
            self.engine.on_shell(line)

    def shell_config(self) -> dict:
        return {"hotkeys": {}, "content_protected": True, "mic": {"kind": "default"}}

    # ---- its own two routes
    def _status(self, request):
        return JSONResponse({"needs_setup": True, "vault": "", "mode": None, "model": None, "inbox": [], "review": [],
                             "job": {"file": "", "step": "", "last_error": ""}, "gpu": {}, "watcher": None})

    async def _events(self, request):
        async def stream():
            queue = self.events.subscribe()
            try:
                yield "retry: 500\n\n"            # when the real engine takes over, the app reconnects at once
                while (item := await queue.get()) is not None:
                    event, data = item
                    yield f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
            finally:
                self.events.unsubscribe(queue)

        return StreamingResponse(stream(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"})

    # ---- the handover
    def open(self) -> bool:
        """Start the real engine on the vault in the settings. False, with `problem` and `message` set, when
        that is not possible yet."""
        from .server import make_app, open_for

        with self._lock:
            if self.engine is not None:
                return True
            overrides = {"vault_path": self.args.vault} if getattr(self.args, "vault", None) else {}
            try:
                s = load_settings(getattr(self.args, "env", None) or self.env_file, **overrides)
            except SetupNeeded as why:
                self.problem, self.vault, self.message = why.problem, why.vault, None
                return False
            except SystemExit as e:               # a value in .env the engine refuses
                self.problem, self.message = "error", str(e)
                return False
            try:
                engine = (self._open_for or open_for)(self.args, s)
            except (SystemExit, Exception) as e:  # noqa: BLE001  shown in the app instead of ending the process
                log.exception("The engine could not start on %s", s.vault_path)
                self.problem, self.vault, self.message = "error", s.vault_path, str(e) or e.__class__.__name__
                return False
            if engine is None:
                self.problem, self.vault = "locked", s.vault_path
                self.message = ("Another vault-ingest is already working in this notes folder, most likely the old "
                                "meeting companion. Stop it, then try again.")
                return False
            app = make_app(engine, self.token)      # before start(): it makes the importer that start() starts
            engine.start(self.lister)
            self.engine, self.problem, self.message = engine, None, None
            self.app = app
            engine.link.send("config", engine.shell_config())
            log.info("Setup: the notes folder is %s; the engine is running.", s.vault_path)
        self.events.close()                       # open streams end and reconnect to the engine's own
        return True


def _engine(host):
    """The running engine behind `host` (the engine itself, or the stand-in once it has opened one)."""
    return host.engine if isinstance(host, FirstRun) else host


def state(host) -> dict:
    """Everything the app needs to decide whether to show setup, and where to continue."""
    host = _engine(host) or host
    first = isinstance(host, FirstRun)
    stored = SetupState(host.data_dir).load()
    if first:
        vault = {"path": str(host.vault) if host.vault else None, "problem": host.problem, "message": host.message}
    else:
        vault = {"path": str(host.s.vault_path), "problem": None, "message": None}
    step = (stored or {}).get("step") or "welcome"
    if step not in STEPS or (first and step in NEEDS_VAULT):
        step = "vault"
    if first and step == "welcome" and host.problem in ("missing", "locked", "error"):
        step = "vault"                            # set up before; only the folder needs attention
    # no file: an install from before the app had setup. It is finished unless it never had a vault at all.
    done = bool(stored.get("done")) if stored else (not first or host.problem != "unset")
    return {"open": first or not done, "needs_vault": first, "step": step, "done": done, "vault": vault,
            "sound": (stored or {}).get("sound"), "migrated": (stored or {}).get("migrated"),
            "suggest": str(default_vault()), "home": str(host.data_dir), "os": desktop.os_key(),
            "steps": list(STEPS)}


# ------------------------------------------------------------------ Settings > General
def general(engine, pending_vault: str | None = None) -> dict:
    s = engine.s
    notes = "" if s.notes_language == "the same language as the transcript" else s.notes_language
    return {"vault": str(s.vault_path), "vault_after_restart": pending_vault, "home": str(engine.data_dir),
            "env_file": str(engine.env_file), "models_dir": str(engine.data_dir / "models"),
            "recordings_folder": str(engine.cfg.recordings_folder), "log_file": str(s.system / "companion.log"),
            "me_name": s.me_name, "transcribe_language": s.transcribe_language, "notes_language": notes,
            "languages": [[code, name] for code, name in LANGUAGES.items()], "version": __version__,
            "busy": engine.recording_active() or bool(_read_job(s.system / "ingest-status.json")["file"])}


def change_general(engine, changes: dict) -> list[tuple[str, str]]:
    """Validate everything first; returns the .env lines to write."""
    writes: list[tuple[str, str]] = []
    if "me_name" in changes:
        name = changes["me_name"].strip() if isinstance(changes["me_name"], str) else ""
        if not NAME.fullmatch(name):
            raise Refused("Your name is 1 to 60 characters, without \\ / : * ? \" < > |.")
        writes.append(("ME_NAME", name))
    if "transcribe_language" in changes:
        code = str(changes["transcribe_language"] or "").strip().lower()
        if code not in LANGUAGES:
            raise Refused("Choose the language of your calls from the list.")
        writes.append(("TRANSCRIBE_LANGUAGE", code))
    if "notes_language" in changes:
        text = changes["notes_language"].strip() if isinstance(changes["notes_language"], str) else None
        if text is None or len(text) > 80 or "\n" in text or "\r" in text:
            raise Refused("The language of the notes is a short text such as English, or empty.")
        writes.append(("NOTES_LANGUAGE", text))
    return writes


def folder_of(engine, which: str) -> Path:
    return {"vault": engine.s.vault_path, "settings": engine.data_dir, "models": engine.data_dir / "models",
            "recordings": engine.cfg.recordings_folder, "logs": engine.s.system}[which]


# ------------------------------------------------------------------ the test recording
def test_state(engine, test: dict | None) -> dict:
    """Where the setup test stands: recording, then the stages of any recording, then its note."""
    if not test:
        return {"state": "none", "seconds": TEST_SECONDS, "client": TEST_CLIENT}
    out = {"state": "queued", "seconds": TEST_SECONDS, "client": test.get("client"), "folder": test["folder"],
           "started_at": test.get("started_at"), "note": None, "message": None, "wait": None}
    rec = engine.recording
    if rec is not None and rec["folder"] == test["folder"] and rec["state"] != "stopped":
        out["state"] = "failed" if rec["state"] == "error" else rec["state"]
        out["message"] = rec.get("message")
        return out
    out["state"] = engine.recording_stage(test["folder"])
    if out["state"] in ("queued", "waiting", "writing"):
        gpu = engine.gpu_state.load()             # nothing may be moving: say why, or it looks broken
        out["wait"] = "paused" if gpu.paused else gpu.wait or None
    session = engine.find_session(str(test.get("session") or ""))
    if session is not None and session.path:
        rel = engine.vault.rel(session.path)
        try:
            records = json.loads((engine.s.system / "ingest-log.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            records = {}
        for record in records.values() if isinstance(records, dict) else ():
            if isinstance(record, dict) and record.get("meeting_session") == rel and record.get("call_note"):
                out.update(state="ready", note=record["call_note"])
    return out


def start_test(engine, client: str) -> dict:
    """A recording of its own, filed under `client`; it stops by itself. The shell does the recording."""
    if engine.recording_active():
        raise Refused("A recording is running already. Stop it first.", 409)
    rec = engine.record()
    session = engine.find_session(rec["session"])
    if session is not None:
        # straight onto the session: the meeting map must not learn "a recording without a call is this client"
        engine.store.update(session, client=client, call_title=TEST_TITLE, skip=False)
        engine._write_metadata(Path(rec["folder"]), session, parse_iso(rec["started_at"]))
    folder = rec["folder"]

    def stop() -> None:
        now = engine.recording
        if now is None or now["folder"] != folder:
            return
        if now["state"] == "starting":            # nothing answered `record start`: no recorder is attached
            engine.on_shell("recorder error " + json.dumps(
                {"folder": folder, "message": "The recorder did not start. Recording needs the desktop app."}))
        elif now["state"] == "recording":
            engine.stop_recording()

    timer = threading.Timer(TEST_STOP_AFTER, stop)
    timer.daemon = True
    timer.start()
    return {"folder": folder, "session": rec["session"], "client": client, "started_at": rec["started_at"]}


# ------------------------------------------------------------------ routes
def routes(host) -> list[Route]:
    """`host` is the engine, or the `FirstRun` stand-in while no vault is chosen."""
    first = isinstance(host, FirstRun)
    store = SetupState(host.data_dir)
    pending: dict = {"vault": None}               # a vault change waiting for the engine's restart

    def answer(data, status: int = 200):
        return JSONResponse(data, status_code=status)

    def refuse(e: Refused):
        return answer({"error": str(e)}, e.status)

    async def body(request) -> dict:
        try:
            data = await request.json()
        except ValueError:
            data = None
        if not isinstance(data, dict):
            raise Refused("the body must be a JSON object")
        return data

    def need_engine():
        engine = _engine(host)
        if engine is None:
            raise Refused("Choose a notes folder first.", 409)
        return engine

    def publish() -> dict:
        now = state(host)
        (_engine(host) or host).events.publish("setup.state", now)
        return now

    def get_state(request):
        return answer(state(host))

    async def set_step(request):
        """`{"step": name, "sound": "checked"|"skipped"}`: where setup continues after a restart."""
        try:
            data = await body(request)
            step = data.get("step")
            if step not in STEPS:
                raise Refused(f"step is one of {', '.join(STEPS)}")
            if step in NEEDS_VAULT:
                need_engine()
            changes = {"step": step}
            if "sound" in data:
                if data["sound"] not in ("checked", "skipped"):
                    raise Refused("sound is checked or skipped")
                changes["sound"] = data["sound"]
        except Refused as e:
            return refuse(e)
        store.save(**changes)
        return answer(publish())

    def finish(request):
        try:
            need_engine()
        except Refused as e:
            return refuse(e)
        store.save(step="done", done=True)
        log.info("Setup is finished.")
        return answer(publish())

    async def vault_check(request):
        try:
            data = await body(request)
        except Refused as e:
            return refuse(e)
        return answer(await run_in_threadpool(check_vault, str(data.get("path") or ""), host.data_dir))

    def open_engine_now() -> None:
        if first and host.engine is None:
            host.open()

    async def vault_set(request):
        """`{"path": folder, "create": bool, "language": code?}`. Before any vault exists the engine starts on it
        at once; a later change is written and waits for a restart (`restart_required`)."""
        try:
            data = await body(request)
            raw, create = str(data.get("path") or ""), data.get("create") is True
            engine = _engine(host)
            if engine is not None and Path(raw).expanduser() == engine.s.vault_path:
                if pending["vault"]:                  # back to the folder in use: the next start must not switch
                    set_env_key(host.env_file, "VAULT_PATH", str(engine.s.vault_path))
                pending["vault"] = None
                return answer({**state(host), "restart_required": False})
            path = await run_in_threadpool(use_vault, raw, create, host.data_dir, host.env_file)
        except Refused as e:
            return refuse(e)
        if engine is not None:
            pending["vault"] = str(path)
            log.info("The notes folder changes to %s at the next start.", path)
            return answer({**publish(), "restart_required": True})
        os.environ["VAULT_PATH"] = str(path)
        language = str(data.get("language") or "").lower()
        if language in LANGUAGES and not os.getenv("TRANSCRIBE_LANGUAGE"):
            set_env_key(host.env_file, "TRANSCRIBE_LANGUAGE", language)     # a new install: not the built-in "hr"
            os.environ["TRANSCRIBE_LANGUAGE"] = language
        prior = store.load()
        if prior is None and host.problem != "unset":
            store.save(step="done", done=True)    # an older install whose folder had gone: nothing else to set up
        elif prior is None or prior.get("step") in ("welcome", "vault"):
            store.save(step="sound" if (prior or {}).get("migrated") else "you")
        await run_in_threadpool(open_engine_now)
        return answer({**state(host), "restart_required": False})

    async def open_now(request):
        """Try again to start the engine on the vault in the settings (after the old companion was stopped)."""
        if first:
            await run_in_threadpool(open_engine_now)
        return answer(state(host))

    # ---- Settings > General
    async def general_settings(request):
        try:
            engine = need_engine()
            if request.method == "GET":
                return answer(general(engine, pending["vault"]))
            changes = await body(request)
            writes = change_general(engine, changes)
        except Refused as e:
            return refuse(e)
        for key, value in writes:
            set_env_key(engine.env_file, key, value)
            os.environ[key] = value               # the restarted watch child reads the same
        if writes:
            # the engine's own reload: settings from .env, then `watch` again, once no meeting is being written
            engine._ai_pending = True
            for key, value in writes:
                if key == "ME_NAME":
                    engine.s.me_name = value
                elif key == "TRANSCRIBE_LANGUAGE":
                    engine.s.transcribe_language = value
                elif key == "NOTES_LANGUAGE":
                    engine.s.notes_language = value or "the same language as the transcript"
            engine.events.publish("settings.changed", {"general": [key for key, _ in writes]})
        return answer(general(engine, pending["vault"]))

    async def open_folder(request):
        """`{"folder": vault|settings|models|recordings|logs}` in the system's file manager. No other path."""
        try:
            engine = need_engine()
            which = (await body(request)).get("folder")
            if which not in FOLDERS:
                raise Refused(f"folder is one of {', '.join(FOLDERS)}")
        except Refused as e:
            return refuse(e)
        path = folder_of(engine, which)
        while not path.exists() and path.parent != path:      # models/ before the first download
            path = path.parent
        opened = await run_in_threadpool(desktop.open_path, path)
        return answer({"opened": opened, "path": str(path)}, 200 if opened else 500)

    async def microphone_page(request):
        """Open the system's microphone permission page (the sound check points there when the meter stays flat)."""
        page = MICROPHONE_PAGE.get(desktop.os_key())
        if page is None:
            return answer({"error": "This system has no microphone permission page."}, 409)
        return answer({"opened": await run_in_threadpool(desktop.open_path, page)})

    # ---- bringing an old install over
    def tasks_now() -> list[dict]:
        return migrate.old_tasks()

    async def migrate_candidates(request):
        def find():
            return migrate.candidates(extra=migrate.task_folders(tasks_now()))

        folders = await run_in_threadpool(find)
        rows = []
        for folder in folders:
            found = migrate.inspect(folder)
            if found["ok"] and folder.resolve() != host.data_dir.resolve():
                rows.append({"folder": str(folder), "vault": found["vault"]})
        return answer({"candidates": rows})

    async def migrate_inspect(request):
        try:
            folder = str((await body(request)).get("folder") or "").strip()
            if not folder:
                raise Refused("Choose the old vault-ingest folder.")
        except Refused as e:
            return refuse(e)
        return answer(await run_in_threadpool(migrate.inspect, folder))

    async def migrate_apply(request):
        """`{"folder": old folder}`: copy its settings here. Only while this app has no vault of its own."""
        try:
            folder = str((await body(request)).get("folder") or "").strip()
            if _engine(host) is not None:
                raise Refused("This app already has its own settings. Old settings can be brought over only "
                              "during first-run setup.", 409)
            done = await run_in_threadpool(migrate.apply, folder, host.data_dir)
        except migrate.MigrateError as e:
            return answer({"error": str(e)}, 400)
        except Refused as e:
            return refuse(e)
        except OSError as e:
            return answer({"error": f"The copy failed: {e.strerror or e}."}, 500)
        migrate.load_into_environment(host.data_dir / migrate.ENV)
        store.save(step="migrate", migrated={"from": done["folder"], "at": iso(now_local()), "copied": done["copied"]})
        return answer({**done, "state": publish()})

    async def migrate_tasks(request):
        rows = await run_in_threadpool(tasks_now)
        supported = desktop.IS_WINDOWS
        return answer({"supported": supported, "tasks": rows, "manual": None if supported else (
            "If the old install starts at login on this computer, turn that off yourself: run "
            "`bash unix/register-startup.sh --remove` in the old folder, then log out and in.")})

    def old_watcher_busy() -> str | None:
        """The file the old watcher is writing a note for right now, if any. Ending it then could cut a note short."""
        vault = os.getenv("VAULT_PATH")
        if not vault:
            return None
        system = Path(vault).expanduser() / "_System"
        try:
            pid = int((system / "ingest.pid").read_text(encoding="utf-8").split()[0])
        except (OSError, ValueError, IndexError):
            return None
        engine = _engine(host)
        ours = engine.watch.proc.pid if engine is not None and engine.watch and engine.watch.proc else None
        job = _read_job(system / "ingest-status.json")["file"]
        return job if job and pid != ours and _pid_alive(pid) else None

    async def migrate_disable(request):
        """`{"name": task, "confirm": true}`: end and disable one old scheduled task. One task per request, and
        only after the user said yes to this task."""
        try:
            data = await body(request)
            name = data.get("name")
            if name not in migrate.TASK_NAMES:
                raise Refused("That is not one of vault-ingest's old scheduled tasks.")
            if data.get("confirm") is not True:
                raise Refused("Nothing was changed: the task is disabled only after you confirm it.")
            if not desktop.IS_WINDOWS:
                raise Refused("Scheduled tasks exist on Windows only.", 409)
            if name == "Vault ingest watcher" and (busy := old_watcher_busy()):
                raise Refused(f"The old watcher is writing a note right now ({busy}). Try again when it is done.", 409)
        except Refused as e:
            return refuse(e)
        return answer(await run_in_threadpool(migrate.disable_task, name))

    # ---- the test recording
    def test_get(request):
        try:
            engine = need_engine()
        except Refused as e:
            return refuse(e)
        return answer(test_state(engine, (store.load() or {}).get("test")))

    async def test_start(request):
        try:
            engine = need_engine()
            data = await body(request) if (await request.body()).strip() else {}
            client = str(data.get("client") or TEST_CLIENT).strip()
            if not NAME.fullmatch(client):
                raise Refused("The client's name is 1 to 60 characters, without \\ / : * ? \" < > |.")
            test = await run_in_threadpool(start_test, engine, client)
        except Refused as e:
            return refuse(e)
        store.save(test=test)
        return answer(test_state(engine, test))

    return [Route("/setup/state", get_state), Route("/setup/step", set_step, methods=["POST"]),
            Route("/setup/finish", finish, methods=["POST"]),
            Route("/setup/vault/check", vault_check, methods=["POST"]), Route("/setup/vault", vault_set, methods=["POST"]),
            Route("/setup/open", open_now, methods=["POST"]),
            Route("/setup/microphone-settings", microphone_page, methods=["POST"]),
            Route("/setup/migrate/candidates", migrate_candidates),
            Route("/setup/migrate/inspect", migrate_inspect, methods=["POST"]),
            Route("/setup/migrate/apply", migrate_apply, methods=["POST"]),
            Route("/setup/migrate/tasks", migrate_tasks),
            Route("/setup/migrate/tasks/disable", migrate_disable, methods=["POST"]),
            Route("/setup/test", test_get), Route("/setup/test/start", test_start, methods=["POST"]),
            Route("/settings/general", general_settings, methods=["GET", "PATCH"]),
            Route("/settings/general/open", open_folder, methods=["POST"])]
