import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import QtQuick.Window
import MediaFlow.Native 1.0
import ".."

Rectangle {
    id: root
    objectName: "previewViewport"
    color: Theme.window
    border.color: Theme.transparent
    clip: true

    property string source: ""
    property string preparationState: "empty"
    property string preparationError: ""
    signal retryRequested()
    signal tasksRequested()
    property string runtimeRoot: ""
    property string mltLibrary: ""
    property string mltRepository: ""
    property string mltData: ""
    property bool hdrEnabled: false
    property int profileWidth: 1920
    property int profileHeight: 1080
    property int fpsNumerator: 25
    property int fpsDenominator: 1
    property int expectedDuration: 0
    property real preferredPlaybackRate: 1.0
    property bool playbackSettingsReady: false
    property var subtitleRenderSpecs: []
    property bool exportPreviewActive: false
    property bool transformInteractionEnabled: true
    property var exportPreviewOptions: ({})
    property url watermarkSource: ""
    readonly property var watermarkPreview: exportPreviewOptions.watermark || ({})
    readonly property int position: seekPending ? boundedPlaybackFrame(requestedSeekFrame) : preview.position
    readonly property int duration: preview.duration
    readonly property bool playing: preview.playing
    readonly property bool buffering: preview.buffering
    readonly property int bufferedFrames: preview.bufferedFrames
    readonly property bool playbackRequested: pendingPlaybackMode !== 0
    readonly property bool playbackActive: transportIntent >= 0 ? transportIntent === 1
        : playing || playbackRequested
    readonly property int navigationPosition: position
    property alias playbackRate: preview.playbackRate
    readonly property int displayDuration: duration > 0 ? duration : expectedDuration
    readonly property bool loading: preparationState === "preparing"
        || (source.length > 0 && duration <= 0 && preview.errorString.length === 0
            && ["failed", "cancelled", "paused"].indexOf(preparationState) < 0)
    readonly property bool playbackReady: duration > 0 && source.length > 0
        && preview.errorString.length === 0 && !loading

    property int playbackRangeStart: -1
    property int playbackRangeEnd: -1
    property int pendingPlaybackMode: 0
    property int pendingPlaybackFrame: 0
    property bool pendingPlaybackSubmitted: false
    // -1 follows native defaults; 0/1 preserve the user's last pause/play for
    // this source, including temporary native restarts during a seek or resize.
    property int transportIntent: -1
    property bool seekPending: false
    property int requestedSeekFrame: 0
    property real viewportZoom: 1.0
    property real viewportPanX: 0
    property real viewportPanY: 0
    property real previewVolume: 1.0
    property real previewVolumeBeforeMute: 1.0
    property bool previewMuted: false
    property bool resumeAfterScrub: false
    property int resumePlaybackMode: 1
    property int scrubFrame: 0
    property int visibilityBeforeFullscreen: Window.Windowed
    property bool videoFullscreen: false
    property var videoFullscreenWindow: null
    property int visibilityBeforeVideoFullscreen: Window.Windowed
    property bool fullscreenControlsVisible: true
    property point fullscreenPointerPosition: Qt.point(-1, -1)

    signal droppedFramesReported(int droppedFrames)
    signal hdrActiveReported(bool active)
    signal playbackRateEdited(real rate)

    Component.onCompleted: {
        preview.playbackRate = preferredPlaybackRate;
        playbackSettingsReady = true;
    }
    onPreferredPlaybackRateChanged: {
        if (playbackSettingsReady && preview.playbackRate > 0)
            preview.playbackRate = preferredPlaybackRate;
    }
    onPlaybackRateChanged: {
        if (playbackSettingsReady && playbackRate > 0)
            playbackRateEdited(playbackRate);
    }

    function togglePlayback() {
        if (playbackActive)
            pause();
        else if (playbackReady)
            playPreview();
    }

    function toggleMute() {
        if (previewMuted) {
            previewMuted = false;
            previewVolume = Math.max(0.01, previewVolumeBeforeMute);
        } else {
            previewVolumeBeforeMute = Math.max(0.01, previewVolume);
            previewMuted = true;
        }
    }

    function toggleWindowFullscreen() {
        const host = root.Window.window;
        if (!host)
            return;
        if (host.visibility === Window.FullScreen) {
            host.visibility = visibilityBeforeFullscreen === Window.Maximized ? Window.Maximized : Window.Windowed;
        } else {
            visibilityBeforeFullscreen = host.visibility === Window.Maximized ? Window.Maximized : Window.Windowed;
            host.visibility = Window.FullScreen;
        }
    }

    function toggleVideoFullscreen() {
        if (videoFullscreen) {
            exitVideoFullscreen();
            return;
        }
        const host = root.Window.window;
        if (!host || !playbackReady)
            return;
        videoFullscreenWindow = host;
        visibilityBeforeVideoFullscreen = host.visibility;
        fullscreenPointerPosition = Qt.point(-1, -1);
        videoFullscreen = true;
        host.visibility = Window.FullScreen;
        root.forceActiveFocus();
        showFullscreenControls();
    }

    function exitVideoFullscreen() {
        if (!videoFullscreen)
            return;
        const host = videoFullscreenWindow;
        videoFullscreen = false;
        fullscreenControlsTimer.stop();
        fullscreenControlsVisible = true;
        videoFullscreenWindow = null;
        if (host && host.visibility === Window.FullScreen)
            host.visibility = visibilityBeforeVideoFullscreen;
        root.forceActiveFocus();
    }

    function showFullscreenControls() {
        if (!videoFullscreen)
            return;
        fullscreenControlsVisible = true;
        fullscreenControlsTimer.restart();
    }

    onSourceChanged: if (!source.length) exitVideoFullscreen()
    Component.onDestruction: root.exitVideoFullscreen()

    Rectangle {
        id: videoFullscreenLayer
        objectName: "videoFullscreenLayer"
        parent: root.videoFullscreenWindow ? root.videoFullscreenWindow.contentItem : null
        anchors.fill: parent
        visible: root.videoFullscreen
        color: "black"
        z: 1000
    }

    states: State {
        name: "videoFullscreen"
        when: root.videoFullscreen
        ParentChange {
            target: root
            parent: videoFullscreenLayer
            x: 0
            y: 0
            width: videoFullscreenLayer.width
            height: videoFullscreenLayer.height
        }
    }

    Connections {
        target: root.videoFullscreenWindow
        function onVisibilityChanged() {
            if (root.videoFullscreen && target.visibility !== Window.FullScreen
                    && target.visibility !== Window.Minimized)
                root.exitVideoFullscreen();
        }
    }

    Shortcut {
        sequences: ["Escape", "F11"]
        enabled: root.videoFullscreen
        onActivated: root.exitVideoFullscreen()
    }
    Shortcut {
        sequence: "Space"
        enabled: root.videoFullscreen
        autoRepeat: false
        onActivated: root.togglePlayback()
    }
    HoverHandler {
        enabled: root.videoFullscreen
        cursorShape: root.fullscreenControlsVisible ? Qt.ArrowCursor : Qt.BlankCursor
        onPointChanged: {
            if (point.position.x !== root.fullscreenPointerPosition.x
                    || point.position.y !== root.fullscreenPointerPosition.y) {
                root.fullscreenPointerPosition = point.position;
                root.showFullscreenControls();
            }
        }
    }
    Timer {
        id: fullscreenControlsTimer
        interval: 2200
        onTriggered: {
            if (previewControlBar.keepVisible)
                restart();
            else
                root.fullscreenControlsVisible = false;
        }
    }

    function boundedPlaybackFrame(frame) {
        const requestedFrame = Math.max(0, Math.round(frame));
        return preview.duration > 0 ? Math.min(preview.duration - 1, requestedFrame) : requestedFrame;
    }

    function clearPlaybackRange() {
        playbackRangeStart = -1;
        playbackRangeEnd = -1;
    }

    function cancelPendingPlayback() {
        pendingPlaybackMode = 0;
        pendingPlaybackSubmitted = false;
    }

    function confirmPendingPlaybackProgress() {
        if (pendingPlaybackMode === 0 || !pendingPlaybackSubmitted || seekPending || !preview.playing)
            return;
        const startFrame = boundedPlaybackFrame(pendingPlaybackFrame);
        const boundary = pendingPlaybackMode === 2 ? Math.max(startFrame, playbackRangeEnd - 1) : pendingPlaybackMode < 0 ? 0 : preview.duration - 1;
        const available = Math.abs(boundary - startFrame);
        const required = Math.min(2, Math.max(1, available));
        const progressed = pendingPlaybackMode < 0 ? startFrame - preview.position : preview.position - startFrame;
        if (progressed >= required) {
            cancelPendingPlayback();
        }
    }

    function attemptPendingPlayback() {
        if (pendingPlaybackMode === 0 || pendingPlaybackSubmitted || !playbackReady)
            return;
        // Startup and seeking may take longer than a frame. Submit once and
        // await native progress; another seek/play would restart that work.
        pendingPlaybackSubmitted = true;
        if (pendingPlaybackMode === 2) {
            playbackRangeStart = Math.max(0, Math.min(preview.duration - 1, playbackRangeStart));
            playbackRangeEnd = Math.max(playbackRangeStart + 1, Math.min(preview.duration, playbackRangeEnd));
        }
        const startFrame = boundedPlaybackFrame(pendingPlaybackFrame);
        requestedSeekFrame = startFrame;
        seekPending = true;
        if (pendingPlaybackMode > 0 && preview.playbackRate <= 0)
            preview.playbackRate = root.preferredPlaybackRate;
        else if (pendingPlaybackMode < 0 && preview.playbackRate >= 0)
            preview.playbackRate = -1.0;
        if (pendingPlaybackMode === 0)
            return;
        if ((pendingPlaybackMode === 1 && startFrame >= preview.duration - 1)
                || (pendingPlaybackMode === -1 && startFrame <= 0)
                || (pendingPlaybackMode === 2 && playbackRangeEnd - playbackRangeStart <= 1)) {
            cancelPendingPlayback();
            transportIntent = 0;
            preview.seek(startFrame);
            preview.pause();
            return;
        }
        preview.seek(startFrame);
        if (pendingPlaybackMode === 2)
            preview.playRange(playbackRangeStart, playbackRangeEnd);
        else
            preview.playRange(0, preview.duration);
    }

    function playPreviewFrom(frame) {
        resumeAfterScrub = false;
        transportIntent = 1;
        cancelPendingPlayback();
        clearPlaybackRange();
        pendingPlaybackFrame = Math.max(0, Math.round(frame));
        pendingPlaybackMode = 1;
        Qt.callLater(root.attemptPendingPlayback);
    }

    function playPreview() {
        playPreviewFrom(navigationPosition);
    }

    function playReversePreviewFrom(frame) {
        resumeAfterScrub = false;
        transportIntent = 1;
        cancelPendingPlayback();
        clearPlaybackRange();
        pendingPlaybackFrame = Math.max(0, Math.round(frame));
        pendingPlaybackMode = -1;
        Qt.callLater(root.attemptPendingPlayback);
    }

    function playReversePreview() {
        playReversePreviewFrom(navigationPosition);
    }

    function playRequestedRange(startFrame, endFrame) {
        resumeAfterScrub = false;
        transportIntent = 1;
        cancelPendingPlayback();
        playbackRangeStart = Math.max(0, Math.round(startFrame));
        playbackRangeEnd = Math.max(playbackRangeStart + 1, Math.round(endFrame));
        pendingPlaybackFrame = playbackRangeStart;
        pendingPlaybackMode = 2;
        Qt.callLater(root.attemptPendingPlayback);
    }

    function stopPreview() {
        pause();
        clearPlaybackRange();
        seek(0);
    }

    function beginScrub() {
        resumeAfterScrub = playbackActive;
        resumePlaybackMode = pendingPlaybackMode === 2 || playbackRangeStart >= 0
            ? 2 : preview.playbackRate < 0 ? -1 : 1;
        transportIntent = 0;
        cancelPendingPlayback();
        scrubFrame = navigationPosition;
        preview.pause();
    }

    function endScrub() {
        if (!resumeAfterScrub)
            return;
        resumeAfterScrub = false;
        transportIntent = 1;
        if (playbackRangeStart >= 0 && playbackRangeEnd > playbackRangeStart) {
            pendingPlaybackFrame = Math.max(playbackRangeStart, Math.min(playbackRangeEnd - 1, scrubFrame));
            pendingPlaybackMode = 2;
            Qt.callLater(root.attemptPendingPlayback);
        } else if (resumePlaybackMode < 0) {
            playReversePreviewFrom(scrubFrame);
        } else {
            playPreviewFrom(scrubFrame);
        }
    }

    function resetViewport() {
        viewportZoom = 1.0;
        viewportPanX = 0;
        viewportPanY = 0;
    }

    function seek(frame) {
        const resumePendingMode = playbackRequested && transportIntent === 1 ? pendingPlaybackMode : 0;
        cancelPendingPlayback();
        scrubFrame = boundedPlaybackFrame(frame);
        if (playbackRangeStart >= 0 && (scrubFrame < playbackRangeStart || scrubFrame >= playbackRangeEnd))
            clearPlaybackRange();
        requestedSeekFrame = scrubFrame;
        seekPending = true;
        if (resumePendingMode !== 0) {
            pendingPlaybackMode = resumePendingMode === 2 && playbackRangeStart < 0 ? 1 : resumePendingMode;
            pendingPlaybackFrame = scrubFrame;
            Qt.callLater(root.attemptPendingPlayback);
        } else {
            preview.seek(scrubFrame);
        }
    }

    function stepFrames(frames) {
        pause();
        clearPlaybackRange();
        seek(navigationPosition + frames);
    }

    function shuttle(direction) {
        const active = playbackActive;
        const nextRate = active && playbackRate * direction > 0
            ? direction * Math.min(4, Math.abs(playbackRate) * 2) : direction;
        if (active && nextRate === playbackRate)
            return;
        if (active && playbackRangeStart < 0) {
            transportIntent = 1;
            if (!playbackRequested) {
                pendingPlaybackFrame = navigationPosition;
                pendingPlaybackSubmitted = true;
            }
            pendingPlaybackMode = direction;
            // The native rate command already continues playback at its current
            // position. Sending another seek/play here would restart it twice.
            playbackRate = nextRate;
        } else {
            playbackRate = nextRate;
            if (direction < 0)
                playReversePreview();
            else
                playPreview();
        }
    }

    function pause() {
        resumeAfterScrub = false;
        transportIntent = 0;
        cancelPendingPlayback();
        preview.pause();
    }

    function resetPlayback() {
        pause();
        clearPlaybackRange();
        seekPending = false;
    }

    onPlaybackReadyChanged: if (playbackReady && playbackRequested)
        Qt.callLater(root.attemptPendingPlayback)

    DragHandler {
        id: previewPanHandler
        target: null
        acceptedButtons: Qt.MiddleButton
        property real startX: 0
        property real startY: 0
        onActiveChanged: {
            if (active) {
                startX = root.viewportPanX;
                startY = root.viewportPanY;
            }
        }
        onTranslationChanged: {
            if (active) {
                root.viewportPanX = startX + translation.x;
                root.viewportPanY = startY + translation.y;
            }
        }
    }

    WheelHandler {
        onWheel: function (event) {
            var factor = event.angleDelta.y > 0 ? 1.12 : 1 / 1.12;
            root.viewportZoom = Math.max(0.5, Math.min(4.0, root.viewportZoom * factor));
            event.accepted = true;
        }
    }

    Rectangle {
        anchors.fill: parent
        gradient: Gradient {
            orientation: Gradient.Vertical
            GradientStop {
                position: 0.0
                color: root.videoFullscreen ? "black" : Theme.window
            }
            GradientStop {
                position: 1.0
                color: root.videoFullscreen ? "black" : Theme.surfaceSunken
            }
        }
    }

    Item {
        id: previewStage
        anchors.left: parent.left
        anchors.right: parent.right
        anchors.top: parent.top
        anchors.bottom: root.videoFullscreen ? root.bottom : previewControlBar.top
    }

    Rectangle {
        id: previewSurface
        objectName: "previewSurface"
        anchors.centerIn: previewStage
        readonly property real targetAspectRatio: Math.max(1, root.profileWidth) / Math.max(1, root.profileHeight)
        readonly property real maximumWidth: root.videoFullscreen ? previewStage.width
            : Math.max(1, Math.min(previewStage.width - 72, 1080))
        readonly property real maximumHeight: root.videoFullscreen ? previewStage.height
            : Math.max(1, previewStage.height - 44)
        width: Math.min(maximumWidth, maximumHeight * targetAspectRatio)
        height: width / targetAspectRatio
        scale: root.videoFullscreen ? 1 : root.viewportZoom
        transform: Translate {
            x: root.videoFullscreen ? 0 : root.viewportPanX
            y: root.videoFullscreen ? 0 : root.viewportPanY
        }
        color: Theme.previewSurface
        border.color: Theme.border
        border.width: root.videoFullscreen ? 0 : 1
        radius: root.videoFullscreen ? 0 : Theme.radiusSmall
        clip: true

        MltPreviewItem {
            id: preview
            objectName: "previewPlayer"
            anchors.fill: parent
            anchors.margins: root.videoFullscreen ? 0 : 1
            source: root.source
            runtimeRoot: root.runtimeRoot
            mltLibrary: root.mltLibrary
            mltRepository: root.mltRepository
            mltData: root.mltData
            hdrEnabled: root.hdrEnabled
            volume: root.previewMuted ? 0.0 : root.previewVolume
            onDroppedFramesChanged: root.droppedFramesReported(droppedFrames)
            onBufferingChanged: {
                if (buffering) {
                    bufferingDelay.restart();
                } else {
                    bufferingDelay.stop();
                    bufferingNotice.visible = false;
                }
            }
            onHdrActiveChanged: root.hdrActiveReported(hdrActive)
            onDurationChanged: {
                if (preview.duration <= 0) {
                    root.pendingPlaybackSubmitted = false;
                    if (!root.playbackRequested)
                        root.transportIntent = -1;
                } else if (root.playbackRequested)
                    Qt.callLater(root.attemptPendingPlayback);
            }
            onErrorStringChanged: if (errorString.length > 0)
                root.resetPlayback()
            onPositionChanged: {
                if (root.seekPending) {
                    if (position !== root.boundedPlaybackFrame(root.requestedSeekFrame))
                        return;
                    root.seekPending = false;
                }
                if (root.playbackRequested && !root.pendingPlaybackSubmitted)
                    return;
                root.confirmPendingPlaybackProgress();
                const start = root.playbackRangeStart >= 0 ? root.playbackRangeStart : 0;
                const end = root.playbackRangeEnd > start ? root.playbackRangeEnd : preview.duration;
                const lastFrame = Math.max(start, end - 1);
                if (preview.playbackRate >= 0 && preview.position >= lastFrame) {
                    root.pause();
                    if (root.playbackRangeStart >= 0)
                        root.clearPlaybackRange();
                } else if (preview.playbackRate < 0 && preview.position <= start) {
                    root.pause();
                }
            }
        }

        TapHandler {
            objectName: "previewPlaybackTap"
            acceptedButtons: Qt.LeftButton
            gesturePolicy: TapHandler.DragThreshold
            enabled: root.playbackReady
            onTapped: root.togglePlayback()
        }

        Timer {
            id: bufferingDelay
            interval: 300
            repeat: false
            onTriggered: bufferingNotice.visible = preview.buffering
        }

        Rectangle {
            id: bufferingNotice
            objectName: "previewBufferingNotice"
            anchors.centerIn: parent
            visible: false
            width: bufferingText.implicitWidth + 24
            height: 34
            radius: 17
            color: Theme.overlay
            border.color: Theme.borderStrong
            z: 40
            Text {
                id: bufferingText
                anchors.centerIn: parent
                text: preview.bufferedFrames > 0 ? qsTr("正在准备画面 · 已缓冲 %1 帧").arg(preview.bufferedFrames) : qsTr("正在准备画面")
                color: Theme.textStrong
                font.pixelSize: Theme.fontSizeCaption
            }
        }

        PreviewTransformOverlay {
            anchors.fill: parent
            previewPosition: preview.position
            interactionVisible: root.transformInteractionEnabled && !root.exportPreviewActive
                && !root.videoFullscreen
        }

        PreviewExportOverlay {
            anchors.fill: parent
            active: root.exportPreviewActive
            watermark: root.watermarkPreview
            watermarkSource: root.watermarkSource
            subtitleRenderSpecs: root.playbackReady ? root.subtitleRenderSpecs : []
            profileWidth: root.profileWidth
            profileHeight: root.profileHeight
        }

        Column {
            anchors.centerIn: parent
            visible: root.source.length === 0 || root.loading || preview.errorString.length > 0
                || ["preparing", "failed", "cancelled", "paused"].indexOf(root.preparationState) >= 0
            width: Math.min(parent.width - 40, 520)
            spacing: 10
            BusyIndicator {
                objectName: "previewLoadingIndicator"
                anchors.horizontalCenter: parent.horizontalCenter
                visible: root.loading
                running: visible
            }
            Text {
                objectName: "previewStateMessage"
                width: parent.width
                text: preview.errorString.length > 0 ? qsTr("预览不可用：") + preview.errorString
                    : root.preparationState === "preparing" ? qsTr("正在准备预览…")
                    : root.loading ? qsTr("正在载入视频…")
                    : root.preparationState === "failed" ? qsTr("预览准备失败")
                        + (root.preparationError.length ? "：" + root.preparationError : "")
                    : root.preparationState === "cancelled" ? qsTr("预览准备已取消")
                    : root.preparationState === "paused" ? qsTr("预览准备已暂停")
                    : qsTr("把素材添加到时间线开始创作")
                color: Theme.textMuted
                font.pixelSize: Theme.fontSizeBodyLarge
                wrapMode: Text.WordWrap
                horizontalAlignment: Text.AlignHCenter
            }
            AppButton {
                objectName: "retryPreviewButton"
                anchors.horizontalCenter: parent.horizontalCenter
                visible: root.preparationState === "failed" || root.preparationState === "cancelled"
                    || preview.errorString.length > 0
                text: qsTr("重试预览")
                onClicked: {
                    if (preview.errorString.length > 0)
                        preview.reloadToken += 1;
                    else
                        root.retryRequested();
                }
            }
            AppButton {
                anchors.horizontalCenter: parent.horizontalCenter
                visible: root.preparationState === "paused" || root.preparationState === "failed"
                text: qsTr("任务中心")
                onClicked: root.tasksRequested()
            }
        }

        Rectangle {
            anchors.top: parent.top
            anchors.right: parent.right
            anchors.margins: 8
            width: hdrPreviewLabel.implicitWidth + 14
            height: 24
            radius: 12
            color: Theme.warningSoft
            visible: root.hdrEnabled
            Text {
                id: hdrPreviewLabel
                anchors.centerIn: parent
                text: preview.hdrActive ? qsTr("HDR 预览") : qsTr("HDR 项目 / SDR 预览")
                color: Theme.text
                font.pixelSize: Theme.fontSizeCaption
            }
        }
    }

    PreviewTransportControls {
        id: previewControlBar
        viewport: root
        preview: preview
        visible: !root.videoFullscreen || root.fullscreenControlsVisible
        z: 50
    }
}
