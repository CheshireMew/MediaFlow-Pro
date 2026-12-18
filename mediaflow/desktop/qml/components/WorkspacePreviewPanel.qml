import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import ".."
import "../TimeDisplay.js" as TimeDisplay

Rectangle {
    id: root
    objectName: "previewPanel"

    required property var timelineView
    required property string sequenceName
    required property string activeMode
    required property var exportPreviewOptions
    property string previewMode: "program"
    property int programFrame: 0
    property int sourceFrame: 0
    property string programSequenceId: ""
    property string sourceAssetId: ""
    property bool restoringMonitor: false
    property int restoreFrame: 0
    property int navigationRevision: 0
    property int subtitleRevision: 0
    readonly property bool compactSourceActions: width < 620
    readonly property var sourceMonitor: mediaflow.mediaController.sourceMonitorData
    readonly property alias viewport: previewViewport
    readonly property bool webInputActive: Boolean(
        webEditorLoader.item && webEditorLoader.item.webInputActive)

    color: Theme.surface
    radius: Theme.radius
    border.width: 1
    border.color: Theme.borderSubtle
    clip: true

    function restoreMonitor() {
        restoringMonitor = true;
        restoreFrame = previewMode === "source" ? sourceFrame : programFrame;
        monitorRestoreTimer.restart();
    }

    Timer {
        id: monitorRestoreTimer
        interval: 0
        onTriggered: {
            previewViewport.seek(root.restoreFrame);
            root.finishMonitorRestore();
        }
    }

    function finishMonitorRestore() {
        if (restoringMonitor && previewViewport.duration > 0
                && previewViewport.position === Math.min(restoreFrame, previewViewport.duration - 1)) {
            if (previewMode === "program")
                programFrame = previewViewport.position;
            else
                sourceFrame = previewViewport.position;
            restoringMonitor = false;
        }
    }

    function seekProgram(frame) {
        navigationRevision += 1;
        programFrame = Math.max(0, Math.round(frame));
        if (previewMode !== "program") {
            previewMode = "program";
            restoreMonitor();
        } else {
            monitorRestoreTimer.stop();
            restoringMonitor = true;
            restoreFrame = programFrame;
            previewViewport.seek(programFrame);
            finishMonitorRestore();
        }
    }

    function openSource(frame) {
        navigationRevision += 1;
        sourceFrame = Math.max(0, Math.round(frame));
        previewMode = "source";
        restoreMonitor();
    }

    function playProgramRange(startFrame, endFrame) {
        seekProgram(startFrame);
        monitorRestoreTimer.stop();
        previewViewport.playRequestedRange(startFrame, endFrame);
    }

    onPreviewModeChanged: {
        previewViewport.resetPlayback();
        restoreMonitor();
    }

    Connections {
        target: mediaflow.subtitleViewController
        function onProjectStateChanged() {
            root.subtitleRevision += 1;
        }
    }

    function subtitleSpecsAtFrame(frame, revision) {
        if (root.previewMode === "source")
            return [];
        return root.activeMode === "export"
            ? mediaflow.subtitleViewController.subtitleRenderSpecsAtFrame(
                frame, root.exportPreviewOptions.subtitleBurnIn || [])
            : mediaflow.subtitleViewController.subtitleRenderSpecsAtFrame(frame);
    }

    Connections {
        target: mediaflow.workspaceViewController
        function onProjectStateChanged() {
            const sequenceId = String(mediaflow.workspaceViewController.activeSequenceId || "");
            if (root.programSequenceId !== sequenceId) {
                previewViewport.resetPlayback();
                root.programSequenceId = sequenceId;
                root.programFrame = 0;
                if (root.previewMode === "program")
                    root.restoreMonitor();
            }
        }
    }

    Connections {
        target: mediaflow.mediaController
        function onSourceMonitorChanged() {
            const assetId = String(root.sourceMonitor.assetId || "");
            if (root.sourceAssetId !== assetId) {
                if (root.previewMode === "source")
                    previewViewport.resetPlayback();
                root.sourceAssetId = assetId;
                root.sourceFrame = 0;
                if (root.previewMode === "source")
                    root.restoreMonitor();
            }
            if (!root.sourceMonitor.assetId && root.previewMode === "source")
                root.previewMode = "program";
        }
    }

    Connections {
        target: mediaflow.workspacePlaybackController
        function onRemoteSeekRequested(frame) {
            root.seekProgram(frame);
        }
        function onRemotePlayRequested(frame) {
            root.seekProgram(frame);
            monitorRestoreTimer.stop();
            previewViewport.playPreviewFrom(frame);
        }
        function onRemotePauseRequested() {
            previewViewport.pause();
        }
        function onRemoteStopRequested() {
            monitorRestoreTimer.stop();
            root.restoringMonitor = false;
            previewViewport.stopPreview();
        }
    }

    ColumnLayout {
        anchors.fill: parent
        spacing: 0

        Rectangle {
            Layout.fillWidth: true
            Layout.preferredHeight: Theme.workspacePanelHeaderHeight
            color: Theme.surface

            RowLayout {
                anchors.left: parent.left
                anchors.right: parent.right
                anchors.leftMargin: 10
                anchors.rightMargin: 10
                anchors.verticalCenter: parent.verticalCenter
                spacing: 5

                AppButton {
                    objectName: "programMonitorTab"
                    text: qsTr("节目")
                    quiet: root.previewMode !== "program"
                    primary: root.previewMode === "program"
                    compact: true
                    onClicked: root.previewMode = "program"
                }
                AppButton {
                    objectName: "sourceMonitorTab"
                    text: root.compactSourceActions ? qsTr("源") : root.sourceMonitor.assetId
                        ? qsTr("源 · %1").arg(root.sourceMonitor.name) : qsTr("源")
                    quiet: root.previewMode !== "source"
                    primary: root.previewMode === "source"
                    compact: true
                    Layout.preferredWidth: root.compactSourceActions ? Math.max(56, implicitWidth)
                        : Math.min(220, implicitWidth)
                    Layout.maximumWidth: root.compactSourceActions ? Math.max(56, implicitWidth) : 220
                    enabled: Boolean(root.sourceMonitor.assetId)
                    ToolTip.visible: root.compactSourceActions && hovered
                        && Boolean(root.sourceMonitor.assetId)
                    ToolTip.text: qsTr("源 · %1").arg(root.sourceMonitor.name)
                    onClicked: root.previewMode = "source"
                }
                Item { Layout.fillWidth: true }
                Text {
                    visible: root.previewMode === "program"
                    text: root.sequenceName
                    color: Theme.textMuted
                    font.pixelSize: Theme.fontSizeCaption
                    elide: Text.ElideRight
                    Layout.maximumWidth: 180
                }
                AppButton {
                    objectName: "sourceMarkInButton"
                    visible: root.previewMode === "source" && !root.compactSourceActions
                    text: qsTr("入点 %1").arg(TimeDisplay.format(root.sourceMonitor.inFrame || 0,
                        previewViewport.fpsNumerator, previewViewport.fpsDenominator))
                    compact: true
                    quiet: true
                    onClicked: mediaflow.mediaController.setSourceInFrame(previewViewport.position)
                }
                AppButton {
                    objectName: "sourceMarkOutButton"
                    visible: root.previewMode === "source" && !root.compactSourceActions
                    text: qsTr("出点 %1").arg(TimeDisplay.format(root.sourceMonitor.outFrame || 0,
                        previewViewport.fpsNumerator, previewViewport.fpsDenominator))
                    compact: true
                    quiet: true
                    onClicked: mediaflow.mediaController.setSourceOutFrame(previewViewport.position)
                }
                AppButton {
                    objectName: "sourceCaptureFrameButton"
                    visible: root.previewMode === "source" && !root.compactSourceActions
                    text: qsTr("截帧")
                    compact: true
                    quiet: true
                    enabled: mediaflow.workspaceViewController.actionCapabilities.canEdit
                    onClicked: mediaflow.mediaController.captureSourceFrame(previewViewport.position)
                }
                AppButton {
                    objectName: "sourceInsertRangeButton"
                    visible: root.previewMode === "source"
                    text: qsTr("插入选段")
                    compact: true
                    primary: true
                    enabled: mediaflow.workspaceViewController.actionCapabilities.canEdit
                    onClicked: mediaflow.mediaController.addSourceRangeToTimeline(
                        root.timelineView.visiblePlayheadFrame,
                        root.timelineView.pixelsPerFrame,
                        root.timelineView.snapEnabled)
                }
                AppIconButton {
                    id: sourceActionsMenuButton
                    objectName: "sourceActionsMenuButton"
                    visible: root.previewMode === "source" && root.compactSourceActions
                    iconName: "more"
                    compact: true
                    flat: true
                    Accessible.name: qsTr("更多源监视器操作")
                    toolTipText: Accessible.name

                    AppMenu {
                        id: sourceActionsMenu
                        y: sourceActionsMenuButton.height + 4
                        AppMenuItem {
                            text: qsTr("设置入点：%1").arg(TimeDisplay.format(root.sourceMonitor.inFrame || 0,
                                previewViewport.fpsNumerator, previewViewport.fpsDenominator))
                            onTriggered: mediaflow.mediaController.setSourceInFrame(
                                previewViewport.position)
                        }
                        AppMenuItem {
                            text: qsTr("设置出点：%1").arg(TimeDisplay.format(root.sourceMonitor.outFrame || 0,
                                previewViewport.fpsNumerator, previewViewport.fpsDenominator))
                            onTriggered: mediaflow.mediaController.setSourceOutFrame(
                                previewViewport.position)
                        }
                        AppMenuItem {
                            text: qsTr("截取当前帧")
                            enabled: mediaflow.workspaceViewController.actionCapabilities.canEdit
                            onTriggered: mediaflow.mediaController.captureSourceFrame(
                                previewViewport.position)
                        }
                    }
                    onClicked: sourceActionsMenu.open()
                }
            }

            Rectangle {
                anchors.left: parent.left
                anchors.right: parent.right
                anchors.bottom: parent.bottom
                height: 1
                color: Theme.divider
            }
        }

        Item {
            Layout.fillWidth: true
            Layout.fillHeight: true
            Layout.minimumHeight: 140

            PreviewViewport {
                id: previewViewport
                anchors.fill: parent
                visible: !(root.previewMode === "program" && mediaflow.webController.isWebClip && mediaflow.webController.editMode)
                source: root.previewMode === "source"
                    ? String(root.sourceMonitor.graphPath || "")
                    : mediaflow.workspaceViewController.previewGraphPath
                preparationState: root.previewMode === "source"
                    ? "ready" : mediaflow.workspaceViewController.previewStatus
                preparationError: root.previewMode === "source"
                    ? "" : mediaflow.workspaceViewController.previewError
                fpsNumerator: mediaflow.workspaceViewController.profileFpsNumerator
                fpsDenominator: mediaflow.workspaceViewController.profileFpsDenominator
                expectedDuration: root.previewMode === "source"
                    ? Number(root.sourceMonitor.durationFrames || 0)
                    : mediaflow.workspaceViewController.timelineDurationFrames
                preferredPlaybackRate: mediaflow.workspaceViewController.previewPlaybackRate
                onPlaybackRateEdited: function (rate) {
                    mediaflow.workspaceSettingsController.setPreviewPlaybackRate(rate);
                }
                onRetryRequested: mediaflow.workspaceSequenceController.retryPreview()
                onTasksRequested: mediaflow.taskController.openTaskCenter()
                onPositionChanged: {
                    root.finishMonitorRestore();
                    if (root.restoringMonitor)
                        return;
                    if (root.previewMode === "source")
                        root.sourceFrame = position;
                    else
                        root.programFrame = position;
                }
                onDurationChanged: root.finishMonitorRestore()
                runtimeRoot: mediaflow.workspaceViewController.mltRuntimeRoot
                mltLibrary: mediaflow.workspaceViewController.mltLibraryPath
                mltRepository: mediaflow.workspaceViewController.mltRepositoryPath
                mltData: mediaflow.workspaceViewController.mltDataPath
                hdrEnabled: mediaflow.workspaceViewController.colorMode === "hdr10_bt2020_pq"
                profileWidth: mediaflow.workspaceViewController.profileWidth
                profileHeight: mediaflow.workspaceViewController.profileHeight
                exportPreviewActive: root.previewMode === "program"
                    && root.activeMode === "export"
                transformInteractionEnabled: root.previewMode === "program"
                exportPreviewOptions: root.exportPreviewOptions
                subtitleRenderSpecs: root.subtitleSpecsAtFrame(position, root.subtitleRevision)
                watermarkSource: root.previewMode === "program"
                    && root.activeMode === "export"
                    && root.exportPreviewOptions.watermark
                    && root.exportPreviewOptions.watermark.enabled
                    ? mediaflow.mediaController.assetUrl(String(
                        root.exportPreviewOptions.watermark.asset_id || "")) : ""
                onDroppedFramesReported: function (count) {
                    mediaflow.workspaceSequenceController.reportPreviewDroppedFrames(count);
                }
                onHdrActiveReported: function (active) {
                    mediaflow.workspaceSequenceController.reportHdrPreviewActive(active);
                }
            }

            Loader {
                id: webEditorLoader
                objectName: "webEditorLoader"
                anchors.fill: parent
                visible: root.previewMode === "program" && mediaflow.webController.isWebClip && mediaflow.webController.editMode
                active: visible || status === Loader.Ready
                sourceComponent: WebEditorCanvas {
                    playheadFrame: root.programFrame
                }
            }
        }
    }
}
