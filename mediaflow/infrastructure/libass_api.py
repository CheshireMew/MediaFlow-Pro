from __future__ import annotations

import ctypes
import ctypes.util
import os
import threading
from contextlib import ExitStack
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QImage, QPainter

from mediaflow.infrastructure.font_assets import BUNDLED_SUBTITLE_FONTS
from mediaflow.infrastructure.runtime_paths import RuntimePaths


class AssImage(ctypes.Structure):
    pass


AssImage._fields_ = [
    ("w", ctypes.c_int), ("h", ctypes.c_int), ("stride", ctypes.c_int),
    ("bitmap", ctypes.POINTER(ctypes.c_ubyte)), ("color", ctypes.c_uint32),
    ("dst_x", ctypes.c_int), ("dst_y", ctypes.c_int),
    ("next", ctypes.POINTER(AssImage)), ("type", ctypes.c_int),
]

_MESSAGE = ctypes.CFUNCTYPE(None, ctypes.c_int, ctypes.c_char_p, ctypes.c_void_p, ctypes.c_void_p)
_APIS: dict[tuple[str, str], LibassApi] = {}
_API_LOCK = threading.Lock()


def libass_library_path(paths: RuntimePaths) -> Path:
    configured = os.environ.get("MEDIAFLOW_LIBASS_PATH", "").strip()
    if configured:
        return Path(configured).expanduser().resolve()
    if paths.subtitle_library is not None:
        return paths.subtitle_library
    names = {"windows": "libass-9.dll", "linux": "libass.so.9", "macos": "libass.9.dylib"}
    path = paths.runtime_dir / "libass" / paths.target.key / names[paths.target.operating_system]
    if path.is_file() or paths.target.operating_system == "windows":
        return path
    bundled = paths.require_mlt_root() / "lib" / names[paths.target.operating_system]
    if bundled.is_file():
        return bundled
    system = ctypes.util.find_library("ass")
    return Path(system) if system else path


class LibassApi:
    """Small C ABI boundary shared by preview and export; it does not draw video frames."""

    def __init__(self, paths: RuntimePaths) -> None:
        self.path = libass_library_path(paths)
        try:
            # Resolve font dependencies only while loading libass. Leaving the
            # media bundle in the process DLL search path can load Shotcut's
            # Qt libraries into the app's different PySide/Qt runtime.
            with ExitStack() as loader_scope:
                if os.name == "nt":
                    for directory in (self.path.parent, paths.require_mlt_root()):
                        if directory.is_dir():
                            loader_scope.enter_context(os.add_dll_directory(str(directory)))
                self.dll = ctypes.CDLL(str(self.path))
        except OSError as error:
            raise RuntimeError(
                "libass 字幕运行时不可用，请运行 python -m scripts.prepare_subtitle_runtime"
            ) from error
        pointer = ctypes.c_void_p
        integer = ctypes.c_int
        text = ctypes.c_char_p
        self._bind("ass_library_version", [], integer)
        self._bind("ass_library_init", [], pointer)
        self._bind("ass_library_done", [pointer], None)
        self._bind("ass_set_message_cb", [pointer, _MESSAGE, pointer], None)
        self._bind("ass_add_font", [pointer, text, text, integer], None)
        self._bind("ass_renderer_init", [pointer], pointer)
        self._bind("ass_renderer_done", [pointer], None)
        self._bind("ass_set_frame_size", [pointer, integer, integer], None)
        self._bind("ass_set_storage_size", [pointer, integer, integer], None)
        self._bind("ass_set_pixel_aspect", [pointer, ctypes.c_double], None)
        self._bind("ass_set_fonts", [pointer, text, text, integer, text, integer], None)
        self._bind("ass_read_memory", [pointer, text, ctypes.c_size_t, text], pointer)
        self._bind("ass_process_chunk", [pointer, text, integer, ctypes.c_longlong, ctypes.c_longlong], None)
        self._bind("ass_free_track", [pointer], None)
        self._bind("ass_flush_events", [pointer], None)
        self._bind("ass_render_frame", [pointer, pointer, ctypes.c_longlong, ctypes.POINTER(integer)],
                   ctypes.POINTER(AssImage))
        self.version = int(self.dll.ass_library_version())
        if self.version < 0x01700000:
            raise RuntimeError("字幕渲染需要 libass 0.17.0 或更新版本")

    def _bind(self, name: str, args: list, result) -> None:
        function = getattr(self.dll, name)
        function.argtypes = args
        function.restype = result

    @classmethod
    def for_paths(cls, paths: RuntimePaths) -> LibassApi:
        key = (str(libass_library_path(paths)), str(paths.require_mlt_root()))
        with _API_LOCK:
            if key not in _APIS:
                _APIS[key] = cls(paths)
            return _APIS[key]


class LibassRenderer:
    """libass owns shaping/rasterization; the resulting small bitmap can be cached and GPU-blended."""

    def __init__(
        self, paths: RuntimePaths, header: str, *, width: int, height: int, font_family: str,
    ) -> None:
        if width <= 0 or height <= 0 or width * height > 67_108_864:
            raise ValueError("字幕画布尺寸无效或超过运行时像素上限")
        self.api = LibassApi.for_paths(paths)
        self.width, self.height = width, height
        self.messages: list[str] = []
        self._message_callback = _MESSAGE(self._message)
        self.library = self.api.dll.ass_library_init()
        self.renderer = None
        self.track = None
        self._event_order = 0
        if not self.library:
            raise RuntimeError("libass 初始化失败")
        try:
            self.api.dll.ass_set_message_cb(self.library, self._message_callback, None)
            bundled = BUNDLED_SUBTITLE_FONTS.get(font_family)
            if bundled is not None and bundled.is_file():
                data = bundled.read_bytes()
                self.api.dll.ass_add_font(self.library, bundled.name.encode(), data, len(data))
            self.renderer = self.api.dll.ass_renderer_init(self.library)
            if not self.renderer:
                raise RuntimeError("libass 渲染器初始化失败")
            self.api.dll.ass_set_frame_size(self.renderer, width, height)
            self.api.dll.ass_set_storage_size(self.renderer, width, height)
            self.api.dll.ass_set_pixel_aspect(self.renderer, 1.0)
            # DirectWrite uses the same installed Windows fonts as the editor.
            provider = 4 if paths.target.operating_system == "windows" else 1
            self.api.dll.ass_set_fonts(
                self.renderer, str(bundled).encode() if bundled else None,
                font_family.encode("utf-8"), provider, None, 1,
            )
            data = header.encode("utf-8")
            self.track = self.api.dll.ass_read_memory(self.library, data, len(data), b"UTF-8")
            if not self.track:
                raise RuntimeError("libass 字幕样式解析失败")
        except BaseException:
            self.close()
            raise

    def _message(self, level: int, message: bytes | None, _args, _data) -> None:
        if level <= 2 and message and len(self.messages) < 16:
            self.messages.append(message.decode("utf-8", errors="replace"))

    def add_event(self, packet: str, start_ms: int, end_ms: int) -> None:
        if start_ms < 0 or end_ms <= start_ms:
            raise ValueError("字幕事件必须具有正持续时间")
        data = packet.encode("utf-8")
        self.api.dll.ass_process_chunk(self.track, data, len(data), start_ms, end_ms - start_ms)

    def replace_texts(self, document, texts: tuple[str, ...]) -> None:
        self.api.dll.ass_flush_events(self.track)
        for text in texts:
            for packet in document.packets(text, self._event_order):
                self.add_event(packet, 0, 1000)
            self._event_order += 1

    def render(self, time_ms: int) -> tuple[QImage, int, int] | None:
        changed = ctypes.c_int()
        pointer = self.api.dll.ass_render_frame(self.renderer, self.track, time_ms, ctypes.byref(changed))
        layers = []
        while pointer:
            image = pointer.contents
            if image.w > 0 and image.h > 0 and image.bitmap:
                layers.append(image)
            pointer = image.next
        if not layers:
            return None
        x = min(image.dst_x for image in layers)
        y = min(image.dst_y for image in layers)
        right = max(image.dst_x + image.w for image in layers)
        bottom = max(image.dst_y + image.h for image in layers)
        if x < 0 or y < 0 or right > self.width or bottom > self.height:
            raise RuntimeError("libass 返回了画布以外的字幕位图")
        canvas = QImage(right - x, bottom - y, QImage.Format.Format_RGBA8888)
        canvas.fill(Qt.GlobalColor.transparent)
        painter = QPainter(canvas)
        try:
            for image in layers:
                base = ctypes.addressof(image.bitmap.contents)
                # libass does NOT promise padding beyond the final bitmap row.
                data = b"".join(ctypes.string_at(base + row * image.stride, image.w)
                                for row in range(image.h))
                mask = QImage(data, image.w, image.h, image.w, QImage.Format.Format_Indexed8)
                red = (image.color >> 24) & 255
                green = (image.color >> 16) & 255
                blue = (image.color >> 8) & 255
                opacity = 255 - (image.color & 255)
                mask.setColorTable([
                    QColor(red, green, blue, (value * opacity + 127) // 255).rgba()
                    for value in range(256)
                ])
                painter.drawImage(image.dst_x - x, image.dst_y - y, mask)
        finally:
            painter.end()
        return canvas, x, y

    def close(self) -> None:
        if self.track:
            self.api.dll.ass_free_track(self.track)
            self.track = None
        if self.renderer:
            self.api.dll.ass_renderer_done(self.renderer)
            self.renderer = None
        if self.library:
            self.api.dll.ass_library_done(self.library)
            self.library = None

    def __enter__(self) -> LibassRenderer:
        return self

    def __exit__(self, *_args) -> None:
        self.close()
