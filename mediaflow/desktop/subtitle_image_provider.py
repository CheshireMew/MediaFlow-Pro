from __future__ import annotations

import json
import logging
import threading
from collections import OrderedDict
from urllib.parse import unquote

from PySide6.QtCore import QSize, Qt
from PySide6.QtGui import QImage, QPainter
from PySide6.QtQuick import QQuickImageProvider

from mediaflow.domain.exports import SubtitleStyle
from mediaflow.infrastructure.runtime_paths import RuntimePaths
from mediaflow.infrastructure.subtitle_bitmap_cache import SubtitleRasterizer

_LOG = logging.getLogger(__name__)


class SubtitleImageProvider(QQuickImageProvider):
    """Qt Quick uploads each changed libass bitmap once, then blends its texture on the GPU."""

    def __init__(self, paths: RuntimePaths) -> None:
        super().__init__(QQuickImageProvider.ImageType.Image)
        self.paths = paths
        self._lock = threading.Lock()
        self._renderers: OrderedDict[str, SubtitleRasterizer] = OrderedDict()

    def requestImage(self, identifier: str, size: QSize, requestedSize: QSize) -> QImage:  # noqa: N802
        try:
            payload = json.loads(unquote(identifier))
            width, height = int(payload["width"]), int(payload["height"])
            style = SubtitleStyle.model_validate(payload.get("style") or {})
            texts = tuple(str(text) for text in payload.get("texts", []) if str(text).strip())
            key = json.dumps([width, height, style.model_dump(mode="json")], sort_keys=True)
            with self._lock:
                renderer = self._renderers.pop(key, None)
                if renderer is None:
                    renderer = SubtitleRasterizer(self.paths, style, width, height)
                self._renderers[key] = renderer
                while len(self._renderers) > 4:
                    _, old = self._renderers.popitem(last=False)
                    old.close()
                layer = renderer.render(texts)
            image = QImage(width, height, QImage.Format.Format_RGBA8888)
            image.fill(Qt.GlobalColor.transparent)
            if layer is not None:
                bitmap, x, y = layer
                painter = QPainter(image)
                painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Source)
                painter.drawImage(x, y, bitmap)
                painter.end()
            size.setWidth(width)
            size.setHeight(height)
            return image
        except (ValueError, KeyError, TypeError, RuntimeError):
            _LOG.exception("libass preview subtitle rendering failed")
            return QImage()

    def close(self) -> None:
        with self._lock:
            for renderer in self._renderers.values():
                renderer.close()
            self._renderers.clear()
