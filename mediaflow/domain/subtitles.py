from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from pydantic import Field, model_validator

from .enums import TrackKind
from .exports import SubtitleBurnIn, SubtitleStyle
from .model_base import DomainModel, new_id, now_ms

if TYPE_CHECKING:
    from .timeline import TimelineState


def resolve_subtitle_burn_in(
    state: TimelineState, selections: list[SubtitleBurnIn],
) -> list[SubtitleBurnIn]:
    tracks = {track.id: track for track in state.effective_tracks(TrackKind.SUBTITLE)}
    resolved = []
    seen = set()
    for item in selections:
        if item.track_id in seen:
            raise ValueError("A subtitle track can only be burned once")
        seen.add(item.track_id)
        track = tracks.get(item.track_id)
        if track is None:
            raise ValueError(f"The selected subtitle track is missing, hidden or not soloed: {item.track_id}")
        resolved.append(item.model_copy(update={
            "style": item.style or track.subtitle_style or SubtitleStyle(),
        }))
    return resolved


@dataclass(frozen=True, slots=True)
class SubtitleCue:
    start_frame: int
    end_frame: int
    text: str


def active_subtitle_intervals(
    cues: list[SubtitleCue], start: int, end: int,
) -> Iterator[tuple[int, int, tuple[str, ...]]]:
    """Sweep frame boundaries once, including crossing and overlapping placements."""
    if end <= start:
        return
    events: dict[int, list[tuple[int, bool]]] = {start: [], end: []}
    for index, cue in enumerate(cues):
        if cue.start_frame >= end or cue.end_frame <= start or not cue.text.strip():
            continue
        events.setdefault(max(start, cue.start_frame), []).append((index, True))
        events.setdefault(min(end, cue.end_frame), []).append((index, False))
    boundaries = sorted(events)
    active: set[int] = set()
    for left, right in zip(boundaries, boundaries[1:], strict=False):
        for index, enabled in events[left]:
            if enabled:
                active.add(index)
            else:
                active.discard(index)
        if active:
            yield left, right, tuple(cues[index].text for index in sorted(active))


class SubtitleSegment(DomainModel):
    id: str = Field(default_factory=new_id)
    document_id: str
    source_segment_id: str | None = None
    start_frame: int
    end_frame: int
    text: str
    speaker: str | None = None
    confidence: float | None = None

    @model_validator(mode="after")
    def validate_times(self) -> SubtitleSegment:
        if self.start_frame < 0 or self.end_frame <= self.start_frame:
            raise ValueError("Subtitle segment must have a positive frame range")
        return self


class SubtitleWord(DomainModel):
    id: str = Field(default_factory=new_id)
    segment_id: str
    position: int = Field(ge=0)
    start_frame: int
    end_frame: int
    text: str
    confidence: float | None = None
    timing_source: Literal["recognized", "estimated"] = "recognized"
    excluded: bool = False

    @model_validator(mode="after")
    def validate_word(self) -> SubtitleWord:
        if self.start_frame < 0 or self.end_frame <= self.start_frame:
            raise ValueError("Subtitle word must have a positive frame range")
        if not self.text.strip():
            raise ValueError("Subtitle word text cannot be empty")
        return self


class SubtitleDocument(DomainModel):
    id: str = Field(default_factory=new_id)
    project_id: str
    asset_id: str
    media_asset_id: str | None = None
    sequence_id: str | None = None
    language: str
    source_document_id: str | None = None
    is_source: bool = True
    purpose: Literal["subtitle", "sequence_transcript"] = "subtitle"
    created_at: int = Field(default_factory=now_ms)


class SubtitlePlacement(DomainModel):
    id: str = Field(default_factory=new_id)
    track_id: str
    segment_id: str
    clip_id: str | None = None
    start_frame: int
    end_frame: int
    text_override: str | None = None
    timing_overridden: bool = False

    @model_validator(mode="after")
    def validate_times(self) -> SubtitlePlacement:
        if self.start_frame < 0 or self.end_frame <= self.start_frame:
            raise ValueError("Subtitle placement must have a positive frame range")
        return self
