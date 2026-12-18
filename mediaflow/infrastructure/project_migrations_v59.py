from __future__ import annotations

import sqlite3

from .project_snapshot_migration import migrate_version_snapshots


def migrate_v58_to_v59(workspace) -> None:
    with workspace.transaction() as connection:
        migrate_version_snapshots(
            workspace,
            connection,
            source_version=58,
            target_version=59,
            migrate_database=_add_cut_comparison,
        )
        _add_cut_comparison(connection)
        connection.execute("UPDATE schema_info SET version=59 WHERE component='project'")


def _add_cut_comparison(connection: sqlite3.Connection) -> None:
    columns = {str(row[1]) for row in connection.execute("PRAGMA table_info(sequence)")}
    if "cut_comparison_json" not in columns:
        connection.execute("ALTER TABLE sequence ADD COLUMN cut_comparison_json TEXT")
