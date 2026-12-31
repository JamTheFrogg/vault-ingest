"""The memory guard. Memory readings, `lms` and the graphics card are faked; the speech-to-text process is a real one."""
import dataclasses
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from vault_ingest import guard, perf
from vault_ingest.config import PROJECT_DIR, Settings
from vault_ingest.gpu import GpuInterrupted, GpuRules, GpuService, GpuStateStore, ModelManager, STATE_NAME, detect_busy, Proc
from vault_ingest.guard import MemoryGuard, Reading, RunFile

FINE = Reading(ram_total=32000, ram_free=16000, commit_total=48000, commit_free=20000, vram_total=8188, vram_free=6000,
               own_ram=120, own_handles=900)
# the evening of 26.12: a 12B model on an 8 GB card that already held 2.3 GB
CARD_FULL = dataclasses.replace(FINE, vram_free=411)
GEMMA_12B, GEMMA_SMALL = 7000, 3200


def settings(vault: Path, **kw) -> Settings:
    base = dict(vault_path=vault, prompts_dir=PROJECT_DIR / "prompts", llm_mode="local", llm_provider="openai_compat",
                llm_model="gemma-12b", openai_compat_base_url="http://localhost:1234/v1")
    return Settings(**{**base, **kw})


def service(vault, monkeypatch, *, used="2308, 8188", sizes=(("gemma-12b", GEMMA_12B), ("gemma-e4b", GEMMA_SMALL)), **kw):
    """A GpuService whose `lms` and graphics card are faked. Returns it with the list of `lms` commands."""
    monkeypatch.setattr("vault_ingest.gpu.show_toast", lambda text, *a, **k: toasts.append((text, k)))
    toasts, calls, state = [], [], {"loaded": False}

    def run(args, **_):
        calls.append(list(args[1:]))
        out = ""
        if args[1] == "ls":
            out = json.dumps([{"modelKey": n, "type": "llm", "sizeBytes": mb * 2 ** 20} for n, mb in sizes])
        elif args[1] in ("load", "unload"):
            state["loaded"] = args[1] == "load"
        return subprocess.CompletedProcess(args, 0, out, "")

    svc = GpuService(settings(vault, **kw), GpuRules(), None, detect=lambda: None)
    mgr = ModelManager(svc.s, run=run, which=lambda n: "lms" if n == "lms" else None, ps_fn=lambda: [],
                       models_fn=lambda: [{"id": "gemma-12b", "type": "llm", "state": "loaded" if state["loaded"] else "not-loaded"}],
                       nvidia=lambda args: used if "memory.total" in args[0] else "")
    mgr.gate, mgr.refuse = svc.gate, svc._memory_refused
    mgr.ensure_server = lambda: None
    svc.manager = mgr
    svc.toasts = toasts
    return svc, calls


def watcher(tmp_path, readings, busy="call.m4a"):
    """A MemoryGuard that is stepped by hand, two seconds per step."""
    now, stops = [1000.0], []
    seq = iter(readings)
    g = MemoryGuard(read=lambda: next(seq), busy=lambda: busy() if callable(busy) else busy,
                    stop_work=lambda cause, r, job: stops.append((cause, job)), run_file=RunFile(tmp_path, "watcher"),
                    clock=lambda: now[0])

    def step(late=0.0):
        now[0] += guard.POLL_SECONDS + late
        return g.check()

    return g, step, stops


# ------------------------------------------------------------------ while a model is loaded
def test_a_full_graphics_card_stops_the_work_within_seconds(tmp_path):
    _g, step, stops = watcher(tmp_path, [CARD_FULL] * 5)
    assert [step(), step(), step()] == [None, None, "vram"]
    assert stops == [("vram", "call.m4a")]
    step(), step()
    assert len(stops) == 1, "one stop, not one every two seconds"


def test_a_short_spike_does_not_stop_the_work(tmp_path):
    _g, step, stops = watcher(tmp_path, [CARD_FULL, CARD_FULL, FINE, CARD_FULL, CARD_FULL, FINE])
    assert [step() for _ in range(6)] == [None] * 6 and not stops


def test_memory_almost_gone_stops_at_the_first_look(tmp_path):
    _g, step, _ = watcher(tmp_path, [dataclasses.replace(FINE, ram_free=333)])
    assert step() == "ram"


@pytest.mark.parametrize("change, cause", [({"ram_free": 1200}, "ram"), ({"commit_free": 900}, "commit"),
                                           ({"own_ram": 1800}, "own"), ({"own_handles": 20000}, "own")])
def test_each_shortage_is_named(tmp_path, change, cause):
    _g, step, _ = watcher(tmp_path, [dataclasses.replace(FINE, **change)] * 3)
    assert [step(), step(), step()][-1] == cause


def test_a_computer_that_hardly_responds_stops_the_work_even_when_the_numbers_look_fine(tmp_path):
    _g, step, _ = watcher(tmp_path, [FINE] * 9)
    assert step() is None and step(late=20) is None
    assert step(late=25) == "lag"


def test_sleep_is_not_a_freeze(tmp_path):
    _g, step, stops = watcher(tmp_path, [FINE] * 9)
    step(), step(late=3600), step(late=7200), step()
    assert not stops


def test_other_programs_using_the_memory_are_not_stopped_or_blamed(tmp_path):
    _g, step, stops = watcher(tmp_path, [], busy=None)
    assert [step() for _ in range(5)] == [None] * 5 and not stops


def test_values_a_system_cannot_give_are_not_judged(tmp_path):
    _g, step, stops = watcher(tmp_path, [Reading()] * 5)
    assert [step() for _ in range(5)] == [None] * 5 and not stops


def test_the_real_reading_works_here():
    r = guard.read_memory(lambda: (1000, 8000))
    assert r.ram_total > 256 and 0 < r.ram_free <= r.ram_total and r.own_ram > 5 and r.vram_free == 7000


def test_a_failing_card_reading_does_not_hide_the_memory_reading():
    def broken():
        raise RuntimeError("driver")
    assert guard.read_memory(broken).ram_free > 0


# ------------------------------------------------------------------ limits
@pytest.mark.parametrize("total, floor", [(8000, 1024), (16000, 1280), (32000, 2560), (128000, 4096), (None, 2048)])
def test_the_memory_floor_follows_the_size_of_the_computer(total, floor, monkeypatch):
    monkeypatch.delenv(guard.KEY_RAM_FLOOR, raising=False)
    assert guard.ram_floor_mb(total) == floor


def test_the_memory_floor_can_be_set(monkeypatch):
    monkeypatch.setenv(guard.KEY_RAM_FLOOR, "6000")
    assert guard.ram_floor_mb(32000) == 6000
    monkeypatch.setenv(guard.KEY_RAM_FLOOR, "a lot")
    assert guard.ram_floor_mb(32000) == 2560


# ------------------------------------------------------------------ before a load
def plan(size, free=5880, total=8188, ram=16000, floor=2048, **kw):
    r = dataclasses.replace(FINE, vram_free=free, vram_total=total, ram_free=ram)
    return guard.plan_chat(size_mb=size, context=8192, reading=r, vram_floor_mb=floor, **kw)


def test_the_12b_model_on_the_8_gb_card_is_refused_and_the_small_one_is_not_half_loaded():
    big = plan(GEMMA_12B)
    assert not big.ok and "6." not in (big.gpu or "") and big.budget_mb == 5880 - 2048 - 400 - 901
    assert plan(2000).gpu == "max"


def test_a_model_that_mostly_fits_is_loaded_in_part():
    p = plan(4000)
    assert p.ok and p.gpu == "0.63"


def test_a_part_that_would_fill_the_normal_memory_is_refused():
    assert not plan(4000, ram=4000).ok


def test_no_memory_left_is_refused_whatever_the_size():
    assert not plan(None, ram=2600).ok


def test_without_a_readable_card_lm_studio_decides_and_a_mac_counts_its_shared_memory():
    r = Reading(ram_total=16000, ram_free=6000)
    assert guard.plan_chat(size_mb=7000, context=8192, reading=r, vram_floor_mb=2048, unified=False).gpu is None
    assert guard.plan_chat(size_mb=7000, context=8192, reading=r, vram_floor_mb=2048, unified=False).ok
    assert not guard.plan_chat(size_mb=7000, context=8192, reading=r, vram_floor_mb=2048, unified=True).ok


def test_the_suggested_model_is_the_largest_that_fits():
    rows = [{"modelKey": n, "type": t, "sizeBytes": mb * 2 ** 20} for n, t, mb in
            (("gemma-12b", "llm", 7000), ("gemma-e4b", "llm", 2500), ("tiny", "llm", 600), ("bge-m3", "embedding", 1200))]
    assert guard.smaller_model(rows, 2531, "gemma-12b") == "gemma-e4b"
    assert guard.smaller_model(rows, 100, "gemma-12b") is None


def test_speech_to_text_needs_memory_too():
    low = dataclasses.replace(FINE, ram_free=3500)
    assert guard.whisper_ram_problem([("cuda", "float16")], "large-v3", low)
    assert guard.whisper_ram_problem([("cuda", "float16")], "large-v3", FINE) is None
    assert guard.whisper_ram_problem([("cpu", "int8")], "large-v3", dataclasses.replace(FINE, ram_free=6000))


def test_the_built_in_model_counts_only_what_is_not_on_the_card():
    kw = dict(model_mb=7000, reading=dataclasses.replace(FINE, ram_free=8000), unified=False)
    assert guard.builtin_ram_problem(share=0.0, **kw)
    assert guard.builtin_ram_problem(share=0.8, **kw) is None
    assert guard.builtin_ram_problem(share=None, **kw) is None


# ------------------------------------------------------------------ the whole service
def test_a_model_that_does_not_fit_is_never_loaded_and_the_user_is_told(vault, monkeypatch):
    svc, calls = service(vault, monkeypatch)
    svc.manager.job = "Voice 004.m4a"
    monkeypatch.setattr(guard, "read_memory", lambda vram=None: dataclasses.replace(FINE, vram_free=5880))
    with pytest.raises(GpuInterrupted):
        svc.manager.ensure_loaded()
    assert not any(c[0] == "load" for c in calls)
    state = GpuStateStore(vault / "_System" / STATE_NAME).load()
    assert state.paused and state.manual and state.until is None and "too big" in state.reason
    note = (vault / "_System" / guard.NOTE_NAME).read_text(encoding="utf-8")
    assert "Voice 004.m4a" in note and "smaller model" in note and "GPU_VRAM_FLOOR_MB" in note
    assert len(svc.toasts) == 1 and len(svc.toasts[0][0]) <= 200 and svc.toasts[0][1]["open_path"].endswith(guard.NOTE_NAME)


def test_the_note_names_a_model_that_is_already_there(vault, monkeypatch):
    svc, _calls = service(vault, monkeypatch, sizes=(("gemma-12b", 7000), ("gemma-e2b", 2000)))
    monkeypatch.setattr(guard, "read_memory", lambda vram=None: dataclasses.replace(FINE, vram_free=5880))
    with pytest.raises(GpuInterrupted):
        svc.manager.ensure_loaded()
    assert "`gemma-e2b` is already on this computer" in (vault / "_System" / guard.NOTE_NAME).read_text(encoding="utf-8")


def test_a_model_that_fits_is_loaded_and_leaves_no_run_file_behind(vault, monkeypatch):
    svc, calls = service(vault, monkeypatch, used="900, 24000")
    monkeypatch.setattr(guard, "read_memory", lambda vram=None: dataclasses.replace(FINE, vram_total=24000, vram_free=23100))
    assert svc.manager.ensure_loaded() == "gemma-12b"
    assert any(c[0] == "load" and c[2:4] == ["--gpu", "max"] for c in calls)
    assert svc.manager.in_use and svc.memory.check() is None and svc.memory.run_file.path.is_file()
    svc.manager.unload_chat()
    svc.memory.check()
    assert not svc.memory.run_file.path.is_file()


def test_the_card_filling_up_after_the_load_unloads_the_model_and_stays_stopped(vault, monkeypatch):
    svc, calls = service(vault, monkeypatch)
    now = {"r": dataclasses.replace(FINE, vram_total=24000, vram_free=23000)}
    monkeypatch.setattr(guard, "read_memory", lambda vram=None: now["r"])
    svc.manager.ensure_loaded()
    now["r"] = CARD_FULL
    assert [svc.memory.check() for _ in range(3)][-1] == "vram"
    assert calls[-1] == ["unload", "gemma-12b"] and not svc.manager.in_use
    assert svc.gate.cancel.is_set() and svc.start_blocked()
    for _ in range(3):
        svc.tick()
    assert svc.store.load().paused, "a free card alone does not start it again"
    svc.resume()
    now["r"] = FINE
    assert svc.start_blocked() is None


def test_a_real_speech_process_is_killed_and_the_recording_is_not_called_a_copy(vault, monkeypatch):
    from vault_ingest import transcribe
    from vault_ingest.gpu import activate
    from vault_ingest.llm import FakeLLM
    from vault_ingest.pipeline import Pipeline

    svc, _calls = service(vault, monkeypatch)
    now = {"r": FINE}
    monkeypatch.setattr(guard, "read_memory", lambda vram=None: now["r"])
    monkeypatch.setattr(guard, "POLL_SECONDS", 0.05)
    started, real = [], subprocess.Popen

    def sleeper(argv, **kw):                      # stands in for Whisper: a real process that would run for a minute
        proc = real([sys.executable, "-c", "import time; time.sleep(60)"], stdin=subprocess.DEVNULL)
        started.append(proc)
        now["r"] = CARD_FULL
        return proc

    monkeypatch.setattr(transcribe.subprocess, "Popen", sleeper)
    audio = vault / "00_Inbox" / "Acme - 2026-12-16 - Voice 004.m4a"
    audio.write_bytes(b"sound")
    pipe = Pipeline(svc.s, FakeLLM(lambda *a, **k: ""), concurrency=1, models=svc.manager)
    pipe.gpu = svc
    activate(svc.manager)
    svc.memory.start()
    try:
        began = time.time()
        first = pipe.run_inbox()
        took = time.time() - began
    finally:
        svc.memory.stop()
        activate(None)
    assert started and started[0].poll() is not None and took < 15, "the process is gone long before its minute is over"
    assert [r.status for r in first] == ["waiting"] and audio.is_file()
    assert "Voice 004" in (vault / "_System" / guard.NOTE_NAME).read_text(encoding="utf-8")
    assert [r.status for r in pipe.run_inbox()] == ["waiting"] and len(started) == 1, "nothing starts while stopped"
    from vault_ingest.pipeline import sha256_file
    assert pipe._duplicate_reason(audio, sha256_file(audio)) is None
    copy = audio.with_name("Acme - 2026-12-16 - Copy.m4a")
    copy.write_bytes(b"sound")
    assert "already queued" in pipe._duplicate_reason(copy, sha256_file(copy))


# ------------------------------------------------------------------ after a freeze and a restart
def leave_run_file(vault, tight):
    f = RunFile(vault / "_System", "watcher")
    f.write("Voice 004.m4a", tight, CARD_FULL if tight else FINE)


def start_only(svc, monkeypatch):
    monkeypatch.setattr(svc.manager, "startup_cleanup", lambda: True)
    svc.start()
    svc.stop()


def test_after_a_freeze_the_same_job_does_not_start_again(vault, monkeypatch):
    leave_run_file(vault, tight=True)
    svc, _ = service(vault, monkeypatch)
    start_only(svc, monkeypatch)
    state = svc.store.load()
    assert state.paused and state.manual and "short of memory" in state.reason and len(svc.toasts) == 1
    again, _ = service(vault, monkeypatch)
    start_only(again, monkeypatch)
    assert again.store.load().paused and not again.toasts, "still stopped at the next start, said once"


def test_a_normal_shutdown_in_the_middle_goes_on_but_the_second_in_a_row_does_not(vault, monkeypatch):
    for expected in (False, True):
        leave_run_file(vault, tight=False)
        svc, _ = service(vault, monkeypatch)
        start_only(svc, monkeypatch)
        assert svc.store.load().paused is expected


def test_a_clean_run_in_between_resets_the_count(vault, monkeypatch):
    leave_run_file(vault, tight=False)
    f = RunFile(vault / "_System", "watcher")
    assert f.cut_off()["again"] is False
    f.write("x", False, FINE)
    f.finish()
    leave_run_file(vault, tight=False)
    assert f.cut_off()["again"] is False


def test_a_damaged_run_file_still_counts_as_cut_off(vault):
    f = RunFile(vault / "_System", "watcher")
    f.path.write_text("{", encoding="utf-8")
    assert f.cut_off() == {"job": "", "tight": False, "read": "", "again": False}


# ------------------------------------------------------------------ around it
def test_work_waits_quietly_while_other_programs_use_the_memory(vault, monkeypatch):
    svc, _ = service(vault, monkeypatch)
    monkeypatch.setattr(guard, "read_memory", lambda vram=None: dataclasses.replace(FINE, ram_free=1500))
    assert svc.start_blocked() == "memory" and not svc.toasts and not svc.store.load().paused


def test_an_animated_wallpaper_is_not_a_game():
    path = r"D:\Steam\steamapps\common\wallpaper_engine\wallpaper64.exe"
    assert detect_busy([Proc(1, "wallpaper64.exe", path)], None, None, True, GpuRules()) is None
    assert detect_busy([Proc(1, "game.exe", path.replace("wallpaper64", "game"))], None, None, True, GpuRules())


def test_every_message_is_short_and_every_note_says_how_to_go_on():
    for cause in guard.HEADLINES:
        assert len(guard.toast_text(cause)) <= 200
        assert "vault-ingest gpu resume" in guard.note_text(cause)


def test_the_guard_survives_an_error_in_a_reading(tmp_path, monkeypatch):
    monkeypatch.setattr(guard, "POLL_SECONDS", 0.01)
    looks, enough = [], threading.Event()

    def read():
        looks.append(1)
        if len(looks) > 3:
            enough.set()
        raise RuntimeError("no")

    g = MemoryGuard(read=read, busy=lambda: "x", stop_work=lambda *a: None, run_file=RunFile(tmp_path, "watcher"))
    g.start()
    assert enough.wait(5)
    g.stop()


def test_the_shipped_settings_file_does_not_make_the_wallpaper_a_game(tmp_path):
    from vault_ingest.watcher_meetings import load_config

    folder = "D:\\Steam\\steamapps\\common\\"
    wallpaper = [Proc(1, "wallpaper64.exe", folder + "wallpaper_engine\\wallpaper64.exe")]
    game = [Proc(2, "game.exe", folder + "Game\\game.exe")]
    old = tmp_path / "companion.toml"           # what an older version copied into the settings folder
    old.write_text('[GPU_BUSY_RULES]\nhelpers = ["crashpad_handler.exe", "MyTool.exe"]\n', encoding="utf-8")
    for file in (PROJECT_DIR / "companion.toml", old):
        rules = load_config(file).gpu
        assert detect_busy(wallpaper, None, None, True, rules) is None
        assert detect_busy(game, None, None, True, rules)
    assert detect_busy([Proc(3, "MyTool.exe", folder + "Game\\MyTool.exe")], None, None, True, rules) is None


# ------------------------------------------------------------------ the stop itself must not get lost
def test_a_stop_that_could_not_be_saved_is_tried_again(tmp_path):
    g, step, stops = watcher(tmp_path, [CARD_FULL] * 6)
    good, failures = g._stop_work, [PermissionError("gpu-state.json is in use")]

    def stop_work(*args):
        if failures:
            raise failures.pop()
        good(*args)

    g._stop_work = stop_work
    step(), step()
    with pytest.raises(PermissionError):
        step()
    assert step() == "vram" and stops == [("vram", "call.m4a")]
    assert step() is None and len(stops) == 1, "stopped once, not again and again"


def test_the_state_file_is_written_although_another_process_is_reading_it(tmp_path, monkeypatch):
    real, refusals = os.replace, [PermissionError(13, "in use")] * 2

    def replace(src, dst):
        if refusals:
            raise refusals.pop()
        real(src, dst)

    monkeypatch.setattr("vault_ingest.gpu.os.replace", replace)
    store = GpuStateStore(tmp_path / STATE_NAME)
    assert store.claim_pause(reason="Memory guard: x", manual=True, until=None) and store.load().paused
    refusals.extend([PermissionError(13, "in use")] * 5)
    with pytest.raises(PermissionError):
        store.force_resume()


def test_the_running_job_stops_also_when_the_pause_cannot_be_saved(vault, monkeypatch):
    svc, _ = service(vault, monkeypatch)

    def refuse(**_):
        raise PermissionError(13, "in use")

    monkeypatch.setattr(svc.store, "claim_pause", refuse)
    with pytest.raises(PermissionError):
        svc._memory_stop("vram", CARD_FULL, "call.m4a")
    with pytest.raises(GpuInterrupted):
        svc.gate.check(wait=False)


def test_a_new_model_manager_keeps_the_guard(vault, monkeypatch):
    """Another AI engine chosen in the settings: a model that does not fit still stops the work and says why."""
    svc, _ = service(vault, monkeypatch)
    new = svc.bind(ModelManager(svc.s))
    assert new.gate is svc.gate and new.perf() is svc.perf
    with pytest.raises(GpuInterrupted):
        new._refuse("It does not fit.", FINE)
    assert svc.store.load().paused and len(svc.toasts) == 1
