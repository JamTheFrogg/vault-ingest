import datetime as dt
import json
import logging
from pathlib import Path

import pytest
from dotenv import dotenv_values

from vault_ingest import migrate
from vault_ingest.config import PROJECT_DIR

API_KEY = "sk-ant-api03-THIS-IS-A-SECRET-0123456789"
SERVER_LOGIN = "hunter2"
LEDGER = {"seeded": True, "files": {
    "a" * 64: {"name": "Voice 001.m4a", "state": "imported"},
    "b" * 64: {"name": "Voice 002.m4a", "state": "imported"},
    "c" * 64: {"name": "Voice 003.m4a", "state": "skipped"}}}


def write_env(folder: Path, vault, extra: str = "") -> None:
    (folder / ".env").write_text(
        "# vault-ingest settings\n"
        f"VAULT_PATH={vault}\n"
        "LLM_MODE=local\n"
        "LOCAL_ENGINE=lmstudio\n"
        "LOCAL_MODEL=gemma-3-12b-it   # the one loaded in LM Studio\n"
        f"LOCAL_BASE_URL=http://me:{SERVER_LOGIN}@localhost:1234/v1\n"
        f"ANTHROPIC_API_KEY={API_KEY}\n"
        "OPENAI_COMPAT_API_KEY=lm-studio\n"
        "ME_NAME=Jane\n"
        "TRANSCRIBE_LANGUAGE=hr\n"
        "CHUNK_MAX_WORDS=800\n" + extra, encoding="utf-8")


@pytest.fixture
def old(tmp_path, vault) -> Path:
    """An install as it was before the app: settings and state next to the code."""
    folder = tmp_path / "Projects" / "vault-ingest"
    (folder / "state" / "captures").mkdir(parents=True)
    (folder / "vault_ingest").mkdir()
    write_env(folder, vault)
    text = (PROJECT_DIR / "companion.toml").read_text(encoding="utf-8")
    (folder / "companion.toml").write_text(text.replace('device_name = "My Phone"', 'device_name = "Work phone"'),
                                           encoding="utf-8")
    (folder / "state" / "phone_imports.json").write_text(json.dumps(LEDGER), encoding="utf-8")
    (folder / "state" / "phone_seen.json").write_text(json.dumps({"files": {"d" * 64: {}}}), encoding="utf-8")
    (folder / "state" / "llama-server.json").write_text('{"pid": 1}', encoding="utf-8")
    (folder / "state" / "captures" / "shot.png").write_bytes(b"png")
    return folder


def snapshot(folder: Path) -> dict:
    return {str(p.relative_to(folder)): (p.read_bytes(), p.stat().st_mtime_ns) for p in sorted(folder.rglob("*")) if p.is_file()}


# ------------------------------------------------------------------ what is in the old folder
def test_inspect_says_what_it_found_and_never_a_secret(old, vault):
    found = migrate.inspect(old)
    assert found["ok"] and found["problem"] is None
    assert found["vault"] == {"path": str(vault), "exists": True, "clients": 1, "meetings": 0}
    assert found["ai"] == {"engine": "lmstudio", "model": "gemma-3-12b-it", "address": "http://localhost:1234/v1",
                           "has_key": False}
    assert found["you"] == {"name": "Jane", "language": "hr", "notes_language": None}
    assert found["phone"] == {"enabled": True, "device_name": "Work phone",
                              "folder": "Internal storage/Recordings/Voice Recorder"}
    assert found["recordings_folder"].endswith("meetily-recordings") and found["ledger"] == {"recordings": 3}
    assert [c["name"] for c in found["copies"]] == [".env", "companion.toml", "state/phone_imports.json",
                                                    "state/phone_seen.json"]
    assert found["secrets"] == ["ANTHROPIC_API_KEY", "OPENAI_COMPAT_API_KEY"] and found["other_keys"] == ["CHUNK_MAX_WORDS"]
    text = json.dumps(found)
    assert API_KEY not in text and SERVER_LOGIN not in text and "lm-studio" not in text and "800" not in text


def test_a_cloud_install_reports_that_a_key_comes_along_not_the_key(tmp_path, vault):
    folder = tmp_path / "old"
    folder.mkdir()
    (folder / ".env").write_text(f"VAULT_PATH={vault}\nANTHROPIC_API_KEY={API_KEY}\n", encoding="utf-8")
    found = migrate.inspect(folder)
    assert found["ai"] == {"engine": "cloud", "model": None, "address": None, "has_key": True}
    assert API_KEY not in json.dumps(found)


@pytest.mark.parametrize("make, says", [
    (lambda f: None, "does not exist"),
    (lambda f: f.mkdir(), "no .env file"),
    (lambda f: (f.mkdir(), (f / ".env").write_text("LLM_MODE=cloud\n"))[0], "no VAULT_PATH"),
])
def test_a_folder_that_is_not_an_install_is_refused_with_the_reason(tmp_path, make, says):
    folder = tmp_path / "nothing"
    make(folder)
    found = migrate.inspect(folder)
    assert not found["ok"] and says in found["problem"] and found["copies"] == []
    with pytest.raises(migrate.MigrateError, match=says):
        migrate.apply(folder, tmp_path / "home")
    assert not (tmp_path / "home").exists()


# ------------------------------------------------------------------ the copy
def test_apply_copies_the_settings_and_leaves_the_old_folder_as_it_was(old, vault, tmp_path, caplog):
    home = tmp_path / "home"
    before = snapshot(old)
    with caplog.at_level(logging.DEBUG, logger="vault_ingest"):
        done = migrate.apply(old, home)
    assert snapshot(old) == before                                           # only read: same bytes, same times
    assert done["copied"] == [".env", "companion.toml", "state/phone_imports.json", "state/phone_seen.json"]
    assert done["backed_up"] == [] and done["backup"] is None
    assert (home / ".env").read_bytes() == (old / ".env").read_bytes()       # comments and all
    assert dotenv_values(home / ".env")["ANTHROPIC_API_KEY"] == API_KEY      # carried over, never shown
    assert json.loads((home / "state" / "phone_imports.json").read_text(encoding="utf-8")) == LEDGER
    assert (home / "state" / "phone_seen.json").is_file() and (home / "companion.toml").is_file()
    assert not (home / "state" / "llama-server.json").exists() and not (home / "state" / "captures").exists()
    assert not list(home.rglob("*.tmp"))
    assert "Brought settings over" in caplog.text
    for secret in (API_KEY, SERVER_LOGIN):
        assert secret not in caplog.text and secret not in json.dumps(done)


def test_a_windows_env_with_backslash_paths_arrives_unchanged(tmp_path):
    # \n, \t and \U in the path must stay letters; the file keeps its Windows line ends
    raw = r"C:\Users\name\Documents\new vault\table"
    folder = tmp_path / "old"
    (folder / "state").mkdir(parents=True)
    text = f"VAULT_PATH={raw}\r\nLLM_MODE=cloud\r\nRECORDINGS_FOLDER=D:\\Recordings\\meetily\r\nPROMPTS_DIR=C:\\tools\\prompts\r\n"
    (folder / ".env").write_bytes(text.encode("utf-8"))
    found = migrate.inspect(folder)
    assert found["ok"] and found["vault"]["path"] == raw and found["recordings_folder"] == "D:\\Recordings\\meetily"
    migrate.apply(folder, tmp_path / "home")
    assert (tmp_path / "home" / ".env").read_bytes() == text.encode("utf-8")
    env = dotenv_values(tmp_path / "home" / ".env")
    assert env["VAULT_PATH"] == raw and env["PROMPTS_DIR"] == "C:\\tools\\prompts"


def test_a_missing_ledger_is_said_and_nothing_is_made_up(old, tmp_path):
    (old / "state" / "phone_imports.json").unlink()
    (old / "state" / "phone_seen.json").unlink()
    found = migrate.inspect(old)
    assert found["ok"] and found["ledger"] is None
    assert any("No phone import list" in note for note in found["notes"])
    done = migrate.apply(old, tmp_path / "home")
    assert done["copied"] == [".env", "companion.toml"] and not (tmp_path / "home" / "state").exists()


def test_a_partial_folder_with_only_env_is_enough(tmp_path, vault):
    folder = tmp_path / "old"
    folder.mkdir()
    (folder / ".env").write_text(f"VAULT_PATH={vault}\n", encoding="utf-8")
    found = migrate.inspect(folder)
    assert found["ok"] and found["phone"] is None and found["recordings_folder"] is None
    assert any("No companion.toml" in note for note in found["notes"])
    assert migrate.apply(folder, tmp_path / "home")["copied"] == [".env"]
    assert not (tmp_path / "home" / "companion.toml").exists()               # the engine puts its default there


def test_an_unreadable_ledger_is_still_copied_as_it_is(old, tmp_path):
    (old / "state" / "phone_imports.json").write_text("{half", encoding="utf-8")
    assert migrate.inspect(old)["ledger"] == {"recordings": None}
    migrate.apply(old, tmp_path / "home")
    assert (tmp_path / "home" / "state" / "phone_imports.json").read_text(encoding="utf-8") == "{half"


def test_a_companion_toml_the_engine_could_not_start_with_is_left_behind(old, tmp_path):
    (old / "companion.toml").write_text("[detection\npoll_seconds = 3\n", encoding="utf-8")
    found = migrate.inspect(old)
    assert found["ok"] and any("companion.toml is not copied" in note for note in found["notes"])
    assert "companion.toml" not in migrate.apply(old, tmp_path / "home")["copied"]
    assert not (tmp_path / "home" / "companion.toml").exists()


def test_a_relative_vault_path_becomes_the_full_path_in_the_copy(tmp_path):
    folder = tmp_path / "tools" / "vault-ingest"
    folder.mkdir(parents=True)
    (tmp_path / "tools" / "My Vault" / "Clients").mkdir(parents=True)
    (folder / ".env").write_text("VAULT_PATH=../My Vault\nLLM_MODE=cloud\n", encoding="utf-8")
    found = migrate.inspect(folder)
    assert found["vault"]["path"] == str(tmp_path / "tools" / "My Vault") and found["vault"]["exists"]
    migrate.apply(folder, tmp_path / "home")
    assert dotenv_values(tmp_path / "home" / ".env")["VAULT_PATH"] == str(tmp_path / "tools" / "My Vault")
    assert (folder / ".env").read_text(encoding="utf-8") == "VAULT_PATH=../My Vault\nLLM_MODE=cloud\n"


def test_files_already_in_the_settings_folder_are_kept_as_a_backup(old, tmp_path):
    home = tmp_path / "home"
    (home / "state").mkdir(parents=True)
    (home / ".env").write_text("RECORDINGS_FOLDER=/somewhere\n", encoding="utf-8")
    (home / "state" / "phone_imports.json").write_text(json.dumps(LEDGER), encoding="utf-8")     # same content
    done = migrate.apply(old, home, now=dt.datetime(2026, 12, 20, 9, 30, 0))
    assert done["backed_up"] == [".env"] and done["backup"] == str(home / "state" / "backup-20261220-093000")
    assert (home / "state" / "backup-20261220-093000" / ".env").read_text(encoding="utf-8") == "RECORDINGS_FOLDER=/somewhere\n"
    assert dotenv_values(home / ".env")["ME_NAME"] == "Jane"


def test_the_apps_own_folder_cannot_be_imported_into_itself(old):
    with pytest.raises(migrate.MigrateError, match="already keeps its settings"):
        migrate.apply(old, old)


def test_likely_folders_are_offered_only_when_they_look_like_an_install(tmp_path, vault):
    user = tmp_path / "user"
    real, elsewhere = user / "Desktop" / "Projects" / "vault-ingest", tmp_path / "D" / "tools" / "vi"
    for folder in (real, elsewhere):
        (folder / "state").mkdir(parents=True)
        write_env(folder, vault)
    (user / "Documents" / "vault-ingest").mkdir(parents=True)                 # a folder of that name, no settings
    (user / "vault-ingest").mkdir()
    (user / "vault-ingest" / ".env").write_text("X=1\n")                        # some other project's .env
    assert migrate.candidates(user) == [real]
    assert migrate.candidates(user, extra=[elsewhere, real]) == [elsewhere, real]   # the old tasks' folder first


def test_loading_the_copy_keeps_what_the_app_set_for_this_engine(tmp_path, monkeypatch):
    for key in ("VAULT_INGEST_HOME", "ME_NAME", "TRANSCRIBE_LANGUAGE"):
        monkeypatch.setenv(key, "before")
    (tmp_path / ".env").write_text("VAULT_INGEST_HOME=/old\nME_NAME=Jane\n", encoding="utf-8")
    migrate.load_into_environment(tmp_path / ".env")
    import os
    assert os.environ["ME_NAME"] == "Jane" and os.environ["VAULT_INGEST_HOME"] == "before"
    assert os.environ["TRANSCRIBE_LANGUAGE"] == "before"


# ------------------------------------------------------------------ the old scheduled tasks
def task_xml(enabled: bool = True, folder: str = r"C:\Users\name\Desktop\Projects\vault-ingest",
             arguments: str = "-m vault_ingest companion") -> str:
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <Triggers>
    <LogonTrigger>
      <Enabled>true</Enabled>
      <UserId>PC\\name</UserId>
    </LogonTrigger>
  </Triggers>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <Enabled>{'true' if enabled else 'false'}</Enabled>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>{folder}\\.venv\\Scripts\\pythonw.exe</Command>
      <Arguments>{arguments}</Arguments>
      <WorkingDirectory>{folder}</WorkingDirectory>
    </Exec>
  </Actions>
</Task>"""


class FakeScheduler:
    """Stands in for schtasks.exe: remembers every call, and whether each task is enabled."""

    def __init__(self, tasks: dict[str, bool], denied: bool = False):
        self.tasks, self.denied, self.calls = dict(tasks), denied, []

    def __call__(self, args: list[str]) -> tuple[int, str]:
        self.calls.append(args)
        verb, name = args[0], args[args.index("/TN") + 1]
        if name not in self.tasks:
            return 1, "ERROR: The system cannot find the file specified."
        if verb == "/Query":
            return 0, task_xml(self.tasks[name])
        if verb == "/End":
            return 0, "SUCCESS: The scheduled task has been terminated successfully."
        if verb == "/Change" and "/DISABLE" in args:
            if self.denied:
                return 1, "ERROR: Access is denied."
            self.tasks[name] = False
            return 0, "SUCCESS: The parameters of scheduled task have been changed."
        raise AssertionError(f"unexpected schtasks call: {args}")


def test_old_tasks_are_found_with_their_folder_and_state():
    run = FakeScheduler({"Meeting companion": True, "Vault ingest watcher": False})
    rows = migrate.old_tasks(run, windows=True)
    assert [(r["name"], r["enabled"], r["role"], r["conflict"]) for r in rows] == [
        ("Meeting companion", True, "companion", True), ("Vault ingest watcher", False, "watcher", True)]
    assert rows[0]["folder"] == r"C:\Users\name\Desktop\Projects\vault-ingest"
    assert rows[0]["enable_command"] == 'schtasks /Change /TN "Meeting companion" /ENABLE'
    assert migrate.task_folders(rows) == [Path(r"C:\Users\name\Desktop\Projects\vault-ingest")] * 2
    assert all(call[0] == "/Query" for call in run.calls) and len(run.calls) == len(migrate.OLD_TASKS)


def test_nothing_is_asked_of_the_scheduler_off_windows():
    run = FakeScheduler({"Meeting companion": True})
    assert migrate.old_tasks(run, windows=False) == [] and run.calls == []


def test_a_task_is_ended_and_disabled_never_deleted():
    run = FakeScheduler({"Meeting companion": True, "Vault ingest watcher": True})
    done = migrate.disable_task("Meeting companion", run)
    assert done["disabled"] and done["ended"] and done["error"] is None
    assert run.calls == [["/Query", "/TN", "Meeting companion", "/XML"], ["/End", "/TN", "Meeting companion"],
                         ["/Change", "/TN", "Meeting companion", "/DISABLE"],
                         ["/Query", "/TN", "Meeting companion", "/XML"]]
    assert run.tasks == {"Meeting companion": False, "Vault ingest watcher": True}       # the other one is untouched
    assert not any("/Delete" in call or "/Create" in call for call in run.calls)
    assert "/ENABLE" in done["enable_command"]


def test_only_the_known_task_names_are_ever_touched():
    run = FakeScheduler({"Backup": True})
    with pytest.raises(ValueError):
        migrate.disable_task("Backup", run)
    with pytest.raises(ValueError):
        migrate.disable_task('Meeting companion" /F & del', run)
    assert run.calls == [] and run.tasks == {"Backup": True}


def test_a_task_windows_will_not_change_is_reported_not_claimed():
    run = FakeScheduler({"Meeting companion": True}, denied=True)
    done = migrate.disable_task("Meeting companion", run)
    assert not done["disabled"] and "Access is denied" in done["error"] and "administrator" in done["error"]
    gone = migrate.disable_task("Vault ingest watcher", run)
    assert gone["found"] is False and not gone["disabled"]
    assert not any("/Delete" in call for call in run.calls)
