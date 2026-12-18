from __future__ import annotations

import sqlite3

from .project_snapshot_migration import migrate_version_snapshots


def migrate_v59_to_v60(workspace) -> None:
    with workspace.transaction() as connection:
        migrate_version_snapshots(
            workspace, connection, source_version=59, target_version=60,
            migrate_database=_allow_display_parts,
        )
        _allow_display_parts(connection)
        connection.execute("UPDATE schema_info SET version=60 WHERE component='project'")


def _allow_display_parts(connection: sqlite3.Connection) -> None:
    connection.execute("DROP INDEX IF EXISTS idx_subtitle_placement_source")
    connection.execute(
        "CREATE UNIQUE INDEX idx_subtitle_placement_source "
        "ON subtitle_placement(track_id, segment_id, COALESCE(clip_id, '')) WHERE timing_overridden=0"
    )
    connection.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_subtitle_placement_display_range "
        "ON subtitle_placement(track_id, segment_id, COALESCE(clip_id, ''), start_frame, end_frame) "
        "WHERE timing_overridden=1"
    )
