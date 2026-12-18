import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import "."
import "components"

ColumnLayout {
    id: root
    objectName: "transcriptWorkspace"
    property int playheadFrame: 0
    property bool playbackActive: false
    property bool preferencesReady: false
    Component.onCompleted: {
        transcriptTabs.currentIndex = mediaflow.workspaceSettingsController.panelViewPreferences().transcript_section;
        preferencesReady = true;
    }
    readonly property bool modalOpen: translationPanel.modalOpen
    signal importRequested
    signal seekRequested(int frame)

    spacing: 9

    AppTabBar {
        id: transcriptTabs
        objectName: "transcriptWorkspaceTabs"
        onCurrentIndexChanged: if (root.preferencesReady)
            mediaflow.workspaceSettingsController.rememberPanelPreference("transcript_section", currentIndex)
        Layout.fillWidth: true
        AppTabButton { objectName: "transcriptSection_transcribe"; text: qsTr("转写") }
        AppTabButton { objectName: "transcriptSection_subtitle"; text: qsTr("字幕") }
        AppTabButton { objectName: "transcriptSection_translate"; text: qsTr("翻译") }
        AppTabButton { objectName: "transcriptSection_glossary"; text: qsTr("术语表") }
        AppTabButton { objectName: "transcriptSection_dubbing"; text: qsTr("多人配音") }
    }

    StackLayout {
        Layout.fillWidth: true
        Layout.fillHeight: true
        currentIndex: transcriptTabs.currentIndex <= 1
            ? transcriptTabs.currentIndex
            : transcriptTabs.currentIndex <= 3 ? 2 : 3

        TranscriptPanel {
            onModeRequested: function (mode) {
                if (mode === "subtitle")
                    transcriptTabs.currentIndex = 1;
                else if (mode === "translate")
                    transcriptTabs.currentIndex = 2;
            }
        }
        SubtitlePanel {
            playheadFrame: root.playheadFrame
            playbackActive: root.playbackActive
            onModeRequested: function (mode) {
                if (mode === "transcript")
                    transcriptTabs.currentIndex = 0;
                else if (mode === "translate")
                    transcriptTabs.currentIndex = 2;
            }
            onImportRequested: root.importRequested()
            onSeekRequested: function (frame) { root.seekRequested(frame); }
        }
        TranslationPanel {
            id: translationPanel
            objectName: "translationSectionPanel"
            sectionIndex: Math.max(0, transcriptTabs.currentIndex - 2)
            showSectionTabs: false
            onModeRequested: function (mode) {
                if (mode === "transcript")
                    transcriptTabs.currentIndex = 0;
            }
            onImportRequested: root.importRequested()
        }
        DubbingPanel {}
    }
}
