from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path

from PySide6.QtCore import QFileSystemWatcher, QObject, QTimer, Signal, Slot


class RecentProjectWatcher(QObject):
    """Observe recent-project commits without opening projects or polling them."""

    changed = Signal()

    def __init__(self, parent: QObject):
        super().__init__(parent)
        self._roots: tuple[Path, ...] = ()
        self._signature: tuple[tuple[str, int, int], ...] = ()
        self._watcher = QFileSystemWatcher(self)
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(150)
        self._timer.timeout.connect(self._check_changes)
        self._watcher.fileChanged.connect(self._schedule_check)
        self._watcher.directoryChanged.connect(self._schedule_check)

    def watch(self, paths: Iterable[str]) -> None:
        self._roots = tuple(dict.fromkeys(Path(path).expanduser().resolve() for path in paths))
        self._signature = self._file_signature()
        self._watch_files()

    def stop(self) -> None:
        self._timer.stop()
        self._roots = ()
        paths = self._watcher.files() + self._watcher.directories()
        if paths:
            self._watcher.removePaths(paths)

    def _project_files(self) -> Iterable[Path]:
        for root in self._roots:
            yield root / "project.mfp"
            yield root / "project.mfp-wal"

    def _file_signature(self) -> tuple[tuple[str, int, int], ...]:
        values = []
        for path in self._project_files():
            try:
                stat = path.stat()
                values.append((str(path), stat.st_size, stat.st_mtime_ns))
            except OSError:
                values.append((str(path), -1, -1))
        return tuple(values)

    def _watch_files(self) -> None:
        paths = {str(path) for path in self._project_files() if path.is_file()}
        for root in self._roots:
            directory = root
            while not directory.is_dir() and directory != directory.parent:
                directory = directory.parent
            paths.add(str(directory))
            if root.is_dir():
                paths.add(str(root.parent))
        watched = set(self._watcher.files()) | set(self._watcher.directories())
        if removed := watched - paths:
            self._watcher.removePaths(sorted(removed))
        if added := paths - watched:
            self._watcher.addPaths(sorted(added))

    @Slot(str)
    def _schedule_check(self, _path: str) -> None:
        if not self._timer.isActive():
            self._timer.start()

    @Slot()
    def _check_changes(self) -> None:
        self._watch_files()
        signature = self._file_signature()
        if signature != self._signature:
            self._signature = signature
            self.changed.emit()
