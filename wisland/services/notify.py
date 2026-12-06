# -*- coding: utf-8 -*-
"""消息提醒：QQ / Discord / 邮件。

三个来源（另有手机镜像，见下）：
  A. 轮询 Windows 通知数据库 wpndatabase.db（只读），新出现的 toast 按 PrimaryId 前缀映射。
  B. UI 收到 HSHELL_FLASH 时调用 on_flash(hwnd)，按进程名映射（8 秒内同类去重）。
  C. 邮件兜底：每 20 秒检查 Thunderbird 各账户 INBOX mbox 文件是否变大。

手机镜像：OPPO 互联等"手机投屏到 PC"的工具会把手机通知转成 Windows toast，
标题形如「手机微信 | 张三」，正文是通知内容。映射表里把它的 AUMID 配上即可读取。

QQ / Discord：toast 第一段 <text> 是发送者 / 群名，后续段是消息正文。AUMID 形态不固定的客户端
（微信 4.0 等）用 notify.toast_fuzzy 关键字兜底，探针抓到真实 AUMID 后建议补进 toast_apps。
正文由 notify.chat_preview 控制（默认开）；手机通知由 notify.phone_preview 控制；邮件不带正文。
"""
from __future__ import annotations

import configparser
import ctypes
import os
import re
import sqlite3
import threading
import time
from ctypes import wintypes
from pathlib import Path

from PySide6 import QtCore

from wisland.core.bg import launch, run_bg, ui
from wisland.core.config import cfg, expand

WPN_DB = os.path.expandvars(r"%LOCALAPPDATA%\Microsoft\Windows\Notifications\wpndatabase.db")
POLL_MS = 1500
MAIL_FILE_MS = 20_000
FLASH_DEDUPE_S = 8.0
MAIL_TOAST_GRACE_S = 60.0
HISTORY_MAX = 50

_FILETIME_EPOCH_DIFF = 116444736000000000  # 1601 -> 1970，单位 100ns


def filetime_to_epoch(ft) -> float:
    try:
        ft = int(ft)
    except (TypeError, ValueError):
        return time.time()
    if ft <= 0:
        return time.time()
    return (ft - _FILETIME_EPOCH_DIFF) / 1e7


_TEXT_RE = re.compile(r"<text\b[^>]*>(.*?)</text>", re.S | re.I)
_LOGO_RE = re.compile(r"<image\b[^>]*src=\"([^\"]+)\"[^>]*placement=\"appLogoOverride\"", re.S | re.I)


def _plain(t: str) -> str:
    return _BIDI.sub("", t or "").strip() if t else t


def toast_texts(payload) -> list[str]:
    """toast XML 里所有 <text>，按出现顺序。"""
    out = []
    try:
        s = payload.decode("utf-8", "replace") if isinstance(payload, (bytes, bytearray)) else str(payload or "")
        for m in _TEXT_RE.finditer(s):
            t = re.sub(r"<[^>]+>", "", m.group(1))
            t = (t.replace("&lt;", "<").replace("&gt;", ">").replace("&quot;", '"')
                 .replace("&apos;", "'").replace("&amp;", "&"))
            t = _plain(t)
            if t:
                out.append(t)
    except Exception:  # noqa: BLE001
        pass
    return out


def toast_logo(payload) -> str:
    """toast 里 placement=appLogoOverride 的图标路径（本地文件），没有返回空串。"""
    try:
        s = payload.decode("utf-8", "replace") if isinstance(payload, (bytes, bytearray)) else str(payload or "")
        m = _LOGO_RE.search(s)
        if not m:
            return ""
        p = m.group(1).replace("&amp;", "&").strip()
        return p if os.path.exists(p) else ""
    except Exception:  # noqa: BLE001
        return ""


_DISCORD_CHANNEL = re.compile(r"\s*[\(（]\s*#[^)）]*[\)）]\s*$")
# Discord 会给名字/频道套方向隔离符（U+2068/2069 等），肉眼不可见但会占宽度、影响排版
_BIDI = re.compile("[\u2066-\u2069\u202a-\u202e\u200e\u200f\ufeff]")


def clean_discord_sender(name: str) -> str:
    """Discord 的 toast 第一段常是「人名 (#频道, 文字頻道)」，只留人名。

    原串里还夹着方向隔离符（U+2068/U+2069），一并去掉，否则名字两侧会多出不可见宽度。
    """
    txt = _BIDI.sub("", name or "")
    return _DISCORD_CHANNEL.sub("", txt.strip()).strip()


def split_phone_title(title: str) -> tuple[str, str]:
    """「手机移动爱家 | 健康小问题…」 -> ("移动爱家", "健康小问题…")。"""
    t = (title or "").strip()
    if t.startswith("手机") and "|" in t:
        left, _, right = t.partition("|")
        return left[2:].strip(), right.strip()
    return "", t


def send_win_n():
    """Win+N：打开 Windows 通知中心（看手机通知的完整列表）。"""
    try:
        u = ctypes.WinDLL("user32", use_last_error=True)
        KEYUP = 0x0002

        class KEYBDINPUT(ctypes.Structure):
            _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD), ("dwFlags", wintypes.DWORD),
                        ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]

        class INPUT(ctypes.Structure):
            class _U(ctypes.Union):
                _fields_ = [("ki", KEYBDINPUT)]
            _anonymous_ = ("u",)
            _fields_ = [("type", wintypes.DWORD), ("u", _U)]

        def key(vk, up=False):
            i = INPUT()
            i.type = 1
            i.ki = KEYBDINPUT(vk, 0, KEYUP if up else 0, 0, 0)
            u.SendInput(1, ctypes.byref(i), ctypes.sizeof(INPUT))

        key(0x5B)          # LWIN down
        key(0x4E)          # N down
        key(0x4E, True)
        key(0x5B, True)
    except Exception:  # noqa: BLE001
        pass


def toast_first_text(payload) -> str:
    """toast XML 的第一个 <text>（通常是发送者 / 群名）。解析失败返回空串。"""
    try:
        s = payload.decode("utf-8", "replace") if isinstance(payload, (bytes, bytearray)) else str(payload or "")
        m = _TEXT_RE.search(s)
        if not m:
            return ""
        t = re.sub(r"<[^>]+>", "", m.group(1))
        t = (t.replace("&lt;", "<").replace("&gt;", ">").replace("&quot;", '"')
             .replace("&apos;", "'").replace("&amp;", "&")).strip()
        return t[:40]
    except Exception:  # noqa: BLE001
        return ""


# ---------------- hwnd -> exe ----------------

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
_user32.GetWindowThreadProcessId.restype = wintypes.DWORD
_kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
_kernel32.OpenProcess.restype = wintypes.HANDLE
_kernel32.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
                                                  ctypes.POINTER(wintypes.DWORD)]
_kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
_kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000


def exe_of_hwnd(hwnd: int) -> str:
    """窗口句柄 -> 小写 exe 文件名（失败返回空串）。"""
    try:
        pid = wintypes.DWORD(0)
        _user32.GetWindowThreadProcessId(wintypes.HWND(int(hwnd)), ctypes.byref(pid))
        if not pid.value:
            return ""
        h = _kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
        if h:
            try:
                buf = ctypes.create_unicode_buffer(1024)
                size = wintypes.DWORD(1024)
                if _kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
                    return os.path.basename(buf.value).lower()
            finally:
                _kernel32.CloseHandle(h)
        try:
            import psutil
            return psutil.Process(pid.value).name().lower()
        except Exception:  # noqa: BLE001
            return ""
    except Exception:  # noqa: BLE001
        return ""


# ---------------- Thunderbird ----------------

def thunderbird_profile() -> Path | None:
    root = Path(os.path.expandvars(r"%APPDATA%\Thunderbird"))
    ini = root / "profiles.ini"
    if not ini.exists():
        return None
    cp = configparser.ConfigParser(interpolation=None)
    try:
        cp.read(ini, encoding="utf-8")
    except Exception:  # noqa: BLE001
        return None
    cand: list[tuple[str, bool]] = []
    for sec in cp.sections():
        if sec.lower().startswith("install") and cp[sec].get("default"):
            cand.append((cp[sec]["default"], True))
    for sec in cp.sections():
        s = cp[sec]
        if sec.lower().startswith("profile") and s.get("path") and s.get("default") == "1":
            cand.append((s["path"], s.get("isrelative", "1") == "1"))
    for sec in cp.sections():
        s = cp[sec]
        if sec.lower().startswith("profile") and s.get("path"):
            cand.append((s["path"], s.get("isrelative", "1") == "1"))
    for path, rel in cand:
        p = (root / path) if rel else Path(path)
        if (p / "ImapMail").is_dir() or (p / "Mail").is_dir():
            return p
    return None


def inbox_files(profile: Path) -> list[Path]:
    out = []
    for sub in ("ImapMail", "Mail"):
        base = profile / sub
        if not base.is_dir():
            continue
        for dirpath, _dirs, files in os.walk(base):
            for f in files:
                if f in ("INBOX", "Inbox"):
                    out.append(Path(dirpath) / f)
    return out


# ---------------- service ----------------

class NotifyService(QtCore.QObject):
    notified = QtCore.Signal(dict)        # {kind, name, source:'toast'|'flash'|'file', time, [sender]}
    counts_changed = QtCore.Signal(dict)  # {kind: n}

    def __init__(self, parent=None):
        super().__init__(parent)
        ui(lambda: None)  # 让 bg 的 invoker 在主线程创建（否则 on_done 回调发不回来）
        self.counts: dict[str, int] = {}
        self.history: list[dict] = []
        self._last_by_kind: dict[str, float] = {}
        self._last_mail_toast = 0.0
        self._max_id: int | None = None
        self._busy = False
        self._mail_busy = False
        self._lock = threading.Lock()
        self._inbox_state: dict[str, tuple[int, float]] | None = None
        self._profile: Path | None = None
        self._running = False

        self._timer = QtCore.QTimer(self)
        self._timer.setInterval(POLL_MS)
        self._timer.timeout.connect(self._tick)
        self._mail_timer = QtCore.QTimer(self)
        self._mail_timer.setInterval(MAIL_FILE_MS)
        self._mail_timer.timeout.connect(self._mail_tick)

    # ---------- lifecycle ----------
    def start(self):
        self._running = True
        self._timer.start()
        self._mail_timer.start()
        self._tick()
        self._mail_tick()

    def stop(self):
        self._running = False
        self._timer.stop()
        self._mail_timer.stop()

    # ---------- public ----------
    def clear(self, kind: str):
        if self.counts.get(kind):
            self.counts[kind] = 0
            self.counts_changed.emit(dict(self.counts))

    def clear_history(self):
        """清空消息列表（配合"全部已读"用）。"""
        if self.history:
            self.history.clear()

    def open(self, kind: str):
        if kind == "phone":
            send_win_n()          # 手机通知没有本机窗口，直接开系统通知中心
            self.clear(kind)
            return
        path = cfg.get(f"notify.open.{kind}") or next(
            (exe for exe, m in (cfg.get("notify.flash_processes") or {}).items() if m.get("kind") == kind), "")
        if path:
            opener = getattr(self, "opener", None)     # app.py 注入：已打开则切换窗口
            if opener is not None:
                opener(expand(path))
            else:
                launch(expand(path))
        self.clear(kind)

    def on_flash(self, hwnd: int):
        try:
            exe = exe_of_hwnd(int(hwnd))
            if not exe:
                return
            m = (cfg.get("notify.flash_processes") or {}).get(exe)
            if not m:
                return
            kind = m.get("kind", exe)
            now = time.time()
            if now - self._last_by_kind.get(kind, 0) < FLASH_DEDUPE_S:
                return
            self._emit({"kind": kind, "name": m.get("name", kind), "source": "flash", "time": now})
        except Exception:  # noqa: BLE001
            pass

    # ---------- internal ----------
    def _emit(self, d: dict):
        kind = d["kind"]
        self._last_by_kind[kind] = time.time()
        if kind == "mail":
            d.pop("sender", None)
            if d.get("source") == "toast":
                self._last_mail_toast = time.time()
        self.history.insert(0, d)
        del self.history[HISTORY_MAX:]
        self.counts[kind] = self.counts.get(kind, 0) + 1
        self.notified.emit(d)
        self.counts_changed.emit(dict(self.counts))

    @staticmethod
    def _map_handler(primary: str, apps: dict, fuzzy: dict | None = None):
        # 前缀后必须是结尾或非字母数字（'ThunderbirdToast-990…' 命中，'QQExtension_…' 不命中）
        for prefix, m in (apps or {}).items():
            if primary and primary.startswith(prefix):
                rest = primary[len(prefix):]
                if not rest or not rest[0].isalnum():
                    return None if m.get("kind") == "wechat" else m   # 微信已由 Discord 取代
        # 微信 4.0 / QQNT 的 AUMID 形态不固定：关键字兜底，排除分享 / 扩展这类非消息 handler
        low = (primary or "").lower()
        if not any(x in low for x in ("share", "extension")):
            for kw, m in (fuzzy or {}).items():
                if kw in low:
                    return None if m.get("kind") == "wechat" else m   # 旧配置里残留的微信映射一律忽略
        return None

    _dc_samples = 0

    def _sample_discord(self, primary, texts, payload):
        """前几条 Discord 通知留个样本，方便核对正文/发送者到底是哪一段。"""
        if NotifyService._dc_samples >= 5:
            return
        NotifyService._dc_samples += 1
        try:
            from ..core.config import DATA_DIR
            path = os.path.join(DATA_DIR, "discord_toast_samples.log")
            raw = payload.decode("utf-8", "ignore") if isinstance(payload, bytes) else str(payload)
            with open(path, "a", encoding="utf-8") as f:
                f.write(f"\n===== {primary} =====\ntexts={texts!r}\n{raw[:1500]}\n")
        except Exception:                      # noqa: BLE001
            pass

    def _tick(self):
        if self._busy or not self._running:
            return
        self._busy = True
        run_bg(self._poll_db, on_done=self._on_rows, on_error=lambda e: setattr(self, "_busy", False))

    def _query(self, sql: str, args=()):
        uri = "file:" + WPN_DB.replace("\\", "/") + "?mode=ro"
        last = None
        for _ in range(4):
            try:
                con = sqlite3.connect(uri, uri=True, timeout=1.0)
                try:
                    return con.execute(sql, args).fetchall()
                finally:
                    con.close()
            except sqlite3.OperationalError as e:
                last = e
                if "locked" in str(e).lower() or "busy" in str(e).lower():
                    time.sleep(0.15)
                    continue
                raise
        raise last  # type: ignore[misc]

    def _poll_db(self):
        if not os.path.exists(WPN_DB):
            return []
        if self._max_id is None:
            r = self._query("SELECT MAX(Id) FROM Notification")
            self._max_id = int(r[0][0] or 0) if r else 0
            return []
        rows = self._query(
            "SELECT n.Id, h.PrimaryId, n.ArrivalTime, n.Type, n.Payload FROM Notification n "
            "JOIN NotificationHandler h ON h.RecordId = n.HandlerId WHERE n.Id > ? ORDER BY n.Id",
            (self._max_id,))
        if rows:
            self._max_id = max(int(r[0]) for r in rows)
        return rows

    def _on_rows(self, rows):
        self._busy = False
        if not rows:
            return
        apps = cfg.get("notify.toast_apps") or {}
        fuzzy = cfg.get("notify.toast_fuzzy") or {}
        for _id, primary, arrival, ntype, payload in rows:
            try:
                if str(ntype or "").lower() not in ("toast", ""):
                    continue
                m = self._map_handler(str(primary or ""), apps, fuzzy)
                if not m:
                    continue
                kind = m.get("kind", "other")
                d = {"kind": kind, "name": m.get("name", kind), "source": "toast",
                     "time": filetime_to_epoch(arrival)}
                if kind in ("qq", "discord"):
                    # 第一段 <text> 是发送者 / 群名，后面的是消息正文
                    texts = toast_texts(payload)
                    if kind == "discord":
                        self._sample_discord(primary, texts, payload)
                    if texts:
                        sender = texts[0]
                        if kind == "discord":
                            sender = clean_discord_sender(sender)
                        d["sender"] = sender[:40]
                    if cfg.get("notify.chat_preview", True) and len(texts) > 1:
                        d["text"] = " ".join(texts[1:])[:200]
                    if kind == "qq":              # Discord 统一用我们的 logo，不取 toast 头像
                        logo = toast_logo(payload)
                        if logo:
                            d["icon"] = logo
                elif kind == "phone":
                    texts = toast_texts(payload)
                    app, head = split_phone_title(texts[0] if texts else "")
                    body = texts[1] if len(texts) > 1 else ""
                    d["name"] = app or "手机"
                    d["sender"] = app
                    d["title"] = head[:80]
                    logo = toast_logo(payload)       # 手机 App 自己的图标，列表里直接显示
                    if logo:
                        d["icon"] = logo
                    if cfg.get("notify.phone_preview", True):
                        d["text"] = body[:200]
                self._emit(d)
            except Exception:  # noqa: BLE001
                continue

    # ---------- recent (debug / test) ----------
    def recent_mapped(self, n: int = 3) -> list[dict]:
        """数据库里最近 n 条已映射通知（阻塞，供测试；不含正文）。"""
        apps = cfg.get("notify.toast_apps") or {}
        fuzzy = cfg.get("notify.toast_fuzzy") or {}
        rows = self._query(
            "SELECT n.Id, h.PrimaryId, n.ArrivalTime, n.Type, n.Payload FROM Notification n "
            "JOIN NotificationHandler h ON h.RecordId = n.HandlerId ORDER BY n.Id DESC LIMIT 500")
        out = []
        for _id, primary, arrival, ntype, payload in rows:
            m = self._map_handler(str(primary or ""), apps, fuzzy)
            if m and str(ntype or "").lower() == "toast":
                d = {"id": _id, "kind": m.get("kind"), "time": filetime_to_epoch(arrival),
                     "sender_len": len(toast_first_text(payload))}
                out.append(d)
                if len(out) >= n:
                    break
        return out

    # ---------- mail file fallback ----------
    def _mail_tick(self):
        if self._mail_busy or not self._running:
            return
        self._mail_busy = True
        run_bg(self._scan_inbox, on_done=self._on_inbox, on_error=lambda e: setattr(self, "_mail_busy", False))

    def _scan_inbox(self):
        if self._profile is None:
            self._profile = thunderbird_profile()
        if self._profile is None:
            return None
        st = {}
        for p in inbox_files(self._profile):
            try:
                s = p.stat()
                st[str(p)] = (s.st_size, s.st_mtime)
            except OSError:
                continue
        return st

    def _on_inbox(self, st):
        self._mail_busy = False
        if st is None:
            return
        prev = self._inbox_state
        self._inbox_state = st
        if prev is None:
            return
        grew = any(path in prev and size > prev[path][0] for path, (size, _m) in st.items())
        if grew and time.time() - self._last_mail_toast > MAIL_TOAST_GRACE_S:
            m = (cfg.get("notify.toast_apps") or {}).get("ThunderbirdToast") or {}
            self._emit({"kind": "mail", "name": m.get("name", "邮件"), "source": "file", "time": time.time()})
