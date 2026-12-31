"""GPU memory numbers read in-process from NVIDIA's own library (NVML).

`nvidia-smi` prints the same numbers, but every call is a new process. The GPU check runs every
few seconds all day, so it must not start one each time (2026-12-22: memory filled up over days).
"""
from __future__ import annotations

import ctypes
import os
import threading
import time
from pathlib import Path

_SUCCESS = 0
_INSUFFICIENT_SIZE = 7
_NOT_AVAILABLE = 0xFFFFFFFFFFFFFFFF      # Windows does not report memory per process for every app
_MB = 1024 * 1024
RETRY_SECONDS = 60


class NvmlError(RuntimeError):
    """NVML is missing or refused a call."""


class _Memory(ctypes.Structure):
    _fields_ = [("total", ctypes.c_ulonglong), ("free", ctypes.c_ulonglong), ("used", ctypes.c_ulonglong)]


class _MemoryV2(ctypes.Structure):
    _fields_ = [("version", ctypes.c_uint), ("total", ctypes.c_ulonglong), ("reserved", ctypes.c_ulonglong),
                ("free", ctypes.c_ulonglong), ("used", ctypes.c_ulonglong)]


class _Process(ctypes.Structure):
    _fields_ = [("pid", ctypes.c_uint), ("used", ctypes.c_ulonglong),
                ("gpu_instance", ctypes.c_uint), ("compute_instance", ctypes.c_uint)]


def _load_library():
    if os.name == "nt":
        root = Path(os.environ.get("SystemRoot", r"C:\Windows"))
        return ctypes.CDLL(str(root / "System32" / "nvml.dll"))
    return ctypes.CDLL("libnvidia-ml.so.1")


def _process_name(pid: int) -> str:
    try:
        import psutil
        return psutil.Process(pid).name()
    except Exception:  # noqa: BLE001  the process ended, or it is protected
        return "?"


class Nvml:
    """One open NVML session. After a failure it waits a minute before trying again."""

    def __init__(self, load=_load_library, name_of=_process_name, clock=time.monotonic):
        self._load, self._name_of, self._clock = load, name_of, clock
        self._lib = None
        self._devices: list[ctypes.c_void_p] = []
        self._retry_at = 0.0
        self._lock = threading.Lock()

    def query(self, args: list[str]) -> str:
        """The text `nvidia-smi <args> --format=csv,noheader,nounits` would print. Raises NvmlError."""
        with self._lock:
            self._open()
            try:
                if args[0] == "--query-gpu=memory.used,memory.total":
                    used, total = self._memory(self._devices[0])
                    return f"{used // _MB}, {total // _MB}\n"
                if args[0].startswith("--query-compute-apps="):
                    return self._apps(args[0].split("=", 1)[1].split(","))
            except NvmlError:
                self._close()
                raise
        raise NvmlError(f"no NVML version of {args[0]}")

    def _open(self) -> None:
        if self._lib is not None:
            return
        if self._clock() < self._retry_at:
            raise NvmlError("NVML failed a moment ago")
        self._retry_at = self._clock() + RETRY_SECONDS
        try:
            lib = self._load()
            self._check(lib.nvmlInit_v2())
        except (OSError, AttributeError) as e:
            raise NvmlError(f"NVML could not be loaded: {e}") from e
        self._lib = lib
        try:
            count = ctypes.c_uint(0)
            self._check(lib.nvmlDeviceGetCount_v2(ctypes.byref(count)))
            devices = []
            for index in range(count.value):
                handle = ctypes.c_void_p()
                self._check(lib.nvmlDeviceGetHandleByIndex_v2(ctypes.c_uint(index), ctypes.byref(handle)))
                devices.append(handle)
            if not devices:
                raise NvmlError("no NVIDIA GPU")
            self._devices = devices
        except (NvmlError, AttributeError) as e:
            self._close()
            raise NvmlError(str(e)) from e

    def _close(self) -> None:
        lib, self._lib, self._devices = self._lib, None, []
        self._retry_at = self._clock() + RETRY_SECONDS
        if lib is not None:
            try:
                lib.nvmlShutdown()
            except Exception:  # noqa: BLE001
                pass

    @staticmethod
    def _check(code: int) -> None:
        if code != _SUCCESS:
            raise NvmlError(f"NVML error {code}")

    def _memory(self, device) -> tuple[int, int]:
        call = getattr(self._lib, "nvmlDeviceGetMemoryInfo_v2", None)
        if call is not None:                       # v2 leaves out the driver's reserve, as nvidia-smi does
            info = _MemoryV2()
            info.version = ctypes.sizeof(_MemoryV2) | (2 << 24)
            if call(device, ctypes.byref(info)) == _SUCCESS:
                return info.used, info.total
        info = _Memory()
        self._check(self._lib.nvmlDeviceGetMemoryInfo(device, ctypes.byref(info)))
        return info.used, info.total

    def _apps(self, columns: list[str]) -> str:
        call = getattr(self._lib, "nvmlDeviceGetComputeRunningProcesses_v3", None)
        if call is None:
            raise NvmlError("this NVIDIA driver is too old to list processes")
        lines = []
        for device in self._devices:
            size = 64
            while True:
                count, rows = ctypes.c_uint(size), (_Process * size)()
                code = call(device, ctypes.byref(count), rows)
                if code != _INSUFFICIENT_SIZE or size >= 4096:
                    break
                size = max(count.value, size) * 2
            self._check(code)
            for row in rows[:count.value]:
                values = {"pid": str(row.pid),
                          "used_gpu_memory": "[N/A]" if row.used == _NOT_AVAILABLE else str(row.used // _MB)}
                if "process_name" in columns:
                    values["process_name"] = self._name_of(row.pid)
                lines.append(", ".join(values[c] for c in columns))
        return "\n".join(lines)
