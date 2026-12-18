from __future__ import annotations

import xml.etree.ElementTree as ET
from pathlib import Path

from mediaflow.application.ports import TimelineCompilationDocuments
from mediaflow.domain.enums import AssetKind
from mediaflow.domain.exports import WatermarkOverlay
from mediaflow.domain.project import Asset
from mediaflow.domain.timeline import TimelineState, Track
from mediaflow.infrastructure.mlt.clip_graph import MltClipGraph
from mediaflow.infrastructure.mlt.graph import MltGraph
from mediaflow.infrastructure.mlt.playlist_layout import (
    append_playlist_layout,
    plan_playlist_layout,
)


class MltVideoGraph:
    def __init__(
        self,
        repository: TimelineCompilationDocuments,
        clip_graph: MltClipGraph,
    ):
        self.repository = repository
        self.clip_graph = clip_graph

    def append_playlist(
        self,
        root: ET.Element,
        track: Track,
        state: TimelineState,
        assets: dict[str, Asset],
    ) -> None:
        playlist = ET.SubElement(root, "playlist", {"id": MltGraph.playlist_id(track.id)})
        MltGraph.property(playlist, "mediaflow:track_name", track.name)
        transitions = (item for item in state.transitions if item.track_id == track.id)
        append_playlist_layout(
            playlist,
            plan_playlist_layout(
                state.clips_for_track(track.id),
                assets,
                transitions,
                producer_id=MltGraph.producer_id,
                transition_id=MltGraph.transition_id,
            ),
        )

    def append_layer_compositors(
        self,
        tractor: ET.Element,
        tracks: list[Track],
        duration: int,
        *,
        native_preview: bool,
        gpu_processing: bool = False,
    ) -> None:
        for b_track in range(1, len(tracks)):
            transition = ET.SubElement(
                tractor,
                "transition",
                {"id": f"composite_{b_track}", "in": "0", "out": str(max(0, duration - 1))},
            )
            MltGraph.property(transition, "a_track", "0")
            MltGraph.property(transition, "b_track", str(b_track))
            MltGraph.property(
                transition, "mlt_service",
                "movit.overlay" if gpu_processing else "composite" if native_preview else "qtblend",
            )
            MltGraph.property(transition, "always_active", "1")

    def append_watermark_playlist(
        self,
        root: ET.Element,
        state: TimelineState,
        watermark: WatermarkOverlay | None,
        duration: int,
        *,
        gpu_processing: bool = False,
    ) -> tuple[str, str, Path] | None:
        if watermark is None or not watermark.enabled or not watermark.asset_id:
            return None
        asset = self.repository.assets.get_asset(watermark.asset_id)
        if asset.kind != AssetKind.IMAGE:
            raise ValueError("Watermark asset must be an image")
        source = self.repository.assets.resolve_asset_path(asset)
        if not source.is_file():
            raise FileNotFoundError(source)
        producer_id = f"watermark_producer_{asset.id}"
        playlist_id = f"watermark_playlist_{asset.id}"
        producer = ET.SubElement(root, "producer", {"id": producer_id})
        MltGraph.property(producer, "mlt_service", "qimage")
        MltGraph.property(producer, "resource", str(source))
        MltGraph.property(producer, "length", str(duration))
        MltGraph.property(producer, "ttl", "1")
        MltGraph.property(producer, "eof", "pause")
        MltGraph.property(producer, "set.test_audio", "1")
        self.clip_graph.append_color_pipeline(producer, asset, state.sequence.profile.color_mode)
        if gpu_processing:
            positioning = ET.SubElement(producer, "filter", {"id": "watermark_position"})
            MltGraph.property(positioning, "mlt_service", "movit.rect")
            MltGraph.property(positioning, "rect",
                              self.watermark_geometry(state, asset, watermark, gpu_processing=True))
            MltGraph.property(positioning, "distort", "1")
            MltGraph.property(positioning, "fill", "1")
            opacity = ET.SubElement(producer, "filter", {"id": "watermark_opacity"})
            MltGraph.property(opacity, "mlt_service", "movit.opacity")
            MltGraph.property(opacity, "opacity", f"{watermark.opacity:g}")
        playlist = ET.SubElement(root, "playlist", {"id": playlist_id})
        ET.SubElement(
            playlist,
            "entry",
            {"producer": producer_id, "in": "0", "out": str(max(0, duration - 1))},
        )
        return playlist_id, self.watermark_geometry(state, asset, watermark), source

    def append_watermark_compositor(
        self,
        tractor: ET.Element,
        *,
        b_track: int,
        duration: int,
        geometry: str,
        native_preview: bool,
        gpu_processing: bool = False,
    ) -> None:
        transition = ET.SubElement(
            tractor,
            "transition",
            {"id": "watermark_composite", "in": "0", "out": str(max(0, duration - 1))},
        )
        MltGraph.property(transition, "a_track", "0")
        MltGraph.property(transition, "b_track", str(b_track))
        MltGraph.property(
            transition, "mlt_service",
            "movit.overlay" if gpu_processing else "affine" if native_preview else "qtblend",
        )
        MltGraph.property(transition, "always_active", "1")
        if not gpu_processing:
            MltGraph.property(transition, "transition.rect" if native_preview else "rect", geometry)

    @staticmethod
    def watermark_geometry(
        state: TimelineState,
        asset: Asset,
        watermark: WatermarkOverlay,
        *, gpu_processing: bool = False,
    ) -> str:
        profile = state.sequence.profile
        width_ratio = watermark.width_ratio
        source_width = asset.metadata.width or profile.width
        source_height = asset.metadata.height or profile.height
        height_ratio = min(
            1.0,
            profile.width * width_ratio * source_height / (source_width * profile.height),
        )
        margin_x = 0.045 if profile.height > profile.width else 0.03
        margin_y = 0.035 if profile.height > profile.width else 0.05
        if watermark.position_x is not None and watermark.position_y is not None:
            center_x = watermark.position_x
            center_y = watermark.position_y
        else:
            position = watermark.position
            vertical = position[0] if len(position) == 2 and position[0] in {"T", "B"} else "C"
            horizontal = (
                position[1]
                if len(position) == 2 and position[1] in {"L", "R"}
                else position[0]
                if len(position) == 2 and position[0] in {"L", "R"}
                else "C"
            )
            center_x = {
                "L": margin_x + width_ratio / 2,
                "C": 0.5,
                "R": 1.0 - margin_x - width_ratio / 2,
            }[horizontal]
            center_y = {
                "T": margin_y + height_ratio / 2,
                "C": 0.5,
                "B": 1.0 - margin_y - height_ratio / 2,
            }[vertical]
        x = max(0.0, min(1.0 - width_ratio, center_x - width_ratio / 2))
        y = max(0.0, min(1.0 - height_ratio, center_y - height_ratio / 2))
        return (f"{x * profile.width:g} {y * profile.height:g} "
                f"{width_ratio * profile.width:g} {height_ratio * profile.height:g} "
                f"{1 if gpu_processing else watermark.opacity:g}")

    @staticmethod
    def append_subtitle_compositor(
        tractor: ET.Element, *, b_track: int, duration: int, gpu_processing: bool,
    ) -> None:
        transition = ET.SubElement(
            tractor,
            "transition",
            {"id": f"subtitle_composite_{b_track}", "in": "0", "out": str(max(0, duration - 1))},
        )
        MltGraph.property(transition, "a_track", "0")
        MltGraph.property(transition, "b_track", str(b_track))
        MltGraph.property(transition, "mlt_service", "movit.overlay" if gpu_processing else "qtblend")
        MltGraph.property(transition, "always_active", "1")
