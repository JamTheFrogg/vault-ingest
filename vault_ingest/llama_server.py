"""The built-in engine: llama.cpp's llama-server as a second process, in place of LM Studio's `lms`.

`LlamaServerManager` overrides only the seams of `gpu.ModelManager` that call `lms`; loading, unloading on a
pause, the exit hook and the VRAM logs are inherited. `<home>/state/llama-server.json` ({pid, port, key, model})
makes the server one shared instance for `serve` and its `watch` child, as LM Studio is today.

The server never takes the video memory the desktop needs: before a load the free memory is read and the model
gets what is left above the floor (Settings > Performance, 2 GB unless changed), after the load it is read
again, and a load that broke the floor is done again with fewer layers, at last on the processor. The process
runs below normal priority.
"""
from __future__ import annotations

import json
import logging
import os
import re
import secrets
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable

import httpx

from . import guard, models, perf
from .config import home
from .gpu import ModelManager, parse_other_vram_mb

log = logging.getLogger("vault_ingest")
STATE_FILE = "llama-server.json"
LOAD_TIMEOUT = 600                     # a 7 GB model from a slow disk; the log says what it is doing meanwhile
NOT_DOWNLOADED = "The built-in AI is not downloaded yet. Open Settings > AI engine."
FLOOR_CHECK_SECONDS = 30               # between two requests: how often the free video memory is read again


def free_port(prefer: int | None = None) -> int:
    """A free local port; `prefer` when it is still free (a restarted server keeps its address)."""
    for port in (prefer, 0):
        if port is None:
            continue
        try:
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", port))
                return sock.getsockname()[1]
        except OSError:
            continue
    raise OSError("no free port on 127.0.0.1")


def offloaded(log_text: str) -> tuple[int, int] | None:
    """`load_tensors: offloaded 49/49 layers to GPU`: how much of the model is on the card (the last load)."""
    found = re.findall(r"offloaded (\d+)/(\d+) layers to GPU", log_text or "")
    return (int(found[-1][0]), int(found[-1][1])) if found else None


def layer_flags(plan: perf.LoadPlan | None, backend: str) -> list[str]:
    """How much of the model goes on the card. The processor build has no card, so it keeps llama-server's
    default. On a graphics build: `-ngl auto` with `--fit-target` (llama-server offloads as many layers as fit
    while that many MiB stay free), an exact layer count after a load that broke the floor, or no device."""
    if backend == "cpu" or plan is None:
        return ["-ngl", "auto"]
    if not plan.on_card:
        return ["-ngl", "0", "--device", "none"]
    if plan.layers is None:
        return ["-ngl", "auto", "--fit", "on", "--fit-target", str(plan.fit_target_mb)]
    return ["-ngl", str(plan.layers), "--fit", "off"]


def _is_llama(pid: int) -> bool:
    """The pid is still our llama-server, not a new process that got the same number."""
    try:
        import psutil

        proc = psutil.Process(int(pid))
        return any("llama-server" in part for part in [proc.name(), *proc.cmdline()])
    except Exception:  # noqa: BLE001  gone, no access, or psutil missing
        return False


class LlamaServerManager(ModelManager):
    STATE, LOG = STATE_FILE, "llama-server.log"

    def __init__(self, settings, *, root: Path | None = None, catalogue: dict | None = None,
                 popen: Callable = subprocess.Popen, backend: str | None = None, **kw):
        super().__init__(settings, **kw)
        self.root = Path(root or home())
        self.cat = catalogue or models.load_catalogue()
        self._popen = popen
        self.backend = backend
        self.state_path = self.root / "state" / self.STATE
        self.log_path = self.root / "logs" / self.LOG
        self._address: tuple[int, str] | None = None      # (port, key) of the last start, kept across a reload
        self._plan: perf.LoadPlan | None = None           # how the running server was loaded
        self._next_plan: perf.LoadPlan | None = None      # set when a load broke the floor: what to load instead
        self._before: int | None = None                   # video memory in use before the load, MB
        self._floor_checked = 0.0
        self.last_load: dict | None = None                # where the last load went: device, layers, free, note

    @property
    def managing(self) -> bool:
        return self.s.effective_mode == "local"

    @property
    def chat(self) -> dict:
        return models.chat_entry(self.cat, self.s.llm_model)

    # ---- the shared server
    def info(self) -> dict | None:
        """The running server from the state file, or None."""
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) and _is_llama(data.get("pid", 0)) else None

    def health(self, info: dict | None) -> str | None:
        """ok, loading (503 while the model loads), or None when nothing answers."""
        if not info:
            return None
        try:
            r = httpx.get(f"http://127.0.0.1:{info['port']}/health", timeout=3, trust_env=False,
                          headers={"Authorization": f"Bearer {info.get('key', '')}"})
        except httpx.HTTPError:
            return None
        return "ok" if r.status_code == 200 else "loading" if r.status_code == 503 else None

    def healthy(self, info: dict | None) -> bool:
        return self.health(info) == "ok"

    def _wait(self, info: dict, proc=None) -> bool:
        """Until the server answers ok; False when it died, hung past LOAD_TIMEOUT, or the GPU was taken back."""
        deadline = time.time() + LOAD_TIMEOUT
        while (state := self.health(info)) != "ok":
            gone = proc.poll() is not None if proc is not None else not _is_llama(info["pid"]) or state is None
            if gone or time.time() > deadline or (self.gate is not None and self.gate.cancel.is_set()):
                return False
            time.sleep(0.5)
        return True

    def _use(self, info: dict) -> None:
        # LocalStudioLLM reads both on every request, so a client made before the server started finds it
        self.s.openai_compat_base_url = f"http://127.0.0.1:{info['port']}/v1"
        self.s.openai_compat_api_key = info["key"]

    def start(self) -> dict:
        info = self.info()
        if info and self._wait(info):                    # running, or still loading for the other process
            self._use(info)
            return info
        if info:
            self.stop()                                   # alive but not answering: a hang or a load that failed
        self._plan = self._next_plan = None
        for attempt in range(1, perf.MAX_FLOOR_ATTEMPTS + 2):
            info, proc = self._launch()
            self._next_plan = self._floor_after_load(attempt)
            if self._next_plan is None:
                break
            self.stop(proc)                               # the floor was broken: give the memory back at once
        self._use(info)
        self._floor_checked = time.monotonic()
        log.info("llama-server is ready (pid %d).", proc.pid)
        return info

    def _launch(self) -> tuple[dict, object]:
        port, key = self._address or (None, secrets.token_urlsafe(24))
        port = free_port(port)
        self._address = (port, key)
        server, argv, alias = self._argv(port)
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        log.info("Starting llama-server (%s) on port %d.", alias, port)
        with open(self.log_path, "w", encoding="utf-8", errors="replace") as out:
            # the key as LLAMA_API_KEY (same as --api-key), so it is not in the process list.
            # Below normal priority: the desktop and whatever the user does go first.
            proc = self._popen(argv, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                               cwd=str(server.parent), env={**os.environ, "LLAMA_API_KEY": key},
                               creationflags=perf.background_flags())
        perf.lower_priority(proc.pid)
        info = {"pid": proc.pid, "port": port, "key": key, "model": alias}
        self.state_path.write_text(json.dumps(info), encoding="utf-8")
        if not self._wait(info, proc):
            held = self.gate is not None and self.gate.cancel.is_set()
            tail = " ".join(self.log_tail().split())[-400:]
            self.stop(proc)
            if held:
                from .gpu import GpuInterrupted
                raise GpuInterrupted("GPU hold")
            from .llm import LLMUnavailable
            raise LLMUnavailable(f"llama-server did not start: {tail or 'no output'}")
        return info, proc

    # ---- the video memory that stays free
    def _sizes(self) -> tuple[int, int]:
        """(model, image projector) in MB, from the files on disk."""
        files = models.model_files(self.chat, self.root, self.cat) or {}

        def mb(role: str) -> int:
            try:
                return int(files[role].stat().st_size // 2**20)
            except (KeyError, OSError):
                return 0

        return mb("model"), mb("mmproj")

    def plan(self, backend: str) -> tuple[perf.LoadPlan, int | None]:
        """Where the model goes, from what is free on the card right now; and the memory in use before the load."""
        used, total = self.vram_used_total() if backend != "cpu" else (None, None)
        model_mb, projector_mb = self._sizes()
        plan = perf.plan_load(total_mb=total, used_mb=used, floor_mb=self.perf().floor_mb, model_mb=model_mb,
                              projector_mb=projector_mb, backend=backend,
                              context=int(getattr(self.s, "local_context", 8192) or 8192))
        return plan, used

    def _floor_after_load(self, attempt: int) -> perf.LoadPlan | None:
        """Read the card after the load. None when the floor holds (the load is kept); else the plan to load
        instead: fewer layers, and after `MAX_FLOOR_ATTEMPTS` or with none left, the processor. A server whose
        command line made no plan (the embedding server, always on the processor) is left as it is."""
        import dataclasses

        plan, before = self._plan, self._before
        if plan is None:
            return None
        floor = self.perf().floor_mb
        layers = self.offload()
        used, total = self.vram_used_total() if plan.on_card else (None, None)
        self.last_load = {"device": plan.device, "layers": list(layers) if layers else None, "floor_mb": floor,
                          "free_mb": total - used if used is not None and total else None, "attempts": attempt}
        fewer = None
        if used is not None and total:
            ours = used - before if before is not None else None
            fewer = perf.fewer_layers(total_mb=total, used_mb=used, floor_mb=floor, offloaded=layers,
                                      model_mb=self._sizes()[0], ours_mb=ours)
        if fewer is None:
            self.last_load["note"] = self._load_note(plan, layers, used, total, floor)
            self.note_load(self.last_load["note"])
            return None
        free = total - used
        if fewer <= 0 or not layers or attempt >= perf.MAX_FLOOR_ATTEMPTS:
            why = (f"With the model loaded only {perf.gb(free)} of video memory was free; {perf.gb(floor)} must "
                   "stay free for the desktop, so the model runs on the processor. That is slower.")
            log.warning("%s", why)
            return dataclasses.replace(plan, device="cpu", layers=0, projector_on_card=False, share=0.0, reason=why)
        why = (f"With {layers[0]} of {layers[1]} layers on the card only {perf.gb(free)} of video memory was free; "
               f"{perf.gb(floor)} must stay free for the desktop, so the model is loaded again with {fewer} layers.")
        log.warning("%s", why)
        return dataclasses.replace(plan, layers=fewer, projector_on_card=False, reason=why)

    @staticmethod
    def _load_note(plan: perf.LoadPlan, layers, used, total, floor: int) -> str:
        if not plan.on_card or used is None or not total:
            return plan.reason
        free = perf.gb(total - used)
        if not layers:
            return f"The model is loaded; {free} of video memory is free ({perf.gb(floor)} always stays free)."
        on_card, of = layers
        if on_card >= of:
            return (f"The whole model is on the graphics card; {free} of video memory is free "
                    f"({perf.gb(floor)} always stays free).")
        return (f"{on_card} of {of} layers are on the graphics card and the rest on the processor, so that "
                f"{perf.gb(floor)} of video memory stays free for the desktop; {free} is free now. That is slower "
                "than a model that fits whole.")

    def keep_floor(self) -> None:
        """Between two requests: when other apps have taken video memory since the load and less than the
        floor is free, load again with what is free now. Nothing of the note is lost; the address stays."""
        now = time.monotonic()
        if now - self._floor_checked < FLOOR_CHECK_SECONDS:
            return
        self._floor_checked = now
        info = self.info()
        if not info or not (self.offload() or (0, 0))[0]:
            return                                        # not running, or nothing of the model is on the card
        used, total = self.vram_used_total()
        floor = self.perf().floor_mb
        if perf.floor_holds(total, used, floor) is not False:
            return
        log.warning("Other apps need video memory: %s is free, %s must stay free. Loading the model again "
                    "with less of it on the card.", perf.gb(total - used), perf.gb(floor))
        self.stop()
        time.sleep(1)                                     # the driver takes a moment to report the memory as free
        self.start()

    def _argv(self, port: int) -> tuple[Path, list[str], str]:
        """(server binary, command line, model alias) of the chat server. Decides here how much of the model
        goes on the card: the plan of the load before when that broke the floor, else from what is free now."""
        backend = self.backend or models.hardware(self.cat)["backend"]
        server = models.server_binary(self.cat, self.root, backend)
        files = models.model_files(self.chat, self.root, self.cat)
        if server is None or files is None:
            from .llm import LLMUnavailable
            raise LLMUnavailable(NOT_DOWNLOADED)
        if self._next_plan is not None:
            plan = self._plan = self._next_plan
        else:
            plan, self._before = self.plan(backend)
            self._plan = plan
        log.info("%s", plan.reason)
        self._check_ram(plan)
        argv = [str(server), "-m", str(files["model"])]
        if "mmproj" in files:
            argv += ["--mmproj", str(files["mmproj"])]
        # -np 1: one slot, as `lms load --parallel 1` did
        argv += ["-c", str(int(getattr(self.s, "local_context", 8192) or 8192)), *layer_flags(plan, backend),
                 "-np", "1", "--host", "127.0.0.1", "--port", str(port), "--alias", self.chat["alias"]]
        if "mmproj" in files and backend != "cpu" and not plan.projector_on_card:
            argv.append("--no-mmproj-offload")            # the image projector stays on the processor
        log.info("Chat model %s on the %s build.", self.chat["alias"], backend)
        return server, argv, self.chat["alias"]

    def _check_ram(self, plan: perf.LoadPlan) -> None:
        """What does not go on the card goes into normal memory: stop here when that would not leave enough."""
        reading = self.read_memory()
        why = guard.builtin_ram_problem(model_mb=self._sizes()[0], share=plan.share, reading=reading,
                                        unified=sys.platform == "darwin")
        if why:
            self._refuse(why, reading)

    def _gpu_share(self, model_id: str, context: int) -> list[str]:
        return []                                         # placed by `plan`, not by LM Studio's command

    def stop(self, proc=None) -> None:
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        pid = getattr(proc, "pid", None) or data.get("pid")
        if pid and (proc is not None or _is_llama(pid)):
            log.info("Stopping llama-server (pid %s).", pid)
            try:
                import psutil

                target = psutil.Process(int(pid))
                target.terminate()
                try:
                    target.wait(15)
                except psutil.TimeoutExpired:
                    target.kill()
            except Exception:  # noqa: BLE001  already gone
                pass
            if proc is not None:
                try:
                    proc.wait(5)                          # reap our own child
                except Exception:  # noqa: BLE001
                    pass
        self.state_path.unlink(missing_ok=True)

    def log_tail(self) -> str:
        try:
            return self.log_path.read_text(encoding="utf-8", errors="replace")[-4000:]
        except OSError:
            return ""

    def offload(self) -> tuple[int, int] | None:
        try:
            return offloaded(self.log_path.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            return None

    # ---- the seams of ModelManager that used `lms`
    def _lms(self, *args: str, timeout: float = 180):
        if args[0] == "load":
            self.start()
        elif args[0] == "unload":
            self.stop()

    def list_models(self) -> list[dict]:
        if self._models_fn is not None:
            return list(self._models_fn())
        info = self.info()
        state = "loaded" if info and self.healthy(info) else "not-loaded"
        return [{"id": self.chat["alias"], "type": "llm", "state": state}]

    def ps(self) -> list[dict]:
        return []

    def server_reachable(self, timeout: float = 3, *, quiet: bool = False) -> bool:
        return True

    def ensure_server(self) -> None:
        return None

    def ours_loaded(self) -> bool:
        # the server is ours whichever of the two engine processes started it
        return self.whisper_active or self.info() is not None

    def other_vram_mb(self) -> int | None:
        text = self._nvidia_text(["--query-compute-apps=pid,used_gpu_memory", "--format=csv,noheader,nounits"])
        if text is None:
            return None
        info = self.info()
        return parse_other_vram_mb(text, {os.getpid(), *([int(info["pid"])] if info else [])})


def setup_check(s, *, root: Path | None = None, catalogue: dict | None = None, manager=None) -> dict:
    """"Test my setup": load the model, one short answer, speed and whether it fits, then unload. For the other
    engines the same short answer from whatever they serve. Never raises; the result says what went wrong."""
    from .gpu import GpuInterrupted, fits_in_dedicated, make_manager
    from .llm import BENCH_SYSTEM, BENCH_USER, LocalStudioLLM, make_llm
    from .schemas import ChunkDigest

    started = time.time()
    result: dict = {"ok": False, "engine": engine_name(s), "model": None, "tokens_per_sec": None, "ttft": None,
                    "offloaded": None, "fits": None, "vram": None, "load": None, "seconds": None, "message": None}
    builtin = s.effective_mode == "local" and getattr(s, "local_engine", "lmstudio") == "builtin"
    manager = manager or (make_manager(s, root=root, catalogue=catalogue) if builtin else None)
    was_running = bool(manager and manager.info())
    try:
        if manager is not None:
            result["model"] = manager.ensure_loaded()
        llm = LocalStudioLLM(s, auto_start=False) if s.effective_mode == "local" else make_llm(s)
        llm.complete_json(BENCH_SYSTEM, BENCH_USER, ChunkDigest, retries=0)
        stats = getattr(llm, "last_stats", None)
        result["model"] = result["model"] or getattr(llm, "model", None) or s.llm_model
        if stats is not None and getattr(stats, "output_tokens", 0):
            result["tokens_per_sec"] = round(stats.tokens_per_sec, 1)
            result["ttft"] = None if stats.ttft_seconds is None else round(stats.ttft_seconds, 2)
        if manager is not None:
            result["offloaded"] = manager.offload()
            used, total = manager.vram_used_total()
            result["vram"] = [used, total] if used is not None else None
            on_card = result["offloaded"]
            fits = fits_in_dedicated(used, total)
            if on_card and on_card[1]:
                result["fits"] = on_card[0] == on_card[1] and fits is not False
            result["load"] = getattr(manager, "last_load", None)      # layers, free memory and the floor
        result["ok"] = True
    except GpuInterrupted:
        result["message"] = "AI work is paused. Resume it, then test again."
    except Exception as e:  # noqa: BLE001
        result["message"] = str(e) or e.__class__.__name__
    finally:
        if manager is not None and not was_running:
            try:
                manager.unload_chat()
            except Exception:  # noqa: BLE001
                log.warning("Could not stop llama-server after the test", exc_info=True)
    result["seconds"] = round(time.time() - started, 1)
    return result


def engine_name(s) -> str:
    """builtin | lmstudio | ollama | cloud: the four choices on the AI engine screen."""
    if s.effective_mode != "local":
        return "cloud"
    return {"server": "ollama"}.get(getattr(s, "local_engine", "lmstudio"), getattr(s, "local_engine", "lmstudio"))
