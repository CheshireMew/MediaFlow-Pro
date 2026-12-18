from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QFileSystemWatcher, QTimer, Slot

from mediaflow.desktop.component_contexts import SettingsPersistenceContext
from mediaflow.domain.settings import DesktopSettings, ServiceSettings

from .base import SessionCoordinator


class SettingsPersistence(SessionCoordinator[SettingsPersistenceContext]):
    def __init__(self, context: SettingsPersistenceContext):
        super().__init__(context)
        self._watcher = QFileSystemWatcher(self)
        self._reload_timer = QTimer(self)
        self._reload_timer.setSingleShot(True)
        self._reload_timer.setInterval(75)
        self._reload_error_reported = False
        self._reload_retry_ms = 150
        self._reload_timer.timeout.connect(self._reload_desktop_settings)
        self._watcher.fileChanged.connect(self._schedule_reload)
        self._watcher.directoryChanged.connect(self._schedule_reload)
        self._watch_settings_file()
        self._reload_timer.start()

    def _watch_settings_file(self) -> None:
        path = self._context.desktop_settings_path
        directory = path.parent
        while not directory.is_dir() and directory != directory.parent:
            directory = directory.parent
        paths = {str(directory)}
        if path.is_file():
            paths.add(str(path))
        watched = set(self._watcher.files()) | set(self._watcher.directories())
        if removed := watched - paths:
            self._watcher.removePaths(sorted(removed))
        if added := paths - watched:
            self._watcher.addPaths(sorted(added))

    @Slot(str)
    def _schedule_reload(self, _path: str) -> None:
        if not self._context.state.requests.shutting_down:
            self._reload_timer.start(75)

    @Slot()
    def _reload_desktop_settings(self) -> None:
        if self._context.state.requests.shutting_down:
            return
        self._watch_settings_file()
        previous = self._context.state.desktop_settings
        try:
            current = self._context.reload_desktop_settings()
        except (OSError, RuntimeError, ValueError) as error:
            if not self._reload_error_reported:
                self._context.updates.report_error(f"重新读取桌面设置失败，将自动重试：{error}")
                self._reload_error_reported = True
            self._reload_timer.start(self._reload_retry_ms)
            self._reload_retry_ms = min(self._reload_retry_ms * 2, 5000)
            return
        self._reload_error_reported = False
        self._reload_retry_ms = 150
        # The repository returns a fresh document even when values are equal.
        # Keep edits bound to the same instance that the API will merge on its
        # next reload; retaining the equal old instance loses unsaved view edits.
        self._context.state.desktop_settings = current
        if current == previous:
            return
        if current.ui.recent_project_paths != previous.ui.recent_project_paths:
            self._context.refresh_recent_projects()
        self._context.refresh_settings_models()
        self._context.updates.commit(settings=True)

    def stop_watching(self) -> None:
        self._reload_timer.stop()
        paths = self._watcher.files() + self._watcher.directories()
        if paths:
            self._watcher.removePaths(paths)

    def _replace_desktop_settings(self, candidate: DesktopSettings) -> None:
        requested_paths = list(candidate.ui.recent_project_paths)
        self._context.replace_desktop_settings(candidate)
        accepted = self._context.read_desktop_settings()
        self._context.state.desktop_settings = accepted
        if accepted.ui.recent_project_paths != requested_paths:
            self._context.refresh_recent_projects()

    def commit_workspace(self, candidate: DesktopSettings) -> None:
        """Persist view positions without resetting settings forms or selections."""
        self._replace_desktop_settings(candidate)

    def commit(
        self,
        candidate: ServiceSettings | DesktopSettings,
        status_source: str = "",
        *status_arguments: object,
    ) -> None:
        if isinstance(candidate, ServiceSettings):
            self._context.replace_service_settings(candidate)
            self._context.state.service_settings = self._context.read_service_settings()
            if self._context.state.binding.current:
                self._context.state.binding.require_current().update_settings(
                    self._context.state.service_settings
                )
                self._context.updates.commit(workflow=True)
        else:
            self._replace_desktop_settings(candidate)
        self._context.refresh_settings_models()
        self._context.updates.commit(settings=True)
        self._context.updates.commit(selection=True)
        if status_source:
            self._context.set_status(status_source, *status_arguments)

    def commit_pair(
        self,
        service_candidate: ServiceSettings,
        desktop_candidate: DesktopSettings,
        status_source: str = "",
        *status_arguments: object,
    ) -> None:
        """Persist one validated settings form and notify presentation once."""

        self._context.replace_service_settings(service_candidate)
        self._context.state.service_settings = self._context.read_service_settings()
        if self._context.state.binding.current:
            self._context.state.binding.require_current().update_settings(
                self._context.state.service_settings
            )
        self._replace_desktop_settings(desktop_candidate)
        self._context.refresh_settings_models()
        self._context.updates.commit(
            settings=True,
            selection=True,
            workflow=self._context.state.binding.current is not None,
        )
        if status_source:
            self._context.set_status(status_source, *status_arguments)

    def remember_default_project_directory(
        self,
        directory: Path,
        status_source: str = "",
        *status_arguments: object,
    ) -> None:
        selected = str(directory.expanduser().resolve())
        if self._context.state.service_settings.default_project_directory == selected:
            return
        candidate = self._context.state.service_settings.model_copy(deep=True)
        candidate.default_project_directory = selected
        self.commit(candidate, status_source, *status_arguments)
