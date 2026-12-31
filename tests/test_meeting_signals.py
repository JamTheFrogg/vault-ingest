"""Microphone detection (WhatsApp and any other call app), participant screenshots, popup reopen."""
import dataclasses
import datetime as dt
import json
import time
from pathlib import Path

import pytest
from PIL import Image

from vault_ingest.clients import meeting_key
from vault_ingest.config import PROJECT_DIR
from vault_ingest.meeting_signals import MicUser, MicWatcher, classify, is_active
from vault_ingest.schemas import ScreenshotDescription
from vault_ingest.screenshots import ScreenshotWatcher
from vault_ingest.sessions import SessionStore
from vault_ingest.vault import Vault
from vault_ingest.watcher_meetings import Companion, Window, load_config, mic_match

WHATSAPP = MicUser("5319275A.WhatsAppDesktop_cv1g1gvanyjgm")
CHROME = MicUser(r"C:\Program Files\Google\Chrome\Application\chrome.exe")
MEETILY = MicUser(r"C:\Users\jane\AppData\Local\meetily\meetily.exe")
TEAMS = MicUser("MSTeams_8wekyb3d8bbwe")
UNKNOWN = MicUser(r"C:\Tools\SomeCaller\caller.exe")


@pytest.fixture(scope="module")
def cfg():
    return load_config(PROJECT_DIR / "companion.toml")


def test_registry_marks_an_app_active_while_stop_is_zero():
    assert is_active(133000000000000000, 0)
    assert not is_active(133000000000000000, 133000000000000500)
    assert not is_active(0, 0)


def test_known_apps_are_named_and_meetily_is_ignored(cfg):
    assert classify(cfg.mic, WHATSAPP).app == "WhatsApp"
    assert classify(cfg.mic, CHROME).app == "Browser call"
    assert classify(cfg.mic, TEAMS).app == "Teams"
    assert classify(cfg.mic, UNKNOWN) is None
    assert classify(dataclasses.replace(cfg.mic, any_app=True), UNKNOWN).app == "Call (caller)"
    watcher = MicWatcher(cfg.mic, reader=lambda: [MEETILY], clock=lambda: 0)
    assert watcher(0) == [] and watcher(100) == []


def test_ignoring_steam_does_not_ignore_teams(cfg):
    steam = MicUser(r"C:\Program Files (x86)\Steam\steam.exe")
    watcher = MicWatcher(cfg.mic, reader=lambda: [TEAMS, steam])
    watcher(0)
    assert watcher(100) == [TEAMS]


def test_microphone_must_be_held_before_it_counts(cfg):
    users = [WHATSAPP]
    watcher = MicWatcher(cfg.mic, reader=lambda: users)
    assert watcher(0) == []
    assert watcher(10) == []                                 # a voice message
    assert watcher(cfg.mic.start_after_seconds) == [WHATSAPP]
    users.clear()
    assert watcher(30) == []


def test_whatsapp_call_is_named_after_the_contact_window(cfg):
    windows = [Window(5, 50, "WhatsApp.Root.exe", "WhatsApp"),
               Window(6, 50, "WhatsApp.Root.exe", "Ivan Šimić"),
               Window(7, 70, "chrome.exe", "Inbox - Gmail - Google Chrome")]
    m = mic_match(cfg.mic, [WHATSAPP], windows)
    assert m.app == "WhatsApp" and m.window.title == "Ivan Šimić" and m.window.process == "WhatsApp.Root.exe"
    assert meeting_key("WhatsApp", "Ivan Šimić") == "whatsapp:ivan simic"
    assert meeting_key("WhatsApp", "WhatsApp") is None


def test_browser_call_is_named_after_the_call_tab(cfg):
    m = mic_match(cfg.mic, [CHROME], [Window(7, 70, "chrome.exe", "Inbox - Gmail - Google Chrome"),
                                      Window(8, 70, "chrome.exe", "WhatsApp - Google Chrome")])
    assert m.app == "Browser call" and m.window.title == "WhatsApp - Google Chrome"


@pytest.mark.parametrize("title", ["Meet - Weekly sync - Google Chrome", "WhatsApp - Google Chrome",
                                   "(2) WhatsApp - Google Chrome", "Discord | #general | Team - Google Chrome",
                                   "Weekly sync - Zoom - Google Chrome", "Chat | Microsoft Teams - Google Chrome"])
def test_a_call_service_in_the_browser_counts(cfg, title):
    assert mic_match(cfg.mic, [CHROME], [Window(7, 70, "chrome.exe", title)]) is not None


@pytest.mark.parametrize("title", ["Inbox - Gmail - Google Chrome", "ChatGPT - Google Chrome", "Call me maybe - YouTube"])
def test_the_microphone_on_another_page_is_not_a_call(cfg, title):
    others = [Window(8, 80, "Discord.exe", "#general - Discord")]     # an open Discord window is not the browser's
    assert mic_match(cfg.mic, [CHROME], [Window(7, 70, "chrome.exe", title), *others]) is None


def test_browser_calls_still_count_where_titles_cannot_be_read(cfg):
    assert mic_match(cfg.mic, [CHROME], []).app == "Browser call"    # Wayland


def test_only_listed_apps_open_the_popup(cfg):
    game = MicUser(r"C:\Games\Sandfall\Binaries\Win64\SandFall-Win64-Shipping.exe")
    viber = MicUser(r"C:\Users\jane\AppData\Local\Viber\Viber.exe")
    assert mic_match(cfg.mic, [UNKNOWN, game, viber], []) is None


def test_a_browser_call_goes_on_in_a_background_tab_while_the_microphone_is_held(cfg, vault, settings):
    system_vault = Vault(vault, ("00_Inbox", "_System"))
    users, shown = [CHROME], []
    c = Companion(settings, dataclasses.replace(cfg, screenshot_folder=vault / "nope"), system_vault,
                  SessionStore(vault / "_System/meetings", system_vault), on_started=shown.append,
                  mic=MicWatcher(cfg.mic, reader=lambda: users))
    base = time.time()
    for k in range(0, 10):
        c.tick(base + 3 * k, [Window(7, 70, "chrome.exe", "WhatsApp - Google Chrome")])
    for k in range(10, 60):                                   # Gmail in front for 150 s, the call goes on
        c.tick(base + 3 * k, [Window(7, 70, "chrome.exe", "Inbox - Gmail - Google Chrome")])
    assert len(shown) == 1 and c.session is shown[0]
    users.clear()
    for k in range(60, 90):
        c.tick(base + 3 * k, [Window(7, 70, "chrome.exe", "Inbox - Gmail - Google Chrome")])
    assert len(shown) == 1 and c.session is None


def test_listed_apps_win_over_unknown_ones(cfg):
    assert mic_match(cfg.mic, [UNKNOWN, WHATSAPP], []).app == "WhatsApp"


def test_companion_starts_a_whatsapp_meeting_from_the_microphone(cfg, vault, settings):
    system_vault = Vault(vault, ("00_Inbox", "_System"))
    store = SessionStore(vault / "_System/meetings", system_vault)
    users, shown = [WHATSAPP], []
    watcher = MicWatcher(cfg.mic, reader=lambda: users)
    c = Companion(settings, dataclasses.replace(cfg, screenshot_folder=vault / "nope"), system_vault, store,
                  on_started=shown.append, mic=watcher)
    windows = [Window(6, 50, "WhatsApp.Root.exe", "Alex")]
    base = time.time()
    for k in range(0, 10):                                    # 27 s of the microphone being held
        c.tick(base + 3 * k, windows)
    assert [s.app for s in shown] == ["WhatsApp"] and shown[0].window_title == "Alex"
    assert c.latest_session() is shown[0]
    users.clear()
    for k in range(10, 40):
        c.tick(base + 3 * k, windows)
    assert c.session is None
    assert c.latest_session() is shown[0]                     # the tray icon can still reopen it


def test_participant_capture_is_attached_to_the_meeting(vault, tmp_path):
    from vault_ingest.sessions import Session, to_local

    system_vault = Vault(vault, ("00_Inbox", "_System"))
    store = SessionStore(vault / "_System/meetings", system_vault)
    session = store.start("Teams", "Meeting with Alex | Microsoft Teams", "ms-teams.exe",
                          to_local(time.time() - 60))
    shots = ScreenshotWatcher(tmp_path / "snips", vault / "_System/screenshots", system_vault, store,
                              lambda: [session])
    capture = tmp_path / "capture.png"
    Image.new("RGB", (40, 30), (10, 10, 200)).save(capture)
    entry = shots.add_capture(capture)
    assert entry["kind"] == "participants" and entry["session"] == session.id
    data = json.loads(session.path.read_text(encoding="utf-8"))
    assert data["screenshots"][0]["kind"] == "participants"
    assert data["screenshots"][0]["path"].endswith("participants.png")


def test_people_are_cleaned():
    d = ScreenshotDescription(caption="Teams grid", people=["Ivan Šimić", " ivan  šimić ", "", "Omar"])
    assert d.people == ["Ivan Šimić", "Omar"]
    assert ScreenshotDescription(caption="x", people="Ivan, Omar; Nina").people == ["Ivan", "Omar", "Nina"]
    assert ScreenshotDescription(caption="x").people == []


def test_skip_while_gaming_mutes_the_microphone_while_a_game_runs(cfg, vault, settings):
    assert not cfg.mic.skip_while_gaming                      # off in the shipped file
    cfg = dataclasses.replace(cfg, mic=dataclasses.replace(cfg.mic, skip_while_gaming=True))
    system_vault = Vault(vault, ("00_Inbox", "_System"))
    store = SessionStore(vault / "_System/meetings", system_vault)
    users, shown = [WHATSAPP], []
    game = {"name": "UAGame.exe"}
    watcher = MicWatcher(cfg.mic, reader=lambda: users)
    c = Companion(settings, dataclasses.replace(cfg, screenshot_folder=vault / "nope"), system_vault, store,
                  on_started=shown.append, mic=watcher, gaming=lambda now: game["name"])
    windows = [Window(6, 50, "WhatsApp.Root.exe", "Alex")]
    base = time.time()
    for k in range(0, 20):
        c.tick(base + 3 * k, windows)
    assert shown == [] and c.session is None
    game["name"] = None                                       # game closed: the call counts again
    for k in range(20, 30):
        c.tick(base + 3 * k, windows)
    assert [s.app for s in shown] == ["WhatsApp"]


def test_game_probe_uses_the_gpu_rules(monkeypatch):
    from vault_ingest.gpu import GpuRules, Proc
    from vault_ingest.watcher_meetings import GameProbe

    procs = [Proc(1, "UAGame.exe", r"C:\Program Files (x86)\Steam\steamapps\common\ABInfinite\UAGame.exe")]
    monkeypatch.setattr("vault_ingest.gpu.list_processes", lambda: procs)
    probe = GameProbe(GpuRules())
    assert probe.running(0) == "UAGame.exe"
    procs.clear()
    assert probe.running(10) == "UAGame.exe"                  # cached for 30 s
    assert probe.running(31) is None
