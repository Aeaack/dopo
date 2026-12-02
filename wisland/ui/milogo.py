# -*- coding: utf-8 -*-
"""米家（mijia）标志。

用官方 mark 的位图做遮罩，按主题色染色后绘制：形状完全对得上官方 logo，
又不用把颜色写死（浅色 / 深色主题都能用）。

资源：assets/milogo.png（白字 + alpha，从官方黑稿抠出来的，2 倍尺寸）
资源缺失时退回用 QPainterPath 画的近似轮廓，保证不会画不出来。
"""
from __future__ import annotations

import os

from PySide6 import QtCore, QtGui, QtWidgets

_ASSET = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets", "milogo.png")
_src: QtGui.QImage | None = None
_src_tried = False
_cache: dict[tuple, QtGui.QPixmap] = {}
MAX_CACHE = 24


def _source() -> QtGui.QImage | None:
    global _src, _src_tried
    if not _src_tried:
        _src_tried = True
        img = QtGui.QImage(_ASSET)
        _src = None if img.isNull() else img
    return _src


def _tinted(color: QtGui.QColor, w: int, h: int, dpr: float) -> QtGui.QPixmap:
    key = (w, h, color.rgba())
    hit = _cache.get(key)
    if hit is not None:
        return hit
    src = _source()
    scaled = src.scaled(max(1, w), max(1, h), QtCore.Qt.AspectRatioMode.KeepAspectRatio,
                        QtCore.Qt.TransformationMode.SmoothTransformation)
    pm = QtGui.QPixmap(scaled.size())
    pm.fill(QtCore.Qt.GlobalColor.transparent)
    p = QtGui.QPainter(pm)
    p.drawImage(0, 0, scaled)
    p.setCompositionMode(QtGui.QPainter.CompositionMode.CompositionMode_SourceIn)
    p.fillRect(pm.rect(), color)
    p.end()
    pm.setDevicePixelRatio(dpr)
    if len(_cache) > MAX_CACHE:
        _cache.clear()
    _cache[key] = pm
    return pm


def paint_milogo(p: QtGui.QPainter, rect: QtCore.QRectF, color: QtGui.QColor, pad: float = 0.04):
    """把标志等比放进 rect 居中绘制，颜色由调用方给（一般用 theme.text()）。"""
    src = _source()
    if src is None:
        _fallback(p, rect, color)
        return
    box_w = max(1.0, rect.width() * (1 - 2 * pad))
    box_h = max(1.0, rect.height() * (1 - 2 * pad))
    ar = src.width() / src.height()
    w, h = box_h * ar, box_h
    if w > box_w:
        w, h = box_w, box_w / ar
    dpr = p.device().devicePixelRatioF() if p.device() is not None else 1.0
    pm = _tinted(color, round(w * dpr), round(h * dpr), dpr)
    p.drawPixmap(QtCore.QPointF(rect.center().x() - w / 2, rect.center().y() - h / 2), pm)


def logo_pixmap(size: int, color: QtGui.QColor | None = None) -> QtGui.QPixmap:
    """位图版本（托盘 / QIcon 用），size 是高度。"""
    from .theme import theme
    src = _source()
    if src is None:
        pm = QtGui.QPixmap(size, size)
        pm.fill(QtCore.Qt.GlobalColor.transparent)
        p = QtGui.QPainter(pm)
        _fallback(p, QtCore.QRectF(0, 0, size, size), color or theme.text())
        p.end()
        return pm
    w = max(1, round(size * src.width() / src.height()))
    return _tinted(color or theme.text(), w, size, 1.0)


class LogoWidget(QtWidgets.QWidget):
    """跟随主题色的米家标志（放页面标题前）。"""

    def __init__(self, size: int = 18, alpha: float = 1.0, parent=None):
        super().__init__(parent)
        self.alpha = alpha
        self.setFixedSize(size, size)

    def paintEvent(self, e):
        from .theme import theme
        p = QtGui.QPainter(self)
        paint_milogo(p, QtCore.QRectF(0, 0, self.width(), self.height()), theme.text(self.alpha))
        p.end()


# ---------------- 兜底：资源丢了也能画个大致形状 ----------------
def _fallback(p: QtGui.QPainter, rect: QtCore.QRectF, color: QtGui.QColor):
    side = min(rect.width(), rect.height())
    box = side * 0.9
    p.save()
    p.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
    p.translate(rect.center() - QtCore.QPointF(box / 2, box / 2))
    pen = QtGui.QPen(color, max(1.0, box * 0.16))
    pen.setJoinStyle(QtCore.Qt.PenJoinStyle.RoundJoin)
    p.setPen(pen)
    p.setBrush(QtCore.Qt.BrushStyle.NoBrush)
    path = QtGui.QPainterPath()
    path.moveTo(0.12 * box, 0.22 * box)
    path.lineTo(0.50 * box, 0.52 * box)
    path.lineTo(0.88 * box, 0.22 * box)
    path.moveTo(0.12 * box, 0.62 * box)
    path.cubicTo(0.12 * box, 0.92 * box, 0.88 * box, 0.92 * box, 0.88 * box, 0.62 * box)
    p.drawPath(path)
    p.restore()
