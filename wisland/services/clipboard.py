# -*- coding: utf-8 -*-
"""剪贴板历史。

条目 item: {id, kind:'text'|'image', text, image_path, thumb(QImage|None，仅内存), time, pinned}
持久化：DATA_DIR/clipboard.json（全部条目，图片只存路径）。
图片：普通条目存在 DATA_DIR/clips/<hash>.png；置顶的移到软件根目录 pinned_clips/，取消置顶后移回。
保留策略：非置顶条目 72 小时后连同图片一起删除（取消置顶的从取消那一刻起算）。
跳过密码管理器等标记了 ExcludeClipboardContentFromMonitorProcessing / CanIncludeInClipboardHistory=0 的内容。
"""
from __future__ import annotations

import ctypes
import hashlib
import json
import os
import time
from ctypes import wintypes

from PySide6 import QtCore, QtGui

from wisland.core.bg import run_bg, ui
from wisland.core.config import DATA_DIR, cfg

ROOT_DIR = DATA_DIR.parent
CLIPS_DIR = DATA_DIR / "clips"
PINNED_DIR = ROOT_DIR / "pinned_clips"          # 置顶的图片单独存放，删缓存时不会被清掉
RETENTION_S = 72 * 3600                          # 非置顶条目保留 72 小时
PURGE_MS = 10 * 60 * 1000                        # 每 10 分钟清一次过期条目
STORE_PATH = DATA_DIR / "clipboard.json"
TEXT_MAX = 20_000
THUMB_W, THUMB_H = 560, 460      # 卡片接近正方形，2 倍屏下也清晰
DEBOUNCE_MS = 120
IGNORE_WINDOW_S = 0.8

# ---------------- SendInput Ctrl+V ----------------
_user32 = ctypes.WinDLL("user32", use_last_error=True)
INPUT_KEYBOARD = 1
KEYEVENTF_KEYUP = 0x0002
VK_CONTROL, VK_V, VK_SHIFT, VK_MENU, VK_LWIN, VK_RWIN = 0x11, 0x56, 0x10, 0x12, 0x5B, 0x5C
ULONG_PTR = ctypes.c_size_t


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD), ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ULONG_PTR)]


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG), ("mouseData", wintypes.DWORD),
                ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD), ("dwExtraInfo", ULONG_PTR)]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("ki", _KEYBDINPUT), ("mi", _MOUSEINPUT)]


class _INPUT(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("u", _INPUTUNION)]


_user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(_INPUT), ctypes.c_int]
_user32.SendInput.restype = wintypes.UINT
_user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
_user32.GetAsyncKeyState.restype = ctypes.c_short


def _key(vk: int, up: bool) -> _INPUT:
    i = _INPUT()
    i.type = INPUT_KEYBOARD
    i.u.ki = _KEYBDINPUT(vk, 0, KEYEVENTF_KEYUP if up else 0, 0, 0)
    return i


def send_ctrl_v():
    seq = []
    # 先松开用户可能还按着的修饰键（如热键 Ctrl+Alt+V 触发时），避免变成 Ctrl+Alt+V / Shift+Ctrl+V
    for vk in (VK_SHIFT, VK_MENU, VK_LWIN, VK_RWIN):
        if _user32.GetAsyncKeyState(vk) & 0x8000:
            seq.append(_key(vk, True))
    seq += [_key(VK_CONTROL, False), _key(VK_V, False), _key(VK_V, True), _key(VK_CONTROL, True)]
    arr = (_INPUT * len(seq))(*seq)
    _user32.SendInput(len(seq), arr, ctypes.sizeof(_INPUT))


# ---------------- helpers ----------------

IMG_EXT = {".png", ".jpg", ".jpeg", ".bmp", ".gif", ".webp", ".tif", ".tiff"}


def _image_path_from_text(text: str) -> str:
    """从 file:// URL 或 Windows 绝对路径里认出图片文件；认不出返回空串。
    截图工具（PixPin 等）会同时塞图片和 file:// 文本，之前文本优先，结果记成了路径。"""
    t = (text or "").strip()
    if not t or len(t) > 512 or "\n" in t:
        return ""
    if t.lower().startswith("file://"):
        p = QtCore.QUrl(t).toLocalFile()
    elif len(t) > 3 and t[1] == ":" and t[2] in ("\\", "/"):
        p = t
    else:
        return ""
    if os.path.splitext(p)[1].lower() not in IMG_EXT:
        return ""
    return p if os.path.exists(p) else ""



def _excluded(mime: QtCore.QMimeData) -> bool:
    try:
        for f in mime.formats():
            fl = f.lower()
            if "excludeclipboardcontentfrommonitorprocessing" in fl or "clipboard viewer ignore" in fl:
                return True
            if "canincludeinclipboardhistory" in fl:
                data = bytes(mime.data(f))
                if data[:4] == b"\x00\x00\x00\x00":
                    return True
    except Exception:  # noqa: BLE001
        pass
    return False


def _make_thumb(img: QtGui.QImage) -> QtGui.QImage:
    if img.isNull():
        return img
    if img.width() <= THUMB_W and img.height() <= THUMB_H:
        return img.copy()
    return img.scaled(THUMB_W, THUMB_H, QtCore.Qt.AspectRatioMode.KeepAspectRatio,
                      QtCore.Qt.TransformationMode.SmoothTransformation)


def _save_image(img: QtGui.QImage) -> tuple[str, QtGui.QImage]:
    """后台线程：按像素内容求哈希，保存 PNG，返回 (路径, 缩略图)。"""
    img = img.convertToFormat(QtGui.QImage.Format.Format_ARGB32)
    h = hashlib.sha1()
    h.update(f"{img.width()}x{img.height()}".encode())
    h.update(bytes(img.constBits())[: img.sizeInBytes()])
    path = CLIPS_DIR / f"{h.hexdigest()[:20]}.png"
    if not path.exists():
        CLIPS_DIR.mkdir(parents=True, exist_ok=True)
        tmp = str(path) + ".tmp.png"
        if not img.save(tmp, "PNG"):
            raise OSError("保存图片失败")
        os.replace(tmp, path)
    return str(path), _make_thumb(img)


def _move_file(path: str, dst_dir) -> str:
    """把图片搬到 dst_dir（同名内容哈希已存在就直接复用），返回新路径。"""
    if not path or not os.path.exists(path):
        return path
    dst_dir.mkdir(parents=True, exist_ok=True)
    dst = os.path.join(str(dst_dir), os.path.basename(path))
    if os.path.normcase(os.path.abspath(path)) == os.path.normcase(os.path.abspath(dst)):
        return dst
    try:
        if os.path.exists(dst):
            os.remove(path)                  # 目标已存在（同内容），删掉源文件即可
        else:
            os.replace(path, dst)
    except OSError:
        import shutil
        try:
            shutil.move(path, dst)
        except OSError:
            return path
    return dst


def _archive(img: QtGui.QImage) -> tuple[str, QtGui.QImage]:
    """把图片收进 data/clips（按内容去重），返回 (路径, 缩略图)。"""
    try:
        return _save_image(img)
    except Exception:  # noqa: BLE001
        return "", _make_thumb(img)


class ClipboardService(QtCore.QObject):
    changed = QtCore.Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        ui(lambda: None)  # 确保 bg 回调 invoker 在主线程创建
        self._items: list[dict] = []
        self._next_id = 1
        self._ignore_until = 0.0
        self._running = False
        self._cb = QtGui.QGuiApplication.clipboard()
        self._debounce = QtCore.QTimer(self)
        self._debounce.setSingleShot(True)
        self._debounce.setInterval(DEBOUNCE_MS)
        self._debounce.timeout.connect(self._capture)
        self._purge_timer = QtCore.QTimer(self, interval=PURGE_MS)
        self._purge_timer.timeout.connect(self.purge)
        self._purge_timer.start()
        self._save_timer = QtCore.QTimer(self)
        self._save_timer.setSingleShot(True)
        self._save_timer.setInterval(500)
        self._save_timer.timeout.connect(self._save)
        self._load()
        self._normalize_paths()
        self.purge()                      # 启动先清一次，关机能撑过 72 小时的条目也别留着
        if cfg.get("clipboard.restore_on_start", True):
            self._restore_clipboard()

    def _restore_clipboard(self):
        """开机 / 重启后把最近一条内容放回系统剪贴板，直接 Ctrl+V 就能用。"""
        if not self._items:
            return
        it = self._items[0]
        self._ignore_until = time.monotonic() + IGNORE_WINDOW_S
        try:
            if it["kind"] == "image" and it.get("image_path"):
                img = QtGui.QImage(it["image_path"])
                if not img.isNull():
                    self._cb.setImage(img)
            elif it.get("text"):
                self._cb.setText(it["text"])
        except Exception:  # noqa: BLE001
            pass

    def _normalize_paths(self):
        """置顶的图片归到 pinned_clips/，其余归到 clips/（兼容旧数据与手工改动）。"""
        moved = False
        for it in self._items:
            if it["kind"] != "image" or not it.get("image_path"):
                continue
            p = it["image_path"]
            want = PINNED_DIR if it.get("pinned") else CLIPS_DIR
            cur = os.path.dirname(os.path.abspath(p))
            if os.path.normcase(cur) != os.path.normcase(str(want.resolve())):
                new = _move_file(p, want)
                if new != p:
                    it["image_path"] = new
                    moved = True
        if moved:
            self._save()

    # ---------- lifecycle ----------
    def start(self):
        if self._running:
            return
        self._running = True
        self._cb.dataChanged.connect(self._on_changed)
        n = len(self._items)
        self._trim()                     # 启动时按当前上限裁剪（例如从 60 改成 10）
        if len(self._items) != n:
            self._changed()

    def stop(self):
        if not self._running:
            return
        self._running = False
        try:
            self._cb.dataChanged.disconnect(self._on_changed)
        except (RuntimeError, TypeError):
            pass
        self._debounce.stop()
        if self._save_timer.isActive():
            self._save_timer.stop()
        self._save()

    # ---------- public ----------
    def items(self) -> list[dict]:
        """置顶在前，其余按时间倒序。返回列表副本（条目为同一 dict，勿修改）。"""
        return [i for i in self._items if i["pinned"]] + [i for i in self._items if not i["pinned"]]

    def get(self, item_id: int) -> dict | None:
        return next((i for i in self._items if i["id"] == item_id), None)

    def pin(self, item_id: int, pinned: bool = True):
        it = self.get(item_id)
        if not it or it["pinned"] == bool(pinned):
            return
        it["pinned"] = bool(pinned)
        if it["kind"] == "image" and it.get("image_path"):
            # 置顶的挪到根目录 pinned_clips/，取消置顶的挪回缓存目录
            it["image_path"] = _move_file(it["image_path"], PINNED_DIR if pinned else CLIPS_DIR)
            if os.path.exists(it["image_path"]):
                img = QtGui.QImage(it["image_path"])
                if not img.isNull():
                    it["thumb"] = _make_thumb(img)
        it["unpinned_at"] = None if pinned else time.time()
        self._trim()
        self._changed()

    def remove(self, item_id: int):
        it = self.get(item_id)
        if it:
            self._items.remove(it)
            self._delete_file_if_unused(it)
            self._changed()

    def clear(self):
        """清除未置顶条目。"""
        drop = [i for i in self._items if not i["pinned"]]
        self._items = [i for i in self._items if i["pinned"]]
        for it in drop:
            self._delete_file_if_unused(it)
        self._changed()

    def copy(self, item_id: int) -> bool:
        it = self.get(item_id)
        if not it:
            return False
        self._ignore_until = time.monotonic() + IGNORE_WINDOW_S
        if it["kind"] == "text":
            self._cb.setText(it["text"])
        else:
            img = QtGui.QImage(it["image_path"])
            if img.isNull():
                return False
            self._cb.setImage(img)
        # 用过的条目移到最前
        self._items.remove(it)
        self._items.insert(0, it)
        it["time"] = time.time()
        self._changed()
        return True

    def paste(self, item_id: int):
        if self.copy(item_id):
            QtCore.QTimer.singleShot(60, send_ctrl_v)

    # ---------- capture ----------
    def _on_changed(self):
        if time.monotonic() < self._ignore_until:
            return
        self._debounce.start()

    def _capture(self):
        if time.monotonic() < self._ignore_until:
            return
        try:
            mime = self._cb.mimeData()
            if mime is None or _excluded(mime):
                return
            text = (mime.text() if mime.hasText() else "") or ""
            text = text.strip()
            img = None
            if mime.hasImage():
                got = self._cb.image()
                img = got if (got is not None and not got.isNull()) else None
            # 图片优先：截图工具会把图片和 file:// 路径一起放进剪贴板，
            # 只有「很长的一段文字」（真的是文本内容）才让文本胜出。
            if img is not None and len(text) < 200:
                run_bg(_save_image, img, on_done=self._add_image)
            elif text:
                path = _image_path_from_text(text)      # 纯路径文本 -> 当图片收
                file_img = QtGui.QImage(path) if path else None
                if file_img is not None and not file_img.isNull():
                    run_bg(_save_image, file_img, on_done=self._add_image)
                else:
                    self._add_text(text)
            elif img is not None:
                run_bg(_save_image, img, on_done=self._add_image)
            elif mime.hasUrls():
                # 资源管理器里复制的单个图片文件：直接当图片收
                urls = [u for u in mime.urls() if u.isLocalFile()]
                path = urls[0].toLocalFile() if len(urls) == 1 else ""
                if path and os.path.splitext(path)[1].lower() in IMG_EXT and os.path.exists(path):
                    fimg = QtGui.QImage(path)
                    if not fimg.isNull():
                        run_bg(_save_image, fimg, on_done=self._add_image)
        except Exception:  # noqa: BLE001
            import traceback
            traceback.print_exc()

    def _add_text(self, text: str):
        text = text[:TEXT_MAX]
        old = next((i for i in self._items if i["kind"] == "text" and i["text"] == text), None)
        if old:
            self._items.remove(old)
            old["time"] = time.time()
            self._items.insert(0, old)
        else:
            self._items.insert(0, self._new("text", text=text))
        self._trim()
        self._changed()

    def _add_image(self, res):
        path, thumb = res
        old = next((i for i in self._items if i["kind"] == "image" and i["image_path"] == path), None)
        if old:
            self._items.remove(old)
            old["time"] = time.time()
            old["thumb"] = old.get("thumb") or thumb
            self._items.insert(0, old)
        else:
            self._items.insert(0, self._new("image", image_path=path, thumb=thumb))
        self._trim()
        self._changed()

    def _new(self, kind, text="", image_path="", thumb=None) -> dict:
        it = {"id": self._next_id, "kind": kind, "text": text, "image_path": image_path,
              "thumb": thumb, "time": time.time(), "pinned": False, "unpinned_at": None}
        self._next_id += 1
        return it

    def _trim(self):
        try:
            mx = max(1, int(cfg.get("clipboard.max") or 10))
        except (TypeError, ValueError):
            mx = 10
        unpinned = [i for i in self._items if not i["pinned"]]
        for it in unpinned[mx:]:
            self._items.remove(it)
            self._delete_file_if_unused(it)

    def _delete_file_if_unused(self, it: dict):
        p = it.get("image_path")
        if it.get("kind") != "image" or not p:
            return
        if any(i.get("image_path") == p for i in self._items):
            return
        try:
            os.remove(p)
        except OSError:
            pass

    def purge(self):
        """删掉超过 72 小时的非置顶条目（连图片），置顶的永远保留；顺带回收孤立图片。"""
        now = time.time()
        drop = []
        for it in self._items:
            if it.get("pinned"):
                continue
            born = float(it.get("unpinned_at") or it.get("time") or now)
            if now - born > RETENTION_S:
                drop.append(it)
        for it in drop:
            self._items.remove(it)
            self._delete_file_if_unused(it)
        self._clean_orphans()
        if drop:
            self._changed()
        return len(drop)

    def _clean_orphans(self):
        """两个图片目录里没被任何条目引用的文件一律删掉（崩溃 / 手动改文件留下的垃圾）。"""
        used = {os.path.normcase(os.path.abspath(i["image_path"]))
                for i in self._items if i.get("image_path")}
        for d in (CLIPS_DIR, PINNED_DIR):
            try:
                if not d.is_dir():
                    continue
                for f in d.iterdir():
                    if f.suffix.lower() not in (".png", ".jpg", ".jpeg", ".webp", ".bmp"):
                        continue
                    if os.path.normcase(str(f.resolve())) not in used:
                        f.unlink(missing_ok=True)
            except OSError:
                pass

    def _changed(self):
        self._save_timer.start()
        self.changed.emit()

    # ---------- persistence ----------
    def _load(self):
        try:
            data = json.loads(STORE_PATH.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            return
        items = []
        migrated = False
        for d in data.get("items", []):
            kind = d.get("kind")
            if kind == "text" and d.get("text"):
                p = _image_path_from_text(str(d["text"]))       # 旧数据里被记成路径的图片，迁移回来
                if p:
                    img = QtGui.QImage(p)
                    if not img.isNull():
                        path, thumb = _archive(img)             # 复制进 data/clips，别依赖外部临时文件
                        migrated = True
                        items.append({"id": 0, "kind": "image", "text": "", "image_path": path,
                                      "thumb": thumb, "time": float(d.get("time") or 0),
                                      "pinned": bool(d.get("pinned")), "unpinned_at": d.get("unpinned_at")})
                        continue
                items.append({"id": 0, "kind": "text", "text": str(d["text"])[:TEXT_MAX], "image_path": "",
                              "thumb": None, "time": float(d.get("time") or 0), "pinned": bool(d.get("pinned")),
                              "unpinned_at": d.get("unpinned_at")})
            elif kind == "image" and d.get("image_path") and os.path.exists(d["image_path"]):
                p = str(d["image_path"])
                img = QtGui.QImage(p)
                if img.isNull():
                    continue
                if os.path.normcase(os.path.dirname(os.path.abspath(p))) != os.path.normcase(str(CLIPS_DIR.resolve())):
                    p, thumb = _archive(img)        # 早先引用外部临时文件的条目，收拢到 data/clips
                    migrated = True
                else:
                    thumb = _make_thumb(img)
                items.append({"id": 0, "kind": "image", "text": "", "image_path": p,
                              "thumb": thumb, "time": float(d.get("time") or 0),
                              "pinned": bool(d.get("pinned")), "unpinned_at": d.get("unpinned_at")})
        for it in items:
            it["id"] = self._next_id
            self._next_id += 1
        self._items = items
        if migrated:
            self._save()            # 迁移结果立刻落盘，否则外部临时文件被删就丢了
        # 清理不再引用的孤立图片
        try:
            used = {os.path.normcase(os.path.abspath(i["image_path"])) for i in items if i["image_path"]}
            if CLIPS_DIR.is_dir():
                for f in CLIPS_DIR.iterdir():
                    if f.suffix.lower() == ".png" and os.path.normcase(str(f.resolve())) not in used:
                        f.unlink(missing_ok=True)
        except Exception:  # noqa: BLE001
            pass

    def _save(self):
        data = {"items": [{"kind": i["kind"], "text": i["text"], "image_path": i["image_path"],
                           "time": i["time"], "pinned": i["pinned"],
                           "unpinned_at": i.get("unpinned_at")} for i in self._items]}
        try:
            tmp = STORE_PATH.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, STORE_PATH)
        except Exception:  # noqa: BLE001
            pass
