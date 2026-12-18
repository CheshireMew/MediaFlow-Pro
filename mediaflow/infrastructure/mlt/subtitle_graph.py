from __future__ import annotations

import hashlib
import xml.etree.ElementTree as ET
from collections.abc import Callable
from pathlib import Path

from mediaflow.application.ports import TimelineCompilationDocuments
from mediaflow.domain.exports import SubtitleBurnIn
from mediaflow.domain.subtitles import SubtitleCue, resolve_subtitle_burn_in
from mediaflow.domain.timeline import TimelineState
from mediaflow.infrastructure.runtime_paths import RuntimePaths
from mediaflow.infrastructure.subtitle_bitmap_cache import SubtitleBitmapCache

from .graph import MltGraph


class MltSubtitleGraph:
    def __init__(self, documents: TimelineCompilationDocuments, paths: RuntimePaths) -> None:
        self.documents, self.paths = documents, paths

    def append_layers(
        self, root: ET.Element, state: TimelineState, selections: list[SubtitleBurnIn],
        *, frame_range: tuple[int, int] | None,
        gpu_processing: bool,
        check_cancelled: Callable[[], None] | None = None,
    ) -> list[tuple[str, tuple[Path, ...]]]:
        layers = []
        for selection in resolve_subtitle_burn_in(state, selections):
            layer = self._append_layer(root, state, selection, frame_range=frame_range,
                gpu_processing=gpu_processing, check_cancelled=check_cancelled)
            if layer is not None:
                layers.append(layer)
        return layers

    def _append_layer(
        self, root: ET.Element, state: TimelineState, selection: SubtitleBurnIn,
        *, frame_range: tuple[int, int] | None, gpu_processing: bool,
        check_cancelled: Callable[[], None] | None,
    ) -> tuple[str, tuple[Path, ...]] | None:
        track_id, resolved_style = selection.track_id, selection.style
        assert resolved_style is not None
        segments = {segment.id: segment for document in self.documents.subtitles.list_subtitle_documents()
                    for segment in self.documents.subtitles.list_subtitle_segments(document.id)}
        cues = []
        for placement in self.documents.subtitles.list_subtitle_placements(track_id):
            segment = segments.get(placement.segment_id)
            if segment is None:
                raise ValueError("Subtitle placement references a missing segment")
            text = placement.text_override if placement.text_override is not None else segment.text
            cues.append(SubtitleCue(placement.start_frame, placement.end_frame, text))
        width, height = state.sequence.profile.width, state.sequence.profile.height
        start, end = frame_range or (0, state.duration_frames)
        cache = SubtitleBitmapCache(self.paths, self.documents.project_dir)
        spans = cache.prepare(
            cues, resolved_style, width, height,
            start_frame=max(0, start), end_frame=min(state.duration_frames, end),
            check_cancelled=check_cancelled,
        )
        if not spans:
            return None
        unique = {span.bitmap.path: span.bitmap for span in spans}
        indices = {path: index for index, path in enumerate(unique)}
        sequence = cache.prepare_sequence(list(unique.values()), check_cancelled=check_cancelled)
        key = hashlib.sha256(track_id.encode("utf-8")).hexdigest()[:16]
        identifier = f"subtitle_bitmap_sequence_{key}"
        stride = sequence.frames_per_image
        producer = ET.SubElement(root, "producer", {
            "id": identifier, "in": "0", "out": str(len(sequence.files) * stride - 1),
        })
        MltGraph.property(producer, "mlt_service", "qimage")
        MltGraph.property(producer, "resource", str(sequence.pattern))
        MltGraph.property(producer, "length", str(len(sequence.files) * stride))
        # QImage caches an image sequence only when ttl > 1. Select one
        # source frame explicitly and repeat it for the exact cue duration.
        MltGraph.property(producer, "ttl", str(stride))
        MltGraph.property(producer, "eof", "pause")
        MltGraph.property(producer, "set.test_audio", "1")
        MltGraph.property(producer, "mediaflow:subtitle_renderer", "libass")
        MltGraph.property(producer, "mediaflow:subtitle_sequence_manifest", str(sequence.manifest))
        geometry = f"{sequence.x} {sequence.y} {sequence.width} {sequence.height} 1"
        positioning = ET.SubElement(producer, "filter", {"id": f"subtitle_position_{key}"})
        if gpu_processing:
            MltGraph.property(positioning, "mlt_service", "movit.rect")
            MltGraph.property(positioning, "rect", geometry)
            MltGraph.property(positioning, "distort", "1")
            MltGraph.property(positioning, "fill", "1")
        else:
            MltGraph.property(positioning, "mlt_service", "affine")
            MltGraph.property(positioning, "transition.rect", geometry)
            MltGraph.property(positioning, "transition.distort", "1")
            MltGraph.property(positioning, "transition.fill", "1")
        playlist_id = f"subtitle_playlist_{key}"
        playlist = ET.SubElement(root, "playlist", {"id": playlist_id})
        previous = 0
        for span in spans:
            if span.start_frame > previous:
                ET.SubElement(playlist, "blank", {"length": str(span.start_frame - previous)})
            ET.SubElement(playlist, "entry", {
                "producer": identifier, "in": str(indices[span.bitmap.path] * stride),
                "out": str(indices[span.bitmap.path] * stride),
                "repeat": str(span.end_frame - span.start_frame),
            })
            previous = span.end_frame
        if previous < state.duration_frames:
            ET.SubElement(playlist, "blank", {"length": str(state.duration_frames - previous)})
        return playlist_id, (*sequence.files, sequence.manifest)
