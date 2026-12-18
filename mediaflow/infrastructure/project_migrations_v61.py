from __future__ import annotations

import json
import sqlite3

from .export_preset_migration import upgrade_export_presets
from .project_snapshot_migration import migrate_version_snapshots


def migrate_v60_to_v61(workspace) -> None:
    with workspace.transaction() as connection:
        migrate_version_snapshots(
            workspace,
            connection,
            source_version=60,
            target_version=61,
            migrate_database=_migrate_export_presets,
        )
        _migrate_export_presets(connection)
        connection.execute("UPDATE schema_info SET version=61 WHERE component='project'")


def _migrate_export_presets(connection: sqlite3.Connection) -> None:
    # Presets also occur inside persisted tasks, undo events and idempotency
    # receipts. Upgrade their JSON at the same schema boundary as sequence settings.
    tables = [
        str(row[0])
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        )
    ]
    for table in tables:
        quoted = '"' + table.replace('"', '""') + '"'
        columns = [
            str(row[1])
            for row in connection.execute(f"PRAGMA table_info({quoted})")
            if str(row[1]).endswith("_json")
        ]
        for column in columns:
            field = '"' + column.replace('"', '""') + '"'
            rows = connection.execute(
                f"SELECT rowid, {field} FROM {quoted} WHERE {field} IS NOT NULL"
            ).fetchall()
            for row_id, raw in rows:
                if "burn_subtitle_track_id" not in raw:
                    continue
                value = json.loads(raw)
                updated = upgrade_export_presets(value)
                if updated != value:
                    connection.execute(
                        f"UPDATE {quoted} SET {field}=? WHERE rowid=?",
                        (json.dumps(updated, ensure_ascii=False), row_id),
                    )
