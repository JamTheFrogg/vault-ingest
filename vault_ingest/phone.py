"""Copy new phone recordings into 00_Inbox when the phone is plugged in.

The phone is read-only. "Already ingested" is a SHA-256 ledger in this tool's
state folder, not a guess from the file name. Every recording in the folder is
checked. One new recording opens the client picker; several open one list. The
meeting companion owns the windows; this module decides and names the files.

The desktop app has no window here: its monitor keeps what it found as a listing
(`listing`) and imports the rows the Import screen sends (`import_listed`). A folder
or a set of picked files is read through the same four methods as the phone.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import os
import re
import shutil
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from .picker import PERSONAL, Created, DecideLater, Select, Skip
from .sessions import aware, from_timestamp, hms_seconds
from .vault import get_frontmatter, sanitize_name, sha256_file

log = logging.getLogger("vault_ingest")

PHONE_EXTENSIONS = {".m4a", ".mp3", ".wav", ".aac", ".amr", ".3ga", ".ogg", ".opus"}
PHONE_SKIP_LABEL = "Not a meeting / skip"
ALREADY_TOAST = "Latest recording already in vault"
CHARGING_TOAST = "Unlock the phone and choose File transfer"
NOTHING_NEW_TOAST = "No new recordings on your phone"
NOT_CONNECTED_TOAST = "Phone is not connected. Plug it in and choose File transfer."
RETRY_SECONDS = 15
MAX_SCAN_RETRIES = 3                 # an unreadable file is tried this often per connect, then left alone
WAIT_FOR_WRITING_SECONDS = 120.0     # how long new recordings wait for one that is still being written
KEEP_COPIES_BYTES = 1_500_000_000    # local copies kept while the list is open; beyond this, copy again on Import
STALE_TEMP_SECONDS = 3600
SEEN_LIMIT = 500
LATER_LABEL = "Decide later"

# Picker requests that belong to a row of the list window carry this in the session id.
BULK_PREFIX = "phone-list:"
BULK_ALL = BULK_PREFIX + "*"

# YYYY-MM-DD, then YYYYMMDD, then Samsung's YYMMDD_HHMMSS
_ISO_DATE = re.compile(r"(?P<y>19\d{2}|20\d{2})-(?P<m>\d{2})-(?P<d>\d{2})")
_YMD = re.compile(r"(?<!\d)(?P<y>19\d{2}|20\d{2})(?P<m>\d{2})(?P<d>\d{2})(?!\d)")
_VOICE_STAMP = re.compile(r"(?<!\d)(?P<y>\d{2})(?P<m>\d{2})(?P<d>\d{2})_(?P<H>\d{2})(?P<M>\d{2})(?P<S>\d{2})(?!\d)")


class PickerNotReady(RuntimeError):
    pass


class SourceUnavailable(RuntimeError):
    """The phone (or folder) cannot be listed. `reason`: absent | unreadable | gone (went away while it was read)."""

    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason = reason


@dataclass(frozen=True)
class PhoneRecording:
    name: str
    phone_path: str
    size: int
    mtime: dt.datetime
    duration: str = ""


@dataclass(frozen=True)
class Decision:
    kind: str  # idle | charging | empty | waiting | known | copy | scan
    recording: PhoneRecording | None = None
    toast: str = ""
    connected: bool = False
    disconnected: bool = False
    recordings: tuple[PhoneRecording, ...] = ()   # scan: every recording that is not being written
    writing: tuple[PhoneRecording, ...] = ()      # scan: left out because they are still being written


@dataclass
class Candidate:
    """One recording on the phone and what the ledger and the vault know about it."""
    rec: PhoneRecording
    status: str                 # new | queued | ingested | skipped | in progress | unreadable
    digest: str = ""
    vault_name: str = ""
    temp: Path | None = None    # local copy, kept only while a new recording waits for a choice
    length: str = ""
    error: str = ""


@dataclass
class BulkRow:
    """One row of the list window. `action` is what the client picker returned for it."""
    key: str                    # phone path
    name: str
    when: dt.datetime
    length: str = ""
    ticked: bool = True
    action: object | None = None    # Select | Created | Skip; None is "Decide later"
    title: str = ""


@dataclass
class ImportResult:
    """What one import did. `rows` maps a recording's key to (outcome, detail): imported and already carry the
    name in the vault, failed carries the reason."""
    imported: list[str] = field(default_factory=list)
    skipped: int = 0
    later: int = 0
    already: int = 0
    failed: list[tuple[str, str]] = field(default_factory=list)
    rows: dict[str, tuple[str, str]] = field(default_factory=dict)
    stopped: bool = False

    def summary(self, with_failures: bool = True) -> str:
        return import_summary(len(self.imported), self.skipped, self.later, self.failed if with_failures else None,
                              self.already)


@dataclass
class Batch:
    """Several new recordings waiting for the list window."""
    items: list[Candidate]
    stage: str = "pending"      # pending | prompt | list | import | importing
    choices: list[BulkRow] | None = None
    on_demand: bool = False     # asked for with `vault-ingest phone import`: no "N new recordings" popup first
    told_waiting: bool = False
    told_not_ready: bool = False


def mtime_key(when: dt.datetime) -> str:
    return aware(when).replace(microsecond=0).isoformat(timespec="seconds")


def same_moment(stamp: object, when: dt.datetime) -> bool:
    """A stored `mtime_key` and a file time are the same moment, also when the PC's time zone has changed since."""
    if stamp == mtime_key(when):
        return True
    try:
        stored = dt.datetime.fromisoformat(str(stamp))
    except ValueError:
        return False
    return stored.tzinfo is not None and stored == aware(when).replace(microsecond=0)


def format_length(text: str) -> str:
    """`00:01:58` -> `1:58`, `01:00:00` -> `1:00:00`."""
    total = hms_seconds(text)
    if total is None:
        return ""
    hours, rem = divmod(total, 3600)
    minutes, seconds = divmod(rem, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{seconds:02d}"
    return f"{minutes}:{seconds:02d}"


def _wav_seconds(path: Path) -> int | None:
    """Length of a plain WAV file, read without PyAV."""
    import wave

    try:
        with wave.open(str(path), "rb") as handle:
            rate = handle.getframerate()
            return int(round(handle.getnframes() / rate)) if rate else None
    except (wave.Error, EOFError, OSError):
        return None


def file_duration(path: Path) -> str:
    """Length from the local copy. Empty when the file cannot be read (PyAV; a WAV file also without it)."""
    seconds = None
    try:
        import av
    except ImportError:
        av = None
    if av is not None:
        try:
            with av.open(str(path), metadata_errors="ignore") as container:
                if container.duration:
                    seconds = int(round(container.duration / 1_000_000))
        except Exception:  # noqa: BLE001  a missing length still lets the picker open
            seconds = None
    elif path.suffix.lower() == ".wav":
        seconds = _wav_seconds(path)
    if seconds is None:
        return ""
    return format_length(f"{seconds // 3600:02d}:{(seconds % 3600) // 60:02d}:{seconds % 60:02d}")


def _date(year: int, month: int, day: int) -> dt.date | None:
    try:
        return dt.date(year, month, day)
    except ValueError:
        return None


def recording_day(name: str, mtime: dt.datetime) -> dt.date:
    """The day the recording was made: a date in the file name, otherwise the local mtime."""
    stem = Path(name).stem
    for pattern, century in ((_ISO_DATE, False), (_YMD, False)):
        match = pattern.search(stem)
        if match:
            found = _date(int(match.group("y")), int(match.group("m")), int(match.group("d")))
            if found:
                return found
    match = _VOICE_STAMP.search(stem)
    if match:
        year = int(match.group("y"))
        year += 2000 if year < 70 else 1900
        found = _date(year, int(match.group("m")), int(match.group("d")))
        if found:
            return found
    return aware(mtime).date()


def inbox_filename(client: str, day: dt.date, title: str | None, stem: str, ext: str) -> str:
    """`<Client> - YYYY-MM-DD - <Title>.<ext>`. An empty title keeps the recorder's file name."""
    client_name = sanitize_name(client)
    typed = sanitize_name(title.strip()) if title and title.strip() else ""
    if not typed or typed == "Untitled":
        typed = sanitize_name(stem) or "Recording"
    suffix = ext.lower() if ext.startswith(".") else f".{ext.lower()}"
    return f"{client_name} - {day.isoformat()} - {typed}{suffix}"


def picker_heading(rec: PhoneRecording, length: str = "") -> str:
    local = aware(rec.mtime)
    text = f"{rec.name} · {local.strftime('%Y-%m-%d %H:%M')}"
    shown = format_length(length or rec.duration)
    if shown:
        text += f" · {shown}"
    return text


def excluded_path(phone_path: str) -> bool:
    """Call recordings stay on the phone. `Recordings/Call` is never a voice memo."""
    return any(part.lower() == "call" for part in phone_path.replace("\\", "/").split("/"))


def candidate_recordings(files: list[PhoneRecording], extensions=PHONE_EXTENSIONS,
                         calls: bool = False) -> list[PhoneRecording]:
    """Every voice recording in the listing, newest first. Other file types and call recordings are left out
    (`calls=True` keeps them: a folder the user picked is taken as it is)."""
    kept = [rec for rec in files
            if Path(rec.name).suffix.lower() in extensions and (calls or not excluded_path(rec.phone_path))]
    return sorted(kept, key=lambda rec: (aware(rec.mtime), rec.name), reverse=True)


def newest_recording(files: list[PhoneRecording]) -> PhoneRecording | None:
    kept = candidate_recordings(files)
    return kept[0] if kept else None


def recording_in_progress(mtime: dt.datetime, now: dt.datetime, previous_size: int | None, size: int,
                          settle_seconds: float) -> bool:
    """True when the memo is still being written. The first sighting has no previous size."""
    if (aware(now) - aware(mtime)).total_seconds() < settle_seconds:
        return True
    return previous_size is not None and previous_size != size


def choice_label(action) -> str:
    """What a row of the list window shows in its client field."""
    if isinstance(action, Skip):
        return PHONE_SKIP_LABEL
    if isinstance(action, Select):
        return action.client
    if isinstance(action, Created):
        return f"＋ {action.name} (new client)"
    return LATER_LABEL


def bulk_counts(rows: list[BulkRow]) -> tuple[int, int, int]:
    """(to import, to skip, left for later). An unticked row and a row with no client are left for later."""
    importing = skipping = later = 0
    for row in rows:
        if not row.ticked or row.action is None or isinstance(row.action, DecideLater):
            later += 1
        elif isinstance(row.action, Skip):
            skipping += 1
        else:
            importing += 1
    return importing, skipping, later


class ListState:
    """The rows of the list window, with no window. The Tk shell and the tests both drive this."""

    def __init__(self, rows: list[BulkRow]):
        self.rows = list(rows)

    def row(self, key: str) -> BulkRow | None:
        return next((row for row in self.rows if row.key == key), None)

    def tick_all(self, on: bool) -> None:
        for row in self.rows:
            row.ticked = bool(on)

    def ticked(self) -> list[BulkRow]:
        return [row for row in self.rows if row.ticked]

    def apply(self, session_id: str, action) -> list[BulkRow]:
        """The client picker answered for one row, or for every ticked row. Returns the rows that changed.
        Closing the picker changes nothing: the row keeps what it had."""
        if not isinstance(action, (Select, Created, Skip)) or not str(session_id).startswith(BULK_PREFIX):
            return []
        title = (getattr(action, "title", None) or "").strip()
        if session_id == BULK_ALL:
            targets = self.ticked()
            for row in targets:
                row.action = action
                # a personal call carries the person's name in the title; the rows keep their own titles after it
                if isinstance(action, Select) and action.client == PERSONAL and title:
                    if not row.title.startswith(f"{title} - ") and row.title != title:
                        row.title = f"{title} - {row.title}" if row.title else title
            return targets
        row = self.row(session_id[len(BULK_PREFIX):])
        if row is None:
            return []
        row.action = action
        if title and not isinstance(action, Skip):
            row.title = title
        return [row]

    def can_import(self) -> bool:
        importing, skipping, _later = bulk_counts(self.rows)
        return importing + skipping > 0

    def footer(self) -> str:
        importing, skipping, later = bulk_counts(self.rows)
        parts = [f"Import {importing}"]
        if skipping:
            parts.append(f"skip {skipping}")
        if later:
            parts.append(f"{later} left for later")
        return " · ".join(parts)


def import_summary(imported: int, skipped: int, later: int, failed: list[tuple[str, str]] | None = None,
                   already: int = 0) -> str:
    """`5 imported, 1 skipped, 1 left for later`, then the first failure with its reason."""
    parts = [f"{imported} imported"]
    if skipped:
        parts.append(f"{skipped} skipped")
    if later:
        parts.append(f"{later} left for later")
    if already:
        parts.append(f"{already} already in the vault")
    text = ", ".join(parts)
    if failed:
        name, why = failed[0]
        more = f", and {len(failed) - 1} more" if len(failed) > 1 else ""
        text += f". {len(failed)} failed: {name} ({why}){more}"
    return text


def _replace_file(tmp: str, dest: Path) -> None:
    """`os.replace`, tried again briefly: Windows refuses it while another process has the file open."""
    for attempt in range(5):
        try:
            os.replace(tmp, dest)
            return
        except PermissionError:
            if attempt == 4:
                raise
            time.sleep(0.05)


def publish_inbox(src: Path, inbox: Path, filename: str) -> Path:
    """Copy into the inbox as `name.ext.part`, then rename. The watcher ignores `.part`."""
    inbox.mkdir(parents=True, exist_ok=True)
    base = Path(filename)
    dest = inbox / filename
    n = 2
    while dest.exists():
        dest = inbox / f"{base.stem} ({n}){base.suffix}"
        n += 1
    part = dest.with_name(dest.name + ".part")
    if part.exists():
        part.unlink()
    shutil.copy2(src, part)
    os.replace(part, dest)
    return dest


# ------------------------------------------------------------------ ledger
class ImportLedger:
    """`state/phone_imports.json`, keyed by SHA-256. Not stored in the vault."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.data: dict = {"seeded": False, "files": {}}
        self._stamp: tuple[int, int] | None = None
        self.load()

    def _disk_stamp(self) -> tuple[int, int] | None:
        try:
            stat = self.path.stat()
        except OSError:
            return None
        return stat.st_mtime_ns, stat.st_size

    def load(self) -> None:
        if not self.path.is_file():
            return
        self._stamp = self._disk_stamp()
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            log.warning("Could not read %s; starting a new phone ledger", self.path)
            return
        if isinstance(raw, dict) and isinstance(raw.get("files"), dict):
            self.data = {"seeded": bool(raw.get("seeded")), "files": raw["files"]}

    def refresh(self) -> bool:
        """Read the file again if another process saved it (the companion and the `phone` commands share it).
        Every change here is saved at once, so nothing unsaved is lost by reading."""
        stamp = self._disk_stamp()
        if stamp is None or stamp == self._stamp:
            return False
        self.load()
        return True

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        text = json.dumps(self.data, indent=2, ensure_ascii=False) + "\n"
        fd, tmp = tempfile.mkstemp(dir=str(self.path.parent), prefix=".phone-", suffix=".json")
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(text)
            _replace_file(tmp, self.path)
        except BaseException:
            if os.path.exists(tmp):
                os.remove(tmp)
            raise
        self._stamp = self._disk_stamp()

    @property
    def files(self) -> dict:
        return self.data["files"]

    @property
    def seeded(self) -> bool:
        return bool(self.data.get("seeded"))

    def by_hash(self, digest: str) -> dict | None:
        entry = self.files.get(digest)
        return entry if isinstance(entry, dict) else None

    def matches_fast(self, rec: PhoneRecording) -> dict | None:
        """Same phone path, size, and mtime: no need to copy the file again."""
        for entry in self.files.values():
            if not isinstance(entry, dict):
                continue
            if (entry.get("phone_path") == rec.phone_path and entry.get("size") == rec.size
                    and same_moment(entry.get("mtime"), rec.mtime)):
                return entry
        return None

    def remember(self, digest: str, *, phone_path: str, size: int, mtime: str, outcome: str,
                 vault_name: str, imported: str | None = None) -> dict:
        self.refresh()
        current = self.by_hash(digest) or {}
        # A skipped file stays skipped. An ingested file is not pushed back to queued.
        if current.get("outcome") == "skipped":
            outcome = "skipped"
        elif current.get("outcome") == "ingested" and outcome == "queued":
            outcome = "ingested"
        stamp = imported or current.get("imported") or aware(dt.datetime.now()).replace(microsecond=0).isoformat(timespec="seconds")
        entry = {
            "phone_path": phone_path or current.get("phone_path") or "",
            "size": size if size else current.get("size") or 0,
            "mtime": mtime or current.get("mtime") or "",
            "imported": stamp,
            "vault_name": vault_name or current.get("vault_name") or "",
            "outcome": outcome,
        }
        self.files[digest] = entry
        self.save()
        return entry


class SeenCache:
    """SHA-256 of phone files that were read once, keyed by path, size, and mtime.

    A recording left for later is in no ledger, so without this it would be copied off the phone on every
    connect only to find out that it is still new. `state/phone_seen.json`; deleting it only costs one more copy.
    """

    def __init__(self, path: Path | None = None):
        self.path = Path(path) if path else None
        self.data: dict[str, dict] = {}
        self._stamp: tuple[int, int] | None = None
        self._load()

    @staticmethod
    def key(rec: PhoneRecording) -> str:
        return f"{rec.phone_path}|{rec.size}|{mtime_key(rec.mtime)}"

    def _disk_stamp(self) -> tuple[int, int] | None:
        if self.path is None:
            return None
        try:
            stat = self.path.stat()
        except OSError:
            return None
        return stat.st_mtime_ns, stat.st_size

    def _load(self) -> None:
        stamp = self._disk_stamp()
        if stamp is None or stamp == self._stamp:
            return
        self._stamp = stamp
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if isinstance(raw, dict):
            for key, entry in raw.items():
                if isinstance(entry, dict) and entry.get("sha256"):
                    self.data.setdefault(key, entry)

    def get(self, rec: PhoneRecording) -> tuple[str, str] | None:
        self._load()
        entry = self.data.get(self.key(rec))
        if not entry:
            return None
        return str(entry["sha256"]), str(entry.get("length") or "")

    def put(self, rec: PhoneRecording, digest: str, length: str = "") -> None:
        self._load()
        key = self.key(rec)
        self.data.pop(key, None)
        self.data[key] = {"sha256": digest, "length": length or ""}
        while len(self.data) > SEEN_LIMIT:
            self.data.pop(next(iter(self.data)))
        if self.path is None:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=str(self.path.parent), prefix=".seen-", suffix=".json")
            try:
                with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                    handle.write(json.dumps(self.data, indent=2, ensure_ascii=False) + "\n")
                _replace_file(tmp, self.path)
            except BaseException:
                if os.path.exists(tmp):
                    os.remove(tmp)
                raise
            self._stamp = self._disk_stamp()
        except OSError:
            log.warning("Could not save %s; the hash stays in memory", self.path)


def seed_ledger(ledger: ImportLedger, audio_dir: Path, clients_dir: Path | None = None) -> int:
    """Hash audio already in the vault so a file dropped in by hand counts as ingested."""
    if ledger.seeded:
        return 0
    added = 0
    if audio_dir.is_dir():
        for path in sorted(audio_dir.iterdir()):
            if not path.is_file() or path.name.startswith((".", "~$")):
                continue
            digest = sha256_file(path)
            if ledger.by_hash(digest):
                continue
            modified = from_timestamp(path.stat().st_mtime)
            ledger.files[digest] = {
                "phone_path": "",
                "size": path.stat().st_size,
                "mtime": mtime_key(modified),
                "imported": aware(dt.datetime.now()).replace(microsecond=0).isoformat(timespec="seconds"),
                "vault_name": path.name,
                "outcome": "ingested",
            }
            added += 1
    if clients_dir is not None and clients_dir.is_dir():
        for note in clients_dir.glob("*/Calls/*.md"):
            added += _remember_note(ledger, note)
    ledger.data["seeded"] = True
    ledger.save()
    return added


def _remember_note(ledger: ImportLedger, note: Path) -> int:
    try:
        front = get_frontmatter(note.read_text(encoding="utf-8"))
    except OSError:
        return 0
    digest = str(front.get("audio_sha256") or "")
    if not digest or ledger.by_hash(digest):
        return 0
    source = str(front.get("audio_source") or note.name)
    ledger.files[digest] = {
        "phone_path": "",
        "size": 0,
        "mtime": "",
        "imported": aware(dt.datetime.now()).replace(microsecond=0).isoformat(timespec="seconds"),
        "vault_name": Path(source).name,
        "outcome": "ingested",
    }
    return 1


def folder_has_hash(folder: Path, digest: str, cache: dict) -> str | None:
    if not folder.is_dir():
        return None
    for path in folder.iterdir():
        if not path.is_file() or path.name.startswith((".", "~$")) or path.name.endswith(".part"):
            continue
        try:
            stat = path.stat()
        except OSError:
            continue
        key = str(path)
        cached = cache.get(key)
        if cached and cached[0] == stat.st_size and cached[1] == stat.st_mtime_ns:
            found = cached[2]
        else:
            found = sha256_file(path)
            cache[key] = (stat.st_size, stat.st_mtime_ns, found)
        if found == digest:
            return path.name
    return None


def ingest_has_hash(path: Path, digest: str) -> bool:
    if not path.is_file():
        return False
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(data, dict) and digest in data


def note_has_hash(clients_dir: Path, digest: str) -> str | None:
    if not clients_dir.is_dir():
        return None
    for note in clients_dir.glob("*/Calls/*.md"):
        try:
            front = get_frontmatter(note.read_text(encoding="utf-8"))
        except OSError:
            continue
        if str(front.get("audio_sha256") or "") == digest:
            return note.name
    return None


# ------------------------------------------------------------------ one connect
class ConnectTracker:
    """Act once each time the phone goes from unplugged to readable. Unplug clears it."""

    def __init__(self, settle_seconds: float = 30.0):
        self.settle_seconds = settle_seconds
        self.usb = False
        self.latched = False
        self.charging_told = False
        self.sizes: dict[str, int] = {}
        self.retry_after: dt.datetime | None = None
        self.failures = 0
        self.waiting_since: dt.datetime | None = None

    def latch(self) -> None:
        self.latched = True

    def note_failure(self, now: dt.datetime) -> None:
        self.failures += 1
        self.retry_after = aware(now) + dt.timedelta(seconds=RETRY_SECONDS)

    def _clear(self) -> None:
        self.usb = False
        self.latched = False
        self.charging_told = False
        self.sizes.clear()
        self.retry_after = None
        self.failures = 0
        self.waiting_since = None

    def _gate(self, usb: bool, readable: bool, now: dt.datetime) -> tuple[Decision | None, bool]:
        """What `decide` and `survey` share: unplugged, charging only, already handled, or waiting to retry."""
        if not usb:
            disconnected = self.usb
            self._clear()
            return Decision("idle", disconnected=disconnected), False
        connected = not self.usb
        self.usb = True
        if not readable:
            if self.charging_told:
                return Decision("idle", connected=connected), connected
            self.charging_told = True
            return Decision("charging", toast=CHARGING_TOAST, connected=connected), connected
        if self.latched:
            return Decision("idle", connected=connected), connected
        if self.retry_after is not None and now < self.retry_after:
            return Decision("idle", connected=connected), connected
        self.retry_after = None
        return None, connected

    def settled(self, recordings: list[PhoneRecording], now: dt.datetime
                ) -> tuple[list[PhoneRecording], list[PhoneRecording]]:
        """(finished, still being written). Remembers each size for the next look."""
        done: list[PhoneRecording] = []
        writing: list[PhoneRecording] = []
        for rec in recordings:
            previous = self.sizes.get(rec.phone_path)
            self.sizes[rec.phone_path] = rec.size
            if recording_in_progress(rec.mtime, now, previous, rec.size, self.settle_seconds):
                writing.append(rec)
            else:
                done.append(rec)
        return done, writing

    def survey(self, *, usb: bool, readable: bool, recordings: list[PhoneRecording], now: dt.datetime,
               ledger: ImportLedger) -> Decision:
        """`decide` for the whole folder. `scan` carries every recording that is not being written.

        A recording that is still being written holds the others back, so one made just before plugging in
        arrives in the same list. After `WAIT_FOR_WRITING_SECONDS` the others stop waiting for it, if any of
        them could be new; it is offered on the next connect."""
        now = aware(now)
        early, connected = self._gate(usb, readable, now)
        if early is not None:
            return early
        if not recordings:
            self.latched = True
            return Decision("empty", connected=connected)
        done, writing = self.settled(recordings, now)
        if writing:
            if self.waiting_since is None:
                self.waiting_since = now
            waited = (now - self.waiting_since).total_seconds()
            limit = max(WAIT_FOR_WRITING_SECONDS, 4 * self.settle_seconds)
            if waited < limit or not any(ledger.matches_fast(rec) is None for rec in done):
                return Decision("waiting", writing[0], connected=connected)
        else:
            self.waiting_since = None
        return Decision("scan", connected=connected, recordings=tuple(done), writing=tuple(writing))

    def decide(self, *, usb: bool, readable: bool, newest: PhoneRecording | None, now: dt.datetime,
               ledger: ImportLedger) -> Decision:
        """The same for one recording (the newest). Kept for callers that only look at one file."""
        now = aware(now)
        early, connected = self._gate(usb, readable, now)
        if early is not None:
            return early
        if newest is None:
            self.latched = True
            return Decision("empty", connected=connected)
        previous = self.sizes.get(newest.phone_path)
        self.sizes[newest.phone_path] = newest.size
        if recording_in_progress(newest.mtime, now, previous, newest.size, self.settle_seconds):
            return Decision("waiting", newest, connected=connected)
        fast = ledger.matches_fast(newest)
        if fast is not None:
            self.latched = True
            toast = "" if fast.get("outcome") == "skipped" else ALREADY_TOAST
            return Decision("known", newest, toast=toast, connected=connected)
        return Decision("copy", newest, connected=connected)


# ------------------------------------------------------------------ driver
class _NoListWindow:
    """Stands in until the companion supplies the popup and the list window."""

    def prompt(self, _count, _respond) -> None:
        raise PickerNotReady()

    def open_list(self, _rows, _respond) -> None:
        raise PickerNotReady()

    def close_prompt(self) -> None:
        pass

    def focus_list(self) -> None:
        pass

    def progress(self, _text: str) -> None:
        pass

    def finish(self, _summary: str, _details: list[str]) -> None:
        pass


class PhoneMonitor:
    """One scan per poll. MTP work stays here; the companion only supplies the picker and the list window."""

    def __init__(self, storage, ledger: ImportLedger, inbox: Path, review: Path, audio: Path,
                 clients: Path, ingest_log: Path, temp_dir: Path, *, settle_seconds: float = 30.0,
                 toast=None, ask=None, create_client=None, picker_status=None, bulk_ui=None,
                 seen: SeenCache | None = None, request_file: Path | None = None, on_new=None,
                 extensions=PHONE_EXTENSIONS, calls: bool = False):
        self.storage = storage
        self.ledger = ledger
        self.inbox = Path(inbox)
        self.review = Path(review)
        self.audio = Path(audio)
        self.clients = Path(clients)
        self.ingest_log = Path(ingest_log)
        self.temp_dir = Path(temp_dir)
        self.toast = toast or (lambda _text: None)
        self.ask = ask or (lambda _rec, _heading, _done: None)
        self.create_client = create_client
        self.picker_status = picker_status or (lambda: (False, None))
        self.ui = bulk_ui or _NoListWindow()
        self.seen = seen or SeenCache()
        self.request_file = Path(request_file) if request_file else None
        # Set by the desktop app, which has no window here: after a connect the monitor keeps what it found as
        # the listing and calls `on_new(new candidates)`; the Import screen shows the list and sends the choices.
        self.on_new = on_new
        self.extensions = extensions
        self.calls = calls
        self.listed: dict[str, Candidate] = {}          # the current listing, by phone path
        self.link = {"usb": False, "access": "none"}    # what the last look at the phone found
        self.tracker = ConnectTracker(settle_seconds)
        self.lock = threading.RLock()
        self.hash_cache: dict = {}
        self.holding: tuple[PhoneRecording, str, Path, str] | None = None
        self.batch: Batch | None = None
        self.waiting_for_user = False
        self._seeded = False
        self._requested = False
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None
        self.poll_seconds = 5.0

    def start(self, poll_seconds: float = 5.0) -> None:
        self.poll_seconds = poll_seconds
        self._clear_stale_temp()
        self._thread = threading.Thread(target=self._loop, name="phone-import", daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._stop.set()
        self._wake.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=2)

    def request_import(self) -> None:
        """Open the list window on the next poll, whatever was decided for this connect."""
        self._requested = True
        self._wake.set()

    def _candidates(self, files) -> list[PhoneRecording]:
        return candidate_recordings(list(files), self.extensions, self.calls)

    def _note_link(self, usb: bool, readable: bool | None = None) -> None:
        """Remember what this look found: seen over USB, and how far the storage can be read (`none`: charging
        only, `locked`, `no_folder`, `ready`). A storage that does not say why (`last_access`) is `none`."""
        if not usb:
            self.link = {"usb": False, "access": "none"}
            return
        access = self.link["access"] if self.link["usb"] else "none"
        if readable:
            access = "ready"
        elif readable is not None:
            access = str(getattr(self.storage, "last_access", None) or "none")
            if access == "ready":
                access = "none"
        self.link = {"usb": True, "access": access}

    def active(self) -> bool:
        """True while a request, a picker question, or a list is still open."""
        return self._requested or self.holding is not None or self.batch is not None

    def _loop(self) -> None:
        try:
            import comtypes
            comtypes.CoInitialize()
        except Exception:  # noqa: BLE001  listing still works if COM was already started
            log.debug("COM init for the phone scan", exc_info=True)
        while not self._stop.is_set():
            try:
                self._take_request_file()
                self.tick_once()
            except Exception:  # noqa: BLE001  one bad scan must not stop the companion
                log.exception("Phone scan failed")
            self._wake.wait(self.poll_seconds)
            self._wake.clear()

    def _take_request_file(self) -> None:
        """`vault-ingest phone import` leaves this file when the companion is the one that should open the list."""
        path = self.request_file
        if path is None or not path.is_file():
            return
        try:
            path.unlink()
        except OSError:
            log.debug("Could not remove %s", path, exc_info=True)
            return
        log.info("Phone list requested from the command line")
        self._requested = True

    def _clear_stale_temp(self) -> None:
        """Local copies left behind when the companion was stopped with a list open."""
        if not self.temp_dir.is_dir():
            return
        cutoff = dt.datetime.now().timestamp() - STALE_TEMP_SECONDS
        for path in self.temp_dir.iterdir():
            try:
                if path.is_file() and path.suffix.lower() in PHONE_EXTENSIONS and path.stat().st_mtime < cutoff:
                    path.unlink()
            except OSError:
                log.debug("Could not remove %s", path, exc_info=True)

    def _prepare(self) -> None:
        with self.lock:
            self.ledger.refresh()
            self._promote()
            if not self._seeded:
                count = seed_ledger(self.ledger, self.audio, self.clients)
                self._seeded = True
                log.info("Phone ledger seeded (%d new hash(es) from the vault).", count)

    def tick_once(self, now: dt.datetime | None = None) -> None:
        now = aware(now or dt.datetime.now())
        self._prepare()
        with self.lock:
            requested, self._requested = self._requested, False
            open_work = self.holding is not None or self.batch is not None
            busy = self.tracker.latched or open_work
        if requested:
            if open_work:
                self._bring_forward()
            else:
                self._scan_on_demand(now)
                return
        if busy:
            self._while_busy(now)
            return
        try:
            usb = bool(self.storage.usb_present())
        except Exception as exc:  # noqa: BLE001
            log.exception("Could not check whether the phone is plugged in")
            self.toast(f"Phone: {exc}")
            self.tracker.note_failure(now)
            return
        readable = False
        recordings: list[PhoneRecording] = []
        if usb:
            try:
                readable = bool(self.storage.storage_readable())
                if readable:
                    recordings = self._candidates(self.storage.list_recordings())
            except Exception as exc:  # noqa: BLE001
                log.exception("Could not read the phone")
                self.toast(f"Phone: {exc}")
                self.tracker.note_failure(now)
                return
        self._note_link(usb, readable)
        with self.lock:
            decision = self.tracker.survey(usb=usb, readable=readable, recordings=recordings, now=now,
                                           ledger=self.ledger)
            if decision.disconnected:
                self._drop_listing()
        self._report(decision)
        if decision.kind == "scan":
            self._consider(decision, now)

    def _while_busy(self, now: dt.datetime) -> None:
        try:
            usb = bool(self.storage.usb_present())
        except Exception:  # noqa: BLE001
            log.debug("Could not recheck the phone", exc_info=True)
            return
        self._note_link(usb)
        with self.lock:
            if not usb:
                self._drop_listing()
                if self.holding is not None:
                    log.info("Phone unplugged before a client was chosen")
                    self._drop_holding()
                if self.batch is not None and self.batch.stage in ("pending", "prompt"):
                    log.info("Phone unplugged before the recordings were chosen")
                    self.ui.close_prompt()
                    self._drop_batch()
                decision = self.tracker.decide(usb=False, readable=False, newest=None, now=now, ledger=self.ledger)
                if decision.disconnected:
                    log.info("Phone disconnected")
            elif self.holding is not None:
                self._maybe_ask()
            elif self.batch is not None and self.batch.stage in ("pending", "prompt"):
                self._maybe_prompt()
            importing = self.batch is not None and self.batch.stage == "import"
        if importing:
            self._run_import()

    def _report(self, decision: Decision) -> None:
        if decision.disconnected:
            log.info("Phone disconnected")
        if decision.connected:
            log.info("Phone connected")
        if decision.kind == "charging":
            log.info("Phone is connected but storage is not readable")
            if decision.toast:
                self.toast(decision.toast)
        elif decision.kind == "empty":
            log.info("No voice recordings on the phone")
        elif decision.kind == "waiting" and decision.recording is not None:
            log.info("Recording in progress, will recheck: %s", decision.recording.name)
        elif decision.kind == "scan":
            log.info("Checking %d recording(s) on the phone", len(decision.recordings))
            for rec in decision.writing:
                log.info("Still being written, left for the next connect: %s", rec.name)

    # ------------------------------------------------------------------ which recordings are new
    def _copy_temp(self, rec: PhoneRecording) -> tuple[Path, str, str]:
        """Copy one recording into the tool's temp folder. Returns (file, sha256, length)."""
        self.temp_dir.mkdir(parents=True, exist_ok=True)
        dest = self.temp_dir / f"{uuid.uuid4().hex}{Path(rec.name).suffix.lower()}"
        try:
            self.storage.copy_recording(rec, dest)
            digest = sha256_file(dest)
            length = file_duration(dest) or rec.duration
        except Exception:
            dest.unlink(missing_ok=True)
            raise
        return dest, digest, length

    def _still_plugged(self) -> bool:
        try:
            return bool(self.storage.usb_present())
        except Exception:  # noqa: BLE001
            return False

    def _scan(self, recordings, *, keep_new: bool = True, progress=None) -> tuple[list[Candidate], bool]:
        """Status of every recording, newest first: ledger fast path first, SHA-256 otherwise.

        A file the ledger does not know by path, size, and mtime is copied once to hash it. The copy of a new
        recording is kept (up to `KEEP_COPIES_BYTES`) so Import does not read the phone a second time.
        `progress(done, total, name)` is told before each file that has to be read.
        Returns the candidates and whether the phone went away in the middle."""
        ordered = self._candidates(recordings)
        found: dict[str, Candidate] = {}
        unknown: list[PhoneRecording] = []
        with self.lock:
            for rec in ordered:
                fast = self.ledger.matches_fast(rec)
                if fast is None:
                    unknown.append(rec)
                    continue
                found[rec.phone_path] = Candidate(rec, str(fast.get("outcome") or "ingested"),
                                                  vault_name=str(fast.get("vault_name") or ""), length=rec.duration)
        to_read = [rec for rec in unknown if self.seen.get(rec) is None]
        if len(to_read) >= 2:
            self.toast(f"Checking {len(to_read)} recordings on your phone…")
        aborted = False
        kept = 0
        for rec in unknown:
            if progress is not None and rec in to_read:
                progress(to_read.index(rec), len(to_read), rec.name)
            keep = keep_new and kept + rec.size <= KEEP_COPIES_BYTES
            cand = self._identify(rec, keep)
            found[rec.phone_path] = cand
            if cand.temp is not None:
                kept += rec.size
            if cand.status == "unreadable" and not self._still_plugged():
                aborted = True
                break
        return [found[rec.phone_path] for rec in ordered if rec.phone_path in found], aborted

    def _identify(self, rec: PhoneRecording, keep_copy: bool) -> Candidate:
        temp: Path | None = None
        seen = self.seen.get(rec)
        if seen is not None:
            digest, length = seen
        else:
            local = getattr(self.storage, "local_path", None)
            try:
                if local is not None:               # a file on this computer is hashed where it is, never copied
                    source = Path(local(rec))
                    digest, length = sha256_file(source), file_duration(source) or rec.duration
                else:
                    temp, digest, length = self._copy_temp(rec)
            except Exception as exc:  # noqa: BLE001  one unreadable file must not hide the others
                log.warning("Could not read %s: %s", rec.phone_path, exc)
                return Candidate(rec, "unreadable", error=str(exc) or exc.__class__.__name__)
            self.seen.put(rec, digest, length)
        with self.lock:
            known = self._classify(digest)
            if known is not None:
                self.ledger.remember(digest, phone_path=rec.phone_path, size=rec.size, mtime=mtime_key(rec.mtime),
                                     outcome=known[0], vault_name=known[1])
        if known is not None:
            if temp is not None:
                temp.unlink(missing_ok=True)
            log.info("Already in the vault (%s): %s", known[0], rec.name)
            return Candidate(rec, known[0], digest, known[1], length=length)
        if temp is not None and not keep_copy:
            temp.unlink(missing_ok=True)
            temp = None
        log.info("New recording %s (%d bytes, %s)", rec.name, rec.size, mtime_key(rec.mtime))
        return Candidate(rec, "new", digest, temp=temp, length=length)

    def _discard(self, candidates: list[Candidate]) -> None:
        for cand in candidates:
            if cand.temp is not None:
                cand.temp.unlink(missing_ok=True)
                cand.temp = None

    def _consider(self, decision: Decision, now: dt.datetime) -> None:
        candidates, aborted = self._scan(decision.recordings)
        if aborted:
            log.info("Phone went away while its recordings were being checked")
            self._discard(candidates)
            return
        new = [cand for cand in candidates if cand.status == "new"]
        failed = [cand for cand in candidates if cand.status == "unreadable"]
        if self.on_new is not None:
            with self.lock:
                self._keep_listing(candidates + [Candidate(rec, "in progress", length=rec.duration)
                                                 for rec in decision.writing])
        if not new:
            if failed:
                if self.tracker.failures + 1 >= MAX_SCAN_RETRIES:
                    log.info("Still could not read %s; leaving it until the next connect", failed[0].rec.name)
                    self.tracker.latch()
                else:
                    self.tracker.note_failure(now)
                self.toast(f"Phone: {failed[0].error}")
                return
            if decision.writing:
                return                      # the one still being written is looked at again on the next poll
            self.tracker.latch()
            newest = candidates[0] if candidates else None
            if newest is not None:
                log.info("Latest recording already handled: %s", newest.rec.name)
                if newest.status != "skipped":
                    self.toast(ALREADY_TOAST)
            return
        if failed:
            self.toast(f"Phone: could not read {failed[0].rec.name} ({failed[0].error})")
        if self.on_new is not None:
            self.tracker.latch()
            log.info("%d new recording(s) on the phone", len(new))
            self.on_new(new)
            return
        if len(new) == 1:
            self._hold_single(new[0], now)
            return
        with self.lock:
            self.batch = Batch(new)
            log.info("%d new recordings on the phone", len(new))
            self._maybe_prompt()

    def _hold_single(self, cand: Candidate, now: dt.datetime) -> None:
        """One new recording: the client picker for that file, as before."""
        rec = cand.rec
        if cand.temp is None or not cand.temp.is_file():
            try:
                cand.temp, digest, length = self._copy_temp(rec)
            except Exception as exc:  # noqa: BLE001
                log.exception("Could not copy %s", rec.phone_path)
                self.toast(f"Phone: {exc}")
                self.tracker.note_failure(now)
                return
            cand.length = length or cand.length
            if digest != cand.digest:               # same size and time, other bytes: trust what was just read
                cand.digest = digest
                self.seen.put(rec, digest, cand.length)
                with self.lock:
                    known = self._classify(digest)
                    if known is not None:
                        self.ledger.remember(digest, phone_path=rec.phone_path, size=rec.size,
                                             mtime=mtime_key(rec.mtime), outcome=known[0], vault_name=known[1])
                        self.tracker.latch()
                if known is not None:
                    self._discard([cand])
                    if known[0] != "skipped":
                        self.toast(ALREADY_TOAST)
                    return
        with self.lock:
            self.holding = (rec, cand.digest, cand.temp, cand.length)
            self._maybe_ask()

    def _classify(self, digest: str) -> tuple[str, str] | None:
        entry = self.ledger.by_hash(digest)
        if entry is not None:
            return str(entry.get("outcome") or "ingested"), str(entry.get("vault_name") or "")
        for folder, outcome in ((self.audio, "ingested"), (self.inbox, "queued"), (self.review, "queued")):
            name = folder_has_hash(folder, digest, self.hash_cache)
            if name:
                return outcome, name
        if ingest_has_hash(self.ingest_log, digest):
            return "ingested", ""
        note = note_has_hash(self.clients, digest)
        if note:
            return "ingested", note
        return None

    def _promote(self) -> None:
        changed = False
        for digest, entry in list(self.ledger.files.items()):
            if not isinstance(entry, dict) or entry.get("outcome") != "queued":
                continue
            size = int(entry.get("size") or 0)
            if self._queued_finished(digest, size):
                entry["outcome"] = "ingested"
                changed = True
                log.info("Phone import finished: %s", entry.get("vault_name") or digest[:12])
        if changed:
            self.ledger.save()

    def _queued_finished(self, digest: str, size: int) -> bool:
        if ingest_has_hash(self.ingest_log, digest) or note_has_hash(self.clients, digest):
            return True
        if size and self.audio.is_dir():
            same_size = False
            for path in self.audio.iterdir():
                try:
                    if path.is_file() and path.stat().st_size == size:
                        same_size = True
                        break
                except OSError:
                    continue
            if not same_size:
                return False
        return folder_has_hash(self.audio, digest, self.hash_cache) is not None

    # ------------------------------------------------------------------ one new recording: the client picker
    def _maybe_ask(self) -> None:
        if self.holding is None:
            return
        shown, app = self.picker_status()
        if self.waiting_for_user and shown and app in (None, "Phone"):
            return
        self.waiting_for_user = False
        if shown and app not in (None, "Phone"):
            log.info("Meeting picker is open; the phone recording will wait")
            return
        rec, _digest, _dest, length = self.holding
        self.waiting_for_user = True
        try:
            self.ask(rec, picker_heading(rec, length), self.on_action)
        except PickerNotReady:
            self.waiting_for_user = False
            log.info("Client picker is not ready; will ask again")

    def on_action(self, action) -> None:
        with self.lock:
            if self.holding is None:
                return
            rec, digest, _dest, _length = self.holding
            if isinstance(action, DecideLater) or action is None:
                self._drop_holding()
                self.tracker.latch()
                log.info("Picker closed without a choice for %s; will ask on the next connect", rec.name)
                return
            if isinstance(action, Skip):
                self.ledger.remember(digest, phone_path=rec.phone_path, size=rec.size, mtime=mtime_key(rec.mtime),
                                     outcome="skipped", vault_name="")
                self._drop_holding()
                self.tracker.latch()
                self.toast(f"Skipped: {rec.name}")
                log.info("Skipped %s", rec.phone_path)
                return
            client, title = self._chosen(action, Select, Created)
            if not client:
                self.waiting_for_user = False
                self.toast("Phone: no client was chosen")
                log.info("Picker returned no client for %s", rec.name)
                return
            try:
                final = publish_inbox(
                    self.holding[2], self.inbox,
                    inbox_filename(client, recording_day(rec.name, rec.mtime), title, Path(rec.name).stem,
                                   Path(rec.name).suffix))
            except Exception as exc:  # noqa: BLE001
                log.exception("Could not queue %s", rec.name)
                self.toast(f"Phone: {exc}")
                self.tracker.note_failure(dt.datetime.now().astimezone())
                self.waiting_for_user = False
                return
            self.ledger.remember(digest, phone_path=rec.phone_path, size=rec.size, mtime=mtime_key(rec.mtime),
                                 outcome="queued", vault_name=final.name)
            self._drop_holding()
            self.tracker.latch()
            self.toast(f"Copied to inbox: {final.name}")
            log.info("Queued %s as %s", rec.phone_path, final.name)

    def _chosen(self, action, select_type, created_type) -> tuple[str | None, str]:
        title = (getattr(action, "title", None) or "").strip()
        if isinstance(action, select_type):
            return action.client, title
        if isinstance(action, created_type):
            if self.create_client is None:
                return action.name, title
            return self.create_client(action), title
        return None, title

    def _drop_holding(self) -> None:
        if self.holding is not None:
            self.holding[2].unlink(missing_ok=True)
        self.holding = None
        self.waiting_for_user = False

    # ------------------------------------------------------------------ several new recordings: one list
    def _maybe_prompt(self) -> None:
        """Show "N new recordings on your phone", unless a meeting popup is open. The meeting picker wins."""
        batch = self.batch
        if batch is None or batch.stage not in ("pending", "prompt"):
            return
        shown, app = self.picker_status()
        meeting = shown and app not in (None, "Phone")
        if batch.stage == "prompt":
            if meeting:
                log.info("Meeting picker opened; the phone list will wait")
                self.ui.close_prompt()
                batch.stage = "pending"
                batch.told_waiting = True
            return
        if meeting:
            if not batch.told_waiting:
                log.info("Meeting picker is open; the phone list will wait")
                batch.told_waiting = True
            return
        batch.told_waiting = False
        if batch.on_demand:
            self._open_list()
            return
        batch.stage = "prompt"              # set first: the answer may arrive before `prompt` returns
        try:
            self.ui.prompt(len(batch.items), self.on_bulk_prompt)
            batch.told_not_ready = False
        except PickerNotReady:
            batch.stage = "pending"
            if not batch.told_not_ready:
                log.info("The phone list is not ready; will ask again")
                batch.told_not_ready = True

    def on_bulk_prompt(self, answer) -> None:
        """`choose` opens the list. Anything else is Later: nothing is written, the next connect asks again."""
        with self.lock:
            batch = self.batch
            if batch is None or batch.stage != "prompt":
                return
            if answer == "choose":
                self._open_list()
                return
            log.info("%d new recordings left for later; will ask on the next connect", len(batch.items))
            self._drop_batch()
            self.tracker.latch()

    def _rows(self, batch: Batch) -> list[BulkRow]:
        return [BulkRow(key=cand.rec.phone_path, name=cand.rec.name, when=aware(cand.rec.mtime),
                        length=format_length(cand.length or cand.rec.duration), title=Path(cand.rec.name).stem)
                for cand in batch.items]                                    # newest first, as scanned

    def _open_list(self) -> None:
        batch = self.batch
        if batch is None:
            return
        batch.stage = "list"
        try:
            self.ui.open_list(self._rows(batch), self.on_bulk_choice)
            batch.told_not_ready = False
        except PickerNotReady:
            batch.stage = "pending"
            batch.on_demand = True
            if not batch.told_not_ready:
                log.info("The phone list is not ready; will open it shortly")
                batch.told_not_ready = True

    def on_bulk_choice(self, rows) -> None:
        """Import was pressed (`rows`), or the list was closed (`None`: nothing is written)."""
        with self.lock:
            batch = self.batch
            if batch is None or batch.stage != "list":
                return
            if rows is None:
                log.info("Phone list closed without importing; will ask on the next connect")
                self._drop_batch()
                self.tracker.latch()
                return
            batch.choices = list(rows)
            batch.stage = "import"
        self._wake.set()

    def _bring_forward(self) -> None:
        with self.lock:
            batch = self.batch
            if batch is not None:
                if batch.stage in ("pending", "prompt"):
                    self.ui.close_prompt()
                    batch.on_demand = True
                    self._open_list()
                elif batch.stage == "list":
                    self.ui.focus_list()
            elif self.holding is not None:
                self.waiting_for_user = False
                self._maybe_ask()

    def _scan_on_demand(self, now: dt.datetime) -> None:
        """`vault-ingest phone import`: the list window now, without waiting for a new connect."""
        try:
            usb = bool(self.storage.usb_present())
            readable = usb and bool(self.storage.storage_readable())
            recordings = self._candidates(self.storage.list_recordings()) if readable else []
        except Exception as exc:  # noqa: BLE001
            log.exception("Could not read the phone")
            self.toast(f"Phone: {exc}")
            return
        if not usb:
            self.toast(NOT_CONNECTED_TOAST)
            return
        if not readable:
            self.toast(CHARGING_TOAST)
            return
        with self.lock:
            self.tracker.usb = True
            done, writing = self.tracker.settled(recordings, now)
        for rec in writing:
            log.info("Still being written, left out: %s", rec.name)
        candidates, aborted = self._scan(done)
        if aborted:
            self._discard(candidates)
            self.toast(NOT_CONNECTED_TOAST)
            return
        new = [cand for cand in candidates if cand.status == "new"]
        failed = [cand for cand in candidates if cand.status == "unreadable"]
        if failed:
            self.toast(f"Phone: could not read {failed[0].rec.name} ({failed[0].error})")
        with self.lock:
            if not new:
                self.tracker.latch()
                if not failed:
                    self.toast(NOTHING_NEW_TOAST)
                return
            self.batch = Batch(new, on_demand=True)
            log.info("%d new recording(s) on the phone (list asked for)", len(new))
            self._maybe_prompt()

    def _row_client(self, action, made: dict[str, str]) -> str | None:
        if isinstance(action, Select):
            return action.client
        if isinstance(action, Created):
            key = action.name.casefold()
            if key not in made:                     # one new client for all its rows, created on Import
                made[key] = (self.create_client(action) if self.create_client is not None else action.name) or ""
            return made[key] or None
        return None

    def _import_one(self, item: Candidate, row: BulkRow, made: dict[str, str]) -> str | None:
        """Copy one recording into the inbox. Returns the inbox name, or None when the vault already has it."""
        rec = item.rec
        client = self._row_client(row.action, made)
        if not client:
            raise RuntimeError("no client was chosen")
        if item.temp is None or not item.temp.is_file():
            if not self._still_plugged():
                raise RuntimeError("the phone was unplugged")
            item.temp, item.digest, length = self._copy_temp(rec)
            item.length = length or item.length
            self.seen.put(rec, item.digest, item.length)
        with self.lock:
            known = self._classify(item.digest)
            if known is not None:
                self.ledger.remember(item.digest, phone_path=rec.phone_path, size=rec.size,
                                     mtime=mtime_key(rec.mtime), outcome=known[0], vault_name=known[1])
                log.info("Already in the vault (%s): %s", known[0], rec.name)
                return None
        final = publish_inbox(item.temp, self.inbox,
                              inbox_filename(client, recording_day(rec.name, rec.mtime), row.title,
                                             Path(rec.name).stem, Path(rec.name).suffix))
        with self.lock:
            self.ledger.remember(item.digest, phone_path=rec.phone_path, size=rec.size, mtime=mtime_key(rec.mtime),
                                 outcome="queued", vault_name=final.name)
        log.info("Queued %s as %s", rec.phone_path, final.name)
        return final.name

    def _run_import(self) -> None:
        """Copy the chosen rows into the inbox one after another, oldest first, so the watcher transcribes
        them in the order the calls happened. One failure does not stop the rest."""
        with self.lock:
            batch = self.batch
            if batch is None or batch.stage != "import":
                return
            batch.stage = "importing"
            choices = {row.key: row for row in batch.choices or []}
        try:
            self._import_rows(batch, choices)
        except Exception:  # noqa: BLE001
            log.exception("Phone import stopped")
            self.ui.finish("The import stopped", ["See the companion log. Nothing on the phone was changed."])
            self.toast("Phone: the import stopped. See the companion log.")
        finally:
            with self.lock:
                self._drop_batch()
                self.tracker.latch()

    def _import_rows(self, batch: Batch, choices: dict[str, BulkRow]) -> None:
        result = self._import_items(batch.items, choices,
                                    report=lambda event: event["state"] == "copying" and self.ui.progress(
                                        f"Copying {event['index']} of {event['total']}… {event['name']}"))
        summary = result.summary()
        log.info("Phone import: %s", summary)
        for name, why in result.failed:
            log.warning("Phone import failed for %s: %s", name, why)
        headline = result.summary(with_failures=False)
        if result.failed:
            headline += f", {len(result.failed)} failed"
        self.ui.finish(headline, [f"{name}: {why}" for name, why in result.failed])
        self.toast(summary)

    def _import_items(self, items: list[Candidate], choices: dict[str, BulkRow], report=None,
                      should_stop=None) -> ImportResult:
        """The import loop, with no window. `report(event)` is told before and after each copy:
        `{key, name, index, total, state: copying | imported | already | failed, detail}`.
        `should_stop()` true leaves the recordings not yet copied for later."""
        result = ImportResult()
        todo: list[tuple[Candidate, BulkRow]] = []
        for item in sorted(items, key=lambda cand: (aware(cand.rec.mtime), cand.rec.name)):
            rec = item.rec
            row = choices.get(rec.phone_path)
            if row is None or not row.ticked or row.action is None or isinstance(row.action, DecideLater):
                result.later += 1
                result.rows[rec.phone_path] = ("later", "")
                log.info("Left for later: %s", rec.name)
            elif isinstance(row.action, Skip):
                with self.lock:
                    self.ledger.remember(item.digest, phone_path=rec.phone_path, size=rec.size,
                                         mtime=mtime_key(rec.mtime), outcome="skipped", vault_name="")
                item.status = "skipped"
                result.skipped += 1
                result.rows[rec.phone_path] = ("skipped", "")
                log.info("Skipped %s", rec.phone_path)
            else:
                todo.append((item, row))
        made: dict[str, str] = {}
        tell = report or (lambda _event: None)
        for number, (item, row) in enumerate(todo, 1):
            rec = item.rec
            event = {"key": rec.phone_path, "name": rec.name, "index": number, "total": len(todo)}
            if should_stop is not None and should_stop():
                result.stopped = True
                result.later += 1
                result.rows[rec.phone_path] = ("later", "")
                self._discard([item])
                continue
            tell({**event, "state": "copying", "detail": ""})
            try:
                name = self._import_one(item, row, made)
            except Exception as exc:  # noqa: BLE001  keep going with the rest
                log.exception("Could not import %s", rec.phone_path)
                why = str(exc) or exc.__class__.__name__
                result.failed.append((rec.name, why))
                result.rows[rec.phone_path] = ("failed", why)
                tell({**event, "state": "failed", "detail": why})
            else:
                with self.lock:
                    known = self.ledger.by_hash(item.digest) or {}
                item.status = str(known.get("outcome") or "queued")
                item.vault_name = str(known.get("vault_name") or name or "")
                if name is None:
                    result.already += 1
                    result.rows[rec.phone_path] = ("already", item.vault_name)
                    tell({**event, "state": "already", "detail": item.vault_name})
                else:
                    result.imported.append(name)
                    result.rows[rec.phone_path] = ("imported", name)
                    tell({**event, "state": "imported", "detail": name})
            finally:
                self._discard([item])
        return result

    def _drop_batch(self) -> None:
        if self.batch is not None:
            self._discard(self.batch.items)
        self.batch = None

    # ------------------------------------------------------------------ `vault-ingest phone list`
    def statuses(self, now: dt.datetime | None = None, recheck=None, *, keep_new: bool = False,
                 progress=None) -> list[Candidate]:
        """Every recording on the phone with its status, newest first. Nothing is queued.

        `recheck` returns a second listing a moment later; a size that changed means the file is being written.
        Without it, the sizes of the previous look are compared.
        Raises `SourceUnavailable` when the phone is not there or not in File transfer mode."""
        now = aware(now or dt.datetime.now())
        self._prepare()
        usb = bool(self.storage.usb_present())
        readable = usb and bool(self.storage.storage_readable())
        self._note_link(usb, readable)
        if not usb:
            raise SourceUnavailable("absent", NOT_CONNECTED_TOAST)
        if not readable:
            raise SourceUnavailable("unreadable", CHARGING_TOAST)
        recordings = self._candidates(self.storage.list_recordings())
        if recheck is not None:
            sizes = {rec.phone_path: rec.size for rec in recordings}
            recordings = self._candidates(recheck())
            writing = [rec for rec in recordings
                       if recording_in_progress(rec.mtime, now, sizes.get(rec.phone_path), rec.size,
                                                self.tracker.settle_seconds)]
        else:
            with self.lock:
                _done, writing = self.tracker.settled(recordings, now)
        busy = {rec.phone_path for rec in writing}
        candidates, aborted = self._scan([rec for rec in recordings if rec.phone_path not in busy],
                                         keep_new=keep_new, progress=progress)
        if aborted and keep_new:
            self._discard(candidates)
            raise SourceUnavailable("gone", NOT_CONNECTED_TOAST)
        candidates += [Candidate(rec, "in progress", length=rec.duration) for rec in writing]
        return sorted(candidates, key=lambda cand: (aware(cand.rec.mtime), cand.rec.name), reverse=True)

    # ------------------------------------------------------------------ the desktop app: list, then import
    def listing(self, now: dt.datetime | None = None, progress=None) -> list[Candidate]:
        """`statuses`, kept as the current listing so `import_listed` can import its rows. The local copy of a
        new recording is kept with it (up to `KEEP_COPIES_BYTES`) until the next listing or the unplug."""
        candidates = self.statuses(now, keep_new=True, progress=progress)
        with self.lock:
            self._keep_listing(candidates)
        return candidates

    def _keep_listing(self, candidates: list[Candidate]) -> None:
        old, self.listed = self.listed, {}
        for cand in candidates:
            previous = old.pop(cand.rec.phone_path, None)
            if previous is not None and previous.temp is not None and previous.temp != cand.temp:
                if cand.temp is None and cand.status == "new" and previous.digest == cand.digest \
                        and previous.temp.is_file():
                    cand.temp = previous.temp           # read once already: Import does not read the phone again
                else:
                    previous.temp.unlink(missing_ok=True)
            self.listed[cand.rec.phone_path] = cand
        self._discard(list(old.values()))

    def _drop_listing(self) -> None:
        self._discard(list(self.listed.values()))
        self.listed = {}

    def import_listed(self, choices: dict[str, BulkRow], report=None, should_stop=None) -> ImportResult:
        """Import rows of the current listing, oldest first. A new recording with no row in `choices` is left
        for later; rows that are not new (any more) are ignored."""
        with self.lock:
            self.ledger.refresh()
            items = [cand for cand in self.listed.values() if cand.status == "new"]
        result = self._import_items(items, choices, report, should_stop)
        log.info("Import: %s", result.summary())
        for name, why in result.failed:
            log.warning("Import failed for %s: %s", name, why)
        return result
