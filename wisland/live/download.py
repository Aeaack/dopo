# -*- coding: utf-8 -*-
"""在 wisland 里直接下载实时字幕模型（约 630MB），不用另开命令行。

- 依次尝试 HF_ENDPOINT、huggingface.co、hf-mirror.com（国内镜像），每个地址都试「代理 / 直连」
- 大文件走多连接分段下载（Range），断了只补没下完的那一段
- 断点续传：*.part / *.pN 留在磁盘上，重开一次接着下
- 下完校验大小，不够 98% 视为失败（避免把半截文件当模型用）
"""
from __future__ import annotations

import os
import threading
from pathlib import Path

import httpx
from PySide6 import QtCore

from .http_util import system_proxy
from .paths import MODELS

PARAKEET = "csukuangfj/sherpa-onnx-nemo-parakeet-tdt_ctc-0.6b-ja-35000-int8"
VAD_REPO = "R4kSo1997/sherpa-onnx-silero-vad-v5"
# 此版本的文件与下方 sherpa-onnx 官方发布逐字节相同，允许跨镜像续传。
VAD_REVISION = "4a6e5a75370a3ca741c950f8feda0dbed11c18ac"
VAD_GITHUB = "https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/silero_vad.onnx"

# (保存位置, 仓库, 仓库内文件名, 大概大小 字节 —— 拿不到 Content-Length 时用来估算进度)
FILES = [
    ("silero_vad.onnx", VAD_REPO, "silero_vad.onnx", 644_000),
    ("parakeet-ja-0.6b-int8/tokens.txt", PARAKEET, "tokens.txt", 29_000),
    ("parakeet-ja-0.6b-int8/model.int8.onnx", PARAKEET, "model.int8.onnx", 655_542_604),
]

THREADS = 4                      # 大文件分段下载的连接数
BIG = 40 << 20                   # 超过 40MB 才分段
MIN_RATIO = 0.98                 # 完成度低于 98% 当作没下完
ATTEMPTS = 4                     # 每个地址的重试次数（每次从断点继续）
READ_TIMEOUT = 90.0              # 单次读取超时：代理慢的时候 20s 容易误杀


def _complete(path: Path, size: int) -> bool:
    try:
        if not path.exists():
            return False
        if not size:
            return path.stat().st_size > 0
        return path.stat().st_size >= size * MIN_RATIO
    except OSError:
        return False


def missing() -> list[tuple[str, str, str, int]]:
    return [f for f in FILES if not _complete(MODELS / f[0], f[3])]


def _endpoints() -> list[str]:
    out = []
    for e in (os.environ.get("HF_ENDPOINT"), "https://huggingface.co", "https://hf-mirror.com"):
        e = (e or "").strip().rstrip("/")
        if e and e not in out:
            out.append(e)
    return out


def _urls(repo: str, name: str) -> list[str]:
    revision = VAD_REVISION if repo == VAD_REPO else "main"
    urls = [f"{e}/{repo}/resolve/{revision}/{name}" for e in _endpoints()]
    if name == "silero_vad.onnx":
        urls.insert(1, VAD_GITHUB)
    return urls


def _client(proxy: str | None) -> httpx.Client:
    t = httpx.Timeout(READ_TIMEOUT, connect=10.0)
    hdr = {"User-Agent": "wisland"}
    return httpx.Client(proxy=proxy, timeout=t, follow_redirects=True, headers=hdr, trust_env=False)


def _routes() -> list[str | None]:
    """代理优先（GitHub 直连常常不通），再试直连。"""
    px = system_proxy()
    return [px, None] if px else [None]


class ModelDownloader(QtCore.QObject):
    progress = QtCore.Signal(float, str)     # (0..1, 说明文字)
    finished = QtCore.Signal(bool, str)      # (成功, 失败原因)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._thread: threading.Thread | None = None
        self._cancel = threading.Event()
        self._lock = threading.Lock()
        self._done = 0                       # 全局已下字节（含之前文件）
        self._total = 1

    @property
    def running(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    def start(self):
        if self.running:
            return
        self._cancel.clear()
        self._thread = threading.Thread(target=self._run, name="wisland-models", daemon=True)
        self._thread.start()

    def cancel(self):
        self._cancel.set()

    # ---------------- 后台线程 ----------------
    def _run(self):
        todo = missing()
        self._total = sum(f[3] for f in todo) or 1
        self._done = 0
        try:
            for rel, repo, name, size in todo:
                dest = MODELS / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                if dest.exists() and not _complete(dest, size):
                    dest.unlink(missing_ok=True)     # 半截文件：丢掉重下（.part 仍可续）
                if not self._fetch(repo, name, dest, size):
                    if self._cancel.is_set():
                        self.finished.emit(False, "已取消")
                    else:
                        self.finished.emit(
                            False, "模型下载失败：网络不稳或被代理拦截。再点一次会从断点接着下")
                    return
                self._done += size
                self._report(0)
            self.finished.emit(True, "")
        finally:
            pass

    def _report(self, extra: int = 0):
        n = self._done + extra
        f = min(1.0, n / self._total)
        self.progress.emit(f, f"正在下载识别模型 {f * 100:.0f}%"
                              f"（{n / 1e6:.0f} / {self._total / 1e6:.0f} MB）")

    def _fetch(self, repo: str, name: str, dest: Path, size: int) -> bool:
        """依次换地址 / 换代理重试，每次失败都从断点继续。"""
        for attempt in range(ATTEMPTS):
            for url in _urls(repo, name):
                for proxy in _routes():
                    if self._cancel.is_set():
                        return False
                    c = _client(proxy)
                    try:
                        self._download(c, url, dest, size, proxy)
                    except _Cancelled:
                        return False
                    except Exception:            # noqa: BLE001
                        pass
                    finally:
                        c.close()
                    if _complete(dest, size):
                        return True
            if self._cancel.is_set():
                return False
            threading.Event().wait(1.5 * (attempt + 1))   # 退避，别把代理打爆
        return _complete(dest, size)

    # ---------------- 单个文件 ----------------
    def _download(self, c: httpx.Client, url: str, dest: Path, size: int, proxy: str | None):
        total, ranged = self._probe(c, url, size)
        if ranged and total > BIG:
            self._parallel(url, dest, total, proxy)
        else:
            self._single(c, url, dest)
        if not _complete(dest, size):
            raise IOError("下载不完整")

    def _probe(self, c: httpx.Client, url: str, fallback: int) -> tuple[int, bool]:
        try:
            with c.stream("GET", url, headers={"Range": "bytes=0-0"}) as r:
                if r.status_code == 206:
                    cr = r.headers.get("content-range") or ""
                    if "/" in cr:
                        return int(cr.rsplit("/", 1)[-1]), True
                if r.status_code == 200:
                    return int(r.headers.get("content-length") or fallback), False
        except Exception:                        # noqa: BLE001
            pass
        return fallback, False

    def _single(self, c: httpx.Client, url: str, dest: Path):
        part = dest.with_name(dest.name + ".part")
        have = part.stat().st_size if part.exists() else 0
        headers = {"Range": f"bytes={have}-"} if have else {}
        with c.stream("GET", url, headers=headers) as r:
            if r.status_code == 416:              # 已经下完
                part.replace(dest)
                return
            r.raise_for_status()
            if have and r.status_code != 206:      # 服务器不支持续传：从头下
                have = 0
            with open(part, "ab" if have else "wb") as f:
                n = 0
                for chunk in r.iter_bytes(1 << 20):
                    if self._cancel.is_set():
                        raise _Cancelled()
                    f.write(chunk)
                    n += len(chunk)
                    self._report(n)
        part.replace(dest)

    def _parallel(self, url: str, dest: Path, total: int, proxy: str | None):
        """分 N 段并发下载，每段独立续传，最后拼成一个文件。"""
        n = max(1, min(THREADS, total // (16 << 20)))
        step = total // n
        parts = [dest.with_name(dest.name + f".p{i}") for i in range(n)]
        bounds = [(i * step, (total - 1) if i == n - 1 else (i + 1) * step - 1) for i in range(n)]
        have = [p.stat().st_size if p.exists() else 0 for p in parts]
        base = [sum(have[i] for i in range(n))]

        def add(k: int):
            with self._lock:
                base[0] += k
                n_now = base[0]
            self._report(n_now)

        errs: list[Exception] = []

        def worker(i: int):
            a, b = bounds[i]
            p = parts[i]
            tries = 0
            while have[i] < (b - a + 1) and tries < 6:
                if self._cancel.is_set():
                    return
                tries += 1
                cc = _client(proxy)
                try:
                    start = a + have[i]
                    with cc.stream("GET", url, headers={"Range": f"bytes={start}-{b}"}) as r:
                        r.raise_for_status()
                        with open(p, "ab") as f:
                            for chunk in r.iter_bytes(1 << 20):
                                if self._cancel.is_set():
                                    return
                                f.write(chunk)
                                have[i] += len(chunk)
                                add(len(chunk))
                except Exception as e:           # noqa: BLE001
                    errs.append(e)
                    threading.Event().wait(0.8 * tries)
                finally:
                    cc.close()

        threads = [threading.Thread(target=worker, args=(i,), daemon=True) for i in range(n)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        if self._cancel.is_set():
            raise _Cancelled()
        if sum(p.stat().st_size if p.exists() else 0 for p in parts) < total * MIN_RATIO:
            raise IOError("分段没下完")

        # 拼接
        merged = dest.with_name(dest.name + ".part")
        with open(merged, "wb") as out:
            for p in parts:
                with open(p, "rb") as f:
                    while True:
                        buf = f.read(1 << 22)
                        if not buf:
                            break
                        out.write(buf)
        for p in parts:
            p.unlink(missing_ok=True)
        merged.replace(dest)


class _Cancelled(Exception):
    pass
