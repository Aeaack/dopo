# -*- coding: utf-8 -*-
from __future__ import annotations

from PySide6 import QtCore, QtWidgets

from ...core.config import cfg


class Page(QtWidgets.QWidget):
    key = "page"
    glyph = ""
    title = "页面"
    height = 300

    def __init__(self, ctx=None):
        super().__init__()
        self.ctx = ctx
        self.island = None
        self.active = False

    def preferred_height(self) -> int:
        """island.page_height 设了大于 0 的数就用它（所有页面等高）；0 = 各页按自己的内容。"""
        try:
            fixed = int(cfg.get("island.page_height", 0) or 0)
        except Exception:                       # noqa: BLE001
            fixed = 0
        return fixed if fixed > 0 else self.height

    def set_height(self, h: int):
        if h != self.height:
            self.height = h
            if self.island is not None:
                self.island.page_size_changed()

    def on_show(self):
        self.active = True

    def on_hide(self):
        self.active = False

    def want_focus(self):
        if self.island is not None:
            self.island.request_focus()
