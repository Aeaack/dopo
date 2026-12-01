# -*- coding: utf-8 -*-
"""米家设备局域网直连（miIO / MIoT），基于 python-miio。

只走本地 UDP 54321，不经小米云：每台设备需要 IP + 32 位 token + 型号，
属性映射（siid/piid）随型号不同，可在 config.json 的 mihome.devices 里覆盖。

信号 updated(dict)：
  {ok, error, devices: [{name, kind, online, on, level, ct, temp, mode, fan, hum, extra, error}]}

可控属性名（props 的 key）：
  power / brightness / color_temp / target_temp / mode / fan_level / target_humidity
"""
from __future__ import annotations

import logging
import threading

from PySide6 import QtCore

from wisland.core.bg import run_bg
from wisland.core.config import cfg

logging.getLogger("miio").setLevel(logging.ERROR)   # python-miio 握手阶段会刷 discover warning

# 各类型的默认属性对（siid, piid）。型号不同可能不一样，用设备条目的 props 覆盖。
KIND_PROPS = {
    "light": {"power": (2, 1), "brightness": (2, 2), "color_temp": (2, 3)},
    "plug": {"power": (2, 1)},
    # xiaomi.aircondition.t13 实测：2.1 开关、2.2 模式、2.4 目标温度（浮点）、3.2 风速
    "ac": {"power": (2, 1), "mode": (2, 2), "target_temp": (2, 4), "fan_level": (3, 2)},
    "fan": {"power": (2, 1), "mode": (2, 2), "fan_level": (2, 2)},
    "humidifier": {"power": (2, 1)},   # 目标湿度等属性各家不同，确认后再用 props 加
    "camera": {},                      # 摄像头没探到可写属性（2.1 读回的是无关字段），先只读
    "sensor": {"temperature": (2, 1), "humidity": (2, 2)},
}

FIELD = {"brightness": "level", "color_temp": "ct", "target_temp": "temp",
         "target_humidity": "hum", "fan_level": "fan", "mode": "mode"}
EXTRA_READ = {"temperature": "°C", "humidity": "%", "aqi": "", "pm2_5": "", "power_w": "W"}


def _pairs(d: dict) -> dict:
    out = {}
    for k, v in (d or {}).items():
        if isinstance(v, (list, tuple)) and len(v) == 2:
            out[k] = (int(v[0]), int(v[1]))
    return out


class MiDevice:
    def __init__(self, spec: dict):
        self.name = str(spec.get("name") or spec.get("ip") or "设备")
        self.ip = str(spec.get("ip") or "").strip()
        self.token = str(spec.get("token") or "").strip()
        self.kind = str(spec.get("kind") or "plug")
        self.model = spec.get("model") or None
        self.props = dict(KIND_PROPS.get(self.kind, {}))
        self.props.update(_pairs(spec.get("props")))
        self._dev = None

    def ok(self) -> bool:
        return bool(self.ip) and len(self.token) == 32

    def _build(self):
        from miio.miot_device import MiotDevice
        mapping = {n: {"siid": s, "piid": p} for n, (s, p) in self.props.items()}
        return MiotDevice(ip=self.ip, token=self.token, mapping=mapping, model=self.model,
                          timeout=2, lazy_discover=False)

    def device(self):
        if self._dev is None:
            self._dev = self._build()
        return self._dev

    def reset(self):
        self._dev = None

    def read(self) -> dict:
        dev = self.device()
        if not self.props:
            info = dev.info()          # DeviceInfo 是对象，不是 dict，不能 .get()
            if isinstance(info, dict):
                return {"model": info.get("model"), "fw": info.get("fw_ver")}
            return {"model": getattr(info, "model", None), "fw": getattr(info, "firmware_version", None)}
        vals = dev.get_properties_for_mapping()
        out = {}
        for it in vals:
            if it.get("code", 0) == 0:
                out[it.get("did") or it.get("name")] = it.get("value")
        if not out:
            raise RuntimeError("没有读到属性，可能 token 或 siid/piid 不对")
        return out

    def write(self, prop: str, value):
        if prop not in self.props:
            raise KeyError(prop)
        from miio.miot_device import MiotValueType      # Int / Float / Bool / Str（枚举值就是类型对象）
        siid, piid = self.props[prop]
        # 温度是浮点属性（21.0），整数会被拒；开关是布尔；模式 / 档位是整数
        vt = {"power": MiotValueType.Bool,
              "target_temp": MiotValueType.Float,
              "color_temp": MiotValueType.Float}.get(prop, MiotValueType.Int)
        # Bool 的转换函数是 _str2bool，只认 "true"/"false" 字符串
        val = ("true" if value else "false") if prop == "power" else float(value) if prop in ("target_temp", "color_temp") else int(value)
        self.device().set_property_by(siid, piid, val, vt)


class MiHomeService(QtCore.QObject):
    updated = QtCore.Signal(dict)
    layout_changed = QtCore.Signal()        # 设备增删 / 排序后需要重建界面的卡片

    def __init__(self):
        super().__init__()
        self.devices: list[MiDevice] = []
        self.state: list[dict] = []
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._reload()

    # ---------- 配置 ----------
    @staticmethod
    def _blank(d: MiDevice) -> dict:
        return {"name": d.name, "kind": d.kind, "ip": d.ip, "online": False, "on": False,
                "level": None, "ct": None, "temp": None, "mode": None, "fan": None,
                "hum": None, "extra": "", "prop_keys": list(d.props), "error": ""}

    PAGE_KEY, TILE_KEY = "mihome.hidden", "mihome.hidden_tiles"

    def hidden_ips(self, mode: str = "page") -> list[str]:
        key = self.TILE_KEY if mode == "tile" else self.PAGE_KEY
        return [str(x) for x in (cfg.get(key) or [])]

    def hidden_specs(self, mode: str = "page") -> list[dict]:
        """被隐藏的设备（给菜单显示用）。mode: page = 米家页，tile = 控制页方块。"""
        hid = set(self.hidden_ips(mode))
        return [d for d in (cfg.get("mihome.devices") or [])
                if isinstance(d, dict) and d.get("ip") in hid]

    def _reload(self):
        # 这里保留全部设备，隐藏只是各页面自己的显示过滤：两个页面的隐藏互不影响
        raw = [d for d in (cfg.get("mihome.devices") or [])
               if isinstance(d, dict) and d.get("ip")]
        self.devices = [MiDevice(d) for d in raw]
        self.state = [self._blank(d) for d in self.devices]

    def visible(self, mode: str = "page") -> list[int]:
        """该页面上要显示的设备下标（下标就是 self.devices 的索引）。"""
        hid = set(self.hidden_ips(mode))
        return [i for i, d in enumerate(self.devices) if d.ip not in hid]

    def reload(self) -> None:
        self._reload()
        self._emit()
        self.layout_changed.emit()
        self.refresh()

    # ---------- 隐藏 / 恢复（两个页面各自独立） ----------
    def hide(self, ip: str, mode: str = "page"):
        lst = self.hidden_ips(mode)
        key = self.TILE_KEY if mode == "tile" else self.PAGE_KEY
        if ip and ip not in lst:
            lst.append(ip)
            cfg.set(key, lst)
            self._emit()
            self.layout_changed.emit()

    def unhide(self, ip: str, mode: str = "page"):
        key = self.TILE_KEY if mode == "tile" else self.PAGE_KEY
        cfg.set(key, [x for x in self.hidden_ips(mode) if x != ip])
        self._emit()
        self.layout_changed.emit()
        self.refresh()

    def enabled(self) -> bool:
        return bool(self.devices) and bool(cfg.get("mihome.enabled", True))

    # ---------- 生命周期 ----------
    def start(self):
        if not self.enabled() or (self._thread and self._thread.is_alive()):
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="wisland-mihome", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()

    def _loop(self):
        while not self._stop.is_set():
            try:
                self.poll()
            except Exception:  # noqa: BLE001
                pass
            self._stop.wait(max(3.0, float(cfg.get("mihome.poll_s", 10))))

    # ---------- 轮询 ----------
    def poll(self):
        both_hidden = set(self.hidden_ips("page")) & set(self.hidden_ips("tile"))
        for i, dev in enumerate(self.devices):
            if self._stop.is_set():
                return
            st = self.state[i]
            if dev.ip in both_hidden:       # 两个页面都不显示，就不用轮询了
                continue
            if not dev.ok():
                st.update(online=False, error="缺少 IP 或 token 不是 32 位")
                continue
            try:
                vals = dev.read()
                st.update(online=True, error="")
                if "power" in vals:
                    st["on"] = bool(vals.get("power"))
                for prop, field in FIELD.items():
                    if prop in vals:
                        try:
                            v = float(vals[prop])
                            st[field] = int(round(v)) if prop == "target_temp" else int(v)
                        except (TypeError, ValueError):
                            st[field] = None
                extra = []
                for key, unit in EXTRA_READ.items():
                    if key in vals and vals[key] is not None:
                        extra.append(f"{vals[key]}{unit}" if unit else f"{vals[key]}")
                if extra:
                    st["extra"] = " · ".join(extra)
            except Exception as e:  # noqa: BLE001
                dev.reset()          # 下次重建 socket，设备换 IP / 重启后能自愈
                st.update(online=False, error=type(e).__name__)
        self._emit()

    def _emit(self):
        self.updated.emit({"ok": self.enabled(),
                           "error": "" if self.devices else "未配置米家设备",
                           "devices": [dict(s) for s in self.state]})

    # ---------- 控制 ----------
    def _write(self, idx: int, prop: str, value):
        if not (0 <= idx < len(self.devices)):
            return
        dev = self.devices[idx]

        def job():
            dev.write(prop, value)
            return True

        def done(_):
            run_bg(self.poll)

        def fail(e):
            st = self.state[idx]
            st["error"] = type(e).__name__
            dev.reset()
            self._emit()

        run_bg(job, on_done=done, on_error=fail)

    def toggle(self, idx: int):
        if not (0 <= idx < len(self.devices)) or "power" not in self.devices[idx].props:
            return
        want = not bool(self.state[idx].get("on"))
        self.state[idx]["on"] = want        # 乐观更新，点下去立刻有反馈
        self._emit()
        self._write(idx, "power", want)

    def _set(self, idx: int, prop: str, field: str, value, lo: int, hi: int):
        if not (0 <= idx < len(self.devices)) or prop not in self.devices[idx].props:
            return
        value = max(lo, min(hi, int(value)))
        self.state[idx][field] = value
        self._emit()
        self._write(idx, prop, value)

    def set_level(self, idx: int, level: int):
        self._set(idx, "brightness", "level", level, 1, 100)

    def set_ct(self, idx: int, kelvin: int):
        self._set(idx, "color_temp", "ct", kelvin, 1700, 6500)

    def set_temp(self, idx: int, temp: int):
        self._set(idx, "target_temp", "temp", temp, 16, 30)

    def set_mode(self, idx: int, mode: int):
        self._set(idx, "mode", "mode", mode, 0, 9)

    def set_fan(self, idx: int, level: int):
        self._set(idx, "fan_level", "fan", level, 1, 5)

    def set_hum(self, idx: int, hum: int):
        self._set(idx, "target_humidity", "hum", hum, 30, 80)

    def refresh(self):
        """界面点刷新时立刻拉一次，不等轮询周期。"""
        run_bg(self.poll)

    # ---------- 排序 ----------
    def reorder(self, ips: list[str]) -> bool:
        """按传入的 IP 顺序重排设备并写回 config.json。"""
        raw = list(cfg.get("mihome.devices") or [])
        by_ip = {d.get("ip"): d for d in raw if d.get("ip")}
        order = [by_ip[i] for i in ips if i in by_ip]
        slots = [k for k, d in enumerate(raw) if d.get("ip") in set(ips)]
        if len(order) != len(slots):
            return False
        new = list(raw)
        for k, dev in zip(slots, order):      # 只占用这些设备原来的位置，隐藏的保持不动
            new[k] = dev
        if not new or new == raw:
            return False
        cfg.set("mihome.devices", new)
        self._reload()
        self._emit()
        self.layout_changed.emit()
        self.refresh()
        return True

    def move(self, idx: int, delta: int) -> bool:
        """上移 / 下移一台设备：顺序写回 config.json 并重建状态。"""
        raw = list(cfg.get("mihome.devices") or [])
        if not (0 <= idx < len(raw)) or not (0 <= idx + delta < len(raw)):
            return False
        raw[idx], raw[idx + delta] = raw[idx + delta], raw[idx]
        cfg.set("mihome.devices", raw)
        self._reload()
        self._emit()
        self.refresh()
        return True
