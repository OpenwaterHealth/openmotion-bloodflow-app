// qml/scan/WarmUpTask.qml
//
// Warm-up mode (1.7, warmup.py): before the first scan or check of an app
// launch, run the cameras for the configured minutes with the laser held
// off, then release the laser/TEC/fan hold. connector.startWarmUp returns
// false when no warm-up is owed (the task finishes at once) and true when
// it started (or failed to start); either way warmUpFinished ends it.
import QtQuick 6.5

QtObject {
    id: task
    property var connector
    property int leftCameraMask: 0
    property int rightCameraMask: 0

    signal started()
    signal progress(int pct)
    signal log(string line)
    signal finished(bool ok, string error)

    property var _onDone: null

    function _disconnectHandlers() {
        // Same late-fire guard as CaptureDataTask (issue #124).
        if (_onDone) {
            try { connector.warmUpFinished.disconnect(_onDone) } catch(e) {}
            _onDone = null
        }
    }

    function run() {
        _disconnectHandlers()
        if (!connector || !connector.startWarmUp) {
            finished(true, "")
            return
        }
        _onDone = function(ok, err) {
            _disconnectHandlers()
            finished(!!ok, err || "")
        }
        connector.warmUpFinished.connect(_onDone)
        var startedWarmUp = false
        try {
            startedWarmUp = connector.startWarmUp(task.leftCameraMask, task.rightCameraMask)
        } catch (e) {
            _disconnectHandlers()
            finished(false, "startWarmUp exception: " + e)
            return
        }
        if (!startedWarmUp) {
            _disconnectHandlers()
            finished(true, "")
            return
        }
        started()
        progress(15)
        log("Warming up cameras (laser off)…")
    }

    function cancel() {
        _disconnectHandlers()
        if (connector && connector.cancelWarmUp)
            try { connector.cancelWarmUp() } catch(e) {}
    }
}
