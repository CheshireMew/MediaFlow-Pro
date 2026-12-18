from __future__ import annotations

from collections.abc import Iterable

from mediaflow.application.edit_history import ProjectEditHistory
from mediaflow.application.project_changes import entity_sequence_change_set, value_change_set
from mediaflow.application.project_storage_ports import SubtitleDocuments
from mediaflow.domain.collaboration import ProjectChangeSet, ProjectEditAction, ProjectEditCommand
from mediaflow.domain.enums import TrackKind
from mediaflow.domain.model_base import new_id
from mediaflow.domain.subtitles import (
    FixedSubtitleTimelineState,
    SubtitlePlacement,
    SubtitlePlacementReplacement,
)
from mediaflow.domain.timeline import TimelineState


class SubtitleTimelineEditing:
    """Ripple absolute timeline captions while leaving source transcripts intact."""

    def __init__(self, subtitles: SubtitleDocuments, history: ProjectEditHistory, sequence_id: str) -> None:
        self.subtitles = subtitles
        self.history = history
        self.sequence_id = sequence_id
        self.action_kind = f"subtitle.timeline.restore:{sequence_id}"
        history.register_handler(self.action_kind, self._restore)

    def capture(self, timeline: TimelineState) -> FixedSubtitleTimelineState:
        return self.subtitles.capture_fixed_subtitle_timeline(
            [track.id for track in timeline.tracks if track.kind == TrackKind.SUBTITLE and not track.locked]
        )

    def apply_cuts(
        self,
        before: FixedSubtitleTimelineState,
        intervals: Iterable[tuple[int, int]],
        *,
        label: str,
    ) -> None:
        normalized = sorted(set(intervals), reverse=True)
        if not normalized or any(start < 0 or end <= start for start, end in normalized):
            raise ValueError("Subtitle cuts require positive frame ranges")
        if any(left[0] < right[1] for left, right in zip(normalized, normalized[1:], strict=False)):
            raise ValueError("Subtitle cut ranges cannot overlap")
        placements = []
        for item in before.placements:
            start, end = item.start_frame, item.end_frame
            for cut_start, cut_end in normalized:
                start -= max(0, min(start, cut_end) - cut_start)
                end -= max(0, min(end, cut_end) - cut_start)
            if end > start:
                placements.append(
                    item.model_copy(
                        update={
                            "start_frame": start,
                            "end_frame": end,
                            "timing_overridden": True,
                        }
                    )
                )
        # A fixed source link would regenerate removed captions on the next sync.
        # Keep the edited placements independent; undo restores the original links.
        after = FixedSubtitleTimelineState(track_ids=before.track_ids, links=[], placements=placements)
        if before == after or (not before.links and not before.placements):
            return
        self.subtitles.restore_fixed_subtitle_timeline(after)
        self.history.push(
            ProjectEditCommand(
                label=label,
                undo_actions=[self._action(before)],
                redo_actions=[self._action(after)],
            ),
            ProjectChangeSet.combine([
                entity_sequence_change_set("/subtitles/placements", before.placements, after.placements),
                value_change_set(
                    "/subtitles/track-links",
                    {
                        f"{item.track_id}~{item.document_id}": {
                            **item.model_dump(mode="json", exclude_computed_fields=True), "follow_clips": 0,
                        }
                        for item in before.links
                    },
                    {},
                ),
            ]),
        )

    def _action(self, state: FixedSubtitleTimelineState) -> ProjectEditAction:
        return ProjectEditAction(
            kind=self.action_kind,
            payload=state.model_dump(mode="json", exclude_computed_fields=True),
        )

    def _restore(self, action: ProjectEditAction) -> None:
        self.subtitles.restore_fixed_subtitle_timeline(
            FixedSubtitleTimelineState.model_validate(action.payload)
        )

    def replace_placements(
        self, timeline: TimelineState, replacements: list[SubtitlePlacementReplacement],
    ) -> list[SubtitlePlacement]:
        selected = {item.placement_id: item for item in replacements}
        if len(selected) != len(replacements):
            raise ValueError("不能重复替换同一条显示字幕")
        available = self.capture(timeline)
        current = {item.id: item for item in available.placements}
        if not selected or not set(selected).issubset(current):
            raise ValueError("只能替换当前序列未锁定字幕轨中的独立显示字幕")
        track_ids = sorted({current[key].track_id for key in selected})
        before = self.subtitles.capture_fixed_subtitle_timeline(track_ids)
        placements = []
        replaced = []
        for item in before.placements:
            change = selected.get(item.id)
            if change is None:
                placements.append(item)
                continue
            previous_end = -1
            for index, part in enumerate(change.parts):
                if part.start_frame < previous_end or part.end_frame > timeline.duration_frames:
                    raise ValueError("字幕显示片段不能重叠或越过序列时长")
                previous_end = part.end_frame
                values = {
                    "start_frame": part.start_frame, "end_frame": part.end_frame,
                    "text_override": part.text, "timing_overridden": True,
                }
                if index:
                    values["id"] = new_id()
                updated = item.model_copy(update=values)
                placements.append(updated)
                replaced.append(updated)
        for track_id in track_ids:
            ordered = sorted(
                (item for item in placements if item.track_id == track_id),
                key=lambda item: (item.start_frame, item.end_frame),
            )
            if any(a.end_frame > b.start_frame for a, b in zip(ordered, ordered[1:], strict=False)):
                raise ValueError("同一字幕轨的显示片段不能重叠")
        after = FixedSubtitleTimelineState(track_ids=track_ids, links=[], placements=placements)
        self.subtitles.restore_fixed_subtitle_timeline(after)
        self.history.push(
            ProjectEditCommand(
                label="按语音拆分显示字幕",
                undo_actions=[self._action(before)], redo_actions=[self._action(after)],
            ),
            ProjectChangeSet.combine([
                entity_sequence_change_set("/subtitles/placements", before.placements, after.placements),
                value_change_set("/subtitles/track-links", {
                    f"{link.track_id}~{link.document_id}": {
                        **link.model_dump(mode="json", exclude_computed_fields=True), "follow_clips": 0,
                    } for link in before.links
                }, {}),
            ]),
        )
        return replaced
