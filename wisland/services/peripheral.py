# -*- coding: utf-8 -*-
"""无线外设电量（MCHOSE 鼠标 / 键盘），厂商 HID 协议直读，不经 M HUB。

两套协议，按 HID 集合区分（细节见 scripts/mchose_battery.py）：
  鼠标  usage page 0xFF01·usage 0x0001，65 字节 Feature，0x11 报告族
  键盘  usage page 0xFF02，20 字节 report 0x13，命令 0x4A，[5] 电量、[19] 校验和

读取节奏（按需求）：
  启动后读一次；之后每 poll_s（默认 1 小时）一次，且等系统空闲 idle_s 秒才真正去读，
  不空闲就每 2 分钟重试，最多等 30 分钟，超时也读一次（别让提醒永远发不出来）。

信号：
  updated(list)      每次读完广播设备列表
  low_battery(dict)  某台设备降到 low_pct 以下时发一次（充上电 / 回到阈值以上后重新武装）
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import threading
import time

from PySide6 import QtCore

from wisland.core.bg import run_bg
from wisland.core.config import cfg

MOUSE_PAGE, MOUSE_USAGE = 0xFF01, 0x0001
KBD_PAGE = 0xFF02
FEAT_LEN = 65
KBD_LEN = 20
KBD_RID = 0x13
KBD_CMD = 0x4A
MODE = {0: "有线", 1: "2.4G", 2: "蓝牙"}
KIND_LABEL = {"mouse": "鼠标", "kbd": "键盘"}
RETRY_S = 120          # 系统不空闲时的重试间隔
MAX_DEFER_S = 1800     # 最多推迟半小时，之后强制读一次


def _idle_seconds() -> float:
    """系统空闲了多久（秒）。取不到就返回 0（当作在用）。"""
    try:
        class LASTINPUTINFO(ctypes.Structure):
            _fields_ = [("cbSize", wt.UINT), ("dwTime", wt.DWORD)]

        info = LASTINPUTINFO()
        info.cbSize = ctypes.sizeof(info)
        if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info)):
            return 0.0
        tick = ctypes.windll.kernel32.GetTickCount()
        return ((tick - info.dwTime) & 0xFFFFFFFF) / 1000.0
    except Exception:                      # noqa: BLE001
        return 0.0


# ---------------- 协议：纯函数，跑在后台线程 ----------------

def _mouse_decode(buf: bytes):
    for bank, raw in (("plain", buf), ("xor", bytes(b ^ 0xFF for b in buf))):
        pl = raw[2:]
        if len(pl) >= 11 and pl[0:2] == b"\x37\x38" and 0 <= pl[9] <= 100:
            return {"percent": pl[9], "charge": pl[10], "mode": pl[8] & 7,
                    "linked": bool(pl[8] & 0x08)}
    return None


def _read_mouse(hid, d):
    h = hid.device()
    h.open_path(d["path"])
    h.set_nonblocking(1)
    try:
        def send(cmd: int):
            h.send_feature_report(bytes([0x11, (~cmd) & 0xFF] + [0xFF] * (FEAT_LEN - 2)))

        send(0x03)                          # 唤醒配对
        time.sleep(0.12)
        while h.read(FEAT_LEN):
            pass
        send(0x06)                          # 状态查询
        t0 = time.time()
        while time.time() - t0 < 0.6:       # 等 e5 06 ACK
            r = h.read(FEAT_LEN)
            if r and bytes(r)[:3] == b"\x13\x1a\xf9":
                break
            time.sleep(0.005)
        for _ in range(10):
            try:
                st = _mouse_decode(bytes(h.get_feature_report(0x11, FEAT_LEN)))
            except Exception:               # noqa: BLE001
                st = None
            if st:
                return st
            time.sleep(0.05)
        return None
    finally:
        h.close()


def _kbd_sum(buf) -> int:
    return sum(buf[:KBD_LEN - 1]) & 0xFF


def _kbd_parse(frame: bytes):
    if (len(frame) != KBD_LEN or frame[0] != KBD_RID or frame[1] != KBD_CMD
            or frame[2] != 0x01 or frame[3] != 0 or frame[4] != 0x02):
        return None
    if frame[KBD_LEN - 1] != _kbd_sum(frame) or frame[5] > 100:
        return None
    return {"percent": frame[5], "charge": 1 if (frame[6] >> 4) == 1 else 0,
            "mode": 1, "linked": True}


def _read_keyboard(hid, d):
    h = hid.device()
    h.open_path(d["path"])
    h.set_nonblocking(1)
    try:
        t0 = time.time()                    # 清掉残留
        while time.time() - t0 < 0.15:
            try:
                if not h.read(64):
                    break
            except OSError:
                break
        f = bytearray(KBD_LEN)
        f[0], f[1], f[2], f[3] = KBD_RID, KBD_CMD, 0x01, 0x00
        f[KBD_LEN - 1] = _kbd_sum(f)
        for attempt in range(3):
            if attempt:
                time.sleep(0.12)
            try:
                h.write(bytes(f))
            except Exception:               # noqa: BLE001
                return None
            t0 = time.time()
            while (time.time() - t0) * 1000 < 500:
                try:
                    r = h.read(64)
                except OSError:
                    break
                if not r:
                    continue
                b = bytes(r)
                if len(b) < 2 or b[0] != KBD_RID or b[1] != KBD_CMD:
                    continue
                if len(b) == KBD_LEN and b[4] == 0 and b[KBD_LEN - 1] == _kbd_sum(b):
                    continue                # 查询回显，跳过
                st = _kbd_parse(b)
                if st:
                    return st
        return None
    finally:
        h.close()


def scan() -> list[dict]:
    """扫一遍所有 MCHOSE 厂商集合，返回能读到电量的设备。"""
    try:
        import hid
    except ImportError:
        raise RuntimeError("缺少 hidapi（runtime 里 pip install hidapi）")
    out, seen = [], set()
    for d in hid.enumerate(0, 0):
        page = d["usage_page"]
        if page == KBD_PAGE:
            kind, fn = "kbd", _read_keyboard
        elif page == MOUSE_PAGE and d["usage"] == MOUSE_USAGE:
            kind, fn = "mouse", _read_mouse
        else:
            continue
        name = d.get("product_string") or "MCHOSE"
        if (name, kind) in seen:            # 同一台设备会有多个集合，只取一份
            continue
        try:
            st = fn(hid, d)
        except Exception:                   # noqa: BLE001
            st = None
        if not st:
            continue
        seen.add((name, kind))
        st.update(name=name, kind=kind, ts=time.time(),
                  label=KIND_LABEL.get(kind, "设备"))
        out.append(st)
    return out


# ---------------- 服务 ----------------

class PeriphService(QtCore.QObject):
    updated = QtCore.Signal(list)
    low_battery = QtCore.Signal(dict)

    def __init__(self):
        super().__init__()
        self.devices: list[dict] = []
        self.error = ""
        self._busy = False
        self._alerted: dict[tuple, bool] = {}
        self._lock = threading.Lock()
        self._defer_s = 0                  # 累计推迟了多久
        self._timer = QtCore.QTimer(self, timeout=self._tick)
        self._timer.setSingleShot(False)
        self._retry = QtCore.QTimer(self, singleShot=True, timeout=self._forced_read)
        self._boot = QtCore.QTimer(self, singleShot=True, timeout=self.refresh)
        self._boot.setInterval(2500)       # 开机先让系统喘口气

    # ---------- 生命周期 ----------
    def start(self):
        if not cfg.get("peripheral.enabled", True):
            return
        period = max(300, int(cfg.get("peripheral.poll_s", 3600) or 3600))
        self._timer.setInterval(period * 1000)
        self._timer.start()
        self._boot.start()                 # 开机读一次

    def stop(self):
        for t in (self._timer, self._retry, self._boot):
            t.stop()

    def refresh(self):
        """外部触发 / 开机第一次：立刻读一次（不受空闲限制）。"""
        self._read()

    # ---------- 节奏 ----------
    def _tick(self):
        self._maybe_read()

    def _forced_read(self):
        self._maybe_read()

    def _maybe_read(self):
        idle_s = float(cfg.get("peripheral.idle_s", 60) or 0)
        if _idle_seconds() >= idle_s:
            self._defer_s = 0
            self._read()
            return
        self._defer_s += RETRY_S
        if self._defer_s >= MAX_DEFER_S:
            self._defer_s = 0
            self._read()                   # 等太久了，直接读，别让提醒永远发不出来
        else:
            self._retry.start(RETRY_S * 1000)

    def _read(self):
        if self._busy:
            return
        self._busy = True
        run_bg(scan, on_done=self._apply, on_error=self._fail)

    def _fail(self, e):
        self._busy = False
        self.error = f"{type(e).__name__}: {e}"

    def _apply(self, devices):
        self._busy = False
        self.error = ""
        prev = {(d["name"], d["kind"]): d.get("percent") for d in self.devices}
        self.devices = list(devices or [])
        self.updated.emit(self.devices)
        low = int(cfg.get("peripheral.low_pct", 20) or 20)
        for d in self.devices:
            key = (d["name"], d["kind"])
            pct = d.get("percent")
            if pct is None:
                continue
            if pct > low or d.get("charge") == 1:
                self._alerted[key] = False          # 回到阈值以上 / 正在充电，重新武装
                continue
            was = prev.get(key)
            if not self._alerted.get(key) and (was is None or was > low):
                self._alerted[key] = True
                self.low_battery.emit(d)
