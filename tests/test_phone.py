"""Phone ledger, seeding, in-progress detection, inbox names, and importing several recordings. No MTP."""
import datetime as dt
import json
import logging
from pathlib import Path

import pytest

from vault_ingest.phone import (ALREADY_TOAST, BULK_ALL, BULK_PREFIX, CHARGING_TOAST, NOT_CONNECTED_TOAST,
                                NOTHING_NEW_TOAST, PHONE_SKIP_LABEL, BulkRow, ConnectTracker, ImportLedger,
                                ListState, PhoneMonitor, PhoneRecording, SeenCache, SourceUnavailable, bulk_counts,
                                candidate_recordings, choice_label, file_duration, import_summary, inbox_filename,
                                mtime_key, newest_recording, publish_inbox, recording_day, recording_in_progress,
                                seed_ledger)
from vault_ingest.picker import PERSONAL, Created, DecideLater, Select, Skip
from vault_ingest.vault import sha256_file

TZ = dt.timezone(dt.timedelta(hours=2))


@pytest.fixture(autouse=True)
def keep_log_handlers(monkeypatch):
    """The `phone` commands set up console logging; give the next test the handlers it had."""
    logger = logging.getLogger("vault_ingest")
    monkeypatch.setattr(logger, "handlers", list(logger.handlers))


def at(day: int, hour: int, minute: int = 0) -> dt.datetime:
    return dt.datetime(2026, 10, day, hour, minute, tzinfo=TZ)


def rec(name: str, when: dt.datetime, size: int = 10, folder: str = "Internal storage/Recordings/Voice Recorder") -> PhoneRecording:
    return PhoneRecording(name, f"{folder}/{name}", size, when, duration="00:01:00")


class FakePhone:
    def __init__(self):
        self.present = False
        self.readable = False
        self.files: list[PhoneRecording] = []
        self.payloads: dict[str, bytes] = {}
        self.copies = 0
        self.copied: list[str] = []
        self.fail: dict[str, str] = {}          # phone path -> why the copy fails
        self.unplug_on: str | None = None       # copying this phone path pulls the cable

    def usb_present(self) -> bool:
        return self.present

    def storage_readable(self) -> bool:
        return self.readable

    def list_recordings(self):
        return list(self.files)

    def copy_recording(self, recording: PhoneRecording, dest: Path) -> None:
        self.copies += 1
        self.copied.append(recording.name)
        if recording.phone_path == self.unplug_on:
            self.present = False
            raise RuntimeError("device not found")
        if recording.phone_path in self.fail:
            raise RuntimeError(self.fail[recording.phone_path])
        dest.write_bytes(self.payloads[recording.phone_path])


def monitor(tmp_path, phone: FakePhone, ask, client="Acme", **extra):
    toasts: list[str] = []
    root = tmp_path / "vault"
    (root / "_System" / "audio").mkdir(parents=True)
    (root / "00_Inbox" / "_needs-review").mkdir(parents=True)
    (root / "Clients").mkdir()
    extra.setdefault("create_client", lambda action: client)
    mon = PhoneMonitor(
        phone, ImportLedger(tmp_path / "state" / "phone_imports.json"),
        root / "00_Inbox", root / "00_Inbox" / "_needs-review", root / "_System" / "audio",
        root / "Clients", root / "_System" / "ingest-log.json", tmp_path / "state" / "phone-tmp",
        toast=toasts.append, ask=ask, **extra)
    return mon, toasts, root


# ------------------------------------------------------------------ naming
def test_recording_day_prefers_the_name_and_keeps_the_extension():
    made = at(20, 13, 15)
    assert recording_day("Voice 002.m4a", made) == dt.date(2026, 10, 20)
    assert recording_day("Voice 251020_131510.m4a", at(1, 9)) == dt.date(2025, 10, 20)
    assert recording_day("memo-2026-10-05.wav", at(1, 9)) == dt.date(2026, 10, 5)
    assert inbox_filename("Acme", dt.date(2026, 10, 20), "", "Voice 002", ".m4a") == \
        "Acme - 2026-10-20 - Voice 002.m4a"
    assert inbox_filename("Acme", dt.date(2026, 10, 20), "Kickoff", "Voice 002", ".AAC") == \
        "Acme - 2026-10-20 - Kickoff.aac"


def test_newest_skips_call_recordings_and_other_extensions():
    older = rec("Voice 001.m4a", at(5, 10))
    newer = rec("Voice 002.m4a", at(20, 13))
    call = rec("Call 003.m4a", at(21, 9), folder="Internal storage/Recordings/Call")
    photo = rec("snap.jpg", at(21, 12))
    assert newest_recording([older, call, photo, newer]) == newer
    assert newest_recording([call, photo]) is None


def test_in_progress_is_a_fresh_mtime_or_a_changing_size():
    now = at(20, 13, 15)
    assert recording_in_progress(now - dt.timedelta(seconds=10), now, None, 10, 30)
    assert recording_in_progress(now - dt.timedelta(minutes=5), now, 10, 12, 30)
    assert not recording_in_progress(now - dt.timedelta(minutes=5), now, 12, 12, 30)
    assert not recording_in_progress(now - dt.timedelta(minutes=5), now, None, 12, 30)


def test_publish_renames_the_part_file_and_does_not_overwrite(tmp_path):
    inbox = tmp_path / "inbox"
    src = tmp_path / "src.m4a"
    src.write_bytes(b"audio")
    dest = publish_inbox(src, inbox, "Acme - 2026-10-20 - Kickoff.m4a")
    assert dest.name == "Acme - 2026-10-20 - Kickoff.m4a"
    assert dest.read_bytes() == b"audio"
    assert not list(inbox.glob("*.part"))
    again = publish_inbox(src, inbox, dest.name)
    assert again.name == "Acme - 2026-10-20 - Kickoff (2).m4a"


# ------------------------------------------------------------------ ledger
def test_seed_hashes_audio_and_call_notes_once(tmp_path):
    audio = tmp_path / "audio"
    audio.mkdir()
    (audio / "Kickoff.m4a").write_bytes(b"same-audio")
    clients = tmp_path / "Clients" / "Acme" / "Calls"
    clients.mkdir(parents=True)
    (clients / "2026-10-05 Kickoff.md").write_text(
        "---\naudio_sha256: abcdef\naudio_source: _System/audio/Other.m4a\n---\n# Call\n", encoding="utf-8")
    ledger = ImportLedger(tmp_path / "phone_imports.json")
    assert seed_ledger(ledger, audio, tmp_path / "Clients") == 2
    assert seed_ledger(ledger, audio, tmp_path / "Clients") == 0
    seeded = ledger.by_hash(sha256_file(audio / "Kickoff.m4a"))
    assert seeded["outcome"] == "ingested" and seeded["vault_name"] == "Kickoff.m4a"
    assert seeded["phone_path"] == ""
    assert ledger.by_hash("abcdef")["vault_name"] == "Other.m4a"
    again = ImportLedger(ledger.path)
    assert again.seeded and again.by_hash("abcdef")["outcome"] == "ingested"


def test_fast_path_matches_path_size_and_mtime_and_skip_is_kept(tmp_path):
    ledger = ImportLedger(tmp_path / "phone_imports.json")
    from vault_ingest.phone import mtime_key
    recording = rec("Voice 002.m4a", at(20, 13, 15), size=4)
    assert ledger.matches_fast(recording) is None
    ledger.remember("abc", phone_path=recording.phone_path, size=recording.size, mtime=mtime_key(recording.mtime),
                    outcome="skipped", vault_name="")
    found = ledger.matches_fast(recording)
    assert found["outcome"] == "skipped"
    ledger.remember("abc", phone_path=recording.phone_path, size=recording.size, mtime=mtime_key(recording.mtime),
                    outcome="queued", vault_name="nope.m4a")
    assert ledger.by_hash("abc")["outcome"] == "skipped"


def sha256_file_bytes(payload: bytes) -> str:
    import hashlib
    return hashlib.sha256(payload).hexdigest()


def test_dismiss_writes_nothing_and_skip_is_not_asked_again(tmp_path):
    phone = FakePhone()
    phone.present = True
    phone.readable = True
    recording = rec("Voice 002.m4a", at(20, 13, 15), size=4)
    phone.files = [recording]
    phone.payloads[recording.phone_path] = b"wave"
    chosen = {"action": DecideLater()}

    def ask(_rec, heading, respond):
        from vault_ingest.phone import aware
        shown = aware(recording.mtime).strftime("%Y-%m-%d %H:%M")      # local time, so any time zone passes
        assert "Voice 002.m4a" in heading and shown in heading
        respond(chosen["action"])

    mon, toasts, root = monitor(tmp_path, phone, ask)
    mon.tick_once(at(21, 2))
    assert phone.copies == 1
    assert mon.ledger.files == {}
    assert toasts == []
    assert not any((root / "00_Inbox").glob("*.m4a"))

    phone.present = False
    mon.tick_once(at(21, 3))
    phone.present = True
    chosen["action"] = Skip("Voice 002")
    mon.tick_once(at(21, 4))
    assert phone.copies == 2
    assert mon.ledger.by_hash(sha256_file_bytes(b"wave"))["outcome"] == "skipped"
    assert toasts == ["Skipped: Voice 002.m4a"]

    phone.present = False
    mon.tick_once(at(21, 5))
    phone.present = True
    mon.tick_once(at(21, 6))
    assert phone.copies == 2
    assert toasts == ["Skipped: Voice 002.m4a"]


def test_seeded_audio_is_not_queued_again(tmp_path):
    phone = FakePhone()
    phone.present = True
    phone.readable = True
    recording = rec("Voice 001.m4a", at(5, 10, 43), size=10)
    phone.files = [recording]
    phone.payloads[recording.phone_path] = b"same-audio"
    asked = []

    def ask(*_args):
        asked.append(_args)

    mon, toasts, root = monitor(tmp_path, phone, ask)
    (root / "_System" / "audio" / "Globex - 2026-10-05 - Kickoff.m4a").write_bytes(b"same-audio")
    mon.tick_once(at(21, 2))
    assert asked == []
    assert phone.copies == 1
    assert toasts == [ALREADY_TOAST]
    entry = mon.ledger.by_hash(sha256_file_bytes(b"same-audio"))
    assert entry["outcome"] == "ingested"
    assert entry["phone_path"].endswith("Voice 001.m4a")

    phone.present = False
    mon.tick_once(at(21, 3))
    phone.present = True
    mon.tick_once(at(21, 4))
    assert phone.copies == 1
    assert toasts == [ALREADY_TOAST, ALREADY_TOAST]


def test_a_chosen_client_is_written_atomically_and_a_replug_does_not_copy(tmp_path):
    phone = FakePhone()
    phone.present = True
    phone.readable = True
    recording = rec("Voice 251020_131510.m4a", at(1, 9), size=5)
    phone.files = [recording]
    phone.payloads[recording.phone_path] = b"hello"

    def ask(_rec, _heading, respond):
        respond(Select("Acme", "Kickoff"))

    mon, toasts, root = monitor(tmp_path, phone, ask)
    mon.tick_once(at(21, 2))
    queued = list((root / "00_Inbox").glob("*.m4a"))
    assert [p.name for p in queued] == ["Acme - 2025-10-20 - Kickoff.m4a"]
    assert queued[0].read_bytes() == b"hello"
    assert not list((root / "00_Inbox").glob("*.part"))
    assert mon.ledger.by_hash(sha256_file_bytes(b"hello"))["outcome"] == "queued"
    assert toasts == ["Copied to inbox: Acme - 2025-10-20 - Kickoff.m4a"]

    phone.present = False
    mon.tick_once(at(21, 3))
    phone.present = True
    mon.tick_once(at(21, 4))
    assert phone.copies == 1


def test_in_progress_waits_until_the_size_settles(tmp_path):
    phone = FakePhone()
    phone.present = True
    phone.readable = True
    now = at(21, 2)
    early = rec("Voice 002.m4a", now - dt.timedelta(seconds=5), size=10)
    phone.files = [early]
    phone.payloads[early.phone_path] = b"0123456789"

    def ask(_rec, _heading, respond):
        respond(DecideLater())

    mon, _toasts, _root = monitor(tmp_path, phone, ask)
    mon.tick_once(now)
    assert phone.copies == 0
    grown = rec("Voice 002.m4a", now - dt.timedelta(minutes=5), size=20)
    phone.files = [grown]
    phone.payloads[grown.phone_path] = b"0123456789abcdef0123"
    mon.tick_once(now + dt.timedelta(seconds=10))
    assert phone.copies == 0
    mon.tick_once(now + dt.timedelta(seconds=20))
    assert phone.copies == 1


def test_charging_toasts_once_then_imports_when_storage_appears(tmp_path):
    phone = FakePhone()
    phone.present = True
    phone.readable = False
    recording = rec("Voice 002.m4a", at(20, 13), size=4)
    phone.files = [recording]
    phone.payloads[recording.phone_path] = b"wave"
    seen = []

    def ask(_rec, _heading, respond):
        seen.append(True)
        respond(Select("Acme", "Kickoff"))

    mon, toasts, _root = monitor(tmp_path, phone, ask)
    mon.tick_once(at(21, 2))
    mon.tick_once(at(21, 2, 1))
    assert toasts == [CHARGING_TOAST]
    assert phone.copies == 0
    phone.readable = True
    mon.tick_once(at(21, 2, 2))
    assert seen == [True]
    assert toasts[-1].startswith("Copied to inbox:")


def test_a_file_already_in_the_inbox_is_not_copied_twice(tmp_path):
    phone = FakePhone()
    phone.present = True
    phone.readable = True
    recording = rec("Voice 002.m4a", at(20, 13), size=4)
    phone.files = [recording]
    phone.payloads[recording.phone_path] = b"wave"

    def ask(*_args):
        raise AssertionError("picker must not open")

    mon, toasts, root = monitor(tmp_path, phone, ask)
    (root / "00_Inbox" / "waiting.m4a").write_bytes(b"wave")
    mon.tick_once(at(21, 2))
    assert phone.copies == 1
    assert toasts == [ALREADY_TOAST]
    assert mon.ledger.by_hash(sha256_file_bytes(b"wave"))["outcome"] == "queued"


def test_tracker_does_not_latch_a_failed_copy(tmp_path):
    tracker = ConnectTracker(30)
    ledger = ImportLedger(tmp_path / "phone_imports.json")
    recording = rec("Voice 002.m4a", at(20, 13), size=4)
    now = at(21, 2)
    decision = tracker.decide(usb=True, readable=True, newest=recording, now=now, ledger=ledger)
    assert decision.kind == "copy" and decision.connected
    tracker.note_failure(now)
    again = tracker.decide(usb=True, readable=True, newest=recording, now=now + dt.timedelta(seconds=5), ledger=ledger)
    assert again.kind == "idle"
    later = tracker.decide(usb=True, readable=True, newest=recording, now=now + dt.timedelta(seconds=20), ledger=ledger)
    assert later.kind == "copy"


# ------------------------------------------------------------------ several recordings at once
class FakeList:
    """Stands in for the "N new recordings" popup and the list window."""

    def __init__(self, answer="choose", decide=None):
        self.answer = answer                    # what the popup answers at once; None leaves it open
        self.decide = decide                    # rows -> rows (Import) or None (closed); unset leaves the list open
        self.prompts: list[int] = []
        self.lists: list[list[BulkRow]] = []
        self.shown: list[list[tuple]] = []      # (name, ticked, title, length) as each list opened
        self.progress_lines: list[str] = []
        self.finished: list[tuple[str, list[str]]] = []
        self.closed_prompts = 0
        self.focused = 0
        self.respond_prompt = None
        self.respond_list = None

    def prompt(self, count, respond):
        self.prompts.append(count)
        self.respond_prompt = respond
        if self.answer is not None:
            respond(self.answer)

    def close_prompt(self):
        self.closed_prompts += 1

    def open_list(self, rows, respond):
        self.lists.append(rows)
        self.shown.append([(row.name, row.ticked, row.title, row.length) for row in rows])
        self.respond_list = respond
        if self.decide is not None:
            respond(self.decide(rows))

    def focus_list(self):
        self.focused += 1

    def progress(self, text):
        self.progress_lines.append(text)

    def finish(self, summary, details):
        self.finished.append((summary, details))


def put(phone: FakePhone, name: str, when: dt.datetime, payload: bytes) -> PhoneRecording:
    recording = rec(name, when, size=len(payload))
    phone.files.append(recording)
    phone.payloads[recording.phone_path] = payload
    phone.present = phone.readable = True
    return recording


def choose(actions: dict, untick=()):
    """A list-window answer: `actions` maps a recording's stem to what the client picker returned for its row."""
    def decide(rows):
        state = ListState(rows)
        for row in rows:
            stem = Path(row.name).stem
            if stem in actions:
                state.apply(BULK_PREFIX + row.key, actions[stem])
            row.ticked = stem not in untick
        return rows
    return decide


def no_picker(*_args):
    raise AssertionError("the single-recording picker must not open")


def replug(mon: PhoneMonitor, phone: FakePhone, when: dt.datetime) -> None:
    phone.present = False
    mon.tick_once(when)
    phone.present = True
    mon.tick_once(when + dt.timedelta(minutes=1))


def inbox_names(root: Path) -> list[str]:
    return sorted(p.name for p in (root / "00_Inbox").iterdir() if p.is_file())


def test_every_recording_is_listed_newest_first_without_calls_or_other_files():
    files = [rec("Voice 001.m4a", at(5, 10)), rec("snap.jpg", at(21, 12)),
             rec("Call 003.m4a", at(21, 9), folder="Internal storage/Recordings/Call"),
             rec("Voice 004.m4a", at(20, 13)), rec("Voice 002.m4a", at(12, 8))]
    assert [r.name for r in candidate_recordings(files)] == ["Voice 004.m4a", "Voice 002.m4a", "Voice 001.m4a"]


def test_nothing_new_among_several_recordings_asks_nothing(tmp_path):
    phone = FakePhone()
    in_ledger = put(phone, "Voice 001.m4a", at(5, 10), b"one")
    by_hash = put(phone, "Voice 002.m4a", at(12, 9), b"same-audio")
    skipped = put(phone, "Voice 003.m4a", at(14, 9), b"three")
    ui = FakeList()
    mon, toasts, root = monitor(tmp_path, phone, no_picker, bulk_ui=ui)
    (root / "_System" / "audio" / "Acme - 2026-10-12 - Call.m4a").write_bytes(b"same-audio")
    mon.ledger.remember("h1", phone_path=in_ledger.phone_path, size=in_ledger.size, mtime=mtime_key(in_ledger.mtime),
                        outcome="ingested", vault_name="Acme - 2026-10-05 - Kickoff.m4a")
    mon.ledger.remember("h3", phone_path=skipped.phone_path, size=skipped.size, mtime=mtime_key(skipped.mtime),
                        outcome="skipped", vault_name="")
    mon.tick_once(at(21, 2))
    assert ui.prompts == [] and ui.lists == []
    assert phone.copied == ["Voice 002.m4a"]                    # only the one the ledger did not know by path
    assert toasts == []                                         # the newest was skipped on purpose: stay quiet
    assert mon.ledger.by_hash(sha256_file_bytes(b"same-audio"))["phone_path"] == by_hash.phone_path
    assert not list((tmp_path / "state" / "phone-tmp").glob("*.m4a"))
    replug(mon, phone, at(21, 3))
    assert phone.copies == 1 and ui.prompts == []


def test_one_new_recording_among_known_ones_opens_the_picker_as_before(tmp_path):
    phone = FakePhone()
    older_new = put(phone, "Voice 002.m4a", at(12, 9), b"new-call")
    newest_known = put(phone, "Voice 003.m4a", at(14, 9), b"three")
    asked = []

    def ask(recording, heading, respond):
        asked.append(recording.name)
        respond(Select("Acme", "Follow-up"))

    ui = FakeList()
    mon, toasts, root = monitor(tmp_path, phone, ask, bulk_ui=ui)
    mon.ledger.remember("h3", phone_path=newest_known.phone_path, size=newest_known.size,
                        mtime=mtime_key(newest_known.mtime), outcome="ingested", vault_name="x.m4a")
    mon.tick_once(at(21, 2))
    assert asked == ["Voice 002.m4a"]                           # not the newest file: the one that is new
    assert ui.prompts == [] and ui.lists == []
    assert inbox_names(root) == ["Acme - 2026-10-12 - Follow-up.m4a"]
    assert toasts == ["Copied to inbox: Acme - 2026-10-12 - Follow-up.m4a"]
    assert phone.copies == 1
    assert mon.ledger.by_hash(sha256_file_bytes(b"new-call"))["phone_path"] == older_new.phone_path


def test_three_new_recordings_get_one_popup_and_are_imported_oldest_first(tmp_path):
    phone = FakePhone()
    put(phone, "Voice 005.m4a", at(10, 9), b"five")
    put(phone, "Voice 007.m4a", at(19, 16, 30), b"seven")
    put(phone, "Voice 006.m4a", at(15, 11), b"six")
    created = []

    def create(action):
        created.append(action.name)
        return "Gamma"

    new_client = Created("Gamma", "Dino", None, None, "")
    ui = FakeList(decide=choose({"Voice 005": Select("Acme", "Kickoff"), "Voice 006": new_client,
                                 "Voice 007": new_client}))
    mon, toasts, root = monitor(tmp_path, phone, no_picker, bulk_ui=ui, create_client=create)
    mon.tick_once(at(21, 2))
    assert toasts == ["Checking 3 recordings on your phone…"]
    assert ui.prompts == [3]                                    # one popup, not one picker per file
    [rows] = ui.lists
    assert ui.shown == [[("Voice 007.m4a", True, "Voice 007", "1:00"), ("Voice 006.m4a", True, "Voice 006", "1:00"),
                         ("Voice 005.m4a", True, "Voice 005", "1:00")]]     # newest first, all ticked
    assert rows[0].when.strftime("%Y-%m-%d") == "2026-10-19"
    assert inbox_names(root) == [] and mon.ledger.files == {}   # nothing is copied to the inbox before Import runs

    for row in rows:                                            # the Title column is editable
        if row.name == "Voice 007.m4a":
            row.title = "Pricing"
    mon.tick_once(at(21, 2, 1))
    assert ui.progress_lines == ["Copying 1 of 3… Voice 005.m4a", "Copying 2 of 3… Voice 006.m4a",
                                 "Copying 3 of 3… Voice 007.m4a"]
    assert inbox_names(root) == ["Acme - 2026-10-10 - Kickoff.m4a", "Gamma - 2026-10-15 - Voice 006.m4a",
                                 "Gamma - 2026-10-19 - Pricing.m4a"]
    assert (root / "00_Inbox" / "Gamma - 2026-10-19 - Pricing.m4a").read_bytes() == b"seven"
    assert not list((root / "00_Inbox").glob("*.part"))
    assert created == ["Gamma"]                                 # one new client for both of its rows
    outcomes = [mon.ledger.by_hash(sha256_file_bytes(p))["outcome"] for p in (b"five", b"six", b"seven")]
    assert outcomes == ["queued"] * 3
    assert ui.finished == [("3 imported", [])]
    assert toasts[-1] == "3 imported"
    assert phone.copies == 3                                    # the copies made for hashing are the ones imported
    assert not list((tmp_path / "state" / "phone-tmp").glob("*.m4a"))
    assert mon.batch is None

    replug(mon, phone, at(21, 3))                               # nothing is queued twice
    assert phone.copies == 3 and ui.prompts == [3]
    assert len(inbox_names(root)) == 3
    assert toasts[-1] == ALREADY_TOAST

    (root / "_System" / "ingest-log.json").write_text(json.dumps({sha256_file_bytes(b"five"): {}}), encoding="utf-8")
    mon.tick_once(at(21, 5))
    assert mon.ledger.by_hash(sha256_file_bytes(b"five"))["outcome"] == "ingested"
    assert mon.ledger.by_hash(sha256_file_bytes(b"six"))["outcome"] == "queued"


def test_skip_decide_later_and_unticked_rows(tmp_path):
    phone = FakePhone()
    for number, day in ((1, 10), (2, 11), (3, 12), (4, 13)):
        put(phone, f"Voice 00{number}.m4a", at(day, 9), f"call-{number}".encode())
    ui = FakeList(decide=choose({"Voice 001": Select("Acme", ""), "Voice 002": Skip(""),
                                 "Voice 004": Select("Acme", "")}, untick=("Voice 004",)))
    mon, toasts, root = monitor(tmp_path, phone, no_picker, bulk_ui=ui)
    mon.tick_once(at(21, 2))
    mon.tick_once(at(21, 2, 1))
    assert toasts[-1] == "1 imported, 1 skipped, 2 left for later"
    assert inbox_names(root) == ["Acme - 2026-10-10 - Voice 001.m4a"]
    assert mon.ledger.by_hash(sha256_file_bytes(b"call-1"))["outcome"] == "queued"
    assert mon.ledger.by_hash(sha256_file_bytes(b"call-2"))["outcome"] == "skipped"
    assert mon.ledger.by_hash(sha256_file_bytes(b"call-3")) is None     # "Decide later": nothing written
    assert mon.ledger.by_hash(sha256_file_bytes(b"call-4")) is None     # unticked: nothing written
    assert ui.progress_lines == ["Copying 1 of 1… Voice 001.m4a"]

    ui.decide = None                                            # leave the next list open
    replug(mon, phone, at(21, 3))
    assert ui.prompts == [4, 2]                                 # left for later: back; skipped: not
    assert [row.name for row in ui.lists[-1]] == ["Voice 004.m4a", "Voice 003.m4a"]
    assert phone.copies == 4                                    # hashes are remembered: no second copy


def test_later_and_closing_the_list_write_nothing_and_ask_again(tmp_path):
    phone = FakePhone()
    put(phone, "Voice 001.m4a", at(10, 9), b"one")
    put(phone, "Voice 002.m4a", at(11, 9), b"two")
    ui = FakeList(answer="later")
    mon, toasts, root = monitor(tmp_path, phone, no_picker, bulk_ui=ui)
    mon.tick_once(at(21, 2))
    assert ui.prompts == [2] and ui.lists == []
    assert mon.ledger.files == {} and inbox_names(root) == [] and mon.batch is None
    assert not list((tmp_path / "state" / "phone-tmp").glob("*.m4a"))
    mon.tick_once(at(21, 2, 1))
    assert ui.prompts == [2]                                    # once per connect

    ui.answer, ui.decide = "choose", (lambda rows: None)        # open the list, then close it with the X
    replug(mon, phone, at(21, 3))
    assert ui.prompts == [2, 2] and len(ui.lists) == 1
    assert mon.ledger.files == {} and inbox_names(root) == [] and mon.batch is None

    replug(mon, phone, at(21, 5))
    assert ui.prompts == [2, 2, 2]
    assert toasts == ["Checking 2 recordings on your phone…"]


def later_then_import(tmp_path, phone, decide, **extra):
    """Say Later once, so the next connect knows the hashes and Import is what copies from the phone."""
    ui = FakeList(answer="later")
    mon, toasts, root = monitor(tmp_path, phone, no_picker, bulk_ui=ui, **extra)
    mon.tick_once(at(21, 2))
    ui.answer, ui.decide = "choose", decide
    replug(mon, phone, at(21, 3))
    return ui, mon, toasts, root


def test_a_failed_copy_in_the_middle_does_not_stop_the_rest(tmp_path):
    phone = FakePhone()
    put(phone, "Voice 005.m4a", at(10, 9), b"five")
    bad = put(phone, "Voice 006.m4a", at(15, 11), b"six")
    put(phone, "Voice 007.m4a", at(19, 16), b"seven")
    everything = choose({stem: Select("Acme", "") for stem in ("Voice 005", "Voice 006", "Voice 007")})
    ui, mon, toasts, root = later_then_import(tmp_path, phone, everything)
    assert phone.copies == 3 and ui.prompts == [3, 3]           # the second connect did not copy to recognise them
    phone.fail[bad.phone_path] = "MTP read error"
    mon.tick_once(at(21, 5))
    assert phone.copied[3:] == ["Voice 005.m4a", "Voice 006.m4a", "Voice 007.m4a"]
    assert inbox_names(root) == ["Acme - 2026-10-10 - Voice 005.m4a", "Acme - 2026-10-19 - Voice 007.m4a"]
    assert toasts[-1] == "2 imported. 1 failed: Voice 006.m4a (MTP read error)"
    assert ui.finished == [("2 imported, 1 failed", ["Voice 006.m4a: MTP read error"])]
    assert mon.ledger.by_hash(sha256_file_bytes(b"six")) is None
    assert not list((tmp_path / "state" / "phone-tmp").glob("*.m4a"))

    del phone.fail[bad.phone_path]                              # next connect: it is the one new recording left
    asked = []
    mon.ask = lambda recording, heading, respond: asked.append(recording.name)
    replug(mon, phone, at(21, 7))
    assert asked == ["Voice 006.m4a"] and ui.prompts == [3, 3]


def test_unplugging_during_the_copy_loop_keeps_what_was_copied(tmp_path):
    phone = FakePhone()
    put(phone, "Voice 005.m4a", at(10, 9), b"five")
    middle = put(phone, "Voice 006.m4a", at(15, 11), b"six")
    put(phone, "Voice 007.m4a", at(19, 16), b"seven")
    everything = choose({stem: Select("Acme", "") for stem in ("Voice 005", "Voice 006", "Voice 007")})
    ui, mon, toasts, root = later_then_import(tmp_path, phone, everything)
    phone.unplug_on = middle.phone_path
    mon.tick_once(at(21, 5))
    assert inbox_names(root) == ["Acme - 2026-10-10 - Voice 005.m4a"]
    assert toasts[-1] == "1 imported. 2 failed: Voice 006.m4a (device not found), and 1 more"
    assert ui.finished[-1] == ("1 imported, 2 failed", ["Voice 006.m4a: device not found",
                                                        "Voice 007.m4a: the phone was unplugged"])
    assert phone.copied[3:] == ["Voice 005.m4a", "Voice 006.m4a"]       # no third try on a phone that is gone
    assert mon.ledger.by_hash(sha256_file_bytes(b"five"))["outcome"] == "queued"
    assert mon.ledger.by_hash(sha256_file_bytes(b"six")) is None
    assert mon.batch is None

    phone.unplug_on = None
    ui.decide = None
    mon.tick_once(at(21, 6))                                    # the unplug is noticed
    phone.present = True
    mon.tick_once(at(21, 7))
    assert ui.prompts[-1] == 2                                  # the two that failed are offered again
    assert [row.name for row in ui.lists[-1]] == ["Voice 007.m4a", "Voice 006.m4a"]


def test_a_recording_still_being_written_is_left_out(tmp_path):
    phone = FakePhone()
    done = put(phone, "Voice 001.m4a", at(5, 10), b"one")
    skipped = put(phone, "Voice 002.m4a", at(6, 10), b"two")
    put(phone, "Voice 003.m4a", at(10, 9), b"three")
    put(phone, "Voice 004.m4a", at(11, 9), b"four")
    now = at(21, 2)
    put(phone, "Voice 005.m4a", now - dt.timedelta(seconds=5), b"12345")
    ui = FakeList(answer=None)
    mon, toasts, _root = monitor(tmp_path, phone, no_picker, bulk_ui=ui)
    mon.ledger.remember("h1", phone_path=done.phone_path, size=done.size, mtime=mtime_key(done.mtime),
                        outcome="ingested", vault_name="Acme - 2026-10-05 - Kickoff.m4a")
    mon.ledger.remember("h2", phone_path=skipped.phone_path, size=skipped.size, mtime=mtime_key(skipped.mtime),
                        outcome="skipped", vault_name="")

    def still_recording(seconds: int) -> None:
        when = now + dt.timedelta(seconds=seconds)
        phone.files[-1] = rec("Voice 005.m4a", when - dt.timedelta(seconds=2), size=5 + seconds)

    mon.tick_once(now)
    assert phone.copies == 0 and ui.prompts == []               # the others wait for it at first
    still_recording(60)
    mon.tick_once(now + dt.timedelta(seconds=60))
    assert phone.copies == 0 and ui.prompts == []
    still_recording(130)
    mon.tick_once(now + dt.timedelta(seconds=130))              # still growing after two minutes: go on without it
    assert ui.prompts == [2]
    assert phone.copied == ["Voice 004.m4a", "Voice 003.m4a"]

    listed = PhoneMonitor(phone, mon.ledger, mon.inbox, mon.review, mon.audio, mon.clients, mon.ingest_log,
                          mon.temp_dir, seen=mon.seen).statuses(now + dt.timedelta(seconds=131))
    assert [(c.rec.name, c.status) for c in listed] == [
        ("Voice 005.m4a", "in progress"), ("Voice 004.m4a", "new"), ("Voice 003.m4a", "new"),
        ("Voice 002.m4a", "skipped"), ("Voice 001.m4a", "ingested")]
    assert phone.copies == 2                                    # listing reads no file twice


def test_a_recording_that_just_ended_joins_the_same_list(tmp_path):
    phone = FakePhone()
    put(phone, "Voice 003.m4a", at(10, 9), b"three")
    now = at(21, 2)
    put(phone, "Voice 004.m4a", now - dt.timedelta(seconds=5), b"four")
    ui = FakeList(answer=None)
    mon, _toasts, _root = monitor(tmp_path, phone, no_picker, bulk_ui=ui)
    mon.tick_once(now)
    assert ui.prompts == []
    mon.tick_once(now + dt.timedelta(seconds=40))
    assert ui.prompts == [2]


def test_the_meeting_picker_wins_over_the_phone_list(tmp_path):
    phone = FakePhone()
    put(phone, "Voice 001.m4a", at(10, 9), b"one")
    put(phone, "Voice 002.m4a", at(11, 9), b"two")
    picker = {"status": (True, "Zoom")}
    ui = FakeList(answer=None)
    mon, _toasts, _root = monitor(tmp_path, phone, no_picker, bulk_ui=ui, picker_status=lambda: picker["status"])
    mon.tick_once(at(21, 2))
    mon.tick_once(at(21, 2, 1))
    assert ui.prompts == []                                     # a meeting popup is open: the phone waits
    picker["status"] = (False, None)
    mon.tick_once(at(21, 2, 2))
    assert ui.prompts == [2]
    picker["status"] = (True, "Teams")                          # a meeting starts while the phone popup is up
    mon.tick_once(at(21, 2, 3))
    assert ui.closed_prompts == 1 and ui.prompts == [2]
    picker["status"] = (True, "Phone")                          # the picker asking about a phone row is no meeting
    mon.tick_once(at(21, 2, 4))
    assert ui.prompts == [2, 2]


def test_unplugging_closes_the_popup_but_keeps_an_open_list(tmp_path):
    phone = FakePhone()
    put(phone, "Voice 001.m4a", at(10, 9), b"one")
    put(phone, "Voice 002.m4a", at(11, 9), b"two")
    ui = FakeList(answer=None)
    mon, toasts, root = monitor(tmp_path, phone, no_picker, bulk_ui=ui)
    mon.tick_once(at(21, 2))
    phone.present = False
    mon.tick_once(at(21, 3))
    assert ui.closed_prompts == 1 and mon.batch is None
    assert not list((tmp_path / "state" / "phone-tmp").glob("*.m4a"))

    phone.present = True
    ui.answer = "choose"                                        # the list opens and stays open
    mon.tick_once(at(21, 4))
    assert len(ui.lists) == 1 and mon.batch.stage == "list"
    phone.present = False
    mon.tick_once(at(21, 5))
    assert mon.batch is not None                                # the choices made so far are not thrown away
    ui.respond_list(choose({"Voice 001": Select("Acme", ""), "Voice 002": Select("Acme", "")})(ui.lists[0]))
    mon.tick_once(at(21, 6))
    assert toasts[-1] == "0 imported. 2 failed: Voice 001.m4a (the phone was unplugged), and 1 more"
    assert inbox_names(root) == [] and mon.ledger.files == {}   # nothing half-done: both are offered again


def test_copies_made_while_checking_are_imported_even_if_the_phone_is_gone(tmp_path):
    phone = FakePhone()
    put(phone, "Voice 001.m4a", at(10, 9), b"one")
    put(phone, "Voice 002.m4a", at(11, 9), b"two")
    ui = FakeList()                                             # Choose…, and the list stays open
    mon, toasts, root = monitor(tmp_path, phone, no_picker, bulk_ui=ui)
    mon.tick_once(at(21, 2))
    assert mon.batch.stage == "list"
    phone.present = False
    mon.tick_once(at(21, 3))
    ui.respond_list(choose({"Voice 001": Select("Acme", ""), "Voice 002": Select("Acme", "")})(ui.lists[0]))
    mon.tick_once(at(21, 4))
    assert toasts[-1] == "2 imported"                           # both were already on the PC from the check
    assert len(inbox_names(root)) == 2 and phone.copies == 2


def test_the_list_on_demand(tmp_path):
    phone = FakePhone()
    ui = FakeList(answer="later")
    mon, toasts, root = monitor(tmp_path, phone, no_picker, bulk_ui=ui)
    mon.request_import()
    mon.tick_once(at(21, 1))
    assert toasts == [NOT_CONNECTED_TOAST] and not mon.active()

    put(phone, "Voice 001.m4a", at(10, 9), b"one")
    mon.request_import()
    mon.tick_once(at(21, 2))
    assert ui.prompts == [] and len(ui.lists) == 1              # straight to the list, also for a single recording
    assert mon.active()
    mon.request_import()
    mon.tick_once(at(21, 2, 1))
    assert ui.focused == 1 and len(ui.lists) == 1               # asked again: the open list comes to the front
    ui.respond_list(None)
    assert not mon.active() and mon.ledger.files == {}

    put(phone, "Voice 002.m4a", at(11, 9), b"two")
    replug(mon, phone, at(21, 3))                               # a normal connect: popup, answered with Later
    assert ui.prompts == [2] and len(ui.lists) == 1
    ui.decide = choose({"Voice 001": Skip(""), "Voice 002": Skip("")})
    request = tmp_path / "state" / "phone-import.request"       # what `vault-ingest phone import` leaves
    request.write_text("open\n", encoding="utf-8")
    mon.request_file = request
    mon._take_request_file()
    assert not request.exists()
    mon.tick_once(at(21, 5))                                    # same connect, already answered: the list opens anyway
    assert len(ui.lists) == 2 and ui.prompts == [2]
    mon.tick_once(at(21, 5, 1))
    assert toasts[-1] == "0 imported, 2 skipped"
    assert inbox_names(root) == []

    mon.request_import()
    mon.tick_once(at(21, 6))
    assert toasts[-1] == NOTHING_NEW_TOAST


def test_an_unreadable_file_is_retried_a_few_times_and_does_not_hide_new_ones(tmp_path):
    phone = FakePhone()
    broken = put(phone, "Voice 001.m4a", at(10, 9), b"one")
    phone.fail[broken.phone_path] = "MTP read error"
    ui = FakeList(answer=None)
    mon, toasts, _root = monitor(tmp_path, phone, no_picker, bulk_ui=ui)
    for minute in range(2, 8):
        mon.tick_once(at(21, minute))
    assert toasts == ["Phone: MTP read error"] * 3              # three tries, then quiet until the next connect
    assert phone.copies == 3

    put(phone, "Voice 002.m4a", at(11, 9), b"two")
    put(phone, "Voice 003.m4a", at(12, 9), b"three")
    replug(mon, phone, at(21, 9))
    assert ui.prompts == [2]                                    # the two readable ones are offered
    assert "Phone: could not read Voice 001.m4a (MTP read error)" in toasts


# ------------------------------------------------------------------ list rows, with no window
def rows_for(*stems: str) -> list[BulkRow]:
    return [BulkRow(key=f"folder/{stem}.m4a", name=f"{stem}.m4a", when=at(20, 13), length="1:00", title=stem)
            for stem in stems]


def test_list_rows_take_the_picker_answer_and_count_what_import_will_do():
    state = ListState(rows_for("Voice 001", "Voice 002", "Voice 003"))
    assert bulk_counts(state.rows) == (0, 0, 3) and not state.can_import()
    assert state.footer() == "Import 0 · 3 left for later"
    assert choice_label(None) == "Decide later"

    first = BULK_PREFIX + "folder/Voice 001.m4a"
    assert state.apply(first, Select("Acme", "Kickoff")) == [state.rows[0]]
    assert state.rows[0].title == "Kickoff" and choice_label(state.rows[0].action) == "Acme"
    assert state.apply(first, DecideLater()) == []              # closing the picker keeps what the row had
    assert state.rows[0].action == Select("Acme", "Kickoff")
    assert state.apply("20261020-131500-abc123", Select("Other", "")) == []    # a meeting's answer is not ours

    state.apply(BULK_PREFIX + "folder/Voice 002.m4a", Skip("ignored"))
    assert state.rows[1].title == "Voice 002" and choice_label(state.rows[1].action) == PHONE_SKIP_LABEL
    assert bulk_counts(state.rows) == (1, 1, 1) and state.can_import()
    assert state.footer() == "Import 1 · skip 1 · 1 left for later"

    state.tick_all(False)
    assert bulk_counts(state.rows) == (0, 0, 3)
    state.rows[1].ticked = state.rows[2].ticked = True
    changed = state.apply(BULK_ALL, Created("Gamma", None, None, None, ""))
    assert changed == state.rows[1:] and state.rows[0].action == Select("Acme", "Kickoff")
    assert choice_label(state.rows[2].action) == "＋ Gamma (new client)"
    assert state.rows[2].title == "Voice 003"

    state.apply(BULK_ALL, Select(PERSONAL, "Sam"))             # a personal call: the name goes in front of each title
    assert [row.title for row in state.rows] == ["Kickoff", "Sam - Voice 002", "Sam - Voice 003"]
    state.apply(BULK_ALL, Select(PERSONAL, "Sam"))
    assert state.rows[2].title == "Sam - Voice 003"


def test_import_summary_wording():
    assert import_summary(5, 1, 1) == "5 imported, 1 skipped, 1 left for later"
    assert import_summary(0, 0, 2) == "0 imported, 2 left for later"
    assert import_summary(1, 0, 0, [("Voice 004.m4a", "timed out")], already=1) == \
        "1 imported, 1 already in the vault. 1 failed: Voice 004.m4a (timed out)"


# ------------------------------------------------------------------ the desktop app: a listing, no windows
def app_monitor(tmp_path, phone: FakePhone, **extra):
    """The monitor as `serve` runs it: what a connect finds goes to `found`, nothing opens."""
    found: list[list[str]] = []
    mon, toasts, root = monitor(tmp_path, phone, no_picker, bulk_ui=None,
                                on_new=lambda new: found.append([cand.rec.name for cand in new]), **extra)
    return mon, found, toasts, root


def states(mon: PhoneMonitor) -> dict[str, str]:
    return {Path(key).stem: cand.status for key, cand in mon.listed.items()}


def picked(mon: PhoneMonitor, actions: dict, titles: dict | None = None) -> dict[str, BulkRow]:
    """What the Import screen sends: a client, Skip or nothing (later) for recordings of the listing, by stem."""
    rows = {}
    for key, cand in mon.listed.items():
        stem = Path(cand.rec.name).stem
        if stem in actions:
            rows[key] = BulkRow(key, cand.rec.name, cand.rec.mtime, action=actions[stem],
                                title=(titles or {}).get(stem, stem))
    return rows


def test_app_nothing_new_keeps_a_listing_and_says_nothing_new(tmp_path):
    phone = FakePhone()
    known = put(phone, "Voice 001.m4a", at(5, 10), b"one")
    put(phone, "Voice 002.m4a", at(12, 9), b"same-audio")
    mon, found, toasts, root = app_monitor(tmp_path, phone)
    (root / "_System" / "audio" / "Acme - 2026-10-12 - Call.m4a").write_bytes(b"same-audio")
    mon.ledger.remember("h1", phone_path=known.phone_path, size=known.size, mtime=mtime_key(known.mtime),
                        outcome="skipped", vault_name="")
    mon.tick_once(at(21, 2))
    assert found == [] and toasts == [ALREADY_TOAST]
    assert states(mon) == {"Voice 002": "ingested", "Voice 001": "skipped"}
    assert mon.link == {"usb": True, "access": "ready"}
    assert mon.import_listed({}).summary() == "0 imported"
    assert inbox_names(root) == []


def test_app_one_new_recording_is_reported_not_asked_about(tmp_path):
    phone = FakePhone()
    put(phone, "Voice 002.m4a", at(12, 9), b"new-call")
    mon, found, toasts, root = app_monitor(tmp_path, phone)     # `no_picker` fails the test if the picker opens
    mon.tick_once(at(21, 2))
    assert found == [["Voice 002.m4a"]] and mon.holding is None and mon.batch is None
    assert states(mon) == {"Voice 002": "new"}
    mon.tick_once(at(21, 2, 1))
    assert found == [["Voice 002.m4a"]]                         # once per connect
    events = []
    result = mon.import_listed(picked(mon, {"Voice 002": Select("Acme", "")}, {"Voice 002": "Follow-up"}),
                               report=events.append)
    assert result.imported == ["Acme - 2026-10-12 - Follow-up.m4a"] and inbox_names(root) == result.imported
    assert [(e["state"], e["index"], e["total"]) for e in events] == [("copying", 1, 1), ("imported", 1, 1)]
    assert states(mon) == {"Voice 002": "queued"}
    assert phone.copies == 1                                    # the copy made to hash it is the one imported
    assert not list((tmp_path / "state" / "phone-tmp").glob("*.m4a"))


def test_app_several_new_recordings_are_imported_oldest_first_with_a_client_each(tmp_path):
    phone = FakePhone()
    put(phone, "Voice 005.m4a", at(10, 9), b"five")
    put(phone, "Voice 007.m4a", at(19, 16, 30), b"seven")
    put(phone, "Voice 006.m4a", at(15, 11), b"six")
    created = []
    mon, found, toasts, root = app_monitor(tmp_path, phone,
                                           create_client=lambda action: created.append(action.name) or "Gamma")
    mon.tick_once(at(21, 2))
    assert found == [["Voice 007.m4a", "Voice 006.m4a", "Voice 005.m4a"]]       # newest first
    assert inbox_names(root) == [] and mon.ledger.files == {}   # finding them writes nothing
    new_client = Created("Gamma", "Dino", None, None, "")
    events = []
    result = mon.import_listed(picked(mon, {"Voice 005": Select("Acme", ""), "Voice 006": new_client,
                                            "Voice 007": new_client}, {"Voice 005": "Kickoff", "Voice 007": ""}),
                               report=events.append)
    assert [e["name"] for e in events if e["state"] == "copying"] == ["Voice 005.m4a", "Voice 006.m4a",
                                                                      "Voice 007.m4a"]
    assert result.imported == ["Acme - 2026-10-10 - Kickoff.m4a", "Gamma - 2026-10-15 - Voice 006.m4a",
                               "Gamma - 2026-10-19 - Voice 007.m4a"]
    assert created == ["Gamma"]                                 # one new client for both of its rows
    assert result.summary() == "3 imported" and phone.copies == 3

    replug(mon, phone, at(21, 3))                               # nothing is queued twice
    assert phone.copies == 3 and len(found) == 1 and len(inbox_names(root)) == 3
    assert set(states(mon).values()) == {"queued"}
    assert mon.import_listed(picked(mon, {"Voice 005": Select("Acme", "")})).summary() == "0 imported"
    assert len(inbox_names(root)) == 3


def test_app_listing_mixes_new_imported_skipped_and_still_recording(tmp_path):
    phone = FakePhone()
    imported = put(phone, "Voice 001.m4a", at(5, 10), b"one")
    skipped = put(phone, "Voice 002.m4a", at(6, 10), b"two")
    put(phone, "Voice 003.m4a", at(10, 9), b"three")
    put(phone, "Voice 004.m4a", at(12, 9), b"four")
    writing = put(phone, "Voice 005.m4a", at(21, 2) - dt.timedelta(seconds=10), b"fiv")   # just stopped, or not
    mon, found, _toasts, root = app_monitor(tmp_path, phone)
    for known, outcome in ((imported, "ingested"), (skipped, "skipped")):
        mon.ledger.remember(known.name, phone_path=known.phone_path, size=known.size, mtime=mtime_key(known.mtime),
                            outcome=outcome, vault_name="")
    (root / "00_Inbox" / "waiting.m4a").write_bytes(b"four")    # dropped into the inbox by hand
    listed = mon.listing(at(21, 2))
    assert [(cand.rec.name, cand.status) for cand in listed] == [
        ("Voice 005.m4a", "in progress"), ("Voice 004.m4a", "queued"), ("Voice 003.m4a", "new"),
        ("Voice 002.m4a", "skipped"), ("Voice 001.m4a", "ingested")]
    assert writing.phone_path not in [key for key, cand in mon.listed.items() if cand.digest]   # never read
    assert phone.copied == ["Voice 004.m4a", "Voice 003.m4a"]

    result = mon.import_listed(picked(mon, {stem: Select("Acme", "") for stem in states(mon)}))
    assert result.imported == ["Acme - 2026-10-10 - Voice 003.m4a"]     # only the new one; the rest is ignored
    assert result.rows == {"Internal storage/Recordings/Voice Recorder/Voice 003.m4a":
                           ("imported", "Acme - 2026-10-10 - Voice 003.m4a")}
    phone.files[-1] = rec("Voice 005.m4a", at(21, 1, 59), size=5)
    phone.payloads[writing.phone_path] = b"fiver"
    later = mon.listing(at(21, 2, 1))                           # it grew: still being written
    assert later[0].status == "in progress"
    done = mon.listing(at(21, 4))
    assert (done[0].rec.name, done[0].status) == ("Voice 005.m4a", "new")


def test_app_skip_and_later_rows(tmp_path):
    phone = FakePhone()
    put(phone, "Voice 005.m4a", at(10, 9), b"five")
    put(phone, "Voice 006.m4a", at(15, 11), b"six")
    put(phone, "Voice 007.m4a", at(19, 16), b"seven")
    mon, found, _toasts, root = app_monitor(tmp_path, phone)
    mon.tick_once(at(21, 2))
    result = mon.import_listed(picked(mon, {"Voice 005": Select("Acme", ""), "Voice 006": Skip("")}))
    assert result.summary() == "1 imported, 1 skipped, 1 left for later"
    assert states(mon) == {"Voice 007": "new", "Voice 006": "skipped", "Voice 005": "queued"}
    assert mon.ledger.by_hash(sha256_file_bytes(b"seven")) is None

    replug(mon, phone, at(21, 3))                               # the one left for later comes back, alone
    assert found[-1] == ["Voice 007.m4a"] and len(found) == 2
    assert phone.copies == 3                                    # recognised by its saved hash, not copied again
    assert not list((tmp_path / "state" / "phone-tmp").glob("*.m4a"))
    result = mon.import_listed(picked(mon, {"Voice 007": Select("Acme", "")}))
    assert result.imported == ["Acme - 2026-10-19 - Voice 007.m4a"] and phone.copies == 4
    replug(mon, phone, at(21, 5))
    assert len(found) == 2


def test_app_a_failed_copy_in_the_middle_does_not_stop_the_rest(tmp_path):
    phone = FakePhone()
    put(phone, "Voice 005.m4a", at(10, 9), b"five")
    bad = put(phone, "Voice 006.m4a", at(15, 11), b"six")
    put(phone, "Voice 007.m4a", at(19, 16), b"seven")
    mon, found, _toasts, root = app_monitor(tmp_path, phone)
    mon.tick_once(at(21, 2))
    replug(mon, phone, at(21, 3))                               # copies of the first look are gone: Import reads again
    phone.fail[bad.phone_path] = "MTP read error"
    events = []
    result = mon.import_listed(picked(mon, {stem: Select("Acme", "") for stem in states(mon)}), report=events.append)
    assert result.imported == ["Acme - 2026-10-10 - Voice 005.m4a", "Acme - 2026-10-19 - Voice 007.m4a"]
    assert result.failed == [("Voice 006.m4a", "MTP read error")]
    assert result.summary() == "2 imported. 1 failed: Voice 006.m4a (MTP read error)"
    assert [(e["name"], e["state"], e["detail"]) for e in events if e["state"] == "failed"] == [
        ("Voice 006.m4a", "failed", "MTP read error")]
    assert states(mon) == {"Voice 007": "queued", "Voice 006": "new", "Voice 005": "queued"}
    del phone.fail[bad.phone_path]
    assert mon.import_listed(picked(mon, {"Voice 006": Select("Acme", "")})).imported == [
        "Acme - 2026-10-15 - Voice 006.m4a"]


def test_app_unplugging_during_the_import_keeps_what_was_copied(tmp_path):
    phone = FakePhone()
    put(phone, "Voice 005.m4a", at(10, 9), b"five")
    middle = put(phone, "Voice 006.m4a", at(15, 11), b"six")
    put(phone, "Voice 007.m4a", at(19, 16), b"seven")
    mon, found, _toasts, root = app_monitor(tmp_path, phone)
    mon.tick_once(at(21, 2))
    replug(mon, phone, at(21, 3))
    phone.unplug_on = middle.phone_path
    result = mon.import_listed(picked(mon, {stem: Select("Acme", "") for stem in states(mon)}))
    assert inbox_names(root) == ["Acme - 2026-10-10 - Voice 005.m4a"]
    assert result.failed == [("Voice 006.m4a", "device not found"), ("Voice 007.m4a", "the phone was unplugged")]
    assert phone.copied[3:] == ["Voice 005.m4a", "Voice 006.m4a"]       # no try on a phone that is gone
    assert mon.ledger.by_hash(sha256_file_bytes(b"six")) is None

    phone.unplug_on = None
    mon.tick_once(at(21, 6))                                    # the unplug is noticed: the listing is dropped
    assert mon.listed == {} and mon.link == {"usb": False, "access": "none"}
    with pytest.raises(SourceUnavailable) as gone:
        mon.listing(at(21, 6))
    assert gone.value.reason == "absent" and str(gone.value) == NOT_CONNECTED_TOAST
    phone.present = True
    mon.tick_once(at(21, 7))
    assert found[-1] == ["Voice 007.m4a", "Voice 006.m4a"]      # the two that failed are offered again


def test_app_stop_leaves_the_rest_for_later(tmp_path):
    phone = FakePhone()
    for number, payload in ((5, b"five"), (6, b"six"), (7, b"seven")):
        put(phone, f"Voice 00{number}.m4a", at(10 + number, 9), payload)
    mon, _found, _toasts, root = app_monitor(tmp_path, phone)
    mon.tick_once(at(21, 2))
    seen = []
    result = mon.import_listed(picked(mon, {stem: Select("Acme", "") for stem in states(mon)}),
                               report=seen.append, should_stop=lambda: len(seen) >= 2)
    assert result.stopped and result.summary() == "1 imported, 2 left for later"
    assert states(mon) == {"Voice 007": "new", "Voice 006": "new", "Voice 005": "queued"}
    assert not list((tmp_path / "state" / "phone-tmp").glob("*.m4a"))


def test_app_charging_only_is_said_once_and_a_storage_may_say_why(tmp_path):
    phone = FakePhone()
    put(phone, "Voice 002.m4a", at(12, 9), b"new-call")
    phone.readable = False
    phone.last_access = "locked"
    mon, found, toasts, _root = app_monitor(tmp_path, phone)
    mon.tick_once(at(21, 2))
    mon.tick_once(at(21, 2, 1))
    assert toasts == [CHARGING_TOAST] and found == []
    assert mon.link == {"usb": True, "access": "locked"}
    with pytest.raises(SourceUnavailable) as locked:
        mon.listing(at(21, 2, 2))
    assert locked.value.reason == "unreadable"
    phone.readable = True
    mon.tick_once(at(21, 3))
    assert found == [["Voice 002.m4a"]] and mon.link == {"usb": True, "access": "ready"}


def test_length_of_a_wav_file_is_read_without_pyav(tmp_path, monkeypatch):
    import sys
    import wave
    monkeypatch.setitem(sys.modules, "av", None)                # as on a system without PyAV
    path = tmp_path / "memo.wav"
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(8000)
        handle.writeframes(b"\x00\x00" * 8000 * 75)
    assert file_duration(path) == "1:15"
    (tmp_path / "broken.wav").write_bytes(b"not audio")
    assert file_duration(tmp_path / "broken.wav") == "" and file_duration(tmp_path / "memo.m4a") == ""


# ------------------------------------------------------------------ state files
def test_the_ledger_from_before_bulk_import_still_loads(tmp_path):
    path = tmp_path / "phone_imports.json"
    path.write_text(json.dumps({"seeded": True, "files": {
        "aaaa000001": {"phone_path": "Internal storage/Recordings/Voice Recorder/Voice 002.m4a", "size": 5000000,
                       "mtime": "2026-10-20T13:15:00+02:00", "imported": "2026-10-21T11:00:00+02:00",
                       "vault_name": "Globex - 2026-10-20 - Voice 002.m4a", "outcome": "ingested"},
        "bbbb000002": {"phone_path": "Internal storage/Recordings/Voice Recorder/Voice 003.m4a", "size": 3000000,
                       "mtime": "2026-10-29T11:00:00+01:00", "imported": "2026-11-04T20:00:00+01:00",
                       "vault_name": "", "outcome": "skipped"}}}, indent=2), encoding="utf-8")
    ledger = ImportLedger(path)
    assert ledger.seeded and len(ledger.files) == 2
    voice2 = PhoneRecording("Voice 002.m4a", "Internal storage/Recordings/Voice Recorder/Voice 002.m4a", 5000000,
                            dt.datetime(2026, 10, 20, 13, 15, tzinfo=TZ))
    assert ledger.matches_fast(voice2)["outcome"] == "ingested"
    ledger.remember("abc", phone_path="p", size=1, mtime="m", outcome="queued", vault_name="n.m4a")
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert set(saved) == {"seeded", "files"}                    # same shape as before
    assert set(saved["files"]["abc"]) == set(saved["files"]["aaaa000001"])


def test_two_processes_share_the_ledger_without_losing_entries(tmp_path):
    path = tmp_path / "phone_imports.json"
    companion = ImportLedger(path)
    companion.remember("aaa", phone_path="a", size=1, mtime="m", outcome="queued", vault_name="a.m4a")
    command = ImportLedger(path)                                # `vault-ingest phone list` in another process
    command.remember("bbb", phone_path="b", size=2, mtime="m", outcome="ingested", vault_name="b.m4a")
    companion.remember("ccc", phone_path="c", size=3, mtime="m", outcome="skipped", vault_name="")
    assert set(ImportLedger(path).files) == {"aaa", "bbb", "ccc"}
    assert not command.by_hash("ccc") and command.refresh() and command.by_hash("ccc")


def test_seen_hashes_survive_a_restart_and_follow_size_and_time(tmp_path):
    path = tmp_path / "state" / "phone_seen.json"
    recording = rec("Voice 002.m4a", at(20, 13), size=4)
    cache = SeenCache(path)
    assert cache.get(recording) is None
    cache.put(recording, "abc", "1:00")
    assert SeenCache(path).get(recording) == ("abc", "1:00")
    assert SeenCache(path).get(rec("Voice 002.m4a", at(20, 13), size=5)) is None      # recorded over: read it again
    path.write_text("not json", encoding="utf-8")
    assert SeenCache(path).get(recording) is None
    assert SeenCache().get(recording) is None                   # no file: memory only


def test_old_local_copies_are_removed_at_start(tmp_path):
    import os
    phone = FakePhone()
    mon, _toasts, _root = monitor(tmp_path, phone, no_picker)
    mon.temp_dir.mkdir(parents=True)
    stale, fresh, other = mon.temp_dir / "old.m4a", mon.temp_dir / "new.m4a", mon.temp_dir / "notes.txt"
    for path in (stale, fresh, other):
        path.write_bytes(b"x")
    long_ago = dt.datetime.now().timestamp() - 7200
    os.utime(stale, (long_ago, long_ago))
    os.utime(other, (long_ago, long_ago))
    mon._clear_stale_temp()
    assert not stale.exists() and fresh.exists() and other.exists()


def test_phone_list_prints_every_recording_with_its_status():
    from vault_ingest.cli import phone_lines
    from vault_ingest.phone import Candidate
    local = dt.datetime(2026, 12, 18, 14, 5).astimezone()
    found = [Candidate(rec("Voice 007.m4a", local), "new"),
             Candidate(rec("Voice 006.m4a", local - dt.timedelta(days=2)), "ingested",
                       vault_name="Globex - 2026-12-16 - Voice 006.m4a", length="58:44"),
             Candidate(rec("Voice 004.m4a", local - dt.timedelta(days=9)), "unreadable", error="timed out")]
    lines = phone_lines(found, "My Phone", "Internal storage/Recordings/Voice Recorder")
    assert lines[0] == "My Phone · Internal storage/Recordings/Voice Recorder · 3 recordings"
    assert lines[2] == "2026-12-18 14:05      1:00  Voice 007.m4a  new"
    assert lines[3] == "2026-12-16 14:05     58:44  Voice 006.m4a  ingested    Globex - 2026-12-16 - Voice 006.m4a"
    assert lines[4].endswith("unreadable  timed out")
    assert lines[-1] == "1 new, 1 ingested, 1 unreadable"
    assert phone_lines([], "Phone", "Recordings") == ["Phone · Recordings · 0 recordings"]


def test_the_phone_commands_are_on_the_command_line(capsys, monkeypatch, vault):
    from vault_ingest import cli, desktop
    monkeypatch.setattr(desktop, "IS_WINDOWS", False)
    assert cli.main(["--vault", str(vault), "phone", "list"]) == 1
    assert "not available on this system" in capsys.readouterr().out


class FakeShellPhone(FakePhone):
    """What `phone_mtp.ShellPhone` is replaced with: one ingested recording and one new one."""

    def __init__(self, *_config):
        super().__init__()
        put(self, "Voice 001.m4a", at(5, 10), b"same-audio")
        put(self, "Voice 002.m4a", at(12, 9), b"new-call")


class FakeClock:
    """`time` for the command line: sleeping only moves the clock."""

    def __init__(self, on_sleep=None):
        self.now = 1000.0
        self.on_sleep = on_sleep

    def time(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds
        if self.on_sleep is not None:
            self.on_sleep()


def phone_command(monkeypatch, tmp_path, phone_class=FakeShellPhone, clock=None):
    """The `phone` commands as on Windows, with a fake phone and the tool's state folder in tmp_path."""
    from vault_ingest import cli, desktop, phone_mtp, watcher_meetings
    monkeypatch.setattr(desktop, "IS_WINDOWS", True)
    monkeypatch.setattr(phone_mtp, "ShellPhone", phone_class)
    monkeypatch.setenv("VAULT_INGEST_HOME", str(tmp_path))
    monkeypatch.setattr(cli, "time", clock or FakeClock())
    monkeypatch.setattr(watcher_meetings, "load_config",
                        lambda _path=None: watcher_meetings.CompanionConfig(rules=[], phone_device_name="Phone"))
    return cli


def test_phone_list_command_reads_the_phone_and_queues_nothing(capsys, monkeypatch, tmp_path, vault):
    cli = phone_command(monkeypatch, tmp_path)
    (vault / "_System" / "audio").mkdir(parents=True)
    (vault / "_System" / "audio" / "Acme - 2026-10-05 - Kickoff.m4a").write_bytes(b"same-audio")
    assert cli.main(["--vault", str(vault), "phone", "list"]) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[0] == "Phone · Internal storage/Recordings/Voice Recorder · 2 recordings"
    assert out[2].endswith("Voice 002.m4a  new")
    assert out[3].endswith("Voice 001.m4a  ingested    Acme - 2026-10-05 - Kickoff.m4a")
    assert out[-1] == "1 new, 1 ingested"
    assert [p.name for p in (vault / "00_Inbox").iterdir()] == []           # listing imports nothing
    ledger = ImportLedger(tmp_path / "state" / "phone_imports.json")
    assert [entry["outcome"] for entry in ledger.files.values()] == ["ingested"]
    assert not list((tmp_path / "state" / "phone-tmp").glob("*.m4a"))

    class Unplugged(FakeShellPhone):
        def usb_present(self) -> bool:
            return False

    cli = phone_command(monkeypatch, tmp_path, Unplugged)
    assert cli.main(["--vault", str(vault), "phone", "list"]) == 1
    assert capsys.readouterr().out.strip() == NOT_CONNECTED_TOAST


def test_phone_import_command_hands_over_to_a_running_companion(capsys, monkeypatch, tmp_path, vault):
    request = tmp_path / "state" / "phone-import.request"
    seen = []

    def companion_takes_it():
        if request.exists():
            seen.append(request.read_text(encoding="utf-8"))
            request.unlink()

    cli = phone_command(monkeypatch, tmp_path, clock=FakeClock(companion_takes_it))
    monkeypatch.setattr(cli, "companion_running", lambda _settings: True)
    assert cli.main(["--vault", str(vault), "phone", "import"]) == 0
    assert seen == ["open\n"]
    assert "opening the list" in capsys.readouterr().out

    cli = phone_command(monkeypatch, tmp_path)                  # a companion that never answers
    monkeypatch.setattr(cli, "companion_running", lambda _settings: True)
    assert cli.main(["--vault", str(vault), "phone", "import"]) == 1
    assert not request.exists()                                 # no stale request is left behind
    assert "did not answer" in capsys.readouterr().out


def test_a_running_companion_is_recognised_by_its_lock(tmp_path, settings, monkeypatch):
    import os
    from vault_ingest import cli
    lock = settings.system / "companion.lock"
    assert not cli.companion_running(settings)                  # no lock file
    lock.write_text(f"{os.getpid()}\n", encoding="utf-8")
    assert not cli.companion_running(settings)                  # this process is not the companion
    lock.write_text("999999999\n", encoding="utf-8")
    assert not cli.companion_running(settings)                  # nobody has that pid

    class Proc:
        def __init__(self, _pid):
            pass

        def cmdline(self):
            return ["C:\\vault-ingest\\.venv\\Scripts\\pythonw.exe", "-m", "vault_ingest", "companion"]

    import psutil
    lock.write_text("4242\n", encoding="utf-8")
    monkeypatch.setattr(cli, "_pid_alive", lambda pid: pid == 4242)
    monkeypatch.setattr(psutil, "Process", Proc)
    assert cli.companion_running(settings)


# ------------------------------------------------------------------ odd dates and a changed time zone
@pytest.mark.parametrize("when", [dt.datetime(1601, 1, 1), dt.datetime(1899, 12, 30), dt.datetime(1970, 1, 1),
                                  dt.datetime(1970, 1, 1, tzinfo=dt.timezone.utc), dt.datetime(1601, 1, 1, tzinfo=dt.timezone.utc)])
def test_a_file_without_a_real_date_does_not_break_the_list(when):
    # Windows cannot turn these into local time (OSError); a phone reports them for a file with no date
    from vault_ingest.phone import candidate_recordings, mtime_key
    from vault_ingest.phone_mtp import _local_mtime
    from vault_ingest.sessions import aware, parse_iso

    good = rec("Voice 002.m4a", at(20, 13, 15), size=4)
    odd = rec("Voice 001.m4a", _local_mtime(when), size=4)
    assert [r.name for r in candidate_recordings([odd, good])] == ["Voice 002.m4a", "Voice 001.m4a"]
    assert aware(when).tzinfo is not None and parse_iso(mtime_key(when)) == aware(when)


def test_a_folder_file_from_1601_is_listed():
    from vault_ingest.sessions import from_timestamp
    assert from_timestamp(-11644473600).year in (1600, 1601)
    assert from_timestamp(0) == dt.datetime(1970, 1, 1, tzinfo=dt.timezone.utc)
    assert from_timestamp(1_790_000_000) == dt.datetime.fromtimestamp(1_790_000_000, dt.timezone.utc)


def test_the_ledger_matches_after_the_time_zone_changed(tmp_path):
    ledger = ImportLedger(tmp_path / "phone_imports.json")
    recording = rec("Voice 002.m4a", dt.datetime(2026, 10, 20, 11, 15, tzinfo=dt.timezone.utc), size=4)
    for stamp, known in (("2026-10-20T13:15:00+02:00", True), ("2026-10-20T04:15:00-07:00", True),
                         ("2026-10-20T13:15:01+02:00", False), ("2026-10-20T13:15:00", False), ("m", False)):
        ledger.files.clear()
        ledger.files["h"] = {"phone_path": recording.phone_path, "size": 4, "mtime": stamp, "outcome": "ingested"}
        assert bool(ledger.matches_fast(recording)) is known, stamp
