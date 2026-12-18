import QtQuick

MouseArea {
    id: root
    required property var view
    required property var clipItem
    required property var layerItem
    required property string clipId
    property string compoundId: ""
    required property int startFrame
    required property int trackPosition
    required property string trackKind
    required property int audioTrackPosition
    property bool linkedAudio: false
    property bool dragEnabled: true
    property real pressContentX: 0
    property real pressContentY: 0
    property bool deselectOnClick: false
    property bool dragged: false

    function isSelected() {
        return compoundId.length > 0
            ? mediaflow.timelineViewController.selectedCompoundId === compoundId
            : mediaflow.timelineViewController.isClipSelected(clipId);
    }

    function selectItem(toggle) {
        if (compoundId.length > 0)
            mediaflow.timelineViewController.selectCompoundClip(compoundId);
        else
            mediaflow.timelineViewController.selectClip(clipId, toggle);
    }

    hoverEnabled: true
    preventStealing: true
    acceptedButtons: Qt.LeftButton | Qt.RightButton
    cursorShape: dragEnabled
        ? (pressed ? Qt.ClosedHandCursor : Qt.OpenHandCursor)
        : Qt.ArrowCursor

    onPressed: function (mouse) {
        dragged = false;
        deselectOnClick = false;
        if (mouse.button === Qt.RightButton) {
            if (!isSelected())
                selectItem(false);
            return;
        }
        deselectOnClick = isSelected();
        const toggle = view.multiSelectMode
            || (mouse.modifiers & Qt.ControlModifier) !== 0;
        if (!deselectOnClick)
            selectItem(toggle);
        if (!dragEnabled)
            return;
        const point = clipItem.mapToItem(layerItem, mouse.x, mouse.y);
        pressContentX = point.x;
        pressContentY = point.y;
        view.beginClipDrag(clipId, trackPosition, trackKind, audioTrackPosition);
    }

    onPositionChanged: function (mouse) {
        if (!pressed || view.draggingClipId !== clipId)
            return;
        const point = clipItem.mapToItem(layerItem, mouse.x, mouse.y);
        const deltaX = point.x - pressContentX;
        const deltaY = point.y - pressContentY;
        if (!dragged && Math.max(Math.abs(deltaX), Math.abs(deltaY)) < Qt.styleHints.startDragDistance)
            return;
        dragged = true;
        if (linkedAudio) {
            view.updateLinkedAudioDrag(
                clipId,
                startFrame,
                audioTrackPosition,
                deltaX,
                deltaY);
        } else {
            view.updateClipDrag(
                clipId,
                startFrame,
                trackPosition,
                deltaX,
                deltaY);
        }
    }

    onReleased: function (mouse) {
        if (mouse.button === Qt.RightButton) {
            view.cancelClipDrag();
            view.openClipContextMenu(clipId);
            return;
        }
        view.finishClipDrag(
            clipId,
            startFrame,
            trackPosition,
            view.snapEnabled && (mouse.modifiers & Qt.ShiftModifier) === 0);
    }

    onClicked: function (mouse) {
        if (mouse.button !== Qt.LeftButton || !deselectOnClick || dragged)
            return;
        if (compoundId.length > 0)
            mediaflow.timelineViewController.clearSelection();
        else
            mediaflow.timelineViewController.selectClip(clipId, true);
    }

    onCanceled: {
        deselectOnClick = false;
        dragged = false;
        view.cancelClipDrag();
    }
}
