import QtQuick 6.0
import QtQuick.Controls 6.0
import QtQuick.Layouts 6.0
import OpenMotion 1.0

/*  WarmUpBanner — shown while warm-up mode (warmup.py) runs its once-per-
 *  launch camera warm-up before the first scan or check: the cameras
 *  capture with the laser off, then the laser, TEC setpoint and fan come
 *  up and the scan or check continues. Cancel stops the scan or check;
 *  the warm-up is still owed and runs again at the next Start or Check.
 */
Rectangle {
    id: banner

    signal cancelRequested()

    readonly property int remaining: MotionInterface.warmUpRemainingSec
    readonly property int total: MotionInterface.warmUpTotalSec

    function _clock(s) {
        var m = Math.floor(s / 60)
        var r = s % 60
        return m + ":" + (r < 10 ? "0" : "") + r
    }

    visible: MotionInterface.warmUpActive
    width: Math.min(560, parent ? parent.width - 160 : 560)
    height: 64
    radius: 10
    color: AppTheme.bgElevated
    border.color: AppTheme.accentYellow
    border.width: 1

    RowLayout {
        anchors.fill: parent
        anchors.leftMargin: 16
        anchors.rightMargin: 12
        spacing: 12

        ColumnLayout {
            Layout.fillWidth: true
            spacing: 6

            Text {
                Layout.fillWidth: true
                text: "<b>Warming up cameras</b> — laser off · " +
                      banner._clock(banner.remaining) + " left"
                textFormat: Text.RichText
                color: AppTheme.textPrimary
                font.pixelSize: 14
                elide: Text.ElideRight
            }

            Rectangle {
                Layout.fillWidth: true
                height: 4
                radius: 2
                color: AppTheme.borderSoft
                Rectangle {
                    height: parent.height
                    radius: 2
                    color: AppTheme.accentYellow
                    width: banner.total > 0
                           ? parent.width * Math.min(1, (banner.total - banner.remaining) / banner.total)
                           : 0
                }
            }
        }

        Rectangle {
            width: cancelText.implicitWidth + 24
            height: 28
            radius: 4
            color: cancelArea.containsMouse ? AppTheme.bgHover : "transparent"
            border.color: AppTheme.borderStrong
            border.width: 1

            Text {
                id: cancelText
                anchors.centerIn: parent
                text: "Cancel"
                color: AppTheme.textPrimary
                font.pixelSize: 12
                font.weight: Font.DemiBold
            }

            MouseArea {
                id: cancelArea
                anchors.fill: parent
                hoverEnabled: true
                cursorShape: Qt.PointingHandCursor
                onClicked: banner.cancelRequested()
            }
        }
    }
}
