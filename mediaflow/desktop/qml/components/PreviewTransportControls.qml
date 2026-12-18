import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import ".."
import "../TimeDisplay.js" as TimeDisplay

Rectangle {
    id: controls
    objectName: "previewControlBar"
    required property var viewport
    required property var preview
    readonly property bool keepVisible: controlsHover.hovered || positionSlider.pressed
        || playbackRateControl.popup.visible || volumePopup.visible || zoomPopup.visible
    anchors.left: parent.left
    anchors.right: parent.right
    anchors.bottom: parent.bottom
    height: positionSlider.height + 44
    color: Theme.surface

    HoverHandler { id: controlsHover }

    Rectangle {
        anchors.left: parent.left
        anchors.right: parent.right
        anchors.top: parent.top
        height: 1
        color: Theme.divider
    }

    AppSlider {
        id: positionSlider
        objectName: "previewPositionSlider"
        anchors.left: parent.left
        anchors.right: parent.right
        anchors.top: parent.top
        anchors.leftMargin: 12
        anchors.rightMargin: 12
        height: 32
        from: 0
        to: Math.max(0, preview.duration - 1)
        value: preview.position
        enabled: controls.viewport.playbackReady
        onPressedChanged: pressed ? controls.viewport.beginScrub() : controls.viewport.endScrub()
        onMoved: controls.viewport.seek(Math.round(value))
        Accessible.name: qsTr("播放位置")
    }

    Item {
        objectName: "previewControlsRow"
        anchors.left: controls.left
        anchors.right: controls.right
        anchors.top: positionSlider.bottom
        anchors.bottom: controls.bottom

        RowLayout {
            anchors.fill: parent
            anchors.leftMargin: 12
            anchors.rightMargin: 12
            spacing: 6
            AppIconButton {
                objectName: "previewPlayButton"
                iconName: controls.viewport.playbackActive ? "pause" : "play"
                compact: true
                Accessible.name: controls.viewport.playbackActive ? qsTr("暂停") : qsTr("播放")
                toolTipText: controls.viewport.loading ? qsTr("正在载入视频…")
                    : Accessible.name + qsTr("（空格）")
                primary: true
                enabled: controls.viewport.playbackReady || preview.playing || controls.viewport.playbackRequested
                onClicked: controls.viewport.togglePlayback()
            }
            AppIconButton {
                objectName: "previewStopButton"
                iconName: "stop"
                compact: true
                flat: true
                Accessible.name: qsTr("停止并回到开头")
                toolTipText: Accessible.name
                enabled: controls.viewport.playbackReady || controls.viewport.playbackActive
                onClicked: controls.viewport.stopPreview()
            }
            AppIconButton {
                objectName: "previewPreviousButton"
                iconName: "previous"
                compact: true
                flat: true
                Accessible.name: qsTr("上一帧")
                toolTipText: Accessible.name
                enabled: controls.viewport.playbackReady
                onClicked: controls.viewport.stepFrames(-1)
            }
            Text {
                objectName: "previewTimeDisplay"
                Layout.fillWidth: true
                Layout.minimumWidth: 0
                text: TimeDisplay.format(preview.position, controls.viewport.fpsNumerator,
                        controls.viewport.fpsDenominator) + " / "
                    + TimeDisplay.format(controls.viewport.displayDuration, controls.viewport.fpsNumerator,
                        controls.viewport.fpsDenominator)
                color: Theme.textMuted
                font.family: Theme.monoFontFamily
                font.pixelSize: Theme.fontSizeCaption
                elide: Text.ElideRight
            }
            AppComboBox {
                id: playbackRateControl
                objectName: "previewPlaybackRate"
                Layout.preferredWidth: 70
                textRole: "label"
                valueRole: "value"
                model: [
                    {
                        label: "1×",
                        value: 1.0
                    },
                    {
                        label: "1.25×",
                        value: 1.25
                    },
                    {
                        label: "1.5×",
                        value: 1.5
                    },
                    {
                        label: "1.75×",
                        value: 1.75
                    },
                    {
                        label: "2×",
                        value: 2.0
                    },
                    {
                        label: "2.5×",
                        value: 2.5
                    },
                    {
                        label: "3×",
                        value: 3.0
                    },
                    {
                        label: "4×",
                        value: 4.0
                    }
                ]
                currentIndex: Math.max(0, model.findIndex(function (item) {
                    return item.value === Math.abs(preview.playbackRate);
                }))
                onActivated: preview.playbackRate = Number(currentValue)
                Accessible.name: qsTr("播放速度")
            }
            AppIconButton {
                id: volumeButton
                objectName: "previewMuteButton"
                iconName: controls.viewport.previewMuted || controls.viewport.previewVolume <= 0 ? "mute" : "volume"
                compact: true
                flat: true
                Accessible.name: controls.viewport.previewMuted ? qsTr("取消静音") : qsTr("静音")
                toolTipText: Accessible.name
                onClicked: controls.viewport.toggleMute()
                onHoveredChanged: {
                    if (hovered) {
                        volumeCloseTimer.stop();
                        volumePopup.open();
                    } else {
                        volumeCloseTimer.restart();
                    }
                }
            }
            AppPopover {
                id: volumePopup
                objectName: "previewVolumePopup"
                parent: volumeButton
                x: (volumeButton.width - width) / 2
                y: -height - 8
                width: 152
                contentItem: AppSlider {
                    objectName: "previewVolumeSlider"
                    implicitHeight: 32
                    from: 0
                    to: 1
                    stepSize: 0.01
                    value: controls.viewport.previewMuted ? 0 : controls.viewport.previewVolume
                    onMoved: {
                        controls.viewport.previewVolume = value;
                        controls.viewport.previewMuted = value <= 0;
                        if (value > 0)
                            controls.viewport.previewVolumeBeforeMute = value;
                    }
                    Accessible.name: qsTr("预览音量")
                    HoverHandler {
                        id: volumeHover
                        onHoveredChanged: hovered ? volumeCloseTimer.stop() : volumeCloseTimer.restart()
                    }
                }
            }
            Text {
                visible: preview.droppedFrames > 0
                text: qsTr("掉帧 ") + preview.droppedFrames
                color: Theme.warning
                font.pixelSize: Theme.fontSizeCaption
            }
            AppButton {
                id: zoomButton
                objectName: "previewZoomButton"
                text: Math.round(controls.viewport.viewportZoom * 100) + "%"
                compact: true
                quiet: true
                Accessible.name: qsTr("画面缩放")
                ToolTip.visible: hovered
                ToolTip.text: Accessible.name
                onClicked: zoomPopup.open()
            }
            AppPopover {
                id: zoomPopup
                objectName: "previewZoomPopup"
                parent: zoomButton
                x: Math.min((zoomButton.width - width) / 2,
                    controls.width - zoomButton.mapToItem(controls, 0, 0).x - width - 12)
                y: -height - 8
                width: 160
                contentItem: RowLayout {
                    spacing: 6
                    AppIconButton {
                        objectName: "previewZoomOutButton"
                        iconName: "zoom-out"
                        compact: true
                        flat: true
                        Accessible.name: qsTr("缩小预览")
                        toolTipText: Accessible.name
                        onClicked: controls.viewport.viewportZoom = Math.max(0.5, controls.viewport.viewportZoom / 1.2)
                    }
                    AppButton {
                        objectName: "previewZoomReset"
                        Layout.fillWidth: true
                        text: "100%"
                        compact: true
                        quiet: true
                        Accessible.name: qsTr("重置预览视图")
                        ToolTip.visible: hovered
                        ToolTip.text: Accessible.name
                        onClicked: controls.viewport.resetViewport()
                    }
                    AppIconButton {
                        objectName: "previewZoomInButton"
                        iconName: "zoom-in"
                        compact: true
                        flat: true
                        Accessible.name: qsTr("放大预览")
                        toolTipText: Accessible.name
                        onClicked: controls.viewport.viewportZoom = Math.min(4, controls.viewport.viewportZoom * 1.2)
                    }
                }
            }
            AppIconButton {
                objectName: "previewFullscreenButton"
                iconName: controls.viewport.videoFullscreen ? "fullscreen-exit" : "fullscreen"
                compact: true
                flat: true
                Accessible.name: controls.viewport.videoFullscreen ? qsTr("退出视频全屏") : qsTr("视频全屏")
                toolTipText: Accessible.name + (controls.viewport.videoFullscreen ? " (Esc)" : "")
                enabled: controls.viewport.playbackReady || controls.viewport.videoFullscreen
                onClicked: controls.viewport.toggleVideoFullscreen()
            }
        }
    }

    Timer {
        id: volumeCloseTimer
        interval: 300
        onTriggered: {
            if (!volumeButton.hovered && !volumeHover.hovered)
                volumePopup.close();
        }
    }
}
