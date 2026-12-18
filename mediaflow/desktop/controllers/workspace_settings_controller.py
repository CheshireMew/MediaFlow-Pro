from __future__ import annotations

import os
from pathlib import Path
from typing import cast

from PySide6.QtCore import QTimer, Signal, Slot

from mediaflow.domain.settings import AssetViewMode, ProjectWorkspaceSettings, WorkspaceLayoutPreset

from .controller_facet import ControllerFacet, report_ui_errors
from .controller_scopes import WorkspaceSettingsControllerScope


class WorkspaceSettingsController(ControllerFacet[WorkspaceSettingsControllerScope]):
    settingsChanged = Signal()
    workspaceLeaving = Signal()
    errorOccurred = Signal(str)

    def __init__(self, session: WorkspaceSettingsControllerScope) -> None:
        super().__init__(session)
        self._workspace_dirty = False
        self._workspace_save_timer = QTimer(self)
        self._workspace_save_timer.setInterval(1000)
        self._workspace_save_timer.setSingleShot(True)
        self._workspace_save_timer.timeout.connect(self.flushWorkspaceState)

    @staticmethod
    def _project_key(path: str) -> str:
        return os.path.normcase(str(Path(path).expanduser().resolve()))

    @Slot(str, result="QVariantMap")
    def projectViewState(self, project_path: str) -> dict:
        saved = self._session.state.desktop_settings.ui.project_workspaces.get(
            self._project_key(project_path)
        )
        return saved.model_dump(mode="json") if saved is not None else {}

    @Slot(str, str, "QVariantMap")
    @report_ui_errors
    def rememberProjectView(self, project_path: str, sequence_id: str, view: dict) -> None:
        if not project_path or not sequence_id:
            return
        key = self._project_key(project_path)
        ui = self._session.state.desktop_settings.ui
        previous = ui.project_workspaces.get(key, ProjectWorkspaceSettings())
        value = previous.model_dump(mode="python")
        view = dict(view)
        sequence = view.pop("sequence", None)
        value.update(view)
        value["active_sequence_id"] = sequence_id
        if sequence is not None:
            value["sequences"][sequence_id] = sequence
        updated = ProjectWorkspaceSettings.model_validate(value)
        if previous == updated and key in ui.project_workspaces:
            return
        ui.project_workspaces[key] = updated
        self._schedule_workspace_save()

    @Slot(result="QVariantMap")
    def playbackViewPreferences(self) -> dict:
        ui = self._session.state.desktop_settings.ui
        return {"volume": ui.preview_volume, "volume_before_mute": ui.preview_volume_before_mute,
                "muted": ui.preview_muted, "snap_enabled": ui.timeline_snap_enabled}

    @Slot(result="QVariantMap")
    def panelViewPreferences(self) -> dict:
        ui = self._session.state.desktop_settings.ui
        return {name: getattr(ui, name) for name in (
            "transcript_section", "subtitle_edit_mode", "asset_search_mode", "export_advanced_open",
        )}

    @Slot(str, "QVariant")
    @report_ui_errors
    def rememberPanelPreference(self, name: str, value: object) -> None:
        if name not in self.panelViewPreferences():
            raise ValueError(f"Unknown workspace preference: {name}")
        ui = self._session.state.desktop_settings.ui
        if getattr(ui, name) != value:
            setattr(ui, name, value)
            self._schedule_workspace_save()

    @Slot(float, float, bool, bool)
    @report_ui_errors
    def rememberPlaybackView(self, volume: float, before_mute: float, muted: bool, snap: bool) -> None:
        ui = self._session.state.desktop_settings.ui
        previous = (
            ui.preview_volume, ui.preview_volume_before_mute, ui.preview_muted, ui.timeline_snap_enabled,
        )
        if previous == (volume, before_mute, muted, snap):
            return
        ui.preview_volume = volume
        ui.preview_volume_before_mute = before_mute
        ui.preview_muted = muted
        ui.timeline_snap_enabled = snap
        self._schedule_workspace_save()

    def _schedule_workspace_save(self) -> None:
        self._workspace_dirty = True
        if not self._workspace_save_timer.isActive():
            self._workspace_save_timer.start()

    @Slot()
    def prepareProjectUnbind(self) -> None:
        self.workspaceLeaving.emit()
        self.flushWorkspaceState()

    @Slot()
    @report_ui_errors
    def flushWorkspaceState(self) -> None:
        self._workspace_save_timer.stop()
        if self._workspace_dirty:
            self._session.settings_persistence.commit_workspace(self._session.state.desktop_settings)
            self._workspace_dirty = False

    @Slot(float)
    @report_ui_errors
    def setPreviewPlaybackRate(self, rate: float) -> None:
        if rate == self._session.state.desktop_settings.ui.preview_playback_rate:
            return
        candidate = self._session.state.desktop_settings.model_copy(deep=True)
        candidate.ui.preview_playback_rate = rate
        self._session.settings_persistence.commit(candidate)

    @Slot(int, int, bool)
    @report_ui_errors
    def saveWindowState(self, width: int, height: int, maximized: bool) -> None:
        candidate = self._session.state.desktop_settings.model_copy(deep=True)
        candidate.ui.window_width = max(1, int(width))
        candidate.ui.window_height = max(1, int(height))
        candidate.ui.window_maximized = bool(maximized)
        self._session.settings_persistence.commit(candidate)

    @Slot(str)
    @report_ui_errors
    def setWorkspaceLayoutPreset(self, preset: str) -> None:
        if preset not in {"standard", "media", "vertical"}:
            raise ValueError(f"未知工作区布局：{preset}")
        selected_preset = cast(WorkspaceLayoutPreset, preset)
        candidate = self._session.state.desktop_settings.model_copy(deep=True)
        candidate.ui.workspace_layout_preset = selected_preset
        self._session.settings_persistence.commit(candidate)

    @Slot(str, int, int, int, bool, bool, bool)
    @Slot(str, int, int, int, bool, bool, bool, str)
    @report_ui_errors
    def saveWorkspaceLayout(
        self,
        preset: str,
        left: int,
        inspector: int,
        timeline: int,
        tool_visible: bool,
        inspector_visible: bool,
        timeline_visible: bool,
        maximized: str = "",
    ) -> None:
        if preset not in {"standard", "media", "vertical"}:
            raise ValueError(f"未知工作区布局：{preset}")
        selected_preset = cast(WorkspaceLayoutPreset, preset)
        candidate = self._session.state.desktop_settings.model_copy(deep=True)
        candidate.ui.workspace_layout_preset = selected_preset
        layout = getattr(candidate.ui.workspace_layouts, selected_preset)
        layout.left_panel_width = max(340, min(680, int(left)))
        layout.inspector_panel_width = max(300, min(560, int(inspector)))
        layout.timeline_height = max(210, min(640, int(timeline)))
        layout.tool_panel_visible = bool(tool_visible)
        layout.inspector_panel_visible = bool(inspector_visible)
        layout.timeline_visible = bool(timeline_visible)
        layout.maximized_panel = maximized
        self._session.settings_persistence.commit(candidate)

    @Slot(bool)
    @report_ui_errors
    def setWorkspaceTourCompleted(self, completed: bool) -> None:
        candidate = self._session.state.desktop_settings.model_copy(deep=True)
        candidate.ui.workspace_tour_completed = bool(completed)
        self._session.settings_persistence.commit(candidate)

    @Slot(str)
    @report_ui_errors
    def setAssetViewMode(self, mode: str) -> None:
        if mode not in {"list", "thumbnails", "large_thumbnails"}:
            self._session.updates.report_error(f"未知素材视图模式：{mode}")
            return
        selected_mode = cast(AssetViewMode, mode)
        candidate = self._session.state.desktop_settings.model_copy(deep=True)
        candidate.ui.asset_view_mode = selected_mode
        self._session.settings_persistence.commit(candidate)
