# -*- coding: utf-8 -*-
"""皮肤预览：把 HomePage + 导航栏塞进自绘玻璃里渲染成图，用来对比不同色板。

用法：runtime\\python.exe scripts\\skin_preview.py
输出 data/_skin_dark.png / _skin_endfield.png / _skin_compare.png
"""
import os
import sys

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QPA_FONTDIR", "C:/Windows/Fonts")
os.environ["QT_SCALE_FACTOR"] = "1.75"

sys.path.insert(0, r"C:/Program Files/Wisland")

from PySide6 import QtCore, QtGui, QtWidgets    # noqa: E402

app = QtWidgets.QApplication([])
app.setFont(QtGui.QFont("Microsoft YaHei"))

from wisland.ui import theme as th               # noqa: E402
from wisland.ui.nav import NavBar                # noqa: E402
from wisland.ui.pages.home import HomePage       # noqa: E402
from wisland.ui.theme import G                   # noqa: E402

Qt = QtCore.Qt


class Stub:
    def __getattr__(self, k):
        return Stub()

    def __call__(self, *a, **k):
        return Stub()

    def connect(self, *a, **k):
        pass


def glass_panel(w: int, h: int) -> QtGui.QImage:
    """画一块和岛体一样的玻璃（毛玻璃省略成纯色底，色调/边光/描边照抄）。"""
    S = 2
    img = QtGui.QImage(w * S, h * S, QtGui.QImage.Format.Format_ARGB32)
    img.fill(QtGui.QColor("#20242a"))
    p = QtGui.QPainter(img)
    p.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
    p.scale(S, S)
    # 假桌面背景
    g = QtGui.QLinearGradient(0, 0, w, h)
    g.setColorAt(0, QtGui.QColor("#2b3138"))
    g.setColorAt(1, QtGui.QColor("#151a1f"))
    p.fillRect(QtCore.QRectF(0, 0, w, h), g)
    r = QtCore.QRectF(10, 10, w - 20, h - 20)
    path = QtGui.QPainterPath()
    path.addRoundedRect(r, 22, 22)
    p.fillPath(path, th.theme.tint_brush(r))
    rg = QtGui.QLinearGradient(0, r.top(), 0, r.bottom())
    rg.setColorAt(0, th.theme.rim_top())
    rg.setColorAt(1, th.theme.rim_bottom())
    p.strokePath(path, QtGui.QPen(th.theme.outline(), 1.6))
    p.strokePath(path, QtGui.QPen(QtGui.QBrush(rg), 1.0))
    p.end()
    return img


def render(skin: str, out: str):
    th.theme.set_mode(skin)
    W, H = 560, 330
    base = glass_panel(W, H)
    page = HomePage(Stub())
    page.resize(W - 44, H - 44)
    page.set_periph([
        {"kind": "mouse", "percent": 99, "charge": 0, "label": "鼠标", "name": "MCHOSE A7 V2 Ultra"},
        {"kind": "kbd", "percent": 100, "charge": 0, "label": "键盘", "name": "MCHOSE 2.4G Wireless"},
    ])
    nav = NavBar([("home", G.HOME, "主页"), ("msg", G.MESSAGE, "消息"),
                  ("mi", G.BOLT, "米家"), ("ctl", G.SLIDERS, "控制")])
    host = QtWidgets.QWidget()
    host.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
    host.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
    host.setLayout(QtWidgets.QVBoxLayout())
    host.layout().setContentsMargins(0, 0, 0, 0)
    host.layout().setSpacing(6)
    host.layout().addWidget(nav)
    host.layout().addWidget(page)
    host.resize(W - 44, H - 44)
    nav.show(); host.show()
    page.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
    page.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
    page.setAutoFillBackground(False)
    page.show()
    for _ in range(3):
        app.processEvents()
    p = QtGui.QPainter(base)
    p.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
    p.scale(2, 2)
    p.translate(22, 20)
    host.render(p, QtCore.QPoint(0, 0))
    p.end()
    base.save(out)
    print("saved", out)


render("dark", "data/_skin_dark.png")
render("endfield", "data/_skin_endfield.png")

# 上下拼成一张对比图
a = QtGui.QImage("data/_skin_dark.png")
b = QtGui.QImage("data/_skin_endfield.png")
cmp = QtGui.QImage(a.width(), a.height() + b.height(), QtGui.QImage.Format.Format_ARGB32)
p = QtGui.QPainter(cmp)
p.drawImage(0, 0, a)
p.drawImage(0, a.height(), b)
p.end()
cmp.save("data/_skin_compare.png")
print("saved data/_skin_compare.png", cmp.width(), cmp.height())
