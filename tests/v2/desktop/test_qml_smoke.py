from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import threading
import time
import wave
from ctypes import create_unicode_buffer
from functools import partial
from http.server import BaseHTTPRequestHandler, SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Q_ARG, QCoreApplication, QEvent, QMetaObject, QObject, QPoint, QPointF, Qt, QUrl
from PySide6.QtGui import (
    QColor,
    QDesktopServices,
    QFontDatabase,
    QGuiApplication,
    QImage,
    QWheelEvent,
    QWindow,
)
from PySide6.QtQuick import QQuickItem
from PySide6.QtTest import QSignalSpy, QTest

from mediaflow.application.task_service import TaskContext, TaskStopped
from mediaflow.composition import EditorApplication
from mediaflow.desktop.app import configure_application_font, create_engine
from mediaflow.desktop.presentation_catalogs import (
    WORKSPACE_MODES,
    WORKSPACE_NAVIGATION_MODE_KEYS,
)
from mediaflow.domain.edit_comparison import CutFrameRange
from mediaflow.domain.enums import AssetKind, TaskKind, TaskStatus, TrackKind, VisualEffectKind
from mediaflow.domain.product_identity import PRODUCT_NAME
from mediaflow.domain.project import ProjectProfile
from mediaflow.domain.settings import AsrSettings
from mediaflow.domain.subtitles import SubtitleDocument, SubtitleSegment
from mediaflow.domain.task_commands import (
    AnalyzeDownloadCommand,
    ExportSequenceCommand,
    TranscribeSequenceCommand,
)
from mediaflow.infrastructure.runtime_context import RuntimeContext
from mediaflow.infrastructure.settings_repository import (
    DesktopSettingsRepository,
    ServiceSettingsRepository,
)
from mediaflow.infrastructure.ytdlp_service import YtDlpDownloadService
from mediaflow.service.client import EditorServiceRpcError, call_sync
from tests.v2.desktop_application_adapter import DesktopPresentationApplication
from tests.v2.real_media import generate_real_media


class _OpenAITranslationFixtureHandler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:
        content_length = int(self.headers.get("Content-Length", "0"))
        request = json.loads(self.rfile.read(content_length))
        user_payload = json.loads(request["messages"][-1]["content"])
        translated = {
            "segments": [
                {"id": segment["id"], "text": "叠加在音频波形上的字幕"}
                for segment in user_payload["segments"]
            ]
        }
        response = json.dumps(
            {
                "id": "chatcmpl-mediaflow-fixture",
                "object": "chat.completion",
                "created": 1,
                "model": "fixture-model",
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": json.dumps(translated, ensure_ascii=False),
                        },
                        "finish_reason": "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": 1,
                    "completion_tokens": 1,
                    "total_tokens": 2,
                },
            },
            ensure_ascii=False,
        ).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(response)))
        self.end_headers()
        self.wfile.write(response)

    def log_message(self, _format: str, *args: object) -> None:
        return


def _windows_environment(name: str) -> str | None:
    if os.name != "nt":
        return os.environ.get(name)
    from ctypes import WinDLL

    buffer = create_unicode_buffer(32768)
    length = WinDLL("kernel32", use_last_error=True).GetEnvironmentVariableW(
        name,
        buffer,
        len(buffer),
    )
    return buffer.value if length else None


def _windows_dll_directory() -> str | None:
    if os.name != "nt":
        return None
    from ctypes import WinDLL

    buffer = create_unicode_buffer(32768)
    length = WinDLL("kernel32", use_last_error=True).GetDllDirectoryW(len(buffer), buffer)
    return buffer.value if length else None


def _visual_items(root: QQuickItem):
    for child in root.childItems():
        yield child
        yield from _visual_items(child)


def _process_until(predicate, *, timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        QCoreApplication.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    return bool(predicate())


def _resources_ready(controllers, predicate, *, timeout: float = 10.0) -> bool:
    return _process_until(
        lambda: (
            controllers.session.state.requests.media_resources_future is not None
            and controllers.session.state.requests.media_resources_future.done()
            and controllers.session.state.requests.media_resources_applied_id
            == controllers.session.state.requests.media_resources_id
            and predicate()
        ),
        timeout=timeout,
    )


def _write_test_lut_catalog(root: Path) -> Path:
    cube = root / "ui-invert.cube"
    cube.write_text(
        """TITLE "UI invert"
LUT_3D_SIZE 2
1 1 1
0 1 1
1 0 1
0 0 1
1 1 0
0 1 0
1 0 0
0 0 0
""",
        encoding="utf-8",
    )
    payload = cube.read_bytes()
    catalog = root / "catalog.json"
    catalog.write_text(
        json.dumps(
            {
                "protocol": "visual-multimedia-media-resource-catalog",
                "version": 1,
                "catalog_id": "qml-lut-fixture",
                "catalog_version": "1.0.0",
                "name": "QML LUT fixture",
                "description": "Real desktop resource adoption fixture.",
                "items": [
                    {
                        "id": "ui-invert",
                        "resource_version": "1.0.0",
                        "category": "lut",
                        "name": "UI 反相 LUT",
                        "description": "用于证明资源面板到片段效果链的真实采用。",
                        "provider": "MediaFlow tests",
                        "tags": ["ui", "invert"],
                        "capabilities": ["clip-effect", "cube-lut"],
                        "featured_rank": 0,
                        "preview": {"type": "none", "path": "", "mime_type": ""},
                        "rights": {
                            "status": "not-required",
                            "license": "test fixture",
                            "attribution": "",
                            "terms_url": "",
                        },
                        "origin": {
                            "type": "builtin",
                            "library_id": None,
                            "library_version": None,
                            "item_id": None,
                            "content_sha256": None,
                        },
                        "adoption": {
                            "type": "media-file",
                            "file": cube.name,
                            "sha256": hashlib.sha256(payload).hexdigest(),
                            "bytes": len(payload),
                            "mime_type": "application/x-cube-lut",
                            "media_type": "lut",
                            "placement": "clip-effect",
                        },
                    }
                ],
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    return catalog


@pytest.mark.integration
def test_service_backed_preview_request_reaches_qml_projection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = QGuiApplication.instance() or QGuiApplication([])
    QCoreApplication.setApplicationName(PRODUCT_NAME)
    configure_application_font(app)
    engine, controllers = create_engine(app)
    try:
        controllers.workspace_project.createProject(
            QUrl.fromLocalFile(str(tmp_path)).toString(),
            "Preview service chain",
        )
        source = tmp_path / "preview-source.mp4"
        generate_real_media(source, RuntimeContext.discover().paths, width=320, height=180)
        project = controllers.session.state.binding.current
        assert project is not None
        asset = project.import_external_asset(source)
        project.adopt_main_profile_from_video(asset.id)
        document = project.get_project()
        timeline = project.timeline(document.main_sequence_id)
        track = timeline.add_track(TrackKind.VIDEO)
        asset = project.get_asset(asset.id)
        timeline.add_clip(
            track_id=track.id,
            asset_id=asset.id,
            timeline_start=0,
            source_in=0,
            duration=asset.metadata.duration_frames,
        )
        controllers.session.state.binding.timeline = timeline
        controllers.session.projectors.timeline.refresh_timeline()

        assert _process_until(
            lambda: controllers.session.state.requests.preview_id > 0,
            timeout=5,
        )
        assert _process_until(
            lambda: bool(controllers.workspace.previewGraphPath),
            timeout=20,
        ), repr(controllers.session.state.requests.preview_future)
        assert Path(controllers.workspace.previewGraphPath).is_file()
    finally:
        controllers.shutdown()
        engine.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        QCoreApplication.processEvents()


def test_video_fullscreen_button_preserves_playback_and_restores_editor_independently_of_f11(
    tmp_path: Path,
) -> None:
    app = QGuiApplication.instance() or QGuiApplication([])
    configure_application_font(app)
    engine, controllers = create_engine(app)
    try:
        controllers.workspace_project.createProject(str(tmp_path), "Video fullscreen")
        project = controllers.session.state.binding.require_current()
        source = tmp_path / "fullscreen.mp4"
        subprocess.run(
            [str(RuntimeContext.discover().paths.ffmpeg), "-hide_banner", "-v", "error",
             "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=25:duration=12",
             "-an", "-c:v", "libx264", "-preset", "ultrafast", "-crf", "32", str(source)],
            check=True, capture_output=True, timeout=30,
        )
        asset = project.import_external_asset(source)
        project.adopt_main_profile_from_video(asset.id)
        timeline = project.timeline(project.get_project().main_sequence_id)
        track = timeline.add_track(TrackKind.VIDEO)
        timeline.add_clip(
            track_id=track.id, asset_id=asset.id, timeline_start=0, source_in=0, duration=300,
        )
        controllers.session.state.binding.timeline = timeline
        controllers.session.projectors.timeline.refresh_timeline()
        controllers.session.updates.commit(project=True, history=True)
        window = engine.rootObjects()[0]
        viewport = window.findChild(QQuickItem, "previewViewport")
        assert viewport is not None
        assert _process_until(lambda: viewport.property("playbackReady"), timeout=25)
        window.showNormal()
        QCoreApplication.processEvents()
        original_parent = viewport.parentItem()
        normal_visibility = window.visibility()
        button = window.findChild(QQuickItem, "previewFullscreenButton")
        player = window.findChild(QObject, "previewPlayer")
        surface = window.findChild(QQuickItem, "previewSurface")
        bar = window.findChild(QQuickItem, "previewControlBar")
        layer = window.findChild(QQuickItem, "videoFullscreenLayer")
        assert button is not None and player is not None and surface is not None
        assert bar is not None and layer is not None
        assert button.property("toolTipText") == "视频全屏"
        viewport.setProperty("playbackRate", 1.5)
        viewport.setProperty("viewportZoom", 1.6)
        viewport.setProperty("viewportPanX", 18)
        viewport.setProperty("viewportPanY", -12)
        player.seek(25)
        assert _process_until(lambda: player.property("position") == 25)
        player.play()
        assert _process_until(lambda: player.property("playing") and player.property("position") > 30)
        position_before = player.property("position")
        graph_before = player.property("source")
        assert QMetaObject.invokeMethod(button, "click")
        assert _process_until(
            lambda: viewport.property("videoFullscreen") and window.visibility() == QWindow.FullScreen
            and abs(viewport.width() - window.width()) < 1,
        )
        assert viewport.parentItem() is layer
        assert layer.parentItem() is window.property("contentItem")
        assert viewport.mapToScene(QPointF(0, 0)) == QPointF(0, 0)
        assert abs(viewport.height() - window.height()) < 1
        assert surface.scale() == 1
        assert abs(surface.width() - min(window.width(), window.height() * 16 / 9)) < 1
        assert player is window.findChild(QObject, "previewPlayer")
        assert len(window.findChildren(QObject, "previewPlayer")) == 1
        assert player.property("source") == graph_before
        assert player.property("playbackRate") == 1.5
        assert _process_until(lambda: player.property("position") > position_before + 4)
        assert player.property("playing")
        assert button.property("toolTipText") == "退出视频全屏 (Esc)"
        QTest.mouseMove(window, QPoint(window.width() // 2, window.height() // 2), delay=20)
        assert _process_until(lambda: not bar.isVisible(), timeout=4), {
            "keepVisible": bar.property("keepVisible"),
            "pointer": viewport.property("fullscreenPointerPosition"),
        }
        image = window.grabWindow()
        assert not image.isNull()
        visual_qa_directory = os.environ.get("MEDIAFLOW_VISUAL_QA_DIR", "").strip()
        if visual_qa_directory:
            assert image.save(str(Path(visual_qa_directory) / "video-fullscreen.png"))
        QTest.mouseMove(window, QPoint(window.width() // 2 + 20, window.height() // 2), delay=20)
        assert _process_until(bar.isVisible)
        QTest.keyClick(window, Qt.Key_Space)
        assert _process_until(lambda: not player.property("playing"))
        paused_position = player.property("position")
        QTest.keyClick(window, Qt.Key_Escape)
        assert _process_until(lambda: not viewport.property("videoFullscreen"))
        assert viewport.parentItem() is original_parent
        assert window.visibility() == normal_visibility
        assert player.property("position") == paused_position
        assert viewport.property("viewportZoom") == 1.6
        assert viewport.property("viewportPanX") == 18
        assert viewport.property("viewportPanY") == -12
        assert bar.isVisible()

        # F11 still expands the whole editor, and video fullscreen restores it.
        QTest.keyClick(window, Qt.Key_F11)
        assert _process_until(lambda: window.visibility() == QWindow.FullScreen)
        assert not viewport.property("videoFullscreen")
        assert viewport.parentItem() is original_parent
        assert viewport.width() < window.width()
        assert QMetaObject.invokeMethod(button, "click")
        assert _process_until(lambda: viewport.property("videoFullscreen"))
        QTest.keyClick(window, Qt.Key_Escape)
        assert _process_until(lambda: not viewport.property("videoFullscreen"))
        assert window.visibility() == QWindow.FullScreen
        QTest.keyClick(window, Qt.Key_F11)
        assert _process_until(lambda: window.visibility() == normal_visibility)

        window.showMaximized()
        assert _process_until(lambda: window.visibility() == QWindow.Maximized)
        assert QMetaObject.invokeMethod(button, "click")
        assert _process_until(lambda: viewport.property("videoFullscreen"))
        assert QMetaObject.invokeMethod(button, "click")
        assert _process_until(lambda: not viewport.property("videoFullscreen"))
        assert window.visibility() == QWindow.Maximized
        assert QMetaObject.invokeMethod(button, "click")
        assert _process_until(lambda: viewport.property("videoFullscreen"))
        controllers.workspace_project.closeProject()
        assert _process_until(lambda: not controllers.workspace.hasProject)
        assert _process_until(lambda: window.visibility() == QWindow.Maximized)
    finally:
        controllers.shutdown()
        engine.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        QCoreApplication.processEvents()


def test_preview_shows_loading_and_time_toggles_on_picture_click_and_remembers_speed(
    tmp_path: Path,
) -> None:
    app = QGuiApplication.instance() or QGuiApplication([])
    configure_application_font(app)
    engine, controllers = create_engine(app)
    project_dir = None
    try:
        controllers.workspace_settings.setPreviewPlaybackRate(1.75)
        controllers.workspace_project.createProject(str(tmp_path), "Preview controls")
        project = controllers.session.state.binding.require_current()
        project_dir = project.project_dir
        source = tmp_path / "source.mp4"
        generate_real_media(source, RuntimeContext.discover().paths, width=320, height=180)
        asset = project.import_external_asset(source)
        project.adopt_main_profile_from_video(asset.id)
        sequence_id = project.get_project().main_sequence_id
        timeline = project.timeline(sequence_id)
        track = timeline.add_track(TrackKind.VIDEO)
        clips = [timeline.add_clip(
            track_id=track.id, asset_id=asset.id, timeline_start=frame, source_in=0, duration=25,
        ) for frame in (0, 25, 50)]
        controllers.session.state.binding.timeline = timeline
        controllers.session.projectors.timeline.refresh_timeline()
        controllers.session.updates.commit(project=True, history=True)
        window = engine.rootObjects()[0]
        window.setWidth(1600)
        window.setHeight(1000)
        viewport = window.findChild(QQuickItem, "previewViewport")
        play = window.findChild(QQuickItem, "previewPlayButton")
        counter = window.findChild(QQuickItem, "previewTimeDisplay")
        rate = window.findChild(QQuickItem, "previewPlaybackRate")
        assert viewport is not None and play is not None and counter is not None and rate is not None
        assert _process_until(lambda: controllers.workspace.previewStatus == "preparing")
        assert viewport.property("loading")
        assert window.findChild(QQuickItem, "previewLoadingIndicator").isVisible()
        assert not play.isEnabled()
        assert counter.property("text") == "00:00:00 / 00:00:03"
        assert _process_until(lambda: viewport.property("playbackReady"), timeout=25)
        assert play.isEnabled()
        assert not viewport.property("loading")
        assert viewport.property("playbackRate") == 1.75
        assert rate.property("currentText") == "1.75×"
        player = window.findChild(QObject, "previewPlayer")
        player.seek(40)
        assert _process_until(lambda: viewport.property("position") == 40)
        assert counter.property("text") == "00:00:01 / 00:00:03"

        rate.setProperty("currentIndex", 4)  # Select 2× through the same signal as the popup.
        rate.activated.emit(4)
        assert _process_until(lambda: viewport.property("playbackRate") == 2.0)
        assert DesktopSettingsRepository().load().ui.preview_playback_rate == 2.0
        player.seek(0)
        assert _process_until(lambda: viewport.property("position") == 0)
        surface = window.findChild(QQuickItem, "previewSurface")
        center = surface.mapToScene(QPointF(surface.width() / 2, surface.height() / 2))
        point = QPoint(round(center.x()), round(center.y()))
        QTest.mouseClick(window, Qt.LeftButton, Qt.NoModifier, point, delay=20)
        assert _process_until(lambda: viewport.property("playing") and viewport.property("position") >= 3)
        QTest.mouseClick(window, Qt.LeftButton, Qt.NoModifier, point, delay=20)
        assert _process_until(lambda: not viewport.property("playing"))

        # View changes are remembered independently of video content edits.
        workspace = window.findChild(QQuickItem, "workspace")
        timeline_view = workspace.property("tourTimelinePanel")
        memory = window.findChild(QQuickItem, "workspaceMemory")
        assert _process_until(lambda: memory.property("ready"))
        viewport.setProperty("previewVolume", .35)
        viewport.setProperty("previewVolumeBeforeMute", .35)
        viewport.setProperty("previewMuted", True)
        viewport.setProperty("viewportZoom", 1.6)
        viewport.setProperty("viewportPanX", 18)
        viewport.setProperty("viewportPanY", -12)
        timeline_view.setProperty("snapEnabled", False)
        timeline_view.setProperty("pixelsPerFrame", 9)
        workspace.setProperty("activeMode", "transcript")
        controllers.timeline_view.selectClip(clips[0].id)
        player.seek(40)
        assert _process_until(lambda: viewport.property("position") == 40)
        assert _process_until(lambda: memory.property("ready"))
        assert _process_until(
            lambda: bool(DesktopSettingsRepository().load().ui.project_workspaces), timeout=3,
        )
        saved = controllers.workspace_settings.projectViewState(str(project_dir))
        assert saved["sequences"][sequence_id]["playhead_frame"] == 40

        # Picture transforms are durable as soon as their editing command returns.
        controllers.timeline_clips.setClipTransform(clips[0].id, 4, 6, .9, .9, 0, 0, 0, 0, 0, .8)
        assert project.load_timeline(sequence_id).clips[0].transform.x == 4
        workspace.setProperty("activeMode", "export")
        assert _process_until(lambda: window.findChild(QQuickItem, "exportQualityValue") is not None)
        assert _process_until(lambda: window.findChild(QQuickItem, "exportPanel").property("presetReady"))
        quality = window.findChild(QQuickItem, "exportQualityValue")
        quality.setProperty("value", 23)
        assert _process_until(
            lambda: project.get_sequence(sequence_id).export_preset is not None
            and project.get_sequence(sequence_id).export_preset.quality_value == 23,
        ), repr({"options": window.findChild(QQuickItem, "exportPanel").property("previewOptions"),
                 "errors": controllers.workspace.recentErrors})
        workspace.setProperty("activeMode", "transcript")
    finally:
        controllers.shutdown()
        engine.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        QCoreApplication.processEvents()

    assert project_dir is not None
    # Recreate the desktop and reopen its saved project without pressing Save.
    engine, controllers = create_engine(app)
    try:
        controllers.workspace_project.openProject(str(project_dir))
        assert _process_until(lambda: controllers.workspace.hasProject)
        window = engine.rootObjects()[0]
        viewport = window.findChild(QQuickItem, "previewViewport")
        assert _process_until(lambda: viewport.property("playbackReady"), timeout=25)
        assert viewport.property("playbackRate") == 2.0
        assert window.findChild(QQuickItem, "previewPlaybackRate").property("currentText") == "2×"
        state = controllers.session.state.binding.require_current().load_timeline(sequence_id)
        assert state.clips[0].transform.x == 4
        assert state.clips[0].transform.opacity == .8
        assert _process_until(lambda: viewport.property("position") == 40)
        assert viewport.property("previewVolume") == .35
        assert viewport.property("previewMuted")
        assert viewport.property("viewportZoom") == 1.6
        assert viewport.property("viewportPanX") == 18
        assert viewport.property("viewportPanY") == -12
        timeline_view = window.findChild(QQuickItem, "workspace").property("tourTimelinePanel")
        assert not timeline_view.property("snapEnabled")
        assert timeline_view.property("pixelsPerFrame") == 9
        assert window.findChild(QQuickItem, "workspace").property("activeMode") == "transcript"
        assert controllers.timeline_view.selectedClipIds == [clips[0].id]
        assert state.sequence.export_preset.quality_value == 23
        window.findChild(QQuickItem, "workspace").setProperty("activeMode", "export")
        assert _process_until(
            lambda: window.findChild(QQuickItem, "exportQualityValue") is not None
            and window.findChild(QQuickItem, "exportQualityValue").property("value") == 23,
        )
    finally:
        controllers.shutdown()
        engine.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        QCoreApplication.processEvents()


def test_workspace_restores_source_monitor_sequence_search_tabs_and_scrolling_after_project_close(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source.mp4"
    generate_real_media(source, RuntimeContext.discover().paths, width=320, height=180)
    project_dir = tmp_path / "View memory"
    with EditorApplication().create_project(
        project_dir, "View memory", ProjectProfile(width=320, height=180, fps_numerator=25),
    ) as project:
        asset = project.import_external_asset(source)
        sequence_id = project.get_project().main_sequence_id
        timeline = project.timeline(sequence_id)
        video = timeline.add_track(TrackKind.VIDEO)
        for start in range(0, 250, 25):
            timeline.add_clip(
                track_id=video.id, asset_id=asset.id, timeline_start=start, source_in=0, duration=25,
            )
        for _ in range(7):
            timeline.add_track(TrackKind.VIDEO)
        captions = timeline.add_track(TrackKind.SUBTITLE)
        document = SubtitleDocument(project_id=project.get_project().id, asset_id=asset.id, language="zh-CN")
        project._repository.subtitles.create_subtitle_document(document, [
            SubtitleSegment(document_id=document.id, start_frame=0, end_frame=20, text="Saved caption"),
        ])
        project.place_subtitle_document(document.id, captions.id, follow_clips=True)
        before = project.apply_timeline_cuts(sequence_id, [CutFrameRange(start_frame=0, end_frame=5)])

    app = QGuiApplication.instance() or QGuiApplication([])
    configure_application_font(app)
    engine, controllers = create_engine(app)
    try:
        controllers.workspace_project.openProject(str(project_dir))
        controllers.workspace_sequence.selectSequence(before.id)
        window = engine.rootObjects()[0]
        window.setWidth(1600)
        window.setHeight(1000)
        workspace = window.findChild(QQuickItem, "workspace")
        panel = workspace.property("tourPreviewPanel")
        timeline = workspace.property("tourTimelinePanel")
        viewport = window.findChild(QQuickItem, "previewViewport")
        player = window.findChild(QObject, "previewPlayer")
        memory = window.findChild(QQuickItem, "workspaceMemory")
        assert _process_until(
            lambda: viewport.property("playbackReady") and memory.property("ready"), timeout=30,
        )
        player.seek(90)
        assert _process_until(lambda: viewport.property("position") == 90)
        timeline.setProperty("pixelsPerFrame", 12)
        scroll = window.findChild(QQuickItem, "timelineScroll")
        assert _process_until(lambda: scroll.property("contentWidth") > scroll.width() + 160)
        scroll.setProperty("contentX", 140)
        scroll.setProperty("contentY", 100)
        controllers.media.selectAsset(asset.id)
        controllers.media.setAssetSearchText("source")
        controllers.subtitle_view.selectSubtitleDocument(document.id)
        workspace.setProperty("activeMode", "transcript")
        assert _process_until(lambda: window.findChild(QQuickItem, "transcriptWorkspaceTabs") is not None)
        assert _process_until(
            lambda: window.findChild(QQuickItem, "transcriptWorkspace").property("preferencesReady")
            and window.findChild(QQuickItem, "subtitlePanel").property("preferencesReady")
        )
        window.findChild(QQuickItem, "transcriptWorkspaceTabs").setProperty("currentIndex", 1)
        window.findChild(QQuickItem, "subtitleEditorTabs").setProperty("currentIndex", 1)
        assert controllers.workspace_settings.panelViewPreferences()["transcript_section"] == 1
        assert controllers.workspace_settings.panelViewPreferences()["subtitle_edit_mode"] == 1
        controllers.media.openSourceMonitor(asset.id)
        controllers.media.setSourceInFrame(3)
        controllers.media.setSourceOutFrame(19)
        assert QMetaObject.invokeMethod(panel, "openSource", Q_ARG("QVariant", 8))
        assert _process_until(lambda: viewport.property("playbackReady")
                              and viewport.property("duration") == 25 and viewport.property("position") == 8)
        assert controllers.workspace_settings.panelViewPreferences()["transcript_section"] == 1
        assert controllers.workspace_settings.panelViewPreferences()["subtitle_edit_mode"] == 1
        controllers.workspace_project.closeProject()
        assert _process_until(lambda: not controllers.workspace.hasProject)
        assert controllers.workspace_settings.panelViewPreferences()["transcript_section"] == 1
        assert controllers.workspace_settings.panelViewPreferences()["subtitle_edit_mode"] == 1
        saved = controllers.workspace_settings.projectViewState(str(project_dir))
        sequence_view = saved["sequences"][before.id]
        assert saved["active_sequence_id"] == before.id
        assert saved["asset_search"] == "source"
        assert sequence_view["playhead_frame"] == 90
        assert sequence_view["source_frame"] == 8
        assert sequence_view["source_in"] == 3 and sequence_view["source_out"] == 20
        assert sequence_view["timeline_scroll_x"] == 140
        assert sequence_view["timeline_scroll_y"] == 100
        assert _process_until(lambda: controllers.workspace.actionCapabilities["canOpenProject"])
        controllers.workspace_project.openProject(str(project_dir))
        assert _process_until(lambda: controllers.workspace.activeSequenceId == before.id)
        workspace = window.findChild(QQuickItem, "pageLoader").property("item")
        viewport = workspace.findChild(QQuickItem, "previewViewport")
        assert _process_until(
            lambda: viewport.property("playbackReady") and viewport.property("position") == 8,
        ), repr({"mode": workspace.property("previewMode"), "position": viewport.property("position"),
                 "duration": viewport.property("duration"), "source": controllers.media.sourceMonitorData,
                 "errors": controllers.workspace.recentErrors})
        assert workspace.property("previewMode") == "source"
        assert workspace.property("activeMode") == "transcript"
        assert controllers.media.assetSearchText == "source"
        assert controllers.media.selectedAssetId == asset.id
        assert controllers.subtitle_view.selectedDocumentId == document.id
        assert workspace.findChild(QQuickItem, "transcriptWorkspaceTabs").property("currentIndex") == 1
        assert workspace.findChild(QQuickItem, "subtitleEditorTabs").property("currentIndex") == 1
        scroll = workspace.findChild(QQuickItem, "timelineScroll")
        assert scroll.property("contentX") == 140
        assert scroll.property("contentY") == 100
        controllers.workspace_sequence.selectSequence(sequence_id)
        assert _process_until(
            lambda: viewport.property("playbackReady") and viewport.property("duration") == 245,
        )
        controllers.workspace_sequence.toggleEditComparison(40)
        assert _process_until(lambda: controllers.workspace.activeSequenceId == before.id
                              and viewport.property("playbackReady") and viewport.property("position") == 45)
        assert workspace.property("previewMode") == "program"
    finally:
        controllers.shutdown()
        engine.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        QCoreApplication.processEvents()


def test_resource_library_panel_adopts_a_real_lut_into_the_selected_clip(
    tmp_path: Path,
) -> None:
    catalog = _write_test_lut_catalog(tmp_path)
    settings_repository = ServiceSettingsRepository()
    settings = settings_repository.load()
    settings.resource_library.catalog_paths = [str(catalog)]
    settings_repository.save(settings)
    app = QGuiApplication.instance() or QGuiApplication([])
    configure_application_font(app)
    engine, controllers = create_engine(
        app,
        DesktopPresentationApplication(EditorApplication()),
    )
    try:
        controllers.workspace_project.createProject(
            QUrl.fromLocalFile(str(tmp_path)).toString(),
            "Resource adoption",
        )
        source = tmp_path / "resource-source.mp4"
        generate_real_media(source, RuntimeContext.discover().paths, width=320, height=180)
        project = controllers.session.state.binding.require_current()
        timeline = controllers.session.state.binding.require_timeline()
        asset = project.import_external_asset(source)
        project.adopt_main_profile_from_video(asset.id)
        track = timeline.add_track(TrackKind.VIDEO)
        clip = timeline.add_clip(
            track_id=track.id,
            asset_id=asset.id,
            timeline_start=0,
            source_in=0,
            duration=20,
        )
        controllers.session.projectors.assets.refresh_assets()
        controllers.session.projectors.timeline.refresh_timeline()
        controllers.timeline_view.selectClip(clip.id)

        window = engine.rootObjects()[0]
        page_loader = window.findChild(QQuickItem, "pageLoader")
        assert page_loader is not None
        assert _process_until(
            lambda: page_loader.property("item") is not None
            and page_loader.property("item").objectName() == "workspace"
        )
        workspace = page_loader.property("item")
        workspace.setProperty("activeMode", "resources")
        assert _process_until(
            lambda: workspace.findChild(QQuickItem, "resourceLibraryPanel") is not None
            and workspace.findChild(QQuickItem, "resourceLibraryPanel").isVisible()
        )

        resource_panel = workspace.findChild(QQuickItem, "resourceLibraryPanel")
        assert resource_panel is not None
        resource_panel.setProperty("selectedCategory", "lut")
        controllers.resources.refresh("lut", "")
        assert _resources_ready(controllers, lambda: controllers.resources.resultCount == 1)
        assert controllers.resources.sourceErrors == []
        assert controllers.resources.resultCount == 1
        row = controllers.resources.resourcesModel.get(0)
        assert row["name"] == "UI 反相 LUT"
        assert row["canAdopt"] is True
        controllers.resources.adoptResource(row["resourceKey"], 0, 3.0, True)

        stored_clip = next(item for item in timeline.state.clips if item.id == clip.id)
        assert len(stored_clip.visual_effects) == 1
        effect = stored_clip.visual_effects[0]
        assert effect.kind.value == "lut_3d"
        assert effect.resource_asset_id
        lut_asset = project.get_asset(effect.resource_asset_id)
        assert lut_asset.kind == AssetKind.LUT
        assert lut_asset.managed is True
        assert _process_until(lambda: controllers.workspace.statusMessage == "LUT 已从资源库添加")
        resource_list = workspace.findChild(QQuickItem, "resourceLibraryList")
        assert resource_list is not None and resource_list.property("count") == 1
    finally:
        controllers.shutdown()
        engine.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        QCoreApplication.processEvents()


def test_native_keyframe_editor_updates_transform_and_effect_project_truth(
    tmp_path: Path,
) -> None:
    app = QGuiApplication.instance() or QGuiApplication([])
    configure_application_font(app)
    engine, controllers = create_engine(
        app,
        DesktopPresentationApplication(EditorApplication()),
    )
    try:
        controllers.workspace_project.createProject(
            QUrl.fromLocalFile(str(tmp_path)).toString(),
            "Native keyframes",
        )
        source = tmp_path / "keyframe-source.mp4"
        generate_real_media(source, RuntimeContext.discover().paths, width=320, height=180)
        project = controllers.session.state.binding.require_current()
        timeline = controllers.session.state.binding.require_timeline()
        asset = project.import_external_asset(source)
        project.adopt_main_profile_from_video(asset.id)
        track = timeline.add_track(TrackKind.VIDEO)
        clip = timeline.add_clip(
            track_id=track.id,
            asset_id=asset.id,
            timeline_start=0,
            source_in=0,
            duration=25,
        )
        effect = timeline.add_clip_visual_effect(clip.id, VisualEffectKind.GAUSSIAN_BLUR)
        controllers.session.projectors.timeline.refresh_timeline()
        controllers.timeline_view.selectClip(clip.id)

        window = engine.rootObjects()[0]
        page_loader = window.findChild(QQuickItem, "pageLoader")
        assert page_loader is not None
        assert _process_until(
            lambda: page_loader.property("item") is not None
            and page_loader.property("item").objectName() == "workspace"
        )
        workspace = page_loader.property("item")
        assert _process_until(
            lambda: workspace.findChild(QQuickItem, "nativeKeyframeEditor") is not None
        )
        keyframe_panel = workspace.findChild(QQuickItem, "nativeKeyframeEditor")
        curve = workspace.findChild(QQuickItem, "nativeKeyframeCurveCanvas")
        assert keyframe_panel is not None and keyframe_panel.isVisible()
        assert curve is not None and curve.isVisible()

        controllers.timeline_keyframes.setTransformKeyframe(
            clip.id,
            5,
            12.0,
            4.0,
            1.2,
            1.2,
            8.0,
            0.0,
            0.0,
            0.0,
            0.0,
            0.9,
            "ease_in_out",
            0.25,
            0.1,
            0.25,
            1.0,
        )
        controllers.timeline_keyframes.setEffectParameterKeyframe(
            effect.id,
            "sigma",
            8,
            9.0,
            "hold",
            0.25,
            0.1,
            0.25,
            1.0,
        )

        stored = next(item for item in timeline.state.clips if item.id == clip.id)
        assert stored.transform_keyframes[0].timeline_offset == 5
        assert stored.transform_keyframes[0].curve.interpolation == "ease_in_out"
        assert stored.visual_effects[0].parameter_keyframes["sigma"][0].timeline_offset == 8
        assert controllers.timeline_keyframes.selectedTransformKeyframes[0]["timelineFrame"] == 5
        assert len(controllers.timeline_keyframes.selectedEffectParameterKeyframes) == 1
        controllers.timeline_keyframes.setTransformKeyframeChannel(
            clip.id,
            5,
            6,
            "x",
            20.0,
        )
        controllers.timeline_keyframes.setTransformKeyframeCurve(
            clip.id,
            6,
            0.15,
            0.25,
            0.75,
            0.85,
        )
        edited = next(item for item in timeline.state.clips if item.id == clip.id)
        assert len(edited.transform_keyframes) == 1
        assert edited.transform_keyframes[0].timeline_offset == 6
        assert (edited.transform_keyframes[0].transform.x, edited.transform_keyframes[0].transform.y) == (
            20.0,
            4.0,
        )
        assert edited.transform_keyframes[0].curve.model_dump(mode="json") == {
            "interpolation": "bezier",
            "x1": 0.15,
            "y1": 0.25,
            "x2": 0.75,
            "y2": 0.85,
        }
    finally:
        controllers.shutdown()
        engine.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        QCoreApplication.processEvents()


def test_review_panel_updates_recoverable_project_threads(tmp_path: Path) -> None:
    app = QGuiApplication.instance() or QGuiApplication([])
    configure_application_font(app)
    engine, controllers = create_engine(
        app,
        DesktopPresentationApplication(EditorApplication()),
    )
    try:
        controllers.workspace_project.createProject(
            QUrl.fromLocalFile(str(tmp_path)).toString(),
            "Review threads",
        )
        window = engine.rootObjects()[0]
        page_loader = window.findChild(QQuickItem, "pageLoader")
        assert page_loader is not None
        assert _process_until(
            lambda: page_loader.property("item") is not None
            and page_loader.property("item").objectName() == "workspace"
        )
        workspace = page_loader.property("item")
        assert _process_until(
            lambda: workspace.findChild(QQuickItem, "reviewPanel") is not None
        )
        review_panel = workspace.findChild(QQuickItem, "reviewPanel")
        review_mode = workspace.findChild(QQuickItem, "reviewModeSwitch")
        assert review_panel is not None
        assert review_mode is not None

        controllers.timeline_review.reviewMode = True
        controllers.timeline_review.addThread(
            12,
            30,
            "交付前检查",
            "blocking",
            "修正标题进入画面的节奏",
        )
        assert controllers.timeline_review.openCount == 1
        assert controllers.timeline_review.blockingOpenCount == 1
        row = controllers.timeline_review.visibleThreads[0]
        assert row["startFrame"] == 12
        assert row["endFrame"] == 30
        assert row["messages"][0]["body"] == "修正标题进入画面的节奏"

        thread_id = row["threadId"]
        controllers.timeline_review.replyThread(thread_id, "已按反馈调整，等待确认")
        controllers.timeline_review.resolveThread(thread_id)
        controllers.timeline_review.statusFilter = "resolved"
        assert controllers.timeline_review.visibleThreads[0]["status"] == "resolved"

        controllers.timeline_review.archiveThread(thread_id)
        controllers.timeline_review.statusFilter = "archived"
        assert controllers.timeline_review.visibleThreads[0]["archivedFrom"] == "resolved"
        controllers.timeline_review.restoreThread(thread_id)
        controllers.timeline_review.statusFilter = "resolved"
        assert controllers.timeline_review.visibleThreads[0]["status"] == "resolved"
    finally:
        controllers.shutdown()
        engine.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        QCoreApplication.processEvents()


def test_sequence_variant_dialog_generates_portrait_delivery_sequence(tmp_path: Path) -> None:
    app = QGuiApplication.instance() or QGuiApplication([])
    configure_application_font(app)
    engine, controllers = create_engine(
        app,
        DesktopPresentationApplication(EditorApplication()),
    )
    try:
        controllers.workspace_project.createProject(
            QUrl.fromLocalFile(str(tmp_path)).toString(),
            "Sequence variants",
        )
        source = tmp_path / "variant-source.mp4"
        generate_real_media(source, RuntimeContext.discover().paths, width=320, height=180)
        project = controllers.session.state.binding.require_current()
        timeline = controllers.session.state.binding.require_timeline()
        asset = project.import_external_asset(source)
        project.adopt_main_profile_from_video(asset.id)
        track = timeline.add_track(TrackKind.VIDEO)
        timeline.add_clip(
            track_id=track.id,
            asset_id=asset.id,
            timeline_start=0,
            source_in=0,
            duration=25,
        )
        controllers.session.projectors.timeline.refresh_timeline()

        window = engine.rootObjects()[0]
        page_loader = window.findChild(QQuickItem, "pageLoader")
        assert page_loader is not None
        assert _process_until(
            lambda: page_loader.property("item") is not None
            and page_loader.property("item").objectName() == "workspace"
        )
        workspace = page_loader.property("item")
        assert _process_until(
            lambda: workspace.findChild(QObject, "sequenceVariantDialog") is not None
        )
        assert workspace.findChild(QQuickItem, "generateSequenceVariantsButton") is not None

        source_sequence_id = timeline.state.sequence.id
        controllers.workspace_sequence.generateDeliveryVariants(
            ["portrait_9_16"],
            "center_fill",
            False,
        )
        variants = project.list_sequence_variants(source_sequence_id)
        assert len(variants) == 1
        variant = project.get_sequence(variants[0].sequence_id)
        assert (variant.profile.width, variant.profile.height) == (1080, 1920)
        assert controllers.workspace.sequencesModel.rowCount() == 2
    finally:
        controllers.shutdown()
        engine.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        QCoreApplication.processEvents()


def test_resource_library_panel_adopts_the_synced_motion_graphic(
    tmp_path: Path,
) -> None:
    catalog = (
        Path(__file__).resolve().parents[2]
        / "fixtures"
        / "media-resource-catalog-v1-production"
        / "media-resource-catalog.json"
    )
    settings_repository = ServiceSettingsRepository()
    settings = settings_repository.load()
    settings.resource_library.catalog_paths = [str(catalog)]
    settings_repository.save(settings)
    app = QGuiApplication.instance() or QGuiApplication([])
    configure_application_font(app)
    engine, controllers = create_engine(
        app,
        DesktopPresentationApplication(EditorApplication()),
    )
    try:
        controllers.workspace_project.createProject(
            QUrl.fromLocalFile(str(tmp_path)).toString(),
            "Motion graphic adoption",
        )
        controllers.resources.refresh("motion-graphic", "进度栏")

        assert _resources_ready(controllers, lambda: controllers.resources.resultCount == 1)
        assert controllers.resources.sourceErrors == []
        assert controllers.resources.resultCount == 1
        row = controllers.resources.resourcesModel.get(0)
        assert row["name"] == "分段视频进度栏"
        assert row["canAdopt"] is True
        controllers.resources.adoptResource(row["resourceKey"], 24, 3.0, True)

        project = controllers.session.state.binding.require_current()
        timeline = controllers.session.state.binding.require_timeline()
        web_assets = [asset for asset in project.list_assets() if asset.kind == AssetKind.WEB]
        assert len(web_assets) == 1
        assert len(timeline.state.clips) == 1
        clip = timeline.state.clips[0]
        assert clip.timeline_start == 0
        assert clip.duration == 1800
        assert clip.asset_id == web_assets[0].id
        assert controllers.session.state.selection.clip_ids == [clip.id]
    finally:
        controllers.shutdown()
        engine.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        QCoreApplication.processEvents()


@pytest.mark.integration
def test_resource_library_resources_survive_reopen_and_real_export(
    tmp_path: Path,
) -> None:
    catalog = (
        Path(__file__).resolve().parents[2]
        / "fixtures"
        / "media-resource-catalog-v1-production"
        / "media-resource-catalog.json"
    )
    settings_repository = ServiceSettingsRepository()
    settings = settings_repository.load()
    settings.resource_library.catalog_paths = [str(catalog)]
    settings_repository.save(settings)
    app = QGuiApplication.instance() or QGuiApplication([])
    configure_application_font(app)
    engine, controllers = create_engine(app)
    try:
        controllers.workspace_project.createProject(
            QUrl.fromLocalFile(str(tmp_path)).toString(),
            "Resource library full chain",
        )
        project_path = Path(controllers.workspace.projectPath)
        source = tmp_path / "resource-chain-source.mp4"
        generate_real_media(
            source,
            RuntimeContext.discover().paths,
            width=320,
            height=180,
        )
        project = controllers.session.state.binding.require_current()
        timeline = controllers.session.state.binding.require_timeline()
        asset = project.import_external_asset(source)
        project.adopt_main_profile_from_video(asset.id)
        track = timeline.add_track(TrackKind.VIDEO)
        left = timeline.add_clip(
            track_id=track.id,
            asset_id=asset.id,
            timeline_start=0,
            source_in=0,
            duration=25,
        )
        right = timeline.add_clip(
            track_id=track.id,
            asset_id=asset.id,
            timeline_start=25,
            source_in=0,
            duration=25,
        )
        controllers.session.projectors.assets.refresh_assets()
        controllers.session.projectors.timeline.refresh_timeline()

        controllers.timeline_view.selectClip(left.id)
        controllers.resources.refresh("transition", "")
        assert _resources_ready(
            controllers,
            lambda: any(
                controllers.resources.resourcesModel.get(index)["presetId"] == "dissolve"
                for index in range(controllers.resources.resultCount)
            ),
        )
        transition_row = next(
            controllers.resources.resourcesModel.get(index)
            for index in range(controllers.resources.resultCount)
            if controllers.resources.resourcesModel.get(index)["presetId"] == "dissolve"
        )
        controllers.resources.adoptResource(
            transition_row["resourceKey"],
            0,
            3.0,
            True,
        )
        assert len(timeline.state.transitions) == 1
        transition_id = timeline.state.transitions[0].id

        controllers.timeline_view.selectClip(left.id)
        controllers.resources.refresh("lut", "柔和电影感")
        assert _resources_ready(controllers, lambda: controllers.resources.resultCount == 1)
        lut_row = controllers.resources.resourcesModel.get(0)
        assert lut_row["previewType"] == "image"
        assert Path(QUrl(lut_row["previewUrl"]).toLocalFile()).is_file()
        controllers.resources.adoptResource(lut_row["resourceKey"], 0, 3.0, True)
        stored_left = next(item for item in timeline.state.clips if item.id == left.id)
        assert any(effect.kind.value == "lut_3d" for effect in stored_left.visual_effects)

        controllers.resources.refresh("motion-graphic", "确定性文字动效库")
        assert _resources_ready(controllers, lambda: controllers.resources.resultCount == 1)
        motion_row = controllers.resources.resourcesModel.get(0)
        assert motion_row["previewType"] == "image"
        controllers.resources.adoptResource(motion_row["resourceKey"], 50, 3.0, True)
        assert any(item.kind == AssetKind.WEB for item in project.list_assets())

        collection_values = {item["value"] for item in controllers.resources.collectionOptions}
        assert {"favorites", "featured", "tag:audio"}.issubset(collection_values)
        assert any(item["value"] == "audio-effect" for item in controllers.resources.categoryOptions)
        controllers.resources.refresh("", "", "featured")
        assert _resources_ready(controllers, lambda: controllers.resources.resultCount > 0)
        assert all(
            controllers.resources.resourcesModel.get(index)["featuredRank"] >= 0
            for index in range(controllers.resources.resultCount)
        )
        controllers.resources.refresh("", "", "tag:audio")
        assert _resources_ready(controllers, lambda: controllers.resources.resultCount >= 3)
        assert all(
            "audio" in controllers.resources.resourcesModel.get(index)["tags"]
            for index in range(controllers.resources.resultCount)
        )

        controllers.resources.refresh("sound-effect", "柔和确认音")
        assert _resources_ready(controllers, lambda: controllers.resources.resultCount == 1)
        sound_row = controllers.resources.resourcesModel.get(0)
        assert sound_row["previewType"] == "audio"
        assert Path(QUrl(sound_row["previewUrl"]).toLocalFile()).is_file()
        controllers.resources.toggleFavorite(sound_row["resourceKey"])
        controllers.resources.refresh("", "", "favorites")
        assert _resources_ready(controllers, lambda: controllers.resources.resultCount == 1)
        assert controllers.resources.resourcesModel.get(0)["resourceKey"] == sound_row["resourceKey"]
        controllers.resources.refresh("sound-effect", "柔和确认音")
        assert _resources_ready(controllers, lambda: controllers.resources.resultCount == 1)
        controllers.resources.adoptResource(
            sound_row["resourceKey"],
            10,
            3.0,
            True,
        )
        assert _process_until(
            lambda: any(item.kind == AssetKind.AUDIO for item in project.list_assets()),
            timeout=30,
        )
        assert _process_until(
            lambda: any(
                clip.track_id in {item.id for item in timeline.state.tracks if item.kind == TrackKind.AUDIO}
                for clip in timeline.state.clips
            ),
            timeout=30,
        )

        controllers.resources.refresh("audio-effect", "参数均衡器")
        assert _resources_ready(controllers, lambda: controllers.resources.resultCount == 1)
        audio_effect_row = controllers.resources.resourcesModel.get(0)
        assert audio_effect_row["adoptionTarget"] == "audio-effect"
        controllers.resources.adoptResource(
            audio_effect_row["resourceKey"],
            0,
            3.0,
            True,
        )
        audio_effect_id = controllers.session.state.selection.audio_effect_id
        assert audio_effect_id

        controllers.workspace_project.closeProject()
        assert _process_until(
            lambda: not controllers.workspace.hasProject and not controllers.workspace.projectReleasePending,
            timeout=30,
        )
        assert sound_row["resourceKey"] in DesktopSettingsRepository().load().ui.favorite_resource_keys
        controllers.workspace_project.openProject(QUrl.fromLocalFile(str(project_path)).toString())
        assert _process_until(lambda: controllers.workspace.hasProject, timeout=20)

        reopened = controllers.session.state.binding.require_current()
        reopened_timeline = controllers.session.state.binding.require_timeline()
        assert any(item.id == transition_id for item in reopened_timeline.state.transitions)
        assert any(item.kind == AssetKind.WEB for item in reopened.list_assets())
        assert any(item.kind == AssetKind.AUDIO for item in reopened.list_assets())
        assert any(
            effect.id == audio_effect_id
            for bus in reopened.list_audio_buses(controllers.workspace.activeSequenceId)
            for effect in reopened.list_audio_effects(bus.id)
        )
        reopened_left = next(item for item in reopened_timeline.state.clips if item.id == left.id)
        assert any(effect.kind.value == "lut_3d" for effect in reopened_left.visual_effects)
        assert any(item.id == right.id for item in reopened_timeline.state.clips)

        output = project_path / "exports" / "resource-library-full-chain.mp4"
        export_task = reopened.start_task(
            ExportSequenceCommand(
                sequence_id=controllers.workspace.activeSequenceId,
                output_path=str(output),
            )
        )
        assert reopened.wait_for_task(export_task.id, timeout=180).status == TaskStatus.COMPLETED
        assert output.is_file() and output.stat().st_size > 0
    finally:
        controllers.shutdown()
        engine.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        QCoreApplication.processEvents()


@pytest.mark.integration
def test_agent_desktop_agent_loop_reaches_qml_and_reads_back_human_edit(
    tmp_path: Path,
) -> None:
    app = QGuiApplication.instance() or QGuiApplication([])
    configure_application_font(app)
    engine, controllers = create_engine(app)
    try:
        controllers.workspace_project.createProject(
            QUrl.fromLocalFile(str(tmp_path)).toString(),
            "Workspace command chain",
        )
        project = controllers.session.state.binding.require_current()
        project_path = controllers.workspace.projectPath
        sequence_id = controllers.workspace.activeSequenceId
        window = engine.rootObjects()[0]
        window.setWidth(1280)
        window.setHeight(800)
        assert _process_until(
            lambda: window.findChild(QQuickItem, "previewViewport") is not None,
        )
        preview = window.findChild(QQuickItem, "previewViewport")
        workspace_session_id = controllers.session._api.workspace_session_id
        sent = False

        def send_seek_once() -> bool:
            nonlocal sent
            if sent:
                return True
            try:
                call_sync(
                    "workspace.command",
                    {
                        "workspace_session_id": workspace_session_id,
                        "command": "playhead.seek",
                        "arguments": {"frame": 41},
                    },
                )
            except EditorServiceRpcError:
                return False
            sent = True
            return True

        assert _process_until(send_seek_once, timeout=5)
        assert _process_until(
            lambda: preview.property("scrubFrame") == 41,
            timeout=5,
        )
        workspace = window.findChild(QQuickItem, "workspace")
        assert workspace is not None
        call_sync(
            "workspace.command",
            {
                "workspace_session_id": workspace_session_id,
                "command": "workspace.mode.activate",
                "arguments": {"mode": "transcript"},
            },
        )
        assert _process_until(
            lambda: workspace.property("activeMode") == "transcript",
            timeout=5,
        )

        agent_write = call_sync(
            "operation.execute",
            {
                "request": {
                    "protocol": "mediaflow-editor",
                    "version": 4,
                    "operation": "timeline.track.add",
                    "project": project_path,
                    "arguments": {
                        "sequence_id": sequence_id,
                        "kind": "video",
                        "name": "Agent result track",
                    },
                    "request_id": "qml-agent-track",
                    "base_revision": project.content_revision(),
                    "actor": {
                        "kind": "agent",
                        "id": "qml-loop-agent",
                        "name": "QML Loop Agent",
                    },
                    "client_id": "qml-loop-agent",
                }
            },
        )
        agent_track_id = agent_write["result"]["track"]["id"]
        assert _process_until(
            lambda: any(
                controllers.timeline_view.tracksModel.get(index)["trackId"] == agent_track_id
                for index in range(controllers.timeline_view.tracksModel.rowCount())
            ),
            timeout=10,
        )

        revision_after_agent = agent_write["project_revision"]
        controllers.timeline_structure.addTrack("audio")
        assert _process_until(
            lambda: project.content_revision() > revision_after_agent,
            timeout=10,
        )
        context = call_sync(
            "operation.execute",
            {
                "request": {
                    "protocol": "mediaflow-editor",
                    "version": 4,
                    "operation": "project.context.inspect",
                    "project": project_path,
                    "arguments": {
                        "sequence_id": sequence_id,
                        "include_transcript": False,
                    },
                    "request_id": None,
                    "base_revision": None,
                    "actor": {
                        "kind": "agent",
                        "id": "qml-loop-agent",
                        "name": "QML Loop Agent",
                    },
                    "client_id": "qml-loop-agent",
                }
            },
        )["result"]
        assert context["content_revision"] > revision_after_agent
        assert any(item["id"] == agent_track_id for item in context["timeline"]["tracks"])
        assert any(item["kind"] == "audio" for item in context["timeline"]["tracks"])
    finally:
        controllers.shutdown()
        engine.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        QCoreApplication.processEvents()


def _drag_quick_item(
    window: QWindow,
    source: QQuickItem,
    target: QQuickItem,
    target_position: QPointF,
    *,
    source_position: QPointF | None = None,
) -> None:
    source_scene = source.mapToScene(source_position or QPointF(source.width() / 2, source.height() / 2))
    target_scene = target.mapToScene(target_position)
    origin = QPoint(round(source_scene.x()), round(source_scene.y()))
    destination = QPoint(round(target_scene.x()), round(target_scene.y()))
    QTest.mousePress(window, Qt.LeftButton, Qt.NoModifier, origin, delay=20)
    QTest.mouseMove(window, QPoint(origin.x() + 24, origin.y() + 24), delay=50)
    QCoreApplication.processEvents()
    QTest.mouseMove(window, destination, delay=100)
    QCoreApplication.processEvents()
    QTest.mouseRelease(window, Qt.LeftButton, Qt.NoModifier, destination, delay=20)
    QCoreApplication.processEvents()


def test_home_recent_empty_state_is_centered(tmp_path: Path, monkeypatch) -> None:
    settings_repository = ServiceSettingsRepository()
    settings = settings_repository.load()
    settings.download.last_url = "https://example.com/remembered-video"
    settings.default_project_directory = str(tmp_path / "Projects")
    settings_repository.save(settings)
    app = QGuiApplication.instance() or QGuiApplication([])
    configure_application_font(app)
    engine, controllers = create_engine(
        app,
        DesktopPresentationApplication(EditorApplication()),
    )
    try:
        monospace_family = str(engine.rootContext().contextProperty("applicationMonospaceFontFamily"))
        assert monospace_family
        assert QFontDatabase.hasFamily(monospace_family)
        window = engine.rootObjects()[0]
        window.setWidth(1600)
        window.setHeight(980)
        page_loader = window.findChild(QObject, "pageLoader")
        assert page_loader is not None
        assert _process_until(lambda: page_loader.property("item") is not None)

        home = page_loader.property("item")
        assert controllers.workspace.sequenceOutFrame == 0
        download_url = home.findChild(QQuickItem, "downloadUrlField")
        assert download_url is not None
        assert download_url.property("text") == "https://example.com/remembered-video"
        recent_section = home.findChild(QQuickItem, "homeRecentSection")
        empty_state = home.findChild(QQuickItem, "homeRecentEmptyState")
        assert recent_section is not None and empty_state is not None
        assert empty_state.isVisible()
        assert empty_state.width() >= recent_section.width() - 34

        recent_origin = recent_section.mapToScene(QPointF(0, 0))
        empty_origin = empty_state.mapToScene(QPointF(0, 0))
        assert recent_origin.y() >= 0
        assert recent_origin.y() + recent_section.height() <= window.height()
        assert empty_origin.y() >= recent_origin.y()
        assert empty_origin.y() + empty_state.height() <= (recent_origin.y() + recent_section.height())
        assert (
            abs(empty_origin.x() + empty_state.width() / 2 - recent_origin.x() - recent_section.width() / 2)
            <= 2
        )

        content = empty_state.childItems()[0]
        title = empty_state.findChild(QQuickItem, "emptyStateTitle")
        description = empty_state.findChild(QQuickItem, "emptyStateDescription")
        assert title is not None and title.property("text") == "还没有最近项目"
        assert description is not None
        assert str(description.property("text")).startswith("创建第一个项目后")
        assert title.property("font").pixelSize() == 18
        assert description.property("font").pixelSize() == 14
        empty_origin = empty_state.mapToScene(QPointF(0, 0))
        content_origin = content.mapToScene(QPointF(0, 0))
        empty_center_x = empty_origin.x() + empty_state.width() / 2
        content_center_x = content_origin.x() + content.width() / 2
        assert abs(content_center_x - empty_center_x) <= 1

        rendered = window.grabWindow()
        screenshot = tmp_path / "home-empty-state-centered.png"
        assert not rendered.isNull() and rendered.save(str(screenshot))
        assert screenshot.is_file() and screenshot.stat().st_size > 0

        create_hero = home.findChild(QQuickItem, "homeCreateHero")
        home_settings_button = home.findChild(QQuickItem, "homeSettingsButton")
        assert create_hero is not None
        assert home_settings_button is not None and home_settings_button.isVisible()
        assert QMetaObject.invokeMethod(home_settings_button, "click")
        home_settings_dialog = home.findChild(QObject, "settingsDialog")
        assert home_settings_dialog is not None and home_settings_dialog.property("visible")
        assert QMetaObject.invokeMethod(home_settings_dialog, "close")
        assert QMetaObject.invokeMethod(create_hero, "click")
        create_dialog = home.findChild(QObject, "createProjectDialog")
        create_name = home.findChild(QQuickItem, "createProjectNameField")
        create_location = home.findChild(QQuickItem, "createProjectLocationField")
        create_button = home.findChild(QQuickItem, "confirmCreateProjectButton")
        assert create_dialog is not None and create_dialog.property("visible")
        assert create_name is not None and create_name.property("text") == ""
        assert create_location is not None
        assert Path(create_location.property("text")) == tmp_path / "Projects"
        assert create_button is not None and create_button.property("enabled") is True
        create_render = window.grabWindow()
        assert not create_render.isNull()
        assert create_render.save(str(tmp_path / "optional-project-name.png"))
        assert QMetaObject.invokeMethod(create_button, "click")
        assert _process_until(
            lambda: controllers.workspace.hasProject and controllers.workspace.projectName == "未命名项目 1"
        )
        assert (tmp_path / "Projects" / "未命名项目 1" / "project.mfp").is_file()

        workspace = page_loader.property("item")
        rename_project = workspace.findChild(QQuickItem, "renameProjectButton")
        copy_project_path = workspace.findChild(QQuickItem, "copyProjectPathButton")
        reveal_project_folder = workspace.findChild(QQuickItem, "revealProjectFolderButton")
        assert all(
            item is not None
            for item in (rename_project, copy_project_path, reveal_project_folder)
        )
        assert QMetaObject.invokeMethod(rename_project, "click")
        rename_field = window.findChild(QQuickItem, "renameProjectNameField")
        rename_confirm = window.findChild(QQuickItem, "confirmRenameProjectButton")
        assert rename_field is not None and rename_confirm is not None
        rename_field.setProperty("text", "重新命名的项目")
        assert QMetaObject.invokeMethod(rename_confirm, "click")
        assert _process_until(lambda: controllers.workspace.projectName == "重新命名的项目")
        assert (tmp_path / "Projects" / "未命名项目 1" / "project.mfp").is_file()

        clipboard = QGuiApplication.clipboard()
        clipboard_before = clipboard.text()
        try:
            assert QMetaObject.invokeMethod(copy_project_path, "click")
            assert clipboard.text() == str(tmp_path / "Projects" / "未命名项目 1")
        finally:
            clipboard.setText(clipboard_before)

        closing_project = controllers.session.state.binding.current
        assert closing_project is not None
        monkeypatch.setattr(
            "mediaflow.desktop.coordinators.project_lifecycle.PROJECT_CLOSE_TIMEOUT_SECONDS",
            0.05,
        )
        handler_started = threading.Event()
        stop_observed = threading.Event()
        allow_handler_to_stop = threading.Event()

        def slow_stop(context: TaskContext):
            handler_started.set()
            try:
                while True:
                    context.cancellation.raise_if_requested()
                    time.sleep(0.005)
            except TaskStopped:
                stop_observed.set()
                if not allow_handler_to_stop.wait(timeout=5):
                    raise RuntimeError("test did not release the slow task") from None
                raise

        closing_project._tasks._execution.handlers[TaskKind.ANALYZE] = slow_stop
        slow_task = closing_project.start_task(AnalyzeDownloadCommand(url="test://desktop-slow-close"))
        assert handler_started.wait(timeout=5)
        controllers.workspace_project.closeProject()
        assert _process_until(
            lambda: page_loader.property("item") is not None
            and page_loader.property("item").objectName() == "homeView"
        )
        home = page_loader.property("item")
        create_hero = home.findChild(QQuickItem, "homeCreateHero")
        closing_panel = home.findChild(QQuickItem, "projectClosingPanel")
        retry_close = home.findChild(QQuickItem, "retryProjectCloseButton")
        assert controllers.workspace.projectReleasePending is True
        assert Path(controllers.workspace.closingProjectPath) == closing_project.project_dir
        assert closing_panel is not None and closing_panel.isVisible()
        assert create_hero is not None and create_hero.property("enabled") is False
        assert _process_until(lambda: controllers.workspace.projectCloseFailed)
        assert controllers.session.state.requests.closing_project is closing_project
        assert controllers.workspace.projectClosing is False
        assert controllers.workspace.projectCloseError
        assert stop_observed.is_set()
        assert retry_close is not None and retry_close.isVisible()

        observer = controllers.session._api.open_project(
            closing_project.project_dir,
            writable=True,
        )
        try:
            assert observer.read_only is True
        finally:
            observer.close()

        allow_handler_to_stop.set()
        assert _process_until(lambda: closing_project.get_task(slow_task.id).status == TaskStatus.PAUSED)
        assert QMetaObject.invokeMethod(retry_close, "click")
        assert _process_until(lambda: not controllers.workspace.projectReleasePending)
        assert controllers.session.state.requests.closing_project is None
        assert create_hero.property("enabled") is True

        controllers.workspace_project.openProject(str(closing_project.project_dir))
        assert _process_until(
            lambda: controllers.workspace.hasProject and controllers.workspace.projectName == "重新命名的项目"
        )
        assert controllers.workspace.readOnly is False
        assert controllers.session.state.binding.current.get_task(slow_task.id).status == TaskStatus.PAUSED
    finally:
        controllers.shutdown()
        engine.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        QCoreApplication.processEvents()


def test_home_recent_project_uses_compact_remove_action(tmp_path: Path) -> None:
    app = QGuiApplication.instance() or QGuiApplication([])
    configure_application_font(app)
    engine, controllers = create_engine(app)
    project_path = tmp_path / "Recent project"
    try:
        window = engine.rootObjects()[0]
        window.setWidth(1600)
        window.setHeight(980)
        project = controllers.session._api.create_project(project_path, "Recent project")
        project.close()
        controllers.session.lifecycle.remember_recent(project_path)
        assert _process_until(lambda: controllers.workspace.recentProjectsModel.rowCount() == 1)

        page_loader = window.findChild(QObject, "pageLoader")
        assert page_loader is not None
        assert _process_until(lambda: page_loader.property("item") is not None)
        home = page_loader.property("item")
        download_url = home.findChild(QQuickItem, "downloadUrlField")
        assert _process_until(
            lambda: any(
                item.objectName() == "removeRecentProjectButton" and item.isVisible()
                for item in _visual_items(home)
            )
        )
        remove_button = next(
            (
                item
                for item in _visual_items(home)
                if item.objectName() == "removeRecentProjectButton" and item.isVisible()
            ),
            None,
        )

        assert download_url is not None
        assert download_url.property("placeholderText") == "粘贴媒体或播放列表链接"
        assert remove_button is not None
        assert remove_button.property("text") == ""
        assert remove_button.property("iconName") == "close"
        assert remove_button.property("toolTipText") == "移除"
        assert remove_button.width() == 28
        assert remove_button.height() == 28

        for _ in range(10):
            QCoreApplication.processEvents()
            time.sleep(0.02)
        rendered = window.grabWindow()
        screenshot = tmp_path / "home-compact-recent-remove.png"
        assert not rendered.isNull() and rendered.save(str(screenshot))

        assert QMetaObject.invokeMethod(remove_button, "click")
        assert _process_until(lambda: controllers.workspace.recentProjectsModel.rowCount() == 0)
        assert (project_path / "project.mfp").is_file()
    finally:
        controllers.shutdown()
        engine.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        QCoreApplication.processEvents()


def test_saved_maximized_window_keeps_clamped_normal_geometry(
    tmp_path: Path,
    monkeypatch,
) -> None:
    settings_repository = DesktopSettingsRepository()
    settings = settings_repository.load()
    settings.ui.window_width = 1024
    settings.ui.window_height = 640
    settings.ui.window_maximized = True
    settings_repository.save(settings)
    app = QGuiApplication.instance() or QGuiApplication([])
    configure_application_font(app)
    engine, controllers = create_engine(app)
    try:
        window = engine.rootObjects()[0]
        available = window.screen().availableGeometry()
        expected_width = min(available.width(), max(window.minimumWidth(), 1024))
        expected_height = min(available.height(), max(window.minimumHeight(), 640))

        assert _process_until(lambda: window.visibility() == QWindow.Visibility.Maximized)
        assert window.minimumWidth() <= available.width()
        assert window.minimumHeight() <= available.height()
        assert window.property("restorableWidth") == expected_width
        assert window.property("restorableHeight") == expected_height
    finally:
        controllers.shutdown()
        engine.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        QCoreApplication.processEvents()


def test_sample_project_opens_evolved_workspace_and_guided_tour(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings_repository = ServiceSettingsRepository()
    settings = settings_repository.load()
    settings.default_project_directory = str(tmp_path / "Projects")
    settings_repository.save(settings)
    app = QGuiApplication.instance() or QGuiApplication([])
    configure_application_font(app)
    engine, controllers = create_engine(app)
    try:
        window = engine.rootObjects()[0]
        window.setWidth(1600)
        window.setHeight(980)
        page_loader = window.findChild(QObject, "pageLoader")
        assert page_loader is not None
        assert _process_until(lambda: page_loader.property("item") is not None)
        home = page_loader.property("item")
        sample_button = home.findChild(QQuickItem, "createSampleProjectButton")
        assert sample_button is not None and sample_button.isVisible()
        assert QMetaObject.invokeMethod(sample_button, "click")
        assert _process_until(
            lambda: controllers.workspace.hasProject
            and controllers.workspace.projectName.startswith("MediaFlow 示例项目")
            and page_loader.property("item") is not home,
            timeout=20,
        )

        workspace = page_loader.property("item")
        tour = window.findChild(QQuickItem, "workspaceTour")
        assert tour is not None and _process_until(tour.isVisible)
        tour_highlight = tour.findChild(QQuickItem, "workspaceTourHighlight")
        tour_card = tour.findChild(QQuickItem, "workspaceTourCard")
        assert tour_highlight is not None and tour_card is not None
        tour_targets = (
            workspace.findChild(QQuickItem, "toolPanelContainer"),
            workspace.findChild(QQuickItem, "previewPanel"),
            workspace.findChild(QQuickItem, "inspectorPanel"),
            workspace.findChild(QQuickItem, "timelinePanel"),
        )
        assert all(item is not None and item.isVisible() for item in tour_targets)
        for step, target_item in enumerate(tour_targets):
            tour.setProperty("step", step)
            target_origin = target_item.mapToItem(tour, QPointF(0, 0))
            expected_x = max(8, target_origin.x() - 5)
            expected_y = max(8, target_origin.y() - 5)
            expected_right = min(tour.width() - 8, target_origin.x() + target_item.width() + 5)
            expected_bottom = min(tour.height() - 8, target_origin.y() + target_item.height() + 5)
            assert _process_until(
                lambda expected_x=expected_x,
                expected_y=expected_y,
                expected_right=expected_right,
                expected_bottom=expected_bottom: abs(tour_highlight.x() - expected_x) <= 1
                and abs(tour_highlight.y() - expected_y) <= 1
                and abs(tour_highlight.width() - (expected_right - expected_x)) <= 1
                and abs(tour_highlight.height() - (expected_bottom - expected_y)) <= 1
            )
            highlight_left = tour_highlight.x()
            highlight_top = tour_highlight.y()
            highlight_right = highlight_left + tour_highlight.width()
            highlight_bottom = highlight_top + tour_highlight.height()
            card_left = tour_card.x()
            card_top = tour_card.y()
            card_right = card_left + tour_card.width()
            card_bottom = card_top + tour_card.height()
            assert (
                card_right <= highlight_left
                or card_left >= highlight_right
                or card_bottom <= highlight_top
                or card_top >= highlight_bottom
            )
        tour.setProperty("step", 1)
        assert _process_until(lambda: tour_highlight.width() > 0)
        tour_render = window.grabWindow()
        tour_screenshot = tmp_path / "sample-guided-tour.png"
        assert not tour_render.isNull() and tour_render.save(str(tour_screenshot))
        visual_qa_directory = os.environ.get("MEDIAFLOW_VISUAL_QA_DIR", "").strip()
        if visual_qa_directory:
            visual_qa_path = Path(visual_qa_directory)
            visual_qa_path.mkdir(parents=True, exist_ok=True)
            assert tour_render.save(str(visual_qa_path / "sample-guided-tour.png"))
        assert controllers.media.assetsModel.rowCount() == 3
        assert controllers.media.assetBinsModel.rowCount() == 2
        assert controllers.workspace.sequencesModel.rowCount() == 2
        assert controllers.timeline_view.clipsModel.rowCount() == 3
        assert all(
            window.findChild(QQuickItem, object_name) is not None
            for object_name in ("workspaceLayoutButton", "globalTaskActivity")
        )
        assert all(
            workspace.findChild(QQuickItem, object_name) is not None
            for object_name in (
                "sequenceTabs",
                "programMonitorTab",
                "sourceMonitorTab",
                "assetBinToolbar",
                "assetSearchResultTabs",
            )
        )
        compact_icon_buttons = tuple(
            window.findChild(QQuickItem, object_name)
            for object_name in (
                "workspaceUndoButton",
                "workspaceRedoButton",
                "openProjectVersionsButton",
                "previewPreviousButton",
                "previewPlayButton",
                "previewStopButton",
                "previewMuteButton",
                "previewZoomOutButton",
                "previewZoomInButton",
                "previewFullscreenButton",
                "timelineSplitButton",
                "timelineDuplicateButton",
                "timelineDeleteButton",
            )
        )
        assert all(button is not None and button.width() <= 28 for button in compact_icon_buttons)
        assert all(button.property("usesLucideIcon") is True for button in compact_icon_buttons)
        media_view_mode_button = workspace.findChild(QQuickItem, "mediaViewModeButton")
        assert media_view_mode_button is not None
        assert media_view_mode_button.width() <= 28 and media_view_mode_button.height() <= 28
        assert media_view_mode_button.property("usesLucideIcon") is True
        controllers.session.state.presentation.status_message = "已保存"
        controllers.session.updates.commit(status=True)
        status_message = window.findChild(QQuickItem, "workspaceStatusMessage")
        assert status_message is not None
        assert _process_until(lambda: status_message.property("text") == "已保存")
        title_bar = window.findChild(QQuickItem, "appTitleBar")
        export_button = window.findChild(QQuickItem, "titleExportButton")
        minimize_button = window.findChild(QQuickItem, "minimizeWindowButton")
        assert title_bar is not None and export_button is not None and minimize_button is not None
        export_right = export_button.mapToItem(title_bar, QPointF(export_button.width(), 0)).x()
        minimize_left = minimize_button.mapToItem(title_bar, QPointF(0, 0)).x()
        assert minimize_left - export_right >= 8

        first_asset = controllers.media.assetsModel.get(0)["assetId"]
        controllers.media.openSourceMonitor(first_asset)
        source_tab = workspace.findChild(QQuickItem, "sourceMonitorTab")
        source_panel = workspace.findChild(QQuickItem, "previewPanel")
        assert source_tab is not None and _process_until(source_tab.isVisible)
        assert QMetaObject.invokeMethod(source_tab, "click")
        assert _process_until(lambda: source_panel.property("previewMode") == "source")

        controllers.workspace_settings.setWorkspaceLayoutPreset("media")
        assert _process_until(lambda: workspace.property("layoutPreset") == "media")
        controllers.workspace_settings.saveWorkspaceLayout("media", 480, 380, 320, True, False, True)
        inspector = workspace.findChild(QQuickItem, "inspectorPanel")
        assert inspector is not None and _process_until(lambda: not inspector.isVisible())
        controllers.workspace_settings.setWorkspaceLayoutPreset("standard")
        assert _process_until(
            lambda: workspace.property("layoutPreset") == "standard" and inspector.isVisible()
        )
        workspace.setProperty("maximizedPanel", "preview")
        tool_panel = workspace.findChild(QQuickItem, "toolPanelContainer")
        timeline = workspace.findChild(QQuickItem, "timelinePanel")
        assert _process_until(
            lambda: not tool_panel.isVisible() and not inspector.isVisible() and not timeline.isVisible()
        )
        workspace.setProperty("maximizedPanel", "")
        assert _process_until(
            lambda: tool_panel.isVisible() and inspector.isVisible() and timeline.isVisible()
        )

        first_clip = controllers.timeline_view.clipsModel.get(1)["clipId"]
        second_clip = controllers.timeline_view.clipsModel.get(2)["clipId"]
        controllers.timeline_view.selectClip(first_clip)
        effect_panel = workspace.findChild(QQuickItem, "visualEffectStackPanel")
        replace_button = workspace.findChild(QQuickItem, "replaceClipSourceButton")
        assert effect_panel is not None and _process_until(effect_panel.isVisible)
        assert controllers.timeline_effects.selectedClipVisualEffects
        assert replace_button is not None and replace_button.isVisible()
        controllers.timeline_view.selectClip(second_clip, True)
        multi_panel = workspace.findChild(QQuickItem, "multiClipInspector")
        assert multi_panel is not None and _process_until(multi_panel.isVisible)

        assert QMetaObject.invokeMethod(tour, "finish")
        assert not tour.isVisible()
        assert DesktopSettingsRepository().load().ui.workspace_tour_completed is True
        rendered = window.grabWindow()
        screenshot = tmp_path / "sample-evolved-workspace.png"
        assert not rendered.isNull() and rendered.save(str(screenshot))
        if visual_qa_directory:
            assert rendered.save(str(visual_qa_path / "sample-evolved-workspace.png"))
        assert screenshot.is_file() and screenshot.stat().st_size > 0
    finally:
        controllers.shutdown()
        engine.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        QCoreApplication.processEvents()


def test_settings_exposes_selectable_external_speech_components(
    tmp_path: Path,
    monkeypatch,
) -> None:
    app = QGuiApplication.instance() or QGuiApplication([])
    configure_application_font(app)
    engine, controllers = create_engine(app)
    try:
        controllers.workspace_project.createProject(
            QUrl.fromLocalFile(str(tmp_path)).toString(),
            "Speech Settings",
        )
        assert controllers.workspace.hasProject
        window = engine.rootObjects()[0]
        window.setWidth(1600)
        window.setHeight(980)
        page_loader = window.findChild(QObject, "pageLoader")
        assert page_loader is not None
        assert _process_until(
            lambda: page_loader.property("item") is not None
            and page_loader.property("item").objectName() == "workspace"
        )
        workspace = page_loader.property("item")
        assert workspace is not None
        controllers.language_settings.saveLlmProvider(
            "",
            "Disabled test provider",
            "https://example.invalid/v1",
            "",
            "test-model",
            False,
        )
        assert controllers.language_settings.llmProvidersModel.rowCount() == 1, {
            "errors": controllers.workspace.recentErrors,
            "settings": controllers.settings.settingsData,
        }
        dialog = workspace.findChild(QObject, "settingsDialog")
        tabs = workspace.findChild(QQuickItem, "settingsTabs")
        xxl = workspace.findChild(QQuickItem, "selectFasterWhisperDownload")
        gpt = workspace.findChild(QQuickItem, "selectGptSoVitsDownload")
        download = workspace.findChild(QQuickItem, "downloadSelectedRuntimeComponents")
        root_field = workspace.findChild(QQuickItem, "gptSoVitsRootField")
        model_directory_field = workspace.findChild(QQuickItem, "asrModelDirectoryField")
        diarization_python_field = workspace.findChild(
            QQuickItem,
            "diarizationPythonField",
        )
        speaker_clustering_install = workspace.findChild(
            QQuickItem,
            "installSpeakerClusteringButton",
        )
        settings_close = workspace.findChild(QQuickItem, "settingsCloseButton")
        cookie_json = workspace.findChild(QQuickItem, "cookieJsonField")
        discard_dialog = workspace.findChild(QObject, "discardSettingsDraftDialog")
        assert all(
            item is not None
            for item in (
                dialog,
                tabs,
                xxl,
                gpt,
                download,
                root_field,
                model_directory_field,
                diarization_python_field,
                speaker_clustering_install,
                settings_close,
                cookie_json,
                discard_dialog,
            )
        )
        assert QMetaObject.invokeMethod(dialog, "open")
        tabs.setProperty("currentIndex", 3)
        assert _process_until(
            lambda: any(
                item.objectName() == "llmProviderRow" and item.isVisible()
                for item in _visual_items(window.contentItem())
            )
        )
        disabled_provider_row = next(
            item
            for item in _visual_items(window.contentItem())
            if item.objectName() == "llmProviderRow" and item.isVisible()
        )
        assert disabled_provider_row.isEnabled() is True
        tabs.setProperty("currentIndex", 1)
        assert _process_until(lambda: xxl.isVisible() and gpt.isVisible())
        assert "Faster-Whisper XXL" in str(xxl.property("text"))
        assert "GPT-SoVITS v2Pro" in str(gpt.property("text"))
        assert download.property("enabled") is False
        xxl.setProperty("checked", True)
        assert _process_until(lambda: download.property("enabled") is True)
        cookie_json.setProperty("text", '[{"name":"unsaved-session"}]')
        assert QMetaObject.invokeMethod(settings_close, "click")
        assert _process_until(
            lambda: dialog.property("visible") is True and discard_dialog.property("visible") is True
        )
        discard_action = discard_dialog.findChild(QQuickItem, "confirmationActionButton")
        assert discard_action is not None and QMetaObject.invokeMethod(discard_action, "click")
        assert _process_until(lambda: dialog.property("visible") is False)
    finally:
        controllers.shutdown()
        engine.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        QCoreApplication.processEvents()


def test_transcript_workspace_exposes_multi_speaker_dubbing_panel(
    tmp_path: Path,
) -> None:
    app = QGuiApplication.instance() or QGuiApplication([])
    configure_application_font(app)
    engine, controllers = create_engine(app)
    try:
        controllers.workspace_project.createProject(
            QUrl.fromLocalFile(str(tmp_path)).toString(),
            "Dubbing workspace",
        )
        window = engine.rootObjects()[0]
        page_loader = window.findChild(QObject, "pageLoader")
        assert page_loader is not None
        assert _process_until(
            lambda: page_loader.property("item") is not None
            and page_loader.property("item").objectName() == "workspace"
        )
        workspace = page_loader.property("item")
        workspace.setProperty("activeMode", "transcript")
        tabs = workspace.findChild(QQuickItem, "transcriptWorkspaceTabs")
        assert tabs is not None
        tabs.setProperty("currentIndex", 4)
        panel = workspace.findChild(QQuickItem, "dubbingPanel")
        assert panel is not None
        assert _process_until(panel.isVisible)
        transcribe_button = workspace.findChild(
            QQuickItem,
            "dubbingTranscribeSourceButton",
        )
        assert transcribe_button is not None
        assert transcribe_button.isVisible()
        assert transcribe_button.property("enabled") is False
        readiness = controllers.dubbing.sourceReadiness()
        assert readiness["available"] is False
        assert readiness["active"] is False
        assert readiness["reason"]
    finally:
        controllers.shutdown()
        engine.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        QCoreApplication.processEvents()


def test_read_only_project_disables_mutations_across_qml_entry_points(
    tmp_path: Path,
    monkeypatch,
) -> None:
    project_root = tmp_path / "Read Only"
    holder = EditorApplication().create_project(project_root, "Read Only")
    project = holder.get_project()
    editor = holder.timeline(project.main_sequence_id)
    source = tmp_path / "read-only-source.mp4"
    generate_real_media(
        source,
        RuntimeContext.discover().paths,
        width=320,
        height=180,
    )
    asset = holder.import_external_asset(source)
    track_ids = {
        kind.value: editor.add_track(kind).id
        for kind in (TrackKind.VIDEO, TrackKind.AUDIO, TrackKind.SUBTITLE)
    }
    editor.add_clip(
        track_id=track_ids["video"],
        asset_id=asset.id,
        timeline_start=0,
        source_in=0,
        duration=min(25, asset.metadata.duration_frames),
    )
    failed_output = project_root / "exports" / "readonly.mp4"
    failed_output.write_bytes(b"existing user output")
    failed_task = holder.start_task(
        ExportSequenceCommand(
            sequence_id=project.main_sequence_id,
            output_path=str(failed_output),
        )
    )
    assert holder.wait_for_task(failed_task.id, timeout=30).status == TaskStatus.FAILED
    app = QGuiApplication.instance() or QGuiApplication([])
    configure_application_font(app)
    engine, controllers = create_engine(app)
    try:
        controllers.workspace_project.openProject(QUrl.fromLocalFile(str(project_root)).toString())
        assert controllers.workspace.readOnly is True
        window = engine.rootObjects()[0]
        page_loader = window.findChild(QQuickItem, "pageLoader")
        assert page_loader is not None
        assert _process_until(
            lambda: page_loader.property("item") is not None
            and page_loader.property("item").objectName() == "workspace"
        )
        workspace = page_loader.property("item")
        track_controls = workspace.findChild(QQuickItem, "trackControlsPanel")
        assert track_controls is not None

        def mute_button(kind: str):
            object_name = f"trackMuteButton_{track_ids[kind]}"
            return next(
                (item for item in _visual_items(track_controls) if item.objectName() == object_name),
                None,
            )

        mute_controls_ready = _process_until(
            lambda: track_controls.isVisible()
            and controllers.timeline_view.tracksModel.rowCount() >= 3
            and all(mute_button(kind) is not None for kind in ("video", "audio"))
        )
        assert mute_controls_ready, {
            "trackControlsVisible": track_controls.isVisible(),
            "trackCount": controllers.timeline_view.tracksModel.rowCount(),
            "trackIds": track_ids,
            "muteObjects": [
                item.objectName() for item in _visual_items(track_controls) if "Mute" in item.objectName()
            ],
        }
        for kind in ("video", "audio"):
            button = mute_button(kind)
            assert button is not None and button.isVisible()
            assert button.property("text") == "M"
            assert button.property("enabled") is False
        assert mute_button("subtitle") is None

        user_errors: list[str] = []
        controllers.audio.errorOccurred.connect(user_errors.append)
        task_count_before_read_only_action = controllers.tasks.tasksModel.rowCount()
        controllers.audio.analyzeLoudness()
        assert user_errors == ["项目以只读方式打开"]
        assert controllers.tasks.tasksModel.rowCount() == task_count_before_read_only_action
        preview_errors: list[str] = []
        controllers.workspace.errorOccurred.connect(preview_errors.append)
        controllers.workspace_sequence.reportPreviewDroppedFrames(
            controllers.session.state.service_settings.preview.dropped_frame_proxy_threshold
        )
        QCoreApplication.processEvents()
        assert preview_errors == []
        assert controllers.tasks.tasksModel.rowCount() == task_count_before_read_only_action
        assert _process_until(
            lambda: any(
                "项目以只读方式打开" in str(item.property("text") or "") and item.isVisible()
                for item in _visual_items(window.contentItem())
            )
        )

        import_button = workspace.findChild(QQuickItem, "openMediaImportButton")
        download_button = workspace.findChild(
            QQuickItem,
            "workspaceAnalyzeDownloadButton",
        )
        import_dialog = workspace.findChild(QObject, "mediaImportDialog")
        media_drop = workspace.findChild(QQuickItem, "mediaFileDropArea")
        timeline_drop = workspace.findChild(QQuickItem, "timelineDropArea")
        assert import_button is not None and import_button.property("enabled") is False
        assert download_button is not None and download_button.property("enabled") is False
        assert import_dialog is not None and import_dialog.property("visible") is False
        assert media_drop is not None and media_drop.property("enabled") is False
        assert timeline_drop is not None and timeline_drop.property("enabled") is False

        QTest.keyClick(window, Qt.Key_I, Qt.ControlModifier)
        QCoreApplication.processEvents()
        assert import_dialog.property("visible") is False

        sequence_menu_button = workspace.findChild(QQuickItem, "sequenceMenuButton")
        assert sequence_menu_button is not None
        assert QMetaObject.invokeMethod(sequence_menu_button, "click")
        create_short = workspace.findChild(QQuickItem, "createShortSequenceButton")
        edit_profile = workspace.findChild(QQuickItem, "editSequenceProfileButton")
        assert create_short is not None and create_short.property("enabled") is False
        assert edit_profile is not None and edit_profile.property("enabled") is False
        QTest.keyClick(window, Qt.Key_Escape)

        timeline_zoom = workspace.findChild(QQuickItem, "timelineZoomSlider")
        settings_button = workspace.findChild(QQuickItem, "navigationItem_settings")
        settings_dialog = workspace.findChild(QObject, "settingsDialog")
        assert timeline_zoom is not None and settings_button is not None
        assert settings_dialog is not None
        zoom_before_modal = timeline_zoom.property("value")
        visibility_before_modal = window.visibility()
        assert QMetaObject.invokeMethod(settings_button, "click")
        assert _process_until(lambda: settings_dialog.property("visible") is True)
        QTest.keyClick(window, Qt.Key_Minus)
        QTest.keyClick(window, Qt.Key_F11)
        QCoreApplication.processEvents()
        assert timeline_zoom.property("value") == zoom_before_modal
        assert window.visibility() == visibility_before_modal
        settings_dialog.close()

        workspace.setProperty("activeMode", "tasks")
        assert _process_until(
            lambda: any(
                item.property("text") == "重试" and item.isVisible() for item in _visual_items(workspace)
            )
        )
        retry_button = next(
            item for item in _visual_items(workspace) if item.property("text") == "重试" and item.isVisible()
        )
        assert retry_button.property("enabled") is False
    finally:
        controllers.shutdown()
        engine.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        QCoreApplication.processEvents()
        holder.close()


def test_export_capability_follows_real_active_sequence_content(
    tmp_path: Path,
    monkeypatch,
) -> None:
    app = QGuiApplication.instance() or QGuiApplication([])
    configure_application_font(app)
    engine, controllers = create_engine(app)
    try:
        controllers.workspace_project.createProject(
            QUrl.fromLocalFile(str(tmp_path)).toString(),
            "Export Capability",
        )
        assert controllers.workspace.hasProject
        main_sequence_id = controllers.workspace.activeSequenceId
        window = engine.rootObjects()[0]
        window.setWidth(1600)
        window.setHeight(980)
        page_loader = window.findChild(QObject, "pageLoader")
        assert page_loader is not None
        assert _process_until(
            lambda: page_loader.property("item") is not None
            and page_loader.property("item").objectName() == "workspace"
        )
        workspace = page_loader.property("item")
        workspace.setProperty("activeMode", "export")
        export_to_project = workspace.findChild(QQuickItem, "exportToProjectButton")
        export_as = workspace.findChild(QQuickItem, "exportAsButton")
        export_fcpxml = workspace.findChild(QQuickItem, "exportFcpxmlButton")
        export_encoder = workspace.findChild(QQuickItem, "exportEncoderField")
        export_buttons = (export_to_project, export_as, export_fcpxml)
        assert all(button is not None for button in export_buttons)
        assert export_encoder is not None
        assert _process_until(
            lambda: export_encoder.property("currentIndex") >= 0
            and export_encoder.property("currentValue")
            in {option["value"] for option in controllers.export.encoderPolicyOptions},
            timeout=30,
        )
        assert controllers.export.canExportSequence is False
        assert all(not button.isEnabled() for button in export_buttons)

        errors: list[str] = []
        controllers.export.errorOccurred.connect(errors.append)
        blocked_video = tmp_path / "blocked.mp4"
        blocked_fcpxml = tmp_path / "blocked.fcpxml"
        blocked_calls = (
            lambda: controllers.export.exportFcpxml(str(blocked_fcpxml)),
            lambda: controllers.export.exportSequenceToDefaultLocation("h264", "mp4", {}),
            lambda: controllers.export.exportSequenceWithOptions(
                "h264",
                str(blocked_video),
                {},
            ),
        )
        for call in blocked_calls:
            call()
        assert errors == ["当前序列没有可导出的媒体片段"] * len(blocked_calls)
        assert controllers.tasks.tasksModel.rowCount() == 0
        assert not blocked_video.exists()
        assert not blocked_fcpxml.exists()

        source = tmp_path / "exportable-source.mp4"
        generate_real_media(source, RuntimeContext.discover().paths, width=320, height=180)
        controllers.media.importFiles([QUrl.fromLocalFile(str(source))])
        assert _process_until(
            lambda: controllers.media.assetsModel.rowCount() == 1,
            timeout=20,
        )
        asset_id = controllers.media.assetsModel.get(0)["assetId"]
        controllers.timeline_clips.dropAssets(
            [asset_id],
            "",
            -1,
            0,
            3.0,
            0,
            True,
            False,
        )
        placed = _process_until(
            lambda: controllers.timeline_view.clipsModel.rowCount() == 1
            and controllers.export.canExportSequence,
            timeout=20,
        )
        assert placed, {
            "trackCount": controllers.timeline_view.tracksModel.rowCount(),
            "clipCount": controllers.timeline_view.clipsModel.rowCount(),
            "pendingAssetIds": list(controllers.session.state.assets.pending_batch_ids),
            "pendingProfileAssetId": controllers.session.state.assets.pending_profile_asset_id,
            "status": controllers.workspace.statusMessage,
            "errors": errors,
        }
        assert all(button.isEnabled() for button in export_buttons)
        video_track = next(
            controllers.timeline_view.tracksModel.get(index)
            for index in range(controllers.timeline_view.tracksModel.rowCount())
            if controllers.timeline_view.tracksModel.get(index)["kind"] == "video"
        )
        controllers.timeline_structure.updateTrack(
            video_track["trackId"],
            False,
            video_track["locked"],
            video_track["muted"],
            video_track["solo"],
            video_track["audioBusId"],
        )
        assert _process_until(
            lambda: not controllers.export.canExportSequence
            and all(not button.isEnabled() for button in export_buttons)
        )
        controllers.timeline_structure.updateTrack(
            video_track["trackId"],
            True,
            video_track["locked"],
            video_track["muted"],
            video_track["solo"],
            video_track["audioBusId"],
        )
        assert _process_until(
            lambda: controllers.export.canExportSequence
            and all(button.isEnabled() for button in export_buttons)
        )

        assert QMetaObject.invokeMethod(export_to_project, "click")
        assert _process_until(
            lambda: controllers.tasks.latestTask(
                "export",
                main_sequence_id,
            ).get("status")
            in {"completed", "failed", "cancelled"},
            timeout=30,
        )
        export_task = controllers.tasks.latestTask("export", main_sequence_id)
        assert export_task["status"] == "completed", export_task
        assert export_task["artifacts"]
        assert Path(export_task["artifacts"][0]).is_file()

        controllers.workspace_sequence.createShortSequence("Empty Sequence")
        assert _process_until(
            lambda: not controllers.export.canExportSequence
            and all(not button.isEnabled() for button in export_buttons)
        )
        controllers.workspace_sequence.selectSequence(main_sequence_id)
        assert _process_until(
            lambda: controllers.export.canExportSequence
            and all(button.isEnabled() for button in export_buttons)
        )
        controllers.timeline_view.selectAllClips()
        controllers.timeline_clips.deleteSelectedClips(False)
        assert _process_until(
            lambda: controllers.timeline_view.clipsModel.rowCount() == 0
            and not controllers.export.canExportSequence
            and all(not button.isEnabled() for button in export_buttons)
        )
    finally:
        controllers.shutdown()
        engine.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        QCoreApplication.processEvents()


@pytest.mark.integration
def test_drag_import_placement_snap_tracks_and_first_video_profile(
    tmp_path: Path,
    monkeypatch,
) -> None:
    opened_folders: list[Path] = []
    monkeypatch.setattr(
        QDesktopServices,
        "openUrl",
        staticmethod(lambda url: opened_folders.append(Path(url.toLocalFile()).resolve()) or True),
    )
    app = QGuiApplication.instance() or QGuiApplication([])
    configure_application_font(app)
    engine, controllers = create_engine(app)
    try:
        controllers.workspace_project.createProject(
            QUrl.fromLocalFile(str(tmp_path)).toString(),
            "Drag Placement",
        )
        assert controllers.workspace.profileConfirmed is False
        assert controllers.workspace.profileLabel == "等待首个视频"

        window = engine.rootObjects()[0]
        window.setWidth(1920)
        window.setHeight(1080)
        assert _process_until(lambda: window.findChild(QQuickItem, "timelineDropArea") is not None)
        assert window.findChild(QQuickItem, "mediaFileDropArea") is not None
        snap_button = window.findChild(QQuickItem, "timelineSnapButton")
        assert snap_button is not None and snap_button.property("checked") is True
        QTest.keyClick(window, Qt.Key_S)
        assert _process_until(lambda: snap_button.property("checked") is False)
        QTest.keyClick(window, Qt.Key_S)
        assert _process_until(lambda: snap_button.property("checked") is True)
        media_search = window.findChild(QQuickItem, "mediaSearchField")
        media_toolbar = window.findChild(QQuickItem, "mediaToolbar")
        toolbar_view_mode = window.findChild(QQuickItem, "mediaViewModeButton")
        import_button = window.findChild(QQuickItem, "openMediaImportButton")
        assert all(
            item is not None
            for item in (
                media_search,
                media_toolbar,
                toolbar_view_mode,
                import_button,
            )
        )
        assert all(
            item.parentItem() == media_toolbar for item in (media_search, toolbar_view_mode, import_button)
        )
        toolbar_items = (media_search, toolbar_view_mode, import_button)
        toolbar_positions = [item.mapToItem(media_toolbar, QPointF(0, 0)) for item in toolbar_items]
        assert toolbar_positions[0].x() < toolbar_positions[1].x() < toolbar_positions[2].x()
        assert all(
            abs(position.y() + item.height() / 2 - media_toolbar.height() / 2) <= 1
            for item, position in zip(toolbar_items, toolbar_positions, strict=True)
        )
        media_search.forceActiveFocus()
        QTest.keyClick(window, Qt.Key_S)
        assert media_search.property("text") == "s"
        assert snap_button.property("checked") is True
        media_search.setProperty("text", "")
        window.contentItem().forceActiveFocus()

        assert controllers.timeline_view.tracksModel.rowCount() == 0
        preview_viewport = window.findChild(QQuickItem, "previewViewport")
        assert preview_viewport is not None
        preview_viewport.seek(17)
        assert preview_viewport.property("scrubFrame") == 17
        preview_viewport.seek(0)
        video_source = tmp_path / "video" / "first-video.mp4"
        video_source.parent.mkdir()
        generate_real_media(video_source, RuntimeContext.discover().paths, width=640, height=360)
        controllers.media.importFiles([QUrl.fromLocalFile(str(video_source))])
        assert _process_until(
            lambda: controllers.media.assetsModel.rowCount() == 1,
            timeout=20,
        )
        video_asset = controllers.media.assetsModel.get(0)
        media_panel = window.findChild(QQuickItem, "mediaPanel")
        timeline_drop_area = window.findChild(QQuickItem, "timelineDropArea")
        assert media_panel is not None and timeline_drop_area is not None
        assert _process_until(
            lambda: any(
                item.objectName() == "mediaAssetDelegate"
                and item.property("assetId") == video_asset["assetId"]
                for item in _visual_items(media_panel)
            )
        )
        video_delegate = next(
            item
            for item in _visual_items(media_panel)
            if item.objectName() == "mediaAssetDelegate"
            and item.property("assetId") == video_asset["assetId"]
        )
        _drag_quick_item(
            window,
            video_delegate,
            timeline_drop_area,
            QPointF(75 * 3.0, 36),
        )
        assert _process_until(
            lambda: controllers.timeline_view.clipsModel.rowCount() == 1
            and controllers.workspace.profileConfirmed,
            timeout=20,
        )
        first_clip = controllers.timeline_view.clipsModel.get(0)
        video_track = next(
            controllers.timeline_view.tracksModel.get(index)
            for index in range(controllers.timeline_view.tracksModel.rowCount())
            if controllers.timeline_view.tracksModel.get(index)["kind"] == "video"
        )
        assert controllers.timeline_view.tracksModel.rowCount() == 2
        assert first_clip["trackId"] == video_track["trackId"]
        assert first_clip["startFrame"] == 0
        assert controllers.workspace.profileLabel == "640×360  25 fps"
        timeline_view = window.findChild(QQuickItem, "timelinePanel")
        assert timeline_view is not None
        assert _process_until(
            lambda: any(
                item.objectName() == "timelineClip" and item.property("clipId") == first_clip["clipId"]
                for item in _visual_items(timeline_view)
            )
        )
        first_clip_item = next(
            item
            for item in _visual_items(timeline_view)
            if item.objectName() == "timelineClip" and item.property("clipId") == first_clip["clipId"]
        )
        assert first_clip_item.isVisible()
        assert abs(first_clip_item.x()) <= 1
        assert _process_until(
            lambda: controllers.timeline_view.clipsModel.get(0)["waveformReady"],
            timeout=20,
        )
        assert _process_until(
            lambda: bool(controllers.media.assetsModel.get(0)["previewUrl"]),
            timeout=20,
        )
        video_thumbnail = Path(QUrl(controllers.media.assetsModel.get(0)["previewUrl"]).toLocalFile())
        assert video_thumbnail.is_file() and video_thumbnail.stat().st_size > 0
        timeline_view.openClipContextMenu(first_clip["clipId"])
        clip_context_menu = window.findChild(QObject, "timelineClipContextMenu")
        assert clip_context_menu is not None
        assert _process_until(lambda: clip_context_menu.property("visible"))
        assert controllers.timeline_view.selectedClipId == first_clip["clipId"]
        split_menu_item = window.findChild(QQuickItem, "timelineSplitClipMenuItem")
        detach_menu_item = window.findChild(QQuickItem, "timelineDetachAudioMenuItem")
        assert split_menu_item is not None and split_menu_item.isVisible()
        assert detach_menu_item is not None and detach_menu_item.isVisible()
        assert detach_menu_item.property("enabled") is True
        assert QMetaObject.invokeMethod(detach_menu_item, "click")
        assert _process_until(
            lambda: controllers.timeline_view.clipsModel.rowCount() == 2
            and not clip_context_menu.property("visible")
        )
        timeline_view.openClipContextMenu(first_clip["clipId"])
        assert _process_until(lambda: clip_context_menu.property("visible"))
        assert detach_menu_item.property("enabled") is False
        menu_background = clip_context_menu.property("background")
        assert menu_background is not None
        assert menu_background.property("color") == QColor("#303136")
        assert clip_context_menu.setProperty("currentIndex", 2)
        assert _process_until(lambda: detach_menu_item.property("highlighted"))
        detach_background = detach_menu_item.property("background")
        detach_content = detach_menu_item.property("contentItem")
        assert detach_background is not None and detach_content is not None
        assert _process_until(lambda: detach_background.property("color") == QColor("#36373b"))
        assert detach_content.property("textColor") == QColor("#62656b")
        split_content = split_menu_item.property("contentItem")
        split_text_items = {
            item.property("text"): item for item in split_content.childItems() if item.property("text")
        }
        assert "在播放头处分割" in split_text_items
        assert split_text_items["Ctrl+K"].x() >= (
            split_text_items["在播放头处分割"].x() + split_text_items["在播放头处分割"].width() + 20
        )
        context_menu_render = window.grabWindow()
        context_menu_render_path = tmp_path / "timeline-context-menu-themed.png"
        assert not context_menu_render.isNull()
        assert context_menu_render.save(str(context_menu_render_path))
        assert context_menu_render_path.is_file() and context_menu_render_path.stat().st_size > 0
        QTest.keyClick(window, Qt.Key_Escape)
        assert _process_until(lambda: not clip_context_menu.property("visible"))
        controllers.timeline_structure.undo()
        assert _process_until(lambda: controllers.timeline_view.clipsModel.rowCount() == 1)
        assert _process_until(
            lambda: any(
                item.isVisible() and item.property("assetId") == first_clip["assetId"]
                for item in _visual_items(timeline_view)
                if item.objectName() == "clipWaveform"
            )
        )
        preview_player = window.findChild(QQuickItem, "previewPlayer")
        timeline_scroll = window.findChild(QQuickItem, "timelineScroll")
        timeline_ruler = window.findChild(QQuickItem, "timelineRuler")
        timeline_toolbar = window.findChild(QQuickItem, "timelineToolbarScroll")
        timeline_zoom_slider = window.findChild(QQuickItem, "timelineZoomSlider")
        assert all(
            item is not None
            for item in (
                preview_player,
                timeline_scroll,
                timeline_ruler,
                timeline_toolbar,
                timeline_zoom_slider,
            )
        )
        assert _process_until(
            lambda: bool(controllers.workspace.previewGraphPath)
            and Path(controllers.workspace.previewGraphPath).is_file()
            and preview_player.property("duration") == controllers.workspace.timelineDurationFrames
            and not preview_player.property("errorString"),
            timeout=20,
        )
        initial_preview_graph = Path(controllers.workspace.previewGraphPath)
        assert initial_preview_graph.name.startswith("pv-")
        assert initial_preview_graph.is_relative_to(
            (RuntimeContext.discover().paths.runtime_dir / "cache" / "projects").resolve()
        )

        timeline_view.setProperty("pixelsPerFrame", 0.5)
        QCoreApplication.processEvents()
        wide_tick_step = int(timeline_ruler.property("majorStepFrames"))
        timeline_view.setProperty("pixelsPerFrame", 12.0)
        QCoreApplication.processEvents()
        detailed_tick_step = int(timeline_ruler.property("majorStepFrames"))
        assert detailed_tick_step < wide_tick_step
        assert not timeline_ruler.childItems()

        timeline_view.setProperty("pixelsPerFrame", 8.0)
        QCoreApplication.processEvents()
        timeline_scroll.setProperty("contentX", 50.0)
        QCoreApplication.processEvents()
        anchor_x = 500.0
        anchor_frame = (timeline_scroll.property("contentX") + anchor_x) / 8.0
        timeline_view.setTimelineZoom(12.0, anchor_frame, anchor_x)
        QCoreApplication.processEvents()
        assert (
            abs(
                anchor_frame * timeline_view.property("pixelsPerFrame")
                - timeline_scroll.property("contentX")
                - anchor_x
            )
            <= 2
        )

        toolbar_end = max(
            0,
            timeline_toolbar.property("contentWidth") - timeline_toolbar.width(),
        )
        timeline_toolbar.setProperty("contentX", toolbar_end)
        QCoreApplication.processEvents()
        slider_scene = timeline_zoom_slider.mapToScene(
            QPointF(timeline_zoom_slider.width() * 0.35, timeline_zoom_slider.height() / 2)
        )
        zoom_before_mouse = float(timeline_view.property("pixelsPerFrame"))
        QTest.mouseClick(
            window,
            Qt.LeftButton,
            Qt.NoModifier,
            QPoint(round(slider_scene.x()), round(slider_scene.y())),
            delay=20,
        )
        assert _process_until(
            lambda: abs(float(timeline_view.property("pixelsPerFrame")) - zoom_before_mouse) > 0.1
        )
        timeline_view.setProperty("pixelsPerFrame", 3.0)
        timeline_scroll.setProperty("contentX", 0.0)
        QCoreApplication.processEvents()
        wheel_scene = timeline_scroll.mapToScene(
            QPointF(timeline_scroll.width() / 2, timeline_scroll.height() / 2)
        )
        wheel_global = window.mapToGlobal(QPoint(round(wheel_scene.x()), round(wheel_scene.y())))
        wheel_event = QWheelEvent(
            wheel_scene,
            QPointF(wheel_global),
            QPoint(0, 0),
            QPoint(0, 120),
            Qt.NoButton,
            Qt.ControlModifier,
            Qt.ScrollPhase.ScrollUpdate,
            False,
        )
        QGuiApplication.sendEvent(window, wheel_event)
        assert _process_until(lambda: timeline_view.property("pixelsPerFrame") > 3.1)
        timeline_view.fitTimeline()

        sequence_last_frame = controllers.workspace.timelineDurationFrames - 1
        playback_frame = max(3, sequence_last_frame // 2)
        controllers.timeline_structure.setSequenceInOut(0, 2)
        timeline_view.seekToFrame(playback_frame)
        assert _process_until(
            lambda: preview_player.property("position") == playback_frame
            and timeline_view.property("visiblePlayheadFrame") == playback_frame
        )
        QTest.keyClick(window, Qt.Key_Space)
        assert _process_until(lambda: preview_player.property("playing") is True)
        assert preview_player.property("position") >= playback_frame
        QTest.keyClick(window, Qt.Key_Space)
        assert _process_until(lambda: preview_player.property("playing") is False)
        timeline_view.seekToFrame(sequence_last_frame)
        assert _process_until(lambda: preview_player.property("position") == sequence_last_frame)
        QTest.keyClick(window, Qt.Key_Space)
        QCoreApplication.processEvents()
        assert preview_player.property("playing") is False
        assert preview_player.property("position") == sequence_last_frame
        controllers.timeline_structure.clearSequenceInOut()
        timeline_view.setProperty("pixelsPerFrame", 3.0)
        timeline_scroll.setProperty("contentX", 0.0)
        timeline_view.seekToFrame(0)
        assert _process_until(lambda: preview_player.property("position") == 0)

        image_source = tmp_path / "image" / "still.png"
        image_source.parent.mkdir()
        image = QImage(64, 36, QImage.Format.Format_RGB32)
        image.fill(0xFF336699)
        assert image.save(str(image_source))
        controllers.media.importFiles([QUrl.fromLocalFile(str(image_source))])
        assert _process_until(lambda: controllers.media.assetsModel.rowCount() == 2, timeout=20)
        image_asset = next(
            controllers.media.assetsModel.get(index)
            for index in range(controllers.media.assetsModel.rowCount())
            if controllers.media.assetsModel.get(index)["kind"] == "image"
        )
        assert _process_until(
            lambda: bool(
                controllers.media.assetsModel.get(
                    controllers.media.assetsModel.findRow("assetId", image_asset["assetId"])
                )["previewUrl"]
            ),
            timeout=20,
        )
        image_asset = controllers.media.assetsModel.get(
            controllers.media.assetsModel.findRow("assetId", image_asset["assetId"])
        )

        def asset_delegate(asset_id: str) -> QQuickItem:
            return next(
                item
                for item in _visual_items(media_panel)
                if item.objectName() == "mediaAssetDelegate" and item.property("assetId") == asset_id
            )

        assert _process_until(
            lambda: any(
                item.objectName() == "mediaAssetDelegate"
                and item.property("assetId") == image_asset["assetId"]
                for item in _visual_items(media_panel)
            )
        )
        image_delegate = asset_delegate(image_asset["assetId"])
        assert media_panel.property("viewMode") == "list"
        assert image_delegate.height() == 30
        assert image_delegate.property("viewMode") == "list"
        image_preview = image_delegate.findChild(QQuickItem, "assetPreviewImage")
        assert image_preview is not None
        assert (image_preview.width(), image_preview.height()) == (36, 22)
        assert (
            QUrl(image_preview.property("source")).toLocalFile()
            == QUrl(image_asset["previewUrl"]).toLocalFile()
        )

        view_mode_button = window.findChild(QQuickItem, "mediaViewModeButton")
        assert view_mode_button is not None
        assert window.findChild(QObject, "mediaViewModeMenu") is None
        assert window.findChild(QObject, "mediaListViewModeButton") is None
        assert window.findChild(QObject, "mediaThumbnailViewModeButton") is None
        assert window.findChild(QObject, "mediaLargeThumbnailViewModeButton") is None
        assert view_mode_button.width() == 28
        assert view_mode_button.property("iconKind") == "list"
        assert QMetaObject.invokeMethod(view_mode_button, "click")
        assert _process_until(
            lambda: media_panel.property("viewMode") == "thumbnails"
            and view_mode_button.property("iconKind") == "thumbnails"
        )
        thumbnail_delegate = asset_delegate(image_asset["assetId"])
        assert thumbnail_delegate.property("viewMode") == "thumbnails"
        assert thumbnail_delegate.height() == 84
        media_search.setProperty("text", "still")
        media_grid = window.findChild(QQuickItem, "mediaAssetGridView")
        assert media_grid is not None
        assert _process_until(lambda: media_grid.property("count") == 1)
        media_search.setProperty("text", "")
        assert _process_until(lambda: media_grid.property("count") == 2)
        thumbnail_render = window.grabWindow()
        assert not thumbnail_render.isNull()
        assert thumbnail_render.save(str(tmp_path / "media-thumbnail-view.png"))

        assert QMetaObject.invokeMethod(view_mode_button, "click")
        assert _process_until(
            lambda: media_panel.property("viewMode") == "large_thumbnails"
            and view_mode_button.property("iconKind") == "large_thumbnails"
        )
        large_delegate = asset_delegate(image_asset["assetId"])
        assert large_delegate.property("viewMode") == "large_thumbnails"
        assert large_delegate.height() == 132
        assert DesktopSettingsRepository().load().ui.asset_view_mode == "large_thumbnails"
        large_thumbnail_render = window.grabWindow()
        assert not large_thumbnail_render.isNull()
        assert large_thumbnail_render.save(str(tmp_path / "media-large-thumbnail-view.png"))

        assert QMetaObject.invokeMethod(view_mode_button, "click")
        assert _process_until(
            lambda: media_panel.property("viewMode") == "list"
            and view_mode_button.property("iconKind") == "list"
        )
        image_delegate = asset_delegate(image_asset["assetId"])
        _drag_quick_item(
            window,
            image_delegate,
            timeline_drop_area,
            QPointF(
                (first_clip["endFrame"] - 1) * 3.0,
                video_track["position"] * 73 + 36,
            ),
        )
        assert controllers.timeline_view.clipsModel.rowCount() == 2
        snapped_image = next(
            controllers.timeline_view.clipsModel.get(index)
            for index in range(controllers.timeline_view.clipsModel.rowCount())
            if controllers.timeline_view.clipsModel.get(index)["assetKind"] == "image"
        )
        assert snapped_image["trackId"] == video_track["trackId"]
        assert snapped_image["startFrame"] == first_clip["endFrame"]
        assert _process_until(
            lambda: bool(controllers.workspace.previewGraphPath)
            and Path(controllers.workspace.previewGraphPath) != initial_preview_graph
            and Path(controllers.workspace.previewGraphPath).is_file(),
            timeout=20,
        )
        assert initial_preview_graph.is_file()

        track_count = controllers.timeline_view.tracksModel.rowCount()
        _drag_quick_item(
            window,
            image_delegate,
            timeline_drop_area,
            QPointF(0, video_track["position"] * 73 + 36),
        )
        assert controllers.timeline_view.tracksModel.rowCount() == track_count + 1
        overlapping_image = next(
            controllers.timeline_view.clipsModel.get(index)
            for index in range(controllers.timeline_view.clipsModel.rowCount())
            if controllers.timeline_view.clipsModel.get(index)["assetKind"] == "image"
            and controllers.timeline_view.clipsModel.get(index)["startFrame"] == 0
        )
        assert overlapping_image["trackId"] != video_track["trackId"]

        subtitle_source = tmp_path / "subtitle" / "captions.srt"
        subtitle_source.parent.mkdir()
        subtitle_source.write_text(
            "1\n00:00:00,000 --> 00:00:00,800\n拖入的字幕\n",
            encoding="utf-8",
        )
        controllers.media.importFiles([QUrl.fromLocalFile(str(subtitle_source))])
        assert _process_until(lambda: controllers.media.assetsModel.rowCount() == 3, timeout=20)
        subtitle_asset = next(
            controllers.media.assetsModel.get(index)
            for index in range(controllers.media.assetsModel.rowCount())
            if controllers.media.assetsModel.get(index)["kind"] == "subtitle"
        )
        assert _process_until(
            lambda: any(
                item.objectName() == "mediaAssetDelegate"
                and item.property("assetId") == subtitle_asset["assetId"]
                for item in _visual_items(media_panel)
            )
        )
        subtitle_delegate = asset_delegate(subtitle_asset["assetId"])
        subtitle_icon = subtitle_delegate.findChild(QQuickItem, "assetKindIcon")
        assert subtitle_icon is not None
        assert subtitle_icon.property("iconName") == "subtitle"

        audio_source = tmp_path / "audio" / "tone.wav"
        audio_source.parent.mkdir()
        with wave.open(str(audio_source), "wb") as audio_file:
            audio_file.setnchannels(1)
            audio_file.setsampwidth(2)
            audio_file.setframerate(48000)
            audio_file.writeframes(b"\0\0" * 4800)
        controllers.media.importFiles([QUrl.fromLocalFile(str(audio_source))])
        assert _process_until(lambda: controllers.media.assetsModel.rowCount() == 4, timeout=20)
        audio_asset = next(
            controllers.media.assetsModel.get(index)
            for index in range(controllers.media.assetsModel.rowCount())
            if controllers.media.assetsModel.get(index)["kind"] == "audio"
        )

        asset_context_menu = window.findChild(QObject, "mediaAssetContextMenu")
        open_asset_folder = window.findChild(QQuickItem, "assetOpenFolderMenuItem")
        assert asset_context_menu is not None and open_asset_folder is not None
        for asset, source in (
            (video_asset, video_source),
            (audio_asset, audio_source),
            (image_asset, image_source),
            (subtitle_asset, subtitle_source),
        ):
            assert (
                Path(controllers.media.assetUrl(asset["assetId"]).toLocalFile()).resolve() == source.resolve()
            )
            media_panel.openAssetContextMenu(asset["assetId"])
            assert _process_until(lambda: asset_context_menu.property("visible"))
            assert open_asset_folder.isVisible()
            assert open_asset_folder.property("text") == "打开素材所在文件夹"
            if asset["kind"] == "subtitle":
                asset_menu_render = window.grabWindow()
                asset_menu_screenshot = tmp_path / "asset-context-menu-open-folder.png"
                assert not asset_menu_render.isNull()
                assert asset_menu_render.save(str(asset_menu_screenshot))
                assert asset_menu_screenshot.is_file() and asset_menu_screenshot.stat().st_size > 0
            assert QMetaObject.invokeMethod(open_asset_folder, "click")
            assert _process_until(lambda: not asset_context_menu.property("visible"))
        assert opened_folders == [
            video_source.parent.resolve(),
            audio_source.parent.resolve(),
            image_source.parent.resolve(),
            subtitle_source.parent.resolve(),
        ]
        audio_track = next(
            controllers.timeline_view.tracksModel.get(index)
            for index in range(controllers.timeline_view.tracksModel.rowCount())
            if controllers.timeline_view.tracksModel.get(index)["kind"] == "audio"
        )
        track_count = controllers.timeline_view.tracksModel.rowCount()
        controllers.timeline_clips.dropAssets(
            [subtitle_asset["assetId"]],
            audio_track["trackId"],
            audio_track["position"],
            0,
            3.0,
            0,
            True,
            False,
        )
        assert controllers.timeline_view.tracksModel.rowCount() == track_count + 1
        assert _process_until(lambda: controllers.subtitle_view.subtitlePlacementsModel.rowCount() == 1)
        placement = controllers.subtitle_view.subtitlePlacementsModel.get(0)
        assert placement["audioTrackPosition"] == audio_track["position"]
        for _ in range(10):
            QCoreApplication.processEvents()
            time.sleep(0.01)
        rendered = window.grabWindow()
        screenshot = tmp_path / "drag-drop-timeline.png"
        assert not rendered.isNull() and rendered.save(str(screenshot))

        long_timeline_frame = 2 * 60 * 60 * 25
        controllers.timeline_clips.dropAssets(
            [image_asset["assetId"]],
            video_track["trackId"],
            video_track["position"],
            long_timeline_frame,
            3.0,
            0,
            True,
            False,
        )
        assert controllers.workspace.timelineDurationFrames > long_timeline_frame
        timeline_view.fitTimeline()
        QCoreApplication.processEvents()
        assert abs(timeline_scroll.property("contentWidth") - timeline_scroll.width()) <= 2
        assert timeline_ruler.property("majorStepFrames") >= 5 * 60 * 25
        zoom_started = time.monotonic()
        for index in range(30):
            timeline_view.setTimelineZoom(
                0.02 if index % 2 == 0 else 0.04,
                long_timeline_frame / 2,
                timeline_scroll.width() / 2,
            )
            QCoreApplication.processEvents()
        assert time.monotonic() - zoom_started < 2.0
        assert not timeline_ruler.childItems()
        timeline_view.fitTimeline()
        QCoreApplication.processEvents()
        long_render = window.grabWindow()
        assert not long_render.isNull()
        assert long_render.save(str(tmp_path / "long-timeline-ruler.png"))

        online_delegate = next(
            item
            for item in _visual_items(media_panel)
            if item.objectName() == "mediaAssetDelegate" and item.property("status") == "online"
        )
        context_point = online_delegate.mapToScene(
            QPointF(online_delegate.width() / 2, online_delegate.height() / 2)
        )
        context_position = QPoint(round(context_point.x()), round(context_point.y()))
        QTest.mouseClick(
            window,
            Qt.RightButton,
            Qt.NoModifier,
            context_position,
            delay=20,
        )
        asset_context_menu = window.findChild(QObject, "mediaAssetContextMenu")
        add_at_playhead = window.findChild(QQuickItem, "assetAddAtPlayheadMenuItem")
        assert asset_context_menu is not None and _process_until(
            lambda: asset_context_menu.property("visible")
        )
        assert add_at_playhead is not None and add_at_playhead.isVisible()
        clip_count = controllers.timeline_view.clipsModel.rowCount()
        assert QMetaObject.invokeMethod(add_at_playhead, "click")
        assert _process_until(lambda: controllers.timeline_view.clipsModel.rowCount() == clip_count + 1)
        assert _process_until(lambda: not asset_context_menu.property("visible"))
        status_message = window.findChild(QQuickItem, "workspaceStatusMessage")
        assert status_message is not None
        assert str(status_message.property("text")).startswith("已将")
    finally:
        controllers.shutdown()
        engine.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        QCoreApplication.processEvents()


def test_transcript_button_runs_real_timeline_chain_and_opens_generated_subtitles(
    tmp_path: Path,
    monkeypatch,
) -> None:
    fake_cli = tmp_path / "timeline_faster_whisper.py"
    fake_cli.write_text(
        """from pathlib import Path
import sys
import time

output = Path(sys.argv[sys.argv.index('-o') + 1])
output.mkdir(parents=True, exist_ok=True)
print('25%', flush=True)
time.sleep(0.15)
(output / 'timeline.srt').write_text(
    '1\\n00:00:00,100 --> 00:00:00,800\\nTimeline button output\\n',
    encoding='utf-8-sig',
)
print('100%', flush=True)
""",
        encoding="utf-8",
    )
    settings_repository = ServiceSettingsRepository()
    settings = settings_repository.load()
    settings.asr = AsrSettings(
        engine="faster_whisper_cli",
        cli_path=str(fake_cli),
        model="tiny.en",
        device="cpu",
        language="en",
    )
    settings_repository.save(settings)

    source = tmp_path / "timeline-source.mp4"
    generate_real_media(source, RuntimeContext.discover().paths)
    app = QGuiApplication.instance() or QGuiApplication([])
    configure_application_font(app)
    engine, controllers = create_engine(app)
    try:
        controllers.workspace_project.createProject(
            QUrl.fromLocalFile(str(tmp_path)).toString(),
            "Timeline Transcription",
        )
        sequence_id = controllers.workspace.activeSequenceId
        controllers.timeline_clips.importFilesToTimeline(
            [QUrl.fromLocalFile(str(source))],
            "",
            0,
            0,
            3.0,
            0,
            True,
            True,
        )
        assert _process_until(
            lambda: controllers.timeline_view.clipsModel.rowCount() == 1,
            timeout=20,
        ), {
            "model_clip_count": controllers.timeline_view.clipsModel.rowCount(),
            "timeline_clip_ids": [
                clip.id
                for clip in controllers.session.state.binding.require_timeline().state.clips
            ],
            "tasks": [
                controllers.tasks.tasksModel.get(index)
                for index in range(controllers.tasks.tasksModel.rowCount())
            ],
            "pending_import_tasks": dict(
                controllers.session.state.assets.pending_import_tasks
            ),
            "pending_import_batches": list(
                controllers.session.state.assets.pending_import_batches
            ),
            "last_error_id": controllers.session.state.presentation.last_error_id,
            "status": controllers.session.state.presentation.status_message,
        }

        window = engine.rootObjects()[0]
        page_loader = window.findChild(QQuickItem, "pageLoader")
        assert page_loader is not None
        assert _process_until(
            lambda: page_loader.property("item") is not None
            and page_loader.property("item").objectName() == "workspace"
        )
        workspace = page_loader.property("item")
        assert workspace is not None
        navigation = workspace.findChild(QQuickItem, "workspaceNavigation")
        assert navigation is not None
        assert _process_until(
            lambda: any(
                item.objectName() == "navigationItem_transcript" for item in _visual_items(navigation)
            )
        )
        transcript_navigation = next(
            item for item in _visual_items(navigation) if item.objectName() == "navigationItem_transcript"
        )
        assert transcript_navigation is not None
        assert QMetaObject.invokeMethod(transcript_navigation, "click")
        assert _process_until(lambda: workspace.property("activeMode") == "transcript")
        transcribe_button = workspace.findChild(QQuickItem, "transcribeTimelineButton")
        model_select = workspace.findChild(QQuickItem, "transcriptionModelSelect")
        model_detail = workspace.findChild(QQuickItem, "transcriptionModelDetail")
        device_select = workspace.findChild(QQuickItem, "transcriptionDeviceSelect")
        parallel_select = workspace.findChild(QQuickItem, "transcriptionParallelSelect")
        assert transcribe_button is not None
        assert model_select is not None and model_select.isVisible()
        assert model_detail is not None and model_detail.isVisible()
        assert "tiny.en" in model_detail.property("text")
        assert device_select is not None and device_select.isVisible()
        assert parallel_select is not None and parallel_select.isVisible()
        assert model_select.property("currentValue") == "tiny.en"
        plan_summary = controllers.subtitle_transcription.transcriptionPlanSummary
        assert plan_summary["available"] is True
        assert plan_summary["sourceCount"] == 1
        assert plan_summary["regionCount"] == 1
        assert plan_summary["recognitionSeconds"] > 0
        progress_snapshots: list[float] = []

        def capture_transcription_progress() -> None:
            row = controllers.tasks.latestTask("transcribe", sequence_id)
            if row.get("hasOverallProgress"):
                progress_snapshots.append(float(row["overallProgressValue"]))

        controllers.tasks.tasksChanged.connect(capture_transcription_progress)
        assert transcribe_button.isVisible() and transcribe_button.property("enabled") is True
        assert QMetaObject.invokeMethod(transcribe_button, "click")

        def transcription_completed() -> bool:
            return any(
                isinstance(task.command, TranscribeSequenceCommand) and task.status == TaskStatus.COMPLETED
                for task in controllers.session.state.binding.current.list_tasks()
            )

        assert _process_until(transcription_completed, timeout=20)
        transcription_task = next(
            task
            for task in controllers.session.state.binding.current.list_tasks()
            if isinstance(task.command, TranscribeSequenceCommand)
        )
        assert transcription_task.command.plan.asr.model == "tiny.en"
        assert transcription_task.command.plan.timeline_signature != "legacy"
        assert _process_until(lambda: bool(progress_snapshots), timeout=5)
        assert progress_snapshots == sorted(progress_snapshots)
        documents = controllers.session.state.binding.current.list_subtitle_documents(sequence_id=sequence_id)
        assert len(documents) == 1
        assert documents[0].purpose == "sequence_transcript"
        assert not (
            controllers.session.state.binding.current.project_dir
            / "generated"
            / "audio"
            / f"{sequence_id}-transcription.wav"
        ).exists()
        segments = controllers.session.state.binding.current.list_subtitle_segments(documents[0].id)
        assert [segment.text for segment in segments] == ["Timeline button output"]
        words = controllers.session.state.binding.current.list_subtitle_words(documents[0].id)
        assert [word.text for word in words] == ["Timeline", "button", "output"]
        assert all(word.timing_source == "estimated" for word in words)
        subtitle_track = next(
            track
            for track in controllers.session.state.binding.current.load_timeline(sequence_id).tracks
            if track.kind == TrackKind.SUBTITLE
        )
        assert len(controllers.session.state.binding.current.list_subtitle_placements(subtitle_track.id)) == 1

        result_panel = workspace.findChild(QQuickItem, "transcriptResultPanel")
        open_subtitles = workspace.findChild(QQuickItem, "transcriptOpenSubtitleButton")
        assert _process_until(
            lambda: result_panel is not None
            and result_panel.isVisible()
            and open_subtitles is not None
            and open_subtitles.isVisible()
        )
        assert workspace.findChild(QQuickItem, "transcriptWordEditor") is None
        assert workspace.findChild(QQuickItem, "transcriptWordSegmentList") is None
        assert workspace.findChild(QQuickItem, "rippleDeleteTranscriptWordsButton") is None
        assert not any(
            item.objectName().startswith("transcriptWordItem_") for item in _visual_items(workspace)
        )
        assert QMetaObject.invokeMethod(open_subtitles, "click")
        transcript_tabs = workspace.findChild(QQuickItem, "transcriptWorkspaceTabs")
        assert transcript_tabs is not None
        assert _process_until(
            lambda: workspace.property("activeMode") == "transcript"
            and transcript_tabs.property("currentIndex") == 1
        )
        subtitle_list = workspace.findChild(QQuickItem, "subtitleSegmentList")
        assert subtitle_list is not None and subtitle_list.isVisible()
        controllers.subtitle_view.selectSubtitleSegment(segments[0].id, False)
        subtitle_text_editor = workspace.findChild(QQuickItem, "subtitleSegmentTextEditor")
        subtitle_save = workspace.findChild(QQuickItem, "subtitleSegmentSaveButton")
        assert subtitle_text_editor is not None and subtitle_save is not None
        subtitle_text_editor.forceActiveFocus()
        assert _process_until(lambda: subtitle_text_editor.property("activeFocus") is True)
        subtitle_text_editor.setProperty("text", "Timeline button draft")
        controllers.language_settings.selectGlossaryTerm("")
        QCoreApplication.processEvents()
        assert subtitle_text_editor.property("text") == "Timeline button draft"
        assert QMetaObject.invokeMethod(subtitle_save, "click")
        assert _process_until(
            lambda: controllers.session.state.binding.current.list_subtitle_segments(documents[0].id)[0].text
            == "Timeline button draft"
        )
        rendered = window.grabWindow()
        screenshot = tmp_path / "timeline-transcription-result.png"
        assert not rendered.isNull() and rendered.save(str(screenshot))
    finally:
        controllers.shutdown()
        engine.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        QCoreApplication.processEvents()


def test_large_transcription_avoids_word_editor_and_keeps_native_preview_alive(
    tmp_path: Path,
    monkeypatch,
) -> None:
    fake_cli = tmp_path / "large_transcript_faster_whisper.py"
    fake_cli.write_text(
        """from pathlib import Path
import sys

def stamp(milliseconds):
    hours, remainder = divmod(milliseconds, 3_600_000)
    minutes, remainder = divmod(remainder, 60_000)
    seconds, millis = divmod(remainder, 1_000)
    return f'{hours:02d}:{minutes:02d}:{seconds:02d},{millis:03d}'

cues = []
for index in range(3000):
    start = index * 100
    end = start + 80
    cues.append(
        f'{index + 1}\\n{stamp(start)} --> {stamp(end)}\\n'
        f'word{index} extra\\n'
    )
output = Path(sys.argv[sys.argv.index('-o') + 1])
output.mkdir(parents=True, exist_ok=True)
(output / 'large.srt').write_text(
    '\\n'.join(cues),
    encoding='utf-8-sig',
)
print('100%', flush=True)
""",
        encoding="utf-8",
    )
    settings_repository = ServiceSettingsRepository()
    settings = settings_repository.load()
    settings.asr = AsrSettings(
        engine="faster_whisper_cli",
        cli_path=str(fake_cli),
        model="tiny.en",
        device="cpu",
        language="en",
        parallel_chunks=1,
    )
    settings_repository.save(settings)

    paths = RuntimeContext.discover().paths
    source = tmp_path / "large-transcript-source.m4a"
    generated = subprocess.run(
        [
            str(paths.ffmpeg),
            "-y",
            "-hide_banner",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=300",
            "-c:a",
            "aac",
            "-b:a",
            "24k",
            str(source),
        ],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert generated.returncode == 0, generated.stderr

    app = QGuiApplication.instance() or QGuiApplication([])
    configure_application_font(app)
    engine, controllers = create_engine(app)
    delivery_errors: list[str] = []
    controllers.tasks.errorOccurred.connect(delivery_errors.append)
    try:
        controllers.workspace_project.createProject(
            QUrl.fromLocalFile(str(tmp_path)).toString(),
            "Large Timeline Transcription",
        )
        sequence_id = controllers.workspace.activeSequenceId
        controllers.timeline_clips.importFilesToTimeline(
            [QUrl.fromLocalFile(str(source))],
            "",
            0,
            0,
            3.0,
            0,
            True,
            True,
        )
        assert _process_until(
            lambda: controllers.timeline_view.clipsModel.rowCount() == 1,
            timeout=20,
        )

        window = engine.rootObjects()[0]
        window.setWidth(1600)
        window.setHeight(980)
        page_loader = window.findChild(QQuickItem, "pageLoader")
        assert page_loader is not None
        assert _process_until(
            lambda: page_loader.property("item") is not None
            and page_loader.property("item").objectName() == "workspace"
        )
        workspace = page_loader.property("item")
        navigation = workspace.findChild(QQuickItem, "workspaceNavigation")
        transcript_navigation = next(
            item for item in _visual_items(navigation) if item.objectName() == "navigationItem_transcript"
        )
        assert QMetaObject.invokeMethod(transcript_navigation, "click")
        assert _process_until(lambda: workspace.property("activeMode") == "transcript")
        transcribe_button = workspace.findChild(
            QQuickItem,
            "transcribeTimelineButton",
        )
        assert transcribe_button is not None
        assert QMetaObject.invokeMethod(transcribe_button, "click")

        def transcription_settled() -> bool:
            return bool(delivery_errors) or controllers.tasks.latestTask("transcribe", sequence_id).get(
                "status"
            ) in {
                TaskStatus.COMPLETED.value,
                TaskStatus.FAILED.value,
                TaskStatus.CANCELLED.value,
            }

        assert _process_until(transcription_settled, timeout=90)
        task_row = controllers.tasks.latestTask("transcribe", sequence_id)
        assert task_row.get("status") == TaskStatus.COMPLETED.value, {
            "task": task_row,
            "deliveryErrors": delivery_errors,
            "eventCursor": controllers.session.state.tasks.cursor,
            "eventsAfterCursor": [
                (event.cursor, event.event_type, event.revision, event.payload.get("status"))
                for event in controllers.session.state.binding.current.task_events_after(
                    controllers.session.state.tasks.cursor
                )
            ],
            "projectedTasks": [
                (task.id, task.status.value, task.revision)
                for task in controllers.session.state.tasks.items.values()
                if isinstance(task.command, TranscribeSequenceCommand)
            ],
            "projectTasks": [
                (task.id, task.status.value, task.revision)
                for task in controllers.session.state.binding.current.list_tasks()
                if isinstance(task.command, TranscribeSequenceCommand)
            ],
        }
        assert any(
            isinstance(task.command, TranscribeSequenceCommand) and task.status == TaskStatus.COMPLETED
            for task in controllers.session.state.binding.current.list_tasks()
        )
        documents = controllers.session.state.binding.current.list_subtitle_documents(sequence_id=sequence_id)
        document = next(item for item in documents if item.purpose == "sequence_transcript")
        assert len(controllers.session.state.binding.current.list_subtitle_segments(document.id)) == 3000
        assert len(controllers.session.state.binding.current.list_subtitle_words(document.id)) == 6000
        assert controllers.subtitle_view.selectedDocumentId == ""
        assert controllers.subtitle_view.subtitleSegmentsModel.rowCount() == 0
        result_panel = workspace.findChild(QQuickItem, "transcriptResultPanel")
        assert _process_until(lambda: result_panel is not None and result_panel.isVisible())
        assert workspace.findChild(QQuickItem, "transcriptWordEditor") is None
        assert workspace.findChild(QQuickItem, "transcriptWordSegmentList") is None
        assert workspace.findChild(QQuickItem, "rippleDeleteTranscriptWordsButton") is None
        assert not any(
            item.objectName().startswith("transcriptWordItem_") for item in _visual_items(workspace)
        )

        preview = workspace.findChild(QQuickItem, "previewPlayer")
        assert preview is not None
        assert _process_until(
            lambda: preview.property("duration") > 0 and not preview.property("errorString"),
            timeout=30,
        )
        for _ in range(200):
            QCoreApplication.processEvents()
            time.sleep(0.01)
        assert controllers.workspace.hasProject is True
        assert preview.property("errorString") == ""
        rendered = window.grabWindow()
        screenshot = tmp_path / "large-transcription-without-word-editor.png"
        assert not rendered.isNull() and rendered.save(str(screenshot))
    finally:
        controllers.shutdown()
        engine.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        QCoreApplication.processEvents()


def test_edit_comparison_button_switches_views_and_shows_gray_cut_ranges(tmp_path: Path) -> None:
    from mediaflow.domain.edit_comparison import CutFrameRange
    from mediaflow.domain.project import ProjectProfile

    app = QGuiApplication.instance() or QGuiApplication([])
    application = EditorApplication()
    project_path = tmp_path / "comparison-project"
    source = tmp_path / "source.mp4"
    generate_real_media(source, RuntimeContext.discover().paths, width=320, height=180)
    with application.create_project(project_path, "剪辑对照", ProjectProfile(fps_numerator=25)) as project:
        asset = project.import_external_asset(source)
        sequence_id = project.get_project().main_sequence_id
        timeline = project.timeline(sequence_id)
        track = timeline.add_track(TrackKind.VIDEO, "视频")
        timeline.add_clip(track_id=track.id, asset_id=asset.id, timeline_start=0,
                          source_in=0, duration=25)
        before = project.apply_timeline_cuts(sequence_id, [CutFrameRange(start_frame=5, end_frame=10)])
        user_short = project.create_short_sequence("自建 · 剪辑前")
    engine, controllers = create_engine(app, DesktopPresentationApplication(application))
    try:
        controllers.workspace_project.openProject(QUrl.fromLocalFile(str(project_path)).toString())
        assert _process_until(lambda: controllers.workspace.hasProject)
        root = engine.rootObjects()[0]
        comparison_buttons = [
            item for item in _visual_items(root.contentItem())
            if item.objectName() == "timelineEditComparisonButton" and item.property("visible")
        ]
        assert len(comparison_buttons) == 1
        assert {
            controllers.workspace.sequencesModel.get(index)["sequenceId"]
            for index in range(controllers.workspace.sequencesModel.rowCount())
        } == {sequence_id, user_short.id}
        tabs = {
            item.objectName(): item for item in _visual_items(root.contentItem())
            if item.objectName().startswith("sequenceTab_")
        }
        assert f"sequenceTab_{before.id}" not in tabs
        main_tab = tabs[f"sequenceTab_{sequence_id}"]
        assert main_tab.property("checked") is True
        button = comparison_buttons[0]
        assert button.property("text") == "查看剪辑前"
        assert button.property("checked") is False
        assert controllers.workspace.timelineDurationFrames == 20
        assert QMetaObject.invokeMethod(button, "clicked")
        assert _process_until(lambda: controllers.workspace.activeSequenceId == before.id)
        assert controllers.workspace.timelineDurationFrames == 25
        assert controllers.workspace.actionCapabilities["canEdit"] is False
        assert controllers.workspace.selectedSequenceId == sequence_id
        assert main_tab.property("checked") is True
        assert controllers.workspace.canArchiveActiveSequence is False
        assert button.property("text") == "返回剪辑后"
        assert button.property("checked") is True
        assert controllers.workspace.editComparison["ranges"] == [{"start_frame": 5, "end_frame": 10}]
        def gray_ranges():
            return [item for item in _visual_items(root.contentItem())
                    if item.objectName() == "timelineExcludedRange"]
        assert _process_until(lambda: bool(gray_ranges()))
        gray = gray_ranges()[0]
        color = gray.property("color")
        assert color.red() == color.green() == color.blue()
        assert gray.property("width") > 0 and gray.property("opacity") > 0.5
        assert QMetaObject.invokeMethod(button, "clicked")
        assert _process_until(lambda: controllers.workspace.activeSequenceId == sequence_id)
        assert controllers.workspace.timelineDurationFrames == 20
        assert controllers.workspace.actionCapabilities["canEdit"] is True
        assert controllers.workspace.editComparison["ranges"] == []
        assert controllers.workspace.selectedSequenceId == sequence_id
        assert main_tab.property("checked") is True
        assert button.property("text") == "查看剪辑前"
        assert button.property("checked") is False
        assert QMetaObject.invokeMethod(tabs[f"sequenceTab_{user_short.id}"], "clicked")
        assert _process_until(lambda: controllers.workspace.activeSequenceId == user_short.id)
        assert controllers.workspace.selectedSequenceId == user_short.id
        assert not button.isVisible()
        assert QMetaObject.invokeMethod(main_tab, "clicked")
        assert _process_until(lambda: controllers.workspace.activeSequenceId == sequence_id)
        assert button.isVisible()
        assert controllers.session.state.binding.require_current().get_sequence(before.id).cut_comparison
    finally:
        controllers.shutdown()
        engine.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        QCoreApplication.processEvents()


def test_timeline_clip_click_toggles_selection_without_deselecting_drags(tmp_path: Path) -> None:
    app = QGuiApplication.instance() or QGuiApplication([])
    configure_application_font(app)
    desktop_repository = DesktopSettingsRepository()
    desktop_settings = desktop_repository.load()
    desktop_settings.ui.workspace_tour_completed = True
    desktop_repository.save(desktop_settings)
    source = tmp_path / "still.png"
    image = QImage(64, 36, QImage.Format.Format_RGB32)
    image.fill(QColor("#336699"))
    assert image.save(str(source))
    application = EditorApplication()
    project_path = tmp_path / "selection-project"
    with application.create_project(project_path, "片段选择") as project:
        asset = project.import_external_asset(source)
        sequence_id = project.get_project().main_sequence_id
        timeline = project.timeline(sequence_id)
        track = timeline.add_track(TrackKind.VIDEO, "视频")
        first = timeline.add_clip(
            track_id=track.id, asset_id=asset.id, timeline_start=0, source_in=0, duration=100
        )
        second = timeline.add_clip(
            track_id=track.id, asset_id=asset.id, timeline_start=100, source_in=0, duration=100
        )
    engine, controllers = create_engine(app, DesktopPresentationApplication(application))
    try:
        controllers.workspace_project.openProject(QUrl.fromLocalFile(str(project_path)).toString())
        window = engine.rootObjects()[0]
        window.setWidth(1600)
        window.setHeight(980)
        assert _process_until(lambda: window.findChild(QQuickItem, "timelinePanel") is not None)
        timeline_view = window.findChild(QQuickItem, "timelinePanel")
        assert QMetaObject.invokeMethod(timeline_view, "fitTimeline")
        timeline_view.setProperty("snapEnabled", False)

        def clip_item(clip_id: str) -> QQuickItem:
            return next(
                item for item in _visual_items(timeline_view)
                if item.objectName() == "timelineClip" and item.property("clipId") == clip_id
            )

        def click(item: QQuickItem, modifiers=Qt.NoModifier, button=Qt.LeftButton) -> None:
            point = item.mapToScene(QPointF(item.width() / 2, item.height() / 2)).toPoint()
            QTest.mouseClick(window, button, modifiers, point)
            QCoreApplication.processEvents()

        assert _process_until(lambda: len([
            item for item in _visual_items(timeline_view)
            if item.objectName() == "timelineClip" and item.isVisible()
        ]) == 2)
        controllers.timeline_view.clearSelection()
        click(clip_item(first.id))
        assert controllers.timeline_view.selectedClipIds == [first.id]
        click(clip_item(first.id))
        assert controllers.timeline_view.selectedClipIds == []
        assert controllers.timeline_view.selectedClipData == {}
        click(clip_item(first.id))
        click(clip_item(second.id))
        assert controllers.timeline_view.selectedClipIds == [second.id]
        click(clip_item(first.id), Qt.ControlModifier)
        assert set(controllers.timeline_view.selectedClipIds) == {first.id, second.id}
        click(clip_item(first.id), Qt.ControlModifier)
        assert controllers.timeline_view.selectedClipIds == [second.id]

        item = clip_item(second.id)
        start = item.mapToScene(QPointF(item.width() / 2, item.height() / 2)).toPoint()
        QTest.mousePress(window, Qt.LeftButton, Qt.NoModifier, start)
        QTest.mouseMove(window, start + QPoint(16, 0), delay=20)
        QTest.mouseMove(window, start + QPoint(48, 0), delay=20)
        QTest.mouseRelease(window, Qt.LeftButton, Qt.NoModifier, start + QPoint(48, 0))
        assert _process_until(lambda: clip_item(second.id).property("startFrame") > 100)
        assert controllers.timeline_view.selectedClipIds == [second.id]
        click(clip_item(second.id))
        assert controllers.timeline_view.selectedClipIds == []

        timeline_view.setProperty("multiSelectMode", True)
        click(clip_item(first.id))
        click(clip_item(second.id))
        assert set(controllers.timeline_view.selectedClipIds) == {first.id, second.id}
        click(clip_item(first.id))
        assert controllers.timeline_view.selectedClipIds == [second.id]
        click(clip_item(second.id))
        assert controllers.timeline_view.selectedClipIds == []
        timeline_view.setProperty("multiSelectMode", False)
        click(clip_item(first.id))
        click(clip_item(first.id), button=Qt.RightButton)
        context_menu = timeline_view.findChild(QObject, "timelineClipContextMenu")
        assert _process_until(lambda: context_menu.property("visible") is True)
        assert controllers.timeline_view.selectedClipIds == [first.id]
        assert QMetaObject.invokeMethod(context_menu, "close")
        QCoreApplication.processEvents()

        controllers.timeline_structure.undo()
        assert _process_until(lambda: clip_item(second.id).property("startFrame") == 100)
        controllers.timeline_view.selectClip(first.id)
        controllers.timeline_view.selectClip(second.id, True)
        controllers.timeline_structure.createCompoundClip()
        assert _process_until(lambda: controllers.timeline_view.compoundClipsModel.rowCount() == 1)
        compound = next(
            item for item in _visual_items(timeline_view)
            if item.objectName() == "timelineCompoundClip" and item.isVisible()
        )
        compound_id = compound.property("compoundId")
        click(compound)
        assert controllers.timeline_view.selectedCompoundId == ""
        assert controllers.timeline_view.selectedClipIds == []
        click(compound)
        assert controllers.timeline_view.selectedCompoundId == compound_id
        assert set(controllers.timeline_view.selectedClipIds) == {first.id, second.id}
    finally:
        controllers.shutdown()
        engine.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        QCoreApplication.processEvents()


@pytest.mark.parametrize("playhead_frame", [30, 120])
def test_timeline_marker_context_menu_preserves_playhead_and_has_toolbar_action(
    tmp_path: Path, playhead_frame: int
) -> None:
    app = QGuiApplication.instance() or QGuiApplication([])
    configure_application_font(app)
    desktop_repository = DesktopSettingsRepository()
    desktop_settings = desktop_repository.load()
    desktop_settings.ui.workspace_tour_completed = True
    desktop_repository.save(desktop_settings)
    source = tmp_path / "still.png"
    image = QImage(64, 36, QImage.Format.Format_RGB32)
    image.fill(QColor("#336699"))
    assert image.save(str(source))
    application = EditorApplication()
    project_path = tmp_path / "marker-project"
    with application.create_project(project_path, "标记交互") as project:
        asset = project.import_external_asset(source)
        sequence_id = project.get_project().main_sequence_id
        timeline = project.timeline(sequence_id)
        track = timeline.add_track(TrackKind.VIDEO, "视频")
        timeline.add_track(TrackKind.VIDEO, "空轨")
        timeline.add_clip(
            track_id=track.id, asset_id=asset.id, timeline_start=0, source_in=0, duration=400
        )
        marker = timeline.add_marker(120, "检查点")
        marked_range = timeline.add_range(160, 220, "检查区间")
    engine, controllers = create_engine(app, DesktopPresentationApplication(application))
    try:
        controllers.workspace_project.openProject(QUrl.fromLocalFile(str(project_path)).toString())
        assert _process_until(lambda: controllers.workspace.hasProject)
        window = engine.rootObjects()[0]
        window.setWidth(1600)
        window.setHeight(1000)
        assert _process_until(lambda: window.findChild(QQuickItem, "timelinePanel") is not None)
        timeline_view = window.findChild(QQuickItem, "timelinePanel")
        assert timeline_view is not None
        assert _process_until(
            lambda: any(item.objectName() == "timelineMarker" for item in _visual_items(timeline_view))
        )
        assert QMetaObject.invokeMethod(timeline_view, "fitTimeline")
        assert QMetaObject.invokeMethod(timeline_view, "seekToFrame", Q_ARG("QVariant", playhead_frame))
        assert _process_until(lambda: timeline_view.property("visiblePlayheadFrame") == playhead_frame)
        seek_requests = QSignalSpy(timeline_view.seekRequested)
        context_menu = timeline_view.findChild(QObject, "timelineItemContextMenu")
        assert context_menu is not None

        for object_name, expected_id, selection, offset in (
            ("timelineMarker", marker.id, "selectedMarkerId", QPointF(5, 8)),
            ("timelineRange", marked_range.id, "selectedRangeId", None),
        ):
            item = next(item for item in _visual_items(timeline_view) if item.objectName() == object_name)
            point = item.mapToScene(offset or QPointF(item.width() / 2, item.height() * 0.75)).toPoint()
            controllers.timeline_view.clearSelection()
            QTest.mouseClick(window, Qt.RightButton, Qt.NoModifier, point)
            assert _process_until(lambda: context_menu.property("visible") is True)
            assert seek_requests.count() == 0
            assert timeline_view.property("visiblePlayheadFrame") == playhead_frame
            assert getattr(controllers.timeline_view, selection) == expected_id
            assert QMetaObject.invokeMethod(context_menu, "close")
            QCoreApplication.processEvents()

        marker_item = next(
            item for item in _visual_items(timeline_view) if item.objectName() == "timelineMarker"
        )
        point = marker_item.mapToScene(QPointF(5, 8)).toPoint()
        QTest.mouseClick(window, Qt.LeftButton, Qt.NoModifier, point)
        assert _process_until(lambda: timeline_view.property("visiblePlayheadFrame") == 120)
        assert seek_requests.count() == 1
        assert seek_requests.at(0) == [120]
        assert QMetaObject.invokeMethod(timeline_view, "seekToFrame", Q_ARG("QVariant", 80))
        assert _process_until(lambda: timeline_view.property("visiblePlayheadFrame") == 80)
        add_marker_button = timeline_view.findChild(QQuickItem, "timelineAddMarkerButton")
        assert add_marker_button is not None and add_marker_button.isVisible()
        assert add_marker_button.property("iconName") == "marker"
        assert add_marker_button.property("usesLucideIcon") is True
        assert QMetaObject.invokeMethod(add_marker_button, "click")
        assert _process_until(lambda: controllers.timeline_view.timelineMarkersModel.rowCount() == 2)
        assert any(
            controllers.timeline_view.timelineMarkersModel.get(index)["frame"] == 80
            for index in range(2)
        )
    finally:
        controllers.shutdown()
        engine.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        QCoreApplication.processEvents()


def test_qml_title_bar_uses_the_mediaflow_pro_product_name(
    tmp_path: Path,
    monkeypatch,
) -> None:
    app = QGuiApplication.instance() or QGuiApplication([])
    QCoreApplication.setApplicationName(PRODUCT_NAME)
    configure_application_font(app)
    engine, controllers = create_engine(app)
    try:
        root = engine.rootObjects()[0]
        product_name = root.findChild(QQuickItem, "applicationProductName")

        assert product_name is not None
        assert product_name.property("text") == "MediaFlow Pro"
    finally:
        controllers.shutdown()
        engine.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        QCoreApplication.processEvents()


@pytest.mark.integration
def test_qml_real_project_chain_is_visible_in_models(tmp_path: Path, monkeypatch) -> None:
    mlt_environment_before = {
        name: _windows_environment(name) for name in ("MLT_DATA", "MLT_REPOSITORY", "MLT_REPOSITORY_DENY")
    }
    dll_directory_before = _windows_dll_directory()
    app = QGuiApplication.instance() or QGuiApplication([])
    QCoreApplication.setApplicationName(PRODUCT_NAME)
    configure_application_font(app)
    engine, controllers = create_engine(app)
    try:
        controllers.workspace_project.createProject(QUrl.fromLocalFile(str(tmp_path)).toString(), "UI Test")
        assert controllers.workspace.hasProject is True
        assert controllers.workspace.sequencesModel.rowCount() == 1
        assert controllers.timeline_view.tracksModel.rowCount() == 0

        assert _process_until(
            lambda: any(
                option["value"] == "software" and "h264" in option["formats"]
                for option in controllers.export.encoderPolicyOptions
            )
        )
        assert (
            next(
                option["label"]
                for option in controllers.export.encoderPolicyOptions
                if option["value"] == "software" and "h264" in option["formats"]
            )
            == "H.264 软件"
        )
        assert controllers.export.subtitleTrackOptions[0]["label"] == "不烧录"

        source = tmp_path / "ui-source.mp4"
        generate_real_media(source, RuntimeContext.discover().paths, width=320, height=180)
        handler = partial(SimpleHTTPRequestHandler, directory=str(tmp_path))
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        server_thread = threading.Thread(target=server.serve_forever, daemon=True)
        server_thread.start()
        try:
            download_url = f"http://127.0.0.1:{server.server_address[1]}/{source.name}"
            controllers.downloads.analyzeDownloadUrl(download_url)
            analyze_deadline = time.monotonic() + 20
            while time.monotonic() < analyze_deadline and not controllers.downloads.downloadPlanReady:
                QCoreApplication.processEvents()
                time.sleep(0.02)
            assert controllers.downloads.downloadPlanReady is True
            assert controllers.downloads.downloadPlanData["title"] == "ui-source"
            assert controllers.downloads.downloadPlanData["source_url"] == download_url
            assert controllers.settings.settingsData["lastDownloadUrl"] == download_url
            collection_plan = YtDlpDownloadService._plan_from_info(
                {
                    "_type": "playlist",
                    "id": "visible-course",
                    "title": "Visible Course",
                    "extractor_key": "YoutubeTab",
                    "entries": [
                        {
                            "id": "visible",
                            "title": "Visible Lesson",
                            "webpage_url": download_url,
                        },
                        None,
                    ],
                },
                "https://www.youtube.com/playlist?list=visible-course",
            )
            controllers.session._set_download_plan(collection_plan)
            QCoreApplication.processEvents()
            root_window = engine.rootObjects()[0]
            assert root_window.property("downloadPlanVisible") is True
            assert root_window.property("downloadPlanEntryCount") == 2
            dialog_render = root_window.grabWindow()
            dialog_render_path = tmp_path / "download-plan-with-unavailable-entry.png"
            assert not dialog_render.isNull() and dialog_render.save(str(dialog_render_path))
            controllers.downloads.dismissDownloadPlan()
        finally:
            server.shutdown()
            server.server_close()
            server_thread.join(timeout=5)
        controllers.media.importFiles([QUrl.fromLocalFile(str(source))])
        assert _process_until(
            lambda: controllers.media.assetsModel.rowCount() == 1
            and controllers.workspace.workflowStage == "prepare_media"
            and controllers.workspace.workflowStatus == "awaiting_confirmation",
            timeout=20,
        )
        assert controllers.media.assetsModel.rowCount() == 1
        assert controllers.workspace.workflowStage == "prepare_media"
        assert controllers.workspace.workflowStatus == "awaiting_confirmation"

        asset_id = controllers.media.assetsModel.get(0)["assetId"]
        controllers.timeline_clips.dropAssets([asset_id], "", -1, 0, 3.0, 0, True, False)
        QCoreApplication.processEvents()

        assert controllers.timeline_view.clipsModel.rowCount() == 1
        assert (
            controllers.timeline_view.selectedClipId == controllers.timeline_view.clipsModel.get(0)["clipId"]
        )
        assert engine.rootObjects()[0].title() == "UI Test"
        assert (
            controllers.session.preview._preview_timer.isActive()
            or controllers.session.state.requests.preview_id > 0
        )
        assert _process_until(
            lambda: controllers.session.state.requests.preview_id > 0,
            timeout=5,
        ), {
            "timer_active": controllers.session.preview._preview_timer.isActive(),
            "timer_remaining_ms": (controllers.session.preview._preview_timer.remainingTime()),
        }

        preview_ready = _process_until(
            lambda: bool(controllers.workspace.previewGraphPath),
            timeout=30,
        )
        preview_future = controllers.session.state.requests.preview_future
        assert preview_ready, {
            "preview_request_id": controllers.session.state.requests.preview_id,
            "preview_timer_active": (controllers.session.preview._preview_timer.isActive()),
            "preview_timer_remaining_ms": (
                controllers.session.preview._preview_timer.remainingTime()
            ),
            "future": repr(preview_future),
            "future_done": preview_future.done() if preview_future is not None else None,
            "future_error": (
                repr(preview_future.exception())
                if preview_future is not None and preview_future.done()
                else ""
            ),
            "last_error_id": controllers.session.state.presentation.last_error_id,
            "status": controllers.session.state.presentation.status_message,
        }
        source_preview_graph = controllers.workspace.previewGraphPath
        controllers.workspace_sequence.reportPreviewDroppedFrames(
            controllers.session.state.service_settings.preview.dropped_frame_proxy_threshold
        )
        assert _process_until(
            lambda: any(
                controllers.tasks.tasksModel.get(index)["kind"] == "proxy"
                and controllers.tasks.tasksModel.get(index)["status"] == "completed"
                for index in range(controllers.tasks.tasksModel.rowCount())
            )
            and controllers.media.assetsModel.get(0)["proxyReady"],
            timeout=30,
        ), {
            "task_statuses": [
                {
                    "taskId": row["taskId"],
                    "kind": row["kind"],
                    "status": row["status"],
                    "messageCode": row["messageCode"],
                    "error": row["error"],
                }
                for row in (
                    controllers.tasks.tasksModel.get(index)
                    for index in range(controllers.tasks.tasksModel.rowCount())
                )
            ],
            "asset_proxy_states": [
                {
                    "assetId": row["assetId"],
                    "proxyReady": row["proxyReady"],
                    "waveformReady": row["waveformReady"],
                }
                for row in (
                    controllers.media.assetsModel.get(index)
                    for index in range(controllers.media.assetsModel.rowCount())
                )
            ],
            "task_cursor": controllers.session.state.tasks.cursor,
            "task_revisions": dict(controllers.session.state.tasks.revisions),
            "blocked_cursor": controllers.session.tasks._blocked_event_cursor,
            "terminal_replays": list(controllers.session.tasks._terminal_replays),
            "project_revision": (
                controllers.session.state.binding.require_current().known_content_revision
            ),
            "last_error_id": controllers.session.state.presentation.last_error_id,
            "status": controllers.session.state.presentation.status_message,
        }
        project = controllers.session.state.binding.current
        assert project is not None
        proxied_asset = project.get_asset(asset_id)
        assert proxied_asset.proxy_path
        proxy_path = Path(proxied_asset.proxy_path)
        if not proxy_path.is_absolute():
            proxy_path = project.project_dir / proxy_path
        proxy_path = proxy_path.resolve()
        assert proxy_path.is_file()
        assert _process_until(
            lambda: bool(controllers.workspace.previewGraphPath)
            and controllers.workspace.previewGraphPath != source_preview_graph,
            timeout=30,
        )
        proxy_preview_graph = Path(controllers.workspace.previewGraphPath)
        assert proxy_preview_graph.is_file()
        assert proxy_path.name in proxy_preview_graph.read_text(
            encoding="utf-8",
        )
        preview_player = engine.rootObjects()[0].findChild(
            QQuickItem,
            "previewPlayer",
        )
        assert preview_player is not None
        assert _process_until(
            lambda: preview_player.property("duration") > 0 and not preview_player.property("errorString"),
            timeout=30,
        )
        proxy_start_position = int(preview_player.property("position"))
        preview_player.play()
        assert _process_until(
            lambda: bool(preview_player.property("playing"))
            and int(preview_player.property("position")) > proxy_start_position + 3,
            timeout=5,
        )
        preview_player.pause()
        assert controllers.workspace.workflowStage == "prepare_media"
        assert controllers.workspace.workflowStatus == "awaiting_confirmation"

        analyzed_clip_before = dict(controllers.timeline_view.clipsModel.get(0))
        controllers.timeline_analysis.analyzeSequenceBoundaries()
        boundary_deadline = time.monotonic() + 30
        boundary_task = None
        while time.monotonic() < boundary_deadline:
            QCoreApplication.processEvents()
            boundary_task = next(
                (
                    controllers.tasks.tasksModel.get(index)
                    for index in range(controllers.tasks.tasksModel.rowCount())
                    if controllers.tasks.tasksModel.get(index)["displayName"] == "智能设置序列入出点"
                ),
                None,
            )
            if boundary_task and (
                boundary_task["status"] == "failed"
                or (boundary_task["status"] == "completed" and controllers.workspace.hasSequenceInOut)
            ):
                break
            time.sleep(0.02)
        assert boundary_task and boundary_task["status"] == "completed", boundary_task
        assert controllers.workspace.hasSequenceInOut is True
        assert (controllers.workspace.sequenceInFrame, controllers.workspace.sequenceOutFrame) == (
            0,
            analyzed_clip_before["endFrame"],
        )
        analyzed_clip_after = controllers.timeline_view.clipsModel.get(0)
        asynchronously_projected_cache_fields = {"filmstripFrames", "waveformReady"}
        assert {
            key: value
            for key, value in analyzed_clip_after.items()
            if key not in asynchronously_projected_cache_fields
        } == {
            key: value
            for key, value in analyzed_clip_before.items()
            if key not in asynchronously_projected_cache_fields
        }

        controllers.timeline_structure.setSequenceInOut(1, analyzed_clip_before["endFrame"] - 1)
        assert (controllers.workspace.sequenceInFrame, controllers.workspace.sequenceOutFrame) == (
            1,
            analyzed_clip_before["endFrame"] - 1,
        )
        QCoreApplication.processEvents()
        sequence_layer = engine.rootObjects()[0].findChild(QQuickItem, "sequenceInOutLayer")
        assert sequence_layer is not None and sequence_layer.isVisible()
        timeline_more_button = engine.rootObjects()[0].findChild(QQuickItem, "timelineMoreButton")
        smart_bounds_button = engine.rootObjects()[0].findChild(QQuickItem, "smartSequenceBoundsButton")
        assert timeline_more_button is not None and smart_bounds_button is not None
        assert QMetaObject.invokeMethod(timeline_more_button, "click")
        assert _process_until(smart_bounds_button.isVisible)
        QTest.keyClick(root_window, Qt.Key_Escape)
        assert _process_until(lambda: not smart_bounds_button.isVisible())
        preview_slider = engine.rootObjects()[0].findChild(QQuickItem, "previewPositionSlider")
        assert preview_slider is not None
        assert (preview_slider.property("from"), preview_slider.property("to")) == (
            0.0,
            float(analyzed_clip_before["endFrame"] - 1),
        )
        in_out_render = engine.rootObjects()[0].grabWindow()
        assert not in_out_render.isNull()
        assert in_out_render.save(str(tmp_path / "sequence-in-out.png"))
        controllers.timeline_structure.undo()
        assert (controllers.workspace.sequenceInFrame, controllers.workspace.sequenceOutFrame) == (
            0,
            analyzed_clip_before["endFrame"],
        )
        controllers.timeline_structure.redo()
        assert controllers.workspace.sequenceInFrame == 1

        first_clip = controllers.timeline_view.clipsModel.get(0)
        controllers.timeline_clips.duplicateClip(first_clip["clipId"], 3.0, first_clip["endFrame"])
        assert controllers.timeline_view.clipsModel.rowCount() == 2
        second_clip_id = controllers.timeline_view.clipsModel.get(1)["clipId"]
        controllers.timeline_structure.addTransitionAfter(first_clip["clipId"], "dissolve", 8)
        assert controllers.timeline_view.transitionsModel.rowCount() == 1
        transition_id = controllers.timeline_view.transitionsModel.get(0)["transitionId"]
        controllers.timeline_view.selectTransition(transition_id)
        workspace = engine.rootObjects()[0].findChild(QQuickItem, "workspace")
        assert workspace is not None
        QCoreApplication.processEvents()
        transition_kind = engine.rootObjects()[0].findChild(QQuickItem, "selectedTransitionKind")
        transition_duration = engine.rootObjects()[0].findChild(QQuickItem, "selectedTransitionDuration")
        assert transition_kind is not None and transition_duration is not None
        assert _process_until(
            lambda: transition_kind.property("currentValue") == "dissolve"
            and transition_duration.property("value") == 8
        )
        controllers.timeline_structure.updateTransition(transition_id, "fade", 6)
        assert controllers.timeline_view.transitionsModel.get(0)["durationFrames"] == 6
        assert _process_until(
            lambda: transition_kind.property("currentValue") == "fade"
            and transition_duration.property("value") == 6
        )
        controllers.timeline_view.clearSelection()
        multi_select_button = engine.rootObjects()[0].findChild(QQuickItem, "timelineMultiSelectButton")
        assert multi_select_button is not None
        assert QMetaObject.invokeMethod(multi_select_button, "click")
        assert multi_select_button.property("checked") is True
        visible_clips = sorted(
            (
                item
                for item in _visual_items(engine.rootObjects()[0].contentItem())
                if item.objectName() == "timelineClip" and item.isVisible()
            ),
            key=lambda item: item.x(),
        )
        assert len(visible_clips) == 2
        for clip_item in visible_clips:
            click_point = clip_item.mapToScene(QPointF(clip_item.width() / 2, clip_item.height() / 2))
            QTest.mouseClick(
                root_window,
                Qt.LeftButton,
                Qt.NoModifier,
                QPoint(round(click_point.x()), round(click_point.y())),
            )
        assert controllers.timeline_view.selectedClipIds == [
            first_clip["clipId"],
            second_clip_id,
        ]
        assert controllers.timeline_view.canCreateCompoundClip is True
        controllers.timeline_structure.createCompoundClip()
        assert controllers.timeline_view.compoundClipsModel.rowCount() == 1
        compound_id = controllers.timeline_view.compoundClipsModel.get(0)["compoundId"]
        assert controllers.timeline_view.selectedCompoundId == compound_id
        compound_item = None
        compound_repeater = engine.rootObjects()[0].findChild(QQuickItem, "compoundClipRepeater")
        assert compound_repeater is not None
        compound_layer = engine.rootObjects()[0].findChild(QQuickItem, "compoundClipLayer")
        assert compound_layer is not None
        assert _process_until(
            lambda: any(item.objectName() == "timelineCompoundClip" for item in _visual_items(compound_layer))
        ), compound_repeater.property("count")
        compound_item = next(
            item for item in _visual_items(compound_layer) if item.objectName() == "timelineCompoundClip"
        )
        assert compound_item is not None and compound_item.isVisible()
        transition_layer = engine.rootObjects()[0].findChild(QQuickItem, "transitionLayer")
        assert transition_layer is not None
        transition_item = next(
            item for item in _visual_items(transition_layer) if item.objectName() == "timelineTransition"
        )
        assert transition_item is not None and not transition_item.isVisible()
        compound_render = engine.rootObjects()[0].grabWindow()
        assert not compound_render.isNull()
        assert compound_render.save(str(tmp_path / "compound-clip-selected.png"))
        controllers.timeline_clips.moveClip(
            first_clip["clipId"],
            5,
            first_clip["trackId"],
            3.0,
            0,
            False,
        )
        assert controllers.timeline_view.clipsModel.get(0)["startFrame"] == 5
        assert controllers.timeline_view.clipsModel.get(1)["startFrame"] == first_clip["endFrame"] + 5
        controllers.timeline_clips.moveClip(
            first_clip["clipId"],
            2,
            first_clip["trackId"],
            3.0,
            0,
            True,
        )
        assert controllers.timeline_view.clipsModel.get(0)["startFrame"] == 0
        controllers.timeline_clips.deleteSelectedClips(False)
        assert controllers.timeline_view.clipsModel.rowCount() == 0
        controllers.timeline_structure.undo()
        assert controllers.timeline_view.clipsModel.rowCount() == 2
        assert controllers.timeline_view.compoundClipsModel.rowCount() == 1
        controllers.timeline_view.selectCompoundClip(compound_id)
        controllers.timeline_structure.dissolveSelectedCompoundClip()
        assert controllers.timeline_view.compoundClipsModel.rowCount() == 0
        QCoreApplication.processEvents()
        transition_item = next(
            item for item in _visual_items(transition_layer) if item.objectName() == "timelineTransition"
        )
        assert transition_item is not None and transition_item.isVisible()
        transition_render = engine.rootObjects()[0].grabWindow()
        assert not transition_render.isNull()
        assert transition_render.save(str(tmp_path / "transition-crossfade-marker.png"))
        controllers.timeline_view.selectClip(first_clip["clipId"])
        controllers.timeline_structure.addTimelineMarker(12)
        controllers.timeline_structure.setRangeIn(10)
        controllers.timeline_structure.commitTimelineRange(24)
        assert controllers.timeline_view.timelineMarkersModel.rowCount() == 1
        assert controllers.timeline_view.timelineRangesModel.get(0)["endFrame"] == 24
        controllers.timeline_structure.undo()
        assert controllers.timeline_view.timelineRangesModel.rowCount() == 0
        controllers.timeline_structure.redo()
        assert controllers.timeline_view.timelineRangesModel.rowCount() == 1
        marker_id = controllers.timeline_view.timelineMarkersModel.get(0)["markerId"]
        range_id = controllers.timeline_view.timelineRangesModel.get(0)["rangeId"]

        def timeline_visual(object_name: str, role: str, item_id: str) -> QQuickItem | None:
            return next(
                (
                    item
                    for item in _visual_items(root_window.contentItem())
                    if item.objectName() == object_name and item.property(role) == item_id
                ),
                None,
            )

        assert _process_until(
            lambda: timeline_visual("timelineMarker", "markerId", marker_id) is not None
            and timeline_visual("timelineRange", "rangeId", range_id) is not None
        )
        marker_item = timeline_visual("timelineMarker", "markerId", marker_id)
        range_item = timeline_visual("timelineRange", "rangeId", range_id)
        timeline_item_menu = root_window.findChild(QObject, "timelineItemContextMenu")
        assert marker_item is not None and range_item is not None and timeline_item_menu is not None
        controllers.timeline_view.clearSelection()
        marker_point = marker_item.mapToScene(QPointF(1, 8))
        QTest.mouseClick(
            root_window,
            Qt.RightButton,
            Qt.NoModifier,
            QPoint(round(marker_point.x()), round(marker_point.y())),
        )
        assert _process_until(lambda: timeline_item_menu.property("visible") is True)
        assert controllers.timeline_view.timelineMarkersModel.rowCount() == 1
        assert controllers.timeline_view.selectedMarkerId == marker_id
        assert controllers.timeline_view.selectedRangeId == ""
        assert QMetaObject.invokeMethod(timeline_item_menu, "close")
        range_point = range_item.mapToScene(
            QPointF(max(1, range_item.width() / 2), max(1, range_item.height() / 2))
        )
        QTest.mouseClick(
            root_window,
            Qt.RightButton,
            Qt.NoModifier,
            QPoint(round(range_point.x()), round(range_point.y())),
        )
        assert _process_until(lambda: timeline_item_menu.property("visible") is True)
        assert controllers.timeline_view.timelineRangesModel.rowCount() == 1
        assert controllers.timeline_view.selectedMarkerId == ""
        assert controllers.timeline_view.selectedRangeId == range_id
        assert QMetaObject.invokeMethod(timeline_item_menu, "close")
        controllers.timeline_structure.renameTimelineMarker(marker_id, "章节点")
        controllers.timeline_structure.renameTimelineRange(range_id, "精选区间")
        assert controllers.timeline_view.timelineMarkersModel.get(0)["name"] == "章节点"
        assert controllers.timeline_view.timelineRangesModel.get(0)["name"] == "精选区间"
        controllers.timeline_structure.removeTimelineMarker(marker_id)
        controllers.timeline_structure.removeTimelineRange(range_id)
        assert controllers.timeline_view.timelineMarkersModel.rowCount() == 0
        assert controllers.timeline_view.timelineRangesModel.rowCount() == 0
        controllers.timeline_structure.undo()
        controllers.timeline_structure.undo()
        assert controllers.timeline_view.timelineMarkersModel.get(0)["name"] == "章节点"
        assert controllers.timeline_view.timelineRangesModel.get(0)["name"] == "精选区间"
        QCoreApplication.processEvents()

        controllers.workspace_sequence.updateSequenceProfile(1080, 1920, 30, 1, "sdr_bt709", 2)
        assert (controllers.workspace.profileWidth, controllers.workspace.profileHeight) == (1080, 1920)
        assert (controllers.workspace.profileFpsNumerator, controllers.workspace.profileFpsDenominator) == (
            30,
            1,
        )
        assert _process_until(
            lambda: engine.rootObjects()[0].findChild(QQuickItem, "previewSurface") is not None
        )
        preview_surface = engine.rootObjects()[0].findChild(QQuickItem, "previewSurface")
        assert preview_surface is not None and preview_surface.height() > 0
        assert abs(preview_surface.width() / preview_surface.height() - 1080 / 1920) <= 0.02

        sequence_menu_button = engine.rootObjects()[0].findChild(
            QQuickItem,
            "sequenceMenuButton",
        )
        assert sequence_menu_button is not None and sequence_menu_button.isVisible()
        assert QMetaObject.invokeMethod(sequence_menu_button, "click")
        assert _process_until(
            lambda: (
                engine.rootObjects()[0].findChild(QQuickItem, "createShortSequenceButton") is not None
                and engine.rootObjects()[0].findChild(QQuickItem, "createShortSequenceButton").isVisible()
            )
        )
        create_short_button = engine.rootObjects()[0].findChild(
            QQuickItem,
            "createShortSequenceButton",
        )
        assert create_short_button is not None and create_short_button.isVisible()
        assert engine.rootObjects()[0].findChild(QObject, "shortDialog") is None
        assert QMetaObject.invokeMethod(create_short_button, "click")
        assert _process_until(lambda: controllers.workspace.sequencesModel.rowCount() == 2)
        active_short = next(
            controllers.workspace.sequencesModel.get(index)
            for index in range(controllers.workspace.sequencesModel.rowCount())
            if controllers.workspace.sequencesModel.get(index)["sequenceId"]
            == controllers.workspace.activeSequenceId
        )
        assert active_short["name"] == "短视频 1"
        archived_sequence_id = controllers.workspace.activeSequenceId
        assert QMetaObject.invokeMethod(sequence_menu_button, "click")
        assert _process_until(
            lambda: (
                engine.rootObjects()[0].findChild(QQuickItem, "archiveActiveSequenceButton") is not None
                and engine.rootObjects()[0].findChild(QQuickItem, "archiveActiveSequenceButton").isVisible()
            )
        )
        archive_button = engine.rootObjects()[0].findChild(
            QQuickItem,
            "archiveActiveSequenceButton",
        )
        assert archive_button is not None and archive_button.isVisible()
        assert QMetaObject.invokeMethod(archive_button, "click")
        assert controllers.workspace.activeSequenceId != archived_sequence_id
        assert archived_sequence_id not in {
            controllers.workspace.sequencesModel.get(index)["sequenceId"]
            for index in range(controllers.workspace.sequencesModel.rowCount())
        }
        controllers.timeline_structure.undo()
        assert archived_sequence_id in {
            controllers.workspace.sequencesModel.get(index)["sequenceId"]
            for index in range(controllers.workspace.sequencesModel.rowCount())
        }
        controllers.timeline_structure.redo()
        assert archived_sequence_id not in {
            controllers.workspace.sequencesModel.get(index)["sequenceId"]
            for index in range(controllers.workspace.sequencesModel.rowCount())
        }
        controllers.timeline_view.selectClip(first_clip["clipId"])

        highlight = controllers.session.state.binding.current.add_manual_highlight(
            asset_id,
            start_frame=2,
            end_frame=10,
            title="UI 高光",
        )
        controllers.session.projectors.highlights.refresh_highlights()
        preview_ranges: list[tuple[int, int]] = []
        controllers.highlights.previewRangeRequested.connect(
            lambda start, end: preview_ranges.append((start, end))
        )
        controllers.highlights.previewHighlight(highlight.id)
        preview_deadline = time.monotonic() + 10
        while time.monotonic() < preview_deadline and not preview_ranges:
            QCoreApplication.processEvents()
            time.sleep(0.02)
        assert preview_ranges == [(2, 10)]

        root = engine.rootObjects()[0]
        title_bar = root.findChild(QQuickItem, "appTitleBar")
        product_name = root.findChild(QQuickItem, "applicationProductName")
        minimize_button = root.findChild(QQuickItem, "minimizeWindowButton")
        maximize_button = root.findChild(QQuickItem, "maximizeWindowButton")
        close_button = root.findChild(QQuickItem, "closeWindowButton")
        assert all(
            item is not None and item.isVisible()
            for item in (
                title_bar,
                minimize_button,
                maximize_button,
                close_button,
            )
        )
        assert all(
            button.width() <= 40 and button.height() <= 38 and button.property("usesLucideIcon") is True
            for button in (minimize_button, maximize_button, close_button)
        )
        assert product_name is not None
        assert product_name.property("text") == "MediaFlow Pro"
        # The offscreen Qt platform has no window manager. Repeated native
        # minimize/maximize/fullscreen transitions can destroy its backing
        # surface on Windows, so this chain verifies the controls and exercises
        # workspace resizing without issuing unsupported native transitions.
        versions_button = root.findChild(QQuickItem, "openProjectVersionsButton")
        versions_dialog = root.findChild(QObject, "projectVersionsDialog")
        assert versions_button is not None and versions_dialog is not None
        selected_clip_count = controllers.timeline_view.clipsModel.rowCount()
        assert QMetaObject.invokeMethod(versions_button, "click")
        assert _process_until(lambda: root.property("projectVersionsVisible") is True)
        collect_project_button = root.findChild(QQuickItem, "collectProjectAssetsButton")
        restore_collection_button = root.findChild(QQuickItem, "restoreCollectionPathsButton")
        portable_archive_button = root.findChild(QQuickItem, "createPortableArchiveButton")
        assert all(
            item is not None and item.isVisible()
            for item in (
                collect_project_button,
                restore_collection_button,
                portable_archive_button,
            )
        )
        QTest.keyClick(root_window, Qt.Key_Delete)
        QCoreApplication.processEvents()
        assert controllers.timeline_view.clipsModel.rowCount() == selected_clip_count
        assert QMetaObject.invokeMethod(versions_dialog, "close")
        assert _process_until(lambda: root.property("projectVersionsVisible") is False)
        page_loader = root.findChild(QQuickItem, "pageLoader")
        assert page_loader is not None
        workspace = page_loader.property("item")
        assert workspace is not None
        root.setWidth(1280)
        root.setHeight(720)
        for _ in range(12):
            QCoreApplication.processEvents()
            time.sleep(0.02)
        navigation = workspace.findChild(QQuickItem, "workspaceNavigation")
        tool_panel = workspace.findChild(QQuickItem, "toolPanelContainer")
        preview_viewport = workspace.findChild(QQuickItem, "previewViewport")
        preview_controls_row = workspace.findChild(QQuickItem, "previewControlsRow")
        preview_position_slider = workspace.findChild(QQuickItem, "previewPositionSlider")
        timeline_panel = workspace.findChild(QQuickItem, "timelinePanel")
        inspector_panel = workspace.findChild(QQuickItem, "inspectorPanel")
        assert inspector_panel is not None and inspector_panel.isVisible()
        assert workspace.findChild(QQuickItem, "inspectorContainer") is None
        assert workspace.findChild(QQuickItem, "compactInspectorDrawer") is None
        assert workspace.findChild(QQuickItem, "compactInspectorButton") is None
        assert navigation is not None
        assert preview_controls_row is not None and preview_position_slider is not None
        assert abs(preview_position_slider.width() - (preview_viewport.width() - 24)) <= 1
        assert preview_position_slider.mapToScene(QPointF(0, preview_position_slider.height())).y() <= (
            preview_controls_row.mapToScene(QPointF(0, 0)).y()
        )
        assert abs(navigation.width() - tool_panel.width()) <= 2
        assert 56 <= navigation.height() <= 60
        assert tool_panel is not None and preview_viewport is not None and timeline_panel is not None
        workspace_gutter = float(workspace.property("workspaceGutter"))
        tool_panel_position = tool_panel.mapToItem(workspace, QPointF(0, 0))
        assert abs(tool_panel_position.x() - workspace_gutter) <= 2
        assert abs(tool_panel_position.y() - workspace_gutter) <= 2
        navigation_items = {item.objectName(): item for item in _visual_items(navigation)}
        modes = WORKSPACE_NAVIGATION_MODE_KEYS
        for mode in modes:
            navigation_item = navigation_items.get(f"navigationItem_{mode}")
            assert navigation_item is not None and navigation_item.isVisible()
        navigation_positions = [
            navigation_items[f"navigationItem_{mode}"].mapToItem(navigation, QPointF(0, 0)) for mode in modes
        ]
        assert all(abs(point.y() - navigation_positions[0].y()) <= 1 for point in navigation_positions)
        assert all(
            navigation_positions[index].x() < navigation_positions[index + 1].x()
            for index in range(len(navigation_positions) - 1)
        )
        settings_navigation_item = navigation_items.get("navigationItem_settings")
        assert settings_navigation_item is not None and settings_navigation_item.isVisible()
        assert settings_navigation_item.mapToItem(navigation, QPointF(0, 0)).x() > (
            navigation_positions[-1].x()
        )

        def geometry(item: QQuickItem) -> tuple[float, float, float, float]:
            origin = item.mapToItem(workspace, QPointF(0, 0))
            return origin.x(), origin.y(), item.width(), item.height()

        fixed_geometry = {
            "tool": geometry(tool_panel),
            "preview": geometry(preview_viewport),
            "inspector": geometry(inspector_panel),
            "timeline": geometry(timeline_panel),
        }
        panel_names = {mode.key: mode.panel_object_name for mode in WORKSPACE_MODES}
        active_task_statuses = {
            TaskStatus.PENDING.value,
            TaskStatus.RUNNING.value,
            TaskStatus.PAUSED.value,
        }
        assert _process_until(
            lambda: all(
                controllers.tasks.tasksModel.get(index)["status"] not in active_task_statuses
                for index in range(controllers.tasks.tasksModel.rowCount())
            )
            and not controllers.session.preview._preview_timer.isActive()
            and (
                controllers.session.state.requests.preview_future is None
                or controllers.session.state.requests.preview_future.done()
            ),
            timeout=60,
        ), [
            controllers.tasks.tasksModel.get(index)
            for index in range(controllers.tasks.tasksModel.rowCount())
        ]
        for mode in modes:
            assert QMetaObject.invokeMethod(navigation_items[f"navigationItem_{mode}"], "click")
            assert _process_until(lambda mode=mode: workspace.property("activeMode") == mode)
            active_panel = workspace.findChild(QQuickItem, panel_names[mode])
            assert active_panel is not None and active_panel.isVisible()
            if mode == "media":
                media_toolbar = workspace.findChild(QQuickItem, "mediaToolbar")
                media_search = workspace.findChild(QQuickItem, "mediaSearchField")
                view_mode = workspace.findChild(QQuickItem, "mediaViewModeButton")
                import_button = workspace.findChild(QQuickItem, "openMediaImportButton")
                assert media_toolbar is not None
                assert all(
                    item is not None and item.parentItem() == media_toolbar
                    for item in (media_search, view_mode, import_button)
                )
                drag_hint = workspace.findChild(QQuickItem, "mediaDragHint")
                drag_preview = workspace.findChild(QQuickItem, "mediaDragPreview")
                assert drag_hint is not None and drag_hint.isVisible()
                assert "重复拖入" in drag_hint.property("text")
                assert drag_preview is not None
                for removed_action in (
                    "selectedMediaActions",
                    "mediaGenerateProxyButton",
                    "mediaGenerateWaveformButton",
                    "mediaAddSelectedToTimelineButton",
                ):
                    assert workspace.findChild(QQuickItem, removed_action) is None
                media_task_panel = workspace.findChild(QQuickItem, "mediaTaskPanel")
                assert media_task_panel is not None
                if media_task_panel.isVisible():
                    assert (
                        controllers.tasks.latestMediaTask(controllers.media.selectedAssetId).get("status")
                        != "completed"
                    )
            elif mode == "highlight":
                highlight_toolbar = workspace.findChild(QQuickItem, "highlightToolbar")
                source_document = workspace.findChild(QQuickItem, "highlightSourceDocument")
                analyze_button = workspace.findChild(QQuickItem, "analyzeHighlightsButton")
                assert highlight_toolbar is not None
                assert all(
                    item is not None and item.parentItem() == highlight_toolbar
                    for item in (source_document, analyze_button)
                )
            elif mode == "transcript":
                transcript_tabs = workspace.findChild(QQuickItem, "transcriptWorkspaceTabs")
                transcribe_button = workspace.findChild(QQuickItem, "transcribeTimelineButton")
                subtitle_segments = workspace.findChild(QQuickItem, "subtitleSegmentList")
                subtitle_tab = workspace.findChild(QQuickItem, "transcriptSection_subtitle")
                translation_tab = workspace.findChild(QQuickItem, "transcriptSection_translate")
                glossary_tab = workspace.findChild(QQuickItem, "transcriptSection_glossary")
                assert transcript_tabs is not None
                assert transcribe_button is not None and transcribe_button.isVisible()
                assert transcribe_button.property("enabled") is True
                assert transcribe_button.property("text") == "转录当前时间轴"
                assert subtitle_segments is not None and not subtitle_segments.isVisible()
                for removed_parameter in (
                    "transcriptConfigPanel",
                    "transcriptModelSelector",
                    "transcriptUseSequenceRangeButton",
                    "transcriptRegionStart",
                    "transcriptRegionEnd",
                ):
                    assert workspace.findChild(QQuickItem, removed_parameter) is None
                assert all(item is not None for item in (subtitle_tab, translation_tab, glossary_tab))
                for tab, expected_index, expected_item in (
                    (subtitle_tab, 1, "subtitleStartTranscriptionButton"),
                    (translation_tab, 2, "translationImportFileButton"),
                    (glossary_tab, 3, "translationGlossaryList"),
                ):
                    assert QMetaObject.invokeMethod(tab, "click")
                    assert _process_until(
                        lambda expected_index=expected_index, tabs=transcript_tabs: tabs.property(
                            "currentIndex"
                        )
                        == expected_index
                    )
                    section_item = workspace.findChild(QQuickItem, expected_item)
                    assert section_item is not None and section_item.isVisible()
                transcript_tabs.setProperty("currentIndex", 0)
            elif mode == "tasks":
                activity_summary = workspace.findChild(QQuickItem, "taskActivitySummary")
                pause_active = workspace.findChild(QQuickItem, "pauseActiveTasksButton")
                assert activity_summary is not None
                assert activity_summary.property("text") == "进行中 0"
                assert pause_active is not None and not pause_active.property("enabled")
                internal_result_buttons = [
                    item
                    for item in _visual_items(active_panel)
                    if item.objectName() == "taskOpenResultButton"
                    and item.property("taskCommandType") in {"generate_proxy", "generate_waveform"}
                ]
                assert all(not button.isVisible() for button in internal_result_buttons)
            assert preview_viewport.isVisible() and timeline_panel.isVisible()
            for key, item in (
                ("tool", tool_panel),
                ("preview", preview_viewport),
                ("inspector", inspector_panel),
                ("timeline", timeline_panel),
            ):
                assert all(
                    abs(actual - expected) <= 2
                    for actual, expected in zip(geometry(item), fixed_geometry[key], strict=True)
                )

        root.setWidth(1440)
        root.setHeight(900)
        for _ in range(12):
            QCoreApplication.processEvents()
            time.sleep(0.02)
        preview = workspace.findChild(QQuickItem, "previewPlayer")
        overlay = workspace.findChild(QQuickItem, "previewTransformOverlay")
        assert preview is not None and overlay is not None
        preview.setProperty("volume", 0.35)
        assert abs(float(preview.property("volume")) - 0.35) < 0.001
        assert _process_until(
            lambda: preview.property("duration") > 0 and not preview.property("errorString"),
            timeout=30,
        )
        preview_viewport.seek(0)
        assert preview_viewport.property("pendingPlaybackMode") == 0
        assert _process_until(
            lambda: preview.property("position") == 0,
            timeout=30,
        ), {
            "position": preview.property("position"),
            "duration": preview.property("duration"),
            "playing": preview.property("playing"),
            "buffering": preview.property("buffering"),
            "buffered_frames": preview.property("bufferedFrames"),
            "error": preview.property("errorString"),
            "pending_playback_mode": preview_viewport.property("pendingPlaybackMode"),
            "pending_playback_submitted": preview_viewport.property("pendingPlaybackSubmitted"),
            "playback_range": (
                preview_viewport.property("playbackRangeStart"),
                preview_viewport.property("playbackRangeEnd"),
            ),
        }
        assert overlay.isVisible()
        overlay.setProperty("draftX", 12.5)
        overlay.setProperty("draftY", 7.5)
        assert QMetaObject.invokeMethod(overlay, "commit")
        QCoreApplication.processEvents()
        assert controllers.timeline_view.selectedClipData["x"] == 12.5
        assert controllers.timeline_view.selectedClipData["y"] == 7.5

        edit_pos_x = workspace.findChild(QQuickItem, "editClipPosX")
        edit_pos_y = workspace.findChild(QQuickItem, "editClipPosY")
        apply_transform = workspace.findChild(QQuickItem, "applyClipTransformButton")
        assert edit_pos_x is not None and edit_pos_y is not None
        assert apply_transform is not None and apply_transform.isVisible()
        edit_pos_x.setProperty("text", "18.5")
        edit_pos_y.setProperty("text", "9.5")
        assert QMetaObject.invokeMethod(apply_transform, "click")
        QCoreApplication.processEvents()
        assert controllers.timeline_view.selectedClipData["x"] == 18.5
        assert controllers.timeline_view.selectedClipData["y"] == 9.5

        assert QMetaObject.invokeMethod(navigation_items["navigationItem_audio"], "click")
        clip_gain = workspace.findChild(QQuickItem, "audioClipGain")
        clip_pan = workspace.findChild(QQuickItem, "audioClipPan")
        apply_audio = workspace.findChild(QQuickItem, "applyClipAudioButton")
        assert clip_gain is not None and clip_pan is not None
        assert apply_audio is not None and apply_audio.isVisible()
        clip_gain.setProperty("text", "-3.5")
        clip_pan.setProperty("text", "0.2")
        assert QMetaObject.invokeMethod(apply_audio, "click")
        QCoreApplication.processEvents()
        assert controllers.timeline_view.selectedClipData["gainDb"] == -3.5
        assert controllers.timeline_view.selectedClipData["pan"] == 0.2

        preview_viewport.setProperty("viewportZoom", 2.0)
        preview_viewport.setProperty("viewportPanX", 30.0)
        assert QMetaObject.invokeMethod(workspace, "resetPreviewViewport")
        assert preview_viewport.property("viewportZoom") == 1.0
        assert preview_viewport.property("viewportPanX") == 0.0
        controllers.workspace_settings.saveWorkspaceLayout("standard", 400, 360, 380, True, True, True)
        controllers.workspace_settings.saveWindowState(1440, 900, False)
        persisted_ui = DesktopSettingsRepository(os.environ["MEDIAFLOW_DESKTOP_SETTINGS_PATH"]).load().ui
        assert (
            persisted_ui.workspace_layouts.standard.left_panel_width,
            persisted_ui.workspace_layouts.standard.inspector_panel_width,
            persisted_ui.workspace_layouts.standard.timeline_height,
        ) == (400, 360, 380)
        assert (persisted_ui.window_width, persisted_ui.window_height) == (1440, 900)
        assert persisted_ui.window_maximized is False
        workflow_mode = workspace.findChild(QQuickItem, "workflowMode")
        workflow_banner = workspace.findChild(QQuickItem, "workflowBanner")
        workflow_continue = workspace.findChild(QQuickItem, "workflowContinue")
        workflow_skip = workspace.findChild(QQuickItem, "workflowSkip")
        workflow_cancel = workspace.findChild(QQuickItem, "workflowCancel")
        workflow_compact_menu = workspace.findChild(QQuickItem, "workflowCompactMenuButton")
        workflow_compact_skip = workspace.findChild(QQuickItem, "workflowCompactSkip")
        assert workflow_banner is not None and workflow_banner.isVisible()
        assert workflow_continue is not None and workflow_continue.isVisible()
        assert workflow_skip is not None and workflow_cancel is not None
        assert workflow_compact_menu is not None and workflow_compact_skip is not None
        assert workflow_mode is None
        workflow_run_id = controllers.workspace.workflowRunId
        assert workflow_run_id
        assert QMetaObject.invokeMethod(workflow_continue, "click")
        workflow_deadline = time.monotonic() + 20
        while time.monotonic() < workflow_deadline:
            QCoreApplication.processEvents()
            if (
                controllers.workspace.workflowStage == "transcribe"
                and controllers.workspace.workflowStatus == "awaiting_confirmation"
            ):
                break
            time.sleep(0.02)
        assert controllers.workspace.workflowStage == "transcribe"
        assert controllers.workspace.workflowStatus == "awaiting_confirmation"
        assert workflow_banner.isVisible()
        assert workflow_continue.isVisible()
        assert controllers.media.assetsModel.get(0)["waveformReady"] is True
        duration_frames = controllers.media.assetsModel.get(0)["durationFrames"]
        visible_peaks: list[float] = []

        def waveform_is_visible() -> bool:
            nonlocal visible_peaks
            visible_peaks = controllers.media.waveformPeaks(
                asset_id,
                0,
                duration_frames,
                1.0,
                max(0, duration_frames // 2),
                min(10, duration_frames),
                30,
            )
            return bool(visible_peaks)

        assert _process_until(waveform_is_visible)
        assert len(visible_peaks) <= 30
        if workflow_skip.isVisible():
            assert not workflow_compact_menu.isVisible()
            assert QMetaObject.invokeMethod(workflow_skip, "click")
        else:
            assert workflow_banner.property("compactLayout") is True
            assert workflow_compact_menu.isVisible()
            assert QMetaObject.invokeMethod(workflow_compact_menu, "click")
            assert _process_until(workflow_compact_skip.isVisible)
            assert QMetaObject.invokeMethod(workflow_compact_skip, "click")
        assert _process_until(
            lambda: controllers.workspace.workflowStage == "translate"
            and controllers.workspace.workflowStatus == "awaiting_confirmation"
        )
        timeline = workspace.findChild(QQuickItem, "timelinePanel")
        timeline_toolbar = workspace.findChild(QQuickItem, "timelineToolbarScroll")
        assert timeline is not None
        timeline_scroll = timeline.findChild(QQuickItem, "timelineScroll")
        blank_selection_area = timeline.findChild(QQuickItem, "timelineBlankSelectionArea")
        track_controls_panel = workspace.findChild(QQuickItem, "trackControlsPanel")
        assert timeline_toolbar is not None
        compact_icon_buttons = [
            root_window.findChild(QQuickItem, object_name)
            for object_name in (
                "workspaceUndoButton",
                "workspaceRedoButton",
                "openProjectVersionsButton",
                "timelineSplitButton",
                "timelineDuplicateButton",
                "timelineDeleteButton",
            )
        ]
        assert all(button is not None for button in compact_icon_buttons)
        assert all(int(button.property("iconSize")) <= 16 for button in compact_icon_buttons)
        assert all(float(button.implicitWidth()) <= 32 for button in compact_icon_buttons)
        timeline_delete_button = compact_icon_buttons[-1]
        assert timeline_delete_button.property("danger") is True
        assert timeline_delete_button.property("backgroundColor") == QColor("#00000000")
        assert timeline_scroll is not None
        assert blank_selection_area is not None
        assert track_controls_panel is not None
        assert _process_until(track_controls_panel.isVisible), {
            "trackCount": controllers.timeline_view.tracksModel.rowCount(),
            "clipCount": controllers.timeline_view.clipsModel.rowCount(),
            "timelineVisible": timeline.isVisible(),
            "activeMode": workspace.property("activeMode"),
            "activeSequenceId": controllers.workspace.activeSequenceId,
        }
        visible_track_headers = [
            item
            for item in _visual_items(track_controls_panel)
            if item.objectName() == "trackControlsOverlay" and item.isVisible()
        ]
        assert len(visible_track_headers) == controllers.timeline_view.tracksModel.rowCount()
        dialogue_track = next(
            controllers.timeline_view.tracksModel.get(index)
            for index in range(controllers.timeline_view.tracksModel.rowCount())
            if controllers.timeline_view.tracksModel.get(index)["kind"] == "audio"
        )
        assert dialogue_track["primaryDialogue"] is True
        dialogue_button = next(
            (
                item
                for item in _visual_items(track_controls_panel)
                if item.objectName() == "primaryDialogueButton" and item.isVisible()
            ),
            None,
        )
        assert dialogue_button is not None
        assert dialogue_button.isVisible()
        assert dialogue_button.property("checked") is True
        assert dialogue_button.property("text") == "转录"
        dialogue_button_background = dialogue_button.findChild(QQuickItem, "primaryDialogueButtonBackground")
        dialogue_microphone = dialogue_button.findChild(QQuickItem, "primaryDialogueMicrophone")
        dialogue_marker = next(
            (
                item
                for item in _visual_items(track_controls_panel)
                if item.objectName() == "primaryDialogueTrackMarker" and item.isVisible()
            ),
            None,
        )
        assert dialogue_button_background is not None
        assert dialogue_microphone is not None
        assert dialogue_marker is not None and dialogue_marker.width() == 3
        assert dialogue_button_background.property("color").name() == "#17383c"
        assert dialogue_microphone.property("iconColor").name() == "#20c7d4"
        timeline_origin = timeline.mapToItem(workspace, QPointF(0, 0))
        tool_panel_bottom = tool_panel.mapToItem(workspace, QPointF(0, tool_panel.height()))
        assert abs(timeline_origin.x() - workspace_gutter) <= 2
        assert abs(timeline.width() - workspace.width() + 2 * workspace_gutter) <= 2
        assert abs(timeline_origin.y() - tool_panel_bottom.y() - workspace_gutter) <= 2
        first_clip_projection = controllers.timeline_view.clipsModel.get(0)
        assert first_clip_projection["assetKind"] == "video"
        assert first_clip_projection["trackKind"] == "video"
        assert first_clip_projection["mediaKind"] == "linked_av"
        assert "allowedTrackKinds" not in first_clip_projection
        assert first_clip_projection["hasAudio"] is True
        assert first_clip_projection["audioTrackPosition"] == 1
        if timeline_toolbar.property("contentWidth") > timeline_toolbar.width():
            expected_content_x = timeline_toolbar.property("contentWidth") - timeline_toolbar.width()
            timeline_toolbar.setProperty("contentX", expected_content_x)
            assert _process_until(
                lambda: abs(timeline_toolbar.property("contentX") - expected_content_x) <= 2
            )
            timeline_toolbar.setProperty("contentX", 0)
        timeline.setProperty("pixelsPerFrame", 50.0)
        QCoreApplication.processEvents()
        preview_player = workspace.findChild(QQuickItem, "previewPlayer")
        timeline_playhead = timeline.findChild(QQuickItem, "timelinePlayhead")
        assert preview_player is not None and timeline_playhead is not None
        sequence_last_frame = controllers.workspace.timelineDurationFrames - 1
        assert sequence_last_frame >= 0
        assert timeline.property("maxPlayheadFrame") == sequence_last_frame
        timeline.seekToFrame(sequence_last_frame + 5_000)
        assert timeline.property("interactivePlayheadFrame") == sequence_last_frame
        assert timeline.property("visiblePlayheadFrame") == sequence_last_frame
        assert abs(timeline_playhead.x() - sequence_last_frame * 50.0) <= 1
        assert _process_until(
            lambda: preview_player.property("position") == sequence_last_frame
            and timeline.property("playheadSeekPending") is False
        ), {
            "expected": sequence_last_frame,
            "position": preview_player.property("position"),
            "duration": preview_player.property("duration"),
            "error": preview_player.property("errorString"),
            "graph": controllers.workspace.previewGraphPath,
        }
        assert QMetaObject.invokeMethod(workspace, "playPreview")
        QCoreApplication.processEvents()
        assert preview_player.property("playing") is False
        playback_start = max(0, sequence_last_frame - 12)
        timeline.seekToFrame(playback_start)
        assert _process_until(lambda: preview_player.property("position") == playback_start)
        assert QMetaObject.invokeMethod(workspace, "playPreview")
        assert _process_until(lambda: preview_player.property("playing") is True)
        scrub_target = max(
            controllers.workspace.sequenceInFrame,
            min(sequence_last_frame - 2, controllers.workspace.sequenceInFrame + 8),
        )
        timeline.beginPlayheadScrub(scrub_target)
        assert _process_until(lambda: preview_player.property("playing") is False)
        assert preview_viewport.property("resumeAfterScrub") is True
        for frame in range(scrub_target, min(sequence_last_frame, scrub_target + 6)):
            timeline.updatePlayheadScrub(frame)
        final_scrub_frame = int(timeline.property("interactivePlayheadFrame"))
        assert preview_viewport.property("scrubFrame") == final_scrub_frame
        timeline.finishPlayheadScrub()
        assert _process_until(
            lambda: preview_player.property("playing") is True
            and preview_player.property("position") >= final_scrub_frame
        ), {
            "position": preview_player.property("position"),
            "playing": preview_player.property("playing"),
            "resume": preview_viewport.property("resumeAfterScrub"),
            "rangeStart": preview_viewport.property("playbackRangeStart"),
            "rangeEnd": preview_viewport.property("playbackRangeEnd"),
            "error": preview_player.property("errorString"),
        }
        preview_player.pause()
        waveforms = [item for item in _visual_items(timeline) if item.objectName() == "clipWaveform"]
        video_clips = [item for item in _visual_items(timeline) if item.objectName() == "timelineClip"]
        embedded_audio = [
            item
            for item in _visual_items(timeline)
            if item.objectName() == "embeddedAudioClip" and item.isVisible()
        ]
        assert waveforms
        assert video_clips and embedded_audio
        assert embedded_audio[0].y() > video_clips[0].y()
        assert abs(embedded_audio[0].x() - video_clips[0].x()) <= 1
        existing_clip_ids = {
            controllers.timeline_view.clipsModel.get(index)["clipId"]
            for index in range(controllers.timeline_view.clipsModel.rowCount())
        }
        new_clip_start = controllers.workspace.timelineDurationFrames
        controllers.timeline_clips.dropAssets(
            [asset_id],
            "",
            controllers.timeline_view.tracksModel.rowCount(),
            new_clip_start,
            50.0,
            0,
            False,
            True,
        )
        assert _process_until(lambda: controllers.timeline_view.clipsModel.rowCount() == 3)
        new_clip_projection = next(
            controllers.timeline_view.clipsModel.get(index)
            for index in range(controllers.timeline_view.clipsModel.rowCount())
            if controllers.timeline_view.clipsModel.get(index)["clipId"] not in existing_clip_ids
        )
        assert new_clip_projection["trackKind"] == "video"
        assert new_clip_projection["trackPosition"] == 2
        assert controllers.timeline_view.tracksModel.rowCount() == 4
        assert [
            controllers.timeline_view.tracksModel.get(index)["kind"]
            for index in range(controllers.timeline_view.tracksModel.rowCount())
        ] == ["video", "audio", "video", "audio"]

        new_video_item = next(
            item
            for item in _visual_items(timeline)
            if item.objectName() == "timelineClip"
            and item.property("clipId") == new_clip_projection["clipId"]
        )
        new_video_press_position = QPointF(
            min(24.0, new_video_item.width() / 2),
            new_video_item.height() / 2,
        )
        timeline_scroll.setProperty(
            "contentX",
            max(
                0.0,
                new_video_item.x() + new_video_press_position.x() - 40.0,
            ),
        )
        QCoreApplication.processEvents()
        new_video_content_position = new_video_item.mapToItem(
            blank_selection_area,
            new_video_press_position,
        )
        _drag_quick_item(
            root_window,
            new_video_item,
            blank_selection_area,
            QPointF(
                new_video_content_position.x(),
                12 + new_video_press_position.y(),
            ),
            source_position=new_video_press_position,
        )
        assert _process_until(
            lambda: next(
                controllers.timeline_view.clipsModel.get(index)
                for index in range(controllers.timeline_view.clipsModel.rowCount())
                if controllers.timeline_view.clipsModel.get(index)["clipId"] == new_clip_projection["clipId"]
            )["trackPosition"]
            == 0
        )
        moved_linked_clip = next(
            controllers.timeline_view.clipsModel.get(index)
            for index in range(controllers.timeline_view.clipsModel.rowCount())
            if controllers.timeline_view.clipsModel.get(index)["clipId"] == new_clip_projection["clipId"]
        )
        assert moved_linked_clip["audioTrackPosition"] == 1

        assert _process_until(
            lambda: any(
                item.objectName() == "embeddedAudioClip"
                and item.property("clipId") == new_clip_projection["clipId"]
                and item.property("trackPosition") == 0
                and item.property("audioTrackPosition") == 1
                for item in _visual_items(timeline)
            )
        )

        moved_linked_audio_item = next(
            item
            for item in _visual_items(timeline)
            if item.objectName() == "embeddedAudioClip"
            and item.property("clipId") == new_clip_projection["clipId"]
        )
        linked_audio_press_position = QPointF(
            min(24.0, moved_linked_audio_item.width() / 2),
            moved_linked_audio_item.height() / 2,
        )
        linked_audio_content_position = moved_linked_audio_item.mapToItem(
            blank_selection_area,
            linked_audio_press_position,
        )
        _drag_quick_item(
            root_window,
            moved_linked_audio_item,
            blank_selection_area,
            QPointF(
                linked_audio_content_position.x(),
                3 * float(timeline.property("trackPitch")) + 10 + linked_audio_press_position.y(),
            ),
            source_position=linked_audio_press_position,
        )
        assert _process_until(
            lambda: next(
                controllers.timeline_view.clipsModel.get(index)
                for index in range(controllers.timeline_view.clipsModel.rowCount())
                if controllers.timeline_view.clipsModel.get(index)["clipId"] == new_clip_projection["clipId"]
            )["trackPosition"]
            == 2
        ), {
            "clip": next(
                controllers.timeline_view.clipsModel.get(index)
                for index in range(controllers.timeline_view.clipsModel.rowCount())
                if controllers.timeline_view.clipsModel.get(index)["clipId"] == new_clip_projection["clipId"]
            ),
            "draggingClipId": timeline.property("draggingClipId"),
            "draggingTrackPosition": timeline.property("draggingClipTrackPosition"),
            "draggingAudioTrackPosition": timeline.property("draggingClipAudioTrackPosition"),
            "selectedClipIds": controllers.timeline_view.selectedClipIds,
        }
        moved_linked_clip = next(
            controllers.timeline_view.clipsModel.get(index)
            for index in range(controllers.timeline_view.clipsModel.rowCount())
            if controllers.timeline_view.clipsModel.get(index)["clipId"] == new_clip_projection["clipId"]
        )
        assert moved_linked_clip["audioTrackPosition"] == 3
        timeline_scroll.setProperty("contentX", 0)
        QCoreApplication.processEvents()

        controllers.timeline_view.selectClip(first_clip_projection["clipId"])
        assert timeline.property("multiSelectMode") is True
        detach_audio = workspace.findChild(QQuickItem, "detachClipAudioButton")
        assert detach_audio is not None and _process_until(detach_audio.isVisible)
        assert QMetaObject.invokeMethod(detach_audio, "click")
        detached_video = next(
            controllers.timeline_view.clipsModel.get(index)
            for index in range(controllers.timeline_view.clipsModel.rowCount())
            if controllers.timeline_view.clipsModel.get(index)["clipId"] == first_clip_projection["clipId"]
        )
        detached_audio = next(
            controllers.timeline_view.clipsModel.get(index)
            for index in range(controllers.timeline_view.clipsModel.rowCount())
            if controllers.timeline_view.clipsModel.get(index)["mediaKind"] == "audio_only"
        )
        assert detached_video["mediaKind"] == "video_only"
        assert detached_audio["trackKind"] == "audio"
        assert detached_audio["assetId"] == detached_video["assetId"]
        assert timeline.property("multiSelectMode") is False
        assert controllers.timeline_view.selectedClipIds == [detached_video["clipId"]]

        detached_audio_start = detached_audio["startFrame"]
        detached_video_item = next(
            item
            for item in _visual_items(timeline)
            if item.objectName() == "timelineClip" and item.property("clipId") == detached_video["clipId"]
        )
        video_press_position = QPointF(
            min(24.0, detached_video_item.width() / 2),
            detached_video_item.height() / 2,
        )
        video_content_position = detached_video_item.mapToItem(
            blank_selection_area,
            video_press_position,
        )
        _drag_quick_item(
            root_window,
            detached_video_item,
            blank_selection_area,
            QPointF(
                video_content_position.x(),
                2 * float(timeline.property("trackPitch")) + 12 + video_press_position.y(),
            ),
            source_position=video_press_position,
        )
        assert _process_until(
            lambda: next(
                controllers.timeline_view.clipsModel.get(index)
                for index in range(controllers.timeline_view.clipsModel.rowCount())
                if controllers.timeline_view.clipsModel.get(index)["clipId"] == detached_video["clipId"]
            )["trackPosition"]
            == 2
        )
        assert (
            next(
                controllers.timeline_view.clipsModel.get(index)
                for index in range(controllers.timeline_view.clipsModel.rowCount())
                if controllers.timeline_view.clipsModel.get(index)["clipId"] == detached_audio["clipId"]
            )["startFrame"]
            == detached_audio_start
        )

        detached_audio_item = next(
            item
            for item in _visual_items(timeline)
            if item.objectName() == "timelineClip" and item.property("clipId") == detached_audio["clipId"]
        )
        audio_press_position = QPointF(
            min(24.0, detached_audio_item.width() / 2),
            detached_audio_item.height() / 2,
        )
        audio_content_position = detached_audio_item.mapToItem(
            blank_selection_area,
            audio_press_position,
        )
        _drag_quick_item(
            root_window,
            detached_audio_item,
            blank_selection_area,
            QPointF(
                audio_content_position.x(),
                3 * float(timeline.property("trackPitch")) + 12 + audio_press_position.y(),
            ),
            source_position=audio_press_position,
        )
        assert _process_until(
            lambda: next(
                controllers.timeline_view.clipsModel.get(index)
                for index in range(controllers.timeline_view.clipsModel.rowCount())
                if controllers.timeline_view.clipsModel.get(index)["clipId"] == detached_audio["clipId"]
            )["trackPosition"]
            == 3
        )
        assert (
            next(
                controllers.timeline_view.clipsModel.get(index)
                for index in range(controllers.timeline_view.clipsModel.rowCount())
                if controllers.timeline_view.clipsModel.get(index)["clipId"] == detached_video["clipId"]
            )["trackPosition"]
            == 2
        )

        timeline.setProperty("multiSelectMode", True)
        assert timeline.property("multiSelectMode") is True
        blank_scene = blank_selection_area.mapToScene(
            QPointF(
                10,
                float(timeline.property("trackPitch")) + float(timeline.property("trackHeight")) / 2,
            )
        )
        QTest.mouseClick(
            root_window,
            Qt.LeftButton,
            Qt.NoModifier,
            QPoint(round(blank_scene.x()), round(blank_scene.y())),
        )
        assert _process_until(lambda: controllers.timeline_view.selectedClipIds == [])
        assert timeline.property("multiSelectMode") is False

        controllers.timeline_structure.undo()
        QTest.keyClick(root_window, Qt.Key_Escape)
        assert _process_until(lambda: controllers.timeline_view.selectedClipIds == [])

        independent_audio_start = controllers.workspace.timelineDurationFrames + 10
        controllers.timeline_clips.moveClip(
            detached_audio["clipId"],
            independent_audio_start,
            detached_audio["trackId"],
            50.0,
            0,
            False,
        )
        moved_audio = next(
            controllers.timeline_view.clipsModel.get(index)
            for index in range(controllers.timeline_view.clipsModel.rowCount())
            if controllers.timeline_view.clipsModel.get(index)["clipId"] == detached_audio["clipId"]
        )
        assert moved_audio["startFrame"] == independent_audio_start
        assert detached_video["startFrame"] == first_clip_projection["startFrame"]
        controllers.timeline_view.selectClip(first_clip_projection["clipId"])
        waveforms = [item for item in _visual_items(timeline) if item.objectName() == "clipWaveform"]
        assert any(item.parentItem().width() > item.width() for item in waveforms)
        assert all(item.width() <= timeline.width() for item in waveforms)

        subtitle_source = tmp_path / "ui-source.en.srt"
        subtitle_source.write_text(
            "1\n00:00:00,000 --> 00:00:01,000\nSubtitle over the audio waveform\n",
            encoding="utf-8",
        )
        controllers.media.selectAsset(asset_id)
        controllers.media.importFiles([QUrl.fromLocalFile(str(subtitle_source))])
        subtitle_documents = controllers.subtitle_view.subtitleDocumentsModel
        assert _process_until(lambda: subtitle_documents.rowCount() == 1, timeout=20)
        subtitle_document_id = subtitle_documents.get(0)["documentId"]

        translation_server = ThreadingHTTPServer(
            ("127.0.0.1", 0),
            _OpenAITranslationFixtureHandler,
        )
        translation_server_thread = threading.Thread(
            target=translation_server.serve_forever,
            daemon=True,
        )
        translation_server_thread.start()
        try:
            controllers.language_settings.saveLlmProvider(
                "",
                "QML translation fixture",
                f"http://127.0.0.1:{translation_server.server_address[1]}/v1",
                "fixture-key",
                "fixture-model",
                True,
            )
            controllers.subtitle_translation.translateDocument(
                subtitle_document_id,
                "zh_CN",
                "standard",
            )
            assert _process_until(lambda: subtitle_documents.rowCount() == 2, timeout=20)
            translated_document_id = next(
                subtitle_documents.get(index)["documentId"]
                for index in range(subtitle_documents.rowCount())
                if subtitle_documents.get(index)["sourceDocumentId"] == subtitle_document_id
            )
            assert (
                controllers.session.state.binding.current.list_subtitle_segments(translated_document_id)[
                    0
                ].text
                == "叠加在音频波形上的字幕"
            )
        finally:
            translation_server.shutdown()
            translation_server.server_close()
            translation_server_thread.join(timeout=5)

        controllers.subtitle_placement.placeSubtitleDocument(subtitle_document_id)
        assert _process_until(lambda: controllers.subtitle_view.subtitlePlacementsModel.rowCount() > 0)
        subtitle_projection = controllers.subtitle_view.subtitlePlacementsModel.get(0)
        assert subtitle_projection["clipId"]
        assert subtitle_projection["audioTrackPosition"] == 1
        preview_player.pause()
        assert _process_until(lambda: preview_player.property("playing") is False)
        controllers.subtitle_view.selectSubtitlePlacement(subtitle_projection["placementId"])
        assert _process_until(
            lambda: controllers.subtitle_view.selectedSubtitlePlacementId
            == subtitle_projection["placementId"]
        )
        linked_projection = next(
            controllers.timeline_view.clipsModel.get(index)
            for index in range(controllers.timeline_view.clipsModel.rowCount())
            if controllers.timeline_view.clipsModel.get(index)["mediaKind"] == "linked_av"
            and controllers.timeline_view.clipsModel.get(index)["audioTrackPosition"] == 1
        )
        timeline_scroll.setProperty(
            "contentX",
            linked_projection["startFrame"] * float(timeline.property("pixelsPerFrame")),
        )
        assert _process_until(
            lambda: any(
                item.objectName() == "embeddedAudioClip"
                and item.property("clipId") == linked_projection["clipId"]
                and item.isVisible()
                for item in _visual_items(timeline)
            )
        )
        subtitle_overlays = [
            item
            for item in _visual_items(timeline)
            if item.objectName() == "subtitleWaveformOverlay" and item.isVisible()
        ]
        embedded_audio = [
            item
            for item in _visual_items(timeline)
            if item.objectName() == "embeddedAudioClip" and item.isVisible()
        ]
        assert subtitle_overlays
        assert embedded_audio
        assert embedded_audio[0].y() <= subtitle_overlays[0].y()
        assert (
            subtitle_overlays[0].y() + subtitle_overlays[0].height()
            <= embedded_audio[0].y() + embedded_audio[0].height()
        )
        subtitle_overlay = subtitle_overlays[0]
        subtitle_handles = {
            item.objectName() for item in _visual_items(subtitle_overlay) if item.objectName()
        }
        assert {"subtitleOverlayBody", "subtitleLeftTrimHandle", "subtitleRightTrimHandle"} <= (
            subtitle_handles
        )
        original_overlay_x = subtitle_overlay.x()
        original_overlay_width = subtitle_overlay.width()
        original_start = subtitle_projection["startFrame"]
        original_end = subtitle_projection["endFrame"]
        controllers.subtitle_placement.moveSubtitlePlacement(
            subtitle_projection["placementId"],
            original_start + 5,
            50.0,
            0,
            False,
        )
        assert _process_until(
            lambda: controllers.subtitle_view.subtitlePlacementsModel.get(0)["startFrame"]
            == original_start + 5
        )
        moved_projection = controllers.subtitle_view.subtitlePlacementsModel.get(0)
        assert moved_projection["timingOverridden"] is True
        assert subtitle_overlay.x() > original_overlay_x
        controllers.subtitle_placement.resizeSubtitlePlacement(
            moved_projection["placementId"],
            moved_projection["startFrame"],
            original_end + 15,
            50.0,
            0,
            False,
        )
        assert _process_until(
            lambda: controllers.subtitle_view.subtitlePlacementsModel.get(0)["endFrame"] == original_end + 15
        )
        assert subtitle_overlay.width() > original_overlay_width
        controllers.subtitle_view.followSubtitleAtFrame(original_start + 6)
        assert controllers.subtitle_view.selectedSubtitlePlacementId == moved_projection["placementId"]
        assert controllers.subtitle_view.selectedSubtitleSegmentId == subtitle_projection["segmentId"]
        persisted_placement = controllers.session.state.binding.current.get_subtitle_placement(
            moved_projection["placementId"]
        )
        assert persisted_placement.timing_overridden is True
        assert (persisted_placement.start_frame, persisted_placement.end_frame) == (
            original_start + 5,
            original_end + 15,
        )
        workspace.setProperty("activeMode", "transcript")
        transcript_result = workspace.findChild(QQuickItem, "transcriptResultPanel")
        assert transcript_result is not None and not transcript_result.isVisible()
        transcript_tabs = workspace.findChild(QQuickItem, "transcriptWorkspaceTabs")
        assert transcript_tabs is not None
        transcript_tabs.setProperty("currentIndex", 1)
        assert _process_until(
            lambda: workspace.property("activeMode") == "transcript"
            and transcript_tabs.property("currentIndex") == 1
        )
        timeline_overlay_render = root.grabWindow()
        timeline_overlay_path = tmp_path / "timeline-audio-subtitle-overlay.png"
        assert not timeline_overlay_render.isNull()
        assert timeline_overlay_render.save(str(timeline_overlay_path))
        controllers.workspace_workflow.cancelWorkflow(workflow_run_id)
        assert controllers.workspace.workflowPending is False
        assert _process_until(lambda: not workflow_banner.isVisible())
        fixed_tool_panel_width = float(tool_panel.width())
        fixed_preview_geometry = geometry(preview_viewport)
        fixed_timeline_geometry = geometry(timeline)
        for mode in modes:
            workspace.setProperty("activeMode", mode)
            for _ in range(6):
                QCoreApplication.processEvents()
                time.sleep(0.01)
            assert workspace.property("activeMode") == mode
            assert timeline.isVisible() and preview_viewport.isVisible()
            assert abs(float(tool_panel.width()) - fixed_tool_panel_width) <= 2
            assert all(
                abs(actual - expected) <= 2
                for actual, expected in zip(geometry(preview_viewport), fixed_preview_geometry, strict=True)
            )
            assert all(
                abs(actual - expected) <= 2
                for actual, expected in zip(geometry(timeline), fixed_timeline_geometry, strict=True)
            )

        settings_dialog = workspace.findChild(QObject, "settingsDialog")
        settings_tabs = workspace.findChild(QQuickItem, "settingsTabs")
        auto_continue_setting = workspace.findChild(QQuickItem, "autoContinueSetting")
        auto_save_notice = workspace.findChild(QQuickItem, "settingsAutoSaveNotice")
        settings_close = workspace.findChild(QQuickItem, "settingsCloseButton")
        assert all(
            item is not None
            for item in (
                settings_dialog,
                settings_tabs,
                auto_continue_setting,
                auto_save_notice,
                settings_close,
            )
        )
        assert QMetaObject.invokeMethod(settings_dialog, "open")
        assert _process_until(lambda: auto_continue_setting.isVisible() and auto_save_notice.isVisible())
        settings_render = root.grabWindow()
        assert not settings_render.isNull()
        assert settings_render.save(str(tmp_path / "settings-dialog.png"))
        persisted_before = (
            ServiceSettingsRepository(os.environ["MEDIAFLOW_SERVICE_SETTINGS_PATH"])
            .load()
            .workflow.auto_continue
        )
        assert QMetaObject.invokeMethod(auto_continue_setting, "click")
        assert _process_until(
            lambda: ServiceSettingsRepository(os.environ["MEDIAFLOW_SERVICE_SETTINGS_PATH"])
            .load()
            .workflow.auto_continue
            is not persisted_before,
            timeout=3,
        )
        assert QMetaObject.invokeMethod(settings_close, "click")

        title_export = root.findChild(QQuickItem, "titleExportButton")
        assert title_export is not None and title_export.isVisible()
        assert QMetaObject.invokeMethod(title_export, "click")
        assert _process_until(lambda: workspace.property("activeMode") == "export")

        def export_buttons_are_visible() -> bool:
            export_panel = workspace.findChild(QQuickItem, "exportPanel")
            export_to_project = workspace.findChild(QQuickItem, "exportToProjectButton")
            export_as = workspace.findChild(QQuickItem, "exportAsButton")
            return (
                export_panel is not None
                and export_panel.isVisible()
                and export_to_project is not None
                and export_to_project.isVisible()
                and export_as is not None
                and export_as.isVisible()
            )

        assert _process_until(export_buttons_are_visible)
        for _ in range(12):
            QCoreApplication.processEvents()
            time.sleep(0.02)
        export_to_project = workspace.findChild(QQuickItem, "exportToProjectButton")
        export_as = workspace.findChild(QQuickItem, "exportAsButton")
        assert export_to_project is not None
        assert export_as is not None
        assert export_to_project.property("text") == "开始导出视频"
        export_default_path = workspace.findChild(QQuickItem, "exportDefaultPath")
        assert export_default_path is not None and export_default_path.isVisible()
        assert export_default_path.property("text") == controllers.export.defaultExportDirectory
        assert export_as.property("text") == "另存为…"
        burn_subtitle = workspace.findChild(
            QQuickItem, "exportBurnSubtitleTrack-" + subtitle_projection["trackId"]
        )
        subtitle_color = workspace.findChild(QQuickItem, "exportSubtitleColor")
        style_override = workspace.findChild(QQuickItem, "exportSubtitleStyleOverride")
        assert all(
            item is not None
            for item in (
                burn_subtitle,
                subtitle_color,
                style_override,
            )
        )
        preview = workspace.findChild(QQuickItem, "previewPlayer")
        preview_viewport.seek(moved_projection["startFrame"] + 1)
        assert _process_until(lambda: preview.property("position") == moved_projection["startFrame"] + 1)
        if not burn_subtitle.property("checked"):
            assert QMetaObject.invokeMethod(burn_subtitle, "click")
        if not style_override.property("checked"):
            assert QMetaObject.invokeMethod(style_override, "click")
        subtitle_color.setProperty("text", "#00FF00")

        def export_preview_matches_options() -> bool:
            options = workspace.property("exportPreviewOptions").toVariant()
            export_subtitle_preview = workspace.findChild(
                QQuickItem, "exportSubtitlePreview-" + subtitle_projection["trackId"]
            )
            return (
                [item["track_id"] for item in options.get("subtitleBurnIn", [])]
                == [subtitle_projection["trackId"]]
                and export_subtitle_preview is not None
                and export_subtitle_preview.isVisible()
                and json.loads(export_subtitle_preview.property("styleJson")).get("font_color") == "#00FF00"
                and str(export_subtitle_preview.property("source").toString()).startswith("image://libass/")
            )

        assert _process_until(export_preview_matches_options, timeout=3), {
            "options": workspace.property("exportPreviewOptions").toVariant(),
            "subtitleTrackOptions": controllers.export.subtitleTrackOptions,
            "burnChecked": burn_subtitle.property("checked"),
        }
        export_render = root.grabWindow()
        assert not export_render.isNull()
        assert export_render.save(str(tmp_path / "one-click-project-export.png"))
        assert QMetaObject.invokeMethod(export_to_project, "click")
        assert _process_until(
            lambda: controllers.tasks.latestTask("export", controllers.workspace.activeSequenceId).get(
                "status"
            )
            in {"completed", "failed", "cancelled"},
            timeout=30,
        )
        export_task = controllers.tasks.latestTask("export", controllers.workspace.activeSequenceId)
        assert export_task["status"] == "completed", export_task
        assert export_task["artifacts"]
        exported_artifact = Path(export_task["artifacts"][0])
        if not exported_artifact.is_absolute():
            exported_artifact = Path(controllers.workspace.projectPath) / exported_artifact
        assert exported_artifact.is_file() and exported_artifact.stat().st_size > 0
        export_task_panel = workspace.findChild(QQuickItem, "exportTaskPanel")
        assert export_task_panel is not None and export_task_panel.isVisible()
        assert workspace.property("activeMode") == "export"
        task_details_button = export_task_panel.findChild(QQuickItem, "contextTaskDetailsButton")
        assert task_details_button is not None and task_details_button.isVisible()
        assert QMetaObject.invokeMethod(task_details_button, "click")
        assert _process_until(lambda: workspace.property("activeMode") == "tasks")
        task_center_panel = workspace.findChild(QQuickItem, "taskCenterPanel")
        task_center_list = workspace.findChild(QQuickItem, "taskCenterList")
        assert task_center_panel is not None and task_center_panel.isVisible()
        assert task_center_list is not None and task_center_list.isVisible()
        workspace.setProperty("activeMode", "transcript")
        transcript_tabs = workspace.findChild(QQuickItem, "transcriptWorkspaceTabs")
        assert transcript_tabs is not None
        transcript_tabs.setProperty("currentIndex", 2)
        QCoreApplication.processEvents()
        translation_observation: dict[str, object] = {}

        def translation_target_is_ready() -> bool:
            translation_panel = workspace.findChild(QQuickItem, "translationSectionPanel")
            if translation_panel is None or not translation_panel.isVisible():
                translation_observation.update(panelVisible=False)
                return False
            translation_target = translation_panel.findChild(
                QQuickItem,
                "translationTargetLanguage",
            )
            translation_observation.update(
                panelVisible=True,
                targetFound=translation_target is not None,
                targetVisible=(translation_target.isVisible() if translation_target is not None else False),
                currentValue=(
                    translation_target.property("currentValue") if translation_target is not None else None
                ),
                controllerDefault=controllers.settings.defaultTranslationLanguage,
            )
            return (
                translation_target is not None
                and translation_target.isVisible()
                and translation_target.property("currentValue") == "zh_CN"
            )

        assert _process_until(translation_target_is_ready), translation_observation
        translation_summary = workspace.findChild(QQuickItem, "translationComparisonSummary")
        translation_list = workspace.findChild(QQuickItem, "translationComparisonList")
        assert translation_summary is not None and translation_summary.isVisible()
        assert translation_list is not None and translation_list.property("count") == 1

        def visible_translation_control(object_name: str) -> QQuickItem | None:
            return next(
                (
                    item
                    for item in _visual_items(translation_list)
                    if item.objectName() == object_name and item.isVisible()
                ),
                None,
            )

        assert _process_until(
            lambda: visible_translation_control("translationTargetEditor") is not None
            and visible_translation_control("translationSaveSegmentButton") is not None
        ), {
            "listHeight": translation_list.height(),
            "listWidth": translation_list.width(),
            "contentHeight": translation_list.property("contentHeight"),
            "contentY": translation_list.property("contentY"),
            "visible": translation_list.isVisible(),
        }
        translation_editor = visible_translation_control("translationTargetEditor")
        translation_save = visible_translation_control("translationSaveSegmentButton")
        assert translation_editor is not None and translation_save is not None
        assert translation_editor.property("text") == "叠加在音频波形上的字幕"
        translation_editor.forceActiveFocus()
        assert _process_until(lambda: translation_editor.property("activeFocus") is True)
        translation_editor.setProperty("text", "用户校对后的译文")
        controllers.language_settings.selectGlossaryTerm("")
        assert _process_until(
            lambda: visible_translation_control("translationTargetEditor") is not None
            and visible_translation_control("translationSaveSegmentButton") is not None
        )
        translation_editor = visible_translation_control("translationTargetEditor")
        translation_save = visible_translation_control("translationSaveSegmentButton")
        assert translation_editor is not None and translation_save is not None
        assert translation_editor.property("text") == "用户校对后的译文"
        assert QMetaObject.invokeMethod(translation_save, "click")
        assert _process_until(
            lambda: controllers.session.state.binding.current.list_subtitle_segments(translated_document_id)[
                0
            ].text
            == "用户校对后的译文"
        )
        assert (
            controllers.session.state.binding.current.list_subtitle_segments(subtitle_document_id)[0].text
            == "Subtitle over the audio waveform"
        )
        translation_render = root.grabWindow()
        assert not translation_render.isNull()
        assert translation_render.save(str(tmp_path / "translation-bilingual-review.png"))
        workspace.setProperty("activeMode", "highlight")
        highlight_document = workspace.findChild(QQuickItem, "highlightSourceDocument")
        controllers.subtitle_view.selectSubtitleDocument(translated_document_id)
        assert highlight_document is not None
        assert _process_until(lambda: highlight_document.property("currentValue") == translated_document_id)
        controllers.subtitle_view.selectSubtitleDocument(subtitle_document_id)
        assert _process_until(lambda: highlight_document.property("currentValue") == subtitle_document_id)
        workspace.setProperty("activeMode", "media")
        media_task_panel = workspace.findChild(QQuickItem, "mediaTaskPanel")
        assert media_task_panel is not None
        if media_task_panel.isVisible():
            assert (
                controllers.tasks.latestMediaTask(controllers.media.selectedAssetId).get("status")
                != "completed"
            )

        master_bus = next(
            controllers.audio.audioBusesModel.get(index)
            for index in range(controllers.audio.audioBusesModel.rowCount())
            if controllers.audio.audioBusesModel.get(index)["name"] == "主总线"
        )
        controllers.audio.addAudioBus("旁白")
        custom_bus = next(
            controllers.audio.audioBusesModel.get(index)
            for index in range(controllers.audio.audioBusesModel.rowCount())
            if controllers.audio.audioBusesModel.get(index)["name"] == "旁白"
        )
        assert custom_bus["parentBusId"] == master_bus["busId"]
        controllers.audio.updateAudioBus(custom_bus["busId"], -1.0, False, False, master_bus["busId"], "mono")
        assert (
            controllers.audio.audioBusesModel.get(
                controllers.audio.audioBusesModel.findRow("busId", custom_bus["busId"])
            )["channelLayout"]
            == "mono"
        )
        controllers.audio.selectAudioBus(master_bus["busId"])
        controllers.audio.updateAudioBus(master_bus["busId"], -3.0, False, False)
        controllers.audio.addAudioEffect(master_bus["busId"], "limiter")
        assert controllers.audio.audioEffectsModel.rowCount() == 1
        assert controllers.audio.audioEffectsModel.get(0)["kind"] == "limiter"
        limiter_id = controllers.audio.audioEffectsModel.get(0)["effectId"]
        controllers.audio.selectAudioEffect(limiter_id)
        assert controllers.audio.audioEffectParametersModel.get(0)["key"] == "ceiling_db"
        controllers.audio.setAudioEffectParameter(limiter_id, "ceiling_db", -2.0)
        assert controllers.audio.audioEffectsModel.get(0)["parameters"]["ceiling_db"] == -2.0
        controllers.audio.addAudioEffect(master_bus["busId"], "compressor")
        compressor_id = controllers.audio.selectedAudioEffectId
        controllers.audio.moveAudioEffect(compressor_id, 0)
        assert controllers.audio.audioEffectsModel.get(0)["effectId"] == compressor_id
        presets = controllers.audio.audioEffectPresets("compressor")
        assert {item["presetId"] for item in presets} >= {"default", "dialogue", "strong"}
        controllers.audio.applyAudioEffectPreset(compressor_id, "dialogue")
        assert controllers.audio.audioEffectsModel.get(0)["parameters"]["threshold_db"] == -20.0
        controllers.audio.removeAudioEffect(compressor_id)
        assert controllers.audio.audioEffectsModel.rowCount() == 1
        controllers.audio.selectAudioEffect(limiter_id)

        controllers.audio.analyzeLoudness()
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            QCoreApplication.processEvents()
            analyze_tasks = [
                controllers.tasks.tasksModel.get(index)
                for index in range(controllers.tasks.tasksModel.rowCount())
                if controllers.tasks.tasksModel.get(index)["kind"] == "analyze"
            ]
            if analyze_tasks and analyze_tasks[0]["status"] in {"completed", "failed"}:
                break
            time.sleep(0.02)
        assert analyze_tasks[0]["status"] == "completed", analyze_tasks[0]["error"]
        assert _process_until(
            lambda: "integratedLufs" in controllers.audio.audioMetrics,
            timeout=10,
        ), controllers.audio.audioMetrics
        assert -100.0 < controllers.audio.audioMetrics["integratedLufs"] < 0.0
        workspace.setProperty("activeMode", "audio")
        assert _process_until(
            lambda: any(
                item.isVisible()
                and str(item.property("text")).endswith("LUFS")
                and not str(item.property("text")).startswith("—")
                for item in workspace.findChildren(QQuickItem, "audioMetricValue3")
            )
        )
        integrated_texts = workspace.findChildren(QQuickItem, "audioMetricValue3")
        visible_values = [str(item.property("text")) for item in integrated_texts if item.isVisible()]
        assert any(value.endswith("LUFS") and not value.startswith("—") for value in visible_values)
        audio_task = controllers.tasks.latestCommandTask(
            "analyze_loudness", controllers.workspace.activeSequenceId
        )
        assert audio_task["status"] == "completed"
        audio_task_panel = workspace.findChild(QQuickItem, "audioAnalysisTaskPanel")
        assert audio_task_panel is not None and audio_task_panel.isVisible()
        parameter_list = workspace.findChild(QQuickItem, "audioParameterList")
        audio_scroll = workspace.findChild(QQuickItem, "audioScroll")
        audio_content = workspace.findChild(QQuickItem, "audioContent")
        assert parameter_list is not None and parameter_list.isVisible(), (
            controllers.audio.selectedAudioBusId,
            controllers.audio.selectedAudioEffectId,
            parameter_list.width() if parameter_list else None,
            parameter_list.height() if parameter_list else None,
            parameter_list.parent().property("width") if parameter_list else None,
            parameter_list.parent().property("height") if parameter_list else None,
            parameter_list.parent().property("visible") if parameter_list else None,
            (audio_scroll.width(), audio_scroll.height()) if audio_scroll else None,
            (audio_content.width(), audio_content.height()) if audio_content else None,
        )

        second_source = tmp_path / "ui-source-2.mp4"
        shutil.copyfile(source, second_source)
        asset_count_before_second_import = controllers.media.assetsModel.rowCount()
        controllers.media.importFiles([QUrl.fromLocalFile(str(second_source))])
        assert _process_until(
            lambda: controllers.media.assetsModel.rowCount() == asset_count_before_second_import + 1
            and controllers.media.selectedAssetData.get("name") == second_source.name,
            timeout=20,
        )
        second_asset_id = controllers.media.selectedAssetId
        controllers.media.selectAsset(asset_id, True)
        assert controllers.media.selectedAssetIds == [second_asset_id, asset_id]
        clip_count = controllers.timeline_view.clipsModel.rowCount()
        drop_errors: list[str] = []
        controllers.timeline_clips.errorOccurred.connect(drop_errors.append)
        controllers.timeline_clips.dropAssets(
            controllers.media.selectedAssetIds,
            "",
            -1,
            controllers.workspace.timelineDurationFrames,
            3.0,
            0,
            True,
            False,
        )
        assert controllers.timeline_view.clipsModel.rowCount() == clip_count + 2, {
            "errors": drop_errors,
            "pendingAssetIds": list(controllers.session.state.assets.pending_batch_ids),
            "pendingProfileAssetId": controllers.session.state.assets.pending_profile_asset_id,
            "selectedAssetIds": controllers.media.selectedAssetIds,
        }

        video_track = next(
            controllers.timeline_view.tracksModel.get(index)
            for index in range(controllers.timeline_view.tracksModel.rowCount())
            if controllers.timeline_view.tracksModel.get(index)["kind"] == "video"
        )
        controllers.timeline_structure.updateTrack(
            video_track["trackId"],
            True,
            True,
            False,
            False,
            video_track["audioBusId"],
        )
        controllers.timeline_structure.moveTrack(video_track["trackId"], 1)
        moved_track = controllers.timeline_view.tracksModel.get(1)
        assert moved_track["trackId"] == video_track["trackId"]
        assert moved_track["locked"] is True

        project_path = Path(controllers.workspace.projectPath)
        current = controllers.session.state.binding.current
        recent_artifact = project_path / "exports" / "recent-output.mp4"
        export_task = current.start_task(
            ExportSequenceCommand(
                sequence_id=controllers.workspace.activeSequenceId,
                output_path=str(recent_artifact),
            )
        )
        assert current.wait_for_task(export_task.id, timeout=120).status == TaskStatus.COMPLETED
        failed_output = project_path / "exports" / "existing-output.mp4"
        failed_output.write_bytes(b"existing user output")
        failed_task = current.start_task(
            ExportSequenceCommand(
                sequence_id=controllers.workspace.activeSequenceId,
                output_path=str(failed_output),
            )
        )
        assert current.wait_for_task(failed_task.id, timeout=30).status == TaskStatus.FAILED
        controllers.workspace_project.closeProject()
        assert _process_until(
            lambda: controllers.workspace.homeSummary["failedTaskCount"] >= 1
            and controllers.workspace.homeSummary["recentArtifactCount"] >= 1
            and controllers.workspace.recentProjectsModel.rowCount() > 0
            and bool(controllers.workspace.recentProjectsModel.get(0).get("coverUrl")),
            timeout=20,
        )
        assert controllers.workspace.homeSummary["failedTaskCount"] >= 1
        assert controllers.workspace.homeSummary["recentArtifactCount"] >= 1
        recent_row = controllers.workspace.recentProjectsModel.get(0)
        assert recent_row["recentArtifact"] == str(recent_artifact)
        assert recent_row["coverUrl"]
        cover_path = Path(QUrl(recent_row["coverUrl"]).toLocalFile())
        assert cover_path.is_file() and cover_path.stat().st_size > 0
        root.setWidth(1920)
        root.setHeight(900)
        for _ in range(30):
            QCoreApplication.processEvents()
            time.sleep(0.02)
        home = page_loader.property("item")
        home_content = home.findChild(QQuickItem, "homeContent")
        home_scroll = home.findChild(QQuickItem, "homeScroll")
        create_hero = home.findChild(QQuickItem, "homeCreateHero")
        create_hero_icon = home.findChild(QQuickItem, "createProjectHeroIcon")
        create_hero_title = home.findChild(QQuickItem, "createProjectHeroTitle")
        open_existing_button = home.findChild(QQuickItem, "openExistingProjectButton")
        download_url_field = home.findChild(QQuickItem, "downloadUrlField")
        paste_download_url_button = home.findChild(QQuickItem, "pasteDownloadUrlButton")
        quick_start_download_button = home.findChild(QQuickItem, "quickStartDownloadButton")
        recent_section = home.findChild(QQuickItem, "homeRecentSection")
        recent_grid = home.findChild(QQuickItem, "recentProjectGrid")
        recent_cover = next(
            (item for item in _visual_items(home) if item.objectName() == "recentProjectCover"),
            None,
        )
        recent_card = next(
            (item for item in _visual_items(home) if item.objectName() == "recentProjectCard"),
            None,
        )
        recent_preview = next(
            (item for item in _visual_items(home) if item.objectName() == "recentProjectPreview"),
            None,
        )
        recent_remove = next(
            (item for item in _visual_items(home) if item.objectName() == "removeRecentProjectButton"),
            None,
        )
        assert home_content is not None and home_scroll is not None
        assert create_hero is not None and recent_section is not None
        assert home_content.width() >= home.width() - 66
        assert recent_section.property("level") == 1
        assert home.findChild(QQuickItem, "createProjectButton") is None
        assert create_hero.isVisible() and create_hero.property("enabled")
        assert create_hero.height() <= 260
        assert create_hero_icon is not None and 52 <= create_hero_icon.width() <= 58
        assert create_hero_title is not None and create_hero_title.isVisible()
        assert 18 <= create_hero_title.property("font").pixelSize() <= 22
        assert open_existing_button is not None and open_existing_button.isVisible()
        assert download_url_field is not None and download_url_field.isVisible()
        assert download_url_field.property("placeholderText") == "粘贴媒体或播放列表链接"
        assert paste_download_url_button is not None and paste_download_url_button.isVisible()
        assert quick_start_download_button is not None and quick_start_download_button.isVisible()
        assert quick_start_download_button.property("text") == "下载并新建项目"
        assert QMetaObject.invokeMethod(create_hero, "click")
        create_project_dialog = home.findChild(QObject, "createProjectDialog")
        create_project_name_field = home.findChild(QQuickItem, "createProjectNameField")
        confirm_create_project = home.findChild(QQuickItem, "confirmCreateProjectButton")
        assert create_project_dialog is not None and create_project_dialog.property("visible")
        assert create_project_name_field is not None and create_project_name_field.isVisible()
        assert confirm_create_project is not None
        assert confirm_create_project.property("text") == "创建项目"
        assert confirm_create_project.property("enabled") is True
        assert QMetaObject.invokeMethod(create_project_dialog, "close")
        clipboard = QGuiApplication.clipboard()
        clipboard_before = clipboard.text()
        try:
            pasted_url = "https://example.com/video"
            clipboard.setText(pasted_url)
            assert QMetaObject.invokeMethod(paste_download_url_button, "click")
            assert _process_until(lambda: download_url_field.property("text") == pasted_url)
        finally:
            clipboard.setText(clipboard_before)
        assert recent_section.y() > create_hero.y() + create_hero.height()
        assert recent_cover is not None and recent_cover.isVisible(), (
            (recent_section.x(), recent_section.y(), recent_section.width(), recent_section.height()),
            (
                recent_grid.x(),
                recent_grid.y(),
                recent_grid.width(),
                recent_grid.height(),
                recent_grid.property("count"),
            )
            if recent_grid is not None
            else None,
            [item.objectName() for item in _visual_items(home) if item.objectName()],
        )
        assert recent_card is not None and 1.08 <= recent_card.height() / recent_card.width() <= 1.18
        assert recent_preview is not None
        assert recent_remove is not None and recent_remove.isVisible()
        assert abs(recent_preview.width() / recent_preview.height() - 4 / 3) < 0.02
        assert Path(QUrl(recent_cover.property("source")).toLocalFile()) == cover_path
        home_render = engine.rootObjects()[0].grabWindow()
        home_render_path = tmp_path / "home-with-real-project-cover.png"
        assert not home_render.isNull() and home_render.save(str(home_render_path))
        assert home_render_path.is_file() and home_render_path.stat().st_size > 0
        cover_origin = recent_cover.mapToScene(QPointF(0, 0))
        image_scale_x = home_render.width() / root.width()
        image_scale_y = home_render.height() / root.height()
        sampled_colors = {
            home_render.pixelColor(
                round((cover_origin.x() + x) * image_scale_x),
                round((cover_origin.y() + y) * image_scale_y),
            ).rgba()
            for x in range(8, round(recent_cover.width()) - 8, 16)
            for y in range(8, round(recent_cover.height()) - 8, 16)
        }
        assert len(sampled_colors) > 20
        recent_section_height = recent_section.height()
        home_content_height = float(home_scroll.property("contentHeight"))
        for index in range(9):
            name = f"Recent UI {index + 1}"
            extra_project = controllers.session._api.create_project(tmp_path / name, name)
            extra_project.close()
            controllers.session.lifecycle.remember_recent(tmp_path / name)
        assert _process_until(lambda: controllers.workspace.recentProjectsModel.rowCount() == 10)
        root.setWidth(1920)
        root.setHeight(900)
        for _ in range(30):
            QCoreApplication.processEvents()
            time.sleep(0.02)
        home = page_loader.property("item")
        home_scroll = home.findChild(QQuickItem, "homeScroll")
        recent_section = home.findChild(QQuickItem, "homeRecentSection")
        recent_grid = home.findChild(QQuickItem, "recentProjectGrid")
        assert home_scroll is not None and recent_section is not None and recent_grid is not None
        assert abs(recent_section.height() - recent_section_height) <= 1
        assert abs(float(home_scroll.property("contentHeight")) - home_content_height) <= 1
        assert recent_grid.property("interactive") is True
        assert float(recent_grid.property("contentHeight")) > recent_grid.height()
        visible_cards = [
            item
            for item in _visual_items(home)
            if item.objectName() == "recentProjectCard" and item.isVisible()
        ]
        assert visible_cards
        assert all(1.08 <= item.height() / item.width() <= 1.18 for item in visible_cards)
        home_scroll.setProperty("contentY", 0.0)
        recent_grid.setProperty(
            "contentY",
            min(
                float(recent_grid.property("cellHeight")),
                float(recent_grid.property("contentHeight")) - recent_grid.height(),
            ),
        )
        QCoreApplication.processEvents()
        assert float(recent_grid.property("contentY")) > 0
        assert abs(float(home_scroll.property("contentY"))) < 0.5
        assert QMetaObject.invokeMethod(recent_grid, "positionViewAtBeginning")
        QCoreApplication.processEvents()
        many_projects_render = engine.rootObjects()[0].grabWindow()
        many_projects_render_path = tmp_path / "home-with-ten-recent-projects.png"
        assert not many_projects_render.isNull()
        assert many_projects_render.save(str(many_projects_render_path))
        recent_remove = next(
            item
            for item in _visual_items(home)
            if item.objectName() == "removeRecentProjectButton" and item.isVisible()
        )
        assert recent_remove.property("text") == ""
        assert recent_remove.property("iconName") == "close"
        assert recent_remove.property("toolTipText") == "移除"
        assert recent_remove.width() == 28
        assert recent_remove.property("danger") is False
        removed_project_path = Path(recent_remove.property("projectPath"))
        assert QMetaObject.invokeMethod(recent_remove, "click")
        assert _process_until(lambda: controllers.workspace.recentProjectsModel.rowCount() == 9)
        persisted_recent_paths = (
            DesktopSettingsRepository(os.environ["MEDIAFLOW_DESKTOP_SETTINGS_PATH"])
            .load()
            .ui.recent_project_paths
        )
        assert str(removed_project_path) not in persisted_recent_paths
        assert (removed_project_path / "project.mfp").is_file()
    finally:
        controllers.shutdown()
        engine.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        QCoreApplication.processEvents()
    assert {
        name: _windows_environment(name) for name in ("MLT_DATA", "MLT_REPOSITORY", "MLT_REPOSITORY_DENY")
    } == mlt_environment_before
    assert _windows_dll_directory() == dll_directory_before
