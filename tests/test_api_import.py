"""The Import screen's API: sources, listings, the import job, the row picker and the phone settings.
A fake phone, temp folders; the worker's rounds are run by hand (`work_once`) except where the thread is the point."""
import asyncio
import dataclasses
import datetime as dt
import json
import os
import time
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from test_phone import FakePhone, at, put
from vault_ingest import api_import, desktop
from vault_ingest.api_import import ImportService, phone_steps, suggest
from vault_ingest.app import Engine
from vault_ingest.clients import ClientInfo
from vault_ingest.config import PROJECT_DIR
from vault_ingest.server import make_app
from vault_ingest.watcher_meetings import load_config

TOKEN = "test-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
OLD = dt.datetime(2026, 10, 20, 13, 15).astimezone()
PHONE_FOLDER = "Internal storage/Recordings/Voice Recorder"


@pytest.fixture
def engine(vault, settings, tmp_path, monkeypatch):
    for key in ("PHONE_DEVICE_NAME", "PHONE_USB_ID", "PHONE_FOLDER", "PHONE_ENABLED"):
        monkeypatch.delenv(key, raising=False)
    cfg = dataclasses.replace(load_config(PROJECT_DIR / "companion.toml"), screenshot_folder=vault / "nope")
    return Engine(settings, cfg, data_dir=tmp_path / "home", env_file=tmp_path / "home" / ".env")


@pytest.fixture
def client(engine):
    return TestClient(make_app(engine, TOKEN), base_url="http://127.0.0.1")


@pytest.fixture
def service(engine, client) -> ImportService:
    return engine.importer


class Recorder:
    """Every event the engine publishes, in order."""

    def __init__(self, engine):
        self.events: list[tuple[str, dict]] = []
        engine.events.publish = lambda event, data: self.events.append((event, json.loads(json.dumps(data))))

    def names(self) -> list[str]:
        return [name for name, _data in self.events]

    def last(self, name: str) -> dict:
        return next(data for event, data in reversed(self.events) if event == name)


@pytest.fixture
def events(engine):
    return Recorder(engine)


@pytest.fixture
def phone(service, events) -> FakePhone:
    """A phone that is chosen and plugged in, read through the service's own reader."""
    fake = FakePhone()
    service.phone_factory = lambda *_config: fake
    service.phone_supported = service.configured = service.enabled = True
    service.cfg.phone_device_name = "Test phone"
    service._open_phone()
    return fake


def audio(path: Path, payload: bytes, when: dt.datetime = OLD) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)
    os.utime(path, (when.timestamp(), when.timestamp()))
    return path


def post(client, path: str, body: dict | None = None):
    return client.post(path, json=body or {}, headers=AUTH)


def listed(client, service, source) -> dict:
    """Ask for a list, let the worker do one round, read the result."""
    started = post(client, "/import/list", {"source": source})
    assert started.status_code == 200 and started.json()["state"] == "scanning"
    service.work_once()
    return client.get("/import/list", params={"source": started.json()["source"]}, headers=AUTH).json()


def inbox(vault: Path) -> list[str]:
    return sorted(p.name for p in (vault / "00_Inbox").iterdir() if p.is_file())


# ------------------------------------------------------------------ access
def test_every_import_route_needs_the_token(client):
    for path in ("/import/sources", "/import/list?source=files", "/import/job", "/phone", "/phone/devices",
                 "/phone/folders"):
        assert client.get(path).status_code == 401
        assert client.get(f"{path}{'&' if '?' in path else '?'}token={TOKEN}").status_code == 401
    for path in ("/import/list", "/import/files", "/import/folders", "/import/run", "/import/stop",
                 "/import/picker/open", "/import/picker/event"):
        assert client.post(path, json={}).status_code == 401
    assert client.patch("/phone", json={"folder": "x"}).status_code == 401


# ------------------------------------------------------------------ pure pieces
def test_client_and_title_are_read_from_a_file_name():
    clients = [ClientInfo("Acme", ["ACME d.o.o."]), ClientInfo("Globex", [])]
    assert suggest("Acme - 2026-09-30 - Kickoff", clients) == ("Acme", "Kickoff")
    assert suggest("Nobody - 2026-09-30 - Kickoff", clients) == (None, "Kickoff")
    assert suggest("Unsorted - 2026-09-30 - Notes", clients) == ("Unsorted", "Notes")
    assert suggest("acme d.o.o. pricing call", clients) == ("Acme", "acme d.o.o. pricing call")
    assert suggest("Globex_2026-10-01", clients) == ("Globex", "Globex_2026-10-01")
    assert suggest("Globexpo fair", clients) == (None, "Globexpo fair")          # a longer word, not the client
    assert suggest("Voice 014", clients) == (None, "Voice 014")


def test_the_steps_tick_as_the_phone_lets_the_pc_in():
    def states(*args) -> list[str]:
        return [step["state"] for step in phone_steps(*args)]

    assert [step["id"] for step in phone_steps(True, True, False, "none")] == ["plug", "unlock", "transfer", "folder"]
    assert states(True, True, False, "none") == ["current", "todo", "todo", "todo"]
    assert states(True, True, True, "none") == ["done", "current", "todo", "todo"]         # charging only
    assert states(True, True, True, "locked") == ["done", "current", "done", "todo"]       # file transfer, locked
    assert states(True, True, True, "no_folder") == ["done", "done", "done", "current"]
    assert states(True, True, True, "ready") == ["done"] * 4
    assert states(True, False, True, "ready") == ["current", "todo", "todo", "todo"]       # no phone chosen yet
    assert states(False, True, True, "ready") == ["current", "todo", "todo", "todo"]


# ------------------------------------------------------------------ what the screen can read from
def test_sources_on_a_system_without_usb_import(client, service, tmp_path, monkeypatch):
    monkeypatch.setattr(desktop, "IS_WINDOWS", False)
    monkeypatch.setattr(service, "phone_supported", False)   # decided when the service started, on the real system
    gvfs = tmp_path / "gvfs" / ("mtp-host=Phone_1234" if os.name == "nt" else "mtp:host=Phone_1234")   # no ":" on Windows
    (gvfs / "Internal storage" / "Recordings").mkdir(parents=True)
    monkeypatch.setattr(api_import, "mounted_phones", lambda: [
        {"name": "Phone_1234", "path": str(gvfs), "folders": [str(gvfs / "Internal storage" / "Recordings")]}])
    data = client.get("/import/sources", headers=AUTH).json()
    assert set(data) == {"os", "phone", "folders", "mounted", "extensions", "job"}
    assert data["phone"]["supported"] is False and data["phone"]["configured"] is False
    assert data["phone"]["device"] is None and data["phone"]["usb"] is False and data["job"] is None
    assert data["folders"] == [] and data["mounted"][0]["folders"] == [str(gvfs / "Internal storage" / "Recordings")]
    assert ".m4a" in data["extensions"]["phone"] and ".mp4" in data["extensions"]["folder"]
    assert ".txt" in data["extensions"]["files"] and ".txt" not in data["extensions"]["folder"]
    assert post(client, "/import/list", {"source": "phone"}).status_code == 404         # no phone is set up
    assert client.get("/import/list?source=phone", headers=AUTH).status_code == 404


@pytest.mark.parametrize("source", [None, "", "usb", {"kind": "folder"}, {"kind": "folder", "path": "relative/dir"},
                                    {"kind": "folder", "path": "bad\x00path"}, "folder:", ["phone"]])
def test_a_source_must_be_named_properly(client, source):
    assert post(client, "/import/list", {"source": source}).status_code == 400
    assert client.post("/import/list", content="not json", headers=AUTH).status_code == 400


# ------------------------------------------------------------------ a folder
def test_a_folder_is_listed_imported_and_remembered(client, service, events, vault, tmp_path):
    folder = tmp_path / "Synced recordings"
    audio(folder / "Voice 001.m4a", b"one", OLD - dt.timedelta(days=2))
    audio(folder / "Acme - 2026-10-18 - Pricing.m4a", b"two", OLD - dt.timedelta(days=1))
    audio(folder / "Voice 003.m4a", b"three", OLD)
    audio(folder / "notes.txt", b"not a recording")
    audio(vault / "_System" / "audio" / "Acme - 2026-10-18 - Kickoff.m4a", b"one")
    before = {p.name: (p.stat().st_mtime_ns, p.read_bytes()) for p in folder.iterdir()}

    view = listed(client, service, {"kind": "folder", "path": str(folder)})
    assert view["source"] == f"folder:{folder}" and view["state"] == "ready" and view["message"] is None
    assert view["counts"] == {"new": 2, "imported": 1}
    rows = {row["name"]: row for row in view["rows"]}
    assert list(rows) == ["Voice 003.m4a", "Acme - 2026-10-18 - Pricing.m4a", "Voice 001.m4a"]       # newest first
    assert rows["Voice 003.m4a"] == {
        "key": str(folder / "Voice 003.m4a"), "name": "Voice 003.m4a", "recorded": OLD.isoformat(timespec="seconds"),
        "day": "2026-10-20", "length": "", "size": 5, "state": "new", "vault_name": "", "error": "",
        "client": None, "title": "Voice 003"}
    assert (rows["Acme - 2026-10-18 - Pricing.m4a"]["client"], rows["Acme - 2026-10-18 - Pricing.m4a"]["title"]) == \
        ("Acme", "Pricing")
    assert rows["Voice 001.m4a"]["state"] == "imported"
    assert rows["Voice 001.m4a"]["vault_name"] == "Acme - 2026-10-18 - Kickoff.m4a"
    assert "import.list" in events.names() and events.last("import.list")["counts"] == {"new": 2, "imported": 1}
    assert events.names().count("import.scan") == 3              # every file had to be read once to know it
    assert events.last("import.scan") == {"source": view["source"], "done": 2, "total": 3, "name": "Voice 001.m4a"}

    job = post(client, "/import/run", {"source": view["source"], "rows": [
        {"key": rows["Acme - 2026-10-18 - Pricing.m4a"]["key"], "action": "import", "client": "Acme"},
        {"key": rows["Voice 003.m4a"]["key"], "action": "import", "client": "Unsorted", "title": "Workshop"},
        {"key": rows["Voice 001.m4a"]["key"], "action": "import", "client": "Acme"}]}).json()      # already imported
    assert job["state"] == "running" and job["total"] == 2 and job["done"] == 0
    assert set(job["rows"].values().__iter__().__next__()) == {"state", "detail"}
    assert client.get("/import/job", headers=AUTH).json()["state"] == "running"
    busy = post(client, "/import/run", {"source": view["source"], "rows": [
        {"key": rows["Voice 003.m4a"]["key"], "action": "skip"}]})
    assert busy.status_code == 409 and "already running" in busy.json()["error"]
    service.work_once()

    done = client.get("/import/job", headers=AUTH).json()
    assert done["state"] == "done" and done["done"] == 2 and done["current"] is None
    assert done["summary"] == {"imported": ["Acme - 2026-10-18 - Pricing.m4a", "Unsorted - 2026-10-20 - Workshop.m4a"],
                               "skipped": 0, "later": 0, "already": 0, "stopped": False, "failed": [],
                               "text": "2 imported"}
    assert inbox(vault) == ["Acme - 2026-10-18 - Pricing.m4a", "Unsorted - 2026-10-20 - Workshop.m4a"]
    progress = [(data["name"], data["state"], data["index"], data["total"]) for name, data in events.events
                if name == "import.progress"]
    assert progress == [("Acme - 2026-10-18 - Pricing.m4a", "copying", 1, 2),         # oldest first
                        ("Acme - 2026-10-18 - Pricing.m4a", "imported", 1, 2),
                        ("Voice 003.m4a", "copying", 2, 2), ("Voice 003.m4a", "imported", 2, 2)]
    assert events.last("import.done")["summary"]["text"] == "2 imported"
    after = client.get("/import/list", params={"source": view["source"]}, headers=AUTH).json()
    assert after["counts"] == {"queued": 2, "imported": 1}       # the list follows without a new scan
    assert {p.name: (p.stat().st_mtime_ns, p.read_bytes()) for p in folder.iterdir()} == before
    assert not list((service.state_dir / "phone-tmp").glob("*"))

    # opened again later: nothing is offered or queued twice
    again = listed(client, service, f"folder:{folder}")
    assert again["counts"] == {"queued": 2, "imported": 1} and len(inbox(vault)) == 2
    sources = client.get("/import/sources", headers=AUTH).json()
    assert sources["folders"] == [{"source": f"folder:{folder}", "path": str(folder), "name": "Synced recordings",
                                   "there": True}]
    assert sources["job"]["state"] == "done"
    forgotten = post(client, "/import/folders", {"forget": str(folder)})
    assert forgotten.status_code == 200 and forgotten.json()["folders"] == []
    assert post(client, "/import/folders", {"forget": "not absolute"}).status_code == 400


def test_a_folder_that_is_not_there_says_so(client, service, tmp_path):
    view = listed(client, service, {"kind": "folder", "path": str(tmp_path / "unplugged card")})
    assert view["state"] == "unavailable" and view["reason"] == "absent" and view["rows"] == []
    assert view["message"].startswith("This folder is not there right now")
    refused = post(client, "/import/run", {"source": view["source"], "rows": [{"key": "x", "action": "skip"}]})
    assert refused.status_code == 409 and refused.json()["error"] == "list the source first"


def test_import_rows_are_checked_before_anything_is_copied(client, service, vault, tmp_path):
    folder = tmp_path / "Recordings"
    key = str(audio(folder / "Voice 001.m4a", b"one"))
    view = listed(client, service, {"kind": "folder", "path": str(folder)})
    for rows in (None, [], "all", [{"key": "/somewhere/else.m4a", "action": "import", "client": "Acme"}],
                 [{"key": key}], [{"key": key, "action": "delete"}], [{"key": key, "action": "import"}],
                 [{"key": key, "action": "import", "client": "Nobody"}],
                 [{"key": key, "action": "import", "client": "../../Personal"}],
                 [{"key": key, "action": "import", "client": "Acme", "title": "two\nlines"}],
                 [{"key": key, "action": "import", "client": "Acme", "title": "x" * 201}],
                 [{"key": key, "action": "import", "create": {"name": "  "}}],
                 [{"key": key, "action": "import", "create": {"name": "New", "contact": 5}}]):
        answer = post(client, "/import/run", {"source": view["source"], "rows": rows})
        assert answer.status_code == 400, rows
    assert post(client, "/import/run", {"source": "nowhere", "rows": [{"key": key, "action": "skip"}]}).status_code == 400
    service.work_once()
    assert inbox(vault) == [] and client.get("/import/job", headers=AUTH).json() is None
    assert service.ledger.files == {}


def test_skip_later_and_a_new_client_in_one_import(client, service, events, vault, tmp_path):
    folder = tmp_path / "Recordings"
    keys = [str(audio(folder / f"Voice 00{n}.m4a", f"call {n}".encode(), OLD + dt.timedelta(hours=n)))
            for n in (1, 2, 3, 4)]
    view = listed(client, service, {"kind": "folder", "path": str(folder)})
    new_client = {"name": "Gamma", "contact": "Dino", "company": None, "note": "met at the fair"}
    post(client, "/import/run", {"source": view["source"], "rows": [
        {"key": keys[0], "action": "import", "create": new_client},
        {"key": keys[1], "action": "import", "create": new_client, "title": "Second call"},
        {"key": keys[2], "action": "skip"}, {"key": keys[3], "action": "later"}]})
    service.work_once()
    summary = client.get("/import/job", headers=AUTH).json()["summary"]
    assert summary["text"] == "2 imported, 1 skipped, 1 left for later"
    assert inbox(vault) == ["Gamma - 2026-10-20 - Second call.m4a", "Gamma - 2026-10-20 - Voice 001.m4a"]
    profile = (vault / "Clients" / "Gamma" / "Gamma.md").read_text(encoding="utf-8")
    assert "Contact: Dino" in profile and "met at the fair" in profile          # created once, when imported
    states = {row["name"]: row["state"] for row in listed(client, service, view["source"])["rows"]}
    assert states == {"Voice 004.m4a": "new", "Voice 003.m4a": "skipped", "Voice 002.m4a": "queued",
                      "Voice 001.m4a": "queued"}
    assert client.get("/import/job", headers=AUTH).json()["rows"][keys[3]] == {"state": "later", "detail": ""}


def test_stop_leaves_the_rest_for_later(client, service, events, vault, tmp_path):
    folder = tmp_path / "Recordings"
    keys = [str(audio(folder / f"Voice 00{n}.m4a", f"call {n}".encode(), OLD + dt.timedelta(hours=n)))
            for n in (1, 2, 3)]
    view = listed(client, service, {"kind": "folder", "path": str(folder)})
    assert post(client, "/import/stop").json() is None           # nothing runs: nothing to stop
    publish = service.engine.events.publish

    def stop_after_the_first(event, data):
        publish(event, data)
        if event == "import.progress" and data["state"] == "imported":
            assert post(client, "/import/stop").json()["stopping"] is True

    service.engine.events.publish = stop_after_the_first
    post(client, "/import/run", {"source": view["source"],
                                 "rows": [{"key": key, "action": "import", "client": "Acme"} for key in keys]})
    service.work_once()
    job = client.get("/import/job", headers=AUTH).json()
    assert job["summary"]["text"] == "1 imported, 2 left for later" and job["summary"]["stopped"] is True
    assert [job["rows"][key]["state"] for key in keys] == ["imported", "later", "later"]
    assert inbox(vault) == ["Acme - 2026-10-20 - Voice 001.m4a"]


# ------------------------------------------------------------------ picked or dropped files
def test_picked_files_are_listed_imported_and_then_leave_the_list(client, service, vault, tmp_path):
    memo = audio(tmp_path / "Downloads" / "zoom recording.mp4", b"video", dt.datetime.now().astimezone())
    text = audio(tmp_path / "Desktop" / "Acme - 2026-09-30 - Kickoff.txt", b"[00:00:01] Jane: hello")
    photo = audio(tmp_path / "Desktop" / "photo.jpg", b"x")
    answer = post(client, "/import/files", {"paths": [str(memo), str(text), str(photo), str(tmp_path / "gone.m4a")]})
    assert answer.status_code == 200 and answer.json()["source"] == "files"
    assert answer.json()["refused"] == ["photo.jpg", "gone.m4a"]
    service.work_once()
    view = client.get("/import/list?source=files", headers=AUTH).json()
    assert [(row["name"], row["state"], row["client"], row["title"]) for row in view["rows"]] == [
        ("zoom recording.mp4", "new", None, "zoom recording"),   # saved a moment ago and still offered at once
        ("Acme - 2026-09-30 - Kickoff.txt", "new", "Acme", "Kickoff")]

    post(client, "/import/files", {"paths": [], "remove": [str(memo)]})
    service.work_once()
    view = client.get("/import/list?source=files", headers=AUTH).json()
    assert [row["name"] for row in view["rows"]] == ["Acme - 2026-09-30 - Kickoff.txt"] and view["refused"] == []

    post(client, "/import/files", {"paths": [str(memo)]})
    service.work_once()
    post(client, "/import/run", {"source": "files", "rows": [
        {"key": str(text), "action": "import", "client": "Acme"}]})
    service.work_once()
    assert inbox(vault) == ["Acme - 2026-09-30 - Kickoff.txt"]   # not "Acme - 2026-09-30 - Acme - ..."
    view = client.get("/import/list?source=files", headers=AUTH).json()
    assert [row["name"] for row in view["rows"]] == ["zoom recording.mp4"]       # the imported one left the list
    assert memo.read_bytes() == b"video" and text.read_bytes() == b"[00:00:01] Jane: hello"

    for bad in ({"paths": "one.m4a"}, {"paths": ["relative.m4a"]}, {"paths": [5]}, {"paths": [str(memo)], "remove": 1}):
        assert post(client, "/import/files", bad).status_code == 400


# ------------------------------------------------------------------ the phone
def test_a_phone_with_new_recordings_is_announced_and_listed(client, service, phone, events, vault):
    notes = []
    service.notify = notes.append
    assert client.get("/phone", headers=AUTH).json()["steps"][0] == {"id": "plug", "state": "current"}
    service.work_once(at(21, 1))                                 # nothing plugged in
    assert events.last("phone.state")["usb"] is False
    assert client.get("/import/list?source=phone", headers=AUTH).json()["reason"] == "absent"

    put(phone, "Voice 005.m4a", at(10, 9), b"five")
    put(phone, "Voice 006.m4a", at(15, 11), b"six")
    put(phone, "Call 001.m4a", at(16, 11), b"a call").phone_path
    phone.files[-1] = dataclasses.replace(phone.files[-1], phone_path="Internal storage/Recordings/Call/Call 001.m4a")
    phone.readable = False
    service.work_once(at(21, 2))                                 # plugged in, charging only
    status = client.get("/phone", headers=AUTH).json()
    assert (status["usb"], status["access"], status["device"]) == (True, "none", "Test phone")
    assert [step["state"] for step in status["steps"]] == ["done", "current", "todo", "todo"]
    assert events.last("phone.notice") == {"text": "Unlock the phone and choose File transfer"}
    assert client.get("/import/list?source=phone", headers=AUTH).json()["reason"] == "unreadable"

    phone.readable = True
    service.work_once(at(21, 3))                                 # file transfer chosen
    found = events.last("phone.new_recordings")
    assert found["count"] == 2 and found["text"] == "2 new recordings on your phone" and found["device"] == "Test phone"
    assert found["newest"] == {"key": f"{PHONE_FOLDER}/Voice 006.m4a", "name": "Voice 006.m4a",
                               "recorded": at(15, 11).astimezone().isoformat(timespec="seconds"), "length": "1:00"}
    assert notes == ["2 new recordings on your phone. Open vault-ingest > Import to choose which ones to bring in."]
    status = events.last("phone.state")
    assert status["access"] == "ready" and status["new"] == 2 and {s["state"] for s in status["steps"]} == {"done"}
    view = client.get("/import/list?source=phone", headers=AUTH).json()       # listed by the connect itself
    assert view["state"] == "ready" and [row["name"] for row in view["rows"]] == ["Voice 006.m4a", "Voice 005.m4a"]
    assert view["rows"][0]["length"] == "1:00" and inbox(vault) == []
    service.work_once(at(21, 3, 1))
    assert events.names().count("phone.new_recordings") == 1     # said once per connect

    post(client, "/import/run", {"source": "phone", "rows": [
        {"key": view["rows"][1]["key"], "action": "import", "client": "Acme", "title": "Kickoff"}]})
    service.work_once(at(21, 4))
    assert inbox(vault) == ["Acme - 2026-10-10 - Kickoff.m4a"]
    assert client.get("/import/job", headers=AUTH).json()["summary"]["text"] == "1 imported, 1 left for later"
    assert phone.copies == 2                                     # the copies made to recognise them were imported
    assert events.last("phone.state")["new"] == 1

    phone.present = False
    service.work_once(at(21, 5))
    assert events.last("import.list") == {"source": "phone", "state": "unavailable", "reason": "absent",
                                          "message": "The phone is not connected.", "counts": {}}
    phone.present = True
    service.work_once(at(21, 6))                                 # plugged in again: the one left for later is back
    assert events.last("phone.new_recordings")["count"] == 1 and events.names().count("phone.new_recordings") == 2
    assert events.last("phone.new_recordings")["text"] == "1 new recording on your phone"
    view = client.get("/import/list?source=phone", headers=AUTH).json()
    assert view["counts"] == {"new": 1, "queued": 1} and len(inbox(vault)) == 1


def test_a_phone_list_can_be_asked_for_and_a_lost_phone_fails_the_rest(client, service, phone, events, vault):
    for number, payload in ((5, b"five"), (6, b"six"), (7, b"seven")):
        put(phone, f"Voice 00{number}.m4a", at(10 + number, 9), payload)
    view = listed(client, service, "phone")                      # Refresh, before the monitor's own look
    assert view["state"] == "ready" and view["counts"] == {"new": 3}
    service.readers["phone"]._drop_listing()                     # as after a restart: the local copies are gone
    view = listed(client, service, "phone")
    assert phone.copies == 3 and view["counts"] == {"new": 3}    # recognised by the saved hashes
    phone.unplug_on = f"{PHONE_FOLDER}/Voice 006.m4a"
    post(client, "/import/run", {"source": "phone", "rows": [
        {"key": row["key"], "action": "import", "client": "Acme"} for row in view["rows"]]})
    service.work_once(at(21, 4))
    job = client.get("/import/job", headers=AUTH).json()
    assert job["summary"]["imported"] == ["Acme - 2026-10-15 - Voice 005.m4a"]
    assert job["summary"]["failed"] == [{"name": "Voice 006.m4a", "reason": "device not found"},
                                        {"name": "Voice 007.m4a", "reason": "the phone was unplugged"}]
    assert job["rows"][f"{PHONE_FOLDER}/Voice 007.m4a"] == {"state": "failed", "detail": "the phone was unplugged"}
    assert inbox(vault) == ["Acme - 2026-10-15 - Voice 005.m4a"]
    assert client.get("/import/list?source=phone", headers=AUTH).json()["reason"] == "absent"
    gone = listed(client, service, "phone")
    assert gone["state"] == "unavailable" and gone["message"] == "The phone is not connected."


def test_the_command_line_can_ask_the_app_to_open_import(service, phone, events, monkeypatch):
    sent = []
    monkeypatch.setattr(service.engine.link, "send", lambda command, data=None: sent.append(command))
    request = service.state_dir / "phone-import.request"
    request.parent.mkdir(parents=True, exist_ok=True)
    request.write_text("open\n", encoding="utf-8")
    service.work_once(at(21, 1))
    assert not request.exists() and events.last("import.open") == {"source": "phone"}
    assert sent == ["main show"]                               # the window may be in the tray


def test_phone_settings_are_written_to_env_and_applied(client, service, engine, events, monkeypatch):
    for key in ("PHONE_DEVICE_NAME", "PHONE_USB_ID", "PHONE_FOLDER", "PHONE_ENABLED"):
        monkeypatch.setenv(key, "")                              # restored after the test
        monkeypatch.delenv(key)
    made = []
    service.phone_factory = lambda *config: made.append(config) or FakePhone()
    service.phone_supported = service.enabled = True
    before = client.get("/phone", headers=AUTH).json()
    assert before["configured"] is False and before["device"] is None and "phone" not in service.readers
    assert before["folder"] == PHONE_FOLDER
    for bad in ({}, {"device_name": ""}, {"device_name": "a\nb"}, {"usb_id": "04E8:6860"}, {"folder": "../x"},
                {"folder": "/"}, {"enabled": "yes"}, {"device_name": 5}):
        assert client.patch("/phone", json=bad, headers=AUTH).status_code == 400, bad
    assert not engine.env_file.exists()

    answer = client.patch("/phone", json={"device_name": "Dana's Pixel", "usb_id": r"usb\vid_18d1&pid_4ee1",
                                          "folder": "Internal shared storage\\Recordings\\"}, headers=AUTH)
    assert answer.status_code == 200
    status = answer.json()
    assert status["configured"] is True and status["device"] == "Dana's Pixel"
    assert status["folder"] == "Internal shared storage/Recordings"
    assert made == [("Dana's Pixel", r"usb\vid_18d1&pid_4ee1", "Internal shared storage/Recordings")]
    assert "phone" in service.readers and events.last("phone.state")["device"] == "Dana's Pixel"
    saved = engine.env_file.read_text(encoding="utf-8")
    assert 'PHONE_DEVICE_NAME="Dana\'s Pixel"' in saved and "PHONE_FOLDER='Internal shared storage/Recordings'" in saved
    monkeypatch.setattr(desktop, "IS_WINDOWS", True)
    again = load_config(PROJECT_DIR / "companion.toml")          # what the next start reads
    assert (again.phone_device_name, again.phone_usb_id, again.phone_folder) == made[0]

    off = client.patch("/phone", json={"enabled": False}, headers=AUTH).json()
    assert off["enabled"] is False and "phone" not in service.readers
    assert load_config(PROJECT_DIR / "companion.toml").phone_enabled is False
    assert client.patch("/phone", json={"enabled": True}, headers=AUTH).json()["enabled"] is True
    assert "phone" in service.readers and len(made) == 2

    service.job = {"state": "running"}
    assert client.patch("/phone", json={"folder": "Internal storage/Sounds"}, headers=AUTH).status_code == 409


def test_devices_and_folders_come_from_what_the_system_reports(client, service, monkeypatch):
    monkeypatch.setattr(desktop, "IS_WINDOWS", False)
    assert client.get("/phone/devices", headers=AUTH).json() == {"supported": False, "devices": []}
    assert client.get("/phone/folders", headers=AUTH).json() == {
        "supported": False, "device": None, "path": "", "folders": None, "suggested": []}

    from vault_ingest import phone_mtp
    tree = {"": ["Internal storage"], "Internal storage": ["DCIM", "Recordings"],
            "Internal storage/Recordings": ["Call", "Voice Recorder"]}
    asked = []

    def folders(device, parts):
        asked.append(device)
        return tree.get("/".join(parts))

    monkeypatch.setattr(desktop, "IS_WINDOWS", True)
    monkeypatch.setattr(phone_mtp, "list_devices", lambda: [{"name": "Pixel", "usb_id": r"USB\VID_18D1&PID_4EE1"}])
    monkeypatch.setattr(phone_mtp, "list_folders", folders)
    assert client.get("/phone/devices", headers=AUTH).json() == {
        "supported": True, "devices": [{"name": "Pixel", "usb_id": r"USB\VID_18D1&PID_4EE1"}]}
    assert client.get("/phone/folders", headers=AUTH).json()["folders"] is None          # no phone chosen, none named
    root = client.get("/phone/folders", params={"device": "Pixel"}, headers=AUTH).json()
    assert root == {"supported": True, "device": "Pixel", "path": "", "folders": ["Internal storage"],
                    "suggested": ["Internal storage/Recordings/Voice Recorder", "Internal storage/Recordings"]}
    below = client.get("/phone/folders", params={"device": "Pixel", "path": "Internal storage/Recordings"},
                       headers=AUTH).json()
    assert below["folders"] == ["Call", "Voice Recorder"] and below["suggested"] == [] and set(asked) == {"Pixel"}
    assert client.get("/phone/folders", params={"device": "Pixel", "path": "../x"}, headers=AUTH).status_code == 400

    def refuses():
        raise OSError("the Shell did not answer")

    monkeypatch.setattr(phone_mtp, "list_devices", refuses)
    failed = client.get("/phone/devices", headers=AUTH)
    assert failed.status_code == 409 and failed.json() == {"error": "the Shell did not answer"}


# ------------------------------------------------------------------ the client picker for a row
def picker(client, target: str, kind: str, value=None) -> dict:
    answer = post(client, "/import/picker/event", {"target": target, "type": kind, "value": value})
    assert answer.status_code == 200, answer.text
    return answer.json()


def test_the_row_picker_is_the_popup_picker_without_a_meeting(client, service, vault):
    opened = post(client, "/import/picker/open", {"target": "/phone/Voice 001.m4a", "title": "Voice 001"}).json()
    assert opened["mode"] == "browse" and opened["title"] == "Voice 001"
    assert [row["kind"] for row in opened["rows"]] == ["client", "create", "personal", "unsorted", "skip"]
    assert opened["rows"][0]["client"] == "Acme" and opened["rows"][-1]["label"] == "Not a meeting / skip"

    view = picker(client, "/phone/Voice 001.m4a", "query", "alex")         # found through the contact
    assert view["rows"][0]["client"] == "Acme" and view["rows"][0]["via"] == "contact" and view["done"] is False
    picker(client, "/phone/Voice 001.m4a", "title", "Kickoff")
    chosen = picker(client, "/phone/Voice 001.m4a", "confirm")
    assert chosen["done"] is True
    assert chosen["choice"] == {"kind": "client", "client": "Acme", "title": "Kickoff", "label": "Acme"}
    gone = post(client, "/import/picker/event", {"target": "/phone/Voice 001.m4a", "type": "confirm"})
    assert gone.status_code == 404                               # answered: the picker is closed

    def new_client(target: str, typed: str) -> dict:
        view = picker(client, target, "query", typed)
        picker(client, target, "select", [row["kind"] for row in view["rows"]].index("create"))
        return picker(client, target, "confirm")

    post(client, "/import/picker/open", {"target": "*"})         # one client for every ticked row: a new one
    assert new_client("*", "Gamma")["mode"] == "contact"
    assert picker(client, "*", "submit_field", "Dino")["mode"] == "company"
    assert picker(client, "*", "back")["mode"] == "browse"       # Esc in a field: back to the list
    new_client("*", "Gamma")
    picker(client, "*", "submit_field", "Dino")
    picker(client, "*", "submit_field", "")
    created = picker(client, "*", "submit_field", "met at the fair")
    assert created["done"] is True and created["choice"] == {
        "kind": "create", "client": "Gamma", "title": "", "label": "＋ Gamma (new client)",
        "create": {"name": "Gamma", "contact": "Dino", "company": None, "note": "met at the fair"}}
    assert not (vault / "Clients" / "Gamma").exists()            # created when its rows are imported, not here

    post(client, "/import/picker/open", {"target": "row", "client": "Acme"})
    assert picker(client, "row", "move", 99)["selected"] == 4    # the last row: Not a meeting / skip
    skipped = picker(client, "row", "confirm")
    assert skipped["choice"] == {"kind": "skip", "client": None, "title": "", "label": "Not a meeting / skip"}

    post(client, "/import/picker/open", {"target": "row"})
    assert new_client("row", "acme")["mode"] == "duplicate"      # "Did you mean Acme?"
    same = picker(client, "row", "answer_duplicate", True)
    assert same["choice"]["client"] == "Acme"

    post(client, "/import/picker/open", {"target": "row"})
    later = picker(client, "row", "cancel")
    assert later["done"] is True and later["choice"] is None
    post(client, "/import/picker/open", {"target": "row"})
    assert post(client, "/import/picker/event", {"target": "row", "type": "explode"}).status_code == 400
    assert post(client, "/import/picker/event", {"target": "row", "type": "move", "value": "x"}).status_code == 400
    for bad in ({}, {"target": ""}, {"target": 7}, {"target": "x" * 2001}):
        assert post(client, "/import/picker/open", bad).status_code == 400


# ------------------------------------------------------------------ the worker thread
def test_requests_are_handed_to_the_worker_thread(client, service, tmp_path):
    folder = tmp_path / "Recordings"
    audio(folder / "Voice 001.m4a", b"one")
    service.cfg.phone_poll_seconds = 30.0                        # a request must not wait for the next poll
    service.start()
    try:
        names = set()
        assert service.call(lambda: names.add(__import__("threading").current_thread().name)) is None
        assert names == {"phone-import"}
        with pytest.raises(ZeroDivisionError):
            service.call(lambda: 1 / 0)
        post(client, "/import/list", {"source": {"kind": "folder", "path": str(folder)}})
        deadline = time.time() + 10
        while time.time() < deadline:
            view = client.get("/import/list", params={"source": f"folder:{folder}"}, headers=AUTH).json()
            if view["state"] == "ready":
                break
            time.sleep(0.02)
        assert view["state"] == "ready" and view["counts"] == {"new": 1}
    finally:
        service.stop()
    assert service._thread is None


def test_the_engine_starts_and_stops_the_import_worker(engine, client, monkeypatch):
    calls = []
    monkeypatch.setattr(engine.importer, "start", lambda: calls.append("start"))
    monkeypatch.setattr(engine.importer, "stop", lambda: calls.append("stop"))
    from vault_ingest import gpu

    class NoGpu:
        def __init__(self, *args, **kwargs):
            pass

        def start(self, tray):
            pass

        def stop(self):
            pass

        server_checked = True

        def set_counts(self, **_counts):
            pass

    monkeypatch.setattr(gpu, "GpuService", NoGpu)
    monkeypatch.setattr(engine, "_embed_loop", lambda: None)
    monkeypatch.setattr(engine, "_watch_notes", lambda: None)

    class Lister:
        def list(self):
            return []

    engine.start(Lister())
    engine.stop()
    assert calls == ["start", "stop"]


def test_events_reach_an_open_stream(engine, client, tmp_path):
    folder = tmp_path / "Recordings"
    audio(folder / "Voice 001.m4a", b"one")

    async def run():
        queue = engine.events.subscribe()
        engine.importer.request_list({"kind": "folder", "path": str(folder)})
        engine.importer.work_once()
        await asyncio.sleep(0)
        return [queue.get_nowait()[0] for _ in range(queue.qsize())]

    assert asyncio.run(run()) == ["import.scan", "import.list"]


def test_a_file_dropped_while_the_list_is_being_checked_is_listed_too(client, service, tmp_path):
    first, late = audio(tmp_path / "a" / "One.m4a", b"one"), audio(tmp_path / "a" / "Two.m4a", b"two")
    post(client, "/import/files", {"paths": [str(first)]})
    reader = service.readers["files"]
    listing = reader.listing

    def slow(**kw):
        found = listing(**kw)
        reader.listing = listing
        answer = post(client, "/import/files", {"paths": [str(late)]}).json()      # dropped after the files were read
        assert answer["state"] == "scanning"
        return found

    reader.listing = slow
    service.work_once()
    view = client.get("/import/list", params={"source": "files"}, headers=AUTH).json()
    assert sorted(row["name"] for row in view["rows"]) == ["One.m4a", "Two.m4a"] and view["state"] == "ready"
