# -*- coding: utf-8 -*-
"""拉取米家设备清单（IP / token / 型号），生成可直接粘进 config.json 的 mihome.devices。

用法（安装目录下）：
    runtime\\python.exe scripts\\mihome_setup.py <小米账号> <密码> [地区，默认 cn]
    runtime\\python.exe scripts\\mihome_setup.py --dump <IP> <token>      # 只测一台设备

注意：小米云登录接口近期常返回 MiCloudAccessDenied（小米侧限制），失败时改用米家 App 备份里的
token 提取工具 miio-extract-tokens，或从路由器里给设备固定 IP 后手工填写。
"""
from __future__ import annotations

import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

# 型号前缀 -> kind（决定默认 siid/piid，可在配置里用 props 覆盖）
KIND_RULES = [
    ("zhimi.aircondition", "ac"), ("xiaomi.aircondition", "ac"), ("zhimi.airpurifier", "fan"),
    ("zhimi.fan", "fan"), ("dmaker.fan", "fan"), ("chuangmi.plug", "plug"), ("cuco.plug", "plug"),
    ("deerma.humidifier", "humidifier"), ("zhimi.humidifier", "humidifier"),
    ("chuangmi.camera", "camera"), ("mijia.camera", "camera"),
    ("yeelink.light", "light"), ("yeelink.lamp", "light"), ("mijia.light", "light"),
    ("philips.light", "light"), ("lumi.", "sensor"), ("miaomiaoce.", "sensor"),
]


def kind_of(model: str) -> str:
    m = (model or "").lower()
    for prefix, kind in KIND_RULES:
        if m.startswith(prefix):
            return kind
    return "plug"


def cloud_devices(user: str, password: str, country: str) -> list[dict]:
    from micloud import MiCloud
    mc = MiCloud(user, password)
    if not mc.login():
        raise SystemExit("登录失败：账号密码不对，或被小米风控拦截（MiCloudAccessDenied）")
    out = []
    for d in mc.get_devices(country=country) or []:
        ip = d.get("localip") or ""
        token = d.get("token") or ""
        if not ip or len(token) != 32:
            continue
        out.append({"name": d.get("name") or d.get("model") or "设备", "ip": ip, "token": token,
                    "kind": kind_of(d.get("model", "")), "model": d.get("model", "")})
    return out


def dump(ip: str, token: str):
    from miio import Device
    d = Device(ip=ip, token=token, timeout=5, lazy_discover=False)
    info = d.info()
    print(json.dumps(info, ensure_ascii=False, indent=2, default=str))


def main():
    args = sys.argv[1:]
    if not args:
        print(__doc__)
        return
    if args[0] == "--dump":
        dump(args[1], args[2])
        return
    if len(args) < 2:
        print(__doc__)
        return
    user, pwd = args[0], args[1]
    country = args[2] if len(args) > 2 else "cn"
    devs = cloud_devices(user, pwd, country)
    print(json.dumps(devs, ensure_ascii=False, indent=2))
    print(f"\n# 共 {len(devs)} 台，把它整段粘到 config.json 的 mihome.devices 里，改好 name 即可", file=sys.stderr)


if __name__ == "__main__":
    main()
