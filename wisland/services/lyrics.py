# -*- coding: utf-8 -*-
"""歌词：网易云 → QQ 音乐 → LRCLIB，取到第一条带时间轴的为止。

- 网易云：翻译覆盖率最好（tlyric），国内曲库全
- QQ 音乐：日文曲库比网易云全，部分歌也带翻译（trans 字段）
- LRCLIB：最后兜底，英文/罗马字曲目准，没有翻译

- 网易云（读本地日志得到歌曲 id）：直接按 id 取歌词
- 其它播放器（QQ 音乐、Spotify、浏览器等）：按「歌名 + 歌手」搜索，取时长最接近的一首

信号 ready(key)：某首歌的歌词取到了（或确认没有），界面收到后重新查询 line()。
"""
from __future__ import annotations

import bisect
import os
import json
import re
import time
import threading
import unicodedata

import httpx
from PySide6 import QtCore

from wisland.core.bg import run_bg, ui
from wisland.core.config import DATA_DIR, cfg

API = "https://music.163.com/api"
QQ_SEARCH = "https://c.y.qq.com/soso/fcgi-bin/client_search_cp"
QQ_LYRIC = "https://c.y.qq.com/lyric/fcgi-bin/fcg_query_lyric_new.fcg"
HEADERS = {"Referer": "https://music.163.com/", "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
_TS = re.compile(r"\[(\d{1,3}):(\d{1,2})(?:[.:](\d{1,3}))?\]")
# 开头的制作信息（作词 / 作曲 / 编曲 …）不当作歌词显示
_CREDIT = re.compile(r"^\s*[^\s:：]{1,12}\s*[:：]")


_DASH = re.compile(r"\s+[—–-]\s+")


def split_artist(text: str) -> tuple[str, str]:
    """Apple Music 会把「歌手 — 专辑」整串塞进 artist 字段，拆出真正的歌手（第二段当专辑）。"""
    parts = _DASH.split(text or "", 1)
    return parts[0].strip(), (parts[1].strip() if len(parts) > 1 else "")


def _tolerance(dur: float) -> float:
    """时长容差：短歌 8 秒，长歌按 12% 放宽（不同版本的时长常有十几二十秒差）。"""
    return max(8.0, min(dur * 0.12, 30.0))


def _name(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value or "").casefold().split())


def parse_lrc(text: str) -> list[tuple[float, str]]:
    out = []
    for raw in (text or "").splitlines():
        stamps = list(_TS.finditer(raw))
        if not stamps:
            continue
        body = raw[stamps[-1].end():].strip()
        for m in stamps:
            frac = m.group(3) or "0"
            t = int(m.group(1)) * 60 + int(m.group(2)) + int(frac) / (10 ** len(frac))
            out.append((t, body))
    out.sort(key=lambda x: x[0])
    # 去掉开头连续的制作信息行
    i = 0
    while i < len(out) and (not out[i][1] or (out[i][0] < 40 and _CREDIT.match(out[i][1]))):
        i += 1
    return out[i:]


class Lyrics:
    def __init__(self, lines: list[tuple[float, str]], trans: list[tuple[float, str]]):
        self.times = [t for t, _ in lines]
        self.lines = [s for _, s in lines]
        tmap = {round(t, 1): s for t, s in trans if s}
        self.trans = [tmap.get(round(t, 1), "") for t in self.times]

    def __bool__(self):
        return bool(self.lines)

    def at(self, pos: float) -> tuple[int, str, str]:
        """-> (行号, 歌词, 翻译)；还没到第一行时行号为 -1。"""
        i = bisect.bisect_right(self.times, pos + 0.15) - 1
        if i < 0:
            return -1, "", ""
        return i, self.lines[i], self.trans[i]


class LyricsService(QtCore.QObject):
    ready = QtCore.Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        ui(lambda: None)
        self._client = httpx.Client(timeout=httpx.Timeout(8.0, connect=4.0), headers=HEADERS)
        self._cache: dict[str, Lyrics | None] = {}
        self._pending: set[str] = set()
        self._netease_block = 0.0       # 网易云限流（code 405）后的冷却截止时刻
        self._lock = threading.Lock()

    @staticmethod
    def key(m: dict) -> str:
        if m.get("song_id"):
            return "id:" + str(m["song_id"])
        return "q:" + repr((m.get("title"), m.get("artist"), m.get("album"), round(m.get("duration") or 0)))

    def get(self, m: dict) -> Lyrics | None:
        """返回已缓存的歌词；没有时在后台获取，取到后发 ready(key)。"""
        if not cfg.get("media.lyrics", True) or not m.get("title"):
            return None
        k = self.key(m)
        with self._lock:
            if k in self._cache:
                return self._cache[k]
            if k in self._pending:
                return None
            self._pending.add(k)
        run_bg(self._fetch, dict(m), on_done=lambda res, k=k: self._done(k, res),
               on_error=lambda e, k=k: self._done(k, None))
        return None

    def _done(self, k: str, res):
        with self._lock:
            self._pending.discard(k)
            self._cache[k] = res
            if len(self._cache) > 200:
                self._cache.pop(next(iter(self._cache)))
        self.ready.emit(k)

    # ---------------- 网络 ----------------
    def _fetch(self, m: dict) -> Lyrics | None:
        # 手动绑定优先：罗马字歌名在中文库里搜不到时，给它指一个 id 就行
        bind = self.bindings()
        if bind:
            sid = bind.get(m.get("title") or "") or bind.get(f"{m.get('title')}|{m.get('artist')}")
            if sid:
                try:
                    mm = dict(m)
                    mm["song_id"] = str(sid)
                    lyr = self._netease(mm)
                    if lyr:
                        return self._shift(m, lyr)
                except (httpx.HTTPError, ValueError, KeyError):
                    pass
        artist, album = split_artist(m.get("artist") or "")
        if artist:
            m["artist"] = artist          # LRCLIB 要求歌手一致，带专辑就永远匹配不上
        if album and not m.get("album"):
            m["album"] = album
        for fetch in (self._netease, self._qqmusic):
            try:
                lyrics = fetch(m)
            except (httpx.HTTPError, ValueError, KeyError):
                lyrics = None
            if lyrics:
                return self._shift(m, lyrics)
        return self._shift(m, self._lrclib(m))

    @staticmethod
    def bindings() -> dict:
        """手动绑定的「歌名 → 网易云 id」。

        两处都读：config.json 的 media.lyrics_ids，以及 data/lyrics_ids.json（后者每次现读，
        不受主程序退出时回写 config 的影响，改完不用重启也行）。
        """
        out = {}
        try:
            path = os.path.join(str(DATA_DIR), "lyrics_ids.json")
            if os.path.exists(path):
                with open(path, encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    out.update({str(k): v for k, v in data.items()})
        except Exception:                     # noqa: BLE001
            pass
        out.update(cfg.get("media.lyrics_ids") or {})
        return out

    @staticmethod
    def offsets() -> dict:
        """按歌名设置的歌词时间偏移（秒）：正数=歌词往后推，负数=提前。

        同样两处都读：data/lyrics_offsets.json（现读，改完换歌即生效）和 config 的 media.lyrics_offsets。
        """
        out = {}
        try:
            path = os.path.join(str(DATA_DIR), "lyrics_offsets.json")
            if os.path.exists(path):
                with open(path, encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    out.update({str(k): float(v) for k, v in data.items() if v})
        except Exception:                     # noqa: BLE001
            pass
        try:
            for k, v in (cfg.get("media.lyrics_offsets") or {}).items():
                out[str(k)] = float(v)
        except Exception:                     # noqa: BLE001
            pass
        return out

    def _shift(self, m: dict, lyr: Lyrics | None) -> Lyrics | None:
        """按歌名整体平移时间轴（LRC 和播放器版本对不齐时用）。"""
        if not lyr:
            return lyr
        delta = self.offsets().get(m.get("title") or "")
        if not delta:
            return lyr
        lyr.times = [max(0.0, t + delta) for t in lyr.times]
        return lyr

    def _netease(self, m: dict) -> Lyrics | None:
        if time.time() < self._netease_block:
            return None                 # 刚被限流过，先用 QQ / LRCLIB
        sid = str(m.get("song_id") or "") or self._search(m)
        if not sid:
            return None
        r = self._client.get(API + "/song/lyric", params={"id": sid, "lv": 1, "tv": -1})
        r.raise_for_status()
        j = r.json()
        if j.get("nolyric") or j.get("uncollected"):
            return None
        lines = parse_lrc((j.get("lrc") or {}).get("lyric", ""))
        trans = parse_lrc((j.get("tlyric") or {}).get("lyric", ""))
        lyr = Lyrics(lines, trans)
        return lyr if lyr else None

    def _search(self, m: dict) -> str:
        dur = float(m.get("duration") or 0)
        if not (30 <= dur <= 60 * 60):
            return ""  # 避免把没有时间轴或很长的视频误配为歌曲
        title = re.sub(r"\s*[\(（\[【].*?[\)）\]】]\s*", " ", m.get("title") or "").strip() or m.get("title", "")
        q = f"{title} {m.get('artist') or ''}".strip()
        r = self._client.get(API + "/search/get/web", params={"s": q, "type": 1, "limit": 8})
        r.raise_for_status()
        data = r.json()
        code = data.get("code")
        if code and int(code) != 200:                 # 405 = 触发限流
            self._netease_block = time.time() + 300
            return ""
        songs = ((data.get("result") or {}).get("songs")) or []
        names = {_name(title), _name(m.get("title"))}
        tol = _tolerance(dur)
        matches = []
        for song in songs:
            delta = abs((song.get("duration") or 0) / 1000 - dur)
            sname = _name(song.get("name"))
            if not song.get("id") or delta > tol:
                continue
            # 完全同名，或者一方是另一方的前缀；太短的歌名不做包含匹配，免得"夜"匹配到"夜に駆ける"
            if sname in names or any(n and len(n) >= 4 and len(sname) >= 4
                                     and (sname.startswith(n) or n.startswith(sname)) for n in names):
                matches.append((delta, str(song["id"])))
        return min(matches)[1] if matches else ""

    def _qqmusic(self, m: dict) -> Lyrics | None:
        """QQ 音乐：日文曲库更全，且部分歌曲带逐行翻译。"""
        dur = float(m.get("duration") or 0)
        title = (m.get("title") or "").strip()
        artist = (m.get("artist") or "").strip()
        if not title or not (30 <= dur <= 15 * 60):
            return None
        head = {"Referer": "https://y.qq.com/"}
        r = self._client.get(QQ_SEARCH, params={"w": f"{title} {artist}".strip(),
                                               "format": "json", "n": 8, "p": 1}, headers=head)
        r.raise_for_status()
        songs = (((r.json().get("data") or {}).get("song") or {}).get("list")) or []
        tol = _tolerance(dur)
        tname = _name(title)
        best = None
        for song in songs:
            name = _name(song.get("songname"))
            if not name or not (name == tname or (min(len(name), len(tname)) >= 4
                                                 and (name.startswith(tname) or tname.startswith(name)))):
                continue
            delta = abs(float(song.get("interval") or 0) - dur)
            if delta > tol:
                continue
            if best is None or delta < best[0]:
                best = (delta, song)
        if not best:
            return None
        r2 = self._client.get(QQ_LYRIC, params={"songmid": best[1].get("songmid"), "format": "json",
                                                "nobase64": 1, "g_tk": 5381}, headers=head)
        r2.raise_for_status()
        j = r2.json()
        lines = parse_lrc(j.get("lyric") or "")
        trans = parse_lrc(j.get("trans") or "")
        lyr = Lyrics(lines, trans)
        return lyr if lyr else None

    def _lrclib(self, m: dict) -> Lyrics | None:
        dur = float(m.get("duration") or 0)
        artist = (m.get("artist") or "").strip()
        title = (m.get("title") or "").strip()
        if not artist or not title or not (30 <= dur <= 60 * 60):
            return None
        head = {"User-Agent": "Wisland (https://github.com/AsamiAkito/wisland)", "Referer": "https://lrclib.net/"}
        records = []
        for params in ({"track_name": title, "artist_name": artist},
                       {"q": f"{title} {artist}"}):          # 第二次是模糊兜底
            try:
                response = self._client.get("https://lrclib.net/api/search", params=params, headers=head)
                response.raise_for_status()
                records = response.json() or []
            except (httpx.HTTPError, ValueError):
                records = []
            if records:
                break
        tol = _tolerance(dur)
        matches = []
        for record in records:
            rtitle = _name(record.get("trackName"))
            rartist = _name(record.get("artistName"))
            tname = _name(title)
            if not rtitle or not rartist:
                continue
            # 标题：完全一致，或一方含另一方（太短的标题不做包含匹配）
            short = min(len(rtitle), len(tname))
            if not (rtitle == tname or (short >= 4 and (rtitle in tname or tname in rtitle))):
                continue
            if not (rartist == _name(artist) or _name(artist) in rartist or rartist in _name(artist)):
                continue
            delta = abs((record.get("duration") or 0) - dur)
            if delta <= tol:
                same_album = _name(record.get("albumName")) == _name(m.get("album"))
                matches.append((not same_album, delta, record))
        for _, _, record in sorted(matches, key=lambda item: item[:2]):
            lines = parse_lrc(record.get("syncedLyrics"))
            if lines:
                return Lyrics(lines, [])
        return None
