from __future__ import annotations

import threading
from concurrent.futures import Future
from dataclasses import dataclass, field

from PySide6.QtCore import QObject

from mediaflow.desktop.asset_list_models import (
    AssetBinListModel,
    AssetFilterModel,
    AssetListModel,
    AssetMomentFilterModel,
    AssetMomentListModel,
)
from mediaflow.desktop.creative_list_models import (
    AudioBusListModel,
    AudioEffectListModel,
    AudioEffectParameterListModel,
    HighlightListModel,
)
from mediaflow.desktop.settings_list_models import GlossaryTermListModel, LlmProviderListModel
from mediaflow.desktop.subtitle_list_models import (
    SubtitleDocumentListModel,
    SubtitlePlacementListModel,
    SubtitleSegmentListModel,
)
from mediaflow.desktop.task_list_models import TaskListModel
from mediaflow.desktop.timeline_list_models import (
    ClipListModel,
    CompoundClipListModel,
    TimelineClipViewportModel,
    TimelineMarkerListModel,
    TimelineRangeListModel,
    TrackListModel,
    TransitionListModel,
    WebLayerListModel,
)
from mediaflow.desktop.workspace_list_models import (
    DownloadEntryListModel,
    RecentProjectListModel,
    SequenceListModel,
)
from mediaflow.domain.downloads import DownloadPlan
from mediaflow.domain.settings import DesktopSettings, ServiceSettings
from mediaflow.domain.tasks import Task
from mediaflow.service.remote_project import RemoteEditorProject
from mediaflow.service.remote_timeline import RemoteTimelineEditor

DesktopProject = RemoteEditorProject
DesktopTimeline = RemoteTimelineEditor


@dataclass(frozen=True)
class TimelinePlacement:
    track_id: str = ""
    track_position: int | None = None
    start_frame: int | None = None
    pixels_per_frame: float = 3.0
    playhead_frame: int = 0
    snap_enabled: bool = True
    force_new_track: bool = False
    source_in_frame: int = 0
    source_out_frame: int | None = None


@dataclass(frozen=True)
class PlacedTimelineAsset:
    track_id: str
    end_frame: int


@dataclass
class ImportDropBatch:
    placement: TimelinePlacement
    asset_ids: list[str | None]
    pending_task_ids: set[str] = field(default_factory=set)


@dataclass(slots=True)
class ProjectBinding:
    current: DesktopProject | None = None
    timeline: DesktopTimeline | None = None
    project_id: str = ""
    active_sequence_id: str = ""
    generation: int = 0
    task_subscription_token: int | None = None
    project_subscription_token: int | None = None
    workspace_subscription_token: int | None = None

    def require_current(self) -> DesktopProject:
        if self.current is None:
            raise RuntimeError("请先打开一个项目")
        return self.current

    def require_timeline(self) -> DesktopTimeline:
        if self.timeline is None:
            raise RuntimeError("请先打开一个序列")
        return self.timeline


@dataclass(slots=True)
class SelectionState:
    asset_ids: list[str] = field(default_factory=list)
    clip_ids: list[str] = field(default_factory=list)
    compound_id: str = ""
    document_id: str = ""
    subtitle_segment_ids: list[str] = field(default_factory=list)
    subtitle_placement_id: str = ""
    glossary_term_id: str = ""
    llm_provider_id: str = ""
    highlight_id: str = ""
    audio_bus_id: str = ""
    audio_effect_id: str = ""
    transition_id: str = ""
    marker_id: str = ""
    range_id: str = ""
    watermark_asset_id: str = ""
    range_in_frame: int | None = None


@dataclass(slots=True)
class TaskViewState:
    cursor: int = 0
    revisions: dict[str, int] = field(default_factory=dict)
    items: dict[str, Task] = field(default_factory=dict)


@dataclass(slots=True)
class PresentationState:
    status_message: str = ""
    last_error_id: str = ""
    recent_errors: list[dict] = field(default_factory=list)
    collaboration_conflict: dict = field(default_factory=dict)
    preview_graph_path: str = ""
    preview_status: str = "empty"
    preview_error: str = ""
    hdr_preview_active: bool = False
    preview_subtitles_by_track: dict[
        str,
        list[tuple[int, int, str]],
    ] = field(default_factory=dict)
    preview_subtitle_styles: dict[str, dict] = field(default_factory=dict)
    preview_subtitle_intervals: dict[str, list[tuple[int, int, tuple[str, ...]]]] = field(
        default_factory=dict)
    audio_metrics: dict = field(default_factory=dict)
    encoder_policy_options: list[dict] = field(default_factory=list)
    installed_asr_models: frozenset[str] = frozenset()
    home_summary: dict = field(
        default_factory=lambda: {
            "runningTaskCount": 0,
            "failedTaskCount": 0,
            "offlineAssetCount": 0,
            "pendingWorkflowCount": 0,
            "recentArtifactCount": 0,
        }
    )
    pending_preview_range: tuple[int, int] | None = None
    filmstrip_frames: dict[str, list[dict]] = field(default_factory=dict)


@dataclass(slots=True)
class AssetInteractionState:
    pending_profile_asset_id: str = ""
    pending_profile_label: str = ""
    pending_profile_placement: TimelinePlacement = field(default_factory=TimelinePlacement)
    pending_batch_ids: list[str] = field(default_factory=list)
    pending_batch_placement: TimelinePlacement = field(default_factory=TimelinePlacement)
    pending_import_tasks: dict[str, tuple[str, int]] = field(default_factory=dict)
    pending_import_batches: dict[str, ImportDropBatch] = field(default_factory=dict)
    pending_relink_asset_id: str = ""
    pending_relink_path: str = ""
    waveform_cache: dict[str, tuple[str, int, dict]] = field(default_factory=dict)
    waveform_pending: set[tuple[int, str, str]] = field(default_factory=set)
    thumbnail_paths: dict[str, str] = field(default_factory=dict)
    thumbnail_request_id: int = 0
    thumbnail_pending_request: tuple[int, int, str] | None = None
    thumbnail_refresh_requested: bool = False


@dataclass(slots=True)
class DownloadState:
    plan: DownloadPlan | None = None
    selected_entries: set[int] = field(default_factory=set)
    request_id: int = 0
    busy: bool = False
    cookie_status: dict = field(default_factory=dict)


@dataclass(slots=True)
class WebDeliveryState:
    rebind_plan: dict = field(default_factory=dict)
    rebind_resolutions: dict[str, str] = field(default_factory=dict)
    pending_rebind_source: str = ""
    selected_clip_id: str = ""


@dataclass(slots=True)
class ProjectInteractionSnapshot:
    selection: SelectionState
    pending_profile_asset_id: str
    pending_profile_label: str
    pending_profile_placement: TimelinePlacement
    pending_batch_ids: list[str]
    pending_batch_placement: TimelinePlacement
    pending_import_tasks: dict[str, tuple[str, int]]
    pending_import_batches: dict[str, ImportDropBatch]
    pending_relink_asset_id: str
    pending_relink_path: str
    download_plan: DownloadPlan | None
    selected_download_entries: set[int]
    pending_preview_range: tuple[int, int] | None


@dataclass(slots=True)
class RuntimeToolState:
    status: dict
    cancel: threading.Event = field(default_factory=threading.Event)
    thread: threading.Thread | None = None


@dataclass(slots=True)
class AsyncRequestState:
    recent_id: int = 0
    runtime_status_id: int = 0
    runtime_status_future: Future | None = None
    installed_asr_models_id: int = 0
    installed_asr_models_future: Future | None = None
    llm_provider_test_id: int = 0
    llm_provider_test_future: Future | None = None
    media_resources_id: int = 0
    media_resources_applied_id: int = 0
    media_resources_future: Future | None = None
    preview_id: int = 0
    preview_future: Future | None = None
    encoder_id: int = 0
    audio_metrics_id: int = 0
    filmstrip_id: int = 0
    filmstrip_future: Future | None = None
    project_close_id: int = 0
    project_close_future: Future | None = None
    closing_project: DesktopProject | None = None
    closing_project_error: str = ""
    shutting_down: bool = False


@dataclass(slots=True)
class DesktopSessionState:
    """The single mutable state tree for one desktop editing session."""

    service_settings: ServiceSettings
    desktop_settings: DesktopSettings
    runtime_state: RuntimeToolState
    binding: ProjectBinding = field(default_factory=ProjectBinding)
    selection: SelectionState = field(default_factory=SelectionState)
    tasks: TaskViewState = field(default_factory=TaskViewState)
    presentation: PresentationState = field(default_factory=PresentationState)
    assets: AssetInteractionState = field(default_factory=AssetInteractionState)
    download: DownloadState = field(default_factory=DownloadState)
    web_delivery: WebDeliveryState = field(default_factory=WebDeliveryState)
    requests: AsyncRequestState = field(default_factory=AsyncRequestState)


@dataclass(slots=True)
class SessionModels:
    assets: AssetListModel
    asset_bins: AssetBinListModel
    asset_moments: AssetMomentListModel
    filtered_asset_moments: AssetMomentFilterModel
    filtered_assets: AssetFilterModel
    sequences: SequenceListModel
    recent_projects: RecentProjectListModel
    download_entries: DownloadEntryListModel
    tracks: TrackListModel
    clips: ClipListModel
    visible_clips: TimelineClipViewportModel
    compound_clips: CompoundClipListModel
    transitions: TransitionListModel
    markers: TimelineMarkerListModel
    ranges: TimelineRangeListModel
    web_layers: WebLayerListModel
    tasks: TaskListModel
    documents: SubtitleDocumentListModel
    segments: SubtitleSegmentListModel
    subtitle_placements: SubtitlePlacementListModel
    glossary: GlossaryTermListModel
    llm_providers: LlmProviderListModel
    highlights: HighlightListModel
    audio_buses: AudioBusListModel
    audio_effects: AudioEffectListModel
    audio_effect_parameters: AudioEffectParameterListModel

    @classmethod
    def create(cls, parent: QObject) -> SessionModels:
        assets = AssetListModel(parent)
        asset_moments = AssetMomentListModel(parent)
        return cls(
            assets=assets,
            asset_bins=AssetBinListModel(parent),
            asset_moments=asset_moments,
            filtered_asset_moments=AssetMomentFilterModel(asset_moments, parent),
            filtered_assets=AssetFilterModel(assets, parent),
            sequences=SequenceListModel(parent),
            recent_projects=RecentProjectListModel(parent),
            download_entries=DownloadEntryListModel(parent),
            tracks=TrackListModel(parent),
            clips=ClipListModel(parent),
            visible_clips=TimelineClipViewportModel(parent),
            compound_clips=CompoundClipListModel(parent),
            transitions=TransitionListModel(parent),
            markers=TimelineMarkerListModel(parent),
            ranges=TimelineRangeListModel(parent),
            web_layers=WebLayerListModel(parent),
            tasks=TaskListModel(parent),
            documents=SubtitleDocumentListModel(parent),
            segments=SubtitleSegmentListModel(parent),
            subtitle_placements=SubtitlePlacementListModel(parent),
            glossary=GlossaryTermListModel(parent),
            llm_providers=LlmProviderListModel(parent),
            highlights=HighlightListModel(parent),
            audio_buses=AudioBusListModel(parent),
            audio_effects=AudioEffectListModel(parent),
            audio_effect_parameters=AudioEffectParameterListModel(parent),
        )
