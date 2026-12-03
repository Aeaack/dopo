# -*- coding: utf-8 -*-
"""终末地（Endfield）风格提示动画。

只负责「胶囊怎么长、波纹怎么扩散、角怎么变方」——文字和图标仍用 Wisland 自己的，
所以这套可以随时关掉：config 的 island.anim_style 改成 "classic" 即回到原版。

时间线参考 QinAnze/zmd-charge 的 HudAnimations.cs（原版 6 秒基线）：
    弹出 → 撑高（40→90，圆角 30→18）→ 三圈波纹从图标处扩散 → 保持 → 收回成胶囊
入场段压到 1.45 秒，好塞进通知 2.5~6 秒的展示时长里。
"""
from __future__ import annotations

from ...core.config import cfg

H_COMPACT = 40.0        # 与 compact.H_ACT 一致
H_TALL = 40.0           # 不撑高：胶囊尺寸全程不变，只播动画
R_COMPACT = 30.0
R_TALL = 30.0

T_POP = 0.18            # 开始撑高
T_GROW = 0.52           # 撑到位
T_HOLD_END = 1.45       # 开始收回
T_BACK = 1.75           # 收回完成
RIP_START, RIP_END = 0.10, 1.25

STYLES = [("endfield", "终末地"), ("classic", "原版")]

# 原版 HUD 的两个颜色：徽章黄绿 + 徽章上的深炭（取自 HudTheme.axaml）
ACCENT = "#C6CA4C"
BADGE_DARK = "#262425"


def style() -> str:
    s = str(cfg.get("island.anim_style", "endfield") or "endfield")
    return s if s in ("endfield", "classic") else "endfield"


def enabled() -> bool:
    return style() == "endfield"


def _seg(v: float, a: float, b: float) -> float:
    if v <= a:
        return 0.0
    if v >= b:
        return 1.0
    return (v - a) / (b - a)


def _ease_out(x: float) -> float:
    return 1 - (1 - x) ** 3


def _ease_inout(x: float) -> float:
    return 4 * x ** 3 if x < 0.5 else 1 - (-2 * x + 2) ** 3 / 2


def height(age: float) -> float:
    """提示出现后 age 秒时的胶囊高度。"""
    if age < T_POP:
        return H_COMPACT
    if age < T_GROW:
        return H_COMPACT + (H_TALL - H_COMPACT) * _ease_out(_seg(age, T_POP, T_GROW))
    if age < T_HOLD_END:
        return H_TALL
    if age < T_BACK:
        return H_TALL - (H_TALL - H_COMPACT) * _ease_inout(_seg(age, T_HOLD_END, T_BACK))
    return H_COMPACT


def roundness(age: float) -> float:
    """0 = 圆胶囊，1 = 方一点。不撑高时恒为 0（排版保持单行）。"""
    span = H_TALL - H_COMPACT
    if span <= 0.001:
        return 0.0
    return max(0.0, min(1.0, (height(age) - H_COMPACT) / span))


def radius(age: float) -> float:
    return R_COMPACT + (R_TALL - R_COMPACT) * roundness(age)


def icon_pop(age: float) -> float:
    """图标弹出：0.78 → 1，带一点点过冲（对应原版的电标弹出，只缩放不改尺寸）。"""
    import math as _m

    k = _seg(age, 0.0, 0.26)
    if k >= 1.0:
        return 1.0
    return 1.0 - 0.22 * (1.0 - _ease_out(k)) + 0.05 * _m.sin(_m.pi * k)


def ripples(age: float):
    """三圈波纹：[(直径, 透明度), ...]，从图标处向外扩散。"""
    out = []
    for d0, d1, delay in ((30.0, 150.0, 0.0), (22.0, 118.0, 0.07), (16.0, 86.0, 0.14)):
        k = _seg(age, RIP_START + delay, RIP_END)
        if 0.0 < k < 1.0:
            out.append((d0 + (d1 - d0) * _ease_out(k), 0.42 * (1 - k) ** 1.1))
    return out
