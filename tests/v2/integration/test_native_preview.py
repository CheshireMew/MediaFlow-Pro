import ctypes
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QObject, QUrl
from PySide6.QtGui import QGuiApplication
from PySide6.QtQml import QQmlApplicationEngine

from mediaflow.application.asset_service import AssetService
from mediaflow.application.timeline_editor import TimelineEditor
from mediaflow.desktop.app import _qml_dll_search_path
from mediaflow.domain.enums import AssetKind, ClipMediaKind, ColorMode, ExportFormat, TrackKind
from mediaflow.domain.exports import ExportPreset
from mediaflow.domain.project import ProjectProfile
from mediaflow.domain.timeline import Clip
from mediaflow.infrastructure.media_probe import MediaProbe
from mediaflow.infrastructure.mlt import MltExportService, TimelineCompiler
from mediaflow.infrastructure.project_repository import ProjectRepository
from mediaflow.infrastructure.runtime_context import RuntimeContext
from tests.v2.real_media import generate_real_media

pytestmark = [pytest.mark.integration, pytest.mark.slow]


def test_desktop_startup_does_not_load_opencv_into_native_preview_process() -> None:
    completed = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys; import mediaflow.desktop.app; "
                "assert 'cv2' not in sys.modules, "
                "'desktop startup imported OpenCV into the native preview process'"
            ),
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert completed.returncode == 0, completed.stderr


@pytest.fixture
def native_qml_instances(qapp: QGuiApplication):
    instances: list[tuple[QQmlApplicationEngine, QObject, QObject]] = []
    yield instances
    for engine, window, preview in reversed(instances):
        preview.setProperty("source", "")
        QCoreApplication.processEvents()
        window.close()
        engine.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        QCoreApplication.processEvents()


def _load_preview_qml(engine: QQmlApplicationEngine, source: bytes, url: QUrl) -> None:
    with _qml_dll_search_path():
        engine.loadData(source, url)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows SDL audio device regression")
def test_native_preview_outputs_continuous_pitch_correct_audio_after_speed_changes_and_seeks(
    tmp_path: Path,
) -> None:
    import json

    paths = RuntimeContext.discover().paths
    source = tmp_path / "chirp.mp4"
    subprocess.run(
        [
            str(paths.ffmpeg), "-hide_banner", "-v", "error",
            "-f", "lavfi", "-i", "color=c=blue:s=320x180:r=25:d=30",
            "-f", "lavfi", "-i", "aevalsrc=0.1*sin(2*PI*(220*t+5*t*t)):s=48000:d=30",
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "32",
            "-c:a", "aac", "-ac", "2", "-shortest", str(source),
        ],
        check=True, capture_output=True, timeout=45,
    )
    with ProjectRepository.create(
        tmp_path / "Audio Project", "Audio Project",
        profile=ProjectProfile(width=320, height=180, fps_numerator=25),
    ) as repository:
        asset = AssetService(repository, MediaProbe(paths)).import_external(source)
        editor = TimelineEditor(repository, repository.projects.get_project().main_sequence_id)
        track = editor.add_track(TrackKind.VIDEO)
        editor.add_clip(
            track_id=track.id, asset_id=asset.id, timeline_start=0, source_in=0, duration=750,
        )
        graph = tmp_path / "audio-test.mlt"
        TimelineCompiler(repository, paths).write(editor.state, graph, native_preview=True)
        # This captures the same SDL callback used by the physical audio device,
        # including its volume, format conversion and stop/reopen lifecycle.
        environment = os.environ.copy()
        environment.update({
            "QT_QPA_PLATFORM": "offscreen",
            "SDL_AUDIODRIVER": "disk",
            "SDL_DISKAUDIOFILE": "43",
            "SDL_DISKAUDIODELAY": "43",
        })
        completed = subprocess.run(
            [sys.executable, "-m", "tests.v2.native_audio_probe", str(graph), str(tmp_path)],
            cwd=tmp_path, env=environment, capture_output=True, text=True, timeout=65,
        )
        assert completed.returncode == 0, completed.stdout + completed.stderr
    records = json.loads((tmp_path / "audio-probe.json").read_text(encoding="utf-8"))
    assert len(records) == 11
    for record in records:
        # Ignore device initialization and the final draining callback.
        assert record["sample_count"] > 24000, record
        assert record["audible_fraction"] > 0.98, record
        # The known chirp identifies the source time. Its frequency must track
        # the video position at every rate, with pitch compensation enabled.
        frequency = record["frequency"]
        expected = 220 + 10 * (record["position"] / 25 - record["rate"] * 0.25)
        assert abs(frequency - expected) < 20, (record, frequency, expected)
        if record["name"].startswith("rate-"):
            advance = record["position"] - record["start"]
            expected_advance = 25 * record["rate"] * record["seconds"]
            assert 0.7 * expected_advance < advance < 1.2 * expected_advance, record


def test_native_qt_quick_item_decodes_real_mlt_frames_and_advances_clock(
    tmp_path: Path,
    native_qml_instances,
    capfd,
) -> None:
    paths = RuntimeContext.discover().paths
    assert paths.melt is not None
    assert paths.native_qml is not None
    plugin_names = {
        "windows": "mediaflownativeplugin.dll",
        "linux": "libmediaflownativeplugin.so",
        "macos": "libmediaflownativeplugin.dylib",
    }
    assert (paths.native_qml / "MediaFlow" / "Native" / plugin_names[paths.target.operating_system]).is_file()
    source = tmp_path / "native-source.mp4"
    generate_real_media(source, paths, width=320, height=180)

    with ProjectRepository.create(tmp_path / "Native Project", "Native Project") as repository:
        asset = AssetService(repository, MediaProbe(paths)).import_external(source)
        editor = TimelineEditor(repository, repository.projects.get_project().main_sequence_id)
        track = editor.add_track(TrackKind.VIDEO)
        editor.add_clip(
            track_id=track.id,
            asset_id=asset.id,
            timeline_start=0,
            source_in=0,
            duration=25,
        )
        graph = repository.project_dir / "cache" / "mlt" / "native-test.mlt"
        TimelineCompiler(repository, RuntimeContext.discover().paths).write(
            editor.state, graph, native_preview=True
        )
        short_graph = repository.project_dir / "cache" / "mlt" / "native-short-test.mlt"
        short_state = editor.state.model_copy(
            update={"clips": [clip.model_copy(update={"duration": 12}) for clip in editor.state.clips]}
        )
        TimelineCompiler(repository, RuntimeContext.discover().paths).write(
            short_state, short_graph, native_preview=True
        )

        app = QGuiApplication.instance() or QGuiApplication([])
        engine = QQmlApplicationEngine()
        engine.addImportPath(str(paths.native_qml))
        _load_preview_qml(
            engine,
            b"""
import QtQuick
import QtQuick.Controls
import MediaFlow.Native 1.0
ApplicationWindow {
    visible: true
    width: 320
    height: 180
    color: "black"
    MltPreviewItem { objectName: "preview"; anchors.fill: parent }
}
""",
            QUrl(),
        )
        assert engine.rootObjects()
        window = engine.rootObjects()[0]
        preview = window.findChild(QObject, "preview")
        assert preview is not None
        native_qml_instances.append((engine, window, preview))
        preview.setProperty("runtimeRoot", str(paths.mlt_root))
        preview.setProperty("mltLibrary", str(paths.mlt_library))
        preview.setProperty("mltRepository", str(paths.mlt_preview_repository))
        preview.setProperty("mltData", str(paths.mlt_data))
        open_started = time.monotonic()
        preview.setProperty("source", str(graph))

        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and preview.property("duration") <= 0:
            QCoreApplication.processEvents()
            time.sleep(0.01)
        assert preview.property("errorString") == ""
        assert preview.property("duration") == 25
        assert time.monotonic() - open_started < 0.75

        assert paths.mlt_root is not None
        library_name = {
            "windows": "avutil-*.dll", "linux": "libavutil.so*", "macos": "libavutil*.dylib",
        }[paths.target.operating_system]
        avutil = ctypes.CDLL(str(next(paths.mlt_root.glob(library_name))))
        avutil.av_log.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_char_p]
        avutil.av_log.restype = None
        capfd.readouterr()

        def warn_from_decoder(index: int) -> None:
            address = f"000000{index:010x}".encode()
            # Real FFmpeg warnings can span several callback invocations.
            avutil.av_log(None, 24, b"[h264 @ %s] diagnostic-warning", ctypes.c_char_p(address))
            avutil.av_log(None, 24, b" has more detail\n")

        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(warn_from_decoder, range(40)))
        avutil.av_log(None, 16, b"diagnostic-error code 17\n")
        avutil.av_log(None, 16, b"diagnostic-error code 18\n")
        output = capfd.readouterr().err
        assert output.count("diagnostic-warning has more detail") == 1
        assert output.count("diagnostic-error code 17") == 1
        assert output.count("diagnostic-error code 18") == 1

        seek_started = time.monotonic()
        preview.seek(15)
        while time.monotonic() - seek_started < 0.5 and preview.property("position") != 15:
            QCoreApplication.processEvents()
            time.sleep(0.005)
        assert preview.property("position") == 15
        assert time.monotonic() - seek_started < 0.5

        delivered_seek_positions: list[int] = []
        preview.positionChanged.connect(
            lambda: delivered_seek_positions.append(int(preview.property("position")))
        )
        scrub_started = time.monotonic()
        for frame in [*range(25), *range(24, -1, -1), 4, 9, 14, 19, 17]:
            preview.seek(frame)
        while time.monotonic() - scrub_started < 0.5 and preview.property("position") != 17:
            QCoreApplication.processEvents()
            time.sleep(0.005)
        assert preview.property("position") == 17
        assert time.monotonic() - scrub_started < 0.5
        for _ in range(20):
            QCoreApplication.processEvents()
            time.sleep(0.01)
        assert delivered_seek_positions[-1] == 17
        assert len(delivered_seek_positions) <= 8

        preview.seek(0)

        for _ in range(20):
            QCoreApplication.processEvents()
            time.sleep(0.01)
        image = app.primaryScreen().grabWindow(int(window.winId())).toImage()
        assert not image.isNull()
        colors = {
            image.pixelColor(x, y).rgb()
            for x in range(20, image.width(), 40)
            for y in range(20, image.height(), 40)
        }
        assert len(colors) > 5

        exported = MltExportService(
            TimelineCompiler(repository, RuntimeContext.discover().paths), paths
        ).export(
            editor.state,
            ExportPreset(
                name="Preview Parity",
                format=ExportFormat.H264,
                container="mp4",
                encoder_policy={"mode": "software"},
                audio_codec="aac",
                pixel_format="yuv420p",
                quality_value=18,
                preset="veryfast",
                gop_frames=25,
            ),
            repository.project_dir / "exports" / "preview-parity.mp4",
        )
        extracted = subprocess.run(
            [
                str(paths.ffmpeg),
                "-hide_banner",
                "-loglevel",
                "error",
                "-i",
                str(exported.output_path),
                "-frames:v",
                "1",
                "-f",
                "rawvideo",
                "-pix_fmt",
                "rgb24",
                "-",
            ],
            capture_output=True,
            timeout=30,
            check=True,
        ).stdout
        export_means = [sum(extracted[channel::3]) / (len(extracted) / 3) for channel in range(3)]
        preview_means = [
            sum(
                image.pixelColor(x, y).getRgb()[channel]
                for x in range(image.width())
                for y in range(image.height())
            )
            / (image.width() * image.height())
            for channel in range(3)
        ]
        assert all(
            abs(preview_value - export_value) <= 15
            for preview_value, export_value in zip(preview_means, export_means, strict=True)
        )

        forward_range_positions: list[int] = []
        preview.positionChanged.connect(
            lambda: forward_range_positions.append(int(preview.property("position")))
        )
        preview.seek(4)
        preview.playRange(4, 9)
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and (
            preview.property("position") != 8 or preview.property("playing")
        ):
            QCoreApplication.processEvents()
            time.sleep(0.01)
        assert preview.property("position") == 8
        assert preview.property("playing") is False
        assert forward_range_positions
        assert all(4 <= frame <= 8 for frame in forward_range_positions)

        preview.seek(0)
        deadline = time.monotonic() + 1
        while time.monotonic() < deadline and preview.property("position") != 0:
            QCoreApplication.processEvents()
            time.sleep(0.005)
        assert preview.property("position") == 0

        preview.setProperty("playbackRate", -1.0)
        reverse_range_positions: list[int] = []
        preview.positionChanged.connect(
            lambda: reverse_range_positions.append(int(preview.property("position")))
        )
        preview.seek(8)
        preview.playRange(4, 9)
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and (
            preview.property("position") != 4 or preview.property("playing")
        ):
            QCoreApplication.processEvents()
            time.sleep(0.01)
        assert preview.property("position") == 4
        assert preview.property("playing") is False
        assert reverse_range_positions
        assert all(4 <= frame <= 8 for frame in reverse_range_positions)

        preview.setProperty("playbackRate", 1.0)
        preview.seek(12)
        preview.playRange(12, 13)
        deadline = time.monotonic() + 1
        while time.monotonic() < deadline and preview.property("position") != 12:
            QCoreApplication.processEvents()
            time.sleep(0.01)
        assert preview.property("position") == 12
        assert preview.property("playing") is False

        def wait_for_transport(predicate) -> None:
            timeout = time.monotonic() + 3
            while not predicate() and time.monotonic() < timeout:
                QCoreApplication.processEvents()
                time.sleep(0.005)
            assert predicate(), {
                "position": preview.property("position"),
                "playing": preview.property("playing"),
                "error": preview.property("errorString"),
            }

        # Starting a new range during playback must restart the consumer once.
        preview.seek(0)
        preview.playRange(0, 25)
        wait_for_transport(lambda: preview.property("playing") and preview.property("position") >= 2)
        changes = []

        def playing_changed() -> None:
            changes.append(preview.property("playing"))

        preview.playingChanged.connect(playing_changed)
        preview.seek(12)
        preview.playRange(0, 25)
        wait_for_transport(lambda: preview.property("playing") and preview.property("position") >= 14)
        preview.playingChanged.disconnect(playing_changed)
        assert changes == [False, True]

        # Seeking to the terminal frame stops there in either direction.
        preview.seek(24)
        wait_for_transport(lambda: preview.property("position") == 24 and not preview.property("playing"))
        preview.setProperty("playbackRate", -1.0)
        preview.seek(20)
        preview.playRange(0, 25)
        wait_for_transport(lambda: preview.property("playing") and preview.property("position") <= 18)
        preview.seek(0)
        wait_for_transport(lambda: preview.property("position") == 0 and not preview.property("playing"))
        preview.setProperty("playbackRate", 1.0)

        # A QML handler may synchronously request another seek while processing
        # the first result; finishing delivery must preserve that newer request.
        retargeted = False

        def seek_again() -> None:
            nonlocal retargeted
            if preview.property("position") == 3 and not retargeted:
                retargeted = True
                preview.seek(17)

        preview.positionChanged.connect(seek_again)
        preview.seek(3)
        wait_for_transport(lambda: preview.property("position") == 17)
        preview.positionChanged.disconnect(seek_again)
        assert retargeted

        preview.setProperty("source", str(short_graph))
        QCoreApplication.processEvents()
        time.sleep(0.01)
        preview.setProperty("source", str(graph))
        durations_after_latest_source: list[int] = []
        preview.durationChanged.connect(
            lambda: durations_after_latest_source.append(int(preview.property("duration")))
        )
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and preview.property("duration") != 25:
            QCoreApplication.processEvents()
            time.sleep(0.01)
        assert preview.property("duration") == 25
        assert 12 not in durations_after_latest_source

        preview.seek(17)
        preview.setProperty("source", str(short_graph))
        QCoreApplication.processEvents()
        preview.setProperty("source", str(graph))
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and (
            preview.property("position") != 17 or preview.property("duration") != 25
        ):
            QCoreApplication.processEvents()
            time.sleep(0.01)
        assert preview.property("position") == 17
        assert preview.property("duration") == 25

        preview.seek(17)
        preview.setProperty("reloadToken", int(preview.property("reloadToken")) + 1)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and (
            preview.property("position") != 17 or preview.property("duration") != 25
        ):
            QCoreApplication.processEvents()
            time.sleep(0.01)
        assert preview.property("position") == 17
        assert preview.property("duration") == 25

        preview.setProperty("source", str(graph.with_name("missing.mlt")))
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and not preview.property("errorString"):
            QCoreApplication.processEvents()
            time.sleep(0.01)
        assert "not found" in preview.property("errorString")
        assert preview.property("buffering") is False
        assert preview.property("bufferedFrames") == 0
        preview.setProperty("source", str(graph))
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and (
            preview.property("duration") != 25 or preview.property("errorString")
        ):
            QCoreApplication.processEvents()
            time.sleep(0.01)
        assert preview.property("duration") == 25
        assert preview.property("errorString") == ""

        preview.seek(0)
        deadline = time.monotonic() + 1
        while time.monotonic() < deadline and preview.property("position") != 0:
            QCoreApplication.processEvents()
            time.sleep(0.005)
        assert preview.property("position") == 0
        buffer_states: list[tuple[bool, bool, int]] = []
        preview.bufferingChanged.connect(
            lambda: buffer_states.append(
                (
                    bool(preview.property("buffering")),
                    bool(preview.property("playing")),
                    int(preview.property("bufferedFrames")),
                )
            )
        )
        preview.play()
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline and preview.property("position") < 5:
            QCoreApplication.processEvents()
            time.sleep(0.01)
        assert preview.property("position") >= 5
        # Linux and macOS jobs are source-build smoke checks running on shared,
        # offscreen hosted runners; they prove native decoding and clock progress,
        # not real-time performance.  Windows is the current full acceptance
        # platform and keeps the strict zero-drop requirement here and in the
        # dedicated preview performance verification.
        if sys.platform == "win32":
            assert preview.property("droppedFrames") == 0
        assert any(buffering for buffering, _playing, _frames in buffer_states)
        assert all(
            playing
            for buffering, playing, _frames in buffer_states
            if buffering
        )
        pause_started = time.monotonic()
        preview.pause()
        while time.monotonic() - pause_started < 0.5 and (
            preview.property("playing") or preview.property("buffering")
        ):
            QCoreApplication.processEvents()
            time.sleep(0.005)
        assert preview.property("playing") is False
        assert preview.property("buffering") is False
        assert time.monotonic() - pause_started < 0.5
        assert preview.property("bufferedFrames") == 0
        preview.setProperty("source", "")
        assert preview.property("playing") is False
        assert preview.property("position") == 0
        assert preview.property("duration") == 0
        for _ in range(20):
            QCoreApplication.processEvents()
            time.sleep(0.01)
        assert preview.property("position") == 0
        assert preview.property("duration") == 0


def test_native_preview_handles_silent_video_audio_only_and_still_image(
    tmp_path: Path,
    native_qml_instances,
) -> None:
    paths = RuntimeContext.discover().paths
    assert paths.ffmpeg is not None and paths.melt is not None and paths.native_qml is not None
    silent_video = tmp_path / "silent-portrait.mp4"
    audio_only = tmp_path / "tone.wav"
    still_image = tmp_path / "still.png"
    commands = [
        [
            str(paths.ffmpeg),
            "-y",
            "-hide_banner",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=180x320:rate=25:duration=1",
            "-an",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            str(silent_video),
        ],
        [
            str(paths.ffmpeg),
            "-y",
            "-hide_banner",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=660:sample_rate=48000:duration=1",
            "-c:a",
            "pcm_s16le",
            str(audio_only),
        ],
        [
            str(paths.ffmpeg),
            "-y",
            "-hide_banner",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=180x320:rate=1",
            "-frames:v",
            "1",
            str(still_image),
        ],
    ]
    for command in commands:
        completed = subprocess.run(command, capture_output=True, text=True, timeout=60)
        assert completed.returncode == 0, completed.stderr

    profile = ProjectProfile(
        width=180,
        height=320,
        fps_numerator=25,
        fps_denominator=1,
    )
    with ProjectRepository.create(
        tmp_path / "Native Media Matrix",
        "Native Media Matrix",
        profile,
    ) as repository:
        assets = AssetService(repository, MediaProbe(paths))
        silent_asset = assets.import_external(silent_video)
        audio_asset = assets.import_external(audio_only)
        image_asset = assets.import_external(still_image)
        assert silent_asset.kind == AssetKind.VIDEO and not silent_asset.metadata.has_audio
        assert audio_asset.kind == AssetKind.AUDIO and audio_asset.metadata.has_audio
        assert image_asset.kind == AssetKind.IMAGE

        editor = TimelineEditor(repository, repository.projects.get_project().main_sequence_id)
        video_track = editor.add_track(TrackKind.VIDEO)
        audio_track = editor.add_track(TrackKind.AUDIO)
        specifications = [
            (silent_asset, video_track.id, 18, ClipMediaKind.VIDEO_ONLY),
            (audio_asset, audio_track.id, 19, ClipMediaKind.AUDIO_ONLY),
            (image_asset, video_track.id, 20, ClipMediaKind.VIDEO_ONLY),
        ]
        graphs: list[tuple[Path, int, AssetKind]] = []
        for asset, track_id, duration, media_kind in specifications:
            state = editor.state.model_copy(
                update={
                    "clips": [
                        Clip(
                            track_id=track_id,
                            asset_id=asset.id,
                            timeline_start=0,
                            source_in=0,
                            duration=duration,
                            media_kind=media_kind,
                        )
                    ]
                }
            )
            graph = repository.project_dir / "cache" / "mlt" / f"matrix-{asset.kind.value}.mlt"
            TimelineCompiler(repository, RuntimeContext.discover().paths).write(
                state, graph, native_preview=True
            )
            graphs.append((graph, duration, asset.kind))

        many_cuts = editor.state.model_copy(update={"clips": [
            Clip(
                track_id=track_id, asset_id=asset.id, timeline_start=index * 5,
                source_in=(index % 5) * 5, duration=5, media_kind=media_kind,
            )
            for index in range(96)
            for asset, track_id, media_kind in (
                (silent_asset, video_track.id, ClipMediaKind.VIDEO_ONLY),
                (audio_asset, audio_track.id, ClipMediaKind.AUDIO_ONLY),
            )
        ]})
        many_graph = repository.project_dir / "cache" / "mlt" / "many-cuts.mlt"
        TimelineCompiler(repository, paths).write(many_cuts, many_graph, native_preview=True)
        graphs.append((many_graph, 480, AssetKind.VIDEO))

        _app = QGuiApplication.instance() or QGuiApplication([])
        engine = QQmlApplicationEngine()
        engine.addImportPath(str(paths.native_qml))
        _load_preview_qml(
            engine,
            b"""
import QtQuick
import QtQuick.Controls
import MediaFlow.Native 1.0
ApplicationWindow {
    visible: true
    width: 240
    height: 400
    color: "black"
    MltPreviewItem { objectName: "preview"; anchors.fill: parent }
}
""",
            QUrl(),
        )
        assert engine.rootObjects()
        window = engine.rootObjects()[0]
        preview = window.findChild(QObject, "preview")
        assert preview is not None
        native_qml_instances.append((engine, window, preview))
        preview.setProperty("runtimeRoot", str(paths.mlt_root))
        preview.setProperty("mltLibrary", str(paths.mlt_library))
        preview.setProperty("mltRepository", str(paths.mlt_preview_repository))
        preview.setProperty("mltData", str(paths.mlt_data))

        for graph, duration, _kind in graphs:
            opened = time.monotonic()
            preview.setProperty("source", str(graph))
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline and preview.property("duration") != duration:
                QCoreApplication.processEvents()
                time.sleep(0.01)
            assert preview.property("errorString") == ""
            assert preview.property("duration") == duration
            if graph == many_graph:
                assert time.monotonic() - opened < 3.0
            start = duration // 2
            end = min(duration, start + 4)
            preview.seek(start)
            preview.playRange(start, end)
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline and (
                preview.property("position") != end - 1 or preview.property("playing")
            ):
                QCoreApplication.processEvents()
                time.sleep(0.01)
            assert preview.property("position") == end - 1
            assert preview.property("playing") is False

        preview.setProperty("source", "")


def test_native_preview_uses_display_pixels_and_refreshes_resolution_without_reopening(
    tmp_path: Path,
    native_qml_instances,
) -> None:
    from PySide6.QtCore import QSize
    from PySide6.QtQuick import QQuickWindow  # noqa: F401

    paths = RuntimeContext.discover().paths
    pattern = tmp_path / "fine-lines.ppm"
    pattern.write_bytes(b"P6\n1280 720\n255\n" + (b"\x00\x00\x00\xff\xff\xff" * 640) * 720)
    source = tmp_path / "fine-lines.mp4"
    generated = subprocess.run([
        str(paths.ffmpeg), "-v", "error", "-loop", "1", "-framerate", "25", "-i", str(pattern),
        "-t", "4", "-c:v", "libx264", "-preset", "ultrafast", "-crf", "0",
        "-pix_fmt", "yuv420p", str(source),
    ], capture_output=True, text=True, timeout=30)
    assert generated.returncode == 0, generated.stderr
    with ProjectRepository.create(
        tmp_path / "Resolution", "Resolution", ProjectProfile(width=1280, height=720, fps_numerator=25),
    ) as repository:
        asset = AssetService(repository, MediaProbe(paths)).import_external(source)
        editor = TimelineEditor(repository, repository.projects.get_project().main_sequence_id)
        track = editor.add_track(TrackKind.VIDEO)
        editor.add_clip(track_id=track.id, asset_id=asset.id, timeline_start=0, source_in=0, duration=100)
        graph = tmp_path / "resolution.mlt"
        TimelineCompiler(repository, paths).write(editor.state, graph, native_preview=True)

        engine = QQmlApplicationEngine()
        engine.addImportPath(str(paths.native_qml))
        _load_preview_qml(engine, b"""import QtQuick
import QtQuick.Controls
import MediaFlow.Native 1.0
ApplicationWindow { visible: true; width: 640; height: 360; color: "black"
    MltPreviewItem { objectName: "preview"; anchors.fill: parent }
}""", QUrl())
        window = engine.rootObjects()[0]
        preview = window.findChild(QObject, "preview")
        assert preview is not None
        native_qml_instances.append((engine, window, preview))
        ratio = window.devicePixelRatio()
        window.resize(round(1280 / ratio), round(720 / ratio))
        for name, value in (
            ("runtimeRoot", paths.mlt_root), ("mltLibrary", paths.mlt_library),
            ("mltRepository", paths.mlt_preview_repository), ("mltData", paths.mlt_data),
        ):
            preview.setProperty(name, str(value))
        preview.setProperty("source", str(graph))

        def wait_for(predicate):
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and not predicate():
                QCoreApplication.processEvents()
                time.sleep(0.005)
            assert predicate(), preview.property("errorString")

        wait_for(lambda: (
            preview.property("duration") == 100 and preview.property("frameSize") == QSize(1280, 720)
        ))
        # One-pixel lines disappear when a 720p frame is first reduced to 360p.
        image = window.grabWindow()
        assert not image.isNull()
        image.save(str(tmp_path / "native-resolution.png"))
        luminance = [image.pixelColor(x, image.height() // 2).lightnessF() for x in range(100, 300)]
        assert max(luminance) - min(luminance) > 0.8
        preview.seek(17)
        wait_for(lambda: preview.property("position") == 17)
        durations = []
        preview.durationChanged.connect(lambda: durations.append(preview.property("duration")))
        window.resize(round(640 / ratio), round(360 / ratio))
        wait_for(lambda: preview.property("frameSize") == QSize(640, 360))
        assert preview.property("position") == 17
        assert durations == []
        window.resize(round(2560 / ratio), round(1440 / ratio))
        wait_for(lambda: preview.property("frameSize") == QSize(1280, 720))
        assert preview.property("position") == 17
        preview.playRange(0, 100)
        wait_for(lambda: preview.property("playing") and preview.property("position") >= 2)
        window.resize(round(640 / ratio), round(360 / ratio))
        wait_for(lambda: preview.property("frameSize") == QSize(640, 360) and preview.property("playing"))
        before = int(preview.property("position"))
        wait_for(lambda: int(preview.property("position")) > before)
        assert durations == []
        preview.setProperty("source", "")


def test_native_preview_tone_maps_hdr_graph_on_sdr_output(
    tmp_path: Path,
    native_qml_instances,
) -> None:
    paths = RuntimeContext.discover().paths
    assert paths.melt is not None
    assert paths.native_qml is not None
    source = tmp_path / "hdr-preview-source.mp4"
    generate_real_media(source, paths, width=320, height=180)
    profile = ProjectProfile(
        width=320,
        height=180,
        fps_numerator=25,
        fps_denominator=1,
        color_mode=ColorMode.HDR10_BT2020_PQ,
        bit_depth=10,
    )

    with ProjectRepository.create(tmp_path / "HDR Preview", "HDR Preview", profile) as repository:
        asset = AssetService(repository, MediaProbe(paths)).import_external(source)
        editor = TimelineEditor(repository, repository.projects.get_project().main_sequence_id)
        track = editor.add_track(TrackKind.VIDEO)
        editor.add_clip(
            track_id=track.id,
            asset_id=asset.id,
            timeline_start=0,
            source_in=0,
            duration=25,
        )
        graph = repository.project_dir / "cache" / "mlt" / "native-hdr-test.mlt"
        document = TimelineCompiler(repository, RuntimeContext.discover().paths).write(
            editor.state, graph, native_preview=True
        )
        assert "color_sdr_to_hdr_" in document.xml
        assert "avfilter.zscale" in document.xml

        app = QGuiApplication.instance() or QGuiApplication([])
        engine = QQmlApplicationEngine()
        engine.addImportPath(str(paths.native_qml))
        _load_preview_qml(
            engine,
            b"""
import QtQuick
import QtQuick.Controls
import MediaFlow.Native 1.0
ApplicationWindow {
    visible: true
    width: 320
    height: 180
    color: "black"
    MltPreviewItem { objectName: "preview"; anchors.fill: parent; hdrEnabled: true }
}
""",
            QUrl(),
        )
        assert engine.rootObjects()
        window = engine.rootObjects()[0]
        preview = window.findChild(QObject, "preview")
        assert preview is not None
        native_qml_instances.append((engine, window, preview))
        preview.setProperty("runtimeRoot", str(paths.mlt_root))
        preview.setProperty("mltLibrary", str(paths.mlt_library))
        preview.setProperty("mltRepository", str(paths.mlt_preview_repository))
        preview.setProperty("mltData", str(paths.mlt_data))
        preview.setProperty("source", str(graph))

        # The HDR graph performs one-time zscale/plugin initialization before
        # publishing its first frame, which can exceed 10 seconds on a loaded
        # Windows runner even though the preview completes normally.
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and preview.property("duration") <= 0:
            QCoreApplication.processEvents()
            time.sleep(0.01)
        assert preview.property("errorString") == ""
        assert preview.property("hdrEnabled") is True
        assert preview.property("hdrActive") is False
        assert preview.property("duration") == 25

        for _ in range(20):
            QCoreApplication.processEvents()
            time.sleep(0.01)
        image = app.primaryScreen().grabWindow(int(window.winId())).toImage()
        assert not image.isNull()
        colors = {
            image.pixelColor(x, y).rgb()
            for x in range(20, image.width(), 40)
            for y in range(20, image.height(), 40)
        }
        luminances = [
            image.pixelColor(x, y).lightnessF()
            for x in range(20, image.width(), 40)
            for y in range(20, image.height(), 40)
        ]
        assert len(colors) > 5
        assert max(luminances) > 0.2
