# -*- coding: utf-8 -*-
"""米家控制页：设备卡片（开关 / 亮度 / 色温 / 温度 / 模式 / 风速 / 湿度）。

排序：长按卡片左侧的设备图标后上下拖动；卡片用绝对定位 + 位置动画，拖动时其余卡片弹性让位。
"""
from __future__ import annotations

from PySide6 import QtCore, QtGui, QtWidgets

from ..milogo import LogoWidget
from ..theme import G, W, icon_font, theme
from ..widgets import Card, IconButton, Label, ScrollArea, Segmented, Slider, hbox, painter, vbox
from .base import Page

KIND_GLYPH = {"light": G.SUN, "plug": G.BOLT, "ac": G.CLOUD, "fan": G.SPEED,
              "humidifier": G.CLOUD, "camera": G.EYE, "sensor": G.PULSE}
CT_MIN, CT_MAX = 1700, 6500          # 色温范围（K）
TEMP_MIN, TEMP_MAX = 16, 30          # 空调设定温度
HUM_MIN, HUM_MAX = 30, 80            # 目标湿度 %
FAN_MAX = 5                          # 实测空调风速读到 5，按 1..5 处理
# 模式档位（MIoT 常见取值）。型号不同以实测为准：超出范围的只显示原始值，不做映射。
MODE_LABELS = {"ac": ["自动", "制冷", "制热", "除湿", "送风"], "fan": ["自动", "睡眠", "手动"]}

ROW_H = 66
HEAD_H = 62
HOLD_MS = 160                        # 长按多久进入拖动
GAP = 10                             # 卡片间距
ON_COLOR = "#34C759"                 # 电源开启时的绿色底


def _reason(err: str | None) -> str:
    """把异常类名换成人话；设备离线最常见就是超时或拒绝。"""
    if not err:
        return "离线"
    if err in ("DeviceException", "OSError", "TimeoutError", "TransportError", "CommunicationError"):
        return "离线"
    return err


class HideBadge(QtWidgets.QWidget):
    """卡片右上角的红色「−」：长按卡面后出现，点它把设备从页面移除（和 iPhone 删 App 一样）。"""

    clicked = QtCore.Signal()

    def __init__(self, parent):
        super().__init__(parent)
        self.setFixedSize(24, 24)
        self.setCursor(QtCore.Qt.CursorShape.PointingHandCursor)
        self.setToolTip("隐藏这台设备")
        self.hide()

    def paintEvent(self, e):
        p = painter(self)
        p.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
        r = QtCore.QRectF(self.rect()).adjusted(3, 3, -3, -3)
        p.setPen(QtGui.QPen(QtGui.QColor(255, 255, 255, 235), 1.6))
        p.setBrush(QtGui.QColor("#FF3B30"))
        p.drawEllipse(r)
        p.setPen(QtGui.QPen(QtGui.QColor(255, 255, 255), 2.0, QtCore.Qt.PenStyle.SolidLine, QtCore.Qt.PenCapStyle.RoundCap))
        cy = r.center().y()
        p.drawLine(QtCore.QPointF(r.left() + 6.5, cy), QtCore.QPointF(r.right() - 6.5, cy))

    def mouseReleaseEvent(self, e):
        if e.button() == QtCore.Qt.MouseButton.LeftButton:
            e.accept()                  # 别把这次点击继续传给下层的磁贴 / 卡片
            self.clicked.emit()


class CardList(QtWidgets.QWidget):
    """卡片列表：绝对定位，顺序变化时用动画滑动到新位置（QBoxLayout 做不到平滑让位）。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.cards: list["DeviceCard"] = []
        self._anims: dict[object, QtCore.QPropertyAnimation] = {}

    def set_cards(self, cards: list["DeviceCard"]):
        for c in self.cards:
            c.setParent(None)
            c.deleteLater()
        self.cards = cards
        for c in cards:
            c.setParent(self)
            c.show()
        self.relayout(animate=False)

    def index_of(self, card) -> int:
        return self.cards.index(card) if card in self.cards else -1

    def move_card(self, card, target: int) -> bool:
        cur = self.index_of(card)
        target = max(0, min(len(self.cards) - 1, target))
        if cur < 0 or cur == target:
            return False
        self.cards.pop(cur)
        self.cards.insert(target, card)
        # 被拖的那张跟着光标走，不能再启动几何动画，否则动画和 move() 互相打架 → 抖动闪烁
        self.relayout(animate=True, skip=card)
        return True

    def _target_y(self, i: int) -> int:
        y = 0
        for c in self.cards[:i]:
            y += c.height_hint() + GAP
        return y

    def relayout(self, animate: bool = True, skip=None):
        w = max(1, self.width())
        y = 0
        for i, c in enumerate(self.cards):
            geo = QtCore.QRect(0, y, w, c.height_hint())
            y += geo.height() + GAP
            if c is skip:
                continue
            if animate and c.isVisible():
                anim = self._anims.get(c)
                if anim is None:
                    anim = QtCore.QPropertyAnimation(c, b"geometry", self)
                    anim.setDuration(190)
                    anim.setEasingCurve(QtCore.QEasingCurve.Type.OutCubic)
                    self._anims[c] = anim
                anim.stop()
                anim.setStartValue(c.geometry())
                anim.setEndValue(geo)
                anim.start()
            else:
                c.setGeometry(geo)
        self.setMinimumHeight(max(0, y - GAP))
        self.setMaximumHeight(max(0, y - GAP))

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self.relayout(animate=False)


class DragHandle(QtWidgets.QWidget):
    """设备图标兼拖动把手：长按后上下拖动可以调整卡片顺序。"""

    def __init__(self, glyph: str, card: "DeviceCard"):
        super().__init__(card)
        self.glyph, self.card = glyph, card
        self.setFixedSize(32, 32)
        self.setCursor(QtCore.Qt.CursorShape.OpenHandCursor)
        self._armed = self._dragging = False
        self._timer = QtCore.QTimer(self, singleShot=True, interval=HOLD_MS)
        self._timer.timeout.connect(self._activate)

    def _activate(self):
        if self._armed:
            self._dragging = True
            self.card.page.begin_drag(self.card)

    def paintEvent(self, e):
        p = painter(self)
        r = QtCore.QRectF(self.rect()).adjusted(1, 1, -1, -1)
        p.setPen(QtCore.Qt.PenStyle.NoPen)
        p.setBrush(theme.card(1.0))
        p.drawEllipse(r)
        p.setFont(icon_font(14))
        p.setPen(theme.text(0.85))
        p.drawText(r, QtCore.Qt.AlignmentFlag.AlignCenter, self.glyph)

    def mousePressEvent(self, e):
        if e.button() == QtCore.Qt.MouseButton.LeftButton:
            self._armed = True
            self._timer.start()
            e.accept()

    def mouseMoveEvent(self, e):
        if self._dragging:
            g = self.mapToGlobal(e.position().toPoint())
            self.card.page.drag_to(self.card, self.card.page.mapFromGlobal(g).y())
            e.accept()

    def mouseReleaseEvent(self, e):
        self._timer.stop()
        self._armed = False
        if self._dragging:
            self._dragging = False
            self.card.page.end_drag()
        e.accept()


class SliderRow(Card):
    """「亮度 | 40%」+ 滑块。"""

    def __init__(self, glyph: str, title: str, lo: int = 0, hi: int = 100):
        super().__init__(radius=13, alpha=0.62)
        self.title, self.lo, self.hi = title, lo, hi
        self.cap = Label(title, 11, level=2)
        self.slide = Slider(glyph, height=32)
        self.commit = None           # (0..1) -> None
        self.setLayout(vbox(self.cap, self.slide, spacing=3, margins=(12, 8, 12, 8)))
        self.slide.released.connect(self._released)

    def _released(self, v: float):
        if callable(self.commit):
            self.commit(float(v))

    def set_shown(self, value: int | None, text: str):
        ratio = 0.0 if value is None else (value - self.lo) / max(1, self.hi - self.lo)
        self.slide.label = text
        self.slide.set_value(max(0.0, min(1.0, ratio)))
        if self.cap.text() != f"{self.title} | {text}":
            self.cap.setText(f"{self.title} | {text}")
        self.slide.update()


class ModeRow(Card):
    """模式选择（自动 / 制冷 / 制热 …）。"""

    def __init__(self, labels: list[str]):
        super().__init__(radius=13, alpha=0.62)
        self.labels = labels
        self.cap = Label("模式", 11, level=2)
        self.seg = Segmented(labels)
        self.commit = None
        self.seg.changed.connect(self._changed)
        self.setLayout(vbox(self.cap, self.seg, spacing=4, margins=(12, 8, 12, 10)))

    def _changed(self, i: int):
        if callable(self.commit):
            self.commit(i)

    def set_shown(self, mode: int | None):
        if mode is not None and 0 <= mode < len(self.labels):
            self.cap.setText("模式")
            self.seg.set_index(mode)
        else:
            self.cap.setText("模式" if mode is None else f"模式（原始值 {mode}）")


class DeviceCard(Card):
    """一台设备：图标（拖动把手）+ 名称 + 状态 + 电源，下面按能力挂控件。"""

    def __init__(self, idx: int, dev, page: "MiHomePage"):
        super().__init__(radius=18)
        self.idx, self.dev, self.page = idx, dev, page
        svc = page.ctx.mihome
        self.handle = DragHandle(KIND_GLYPH.get(dev.kind, G.BOLT), self)
        self.name = Label(dev.name, 13, W.DemiBold)
        self.sub = Label("", 11, level=2)
        self.power = IconButton(G.POWER, 30, 13, "开关")
        self.power.color = QtGui.QColor(ON_COLOR)      # 开启时绿底白图标
        self.power.clicked.connect(lambda: svc.toggle(idx))
        self.has_power = "power" in dev.props
        if not self.has_power:
            self.power.hide()
        head = hbox(self.handle, vbox(self.name, self.sub, spacing=1), None, self.power, spacing=8)
        self.badge = HideBadge(self)
        self.badge.clicked.connect(lambda: page.hide_device(self.dev.ip))
        self._hold = QtCore.QTimer(self, singleShot=True, interval=HOLD_MS)
        self._hold.timeout.connect(page.enter_edit)

        self.rows: dict[str, object] = {}
        items = [head]
        if "mode" in dev.props and dev.kind in MODE_LABELS:
            r = ModeRow(MODE_LABELS[dev.kind])
            r.commit = lambda i: svc.set_mode(idx, i)
            self.rows["mode"] = r
            items.append(r)
        if "target_temp" in dev.props:
            r = SliderRow(G.CLOUD, "温度", TEMP_MIN, TEMP_MAX)
            r.commit = lambda v: svc.set_temp(idx, round(TEMP_MIN + v * (TEMP_MAX - TEMP_MIN)))
            self.rows["target_temp"] = r
            items.append(r)
        if "target_humidity" in dev.props:
            r = SliderRow(G.CLOUD, "湿度", HUM_MIN, HUM_MAX)
            r.commit = lambda v: svc.set_hum(idx, round(HUM_MIN + v * (HUM_MAX - HUM_MIN)))
            self.rows["target_humidity"] = r
            items.append(r)
        if "brightness" in dev.props:
            r = SliderRow(G.SUN, "亮度", 1, 100)
            r.commit = lambda v: svc.set_level(idx, round(v * 100))
            self.rows["brightness"] = r
            items.append(r)
        if "color_temp" in dev.props:
            r = SliderRow(G.SUN, "色温", CT_MIN, CT_MAX)
            r.commit = lambda v: svc.set_ct(idx, round(CT_MIN + v * (CT_MAX - CT_MIN)))
            self.rows["color_temp"] = r
            items.append(r)
        if "fan_level" in dev.props:
            r = SliderRow(G.SPEED, "风速", 1, FAN_MAX)
            r.commit = lambda v: svc.set_fan(idx, round(1 + v * (FAN_MAX - 1)))
            self.rows["fan_level"] = r
            items.append(r)
        self.setLayout(vbox(*items, spacing=8, margins=(14, 12, 14, 12)))

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self.badge.move(self.width() - self.badge.width() - 2, 2)

    def mousePressEvent(self, e):
        if e.button() == QtCore.Qt.MouseButton.LeftButton and self.page.dragging is None:
            self._hold.start()
        super().mousePressEvent(e)

    def mouseReleaseEvent(self, e):
        self._hold.stop()
        super().mouseReleaseEvent(e)

    def height_hint(self) -> int:
        # 用布局的真实高度，别用行高估算：模式行和滑块行高度并不相同
        lay = self.layout()
        return max(HEAD_H, lay.sizeHint().height()) if lay is not None else HEAD_H

    # 拖动过程中卡片会被光标带着走，此时不要响应悬停动画（否则一堆弹簧同时跑，画面会闪）
    def enterEvent(self, e):
        if self.page.dragging is None:
            super().enterEvent(e)

    def leaveEvent(self, e):
        if self.page.dragging is None:
            super().leaveEvent(e)

    def set_state(self, st: dict):
        online, on = bool(st.get("online")), bool(st.get("on"))
        if self.has_power:
            self.power.set_active(on and online)
        bits = []
        if st.get("temp") is not None:
            bits.append(f"设定 {st['temp']}°C")
        if st.get("hum") is not None:
            bits.append(f"目标 {st['hum']}%")
        if st.get("level") is not None:
            bits.append(f"亮度 {st['level']}%")
        if st.get("ct") is not None:
            bits.append(f"色温 {st['ct']}K")
        if st.get("fan") is not None:
            bits.append(f"风速 {st['fan']}")
        if st.get("extra"):
            bits.append(st["extra"])
        if not online:
            bits.append(_reason(st.get("error")))
        self.sub.setText(" · ".join(bits) or ("已开启" if on else "已关闭"))

        if "mode" in self.rows:
            self.rows["mode"].set_shown(st.get("mode"))
        for key, field, fmt in (("target_temp", "temp", "°C"), ("target_humidity", "hum", "%"),
                                ("brightness", "level", "%"), ("color_temp", "ct", "K"),
                                ("fan_level", "fan", "")):
            if key in self.rows:
                v = st.get(field)
                self.rows[key].set_shown(v, f"{v}{fmt}" if v is not None else "—")
        for r in self.rows.values():
            r.setEnabled(online)


class MiHomePage(Page):
    key, glyph, title, height = "mi", "mi:logo", "米家", 430

    def __init__(self, ctx):
        super().__init__(ctx)
        self.count = Label("", 11.5, level=2, num=True)
        self.refresh_btn = IconButton(G.REFRESH, 26, 11, "刷新")
        self.refresh_btn.clicked.connect(lambda: ctx.mihome.refresh())
        head = hbox(LogoWidget(17), Label("米家", 15, W.DemiBold), None, self.count, self.refresh_btn,
                    spacing=8, margins=(2, 0, 2, 0))
        self.scroll = ScrollArea()
        self.list = CardList(self.scroll.inner)
        self.dragging: DeviceCard | None = None
        self._grab = 0
        self._edit = QtCore.QTimer(self, singleShot=True, interval=5000)
        self._edit.timeout.connect(self.exit_edit)
        self.scroll.inner.setLayout(vbox(self.list, spacing=0, margins=(2, 0, 8, 0)))
        self.setLayout(vbox(head, (self.scroll, 1), spacing=8))
        self._fill()
        self.height = self._content_height()

    @property
    def cards(self) -> list[DeviceCard]:
        return self.list.cards

    # ---------- 编辑模式（长按卡面出现红色删除点） ----------
    def enter_edit(self):
        if self.dragging is not None or not self.cards:
            return
        for c in self.cards:
            c.badge.show()
            if c.has_power:
                c.power.hide()          # 编辑模式下腾出右上角，避免和删除点重叠
        self._edit.start()

    def exit_edit(self):
        self._edit.stop()
        for c in self.cards:
            c.badge.hide()
            if c.has_power:
                c.power.show()

    def hide_device(self, ip: str):
        self.exit_edit()
        self.ctx.mihome.hide(ip, "page")

    def rebuild(self):
        self.exit_edit()
        self._fill()
        self.height = self._content_height()
        self.set_data({"devices": self.ctx.mihome.state})

    # ---------- 布局 ----------
    def _fill(self):
        svc = self.ctx.mihome
        cards = [DeviceCard(i, svc.devices[i], self) for i in svc.visible("page")]
        self.list.set_cards(cards)
        if not cards:
            self.list.setMinimumHeight(40)

    def _content_height(self) -> int:
        if not self.cards:
            return 210
        body = sum(c.height_hint() for c in self.cards) + GAP * (len(self.cards) - 1)
        return max(260, min(470, 60 + body))

    # ---------- 拖动排序 ----------
    def begin_drag(self, card: DeviceCard):
        self.dragging = card
        self._grab = self.list.mapFromGlobal(QtGui.QCursor.pos()).y() - card.y()
        card.raise_()
        card.handle.setCursor(QtCore.Qt.CursorShape.ClosedHandCursor)

    def drag_to(self, card: DeviceCard, y: int):
        if self.dragging is not card:
            return
        ly = self.list.mapFrom(self, QtCore.QPoint(0, y)).y()
        target = len(self.cards) - 1
        for i, c in enumerate(self.cards):
            if c is card:
                continue
            if ly < c.y() + c.height() / 2:
                target = i
                break
        self.list.move_card(card, target)
        card.move(0, max(0, min(ly - self._grab, self.list.height() - card.height())))

    def end_drag(self):
        card, self.dragging = self.dragging, None
        if card is None:
            return
        card.handle.setCursor(QtCore.Qt.CursorShape.OpenHandCursor)
        ips = [c.dev.ip for c in self.cards]
        self.ctx.mihome.reorder(ips)
        for i, c in enumerate(self.cards):
            c.idx = i
        self.list.relayout(animate=True)        # 松手后滑回原位，不重建卡片
        self.set_data({"devices": self.ctx.mihome.state})

    # ---------- 数据 ----------
    def on_show(self):
        super().on_show()
        self.ctx.mihome.refresh()      # 打开页面立刻拉一次，不等轮询周期

    def set_data(self, d: dict):
        rows = d.get("devices") or []
        online = sum(1 for r in rows if r.get("online"))
        self.count.setText(f"{online} 在线 / {len(rows)} 台" if rows else "")
        for card in self.cards:
            if card.idx < len(rows):
                card.set_state(rows[card.idx])
