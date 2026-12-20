import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

import mediaflow.infrastructure.project_history_repository as project_history_module
import mediaflow.infrastructure.project_records_repository as project_records_module
from mediaflow.application.asset_service import AssetService
from mediaflow.application.timeline_editor import TimelineEditor
from mediaflow.domain.collaboration import (
    ActorIdentity,
    ProjectEditAction,
    ProjectEditCommand,
)
from mediaflow.domain.enums import (
    AssetKind,
    ClipMediaKind,
    ColorMode,
    ExportFormat,
    SequenceKind,
    TaskStatus,
    TrackKind,
    VisualEffectKind,
)
from mediaflow.domain.exports import ExportPreset
from mediaflow.domain.project import MediaMetadata, ProjectProfile, SequenceInOut
from mediaflow.domain.storage_names import (
    PROJECT_DIRECTORY_COMPONENT_UTF16_LIMIT,
    PROJECT_ROOT_PATH_UTF16_LIMIT,
    WINDOWS_INTEROP_PATH_UTF16_LIMIT,
    safe_child_path,
    utf16_units,
)
from mediaflow.domain.subtitles import SubtitleDocument, SubtitleSegment
from mediaflow.domain.task_commands import (
    AnalyzeDownloadCommand,
    DownloadMediaCommand,
    GenerateWaveformCommand,
    TranscribeSequenceCommand,
)
from mediaflow.domain.tasks import Task
from mediaflow.domain.timeline import (
    Clip,
    ClipAddRequest,
    TimelineMarker,
    TimelineRange,
    TimelineRevisionConflict,
    Track,
)
from mediaflow.file_digest import sha256_file
from mediaflow.infrastructure.audio_repository import AudioRepository
from mediaflow.infrastructure.editable_media_project_migration import (
    reconcile_editable_media_v4_archives,
)
from mediaflow.infrastructure.file_fingerprint import fingerprint_file, fingerprint_matches
from mediaflow.infrastructure.project_migration_runner import (
    ProjectSchemaMigrator,
)
from mediaflow.infrastructure.project_repository import ProjectRepository
from mediaflow.infrastructure.project_schema_definition import PROJECT_SCHEMA_VERSION
from mediaflow.infrastructure.task_repository import TaskRepository


def _open_writable(root: Path, **options) -> ProjectRepository:
    return ProjectRepository.open(
        root,
        writable=True,
        **options,
    )


def test_project_name_is_validated_persisted_and_reopened(tmp_path: Path) -> None:
    project_root = tmp_path / "Stable Project Folder"
    with ProjectRepository.create(project_root, "Original name") as repository:
        revision = repository.content_revision()
        renamed = repository.projects.rename_project("  Renamed project  ")
        assert renamed.name == "Renamed project"
        assert repository.content_revision() == revision + 1
        with pytest.raises(ValueError, match="Project name cannot be empty"):
            repository.projects.rename_project("   ")

    with ProjectRepository.open(project_root, writable=True) as reopened:
        assert reopened.projects.get_project().name == "Renamed project"


def test_task_lease_heartbeat_does_not_observe_or_touch_project_content(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with ProjectRepository.create(tmp_path / "TaskHeartbeat", "Task heartbeat") as repository:
        project = repository.projects.get_project()
        tasks = TaskRepository(repository)
        pending = tasks.create(
            Task(
                project_id=project.id,
                command=AnalyzeDownloadCommand(url="test://heartbeat"),
            )
        )
        claimed = tasks.claim(pending.id, "heartbeat-owner", 30_000)
        assert claimed is not None
        revision = repository.content_revision()

        def unexpected_observation(_paths):
            raise AssertionError("task-state transactions must not observe the project aggregate")

        monkeypatch.setattr(repository.observations, "capture", unexpected_observation)
        renewed = tasks.renew_lease(pending.id, "heartbeat-owner", 30_000)

        assert renewed is not None
        assert renewed.heartbeat_at is not None
        assert repository.content_revision() == revision


def test_editable_media_archive_reconciliation_propagates_storage_failures() -> None:
    class BrokenWorkspace:
        read_only = False
        project_dir = Path("D:/broken-project")

        @staticmethod
        def _fetchall(_query: str):
            raise sqlite3.OperationalError("database is locked")

    with pytest.raises(sqlite3.OperationalError, match="database is locked"):
        reconcile_editable_media_v4_archives(BrokenWorkspace())


def test_undo_history_retention_bounds_active_and_discarded_groups(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(project_history_module, "ACTIVE_HISTORY_RETENTION_GROUPS", 3)
    monkeypatch.setattr(project_history_module, "DISCARDED_HISTORY_RETENTION_GROUPS", 2)
    actor = ActorIdentity(kind="human", id="history-retention")
    command = ProjectEditCommand(
        label="History retention",
        undo_actions=[ProjectEditAction(kind="noop")],
        redo_actions=[ProjectEditAction(kind="noop")],
    )
    with ProjectRepository.create(
        tmp_path / "History Retention",
        "History Retention",
    ) as repository:
        for revision in range(1, 6):
            with repository.transaction():
                repository.history.record_group(
                    group_id=f"group-{revision}",
                    source_revision=revision,
                    label=command.label,
                    actor=actor,
                    write_set=["/project/name"],
                    command=command,
                )

        assert [group.id for group in repository.history.list_groups()] == [
            "group-3",
            "group-4",
            "group-5",
        ]

        for revision in range(6, 9):
            latest = repository.history.latest_applied()
            assert latest is not None
            with repository.transaction():
                repository.history.transition(
                    latest.id,
                    expected="applied",
                    state="undone",
                    state_revision=revision,
                )
                repository.history.record_group(
                    group_id=f"group-{revision}",
                    source_revision=revision,
                    label=command.label,
                    actor=actor,
                    write_set=["/project/name"],
                    command=command,
                )

        groups = repository.history.list_groups(include_discarded=True)
        assert sum(group.state == "applied" for group in groups) == 3
        assert sum(group.state == "discarded" for group in groups) == 2
        assert {group.id for group in groups if group.state == "discarded"} == {
            "group-6",
            "group-7",
        }


def test_subtitle_segment_listing_uses_document_time_index(tmp_path: Path) -> None:
    with ProjectRepository.create(
        tmp_path / "Subtitle Index",
        "Subtitle Index",
    ) as repository:
        query_plan = repository._fetchall(
            """EXPLAIN QUERY PLAN
               SELECT * FROM subtitle_segment
               WHERE document_id=? ORDER BY start_frame, id""",
            ("document-id",),
        )

        assert any(
            "idx_subtitle_segment_document_time" in str(row["detail"])
            for row in query_plan
        )


def test_claimable_task_queries_exclude_terminal_history_with_partial_indexes(
    tmp_path: Path,
) -> None:
    with ProjectRepository.create(
        tmp_path / "Task Claimable Index",
        "Task Claimable Index",
    ) as repository:
        pending_plan = repository._fetchall(
            """EXPLAIN QUERY PLAN
               SELECT * FROM task
               WHERE status='pending' AND execution_owner_id IS NULL"""
        )
        expired_plan = repository._fetchall(
            """EXPLAIN QUERY PLAN
               SELECT * FROM task
               WHERE status='running' AND lease_expires_at<=?""",
            (1,),
        )

        assert any(
            "idx_task_claimable_pending" in str(row["detail"])
            for row in pending_plan
        )
        assert any(
            "idx_task_claimable_running" in str(row["detail"])
            for row in expired_plan
        )


def test_v48_migration_adds_claimable_task_indexes(tmp_path: Path) -> None:
    root = tmp_path / "TaskClaimableMigration"
    with ProjectRepository.create(root, "TaskClaimableMigration"):
        pass
    with closing(sqlite3.connect(root / "project.mfp")) as connection, connection:
        connection.execute("DROP INDEX idx_task_claimable_pending")
        connection.execute("DROP INDEX idx_task_claimable_running")
        connection.execute(
            "UPDATE schema_info SET version=48 WHERE component='project'"
        )

    with _open_writable(root) as repository:
        indexes = {
            str(row["name"])
            for row in repository._fetchall("PRAGMA index_list(task)")
        }
        assert repository._fetchone("SELECT version FROM schema_info")["version"] == (
            PROJECT_SCHEMA_VERSION
        )
        assert {
            "idx_task_claimable_pending",
            "idx_task_claimable_running",
        } <= indexes


def test_v50_migration_adds_native_curves_to_project_and_named_versions(
    tmp_path: Path,
) -> None:
    root = tmp_path / "NativeKeyframeMigration"
    source = tmp_path / "native-keyframe-source.mp4"
    source.write_bytes(b"native-keyframe-source")
    with ProjectRepository.create(root, "NativeKeyframeMigration") as repository:
        asset = repository.assets.import_external_asset(source, AssetKind.VIDEO)
        sequence_id = repository.projects.get_project().main_sequence_id
        editor = TimelineEditor(repository, sequence_id)
        track = editor.add_track(TrackKind.VIDEO)
        clip = editor.add_clip(
            track_id=track.id,
            asset_id=asset.id,
            timeline_start=0,
            source_in=0,
            duration=30,
        )
        editor.upsert_clip_transform_keyframe(
            clip.id,
            5,
            clip.transform.model_copy(update={"x": 0.25}),
        )
        effect = editor.add_clip_visual_effect(
            clip.id,
            VisualEffectKind.GAUSSIAN_BLUR,
        )
        editor.upsert_clip_effect_parameter_keyframe(
            clip.id,
            effect.id,
            "sigma",
            10,
            8.0,
        )
        version = repository.records.create_project_version("Before native curves")

    snapshot_path = root / version.snapshot_path

    def downgrade_to_v49(path: Path) -> None:
        with closing(sqlite3.connect(path)) as connection, connection:
            row = connection.execute(
                "SELECT transform_keyframes_json, visual_effects_json FROM clip WHERE id=?",
                (clip.id,),
            ).fetchone()
            transform_keyframes = json.loads(row[0])
            visual_effects = json.loads(row[1])
            for keyframe in transform_keyframes:
                keyframe.pop("curve")
            for stored_effect in visual_effects:
                for keyframes in stored_effect["parameter_keyframes"].values():
                    for keyframe in keyframes:
                        keyframe.pop("curve")
            connection.execute(
                """UPDATE clip
                   SET transform_keyframes_json=?, visual_effects_json=?
                   WHERE id=?""",
                (
                    json.dumps(transform_keyframes),
                    json.dumps(visual_effects),
                    clip.id,
                ),
            )
            connection.execute(
                "UPDATE schema_info SET version=49 WHERE component='project'"
            )

    downgrade_to_v49(snapshot_path)
    downgrade_to_v49(root / "project.mfp")
    with closing(sqlite3.connect(root / "project.mfp")) as connection, connection:
        connection.execute(
            "UPDATE project_version SET sha256=? WHERE id=?",
            (sha256_file(snapshot_path), version.id),
        )

    with _open_writable(root) as repository:
        assert repository._fetchone("SELECT version FROM schema_info")["version"] == (
            PROJECT_SCHEMA_VERSION
        )

    for path in (root / "project.mfp", snapshot_path):
        with closing(sqlite3.connect(path)) as connection:
            version_value = connection.execute(
                "SELECT version FROM schema_info WHERE component='project'"
            ).fetchone()[0]
            row = connection.execute(
                "SELECT transform_keyframes_json, visual_effects_json FROM clip WHERE id=?",
                (clip.id,),
            ).fetchone()
        transform_keyframes = json.loads(row[0])
        visual_effects = json.loads(row[1])
        assert version_value == PROJECT_SCHEMA_VERSION
        assert transform_keyframes[0]["curve"]["interpolation"] == "linear"
        effect_keyframe = visual_effects[0]["parameter_keyframes"]["sigma"][0]
        assert effect_keyframe["curve"]["interpolation"] == "linear"


def test_v51_migration_adds_native_masks_to_project_and_named_versions(
    tmp_path: Path,
) -> None:
    root = tmp_path / "NativeMaskMigration"
    source = tmp_path / "native-mask-source.mp4"
    source.write_bytes(b"native-mask-source")
    with ProjectRepository.create(root, "NativeMaskMigration") as repository:
        asset = repository.assets.import_external_asset(source, AssetKind.VIDEO)
        sequence_id = repository.projects.get_project().main_sequence_id
        editor = TimelineEditor(repository, sequence_id)
        track = editor.add_track(TrackKind.VIDEO)
        clip = editor.add_clip(
            track_id=track.id,
            asset_id=asset.id,
            timeline_start=0,
            source_in=0,
            duration=30,
        )
        editor.add_clip_visual_effect(clip.id, VisualEffectKind.GAUSSIAN_BLUR)
        version = repository.records.create_project_version("Before native masks")

    snapshot_path = root / version.snapshot_path

    def downgrade_to_v50(path: Path) -> None:
        with closing(sqlite3.connect(path)) as connection, connection:
            row = connection.execute(
                "SELECT visual_effects_json FROM clip WHERE id=?",
                (clip.id,),
            ).fetchone()
            effects = json.loads(row[0])
            for effect in effects:
                effect.pop("mask_id")
            connection.execute(
                "UPDATE clip SET visual_effects_json=? WHERE id=?",
                (json.dumps(effects), clip.id),
            )
            connection.execute("ALTER TABLE clip DROP COLUMN masks_json")
            connection.execute(
                "UPDATE schema_info SET version=50 WHERE component='project'"
            )

    downgrade_to_v50(snapshot_path)
    downgrade_to_v50(root / "project.mfp")
    with closing(sqlite3.connect(root / "project.mfp")) as connection, connection:
        connection.execute(
            "UPDATE project_version SET sha256=? WHERE id=?",
            (sha256_file(snapshot_path), version.id),
        )

    with _open_writable(root) as repository:
        assert repository._fetchone("SELECT version FROM schema_info")["version"] == (
            PROJECT_SCHEMA_VERSION
        )

    for path in (root / "project.mfp", snapshot_path):
        with closing(sqlite3.connect(path)) as connection:
            version_value = connection.execute(
                "SELECT version FROM schema_info WHERE component='project'"
            ).fetchone()[0]
            columns = {
                row[1] for row in connection.execute("PRAGMA table_info(clip)")
            }
            row = connection.execute(
                "SELECT masks_json, visual_effects_json FROM clip WHERE id=?",
                (clip.id,),
            ).fetchone()
        assert version_value == PROJECT_SCHEMA_VERSION
        assert "masks_json" in columns
        assert json.loads(row[0]) == []
        assert json.loads(row[1])[0]["mask_id"] is None


def test_v52_migration_adds_review_threads_to_project_and_named_versions(
    tmp_path: Path,
) -> None:
    root = tmp_path / "ReviewThreadMigration"
    with ProjectRepository.create(root, "ReviewThreadMigration") as repository:
        version = repository.records.create_project_version("Before review threads")

    snapshot_path = root / version.snapshot_path

    def downgrade_to_v51(path: Path) -> None:
        with closing(sqlite3.connect(path)) as connection, connection:
            connection.execute("DROP TABLE review_thread")
            connection.execute(
                "UPDATE schema_info SET version=51 WHERE component='project'"
            )

    downgrade_to_v51(snapshot_path)
    downgrade_to_v51(root / "project.mfp")
    with closing(sqlite3.connect(root / "project.mfp")) as connection, connection:
        connection.execute(
            "UPDATE project_version SET sha256=? WHERE id=?",
            (sha256_file(snapshot_path), version.id),
        )

    with _open_writable(root) as repository:
        assert repository._fetchone("SELECT version FROM schema_info")["version"] == (
            PROJECT_SCHEMA_VERSION
        )

    for path in (root / "project.mfp", snapshot_path):
        with closing(sqlite3.connect(path)) as connection:
            version_value = connection.execute(
                "SELECT version FROM schema_info WHERE component='project'"
            ).fetchone()[0]
            table = connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='review_thread'"
            ).fetchone()
            index = connection.execute(
                """SELECT name FROM sqlite_master
                   WHERE type='index' AND name='idx_review_thread_sequence_status_time'"""
            ).fetchone()
        assert version_value == PROJECT_SCHEMA_VERSION
        assert table is not None
        assert index is not None


def test_v53_migration_adds_sequence_variants_to_project_and_named_versions(
    tmp_path: Path,
) -> None:
    root = tmp_path / "SequenceVariantMigration"
    with ProjectRepository.create(root, "SequenceVariantMigration") as repository:
        version = repository.records.create_project_version("Before delivery variants")

    snapshot_path = root / version.snapshot_path

    def downgrade_to_v52(path: Path) -> None:
        with closing(sqlite3.connect(path)) as connection, connection:
            connection.execute("DROP TABLE sequence_variant")
            connection.execute(
                "UPDATE schema_info SET version=52 WHERE component='project'"
            )

    downgrade_to_v52(snapshot_path)
    downgrade_to_v52(root / "project.mfp")
    with closing(sqlite3.connect(root / "project.mfp")) as connection, connection:
        connection.execute(
            "UPDATE project_version SET sha256=? WHERE id=?",
            (sha256_file(snapshot_path), version.id),
        )

    with _open_writable(root) as repository:
        assert repository._fetchone("SELECT version FROM schema_info")["version"] == (
            PROJECT_SCHEMA_VERSION
        )

    for path in (root / "project.mfp", snapshot_path):
        with closing(sqlite3.connect(path)) as connection:
            version_value = connection.execute(
                "SELECT version FROM schema_info WHERE component='project'"
            ).fetchone()[0]
            table = connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='sequence_variant'"
            ).fetchone()
            index = connection.execute(
                """SELECT name FROM sqlite_master
                   WHERE type='index' AND name='idx_sequence_variant_source_preset'"""
            ).fetchone()
        assert version_value == PROJECT_SCHEMA_VERSION
        assert table is not None
        assert index is not None


def test_v54_migration_adds_project_collections_to_project_and_named_versions(
    tmp_path: Path,
) -> None:
    root = tmp_path / "ProjectCollectionMigration"
    with ProjectRepository.create(root, "ProjectCollectionMigration") as repository:
        version = repository.records.create_project_version("Before project collection")

    snapshot_path = root / version.snapshot_path

    def downgrade_to_v53(path: Path) -> None:
        with closing(sqlite3.connect(path)) as connection, connection:
            connection.execute("DROP TABLE project_collection")
            connection.execute(
                "UPDATE schema_info SET version=53 WHERE component='project'"
            )

    downgrade_to_v53(snapshot_path)
    downgrade_to_v53(root / "project.mfp")
    with closing(sqlite3.connect(root / "project.mfp")) as connection, connection:
        connection.execute(
            "UPDATE project_version SET sha256=? WHERE id=?",
            (sha256_file(snapshot_path), version.id),
        )

    with _open_writable(root) as repository:
        assert repository._fetchone("SELECT version FROM schema_info")["version"] == (
            PROJECT_SCHEMA_VERSION
        )

    for path in (root / "project.mfp", snapshot_path):
        with closing(sqlite3.connect(path)) as connection:
            version_value = connection.execute(
                "SELECT version FROM schema_info WHERE component='project'"
            ).fetchone()[0]
            table = connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='project_collection'"
            ).fetchone()
        assert version_value == PROJECT_SCHEMA_VERSION
        assert table is not None


def test_v55_migration_adds_multicam_state_to_project_and_named_versions(
    tmp_path: Path,
) -> None:
    root = tmp_path / "MulticamMigration"
    with ProjectRepository.create(root, "MulticamMigration") as repository:
        version = repository.records.create_project_version("Before multicam")

    snapshot_path = root / version.snapshot_path

    def downgrade_to_v54(path: Path) -> None:
        with closing(sqlite3.connect(path)) as connection, connection:
            connection.execute("ALTER TABLE sequence DROP COLUMN multicam_groups_json")
            connection.execute(
                "UPDATE schema_info SET version=54 WHERE component='project'"
            )

    downgrade_to_v54(snapshot_path)
    downgrade_to_v54(root / "project.mfp")
    with closing(sqlite3.connect(root / "project.mfp")) as connection, connection:
        connection.execute(
            "UPDATE project_version SET sha256=? WHERE id=?",
            (sha256_file(snapshot_path), version.id),
        )

    with _open_writable(root) as repository:
        assert repository._fetchone("SELECT version FROM schema_info")["version"] == (
            PROJECT_SCHEMA_VERSION
        )

    for path in (root / "project.mfp", snapshot_path):
        with closing(sqlite3.connect(path)) as connection:
            version_value = connection.execute(
                "SELECT version FROM schema_info WHERE component='project'"
            ).fetchone()[0]
            columns = {row[1] for row in connection.execute("PRAGMA table_info(sequence)")}
        assert version_value == PROJECT_SCHEMA_VERSION
        assert "multicam_groups_json" in columns


def test_v56_migration_adds_voiceover_state_to_project_and_named_versions(
    tmp_path: Path,
) -> None:
    root = tmp_path / "VoiceoverMigration"
    with ProjectRepository.create(root, "VoiceoverMigration") as repository:
        version = repository.records.create_project_version("Before voiceover")

    snapshot_path = root / version.snapshot_path

    def downgrade_to_v55(path: Path) -> None:
        with closing(sqlite3.connect(path)) as connection, connection:
            connection.execute("DROP TABLE voiceover_take")
            connection.execute("DROP TABLE voiceover_cue")
            connection.execute(
                "UPDATE schema_info SET version=55 WHERE component='project'"
            )

    downgrade_to_v55(snapshot_path)
    downgrade_to_v55(root / "project.mfp")
    with closing(sqlite3.connect(root / "project.mfp")) as connection, connection:
        connection.execute(
            "UPDATE project_version SET sha256=? WHERE id=?",
            (sha256_file(snapshot_path), version.id),
        )

    with _open_writable(root) as repository:
        assert repository._fetchone("SELECT version FROM schema_info")["version"] == (
            PROJECT_SCHEMA_VERSION
        )

    for path in (root / "project.mfp", snapshot_path):
        with closing(sqlite3.connect(path)) as connection:
            version_value = connection.execute(
                "SELECT version FROM schema_info WHERE component='project'"
            ).fetchone()[0]
            tables = {
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
        assert version_value == PROJECT_SCHEMA_VERSION
        assert {"voiceover_cue", "voiceover_take"} <= tables


def test_v57_migration_adds_variant_baselines_and_voiceover_latency_to_versions(
    tmp_path: Path,
) -> None:
    root = tmp_path / "VariantLatencyMigration"
    with ProjectRepository.create(root, "VariantLatencyMigration") as repository:
        version = repository.records.create_project_version("Before v57 state")

    snapshot_path = root / version.snapshot_path

    def downgrade_to_v56(path: Path) -> None:
        with closing(sqlite3.connect(path)) as connection, connection:
            connection.execute("DROP TABLE voiceover_latency_calibration")
            for column in (
                "baseline_timeline_json",
                "baseline_audio_buses_json",
                "baseline_audio_effects_json",
                "baseline_subtitle_placements_json",
                "updated_at",
            ):
                connection.execute(f"ALTER TABLE sequence_variant DROP COLUMN {column}")
            for column in (
                "latency_compensation_samples",
                "latency_sample_rate",
                "calibration_device_id",
                "calibration_measured_at",
            ):
                connection.execute(f"ALTER TABLE voiceover_take DROP COLUMN {column}")
            connection.execute(
                "UPDATE schema_info SET version=56 WHERE component='project'"
            )

    downgrade_to_v56(snapshot_path)
    downgrade_to_v56(root / "project.mfp")
    with closing(sqlite3.connect(root / "project.mfp")) as connection, connection:
        connection.execute(
            "UPDATE project_version SET sha256=? WHERE id=?",
            (sha256_file(snapshot_path), version.id),
        )

    with _open_writable(root) as repository:
        assert repository._fetchone("SELECT version FROM schema_info")["version"] == (
            PROJECT_SCHEMA_VERSION
        )

    for path in (root / "project.mfp", snapshot_path):
        with closing(sqlite3.connect(path)) as connection:
            version_value = connection.execute(
                "SELECT version FROM schema_info WHERE component='project'"
            ).fetchone()[0]
            variant_columns = {
                row[1] for row in connection.execute("PRAGMA table_info(sequence_variant)")
            }
            take_columns = {
                row[1] for row in connection.execute("PRAGMA table_info(voiceover_take)")
            }
            calibration_table = connection.execute(
                """SELECT name FROM sqlite_master
                   WHERE type='table' AND name='voiceover_latency_calibration'"""
            ).fetchone()
        assert version_value == PROJECT_SCHEMA_VERSION
        assert {
            "baseline_timeline_json",
            "baseline_audio_buses_json",
            "baseline_audio_effects_json",
            "baseline_subtitle_placements_json",
            "updated_at",
        } <= variant_columns
        assert {
            "latency_compensation_samples",
            "latency_sample_rate",
            "calibration_device_id",
            "calibration_measured_at",
        } <= take_columns
        assert calibration_table is not None


def test_project_repository_owns_the_project_root_path_boundary(
    tmp_path: Path,
    max_project_path: Path,
) -> None:
    over_budget = safe_child_path(
        tmp_path,
        "Over-Budget-Project-Root-" * 20,
        max_path_utf16_units=PROJECT_ROOT_PATH_UTF16_LIMIT + 1,
        max_component_utf16_units=PROJECT_DIRECTORY_COMPONENT_UTF16_LIMIT,
    )
    assert utf16_units(str(over_budget)) == PROJECT_ROOT_PATH_UTF16_LIMIT + 1

    with pytest.raises(ValueError, match="路径过深"):
        ProjectRepository.create(over_budget, "Must Not Exist")
    assert not over_budget.exists()

    over_budget.mkdir(parents=True)
    database_marker = over_budget / "project.mfp"
    database_marker.write_bytes(b"must not be opened")
    for writable in (False, True):
        with pytest.raises(ValueError, match="路径过深"):
            ProjectRepository.open(over_budget, writable=writable)
    assert database_marker.read_bytes() == b"must not be opened"
    assert not (over_budget / "cache").exists()

    assert utf16_units(str(max_project_path)) == PROJECT_ROOT_PATH_UTF16_LIMIT
    with ProjectRepository.create(max_project_path, "Maximum Root") as created:
        project_id = created.projects.get_project().id
    with ProjectRepository.open(max_project_path, writable=False) as reopened:
        assert reopened.projects.get_project().id == project_id


def test_nested_transaction_rolls_back_its_partial_writes_when_outer_recovers(
    tmp_path: Path,
) -> None:
    with ProjectRepository.create(
        tmp_path / "NestedTransaction",
        "NestedTransaction",
    ) as repository:
        with repository.transaction() as outer:
            try:
                with repository.transaction() as inner:
                    inner.execute("UPDATE project SET workflow_auto_continue=1")
                    raise ValueError("injected nested failure")
            except ValueError:
                pass
            outer.execute(
                "UPDATE project SET name=?",
                ("Outer change survived",),
            )

        project = repository.projects.get_project()
        assert project.name == "Outer change survived"
        assert project.workflow_auto_continue is None


def test_outer_transaction_reuses_its_committed_revision_without_a_post_commit_read(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with ProjectRepository.create(
        tmp_path / "KnownRevision",
        "KnownRevision",
    ) as repository:
        original_reader = repository._content_revision_if_available
        observed_revisions: list[int | None] = []

        def record_revision() -> int | None:
            revision = original_reader()
            observed_revisions.append(revision)
            return revision

        monkeypatch.setattr(
            repository,
            "_content_revision_if_available",
            record_revision,
        )
        with repository.transaction() as connection:
            repository._touch_project(connection)

        assert len(observed_revisions) == 2
        assert observed_revisions[-1] == observed_revisions[0] + 1
        assert repository.known_content_revision == observed_revisions[-1]


def test_base_exception_rolls_back_outer_transaction_and_connection_recovers(
    tmp_path: Path,
) -> None:
    class AbortTransaction(BaseException):
        pass

    with ProjectRepository.create(
        tmp_path / "InterruptedTransaction",
        "InterruptedTransaction",
    ) as repository:
        with pytest.raises(AbortTransaction):
            with repository.transaction() as connection:
                connection.execute(
                    "UPDATE project SET name=?",
                    ("Must roll back",),
                )
                raise AbortTransaction

        assert repository.projects.get_project().name == "InterruptedTransaction"
        with repository.transaction() as connection:
            connection.execute(
                "UPDATE project SET name=?",
                ("Recovered",),
            )
        assert repository.projects.get_project().name == "Recovered"


def test_base_exception_during_create_archives_partial_database_and_releases_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class AbortCreate(BaseException):
        pass

    root = tmp_path / "InterruptedCreate"
    original_initialize = ProjectRepository._initialize

    def abort_initialize(self, **_kwargs) -> None:
        raise AbortCreate

    monkeypatch.setattr(
        ProjectRepository,
        "_initialize",
        abort_initialize,
    )
    with pytest.raises(AbortCreate):
        ProjectRepository.create(root, "InterruptedCreate")

    assert not (root / "project.mfp").exists()
    assert len(list((root / "archive").glob("create-failed-*.mfp"))) == 1

    monkeypatch.setattr(
        ProjectRepository,
        "_initialize",
        original_initialize,
    )
    with ProjectRepository.create(
        root,
        "RecoveredCreate",
    ) as recovered:
        assert recovered.owns_project_lock is True


def test_base_exception_during_open_closes_connection_and_releases_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class AbortOpen(BaseException):
        pass

    root = tmp_path / "InterruptedOpen"
    with ProjectRepository.create(root, "InterruptedOpen"):
        pass
    original_validate = ProjectSchemaMigrator.validate

    def abort_validate(_self) -> None:
        raise AbortOpen

    monkeypatch.setattr(
        ProjectSchemaMigrator,
        "validate",
        abort_validate,
    )
    with pytest.raises(AbortOpen):
        _open_writable(root)

    monkeypatch.setattr(
        ProjectSchemaMigrator,
        "validate",
        original_validate,
    )
    with ProjectRepository.open(
        root,
        writable=True,
    ) as recovered:
        assert recovered.read_only is False
        assert recovered.owns_project_lock is True


def test_create_project_starts_with_dynamic_empty_timeline(tmp_path: Path) -> None:
    root = tmp_path / "Demo"
    profile = ProjectProfile(
        width=3840,
        height=2160,
        fps_numerator=60_000,
        fps_denominator=1001,
        color_mode=ColorMode.HDR10_BT2020_PQ,
        bit_depth=10,
    )
    with ProjectRepository.create(root, "Demo", profile) as repository:
        project = repository.projects.get_project()
        sequences = repository.sequences.list_sequences()
        timeline = repository.timeline.load_timeline(project.main_sequence_id)
        buses = repository.audio.list_audio_buses(project.main_sequence_id)

        assert project.name == "Demo"
        assert sequences[0].kind == SequenceKind.MAIN
        assert sequences[0].profile == profile
        assert sequences[0].profile_confirmed is True
        assert timeline.tracks == []
        assert [bus.name for bus in buses] == ["主总线", "对白", "音乐", "效果"]


def test_failed_first_creation_is_archived_and_same_name_can_be_retried(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "AtomicCreate"
    original = AudioRepository.insert_bus_record
    calls = 0

    def fail_after_schema(connection: sqlite3.Connection, bus) -> None:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("injected seed failure")
        original(connection, bus)

    monkeypatch.setattr(
        AudioRepository,
        "insert_bus_record",
        staticmethod(fail_after_schema),
    )
    with pytest.raises(OSError, match="injected seed failure"):
        ProjectRepository.create(root, "AtomicCreate")

    assert not (root / "project.mfp").exists()
    archived = list((root / "archive").glob("create-failed-*.mfp"))
    assert len(archived) == 1
    with closing(sqlite3.connect(archived[0])) as connection, connection:
        assert connection.execute("PRAGMA integrity_check").fetchone() == ("ok",)

    monkeypatch.setattr(
        AudioRepository,
        "insert_bus_record",
        staticmethod(original),
    )
    with ProjectRepository.create(root, "AtomicCreate") as repository:
        assert repository.projects.get_project().name == "AtomicCreate"


def test_schema_upgrade_rolls_back_every_version_when_a_late_step_fails(
    tmp_path: Path,
) -> None:
    root = tmp_path / "AtomicMigration"
    with ProjectRepository.create(root, "AtomicMigration") as repository:
        project = repository.projects.get_project()
        sequence_id = project.main_sequence_id
    with closing(sqlite3.connect(root / "project.mfp")) as connection, connection:
        connection.execute(
            """INSERT INTO task(
                id, project_id, sequence_id, command_json, status, progress_json,
                input_asset_ids_json, artifacts_json, execution_trace_json,
                error, revision, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                "invalid-artifact-task",
                project.id,
                sequence_id,
                json.dumps({"command_type": "generate_waveform", "asset_id": "missing"}),
                "cancelled",
                json.dumps({"mode": "indeterminate", "message_code": "cancelled"}),
                "[]",
                "{invalid-json",
                "[]",
                None,
                0,
                1,
                1,
            ),
        )
        connection.execute("UPDATE schema_info SET version=26")

    with pytest.raises(json.JSONDecodeError):
        _open_writable(root)

    with closing(sqlite3.connect(root / "project.mfp")) as connection, connection:
        version = connection.execute("SELECT version FROM schema_info WHERE component='project'").fetchone()[
            0
        ]
        connection.execute("UPDATE task SET artifacts_json='[]' WHERE id='invalid-artifact-task'")
    assert version == 26

    # A failed open releases the project lock instead of poisoning future opens.
    with _open_writable(root) as repository:
        assert repository.read_only is False

    assert (root / "project.mfp").is_file()
    for directory in ("generated", "proxies", "cache", "exports"):
        assert (root / directory).is_dir()
    assert not (root / "WorkSpace").exists()
    assert not (root / "downloads").exists()


def test_version_forty_project_gains_durable_inverse_commands_and_undo_groups(
    tmp_path: Path,
) -> None:
    root = tmp_path / "MigratedV40History"
    with ProjectRepository.create(root, "MigratedV40History"):
        pass
    with closing(sqlite3.connect(root / "project.mfp")) as connection, connection:
        connection.execute("DROP TABLE undo_group")
        connection.execute("ALTER TABLE project_event RENAME TO project_event_v41")
        connection.execute(
            """CREATE TABLE project_event (
                   cursor INTEGER PRIMARY KEY AUTOINCREMENT,
                   project_id TEXT NOT NULL REFERENCES project(id) ON DELETE CASCADE,
                   base_revision INTEGER NOT NULL,
                   project_revision INTEGER NOT NULL,
                   operation TEXT NOT NULL,
                   actor_json TEXT NOT NULL,
                   request_id TEXT NOT NULL,
                   undo_group_id TEXT NOT NULL,
                   write_set_json TEXT NOT NULL,
                   changes_json TEXT NOT NULL,
                   result_json TEXT NOT NULL,
                   created_at INTEGER NOT NULL,
                   UNIQUE(project_id, project_revision),
                   UNIQUE(project_id, request_id)
               )"""
        )
        connection.execute("DROP TABLE project_event_v41")
        connection.execute("UPDATE schema_info SET version=40 WHERE component='project'")

    with _open_writable(root) as repository:
        assert repository._fetchone("SELECT version FROM schema_info")["version"] == (PROJECT_SCHEMA_VERSION)
        event_columns = {str(row["name"]) for row in repository._fetchall("PRAGMA table_info(project_event)")}
        assert "inverse_command_json" in event_columns
        assert (
            repository._fetchone("SELECT name FROM sqlite_master WHERE type='table' AND name='undo_group'")[
                "name"
            ]
            == "undo_group"
        )


def test_version_forty_two_compacts_timeline_history_in_project_and_versions(
    tmp_path: Path,
) -> None:
    root = tmp_path / "MigratedV42TimelineHistory"
    source_path = tmp_path / "history-source.mp4"
    source_path.write_bytes(b"history-source")
    with ProjectRepository.create(root, "MigratedV42TimelineHistory") as repository:
        asset = repository.assets.import_external_asset(source_path, AssetKind.VIDEO)
        project = repository.projects.get_project()
        editor = TimelineEditor(repository, project.main_sequence_id)
        track = editor.add_track(TrackKind.VIDEO)
        clips = editor.add_clips(
            [
                ClipAddRequest(
                    track_id=track.id,
                    asset_id=asset.id,
                    timeline_start=index * 20,
                    source_in=index * 20,
                    duration=20,
                )
                for index in range(50)
            ]
        )
        before = editor.state
        after = before.model_copy(
            update={
                "clips": [
                    item.model_copy(update={"timeline_start": 1_000}) if item.id == clips[-1].id else item
                    for item in before.clips
                ]
            }
        )
        action_kind = f"timeline.restore:{editor.sequence_id}"
        before_document = before.model_dump(
            mode="json",
            exclude_computed_fields=True,
        )
        after_document = after.model_dump(
            mode="json",
            exclude_computed_fields=True,
        )
        command = {
            "label": "Legacy full timeline move",
            "undo_actions": [
                {
                    "kind": action_kind,
                    "payload": {
                        "mode": "state",
                        "source": after_document,
                        "destination": before_document,
                    },
                }
            ],
            "redo_actions": [
                {
                    "kind": action_kind,
                    "payload": {
                        "mode": "state",
                        "source": before_document,
                        "destination": after_document,
                    },
                }
            ],
        }
        command_json = json.dumps(
            command,
            ensure_ascii=False,
            separators=(",", ":"),
        )
        revision = repository.content_revision()
        with repository.transaction() as connection:
            connection.execute(
                """INSERT INTO undo_group(
                       id, project_id, source_revision, state_revision, label,
                       actor_json, write_set_json, command_json, state,
                       created_at, updated_at
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'applied', 1, 1)""",
                (
                    "legacy-full-state",
                    project.id,
                    revision,
                    revision,
                    "Legacy full timeline move",
                    '{"kind":"human","id":"migration-test","name":""}',
                    '["/timeline"]',
                    command_json,
                ),
            )
            changed = connection.execute(
                """UPDATE project_event SET inverse_command_json=?
                   WHERE cursor=(SELECT MAX(cursor) FROM project_event)""",
                (command_json,),
            ).rowcount
            assert changed == 1
        version = repository.records.create_project_version("Legacy history snapshot")

    snapshot_path = root / version.snapshot_path
    with closing(sqlite3.connect(snapshot_path)) as snapshot, snapshot:
        snapshot.execute("UPDATE schema_info SET version=42 WHERE component='project'")
    with closing(sqlite3.connect(root / "project.mfp")) as connection, connection:
        connection.execute("UPDATE schema_info SET version=42 WHERE component='project'")
        connection.execute(
            "UPDATE project_version SET sha256=? WHERE id=?",
            (sha256_file(snapshot_path), version.id),
        )

    with _open_writable(root) as migrated:
        assert migrated._fetchone("SELECT version FROM schema_info")["version"] == PROJECT_SCHEMA_VERSION
        current_command = json.loads(
            migrated._fetchone("SELECT command_json FROM undo_group WHERE id='legacy-full-state'")[
                "command_json"
            ]
        )
        current_event_command = json.loads(
            migrated._fetchone(
                """SELECT inverse_command_json FROM project_event
                   WHERE inverse_command_json IS NOT NULL
                   ORDER BY cursor DESC LIMIT 1"""
            )["inverse_command_json"]
        )

    for document in (current_command, current_event_command):
        for action in (*document["undo_actions"], *document["redo_actions"]):
            assert action["payload"]["mode"] == "patch"
            assert len(action["payload"]["source"]["clips"]) == 1
            assert len(action["payload"]["destination"]["clips"]) == 1
            assert action["payload"]["source"]["tracks"] == []
            assert action["payload"]["destination"]["tracks"] == []

    with closing(sqlite3.connect(snapshot_path)) as snapshot:
        snapshot.row_factory = sqlite3.Row
        assert (
            snapshot.execute("SELECT version FROM schema_info WHERE component='project'").fetchone()[
                "version"
            ]
            == PROJECT_SCHEMA_VERSION
        )
        snapshot_command = json.loads(
            snapshot.execute("SELECT command_json FROM undo_group WHERE id='legacy-full-state'").fetchone()[
                "command_json"
            ]
        )
    assert snapshot_command["undo_actions"][0]["payload"]["mode"] == "patch"
    assert len(snapshot_command["undo_actions"][0]["payload"]["source"]["clips"]) == 1


def test_v45_adds_native_freeze_and_subtitle_style_to_project_and_versions(
    tmp_path: Path,
) -> None:
    root = tmp_path / "NativeFreezeMigration"
    with ProjectRepository.create(root, "NativeFreezeMigration") as repository:
        version = repository.records.create_project_version("Before native freeze")

    snapshot_path = root / version.snapshot_path

    def downgrade_to_v44(path: Path) -> None:
        with closing(sqlite3.connect(path)) as connection, connection:
            connection.execute("ALTER TABLE track DROP COLUMN subtitle_style_json")
            connection.execute("ALTER TABLE clip DROP COLUMN freeze_source_frame")
            connection.execute("UPDATE schema_info SET version=44 WHERE component='project'")

    downgrade_to_v44(snapshot_path)
    downgrade_to_v44(root / "project.mfp")
    with closing(sqlite3.connect(root / "project.mfp")) as connection, connection:
        connection.execute(
            "UPDATE project_version SET sha256=? WHERE id=?",
            (sha256_file(snapshot_path), version.id),
        )

    with _open_writable(root) as repository:
        assert repository._fetchone("SELECT version FROM schema_info")["version"] == PROJECT_SCHEMA_VERSION
        repository.records.restore_project_version(version.id)

    for path in (root / "project.mfp", snapshot_path):
        with closing(sqlite3.connect(path)) as connection:
            version_value = connection.execute(
                "SELECT version FROM schema_info WHERE component='project'"
            ).fetchone()[0]
            track_columns = {row[1] for row in connection.execute("PRAGMA table_info(track)")}
            clip_columns = {row[1] for row in connection.execute("PRAGMA table_info(clip)")}
        assert version_value == PROJECT_SCHEMA_VERSION
        assert "subtitle_style_json" in track_columns
        assert "freeze_source_frame" in clip_columns


def test_encoded_project_path_opens_through_every_read_only_database_boundary(
    tmp_path: Path,
) -> None:
    root = tmp_path / "客户 #100% 项目"
    with ProjectRepository.create(root, "Encoded Path") as repository:
        project_id = repository.projects.get_project().id
        version = repository.records.create_project_version("可读取")
        assert (root / version.snapshot_path).is_file()

    with ProjectRepository.open(root, writable=False) as repository:
        assert repository.projects.get_project().id == project_id
        assert [item.id for item in repository.records.list_project_versions()] == [version.id]
        assert TaskRepository(repository).list() == []


def test_version_thirty_one_project_gains_automation_request_journal(
    tmp_path: Path,
) -> None:
    root = tmp_path / "MigratedV31"
    with ProjectRepository.create(root, "MigratedV31"):
        pass
    with closing(sqlite3.connect(root / "project.mfp")) as connection, connection:
        connection.execute("DROP TABLE automation_request")
        connection.execute("UPDATE schema_info SET version=31")

    with _open_writable(root) as repository:
        stored = repository.operations.save_result(
            "request-31",
            "timeline.track.add",
            "input-hash",
            {"track_id": "track-31"},
        )

        assert stored == {"track_id": "track-31"}
        assert (
            repository.operations.result(
                "request-31",
                "timeline.track.add",
                "input-hash",
            )
            == stored
        )
        assert repository._fetchone("SELECT version FROM schema_info")["version"] == (PROJECT_SCHEMA_VERSION)


def test_version_thirty_three_project_migrates_task_leases_and_request_state(
    tmp_path: Path,
) -> None:
    root = tmp_path / "MigratedV33"
    with ProjectRepository.create(root, "MigratedV33") as repository:
        project = repository.projects.get_project()
        task = TaskRepository(repository).create(
            Task(
                project_id=project.id,
                command=AnalyzeDownloadCommand(url="test://migration"),
            )
        )
        repository.operations.save_result(
            "completed-request",
            "task.start",
            "completed-hash",
            {"task_id": task.id},
        )

    with closing(sqlite3.connect(root / "project.mfp")) as connection, connection:
        connection.row_factory = sqlite3.Row
        connection.execute("DROP TABLE task_consumption")
        connection.execute("ALTER TABLE automation_request DROP COLUMN state")
        connection.execute("DROP INDEX idx_task_claimable_pending")
        connection.execute("DROP INDEX idx_task_claimable_running")
        for column in (
            "stop_request",
            "lease_expires_at",
            "heartbeat_at",
            "execution_owner_id",
        ):
            connection.execute(f"ALTER TABLE task DROP COLUMN {column}")
        connection.execute(
            "UPDATE task SET status='running' WHERE id=?",
            (task.id,),
        )
        event = connection.execute(
            """SELECT cursor, payload_json FROM task_event
               WHERE task_id=? ORDER BY cursor DESC LIMIT 1""",
            (task.id,),
        ).fetchone()
        payload = json.loads(str(event["payload_json"]))
        payload["status"] = "running"
        for field in (
            "execution_owner_id",
            "heartbeat_at",
            "lease_expires_at",
            "stop_request",
        ):
            payload.pop(field, None)
        connection.execute(
            "UPDATE task_event SET payload_json=? WHERE cursor=?",
            (json.dumps(payload), event["cursor"]),
        )
        connection.execute("UPDATE schema_info SET version=33 WHERE component='project'")

    with _open_writable(root) as repository:
        migrated = TaskRepository(repository).get(task.id)
        assert migrated.status == TaskStatus.RUNNING
        assert migrated.execution_owner_id == f"expired:migration:v34:{task.id}"
        assert migrated.heartbeat_at == 0
        assert migrated.lease_expires_at == 1
        assert [item.id for item in TaskRepository(repository).list_claimable(2)] == [task.id]
        assert repository.operations.result(
            "pre-v44:completed-request",
            "task.start",
            "completed-hash",
        ) == {"task_id": task.id}
        event = TaskRepository(repository).latest_event(task.id)
        assert Task.model_validate(event.payload).execution_owner_id == (f"expired:migration:v34:{task.id}")
        assert repository._fetchone("SELECT version FROM schema_info")["version"] == PROJECT_SCHEMA_VERSION
        assert (
            repository._fetchone(
                """SELECT name FROM sqlite_master
               WHERE type='table' AND name='task_consumption'"""
            )
            is not None
        )


def test_incomplete_automation_request_is_retryable_until_result_is_committed(
    tmp_path: Path,
) -> None:
    with ProjectRepository.create(
        tmp_path / "AutomationReceipt",
        "AutomationReceipt",
    ) as repository:
        first, retrying = repository.operations.begin(
            "request-in-flight",
            "task.resume",
            "input-hash",
        )
        assert first is None
        assert retrying is False
        repeated, retrying = repository.operations.begin(
            "request-in-flight",
            "task.resume",
            "input-hash",
        )
        assert repeated is None
        assert retrying is True
        assert (
            repository.operations.result(
                "request-in-flight",
                "task.resume",
                "input-hash",
            )
            is None
        )

        stored = repository.operations.save_result(
            "request-in-flight",
            "task.resume",
            "input-hash",
            {"status": "completed"},
        )
        assert stored == {"status": "completed"}
        assert repository.operations.begin(
            "request-in-flight",
            "task.resume",
            "input-hash",
        ) == (stored, True)


def test_blank_project_profile_stays_provisional_until_media_or_manual_choice(
    tmp_path: Path,
) -> None:
    root = tmp_path / "Blank"
    with ProjectRepository.create(root, "Blank") as repository:
        project = repository.projects.get_project()
        assert repository.sequences.get_sequence(project.main_sequence_id).profile_confirmed is False

    with ProjectRepository.open(root) as repository:
        project = repository.projects.get_project()
        assert repository.sequences.get_sequence(project.main_sequence_id).profile_confirmed is False


def test_version_eighteen_project_gains_compound_clip_storage(tmp_path: Path) -> None:
    root = tmp_path / "MigratedV18"
    with ProjectRepository.create(root, "MigratedV18"):
        pass
    with closing(sqlite3.connect(root / "project.mfp")) as connection, connection:
        connection.execute("DROP TABLE compound_clip")
        connection.execute("UPDATE schema_info SET version=18")

    with _open_writable(root) as repository:
        tables = {
            row["name"] for row in repository._fetchall("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert "compound_clip" in tables
        assert repository._fetchone("SELECT version FROM schema_info")["version"] == (PROJECT_SCHEMA_VERSION)


def test_version_twenty_project_gains_canonical_subtitle_word_storage(tmp_path: Path) -> None:
    root = tmp_path / "MigratedV20"
    with ProjectRepository.create(root, "MigratedV20"):
        pass
    with closing(sqlite3.connect(root / "project.mfp")) as connection, connection:
        connection.execute("DROP TABLE subtitle_word")
        connection.execute("UPDATE schema_info SET version=20")

    with _open_writable(root) as repository:
        columns = {row["name"] for row in repository._fetchall("PRAGMA table_info(subtitle_word)")}
        assert {
            "id",
            "segment_id",
            "position",
            "start_frame",
            "end_frame",
            "text",
            "confidence",
            "timing_source",
            "excluded",
        } <= columns
        assert repository._fetchone("SELECT version FROM schema_info")["version"] == (PROJECT_SCHEMA_VERSION)


def test_version_twenty_one_project_gains_export_history_and_named_versions(
    tmp_path: Path,
) -> None:
    root = tmp_path / "MigratedV21"
    with ProjectRepository.create(root, "MigratedV21"):
        pass
    with closing(sqlite3.connect(root / "project.mfp")) as connection, connection:
        connection.execute("DROP TABLE export_history")
        connection.execute("DROP TABLE project_version")
        connection.execute("UPDATE schema_info SET version=21")

    with _open_writable(root) as repository:
        tables = {
            row["name"] for row in repository._fetchall("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert {"export_history", "project_version"} <= tables
        assert repository._fetchone("SELECT version FROM schema_info")["version"] == (PROJECT_SCHEMA_VERSION)


def test_version_twenty_four_tasks_migrate_to_structured_progress(
    tmp_path: Path,
) -> None:
    root = tmp_path / "MigratedV24Progress"
    with ProjectRepository.create(root, "MigratedV24Progress") as repository:
        project = repository.projects.get_project()
        sequence_id = project.main_sequence_id

    command_json = json.dumps(
        GenerateWaveformCommand(asset_id="legacy-asset").model_dump(mode="json"),
        ensure_ascii=False,
    )
    with closing(sqlite3.connect(root / "project.mfp")) as connection, connection:
        connection.execute("DROP INDEX idx_task_project_time")
        connection.execute("DROP TABLE task")
        connection.execute(
            """CREATE TABLE task (
                   id TEXT PRIMARY KEY,
                   project_id TEXT NOT NULL REFERENCES project(id) ON DELETE CASCADE,
                   sequence_id TEXT REFERENCES sequence(id) ON DELETE SET NULL,
                   command_json TEXT NOT NULL,
                   status TEXT NOT NULL,
                   progress REAL NOT NULL,
                   message_code TEXT NOT NULL,
                   input_asset_ids_json TEXT NOT NULL,
                   artifacts_json TEXT NOT NULL,
                   execution_trace_json TEXT NOT NULL DEFAULT '[]',
                   error TEXT,
                   revision INTEGER NOT NULL DEFAULT 0,
                   created_at INTEGER NOT NULL,
                   updated_at INTEGER NOT NULL
               )"""
        )
        connection.executemany(
            """INSERT INTO task(
                   id, project_id, sequence_id, command_json, status, progress,
                   message_code, input_asset_ids_json, artifacts_json,
                   execution_trace_json, error, revision, created_at, updated_at
               ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            [
                (
                    "legacy-running",
                    project.id,
                    sequence_id,
                    command_json,
                    TaskStatus.RUNNING.value,
                    67.0,
                    "legacy_measuring",
                    "[]",
                    "[]",
                    "[]",
                    None,
                    0,
                    1,
                    1,
                ),
                (
                    "legacy-completed",
                    project.id,
                    sequence_id,
                    command_json,
                    TaskStatus.COMPLETED.value,
                    100.0,
                    "completed",
                    "[]",
                    "[]",
                    "[]",
                    None,
                    0,
                    2,
                    2,
                ),
            ],
        )
        connection.execute("CREATE INDEX idx_task_project_time ON task(project_id, created_at)")
        connection.execute("UPDATE schema_info SET version=24")

    with _open_writable(root) as repository:
        columns = {row["name"] for row in repository._fetchall("PRAGMA table_info(task)")}
        tasks = {task.id: task for task in TaskRepository(repository).list()}

        assert "progress_json" in columns
        assert "progress" not in columns
        assert "message_code" not in columns
        assert tasks["legacy-running"].progress.mode == "indeterminate"
        assert tasks["legacy-running"].progress.message_code == "legacy_measuring"
        assert tasks["legacy-completed"].progress.mode == "determinate"
        assert tasks["legacy-completed"].progress.completed == 1
        assert tasks["legacy-completed"].progress.total == 1
        assert tasks["legacy-completed"].progress.unit == "task"
        assert repository._fetchone("SELECT version FROM schema_info")["version"] == (PROJECT_SCHEMA_VERSION)


def test_version_twenty_five_transcription_tasks_migrate_to_plan_boundary(
    tmp_path: Path,
) -> None:
    root = tmp_path / "MigratedV25Transcription"
    with ProjectRepository.create(root, "MigratedV25Transcription") as repository:
        project = repository.projects.get_project()
        sequence_id = project.main_sequence_id

    progress = json.dumps(
        {
            "mode": "indeterminate",
            "message_code": "queued",
            "completed": None,
            "total": None,
            "unit": None,
        }
    )
    with closing(sqlite3.connect(root / "project.mfp")) as connection, connection:
        for task_id, status in (
            ("historical-transcription", "completed"),
            ("queued-transcription", "pending"),
        ):
            connection.execute(
                """INSERT INTO task(
                       id, project_id, sequence_id, command_json, status,
                       progress_json, input_asset_ids_json, artifacts_json,
                       execution_trace_json, error, revision, created_at, updated_at
                   ) VALUES (?, ?, ?, ?, ?, ?, '[]', '[]', '[]', NULL, 0, 1, 1)""",
                (
                    task_id,
                    project.id,
                    sequence_id,
                    json.dumps(
                        {
                            "command_type": "transcribe_sequence",
                            "sequence_id": sequence_id,
                        }
                    ),
                    status,
                    progress,
                ),
            )
        connection.execute("UPDATE schema_info SET version=25")

    with _open_writable(root) as repository:
        tasks = {task.id: task for task in TaskRepository(repository).list()}

    historical = tasks["historical-transcription"]
    queued = tasks["queued-transcription"]
    assert isinstance(historical.command, TranscribeSequenceCommand)
    assert historical.command.plan.timeline_signature == "legacy"
    assert historical.command.plan.sources == []
    assert historical.status == TaskStatus.COMPLETED
    assert queued.status == TaskStatus.CANCELLED
    assert queued.error == "旧版转录任务缺少可复现计划，请重新发起转录"


def test_named_version_restores_complete_project_and_preserves_version_catalog(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source.mp4"
    source.write_bytes(b"versioned-source")
    with ProjectRepository.create(tmp_path / "Versioned", "Versioned") as repository:
        project = repository.projects.get_project()
        asset = repository.assets.import_external_asset(source, AssetKind.VIDEO)
        state = repository.timeline.load_timeline(project.main_sequence_id)
        track = Track(
            sequence_id=project.main_sequence_id,
            name="视频 1",
            kind=TrackKind.VIDEO,
            position=0,
        )
        state.tracks = [track]
        state.clips = [
            Clip(
                track_id=track.id,
                asset_id=asset.id,
                timeline_start=0,
                source_in=0,
                duration=60,
                media_kind=ClipMediaKind.VIDEO_ONLY,
            )
        ]
        repository.timeline.save_timeline(state)
        revision_before_version = repository.content_revision()
        version = repository.records.create_project_version("客户审阅版")
        snapshot = repository.project_dir / version.snapshot_path
        assert snapshot.is_file() and snapshot.stat().st_size > 0
        assert len(version.sha256) == 64
        assert version.content_revision == revision_before_version
        assert repository.content_revision() == revision_before_version + 1

        changed = repository.timeline.load_timeline(project.main_sequence_id)
        changed.markers = [
            TimelineMarker(
                sequence_id=project.main_sequence_id,
                frame=20,
                name="After version",
            )
        ]
        changed.clips[0] = changed.clips[0].model_copy(update={"duration": 30})
        repository.timeline.save_timeline(changed)
        assert repository.timeline.load_timeline(project.main_sequence_id).duration_frames == 30
        changed_revision = repository.content_revision()

        with ProjectRepository.open(
            repository.project_dir,
            writable=False,
        ) as observer:
            assert observer.known_content_revision == changed_revision
            restored_version = repository.records.restore_project_version(version.id)
            restored_revision = repository.content_revision()
            restored = repository.timeline.load_timeline(project.main_sequence_id)

            assert restored_version.id == version.id
            assert restored_revision > changed_revision
            assert observer.content_revision() == restored_revision
            assert observer.known_content_revision == changed_revision
            assert restored.duration_frames == 60
            assert restored.markers == []
            assert [item.id for item in repository.records.list_project_versions()] == [version.id]
            assert snapshot.is_file()


def test_failed_named_version_creation_never_publishes_a_catalog_record(
    max_project_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with ProjectRepository.create(
        max_project_path,
        "FailedVersion",
    ) as repository:
        observed_temporary: Path | None = None

        def fail_after_snapshot(_path: Path) -> str:
            nonlocal observed_temporary
            observed_temporary = _path
            raise OSError("injected digest failure")

        monkeypatch.setattr(
            project_records_module,
            "sha256_file",
            fail_after_snapshot,
        )
        with pytest.raises(OSError, match="injected digest failure"):
            repository.records.create_project_version("不能出现")

        versions_root = repository.project_dir / "generated" / "versions"
        assert observed_temporary is not None
        assert utf16_units(str(observed_temporary)) <= WINDOWS_INTEROP_PATH_UTF16_LIMIT
        assert repository.records.list_project_versions() == []
        assert list(versions_root.glob("*.mfp")) == []
        archived = list((versions_root / "archive").glob("failed-*.mfp"))
        assert len(archived) == 1
        assert utf16_units(str(archived[0])) <= WINDOWS_INTEROP_PATH_UTF16_LIMIT
        with closing(sqlite3.connect(archived[0])) as snapshot:
            assert snapshot.execute("PRAGMA integrity_check").fetchone() == ("ok",)


def test_named_versions_reject_in_flight_task_state_at_the_repository_boundary(
    tmp_path: Path,
) -> None:
    with ProjectRepository.create(
        tmp_path / "BusyVersion",
        "BusyVersion",
    ) as repository:
        project = repository.projects.get_project()
        version = repository.records.create_project_version("任务前")
        task = TaskRepository(repository).create(
            Task(
                project_id=project.id,
                command=AnalyzeDownloadCommand(url="test://busy-version"),
            )
        )

        with pytest.raises(RuntimeError, match="仍有未完成任务"):
            repository.records.create_project_version("不一致")
        with pytest.raises(RuntimeError, match="仍有未完成任务"):
            repository.records.restore_project_version(version.id)

        assert TaskRepository(repository).get(task.id).status == TaskStatus.PENDING
        assert [item.id for item in repository.records.list_project_versions()] == [version.id]


def test_version_nineteen_video_audio_is_migrated_to_linked_dynamic_tracks(
    tmp_path: Path,
) -> None:
    root = tmp_path / "MigratedV19"
    source = tmp_path / "linked.mp4"
    source.write_bytes(b"linked-av")
    with ProjectRepository.create(root, "MigratedV19") as repository:
        asset = repository.assets.import_external_asset(source, AssetKind.VIDEO)
        asset = repository.assets.update_asset(
            asset.model_copy(
                update={
                    "metadata": MediaMetadata(
                        duration_frames=100,
                        has_video=True,
                        has_audio=True,
                    )
                }
            )
        )
        sequence_id = repository.projects.get_project().main_sequence_id
        state = repository.timeline.load_timeline(sequence_id)
        video_track = Track(
            sequence_id=sequence_id,
            name="视频 1",
            kind=TrackKind.VIDEO,
            position=0,
        )
        state.tracks = [video_track]
        state.clips = [
            Clip(
                track_id=video_track.id,
                asset_id=asset.id,
                timeline_start=0,
                source_in=0,
                duration=100,
                media_kind=ClipMediaKind.VIDEO_ONLY,
            )
        ]
        repository.timeline.save_timeline(state)

    with closing(sqlite3.connect(root / "project.mfp")) as connection, connection:
        connection.execute("UPDATE schema_info SET version=19")

    with _open_writable(root) as repository:
        state = repository.timeline.load_timeline(repository.projects.get_project().main_sequence_id)
        migrated_video = next(track for track in state.tracks if track.kind == TrackKind.VIDEO)
        migrated_audio = next(track for track in state.tracks if track.kind == TrackKind.AUDIO)
        assert state.clips[0].media_kind == ClipMediaKind.LINKED_AV
        assert migrated_video.linked_audio_track_id == migrated_audio.id
        assert [track.position for track in state.tracks] == [0, 1]


def test_version_thirteen_project_migration_preserves_existing_profile(
    tmp_path: Path,
) -> None:
    root = tmp_path / "MigratedV13"
    with ProjectRepository.create(root, "MigratedV13"):
        pass
    with closing(sqlite3.connect(root / "project.mfp")) as connection, connection:
        connection.execute("ALTER TABLE sequence DROP COLUMN profile_confirmed")
        connection.execute("UPDATE schema_info SET version=13")

    with _open_writable(root) as repository:
        project = repository.projects.get_project()
        assert repository.sequences.get_sequence(project.main_sequence_id).profile_confirmed is True
        assert repository._fetchone("SELECT version FROM schema_info")["version"] == (PROJECT_SCHEMA_VERSION)


def test_version_fourteen_project_gains_persistent_subtitle_timing_overrides(
    tmp_path: Path,
) -> None:
    root = tmp_path / "MigratedV14"
    with ProjectRepository.create(root, "MigratedV14"):
        pass
    with closing(sqlite3.connect(root / "project.mfp")) as connection, connection:
        # Both v60 partial indexes depend on timing_overridden. Restore the
        # unconditional source index used before timing overrides existed.
        connection.execute("DROP INDEX idx_subtitle_placement_source")
        connection.execute("DROP INDEX idx_subtitle_placement_display_range")
        connection.execute(
            "CREATE UNIQUE INDEX idx_subtitle_placement_source "
            "ON subtitle_placement(track_id, segment_id, COALESCE(clip_id, ''))"
        )
        connection.execute("ALTER TABLE subtitle_placement DROP COLUMN timing_overridden")
        connection.execute("UPDATE schema_info SET version=14")

    with _open_writable(root) as repository:
        columns = {row["name"] for row in repository._fetchall("PRAGMA table_info(subtitle_placement)")}
        assert "timing_overridden" in columns
        indexes = {
            row["name"] for row in repository._fetchall("PRAGMA index_list(subtitle_placement)")
            if row["partial"]
        }
        assert {"idx_subtitle_placement_source", "idx_subtitle_placement_display_range"} <= indexes
        assert repository._fetchone("SELECT version FROM schema_info")["version"] == (PROJECT_SCHEMA_VERSION)


def test_version_fifteen_project_migrates_transcription_to_sequence_boundary(
    tmp_path: Path,
) -> None:
    root = tmp_path / "MigratedV15"
    with ProjectRepository.create(root, "MigratedV15") as repository:
        project = repository.projects.get_project()
        sequence_id = project.main_sequence_id

    task_id = "legacy-transcription-task"
    with closing(sqlite3.connect(root / "project.mfp")) as connection, connection:
        connection.execute("ALTER TABLE subtitle_document DROP COLUMN sequence_id")
        connection.execute(
            """INSERT INTO task(
                    id, project_id, sequence_id, command_json, status, progress_json,
                    input_asset_ids_json, artifacts_json,
                    execution_trace_json, error, revision, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                task_id,
                project.id,
                sequence_id,
                json.dumps(
                    {
                        "command_type": "transcribe_region",
                        "asset_id": "legacy-asset",
                        "start_frame": 12,
                        "end_frame": 48,
                    }
                ),
                "completed",
                json.dumps(
                    {
                        "mode": "determinate",
                        "message_code": "completed",
                        "completed": 1,
                        "total": 1,
                        "unit": "task",
                    }
                ),
                "[]",
                "[]",
                "[]",
                None,
                0,
                1,
                1,
            ),
        )
        connection.execute("UPDATE schema_info SET version=15")

    with _open_writable(root) as repository:
        columns = {row["name"] for row in repository._fetchall("PRAGMA table_info(subtitle_document)")}
        task = TaskRepository(repository).get(task_id)

        assert "sequence_id" in columns
        assert isinstance(task.command, TranscribeSequenceCommand)
        assert task.command.sequence_id == sequence_id
        assert repository._fetchone("SELECT version FROM schema_info")["version"] == (PROJECT_SCHEMA_VERSION)


def test_second_writer_falls_back_to_read_only(tmp_path: Path) -> None:
    root = tmp_path / "Locked"
    first = ProjectRepository.create(root, "Locked")
    try:
        second = _open_writable(root)
        try:
            assert second.read_only is True
            with pytest.raises(PermissionError, match="read-only"):
                second.sequences.create_short_sequence("Short")
        finally:
            second.close()
    finally:
        first.close()


def test_version_sixteen_project_gains_web_tables_and_content_revision(tmp_path: Path) -> None:
    root = tmp_path / "MigratedV16"
    with ProjectRepository.create(root, "MigratedV16"):
        pass
    with closing(sqlite3.connect(root / "project.mfp")) as connection, connection:
        connection.execute("DROP TABLE web_clip_state")
        connection.execute("DROP TABLE web_asset")
        connection.execute("ALTER TABLE project DROP COLUMN content_revision")
        connection.execute("UPDATE schema_info SET version=16")

    with _open_writable(root) as repository:
        project_columns = {row["name"] for row in repository._fetchall("PRAGMA table_info(project)")}
        tables = {
            row["name"] for row in repository._fetchall("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert "content_revision" in project_columns
        assert {"web_asset", "web_clip_state"} <= tables
        assert repository.content_revision() == 0


def test_project_lock_prevents_a_second_writable_repository(tmp_path: Path) -> None:
    root = tmp_path / "Single Writer"
    owner = ProjectRepository.create(root, "Single Writer")
    second = _open_writable(root)
    try:
        assert second.read_only is True
        assert second.owns_project_lock is False
        with pytest.raises(PermissionError, match="read-only"):
            second.sequences.create_short_sequence("Forbidden second writer")
        owner.sequences.create_short_sequence("Owned write")
        assert owner.content_revision() == 1
    finally:
        second.close()
        owner.close()


def test_version_ten_project_gains_recoverable_sequence_archiving(tmp_path: Path) -> None:
    root = tmp_path / "MigratedV10"
    with ProjectRepository.create(root, "MigratedV10"):
        pass
    with closing(sqlite3.connect(root / "project.mfp")) as connection, connection:
        connection.execute("ALTER TABLE sequence DROP COLUMN archived")
        connection.execute("UPDATE schema_info SET version=10")

    with _open_writable(root) as repository:
        columns = {row["name"] for row in repository._fetchall("PRAGMA table_info(sequence)")}
        assert "archived" in columns
        assert repository._fetchone("SELECT version FROM schema_info")["version"] == PROJECT_SCHEMA_VERSION


def test_version_twenty_three_project_gains_primary_dialogue_and_source_transcript_cache(
    tmp_path: Path,
) -> None:
    root = tmp_path / "MigratedV23"
    subtitle_path = tmp_path / "legacy-transcript.srt"
    subtitle_path.write_text(
        "1\n00:00:00,000 --> 00:00:01,000\nLegacy transcript\n",
        encoding="utf-8",
    )
    with ProjectRepository.create(root, "MigratedV23") as repository:
        project = repository.projects.get_project()
        editor = TimelineEditor(repository, project.main_sequence_id)
        audio_track = editor.add_track(TrackKind.AUDIO)
        subtitle_asset = repository.assets.import_external_asset(
            subtitle_path,
            AssetKind.SUBTITLE,
        )
        document = SubtitleDocument(
            project_id=project.id,
            asset_id=subtitle_asset.id,
            sequence_id=project.main_sequence_id,
            language="en",
            purpose="sequence_transcript",
        )
        repository.subtitles.create_subtitle_document(
            document,
            [
                SubtitleSegment(
                    document_id=document.id,
                    start_frame=0,
                    end_frame=30,
                    text="Legacy transcript",
                )
            ],
        )

    with closing(sqlite3.connect(root / "project.mfp")) as connection, connection:
        connection.execute("DROP INDEX idx_track_primary_dialogue")
        connection.execute("DROP TABLE asset_transcript")
        connection.execute("ALTER TABLE track DROP COLUMN primary_dialogue")
        connection.execute("ALTER TABLE subtitle_document DROP COLUMN purpose")
        connection.execute("UPDATE schema_info SET version=23")

    with _open_writable(root) as repository:
        migrated_track = next(
            track
            for track in repository.timeline.load_timeline(
                repository.projects.get_project().main_sequence_id
            ).tracks
            if track.id == audio_track.id
        )
        migrated_document = repository.subtitles.get_subtitle_document(document.id)
        tables = {
            row["name"] for row in repository._fetchall("SELECT name FROM sqlite_master WHERE type='table'")
        }

        assert migrated_track.primary_dialogue is True
        assert migrated_document.purpose == "sequence_transcript"
        assert "asset_transcript" in tables
        assert repository._fetchone("SELECT version FROM schema_info")["version"] == PROJECT_SCHEMA_VERSION


def test_version_one_project_is_migrated_to_persisted_workflows(tmp_path: Path) -> None:
    root = tmp_path / "Migrated"
    with ProjectRepository.create(root, "Migrated"):
        pass
    database = root / "project.mfp"
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute("DROP TABLE workflow_run")
        connection.execute("UPDATE schema_info SET version=1")
        connection.execute("UPDATE project SET workflow_auto_continue=0")

    with _open_writable(root) as repository:
        assert repository.projects.get_project().workflow_auto_continue is None
        assert repository.projects.list_workflow_runs() == []
        version = repository._fetchone("SELECT version FROM schema_info")
        assert version["version"] == PROJECT_SCHEMA_VERSION


def test_version_three_project_gains_timeline_annotations_and_export_settings(tmp_path: Path) -> None:
    root = tmp_path / "MigratedV3"
    with ProjectRepository.create(root, "MigratedV3"):
        pass
    database = root / "project.mfp"
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute("DROP TABLE sequence_export_setting")
        connection.execute("DROP TABLE timeline_range")
        connection.execute("DROP TABLE timeline_marker")
        connection.execute("UPDATE schema_info SET version=3")

    with _open_writable(root) as repository:
        project = repository.projects.get_project()
        assert repository.timeline.list_timeline_markers(project.main_sequence_id) == []
        assert repository.timeline.list_timeline_ranges(project.main_sequence_id) == []
        assert repository._fetchone("SELECT version FROM schema_info")["version"] == PROJECT_SCHEMA_VERSION


def test_version_five_project_gains_persisted_highlight_workspace_fields(
    tmp_path: Path,
) -> None:
    root = tmp_path / "MigratedV5"
    with ProjectRepository.create(root, "MigratedV5"):
        pass
    database = root / "project.mfp"
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute("DROP TABLE highlight_candidate")
        connection.execute(
            """CREATE TABLE highlight_candidate (
                id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL,
                asset_id TEXT NOT NULL,
                start_frame INTEGER NOT NULL,
                end_frame INTEGER NOT NULL,
                title TEXT NOT NULL,
                reason TEXT NOT NULL,
                score REAL NOT NULL
            )"""
        )
        connection.execute("UPDATE schema_info SET version=5")

    with _open_writable(root) as repository:
        columns = {row["name"] for row in repository._fetchall("PRAGMA table_info(highlight_candidate)")}
        assert {"document_id", "sequence_id", "selected"} <= columns
        assert repository._fetchone("SELECT version FROM schema_info")["version"] == PROJECT_SCHEMA_VERSION


def test_version_six_project_recovers_subtitle_media_relationship_and_clip_following(
    tmp_path: Path,
) -> None:
    root = tmp_path / "MigratedV6"
    video_path = tmp_path / "interview.mp4"
    subtitle_path = tmp_path / "interview.en.srt"
    video_path.write_bytes(b"video")
    subtitle_path.write_text(
        "1\n00:00:00,000 --> 00:00:01,000\nHello\n",
        encoding="utf-8",
    )
    with ProjectRepository.create(root, "MigratedV6") as repository:
        video = repository.assets.import_external_asset(video_path, AssetKind.VIDEO)
        subtitle = repository.assets.import_external_asset(subtitle_path, AssetKind.SUBTITLE)
        project = repository.projects.get_project()
        state = repository.timeline.load_timeline(project.main_sequence_id)
        video_track = Track(
            sequence_id=project.main_sequence_id,
            name="视频 1",
            kind=TrackKind.VIDEO,
            position=0,
        )
        subtitle_track = Track(
            sequence_id=project.main_sequence_id,
            name="字幕 1",
            kind=TrackKind.SUBTITLE,
            position=1,
        )
        state.tracks = [video_track, subtitle_track]
        clip = Clip(
            track_id=video_track.id,
            asset_id=video.id,
            timeline_start=0,
            source_in=0,
            duration=90,
            media_kind=ClipMediaKind.VIDEO_ONLY,
        )
        state.clips.append(clip)
        repository.timeline.save_timeline(state)
        document = SubtitleDocument(
            project_id=project.id,
            asset_id=subtitle.id,
            language="en",
        )
        segment = SubtitleSegment(
            document_id=document.id,
            start_frame=0,
            end_frame=30,
            text="Hello",
        )
        repository.subtitles.create_subtitle_document(document, [segment])
        repository.subtitles.place_subtitle_document(document.id, subtitle_track.id, follow_clips=False)

    with closing(sqlite3.connect(root / "project.mfp")) as connection, connection:
        connection.execute("ALTER TABLE subtitle_document DROP COLUMN media_asset_id")
        connection.execute("UPDATE schema_info SET version=6")

    with _open_writable(root) as repository:
        migrated = repository.subtitles.get_subtitle_document(document.id)
        assert migrated.asset_id == subtitle.id
        assert migrated.media_asset_id == video.id
        assert [item.id for item in repository.subtitles.list_subtitle_documents(video.id)] == [document.id]
        placement = repository.subtitles.list_subtitle_placements(subtitle_track.id)[0]
        assert placement.clip_id == clip.id
        assert repository._fetchone("SELECT version FROM schema_info")["version"] == PROJECT_SCHEMA_VERSION


def test_version_eight_project_migrates_download_tasks_and_workflows_to_requests(
    tmp_path: Path,
) -> None:
    root = tmp_path / "MigratedV8Downloads"
    with ProjectRepository.create(root, "MigratedV8Downloads") as repository:
        project = repository.projects.get_project()
        sequence_id = project.main_sequence_id
    workflow_id = "download-workflow"
    task_id = "download-task"
    parameters = {
        "url": "https://x.com/outer/status/123",
        "resolution": "1080p",
        "playlist_items": "1,3",
        "download_subtitles": True,
        "subtitle_languages": ["en", "zh"],
        "codec": "avc",
        "filename": "Quoted videos",
        "workflow_run_id": workflow_id,
        "workflow_stage": "download",
    }
    with closing(sqlite3.connect(root / "project.mfp")) as connection, connection:
        connection.execute("DROP TABLE task")
        connection.execute(
            """CREATE TABLE task (
                id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL REFERENCES project(id) ON DELETE CASCADE,
                sequence_id TEXT REFERENCES sequence(id) ON DELETE SET NULL,
                kind TEXT NOT NULL,
                status TEXT NOT NULL,
                name TEXT NOT NULL,
                progress REAL NOT NULL,
                message_code TEXT NOT NULL,
                input_asset_ids_json TEXT NOT NULL,
                parameters_json TEXT NOT NULL,
                artifacts_json TEXT NOT NULL,
                execution_trace_json TEXT NOT NULL DEFAULT '[]',
                error TEXT,
                revision INTEGER NOT NULL DEFAULT 0,
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            )"""
        )
        connection.execute(
            """INSERT INTO task(
                id, project_id, sequence_id, kind, status, name, progress,
                message_code, input_asset_ids_json, parameters_json, artifacts_json,
                execution_trace_json, error, revision, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                task_id,
                project.id,
                sequence_id,
                "download",
                "paused",
                "下载引用视频",
                0.0,
                "paused",
                "[]",
                json.dumps(parameters, ensure_ascii=False),
                "[]",
                "[]",
                None,
                0,
                1,
                1,
            ),
        )
        connection.execute(
            """INSERT INTO workflow_run(
                id, project_id, sequence_id, asset_ids_json, stage, status,
                auto_continue, payload_json, message_code, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                workflow_id,
                project.id,
                sequence_id,
                "[]",
                "download",
                "running",
                0,
                json.dumps({**parameters, "task_ids": [task_id]}, ensure_ascii=False),
                "workflow_download_running",
                1,
                1,
            ),
        )
        connection.execute("UPDATE schema_info SET version=8")

    with _open_writable(root) as repository:
        assert repository._fetchone("SELECT version FROM schema_info")["version"] == PROJECT_SCHEMA_VERSION
        tasks = TaskRepository(repository).list()
        assert all(isinstance(task.command, DownloadMediaCommand) for task in tasks)
        requests = [task.command.request for task in tasks]
        workflow = repository.projects.get_workflow_run(workflow_id)

        assert [request.entry.selector for request in requests] == [1, 3]
        assert all(task.command.workflow.run_id == workflow_id for task in tasks)
        assert [value.entry.selector for value in workflow.payload.requests] == [
            1,
            3,
        ]
        assert len(workflow.payload.task_ids) == 2


def test_timeline_annotations_and_sequence_export_preset_round_trip(tmp_path: Path) -> None:
    root = tmp_path / "Annotations"
    with ProjectRepository.create(root, "Annotations") as repository:
        sequence_id = repository.projects.get_project().main_sequence_id
        state = repository.timeline.load_timeline(sequence_id)
        state.markers.append(TimelineMarker(sequence_id=sequence_id, frame=42, name="重点"))
        state.ranges.append(TimelineRange(sequence_id=sequence_id, start_frame=30, end_frame=90, name="候选"))
        repository.timeline.save_timeline(state)
        preset = ExportPreset(
            name="社交平台",
            format=ExportFormat.H264,
            container="mp4",
            encoder_policy={"mode": "software"},
            audio_codec="aac",
            pixel_format="yuv420p",
        )
        repository.sequences.save_sequence_export_preset(sequence_id, preset)

    with ProjectRepository.open(root) as reopened:
        sequence = reopened.sequences.get_sequence(reopened.projects.get_project().main_sequence_id)
        state = reopened.timeline.load_timeline(sequence.id)
        assert [(item.frame, item.name) for item in state.markers] == [(42, "重点")]
        assert [(item.start_frame, item.end_frame) for item in state.ranges] == [(30, 90)]
        assert sequence.export_preset == preset


def test_v39_encoder_policy_migration_updates_named_version_snapshots(
    tmp_path: Path,
) -> None:
    root = tmp_path / "Portable encoder snapshot migration"
    preset = ExportPreset(
        name="Legacy NVENC",
        format=ExportFormat.H264,
        container="mp4",
        encoder_policy={"mode": "software"},
        audio_codec="aac",
        pixel_format="yuv420p",
    )
    with ProjectRepository.create(root, "Portable encoder snapshot migration") as repository:
        sequence_id = repository.projects.get_project().main_sequence_id
        repository.sequences.save_sequence_export_preset(sequence_id, preset)
        version = repository.records.create_project_version("Before portable policy")

    snapshot_path = root / version.snapshot_path

    def downgrade_database(path: Path) -> None:
        with closing(sqlite3.connect(path)) as connection, connection:
            stored = json.loads(
                connection.execute(
                    "SELECT preset_json FROM sequence_export_setting WHERE sequence_id=?",
                    (sequence_id,),
                ).fetchone()[0]
            )
            stored.pop("encoder_policy")
            stored["video_codec"] = "h264_nvenc"
            connection.execute(
                "UPDATE sequence_export_setting SET preset_json=? WHERE sequence_id=?",
                (json.dumps(stored), sequence_id),
            )
            project_id = connection.execute("SELECT id FROM project").fetchone()[0]
            connection.execute(
                """INSERT INTO task_event(
                       project_id, task_id, task_revision, event_type,
                       payload_json, created_at
                   ) VALUES (?, ?, ?, ?, ?, ?)""",
                (
                    project_id,
                    "legacy-export-task",
                    1,
                    "completed",
                    json.dumps({"preset": stored}),
                    1,
                ),
            )
            connection.execute("UPDATE schema_info SET version=39 WHERE component='project'")

    downgrade_database(snapshot_path)
    downgrade_database(root / "project.mfp")
    with closing(sqlite3.connect(root / "project.mfp")) as connection, connection:
        connection.execute(
            "UPDATE project_version SET sha256=? WHERE id=?",
            (sha256_file(snapshot_path), version.id),
        )

    with _open_writable(root) as repository:
        migrated = repository.sequences.get_sequence(sequence_id).export_preset
        assert migrated is not None
        assert migrated.encoder_policy is not None
        assert migrated.encoder_policy.mode == "prefer_hardware"
        assert migrated.encoder_policy.vendor == "nvidia"
        migrated_event = json.loads(
            repository._fetchone(
                "SELECT payload_json FROM task_event WHERE task_id=?",
                ("legacy-export-task",),
            )["payload_json"]
        )
        assert migrated_event["preset"]["encoder_policy"] == {
            "mode": "prefer_hardware",
            "vendor": "nvidia",
        }
        migrated_version = repository.records.list_project_versions()[0]
        assert migrated_version.sha256 == sha256_file(snapshot_path)
        repository.records.restore_project_version(version.id)
        restored = repository.sequences.get_sequence(sequence_id).export_preset
        assert restored is not None
        assert restored.encoder_policy is not None
        assert restored.encoder_policy.mode == "prefer_hardware"
        assert restored.encoder_policy.vendor == "nvidia"

    archived = list((root / "generated" / "versions" / "archive").glob(f"pre-v40-{version.id}-*.mfp"))
    assert len(archived) == 1
    with closing(sqlite3.connect(archived[0])) as connection:
        assert (
            connection.execute("SELECT version FROM schema_info WHERE component='project'").fetchone()[0]
            == 39
        )


def test_v41_interim_encoder_policy_is_removed_from_every_persisted_snapshot(
    tmp_path: Path,
) -> None:
    root = tmp_path / "Interim encoder policy migration"
    preset = ExportPreset(
        name="Portable policy",
        format=ExportFormat.H264,
        container="mp4",
        encoder_policy={"mode": "software"},
        audio_codec="aac",
        pixel_format="yuv420p",
    )
    with ProjectRepository.create(root, "Interim encoder policy migration") as repository:
        sequence_id = repository.projects.get_project().main_sequence_id
        repository.sequences.save_sequence_export_preset(sequence_id, preset)
        task = TaskRepository(repository).create(
            Task(
                project_id=repository.projects.get_project().id,
                idempotency_key="automation:interim-policy:test",
                command=AnalyzeDownloadCommand(url="test://idempotency-epoch"),
                status=TaskStatus.COMPLETED,
            )
        )
        version = repository.records.create_project_version("Interim policy")

    snapshot_path = root / version.snapshot_path

    def downgrade_database(path: Path) -> None:
        with closing(sqlite3.connect(path)) as connection, connection:
            stored = json.loads(
                connection.execute(
                    "SELECT preset_json FROM sequence_export_setting WHERE sequence_id=?",
                    (sequence_id,),
                ).fetchone()[0]
            )
            stored.pop("encoder_policy")
            stored["video_encoder"] = {
                "mode": "hardware_preferred",
                "backend": "nvenc",
            }
            encoded = json.dumps(stored)
            connection.execute(
                "UPDATE sequence_export_setting SET preset_json=? WHERE sequence_id=?",
                (encoded, sequence_id),
            )
            connection.execute(
                "INSERT INTO automation_request("
                "request_id, operation, input_hash, result_json, state, created_at"
                ") "
                "VALUES(?, ?, ?, ?, ?, ?)",
                ("interim-policy", "test", "hash", encoded, "completed", 1),
            )
            connection.execute("UPDATE schema_info SET version=41 WHERE component='project'")

    downgrade_database(snapshot_path)
    downgrade_database(root / "project.mfp")
    with closing(sqlite3.connect(root / "project.mfp")) as connection, connection:
        connection.execute(
            "UPDATE project_version SET sha256=? WHERE id=?",
            (sha256_file(snapshot_path), version.id),
        )

    with _open_writable(root) as repository:
        migrated = repository.sequences.get_sequence(sequence_id).export_preset
        assert migrated is not None and migrated.encoder_policy is not None
        assert migrated.encoder_policy.mode == "prefer_hardware"
        assert migrated.encoder_policy.vendor == "nvidia"
        stored_result = repository.operations.result(
            "pre-v44:interim-policy",
            "test",
            "hash",
        )
        assert stored_result is not None
        assert stored_result["encoder_policy"] == {
            "mode": "prefer_hardware",
            "vendor": "nvidia",
        }
        assert "video_encoder" not in stored_result
        assert TaskRepository(repository).get(task.id).idempotency_key == (
            "pre-v44:automation:interim-policy:test"
        )
        repository.records.restore_project_version(version.id)
        restored = repository.sequences.get_sequence(sequence_id).export_preset
        assert restored is not None and restored.encoder_policy is not None
        assert restored.encoder_policy.vendor == "nvidia"

    archived = list((root / "generated" / "versions" / "archive").glob(f"pre-v42-{version.id}-*.mfp"))
    assert len(archived) == 1
    with closing(sqlite3.connect(archived[0])) as connection:
        assert (
            connection.execute("SELECT version FROM schema_info WHERE component='project'").fetchone()[0]
            == 41
        )


def test_version_nine_export_range_migrates_to_sequence_in_out(tmp_path: Path) -> None:
    root = tmp_path / "MigratedV9InOut"
    source = tmp_path / "source.mp4"
    source.write_bytes(b"media")
    with ProjectRepository.create(root, "MigratedV9InOut") as repository:
        asset = repository.assets.import_external_asset(source, AssetKind.VIDEO)
        sequence_id = repository.projects.get_project().main_sequence_id
        state = repository.timeline.load_timeline(sequence_id)
        video_track = Track(
            sequence_id=sequence_id,
            name="视频 1",
            kind=TrackKind.VIDEO,
            position=0,
        )
        state.tracks = [video_track]
        state.clips.append(
            Clip(
                track_id=video_track.id,
                asset_id=asset.id,
                timeline_start=0,
                source_in=0,
                duration=100,
                media_kind=ClipMediaKind.VIDEO_ONLY,
            )
        )
        repository.timeline.save_timeline(state)
        preset = ExportPreset(
            name="Legacy range",
            format=ExportFormat.H264,
            container="mp4",
            encoder_policy={"mode": "software"},
            audio_codec="aac",
            pixel_format="yuv420p",
        )
        repository.sequences.save_sequence_export_preset(sequence_id, preset)

    with closing(sqlite3.connect(root / "project.mfp")) as connection, connection:
        stored = json.loads(
            connection.execute(
                "SELECT preset_json FROM sequence_export_setting WHERE sequence_id=?",
                (sequence_id,),
            ).fetchone()[0]
        )
        stored["trim"] = {
            "start_frame": 5,
            "end_frame": 90,
            "auto_trim_silence": False,
            "auto_trim_leading_black": True,
        }
        connection.execute(
            "UPDATE sequence_export_setting SET preset_json=? WHERE sequence_id=?",
            (json.dumps(stored), sequence_id),
        )
        connection.execute("UPDATE schema_info SET version=9")

    with _open_writable(root) as repository:
        migrated = repository.sequences.get_sequence(sequence_id)
        assert migrated.in_out == SequenceInOut(in_frame=5, out_frame=90)
        assert migrated.export_preset == preset
        persisted = json.loads(
            repository._fetchone(
                "SELECT preset_json FROM sequence_export_setting WHERE sequence_id=?",
                (sequence_id,),
            )["preset_json"]
        )
        assert "trim" not in persisted
        assert repository._fetchone("SELECT version FROM schema_info")["version"] == PROJECT_SCHEMA_VERSION


def test_external_asset_keeps_absolute_path_and_fingerprint(tmp_path: Path) -> None:
    source = tmp_path / "source.mp4"
    source.write_bytes(b"real-media-fixture")
    with ProjectRepository.create(tmp_path / "Project", "Project") as repository:
        asset = repository.assets.import_external_asset(source, AssetKind.VIDEO)
        reloaded = repository.assets.get_asset(asset.id)

        assert Path(reloaded.path).is_absolute()
        assert repository.assets.resolve_asset_path(reloaded) == source.resolve()
        assert reloaded.fingerprint is not None
        assert fingerprint_matches(source, reloaded.fingerprint)


def test_asset_bins_persist_hierarchy_casefold_uniqueness_and_membership(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source.mp4"
    source.write_bytes(b"real-media-fixture")
    root = tmp_path / "Asset Bins"
    with ProjectRepository.create(root, "Asset Bins") as repository:
        parent = repository.assets.create_asset_bin("Scenes")
        child = repository.assets.create_asset_bin("Street", parent.id)
        sibling = repository.assets.create_asset_bin("People")
        asset = repository.assets.import_external_asset(source, AssetKind.VIDEO)
        moved = repository.assets.move_assets_to_bin([asset.id, asset.id], child.id)

        assert [item.id for item in repository.assets.list_asset_bins()] == [
            parent.id,
            child.id,
            sibling.id,
        ]
        assert [item.id for item in moved] == [asset.id]
        assert repository.assets.get_asset(asset.id).bin_id == child.id
        with pytest.raises(ValueError, match="重复名称"):
            repository.assets.create_asset_bin("scenes")
        with pytest.raises(KeyError):
            repository.assets.move_assets_to_bin([asset.id], "missing-bin")

    with _open_writable(root) as reopened:
        bins = reopened.assets.list_asset_bins()
        assert [(item.name, item.parent_id) for item in bins] == [
            ("Scenes", None),
            ("Street", bins[0].id),
            ("People", None),
        ]
        reloaded = reopened.assets.list_assets()[0]
        assert reloaded.bin_id == bins[1].id
        [unfiled] = reopened.assets.move_assets_to_bin([reloaded.id], None)
        assert unfiled.bin_id is None


def test_timeline_round_trip_persists_actual_asset_reference(tmp_path: Path) -> None:
    source = tmp_path / "clip.mp4"
    source.write_bytes(b"fixture")
    root = tmp_path / "Project"
    with ProjectRepository.create(root, "Project") as repository:
        asset = repository.assets.import_external_asset(source, AssetKind.VIDEO)
        project = repository.projects.get_project()
        state = repository.timeline.load_timeline(project.main_sequence_id)
        video_track = Track(
            sequence_id=project.main_sequence_id,
            name="视频 1",
            kind=TrackKind.VIDEO,
            position=0,
        )
        state.tracks = [video_track]
        state.clips.append(
            Clip(
                track_id=video_track.id,
                asset_id=asset.id,
                timeline_start=0,
                source_in=0,
                duration=120,
                media_kind=ClipMediaKind.VIDEO_ONLY,
            )
        )
        repository.timeline.save_timeline(state)

    with ProjectRepository.open(root) as reopened:
        state = reopened.timeline.load_timeline(reopened.projects.get_project().main_sequence_id)
        assert len(state.clips) == 1
        assert state.clips[0].asset_id == reopened.assets.list_assets()[0].id


def test_managed_asset_cannot_escape_project(tmp_path: Path) -> None:
    from mediaflow.domain.enums import AssetOrigin
    from mediaflow.domain.project import Asset

    outside = tmp_path / "outside.mp4"
    outside.write_bytes(b"fixture")
    with ProjectRepository.create(tmp_path / "Project", "Project") as repository:
        project = repository.projects.get_project()
        with pytest.raises(ValueError, match="inside the project"):
            repository.assets.add_asset(
                Asset(
                    project_id=project.id,
                    name=outside.name,
                    kind=AssetKind.VIDEO,
                    origin=AssetOrigin.DOWNLOAD,
                    path=str(outside),
                    managed=True,
                )
            )


def test_changed_source_invalidates_derived_media(tmp_path: Path) -> None:
    source = tmp_path / "source.mp4"
    source.write_bytes(b"version-one")
    with ProjectRepository.create(tmp_path / "Project", "Project") as repository:
        asset = repository.assets.import_external_asset(source, AssetKind.VIDEO)
        proxy = repository.project_dir / "proxies" / "proxy.mp4"
        sdr_proxy = repository.project_dir / "proxies" / "proxy-sdr.mp4"
        waveform = repository.project_dir / "cache" / "waveform.json"
        proxy.write_bytes(b"proxy")
        sdr_proxy.write_bytes(b"sdr-proxy")
        waveform.write_text("{}", encoding="utf-8")
        asset = repository.assets.update_asset(
            asset.model_copy(
                update={
                    "proxy_path": str(proxy),
                    "sdr_preview_proxy_path": str(sdr_proxy),
                    "waveform_path": str(waveform),
                }
            )
        )

        source.write_bytes(b"version-two-is-different")
        refreshed = repository.assets.refresh_asset_status(asset.id)

        assert refreshed.proxy_path is None
        assert refreshed.sdr_preview_proxy_path is None
        assert refreshed.waveform_path is None
        assert refreshed.fingerprint is not None
        assert refreshed.fingerprint.edge_sha256 != asset.fingerprint.edge_sha256


def test_current_source_invalidates_legacy_waveform_without_deleting_it(tmp_path: Path) -> None:
    source = tmp_path / "source.mp4"
    source.write_bytes(b"unchanged-source")
    with ProjectRepository.create(tmp_path / "Project", "Project") as repository:
        asset = repository.assets.import_external_asset(source, AssetKind.VIDEO)
        legacy_waveform = repository.project_dir / "cache" / "waveforms" / "legacy.json"
        legacy_waveform.parent.mkdir(parents=True)
        legacy_waveform.write_text('{"version": 2, "levels": {}}', encoding="utf-8")
        asset = repository.assets.set_asset_waveform_path(
            asset.id,
            expected_fingerprint=asset.fingerprint,
            waveform_path=legacy_waveform,
        )

        refreshed = repository.assets.refresh_asset_status(asset.id)

        assert refreshed.waveform_path is None
        assert legacy_waveform.is_file()


def test_derived_media_updates_merge_and_reject_stale_source_results(tmp_path: Path) -> None:
    source = tmp_path / "source.mp4"
    source.write_bytes(b"version-one")
    with ProjectRepository.create(tmp_path / "Project", "Project") as repository:
        imported = repository.assets.import_external_asset(source, AssetKind.VIDEO)
        proxy = repository.project_dir / "proxies" / "proxy.mp4"
        waveform = repository.project_dir / "cache" / "waveform.json"

        repository.assets.set_asset_waveform_path(
            imported.id,
            expected_fingerprint=imported.fingerprint,
            waveform_path=waveform,
        )
        merged = repository.assets.set_asset_proxy_paths(
            imported.id,
            expected_fingerprint=imported.fingerprint,
            proxy_path=proxy,
            sdr_preview_proxy_path=None,
        )

        assert merged.proxy_path
        assert merged.waveform_path

        source.write_bytes(b"version-two-is-different")
        repository.assets.refresh_asset_status(imported.id)
        with pytest.raises(RuntimeError, match="发生了变化"):
            repository.assets.set_asset_waveform_path(
                imported.id,
                expected_fingerprint=imported.fingerprint,
                waveform_path=waveform,
            )
        current = repository.assets.get_asset(imported.id)
        assert current.proxy_path is None
        assert current.waveform_path is None


def test_relink_requires_matching_content_or_explicit_confirmation(tmp_path: Path) -> None:
    source = tmp_path / "source.mp4"
    replacement = tmp_path / "replacement.mp4"
    source.write_bytes(b"original")
    replacement.write_bytes(b"different")
    with ProjectRepository.create(tmp_path / "Project", "Project") as repository:
        asset = repository.assets.import_external_asset(source, AssetKind.VIDEO)
        source.unlink()
        assert repository.assets.refresh_asset_status(asset.id).status.value == "offline"

        with pytest.raises(ValueError, match="does not match"):
            repository.assets.relink_asset(asset.id, replacement)
        relinked = repository.assets.relink_asset(asset.id, replacement, allow_different_content=True)
        assert repository.assets.resolve_asset_path(relinked) == replacement.resolve()


def test_batch_relink_only_uses_exact_fingerprint_matches(tmp_path: Path) -> None:
    source_a = tmp_path / "source-a.mp4"
    source_b = tmp_path / "source-b.mp4"
    source_a.write_bytes(b"same-content")
    source_b.write_bytes(b"other-content")
    search_root = tmp_path / "relocated"
    search_root.mkdir()
    exact_match = search_root / "nested" / "source-a.mp4"
    exact_match.parent.mkdir()
    hidden_elsewhere = tmp_path / "outside-search.mp4"

    with ProjectRepository.create(tmp_path / "Project", "Project") as repository:
        asset_a = repository.assets.import_external_asset(source_a, AssetKind.VIDEO)
        asset_b = repository.assets.import_external_asset(source_b, AssetKind.VIDEO)
        source_a.replace(exact_match)
        source_b.replace(hidden_elsewhere)
        repository.assets.refresh_asset_status(asset_a.id)
        repository.assets.refresh_asset_status(asset_b.id)

        relinked, unresolved = AssetService(
            repository,
            probe=None,
            fingerprint_file=fingerprint_file,
        ).relink_offline_from_directory(search_root)
        assert [asset.id for asset in relinked] == [asset_a.id]
        assert [asset.id for asset in unresolved] == [asset_b.id]
        assert repository.assets.resolve_asset_path(relinked[0]) == exact_match.resolve()


def test_stale_timeline_snapshot_is_rejected_without_losing_committed_changes(
    tmp_path: Path,
) -> None:
    with ProjectRepository.create(tmp_path / "Project", "Project") as repository:
        sequence_id = repository.projects.get_project().main_sequence_id
        first = repository.timeline.load_timeline(sequence_id)
        stale = repository.timeline.load_timeline(sequence_id)
        first.markers.append(TimelineMarker(sequence_id=sequence_id, frame=10, name="producer-a"))
        repository.timeline.save_timeline(first)

        stale.markers.append(TimelineMarker(sequence_id=sequence_id, frame=20, name="producer-b"))
        with pytest.raises(TimelineRevisionConflict):
            repository.timeline.save_timeline(stale)

        persisted = repository.timeline.load_timeline(sequence_id)
        assert [(item.frame, item.name) for item in persisted.markers] == [(10, "producer-a")]
        assert persisted.sequence.timeline_revision == 1


def test_importing_the_same_external_file_reuses_the_persisted_asset(tmp_path: Path) -> None:
    source = tmp_path / "same-source.mp4"
    source.write_bytes(b"same external media")
    with ProjectRepository.create(tmp_path / "Project", "Project") as repository:
        first = repository.assets.import_external_asset(source, AssetKind.VIDEO)
        second = repository.assets.import_external_asset(source, AssetKind.VIDEO)

        assert second.id == first.id
        assert [asset.id for asset in repository.assets.list_assets()] == [first.id]
