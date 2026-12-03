# -*- coding: utf-8 -*-
"""读 MCHOSE 无线外设电量（厂商 HID 协议，不需要 M HUB）。

两套协议，按 HID 集合区分：

A. 鼠标 / 部分接收器 —— vendor 集合 usage page 0xFF01·usage 0x0001，65 字节 Feature
   SET_FEATURE 0x11 + (~cmd) + 0xFF…   cmd 0x03 唤醒 / 0x06 查状态
   设备回中断 IN 的 0x13 帧（取反是 e5 03 / e5 06 的 ACK），再 GET_FEATURE(0x11)
   两 bank 交替（XOR 0xFF / 明文），以 [2..3]==37 38(VID) 判断 bank
   payload[8]&7 连接方式 / &8 在线位，[9] 电量，[10] 充电状态(0/1/2)
   有线 PID 100B、2.4G 也会换 PID（本机见过 100B / 4019）

B. 键盘 —— vendor 集合 usage page 0xFF02，In/Out 都 20 字节，HID report 0x13
   帧：[0]=0x13 [1]=命令 0x4A [2..3]=01 00 [19]=sum([0..18])&0xFF
   回复：13 4A 01 00 02 <电量> <bitfield> … <校验和>，[6] 高 4 位 == 1 表示充电中
   注意先跳过「查询回显」帧（[4]==0），否则会读到 0%

用法：
    runtime\\python.exe scripts\\mchose_battery.py        # 列出所有能读到的设备
    runtime\\python.exe scripts\\mchose_battery.py --raw  # 附带原始帧
"""
from __future__ import annotations

import sys
import time

MOUSE_PAGE, MOUSE_USAGE = 0xFF01, 0x0001
KBD_PAGE = 0xFF02
FEAT_LEN = 65
KBD_LEN = 20
KBD_RID = 0x13
KBD_CMD = 0x4A
MODE = {0: "有线", 1: "2.4G", 2: "蓝牙"}
CHARGE = {0: "放电中", 1: "充电中", 2: "已充满"}


def _hid():
    try:
        import hid
    except ImportError as e:
        raise SystemExit("缺少 hidapi：pip install hidapi") from e
    return hid


# ---------------- A. 65 字节 Feature（鼠标） ----------------

def _decode_mouse(buf: bytes):
    for bank, raw in (("plain", buf), ("xor", bytes(b ^ 0xFF for b in buf))):
        pl = raw[2:]
        if len(pl) >= 11 and pl[0:2] == b"\x37\x38" and 0 <= pl[9] <= 100:
            return {"bank": bank, "percent": pl[9], "charge": pl[10],
                    "mode": pl[8] & 7, "linked": bool(pl[8] & 0x08), "raw": raw}
    return None


def read_mouse(hid, d) -> dict | None:
    h = hid.device()
    h.open_path(d["path"])
    h.set_nonblocking(1)
    try:
        def send(cmd: int):
            h.send_feature_report(bytes([0x11, (~cmd) & 0xFF] + [0xFF] * (FEAT_LEN - 2)))

        send(0x03)                                 # 唤醒配对
        time.sleep(0.12)
        while h.read(FEAT_LEN):
            pass
        send(0x06)                                 # 状态查询
        t0 = time.time()
        while time.time() - t0 < 0.6:              # 等 e5 06 ACK
            r = h.read(FEAT_LEN)
            if r and bytes(r)[:3] == b"\x13\x1a\xf9":
                break
            time.sleep(0.005)
        for _ in range(12):
            try:
                st = _decode_mouse(bytes(h.get_feature_report(0x11, FEAT_LEN)))
            except Exception:                      # noqa: BLE001
                st = None
            if st:
                return st
            time.sleep(0.05)
        return None
    finally:
        h.close()


# ---------------- B. 20 字节 0x13 帧（键盘） ----------------

def _kbd_checksum(buf) -> int:
    return sum(buf[:KBD_LEN - 1]) & 0xFF


def _parse_kbd(frame: bytes):
    if len(frame) != KBD_LEN:
        return None
    if frame[0] != KBD_RID or frame[1] != KBD_CMD:
        return None
    if frame[2] != 0x01 or frame[3] != 0 or frame[4] != 0x02:
        return None
    if frame[KBD_LEN - 1] != _kbd_checksum(frame):
        return None
    if frame[5] > 100:
        return None
    return {"percent": frame[5], "charge": 1 if (frame[6] >> 4) == 1 else 0,
            "mode": 1, "linked": True, "raw": frame}


def read_keyboard(hid, d) -> dict | None:
    h = hid.device()
    h.open_path(d["path"])
    h.set_nonblocking(1)
    try:
        t0 = time.time()                           # 清掉残留报文
        while time.time() - t0 < 0.15:
            try:
                if not h.read(64):
                    break
            except OSError:
                break
        f = bytearray(KBD_LEN)
        f[0], f[1], f[2], f[3] = KBD_RID, KBD_CMD, 0x01, 0x00
        f[KBD_LEN - 1] = _kbd_checksum(f)
        for attempt in range(3):
            if attempt:
                time.sleep(0.12)
            try:
                h.write(bytes(f))
            except Exception:                      # noqa: BLE001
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
                if len(b) == KBD_LEN and b[4] == 0 and b[KBD_LEN - 1] == _kbd_checksum(b):
                    continue                       # 查询回显，跳过
                st = _parse_kbd(b)
                if st:
                    return st
        return None
    finally:
        h.close()


# ---------------- 汇总 ----------------

def main() -> int:
    hid = _hid()
    show_raw = "--raw" in sys.argv
    rows = []

    for d in hid.enumerate(0, 0):
        if d["usage_page"] == KBD_PAGE:
            kind = "kbd"
        elif d["usage_page"] == MOUSE_PAGE and d["usage"] == MOUSE_USAGE:
            kind = "mouse"
        else:
            continue
        try:
            st = read_keyboard(hid, d) if kind == "kbd" else read_mouse(hid, d)
        except Exception:                          # noqa: BLE001
            st = None
        if st:
            rows.append((d.get("product_string") or "MCHOSE", kind, st))

    if not rows:
        print("没读到电量（设备休眠 / 被厂商软件独占）")
        return 1

    seen = set()
    for name, kind, st in rows:
        if (name, kind) in seen:
            continue
        seen.add((name, kind))
        label = "鼠标" if kind == "mouse" else "键盘"
        conn = MODE.get(st["mode"], st["mode"])
        if st["mode"] == 1 and not st["linked"]:
            conn += "(未连接)"
        print(f"{name:<24} {label}  {st['percent']:>3}%  "
              f"{CHARGE.get(st['charge'], st['charge'])}  {conn}")
        if show_raw:
            print(f"    帧: {st['raw'][:16].hex()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
