from __future__ import annotations

import time
from collections.abc import Callable
from pathlib import Path

from mediaflow.infrastructure.project_cache_budget import (
    refresh_project_cache_reservation,
    reserve_project_cache,
)
from mediaflow.infrastructure.storage_budget import require_delivery_budget

EXPORT_WORKING_RESERVE_BYTES = 64 * 1024**2


class SegmentedExportStorage:
    """Budget encoded cache growth without treating CRF video as raw frames."""

    def __init__(
        self, cache_root: Path, project_dir: Path, *, case_sensitive_paths: bool,
        check_cancelled: Callable[[], None] | None = None,
    ) -> None:
        self.cache_root = cache_root
        self.check_cancelled = check_cancelled
        self.writing = False
        self.last_check = 0.0
        self.reservation = reserve_project_cache(
            cache_root, project_dir, expected_new_bytes=0,
            label="MediaFlow segmented export cache",
            case_sensitive_paths=case_sensitive_paths,
            check_cancelled=check_cancelled,
        )

    def begin_write(self, *, expected_new_bytes: int = EXPORT_WORKING_RESERVE_BYTES) -> None:
        self._refresh(expected_new_bytes)
        self.writing = True

    def end_write(self) -> None:
        self._refresh(0)
        self.writing = False

    def check(self) -> None:
        if self.check_cancelled is not None:
            self.check_cancelled()
        if self.writing and time.monotonic() - self.last_check >= 0.5:
            self._refresh(EXPORT_WORKING_RESERVE_BYTES)

    def _refresh(self, expected_new_bytes: int) -> None:
        refresh_project_cache_reservation(
            self.cache_root, self.reservation,
            expected_new_bytes=expected_new_bytes,
            label="MediaFlow segmented export cache",
            check_cancelled=self.check_cancelled,
        )
        self.last_check = time.monotonic()

    def check_delivery(self, source: Path, output: str | Path) -> None:
        self.check()
        require_delivery_budget(
            Path(output).expanduser().resolve().parent,
            expected_new_bytes=source.stat().st_size + EXPORT_WORKING_RESERVE_BYTES,
            label="MediaFlow segmented export delivery",
        )
