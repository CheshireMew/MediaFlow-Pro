import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from PySide6.QtGui import QColor, QImage

from mediaflow.application.asset_service import AssetService
from mediaflow.application.timeline_editor import TimelineEditor
from mediaflow.composition import EditorProject
from mediaflow.domain.enums import TaskStatus, TrackKind
from mediaflow.domain.exports import ExportPreset, SubtitleBurnIn, SubtitleStyle
from mediaflow.domain.settings import ServiceSettings
from mediaflow.domain.subtitles import SubtitleDocument, SubtitleSegment
from mediaflow.domain.task_commands import ExportSequenceCommand
from mediaflow.file_digest import sha256_file
from mediaflow.infrastructure.export_quality import ExportQualityService
from mediaflow.infrastructure.media_probe import MediaProbe
from mediaflow.infrastructure.process_observers import MeltProgressObserver
from mediaflow.infrastructure.project_repository import ProjectRepository
from mediaflow.infrastructure.runtime_context import RuntimeContext
from mediaflow.infrastructure.subprocess_runner import background_creation_flags, run_cancellable_streaming
from mediaflow.infrastructure.subtitle_bitmap_cache import SubtitleBitmap, SubtitleBitmapCache
from tests.v2.real_media import generate_real_media


def test_default_subtitle_style_matches_the_requested_bold_reference() -> None:
    style = SubtitleStyle()
    assert (style.font_family, style.font_size, style.bold, style.outline_size) == (
        "Microsoft YaHei", 28, True, 2,
    )
    assert style.position_y == 0.82 and style.multiline_alignment == "bottom"


def test_subtitle_sequence_preserves_cropped_alpha_and_rebuilds_a_damaged_frame(tmp_path: Path) -> None:
    paths = RuntimeContext.discover().paths
    with ProjectRepository.create(tmp_path / "Project", "字幕帧缓存") as repository:
        source = tmp_path / "glyph.png"
        glyph = QImage(1500, 80, QImage.Format.Format_RGBA8888)
        glyph.fill(QColor(255, 255, 255, 128))
        source.write_bytes(SubtitleBitmapCache._png(glyph))
        bitmap = SubtitleBitmap(source, 20, 30, 1500, 80, sha256_file(source))
        narrow_source = tmp_path / "narrow.png"
        narrow = QImage(750, 40, QImage.Format.Format_RGBA8888)
        narrow.fill(QColor(255, 0, 0, 200))
        narrow_source.write_bytes(SubtitleBitmapCache._png(narrow))
        narrow_bitmap = SubtitleBitmap(narrow_source, 300, 40, 750, 40, sha256_file(narrow_source))
        cache = SubtitleBitmapCache(paths, repository.project_dir)
        sequence = cache.prepare_sequence([bitmap, narrow_bitmap])
        expected = sequence.files[0].read_bytes()
        assert len(expected) < 20_000
        image = QImage(str(sequence.files[0]))
        assert (image.width(), image.height()) == (1500, 80)
        assert image.pixelColor(0, 0) == QColor(255, 255, 255, 128)
        narrow_frame = QImage(str(sequence.files[1]))
        assert narrow_frame.size() == image.size()
        assert narrow_frame.pixelColor(0, 0).alpha() == 0
        assert narrow_frame.pixelColor(280, 10) == QColor(255, 0, 0, 200)
        damaged = tmp_path / "damaged.png"
        damaged.write_bytes(b"damaged frame")
        damaged.replace(sequence.files[0])
        rebuilt = cache.prepare_sequence([bitmap, narrow_bitmap])
        assert rebuilt.files[0].read_bytes() == expected


def test_progressing_process_can_run_longer_than_its_progress_timeout() -> None:
    position = [0.0]
    script = "import time\nfor n in range(14):\n print(n+1,flush=True)\n time.sleep(.1)\n"
    result = run_cancellable_streaming(
        [sys.executable, "-u", "-c", script], progress_timeout=1,
        progress_position=lambda: position[0],
        on_stdout_line=lambda line: position.__setitem__(0, float(line)),
        creationflags=background_creation_flags(),
    )
    assert result.returncode == 0 and position[0] == 14


def test_repeated_logs_do_not_keep_a_stalled_process_alive() -> None:
    script = "import time\nfor n in range(50):\n print('still here',flush=True)\n time.sleep(.05)\n"
    with pytest.raises(TimeoutError, match="没有进展"):
        run_cancellable_streaming(
            [sys.executable, "-u", "-c", script], progress_timeout=.5,
            progress_position=lambda: 0,
            creationflags=background_creation_flags(),
        )


def test_absolute_melt_frames_keep_the_stall_clock_advancing_beyond_ui_bounds() -> None:
    displayed = []
    observer = MeltProgressObserver(10, displayed.append)
    observer("Current Frame: 100")
    initial = observer.position
    observer("Current Frame: 101")
    assert observer.position > initial and displayed == [10, 10]
    observer("Current Frame: 101")
    assert observer.position == 102


def test_screen_recording_checks_retain_short_observations_and_review_long_intervals() -> None:
    log = "freeze_start: 0\nfreeze_end: 3\nfreeze_start: 5\nfreeze_end: 40\n"
    check = ExportQualityService._event_check(
        "freeze", "画面停留", log, "freeze_start:", duration_seconds=50, warning_seconds=30,
    )
    assert check.status == "warning" and check.details["starts_seconds"] == [5]
    assert check.details["observed_count"] == 2 and len(check.details["intervals"]) == 2
    short = ExportQualityService._event_check(
        "silence", "静音", "silence_start: 7", "silence_start:",
        duration_seconds=10, warning_seconds=5,
    )
    assert short.status == "passed" and short.details["observed_count"] == 1
    assert short.details["intervals"][0]["duration_seconds"] == 3


@pytest.mark.parametrize("change", ["none", "style", "corrupt", "sequence"])
def test_real_export_retry_reuses_only_a_matching_intact_encoded_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    paths = RuntimeContext.discover().paths
    source = tmp_path / "source.mp4"
    generate_real_media(source, paths, width=320, height=180)
    repository = ProjectRepository.create(tmp_path / "Project", "导出恢复")
    assets = AssetService(repository, MediaProbe(paths))
    asset = assets.adopt_main_profile_from_video(assets.import_external(source).id)
    sequence_id = repository.projects.get_project().main_sequence_id
    editor = TimelineEditor(repository, sequence_id)
    video = editor.add_track(TrackKind.VIDEO)
    subtitles = editor.add_track(TrackKind.SUBTITLE)
    editor.add_clip(track_id=video.id, asset_id=asset.id, timeline_start=0, source_in=0, duration=25)
    document = SubtitleDocument(
        project_id=repository.projects.get_project().id, asset_id=asset.id, language="zh",
    )
    repository.subtitles.create_subtitle_document(document, [SubtitleSegment(
        document_id=document.id, start_frame=0, end_frame=25, text="恢复字幕",
    )])
    repository.subtitles.place_subtitle_document(document.id, subtitles.id)
    project_dir = repository.project_dir
    output = project_dir / "exports" / "字幕成片.mp4"
    preset = ExportPreset(
        name="恢复",
        format="h264",
        container="mp4",
        encoder_policy={"mode": "software"},
        audio_codec="aac",
        pixel_format="yuv420p",
        preset="ultrafast",
        subtitle_burn_in=[SubtitleBurnIn(track_id=subtitles.id, style=None)],
    )

    def unavailable_qa(*_args, **_kwargs):
        raise RuntimeError("QA temporarily unavailable")

    with monkeypatch.context() as fault:
        fault.setattr(ExportQualityService, "analyze", unavailable_qa)
        project = EditorProject(repository, settings=ServiceSettings(), paths=paths)
        try:
            original = project.start_task(ExportSequenceCommand(
                sequence_id=sequence_id, output_path=str(output), preset=preset,
            ), [asset.id], sequence_id=sequence_id)
            failed = project.wait_for_task(original.id, timeout=60)
            assert failed.status == TaskStatus.FAILED and not output.exists()
            receipt = next((project_dir / "generated/export-recovery").glob("*/receipt.json"))
            payload = json.loads(receipt.read_text(encoding="utf-8"))
            assert payload["sha256"] and (receipt.parent / payload["encoded"]).is_file()
            if change == "style":
                editor.set_subtitle_track_style(subtitles.id, SubtitleStyle(font_size=32))
            elif change == "corrupt":
                (receipt.parent / payload["encoded"]).write_bytes(b"damaged export")
            elif change == "sequence":
                frame = next(Path(name) for name in payload["dependencies"] if "frame-000000.png" in name)
                damaged = tmp_path / "damaged.png"
                damaged.write_bytes(b"damaged subtitle frame")
                damaged.replace(frame)
            revision = repository.content_revision()
        finally:
            project.close()

    # Exercise the actual public CLI in a new process, after releasing the project.
    environment = {**os.environ, "MEDIAFLOW_SERVICE_STATE_DIR": str(tmp_path / "service"),
                   "MEDIAFLOW_SERVICE_SETTINGS_PATH": str(tmp_path / "settings.json")}

    def execute(operation: str, arguments: dict, **extra) -> dict:
        request = {"operation": operation, "project": str(project_dir), "arguments": arguments,
                   "actor": {"kind": "agent", "id": "test"}, "client_id": "test", **extra}
        completed = subprocess.run(
            [sys.executable, "-m", "mediaflow.cli", "execute", "--request", "-"],
            input=json.dumps(request), capture_output=True, encoding="utf-8", env=environment,
            timeout=90, creationflags=background_creation_flags(),
        )
        response = json.loads(completed.stdout)
        assert response["ok"], response
        return response["result"]["result"]

    try:
        retried = execute("task.retry", {"task_id": original.id},
                          request_id="retry-once", base_revision=revision)["task"]
        replay = execute("task.retry", {"task_id": original.id},
                         request_id="retry-once", base_revision=revision)["task"]
        assert replay["id"] == retried["id"]
        final = execute("task.wait", {"task_id": retried["id"], "timeout": 60})["task"]
        assert final["status"] == "completed", final["error"]
        steps = {item["step"] for item in final["execution_trace"]}
        assert ("export_reusing" in steps) == (change == "none")
        assert ("export_rendering" in steps) == (change != "none")
        assert output.is_file()
        assert not list((project_dir / "generated/export-recovery").glob("*/receipt.json"))
        assert execute("task.get", {"task_id": original.id})["task"]["status"] == "failed"
        with ProjectRepository.open(project_dir, writable=False) as read:
            history = read.records.list_export_history(sequence_id)
            assert history[0].task_id == retried["id"] and history[0].quality.passed
    finally:
        subprocess.run([sys.executable, "-m", "mediaflow.cli", "service", "shutdown"],
                       env=environment, capture_output=True, timeout=30,
                       creationflags=background_creation_flags())
