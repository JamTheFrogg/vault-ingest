"""GPU numbers come from NVML in-process. The background check must not start nvidia-smi every few seconds."""
import subprocess
from types import SimpleNamespace

import pytest

from vault_ingest import gpu
from vault_ingest.gpu import ModelManager, parse_compute_apps, parse_other_vram_mb
from vault_ingest.nvml import Nvml, NvmlError

MB = 1024 * 1024
APPS = "--query-compute-apps=pid,process_name,used_gpu_memory"


class FakeLib:
    def __init__(self, procs=(), code=0):
        self.procs, self.code, self.inits, self.shutdowns = list(procs), code, 0, 0

    def nvmlInit_v2(self):
        self.inits += 1
        return 0

    def nvmlShutdown(self):
        self.shutdowns += 1
        return 0

    def nvmlDeviceGetCount_v2(self, count):
        count._obj.value = 1
        return 0

    def nvmlDeviceGetHandleByIndex_v2(self, index, handle):
        handle._obj.value = 1
        return 0

    def nvmlDeviceGetMemoryInfo_v2(self, device, info):
        info._obj.used, info._obj.total = 900 * MB, 8188 * MB
        return self.code

    def nvmlDeviceGetMemoryInfo(self, device, info):
        return self.code

    def nvmlDeviceGetComputeRunningProcesses_v3(self, device, count, rows):
        if self.code:
            return self.code
        room, count._obj.value = count._obj.value, len(self.procs)
        if len(self.procs) > room:
            return 7
        for row, (pid, used) in zip(rows, self.procs):
            row.pid, row.used = pid, used
        return 0


def manager(monkeypatch, nvml):
    started = []

    def run(argv, **kw):
        started.append(argv)
        return subprocess.CompletedProcess(argv, 0, "7, game.exe, 4000\n", "")

    monkeypatch.setattr(gpu.subprocess, "run", run)
    mgr = ModelManager(SimpleNamespace(), which=lambda name: name)
    mgr._nvml = nvml
    return mgr, started


def test_polling_uses_one_nvml_session_and_starts_no_process(monkeypatch):
    lib = FakeLib([(7, 4000 * MB), (8, 0xFFFFFFFFFFFFFFFF)])
    mgr, started = manager(monkeypatch, Nvml(load=lambda: lib, name_of=lambda pid: "game.exe" if pid == 7 else "x.exe"))
    for _ in range(100):
        assert mgr.vram_of("game.exe") == 4000
        assert mgr.other_vram_mb() == 4000
    assert mgr.vram_used_total() == (900, 8188)
    assert started == [] and lib.inits == 1


def test_unknown_process_memory_is_skipped_like_nvidia_smi():
    text = Nvml(load=lambda: FakeLib([(8, 0xFFFFFFFFFFFFFFFF)]), name_of=lambda pid: "x.exe").query([APPS])
    assert text == "8, x.exe, [N/A]"
    assert parse_compute_apps(text) == [] and parse_other_vram_mb(text, set()) == 0


def test_a_long_process_list_is_read_in_full():
    lib = FakeLib([(i, MB) for i in range(200)])
    assert len(Nvml(load=lambda: lib, name_of=str).query([APPS]).splitlines()) == 200


def test_without_nvml_polling_starts_nvidia_smi_once_a_minute(monkeypatch):
    def missing():
        raise OSError("no nvml.dll")

    clock = [1000.0]
    monkeypatch.setattr(gpu.time, "monotonic", lambda: clock[0])
    mgr, started = manager(monkeypatch, Nvml(load=missing))
    for _ in range(12):                       # one minute of 5-second checks
        assert mgr.vram_of("game.exe") == 4000
        clock[0] += 5
    assert len(started) == 1
    mgr.vram_of("game.exe")
    assert len(started) == 2


def test_a_failed_call_closes_the_session_and_retries_after_a_minute():
    lib, clock = FakeLib(code=15), [0.0]
    nvml = Nvml(load=lambda: lib, clock=lambda: clock[0])
    for _ in range(3):
        with pytest.raises(NvmlError):
            nvml.query([APPS])
    assert (lib.inits, lib.shutdowns) == (1, 1)
    lib.code, clock[0] = 0, 61.0
    assert nvml.query([APPS]) == "" and lib.inits == 2
