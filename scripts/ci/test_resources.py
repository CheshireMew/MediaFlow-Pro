from __future__ import annotations

from collections.abc import Sequence

RUNTIME_TEST_SOURCES = frozenset(
    {
        "tests/v2/infrastructure/test_export_reliability.py",
        "tests/v2/infrastructure/test_asr_cli.py",
        "tests/v2/infrastructure/test_asr_batching.py",
        "tests/v2/infrastructure/test_dubbing_runtime.py",
        "tests/v2/infrastructure/test_editable_media_v6_runtime.py",
        "tests/v2/infrastructure/test_editable_media_project_migration.py",
        "tests/v2/infrastructure/test_encoder_discovery.py",
        "tests/v2/infrastructure/test_font_assets.py",
        "tests/v2/infrastructure/test_loudness_service.py",
        "tests/v2/infrastructure/test_media_pipeline.py",
        "tests/v2/infrastructure/test_mlt_export.py",
        "tests/v2/infrastructure/test_proxy_commit_boundary.py",
        "tests/v2/infrastructure/test_reference_video_comparison.py",
        "tests/v2/infrastructure/test_release_runtime.py",
        "tests/v2/infrastructure/test_segmented_export.py",
        "tests/v2/infrastructure/test_segmented_export_contract.py",
        "tests/v2/infrastructure/test_web_capture_engine.py",
        "tests/v2/infrastructure/test_web_media.py",
        "tests/v2/application/test_portable_timeline_import.py",
    }
)
RUNTIME_TEST_PREFIXES = ("tests/v2/desktop/", "tests/v2/integration/")
RUNTIME_TEST_NODE_PREFIXES = (
    "tests/v2/infrastructure/test_libass_composition.py::test_libass_renders_plain_text_multiline_and_style",
    "tests/v2/infrastructure/test_libass_composition.py::test_subtitle_cache_and_preview_use_identical_pixels",
    "tests/v2/infrastructure/test_libass_composition.py::test_qml_loads_real_libass_image_provider",
    "tests/v2/infrastructure/test_libass_composition.py::test_export_controls_keep_backend_quality_and_hardware_defaults",
    "tests/v2/infrastructure/test_libass_composition.py::"
    "test_export_subtitle_controls_share_the_domain_defaults",
    "tests/v2/infrastructure/test_libass_composition.py::test_export_subtitle_selections_keep_each_tracks_style",
    "tests/v2/infrastructure/test_libass_composition.py::test_gpu_failure_recovers_through_real_cpu_export",
    "tests/v2/infrastructure/test_libass_composition.py::test_gpu_policy_preserves_hdr_and_forced_gpu_does_not_silently_fall_back",
    "tests/v2/infrastructure/test_libass_composition.py::test_real_transform_with_trimmed_source_uses_clip_local_frames",
    "tests/v2/infrastructure/test_multitrack_subtitles.py::test_real_export_keeps_three_styles_timing_and_frame_range",
    "tests/v2/infrastructure/test_timeline_filmstrip.py::"
    "test_filmstrip_seeks_between_distant_samples_and_limits_decoder_threads",
    "tests/v2/application/test_remote_timeline_cache.py::"
    "test_remote_commands_apply_the_actual_committed_patch_and_replay_invalidates_cache",
    "tests/v2/infrastructure/test_archive_recovery_contract.py::"
    "test_archive_restores_real_web_package_with_runtime_and_receipt",
    "tests/v2/infrastructure/test_script_run_artifacts.py::test_script_run_retention_is_cross_process_safe",
    "tests/v2/infrastructure/test_script_run_artifacts.py::"
    "test_pytest_runner_retains_only_failed_case_after_collection_success_and_failure",
    "tests/v2/application/test_editor_api.py::test_cli_and_desktop_composition_api_share_real_persisted_task_chain",
    "tests/v2/application/test_editor_api.py::test_fcpxml_export_runs_through_the_public_cli_contract",
    "tests/v2/application/test_editor_api.py::test_preview_frame_render_returns_real_revision_bound_png_evidence",
    "tests/v2/application/test_editor_api.py::test_preview_snapshots_are_content_addressed_and_never_overwrite_active_graph",
    "tests/v2/application/test_editor_api.py::test_public_batch_clip_add_is_atomic_and_idempotent",
    # Asset registration probes the real source with FFprobe, including SRT imports.
    "tests/v2/application/test_editor_api.py::test_public_fcpxml_import_creates_a_native_recoverable_sequence",
    "tests/v2/application/test_editor_api.py::test_public_voiceover_adr_manages_real_takes_and_recoverable_timeline_placement",
    "tests/v2/application/test_editor_service.py::test_cli_changes_refresh_home_after_the_project_is_closed",
    "tests/v2/application/test_editor_service.py::test_cli_import_and_subtitle_edit_update_the_open_desktop",
    "tests/v2/application/test_editor_service.py::test_async_task_receipt_recovers_after_scheduling_persistence_fault",
    "tests/v2/application/test_editor_service.py::test_task_request_releases_foreground_gate_but_keeps_real_writes_serialized",
    "tests/v2/application/test_editor_service.py::test_websocket_stream_delivers_real_task_and_committed_project_events",
    "tests/v2/application/test_editor_service.py::test_desktop_exit_stops_service_and_releases_project",
    "tests/v2/application/test_editor_service.py::"
    "test_existing_desktop_subscription_recovers_its_workspace_after_service_restart",
    "tests/v2/application/test_editor_service.py::test_web_edit_history_survives_restart_for_single_and_batch_edits",
    "tests/v2/application/test_subtitle_services.py::test_imported_subtitle_auto_imports_adjacent_media_and_follows_its_clip",
    "tests/v2/application/test_subtitle_services.py::test_new_translation_commit_failure_leaves_no_document_or_visible_srt",
    "tests/v2/application/test_subtitle_services.py::test_overlap_fix_and_clipboard_replacement_persist_through_srt_boundary",
    "tests/v2/application/test_subtitle_services.py::test_sequence_subtitle_timing_edit_persists_through_document_sync_and_undo",
    "tests/v2/application/test_subtitle_services.py::test_single_subtitle_edit_uses_segment_scoped_storage_and_history",
    "tests/v2/application/test_subtitle_services.py::test_srt_import_edit_place_compile_and_export_use_one_document_boundary",
    "tests/v2/application/test_subtitle_services.py::test_smart_split_and_delete_preserve_existing_placement_identity",
    "tests/v2/application/test_subtitle_services.py::test_smart_split_persists_real_word_alignment_and_undo",
    "tests/v2/application/test_subtitle_services.py::test_subtitle_edit_database_commit_failure_restores_database_and_visible_srt",
    "tests/v2/application/test_subtitle_services.py::test_subtitle_import_commit_failure_with_related_media_rolls_back_everything",
    "tests/v2/application/test_subtitle_services.py::test_subtitle_import_cancellation_after_related_media_probe_has_no_side_effects",
    "tests/v2/application/test_subtitle_services.py::test_timeline_and_subtitle_edits_share_one_chronological_undo_history",
    "tests/v2/application/test_subtitle_services.py::test_webvtt_ass_and_ssa_import_share_the_same_subtitle_document_boundary",
    "tests/v2/infrastructure/test_download_features.py::test_real_browser_sniffer_observes_page_media_request_and_title",
    "tests/v2/infrastructure/test_openchatcut_extensions.py::test_fcpxml_exports_real_media_timing_markers_and_captions",
    "tests/v2/infrastructure/test_openchatcut_extensions.py::test_scene_and_subject_tasks_write_observable_timeline_results",
    "tests/v2/infrastructure/test_storage_capacity_contract.py::"
    "test_abandoned_cache_producer_is_reconciled_from_real_files_after_process_exit",
    "tests/v2/infrastructure/test_storage_capacity_contract.py::"
    "test_real_public_build_reuses_cache_blocks_over_budget_and_reports_cancelled_residue",
)
RESOURCE_PROFILES = ("all", "lightweight", "runtime")


def source_file_for_node(node_id: str) -> str:
    source, separator, _ = node_id.partition("::")
    if not separator:
        raise ValueError(f"Invalid pytest node id: {node_id}")
    return source.replace("\\", "/")


def requires_reviewed_runtime(node_id: str) -> bool:
    source = source_file_for_node(node_id)
    return (
        source in RUNTIME_TEST_SOURCES
        or source.startswith(RUNTIME_TEST_PREFIXES)
        or any(node_id == prefix or node_id.startswith(f"{prefix}[") for prefix in RUNTIME_TEST_NODE_PREFIXES)
    )


def select_resource_profile(nodes: Sequence[str], profile: str) -> tuple[str, ...]:
    if profile not in RESOURCE_PROFILES:
        raise ValueError(f"Unsupported test resource profile: {profile}")
    if profile == "all":
        return tuple(nodes)
    needs_runtime = profile == "runtime"
    return tuple(node for node in nodes if requires_reviewed_runtime(node) is needs_runtime)
