# -*- coding: utf-8 -*-
"""终末地风格「插电/拔电」HUD 动画原型（照 zmd-charge 的 HudAnimations.cs 时间线复刻）。

用法：
    runtime\\python.exe scripts\\charge_hud_demo.py            # 出分帧故事板 data/_hud_storyboard.png
    runtime\\python.exe scripts\\charge_hud_demo.py --play      # 打开窗口循环播放动画
    runtime\\python.exe scripts\\charge_hud_demo.py --battery   # 拔电（电池模式，波纹向内收）

时间线（6 秒基线，cue×6 = 秒）：
    0.04-0.10  电标弹出（缩放回弹）
    0.07-0.09  胶囊背景弹出（0.6→1，淡入）
    0.09-0.12  A→B：高 60→90，圆角 30→18
    0.12-0.20  电标滑到左位 + 三圈波纹扩散
    0.20-0.25  「/// CHARGE MODE + 充电模式」淡入
    0.25-0.30  B 态短停
    0.30-0.36  B→C：标题/波纹淡出，高 90→60，圆角 18→30，电标滑到贴左
    0.38-0.42  电量数字淡入
    0.42-0.86  C 态展示
    0.86-0.89  整体缩小退出
"""
from __future__ import annotations

import math
import os
import sys
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QPA_FONTDIR", "C:/Windows/Fonts")

from PySide6 import QtCore, QtGui, QtWidgets    # noqa: E402

Qt = QtCore.Qt
PILL = QtGui.QColor("#312F30")
PLATE = QtGui.QColor("#E9E7E4")
DARK = QtGui.QColor("#141313")
ACCENT = QtGui.QColor("#C6CA4C")
WHITE = QtGui.QColor("#FFFFFF")

W, H = 600, 200                 # 画布
PILL_W = 560
PILL_H_A = 60                   # A / C 态
PILL_H_B = 90                   # B 态
R_A, R_B = 30.0, 18.0

CUE = {"start": 0.04, "appear": 0.07, "pillout": 0.09, "boltdone": 0.10, "expand": 0.12,
       "move": 0.20, "title": 0.25, "holdB": 0.30, "contract": 0.36,
       "numIn": 0.38, "numReady": 0.42, "holdC": 0.86, "close": 0.89}
BASE = 6.0


def bezier(x1, y1, x2, y2):
    """CSS cubic-bezier 求值器。"""
    def solve(t, a, b):
        return ((1 - 3 * b + 3 * a) * t + (3 * b - 6 * a)) * t * t + 3 * a * t
    def fn(x):
        if x <= 0:
            return 0.0
        if x >= 1:
            return 1.0
        lo, hi = 0.0, 1.0
        for _ in range(18):
            mid = (lo + hi) / 2
            if solve(mid, x1, x2) < x:
                lo = mid
            else:
                hi = mid
        return solve((lo + hi) / 2, y1, y2)
    return fn


EASE_OUT = bezier(0, 0, 0.58, 1)
EASE_IN = bezier(0.42, 0, 1, 1)
EASE_INOUT = bezier(0.42, 0, 0.58, 1)
EASE_SMOOTH = bezier(0.65, 0, 0.35, 1)
BACK_OUT = bezier(0.175, 0.885, 0.32, 1.275)


def seg(t, a, b):
    """把 t 归一到 [a,b] → 0..1。"""
    if t <= a:
        return 0.0
    if t >= b:
        return 1.0
    return (t - a) / (b - a)


def C(name):
    return CUE[name] * BASE


def bolt_path(cx, cy, s):
    """闪电：简化多边形（相对 18×18 的图形）。"""
    pts = [(0.56, 0.02), (0.14, 0.60), (0.45, 0.60), (0.34, 0.98),
           (0.86, 0.40), (0.52, 0.40), (0.66, 0.02)]
    path = QtGui.QPainterPath()
    for i, (x, y) in enumerate(pts):
        px, py = cx + (x - 0.5) * s, cy + (y - 0.5) * s
        path.moveTo(px, py) if i == 0 else path.lineTo(px, py)
    path.closeSubpath()
    return path


def paint(p: QtGui.QPainter, t: float, battery: bool = False,
          percent: int = 80, wh: float = 3520.0, wh_max: float = 4400.0):
    """按时间 t（秒）画一帧。"""
    cx, cy = W / 2, H / 2
    # ---- 整体进出场 ----
    appear = EASE_OUT(seg(t, C("appear"), C("pillout")))
    close = EASE_IN(seg(t, C("close"), C("close") + 0.03 * BASE))
    if appear <= 0 or close >= 1:
        return
    scale = (0.6 + 0.4 * appear) * (1 - 0.16 * close)
    alpha = appear * (1 - close)

    # ---- 高度 / 圆角（A→B→C）----
    grow = EASE_OUT(seg(t, C("expand"), C("move")))
    shrink = EASE_SMOOTH(seg(t, C("holdB"), C("contract")))
    h = PILL_H_A + (PILL_H_B - PILL_H_A) * grow - (PILL_H_B - PILL_H_A) * shrink
    radius = R_A + (R_B - R_A) * grow - (R_B - R_A) * shrink

    p.save()
    p.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
    p.setRenderHint(QtGui.QPainter.RenderHint.TextAntialiasing)
    p.translate(cx, cy)
    p.scale(scale, scale)
    p.translate(-cx, -cy)
    p.setOpacity(alpha)

    # ---- 胶囊 ----
    pill = QtCore.QRectF(cx - PILL_W / 2, cy - h / 2, PILL_W, h)
    path = QtGui.QPainterPath()
    path.addRoundedRect(pill, radius, radius)
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(PILL)
    p.drawPath(path)

    # ---- 内部（按胶囊裁剪）----
    p.save()
    p.setClipPath(path)

    # 波纹：三圈从电标处扩散（拔电时向内收）
    ripple_a = 1 - abs(seg(t, C("move"), C("contract")) * 2 - 1)   # 中间最强
    if ripple_a > 0.02:
        for i, (d0, d1, delay) in enumerate(((120, 300, 0.0), (90, 240, 0.05), (60, 180, 0.10))):
            k = seg(t, C("move") + delay, C("contract"))
            if k <= 0 or k >= 1:
                continue
            kk = 1 - k if battery else k
            d = d0 + (d1 - d0) * kk
            a = 0.26 * ripple_a * (1 - k)
            if a <= 0.01:
                continue
            c = QtGui.QColor(ACCENT)
            c.setAlphaF(a)
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QtGui.QPen(c, 2.0))
            bx = cx + bolt_dx(t)
            p.drawEllipse(QtCore.QPointF(bx, cy), d / 2, d / 2)
    p.restore()

    # ---- 电标：A/B 是 32 白圆，C 缩成 18 圆角小方块（原版 C 态就是小方块徽章）----
    bx = cx + bolt_dx(t)
    pop = BACK_OUT(seg(t, C("start"), C("boltdone")))
    shrink_c = EASE_SMOOTH(seg(t, C("holdB"), C("contract")))
    if pop > 0.01:
        size = (32 + (18 - 32) * shrink_c) * pop
        rad = 16 + (4.5 - 16) * shrink_c
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(PLATE)
        if shrink_c > 0.02:
            p.drawRoundedRect(QtCore.QRectF(bx - size / 2, cy - size / 2, size, size), rad, rad)
        else:
            p.drawEllipse(QtCore.QPointF(bx, cy), size / 2, size / 2)
        p.setBrush(DARK)
        p.drawPath(bolt_path(bx, cy, (18 + (12 - 18) * shrink_c) * pop))

    # ---- B 态标题 ----
    title_a = EASE_OUT(seg(t, C("move"), C("title"))) * (1 - EASE_IN(seg(t, C("holdB"), C("contract"))))
    if title_a > 0.01:
        p.setOpacity(alpha * title_a)
        p.setPen(WHITE)
        # 标题摆在电标右侧的剩余空间里居中（原版就是这么排的）
        tx0 = cx + bolt_dx(t) + 30
        tx1 = pill.right() - 24
        p.setFont(font(9, medium=True))
        c3 = QtGui.QColor(WHITE)
        c3.setAlphaF(0.72)
        p.setPen(c3)
        p.drawText(QtCore.QRectF(tx0, cy - 21, tx1 - tx0, 13),
                   Qt.AlignmentFlag.AlignCenter, "/// CHARGE MODE")
        p.setPen(WHITE)
        p.setFont(font(26, bold=True))
        p.drawText(QtCore.QRectF(tx0, cy - 6, tx1 - tx0, 34), Qt.AlignmentFlag.AlignCenter,
                   "电池模式" if battery else "充电模式")
        p.setOpacity(alpha)

    # ---- C 态数值 ----
    num_a = EASE_OUT(seg(t, C("numIn"), C("numReady")))
    if num_a > 0.01:
        p.setOpacity(alpha * num_a)
        left = pill.left() + 64   # 32 内边距 + 18 方块 + 14 间隙（对齐原版列宽）
        # Wh 组
        p.setPen(WHITE)
        p.setFont(font(26, medium=True))
        w_text = f"{wh:.1f}"
        p.drawText(QtCore.QRectF(left, cy - 16, 160, 32), Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, w_text)
        fw = QtGui.QFontMetrics(p.font()).horizontalAdvance(w_text)
        c2 = QtGui.QColor(WHITE)
        c2.setAlphaF(0.55)
        p.setPen(c2)
        p.setFont(font(14, medium=True))
        p.drawText(QtCore.QRectF(left + fw + 2, cy - 10, 110, 24),
                   Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, f"/{wh_max:.1f}")
        # 百分比
        p.setPen(WHITE)
        p.setFont(font(22, medium=True))
        pct_text = str(percent)
        pw = QtGui.QFontMetrics(p.font()).horizontalAdvance(pct_text)
        px = pill.right() - 46 - pw
        p.drawText(QtCore.QRectF(px, cy - 14, pw + 2, 28), Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, pct_text)
        p.setPen(c2)
        p.setFont(font(13, medium=True))
        p.drawText(QtCore.QRectF(px + pw + 1, cy - 8, 20, 20), Qt.AlignmentFlag.AlignVCenter, "%")
        # 右侧徽章
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(ACCENT)
        p.drawRoundedRect(QtCore.QRectF(pill.right() - 34, cy - 9, 18, 18), 4.5, 4.5)
        p.setBrush(DARK)
        p.drawPath(bolt_path(pill.right() - 25, cy, 12))

    p.setOpacity(1)
    p.restore()


def bolt_dx(t: float) -> float:
    """电标相对胶囊中心的横向偏移：A 居中 → B 左 18% → C 贴左。"""
    to_b = EASE_SMOOTH(seg(t, C("expand"), C("move")))
    to_c = EASE_SMOOTH(seg(t, C("holdB"), C("contract")))
    dx_b, dx_c = -179.0, -245.0
    return dx_b * to_b + (dx_c - dx_b) * to_c


def font(px: float, medium: bool = False, bold: bool = False) -> QtGui.QFont:
    f = QtGui.QFont()
    f.setFamilies(["HarmonyOS Sans SC", "Inter", "Microsoft YaHei UI", "Microsoft YaHei", "Segoe UI"])
    f.setPixelSize(max(1, round(px)))
    f.setWeight(QtGui.QFont.Weight.Bold if bold else (QtGui.QFont.Weight.Medium if medium else QtGui.QFont.Weight.Normal))
    return f


# ---------------------------------------------------------------- 输出
def storyboard(out: str, battery: bool = False):
    """关键帧拼成一张故事板：每格上方标时间（标在格内，避免和下一格混淆）。"""
    times = [0.30, 0.55, 0.72, 0.95, 1.30, 1.70, 2.05, 2.45, 3.20, 5.25]
    cols, rows, sc = 5, 2, 0.62
    fw, fh = int(W * sc), int(H * sc)
    head = 26
    img = QtGui.QImage(fw * cols, (fh + head + 10) * rows + 34, QtGui.QImage.Format.Format_ARGB32)
    img.fill(QtGui.QColor("#141416"))
    p = QtGui.QPainter(img)
    p.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
    p.setRenderHint(QtGui.QPainter.RenderHint.TextAntialiasing)
    p.setPen(QtGui.QColor("#C6CA4C"))
    p.setFont(font(13, bold=True))
    p.drawText(QtCore.QRectF(14, 6, 600, 22), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
               "拔电 · 电池模式（波纹向内收）" if battery else "插电 · 充电模式（波纹向外扩散）")
    for i, t in enumerate(times):
        x, y = (i % cols) * fw, 34 + (i // cols) * (fh + head + 10)
        p.setPen(QtGui.QColor(255, 255, 255, 130))
        p.setFont(font(11))
        p.drawText(QtCore.QRectF(x + 8, y, fw - 16, head - 8),
                   Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, f"t = {t:.2f}s")
        p.save()
        p.translate(x, y + head - 8)
        p.scale(sc, sc)
        paint(p, t, battery)
        p.restore()
    p.end()
    img.save(out)
    print("saved", out)


class Player(QtWidgets.QWidget):
    """独立小窗循环播放（桌面预览用）。"""

    def __init__(self, battery: bool):
        super().__init__()
        self.battery = battery
        self.t0 = time.perf_counter()
        self.setFixedSize(W, H)
        self.setWindowFlags(Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self._timer = QtCore.QTimer(self, interval=16, timeout=self.update)
        self._timer.start()
        self.setWindowTitle("终末地 HUD 动画预览")

    def paintEvent(self, e):
        t = (time.perf_counter() - self.t0) % (BASE + 1.2)
        if t > BASE:
            self.t0 = time.perf_counter()
            t = 0.0
        p = QtGui.QPainter(self)
        p.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
        paint(p, t, self.battery)
        p.end()

    def mousePressEvent(self, e):
        self.t0 = time.perf_counter()


def main():
    battery = "--battery" in sys.argv
    out = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "_hud_storyboard.png")
    app = QtWidgets.QApplication([])
    if "--play" in sys.argv:
        w = Player(battery)
        w.show()
        print("动画窗口已打开（点击窗口重播，Ctrl+C 结束）")
        app.exec()
        return
    storyboard(out, battery)
    if "--both" in sys.argv:
        storyboard(out.replace(".png", "_battery.png"), True)


if __name__ == "__main__":
    main()
