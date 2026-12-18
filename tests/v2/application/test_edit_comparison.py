from __future__ import annotations

from pathlib import Path

import pytest

from mediaflow.composition import EditorApplication
from mediaflow.domain.edit_comparison import CutFrameRange, SequenceCutComparison
from mediaflow.domain.enums import AssetKind, TrackKind
from mediaflow.domain.project import ProjectProfile
from mediaflow.domain.subtitles import SubtitleDocument, SubtitlePlacementReplacement, SubtitleSegment
from mediaflow.infrastructure.project_repository import ProjectRepository


def _project(application: EditorApplication, root: Path):
    source = root.parent / "source.mp4"
    source.write_bytes(b"unit-test source; no rendering")
    project = application.create_project(root, "Comparison", ProjectProfile(fps_numerator=25))
    asset = project._repository.assets.import_external_asset(source, AssetKind.VIDEO)
    project._repository.assets.update_asset(
        asset.model_copy(
            update={"metadata": asset.metadata.model_copy(update={"duration_frames": 300, "has_video": True})}
        )
    )
    sequence_id = project.get_project().main_sequence_id
    editor = project.timeline(sequence_id)
    track = editor.add_track(TrackKind.VIDEO, "Video")
    editor.add_clip(track_id=track.id, asset_id=asset.id, timeline_start=0, source_in=0, duration=300)
    return project, sequence_id


def test_comparison_preserves_source_frames_and_survives_undo_redo_and_reopen(tmp_path: Path) -> None:
    application = EditorApplication()
    root = tmp_path / "project"
    project, sequence_id = _project(application, root)
    with project:
        before = project.apply_timeline_cuts(
            sequence_id,
            [
                CutFrameRange(start_frame=0, end_frame=25),
                CutFrameRange(start_frame=100, end_frame=125),
                CutFrameRange(start_frame=120, end_frame=150),
                CutFrameRange(start_frame=275, end_frame=300),
            ],
        )
        state = project.timeline(sequence_id).state
        assert state.sequence.profile.fps_numerator == 25
        assert state.duration_frames == 200
        assert [(item.source_in, item.duration) for item in state.clips] == [(25, 75), (150, 125)]
        original = project.load_timeline(before.id)
        assert original.duration_frames == 300
        assert original.sequence.profile == state.sequence.profile
        assert [(item.source_in, item.duration) for item in original.clips] == [(0, 300)]
        assert before.cut_comparison is not None
        assert len(before.cut_comparison.excluded_ranges) == 3
        project.timeline(sequence_id).undo()
        assert project.timeline(sequence_id).state.duration_frames == 300
        assert all(item.id != before.id for item in project.list_sequences())
        project.timeline(sequence_id).redo()
        assert project.timeline(sequence_id).state.duration_frames == 200
        assert before.id in {item.id for item in project.list_sequences()}
    with application.open_project(root) as reopened:
        comparison = reopened.get_sequence(before.id).cut_comparison
        assert comparison is not None
        assert comparison.edited_sequence_id == sequence_id
        assert comparison.excluded_ranges[1].end_frame == 150
        assert reopened.load_timeline(before.id).duration_frames == 300
        assert reopened.load_timeline(sequence_id).duration_frames == 200


def test_followup_cut_keeps_original_comparison_and_undo_restores_both_views(tmp_path: Path) -> None:
    application = EditorApplication()
    root = tmp_path / "followup"
    project, sequence_id = _project(application, root)
    with project:
        before = project.apply_timeline_cuts(sequence_id, [
            CutFrameRange(start_frame=a, end_frame=b) for a, b in [(0, 25), (100, 150), (275, 300)]
        ])
        original = project.load_timeline(before.id)
        revised = project.apply_timeline_cuts(sequence_id, [CutFrameRange(start_frame=10, end_frame=90)])
        assert revised.id == before.id
        assert len(project.list_sequences()) == 2
        assert project.timeline(sequence_id).state.duration_frames == 120
        assert [(r.start_frame, r.end_frame) for r in revised.cut_comparison.excluded_ranges] == [
            (0, 25), (35, 165), (275, 300),
        ]
        assert project.load_timeline(before.id).clips == original.clips
        project.timeline(sequence_id).undo()
        assert project.timeline(sequence_id).state.duration_frames == 200
        assert project.get_sequence(before.id).cut_comparison == before.cut_comparison
        project.timeline(sequence_id).redo()
        assert project.timeline(sequence_id).state.duration_frames == 120
    with application.open_project(root) as reopened:
        assert len(reopened.list_sequences()) == 2
        assert reopened.load_timeline(before.id).duration_frames == 300


def test_invalid_cut_does_not_create_comparison_or_change_timeline(tmp_path: Path) -> None:
    application = EditorApplication()
    project, sequence_id = _project(application, tmp_path / "project")
    with project:
        for ranges in (
            [CutFrameRange(start_frame=250, end_frame=301)],
            [CutFrameRange(start_frame=0, end_frame=300)],
        ):
            with pytest.raises(ValueError):
                project.apply_timeline_cuts(sequence_id, ranges)
        assert len(project.list_sequences()) == 1
        assert project.timeline(sequence_id).state.duration_frames == 300


def _captions(project, sequence_id: str):
    timeline = project.timeline(sequence_id)
    asset = project.list_assets()[0]
    document = SubtitleDocument(
        project_id=project.get_project().id,
        asset_id=asset.id,
        media_asset_id=asset.id,
        language="zh-CN",
    )
    segments = [
        SubtitleSegment(document_id=document.id, start_frame=a, end_frame=b, text=str(index))
        for index, (a, b) in enumerate([(0, 20), (20, 50), (90, 160), (160, 180), (280, 295)])
    ]
    project._repository.subtitles.create_subtitle_document(document, segments)
    fixed = timeline.add_track(TrackKind.SUBTITLE, "Fixed captions")
    linked = timeline.add_track(TrackKind.SUBTITLE, "Clip captions")
    project.place_subtitle_document(document.id, fixed.id, follow_clips=False)
    project.place_subtitle_document(document.id, linked.id, follow_clips=True)
    return document, segments, fixed, linked


def test_cut_retimes_fixed_and_linked_captions_and_preserves_original_transcript(tmp_path: Path) -> None:
    application = EditorApplication()
    root = tmp_path / "captions"
    project, sequence_id = _project(application, root)
    with project:
        document, segments, fixed, linked = _captions(project, sequence_id)
        original_fixed = project.list_subtitle_placements(fixed.id)
        original_linked = project.list_subtitle_placements(linked.id)
        before = project.apply_timeline_cuts(
            sequence_id,
            [CutFrameRange(start_frame=a, end_frame=b) for a, b in [(0, 25), (100, 150), (275, 300)]],
        )
        expected = [(0, 25), (65, 85), (85, 105)]
        assert [
            (item.start_frame, item.end_frame) for item in project.list_subtitle_placements(fixed.id)
        ] == expected
        assert [
            (item.start_frame, item.end_frame) for item in project.list_subtitle_placements(linked.id)
        ] == [
            (0, 25),
            (65, 75),
            (75, 85),
            (85, 105),
        ]
        assert project.list_subtitle_segments(document.id) == segments
        before_track = next(
            track for track in project.load_timeline(before.id).tracks if track.name == fixed.name
        )
        assert [
            (item.start_frame, item.end_frame) for item in project.list_subtitle_placements(before_track.id)
        ] == [(item.start_frame, item.end_frame) for item in original_fixed]
        project.timeline(sequence_id).undo()
        assert project.list_subtitle_placements(fixed.id) == original_fixed
        assert [item.model_dump(exclude={"id"}) for item in project.list_subtitle_placements(linked.id)] == [
            item.model_dump(exclude={"id"}) for item in original_linked
        ]
        project.timeline(sequence_id).redo()
        assert [
            (item.start_frame, item.end_frame) for item in project.list_subtitle_placements(fixed.id)
        ] == expected
    with application.open_project(root) as reopened:
        assert [
            (item.start_frame, item.end_frame) for item in reopened.list_subtitle_placements(fixed.id)
        ] == expected
        # A later full timeline save must not regenerate source-clock captions.
        reopened.timeline(sequence_id).add_track(TrackKind.VIDEO, "Another video track")
        assert [
            (item.start_frame, item.end_frame) for item in reopened.list_subtitle_placements(fixed.id)
        ] == expected
        assert reopened.list_subtitle_segments(document.id) == segments


def test_public_display_subtitle_reflow_preserves_source_and_comparison_and_is_undoable(
    tmp_path: Path, editor_service_api,
) -> None:
    root = tmp_path / "reflow"
    project, sequence_id = _project(EditorApplication(), root)
    with project:
        document, segments, fixed, _linked = _captions(project, sequence_id)
        before = project.apply_timeline_cuts(
            sequence_id, [CutFrameRange(start_frame=275, end_frame=300)],
        )
        placement = project.list_subtitle_placements(fixed.id)[1]
        original_placements = project.list_subtitle_placements(fixed.id)
        original_before = project.list_subtitle_placements(next(
            track.id for track in project.load_timeline(before.id).tracks if track.name == fixed.name
        ))
    args = {"sequence_id": sequence_id, "replacements": [{"placement_id": placement.id, "parts": [
        {"start_frame": 20, "end_frame": 30, "text": "短语一"},
        {"start_frame": 30, "end_frame": 50, "text": "短语二"},
    ]}]}
    changed = editor_service_api.execute("subtitle.placements.replace", project=root, arguments=args)
    assert [item["text_override"] for item in changed["placements"]] == ["短语一", "短语二"]
    with EditorApplication().open_project(root, writable=False) as reopened:
        assert reopened.list_subtitle_segments(document.id) == segments
        assert reopened.list_subtitle_placements(next(
            track.id for track in reopened.load_timeline(before.id).tracks if track.name == fixed.name
        )) == original_before
    editor_service_api.history("undo", root)
    with EditorApplication().open_project(root, writable=False) as reopened:
        assert reopened.list_subtitle_placements(fixed.id) == original_placements
    editor_service_api.history("redo", root)
    invalid = SubtitlePlacementReplacement.model_validate({
        "placement_id": placement.id, "parts": [
            {"start_frame": 20, "end_frame": 40, "text": "重叠一"},
            {"start_frame": 30, "end_frame": 50, "text": "重叠二"},
        ],
    })
    with EditorApplication().open_project(root, writable=False) as reopened:
        prior = reopened.list_subtitle_placements(fixed.id)
    from mediaflow.service.client import EditorServiceRpcError

    with pytest.raises(EditorServiceRpcError, match="不能重叠"):
        editor_service_api.execute("subtitle.placements.replace", project=root, arguments={
            "sequence_id": sequence_id, "replacements": [invalid.model_dump(mode="json")],
        })
    with EditorApplication().open_project(root, writable=False) as reopened:
        assert reopened.list_subtitle_placements(fixed.id) == prior
    # Reject overlap with another existing cue, not only overlap inside parts.
    with pytest.raises(EditorServiceRpcError, match="不能重叠"):
        editor_service_api.execute("subtitle.placements.replace", project=root, arguments={
            "sequence_id": sequence_id, "replacements": [{"placement_id": placement.id, "parts": [
                {"start_frame": 10, "end_frame": 30, "text": "侵入前条字幕"},
            ]}],
        })
    # A removed fragment may leave a display cue without useful spoken content.
    editor_service_api.execute("subtitle.placements.replace", project=root, arguments={
        "sequence_id": sequence_id, "replacements": [{"placement_id": placement.id, "parts": []}],
    })
    with EditorApplication().open_project(root, writable=False) as reopened:
        assert len(reopened.list_subtitle_placements(fixed.id)) == len(prior) - 1
        assert reopened.list_subtitle_segments(document.id) == segments
    editor_service_api.history("undo", root)
    with EditorApplication().open_project(root, writable=False) as reopened:
        assert reopened.list_subtitle_placements(fixed.id) == prior


def test_v59_upgrade_migrates_named_version_and_allows_display_parts(tmp_path: Path) -> None:
    import sqlite3

    from mediaflow.file_digest import sha256_file
    from mediaflow.infrastructure.project_migrations_v60 import migrate_v59_to_v60

    def downgrade(connection) -> None:
        connection.execute("DROP INDEX idx_subtitle_placement_source")
        connection.execute("DROP INDEX idx_subtitle_placement_display_range")
        connection.execute(
            "CREATE UNIQUE INDEX idx_subtitle_placement_source "
            "ON subtitle_placement(track_id, segment_id, COALESCE(clip_id, ''))"
        )
        connection.execute("UPDATE schema_info SET version=59 WHERE component='project'")

    root = tmp_path / "old-display-index"
    project, sequence_id = _project(EditorApplication(), root)
    with project:
        document, segments, fixed, _ = _captions(project, sequence_id)
        version = project.create_version("拆分前")
        snapshot = root / version.snapshot_path
        with sqlite3.connect(snapshot) as connection:
            downgrade(connection)
        connection.close()
        with project._repository.transaction() as connection:
            downgrade(connection)
            connection.execute(
                "UPDATE project_version SET sha256=? WHERE id=?", (sha256_file(snapshot), version.id),
            )
        migrate_v59_to_v60(project._repository)
    with EditorApplication().open_project(root) as reopened:
        reopened.restore_version(version.id)
        placement = reopened.list_subtitle_placements(fixed.id)[1]
        parts = reopened.replace_subtitle_placements(sequence_id, [
            SubtitlePlacementReplacement.model_validate({"placement_id": placement.id, "parts": [
                {"start_frame": 20, "end_frame": 35, "text": "保留原句一"},
                {"start_frame": 35, "end_frame": 50, "text": "保留原句二"},
            ]}),
        ])
        assert len(parts) == 2
        assert {part.segment_id for part in parts} == {placement.segment_id}
        assert reopened.list_subtitle_segments(document.id) == segments


def test_public_subtitle_repair_retimes_only_captions_and_supports_undo_redo(
    tmp_path: Path,
    editor_service_api,
) -> None:
    root = tmp_path / "repair"
    project, sequence_id = _project(EditorApplication(), root)
    with project:
        document, segments, fixed, _ = _captions(project, sequence_id)
        # Reproduce the old clip-only edit so the independent captions are still on the source clock.
        project.timeline(sequence_id)._clip_editing.apply_ripple_delete_intervals(
            [(0, 25), (100, 150), (275, 300)]
        )
    original = editor_service_api.execute("subtitle.list", project=root)
    assert document.id in {item["id"] for item in original["documents"]}
    assert len([item for item in original["placements"] if item["track_id"] == fixed.id]) == 5
    clips_before = editor_service_api.execute("timeline.get", project=root)["timeline"]["clips"]
    request = editor_service_api.request(
        "subtitle.cut.apply",
        project=root,
        request_id="repair-once",
        arguments={
            "sequence_id": sequence_id,
            "ranges": [{"start_frame": a, "end_frame": b} for a, b in [(0, 25), (100, 150), (275, 300)]],
        },
    )
    first = editor_service_api.execute_request(request)
    assert editor_service_api.execute_request(request)["result"] == first["result"]
    placements = [item for item in first["result"]["placements"] if item["track_id"] == fixed.id]
    assert [(item["start_frame"], item["end_frame"], item["text"]) for item in placements] == [
        (0, 25, "1"),
        (65, 85, "2"),
        (85, 105, "3"),
    ]
    assert editor_service_api.execute("timeline.get", project=root)["timeline"]["clips"] == clips_before
    editor_service_api.shutdown()
    editor_service_api.history("undo", root)
    assert editor_service_api.execute("subtitle.list", project=root)["placements"] == original["placements"]
    editor_service_api.history("redo", root)
    assert (
        editor_service_api.execute("subtitle.list", project=root)["placements"]
        == first["result"]["placements"]
    )
    editor_service_api.shutdown()
    with EditorApplication().open_project(root) as reopened:
        assert reopened.list_subtitle_segments(document.id) == segments


def test_comparison_mapping_skips_removed_regions_at_exact_cut_boundaries() -> None:
    comparison = SequenceCutComparison(
        edited_sequence_id="edited",
        source_duration_frames=300,
        excluded_ranges=[
            CutFrameRange(start_frame=a, end_frame=b) for a, b in [(0, 25), (100, 150), (275, 300)]
        ],
    )
    assert comparison.original_frame(0) == 25
    assert comparison.original_frame(74) == 99
    assert comparison.original_frame(75) == 150
    assert comparison.edited_frame(120) == 75
    assert comparison.edited_frame(299) == 199
    for frame in list(range(25, 100)) + list(range(150, 275)):
        assert comparison.original_frame(comparison.edited_frame(frame)) == frame


def test_v58_project_upgrade_preserves_existing_sequences(tmp_path: Path) -> None:
    from mediaflow.infrastructure.project_migrations_v59 import migrate_v58_to_v59

    with ProjectRepository.create(tmp_path / "upgrade", "Upgrade") as repository:
        sequence_id = repository.projects.get_project().main_sequence_id
        with repository.transaction() as connection:
            connection.execute("ALTER TABLE sequence DROP COLUMN cut_comparison_json")
            connection.execute("UPDATE schema_info SET version=58 WHERE component='project'")
        migrate_v58_to_v59(repository)
        assert repository.sequences.get_sequence(sequence_id).cut_comparison is None


def test_public_cut_is_idempotent_and_undo_restores_the_whole_comparison(
    tmp_path: Path,
    editor_service_api,
) -> None:
    application = EditorApplication()
    root = tmp_path / "project"
    project, sequence_id = _project(application, root)
    project.close()
    editor_service_api.execute("project.inspect", project=root)
    request = editor_service_api.request(
        "timeline.cut.apply",
        project=root,
        request_id="cut-once",
        arguments={"sequence_id": sequence_id, "ranges": [{"start_frame": 25, "end_frame": 75}]},
    )
    first = editor_service_api.execute_request(request)
    replay = editor_service_api.execute_request(request)
    assert first["result"] == replay["result"]
    assert first["result"]["before_sequence"]["cut_comparison"]["edited_sequence_id"] == sequence_id
    assert len(editor_service_api.execute("project.inspect", project=root)["sequences"]) == 2
    editor_service_api.history("undo", root)
    assert len(editor_service_api.execute("project.inspect", project=root)["sequences"]) == 1
    editor_service_api.history("redo", root)
    assert len(editor_service_api.execute("project.inspect", project=root)["sequences"]) == 2


def test_public_upgrade_needs_no_revision_from_an_unreadable_old_project(
    tmp_path: Path,
    editor_service_api,
) -> None:
    root = tmp_path / "old-project"
    with ProjectRepository.create(root, "Old project") as repository:
        with repository.transaction() as connection:
            connection.execute("ALTER TABLE sequence DROP COLUMN cut_comparison_json")
            connection.execute("UPDATE schema_info SET version=58 WHERE component='project'")
    request = {
        "protocol": "mediaflow-editor",
        "version": 4,
        "operation": "project.upgrade",
        "project": str(root),
        "arguments": {},
        "request_id": "upgrade-once",
        "actor": editor_service_api.actor,
        "client_id": editor_service_api.client_id,
    }
    upgraded = editor_service_api.execute_request(request)
    assert upgraded["result"]["upgraded"] is True
    assert editor_service_api.execute_request(request)["result"] == upgraded["result"]
    from mediaflow.service.client import EditorServiceRpcError

    with pytest.raises(EditorServiceRpcError, match="current schema"):
        editor_service_api.execute_request({**request, "request_id": "already-upgraded"})


def test_schema_only_upgrade_preserves_the_previous_explicit_event(
    tmp_path: Path, editor_service_api,
) -> None:
    root = tmp_path / "explicit-prior-event"
    project, _ = _project(EditorApplication(), root)
    project.close()
    editor_service_api.execute("project.rename", project=root, arguments={"name": "已命名的旧工程"})
    editor_service_api.shutdown()
    with EditorApplication().open_project(root) as old:
        previous_revision = old.content_revision()
        previous_event = old.list_project_events()[-1]
        assert previous_event.operation == "project.rename"
        with old._repository.transaction() as connection:
            connection.execute("UPDATE schema_info SET version=59 WHERE component='project'")
    request = {
        "protocol": "mediaflow-editor", "version": 4,
        "operation": "project.upgrade", "project": str(root), "arguments": {},
        "request_id": "upgrade-schema-only", "actor": editor_service_api.actor,
        "client_id": editor_service_api.client_id,
    }
    upgraded = editor_service_api.execute_request(request)
    assert upgraded["result"]["upgraded"] is True
    assert editor_service_api.execute_request(request)["result"] == upgraded["result"]
    with EditorApplication().open_project(root, writable=False) as reopened:
        assert reopened.content_revision() == previous_revision + 1
        events = reopened.list_project_events()
        assert events[-2] == previous_event
        assert events[-1].operation == "project.upgrade"
        assert events[-1].request_id == request["request_id"]
