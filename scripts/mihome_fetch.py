# -*- coding: utf-8 -*-
"""用已登录的浏览器会话换取 ssecurity / serviceToken，拉取设备清单并写入 config.json。

前置：先跑过 scripts/mihome_login.py 完成一次登录（验证码那步手动做），
之后浏览器配置目录 data/_xiaomi_profile 里的会话仍有效，这个脚本就能静默工作，
不需要重复收验证码。

用法：
    runtime\\python.exe scripts\\mihome_fetch.py                 # 会话有效时直接用
    runtime\\python.exe scripts\\mihome_fetch.py --pwd 密码      # 会话快过期时带密码续期（一般不会弹验证码）
    runtime\\python.exe scripts\\mihome_fetch.py --replace       # 覆盖现有清单
"""
from __future__ import annotations

import hashlib
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from scripts.mihome_setup import kind_of          # noqa: E402
from scripts.mihome_tokens import merge_devices   # noqa: E402

PROFILE = os.path.join(ROOT, "data", "_xiaomi_profile")
USER = "18012933276"


def get_session(pwd: str | None):
    """返回 (ssecurity, service_token, user_id)。优先复用缓存，其次用浏览器 cookie 续期。"""
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(PROFILE, headless=True, channel="msedge")
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        # 取 _sign
        r0 = ctx.request.get("https://account.xiaomi.com/pass/serviceLogin?sid=xiaomiio&_json=true&_locale=zh_CN")
        try:
            sign = json.loads(r0.text().replace("&&&START&&&", "")).get("_sign", "")
        except Exception:  # noqa: BLE001
            sign = ""
        body = {"sid": "xiaomiio", "callback": "https://sts.api.io.mi.com/sts",
                "qs": "%3Fsid%3Dxiaomiio%26_json%3Dtrue", "user": USER, "_json": "true"}
        if pwd:
            body["hash"] = hashlib.md5(pwd.encode()).hexdigest().upper()
        if sign:
            body["_sign"] = sign
        r = ctx.request.post("https://account.xiaomi.com/pass/serviceLoginAuth2", form=body)
        j = json.loads(r.text().replace("&&&START&&&", ""))
        ssecurity, uid, loc = j.get("ssecurity"), j.get("userId"), j.get("location")
        if not loc:
            ctx.close()
            raise SystemExit(f"需要二次验证（code={j.get('code')}）。请先跑 scripts\\mihome_login.py 手动过验证码")
        ctx.request.get(loc)                      # 跟着 location 走一遍，种下 serviceToken
        token = next((c["value"] for c in ctx.cookies() if c["name"] == "serviceToken"), "")
        ctx.close()
    if not (ssecurity and token and uid):
        raise SystemExit("没拿到 ssecurity / serviceToken，会话可能已失效，请重跑 mihome_login.py")
    return ssecurity, token, uid


def main():
    args = sys.argv[1:]
    pwd = None
    if "--pwd" in args:
        pwd = args[args.index("--pwd") + 1]
    else:
        pwd = os.environ.get("XIAOMI_PWD")
    replace = "--replace" in args

    ssecurity, token, uid = get_session(pwd)
    print(f"会话就绪：userId={uid} serviceToken={token[:10]}…")

    from micloud import MiCloud
    mc = MiCloud("", "")
    mc.user_id, mc.ssecurity, mc.service_token = uid, ssecurity, token
    mc.locale = "zh_CN"
    devs_raw = mc.get_devices(country="cn") or []
    print(f"账号下共 {len(devs_raw)} 台设备")

    out = []
    for d in devs_raw:
        ip, tok = (d.get("localip") or "").strip(), (d.get("token") or "").strip()
        if not ip or len(tok) != 32:
            continue
        out.append({"name": d.get("name") or d.get("model") or "设备", "ip": ip, "token": tok,
                    "kind": kind_of(d.get("model", "")), "model": d.get("model", "")})
    if not out:
        raise SystemExit("没有可直连的设备（需要独立的 WiFi 设备，网关子设备没有 IP）")

    print(f"其中 {len(out)} 台可本地直连：")
    for d in out:
        print(f"  {d['name']:<18} {d['ip']:<16} {d['kind']:<7} {d['model']}")
    merge_devices(out, replace)


if __name__ == "__main__":
    main()
