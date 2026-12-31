"""A folder and picked files as import sources: listed and imported like the phone, never written to."""
import datetime as dt
import os
from pathlib import Path

import pytest

from vault_ingest.import_sources import (FILE_EXTENSIONS, FOLDER_EXTENSIONS, FilesSource, FolderSource, child_folders,
                                         mounted_phones, suggest_folders)
from vault_ingest.phone import BulkRow, ImportLedger, PhoneMonitor, PhoneRecording, SeenCache, SourceUnavailable
from vault_ingest.phone_mtp import usb_id_from_path
from vault_ingest.picker import Select, Skip
from vault_ingest.vault import sha256_file

LONG_AGO = dt.datetime(2026, 10, 20, 13, 15).astimezone()
NOW = dt.datetime(2026, 10, 21, 9, 0).astimezone()


def write(path: Path, payload: bytes, when: dt.datetime = LONG_AGO) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)
    os.utime(path, (when.timestamp(), when.timestamp()))
    return path


def snapshot(folder: Path) -> dict:
    """Everything that could change if a source were written to."""
    return {str(p.relative_to(folder)): (p.stat().st_size, p.stat().st_mtime_ns, p.read_bytes() if p.is_file() else b"")
            for p in sorted(folder.rglob("*"))}


@pytest.fixture
def places(tmp_path):
    root = tmp_path / "vault"
    (root / "_System" / "audio").mkdir(parents=True)
    (root / "00_Inbox" / "_needs-review").mkdir(parents=True)
    (root / "Clients").mkdir()
    return root


def reader(tmp_path, root: Path, storage, **options) -> PhoneMonitor:
    """A monitor as the Import screen's service builds it: every source shares the ledger and the seen hashes."""
    state = tmp_path / "state"
    options.setdefault("extensions", FOLDER_EXTENSIONS)
    return PhoneMonitor(storage, ImportLedger(state / "phone_imports.json"), root / "00_Inbox",
                        root / "00_Inbox" / "_needs-review", root / "_System" / "audio", root / "Clients",
                        root / "_System" / "ingest-log.json", state / "phone-tmp", settle_seconds=10,
                        seen=SeenCache(state / "phone_seen.json"), calls=True, create_client=lambda a: a.name,
                        **options)


def rows(mon: PhoneMonitor, actions: dict) -> dict[str, BulkRow]:
    """What the Import screen sends for recordings of the listing, by file name; the title rides on the action."""
    return {key: BulkRow(key, cand.rec.name, cand.rec.mtime, action=actions[cand.rec.name],
                         title=getattr(actions[cand.rec.name], "title", ""))
            for key, cand in mon.listed.items() if cand.rec.name in actions}


def inbox(root: Path) -> list[str]:
    return sorted(p.name for p in (root / "00_Inbox").iterdir() if p.is_file())


# ------------------------------------------------------------------ the folder reader
def test_a_folder_lists_its_own_files_only(tmp_path):
    folder = tmp_path / "Recordings"
    memo = write(folder / "Voice 001.m4a", b"one")
    write(folder / "notes.txt", b"text")
    write(folder / ".hidden.m4a", b"x")
    write(folder / "empty.m4a", b"")
    write(folder / "Older" / "Voice 000.m4a", b"zero")           # subfolders are not searched
    source = FolderSource(folder)
    assert source.usb_present() and source.storage_readable() and source.last_access == "ready"
    listed = source.list_recordings()
    assert sorted(rec.name for rec in listed) == ["Voice 001.m4a", "notes.txt"]
    rec = next(r for r in listed if r.name == "Voice 001.m4a")
    assert rec == PhoneRecording("Voice 001.m4a", str(memo), 3, LONG_AGO) and rec.mtime.tzinfo is not None
    assert source.local_path(rec) == memo
    source.copy_recording(rec, tmp_path / "out" / "copy.m4a")
    assert (tmp_path / "out" / "copy.m4a").read_bytes() == b"one"

    gone = FolderSource(tmp_path / "unmounted")
    assert not gone.usb_present() and not gone.storage_readable() and gone.last_access == "none"
    a_file = FolderSource(memo)
    assert not a_file.usb_present()


def test_a_short_copy_is_an_error(tmp_path):
    folder = tmp_path / "Recordings"
    memo = write(folder / "Voice 001.m4a", b"one")
    stale = PhoneRecording("Voice 001.m4a", str(memo), 99, LONG_AGO)       # the file changed since it was listed
    with pytest.raises(RuntimeError, match="expected 99"):
        FolderSource(folder).copy_recording(stale, tmp_path / "copy.m4a")


def test_a_folder_is_listed_with_states_and_imported_without_being_touched(tmp_path, places):
    folder = tmp_path / "Call"                                   # a folder the user picked is taken as it is
    write(folder / "Voice 001.m4a", b"one", LONG_AGO - dt.timedelta(days=3))
    write(folder / "Voice 002.wav", b"two", LONG_AGO - dt.timedelta(days=2))
    write(folder / "meeting 2026-10-05.mp4", b"video", LONG_AGO)
    write(folder / "Voice 004.m4a", b"four", NOW - dt.timedelta(seconds=3))     # still being written
    write(folder / "readme.txt", b"text")
    write(places / "_System" / "audio" / "Acme - 2026-10-17 - Call.m4a", b"one")
    before = snapshot(folder)
    mon = reader(tmp_path, places, FolderSource(folder))
    listed = mon.listing(NOW)
    assert [(c.rec.name, c.status) for c in listed] == [
        ("Voice 004.m4a", "in progress"), ("meeting 2026-10-05.mp4", "new"), ("Voice 002.wav", "new"),
        ("Voice 001.m4a", "ingested")]
    assert not (tmp_path / "state" / "phone-tmp").exists()       # hashed where they are: no copy to list them
    events = []
    result = mon.import_listed(rows(mon, {"meeting 2026-10-05.mp4": Select("Acme", ""),
                                         "Voice 002.wav": Skip("")}), report=events.append)
    assert result.summary() == "1 imported, 1 skipped"
    assert inbox(places) == ["Acme - 2026-10-05 - meeting 2026-10-05.mp4"]
    assert (places / "00_Inbox" / "Acme - 2026-10-05 - meeting 2026-10-05.mp4").read_bytes() == b"video"
    assert [e["state"] for e in events] == ["copying", "imported"]
    assert not list((tmp_path / "state" / "phone-tmp").iterdir())
    assert snapshot(folder) == before                            # nothing renamed, deleted or rewritten

    again = reader(tmp_path, places, FolderSource(folder))       # the folder opened again, e.g. after a restart
    assert [(c.rec.name, c.status) for c in again.listing(NOW + dt.timedelta(minutes=5))] == [
        ("Voice 004.m4a", "new"), ("meeting 2026-10-05.mp4", "queued"), ("Voice 002.wav", "skipped"),
        ("Voice 001.m4a", "ingested")]
    summary = again.import_listed(rows(again, {"meeting 2026-10-05.mp4": Select("Acme", "")})).summary()
    assert summary == "0 imported, 1 left for later"             # Voice 004 is new now and was not chosen
    assert len(inbox(places)) == 1 and snapshot(folder) == before


def test_a_folder_that_went_away_says_so(tmp_path, places):
    mon = reader(tmp_path, places, FolderSource(tmp_path / "card"))
    with pytest.raises(SourceUnavailable) as gone:
        mon.listing(NOW)
    assert gone.value.reason == "absent"


def test_a_file_that_cannot_be_read_does_not_hide_the_others(tmp_path, places, monkeypatch):
    folder = tmp_path / "Recordings"
    write(folder / "Voice 001.m4a", b"one")
    bad = write(folder / "Voice 002.m4a", b"two", LONG_AGO + dt.timedelta(hours=1))
    from vault_ingest import phone
    real = phone.sha256_file

    def flaky(path):
        if Path(path) == bad:
            raise OSError("Input/output error")
        return real(path)

    monkeypatch.setattr(phone, "sha256_file", flaky)
    mon = reader(tmp_path, places, FolderSource(folder))
    listed = mon.listing(NOW)
    assert [(c.rec.name, c.status, c.error) for c in listed] == [
        ("Voice 002.m4a", "unreadable", "Input/output error"), ("Voice 001.m4a", "new", "")]


# ------------------------------------------------------------------ one ledger for every source
class Phone:
    """A phone holding one recording, for the test below."""

    def __init__(self, payload: bytes):
        self.payload = payload
        self.rec = PhoneRecording("Voice 009.m4a", "Internal storage/Recordings/Voice Recorder/Voice 009.m4a",
                                  len(payload), LONG_AGO, "00:01:00")
        self.copies = 0

    def usb_present(self) -> bool:
        return True

    def storage_readable(self) -> bool:
        return True

    def list_recordings(self):
        return [self.rec]

    def copy_recording(self, rec, dest: Path) -> None:
        self.copies += 1
        dest.write_bytes(self.payload)


def test_the_same_recording_through_two_sources_is_recognised_by_its_hash(tmp_path, places):
    synced = tmp_path / "Synced"
    write(synced / "renamed on the way.m4a", b"the same call", LONG_AGO + dt.timedelta(hours=1))
    picked = write(tmp_path / "Downloads" / "copy (1).m4a", b"the same call", NOW - dt.timedelta(hours=1))
    phone_mon = reader(tmp_path, places, Phone(b"the same call"), on_new=lambda new: None)
    folder_mon = reader(tmp_path, places, FolderSource(synced))
    files_mon = reader(tmp_path, places, FilesSource([picked]), extensions=FILE_EXTENSIONS)

    assert [c.status for c in folder_mon.listing(NOW)] == ["new"]          # first seen in the synced folder
    result = folder_mon.import_listed(rows(folder_mon, {"renamed on the way.m4a": Select("Acme", "Kickoff")}))
    assert result.imported == ["Acme - 2026-10-20 - Kickoff.m4a"]

    found = []
    phone_mon.on_new = found.append
    phone_mon.tick_once(NOW)                                     # then the phone is plugged in
    assert found == [] and [c.status for c in phone_mon.listed.values()] == ["queued"]
    assert [c.vault_name for c in phone_mon.listed.values()] == ["Acme - 2026-10-20 - Kickoff.m4a"]
    assert [(c.status, c.vault_name) for c in files_mon.listing(NOW)] == [("queued", "Acme - 2026-10-20 - Kickoff.m4a")]
    assert inbox(places) == ["Acme - 2026-10-20 - Kickoff.m4a"]
    ledger = ImportLedger(tmp_path / "state" / "phone_imports.json")
    assert list(ledger.files) == [sha256_file(picked)] and ledger.files[sha256_file(picked)]["outcome"] == "queued"

    # a listing that is out of date: the hash is checked again when the file is copied
    late = reader(tmp_path, places, FilesSource([write(tmp_path / "Downloads" / "late.m4a", b"late call")]),
                  extensions=FILE_EXTENSIONS)
    assert [c.status for c in late.listing(NOW)] == ["new"]
    write(places / "00_Inbox" / "Acme - 2026-10-20 - Dropped by hand.m4a", b"late call")
    result = late.import_listed(rows(late, {"late.m4a": Select("Acme", "")}))
    assert result.summary() == "0 imported, 1 already in the vault"
    assert result.rows[str(tmp_path / "Downloads" / "late.m4a")] == ("already", "Acme - 2026-10-20 - Dropped by hand.m4a")
    assert len(inbox(places)) == 2


# ------------------------------------------------------------------ picked or dropped files
def test_picked_files_take_recordings_and_transcripts_and_refuse_the_rest(tmp_path, places):
    memo = write(tmp_path / "a" / "Voice 001.m4a", b"one")
    text = write(tmp_path / "b" / "Acme - 2026-09-30 - Kickoff.txt", b"[00:00:01] Jane: hello")
    source = FilesSource()
    refused = source.add([str(memo), str(text), str(tmp_path / "a" / "missing.m4a"), str(tmp_path / "a"),
                          str(write(tmp_path / "a" / "photo.jpg", b"x")), str(memo)])
    assert refused == ["missing.m4a", "a", "photo.jpg"] and source.paths == [memo, text]
    mon = reader(tmp_path, places, source, extensions=FILE_EXTENSIONS)
    mon.tracker.settle_seconds = 0.0                             # a file picked a second after it was saved is fine
    write(memo, b"one", NOW)
    assert [(c.rec.name, c.status) for c in mon.listing(NOW)] == [
        ("Voice 001.m4a", "new"), ("Acme - 2026-09-30 - Kickoff.txt", "new")]
    result = mon.import_listed(rows(mon, {"Acme - 2026-09-30 - Kickoff.txt": Select("Acme", "Kickoff")}))
    assert result.imported == ["Acme - 2026-09-30 - Kickoff.txt"] and memo.read_bytes() == b"one"
    source.remove([str(memo)])
    assert [rec.name for rec in source.list_recordings()] == ["Acme - 2026-09-30 - Kickoff.txt"]
    text.unlink()                                                # deleted after it was picked: it leaves the list
    assert source.list_recordings() == []


# ------------------------------------------------------------------ finding the recordings folder
def test_recorder_folders_are_suggested_in_the_devices_own_spelling():
    tree = {"": ["Internal storage", "SD card"], "Internal storage": ["DCIM", "recordings", "Music"],
            "Internal storage/recordings": ["Voice Recorder", "Call"], "SD card": ["Sounds"]}

    def children(parts):
        return tree.get("/".join(parts))

    assert suggest_folders(children) == ["Internal storage/recordings/Voice Recorder", "Internal storage/recordings",
                                         "SD card/Sounds"]
    assert suggest_folders(lambda parts: None) == []


@pytest.mark.skipif(os.name == "nt", reason="GVFS phone mounts are Linux-only and Windows forbids ':' in folder names")
def test_a_phone_mounted_by_the_linux_desktop_is_offered_as_folders(tmp_path):
    gvfs = tmp_path / "gvfs"
    mount = gvfs / "mtp:host=SAMSUNG_SAMSUNG_Android_R58N12ABCDE"
    (mount / "Internal storage" / "Recordings" / "Voice Recorder").mkdir(parents=True)
    (mount / "Internal storage" / "DCIM").mkdir()
    (gvfs / "smb-share:server=nas,share=media").mkdir()          # other mounts are not phones
    assert child_folders(mount) == ["Internal storage"] and child_folders(tmp_path / "nope") is None
    [phone] = mounted_phones(gvfs)
    assert phone["name"] == "SAMSUNG_SAMSUNG_Android_R58N12ABCDE" and phone["path"] == str(mount)
    assert phone["folders"] == [str(mount / "Internal storage" / "Recordings" / "Voice Recorder"),
                                str(mount / "Internal storage" / "Recordings")]
    assert mounted_phones(tmp_path / "no-gvfs") == []


def test_usb_id_is_read_from_the_path_windows_gives_a_portable_device():
    path = (r"::{20D04FE0-3AEA-1069-A2D8-08002B30309D}\\\?\usb#vid_04e8&pid_6860&ms_comp_mtp&samsung_android"
            r"#6&1a2b3c4d&0&0000#{6ac27878-a6fa-4155-ba85-f98f491d4f33}")
    assert usb_id_from_path(path) == r"USB\VID_04E8&PID_6860"
    assert usb_id_from_path("C:\\") == "" and usb_id_from_path("") == ""
