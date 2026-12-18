from __future__ import annotations

from typing import Protocol

from mediaflow.domain.project import Sequence


class ComparisonProject(Protocol):
    def get_sequence(self, sequence_id: str) -> Sequence: ...
    def list_sequences(self, *, include_archived: bool = False) -> list[Sequence]: ...


def find_edit_comparison(project: ComparisonProject, active_sequence_id: str) -> Sequence | None:
    active = project.get_sequence(active_sequence_id)
    if active.cut_comparison is not None:
        return active
    return next((
        sequence for sequence in reversed(project.list_sequences())
        if sequence.cut_comparison is not None
        and sequence.cut_comparison.edited_sequence_id == active_sequence_id
    ), None)
