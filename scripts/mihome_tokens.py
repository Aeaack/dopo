# -*- coding: utf-8 -*-
"""从米家 App 备份里提取设备的 IP / token，并写进 config.json 的 mihome.devices。

安卓：
    1. 手机开 USB 调试，连电脑
    2. tools\\platform-tools\\adb.exe backup -noapk com.xiaomi.smarthome    （手机上点「备份我的数据」，密码留空）
    3. runtime\\python.exe scripts\\mihome_tokens.py backup.ab

iOS：
    1. iTunes / 访达 备份手机（加密备份的话把密码带上：--password 1234）
    2. runtime\\python.exe scripts\\mihome_tokens.py "%APPDATA%\\Apple\\MobileSync\\Backup\\<设备ID>"

其它参数：
    --replace          覆盖现有清单（默认按 IP 合并，保留你改过的名字）
    --dry-run          只看结果，不写配置
"""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
CONFIG = os.path.join(ROOT, "config.json")

from scripts.mihome_setup import kind_of          # noqa: E402

def _find_db(backup: str, password: str | None) -> str:
    """调 python-miio 自带的提取器把 miio2.db 落盘，再自己读，避免解析它的人话输出。"""
    db = os.path.join(tempfile.gettempdir(), "wisland_miio.db")
    if os.path.exists(db):
        os.remove(db)
    cmd = [sys.executable, "-m", "miio.extract_tokens", backup, "--write-to-disk", db]
    if password:
        cmd += ["--password", password]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
    if not os.path.exists(db):
        print(r.stdout[-800:] or "", r.stderr[-800:] or "", sep="\n")
        raise SystemExit("没能从备份里取出 miio2.db：确认备份里包含米家 App 的数据")
    return db


def merge_devices(devs: list[dict], replace: bool = False) -> int:
    """把设备写进 config.json：按 IP 合并，保留用户改过的名字 / kind / props。返回最终条数。"""
    cfg = json.load(io.open(CONFIG, encoding="utf-8")) if os.path.exists(CONFIG) else {}
    sec = cfg.setdefault("mihome", {"enabled": True, "poll_s": 10, "devices": []})
    old = {d.get("ip"): d for d in (sec.get("devices") or []) if d.get("ip")}
    out = []
    for d in devs:
        prev = old.get(d["ip"])
        if prev and prev.get("name"):
            d["name"] = prev["name"]
            for k in ("props", "kind"):
                if k in prev:
                    d[k] = prev[k]
        out.append(d)
    if not replace:
        for ip, prev in old.items():
            if ip not in {d["ip"] for d in out}:
                out.append(prev)
    sec["devices"] = out
    io.open(CONFIG, "w", encoding="utf-8").write(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n")
    print(f"已写入 {CONFIG}（{len(out)} 台）。右键灵动岛 → 重新加载配置后即可看到。")
    return len(out)


def main():
    args = [a for a in sys.argv[1:]]
    if not args:
        print(__doc__)
        return
    replace = "--replace" in args
    dry = "--dry-run" in args
    password = None
    if "--password" in args:
        password = args[args.index("--password") + 1]
    path = [a for a in args if not a.startswith("--") and a != password][0]
    if not os.path.exists(path):
        raise SystemExit(f"路径不存在：{path}")

    from miio.extract_tokens import BackupDatabaseReader
    db = _find_db(path, password)
    devs = []
    for d in BackupDatabaseReader(False).read_tokens(db):
        ip, token = (d.ip or "").strip(), (d.token or "").strip()
        if not ip or len(token) != 32:
            continue
        devs.append({"name": d.name or d.model or "设备", "ip": ip, "token": token,
                     "kind": kind_of(d.model or ""), "model": d.model or ""})
    if not devs:
        raise SystemExit("备份里没有可直连的设备（网关子设备没有独立 IP，无法本地直连）")

    print(f"找到 {len(devs)} 台可直连设备：")
    for d in devs:
        print(f"  {d['name']:<14} {d['ip']:<16} {d['kind']:<7} {d['model']}")
    if dry:
        return

    merge_devices(devs, replace)


if __name__ == "__main__":
    main()
