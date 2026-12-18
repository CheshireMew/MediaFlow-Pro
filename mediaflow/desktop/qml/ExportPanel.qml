import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import QtQuick.Window
import "."
import "components"

ColumnLayout {
    id: root
    objectName: "exportPanel"
    property var formats: mediaflow.exportController.exportFormatOptions
    property var previewOptions: ({})
    property var taskData: ({})
    readonly property bool taskActive: taskData.status === "pending"
        || taskData.status === "running" || taskData.status === "paused"
    readonly property bool canStartTasks: Boolean(mediaflow.workspaceViewController.actionCapabilities.canStartTasks)
    readonly property bool canExportSequence: root.canStartTasks
        && mediaflow.exportController.canExportSequence
    readonly property bool canExportCurrentSettings: root.canExportSequence
        && exportSettings.selectedEncoderAvailable
    readonly property bool modalOpen: exportSettings.modalOpen
    signal previewConfigurationChanged(var options)
    property bool presetReady: false
    property string presetIdentity: ""
    onPresetReadyChanged: if (presetReady) Qt.callLater(function () {
        exportSettings.lastPreviewSignature = "";
        exportSettings.publishPreviewOptions();
    })
    spacing: 10
    function selectedFormat() {
        return exportTarget.selectedFormat
    }
    function restorePreset() {
        const value = mediaflow.exportController.exportPresetData
        const identity = mediaflow.workspaceViewController.projectPath + "/"
            + mediaflow.workspaceViewController.activeSequenceId + "/" + JSON.stringify(value);
        if (presetReady && presetIdentity === identity)
            return
        presetReady = false;
        presetIdentity = identity;
        if (!value || !value.format) {
            Qt.callLater(function() {
                exportSettings.restore(value || {});
                root.presetReady = true;
            });
            return;
        }
        const advanced = value.advanced || {}
        for (var index = 0; index < root.formats.length; ++index) {
            const candidate = root.formats[index]
            if (candidate.value !== value.format)
                continue
            if (candidate.value === "audio" && candidate.container !== value.container)
                continue
            if (candidate.value === "prores"
                    && Number(candidate.profile) !== Number(advanced.profile ?? 3))
                continue
            exportTarget.currentIndex = index
            break
        }
        Qt.callLater(function() {
            exportSettings.restore(value);
            root.presetReady = true;
        })
    }

    function savePreset() {
        if (presetReady && root.selectedFormat())
            mediaflow.exportController.rememberExportSettings(root.selectedFormat().value,
                exportSettings.exportOptions());
    }

    Connections {
        target: root.Window.window
        function onClosing() { root.savePreset(); }
    }

    function refreshTask() {
        taskData = mediaflow.taskController.latestTask(
            "export", mediaflow.workspaceViewController.activeSequenceId);
    }

    Component.onCompleted: {
        Qt.callLater(root.restorePreset);
        refreshTask();
    }

    Connections {
        target: mediaflow.exportController
        function onProjectStateChanged() { Qt.callLater(root.restorePreset) }
    }
    Connections {
        target: mediaflow.taskController
        function onTasksChanged() { root.refreshTask(); }
    }

    ExportFileDialogs {
        id: exportFileDialogs
        format: root.selectedFormat()
        options: exportSettings.exportOptions()
        actionsEnabled: root.canExportCurrentSettings
    }

    ExportSequenceSummary {
        Layout.fillWidth: true
    }
    ExportTargetBar {
        id: exportTarget
        Layout.fillWidth: true
        formats: root.formats
        taskActive: root.taskActive
        actionsEnabled: root.canExportCurrentSettings
        blockedReason: root.canExportSequence && !exportSettings.selectedEncoderAvailable
            ? qsTr("当前编码器不可用。请切换到软件编码器或其它可用编码器。") : ""
        defaultDirectory: mediaflow.exportController.defaultExportDirectory
        onExportRequested: {
            if (root.canExportCurrentSettings)
                mediaflow.exportController.exportSequenceToDefaultLocation(
                    root.selectedFormat().value,
                    root.selectedFormat().suffix,
                    exportSettings.exportOptions());
        }
        onSaveAsRequested: {
            if (root.canExportCurrentSettings)
                exportFileDialogs.openSequenceDialog();
        }
    }
    RowLayout {
        Layout.fillWidth: true
        AppButton {
            objectName: "exportFcpxmlButton"
            Layout.fillWidth: true
            text: qsTr("导出 FCPXML（Final Cut Pro / DaVinci Resolve）")
            enabled: root.canExportSequence
            onClicked: exportFileDialogs.openFcpxmlDialog()
        }
        AppIconButton {
            id: exportAutomationButton
            objectName: "exportAutomationButton"
            iconName: "more"
            Accessible.name: qsTr("导出自动化操作")
            toolTipText: Accessible.name
            enabled: root.canExportSequence
            AppMenu {
                id: exportAutomationMenu
                y: exportAutomationButton.height + 4
                AppMenuItem {
                    objectName: "copyExportCliRequestButton"
                    text: qsTr("复制当前导出为 CLI 请求")
                    onTriggered: mediaflow.automationController.copyCurrentExportRequest(
                        root.selectedFormat().value,
                        root.selectedFormat().suffix,
                        exportSettings.exportOptions())
                }
            }
            onClicked: exportAutomationMenu.open()
        }
    }
    AppScrollView {
        id: settingsScroll
        Layout.fillWidth: true
        Layout.fillHeight: true
        clip: true
        contentWidth: availableWidth
        ColumnLayout {
            width: settingsScroll.availableWidth
            spacing: 10
            ContextTaskCard {
                objectName: "exportTaskPanel"
                Layout.fillWidth: true
                taskData: root.taskData
                fallbackTitle: qsTr("导出任务")
            }
            ExportHistoryPanel { }
            ExportSettings {
                id: exportSettings
                Layout.fillWidth: true
                format: root.selectedFormat()
                onOptionsChanged: function (options) {
                    root.previewOptions = options;
                    root.previewConfigurationChanged(options);
                    root.savePreset();
                }
            }
        }
    }
}
