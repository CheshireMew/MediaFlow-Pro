from __future__ import annotations

import hashlib
import json
import sqlite3
import subprocess
from contextlib import closing

import numpy as np
import pytest
from pydantic import ValidationError

from mediaflow.application.asset_service import AssetService
from mediaflow.application.timeline_editor import TimelineEditor
from mediaflow.domain.enums import ExportFormat, TrackKind
from mediaflow.domain.exports import ExportPreset, SubtitleBurnIn, SubtitleStyle
from mediaflow.domain.subtitles import SubtitleDocument, SubtitleSegment, resolve_subtitle_burn_in
from mediaflow.infrastructure.libass_api import libass_library_path
from mediaflow.infrastructure.media_probe import MediaProbe
from mediaflow.infrastructure.mlt.compiler import TimelineCompiler
from mediaflow.infrastructure.mlt.export_service import MltExportService
from mediaflow.infrastructure.project_migrations_v61 import _migrate_export_presets
from mediaflow.infrastructure.project_repository import ProjectRepository
from mediaflow.infrastructure.runtime_context import RuntimeContext


@pytest.fixture
def multitrack_paths():
    paths = RuntimeContext.discover().paths
    if not libass_library_path(paths).is_file():
        pytest.skip("libass runtime is not prepared")
    return paths


def _preset(items):
    return ExportPreset(
        name="Multi subtitle",
        format=ExportFormat.H264,
        container="mp4",
        encoder_policy={"mode": "software"},
        audio_codec=None,
        pixel_format="yuv420p",
        preset="ultrafast",
        quality_value=18,
        subtitle_burn_in=items,
    )


def test_selection_is_explicit_unique_and_has_independent_styles():
    assert _preset([]).subtitle_burn_in == []
    with pytest.raises(ValidationError, match="only be burned once"):
        _preset([SubtitleBurnIn(track_id="a"), SubtitleBurnIn(track_id="a")])
    with pytest.raises(ValidationError):
        SubtitleBurnIn(track_id=" ")
    with pytest.raises(ValidationError):
        ExportPreset.model_validate({**_preset([]).model_dump(), "burn_subtitle_track_id": "a"})


def test_upgrade_preserves_nested_presets_and_explicit_no_burn():
    connection = sqlite3.connect(":memory:")
    try:
        connection.execute("CREATE TABLE setting (id TEXT PRIMARY KEY, preset_json TEXT, untouched TEXT)")
        old = {
            "name": "saved",
            "burn_subtitle_track_id": "zh",
            "subtitle_style": {"font_size": 31},
            "encoder_policy": {"mode": "software"},
        }
        payload = {"task": {"preset": old}, "history": [old, {**old, "burn_subtitle_track_id": None}]}
        connection.execute("INSERT INTO setting VALUES ('row', ?, 'keep')", (json.dumps(payload),))
        _migrate_export_presets(connection)
        upgraded, untouched = connection.execute("SELECT preset_json, untouched FROM setting").fetchone()
        result = json.loads(upgraded)
        assert result["task"]["preset"]["subtitle_burn_in"] == [
            {"track_id": "zh", "style": {"font_size": 31}}
        ]
        assert result["history"][1]["subtitle_burn_in"] == []
        assert "burn_subtitle_track_id" not in upgraded and '"version": 2' in upgraded
        assert untouched == "keep"
        _migrate_export_presets(connection)
        assert connection.execute("SELECT preset_json FROM setting").fetchone()[0] == upgraded
    finally:
        connection.close()


def test_v61_migrates_project_and_restorable_named_version(tmp_path):
    root = tmp_path / "old-project"
    with ProjectRepository.create(root, "Old") as repository:
        sequence_id = repository.projects.get_project().main_sequence_id
        track = TimelineEditor(repository, sequence_id).add_track(TrackKind.SUBTITLE, "中文")
        repository.sequences.save_sequence_export_preset(
            sequence_id, _preset([SubtitleBurnIn(track_id=track.id, style=SubtitleStyle(font_size=31))])
        )
        version = repository.records.create_project_version("Saved")
    snapshot = root / version.snapshot_path
    for file in [snapshot, root / "project.mfp"]:
        with closing(sqlite3.connect(file)) as connection, connection:
            value = json.loads(
                connection.execute("SELECT preset_json FROM sequence_export_setting").fetchone()[0]
            )
            selection = value.pop("subtitle_burn_in")[0]
            value.pop("version")
            value.update(burn_subtitle_track_id=selection["track_id"], subtitle_style=selection["style"])
            connection.execute("UPDATE sequence_export_setting SET preset_json=?", (json.dumps(value),))
            connection.execute("UPDATE schema_info SET version=60 WHERE component='project'")
    with closing(sqlite3.connect(root / "project.mfp")) as connection, connection:
        connection.execute(
            "UPDATE project_version SET sha256=? WHERE id=?",
            (hashlib.sha256(snapshot.read_bytes()).hexdigest(), version.id),
        )
    with ProjectRepository.open(root, writable=True) as repository:
        migrated = repository.sequences.get_sequence(sequence_id).export_preset
        assert migrated.version == 2
        assert migrated.subtitle_burn_in[0].track_id == track.id
        assert migrated.subtitle_burn_in[0].style.font_size == 31
        repository.records.restore_project_version(version.id)
        assert repository.sequences.get_sequence(sequence_id).export_preset == migrated


@pytest.mark.parametrize("processing", ["cpu", "gpu"])
def test_real_export_keeps_three_styles_timing_and_frame_range(
    multitrack_paths, tmp_path, editor_service_api, processing
):
    paths = multitrack_paths
    if processing == "gpu":
        from mediaflow.infrastructure.mlt.gpu_processing import probe_gpu_processing

        if not probe_gpu_processing(paths).available:
            pytest.skip("GPU composition is unavailable on this machine")
    source = tmp_path / "black.mp4"
    generated = subprocess.run(
        [
            str(paths.ffmpeg),
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=c=black:s=640x360:r=25:d=1",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            str(source),
        ],
        capture_output=True,
        timeout=30,
    )
    assert generated.returncode == 0, generated.stderr
    project_dir = tmp_path / "multi"
    with ProjectRepository.create(project_dir, "Multi") as repository:
        assets = AssetService(repository, MediaProbe(paths))
        asset = assets.import_external(source)
        asset = assets.adopt_main_profile_from_video(asset.id)
        project = repository.projects.get_project()
        editor = TimelineEditor(repository, project.main_sequence_id)
        video = editor.add_track(TrackKind.VIDEO)
        editor.add_clip(track_id=video.id, asset_id=asset.id, timeline_start=0, source_in=0, duration=25)
        tracks = []
        for language, color, position, start, end, text in [
            ("zh", "#FF0000", 0.35, 0, 12, "中文字幕"),
            ("en", "#00FF00", 0.65, 4, 20, "English captions"),
            ("fr", "#0000FF", 0.15, 10, 25, "Troisieme piste"),
        ]:
            track = editor.add_track(TrackKind.SUBTITLE, language)
            editor.set_subtitle_track_style(
                track.id,
                SubtitleStyle(
                    font_color=color,
                    font_size=24 if language == "zh" else 16,
                    position_y=position,
                    outline_size=0,
                ),
            )
            document = SubtitleDocument(project_id=project.id, asset_id=asset.id, language=language)
            repository.subtitles.create_subtitle_document(
                document,
                [SubtitleSegment(document_id=document.id, start_frame=start, end_frame=end, text=text)],
            )
            repository.subtitles.place_subtitle_document(document.id, track.id)
            tracks.append(track)
        selections = [SubtitleBurnIn(track_id=track.id) for track in tracks]
        resolved = resolve_subtitle_burn_in(editor.state, selections)
        assert [item.style.font_color for item in resolved] == ["#FF0000", "#00FF00", "#0000FF"]
        assert [item.style.font_size for item in resolved] == [24, 16, 16]
        preset = _preset(selections).model_copy(update={"video_processing": processing})
        repository.sequences.save_sequence_export_preset(project.main_sequence_id, preset)
        compiler = TimelineCompiler(repository, paths)
        graph = compiler.compile(editor.state, subtitle_burn_in=selections)
        import xml.etree.ElementTree as ET

        xml = ET.fromstring(graph.xml)
        ids = [node.attrib["id"] for node in xml.iter() if "id" in node.attrib]
        assert len(ids) == len(set(ids))
        assert (
            sum(
                node.findtext("property[@name='mediaflow:subtitle_renderer']") == "libass"
                for node in xml.findall("producer")
            )
            == 3
        )
        result = MltExportService(compiler, paths).export(
            editor.state, preset, project_dir / "exports" / "multi.mp4"
        )
        decoded = subprocess.run(
            [
                str(paths.ffmpeg),
                "-v",
                "error",
                "-i",
                str(result.output_path),
                "-f",
                "rawvideo",
                "-pix_fmt",
                "rgb24",
                "pipe:1",
            ],
            capture_output=True,
            timeout=30,
        )
        assert decoded.returncode == 0, decoded.stderr
        frames = np.frombuffer(decoded.stdout, np.uint8).reshape(-1, 360, 640, 3)
        assert len(frames) == 25

        def present(frame, channel):
            image = frames[frame].astype(np.int16)
            return (
                np.count_nonzero(
                    (image[:, :, channel] > 110)
                    & (image[:, :, channel] - image[:, :, (channel + 1) % 3] > 70)
                    & (image[:, :, channel] - image[:, :, (channel + 2) % 3] > 70)
                )
                > 35
            )

        assert [present(6, channel) for channel in range(3)] == [True, True, False]
        assert [present(11, channel) for channel in range(3)] == [True, True, True]
        assert [present(18, channel) for channel in range(3)] == [False, True, True]
        assert [present(23, channel) for channel in range(3)] == [False, False, True]
        # Export rendering must leave the editable styles and selections inherited.
        assert all(item.style is None for item in preset.subtitle_burn_in)
        unavailable = editor.state.model_copy(
            update={
                "tracks": [
                    track.model_copy(update={"enabled": False}) if track.id == tracks[1].id else track
                    for track in editor.state.tracks
                ]
            }
        )
        with pytest.raises(ValueError, match=tracks[1].id):
            resolve_subtitle_burn_in(unavailable, selections)
    with ProjectRepository.open(project_dir) as reopened:
        saved = reopened.sequences.get_sequence(project.main_sequence_id).export_preset
        assert saved.subtitle_burn_in == selections
    request = {
        "protocol": "mediaflow-editor",
        "version": 4,
        "operation": "preview.frames.render",
        "actor": {"kind": "agent", "id": "multitrack-test"},
        "client_id": "multitrack-test",
        "project": str(project_dir),
        "arguments": {"frames": [11], "use_proxies": False},
    }
    proof = editor_service_api.execute_request(request)["result"]
    assert proof["subtitle_track_ids"] == [track.id for track in tracks]
    bare = editor_service_api.execute_request(
        {**request, "arguments": {**request["arguments"], "subtitle_burn_in": []}}
    )["result"]
    assert bare["subtitle_track_ids"] == []
    assert proof["frames"][0]["sha256"] != bare["frames"][0]["sha256"]
    from PySide6.QtGui import QImage

    image = QImage(proof["frames"][0]["path"]).convertToFormat(QImage.Format.Format_RGB888)
    pixels = (
        np.frombuffer(image.bits(), np.uint8)
        .reshape(360, image.bytesPerLine())[:, : 640 * 3]
        .reshape(360, 640, 3)
    )
    for channel in range(3):
        values = pixels.astype(np.int16)
        assert (
            np.count_nonzero(
                (values[:, :, channel] > 110)
                & (values[:, :, channel] - values[:, :, (channel + 1) % 3] > 70)
                & (values[:, :, channel] - values[:, :, (channel + 2) % 3] > 70)
            )
            > 35
        )
