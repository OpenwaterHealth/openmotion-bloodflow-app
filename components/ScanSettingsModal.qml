import QtQuick 6.0
import QtQuick.Controls 6.0
import QtQuick.Layouts 6.0
import OpenMotion 1.0

Item {
    id: root
    anchors.fill: parent
    visible: false
    z: 9998


    // Modal interface — see HistoryModal.qml for rationale.
    readonly property string label: "Scan Settings"

    // Left-edge space to keep clear of the icon bar (BloodFlow's
    // ButtonPanel — 80px wide + 8px margin, pinned left at z:10000, which
    // is ABOVE this modal's z:9998). The card is centered in the region to
    // the RIGHT of this inset so it never slides under the bar on narrow
    // windows. Matches PlotViewer's left content edge (88 + 16 gutter).
    // See HistoryModal.qml for the original fix.
    readonly property int iconBarInset: 104

    // Camera selection
    signal selectionChanged(int leftMask, int rightMask)

    property var leftSensorActive: [false, false, false, false, false, false, false, false]
    property var rightSensorActive: [false, false, false, false, false, false, false, false]

    // Scan duration
    property bool freeRun: false
    property int hours: 1
    property int minutes: 0
    property int seconds: 0
    property int durationSec: freeRun ? 0 : (hours * 3600 + minutes * 60 + seconds)

    ListModel {
        id: sensorPatterns
        ListElement { name: "None";      maskHex: "0x00" }
        ListElement { name: "Near";      maskHex: "0x3C" }
        ListElement { name: "Middle";    maskHex: "0x66" }
        ListElement { name: "Far";       maskHex: "0xC3" }
        ListElement { name: "Outer";     maskHex: "0x99" }
        ListElement { name: "Left";      maskHex: "0x0F" }
        ListElement { name: "Right";     maskHex: "0xF0" }
        ListElement { name: "Third Row"; maskHex: "0x42" }
        ListElement { name: "All";       maskHex: "0xFF" }
        // Custom (issue #445) must stay LAST — customPatternIndex below and
        // the case numbering in applyPatternToSensor assume it, and the HIL
        // tests' SENSOR_OPTIONS list mirrors this order. maskHex -1 never
        // matches a real mask, so maskToPatternIndex can't auto-select it.
        ListElement { name: "Custom";    maskHex: "-1" }
    }

    // While Custom is selected the SensorView dots become checkboxes
    // (SensorView.interactive) and clicks land in toggleCamera below.
    readonly property int customPatternIndex: sensorPatterns.count - 1

    // Mask-selector width (#315): midpoint between the content-fit width
    // (widest pattern name at the ComboBox font plus fixed chrome — 10px
    // contentItem leftPadding + ~10px indicator glyph + its 10px right
    // inset + 10px text/indicator gap; ~98px with Segoe UI) and the
    // pre-#315 150px, per hand-test feedback that pure content-fit read
    // too cramped (~124px result). Capped at 150 so an exotic fallback
    // font can't make it wider than it ever was.
    FontMetrics { id: maskSelectorMetrics; font.pixelSize: 13 }
    readonly property int maskSelectorWidth: {
        var w = 0
        for (var i = 0; i < sensorPatterns.count; i++)
            w = Math.max(w, maskSelectorMetrics.advanceWidth(sensorPatterns.get(i).name))
        return Math.min(150, Math.round((Math.ceil(w) + 40 + 150) / 2))
    }

    function maskFromArray(arr) {
        if (!arr || arr.length !== 8) return 0
        const bitMap = [7, 6, 5, 4, 3, 2, 1, 0]
        var m = 0
        for (var i = 0; i < 8; i++) {
            if (arr[i]) m |= (1 << bitMap[i])
        }
        return m
    }

    // Inverse of maskFromArray — same bit mapping as BloodFlow.maskToArray.
    function maskToArray(mask) {
        const bitMap = [7, 6, 5, 4, 3, 2, 1, 0]
        var arr = [false, false, false, false, false, false, false, false]
        for (var i = 0; i < 8; i++) {
            if (mask & (1 << bitMap[i])) arr[i] = true
        }
        return arr
    }

    function maskToPatternIndex(mask) {
        for (var i = 0; i < sensorPatterns.count; i++) {
            if (parseInt(sensorPatterns.get(i).maskHex, 16) === mask) return i
        }
        return -1
    }

    function applyPatternToSensor(index, side) {
        var pattern
        switch (index) {
            case 0: pattern = [false,false,false,false,false,false,false,false]; break
            case 1: pattern = [false,false,true,true,true,true,false,false]; break
            case 2: pattern = [false,true,true,false,false,true,true,false]; break
            case 3: pattern = [true,true,false,false,false,false,true,true]; break
            case 4: pattern = [true,false,false,true,true,false,false,true]; break
            case 5: pattern = [false,false,false,false,true,true,true,true]; break
            case 6: pattern = [true,true,true,true,false,false,false,false]; break
            case 7: pattern = [false,true,false,false,false,false,true,false]; break
            case 8: pattern = [true,true,true,true,true,true,true,true]; break
            // Custom: keep whatever is currently shown as the starting
            // point — the user edits it by clicking the dots directly.
            case 9: return
            default: return
        }
        if (side === "left") {
            leftSensorActive = pattern
            leftSensorView.sensorActive = pattern
        } else {
            rightSensorActive = pattern
            rightSensorView.sensorActive = pattern
        }
    }

    // Dot clicked while in Custom mode — flip that camera's bit.
    function toggleCamera(side, index) {
        var arr = (side === "left" ? leftSensorActive : rightSensorActive).slice()
        arr[index] = !arr[index]
        if (side === "left") {
            leftSensorActive = arr
            leftSensorView.sensorActive = arr
        } else {
            rightSensorActive = arr
            rightSensorView.sensorActive = arr
        }
    }

    function open() {
        userLabelField.text = MotionInterface.userLabel
        root.visible = true
    }
    function close() {
        commitUserLabel()
        commitDurationFields()
        selectionChanged(maskFromArray(leftSensorActive), maskFromArray(rightSensorActive))
        root.visible = false
    }

    // The field's onEditingFinished only fires on Enter/Tab/focus loss, and
    // a hidden item keeps keyboard focus, so closing the modal alone never
    // fires it — a label typed and dismissed with Done/X/Esc was dropped and
    // the next scan was named after the previous subject (#551).
    function commitUserLabel() {
        if (userLabelField.text !== MotionInterface.userLabel) {
            MotionInterface.userLabel = userLabelField.text
            userLabelField.text = MotionInterface.userLabel  // reflect normalization
        }
    }

    function commitDurationFields() {
        var h = parseInt(hoursField.text);   if (isNaN(h)) h = 0
        var m = parseInt(minutesField.text); if (isNaN(m)) m = 0
        var s = parseInt(secondsField.text); if (isNaN(s)) s = 0
        h = Math.max(0, Math.min(99, h))
        m = Math.max(0, Math.min(59, m))
        s = Math.max(0, Math.min(59, s))

        // Reject 0:00:00 — a zero-second scan can't acquire any data.
        // Reset to 1 minute and fire a warning toast so the user sees
        // why their input was overridden. (Issue #82.) The 'tag'
        // dedupes repeated rejections into a single visible toast.
        if (!root.freeRun && h === 0 && m === 0 && s === 0) {
            h = 0; m = 1; s = 0
            MotionInterface.notify(
                "Scan duration cannot be 0 seconds — reset to 1 minute.",
                "warning", 5000, true, "scan-duration-zero"
            )
        }

        root.hours   = h
        root.minutes = m
        root.seconds = s
        // Sync field text back so the modal reflects the saved value
        // (otherwise the rejected 00:00:00 would still show on next open).
        hoursField.text   = String(h)
        minutesField.text = String(m).padStart(2, '0')
        secondsField.text = String(s).padStart(2, '0')
    }

    // Set from outside the modal (the MCP server's start_scan, #818), so the
    // next open shows the duration the scan was started with.
    function setDuration(isFreeRun, sec) {
        root.freeRun = isFreeRun
        if (isFreeRun) return
        hoursField.text   = String(Math.floor(sec / 3600))
        minutesField.text = String(Math.floor(sec / 60) % 60)
        secondsField.text = String(sec % 60)
        commitDurationFields()
    }

    function setInitialSelection(leftArr, rightArr) {
        leftSensorActive = leftArr
        rightSensorActive = rightArr
        leftSensorView.sensorActive = leftArr
        rightSensorView.sensorActive = rightArr
        // A mask with no named pattern is a Custom selection (#445) —
        // show it as such instead of leaving a stale pattern label.
        // (Custom fires applyPatternToSensor as a no-op, so the arrays
        // set above survive.)
        var li = maskToPatternIndex(maskFromArray(leftArr))
        var ri = maskToPatternIndex(maskFromArray(rightArr))
        leftSelector.currentIndex = (li >= 0) ? li : customPatternIndex
        rightSelector.currentIndex = (ri >= 0) ? ri : customPatternIndex
    }

    // Dimmed backdrop
    Rectangle {
        anchors.fill: parent
        color: "#000000AA"
        // Capture ALL pointer input so scroll/hover can't fall through to
        // the interactive plot viewer behind the modal (issue #214).
        MouseArea {
            anchors.fill: parent
            hoverEnabled: true
            onClicked: root.close()
            onWheel: function(wheel) { wheel.accepted = true }
        }
    }

    Rectangle {
        width: Math.min(parent.width - root.iconBarInset - 40, 520)
        height: Math.min(parent.height - 60, 640)
        radius: 14
        color: AppTheme.sheetBg
        border.color: AppTheme.borderSubtle
        border.width: 2
        // Center within [iconBarInset, parent.width] so the card clears the
        // icon bar instead of bleeding under it. horizontalCenterOffset
        // shifts the full-width center right by half the reserved inset.
        anchors.verticalCenter: parent.verticalCenter
        anchors.horizontalCenter: parent.horizontalCenter
        anchors.horizontalCenterOffset: root.iconBarInset / 2

        // Absorb empty-space clicks inside the modal so they don't
        // propagate to the backdrop and close the modal (issue #106).
        // Declared first → lowest in declaration z-order, so the X
        // close button and every other interactive child still gets
        // its events first.
        MouseArea { anchors.fill: parent }

        // X close button
        Rectangle {
            width: 28; height: 28; radius: 14
            color: xArea.containsMouse ? "#C0392B" : AppTheme.borderStrong
            border.color: AppTheme.borderHover; border.width: 1
            anchors.top: parent.top; anchors.right: parent.right
            anchors.topMargin: 10; anchors.rightMargin: 10
            z: 10
            Behavior on color { ColorAnimation { duration: 120 } }
            Text { anchors.centerIn: parent; text: "✕"; color: AppTheme.textPrimary; font.pixelSize: 13 }
            MouseArea {
                id: xArea; anchors.fill: parent; hoverEnabled: true
                cursorShape: Qt.PointingHandCursor; onClicked: root.close()
            }
        }

        ColumnLayout {
            anchors.fill: parent
            anchors.margins: 20
            spacing: 10

            // Title
            Text {
                text: root.label
                color: AppTheme.textPrimary
                font.pixelSize: 20
                font.weight: Font.Bold
                Layout.alignment: Qt.AlignHCenter
            }

            // ── Session ──────────────────────────────────────────────────
            Rectangle { Layout.fillWidth: true; height: 1; color: AppTheme.borderSubtle }

            Text {
                text: "Session"
                color: AppTheme.textSecondary
                font.pixelSize: 15
                font.weight: Font.DemiBold
            }

            RowLayout {
                Layout.fillWidth: true
                spacing: 10

                // Read-only TextField (not Text) so the label surfaces in
                // the Windows UIA tree — test_scan_settings.test_03 polls
                // for this string.
                TextField {
                    text: "User Label:"
                    readOnly: true
                    selectByMouse: false
                    activeFocusOnTab: false
                    background: null
                    padding: 0
                    color: AppTheme.textSecondary
                    font.pixelSize: 14
                    Layout.alignment: Qt.AlignVCenter
                }

                TextField {
                    id: userLabelField
                    objectName: "userLabelField"
                    Layout.fillWidth: true
                    Layout.preferredHeight: 30
                    font.pixelSize: 14
                    color: AppTheme.textPrimary
                    background: Rectangle {
                        color: AppTheme.bgInput; radius: 4
                        border.color: userLabelField.activeFocus ? AppTheme.accentInteractive : AppTheme.borderSubtle
                        border.width: 1
                    }
                    onEditingFinished: root.commitUserLabel()
                }
            }

            // ── Camera Configuration ──────────────────────────────────────
            Rectangle { Layout.fillWidth: true; height: 1; color: AppTheme.borderSubtle }

            Text {
                text: "Camera Configuration"
                color: AppTheme.textSecondary
                font.pixelSize: 15
                font.weight: Font.DemiBold
            }

            RowLayout {
                Layout.fillWidth: true
                spacing: 20
                Layout.alignment: Qt.AlignHCenter

                // Left Sensor
                ColumnLayout {
                    spacing: 6
                    Layout.alignment: Qt.AlignHCenter

                    SensorView {
                        id: leftSensorView
                        title: "Left Sensor"
                        sensorSide: "left"
                        connector: MotionInterface
                        interactive: leftSelector.currentIndex === root.customPatternIndex
                        onCameraToggled: function(index) { root.toggleCamera("left", index) }
                    }

                    ComboBox {
                        id: leftSelector
                        // Content-fit (#315) — and pin it: nested-layout
                        // children can inherit fillWidth, which would
                        // stretch the box back out to the column width.
                        Layout.fillWidth: false
                        Layout.preferredWidth: root.maskSelectorWidth
                        Layout.preferredHeight: 32
                        Layout.alignment: Qt.AlignHCenter
                        model: sensorPatterns
                        textRole: "name"
                        font.pixelSize: 13
                        enabled: MotionInterface.leftSensorConnected
                        opacity: enabled ? 1.0 : 0.4
                        onCurrentIndexChanged: applyPatternToSensor(currentIndex, "left")
                        contentItem: Text {
                            leftPadding: 10; text: leftSelector.displayText; font: leftSelector.font
                            color: AppTheme.textPrimary; verticalAlignment: Text.AlignVCenter; elide: Text.ElideRight
                        }
                        background: Rectangle { color: AppTheme.bgInput; radius: 4; border.color: AppTheme.borderSubtle; border.width: 1 }
                        indicator: Text { x: leftSelector.width - width - 10; y: (leftSelector.height - height) / 2; text: "\u25BE"; font.pixelSize: 14; color: AppTheme.textSecondary }
                        delegate: ItemDelegate {
                            width: leftSelector.width; height: 32
                            contentItem: Text { text: model.name; font.pixelSize: 13; color: AppTheme.textPrimary; verticalAlignment: Text.AlignVCenter; leftPadding: 8 }
                            background: Rectangle { color: highlighted ? AppTheme.accentInteractive : "transparent" }
                            highlighted: leftSelector.highlightedIndex === index
                        }
                        popup: Popup {
                            y: leftSelector.height; width: leftSelector.width; implicitHeight: contentItem.implicitHeight + 2; padding: 1
                            contentItem: ListView { clip: true; implicitHeight: contentHeight; model: leftSelector.delegateModel; ScrollIndicator.vertical: ScrollIndicator {} }
                            // menuBg — readable over the glass ambient (#398).
                            background: Rectangle { color: AppTheme.menuBg; radius: 4; border.color: AppTheme.borderSubtle; border.width: 1 }
                        }
                        Component.onCompleted: {
                            var defMask = MotionInterface.appConfig.leftMask !== undefined
                                          ? MotionInterface.appConfig.leftMask : 0x99
                            var idx = maskToPatternIndex(defMask)
                            if (idx >= 0) {
                                currentIndex = idx
                            } else {
                                // Config default matches no named pattern —
                                // it's a Custom mask; show its exact dots.
                                currentIndex = root.customPatternIndex
                                root.leftSensorActive = maskToArray(defMask)
                                leftSensorView.sensorActive = root.leftSensorActive
                            }
                        }
                    }
                }

                // Right Sensor
                ColumnLayout {
                    spacing: 6
                    Layout.alignment: Qt.AlignHCenter

                    SensorView {
                        id: rightSensorView
                        title: "Right Sensor"
                        sensorSide: "right"
                        connector: MotionInterface
                        interactive: rightSelector.currentIndex === root.customPatternIndex
                        onCameraToggled: function(index) { root.toggleCamera("right", index) }
                    }

                    ComboBox {
                        id: rightSelector
                        // Content-fit (#315) — see leftSelector.
                        Layout.fillWidth: false
                        Layout.preferredWidth: root.maskSelectorWidth
                        Layout.preferredHeight: 32
                        Layout.alignment: Qt.AlignHCenter
                        model: sensorPatterns
                        textRole: "name"
                        font.pixelSize: 13
                        enabled: MotionInterface.rightSensorConnected
                        opacity: enabled ? 1.0 : 0.4
                        onCurrentIndexChanged: applyPatternToSensor(currentIndex, "right")
                        contentItem: Text {
                            leftPadding: 10; text: rightSelector.displayText; font: rightSelector.font
                            color: AppTheme.textPrimary; verticalAlignment: Text.AlignVCenter; elide: Text.ElideRight
                        }
                        background: Rectangle { color: AppTheme.bgInput; radius: 4; border.color: AppTheme.borderSubtle; border.width: 1 }
                        indicator: Text { x: rightSelector.width - width - 10; y: (rightSelector.height - height) / 2; text: "\u25BE"; font.pixelSize: 14; color: AppTheme.textSecondary }
                        delegate: ItemDelegate {
                            width: rightSelector.width; height: 32
                            contentItem: Text { text: model.name; font.pixelSize: 13; color: AppTheme.textPrimary; verticalAlignment: Text.AlignVCenter; leftPadding: 8 }
                            background: Rectangle { color: highlighted ? AppTheme.accentInteractive : "transparent" }
                            highlighted: rightSelector.highlightedIndex === index
                        }
                        popup: Popup {
                            y: rightSelector.height; width: rightSelector.width; implicitHeight: contentItem.implicitHeight + 2; padding: 1
                            contentItem: ListView { clip: true; implicitHeight: contentHeight; model: rightSelector.delegateModel; ScrollIndicator.vertical: ScrollIndicator {} }
                            // menuBg — readable over the glass ambient (#398).
                            background: Rectangle { color: AppTheme.menuBg; radius: 4; border.color: AppTheme.borderSubtle; border.width: 1 }
                        }
                        Component.onCompleted: {
                            var defMask = MotionInterface.appConfig.rightMask !== undefined
                                          ? MotionInterface.appConfig.rightMask : 0x99
                            var idx = maskToPatternIndex(defMask)
                            if (idx >= 0) {
                                currentIndex = idx
                            } else {
                                // See leftSelector — custom config default.
                                currentIndex = root.customPatternIndex
                                root.rightSensorActive = maskToArray(defMask)
                                rightSensorView.sensorActive = root.rightSensorActive
                            }
                        }
                    }
                }
            }

            // ── Scan Duration ─────────────────────────────────────────────
            Rectangle { Layout.fillWidth: true; height: 1; color: AppTheme.borderSubtle }

            Text {
                text: "Scan Duration"
                color: AppTheme.textSecondary
                font.pixelSize: 15
                font.weight: Font.DemiBold
            }

            // Timed / Free Run toggle
            RowLayout {
                Layout.alignment: Qt.AlignHCenter
                spacing: 16

                Text {
                    text: "Timed"
                    color: !root.freeRun ? AppTheme.accentInteractive : AppTheme.textSecondary
                    font.pixelSize: 14
                    font.weight: !root.freeRun ? Font.Bold : Font.Normal
                }

                Switch {
                    id: modeSwitch
                    checked: root.freeRun
                    onCheckedChanged: root.freeRun = checked
                    indicator: Rectangle {
                        x: modeSwitch.leftPadding; y: (modeSwitch.height - height) / 2
                        width: 44; height: 24; radius: 12
                        color: modeSwitch.checked ? AppTheme.accentInteractive : AppTheme.bgInput
                        border.color: modeSwitch.checked ? AppTheme.accentInteractive : AppTheme.borderSubtle; border.width: 1
                        Behavior on color { ColorAnimation { duration: 120 } }
                        Rectangle {
                            x: modeSwitch.checked ? parent.width - width - 3 : 3
                            y: 3; width: 18; height: 18; radius: 9; color: "#FFFFFF"
                            Behavior on x { NumberAnimation { duration: 120 } }
                        }
                    }
                }

                Text {
                    text: "Continuous"
                    color: root.freeRun ? AppTheme.accentInteractive : AppTheme.textSecondary
                    font.pixelSize: 14
                    font.weight: root.freeRun ? Font.Bold : Font.Normal
                }
            }

            // H : M : S fields (timed mode)
            RowLayout {
                Layout.alignment: Qt.AlignHCenter
                spacing: 8
                visible: !root.freeRun

                TextField {
                    id: hoursField
                    text: String(root.hours)
                    inputMethodHints: Qt.ImhDigitsOnly
                    validator: IntValidator { bottom: 0; top: 99 }
                    font.pixelSize: 20; color: AppTheme.textPrimary
                    horizontalAlignment: Text.AlignHCenter
                    Layout.preferredWidth: 54; Layout.preferredHeight: 40
                    background: Rectangle { color: AppTheme.bgInput; radius: 6; border.color: AppTheme.borderSubtle; border.width: 1 }
                    onEditingFinished: {
                        var v = parseInt(text); if (isNaN(v)) v = 0
                        root.hours = Math.max(0, Math.min(99, v)); text = String(root.hours)
                    }
                }
                Text { text: ":"; color: AppTheme.textSecondary; font.pixelSize: 22 }
                TextField {
                    id: minutesField
                    text: String(root.minutes).padStart(2, '0')
                    inputMethodHints: Qt.ImhDigitsOnly
                    validator: IntValidator { bottom: 0; top: 59 }
                    font.pixelSize: 20; color: AppTheme.textPrimary
                    horizontalAlignment: Text.AlignHCenter
                    Layout.preferredWidth: 54; Layout.preferredHeight: 40
                    background: Rectangle { color: AppTheme.bgInput; radius: 6; border.color: AppTheme.borderSubtle; border.width: 1 }
                    onEditingFinished: {
                        var v = parseInt(text); if (isNaN(v)) v = 0
                        root.minutes = Math.max(0, Math.min(59, v)); text = String(root.minutes).padStart(2, '0')
                    }
                }
                Text { text: ":"; color: AppTheme.textSecondary; font.pixelSize: 22 }
                TextField {
                    id: secondsField
                    text: String(root.seconds).padStart(2, '0')
                    inputMethodHints: Qt.ImhDigitsOnly
                    validator: IntValidator { bottom: 0; top: 59 }
                    font.pixelSize: 20; color: AppTheme.textPrimary
                    horizontalAlignment: Text.AlignHCenter
                    Layout.preferredWidth: 54; Layout.preferredHeight: 40
                    background: Rectangle { color: AppTheme.bgInput; radius: 6; border.color: AppTheme.borderSubtle; border.width: 1 }
                    onEditingFinished: {
                        var v = parseInt(text); if (isNaN(v)) v = 0
                        root.seconds = Math.max(0, Math.min(59, v)); text = String(root.seconds).padStart(2, '0')
                    }
                }
                Text { text: "H : M : S"; color: AppTheme.textTertiary; font.pixelSize: 11; Layout.alignment: Qt.AlignBottom }
            }

            // Free run hint
            Text {
                visible: root.freeRun
                text: "Scan will run indefinitely until stopped."
                color: AppTheme.textTertiary
                font.pixelSize: 13
                Layout.alignment: Qt.AlignHCenter
            }

            Item { Layout.fillHeight: true }
        }

        Keys.onReleased: function(event) {
            if (event.key === Qt.Key_Escape) { root.close(); event.accepted = true }
        }
    }

    // Connection status is reflected purely by the selectors' ``enabled:``
    // bindings (greyed out at 0.4 opacity when the side is disconnected).
    // The modal does NOT reset its internal selection on disconnect:
    // issue #40 — a transient USB drop while the modal is open used to
    // zero out leftSelector/rightSelector here, which then propagated to
    // bloodFlow.leftMask/rightMask via close() → selectionChanged → the
    // plot ended up with an empty series order and rendered the
    // "Press Start to begin scanning" placeholder instead of the live
    // plot. Preserving the selection lets it ride through the reconnect.
}
