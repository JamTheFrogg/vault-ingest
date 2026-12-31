import argparse
import asyncio
import dataclasses
import json
import logging
import os
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest
from dotenv import dotenv_values
from starlette.testclient import TestClient

from test_migrate import API_KEY, SERVER_LOGIN, FakeScheduler, write_env
from vault_ingest import api_setup, desktop, migrate
from vault_ingest.api_setup import FirstRun, SetupState
from vault_ingest.app import Engine, ShellLink
from vault_ingest.config import PROJECT_DIR, SetupNeeded, load_settings
from vault_ingest.server import make_app

TOKEN = "t"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
# what a test may leave in the environment: monkeypatch puts each back
ENV_KEYS = ("VAULT_PATH", "TRANSCRIBE_LANGUAGE", "ME_NAME", "NOTES_LANGUAGE", "LLM_MODE", "LOCAL_ENGINE", "LOCAL_MODEL",
            "LOCAL_BASE_URL", "ANTHROPIC_API_KEY", "OPENAI_COMPAT_API_KEY", "CHUNK_MAX_WORDS", "RECORDINGS_FOLDER")


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for key in ENV_KEYS:
        monkeypatch.setenv(key, "x")
        monkeypatch.delenv(key)


@pytest.fixture
def home(tmp_path) -> Path:
    folder = tmp_path / "home"
    folder.mkdir()
    return folder


def config(tmp_path):
    base = load_config_once()
    return dataclasses.replace(base, screenshot_folder=tmp_path / "nope", recordings_folder=tmp_path / "recordings",
                               participant_screenshot=False, mic=dataclasses.replace(base.mic, enabled=False))


def load_config_once():
    from vault_ingest.watcher_meetings import load_config

    return load_config(PROJECT_DIR / "companion.toml")


class Opener:
    """Stands in for `server.open_for`: an engine on the settings it is given, without its threads."""

    def __init__(self, home, tmp_path, lines=None):
        self.home, self.tmp_path, self.lines = home, tmp_path, lines if lines is not None else []
        self.locked = False
        self.engines: list[Engine] = []
        self.started_with: list = []             # the importer each engine had when it was started

    def __call__(self, args, s):
        if self.locked:
            return None
        engine = Engine(s, config(self.tmp_path), link=ShellLink(self.lines.append), env_file=self.home / ".env",
                        data_dir=self.home)
        engine.start = lambda lister: self.started_with.append(getattr(engine, "importer", None))
        self.engines.append(engine)
        return engine


def first_run(home, tmp_path, problem="unset", vault=None, lines=None):
    args = argparse.Namespace(env=str(home / ".env"), vault=None, verbose=False, parent_pid=None)
    opener = Opener(home, tmp_path, lines)
    first = FirstRun(args, TOKEN, SetupNeeded("no vault", problem, vault), open_for=opener, folder=home,
                     env_file=home / ".env")
    return first, opener, TestClient(first, base_url="http://127.0.0.1")


@pytest.fixture
def engine(vault, settings, home, tmp_path):
    (home / ".env").write_text(f"VAULT_PATH={vault}\n", encoding="utf-8")
    lines = []
    e = Engine(settings, config(tmp_path), link=ShellLink(lines.append), env_file=home / ".env", data_dir=home)
    e.lines = lines
    yield e
    e.downloads.stop()


@pytest.fixture
def client(engine):
    return TestClient(make_app(engine, TOKEN), base_url="http://127.0.0.1")


# ------------------------------------------------------------------ first run: no settings at all
def test_an_empty_settings_folder_answers_needs_setup_instead_of_failing(home, tmp_path):
    first, opener, client = first_run(home, tmp_path)
    assert client.get("/status").status_code == 401 and client.get("/setup/state").status_code == 401
    status = client.get("/status", headers=AUTH).json()
    assert status["needs_setup"] is True and status["vault"] == ""
    state = client.get("/setup/state", headers=AUTH).json()
    assert state["open"] and state["needs_vault"] and state["step"] == "welcome" and not state["done"]
    assert state["vault"] == {"path": None, "problem": "unset", "message": None} and state["home"] == str(home)
    assert client.get("/meetings", headers=AUTH).status_code == 404          # the engine's routes are not there yet
    for path in ("/settings/general", "/setup/test"):
        assert client.get(path, headers=AUTH).status_code == 409
    assert client.post("/setup/finish", headers=AUTH).status_code == 409
    assert client.post("/setup/step", headers=AUTH, json={"step": "ai"}).status_code == 409
    assert opener.engines == [] and not (home / ".env").exists()             # looking changed nothing
    other = TestClient(first, base_url="http://evil.example")
    assert other.get("/status", headers=AUTH).status_code == 400


def test_serve_starts_first_run_setup_when_no_vault_is_set(home, monkeypatch):
    from vault_ingest import server

    seen = {}

    def fake_serve(engine, lister, token, *, show_token, parent_pid=None, app=None):
        seen.update(engine=engine, app=app, token=token, show_token=show_token)
        return 0

    monkeypatch.setattr(server, "serve", fake_serve)
    monkeypatch.setenv("VAULT_INGEST_TOKEN", "from-the-app")
    args = argparse.Namespace(env=str(home / ".env"), vault=None, verbose=False, parent_pid=None)
    assert server.main_serve(args) == 0
    assert isinstance(seen["engine"], FirstRun) and seen["app"] is seen["engine"]
    assert seen["token"] == "from-the-app" and seen["show_token"] is False and seen["engine"].problem == "unset"
    (home / ".env").write_text(f"VAULT_PATH={home / 'gone'}\n", encoding="utf-8")
    assert server.main_serve(args) == 0 and seen["engine"].problem == "missing"
    assert seen["engine"].vault == home / "gone"


def test_the_command_line_still_stops_with_the_same_message(home):
    with pytest.raises(SystemExit, match="VAULT_PATH is not set"):
        load_settings(home / ".env")
    (home / ".env").write_text(f"VAULT_PATH={home / 'gone'}\n", encoding="utf-8")
    with pytest.raises(SystemExit, match="does not exist or is not a folder"):
        load_settings(home / ".env")


# ------------------------------------------------------------------ the vault step
def test_a_folder_is_looked_at_before_it_is_chosen(home, tmp_path, vault):
    first, opener, client = first_run(home, tmp_path)

    def check(path):
        return client.post("/setup/vault/check", headers=AUTH, json={"path": str(path)}).json()

    new = check(tmp_path / "Notes")
    assert new["problem"] is None and not new["exists"] and new["adds"] == ["00_Inbox", "Clients", "_System"]
    (vault / ".obsidian").mkdir()
    (vault / "Clients" / "Acme" / "Calls" / "2026-09-30 Kickoff.md").write_text("x", encoding="utf-8")
    old = check(vault)
    assert old["exists"] and old["obsidian"] and not old["empty"] and (old["clients"], old["meetings"]) == (1, 1)
    assert old["adds"] == []                                                 # it has the three folders already
    plain = tmp_path / "Obsidian"
    (plain / ".obsidian").mkdir(parents=True)
    assert check(plain)["adds"] == ["00_Inbox", "Clients", "_System"] and check(plain)["obsidian"]
    (tmp_path / "file.txt").write_text("x")
    for bad, says in ((tmp_path / "file.txt", "file"), ("Notes", "full path"), (Path.home(), "home folder"),
                      (home, "own settings"), (home / "state" / "vault", "own settings"), ("", "Choose a folder"),
                      (Path.home().anchor, "whole drive")):   # / here, C:\\ on Windows
        assert says in check(bad)["problem"], bad
    assert not (tmp_path / "Notes").exists() and not (plain / "Clients").exists()      # checking writes nothing


def test_choosing_a_new_folder_creates_it_and_starts_the_engine_in_place(home, tmp_path):
    first, opener, client = first_run(home, tmp_path)
    target = tmp_path / "Documents" / "My Vault"

    async def stream_ends():
        queue = first.events.subscribe()
        await asyncio.to_thread(client.post, "/setup/vault", headers=AUTH, json={"path": str(target), "language": "de"})
        return await asyncio.wait_for(queue.get(), 5)

    refused = client.post("/setup/vault", headers=AUTH, json={"path": str(target)})
    assert refused.status_code == 400 and "does not exist yet" in refused.json()["error"] and not target.exists()
    r = client.post("/setup/vault", headers=AUTH, json={"path": str(target), "create": True, "language": "de"})
    state = r.json()
    assert r.status_code == 200 and not state["needs_vault"] and state["open"] and state["step"] == "you"
    assert state["vault"] == {"path": str(target), "problem": None, "message": None} and not state["restart_required"]
    assert sorted(p.name for p in target.iterdir()) == ["00_Inbox", "Clients", "_System"]
    env = dotenv_values(home / ".env")
    assert env["VAULT_PATH"] == str(target) and env["TRANSCRIBE_LANGUAGE"] == "de"
    assert len(opener.engines) == 1 and opener.engines[0].s.vault_path == target
    assert opener.started_with == [opener.engines[0].importer]      # start() starts it, so it has to exist by then
    assert opener.engines[0].s.transcribe_language == "de"
    # the same client, port and token now reach the engine itself
    assert client.get("/status", headers=AUTH).json()["vault"] == str(target)
    assert client.get("/meetings", headers=AUTH).status_code == 200
    assert client.get("/setup/state", headers=AUTH).json()["step"] == "you"
    assert opener.lines and opener.lines[-1].startswith("@@ config ")        # the shell gets shortcuts and the microphone
    assert asyncio.run(stream_ends()) is None                                # the first-run event stream is closed
    opener.engines[0].downloads.stop()


def test_an_existing_obsidian_vault_is_used_as_it_is(home, tmp_path, vault):
    first, opener, client = first_run(home, tmp_path)
    before = sorted(str(p.relative_to(vault)) for p in vault.rglob("*"))
    r = client.post("/setup/vault", headers=AUTH, json={"path": str(vault)})
    assert r.status_code == 200 and r.json()["vault"]["path"] == str(vault)
    assert sorted(str(p.relative_to(vault)) for p in vault.rglob("*") if "_System" not in p.parts) == \
        [p for p in before if not p.startswith("_System")]                   # notes and folders untouched
    assert (vault / "Personal" / "diary.md").read_text(encoding="utf-8") == "private"
    assert "TRANSCRIBE_LANGUAGE" not in dotenv_values(home / ".env")           # none was offered: nothing invented
    opener.engines[0].downloads.stop()


def test_a_vault_another_companion_holds_is_reported_and_can_be_tried_again(home, tmp_path, vault):
    first, opener, client = first_run(home, tmp_path)
    opener.locked = True
    state = client.post("/setup/vault", headers=AUTH, json={"path": str(vault)}).json()
    assert state["needs_vault"] and state["vault"]["problem"] == "locked" and "old meeting companion" in state["vault"]["message"]
    assert state["vault"]["path"] == str(vault) and state["step"] == "vault"
    assert client.get("/status", headers=AUTH).json()["needs_setup"] is True
    opener.locked = False
    again = client.post("/setup/open", headers=AUTH).json()
    assert not again["needs_vault"] and again["vault"]["problem"] is None and again["step"] == "you"
    opener.engines[0].downloads.stop()


def test_a_setting_the_engine_refuses_is_shown_not_fatal(home, tmp_path, vault):
    (home / ".env").write_text("LOCAL_ENGINE=nonsense\n", encoding="utf-8")
    first, opener, client = first_run(home, tmp_path)
    state = client.post("/setup/vault", headers=AUTH, json={"path": str(vault)}).json()
    assert state["needs_vault"] and state["vault"]["problem"] == "error" and "LOCAL_ENGINE" in state["vault"]["message"]
    os.environ.pop("LOCAL_ENGINE", None)


# ------------------------------------------------------------------ leaving and coming back
def test_setup_comes_back_to_the_step_it_was_left_at(home, tmp_path, vault):
    first, opener, client = first_run(home, tmp_path)
    client.post("/setup/vault", headers=AUTH, json={"path": str(vault)})
    assert client.post("/setup/step", headers=AUTH, json={"step": "ai", "sound": "skipped"}).json()["step"] == "ai"
    for bad in ({"step": "nope"}, {"step": "ai", "sound": "maybe"}, {}):
        assert client.post("/setup/step", headers=AUTH, json=bad).status_code == 400
    opener.engines[0].downloads.stop()

    # the app is closed and started again: a normal start now, since the vault is set
    s = load_settings(home / ".env")
    again = Engine(s, config(tmp_path), env_file=home / ".env", data_dir=home)
    later = TestClient(make_app(again, TOKEN), base_url="http://127.0.0.1")
    state = later.get("/setup/state", headers=AUTH).json()
    assert state["open"] and not state["needs_vault"] and state["step"] == "ai" and state["sound"] == "skipped"
    assert not state["done"]
    done = later.post("/setup/finish", headers=AUTH).json()
    assert done["done"] and not done["open"] and done["step"] == "done"
    assert json.loads((home / "state" / "setup.json").read_text(encoding="utf-8"))["done"] is True
    again.downloads.stop()


def test_closing_before_a_vault_is_chosen_starts_at_the_same_place(home, tmp_path):
    first, _, client = first_run(home, tmp_path)
    assert client.post("/setup/step", headers=AUTH, json={"step": "migrate"}).json()["step"] == "migrate"
    _, _, later = first_run(home, tmp_path)
    assert later.get("/setup/state", headers=AUTH).json()["step"] == "migrate"
    SetupState(home).save(step="ai")                                         # a step that needs the vault it lost
    assert later.get("/setup/state", headers=AUTH).json()["step"] == "vault"


def test_an_install_from_before_setup_existed_is_never_asked(client, home):
    state = client.get("/setup/state", headers=AUTH).json()
    assert not state["open"] and state["done"] and not state["needs_vault"]
    assert not (home / "state" / "setup.json").exists()


def test_a_vault_folder_that_went_missing_only_asks_for_the_folder(home, tmp_path, vault):
    # set up long ago (no setup.json), then the drive is not there
    (home / ".env").write_text(f"VAULT_PATH={tmp_path / 'gone'}\n", encoding="utf-8")
    first, opener, client = first_run(home, tmp_path, problem="missing", vault=tmp_path / "gone")
    state = client.get("/setup/state", headers=AUTH).json()
    assert state["open"] and state["step"] == "vault" and state["done"]
    assert state["vault"] == {"path": str(tmp_path / "gone"), "problem": "missing", "message": None}
    after = client.post("/setup/vault", headers=AUTH, json={"path": str(vault)}).json()
    assert not after["open"] and after["done"] and after["vault"]["path"] == str(vault)
    opener.engines[0].downloads.stop()


# ------------------------------------------------------------------ Settings > General
def test_general_settings_say_where_everything_is(client, engine, vault, home, tmp_path):
    data = client.get("/settings/general", headers=AUTH).json()
    assert data["vault"] == str(vault) and data["home"] == str(home) and data["env_file"] == str(home / ".env")
    assert data["models_dir"] == str(home / "models") and data["recordings_folder"] == str(tmp_path / "recordings")
    assert data["version"] and data["me_name"] == "Me" and data["transcribe_language"] == "hr"
    assert data["notes_language"] == "" and data["vault_after_restart"] is None and data["busy"] is False
    assert ["en", "English"] in data["languages"] and ["hr", "Croatian"] in data["languages"]
    assert client.get("/settings/general").status_code == 401


def test_name_and_languages_are_written_and_applied(client, engine, home):
    events = []
    engine.events.publish = lambda name, data: events.append((name, data))
    data = client.patch("/settings/general", headers=AUTH, json={
        "me_name": " Jane Doe ", "transcribe_language": "EN", "notes_language": "English"}).json()
    assert (data["me_name"], data["transcribe_language"], data["notes_language"]) == ("Jane Doe", "en", "English")
    env = dotenv_values(home / ".env")
    assert (env["ME_NAME"], env["TRANSCRIBE_LANGUAGE"], env["NOTES_LANGUAGE"]) == ("Jane Doe", "en", "English")
    assert engine.s.me_name == "Jane Doe" and engine.s.transcribe_language == "en" and engine.s.notes_language == "English"
    assert engine._ai_pending                                                # `watch` restarts once no note is being written
    assert events == [("settings.changed", {"general": ["ME_NAME", "TRANSCRIBE_LANGUAGE", "NOTES_LANGUAGE"]})]
    back = client.patch("/settings/general", headers=AUTH, json={"notes_language": ""}).json()
    assert back["notes_language"] == "" and engine.s.notes_language == "the same language as the transcript"
    for bad in ({"me_name": ""}, {"me_name": "a/b"}, {"me_name": "x\nVAULT_PATH=/"}, {"transcribe_language": "auto"},
                {"transcribe_language": "klingon"}, {"notes_language": "x" * 81}, {"notes_language": 5}):
        assert client.patch("/settings/general", headers=AUTH, json=bad).status_code == 400, bad
    assert dotenv_values(home / ".env")["ME_NAME"] == "Jane Doe"


def test_changing_the_vault_later_waits_for_a_restart_and_moves_nothing(client, engine, vault, home, tmp_path):
    target = tmp_path / "Other vault"
    r = client.post("/setup/vault", headers=AUTH, json={"path": str(target), "create": True}).json()
    assert r["restart_required"] is True and r["vault"]["path"] == str(vault)        # still working in the old one
    assert dotenv_values(home / ".env")["VAULT_PATH"] == str(target) and target.is_dir()
    assert engine.s.vault_path == vault and "VAULT_PATH" not in os.environ
    assert client.get("/settings/general", headers=AUTH).json()["vault_after_restart"] == str(target)
    assert (vault / "Clients" / "Acme" / "Acme.md").is_file() and not (target / "Clients" / "Acme").exists()
    same = client.post("/setup/vault", headers=AUTH, json={"path": str(vault)}).json()
    assert same["restart_required"] is False
    assert dotenv_values(home / ".env")["VAULT_PATH"] == str(vault)                   # and the next start stays here
    assert client.get("/settings/general", headers=AUTH).json()["vault_after_restart"] is None
    bad = client.post("/setup/vault", headers=AUTH, json={"path": str(home)})
    assert bad.status_code == 400


def test_a_new_notes_folder_does_not_transcribe_every_old_recording_again(engine, vault, home, tmp_path):
    def start_on(folder):
        (folder / "_System").mkdir(parents=True, exist_ok=True)
        e = Engine(dataclasses.replace(engine.s, vault_path=folder), engine.cfg, env_file=home / ".env", data_dir=home)
        e._recording_queue().stop()
        path = folder / "_System" / "whisper-sources.json"
        return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None

    first, second = vault, tmp_path / "Second"
    old = {"done": ["R/1", "R/2"], "sources": {"a.txt": {"audio": "R/1/mic.wav"}}, "failed": {"R/3": {"reason": "no speech"}}}
    (first / "_System" / "whisper-sources.json").write_text(json.dumps(old), encoding="utf-8")
    assert start_on(first) == old                                                 # the same folder: untouched
    assert start_on(second) == {"done": ["R/1", "R/2"], "sources": {}, "failed": {"R/3": {"reason": "no speech"}}}

    (second / "_System" / "whisper-sources.json").write_text(json.dumps(
        {"done": ["R/1", "R/2", "R/3", "R/4"], "sources": {}, "failed": {}}), encoding="utf-8")
    back = start_on(first)                                                        # and back: both lists count
    assert back["done"] == ["R/1", "R/2", "R/3", "R/4"] and back["sources"] == old["sources"]

    (second / "_System" / "whisper-sources.json").write_text("{broken", encoding="utf-8")
    e = Engine(dataclasses.replace(engine.s, vault_path=second), engine.cfg, env_file=home / ".env", data_dir=home)
    e._recording_queue().stop()
    assert (second / "_System" / "whisper-sources.json").read_text(encoding="utf-8") == "{broken"


def test_open_folder_opens_only_the_named_folders(client, engine, vault, home, monkeypatch):
    opened = []
    monkeypatch.setattr(desktop, "open_path", lambda path: opened.append(Path(path)) or True)
    for which in ("vault", "settings", "models", "logs"):
        assert client.post("/settings/general/open", headers=AUTH, json={"folder": which}).status_code == 200
    assert opened == [vault, home, home, vault / "_System"]                   # models/ is not there yet: its parent
    for bad in ({"folder": "/etc"}, {"folder": "..", "path": "/etc"}, {"path": str(vault)}, {}):
        assert client.post("/settings/general/open", headers=AUTH, json=bad).status_code == 400
    assert len(opened) == 4


def test_the_microphone_page_is_a_fixed_address_per_system(client, monkeypatch):
    opened = []
    monkeypatch.setattr(desktop, "open_path", lambda target: opened.append(str(target)) or True)
    monkeypatch.setattr(desktop, "os_key", lambda: "windows")
    assert client.post("/setup/microphone-settings", headers=AUTH, json={"page": "calc.exe"}).json() == {"opened": True}
    monkeypatch.setattr(desktop, "os_key", lambda: "linux")
    assert client.post("/setup/microphone-settings", headers=AUTH).status_code == 409
    assert opened == ["ms-settings:privacy-microphone"]


# ------------------------------------------------------------------ bringing an old install over
@pytest.fixture
def old(tmp_path, vault) -> Path:
    folder = tmp_path / "Projects" / "vault-ingest"
    (folder / "state").mkdir(parents=True)
    write_env(folder, vault)
    (folder / "companion.toml").write_bytes((PROJECT_DIR / "companion.toml").read_bytes())
    (folder / "state" / "phone_imports.json").write_text(json.dumps({"seeded": True, "files": {"a" * 64: {}}}))
    return folder


def test_an_old_install_is_shown_copied_and_opened_without_showing_a_secret(home, tmp_path, vault, old, monkeypatch, caplog):
    first, opener, client = first_run(home, tmp_path)
    monkeypatch.setattr(migrate, "candidates", lambda extra=None: [old, home])
    said = []

    def call(method, path, **kwargs):
        r = getattr(client, method)(path, headers=AUTH, **kwargs)
        said.append(r.text)
        return r

    with caplog.at_level(logging.DEBUG, logger="vault_ingest"):
        found = call("get", "/setup/migrate/candidates").json()
        assert found == {"candidates": [{"folder": str(old), "vault": {"path": str(vault), "exists": True,
                                                                     "clients": 1, "meetings": 0}}]}
        preview = call("post", "/setup/migrate/inspect", json={"folder": str(old)}).json()
        assert preview["ok"] and preview["ai"]["engine"] == "lmstudio" and preview["secrets"] == [
            "ANTHROPIC_API_KEY", "OPENAI_COMPAT_API_KEY"]
        assert not (home / ".env").exists()                                  # looking copies nothing
        assert call("post", "/setup/migrate/inspect", json={}).status_code == 400
        assert call("post", "/setup/migrate/apply", json={"folder": str(tmp_path)}).status_code == 400
        done = call("post", "/setup/migrate/apply", json={"folder": str(old)}).json()
        assert done["copied"] == [".env", "companion.toml", "state/phone_imports.json"]
        assert done["state"]["step"] == "migrate" and done["state"]["needs_vault"]
        assert done["state"]["migrated"]["from"] == str(old) and opener.engines == []      # not started yet
        state = call("post", "/setup/open").json()
        assert not state["needs_vault"] and state["vault"]["path"] == str(vault) and state["step"] == "migrate"
        general = call("get", "/settings/general").json()
        # the AI screen's own route shows the server address as it was typed, so it is checked for the key only
        ai = client.get("/settings/ai", headers=AUTH)
    engine = opener.engines[0]
    assert general["me_name"] == "Jane" and general["transcribe_language"] == "hr"
    assert ai.json()["engine"] == "lmstudio" and API_KEY not in ai.text
    assert engine.s.anthropic_api_key == API_KEY                             # carried over ...
    assert (home / "state" / "phone_imports.json").is_file()
    for text in (*said, caplog.text, (home / "state" / "setup.json").read_text(encoding="utf-8")):   # ... and never shown or logged
        assert API_KEY not in text and SERVER_LOGIN not in text
    assert call("post", "/setup/migrate/apply", json={"folder": str(old)}).status_code == 409   # only during first run
    engine.downloads.stop()


def test_old_tasks_are_listed_and_one_is_disabled_only_after_a_yes_for_it(client, monkeypatch):
    run = FakeScheduler({"Meeting companion": True, "Vault ingest watcher": True, "Obsidian MCP server": True})
    monkeypatch.setattr(migrate, "run_schtasks", run)
    monkeypatch.setattr(desktop, "IS_WINDOWS", True)
    listed = client.get("/setup/migrate/tasks", headers=AUTH).json()
    assert listed["supported"] and [(t["name"], t["enabled"], t["conflict"]) for t in listed["tasks"]] == [
        ("Meeting companion", True, True), ("Vault ingest watcher", True, True), ("Obsidian MCP server", True, False)]
    assert all(call[0] == "/Query" for call in run.calls)
    run.calls.clear()

    def disable(body):
        return client.post("/setup/migrate/tasks/disable", headers=AUTH, json=body)

    for body in ({"name": "Meeting companion"}, {"name": "Meeting companion", "confirm": "yes"},
                 {"name": "Meeting companion", "confirm": False}, {"name": "Backup", "confirm": True},
                 {"names": ["Meeting companion", "Vault ingest watcher"], "confirm": True}, {"confirm": True}):
        assert disable(body).status_code == 400, body
    assert run.calls == [] and all(run.tasks.values())                       # nothing was asked of Windows
    done = disable({"name": "Meeting companion", "confirm": True}).json()
    assert done["disabled"] and done["enable_command"] == 'schtasks /Change /TN "Meeting companion" /ENABLE'
    assert run.tasks == {"Meeting companion": False, "Vault ingest watcher": True, "Obsidian MCP server": True}
    assert {call[0] for call in run.calls} == {"/Query", "/End", "/Change"}
    assert all("/Delete" not in call and call[call.index("/TN") + 1] == "Meeting companion" for call in run.calls)


def test_the_old_watcher_is_not_ended_in_the_middle_of_a_note(client, vault, monkeypatch):
    run = FakeScheduler({"Vault ingest watcher": True})
    monkeypatch.setattr(migrate, "run_schtasks", run)
    monkeypatch.setattr(desktop, "IS_WINDOWS", True)
    monkeypatch.setenv("VAULT_PATH", str(vault))
    (vault / "_System" / "ingest.pid").write_text(f"{os.getpid()}\n")
    (vault / "_System" / "ingest-status.json").write_text(json.dumps({"file": "Acme - call.txt", "step": "summary"}))
    r = client.post("/setup/migrate/tasks/disable", headers=AUTH, json={"name": "Vault ingest watcher", "confirm": True})
    assert r.status_code == 409 and "Acme - call.txt" in r.json()["error"] and run.calls == []
    (vault / "_System" / "ingest-status.json").write_text(json.dumps({"file": "", "step": ""}))
    r = client.post("/setup/migrate/tasks/disable", headers=AUTH, json={"name": "Vault ingest watcher", "confirm": True})
    assert r.json()["disabled"] and not run.tasks["Vault ingest watcher"]


def test_off_windows_the_task_step_says_what_to_do_by_hand(client, monkeypatch):
    monkeypatch.setattr(desktop, "IS_WINDOWS", False)
    monkeypatch.setattr(migrate, "run_schtasks", lambda args: pytest.fail("schtasks must not run here"))
    data = client.get("/setup/migrate/tasks", headers=AUTH).json()
    assert data["supported"] is False and data["tasks"] == [] and "register-startup.sh --remove" in data["manual"]
    r = client.post("/setup/migrate/tasks/disable", headers=AUTH, json={"name": "Meeting companion", "confirm": True})
    assert r.status_code == 409


# ------------------------------------------------------------------ the test recording
def shell_says(engine, state, **data):
    engine.on_shell(f"recorder {state} {json.dumps(data)}")


def test_the_test_recording_is_followed_to_its_note(client, engine, vault, home):
    assert client.get("/setup/test", headers=AUTH).json() == {"state": "none", "seconds": 10, "client": "Test"}
    started = client.post("/setup/test/start", headers=AUTH).json()
    assert started["state"] == "starting" and started["client"] == "Test"
    folder = Path(started["folder"])
    assert any(line.startswith("@@ record start ") for line in engine.lines)        # the shell is asked to record
    meta = json.loads((folder / "metadata.json").read_text(encoding="utf-8"))
    assert meta["meeting_name"].startswith("Test - ") and meta["meeting_name"].endswith(" - Setup test")
    assert engine.meeting_map.get(engine.find_session(meta["session"]).meeting_key) is None   # nothing remembered
    assert client.post("/setup/test/start", headers=AUTH).status_code == 409          # one at a time

    shell_says(engine, "recording", folder=str(folder))
    assert client.get("/setup/test", headers=AUTH).json()["state"] == "recording"
    shell_says(engine, "stopped", folder=str(folder), seconds=10)
    assert client.get("/setup/test", headers=AUTH).json()["state"] == "queued"
    engine.gpu_state.update(wait="idle")                                              # the screen can say why
    assert client.get("/setup/test", headers=AUTH).json()["wait"] == "idle"
    engine.gpu_state.update(wait="")
    assert client.get("/setup/test", headers=AUTH).json()["wait"] is None
    sources = vault / "_System" / "whisper-sources.json"
    sources.write_text(json.dumps({"failed": {str(folder): "no speech"}}))
    assert client.get("/setup/test", headers=AUTH).json()["state"] == "failed"
    sources.write_text(json.dumps({"done": [str(folder)], "sources": {}}))
    session = engine.find_session(meta["session"])
    note = "Clients/Test/Calls/2026-12-20 Setup test.md"
    (vault / "_System" / "ingest-log.json").write_text(json.dumps({
        "h1": {"call_note": note, "meeting_session": engine.vault.rel(session.path)},
        "h2": {"call_note": "Clients/Acme/Calls/other.md", "meeting_session": "elsewhere.json"}}))
    ready = client.get("/setup/test", headers=AUTH).json()
    assert ready["state"] == "ready" and ready["note"] == note

    # it is remembered across a restart of the app
    assert json.loads((home / "state" / "setup.json").read_text(encoding="utf-8"))["test"]["folder"] == str(folder)
    later = TestClient(make_app(Engine(engine.s, engine.cfg, env_file=home / ".env", data_dir=home), TOKEN),
                       base_url="http://127.0.0.1")
    assert later.get("/setup/test", headers=AUTH).json()["note"] == note


def test_a_test_recording_stops_by_itself_and_says_when_nothing_records(client, engine, monkeypatch):
    monkeypatch.setattr(api_setup, "TEST_STOP_AFTER", 0.05)
    assert client.post("/setup/test/start", headers=AUTH, json={"client": "a/b"}).status_code == 400
    first = client.post("/setup/test/start", headers=AUTH, json={"client": "Acme"}).json()
    assert first["client"] == "Acme"
    deadline = time.time() + 5
    while client.get("/setup/test", headers=AUTH).json()["state"] == "starting" and time.time() < deadline:
        time.sleep(0.02)
    failed = client.get("/setup/test", headers=AUTH).json()
    assert failed["state"] == "failed" and "did not start" in failed["message"]      # no shell answered

    second = client.post("/setup/test/start", headers=AUTH).json()
    shell_says(engine, "recording", folder=second["folder"])
    deadline = time.time() + 5
    while "@@ record stop" not in engine.lines and time.time() < deadline:
        time.sleep(0.02)
    assert "@@ record stop" in engine.lines                                   # a closed window does not record forever


# ------------------------------------------------------------------ the real process
def test_serve_with_an_empty_settings_folder_reaches_a_working_engine(tmp_path):
    home, target = tmp_path / "settings", tmp_path / "Vault"
    home.mkdir()
    env = {k: v for k, v in os.environ.items() if k not in ENV_KEYS}
    env.update(VAULT_INGEST_HOME=str(home), VAULT_INGEST_TOKEN="process-test-token", PYTHONPATH=str(PROJECT_DIR), PYTHONUTF8="1",
               HOME=str(tmp_path / "user"))
    proc = subprocess.Popen([sys.executable, "-m", "vault_ingest", "serve"], cwd=home, env=env, text=True,
                            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        port = None
        for line in proc.stdout:
            if line.startswith("@@ ready "):
                port = json.loads(line.removeprefix("@@ ready "))["port"]
                break
        assert port, proc.stderr.read()
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=60,
                          headers={"Authorization": "Bearer process-test-token"}) as http:
            assert http.get("/status").json()["needs_setup"] is True
            assert http.get("/setup/state").json()["step"] == "welcome"
            state = http.post("/setup/vault", json={"path": str(target), "create": True, "language": "en"}).json()
            assert not state["needs_vault"] and state["step"] == "you"
            assert http.get("/status").json()["vault"] == str(target)
            assert http.get("/meetings").json()["calls"] == []
            assert http.get("/settings/general").json()["transcribe_language"] == "en"
            assert http.post("/setup/finish").json()["done"] is True
    finally:
        proc.terminate()
        assert proc.wait(timeout=30) == (1 if os.name == "nt" else 0)     # terminate() on Windows exits with 1
    assert (home / "companion.toml").is_file() and (target / "_System" / "companion.log").is_file()
    assert "RECORDINGS_FOLDER" in dotenv_values(home / ".env")               # a new install's own recordings folder
    first_log = (home / "logs" / "setup.log").read_text(encoding="utf-8")
    assert "No notes folder yet" in first_log and "process-test-token" not in first_log
