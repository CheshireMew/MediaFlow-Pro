from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import QBuffer, QIODevice
from PySide6.QtGui import QImage, QImageWriter, QPainter

from mediaflow.atomic_file import atomic_write_text, unique_temporary_sibling
from mediaflow.domain.exports import SubtitleStyle
from mediaflow.domain.subtitles import SubtitleCue, active_subtitle_intervals
from mediaflow.environment import configured_path
from mediaflow.file_digest import sha256_file
from mediaflow.infrastructure.font_assets import BUNDLED_SUBTITLE_FONTS
from mediaflow.infrastructure.libass_api import LibassRenderer
from mediaflow.infrastructure.project_cache_budget import (
    refresh_project_cache_reservation,
    reserve_project_cache,
)
from mediaflow.infrastructure.runtime_paths import RuntimePaths
from mediaflow.infrastructure.subtitle_ass import AssSubtitleDocument

SUBTITLE_BITMAP_VERSION = 4


@dataclass(frozen=True, slots=True)
class SubtitleBitmap:
    path: Path
    x: int
    y: int
    width: int
    height: int
    sha256: str


@dataclass(frozen=True, slots=True)
class SubtitleBitmapSpan:
    start_frame: int
    end_frame: int
    bitmap: SubtitleBitmap


@dataclass(frozen=True, slots=True)
class SubtitleBitmapSequence:
    pattern: Path
    files: tuple[Path, ...]
    manifest: Path
    x: int
    y: int
    width: int
    height: int
    frames_per_image: int = 2


def subtitle_font_identity() -> str:
    paths = list(BUNDLED_SUBTITLE_FONTS.values())
    windows_root = (configured_path("SystemRoot") or configured_path("WINDIR")) if os.name == "nt" else None
    if windows_root is not None:
        directory = windows_root / "Fonts"
        if directory.is_dir():
            paths.extend(directory.iterdir())
    records = []
    for path in sorted(paths):
        if path.is_file():
            stat = path.stat()
            records.append((path.name, stat.st_size, stat.st_mtime_ns))
    return hashlib.sha256(json.dumps(records).encode()).hexdigest()


class SubtitleRasterizer:
    """Keep libass's font/glyph caches alive while rendering many static subtitle groups."""

    def __init__(self, paths: RuntimePaths, style: SubtitleStyle, width: int, height: int) -> None:
        self.document = AssSubtitleDocument(style, width, height)
        self.renderer = LibassRenderer(
            paths, self.document.header, width=width, height=height, font_family=style.font_family,
        )
        self.width, self.height = width, height
        self.identity = {
            "version": SUBTITLE_BITMAP_VERSION, "libass": self.renderer.api.version,
            "header": self.document.header, "style": style.model_dump(mode="json"),
        }

    def key(self, texts: tuple[str, ...]) -> str:
        if "fonts" not in self.identity:
            self.identity["fonts"] = subtitle_font_identity()
        data = json.dumps({**self.identity, "texts": texts}, ensure_ascii=False, sort_keys=True)
        return hashlib.sha256(data.encode("utf-8")).hexdigest()

    def render(self, texts: tuple[str, ...]) -> tuple[QImage, int, int] | None:
        # Placements on one subtitle track share a style and anchor. Stack
        # simultaneous cues as lines instead of painting them over each other.
        self.renderer.replace_texts(self.document, ("\n".join(texts),) if texts else ())
        return self.renderer.render(0)

    def close(self) -> None:
        self.renderer.close()

    def __enter__(self) -> SubtitleRasterizer:
        return self

    def __exit__(self, *_args) -> None:
        self.close()


class SubtitleBitmapCache:
    def __init__(self, paths: RuntimePaths, project_dir: Path) -> None:
        self.paths, self.project_dir = paths, project_dir
        self.project_cache = paths.project_cache_dir(project_dir)
        self.root = self.project_cache / "subtitles" / f"libass-v{SUBTITLE_BITMAP_VERSION}"

    @contextmanager
    def rasterizer(
        self, style: SubtitleStyle, width: int, height: int,
    ) -> Iterator[SubtitleRasterizer]:
        with SubtitleRasterizer(self.paths, style, width, height) as renderer:
            yield renderer

    def prepare(
        self, cues: list[SubtitleCue], style: SubtitleStyle, width: int, height: int,
        *, start_frame: int, end_frame: int, check_cancelled: Callable[[], None] | None = None,
    ) -> list[SubtitleBitmapSpan]:
        intervals = list(active_subtitle_intervals(cues, start_frame, end_frame))
        if not intervals:
            return []
        # Raster images are cropped to their actual ink, never one full video
        # frame per output frame. Reserve a bounded initial batch and grow from
        # measured PNG bytes, not raw decoded video size.
        capacity = min(len(intervals) * 64 * 1024, 32 * 1024**2)
        with reserve_project_cache(
            self.project_cache, self.project_dir, expected_new_bytes=capacity,
            expected_files=len(intervals) * 2, label="libass subtitle bitmaps",
            case_sensitive_paths=self.paths.target.case_sensitive_paths,
            check_cancelled=check_cancelled,
        ) as reservation, self.rasterizer(style, width, height) as renderer:
            self.root.mkdir(parents=True, exist_ok=True)
            spans = []
            written = 0
            resolved: dict[str, SubtitleBitmap | None] = {}
            for start, end, texts in intervals:
                if check_cancelled:
                    check_cancelled()
                key = renderer.key(texts)
                if key not in resolved:
                    cached = self._read(key, width, height)
                    if cached is None:
                        layer = renderer.render(texts)
                        if layer is None:
                            resolved[key] = None
                            continue
                        image, x, y = layer
                        data = self._png(image)
                        if written + len(data) + 4096 > capacity:
                            extra = max(8 * 1024**2, len(data) + 4096)
                            refresh_project_cache_reservation(
                                self.project_cache, reservation, expected_new_bytes=extra,
                                label="libass subtitle bitmaps", check_cancelled=check_cancelled,
                            )
                            capacity = written + extra
                        cached = self._write(key, image, x, y, data)
                        written += len(data) + 4096
                    resolved[key] = cached
                bitmap = resolved[key]
                if bitmap is not None:
                    spans.append(SubtitleBitmapSpan(start, end, bitmap))
            return spans

    def _read(self, key: str, width: int, height: int) -> SubtitleBitmap | None:
        path = self.root / f"{key}.png"
        try:
            meta = json.loads(path.with_suffix(".json").read_text(encoding="utf-8"))
            bitmap = SubtitleBitmap(path, meta["x"], meta["y"], meta["width"], meta["height"], meta["sha256"])
            if (meta["key"] != key or not path.is_file() or path.stat().st_size != meta["size"]
                    or bitmap.x < 0 or bitmap.y < 0 or bitmap.x + bitmap.width > width
                    or bitmap.y + bitmap.height > height or sha256_file(path) != bitmap.sha256):
                return None
            return bitmap
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def prepare_sequence(
        self, bitmaps: list[SubtitleBitmap],
        *, check_cancelled: Callable[[], None] | None = None,
    ) -> SubtitleBitmapSequence:
        """One advancing image source avoids pinning a full frame for every cue."""
        if not bitmaps:
            raise ValueError("A subtitle image sequence requires at least one image")
        x, y = min(item.x for item in bitmaps), min(item.y for item in bitmaps)
        width = max(item.x + item.width for item in bitmaps) - x
        height = max(item.y + item.height for item in bitmaps) - y
        encoding = "bounded-canvas-png-v1"
        key = hashlib.sha256(json.dumps({
            "version": 3, "representation": encoding,
            "bitmaps": [(item.sha256, item.x, item.y) for item in bitmaps],
        }, sort_keys=True).encode()).hexdigest()
        directory = self.root / "sequences" / key
        manifest = directory / "frames.json"
        files = tuple(directory / f"frame-{index:06d}.png" for index in range(len(bitmaps)))
        result = SubtitleBitmapSequence(directory / "frame-%06d.png", files, manifest, x, y, width, height)
        try:
            records = json.loads(manifest.read_text(encoding="utf-8"))
            if (records["key"] == key and records.get("encoding") == encoding
                    and len(records["files"]) == len(files)):
                for path, record in zip(files, records["files"], strict=True):
                    if check_cancelled:
                        check_cancelled()
                    if (path.name != record["name"] or path.stat().st_size != record["size"]
                            or sha256_file(path) != record["sha256"]):
                        break
                else:
                    return result
        except (OSError, ValueError, KeyError, TypeError):
            pass
        capacity = min(len(files) * 128 * 1024, 64 * 1024**2)
        with reserve_project_cache(
            self.project_cache, self.project_dir, expected_new_bytes=capacity,
            expected_files=len(files) + 1, label="subtitle image sequence",
            case_sensitive_paths=self.paths.target.case_sensitive_paths,
            check_cancelled=check_cancelled,
        ) as reservation:
            directory.mkdir(parents=True, exist_ok=True)
            records, written = [], 0
            for path, bitmap in zip(files, bitmaps, strict=True):
                if check_cancelled:
                    check_cancelled()
                # A fixed canvas keeps Movit's texture chain stable and avoids
                # evaluating hundreds of placement keyframes on every CPU frame.
                # Its bounds cover all ink, not the whole video frame.
                image = QImage(width, height, QImage.Format.Format_RGBA8888)
                image.fill(0)
                glyph = QImage(str(bitmap.path))
                if glyph.isNull():
                    raise ValueError(f"无法读取字幕缓存：{bitmap.path}")
                painter = QPainter(image)
                try:
                    painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Source)
                    painter.drawImage(bitmap.x - x, bitmap.y - y, glyph)
                finally:
                    painter.end()
                data = self._png(image)
                digest, size = hashlib.sha256(data).hexdigest(), len(data)
                if written + size + 4096 > capacity:
                    extra = max(8 * 1024**2, size + 4096)
                    refresh_project_cache_reservation(
                        self.project_cache, reservation, expected_new_bytes=extra,
                        label="subtitle image sequence", check_cancelled=check_cancelled,
                    )
                    capacity = written + extra
                temporary = unique_temporary_sibling(path, label="subtitle")
                try:
                    temporary.write_bytes(data)
                    temporary.replace(path)
                finally:
                    temporary.unlink(missing_ok=True)
                records.append({"name": path.name, "size": size,
                                "sha256": digest,
                                "source_sha256": bitmap.sha256})
                written += size + 4096
            atomic_write_text(manifest, json.dumps({
                "key": key, "encoding": encoding, "files": records,
            }))
        return result

    @staticmethod
    def _png(image: QImage) -> bytes:
        buffer = QBuffer()
        buffer.open(QIODevice.OpenModeFlag.WriteOnly)
        writer = QImageWriter(buffer, b"png")
        writer.setCompression(20)
        if not writer.write(image):
            raise RuntimeError(f"字幕缓存编码失败：{writer.errorString()}")
        return bytes(buffer.data().data())

    def _write(self, key: str, image: QImage, x: int, y: int, data: bytes) -> SubtitleBitmap:
        path = self.root / f"{key}.png"
        temporary = unique_temporary_sibling(path, label="subtitle")
        temporary.write_bytes(data)
        temporary.replace(path)
        digest = hashlib.sha256(data).hexdigest()
        atomic_write_text(path.with_suffix(".json"), json.dumps({
            "key": key, "x": x, "y": y, "width": image.width(), "height": image.height(),
            "size": len(data), "sha256": digest,
        }))
        return SubtitleBitmap(path, x, y, image.width(), image.height(), digest)
