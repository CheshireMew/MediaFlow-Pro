import QtQuick
import ".."

Item {
    id: overlay
    property bool active: false
    property var watermark: ({})
    property url watermarkSource: ""
    property var subtitleRenderSpecs: []
    property int profileWidth: 1920
    property int profileHeight: 1080
    property bool layersReady: false

    function syncSubtitleLayers() {
        const specs = overlay.subtitleRenderSpecs
        const ids = specs.map(function(spec) { return String(spec.track_id) })
        for (let index = subtitleLayers.count - 1; index >= 0; --index) {
            if (ids.indexOf(subtitleLayers.get(index).trackId) < 0)
                subtitleLayers.remove(index)
        }
        for (let index = 0; index < specs.length; ++index) {
            const spec = specs[index]
            const trackId = String(spec.track_id)
            let current = -1
            for (let row = 0; row < subtitleLayers.count; ++row) {
                if (subtitleLayers.get(row).trackId === trackId) {
                    current = row
                    break
                }
            }
            const texts = JSON.stringify(spec.texts)
            const style = JSON.stringify(spec.style)
            if (current < 0) {
                subtitleLayers.insert(index, {trackId: trackId, textsJson: texts, styleJson: style})
            } else {
                if (current !== index)
                    subtitleLayers.move(current, index, 1)
                if (subtitleLayers.get(index).textsJson !== texts)
                    subtitleLayers.setProperty(index, "textsJson", texts)
                if (subtitleLayers.get(index).styleJson !== style)
                    subtitleLayers.setProperty(index, "styleJson", style)
            }
        }
    }

    onSubtitleRenderSpecsChanged: if (layersReady) syncSubtitleLayers()
    Component.onCompleted: {
        layersReady = true
        syncSubtitleLayers()
    }
    ListModel { id: subtitleLayers }

    Image {
        id: exportWatermarkPreview
        objectName: "exportWatermarkPreview"
        readonly property real widthRatio: Number(overlay.watermark.width_ratio || 0.2)
        readonly property real heightRatio: Math.min(1.0, overlay.width * widthRatio * Math.max(1, implicitHeight) / (Math.max(1, implicitWidth) * overlay.height))
        readonly property real marginX: overlay.profileHeight > overlay.profileWidth ? 0.045 : 0.03
        readonly property real marginY: overlay.profileHeight > overlay.profileWidth ? 0.035 : 0.05
        readonly property string placement: String(overlay.watermark.position || "TR")
        readonly property real centerXRatio: overlay.watermark.position_x !== null && overlay.watermark.position_x !== undefined ? Number(overlay.watermark.position_x) : placement.indexOf("L") >= 0 ? marginX + widthRatio / 2 : placement.indexOf("R") >= 0 ? 1 - marginX - widthRatio / 2 : 0.5
        readonly property real centerYRatio: overlay.watermark.position_y !== null && overlay.watermark.position_y !== undefined ? Number(overlay.watermark.position_y) : placement.indexOf("T") >= 0 ? marginY + heightRatio / 2 : placement.indexOf("B") >= 0 ? 1 - marginY - heightRatio / 2 : 0.5
        visible: overlay.active && source.toString().length > 0 && Boolean(overlay.watermark.enabled)
        source: overlay.watermarkSource
        width: overlay.width * widthRatio
        height: overlay.height * heightRatio
        x: Math.max(0, Math.min(overlay.width - width, overlay.width * centerXRatio - width / 2))
        y: Math.max(0, Math.min(overlay.height - height, overlay.height * centerYRatio - height / 2))
        opacity: Number(overlay.watermark.opacity ?? 1)
        fillMode: Image.Stretch
        smooth: true
    }

    Repeater {
        model: subtitleLayers
        delegate: Image {
            required property string trackId
            required property string textsJson
            required property string styleJson
            objectName: "exportSubtitlePreview-" + trackId
            anchors.fill: parent
            visible: JSON.parse(textsJson).length > 0
            source: visible ? "image://libass/" + encodeURIComponent(JSON.stringify({
                width: overlay.profileWidth,
                height: overlay.profileHeight,
                texts: JSON.parse(textsJson),
                style: JSON.parse(styleJson)
            })) : ""
            asynchronous: true
            cache: false
            fillMode: Image.Stretch
            smooth: true
        }
    }
}
