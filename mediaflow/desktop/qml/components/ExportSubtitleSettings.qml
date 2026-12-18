import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import ".."

ColumnLayout {
    id: root

    property bool videoEnabled: true
    property var selectedTracks: []
    property var trackOverrides: ({})
    property string styleTrackId: ""
    readonly property var trackOptions: mediaflow.exportController.subtitleTrackOptions
    readonly property var selectedOptions: trackOptions.filter(function(item) {
        return root.selectedTracks.indexOf(String(item.value)) >= 0
    })
    readonly property bool modalOpen: removeStyleDialog.opened
    property var builtInPresets: mediaflow.settingsController.builtInSubtitleStylePresets
    readonly property var defaultStyle: root.builtInPresets.find(function(preset) {
        return preset.id === "classic-white"
    }).style
    property var presetOptions: {
        const values = root.builtInPresets.slice()
        const custom = mediaflow.settingsController.settingsData.subtitleStylePresets || []
        for (var index = 0; index < custom.length; ++index) {
            values.push({
                id: String(custom[index].id),
                name: String(custom[index].name),
                custom: true,
                style: custom[index].style
            })
        }
        return values
    }

    Layout.fillWidth: true
    visible: videoEnabled
    spacing: 8

    AppConfirmationDialog {
        id: removeStyleDialog
        onConfirmed: function (presetId) {
            if (presetId.length > 0)
                mediaflow.settingsController.removeSubtitleStylePreset(presetId)
        }
    }

    function currentStyle() {
        return {
            font_family: subtitleFont.text.trim(),
            font_size: Number(subtitleFontSize.value),
            font_color: subtitleColor.text.trim(),
            bold: subtitleBold.checked,
            italic: subtitleItalic.checked,
            outline_size: Number(subtitleOutlineSize.value),
            shadow_size: Number(subtitleShadowSize.value),
            outline_color: subtitleOutlineColor.text.trim(),
            background_enabled: subtitleBackground.checked,
            background_color: subtitleBackgroundColor.text.trim(),
            background_opacity: Number(subtitleBackgroundOpacity.value) / 100,
            background_padding: Number(subtitleBackgroundPadding.value),
            position_x: Number(subtitlePositionX.value) / 100,
            position_y: Number(subtitlePositionY.value) / 100,
            alignment: String(subtitleAlignment.currentValue),
            multiline_alignment: String(subtitleMultilineAlignment.currentValue)
        }
    }

    function captureStyle() {
        if (!root.styleTrackId.length)
            return
        const next = Object.assign({}, root.trackOverrides)
        if (styleOverride.checked)
            next[root.styleTrackId] = root.currentStyle()
        else
            delete next[root.styleTrackId]
        root.trackOverrides = next
    }

    function selectStyleTrack(trackId) {
        root.captureStyle()
        root.styleTrackId = String(trackId || "")
        const item = root.trackOptions.find(function(option) {
            return String(option.value) === root.styleTrackId
        })
        styleOverride.checked = Boolean(root.trackOverrides[root.styleTrackId])
        root.applyStyle(root.trackOverrides[root.styleTrackId] || (item ? item.style : root.defaultStyle))
        const index = styleTrack.indexOfValue(root.styleTrackId)
        if (index >= 0)
            styleTrack.currentIndex = index
    }

    function setTrackSelected(trackId, selected) {
        root.captureStyle()
        const next = root.selectedTracks.filter(function(id) { return id !== trackId })
        if (selected)
            next.push(trackId)
        root.selectedTracks = next
        if (next.indexOf(root.styleTrackId) < 0)
            root.selectStyleTrack(next.length ? next[0] : "")
    }

    function exportOptions() {
        root.captureStyle()
        return {subtitleBurnIn: root.selectedTracks.map(function(trackId) {
            return {track_id: trackId, style: root.trackOverrides[trackId] || null}
        })}
    }

    function fontAvailable(fontFamily) {
        for (let index = 0; index < mediaflow.exportController.subtitleFontOptions.length; ++index) {
            const option = mediaflow.exportController.subtitleFontOptions[index]
            if (option.value === fontFamily)
                return option.available
        }
        return false
    }

    function applyStyle(style) {
        style = Object.assign({}, root.defaultStyle, style || {})
        subtitleFont.text = style.font_family
        subtitleFontSize.value = Number(style.font_size)
        subtitleColor.text = style.font_color
        subtitleBold.checked = Boolean(style.bold)
        subtitleItalic.checked = Boolean(style.italic)
        subtitleOutlineSize.value = Number(style.outline_size)
        subtitleShadowSize.value = Number(style.shadow_size)
        subtitleOutlineColor.text = style.outline_color
        subtitleBackground.checked = Boolean(style.background_enabled)
        subtitleBackgroundColor.text = style.background_color
        subtitleBackgroundOpacity.value = Math.round(Number(style.background_opacity) * 100)
        subtitleBackgroundPadding.value = Number(style.background_padding)
        subtitlePositionX.value = Math.round(Number(style.position_x) * 100)
        subtitlePositionY.value = Math.round(Number(style.position_y) * 100)
        const alignmentIndex = subtitleAlignment.indexOfValue(style.alignment)
        if (alignmentIndex >= 0)
            subtitleAlignment.currentIndex = alignmentIndex
        const multilineIndex = subtitleMultilineAlignment.indexOfValue(
            style.multiline_alignment)
        if (multilineIndex >= 0)
            subtitleMultilineAlignment.currentIndex = multilineIndex
    }

    function restore(value) {
        root.styleTrackId = ""
        const selections = value.subtitle_burn_in || []
        const overrides = ({})
        selections.forEach(function(item) {
            if (item.style)
                overrides[String(item.track_id)] = item.style
        })
        root.trackOverrides = overrides
        root.selectedTracks = selections.map(function(item) { return String(item.track_id) })
        root.selectStyleTrack(root.selectedTracks.length ? root.selectedTracks[0] : "")
    }

    Text {
        text: qsTr("烧录字幕")
        color: Theme.text
        font.pixelSize: Theme.fontSizeBody
        font.weight: Font.DemiBold
    }
    Repeater {
        model: root.trackOptions
        delegate: AppCheckBox {
            required property var modelData
            objectName: "exportBurnSubtitleTrack-" + String(modelData.value)
            text: modelData.label + (modelData.available ? "" : qsTr("（已隐藏或未独奏）"))
            checked: root.selectedTracks.indexOf(String(modelData.value)) >= 0
            enabled: Boolean(modelData.available) || checked
            onClicked: root.setTrackSelected(String(modelData.value), checked)
        }
    }
    AppComboBox {
        id: styleTrack
        objectName: "exportSubtitleStyleTrack"
        Layout.fillWidth: true
        model: root.selectedOptions
        textRole: "label"
        valueRole: "value"
        onActivated: root.selectStyleTrack(String(currentValue))
    }
    AppCheckBox {
        id: styleOverride
        objectName: "exportSubtitleStyleOverride"
        text: qsTr("为该轨单独设置导出样式")
        enabled: root.styleTrackId.length > 0
        onClicked: {
            root.captureStyle()
            if (!checked) {
                const item = root.trackOptions.find(function(option) {
                    return String(option.value) === root.styleTrackId
                })
                root.applyStyle(item ? item.style : root.defaultStyle)
            }
        }
    }
    ColumnLayout {
        Layout.fillWidth: true
        enabled: root.styleTrackId.length > 0 && styleOverride.checked
    Text {
        text: qsTr("字幕样式")
        color: Theme.text
        font.pixelSize: Theme.fontSizeBody
        font.weight: Font.DemiBold
    }
    AppComboBox {
        id: subtitleStylePreset
        Layout.fillWidth: true
        model: root.presetOptions
        textRole: "name"
        valueRole: "id"
        onActivated: root.applyStyle(model[currentIndex].style)
    }
    RowLayout {
        Layout.fillWidth: true
        AppTextField {
            id: subtitleStylePresetName
            Layout.fillWidth: true
            placeholderText: qsTr("新样式预设名称")
        }
        AppButton {
            text: qsTr("保存样式")
            enabled: subtitleStylePresetName.text.trim().length > 0
            onClicked: {
                mediaflow.settingsController.saveSubtitleStylePreset(
                    subtitleStylePresetName.text,
                    JSON.stringify(root.currentStyle()))
                subtitleStylePresetName.clear()
            }
        }
        AppButton {
            text: qsTr("移除样式")
            danger: true
            visible: subtitleStylePreset.currentIndex >= 0
                && root.presetOptions[subtitleStylePreset.currentIndex].custom
            onClicked: removeStyleDialog.request(
                String(subtitleStylePreset.currentValue),
                qsTr("移除这个字幕样式？"),
                qsTr("自定义样式预设会永久移除，无法撤销。已经保存到导出预设中的样式参数不会改变。"),
                qsTr("永久移除"))
        }
    }
    RowLayout {
        Layout.fillWidth: true
        AppTextField {
            id: subtitleFont
            objectName: "exportSubtitleFont"
            Layout.fillWidth: true
            text: root.defaultStyle.font_family
            placeholderText: qsTr("字体名称")
        }
        AppComboBox {
            Layout.preferredWidth: 150
            textRole: "label"
            valueRole: "value"
            model: mediaflow.exportController.subtitleFontOptions
            onActivated: subtitleFont.text = String(currentValue)
        }
    }
    Text {
        Layout.fillWidth: true
        visible: subtitleFont.text.trim().length > 0
            && !root.fontAvailable(subtitleFont.text.trim())
        text: qsTr("字体“%1”当前不可用，导出时可能使用替代字体。").arg(subtitleFont.text.trim())
        color: Theme.warning
        font.pixelSize: Theme.fontSizeCaption
        wrapMode: Text.WordWrap
    }
    RowLayout {
        Layout.fillWidth: true
        Text { text: qsTr("字号"); color: Theme.textMuted; font.pixelSize: Theme.fontSizeCaption }
        AppSpinBox { id: subtitleFontSize; objectName: "exportSubtitleFontSize"; Layout.fillWidth: true; from: 8; to: 240; value: root.defaultStyle.font_size; editable: true }
        Text { text: qsTr("描边"); color: Theme.textMuted; font.pixelSize: Theme.fontSizeCaption }
        AppSpinBox { id: subtitleOutlineSize; Layout.fillWidth: true; from: 0; to: 30; value: root.defaultStyle.outline_size; editable: true }
        Text { text: qsTr("阴影"); color: Theme.textMuted; font.pixelSize: Theme.fontSizeCaption }
        AppSpinBox { id: subtitleShadowSize; Layout.fillWidth: true; from: 0; to: 30; value: root.defaultStyle.shadow_size; editable: true }
    }
    RowLayout {
        Layout.fillWidth: true
        AppTextField { id: subtitleColor; objectName: "exportSubtitleColor"; Layout.fillWidth: true; text: "#FFFFFF"; placeholderText: qsTr("文字颜色 #RRGGBB") }
        AppTextField { id: subtitleOutlineColor; Layout.fillWidth: true; text: "#000000"; placeholderText: qsTr("描边颜色 #RRGGBB") }
    }
    RowLayout {
        Layout.fillWidth: true
        AppCheckBox { id: subtitleBold; text: qsTr("粗体"); checked: root.defaultStyle.bold }
        AppCheckBox { id: subtitleItalic; text: qsTr("斜体") }
        AppCheckBox { id: subtitleBackground; text: qsTr("字幕底色") }
    }
    RowLayout {
        Layout.fillWidth: true
        visible: subtitleBackground.checked
        AppTextField { id: subtitleBackgroundColor; Layout.fillWidth: true; text: "#000000"; placeholderText: qsTr("底色 #RRGGBB") }
        Text { text: qsTr("透明度"); color: Theme.textMuted; font.pixelSize: Theme.fontSizeCaption }
        AppSpinBox { id: subtitleBackgroundOpacity; Layout.fillWidth: true; from: 0; to: 100; value: 0; editable: true }
        Text { text: qsTr("内边距"); color: Theme.textMuted; font.pixelSize: Theme.fontSizeCaption }
        AppSpinBox { id: subtitleBackgroundPadding; Layout.fillWidth: true; from: 0; to: 100; value: 5; editable: true }
    }
    RowLayout {
        Layout.fillWidth: true
        Text { text: "X%"; color: Theme.textMuted; font.pixelSize: Theme.fontSizeCaption }
        AppSpinBox { id: subtitlePositionX; Layout.fillWidth: true; from: 0; to: 100; value: 50; editable: true }
        Text { text: "Y%"; color: Theme.textMuted; font.pixelSize: Theme.fontSizeCaption }
        AppSpinBox { id: subtitlePositionY; Layout.fillWidth: true; from: 0; to: 100; value: Math.round(root.defaultStyle.position_y * 100); editable: true }
        AppComboBox {
            id: subtitleAlignment
            currentIndex: ["left", "center", "right"].indexOf(root.defaultStyle.alignment)
            Layout.fillWidth: true
            textRole: "label"
            valueRole: "value"
            model: [
                {label: qsTr("左对齐"), value: "left"},
                {label: qsTr("居中"), value: "center"},
                {label: qsTr("右对齐"), value: "right"}
            ]
        }
        AppComboBox {
            id: subtitleMultilineAlignment
            Layout.fillWidth: true
            textRole: "label"
            valueRole: "value"
            model: [
                {label: qsTr("多行顶部对齐"), value: "top"},
                {label: qsTr("多行居中对齐"), value: "center"},
                {label: qsTr("多行底部对齐"), value: "bottom"}
            ]
            currentIndex: ["top", "center", "bottom"].indexOf(root.defaultStyle.multiline_alignment)
        }
    }
    }
}
