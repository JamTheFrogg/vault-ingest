"""Settings > Performance and the pause controls: what the engine does to keep the computer usable while notes
are written. Routes `/settings/gpu` and `/gpu/*`, event `gpu.settings` (and `gpu.state`, which the engine
already publishes) on `/events`.

The rules themselves live in `perf.py` and `gpu.py`; the `watch` child applies them. This module only writes the
`.env` keys they read (`perf.KEYS`, picked up within seconds) and the pause file `gpu.py` shares between the
processes, so a pause, a resume or "Run now" from the screen reaches the running work at its next safe point.
"""
from __future__ import annotations

import time

from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse
from starlette.routing import Route

from . import guard, perf
from .config import set_env_key
from .gpu import GpuRules, list_processes, rules_with_env, running_apps

MAX_APPS = 100
MIN_FLOOR_MB, MAX_IDLE_MINUTES, MIN_IDLE_MINUTES = 0, 240, 1
FLOOR_STEP_MB = 256
LOW_FLOOR_NOTE = ("Less than 1 GB free can freeze the desktop while a note is written. "
                  "The default keeps 2 GB free.")
FLAGS = {"games": perf.KEY_GAMES, "fullscreen": perf.KEY_FULLSCREEN, "notify": perf.KEY_NOTIFY}


def flag(value, name: str) -> str:
    if not isinstance(value, bool):
        raise ValueError(f"{name} is true or false")
    return "true" if value else "false"


def plan(changes: dict) -> list[tuple[str, str]]:
    """The `.env` lines for a PATCH body, validated. Unknown names are an error, so a typo never passes silently."""
    known = {"floor_mb", "idle_only", "idle_minutes", "priority_apps", *FLAGS}
    unknown = sorted(set(changes) - known)
    if unknown:
        raise ValueError(f"unknown setting: {', '.join(unknown)}")
    writes: list[tuple[str, str]] = []
    if "floor_mb" in changes:
        value = changes["floor_mb"]
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not MIN_FLOOR_MB <= value <= perf.MAX_FLOOR_MB:
            raise ValueError(f"floor_mb is a number from {MIN_FLOOR_MB} to {perf.MAX_FLOOR_MB}")
        writes.append((perf.KEY_FLOOR, str(int(value))))
    if "idle_only" in changes:                       # null: by hardware (the default)
        value = changes["idle_only"]
        writes.append((perf.KEY_IDLE, "auto" if value is None else flag(value, "idle_only")))
    if "idle_minutes" in changes:
        value = changes["idle_minutes"]
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not MIN_IDLE_MINUTES <= value <= MAX_IDLE_MINUTES:
            raise ValueError(f"idle_minutes is a number from {MIN_IDLE_MINUTES} to {MAX_IDLE_MINUTES}")
        writes.append((perf.KEY_IDLE_MINUTES, f"{value:g}"))
    if "priority_apps" in changes:
        raw = changes["priority_apps"]
        if not isinstance(raw, list) or not all(isinstance(x, str) for x in raw) or len(raw) > MAX_APPS:
            raise ValueError(f"priority_apps is a list of up to {MAX_APPS} program names")
        names = perf.split_apps(perf.APP_SEPARATOR.join(perf.app_name(x) for x in raw))
        writes.append((perf.KEY_APPS, perf.APP_SEPARATOR.join(names)))
    for name, key in FLAGS.items():
        if name in changes:
            writes.append((key, flag(changes[name], name)))
    return writes


def routes(engine) -> list[Route]:
    def publish_state() -> dict:
        data = engine.gpu_state.load().to_json()
        engine.events.publish("gpu.state", data)
        return data

    def settings() -> dict:
        state = engine.gpu_state.load()
        values = perf.read_env(engine.env_file)
        p = perf.perf_from_env(values)
        rules = rules_with_env(GpuRules(), values)
        hw = engine.hardware()
        card = hw.get("vram_mb")
        builtin = engine.s.effective_mode == "local" and getattr(engine.s, "local_engine", "lmstudio") == "builtin"
        default_idle = perf.idle_by_default(builtin=builtin, vram_mb=card)
        # what the idle rule does now: the setting, else the hardware default
        effective = p.idle_only if p.idle_only is not None else default_idle
        return {
            "floor_mb": p.floor_mb, "default_floor_mb": perf.DEFAULT_FLOOR_MB, "floor_step_mb": FLOOR_STEP_MB,
            "idle_only": p.idle_only, "idle_default": default_idle, "idle_effective": effective,
            "idle_minutes": p.idle_minutes, "priority_apps": list(rules.priority_apps),
            "games": rules.games, "fullscreen": rules.fullscreen, "notify": p.notify,
            "card_mb": card, "small_card": bool(hw.get("small_card")),
            "floor_note": LOW_FLOOR_NOTE if p.floor_mb < 1024 else None,
            "state": state.to_json(),
            "stop_note": guard.stop_note(engine.s.system, state.reason) if state.paused else None,
        }

    async def body(request) -> dict:
        try:
            data = await request.json()
        except ValueError:
            data = None
        if not isinstance(data, dict):
            raise ValueError("the body must be a JSON object")
        return data

    async def settings_route(request):
        if request.method == "GET":
            return JSONResponse(await run_in_threadpool(settings))
        try:
            writes = plan(await body(request))
        except ValueError as e:
            return JSONResponse({"error": str(e)}, status_code=400)
        for key, value in writes:
            set_env_key(engine.env_file, key, value)
        data = await run_in_threadpool(settings)
        engine.events.publish("gpu.settings", data)
        return JSONResponse(data)

    async def pause(request):
        try:
            data = await body(request) if (await request.body()) else {}
            hours = data.get("hours")
            if hours is not None and (isinstance(hours, bool) or not isinstance(hours, (int, float)) or not 0 < hours <= 24):
                raise ValueError("hours is a number from 0 to 24, or null to pause until you resume")
        except ValueError as e:
            return JSONResponse({"error": str(e)}, status_code=400)
        until = None if hours is None else time.time() + float(hours) * 3600
        reason = "until you resume" if hours is None else "for 1 hour" if hours == 1 else f"for {hours:g} hours"
        engine.gpu_state.update(run_now=False, wait="")
        engine.gpu_state.claim_pause(reason=reason, manual=True, until=until)
        return JSONResponse(publish_state())

    def resume(request):
        engine.gpu_state.force_resume()
        return JSONResponse(publish_state())

    def run_now(request):
        """What waits starts although the PC is in use; a pause by hand stays until Resume."""
        store = engine.gpu_state
        store.update(run_now=True, wait="")
        store.claim_auto_resume()
        return JSONResponse(publish_state())

    async def processes(request):
        """Running programs to pick from for the priority list; those with a window first."""
        def load() -> list[dict]:
            companion = getattr(engine, "companion", None)
            windows = {w.pid for w in getattr(companion, "last_windows", None) or []} or None
            return running_apps(list_processes(), windows)

        return JSONResponse({"apps": await run_in_threadpool(load)})

    return [Route("/settings/gpu", settings_route, methods=["GET", "PATCH"]),
            Route("/gpu/pause", pause, methods=["POST"]), Route("/gpu/resume", resume, methods=["POST"]),
            Route("/gpu/run-now", run_now, methods=["POST"]), Route("/gpu/processes", processes)]
