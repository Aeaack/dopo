# -*- coding: utf-8 -*-
"""系统状态采集：CPU 占用 / 内存 / GPU（温度、风扇、显存、占用）。

GPU 优先用 NVML（nvml.dll）在进程内直读：一次查询 <0.1ms，不建进程、不额外打扰驱动。
早期版本每 2 秒起一次 nvidia-smi 子进程（单次约 60ms，且要走驱动查询），全屏游戏里会有可感知的卡顿，
所以现在只在拿不到 NVML 时才退回子进程，并把频率降到 10 秒一次。
主板 / CPU 风扇转速需要 LibreHardwareMonitor 在后端运行，检测到它的 WMI 命名空间就一起读。
"""
from __future__ import annotations

import ctypes
import subprocess
import threading
import time
from ctypes import wintypes

from PySide6 import QtCore

KERNEL32 = ctypes.WinDLL("kernel32", use_last_error=True)


class MEMORYSTATUSEX(ctypes.Structure):
    _fields_ = [("dwLength", wintypes.DWORD), ("dwMemoryLoad", wintypes.DWORD),
                ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]


def _cpu_times():
    idle, kernel, user = wintypes.FILETIME(), wintypes.FILETIME(), wintypes.FILETIME()
    if not KERNEL32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)):
        return None
    def q(ft):
        return (ft.dwHighDateTime << 32) | ft.dwLowDateTime
    return q(idle), q(kernel), q(user)


def _memory():
    m = MEMORYSTATUSEX()
    m.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
    if not KERNEL32.GlobalMemoryStatusEx(ctypes.byref(m)):
        return None
    return {"pct": int(m.dwMemoryLoad), "used": m.ullTotalPhys - m.ullAvailPhys,
            "total": m.ullTotalPhys}


class _Nvml:
    """nvml.dll 的极简封装：只取温度 / 风扇 / 显存 / 占用。"""

    def __init__(self):
        self.ok = False
        self.dll = None
        self.handle = None
        self.name = ""
        try:
            dll = ctypes.CDLL("nvml.dll")
            if dll.nvmlInit_v2() != 0:
                return
            cnt = ctypes.c_uint()
            if dll.nvmlDeviceGetCount_v2(ctypes.byref(cnt)) != 0 or cnt.value < 1:
                return
            h = ctypes.c_void_p()
            if dll.nvmlDeviceGetHandleByIndex_v2(0, ctypes.byref(h)) != 0:
                return
            dll.nvmlDeviceGetName.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint]
            buf = ctypes.create_string_buffer(96)
            if dll.nvmlDeviceGetName(h, buf, 96) == 0:
                self.name = buf.value.decode("utf-8", "ignore")
            self.dll, self.handle, self.ok = dll, h, True
        except Exception:  # noqa: BLE001
            self.ok = False

    def read(self) -> dict | None:
        if not self.ok:
            return None
        d, h = self.dll, self.handle
        out = {"name": self.name, "temp": None, "fan": None,
               "vram_used": None, "vram_total": None, "util": None}

        class _Mem(ctypes.Structure):
            _fields_ = [("total", ctypes.c_ulonglong), ("free", ctypes.c_ulonglong),
                        ("used", ctypes.c_ulonglong)]

        class _Util(ctypes.Structure):
            _fields_ = [("gpu", ctypes.c_uint), ("mem", ctypes.c_uint)]

        t = ctypes.c_uint()
        if d.nvmlDeviceGetTemperature(h, 0, ctypes.byref(t)) == 0:
            out["temp"] = int(t.value)
        f = ctypes.c_uint()
        if d.nvmlDeviceGetFanSpeed(h, ctypes.byref(f)) == 0:
            out["fan"] = int(f.value)
        m = _Mem()
        if d.nvmlDeviceGetMemoryInfo(h, ctypes.byref(m)) == 0:
            out["vram_used"] = int(m.used / 1024 ** 2)
            out["vram_total"] = int(m.total / 1024 ** 2)
        u = _Util()
        if d.nvmlDeviceGetUtilizationRates(h, ctypes.byref(u)) == 0:
            out["util"] = int(u.gpu)
        return out


def _gpu():
    got = _NVML.read()
    if got is not None:
        return got
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=name,temperature.gpu,fan.speed,memory.used,memory.total,utilization.gpu",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=4, creationflags=0x08000000).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    if not out:
        return None
    parts = [p.strip() for p in out.splitlines()[0].split(",")]
    if len(parts) < 6:
        return None
    def num(x):
        try:
            return int(float(x))
        except ValueError:
            return None
    return {"name": parts[0], "temp": num(parts[1]), "fan": num(parts[2]),
            "vram_used": num(parts[3]), "vram_total": num(parts[4]), "util": num(parts[5])}


def _lhm_fans():
    """LibreHardwareMonitor 在跑的话，把风扇转速（RPM）读回来。"""
    try:
        import comtypes.client  # noqa: PLC0415
        loc = comtypes.client.CreateObject("WbemScripting.SWbemLocator")
        svc = loc.ConnectServer(".", r"root\LibreHardwareMonitor")
        rows = svc.ExecQuery("SELECT Name,Value FROM Sensor WHERE SensorType='Fan'")
        fans = []
        for s in rows:
            v = s.Value
            if v:
                fans.append({"name": str(s.Name), "rpm": int(round(float(v)))})
        return fans
    except Exception:  # noqa: BLE001
        return []


_NVML = _Nvml()
_SMI_MIN_GAP = 10.0        # 兜底用 nvidia-smi 时的最小间隔（秒），避免频繁起进程


class SysMonService(QtCore.QObject):
    updated = QtCore.Signal(dict)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._prev = _cpu_times()
        self._lhm_ok: bool | None = None
        self._fans: list[dict] = []
        self._last_fans = 0.0
        self._last_smi = 0.0
        self._gpu_cache: dict | None = None
        self.data: dict = {}

    # ---------- lifecycle ----------
    def start(self, interval: float = 2.0):
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, args=(interval,),
                                        name="wisland-sysmon", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()

    def _loop(self, interval: float):
        while not self._stop.is_set():
            try:
                self.refresh()
            except Exception:  # noqa: BLE001
                pass
            self._stop.wait(interval)

    # ---------- sample ----------
    def refresh(self) -> dict:
        now = time.monotonic()
        cur = _cpu_times()
        cpu = None
        if cur and self._prev:
            di, dk, du = (cur[0] - self._prev[0], cur[1] - self._prev[1], cur[2] - self._prev[2])
            total = dk + du
            if total > 0:
                cpu = max(0.0, min(100.0, 100.0 * (total - di) / total))
        self._prev = cur

        mem = _memory()
        if _NVML.ok:
            gpu = _NVML.read() or self._gpu_cache
        else:
            # 没有 NVML 才用 nvidia-smi，且最多 10 秒一次，结果缓存复用
            if now - self._last_smi > _SMI_MIN_GAP:
                self._last_smi = now
                self._gpu_cache = _gpu()
            gpu = self._gpu_cache

        if self._lhm_ok is None or now - self._last_fans > 15:
            self._last_fans = now
            fans = _lhm_fans()
            self._lhm_ok = bool(fans)
            self._fans = fans

        d = {
            "cpu": None if cpu is None else round(cpu),
            "mem_pct": mem["pct"] if mem else None,
            "mem_used": round(mem["used"] / 1024 ** 3, 1) if mem else None,
            "mem_total": round(mem["total"] / 1024 ** 3, 0) if mem else None,
            "gpu": gpu,
            "fans": self._fans,
        }
        self.data = d
        self.updated.emit(d)
        return d
