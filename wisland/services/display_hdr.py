# -*- coding: utf-8 -*-
"""HDR（Windows 高级颜色）读取与切换，走 DisplayConfig API，不需要额外依赖。"""
from __future__ import annotations

import ctypes
from ctypes import wintypes

QDC_ONLY_ACTIVE_PATHS = 0x00000002
GET_ADVANCED_COLOR_INFO = 9
SET_ADVANCED_COLOR_STATE = 10
ERROR_SUCCESS = 0
DISPLAYCONFIG_DEVICE_INFO_GET_SOURCE_NAME = 1


class LUID(ctypes.Structure):
    _fields_ = [("LowPart", wintypes.DWORD), ("HighPart", wintypes.LONG)]


class DISPLAYCONFIG_DEVICE_INFO_HEADER(ctypes.Structure):
    _fields_ = [("type", ctypes.c_int), ("size", ctypes.c_uint),
                ("adapterId", LUID), ("id", ctypes.c_uint)]


class DISPLAYCONFIG_SOURCE_DEVICE_NAME(ctypes.Structure):
    _fields_ = [("header", DISPLAYCONFIG_DEVICE_INFO_HEADER),
                ("viewGdiDeviceName", wintypes.WCHAR * 32)]


class DISPLAYCONFIG_GET_ADVANCED_COLOR_INFO(ctypes.Structure):
    _fields_ = [("header", DISPLAYCONFIG_DEVICE_INFO_HEADER),
                ("value", ctypes.c_uint),            # bit0=支持 bit1=已启用
                ("colorEncoding", ctypes.c_int),
                ("bitsPerColorChannel", ctypes.c_uint)]


class DISPLAYCONFIG_SET_ADVANCED_COLOR_STATE(ctypes.Structure):
    _fields_ = [("header", DISPLAYCONFIG_DEVICE_INFO_HEADER), ("value", ctypes.c_uint)]


class DISPLAYCONFIG_RATIONAL(ctypes.Structure):
    _fields_ = [("Numerator", ctypes.c_uint32), ("Denominator", ctypes.c_uint32)]


class DISPLAYCONFIG_PATH_SOURCE_INFO(ctypes.Structure):
    _fields_ = [("adapterId", LUID), ("id", ctypes.c_uint32),
                ("modeInfoIdx", ctypes.c_uint32), ("statusFlags", ctypes.c_uint32)]


class DISPLAYCONFIG_PATH_TARGET_INFO(ctypes.Structure):
    _fields_ = [("adapterId", LUID), ("id", ctypes.c_uint32), ("modeInfoIdx", ctypes.c_uint32),
                ("outputTechnology", ctypes.c_int), ("rotation", ctypes.c_int),
                ("scaling", ctypes.c_int), ("refreshRate", DISPLAYCONFIG_RATIONAL),
                ("scanLineOrdering", ctypes.c_int), ("targetAvailable", wintypes.BOOL),
                ("statusFlags", ctypes.c_uint32)]


class DISPLAYCONFIG_PATH_INFO(ctypes.Structure):
    _fields_ = [("sourceInfo", DISPLAYCONFIG_PATH_SOURCE_INFO),
                ("targetInfo", DISPLAYCONFIG_PATH_TARGET_INFO), ("flags", ctypes.c_uint32)]


class DISPLAYCONFIG_MODE_INFO(ctypes.Structure):
    _fields_ = [("infoType", ctypes.c_uint32), ("id", ctypes.c_uint32),
                ("adapterId", LUID), ("_pad", ctypes.c_byte * 48)]


_user32 = ctypes.WinDLL("user32", use_last_error=True)
_user32.GetDisplayConfigBufferSizes.argtypes = [ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint32),
                                                ctypes.POINTER(ctypes.c_uint32)]
_user32.QueryDisplayConfig.argtypes = [ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint32),
                                       ctypes.POINTER(DISPLAYCONFIG_PATH_INFO),
                                       ctypes.POINTER(ctypes.c_uint32),
                                       ctypes.POINTER(DISPLAYCONFIG_MODE_INFO), ctypes.c_void_p]
_user32.DisplayConfigGetDeviceInfo.argtypes = [ctypes.c_void_p]
_user32.DisplayConfigSetDeviceInfo.argtypes = [ctypes.c_void_p]


def _paths():
    n_path, n_mode = ctypes.c_uint32(), ctypes.c_uint32()
    if _user32.GetDisplayConfigBufferSizes(QDC_ONLY_ACTIVE_PATHS, ctypes.byref(n_path),
                                           ctypes.byref(n_mode)) != ERROR_SUCCESS:
        return []
    paths = (DISPLAYCONFIG_PATH_INFO * n_path.value)()
    modes = (DISPLAYCONFIG_MODE_INFO * n_mode.value)()
    if _user32.QueryDisplayConfig(QDC_ONLY_ACTIVE_PATHS, ctypes.byref(n_path), paths,
                                  ctypes.byref(n_mode), modes, None) != ERROR_SUCCESS:
        return []
    return [p for p in paths[:n_path.value] if p.targetInfo.targetAvailable]


def _device_name(path) -> str:
    d = DISPLAYCONFIG_SOURCE_DEVICE_NAME()
    d.header.type = DISPLAYCONFIG_DEVICE_INFO_GET_SOURCE_NAME
    d.header.size = ctypes.sizeof(DISPLAYCONFIG_SOURCE_DEVICE_NAME)
    d.header.adapterId = path.sourceInfo.adapterId
    d.header.id = path.sourceInfo.id
    if _user32.DisplayConfigGetDeviceInfo(ctypes.byref(d)) != ERROR_SUCCESS:
        return ""
    return d.viewGdiDeviceName


def _color_info(path):
    c = DISPLAYCONFIG_GET_ADVANCED_COLOR_INFO()
    c.header.type = GET_ADVANCED_COLOR_INFO
    c.header.size = ctypes.sizeof(DISPLAYCONFIG_GET_ADVANCED_COLOR_INFO)
    c.header.adapterId = path.targetInfo.adapterId
    c.header.id = path.targetInfo.id
    if _user32.DisplayConfigGetDeviceInfo(ctypes.byref(c)) != ERROR_SUCCESS:
        return None
    return {"supported": bool(c.value & 1), "enabled": bool(c.value & 2)}


def hdr_state() -> dict:
    """返回 {gdi_name: {supported, enabled}}，一般只有当前主屏带 enabled。"""
    out = {}
    for p in _paths():
        info = _color_info(p)
        if info is None:
            continue
        out[_device_name(p)] = info
    return out


def hdr_supported() -> bool:
    return any(v["supported"] for v in hdr_state().values())


def hdr_enabled() -> bool:
    return any(v["enabled"] for v in hdr_state().values())


def set_hdr(enable: bool) -> bool:
    """把所有支持 HDR 的显示器一起切换（通常只有一台）。"""
    ok = False
    for p in _paths():
        info = _color_info(p)
        if not info or not info["supported"]:
            continue
        s = DISPLAYCONFIG_SET_ADVANCED_COLOR_STATE()
        s.header.type = SET_ADVANCED_COLOR_STATE
        s.header.size = ctypes.sizeof(DISPLAYCONFIG_SET_ADVANCED_COLOR_STATE)
        s.header.adapterId = p.targetInfo.adapterId
        s.header.id = p.targetInfo.id
        s.value = 1 if enable else 0
        if _user32.DisplayConfigSetDeviceInfo(ctypes.byref(s)) == ERROR_SUCCESS:
            ok = True
    return ok


if __name__ == "__main__":
    print("显示器 HDR 状态:", hdr_state())
    print("支持:", hdr_supported(), "| 已启用:", hdr_enabled())
