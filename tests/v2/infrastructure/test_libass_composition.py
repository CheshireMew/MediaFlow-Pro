import json
import subprocess
from pathlib import Path
from urllib.parse import quote

import pytest
from PySide6.QtCore import QSize, QUrl
from PySide6.QtGui import QImage
from PySide6.QtQml import QQmlComponent, QQmlEngine, QQmlPropertyMap

from mediaflow.application.asset_service import AssetService
from mediaflow.application.timeline_editor import TimelineEditor
from mediaflow.desktop.presentation_subtitles import built_in_subtitle_style_presets
from mediaflow.desktop.subtitle_image_provider import SubtitleImageProvider
from mediaflow.domain.enums import ColorMode, ExportFormat, SequenceKind, TrackKind
from mediaflow.domain.exports import ExportPreset, SubtitleStyle
from mediaflow.domain.project import ProjectProfile, Sequence
from mediaflow.domain.subtitles import SubtitleCue, active_subtitle_intervals
from mediaflow.domain.timeline import ClipTransform, TimelineState
from mediaflow.infrastructure.ffmpeg_runner import FfmpegRunner
from mediaflow.infrastructure.libass_api import libass_library_path
from mediaflow.infrastructure.media_probe import MediaProbe
from mediaflow.infrastructure.mlt.compiler import TimelineCompiler
from mediaflow.infrastructure.mlt.export_service import ExportAttemptError, MltExportService
from mediaflow.infrastructure.mlt.export_types import RuntimeExportPreset
from mediaflow.infrastructure.mlt.gpu_processing import (
    MltGpuProcessing,
    gpu_consumer_arguments,
    probe_gpu_processing,
)
from mediaflow.infrastructure.project_repository import ProjectRepository
from mediaflow.infrastructure.runtime_context import RuntimeContext
from mediaflow.infrastructure.subprocess_runner import background_creation_flags
from mediaflow.infrastructure.subtitle_bitmap_cache import (
    SubtitleBitmapCache,
    SubtitleRasterizer,
)
from tests.v2.real_media import generate_real_media


@pytest.fixture
def subtitle_paths():
    paths = RuntimeContext.discover().paths
    if not libass_library_path(paths).is_file():
        pytest.skip("libass runtime is not prepared")
    return paths


def test_subtitle_intervals_keep_integer_frames_and_crossing_overlaps() -> None:
    cues = [SubtitleCue(0, 30, "A"), SubtitleCue(10, 20, "B"),
            SubtitleCue(20, 40, "C"), SubtitleCue(0, 40, "")]
    assert list(active_subtitle_intervals(cues, 15, 35)) == [
        (15, 20, ("A", "B")), (20, 30, ("A", "C")), (30, 35, ("C",)),
    ]
    assert list(active_subtitle_intervals(cues, 40, 41)) == []


def test_gpu_consumer_keeps_encoder_properties_and_one_context_thread() -> None:
    arguments = gpu_consumer_arguments(Path("export.mp4"), ["vcodec=h264_nvenc", "cq=20"])
    assert "0.vcodec=h264_nvenc" in arguments and "0.cq=20" in arguments
    assert "real_time=-1" in arguments and "0.real_time=-1" not in arguments


def test_libass_renders_plain_text_multiline_and_style(subtitle_paths) -> None:
    style = SubtitleStyle(font_family="Microsoft YaHei", font_size=24, outline_size=2)
    with SubtitleRasterizer(subtitle_paths, style, 960, 540) as renderer:
        one, x, y = renderer.render(("合理的中文字幕",))
        assert 0 <= x < 960 and 300 < y < 540
        assert 140 < one.width() < 240 and 15 < one.height() < 70
        literal, _, _ = renderer.render((r"A\NB",))
        multiline, _, _ = renderer.render(("A\nB",))
        assert literal.width() > multiline.width() * 2
        assert multiline.height() > literal.height() * 1.4
        braces, _, _ = renderer.render((r"{\b1}",))
        control, _, _ = renderer.render(("b1",))
        assert braces.width() > control.width() * 1.5
        overlap, _, _ = renderer.render(("第一行", "第二行"))
        assert overlap.height() > one.height() * 1.5
    decorated = style.model_copy(update={"font_color": "#00FF00", "outline_color": "#0000FF",
        "background_enabled": True, "background_color": "#FF0000", "background_opacity": 0.5,
        "background_padding": 6, "shadow_size": 3})
    with SubtitleRasterizer(subtitle_paths, decorated, 960, 540) as renderer:
        image, _, _ = renderer.render(("字幕样式",))
        colors = [image.pixelColor(x, y) for y in range(image.height()) for x in range(image.width())]
        assert any(c.green() > 200 and c.red() < 20 and c.alpha() > 200 for c in colors)
        assert any(c.blue() > 200 and c.red() < 20 and c.alpha() > 200 for c in colors)
        assert any(c.red() > 200 and 100 < c.alpha() < 160 for c in colors)


def test_subtitle_cache_and_preview_use_identical_pixels(subtitle_paths, tmp_path: Path) -> None:
    style = SubtitleStyle()
    cache = SubtitleBitmapCache(subtitle_paths, tmp_path)
    cues = [SubtitleCue(10, 20, "同一条字幕"), SubtitleCue(30, 45, "同一条字幕")]
    first = cache.prepare(cues, style, 960, 540, start_frame=15, end_frame=40)
    assert [(s.start_frame, s.end_frame) for s in first] == [(15, 20), (30, 40)]
    bitmap = first[0].bitmap
    assert bitmap.y + bitmap.height <= 540 - 20
    assert first[1].bitmap.path == bitmap.path
    timestamp = bitmap.path.stat().st_mtime_ns
    second = cache.prepare(cues, style, 960, 540, start_frame=0, end_frame=45)
    assert second[0].bitmap.path.stat().st_mtime_ns == timestamp
    shifted = cache.prepare(cues, style.model_copy(update={"position_y": 0.6}), 960, 540,
                            start_frame=0, end_frame=45)[0].bitmap
    assert shifted.path != bitmap.path and shifted.y < bitmap.y - 50
    provider = SubtitleImageProvider(subtitle_paths)
    try:
        size = QSize()
        preview = provider.requestImage(quote(json.dumps({"width": 960, "height": 540,
            "texts": ["同一条字幕"], "style": style.model_dump(mode="json")})), size, QSize())
        assert size == QSize(960, 540)
        tile = QImage(str(bitmap.path))
        assert preview.copy(bitmap.x, bitmap.y, bitmap.width, bitmap.height) == tile.convertToFormat(
            QImage.Format.Format_RGBA8888)
    finally:
        provider.close()
    # A corrupt derived cache must be regenerated from source text, not accepted
    # merely because its manifest exists.
    bitmap.path.write_bytes(b"corrupt")
    repaired = cache.prepare(cues, style, 960, 540, start_frame=0, end_frame=45)
    assert repaired[0].bitmap.sha256 == bitmap.sha256
    assert not QImage(str(bitmap.path)).isNull()


def test_qml_loads_real_libass_image_provider(subtitle_paths, qapp, qtbot) -> None:
    provider = SubtitleImageProvider(subtitle_paths)
    engine = QQmlEngine()
    engine.addImageProvider("libass", provider)
    component = QQmlComponent(engine)
    component.loadUrl(QUrl.fromLocalFile(str(Path(__file__).parents[3]
        / "mediaflow/desktop/qml/components/PreviewExportOverlay.qml")))
    item = component.createWithInitialProperties({"width": 960, "height": 540,
        "profileWidth": 960, "profileHeight": 540, "subtitleRenderSpecs": [{"track_id": "zh",
            "texts": ["预览和导出共用字幕绘制"], "style": {"font_family": "Microsoft YaHei"}},
            {"track_id": "en", "texts": ["Independent English captions"], "style": {
                "font_family": "Arial", "font_size": 16, "position_y": .9}}]})
    assert item is not None, component.errors()
    try:
        def subtitle_image(track_id="zh"):
            return next((child for child in item.childItems()
                         if child.objectName() == "exportSubtitlePreview-" + track_id), None)
        qtbot.waitUntil(lambda: subtitle_image() is not None, timeout=10000)
        preview = subtitle_image()
        qtbot.waitUntil(lambda: preview.property("sourceSize") == QSize(960, 540), timeout=10000)
        assert preview.property("progress") == 1.0
        qtbot.waitUntil(lambda: subtitle_image("en") is not None, timeout=10000)
        english = subtitle_image("en")
        english_source = english.property("source").toString()
        first_source = preview.property("source").toString()
        item.setProperty(
            "subtitleRenderSpecs",
            [
                {
                    "track_id": "zh",
                    "texts": ["暂停时也能更新字幕"],
                    "style": {"font_family": "Microsoft YaHei", "font_color": "#00FF00"},
                },
                {
                    "track_id": "en",
                    "texts": ["Independent English captions"],
                    "style": {"font_family": "Arial", "font_size": 16, "position_y": 0.9},
                },
            ],
        )
        qtbot.waitUntil(lambda: preview.property("source").toString() != first_source, timeout=10000)
        assert "00FF00" in preview.property("source").toString()
        assert subtitle_image("en") is english
        assert english.property("source").toString() == english_source
    finally:
        item.deleteLater()
        provider.close()


def test_export_subtitle_controls_share_the_domain_defaults(qapp) -> None:
    from PySide6.QtQuickControls2 import QQuickStyle

    from mediaflow.desktop.app import _qml_dll_search_path

    QQuickStyle.setStyle("Basic")
    engine = QQmlEngine()
    settings = QQmlPropertyMap()
    settings.insert("builtInSubtitleStylePresets", built_in_subtitle_style_presets())
    settings.insert("settingsData", {"subtitleStylePresets": []})
    exports = QQmlPropertyMap()
    exports.insert("subtitleFontOptions", [
        {"value": "Microsoft YaHei", "label": "微软雅黑", "available": True},
    ])
    exports.insert(
        "subtitleTrackOptions",
        [
            {
                "label": "中文",
                "value": "zh",
                "available": True,
                "style": SubtitleStyle().model_dump(mode="json"),
            }
        ],
    )
    bridge = QQmlPropertyMap()
    bridge.insert("settingsController", settings)
    bridge.insert("exportController", exports)
    engine.rootContext().setContextProperty("mediaflow", bridge)
    with _qml_dll_search_path():
        component = QQmlComponent(engine, QUrl.fromLocalFile(str(
            Path("mediaflow/desktop/qml/components/ExportSubtitleSettings.qml").resolve())))
        item = component.create()
    assert item is not None, "\n".join(error.toString() for error in component.errors())
    try:
        view = engine.newQObject(item)
        current_style = view.property("currentStyle")
        assert current_style.callWithInstance(view, []).toVariant() == SubtitleStyle().model_dump(mode="json")
        restored = engine.newObject()
        partial = engine.newObject()
        partial.setProperty("font_color", "#00FF00")
        restored.setProperty(
            "subtitle_burn_in", engine.evaluate('[({track_id: "zh", style: {font_color: "#00FF00"}})]')
        )
        view.property("restore").callWithInstance(view, [restored])
        assert current_style.callWithInstance(view, []).toVariant() == SubtitleStyle(
            font_color="#00FF00").model_dump(mode="json")
    finally:
        item.deleteLater()


def test_export_subtitle_selections_keep_each_tracks_style(qapp) -> None:
    from mediaflow.desktop.app import _qml_dll_search_path
    engine = QQmlEngine()
    settings = QQmlPropertyMap()
    settings.insert("builtInSubtitleStylePresets", built_in_subtitle_style_presets())
    settings.insert("settingsData", {"subtitleStylePresets": []})
    exports = QQmlPropertyMap()
    exports.insert("subtitleFontOptions", [])
    styles = [SubtitleStyle(font_size=30, position_y=.74),
              SubtitleStyle(font_family="Arial", font_size=15, bold=False, position_y=.80)]
    exports.insert("subtitleTrackOptions", [{"label": track_id, "value": track_id,
        "available": True, "style": style.model_dump(mode="json")}
        for track_id, style in zip(["zh", "en"], styles, strict=True)])
    bridge = QQmlPropertyMap()
    bridge.insert("settingsController", settings)
    bridge.insert("exportController", exports)
    engine.rootContext().setContextProperty("mediaflow", bridge)
    with _qml_dll_search_path():
        component = QQmlComponent(engine, QUrl.fromLocalFile(str(
            Path("mediaflow/desktop/qml/components/ExportSubtitleSettings.qml").resolve())))
        item = component.create()
    assert item is not None, component.errors()
    view = engine.newQObject(item)
    def invoke(name, *values):
        args = [engine.evaluate("(" + json.dumps(value) + ")") for value in values]
        result = view.property(name).callWithInstance(view, args)
        assert not result.isError(), result.toString()
        return result.toVariant()
    try:
        invoke("restore", {"subtitle_burn_in": [{"track_id": "zh"}, {"track_id": "en"}]})
        assert invoke("exportOptions")["subtitleBurnIn"] == [
            {"track_id": "zh", "style": None}, {"track_id": "en", "style": None}]
        invoke("selectStyleTrack", "zh")
        assert invoke("currentStyle")["font_size"] == 30
        from PySide6.QtQuick import QQuickItem
        override = item.findChild(QQuickItem, "exportSubtitleStyleOverride")
        size = item.findChild(QQuickItem, "exportSubtitleFontSize")
        override.setProperty("checked", True)
        size.setProperty("value", 31)
        invoke("selectStyleTrack", "en")
        assert invoke("currentStyle")["font_size"] == 15
        assert invoke("currentStyle")["font_family"] == "Arial"
        values = invoke("exportOptions")["subtitleBurnIn"]
        assert values[0]["style"]["font_size"] == 31 and values[1]["style"] is None
        invoke("restore", {"subtitle_burn_in": values})
        assert invoke("exportOptions")["subtitleBurnIn"] == values
        invoke("setTrackSelected", "zh", False)
        assert invoke("exportOptions")["subtitleBurnIn"] == [{"track_id": "en", "style": None}]
        invoke("setTrackSelected", "en", False)
        assert invoke("exportOptions")["subtitleBurnIn"] == []
    finally:
        item.deleteLater()


def test_export_controls_keep_backend_quality_and_hardware_defaults(qapp, qtbot) -> None:
    from PySide6.QtQuickControls2 import QQuickStyle

    from mediaflow.desktop.app import _qml_dll_search_path
    from mediaflow.desktop.presentation_export import export_format_options

    QQuickStyle.setStyle("Basic")
    engine = QQmlEngine()
    settings = QQmlPropertyMap()
    settings.insert("builtInSubtitleStylePresets", built_in_subtitle_style_presets())
    settings.insert("settingsData", {"subtitleStylePresets": []})
    exports = QQmlPropertyMap()
    exports.insert("subtitleFontOptions", [])
    exports.insert(
        "subtitleTrackOptions",
        [
            {
                "label": "中文",
                "value": "zh",
                "available": True,
                "style": SubtitleStyle().model_dump(mode="json"),
            }
        ],
    )
    exports.insert("encoderPolicyOptions", [])
    media = QQmlPropertyMap()
    media.insert("selectedWatermarkAssetId", "")
    media.insert("watermarkAssetOptions", [{"label": "无", "value": ""}])
    workspace = QQmlPropertyMap()
    for key, value in {"profileWidth": 1920, "profileHeight": 1080, "profileFpsNumerator": 25,
                       "profileFpsDenominator": 1, "profileAudioChannels": 2, "hasSequenceInOut": False,
                       "colorMode": "sdr_bt709"}.items():
        workspace.insert(key, value)
    preferences_component = QQmlComponent(engine)
    preferences_component.setData(b'import QtQml; QtObject {'
        b'function panelViewPreferences() { return {export_advanced_open: false} }'
        b'function rememberPanelPreference(key, value) {} }', QUrl())
    preferences = preferences_component.create()
    bridge = QQmlPropertyMap()
    controllers = {"settingsController": settings, "exportController": exports, "mediaController": media,
                   "workspaceViewController": workspace, "workspaceSettingsController": preferences}
    for key, value in controllers.items():
        bridge.insert(key, value)
    engine.rootContext().setContextProperty("mediaflow", bridge)
    engine.rootContext().setContextProperty("applicationMonospaceFontFamily", "Consolas")
    with _qml_dll_search_path():
        component = QQmlComponent(engine, QUrl.fromLocalFile(str(
            Path("mediaflow/desktop/qml/components/ExportSettings.qml").resolve())))
        item = component.createWithInitialProperties({
            "format": export_format_options(ColorMode.SDR_BT709)[0],
        })
    assert item is not None, "\n".join(error.toString() for error in component.errors())
    view = engine.newQObject(item)

    def invoke(name, value=None):
        args = [] if value is None else [engine.evaluate("(" + json.dumps(value) + ")")]
        result = view.property(name).callWithInstance(view, args)
        assert not result.isError(), result.toString()
        return result.toVariant()

    try:
        invoke("restore", {})
        software = {"label": "软件", "value": "software", "mode": "software", "vendor": "auto",
                    "formats": ["h264"], "available": True}
        hardware = {"label": "硬件优先", "value": "prefer_hardware:auto", "mode": "prefer_hardware",
                    "vendor": "auto", "formats": ["h264"], "available": True}
        exports.insert("encoderPolicyOptions", [software])
        qtbot.waitUntil(lambda: invoke("selectedEncoderPolicy")["mode"] == "software")
        exports.insert("encoderPolicyOptions", [software, hardware])
        qtbot.waitUntil(lambda: invoke("selectedEncoderPolicy")["mode"] == "prefer_hardware")
        options = invoke("exportOptions")
        assert options["videoProcessing"] == "auto" and options["qualityCheckProfile"] == "standard"
        assert options["qualityValue"] == 20
        assert options["subtitleBurnIn"] == []
        invoke("selectSoftwareEncoder")
        assert invoke("selectedEncoderPolicy")["mode"] == "software"
        invoke("restore", {"encoder_policy": {"mode": "software", "vendor": "auto"},
                           "video_processing": "gpu", "quality_check_profile": "screen_recording"})
        options = invoke("exportOptions")
        assert options["videoProcessing"] == "gpu" and options["qualityCheckProfile"] == "screen_recording"
        assert options["encoderPolicy"]["mode"] == "software"
        invoke("restore", {"video_processing": "cpu", "quality_check_profile": "screen_recording"})
        assert invoke("exportOptions")["videoProcessing"] == "cpu"
    finally:
        item.deleteLater()


def test_gpu_policy_preserves_hdr_and_forced_gpu_does_not_silently_fall_back(subtitle_paths) -> None:
    state = TimelineState(sequence=Sequence(project_id="test", name="HDR", kind=SequenceKind.MAIN,
        profile=ProjectProfile(color_mode=ColorMode.HDR10_BT2020_PQ, bit_depth=10)))
    preset = RuntimeExportPreset(name="HDR", format=ExportFormat.HEVC, container="mp4",
        encoder_policy={"mode": "software"}, audio_codec=None, pixel_format="yuv420p10le",
        video_codec="libx265")
    processing = MltGpuProcessing(subtitle_paths, None)
    resolved = processing.resolve(state, preset)
    assert resolved.processing_backend == "cpu" and "HDR" in resolved.processing_fallback_reason
    with pytest.raises(ValueError, match="HDR"):
        processing.resolve(state, preset.model_copy(update={"video_processing": "gpu"}))


def test_gpu_failure_recovers_through_real_cpu_export(subtitle_paths, tmp_path, monkeypatch) -> None:
    paths = subtitle_paths
    if not probe_gpu_processing(paths).available:
        pytest.skip("GPU composition is unavailable on this machine")
    source = tmp_path / "source.mp4"
    generate_real_media(source, paths, width=160, height=90)
    with ProjectRepository.create(tmp_path / "Project", "GPU recovery") as repository:
        assets = AssetService(repository, MediaProbe(paths))
        asset = assets.adopt_main_profile_from_video(assets.import_external(source).id)
        editor = TimelineEditor(repository, repository.projects.get_project().main_sequence_id)
        track = editor.add_track(TrackKind.VIDEO)
        clip = editor.add_clip(track_id=track.id, asset_id=asset.id,
                               timeline_start=0, source_in=0, duration=25)
        editor.set_clip_transform(clip.id, ClipTransform(scale_x=0.9, scale_y=0.9))
        service = MltExportService(TimelineCompiler(repository, paths), paths)
        real_attempt = service._render_attempt
        attempted = []
        def attempt(state, preset, *args, **kwargs):
            attempted.append(preset.processing_backend)
            if preset.processing_backend == "opengl-movit":
                raise ExportAttemptError("OpenGL Shading Language rendering is not supported",
                                         archived_output=None, returncode=1)
            return real_attempt(state, preset, *args, **kwargs)
        monkeypatch.setattr(service, "_render_attempt", attempt)
        preset = ExportPreset(name="Recovery", format=ExportFormat.H264, container="mp4",
            encoder_policy={"mode": "software"}, audio_codec="aac", pixel_format="yuv420p", preset="veryfast")
        result = service.export(editor.state, preset, tmp_path / "recovered.mp4")
        assert attempted == ["opengl-movit", "cpu"]
        assert result.processing_backend == "cpu" and result.processing_fallback_reason
        assert any(stream["codec_type"] == "video" for stream in result.probe["streams"])
        with pytest.raises(ExportAttemptError, match="OpenGL"):
            service.export(editor.state, preset.model_copy(update={"video_processing": "gpu"}),
                           tmp_path / "forced.mp4")
        assert not (tmp_path / "forced.mp4").exists()


@pytest.mark.parametrize("processing", ["cpu", "gpu"])
def test_real_transform_with_trimmed_source_uses_clip_local_frames(
    subtitle_paths, tmp_path, processing,
) -> None:
    paths = subtitle_paths
    if processing == "gpu" and not probe_gpu_processing(paths).available:
        pytest.skip("GPU composition is unavailable on this machine")
    runner = FfmpegRunner(paths.ffmpeg)
    for color in ("black", "red"):
        result = runner.run(["-f", "lavfi", "-i", f"color=c={color}:s=160x90:r=25:d=2",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-an", str(tmp_path / f"{color}.mp4")], timeout=30)
        assert result.returncode == 0, result.stderr
    with ProjectRepository.create(tmp_path / "Project", "Trimmed transform",
            ProjectProfile(width=160, height=90, fps_numerator=25)) as repository:
        assets = AssetService(repository, MediaProbe(paths))
        editor = TimelineEditor(repository, repository.projects.get_project().main_sequence_id)
        base = editor.add_track(TrackKind.VIDEO)
        overlay = editor.add_track(TrackKind.VIDEO)
        black = assets.import_external(tmp_path / "black.mp4")
        red = assets.import_external(tmp_path / "red.mp4")
        editor.add_clip(track_id=base.id, asset_id=black.id, timeline_start=0, source_in=0, duration=25)
        clip = editor.add_clip(track_id=overlay.id, asset_id=red.id, timeline_start=0,
                               source_in=25, duration=25)
        editor.upsert_clip_transform_keyframe(clip.id, 0, ClipTransform(scale_x=.5, scale_y=.5))
        editor.upsert_clip_transform_keyframe(clip.id, 24, ClipTransform(x=50, scale_x=.5, scale_y=.5))
        result = MltExportService(TimelineCompiler(repository, paths), paths).export(editor.state,
            ExportPreset(name="Transform", format=ExportFormat.H264, container="mp4",
                encoder_policy={"mode": "software"}, audio_codec=None, pixel_format="yuv420p",
                video_processing=processing, preset="veryfast"), tmp_path / "transform.mp4")
        raw = subprocess.run([str(paths.ffmpeg), "-v", "error", "-i", str(result.output_path),
            "-vf", r"select=eq(n\,0)+eq(n\,24)", "-vsync", "0", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
            capture_output=True, check=True, creationflags=background_creation_flags()).stdout
        def pixel(frame, x):
            offset = (frame * 160 * 90 + 20 * 160 + x) * 3
            return tuple(raw[offset:offset+3])
        assert pixel(0, 20)[0] > 200 and max(pixel(0, 120)) < 20
        assert max(pixel(1, 20)) < 20 and pixel(1, 120)[0] > 200
