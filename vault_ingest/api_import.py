"""The Import screen's side of the engine: where recordings can come from, the list of one source with a state
per recording, and the import of several at once. Routes under `/import/*` and `/phone/*`, events `import.*` and
`phone.*` on `/events`.

Three sources feed one list and one ledger (`state/phone_imports.json`, keyed by SHA-256): the phone over USB
(Windows, `phone_mtp.ShellPhone`), a folder, and files the user picked or dropped. Each is read by a
`phone.PhoneMonitor` without windows. Everything that touches a source runs on one worker thread, the one that
initialises COM for the phone; a request only queues work for it and answers with what is known so far.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import os
import queue
import re
import threading
from concurrent.futures import Future
from pathlib import Path

from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse
from starlette.routing import Route

from . import desktop
from .clients import fold, load_clients
from .config import set_env_key
from .import_sources import (FILE_EXTENSIONS, FOLDER_EXTENSIONS, FilesSource, FolderSource, mounted_phones,
                             suggest_folders)
from .phone import (PHONE_EXTENSIONS, PHONE_SKIP_LABEL, BulkRow, Candidate, ImportLedger, PhoneMonitor, SeenCache,
                    SourceUnavailable, aware, choice_label, format_length, recording_day)
from .picker import PERSONAL, Created, DecideLater, PickerState, Select, Skip, apply_picker_result
from .sessions import iso
from .vault import sanitize_name

log = logging.getLogger("vault_ingest")

PHONE = "phone"
FILES = "files"
FOLDER_PREFIX = "folder:"
FOLDER_SETTLE_SECONDS = 10.0        # a file in a folder counts as still being written for this long after its last change
RECENT_FOLDERS = 8
REQUEST_FILE = "phone-import.request"       # `vault-ingest phone import` leaves it; the app then opens Import
DEFAULT_DEVICE = "My Phone"                 # companion.toml's placeholder: no phone has been chosen yet
# what a row's state is called on the screen
STATES = {"new": "new", "queued": "queued", "ingested": "imported", "skipped": "skipped",
          "in progress": "recording", "unreadable": "unreadable"}
PHONE_KEYS = {"device_name": "PHONE_DEVICE_NAME", "usb_id": "PHONE_USB_ID", "folder": "PHONE_FOLDER"}
USB_ID = re.compile(r"USB\\VID_[0-9A-F]{4}&PID_[0-9A-F]{4}", re.I)
NAMED = re.compile(r"^(?P<client>.+?) - (?P<date>\d{4}-\d{2}-\d{2}) - (?P<title>.+)$")
UNAVAILABLE = {
    PHONE: {"absent": "The phone is not connected.", "unreadable": "The phone does not allow file access yet.",
            "gone": "The phone was unplugged while its recordings were being checked."},
    "folder": {"absent": "This folder is not there right now. If it is on a phone or a card, connect it again.",
               "unreadable": "This folder cannot be read.",
               "gone": "The folder went away while its recordings were being checked."},
}


def suggest(stem: str, clients) -> tuple[str | None, str]:
    """(client, title) read from a file name: `<Client> - YYYY-MM-DD - <Title>`, or a name that starts with a
    client's name or alias. The client is None when the name gives none that exists."""
    names = {fold(alias): record.name for record in clients for alias in (record.name, *record.aliases) if alias}
    for fixed in ("Unsorted", PERSONAL):
        names.setdefault(fold(fixed), fixed)
    match = NAMED.match(stem)
    if match:
        return names.get(fold(match["client"].strip())), match["title"].strip()
    folded, best = fold(stem), ""
    for alias in names:
        if len(alias) > len(best) and folded.startswith(alias) and not folded[len(alias):len(alias) + 1].isalnum():
            best = alias
    found = names.get(best) if best else None
    return (found if found not in ("Unsorted", PERSONAL) else None), stem


def phone_steps(supported: bool, configured: bool, usb: bool, access: str) -> list[dict]:
    """What has to happen on the phone, in the order the screen shows it, each `done`, `current` or `todo`.
    Windows cannot tell a locked phone from one that is charging only until file transfer is on, so both
    stay open until the storage shows."""
    done = {"plug": usb or access != "none",
            "unlock": access in ("no_folder", "ready"),
            "transfer": access in ("locked", "no_folder", "ready"),
            "folder": access == "ready"}
    if not supported or not configured:
        done = dict.fromkeys(done, False)
    steps, current = [], False
    for step in ("plug", "unlock", "transfer", "folder"):
        state = "done" if done[step] else "todo" if current else "current"
        current = current or not done[step]
        steps.append({"id": step, "state": state})
    return steps


class ImportService:
    """Sources, their listings and the one import job. `work_once` is one round of the worker thread; tests
    call it directly instead of starting the thread."""

    def __init__(self, engine, *, phone_factory=None, notify=None):
        self.engine = engine
        self.s, self.cfg = engine.s, engine.cfg
        self.state_dir = Path(engine.data_dir) / "state"
        self.ledger = ImportLedger(self.state_dir / "phone_imports.json")
        self.seen = SeenCache(self.state_dir / "phone_seen.json")
        self.hash_cache: dict = {}
        self.readers: dict[str, PhoneMonitor] = {}
        self.views: dict[str, dict] = {}
        self._rescan: set[str] = set()             # sources that changed while they were being checked
        self.job: dict | None = None
        self.pickers: dict[str, PickerState] = {}
        self.phone_factory = phone_factory                  # tests give a fake phone; Windows gives ShellPhone
        self.phone_supported = desktop.IS_WINDOWS or phone_factory is not None
        self.enabled = bool(self.cfg.phone_enabled) or phone_factory is not None
        self.configured = phone_factory is not None or bool(os.getenv(PHONE_KEYS["device_name"])) \
            or self.cfg.phone_device_name != DEFAULT_DEVICE
        self.notify = notify
        self.lock = threading.RLock()
        self._jobs: queue.Queue = queue.Queue()
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None
        self._job_number = 0
        self._phone_listed: dict | None = None
        self._phone_published: dict | None = None
        self._open_phone()

    # ---------------------------------------------------------------- the worker thread
    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, name="phone-import", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        thread, self._thread = self._thread, None
        if thread is not None:
            thread.join(timeout=5)
        for reader in list(self.readers.values()):
            reader._drop_listing()

    def _loop(self) -> None:
        try:
            import comtypes
            comtypes.CoInitialize()
        except Exception:  # noqa: BLE001  not Windows, or COM was already started
            log.debug("COM init for the import thread", exc_info=True)
        for reader in list(self.readers.values()):
            reader._clear_stale_temp()
        while not self._stop.is_set():
            try:
                self.work_once()
            except Exception:  # noqa: BLE001  one bad round must not end imports for good
                log.exception("Import round failed")
            self._wake.wait(self.cfg.phone_poll_seconds)
            self._wake.clear()

    def work_once(self, now: dt.datetime | None = None) -> None:
        """Queued requests, then one look at the phone, then whatever that look queued."""
        self._run_jobs()
        phone = self.readers.get(PHONE)
        if phone is not None:
            self._take_request_file()
            try:
                phone.tick_once(now)
            except Exception:  # noqa: BLE001
                log.exception("Phone scan failed")
            self._after_tick(phone)
        self._run_jobs()

    def _run_jobs(self) -> None:
        while True:
            try:
                job = self._jobs.get_nowait()
            except queue.Empty:
                return
            try:
                job()
            except Exception:  # noqa: BLE001
                log.exception("Import request failed")

    def submit(self, job) -> None:
        self._jobs.put(job)
        self._wake.set()

    def call(self, fn, timeout: float = 30.0):
        """Run `fn` on the worker thread and wait for what it returns (the phone is only touched there)."""
        if self._thread is None:
            return fn()
        future: Future = Future()

        def job() -> None:
            try:
                future.set_result(fn())
            except Exception as e:  # noqa: BLE001
                future.set_exception(e)

        self.submit(job)
        return future.result(timeout)

    def publish(self, event: str, data) -> None:
        self.engine.events.publish(event, data)

    # ---------------------------------------------------------------- sources
    def _reader(self, storage, **options) -> PhoneMonitor:
        s = self.s
        reader = PhoneMonitor(storage, self.ledger, s.inbox, s.review, s.system / "audio", s.clients,
                              s.system / "ingest-log.json", self.state_dir / "phone-tmp",
                              create_client=self._create_client, seen=self.seen, **options)
        reader.hash_cache = self.hash_cache
        return reader

    def _create_client(self, action) -> str | None:
        return apply_picker_result(action, None, None, self.s, self.engine.meeting_map)

    def _open_phone(self) -> None:
        """The USB phone's reader, when this system can read one and a phone has been chosen."""
        old = self.readers.pop(PHONE, None)
        if old is not None:
            old._drop_listing()
        self.views.pop(PHONE, None)
        self._phone_listed = None
        if not (self.phone_supported and self.configured and self.enabled):
            return
        cfg = self.cfg
        if self.phone_factory is not None:
            storage = self.phone_factory(cfg.phone_device_name, cfg.phone_usb_id, cfg.phone_folder)
        else:
            from .phone_mtp import ShellPhone

            storage = ShellPhone(cfg.phone_device_name, cfg.phone_usb_id, cfg.phone_folder)
        self.readers[PHONE] = self._reader(storage, settle_seconds=cfg.phone_settle_seconds, toast=self._notice,
                                           on_new=self._phone_found, extensions=PHONE_EXTENSIONS)

    def source_id(self, source) -> str:
        """`phone`, `files` or `folder:<path>` from what a request named. Opens the reader of a folder."""
        if source in (PHONE, FILES):
            sid = source
        elif isinstance(source, str) and source.startswith(FOLDER_PREFIX):
            sid = FOLDER_PREFIX + self._folder(source[len(FOLDER_PREFIX):])
        elif isinstance(source, dict) and source.get("kind") == "folder":
            sid = FOLDER_PREFIX + self._folder(source.get("path"))
        elif isinstance(source, dict) and source.get("kind") in (PHONE, FILES):
            sid = source["kind"]
        else:
            raise ValueError("source is phone, files or {kind: folder, path}")
        with self.lock:
            if sid == PHONE and PHONE not in self.readers:
                raise LookupError("no phone is set up for USB import")
            if sid == FILES and FILES not in self.readers:
                self.readers[FILES] = self._reader(FilesSource(), settle_seconds=0.0, extensions=FILE_EXTENSIONS,
                                                   calls=True)
            if sid.startswith(FOLDER_PREFIX) and sid not in self.readers:
                self.readers[sid] = self._reader(FolderSource(sid[len(FOLDER_PREFIX):]), calls=True,
                                                 settle_seconds=FOLDER_SETTLE_SECONDS, extensions=FOLDER_EXTENSIONS)
        return sid

    @staticmethod
    def _folder(raw) -> str:
        if not isinstance(raw, str) or not raw.strip() or "\x00" in raw:
            raise ValueError("give the folder's path")
        path = Path(raw.strip()).expanduser()
        if not path.is_absolute():
            raise ValueError("the folder's path must be absolute")
        return str(path)

    def _recent_file(self) -> Path:
        return self.state_dir / "import_folders.json"

    def recent_folders(self) -> list[str]:
        try:
            data = json.loads(self._recent_file().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        return [str(p) for p in data.get("folders", []) if isinstance(p, str)] if isinstance(data, dict) else []

    def _remember_folder(self, path: str | None, forget: str | None = None) -> None:
        folders = [p for p in self.recent_folders() if p not in (path, forget)]
        if path:
            folders.insert(0, path)
        try:
            self.state_dir.mkdir(parents=True, exist_ok=True)
            self._recent_file().write_text(json.dumps({"folders": folders[:RECENT_FOLDERS]}, indent=2) + "\n",
                                           encoding="utf-8")
        except OSError:
            log.warning("Could not save %s", self._recent_file())

    def forget_folder(self, raw) -> None:
        path = self._folder(raw)
        self._remember_folder(None, forget=path)
        with self.lock:
            reader = self.readers.pop(FOLDER_PREFIX + path, None)
            self.views.pop(FOLDER_PREFIX + path, None)
        if reader is not None:
            self.submit(reader._drop_listing)

    def sources(self) -> dict:
        """What the screen offers: the phone's state, folders used before, phones the desktop mounted."""
        folders = [{"source": FOLDER_PREFIX + p, "path": p, "name": Path(p).name or p, "there": Path(p).is_dir()}
                   for p in self.recent_folders()]
        try:
            mounted = mounted_phones()
        except OSError:
            mounted = []
        return {"os": desktop.os_key(), "phone": self.phone_status(), "folders": folders, "mounted": mounted,
                "extensions": {"phone": sorted(PHONE_EXTENSIONS), "folder": sorted(FOLDER_EXTENSIONS),
                               "files": sorted(FILE_EXTENSIONS)},
                "job": self.job}

    # ---------------------------------------------------------------- listings
    def view(self, sid: str) -> dict:
        with self.lock:
            return self.views.setdefault(sid, {"source": sid, "state": "idle", "reason": None, "message": None,
                                               "progress": None, "rows": [], "refused": []})

    def snapshot(self, sid: str) -> dict:
        with self.lock:
            view = self.view(sid)
            return {**view, "rows": list(view["rows"]), "counts": self._counts(view["rows"])}

    @staticmethod
    def _counts(rows: list[dict]) -> dict:
        counts: dict[str, int] = {}
        for row in rows:
            counts[row["state"]] = counts.get(row["state"], 0) + 1
        return counts

    def request_list(self, source) -> dict:
        """Start checking a source; the answer is what is known now. `import.list` says when it is ready."""
        sid = self.source_id(source)
        with self.lock:
            view = self.view(sid)
            if view["state"] != "scanning":
                view.update(state="scanning", reason=None, message=None, progress=None)
                self.submit(lambda: self._scan(sid))
        if sid.startswith(FOLDER_PREFIX):
            self._remember_folder(sid[len(FOLDER_PREFIX):])
        return self.snapshot(sid)

    def _scan(self, sid: str) -> None:
        reader = self.readers.get(sid)
        if reader is None:
            return

        def progress(done: int, total: int, name: str) -> None:
            data = {"done": done, "total": total, "name": name}
            with self.lock:
                self.view(sid)["progress"] = data
            self.publish("import.scan", {"source": sid, **data})

        try:
            candidates = reader.listing(progress=progress)
        except SourceUnavailable as e:
            kind = PHONE if sid == PHONE else "folder"
            self._set_view(sid, [], state="unavailable", reason=e.reason, message=UNAVAILABLE[kind][e.reason])
        except Exception as e:  # noqa: BLE001  shown on the screen, not only in the log
            log.exception("Could not list %s", sid)
            self._set_view(sid, [], state="error", reason="error", message=str(e) or e.__class__.__name__)
        else:
            self._set_view(sid, candidates)
        with self.lock:
            again = sid in self._rescan
            self._rescan.discard(sid)
        if again:
            self.request_list(sid)
        if sid == PHONE:
            self._phone_listed = reader.listed
            self._publish_phone()

    def _rows(self, candidates: list[Candidate]) -> list[dict]:
        clients = load_clients(self.s.clients)
        rows = []
        for cand in candidates:
            rec = cand.rec
            client, title = suggest(Path(rec.name).stem, clients)
            rows.append({"key": rec.phone_path, "name": rec.name, "recorded": iso(aware(rec.mtime)),
                         "day": recording_day(rec.name, rec.mtime).isoformat(),
                         "length": format_length(cand.length or rec.duration), "size": rec.size,
                         "state": STATES.get(cand.status, cand.status), "vault_name": cand.vault_name,
                         "error": cand.error, "client": client, "title": title})
        return rows

    def _set_view(self, sid: str, candidates: list[Candidate], state: str = "ready", reason: str | None = None,
                  message: str | None = None) -> None:
        rows = self._rows(candidates)
        with self.lock:
            self.view(sid).update(state=state, reason=reason, message=message, progress=None, rows=rows)
        self.publish("import.list", {"source": sid, "state": state, "reason": reason, "message": message,
                                     "counts": self._counts(rows)})

    def _listed(self, reader: PhoneMonitor) -> list[Candidate]:
        return sorted(reader.listed.values(), key=lambda cand: (aware(cand.rec.mtime), cand.rec.name), reverse=True)

    # ---------------------------------------------------------------- picked or dropped files
    def add_files(self, paths, remove=()) -> dict:
        """Add files to (or take rows out of) the list of picked files, then check them like any source."""
        if not isinstance(paths, list) or not isinstance(remove, list) \
                or not all(isinstance(p, str) and p and "\x00" not in p for p in [*paths, *remove]):
            raise ValueError("paths is a list of file paths")
        if any(not Path(p).is_absolute() for p in paths):
            raise ValueError("file paths must be absolute")
        sid = self.source_id(FILES)
        storage: FilesSource = self.readers[sid].storage
        with self.lock:
            storage.remove(remove)
            refused = storage.add(paths)
            view = self.view(sid)
            view["refused"] = refused
            if view["state"] == "scanning":
                self._rescan.add(sid)              # the check that is running may be past the point of seeing these
        return self.request_list(sid)

    # ---------------------------------------------------------------- the import job
    def request_import(self, source, rows) -> dict:
        """Import rows of a listed source: `{key, action: import | skip | later, client | create, title}` each.
        One job at a time; progress comes as `import.progress`, the end as `import.done`."""
        sid = self.source_id(source)
        if not isinstance(rows, list) or not rows:
            raise ValueError("rows is a list of {key, action}")
        with self.lock:
            if self.job is not None and self.job["state"] == "running":
                raise RuntimeError("an import is already running")
            view = self.view(sid)
            if view["state"] != "ready":
                raise RuntimeError("list the source first")
            listed = {row["key"]: row for row in view["rows"]}
            known = {record.name for record in load_clients(self.s.clients)} | {"Unsorted", PERSONAL}
            choices: dict[str, BulkRow] = {}
            for raw in rows:
                row = self._choice(raw, listed, known)
                choices[row.key] = row
            copying = [row for row in choices.values() if isinstance(row.action, (Select, Created))
                       and listed[row.key]["state"] == "new"]
            self._job_number += 1
            self.job = {"id": self._job_number, "source": sid, "state": "running", "total": len(copying), "done": 0,
                        "current": None, "stopping": False, "summary": None, "message": None,
                        "rows": {row.key: {"state": "waiting", "detail": ""} for row in copying}}
            job = self.job
        self.submit(lambda: self._run_import(job, choices))
        return job

    @staticmethod
    def _choice(raw, listed: dict[str, dict], known: set[str]) -> BulkRow:
        if not isinstance(raw, dict) or not isinstance(raw.get("key"), str) or raw["key"] not in listed:
            raise ValueError("each row names a recording of the list by its key")
        info = listed[raw["key"]]
        title = raw.get("title")
        if title is not None and (not isinstance(title, str) or len(title) > 200 or re.search(r"[\r\n\x00]", title)):
            raise ValueError("title is one line of text")
        title = (title or "").strip() or info["title"]
        action = raw.get("action")
        create = raw.get("create")
        if action == "skip":
            chosen = Skip(title)
        elif action == "later":
            chosen = None
        elif action != "import":
            raise ValueError("action is import, skip or later")
        elif isinstance(create, dict):
            name = sanitize_name(str(create.get("name") or ""))
            fields = [create.get(k) for k in ("contact", "company", "note")]
            if not name or name == "Untitled" or any(f is not None and not isinstance(f, str) for f in fields):
                raise ValueError("create needs a name; contact, company and note are text")
            chosen = Created(name, *[(f or "").strip() or None for f in fields], title)
        elif isinstance(raw.get("client"), str) and raw["client"] in known:
            chosen = Select(raw["client"], title)
        else:
            raise ValueError(f"no such client: {raw.get('client')!r}")
        return BulkRow(key=info["key"], name=info["name"], when=dt.datetime.fromisoformat(info["recorded"]),
                       length=info["length"], ticked=True, action=chosen, title=title)

    def _run_import(self, job: dict, choices: dict[str, BulkRow]) -> None:
        sid = job["source"]
        reader = self.readers.get(sid)

        def report(event: dict) -> None:
            with self.lock:
                job["rows"][event["key"]] = {"state": event["state"], "detail": event["detail"]}
                job["current"] = event["name"] if event["state"] == "copying" else None
                job["done"] = sum(1 for row in job["rows"].values() if row["state"] not in ("waiting", "copying"))
            self.publish("import.progress", {"job": job["id"], "source": sid, **event, "done": job["done"]})

        try:
            if reader is None:
                raise RuntimeError("the source is gone")
            result = reader.import_listed(choices, report, should_stop=lambda: job["stopping"])
        except Exception as e:  # noqa: BLE001
            log.exception("Import stopped")
            with self.lock:
                job.update(state="failed", current=None, message=str(e) or e.__class__.__name__)
        else:
            with self.lock:
                for key, (outcome, detail) in result.rows.items():
                    job["rows"][key] = {"state": outcome, "detail": detail}
                job.update(state="done", current=None, summary={
                    "imported": result.imported, "skipped": result.skipped, "later": result.later,
                    "already": result.already, "stopped": result.stopped,
                    "failed": [{"name": name, "reason": why} for name, why in result.failed],
                    "text": result.summary()})
        if reader is not None:
            if sid == FILES and job["state"] == "done":
                # picked files leave the list once they are in the vault or were skipped
                storage: FilesSource = reader.storage
                storage.remove([c.rec.phone_path for c in reader.listed.values() if c.status != "new"])
                reader._keep_listing([c for c in self._listed(reader) if c.status == "new"])
            self._set_view(sid, self._listed(reader))
        self.publish("import.done", job)

    def stop_import(self) -> dict | None:
        """Finish the file being copied, leave the rest for later."""
        with self.lock:
            if self.job is not None and self.job["state"] == "running":
                self.job["stopping"] = True
            return self.job

    # ---------------------------------------------------------------- the phone
    def phone_status(self) -> dict:
        cfg = self.cfg
        reader = self.readers.get(PHONE)
        link = dict(reader.link) if reader is not None else {"usb": False, "access": "none"}
        with self.lock:
            new = sum(1 for row in self.views.get(PHONE, {}).get("rows", []) if row["state"] == "new")
        return {"os": desktop.os_key(), "supported": self.phone_supported, "enabled": self.enabled,
                "configured": self.configured, "device": cfg.phone_device_name if self.configured else None,
                "usb_id": cfg.phone_usb_id if self.configured else None, "folder": cfg.phone_folder,
                "usb": link["usb"], "access": link["access"], "new": new,
                "steps": phone_steps(self.phone_supported, self.configured, link["usb"], link["access"])}

    def _publish_phone(self) -> None:
        status = self.phone_status()
        if status != self._phone_published:
            self._phone_published = status
            self.publish("phone.state", status)

    def _notice(self, text: str) -> None:
        """What the companion shows as a toast: the screen gets it as an event."""
        self.publish("phone.notice", {"text": text})

    def _phone_found(self, new: list[Candidate]) -> None:
        """New recordings on a phone that was just plugged in: say so; the Import screen lists them."""
        newest = new[0].rec
        count = len(new)
        text = f"{count} new recording{'s' if count != 1 else ''} on your phone"
        self.publish("phone.new_recordings", {
            "count": count, "text": text, "device": self.cfg.phone_device_name,
            "newest": {"key": newest.phone_path, "name": newest.name, "recorded": iso(aware(newest.mtime)),
                       "length": format_length(new[0].length or newest.duration)}})
        if self.notify is not None:
            self.notify(f"{text}. Open vault-ingest > Import to choose which ones to bring in.")

    def _after_tick(self, phone: PhoneMonitor) -> None:
        """Turn what the look at the phone left behind into the list the screen reads."""
        changed, self._phone_listed = phone.listed is not self._phone_listed, phone.listed
        with self.lock:
            view = dict(self.view(PHONE))
        if phone.link["usb"] and phone.link["access"] == "ready":
            if changed:
                self._set_view(PHONE, self._listed(phone))
        elif view["state"] != "scanning":
            reason = "unreadable" if phone.link["usb"] else "absent"
            if view["state"] != "unavailable" or view["reason"] != reason:
                self._set_view(PHONE, [], state="unavailable", reason=reason, message=UNAVAILABLE[PHONE][reason])
        self._publish_phone()

    def _take_request_file(self) -> None:
        path = self.state_dir / REQUEST_FILE
        if not path.is_file():
            return
        try:
            path.unlink()
        except OSError:
            return
        log.info("Import screen asked for from the command line")
        self.publish("import.open", {"source": PHONE})
        link = getattr(self.engine, "link", None)
        if link is not None:
            link.send("main show")            # the app may be in the tray

    def phone_devices(self) -> dict:
        """Phones the system shows right now, for choosing one. Windows only."""
        if not desktop.IS_WINDOWS:
            return {"supported": False, "devices": []}
        from .phone_mtp import list_devices

        return {"supported": True, "devices": self.call(list_devices)}

    def phone_folders(self, device: str | None, path: str) -> dict:
        """Folders on the phone below `path`, and the recorder folders found on it, for choosing one."""
        parts = [part for part in path.replace("\\", "/").split("/") if part]
        if any(part in (".", "..") for part in parts):
            raise ValueError("bad path")
        device = device or (self.cfg.phone_device_name if self.configured else None)
        if not desktop.IS_WINDOWS or not device:
            return {"supported": desktop.IS_WINDOWS, "device": device, "path": "/".join(parts), "folders": None,
                    "suggested": []}
        from .phone_mtp import list_folders

        def look() -> dict:
            folders = list_folders(device, parts)
            suggested = suggest_folders(lambda below: list_folders(device, below)) if not parts and folders else []
            return {"supported": True, "device": device, "path": "/".join(parts), "folders": folders,
                    "suggested": suggested}

        return self.call(look)

    def change_phone(self, changes: dict) -> dict:
        """`{device_name, usb_id, folder, enabled}`: validated, written to .env (this computer), applied at once."""
        writes: list[tuple[str, str]] = []
        for field, key in PHONE_KEYS.items():
            if field not in changes:
                continue
            value = changes[field]
            if not isinstance(value, str) or not value.strip() or len(value) > 300 or re.search(r"[\r\n\x00]", value):
                raise ValueError(f"{field} is one line of text")
            value = value.strip()
            if field == "usb_id" and not USB_ID.fullmatch(value):
                raise ValueError(r"usb_id looks like USB\VID_04E8&PID_6860")
            if field == "folder":
                value = "/".join(part for part in value.replace("\\", "/").split("/") if part)
                if not value or any(part in (".", "..") for part in value.split("/")):
                    raise ValueError("folder is a path on the phone, e.g. Internal storage/Recordings")
            writes.append((key, value))
        if "enabled" in changes:
            if not isinstance(changes["enabled"], bool):
                raise ValueError("enabled must be true or false")
            writes.append(("PHONE_ENABLED", "true" if changes["enabled"] else "false"))
        if not writes:
            raise ValueError("nothing to change: device_name, usb_id, folder or enabled")
        with self.lock:
            if self.job is not None and self.job["state"] == "running":
                raise RuntimeError("an import is running; change the phone when it is done")
        for key, value in writes:
            set_env_key(self.engine.env_file, key, value)
            os.environ[key] = value                 # a restart of the engine reads the same values
        cfg = self.cfg
        for field, key in PHONE_KEYS.items():
            if key in dict(writes):
                setattr(cfg, f"phone_{field}", dict(writes)[key])
        if "enabled" in changes:
            self.enabled = cfg.phone_enabled = changes["enabled"] and self.phone_supported
        if "device_name" in changes:
            self.configured = True
        self.call(self._open_phone)
        self._wake.set()
        self._publish_phone()
        return self.phone_status()

    # ---------------------------------------------------------------- the client picker for a row
    def picker_open(self, target: str, title: str = "", preselect: str | None = None) -> dict:
        state = PickerState(load_clients(self.s.clients), preselect=preselect, title=title,
                            skip_label=PHONE_SKIP_LABEL)
        self.pickers[target] = state
        while len(self.pickers) > 20:
            self.pickers.pop(next(iter(self.pickers)))
        return self._picker_view(state)

    def picker_event(self, target: str, kind: str, value) -> dict:
        """The popup's picker events (`Engine.picker_event`), for a row of the list instead of a meeting.
        Nothing is written here: a new client is created when its row is imported."""
        state = self.pickers.get(target)
        if state is None:
            raise LookupError("open the picker first")
        action = None
        if kind == "query":
            state.set_query(str(value or ""))
        elif kind == "move":
            state.move(int(value or 0))
        elif kind == "select" and state.mode == "browse":
            state.selected = max(0, min(len(state.rows) - 1, int(value or 0)))
        elif kind == "title":
            state.title = str(value or "")
        elif kind == "confirm":
            action = state.confirm()
        elif kind == "submit_field":
            action = state.submit_field(str(value or ""))
        elif kind == "answer_duplicate":
            action = state.answer_duplicate(bool(value))
        elif kind == "back":
            state.back()
        elif kind == "cancel":
            action = state.cancel()
        else:
            raise ValueError(f"unknown picker event {kind!r}")
        choice = None
        if isinstance(action, Select):
            choice = {"kind": "client", "client": action.client, "title": action.title}
        elif isinstance(action, Created):
            choice = {"kind": "create", "client": action.name, "title": action.title,
                      "create": {"name": action.name, "contact": action.contact, "company": action.company,
                                 "note": action.note}}
        elif isinstance(action, Skip):
            choice = {"kind": "skip", "client": None, "title": ""}
        if choice is not None:
            choice["label"] = choice_label(action)
        done = isinstance(action, (Select, Created, Skip, DecideLater))
        if done:
            self.pickers.pop(target, None)
        return {**self._picker_view(state), "done": done, "choice": choice}

    @staticmethod
    def _picker_view(state: PickerState) -> dict:
        return {"rows": [{"kind": r.kind, "label": r.label, "client": r.client, "via": r.via} for r in state.rows],
                "selected": state.selected, "mode": state.mode, "prompt": state.prompt, "hint": state.hint,
                "field_value": state.field_value, "query": state.query, "title": state.title}


def routes(engine) -> list[Route]:
    """The routes of the Import screen. The service they share is kept on the engine as `engine.importer`."""
    notify = None
    if getattr(engine, "watch", None) is not None:          # a real `serve`, not an engine built for a test
        from .gpu import show_toast as notify
    service = engine.importer = ImportService(engine, notify=notify)

    async def body(request) -> dict:
        try:
            data = await request.json()
        except ValueError:
            data = None
        if not isinstance(data, dict):
            raise ValueError("the body must be a JSON object")
        return data

    def failed(e: Exception) -> JSONResponse:
        status = 404 if isinstance(e, LookupError) else 409 if isinstance(e, RuntimeError) else 400
        return JSONResponse({"error": str(e).strip("'\"")}, status_code=status)

    def sources(request):
        return JSONResponse(service.sources())

    async def listing(request):
        try:
            if request.method == "POST":
                return JSONResponse(await run_in_threadpool(service.request_list, (await body(request)).get("source")))
            return JSONResponse(service.snapshot(service.source_id(request.query_params.get("source", ""))))
        except (ValueError, LookupError) as e:
            return failed(e)

    async def files(request):
        try:
            data = await body(request)
            return JSONResponse(await run_in_threadpool(service.add_files, data.get("paths") or [],
                                                        data.get("remove") or []))
        except (ValueError, LookupError) as e:
            return failed(e)

    async def folders(request):
        try:
            service.forget_folder((await body(request)).get("forget"))
        except ValueError as e:
            return failed(e)
        return JSONResponse(service.sources())

    async def run(request):
        try:
            data = await body(request)
            return JSONResponse(await run_in_threadpool(service.request_import, data.get("source"), data.get("rows")))
        except (ValueError, LookupError, RuntimeError) as e:
            return failed(e)

    def job(request):
        return JSONResponse(service.job)

    def stop(request):
        return JSONResponse(service.stop_import())

    async def picker_open(request):
        try:
            data = await body(request)
            target = data.get("target")
            if not isinstance(target, str) or not target or len(target) > 2000:
                raise ValueError("target names the row, or * for every ticked row")
            preselect = data.get("client") if isinstance(data.get("client"), str) else None
            return JSONResponse(service.picker_open(target, str(data.get("title") or ""), preselect))
        except ValueError as e:
            return failed(e)

    async def picker_event(request):
        try:
            data = await body(request)
            return JSONResponse(service.picker_event(str(data.get("target") or ""), str(data.get("type")),
                                                     data.get("value")))
        except (ValueError, TypeError, LookupError) as e:
            return failed(e)

    async def phone(request):
        if request.method == "GET":
            return JSONResponse(service.phone_status())
        try:
            return JSONResponse(await run_in_threadpool(service.change_phone, await body(request)))
        except (ValueError, RuntimeError) as e:
            return failed(e)
        except TimeoutError:
            return JSONResponse({"error": "the phone did not answer; try again"}, status_code=409)

    async def phone_devices(request):
        try:
            return JSONResponse(await run_in_threadpool(service.phone_devices))
        except Exception as e:  # noqa: BLE001  the Windows Shell can refuse; the screen shows why
            log.warning("Could not list the phones: %s", e)
            return JSONResponse({"error": str(e) or e.__class__.__name__}, status_code=409)

    async def phone_folders(request):
        try:
            return JSONResponse(await run_in_threadpool(service.phone_folders, request.query_params.get("device"),
                                                        request.query_params.get("path", "")))
        except ValueError as e:
            return failed(e)
        except Exception as e:  # noqa: BLE001
            log.warning("Could not list the phone's folders: %s", e)
            return JSONResponse({"error": str(e) or e.__class__.__name__}, status_code=409)

    return [Route("/import/sources", sources), Route("/import/list", listing, methods=["GET", "POST"]),
            Route("/import/files", files, methods=["POST"]), Route("/import/folders", folders, methods=["POST"]),
            Route("/import/run", run, methods=["POST"]), Route("/import/job", job),
            Route("/import/stop", stop, methods=["POST"]),
            Route("/import/picker/open", picker_open, methods=["POST"]),
            Route("/import/picker/event", picker_event, methods=["POST"]),
            Route("/phone", phone, methods=["GET", "PATCH"]), Route("/phone/devices", phone_devices),
            Route("/phone/folders", phone_folders)]
