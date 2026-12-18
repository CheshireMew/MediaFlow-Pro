import QtQuick

Item {
    id: memory
    objectName: "workspaceMemory"
    required property var workspace
    required property var previewPanel
    required property var timeline
    readonly property var viewport: previewPanel.viewport
    property string projectPath: ""
    property string sequenceId: ""
    property bool ready: false
    property bool preferencesReady: false
    property bool restoreProjectFields: false
    property var restoreState: ({})
    property int restoreNavigationRevision: 0
    visible: false

    function capture() {
        if (!ready || previewPanel.restoringMonitor
                || projectPath !== mediaflow.workspaceViewController.projectPath
                || sequenceId !== mediaflow.workspaceViewController.activeSequenceId)
            return;
        const source = previewPanel.sourceMonitor;
        mediaflow.workspaceSettingsController.rememberProjectView(projectPath, sequenceId, {
            active_mode: workspace.activeMode,
            asset_search: mediaflow.mediaController.assetSearchText,
            asset_bin_id: mediaflow.mediaController.assetBinId,
            selected_asset_id: mediaflow.mediaController.selectedAssetId,
            selected_document_id: mediaflow.subtitleViewController.selectedDocumentId,
            sequence: {
                playhead_frame: previewPanel.programFrame,
                timeline_zoom: timeline.pixelsPerFrame,
                timeline_scroll_x: Math.max(0, timeline.scrollViewport.contentX),
                timeline_scroll_y: Math.max(0, timeline.scrollViewport.contentY),
                preview_zoom: viewport.viewportZoom,
                preview_pan_x: viewport.viewportPanX,
                preview_pan_y: viewport.viewportPanY,
                selected_clip_ids: mediaflow.timelineViewController.selectedClipIds,
                monitor_mode: previewPanel.previewMode,
                source_asset_id: source.assetId || "",
                source_frame: previewPanel.sourceFrame,
                source_in: source.inFrame || 0,
                source_out: source.outFrame || 0
            }
        });
    }

    function capturePreferences() {
        if (preferencesReady)
            mediaflow.workspaceSettingsController.rememberPlaybackView(viewport.previewVolume,
                viewport.previewVolumeBeforeMute, viewport.previewMuted, timeline.snapEnabled);
    }

    function synchronize() {
        const path = mediaflow.workspaceViewController.projectPath;
        const sequence = mediaflow.workspaceViewController.activeSequenceId;
        if (projectPath === path && sequenceId === sequence)
            return;
        ready = false;
        stateRestoreTimer.stop();
        mediaflow.workspaceSettingsController.flushWorkspaceState();
        const projectChanged = projectPath !== path;
        if (projectChanged)
            restoreProjectFields = true;
        projectPath = path;
        sequenceId = sequence;
        if (!path || !sequence)
            return;
        const saved = mediaflow.workspaceSettingsController.projectViewState(path);
        restoreState = saved;
        restoreNavigationRevision = previewPanel.navigationRevision;
        stateRestoreTimer.restart();
    }

    function restoreView() {
        if (projectPath !== mediaflow.workspaceViewController.projectPath
                || sequenceId !== mediaflow.workspaceViewController.activeSequenceId)
            return;
        const saved = restoreState;
        const sequence = sequenceId;
        const state = (saved.sequences || {})[sequence] || {};
        const modes = mediaflow.workspaceViewController.workspaceModes;
        if (memory.restoreProjectFields && saved.active_mode
                && modes.some(function (mode) { return mode.key === saved.active_mode; }))
            workspace.activeMode = saved.active_mode;
        if (memory.restoreProjectFields) {
            mediaflow.mediaController.setAssetSearchText(saved.asset_search || "");
            mediaflow.mediaController.setAssetBinFilter(saved.asset_bin_id || "");
            if (saved.selected_asset_id
                    && mediaflow.mediaController.assetsModel.findRow("assetId", saved.selected_asset_id) >= 0)
                mediaflow.mediaController.selectAsset(saved.selected_asset_id);
            if (saved.selected_document_id
                    && mediaflow.subtitleViewController.subtitleDocumentsModel.findRow(
                        "documentId", saved.selected_document_id) >= 0)
                mediaflow.subtitleViewController.selectSubtitleDocument(saved.selected_document_id);
        }
        if (state.timeline_zoom > 0)
            timeline.restoreView(state);
        viewport.viewportZoom = state.preview_zoom || 1;
        viewport.viewportPanX = state.preview_pan_x || 0;
        viewport.viewportPanY = state.preview_pan_y || 0;
        const restorePlayback = restoreNavigationRevision === previewPanel.navigationRevision;
        if (restorePlayback)
            previewPanel.seekProgram(state.playhead_frame || 0);
        const ids = state.selected_clip_ids || [];
        let first = true;
        for (const id of ids) {
            if (mediaflow.timelineViewController.clipsModel.findRow("clipId", id) >= 0) {
                mediaflow.timelineViewController.selectClip(id, !first);
                first = false;
            }
        }
        if (restorePlayback && state.source_asset_id
                && mediaflow.mediaController.assetsModel.findRow("assetId", state.source_asset_id) >= 0) {
            mediaflow.mediaController.openSourceMonitor(state.source_asset_id);
            mediaflow.mediaController.setSourceInFrame(state.source_in || 0);
            if (state.source_out > 0)
                mediaflow.mediaController.setSourceOutFrame(state.source_out - 1);
            previewPanel.sourceFrame = state.source_frame || 0;
            if (state.monitor_mode === "source")
                previewPanel.openSource(state.source_frame || 0);
        }
        memory.restoreProjectFields = false;
        memory.ready = true;
        captureTimer.restart();
    }

    Timer {
        id: stateRestoreTimer
        interval: 0
        onTriggered: memory.restoreView()
    }
    Timer {
        id: captureTimer
        interval: 0
        onTriggered: memory.capture()
    }

    Component.onCompleted: {
        const saved = mediaflow.workspaceSettingsController.playbackViewPreferences();
        viewport.previewVolume = saved.volume;
        viewport.previewVolumeBeforeMute = saved.volume_before_mute;
        viewport.previewMuted = saved.muted;
        timeline.snapEnabled = saved.snap_enabled;
        preferencesReady = true;
        Qt.callLater(synchronize);
    }
    Component.onDestruction: mediaflow.workspaceSettingsController.flushWorkspaceState()

    Connections {
        target: mediaflow.workspaceViewController
        function onProjectStateChanged() { memory.synchronize(); }
    }
    Connections {
        target: mediaflow.workspaceSettingsController
        function onWorkspaceLeaving() {
            memory.capture();
            memory.capturePreferences();
            stateRestoreTimer.stop();
            captureTimer.stop();
            memory.ready = false;
        }
    }
    Connections {
        target: memory.previewPanel
        function onProgramFrameChanged() { memory.capture(); }
        function onSourceFrameChanged() { memory.capture(); }
        function onPreviewModeChanged() { memory.capture(); }
        function onRestoringMonitorChanged() { memory.capture(); }
    }
    Connections {
        target: memory.viewport
        function onPlayingChanged() {
            memory.capture();
            if (!memory.viewport.playing)
                mediaflow.workspaceSettingsController.flushWorkspaceState();
        }
        function onViewportZoomChanged() { memory.capture(); }
        function onViewportPanXChanged() { memory.capture(); }
        function onViewportPanYChanged() { memory.capture(); }
        function onPreviewVolumeChanged() { memory.capturePreferences(); }
        function onPreviewVolumeBeforeMuteChanged() { memory.capturePreferences(); }
        function onPreviewMutedChanged() { memory.capturePreferences(); }
    }
    Connections {
        target: memory.workspace
        function onActiveModeChanged() { memory.capture(); }
    }
    Connections {
        target: memory.timeline
        function onPixelsPerFrameChanged() { memory.capture(); }
        function onSnapEnabledChanged() { memory.capturePreferences(); }
    }
    Connections {
        target: memory.timeline.scrollViewport
        function onContentXChanged() { memory.capture(); }
        function onContentYChanged() { memory.capture(); }
    }
    Connections {
        target: mediaflow.timelineViewController
        function onSelectionChanged() { memory.capture(); }
    }
    Connections {
        target: mediaflow.mediaController
        function onSearchChanged() { memory.capture(); }
        function onBinFilterChanged() { memory.capture(); }
        function onSelectionChanged() { memory.capture(); }
        function onSourceMonitorChanged() { memory.capture(); }
    }
    Connections {
        target: mediaflow.subtitleViewController
        function onSelectionChanged() { memory.capture(); }
    }
}
