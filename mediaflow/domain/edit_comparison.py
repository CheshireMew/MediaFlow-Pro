from __future__ import annotations

from pydantic import Field, model_validator

from .model_base import DomainModel


class CutFrameRange(DomainModel):
    start_frame: int = Field(ge=0)
    end_frame: int = Field(gt=0)

    @model_validator(mode="after")
    def positive_range(self) -> CutFrameRange:
        if self.end_frame <= self.start_frame:
            raise ValueError("剪辑区间的结束位置必须晚于开始位置")
        return self


class SequenceCutComparison(DomainModel):
    edited_sequence_id: str = Field(min_length=1)
    source_duration_frames: int = Field(gt=0)
    excluded_ranges: list[CutFrameRange] = Field(min_length=1)

    @model_validator(mode="after")
    def ordered_ranges(self) -> SequenceCutComparison:
        previous_end = -1
        removed = 0
        for item in self.excluded_ranges:
            if item.start_frame < previous_end or item.end_frame > self.source_duration_frames:
                raise ValueError("剪辑区间必须按时间排列、互不重叠且位于原时间轴内")
            previous_end = item.end_frame
            removed += item.end_frame - item.start_frame
        if removed >= self.source_duration_frames:
            raise ValueError("剪辑后必须保留内容")
        return self

    def edited_frame(self, original_frame: int) -> int:
        frame = max(0, min(original_frame, self.source_duration_frames - 1))
        removed = sum(
            max(0, min(frame, item.end_frame) - item.start_frame)
            for item in self.excluded_ranges
        )
        remaining = self.source_duration_frames - sum(
            item.end_frame - item.start_frame for item in self.excluded_ranges
        )
        return min(frame - removed, remaining - 1)

    def with_additional_cuts(self, ranges: list[CutFrameRange]) -> SequenceCutComparison:
        retained = []
        original_start = 0
        edited_start = 0
        boundaries = [(item.start_frame, item.end_frame) for item in self.excluded_ranges]
        boundaries.append((self.source_duration_frames, self.source_duration_frames))
        for excluded_start, excluded_end in boundaries:
            if excluded_start > original_start:
                length = excluded_start - original_start
                retained.append((edited_start, edited_start + length, original_start))
                edited_start += length
            original_start = excluded_end
        if any(item.end_frame > edited_start for item in ranges):
            raise ValueError("剪辑区间超出当前剪辑后的时间轴")
        combined = list(self.excluded_ranges)
        for item in ranges:
            for start, end, source in retained:
                left, right = max(start, item.start_frame), min(end, item.end_frame)
                if right > left:
                    combined.append(CutFrameRange(
                        start_frame=source + left - start, end_frame=source + right - start,
                    ))
        merged: list[CutFrameRange] = []
        for item in sorted(combined, key=lambda item: item.start_frame):
            if merged and item.start_frame <= merged[-1].end_frame:
                merged[-1] = CutFrameRange(
                    start_frame=merged[-1].start_frame,
                    end_frame=max(merged[-1].end_frame, item.end_frame),
                )
            else:
                merged.append(item)
        return SequenceCutComparison(
            edited_sequence_id=self.edited_sequence_id,
            source_duration_frames=self.source_duration_frames, excluded_ranges=merged,
        )

    def original_frame(self, edited_frame: int) -> int:
        frame = max(0, edited_frame)
        for item in self.excluded_ranges:
            if frame < item.start_frame:
                break
            frame += item.end_frame - item.start_frame
        return min(frame, self.source_duration_frames - 1)
