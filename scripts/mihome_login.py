# -*- coding: utf-8 -*-
"""浏览器半自动登录小米账号（含 2FA 验证码），取出设备清单并写进 config.json。

原理：micloud 只实现了「密码 → location」两步，账号开了二次验证时小米只返回
notificationUrl（没有 location），它就报 AccessDenied。这里用真浏览器完成登录和验证码，
同时拦下 serviceLoginAuth2 的响应拿到 ssecurity / userId，从 sts 页面拿 serviceToken，
再交给 micloud 请求设备列表——不逆向小米的风控签名。

用法（安装目录下）：
    runtime\\python.exe scripts\\mihome_login.py            # 打开浏览器，登录完自动写入
    runtime\\python.exe scripts\\mihome_login.py --replace  # 覆盖现有清单
"""
from __future__ import annotations

import json
import json
import os
import re
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from scripts.mihome_setup import kind_of          # noqa: E402
from scripts.mihome_tokens import merge_devices   # noqa: E402

LOGIN_URL = "https://account.xiaomi.com/pass/serviceLogin?sid=xiaomiio&callback=https%3A%2F%2Fsts.api.io.mi.com%2Fsts"
PROFILE = os.path.join(ROOT, "data", "_xiaomi_profile")
WAIT_S = 900        # 验证码有冷却，给足时间，避免刚到就超时关窗


def _launch(p):
    """优先用系统自带的 Edge / Chrome（免下载 Chromium），都没有才回落到 Playwright 自带浏览器。"""
    args = ["--disable-blink-features=AutomationControlled"]
    err = None
    for channel in ("msedge", "chrome", None):
        try:
            kw = {"channel": channel} if channel else {}
            return p.chromium.launch_persistent_context(
                PROFILE, headless=False, viewport={"width": 460, "height": 760}, args=args, **kw)
        except Exception as e:  # noqa: BLE001
            err = e
    raise SystemExit(f"启动浏览器失败：{err}\n（本机没装 Edge/Chrome 时先运行 runtime\\python.exe -m playwright install chromium）")


def main():
    args = sys.argv[1:]
    replace = "--replace" in args
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        raise SystemExit("缺少 playwright：runtime\\python.exe -m pip install playwright && runtime\\python.exe -m playwright install chromium")

    auth: dict = {}
    with sync_playwright() as p:
        ctx = _launch(p)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()

        seen: list[str] = []

        def on_response(resp):
            # 小米这个接口返回 JSONP：&&&START&&&{...}，resp.json() 会直接失败，必须自己剥前缀
            if "serviceLoginAuth2" in resp.url or "login" in resp.url:
                seen.append(resp.url.split("?")[0])
            if "serviceLoginAuth2" in resp.url:
                try:
                    txt = resp.text().replace("&&&START&&&", "").strip()
                    auth.update(json.loads(txt))
                except Exception:  # noqa: BLE001
                    pass

        page.on("response", on_response)
        page.goto(LOGIN_URL, timeout=60000)
        print("浏览器已打开。请在上面完成：输入手机号 + 密码 → 点「发送验证码」→ 填入收到的验证码。", flush=True)
        print(f"登录成功后会自动继续（最多等 {WAIT_S // 60} 分钟，中途不会关窗）。", flush=True)

        deadline = time.time() + WAIT_S
        token, tick = "", 0
        while time.time() < deadline:
            if page.is_closed():
                raise SystemExit("浏览器被关闭，已取消")
            # 未登录时页面也会发一个短 serviceToken，必须配合 ssecurity 才算真登录
            token = next((c["value"] for c in ctx.cookies()
                          if c["name"] == "serviceToken" and len(c["value"]) > 60), "")
            if token and auth.get("ssecurity"):
                break
            tick += 1
            if tick % 20 == 0:
                print(f"  …等待登录（{tick * 1.5:.0f}s，当前页 {page.url[:70]}）", flush=True)
            time.sleep(1.5)
        cookies = {c["name"]: c["value"] for c in ctx.cookies()}
        cur = page.url
        ctx.close()

    if not token:
        raise SystemExit("等待超时：没有拿到 serviceToken，登录没完成？")
    if not auth.get("ssecurity") or not auth.get("userId"):
        raise SystemExit(f"没抓到登录响应（ssecurity/userId）。最后停在：{cur[:120]}\n"
                         f"抓到 token={bool(token)}；如果已经登录成功但这里报错，说明走了别的登录接口，请把上面这行发我")

    from micloud import MiCloud
    mc = MiCloud("", "")
    mc.user_id = auth["userId"]
    mc.ssecurity = auth["ssecurity"]
    mc.cuser_id = auth.get("cUserId")
    mc.pass_token = auth.get("passToken")
    mc.service_token = token
    mc.locale = cookies.get("locale") or "zh_CN"
    devs_raw = mc.get_devices(country="cn") or []

    out = []
    for d in devs_raw:
        ip, tok = (d.get("localip") or "").strip(), (d.get("token") or "").strip()
        if not ip or len(tok) != 32:
            continue
        out.append({"name": d.get("name") or d.get("model") or "设备", "ip": ip, "token": tok,
                    "kind": kind_of(d.get("model", "")), "model": d.get("model", "")})
    if not out:
        raise SystemExit(f"账号下 {len(devs_raw)} 台设备里没有可直连的（都需要独立 IP 的 WiFi 设备）")

    print(f"账号下共 {len(devs_raw)} 台，其中 {len(out)} 台可本地直连：")
    for d in out:
        print(f"  {d['name']:<16} {d['ip']:<16} {d['kind']:<7} {d['model']}")
    merge_devices(out, replace)


if __name__ == "__main__":
    main()
