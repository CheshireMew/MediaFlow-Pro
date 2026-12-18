from __future__ import annotations

import ctypes
import os
import struct
from functools import lru_cache

from mediaflow.infrastructure.font_assets import BUNDLED_SUBTITLE_FONTS


def _font_tables(data: bytes) -> dict[bytes, bytes]:
    offset = struct.unpack_from(">I", data, 12)[0] if data[:4] == b"ttcf" else 0
    count = struct.unpack_from(">H", data, offset + 4)[0]
    tables = {}
    for index in range(count):
        tag, _checksum, start, length = struct.unpack_from(">4sIII", data, offset + 12 + index * 16)
        tables[tag] = data[start:start + length]
    return tables


def _windows_font_tables(family: str, bold: bool, italic: bool) -> dict[bytes, bytes]:
    gdi = ctypes.WinDLL("gdi32", use_last_error=True)
    gdi.CreateCompatibleDC.argtypes = [ctypes.c_void_p]
    gdi.CreateCompatibleDC.restype = ctypes.c_void_p
    gdi.CreateFontW.argtypes = [ctypes.c_int] * 5 + [ctypes.c_uint32] * 8 + [ctypes.c_wchar_p]
    gdi.CreateFontW.restype = ctypes.c_void_p
    gdi.SelectObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    gdi.SelectObject.restype = ctypes.c_void_p
    gdi.GetFontData.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32,
                               ctypes.c_void_p, ctypes.c_uint32]
    gdi.GetFontData.restype = ctypes.c_uint32
    gdi.DeleteObject.argtypes = [ctypes.c_void_p]
    gdi.DeleteDC.argtypes = [ctypes.c_void_p]
    dc = gdi.CreateCompatibleDC(None)
    font = gdi.CreateFontW(-64, 0, 0, 0, 700 if bold else 400, int(italic), 0, 0, 1, 0, 0, 0, 0, family)
    if not dc or not font:
        if font:
            gdi.DeleteObject(font)
        if dc:
            gdi.DeleteDC(dc)
        raise RuntimeError("无法读取字幕字体的尺寸信息")
    previous = gdi.SelectObject(dc, font)
    try:
        tables = {}
        for tag in (b"head", b"OS/2", b"hhea"):
            key = int.from_bytes(tag, "little")
            length = gdi.GetFontData(dc, key, 0, None, 0)
            if length in {0, 0xFFFFFFFF}:
                continue
            buffer = ctypes.create_string_buffer(length)
            if gdi.GetFontData(dc, key, 0, buffer, length) != 0xFFFFFFFF:
                tables[tag] = buffer.raw
        return tables
    finally:
        gdi.SelectObject(dc, previous)
        gdi.DeleteObject(font)
        gdi.DeleteDC(dc)


@lru_cache(maxsize=128)
def ass_font_size_scale(family: str, bold: bool, italic: bool) -> float:
    """Preserve the editor's em-pixel size: ASS font size uses Win ascent + descent instead."""
    bundled = BUNDLED_SUBTITLE_FONTS.get(family)
    if bundled is not None and bundled.is_file():
        tables = _font_tables(bundled.read_bytes())
    elif os.name == "nt":
        tables = _windows_font_tables(family, bold, italic)
    else:
        # Native system-font providers select their own fallback metrics. The
        # same ASS document is still consumed by preview and export.
        return 1.0
    head, os2, hhea = tables.get(b"head", b""), tables.get(b"OS/2", b""), tables.get(b"hhea", b"")
    units = struct.unpack_from(">H", head, 18)[0] if len(head) >= 20 else 0
    if len(os2) >= 78:
        ascent, descent = struct.unpack_from(">hh", os2, 74)
        extent = ascent + descent
    elif len(hhea) >= 8:
        ascent, descent = struct.unpack_from(">hh", hhea, 4)
        extent = ascent - descent
    else:
        extent = 0
    return extent / units if units > 0 and extent > 0 else 1.0
