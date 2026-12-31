"""Keeping the computer usable: the video-memory floor, one model on the card at a time, waiting for an idle PC,
the user's priority list, and the settings that control them (Settings > Performance). No GPU needed."""
import asyncio
import dataclasses
import os

import pytest
from starlette.testclient import TestClient

from conftest import TEMPLATE  # noqa: F401  (keeps the fixture module imported before ours)
from test_gpu import local
from vault_ingest import guard, perf
from vault_ingest.app import Engine
from vault_ingest.config import PROJECT_DIR
from vault_ingest.gpu import (STATE_NAME, GpuRules, GpuService, GpuStateStore, Proc, detect_busy, rules_with_env,
                              running_apps)
from vault_ingest.server import make_app
from vault_ingest.vault import Vault
from vault_ingest.watcher_meetings import load_config

TOKEN = "t"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
MODEL_MB, PROJECTOR_MB = 6700, 900


# ------------------------------------------------------------------ the floor: what loads, with how many layers
@pytest.mark.parametrize("total, used, model_mb, whole, device", [
    (8192, 900, 6700, False, "gpu"),     # the owner's 8 GB card with the 12B: part of it, never all
    (8192, 900, 3500, True, "gpu"),      # the light model fits whole with 2 GB left
    (8192, 5200, 3500, False, "cpu"),    # other apps hold the card: nothing useful is left, so the processor
    (4096, 700, 3500, False, "cpu"),     # 4 GB card
    (24576, 900, 6700, True, "gpu"),     # a large card keeps everything on it
])
def test_the_load_plan_keeps_the_floor(total, used, model_mb, whole, device):
    plan = perf.plan_load(total_mb=total, used_mb=used, floor_mb=2048, model_mb=model_mb, projector_mb=PROJECTOR_MB)
    assert plan.device == device
    if device == "cpu":
        assert plan.layers == 0 and not plan.projector_on_card
        assert "processor" in plan.reason
        return
    assert plan.fit_target_mb >= 2048                                  # llama-server is told to leave the floor
    assert (plan.share == 1.0) is whole
    if not whole:
        assert plan.share < 1.0 and "processor" in plan.reason and not plan.projector_on_card


def test_a_load_that_took_too_much_is_repeated_with_fewer_layers():
    # 8 GB card, 36 of 40 layers on it, 1.2 GB free: 2 GB must stay free
    fewer = perf.fewer_layers(total_mb=8192, used_mb=7000, floor_mb=2048, offloaded=(36, 40), model_mb=6700)
    assert fewer is not None and fewer < 36
    used_after = 7000 - (36 - fewer) * 6700 / 40                       # each layer given back frees about this much
    assert 8192 - used_after >= 2048 - perf.FLOOR_TOLERANCE_MB
    assert perf.fewer_layers(total_mb=8192, used_mb=5000, floor_mb=2048, offloaded=(36, 40), model_mb=6700) is None
    assert perf.fewer_layers(total_mb=8192, used_mb=8000, floor_mb=2048, offloaded=(0, 40), model_mb=6700) is None
    assert perf.fewer_layers(total_mb=8192, used_mb=8000, floor_mb=2048, offloaded=None, model_mb=6700,
                             ours_mb=6000) == 0                        # unknown layers: all of it goes back


def test_the_floor_check_reads_nothing_it_cannot_read():
    assert perf.floor_holds(8192, 6000, 2048) is True
    assert perf.floor_holds(8192, 6300, 2048) is False
    assert perf.floor_holds(None, None, 2048) is None


def test_whisper_never_breaks_the_floor_by_default():
    both = [("cuda", "float16"), ("cuda", "int8_float16"), ("cpu", "int8")]
    kept, note = perf.plan_whisper(both, total_mb=24576, used_mb=900, floor_mb=2048, model_name="large-v3")
    assert kept == both and note is None
    kept, note = perf.plan_whisper(both, total_mb=8192, used_mb=2000, floor_mb=2048, model_name="large-v3")
    assert kept == [("cuda", "int8_float16"), ("cpu", "int8")] and "smaller number format" in note
    kept, note = perf.plan_whisper(both, total_mb=8192, used_mb=3500, floor_mb=2048, model_name="large-v3")
    assert kept == [("cpu", "int8")] and "processor" in note           # never loaded anyway
    kept, _ = perf.plan_whisper([("cuda", "float16")], total_mb=8192, used_mb=3500, floor_mb=2048,
                                model_name="large-v3")
    assert all(dev != "cuda" for dev, _ in kept)                       # also when the card was asked for by name


def test_the_floor_defaults_to_2_gb_and_follows_the_setting():
    assert perf.perf_from_env({}).floor_mb == 2048
    assert perf.perf_from_env({perf.KEY_FLOOR: "3072"}).floor_mb == 3072
    assert perf.perf_from_env({perf.KEY_FLOOR: "junk"}).floor_mb == 2048


# ------------------------------------------------------------------ one model on the card at a time
def test_the_chat_model_and_whisper_never_hold_the_card_together(tmp_path):
    store = GpuStateStore(tmp_path / STATE_NAME)
    me, other = os.getpid(), os.getppid()                              # two live processes
    assert store.claim_chat(other) is None
    assert store.claim_transcription(me) is False                      # the chat model is on the card
    store.release_chat(other)
    assert store.claim_transcription(me) is True
    assert store.claim_chat(other) == "transcription"                  # Whisper has it now
    store.update(transcribing=False, transcribing_pid=0)
    assert store.claim_chat(other) is None
    store.claim_pause(reason="x", manual=True, until=None)
    assert store.claim_chat(other) == "paused"                         # nothing loads while paused


# ------------------------------------------------------------------ idle waiting and "Run now"
@pytest.fixture
def idle_service(vault, tmp_path, monkeypatch):
    monkeypatch.setattr(guard, "read_memory", lambda vram=None: guard.Reading(ram_total=32000, ram_free=16000))
    env = tmp_path / ".env"
    env.write_text("GPU_IDLE_ONLY=true\nGPU_IDLE_MINUTES=3\n", encoding="utf-8")
    away = {"seconds": 5.0}
    svc = GpuService(local(vault), GpuRules(), Vault(vault, ("00_Inbox", "_System", "Clients")),
                     detect=lambda: None, env_file=env, idle=lambda: away["seconds"],
                     meetings_dir=vault / "_System" / "no-meetings")
    svc.manager.unload_chat = lambda: None

    def at(seconds, now=0):
        away["seconds"] = seconds
        svc._idle_read = None
        svc.tick(now)
        return svc.store.load()

    svc.at = at
    return svc


def test_work_waits_while_the_user_is_at_the_pc_and_goes_when_they_are_away(idle_service):
    svc = idle_service
    svc.store.update(inbox=2)
    assert svc.at(30).wait == "idle"                                    # the screen says why
    assert svc.at(179).wait == "idle"
    assert svc.at(181).wait == ""                                      # away for more than three minutes
    assert svc.at(10).wait == "idle"                                   # back again: it yields


def test_work_that_waits_for_free_memory_says_so(idle_service, monkeypatch):
    svc = idle_service
    svc.store.update(inbox=1)
    monkeypatch.setattr(guard, "read_memory", lambda vram=None: guard.Reading(ram_total=32000, ram_free=900))
    assert svc.start_blocked() == "memory"
    assert svc.at(9999).wait == "memory"                               # also when nobody is at the PC
    svc.store.update(phase="processing")
    assert svc.at(9999).wait == ""                                     # a model of ours takes the memory: no reason to wait
    svc.store.update(phase="idle")
    monkeypatch.setattr(guard, "read_memory", lambda vram=None: guard.Reading(ram_total=32000, ram_free=16000))
    assert svc.at(9999).wait == ""


def test_run_now_overrides_the_idle_rule_for_the_current_job_only(idle_service):
    svc = idle_service
    svc.store.update(inbox=1)
    assert svc.at(10).wait == "idle"
    svc.run_now()
    state = svc.at(10, now=1)
    assert state.run_now and state.wait == "" and not svc.idle_wait()
    svc.store.update(inbox=0)                                          # the job is done
    svc.at(10, now=2)
    assert svc.store.load().run_now                                    # still on for a moment
    state = svc.at(10, now=2 + 91)
    assert not state.run_now                                           # over: the next job waits again
    svc.store.update(inbox=1)
    assert svc.at(10, now=200).wait == "idle"


def test_the_idle_rule_is_off_when_the_setting_says_so_and_when_the_system_cannot_tell(idle_service, tmp_path):
    svc = idle_service
    svc.store.update(inbox=1)
    (tmp_path / ".env").write_text("GPU_IDLE_ONLY=false\n", encoding="utf-8")
    svc._env_stamp = None
    assert svc.at(5).wait == ""
    (tmp_path / ".env").write_text("GPU_IDLE_ONLY=true\n", encoding="utf-8")
    svc._env_stamp = None
    svc._idle = lambda: None
    svc._idle_read = None
    svc.tick(0)
    assert svc.store.load().wait == ""                                 # unknown idle time never blocks work


def test_idle_waiting_is_on_by_default_only_for_the_built_in_engine_on_a_small_card():
    assert perf.idle_by_default(builtin=True, vram_mb=8192) is True
    assert perf.idle_by_default(builtin=True, vram_mb=6144) is True
    assert perf.idle_by_default(builtin=True, vram_mb=12288) is False
    assert perf.idle_by_default(builtin=True, vram_mb=None) is False
    assert perf.idle_by_default(builtin=False, vram_mb=8192) is False


# ------------------------------------------------------------------ the priority list
def test_a_listed_app_pauses_processing_and_the_end_of_it_resumes(vault, tmp_path):
    rules = rules_with_env(GpuRules(), {perf.KEY_APPS: "Editor.exe|Resolve.exe"})
    assert rules.priority_apps == ("Editor.exe", "Resolve.exe")
    running = [Proc(1, "explorer.exe", "C:\\Windows\\explorer.exe"), Proc(2, "resolve.EXE", "C:\\Tools\\resolve.exe")]
    hit = detect_busy(running, None, None, True, rules, for_pause=True)
    assert hit and hit.kind == "app" and hit.reason() == "resolve.EXE is running"
    assert detect_busy(running[:1], None, None, True, rules, for_pause=True) is None
    assert detect_busy(running, None, None, True, rules) is None       # call detection ignores the list

    seen = {"hit": hit}
    svc = GpuService(local(vault), rules, Vault(vault, ("00_Inbox", "_System", "Clients")), detect=lambda: seen["hit"],
                     env_file=tmp_path / "none.env", meetings_dir=vault / "_System" / "no-meetings",
                     idle=lambda: None)
    svc.manager.unload_chat = lambda: None
    svc._announce = lambda text, auto=False: None
    svc.tick(0)
    state = svc.store.load()
    assert state.paused and not state.manual and state.reason == "resolve.EXE is running"
    seen["hit"] = None
    svc.tick(10)
    assert svc.store.load().paused                                     # waits a minute before it resumes
    svc.tick(80)
    assert not svc.store.load().paused


def test_games_and_fullscreen_switches_and_the_list_are_read_from_the_settings():
    off = rules_with_env(GpuRules(), {perf.KEY_GAMES: "false", perf.KEY_FULLSCREEN: "false", perf.KEY_APPS: ""})
    assert off.games is False and off.fullscreen is False and off.priority_apps == ()
    zomboid = [Proc(1, "ProjectZomboid64.exe", "C:\\Games\\ProjectZomboid64.exe")]
    assert detect_busy(zomboid, None, None, True, GpuRules(), for_pause=True) is not None
    assert detect_busy(zomboid, None, None, True, off, for_pause=True) is None


def test_the_picker_lists_programs_with_a_window_first_and_hides_system_ones():
    procs = [Proc(10, "zeta.exe", "C:\\Apps\\zeta.exe"), Proc(11, "alpha.exe", "C:\\Apps\\alpha.exe"),
             Proc(12, "svchost.exe", "C:\\Windows\\System32\\svchost.exe"), Proc(13, "alpha.exe", "C:\\Apps\\alpha.exe"),
             Proc(14, "python.exe", "C:\\Python\\python.exe")]
    rows = running_apps(procs, window_pids={10})
    assert [r["name"] for r in rows] == ["zeta.exe", "alpha.exe"] and rows[0]["window"] is True


def test_a_picked_file_becomes_its_program_name():
    assert perf.app_name('"C:\\Tools\\Editor\\Editor.exe"') == "Editor.exe"
    assert perf.app_name("/usr/bin/blender") == "blender"
    for bad in ("", "a|b.exe", "C:\\Tools\\"):
        with pytest.raises(ValueError):
            perf.app_name(bad)


# ------------------------------------------------------------------ the API
@pytest.fixture
def engine(vault, settings, tmp_path):
    cfg = dataclasses.replace(load_config(PROJECT_DIR / "companion.toml"), screenshot_folder=vault / "nope")
    return Engine(settings, cfg, data_dir=tmp_path / "home", env_file=tmp_path / "app.env")


@pytest.fixture
def client(engine):
    engine._hardware = {"gpu": "nvidia", "vram_mb": 8192, "small_card": True, "recommend": "gemma-4-e4b"}
    return TestClient(make_app(engine, TOKEN), base_url="http://127.0.0.1")


def test_settings_start_at_the_defaults(client):
    data = client.get("/settings/gpu", headers=AUTH).json()
    assert data["floor_mb"] == 2048 and data["idle_only"] is None and data["idle_minutes"] == 3
    assert data["priority_apps"] == [] and data["games"] is True and data["fullscreen"] is True
    assert data["notify"] is False and data["card_mb"] == 8192 and data["small_card"] is True
    assert data["state"]["paused"] is False
    assert client.get("/settings/gpu").status_code == 401


def test_settings_round_trip_through_the_env_file(client, engine):
    body = {"floor_mb": 3072, "idle_only": True, "idle_minutes": 5, "games": False, "fullscreen": False,
            "notify": True, "priority_apps": ["C:\\Tools\\Editor.exe", "resolve.exe", "EDITOR.exe"]}
    got = client.patch("/settings/gpu", json=body, headers=AUTH).json()
    assert got["floor_mb"] == 3072 and got["idle_only"] is True and got["idle_minutes"] == 5
    assert got["priority_apps"] == ["Editor.exe", "resolve.exe"]       # file names, no repeats
    assert got["games"] is False and got["fullscreen"] is False and got["notify"] is True
    assert client.get("/settings/gpu", headers=AUTH).json() == got
    # the running engine reads the same file
    values = perf.read_env(engine.env_file)
    assert perf.perf_from_env(values).floor_mb == 3072 and perf.perf_from_env(values).idle_only is True
    assert rules_with_env(GpuRules(), values).priority_apps == ("Editor.exe", "resolve.exe")
    back = client.patch("/settings/gpu", json={"idle_only": None, "priority_apps": [], "games": True},
                        headers=AUTH).json()
    assert back["idle_only"] is None and back["priority_apps"] == [] and back["games"] is True
    assert back["floor_mb"] == 3072                                    # untouched settings stay


def test_the_idle_default_follows_the_card_and_the_engine(client, engine):
    assert client.get("/settings/gpu", headers=AUTH).json()["idle_effective"] is False       # not the built-in engine
    engine.s.llm_mode, engine.s.local_engine = "local", "builtin"
    data = client.get("/settings/gpu", headers=AUTH).json()
    assert data["idle_default"] is True and data["idle_effective"] is True and data["idle_only"] is None
    client.patch("/settings/gpu", json={"idle_only": False}, headers=AUTH)
    assert client.get("/settings/gpu", headers=AUTH).json()["idle_effective"] is False


@pytest.mark.parametrize("body", [{"floor_mb": -1}, {"floor_mb": "2"}, {"floor_mb": True}, {"idle_minutes": 0},
                                  {"idle_only": "yes"}, {"priority_apps": "x.exe"}, {"priority_apps": ["a|b"]},
                                  {"games": 1}, {"nothing": 1}])
def test_bad_settings_are_refused_and_nothing_is_written(client, engine, body):
    assert client.patch("/settings/gpu", json={"floor_mb": 4096, **body}, headers=AUTH).status_code == 400
    assert not engine.env_file.exists()


def test_a_very_low_floor_is_allowed_but_the_screen_gets_a_warning(client):
    assert client.patch("/settings/gpu", json={"floor_mb": 512}, headers=AUTH).json()["floor_note"]
    assert client.patch("/settings/gpu", json={"floor_mb": 0}, headers=AUTH).json()["floor_note"]
    assert client.patch("/settings/gpu", json={"floor_mb": 2048}, headers=AUTH).json()["floor_note"] is None


def test_pause_resume_and_run_now_reach_the_shared_state(client, engine):
    store = engine.gpu_state
    paused = client.post("/gpu/pause", json={}, headers=AUTH).json()
    assert paused["paused"] and paused["manual"] and paused["until"] is None
    assert client.post("/gpu/pause", json={"hours": 1}, headers=AUTH).json()["until"] > 0
    assert client.post("/gpu/pause", json={"hours": 99}, headers=AUTH).status_code == 400
    client.post("/gpu/run-now", headers=AUTH)
    assert store.load().run_now and store.load().paused                # a pause by hand is not lifted by it
    assert client.post("/gpu/resume", headers=AUTH).json()["paused"] is False
    store.claim_pause(reason="Editor.exe is running", manual=False, until=None)
    now = client.post("/gpu/run-now", headers=AUTH).json()
    assert now["run_now"] is True and now["paused"] is False           # an automatic pause is overridden
    assert client.post("/gpu/pause", headers=AUTH).json()["run_now"] is False


def test_the_events_carry_the_new_state(client, engine):
    async def run():
        queue = engine.events.subscribe()
        client.patch("/settings/gpu", json={"idle_minutes": 7}, headers=AUTH)
        client.post("/gpu/pause", json={}, headers=AUTH)
        await asyncio.sleep(0.05)
        return [queue.get_nowait()[0] for _ in range(queue.qsize())]

    assert asyncio.run(run()) == ["gpu.settings", "gpu.state"]


def test_a_pause_from_the_screen_is_applied_by_the_watching_process(client, engine, vault, tmp_path):
    calls = []
    svc = GpuService(engine.s, GpuRules(), Vault(vault, ("00_Inbox", "_System", "Clients")), detect=lambda: None,
                     env_file=tmp_path / "x.env", meetings_dir=vault / "_System" / "no-meetings", idle=lambda: None)
    svc.manager.unload_chat = lambda: calls.append("unload")
    svc._announce = lambda text, auto=False: None
    client.post("/gpu/pause", json={}, headers=AUTH)
    svc.tick(0)
    assert calls == ["unload"] and svc.gate.cancel.is_set()
    client.post("/gpu/resume", headers=AUTH)
    svc.tick(1)
    assert not svc.gate.cancel.is_set()


def test_the_process_list_is_served(client, monkeypatch):
    monkeypatch.setattr("vault_ingest.api_gpu.list_processes",
                        lambda: [Proc(5, "tool.exe", "C:\\Apps\\tool.exe"), Proc(6, "svchost.exe", "C:\\Windows\\x.exe")])
    assert client.get("/gpu/processes", headers=AUTH).json()["apps"] == [
        {"name": "tool.exe", "exe": "C:\\Apps\\tool.exe", "window": False}]


def test_a_memory_guard_stop_comes_with_its_explanation(client, engine):
    from vault_ingest import guard

    def note():
        return client.get("/settings/gpu", headers=AUTH).json()["stop_note"]

    assert note() is None
    page = engine.s.system / guard.NOTE_NAME
    page.parent.mkdir(parents=True, exist_ok=True)
    page.write_text(guard.note_text("vram", job="call.m4a", suggestion="gemma-small"), encoding="utf-8")
    assert note() is None                                                            # nothing is stopped now
    engine.gpu_state.claim_pause(reason=guard.reason_text("vram"), manual=True, until=None)
    text = note()
    assert "gemma-small" in text and "call.m4a" in text and not text.startswith("#")
    assert text.endswith("Then press **Resume** above.") and "tray icon" not in text
    engine.gpu_state.force_resume()
    engine.gpu_state.claim_pause(reason=guard.reason_text("ram"), manual=True, until=None)
    assert note() is None                                                            # the page is about another stop
    client.post("/gpu/resume", headers=AUTH)
    client.post("/gpu/pause", json={}, headers=AUTH)
    assert note() is None                                                            # paused by the user
