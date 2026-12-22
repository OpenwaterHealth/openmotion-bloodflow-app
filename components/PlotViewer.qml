import QtQuick 6.0
import QtQuick.Controls 6.0
import QtQuick.Layouts 6.0
import OpenMotion 1.0

// Phase 2b-i — multi-cell viewer. Always renders 16 cells (2 sides × 8 cams).
// Inactive cameras just render an empty Canvas + label; no per-mask branching.
// Clinical-mode 2-cell layout is Phase 2b-ii. Toolbar + autoscale arrive in
// Task 5; the current header text is the Phase 2a placeholder.
// Geometry is owned by the instantiation site (BloodFlow.qml anchors the
// viewer beside the icon bar) — no anchors here. A root-level
// `anchors.fill: parent` used to be harmless behind a Loader, but once
// inlined it overrode the caller's anchors and slid under the ButtonPanel.
Rectangle {
    id: viewer
    color: AppTheme.bgPlot
    radius: 8
    border.color: AppTheme.borderSoft
    border.width: 1

    // Keyboard focus — viewer starts focused so spec keys (← → +/- 0
    // Home End Esc) work without a prior click. Click on a cell or
    // the scrubber re-focuses; Esc clears focus so text inputs (notes
    // editor, subject ID) take precedence afterward.
    focus: true
    activeFocusOnTab: true

    Keys.onPressed: function(event) {
        if (event.key === Qt.Key_Left) {
            var dt = (event.modifiers & Qt.ShiftModifier)
                ? -viewer.windowSeconds : -1
            viewer._kbPan(dt)
            event.accepted = true
        } else if (event.key === Qt.Key_Right) {
            var dt2 = (event.modifiers & Qt.ShiftModifier)
                ? viewer.windowSeconds : 1
            viewer._kbPan(dt2)
            event.accepted = true
        } else if (event.key === Qt.Key_Plus || event.key === Qt.Key_Equal
                   || event.key === Qt.Key_Up) {
            // Equal key shares the physical key with Plus on US layouts
            // — accept it so the user doesn't need to hold Shift. ↑/↓
            // mirror mouse-wheel direction: wheel-up zooms in.
            viewer._kbZoom(0.8)
            event.accepted = true
        } else if (event.key === Qt.Key_Minus || event.key === Qt.Key_Underscore
                   || event.key === Qt.Key_Down) {
            viewer._kbZoom(1.25)
            event.accepted = true
        } else if (event.key === Qt.Key_0) {
            viewer._kbReset()
            event.accepted = true
        } else if (event.key === Qt.Key_Home) {
            viewer.setWindow(0, viewer.windowSeconds, "keyboard")
            event.accepted = true
        } else if (event.key === Qt.Key_End) {
            viewer._kbEnd()
            event.accepted = true
        } else if (event.key === Qt.Key_Escape) {
            viewer.focus = false
            event.accepted = true
        }
    }


    // ── Inputs ─────────────────────────────────────────────────────────
    property bool clinicalMode: false   // honored in Phase 2b-ii
    // Per-cell top-left value labels. Off whenever the same numbers are
    // shown elsewhere: the large side panels (clinical, and the research
    // Average view) or the Statistics pane.
    property bool showCellValues: !viewer.averageView && !viewer.statsActive
    // Y-axis tick labels (max/mid/min per metric). Always on: the ⋯ popup
    // toggle was removed (#622), and binding this to the persisted
    // appConfig.showAxisLabels without it would strand anyone who had
    // switched labels off. Flip it here to hide them; to offer the toggle
    // again, bind it back to appConfig.showAxisLabels (still a persisted
    // preference) and restore the popup row that writes it.
    property bool showAxisLabels: true
    // displayMode pair selector — driven externally (BloodFlow.qml binds
    // it from settingsModal.showBfiBvi). "bfi_bvi" overlays BFI+BVI on
    // each cell; "mean_contrast" overlays Mean+Contrast.
    property string displayMode: "bfi_bvi"
    // autoScale — driven externally from Settings; when true, the 3 s
    // _recomputeAutoscale timer below repins primary/secondary YMin/YMax
    // to per-metric percentile bounds across the buffer.
    property bool autoScale: true
    // autoScalePerPlot (#452) — research-only refinement of autoScale:
    // each cell fits its own camera's trace instead of every cell
    // sharing one range per metric. Config is the source of truth: the
    // ⋯ popup's Scale switch writes it through MotionInterface.setConfig.
    // Clinical never autoscales at all, so the flag is forced off there
    // regardless of what the settings table holds.
    property bool autoScalePerPlot:
        !viewer.effectiveClinical
        && MotionInterface.appConfig.autoScalePerPlot === true
    readonly property bool perPlotActive: viewer.autoScale && viewer.autoScalePerPlot

    // The ⋯ popup's Scale switch (#622) shows the two flags as one
    // three-way mode: "fixed" (autoscale off: the manual bounds from
    // Settings), "global" (one autoscaled range per metric) or "perPlot"
    // (each plot fits its own trace).
    readonly property string scaleMode: !viewer.autoScale ? "fixed"
        : (viewer.autoScalePerPlot ? "perPlot" : "global")

    // Writes a Scale choice back: the per-plot flag straight to config,
    // autoscale through the host, which shares it with the Settings modal
    // (autoScaleToggleRequested). Per-plot goes first so switching on
    // autoscale never fits once in the mode being left. Fixed leaves the
    // per-plot flag as it was.
    function setScaleMode(mode) {
        var on = mode !== "fixed"
        if (on && viewer.autoScalePerPlot !== (mode === "perPlot"))
            MotionInterface.setConfig("autoScalePerPlot", mode === "perPlot")
        if (viewer.autoScale !== on) viewer.autoScaleToggleRequested(on)
        console.info("[Plot] scale → " + mode)
    }
    // Research view mode (#606): the ⋯ popup's Individual | Aggregate |
    // Average buttons write plotViewMode through MotionInterface.setConfig
    // (same pattern as autoScalePerPlot). Average draws the clinical
    // layout (one per-side averaged plot per module plus the large readout
    // panels) from the cam_id=-1 streams the research sources derive from
    // the per-camera data. Aggregate (#621) keeps the camera grid but folds
    // each row's mirrored pair (1+8, 2+7, 3+6, 4+5) into one plot of their
    // average, from the pair streams derived alongside. Display-only.
    // Gated on the build (clinicalMode) as well as the shown scan, so a
    // clinical build never honors a stale value; clinical is averageView
    // through effectiveClinical as before. Anything unrecognized, and every
    // clinical case, reads as "individual" here.
    readonly property string researchViewMode: {
        var m = MotionInterface.appConfig.plotViewMode
        if (viewer.clinicalMode || viewer.effectiveClinical) return "individual"
        return (m === "average" || m === "aggregate") ? m : "individual"
    }
    readonly property bool researchAverage: viewer.researchViewMode === "average"
    readonly property bool aggregateView: viewer.researchViewMode === "aggregate"
    readonly property bool averageView: viewer.effectiveClinical || viewer.researchAverage
    onResearchViewModeChanged: viewer._recomputeAutoscale()
    // Statistics pane (#635): the ⋯ popup's Statistics switch writes
    // showStatistics through MotionInterface.setConfig. While on, the
    // StatisticsPanel column sits right of the plots and the per-cell value
    // labels (and the Average view's side panels) give way to it.
    // Research-only, with the View row's gate: never in a clinical build,
    // nor while replaying a clinical scan.
    readonly property bool statsActive:
        !viewer.clinicalMode && !viewer.effectiveClinical
        && MotionInterface.appConfig.showStatistics === true
    // Per-plot ranges, keyed "side:camId" → { pMin, pMax, sMin, sMax }
    // for the current display pair. Rebuilt as a whole object by
    // _recomputeAutoscale so the cell bindings re-evaluate (mutating a
    // nested value would not notify). Empty unless perPlotActive.
    property var _cellBounds: ({})
    // Per-plot fits the VISIBLE window (#591), so any change to the
    // window the cells draw needs a refit. Coalesced into the 33 ms
    // paint tick rather than run per event: a drag fires setWindow at
    // pointer rate, and 16 cells × 2 metrics of percentiles per event
    // would drag the pointer at the 5-min zoom. The live edge sliding
    // under a followed window is NOT a trigger (that is every paint);
    // the autoscale Timer covers it at 1 s in per-plot mode.
    property bool _refitPending: false
    function _requestRefit() {
        if (!viewer.perPlotActive) return
        viewer._refitPending = true
        viewer._dirty = true
    }
    // A windowed fit re-evaluated every half second is noisy: the 2/98
    // percentiles of a sliding 5 s window (about five beats) move ~7%
    // of the axis between evaluations, and adopting every fit made the
    // axes visibly jump (bench feedback 2026-09-23). A deadband with
    // persistence was tried first and traded that for rarer but much
    // larger moves (mean 56% of the axis) plus seconds of clipping —
    // simulated on bench session 79 — because the tallest beat in any
    // five genuinely varies that much. So instead the fit is SMOOTHED:
    // each cell's range follows the fresh windowed fit with a
    // first-order lag, asymmetric so nothing stays clipped for long — a
    // bound moving outward follows with _perPlotTauUpSec (1 s), inward
    // with _perPlotTauDownSec (3 s; 10 s read as "extremely slow" to
    // tighten on the bench). On the bench data that is ~3.8% of the
    // axis per evaluation, largest move 19% (adopting every fit: 7% /
    // 56%), tallest beats off-axis ~10% of the time. The range SNAPS
    // (no lag) whenever the window itself changes — first fit, pan,
    // zoom, window length, back to live, display-mode flip, new source
    // — since that is new content, not the same window sliding; and
    // also when the window has NOT moved since the last evaluation
    // (scan stopped, view paused): the fresh fit is then final. A new
    // source starts with no previous range at all, so each cell's first
    // real fit snaps too (#613), and while a live scan is younger than
    // the window an OUTWARD move is adopted at once: the fitted set is
    // still growing, so a wider fit is new data, not jitter (inward
    // moves keep the lag). Without that the first few samples' narrow
    // fit clipped the beats for the scan's first ~2 s.
    //
    // The new range is applied directly at each 0.5 s evaluation. An
    // earlier revision also glided the shown range toward it in the
    // 33 ms paint tick; that kept the tick dirty for as long as the
    // target kept moving (always, in per-plot mode), i.e. every cell
    // repainted at 30 Hz even with no data streaming — measured 30
    // paints/s vs 9/s in global mode — and the bench reported the whole
    // UI "haltingly slow". Per-plot mode must not add repaints beyond
    // the one its 0.5 s evaluation marks dirty.
    readonly property real _perPlotTauUpSec: 1.0
    readonly property real _perPlotTauDownSec: 3.0
    readonly property real _perPlotEvalSec: 0.5
    property var _cellTargets: ({})     // same object as _cellBounds; kept for tests/readability
    property string _cellTargetsPair: ""
    property var _lastFitWindow: null   // {tLo, tHi} of the last per-plot fit

    // Next target range for one metric: the fresh fit itself when
    // snapping, else the asymmetric first-order lag from the previous
    // target (outward moves adopted at once when growNow). The exact
    // neutral fallback (no usable samples in the window) holds the
    // previous target rather than collapsing the axis to 0..1 while a
    // camera is covered.
    function _followRange(prev, f, snap, growNow) {
        if (f.yMin === 0 && f.yMax === 1) return prev
        if (snap || !prev) return [f.yMin, f.yMax]
        var dt = viewer._perPlotEvalSec
        var aUp = growNow ? 1 : dt / (viewer._perPlotTauUpSec + dt)
        var aDown = dt / (viewer._perPlotTauDownSec + dt)
        var lo = prev[0] + ((f.yMin < prev[0]) ? aUp : aDown) * (f.yMin - prev[0])
        var hi = prev[1] + ((f.yMax > prev[1]) ? aUp : aDown) * (f.yMax - prev[1])
        return [lo, hi]
    }

    // Two zero-argument entries over _fitAutoscale(snap): every refit
    // trigger (window change, new source, mode flip, mask change, the
    // per-plot switch) snaps; only the autoscale Timer lets the target
    // lag. Zero-argument so they stay invokable by name (tests).
    function _recomputeAutoscale() { viewer._fitAutoscale(true) }
    function _autoscaleTick() { viewer._fitAutoscale(false) }

    // Mode flips and grid re-layouts (mask change, sensor connect) get
    // an immediate refit rather than waiting up to 3 s for the tick —
    // a cell without an entry yet would draw on the global range. The
    // cell-model hook is wired imperatively: QML has no on…Changed
    // handler syntax for an underscore-prefixed property.
    onPerPlotActiveChanged: viewer._recomputeAutoscale()
    Component.onCompleted:
        viewer._activeCellModelChanged.connect(viewer._recomputeAutoscale)
    // Camera masks — bound from BloodFlow.qml so the grid reacts to
    // Scan Settings changes, not just the persisted config defaults.
    property int leftMask:  0x66
    property int rightMask: 0x66

    // ── State (owned here; pushed to every cell) ───────────────────────
    // windowSeconds is internal — the bottom-right pill overlay edits it
    // via _windowSecondsRequested. Each metric has its own y-axis mapping
    // (primary*/secondary*) so the two traces don't squash each other
    // when their ranges differ wildly.
    property real windowSeconds: 15

    // "Max" in the window menu: the window spans the whole scan, from
    // its first sample to the live edge, and keeps growing with a live
    // scan (the paint tick resizes it, see _applyMaxWindow). Any pan,
    // zoom or other window pick leaves it.
    property bool windowMax: false
    // Set while _applyMaxWindow resizes the window, so the per-tick
    // growth doesn't queue a per-plot refit 30 times a second; the
    // autoscale Timer's evaluation already follows a sliding window.
    property bool _maxAutoGrow: false

    // When displayMode changes (e.g. from the Settings modal flipping
    // BFI/BVI ↔ Mean/Contrast), the previously-fit y-bounds will be
    // for the wrong pair — mean ~100 + contrast ~0.3 would render
    // entirely off-axis until the next 3 s autoscale tick. Force an
    // immediate recompute so the switch lands cleanly.
    onDisplayModeChanged: viewer._recomputeAutoscale()

    // ── Time-axis state ────────────────────────────────────────────────
    // followLive = true: cells render the last `windowSeconds` of data
    // up to source.liveEdge (DVR "live" mode). False: the visible window
    // is pinned at [windowStartT, windowStartT + windowSeconds] and any
    // new samples scroll on without moving the view (DVR "paused" mode).
    // Any pan/wheel-zoom interaction sets followLive=false; only the
    // "Back to live" button restores it.
    property bool followLive: true
    property real windowStartT: 0.0
    onFollowLiveChanged: viewer._requestRefit()
    onWindowStartTChanged: viewer._requestRefit()
    onWindowSecondsChanged: if (!viewer._maxAutoGrow) viewer._requestRefit()

    // The window the cells are drawing — the same math as PlotCell:
    // the last windowSeconds up to the live-edge snapshot when following
    // live, else the pinned DVR window. Per-plot autoscale fits this
    // (#591), not the whole scan.
    function _visibleWindow() {
        var tHi = viewer.followLive
            ? viewer.liveEdgeSnapshot
            : viewer.windowStartT + viewer.windowSeconds
        return { tLo: tHi - viewer.windowSeconds, tHi: tHi }
    }

    // Y-axis bounds — when autoScale is true, _autoPrimaryYMin/Max are
    // written by _recomputeAutoscale (every 3 s + on displayMode change)
    // and primaryYMin/Max read them through the derived bindings below.
    // When autoScale is false, primaryYMin/Max instead read the per-
    // metric clamps from settingsModal (settingBfiMin/Max etc.) so the
    // operator's preferred fixed scale applies.
    property real _autoPrimaryYMin: 0.0
    property real _autoPrimaryYMax: 10.0
    property real _autoSecondaryYMin: 0.0
    property real _autoSecondaryYMax: 10.0

    // Manual-bound inputs — BloodFlow.qml binds these from settingsModal.
    property real settingBfiMin: 0.0
    property real settingBfiMax: 10.0
    property real settingBviMin: 0.0
    property real settingBviMax: 10.0
    property real settingMeanMin: 0.0
    property real settingMeanMax: 500.0
    property real settingContrastMin: 0.0
    property real settingContrastMax: 1.0

    function _settingBound(metric, which) {
        if (metric === "bfi")      return which === "min" ? settingBfiMin      : settingBfiMax
        if (metric === "bvi")      return which === "min" ? settingBviMin      : settingBviMax
        if (metric === "mean")     return which === "min" ? settingMeanMin     : settingMeanMax
        if (metric === "contrast") return which === "min" ? settingContrastMin : settingContrastMax
        return which === "min" ? 0.0 : 10.0
    }

    readonly property real primaryYMin: autoScale
        ? _autoPrimaryYMin
        : _settingBound(_displayPair.primary, "min")
    readonly property real primaryYMax: autoScale
        ? _autoPrimaryYMax
        : _settingBound(_displayPair.primary, "max")
    readonly property real secondaryYMin: autoScale
        ? _autoSecondaryYMin
        : _settingBound(_displayPair.secondary, "min")
    readonly property real secondaryYMax: autoScale
        ? _autoSecondaryYMax
        : _settingBound(_displayPair.secondary, "max")

    // ── Source subscription ────────────────────────────────────────────
    readonly property var scanSource: MotionInterface.currentScanSource

    // ── Effective camera masks ─────────────────────────────────────────
    // The grid lays out from the camera config of whatever's being shown.
    // A replayed past scan exposes the masks it actually recorded
    // (leftMask/rightMask >= 0); use those so its layout doesn't inherit
    // the operator's current Scan Settings selection (issue #175). A live
    // source — or no source, before the first scan — reports -1 (unknown),
    // so the grid keeps following the live leftMask/rightMask selection.
    //
    // For the live fallback, additionally gate each side on its sensor
    // actually being connected (issue #298): the live leftMask/rightMask
    // carry the config default (e.g. 0x99 = 4 cams) regardless of which
    // ports are populated, so a single sensor on the right port would
    // otherwise draw 4 phantom left plots. A disconnected side contributes
    // no cells; the binding re-flows on connect/disconnect because
    // leftSensorConnected/rightSensorConnected notify connectionStatusChanged.
    // Past scans are unaffected — their recorded masks win before this gate.
    readonly property int _effLeftMask:
        (viewer.scanSource && viewer.scanSource.leftMask !== undefined
         && viewer.scanSource.leftMask >= 0)
            ? viewer.scanSource.leftMask
            : (MotionInterface.leftSensorConnected ? viewer.leftMask : 0x00)
    readonly property int _effRightMask:
        (viewer.scanSource && viewer.scanSource.rightMask !== undefined
         && viewer.scanSource.rightMask >= 0)
            ? viewer.scanSource.rightMask
            : (MotionInterface.rightSensorConnected ? viewer.rightMask : 0x00)

    // Replay adopts the loaded scan's recorded mode: when the source reports a
    // known mode (clinicalMode >= 0) use it, else fall back to the live-config
    // `clinicalMode` input. Mirrors _effLeftMask/_effRightMask (#175). Note:
    // scanSource.clinicalMode is an int tri-state (-1/0/1) from Python;
    // viewer.clinicalMode is the bool live-config input.
    readonly property bool effectiveClinical:
        (viewer.scanSource && viewer.scanSource.clinicalMode !== undefined
         && viewer.scanSource.clinicalMode >= 0)
            ? (viewer.scanSource.clinicalMode === 1)
            : viewer.clinicalMode

    // ── Side break ─────────────────────────────────────────────────────
    // A bit of extra margin between the left and right sensor modules in
    // dev (non-clinical) mode. The grid reserves an empty spacer column
    // between them (col 2; col 1 in the Aggregate view), but only when
    // BOTH sides have active cameras — a single-sided scan keeps filling
    // the width with no dangling gap.
    readonly property bool _sideGapActive:
        !viewer.averageView
        && (viewer._effLeftMask & 0xFF) !== 0
        && (viewer._effRightMask & 0xFF) !== 0
    readonly property real _sideGapPx: 3
    readonly property int _sideGapCol: viewer.aggregateView ? 1 : 2

    // ── Aggregate pair streams (#621) ──────────────────────────────────
    // Pair p is the zero-based cameras (p, 7 - p), i.e. 1-based p+1 and
    // 8-p, stored under cam_id _aggregateCamBase + p. Mirrors
    // data_sources.AGGREGATE_CAM_BASE / AGGREGATE_PAIRS.
    readonly property int _aggregateCamBase: 8

    function _aggregatePair(camId) {
        var p = camId - viewer._aggregateCamBase
        return (p >= 0 && p < 4) ? [p, 7 - p] : null
    }

    // A cell's camera label: "LEFT 3", "LEFT 1+8" for a pair, or "LEFT
    // AVG" for the side average. The hover tooltip passes compact=true
    // for "L3" / "L1+8" / "L AVG".
    function _cellLabel(side, camId, compact) {
        if (camId === -1)
            return (compact ? side.charAt(0).toUpperCase() : side.toUpperCase()) + " AVG"
        var s = compact ? side.charAt(0).toUpperCase() : side.toUpperCase() + " "
        var pair = viewer._aggregatePair(camId)
        return pair ? s + (pair[0] + 1) + "+" + (pair[1] + 1) : s + (camId + 1)
    }

    // Connection Lost badge key: a pair cell shows it when either of its
    // cameras is lost — the trace is then one camera, not the pair.
    function _cellLost(side, camId) {
        if (camId === -1) return viewer._lostOnSide(side).length > 0
        var pair = viewer._aggregatePair(camId)
        var ids = pair ? pair : [camId]
        for (var i = 0; i < ids.length; i++) {
            if (viewer._lostCameras[side + ":" + ids[i]] === true) return true
        }
        return false
    }

    // The side-averaged plot (cam_id -1, issue #585) stands for every
    // camera on its side, so it badges while any of them is offline —
    // including one that never started. Its trace keeps going from the
    // other cameras, so the badge names the offline ones instead of
    // saying the plot lost its connection.
    function _lostOnSide(side) {
        var ids = []
        for (var c = 0; c < 8; c++) {
            if (viewer._lostCameras[side + ":" + c] === true) ids.push(c + 1)
        }
        return ids
    }

    function _cellLostText(side, camId) {
        if (camId !== -1) return "CONNECTION LOST"
        var ids = viewer._lostOnSide(side)
        return (ids.length === 1 ? "CAMERA " : "CAMERAS ")
            + ids.join(", ") + " OFFLINE"
    }

    // ── Grid model ─────────────────────────────────────────────────────
    // Dev mode (default) — one cell per active camera (bits set in
    // leftMask / rightMask), arranged to mirror the physical U-shape of
    // each sensor module displayed upside-down (issue #164). Cameras 1-8
    // run down one arm of the U and back up the other — 1|8 at the top
    // of the U, 4|5 at the bottom — so display row r pairs 1-based cams
    // (4-r | 5+r): row 0 is 4|5, row 3 is 1|8. Left module owns columns
    // 0-1, right module 3-4 — col 2 is the empty side-break spacer when
    // both sides are active (a module with nothing selected gives up its
    // column pair). Rows empty on both sides are dropped and the rest
    // compact upward; an unselected camera in a kept row just leaves its
    // slot blank.
    readonly property var _devCellModel: {
        var masks = [viewer._effLeftMask & 0xFF, viewer._effRightMask & 0xFF]
        var sides = ["left", "right"]
        var colBase = [0, masks[0] !== 0 ? 3 : 0]
        var entries = []
        var displayRow = 0
        for (var r = 0; r < 4; r++) {
            var armA = 3 - r   // zero-based camId, 1-based cam 4-r
            var armB = 4 + r   // zero-based camId, 1-based cam 5+r
            var rowBits = (1 << armA) | (1 << armB)
            if (!((masks[0] | masks[1]) & rowBits)) continue
            for (var s = 0; s < 2; s++) {
                if (masks[s] & (1 << armA)) {
                    entries.push({ side: sides[s], camId: armA,
                                   row: displayRow, col: colBase[s] })
                }
                if (masks[s] & (1 << armB)) {
                    entries.push({ side: sides[s], camId: armB,
                                   row: displayRow, col: colBase[s] + 1 })
                }
            }
            displayRow++
        }
        return entries
    }

    // Clinical mode (and the research Average view, #606) — one cell per
    // ACTIVE side, each rendering the side-averaged stream (cam_id=-1: the
    // SDK's SideAveragingStage via _LivePlotSink.consume in clinical, the
    // app-derived average in research). Stacked vertically in one column.
    // A side with no active cameras (disconnected sensor / recorded mask 0)
    // is dropped and the survivor compacts to row 0 so a single-sided
    // clinical scan doesn't reserve a blank row (issue #298).
    readonly property var _clinicalCellModel: {
        var entries = []
        var displayRow = 0
        if ((viewer._effLeftMask & 0xFF) !== 0)
            entries.push({ side: "left", camId: -1, row: displayRow++, col: 0 })
        if ((viewer._effRightMask & 0xFF) !== 0)
            entries.push({ side: "right", camId: -1, row: displayRow++, col: 0 })
        return entries
    }

    // Aggregate view (#621) — the dev grid with each row's two cells
    // folded into one: display row r's mirrored pair (1-based 4-r | 5+r,
    // pair index 3-r) as a single plot per module, left module in
    // column 0 and right in column 2 (column 1 is the side-break spacer).
    // Rows drop exactly as in the dev grid; a pair with only one camera
    // enabled still gets its cell, which then plots that camera alone.
    readonly property var _aggregateCellModel: {
        var masks = [viewer._effLeftMask & 0xFF, viewer._effRightMask & 0xFF]
        var sides = ["left", "right"]
        var colBase = [0, masks[0] !== 0 ? 2 : 0]
        var entries = []
        var displayRow = 0
        for (var r = 0; r < 4; r++) {
            var p = 3 - r
            var rowBits = (1 << p) | (1 << (7 - p))
            if (!((masks[0] | masks[1]) & rowBits)) continue
            for (var s = 0; s < 2; s++) {
                if (masks[s] & rowBits) {
                    entries.push({ side: sides[s],
                                   camId: viewer._aggregateCamBase + p,
                                   row: displayRow, col: colBase[s] })
                }
            }
            displayRow++
        }
        return entries
    }

    readonly property var _activeCellModel: viewer.averageView
        ? _clinicalCellModel
        : (viewer.aggregateView ? _aggregateCellModel : _devCellModel)

    // Clinical readout column gate — the whole 250 px column collapses when
    // no side has active cameras, not just its individual panels (#298):
    // an empty-but-visible column would push the "No active cameras
    // selected" placeholder off the canvas center (issue #487). The
    // Statistics pane replaces it: it shows the same side-average numbers.
    readonly property bool _showClinicalPanels:
        viewer.averageView && !viewer.statsActive
        && viewer._activeCellModel.length > 0

    // Statistics pane column (#635): shown with the grid, i.e. not over the
    // "No active cameras selected" placeholder. The overlays that belong to
    // the plots (back-to-live pill, hover tooltip, bottom-right controls)
    // are anchored to the viewer's right edge, so they move left by the
    // pane plus the row spacing to stay over the plots.
    readonly property bool _showStatsPanel:
        viewer.statsActive && viewer._activeCellModel.length > 0
    readonly property real _statsInsetPx:
        viewer._showStatsPanel ? statsPanel.width + 8 : 0

    // ── Autoscale recompute (shared by Timer + displayMode change) ────
    // Global mode writes _auto* — the derived primaryYMin/Max bindings
    // above pick the _auto vs setting-bound value based on autoScale.
    // Per-plot mode (#452) instead fills _cellBounds with one range per
    // active cell from that camera's buffer alone; the delegate binding
    // prefers its own entry and falls back to the global range.
    function _validBounds(b) {
        return b && typeof b.yMin === "number" && typeof b.yMax === "number"
    }

    // Shared (global-mode) fit for one metric over the traces the current
    // view draws: the research Average and Aggregate views fit their
    // derived streams (#606, #621); every other view the cameras.
    function _globalBounds(src, metric) {
        if (viewer.researchAverage) return src.compute_bounds_for_side_average(metric)
        if (viewer.aggregateView) return src.compute_bounds_for_aggregate(metric)
        return src.compute_bounds_for_metric(metric)
    }

    function _fitAutoscale(snap) {
        if (!viewer.scanSource) return
        var src = viewer.scanSource
        // Resolve the pair from displayMode directly rather than reading
        // _displayPair: onDisplayModeChanged fires before that derived
        // binding re-evaluates, so the immediate refit on a BFI/BVI ↔
        // Mean/Contrast flip would otherwise fit the pair being left.
        var pair = viewer._pairForMode(viewer.displayMode)
        if (viewer.perPlotActive) {
            // Fit what is on screen (#591): the whole-scan fit let slow
            // BVI drift balloon a cell's axis 20x past the visible trace
            // within a few minutes, and a past excursion stayed inside
            // the percentile clip for ~50x its own duration.
            var w = viewer._visibleWindow()
            // Same window as the last evaluation (scan stopped, view
            // paused): nothing is sliding, the fresh fit is final — snap.
            if (!snap && viewer._lastFitWindow
                    && w.tLo === viewer._lastFitWindow.tLo
                    && w.tHi === viewer._lastFitWindow.tHi)
                snap = true
            viewer._lastFitWindow = w
            // Scan time starts at 0, so a window reaching below it is
            // still filling: outward moves are adopted at once (#613).
            var growNow = w.tLo < 0
            // Targets and shown ranges are per metric pair: a BFI/BVI ↔
            // Mean/Contrast flip starts over (snap), it does not glide
            // from a BVI range to a contrast range.
            var pairKey = pair.primary + "/" + pair.secondary
            var samePair = (viewer._cellTargetsPair === pairKey)
            var prevTargets = samePair ? viewer._cellTargets : ({})
            var targets = ({})
            var cells = viewer._activeCellModel
            for (var i = 0; i < cells.length; i++) {
                var c = cells[i]
                var key = c.side + ":" + c.camId
                var fp = src.compute_bounds_for_cell(c.side, c.camId, pair.primary, w.tLo, w.tHi)
                var fs = src.compute_bounds_for_cell(c.side, c.camId, pair.secondary, w.tLo, w.tHi)
                if (!_validBounds(fp) || !_validBounds(fs)) continue
                var prev = prevTargets[key]
                var p = _followRange(prev ? [prev.pMin, prev.pMax] : null, fp, snap, growNow)
                var s = _followRange(prev ? [prev.sMin, prev.sMax] : null, fs, snap, growNow)
                if (!p || !s) continue   // neutral fit on a brand-new cell: nothing to show yet
                targets[key] = { pMin: p[0], pMax: p[1], sMin: s[0], sMax: s[1] }
            }
            viewer._cellTargets = targets
            viewer._cellTargetsPair = pairKey
            viewer._cellBounds = targets
        } else {
            if (Object.keys(viewer._cellBounds).length > 0) {
                viewer._cellBounds = ({})
                viewer._cellTargets = ({})
                viewer._cellTargetsPair = ""
            }
            var gp = viewer._globalBounds(src, pair.primary)
            if (_validBounds(gp)) {
                viewer._autoPrimaryYMin = gp.yMin
                viewer._autoPrimaryYMax = gp.yMax
            }
            var gs = viewer._globalBounds(src, pair.secondary)
            if (_validBounds(gs)) {
                viewer._autoSecondaryYMin = gs.yMin
                viewer._autoSecondaryYMax = gs.yMax
            }
        }
        viewer._dirty = true
    }

    // ── DVR controls (called from PlotCell MouseArea) ─────────────────
    // Window-bounds: hard floor at 0.5 s so wheel-zoom can't collapse
    // the visible window to nothing; ceiling at 600 s to keep the
    // decimation point count sane for very-long scans.
    readonly property real _minWindowSeconds: 0.5
    readonly property real _maxWindowSeconds: 600.0

    function _ensureFrozen(cause) {
        // Capture the currently-visible window start so pan/zoom from
        // followLive transitions smoothly (no visual jump). After this
        // the caller mutates windowStartT/windowSeconds freely.
        viewer.windowMax = false
        if (viewer.followLive) {
            // Use the snapshot (matches what's actually drawn) rather
            // than re-reading source.liveEdge — avoids a one-frame jump
            // at the moment of pan/zoom on a fast source.
            viewer.windowStartT = Math.max(0, viewer.liveEdgeSnapshot - viewer.windowSeconds)
            // One line per live→paused edge — the recovery already logs
            // as "[Plot] back-to-live" — so a debug bundle can show WHEN
            // the view stopped following live and what input did it.
            console.info("[Plot] live-follow paused (" + (cause || "pan/zoom") + ")")
        }
        viewer.followLive = false
    }

    function setWindow(startT, seconds, cause) {
        _ensureFrozen(cause)
        viewer.windowSeconds = Math.max(_minWindowSeconds, Math.min(_maxWindowSeconds, seconds))
        // Cap startT so the window can't extend past the live edge —
        // otherwise the scrubber inset slides off into empty future
        // space when the user keeps dragging right. Lower bound 0
        // (scan start); upper bound puts the rightmost data at the
        // right edge of the visible plot.
        var maxStart = Math.max(0, viewer.liveEdgeSnapshot - viewer.windowSeconds)
        viewer.windowStartT = Math.max(0, Math.min(maxStart, startT))
        viewer._dirty = true
    }

    function backToLive() {
        viewer.followLive = true
        viewer._dirty = true
    }

    // ── Keyboard shortcut helpers ──────────────────────────────────────
    // Default windowSeconds matches PlotToolbar's "15 s" combo entry —
    // the `0` shortcut resets to this canonical value.
    readonly property real _defaultWindowSeconds: 15

    function _kbPan(seconds) {
        _ensureFrozen("keyboard")
        setWindow(viewer.windowStartT + seconds, viewer.windowSeconds, "keyboard")
    }

    function _kbZoom(factor) {
        _ensureFrozen("keyboard")
        // Zoom around the center of the currently-visible window so the
        // operator's mental anchor stays put on the screen.
        var center = viewer.windowStartT + viewer.windowSeconds / 2
        var newSec = viewer.windowSeconds * factor
        setWindow(center - newSec / 2, newSec, "keyboard")
    }

    function _kbEnd() {
        // Past mode: pin window so the rightmost data sits at the right
        // edge. Live mode: resume followLive (snaps to liveEdge AND
        // keeps tracking new samples as they arrive).
        if (viewer.scanSource && viewer.scanSource.live) {
            backToLive()
        } else {
            setWindow(
                Math.max(0, viewer.liveEdgeSnapshot - viewer.windowSeconds),
                viewer.windowSeconds,
                "keyboard"
            )
        }
    }

    function _kbReset() {
        viewer.windowMax = false
        viewer.windowSeconds = _defaultWindowSeconds
        backToLive()
    }

    // ── Hover crosshair ────────────────────────────────────────────────
    // Cells broadcast cursor time here via cursorAt(); cells read
    // viewer.cursorT to draw the synced vertical line. NaN means hide.
    property real cursorT: NaN

    function cursorAt(t) {
        viewer.cursorT = t
        // Mark dirty so the next paintThrottle tick (≤ 33 ms) repaints
        // every cell with the new crosshair x — no per-mousemove paints.
        viewer._dirty = true
    }

    // ── Trace color per metric ─────────────────────────────────────────
    // BFI/BVI colors come from app config (bfiColor / bviColor) via the
    // bindings below; mean/contrast keep the legacy palette (no config
    // keys exist for them). Every color is passed through the theme's
    // readability guard so a palette tuned for one mode (e.g. white BFI
    // on dark) doesn't render invisible in the other. BloodFlow.qml binds
    // both from the Settings modal; unbound (standalone renders) they fall
    // back to the compiled defaults in config/app_config.py (#630), with
    // the same literals for a host without MotionInterface.defaultConfig.
    readonly property var _defaultConfig: MotionInterface.defaultConfig || ({})
    property color bfiColor: _defaultConfig.bfiColor !== undefined ? _defaultConfig.bfiColor : "#ffffff"
    property color bviColor: _defaultConfig.bviColor !== undefined ? _defaultConfig.bviColor : "#3437db"
    readonly property color bfiInk: AppTheme.readableInk(viewer.bfiColor)
    readonly property color bviInk: AppTheme.readableInk(viewer.bviColor)

    function _traceColorForMetric(m) {
        if (m === "bfi")      return viewer.bfiInk
        if (m === "bvi")      return viewer.bviInk
        if (m === "mean")     return AppTheme.readableInk("#2ECC71")  // green
        if (m === "contrast") return AppTheme.readableInk("#9B59B6")  // purple
        return viewer.bviInk
    }

    // ── Display clamps (GUI-only) ──────────────────────────────────────
    // Numeric readouts for BFI/BVI saturate into [low, high] before
    // formatting. Display-side only — the data stream, CSVs, and trace
    // geometry are untouched. Bounds come from app config (0–10 default).
    readonly property real _bfiClampLow:
        MotionInterface.appConfig.bfiClampLow !== undefined ? MotionInterface.appConfig.bfiClampLow : 0.0
    readonly property real _bfiClampHigh:
        MotionInterface.appConfig.bfiClampHigh !== undefined ? MotionInterface.appConfig.bfiClampHigh : 10.0
    readonly property real _bviClampLow:
        MotionInterface.appConfig.bviClampLow !== undefined ? MotionInterface.appConfig.bviClampLow : 0.0
    readonly property real _bviClampHigh:
        MotionInterface.appConfig.bviClampHigh !== undefined ? MotionInterface.appConfig.bviClampHigh : 10.0

    function clampForDisplay(m, v) {
        if (!isFinite(v)) return v
        if (m === "bfi") return Math.min(Math.max(v, _bfiClampLow), _bfiClampHigh)
        if (m === "bvi") return Math.min(Math.max(v, _bviClampLow), _bviClampHigh)
        return v
    }

    // ── Display-mode pair resolution ───────────────────────────────────
    // Maps the displayMode toggle to the primary/secondary metric pair
    // pushed to every cell.
    function _pairForMode(mode) {
        if (mode === "mean_contrast")
            return { primary: "mean", secondary: "contrast" }
        return { primary: "bfi", secondary: "bvi" }
    }
    readonly property var _displayPair: viewer._pairForMode(viewer.displayMode)

    // ── Viewer-driven paint throttle ───────────────────────────────────
    // Single dirty flag set by ANY samplesAppended emission. A 33 ms
    // Timer ticks paintTick (consumed by every PlotCell) whenever dirty.
    // Caps total cell-paint rate to ~30 Hz regardless of how many
    // samplesAppended signals fire in between, and renders all cells
    // in one pass so they stay visually in lockstep.
    property int paintTick: 0
    property bool _dirty: true   // start true so cells paint at least once

    // Snapshot of source.liveEdge captured once per paintTick. All cells
    // read this (not source.liveEdge directly) so their windows stay
    // perfectly synced even when individual cell paints land at slightly
    // different wall-clock times under load.
    property real liveEdgeSnapshot: 0.0

    Connections {
        target: viewer.scanSource
        ignoreUnknownSignals: true
        function onSamplesAppended(s, c, m, n) {
            viewer._dirty = true
            viewer._profSamplesAccum += n
        }
        // Live source only (ignoreUnknownSignals covers PastScanSource):
        // an async DB-tail window finished loading off-thread — repaint so
        // the history appears even when no live samples are ticking the
        // throttle (e.g. panned back after the scan ended).
        function onHistoryWindowLoaded() {
            viewer._dirty = true
        }
    }

    // ── Per-camera "Connection Lost" badges (issue #174) ───────────────
    // Map "side:camId" → true while the connector's dropout watchdog has
    // that camera marked Connection Lost. Fed by cameraDropoutDetected /
    // cameraDropoutRecovered (both delivered queued on the GUI thread);
    // cleared when a fresh live source arrives (scan start). Reassigned
    // wholesale — never mutated in place — so the cell delegate bindings
    // re-evaluate. Badges only display on the live source (see the
    // delegate's connectionLost binding), so panning to a past scan hides
    // them without losing the state.
    property var _lostCameras: ({})

    function _setCameraLost(side, camId, lost) {
        var m = {}
        for (var k in viewer._lostCameras) m[k] = viewer._lostCameras[k]
        if (lost) m[side + ":" + camId] = true
        else delete m[side + ":" + camId]
        viewer._lostCameras = m
    }

    Connections {
        target: MotionInterface
        function onCameraDropoutDetected(side, camId, elapsed) {
            viewer._setCameraLost(side, camId, true)
        }
        function onCameraDropoutRecovered(side, camId, elapsed) {
            viewer._setCameraLost(side, camId, false)
        }
    }

    // ── Profile HUD state ──────────────────────────────────────────────
    // Hidden behind engineeringMode && showProfiling — clinical users
    // never see this overlay. Counters accumulate per tick; the 1 Hz
    // _profHudTimer below converts them to display values.
    property int _profSamplesAccum: 0        // samples since last 1Hz roll-up
    property real _profPaintTickMs: 0.0      // last tick's dispatch duration
    property real _profCanvasMsSum: 0.0      // current-tick canvas-ms accumulator
    property int _profCanvasCount: 0         // # cells that reported this tick
    property int _profPointsAccum: 0         // points painted this tick
    // Display values — read by the HUD overlay, refreshed at 1 Hz.
    property real profSampleRateHz: 0.0
    property real profPaintTickMsAvg: 0.0
    property real profCanvasMsAvg: 0.0
    property real profCanvasMsMax: 0.0
    property int profPointsLastTick: 0
    property real _profHudLastWall: 0

    // PlotCell calls this from its onPaint with the wall-time it took
    // and the points-painted count. We accumulate, the 1 Hz HUD timer
    // computes the rolling average / max.
    function recordCellPaint(ms, points) {
        viewer._profCanvasMsSum += ms
        viewer._profCanvasCount += 1
        viewer._profPointsAccum += points
        if (ms > viewer.profCanvasMsMax) viewer.profCanvasMsMax = ms
    }

    Timer {
        id: profHudTimer
        interval: 1000
        repeat: true
        // No need to run when the HUD isn't visible — saves the per-tick
        // EWMA + division on every clinical-user session.
        running: viewer._hudVisible
        triggeredOnStart: true
        onTriggered: {
            var now = Date.now()
            if (viewer._profHudLastWall > 0) {
                var dtSec = (now - viewer._profHudLastWall) * 0.001
                if (dtSec > 0) {
                    var instantHz = viewer._profSamplesAccum / dtSec
                    // EWMA α=0.15 matches the legacy plot's rate display.
                    viewer.profSampleRateHz = (viewer.profSampleRateHz === 0)
                        ? instantHz
                        : 0.85 * viewer.profSampleRateHz + 0.15 * instantHz
                }
            }
            viewer._profSamplesAccum = 0
            viewer._profHudLastWall = now
            // Snapshot per-tick canvas stats then reset for the next sec.
            if (viewer._profCanvasCount > 0) {
                viewer.profCanvasMsAvg = viewer._profCanvasMsSum / viewer._profCanvasCount
            }
            viewer.profPointsLastTick = viewer._profPointsAccum
            viewer._profCanvasMsSum = 0
            viewer._profCanvasCount = 0
            viewer._profPointsAccum = 0
            viewer.profCanvasMsMax = 0
        }
    }

    // Runtime toggle — initialized from app_config.showProfiling but
    // flippable from the PlotToolbar's Profiler checkbox at runtime.
    // The toolbar checkbox itself is hidden outside engineering mode,
    // and _hudVisible further gates on engineeringMode so the HUD can't
    // appear in clinical builds even if showProfiling is flipped.
    property bool showProfiling: MotionInterface.appConfig.showProfiling === true
    readonly property bool _hudVisible: MotionInterface.appConfig.engineeringMode === true
                                        && viewer.showProfiling

    Timer {
        id: paintThrottle
        // 33 ms = 30 Hz. Each tick moves the trace ~1 sample at the
        // data rate (40 Hz), so the scroll feels continuous instead
        // of stepwise.
        interval: 33
        running: viewer.scanSource !== null
        repeat: true
        onTriggered: {
            if (viewer._dirty) {
                var t0 = viewer._hudVisible ? Date.now() : 0
                viewer._dirty = false
                viewer.liveEdgeSnapshot = viewer.scanSource ? viewer.scanSource.liveEdge : 0
                if (viewer.windowMax) viewer._applyMaxWindow(true)
                if (viewer._refitPending) {
                    // Coalesced per-plot refit (#591), after the snapshot
                    // so the fit and this paint use the same window. The
                    // refit marks dirty for a paint we are about to do.
                    viewer._refitPending = false
                    viewer._recomputeAutoscale()
                    viewer._dirty = false
                }
                viewer.paintTick++
                if (viewer._hudVisible) {
                    var dt = Date.now() - t0
                    viewer.profPaintTickMsAvg = (viewer.profPaintTickMsAvg === 0)
                        ? dt
                        : 0.85 * viewer.profPaintTickMsAvg + 0.15 * dt
                }
            }
        }
    }

    // Source change forces an immediate paint without waiting for the
    // first samplesAppended; also resets followLive so each new source
    // (live or past) opens at its own latest window.
    onScanSourceChanged: {
        viewer.liveEdgeSnapshot = viewer.scanSource ? viewer.scanSource.liveEdge : 0
        viewer.followLive = true
        if (viewer.windowMax) viewer._applyMaxWindow(false)
        viewer._dirty = true
        // Fresh live source = new scan → clear stale Connection Lost
        // badges. A past (non-live) source keeps the state; its badges
        // are already hidden by the delegate's live-only binding.
        if (viewer.scanSource && viewer.scanSource.live === true)
            viewer._lostCameras = ({})
        // A new source is new content: no per-plot range carries over.
        // A scan starts with no samples, so the refit below got only
        // neutral fits and each cell held the PREVIOUS source's range;
        // the 0.5 s evaluations then lagged away from it for seconds,
        // with the traces off-axis meanwhile (#613). With no previous
        // range, a cell's first real fit snaps.
        viewer._cellTargets = ({})
        viewer._cellTargetsPair = ""
        viewer._lastFitWindow = null
        // Re-fit y-axis to the new source's data immediately, otherwise
        // a past scan loaded with very different value ranges would draw
        // off-axis until the next autoscale tick.
        viewer._recomputeAutoscale()
    }

    // Autoscale tick — every 3 s in global mode: compute_bounds_for_metric
    // walks every sample across all buffers, so the per-call cost scales
    // with scan duration; 3 s amortizes that work without making the
    // y-axis feel unresponsive (a 3-second delay between bound adjustments
    // is hard to notice during live monitoring). Per-plot mode (#591) fits
    // only the visible window, which is cheap (and stays cheap zoomed
    // out: long windows are subsampled, #614), so it evaluates every
    // 0.5 s (= _perPlotEvalSec, the lag math depends on it) and lets
    // the smoothed target follow rather than snap.
    Timer {
        interval: viewer.perPlotActive ? 500 : 3000
        running: viewer.autoScale && viewer.scanSource !== null
        repeat: true
        triggeredOnStart: true
        onTriggered: viewer._autoscaleTick()
    }

    // Window-seconds options — duplicated here from the old PlotToolbar
    // so the new bottom-right overlay can use the same list. Keeping
    // the labels formatter symmetric (15 → "15 s", 300 → "5 min").
    readonly property var _windowOptions: [
        { value: 5,   label: "5 s" },
        { value: 15,  label: "15 s" },
        { value: 30,  label: "30 s" },
        { value: 60,  label: "1 min" },
        { value: 300, label: "5 min" },
        { value: viewer._windowMaxValue, label: "Max" }
    ]
    // Menu value of the "Max" entry: not a length, the whole scan.
    readonly property real _windowMaxValue: -1

    // The Max window: everything from the scan's start (t = 0) to the
    // live-edge snapshot, following live, so the cells draw the whole
    // scan (and a live scan's window grows as it runs). It is not capped
    // at _maxWindowSeconds: the cells and the DB tail decimate to the
    // plot width, so the point count doesn't grow with the window.
    // `growing` is true on the paint tick's per-frame resize.
    function _applyMaxWindow(growing) {
        var s = Math.max(viewer._minWindowSeconds, viewer.liveEdgeSnapshot)
        viewer.followLive = true
        if (viewer.windowSeconds === s) return
        viewer._maxAutoGrow = growing
        viewer.windowSeconds = s
        viewer._maxAutoGrow = false
    }

    function _labelForWindowSeconds(s) {
        for (var i = 0; i < viewer._windowOptions.length; i++) {
            if (viewer._windowOptions[i].value === s)
                return viewer._windowOptions[i].label
        }
        // Custom (wheel-zoomed) value — show as "<n>s" or "<m>m" tersely.
        if (s >= 60) return Math.round(s / 60 * 10) / 10 + " min"
        return Math.round(s * 10) / 10 + " s"
    }

    // Triggered by the bottom-right back-to-live overlay button.
    function _backToLiveRequested() {
        if (viewer.scanSource && viewer.scanSource.live === false
                && MotionInterface.liveSourceAvailable) {
            MotionInterface.showLiveSource()
            console.info("[Plot] back-to-live (past → live source)")
        } else {
            viewer.backToLive()
            console.info("[Plot] back-to-live (followLive → true)")
        }
    }

    // Triggered by the bottom-right window-seconds menu.
    function _windowSecondsRequested(s) {
        if (s === viewer._windowMaxValue) {
            viewer.windowMax = true
            viewer._applyMaxWindow(false)
            viewer._dirty = true
            console.info("[Plot] windowSeconds → Max (" + viewer.windowSeconds + " s)")
            return
        }
        viewer.windowMax = false
        if (viewer.followLive) {
            viewer.windowSeconds = s
        } else {
            viewer.setWindow(viewer.windowStartT, s)
        }
        viewer._dirty = true
        console.info("[Plot] windowSeconds → " + s + " s")
    }

    // Large per-side readout panel — clinical mode and the research
    // Average view (#606), one per plot row, sitting to the left of the
    // plot. Mirrors the legacy ReducedPlotView side column: side label up
    // top, big mono values beneath. Values are the side-averaged stream
    // (cam_id = -1), refreshed on paintTick and clamped for display.
    // Clinical always reads BFI/BVI; the research view follows the plots'
    // BFI/BVI ↔ Mean/Contrast pair so the numbers match the traces.
    component SideMetricPanel: Item {
        id: panel
        property string panelSide: "left"
        readonly property string topMetric:
            viewer.effectiveClinical ? "bfi" : viewer._displayPair.primary
        readonly property string bottomMetric:
            viewer.effectiveClinical ? "bvi" : viewer._displayPair.secondary

        function _metricLabel(m) {
            return m.toUpperCase()
        }

        function _displayText(metricName) {
            void viewer.paintTick  // dependency
            if (!viewer.scanSource) return "--"
            var v = viewer.scanSource.value_at(
                panel.panelSide, -1, metricName, viewer.liveEdgeSnapshot)
            if (!isFinite(v)) return "--"
            return viewer.clampForDisplay(metricName, v).toFixed(2)
        }

        ColumnLayout {
            anchors.fill: parent
            anchors.margins: 16
            spacing: 2

            Text {
                text: panel.panelSide.toUpperCase()
                color: AppTheme.textSecondary
                font.pixelSize: 20
                font.weight: Font.DemiBold
            }

            Item { Layout.fillHeight: true }

            Text {
                text: panel._metricLabel(panel.topMetric)
                color: viewer._traceColorForMetric(panel.topMetric)
                font.pixelSize: 24
                font.weight: Font.DemiBold
            }
            Text {
                text: panel._displayText(panel.topMetric)
                color: AppTheme.textPrimary
                font.pixelSize: 60
                font.weight: Font.Bold
                font.family: "Roboto Mono"
            }

            Item { height: 10 }

            Text {
                text: panel._metricLabel(panel.bottomMetric)
                color: viewer._traceColorForMetric(panel.bottomMetric)
                font.pixelSize: 24
                font.weight: Font.DemiBold
            }
            Text {
                text: panel._displayText(panel.bottomMetric)
                color: AppTheme.textPrimary
                font.pixelSize: 60
                font.weight: Font.Bold
                font.family: "Roboto Mono"
            }

            Item { Layout.fillHeight: true }
        }
    }

    ColumnLayout {
        anchors.fill: parent
        anchors.margins: 12
        spacing: 8

        RowLayout {
            Layout.fillWidth: true
            Layout.fillHeight: true
            spacing: 8

            // Clinical mode: large readouts beside the plots, one panel
            // per stacked plot row. Equal fillHeight keeps each panel
            // aligned with its row. fillWidth must be EXPLICITLY false:
            // nested layouts default it to true, which would make this
            // column compete with the grid for the whole row width.
            ColumnLayout {
                visible: viewer._showClinicalPanels
                Layout.fillWidth: false
                Layout.fillHeight: true
                Layout.preferredWidth: 250
                spacing: 6

                // Each side's readout panel is shown only when that side
                // has active cameras, mirroring _clinicalCellModel — a
                // disconnected sensor (or a single-sided recorded scan)
                // leaves no dead "--" panel behind (issue #298).
                SideMetricPanel {
                    panelSide: "left"
                    visible: (viewer._effLeftMask & 0xFF) !== 0
                    Layout.fillWidth: true
                    Layout.fillHeight: visible
                    Layout.preferredHeight: visible ? -1 : 0
                }
                SideMetricPanel {
                    panelSide: "right"
                    visible: (viewer._effRightMask & 0xFF) !== 0
                    Layout.fillWidth: true
                    Layout.fillHeight: visible
                    Layout.preferredHeight: visible ? -1 : 0
                }
            }

            GridLayout {
                id: grid
                visible: viewer._activeCellModel.length > 0
                Layout.fillWidth: true
                Layout.fillHeight: true
                // Clinical mode / Average view: single column, 2 stacked
                // cells. Individual view: 4 columns; +1 spacer column
                // (col 2) when both sides are active, for a visual break
                // between the modules. Aggregate view: one column per
                // module, spacer at col 1.
                columns: viewer.averageView ? 1
                    : viewer.aggregateView ? (viewer._sideGapActive ? 3 : 2)
                    : (viewer._sideGapActive ? 5 : 4)
                rowSpacing: 6
                columnSpacing: 6

                // Side-break spacer — fixed-width empty column 2 between the
                // left (cols 0-1) and right (cols 3-4) modules; column 1 in
                // the Aggregate view. fillWidth is false so it stays a fixed
                // gap; the plot cells (fillWidth) absorb the rest of the row
                // width around it.
                Item {
                    visible: viewer._sideGapActive
                    Layout.row: 0
                    Layout.column: viewer._sideGapCol
                    Layout.fillWidth: false
                    Layout.fillHeight: false
                    Layout.preferredWidth: viewer._sideGapPx
                }

                Repeater {
                    model: viewer._activeCellModel
                    delegate: PlotCell {
                        Layout.row: modelData.row
                        Layout.column: modelData.col
                        Layout.fillWidth: true
                        Layout.fillHeight: true
                        source: viewer.scanSource
                        side: modelData.side
                        camId: modelData.camId
                        label: viewer._cellLabel(modelData.side, modelData.camId, false)
                        // An averaged cell leaves naming its side to the
                        // large side panel beside it, unless the
                        // Statistics pane has replaced those panels.
                        showLabel: modelData.camId !== -1 || !viewer._showClinicalPanels
                        windowSeconds: viewer.windowSeconds
                        followLive: viewer.followLive
                        windowStartT: viewer.windowStartT
                        // Per-plot autoscale (#452): this cell's own fitted
                        // range when active and already computed, else the
                        // viewer-wide range (global autoscale or manual).
                        property var _ownBounds: viewer.perPlotActive
                            ? viewer._cellBounds[modelData.side + ":" + modelData.camId]
                            : undefined
                        metric: viewer._displayPair.primary
                        yMin: _ownBounds ? _ownBounds.pMin : viewer.primaryYMin
                        yMax: _ownBounds ? _ownBounds.pMax : viewer.primaryYMax
                        traceColor: viewer._traceColorForMetric(viewer._displayPair.primary)
                        secondaryMetric: viewer._displayPair.secondary
                        secondaryYMin: _ownBounds ? _ownBounds.sMin : viewer.secondaryYMin
                        secondaryYMax: _ownBounds ? _ownBounds.sMax : viewer.secondaryYMax
                        secondaryColor: viewer._traceColorForMetric(viewer._displayPair.secondary)
                        showValueLabels: viewer.showCellValues
                        showAxisLabels: viewer.showAxisLabels
                        showTemperature: MotionInterface.appConfig.engineeringMode === true
                        // Movement shading (#783): research, or clinical with
                        // the engineering unlock.
                        showMotion: MotionInterface.appConfig.motionShadingEnabled === true
                                    && (MotionInterface.appConfig.clinicalMode !== true
                                        || MotionInterface.appConfig.engineeringMode === true)
                        motionAccelYellowG: Number(MotionInterface.appConfig.motionAccelYellowG) || 0
                        motionAccelRedG: Number(MotionInterface.appConfig.motionAccelRedG) || 0
                        motionGyroYellowDps: Number(MotionInterface.appConfig.motionGyroYellowDps) || 0
                        motionGyroRedDps: Number(MotionInterface.appConfig.motionGyroRedDps) || 0
                        paintTick: viewer.paintTick
                        liveEdgeSnapshot: viewer.liveEdgeSnapshot
                        panZoomTarget: viewer
                        cursorT: viewer.cursorT
                        // Live-source only: past scans have no "current"
                        // connection state to report (issue #174).
                        connectionLost: viewer.scanSource !== null
                            && viewer.scanSource.live === true
                            && viewer._cellLost(modelData.side, modelData.camId)
                        connectionLostText: viewer._cellLostText(
                            modelData.side, modelData.camId)
                    }
                }
            }

            // Placeholder when no cameras are active (both masks 0). Lets the
            // viewer still show its toolbar + scan-source state without an
            // empty grid below it.
            Item {
                visible: viewer._activeCellModel.length === 0
                Layout.fillWidth: true
                Layout.fillHeight: true
                Text {
                    anchors.centerIn: parent
                    text: "No active cameras selected"
                    color: AppTheme.textTertiary
                    font.pixelSize: 14
                    font.family: "Roboto Mono"
                }
            }

            // Statistics pane (#635), right of the plots. Sized by its own
            // content (fillWidth explicitly false, as for the clinical
            // column), within 40% of the viewer so the plots keep the rest.
            StatisticsPanel {
                id: statsPanel
                visible: viewer._showStatsPanel
                Layout.fillWidth: false
                Layout.fillHeight: true
                Layout.preferredWidth: implicitWidth
                maxWidth: viewer.width * 0.4
                host: viewer
                source: viewer.scanSource
                cells: viewer._activeCellModel
                primaryMetric: viewer._displayPair.primary
                secondaryMetric: viewer._displayPair.secondary
                primaryColor: viewer._traceColorForMetric(viewer._displayPair.primary)
                secondaryColor: viewer._traceColorForMetric(viewer._displayPair.secondary)
                readoutT: viewer.liveEdgeSnapshot
            }
        }

        PlotScrubber {
            id: scrubber
            Layout.fillWidth: true
            Layout.preferredHeight: 28
            visible: viewer.scanSource !== null
            focusTarget: viewer
            fullScanDuration: viewer.liveEdgeSnapshot
            // When followLive, project the visible window onto the live
            // edge so the inset stays glued to the right; when paused
            // (panned/zoomed), reflect the user-set windowStartT.
            windowStartT: viewer.followLive
                ? Math.max(0, viewer.liveEdgeSnapshot - viewer.windowSeconds)
                : viewer.windowStartT
            windowSeconds: viewer.windowSeconds
            followLive: viewer.followLive

            onPanRequested: function(startT) {
                viewer.setWindow(startT, viewer.windowSeconds, "scrubber")
                console.info("[Plot] scrubber pan → " + startT.toFixed(2) + " s")
            }
        }
    }

    // ── Hover tooltip ──────────────────────────────────────────────────
    // Top-right floating panel: appears when cursorT is finite (hover
    // active over any cell), lists the time + per-cell primary/secondary
    // values at that time. Per-cell values are queried from the source
    // via value_at() each tick — bound to paintTick so the tooltip
    // refreshes in lockstep with the cells.
    Rectangle {
        id: hoverTooltip
        visible: isFinite(viewer.cursorT) && viewer.scanSource !== null
                  && viewer._activeCellModel.length > 0
        anchors.top: parent.top
        anchors.right: parent.right
        // When the back-to-live pill is showing in the top-right corner,
        // push the tooltip down past it (BTL height + same rim margin
        // we use between the BTL pill and the plot rim) so the two
        // don't overlap. Otherwise sit at the standard edge margin.
        anchors.topMargin: viewer._overlayEdgeMarginPx
                           + (viewer._showBackToLive
                              ? backToLiveOverlay.height + viewer._overlayMarginPx
                              : 0)
        anchors.rightMargin: viewer._overlayEdgeMarginPx + viewer._statsInsetPx
        color: AppTheme.overlayBgSolid
        border.color: AppTheme.borderSubtle
        border.width: 1
        radius: 4
        width: tooltipColumn.implicitWidth + 16
        height: tooltipColumn.implicitHeight + 12

        // Force a recompute of the rows when paintTick advances. We bind
        // to paintTick rather than cursorT so the tooltip only refreshes
        // at the throttled tick rate, not on every mousemove.
        property var _rows: {
            void viewer.paintTick  // dependency
            if (!isFinite(viewer.cursorT) || !viewer.scanSource) return []
            var t = viewer.cursorT
            var primMetric = viewer._displayPair.primary
            var secMetric = viewer._displayPair.secondary
            var primColor = viewer._traceColorForMetric(primMetric)
            var secColor = viewer._traceColorForMetric(secMetric)
            var rows = []
            for (var i = 0; i < viewer._activeCellModel.length; i++) {
                var c = viewer._activeCellModel[i]
                var pv = viewer.clampForDisplay(primMetric,
                    viewer.scanSource.value_at(c.side, c.camId, primMetric, t))
                var sv = viewer.clampForDisplay(secMetric,
                    viewer.scanSource.value_at(c.side, c.camId, secMetric, t))
                rows.push({
                    // "L3", "L1+8" (Aggregate) or "L AVG" (side average).
                    label: viewer._cellLabel(c.side, c.camId, true),
                    pVal: pv, pColor: primColor,
                    sVal: sv, sColor: secColor,
                })
            }
            return rows
        }

        Column {
            id: tooltipColumn
            anchors.left: parent.left
            anchors.top: parent.top
            anchors.margins: 8
            spacing: 1

            Text {
                text: {
                    var t = viewer.cursorT
                    if (!isFinite(t)) return ""
                    var mins = Math.floor(t / 60)
                    var secs = (t - mins * 60).toFixed(3)
                    return "t = " + mins + ":" + (secs < 10 ? "0" + secs : secs) + " s"
                }
                color: AppTheme.textSecondary
                font.pixelSize: 11
                font.family: "Roboto Mono"
                font.bold: true
            }
            Repeater {
                model: hoverTooltip._rows
                delegate: Row {
                    spacing: 6
                    Text {
                        text: modelData.label
                        width: 30
                        color: AppTheme.textSecondary
                        font.pixelSize: 10
                        font.family: "Roboto Mono"
                    }
                    Text {
                        text: isFinite(modelData.pVal) ? modelData.pVal.toFixed(2) : "—"
                        width: 50
                        horizontalAlignment: Text.AlignRight
                        color: modelData.pColor
                        font.pixelSize: 10
                        font.family: "Roboto Mono"
                    }
                    Text {
                        text: isFinite(modelData.sVal) ? modelData.sVal.toFixed(2) : "—"
                        width: 50
                        horizontalAlignment: Text.AlignRight
                        color: modelData.sColor
                        font.pixelSize: 10
                        font.family: "Roboto Mono"
                    }
                }
            }
        }
    }

    // ── Overlay margins ───────────────────────────────────────────────
    // Plot grid lives inside a ColumnLayout that's anchored fill to the
    // viewer with a 12 px outer margin. Visual rim margin we want
    // between an overlay and the plot cell edge is another 12 px. So
    // for the LEFT/RIGHT/TOP edges (anchored to viewer's edges) the
    // total margin is outer-layout-margin + rim-margin. The BOTTOM
    // edge is further inset by the scrubber area (scrubber height +
    // ColumnLayout.spacing) while the scrubber is shown. With no scan
    // source it is hidden and the grid reaches down into its strip, so
    // the bottom-right controls (shown before a scan, #708) drop with it.
    readonly property real _overlayMarginPx: 12      // rim margin (inside grid)
    readonly property real _outerLayoutMarginPx: 12  // ColumnLayout.anchors.margins
    readonly property real _scrubberAreaPx: scrubber.visible ? 28 + 8 : 0
    // Convenience: full edge margin from viewer.{right,top,left}.
    readonly property real _overlayEdgeMarginPx: _outerLayoutMarginPx + _overlayMarginPx
    // Convenience: full bottom margin from viewer.bottom.
    readonly property real _overlayBottomMarginPx: _outerLayoutMarginPx + _scrubberAreaPx + _overlayMarginPx

    // Signals back to the host (BloodFlow.qml) for state that's owned by
    // settingsModal — Autoscale and BFI/BVI ↔ Mean/Contrast persist in
    // app config and are also reachable from the Settings modal, so the
    // bottom-right popup switches just request changes; BloodFlow.qml
    // applies them to settingsModal, which then flows back into the
    // viewer's `autoScale` / `displayMode` bindings, and persists them.
    signal autoScaleToggleRequested(bool enabled)
    signal displayModeToggleRequested(bool bfiBviMode)

    // ── Top-right overlay: back-to-live ───────────────────────────────
    // Same spacing guidelines as bottom-right overlay group.
    readonly property bool _showBackToLive:
        viewer.scanSource !== null
        && (
            (viewer.scanSource.live === false && MotionInterface.liveSourceAvailable)
            || (viewer.scanSource.live === true && !viewer.followLive)
        )

    Rectangle {
        id: backToLiveOverlay
        visible: viewer._showBackToLive
        width: backToLiveText.implicitWidth + 28
        height: 36
        radius: 18
        anchors.top: parent.top
        anchors.right: parent.right
        anchors.topMargin: viewer._overlayEdgeMarginPx
        anchors.rightMargin: viewer._overlayEdgeMarginPx + viewer._statsInsetPx
        z: 6
        color: AppTheme.overlayBg
        border.color: AppTheme.accentRed
        border.width: 1

        Text {
            id: backToLiveText
            anchors.centerIn: parent
            text: (viewer.scanSource !== null
                   && viewer.scanSource.live === false
                   && MotionInterface.liveSourceAvailable)
                  ? "← Back to live scan"
                  : "● Back to live"
            color: AppTheme.accentRed
            font.pixelSize: 13
            font.family: "Roboto Mono"
        }

        MouseArea {
            anchors.fill: parent
            cursorShape: Qt.PointingHandCursor
            onClicked: viewer._backToLiveRequested()
        }
    }

    // ── Top-center overlay: "Viewing" scan badge (issue #245) ──────────
    // Names the replayed past scan so it's always clear which scan the plots
    // show. Past-scan only — hidden during live monitoring (live is the
    // implied default) and when nothing is loaded. The source carries the
    // identity (userLabel/dateTime), derived from the same session row the
    // History list renders, so the badge can't disagree with the clicked row.
    readonly property string _scanBadgeLabel:
        (viewer.scanSource && viewer.scanSource.userLabel) || ""
    // Full "YYYY-MM-DD HH:MM:SS", seconds included (#456): operators match
    // the loaded scan against their acquisition records to the second, and
    // the History list shows the same string.
    readonly property string _scanBadgeDate:
        (viewer.scanSource && viewer.scanSource.dateTime) || ""
    readonly property string _scanBadgeText:
        viewer._scanBadgeLabel.length > 0
            ? (viewer._scanBadgeLabel + " · " + viewer._scanBadgeDate)
            : viewer._scanBadgeDate
    readonly property bool _showScanBadge:
        viewer.scanSource !== null
        && viewer.scanSource.live === false
        && viewer._scanBadgeText.length > 0

    Rectangle {
        id: scanBadge
        // No MouseArea: a bare Rectangle doesn't consume pointer events, so
        // plot interaction beneath the badge passes straight through (same
        // as the profiler HUD overlay).
        visible: viewer._showScanBadge
        anchors.top: parent.top
        anchors.horizontalCenter: parent.horizontalCenter
        anchors.topMargin: viewer._overlayEdgeMarginPx
        z: 6
        width: scanBadgeRow.implicitWidth + 28
        height: 36
        radius: 18
        color: AppTheme.overlayBg
        border.color: AppTheme.borderSubtle
        border.width: 1

        // Never wider than the viewer: a long operator label elides so the
        // date/time (the part being cross-checked, #456) always stays whole.
        readonly property real _maxRowWidth:
            Math.max(0, viewer.width - 2 * viewer._overlayEdgeMarginPx - 28)

        Row {
            id: scanBadgeRow
            anchors.centerIn: parent
            spacing: 8
            Text {
                id: scanBadgeViewing
                anchors.verticalCenter: parent.verticalCenter
                text: "Viewing"
                color: AppTheme.textTertiary
                font.pixelSize: 12
                font.family: "Roboto Mono"
            }
            Text {
                id: scanBadgeLabelText
                visible: viewer._scanBadgeLabel.length > 0
                anchors.verticalCenter: parent.verticalCenter
                width: Math.max(0, Math.min(implicitWidth,
                    scanBadge._maxRowWidth - scanBadgeViewing.implicitWidth
                    - scanBadgeDateText.implicitWidth - scanBadgeRow.spacing * 2))
                text: viewer._scanBadgeLabel + " ·"
                elide: Text.ElideRight
                color: AppTheme.textPrimary
                font.pixelSize: 13
                font.weight: Font.DemiBold
                font.family: "Roboto Mono"
            }
            Text {
                id: scanBadgeDateText
                anchors.verticalCenter: parent.verticalCenter
                text: viewer._scanBadgeDate
                color: AppTheme.textPrimary
                font.pixelSize: 13
                font.weight: Font.DemiBold
                font.family: "Roboto Mono"
            }
        }
    }

    // ── Bottom-right overlay: window-seconds pill + three-dot menu ────
    // Window-seconds pill shows the current zoom and opens a dropdown
    // menu of the canonical zoom options when clicked. The three-dot
    // button to its right opens a popup of segmented switches (#622):
    // research view mode (#606, #621), scale (fixed / global / per-plot,
    // #452), metric pair and the Statistics pane (#635), plus the dev-only
    // profiler switch.
    //
    // Shown with or without a scan source (#708), so the window and the
    // display options can be set before the first scan: both edit viewer
    // and config state that outlives the source (onScanSourceChanged
    // leaves windowSeconds alone), and every refit they trigger is a no-op
    // until a source is bound. Shown only with the plot grid, though: on
    // the "No active cameras selected" placeholder (no sensor connected,
    // or no camera selected) there are no plots to set up yet, and the
    // controls would only crowd that screen.
    Row {
        id: bottomRightOverlay
        visible: grid.visible
        spacing: 8
        anchors.right: parent.right
        anchors.bottom: parent.bottom
        anchors.rightMargin: viewer._overlayEdgeMarginPx + viewer._statsInsetPx
        anchors.bottomMargin: viewer._overlayBottomMarginPx
        z: 6

        Rectangle {
            id: windowSecondsPill
            width: windowSecondsText.implicitWidth + 38
            height: 36
            radius: 18
            color: AppTheme.overlayBg
            border.color: AppTheme.borderSubtle
            border.width: 1

            Text {
                id: windowSecondsText
                anchors.left: parent.left
                anchors.leftMargin: 14
                anchors.verticalCenter: parent.verticalCenter
                text: viewer.windowMax ? "Max"
                    : viewer._labelForWindowSeconds(viewer.windowSeconds)
                color: AppTheme.textPrimary
                font.pixelSize: 13
                font.family: "Roboto Mono"
            }
            Text {
                anchors.right: parent.right
                anchors.rightMargin: 12
                anchors.verticalCenter: parent.verticalCenter
                text: "▾"
                color: AppTheme.textTertiary
                font.pixelSize: 12
            }

            MouseArea {
                anchors.fill: parent
                cursorShape: Qt.PointingHandCursor
                onClicked: windowSecondsMenu.popup(windowSecondsPill, 0, windowSecondsPill.height + 4)
            }

            Menu {
                id: windowSecondsMenu
                // Match the bottom-right settings popup's visual style
                // — same translucent dark card, subtle border, rounded
                // corners — so the two corner overlays read as parts
                // of the same control system.
                //
                // Item text and hover fill come from AppTheme, not the
                // Controls style (#538): main.py pins Material *Dark*
                // app-wide, so the default MenuItem text is always white
                // and vanished on this card in the Light theme. The items
                // keep an explicit implicitWidth so the menu still sizes
                // (a bare Text contentItem once left it zero-width and
                // the items un-clickable).
                padding: 6
                implicitWidth: 120
                background: Rectangle {
                    color: AppTheme.overlayBgSolid
                    border.color: AppTheme.borderSubtle
                    border.width: 1
                    radius: 8
                }
                Repeater {
                    model: viewer._windowOptions
                    MenuItem {
                        id: windowOptionItem
                        text: modelData.label
                        font.family: "Roboto Mono"
                        font.pixelSize: 13
                        implicitWidth: 108
                        implicitHeight: 36
                        leftPadding: 12
                        rightPadding: 12
                        contentItem: Text {
                            text: windowOptionItem.text
                            font: windowOptionItem.font
                            color: AppTheme.textPrimary
                            verticalAlignment: Text.AlignVCenter
                            elide: Text.ElideRight
                        }
                        background: Rectangle {
                            radius: 4
                            color: windowOptionItem.highlighted || windowOptionItem.down
                                   ? AppTheme.bgHover : "transparent"
                        }
                        onTriggered: viewer._windowSecondsRequested(modelData.value)
                    }
                }
            }
        }

        Rectangle {
            id: settingsMenuButton
            // In clinical mode every research row (view, scale, metrics)
            // is hidden, leaving the dev-only Profiler as the sole
            // possible entry. Hide the button entirely when it would
            // open an empty card.
            visible: !viewer.effectiveClinical
                     || MotionInterface.appConfig.engineeringMode === true
            width: 36
            height: 36
            radius: 18
            color: settingsPopup.opened
                   ? Qt.alpha(AppTheme.accentInteractive, 0.85)
                   : AppTheme.overlayBg
            border.color: settingsPopup.opened ? AppTheme.accentInteractive : AppTheme.borderSubtle
            border.width: 1

            Text {
                anchors.centerIn: parent
                text: "⋯"
                color: settingsPopup.opened ? "white" : AppTheme.textPrimary
                font.pixelSize: 20
                font.bold: true
            }

            MouseArea {
                anchors.fill: parent
                cursorShape: Qt.PointingHandCursor
                onClicked: settingsPopup.opened ? settingsPopup.close() : settingsPopup.open()
            }

            // Popup opens UPWARD from the button so it doesn't cover
            // the scrubber. Width tracks the widest row.
            Popup {
                id: settingsPopup
                parent: settingsMenuButton
                x: settingsMenuButton.width - width
                y: -height - 6
                padding: 0
                width: popupColumn.implicitWidth + 24
                height: popupColumn.implicitHeight + 16
                modal: false
                focus: true
                closePolicy: Popup.CloseOnEscape | Popup.CloseOnPressOutsideParent

                background: Rectangle {
                    color: AppTheme.overlayBgSolid
                    border.color: AppTheme.borderSubtle
                    border.width: 1
                    radius: 8
                }

                // Mini Switch styled to match SettingsModal's PillSwitch —
                // accent-background pill with white thumb when on, plain
                // background when off. Animated thumb glide on toggle.
                component PopupPillSwitch: Switch {
                    id: psCtrl
                    scale: 0.9
                    indicator: Rectangle {
                        x:      psCtrl.leftPadding
                        y:      (psCtrl.height - height) / 2
                        width:  44; height: 24; radius: 12
                        color:  psCtrl.checked ? AppTheme.accentInteractive : AppTheme.bgInput
                        border.color: psCtrl.checked ? AppTheme.accentInteractive : AppTheme.borderSoft
                        border.width: 1
                        Behavior on color { ColorAnimation { duration: 120 } }

                        Rectangle {
                            x:      psCtrl.checked ? parent.width - width - 3 : 3
                            y:      3; width: 18; height: 18; radius: 9
                            color:  "#FFFFFF"
                            Behavior on x { NumberAnimation { duration: 120 } }
                        }
                    }
                }

                // Segmented "bubble" switch (#622): one pill per option in
                // a rounded track, the selected one filled with the accent.
                // options: [{ value, label }]; current: the selected value.
                // A click on an unselected option emits picked(value); the
                // caller writes the state and `current` follows it back.
                component PopupSegmented: Rectangle {
                    id: seg
                    property var options: []
                    property string current: ""
                    signal picked(string value)
                    width: segButtons.implicitWidth + 4
                    height: 28
                    radius: 14
                    color: AppTheme.bgInput
                    border.color: AppTheme.borderSoft
                    border.width: 1
                    Row {
                        id: segButtons
                        anchors.centerIn: parent
                        Repeater {
                            model: seg.options
                            delegate: Rectangle {
                                id: segButton
                                readonly property bool selected: seg.current === modelData.value
                                width: segLabel.implicitWidth + 24
                                height: 24
                                radius: 12
                                color: selected ? AppTheme.accentInteractive : "transparent"
                                Behavior on color { ColorAnimation { duration: 120 } }
                                Accessible.role: Accessible.Button
                                Accessible.name: modelData.label
                                Text {
                                    id: segLabel
                                    anchors.centerIn: parent
                                    text: modelData.label
                                    color: segButton.selected ? "white" : AppTheme.textPrimary
                                    font.pixelSize: 12
                                    font.family: "Roboto Mono"
                                }
                                MouseArea {
                                    anchors.fill: parent
                                    cursorShape: Qt.PointingHandCursor
                                    onClicked: if (!segButton.selected) seg.picked(modelData.value)
                                }
                            }
                        }
                    }
                }

                contentItem: Column {
                    id: popupColumn
                    spacing: 8
                    padding: 12
                    // One label column for every row, and one switch column
                    // as wide as the widest switch, each switch centered in
                    // it, so the switches share a center line whatever the
                    // label and option lengths.
                    readonly property real labelWidth: Math.max(
                        viewLabel.implicitWidth, scaleLabel.implicitWidth,
                        metricsLabel.implicitWidth, statsLabel.implicitWidth)
                    readonly property real selectorWidth: Math.max(
                        viewModeSelector.width, scaleSelector.width,
                        metricsSelector.width, statsSelector.width)

                    // Research view mode (#606): Individual (one plot per
                    // camera) | Aggregate (one plot per mirrored camera
                    // pair, #621) | Average (one averaged plot per module).
                    // Same gate as viewer.researchViewMode: never in a
                    // clinical build, nor while replaying a clinical scan
                    // (it only holds the averages).
                    Row {
                        id: viewModeRow
                        visible: !viewer.clinicalMode && !viewer.effectiveClinical
                        spacing: 10
                        Text {
                            id: viewLabel
                            width: popupColumn.labelWidth
                            anchors.verticalCenter: viewModeSlot.verticalCenter
                            text: "View"
                            color: AppTheme.textSecondary
                            font.pixelSize: 12
                            font.family: "Roboto Mono"
                        }
                        Item {
                            id: viewModeSlot
                            width: popupColumn.selectorWidth
                            height: viewModeSelector.height
                            PopupSegmented {
                                id: viewModeSelector
                                anchors.horizontalCenter: parent.horizontalCenter
                                Accessible.name: "View"
                                options: [
                                    { value: "individual", label: "Individual" },
                                    { value: "aggregate",  label: "Aggregate" },
                                    { value: "average",    label: "Average" }
                                ]
                                current: viewer.researchViewMode
                                onPicked: function(value) {
                                    MotionInterface.setConfig("plotViewMode", value)
                                    console.info("[Plot] view mode → " + value)
                                }
                            }
                        }
                    }

                    // Y-axis scale (#622): Fixed | Global | Per Plot — see
                    // viewer.scaleMode. Hidden in clinical mode: autoscale
                    // is not offered there; the view always uses the
                    // configured manual bounds.
                    Row {
                        id: scaleRow
                        visible: !viewer.effectiveClinical
                        spacing: 10
                        Text {
                            id: scaleLabel
                            width: popupColumn.labelWidth
                            anchors.verticalCenter: scaleSlot.verticalCenter
                            text: "Scale"
                            color: AppTheme.textSecondary
                            font.pixelSize: 12
                            font.family: "Roboto Mono"
                        }
                        Item {
                            id: scaleSlot
                            width: popupColumn.selectorWidth
                            height: scaleSelector.height
                            PopupSegmented {
                                id: scaleSelector
                                anchors.horizontalCenter: parent.horizontalCenter
                                Accessible.name: "Scale"
                                options: [
                                    { value: "fixed",   label: "Fixed" },
                                    { value: "global",  label: "Global" },
                                    { value: "perPlot", label: "Per Plot" }
                                ]
                                current: viewer.scaleMode
                                onPicked: function(value) { viewer.setScaleMode(value) }
                            }
                        }
                    }

                    // Plotted metric pair. Hidden in clinical mode — that
                    // view only ever shows the BFI/BVI side averages, so
                    // the Mean/Contrast alternative isn't offered there.
                    Row {
                        id: metricsRow
                        visible: !viewer.effectiveClinical
                        spacing: 10
                        Text {
                            id: metricsLabel
                            width: popupColumn.labelWidth
                            anchors.verticalCenter: metricsSlot.verticalCenter
                            text: "Metrics"
                            color: AppTheme.textSecondary
                            font.pixelSize: 12
                            font.family: "Roboto Mono"
                        }
                        Item {
                            id: metricsSlot
                            width: popupColumn.selectorWidth
                            height: metricsSelector.height
                            PopupSegmented {
                                id: metricsSelector
                                anchors.horizontalCenter: parent.horizontalCenter
                                Accessible.name: "Metrics"
                                options: [
                                    { value: "bfi_bvi",       label: "BFI / BVI" },
                                    { value: "mean_contrast", label: "Mean / Contrast" }
                                ]
                                current: viewer.displayMode
                                onPicked: function(value) {
                                    viewer.displayModeToggleRequested(value === "bfi_bvi")
                                }
                            }
                        }
                    }

                    // Statistics pane (#635): Off | On. Same gate as the
                    // View row (viewer.statsActive).
                    Row {
                        id: statsRow
                        visible: !viewer.clinicalMode && !viewer.effectiveClinical
                        spacing: 10
                        Text {
                            id: statsLabel
                            width: popupColumn.labelWidth
                            anchors.verticalCenter: statsSlot.verticalCenter
                            text: "Statistics"
                            color: AppTheme.textSecondary
                            font.pixelSize: 12
                            font.family: "Roboto Mono"
                        }
                        Item {
                            id: statsSlot
                            width: popupColumn.selectorWidth
                            height: statsSelector.height
                            PopupSegmented {
                                id: statsSelector
                                anchors.horizontalCenter: parent.horizontalCenter
                                Accessible.name: "Statistics"
                                options: [
                                    { value: "off", label: "Off" },
                                    { value: "on",  label: "On" }
                                ]
                                current: viewer.statsActive ? "on" : "off"
                                onPicked: function(value) {
                                    MotionInterface.setConfig("showStatistics", value === "on")
                                    console.info("[Plot] statistics → " + value)
                                }
                            }
                        }
                    }

                    Row {
                        visible: MotionInterface.appConfig.engineeringMode === true
                        spacing: 8
                        PopupPillSwitch {
                            id: profilerSwitch
                            checked: viewer.showProfiling
                            onToggled: viewer.showProfiling = checked
                        }
                        Text {
                            anchors.verticalCenter: profilerSwitch.verticalCenter
                            text: "Profiler"
                            color: "#4A90E2"
                            font.pixelSize: 12
                            font.family: "Roboto Mono"
                        }
                    }
                }
            }
        }
    }

    // ── Bottom-left overlay: profiler HUD ─────────────────────────────
    // Engineering-only HUD; toggled from the bottom-right settings menu's
    // Profiler switch. Renders as a static overlay anchored at the
    // ScanHub link (#795): engineering mode only, once a scan has been
    // sent this session (or while the first one is on its way). Bottom-left,
    // stacked above the profiler HUD when that is showing. Clicking opens
    // the scan in the ScanHub viewer; it fills in once ScanHub has
    // processed the upload.
    Rectangle {
        id: scanhubChip
        objectName: "scanhubChip"
        visible: MotionInterface.appConfig.engineeringMode === true
                 && MotionInterface.scanhubAvailable === true
                 && (!!MotionInterface.scanhubLastUrl || MotionInterface.scanhubBusy === true)
        anchors.left: parent.left
        anchors.leftMargin: viewer._overlayEdgeMarginPx
        anchors.bottom: profileHud.visible ? profileHud.top : parent.bottom
        anchors.bottomMargin: profileHud.visible ? 6 : viewer._overlayBottomMarginPx
        z: 6
        width: scanhubChipText.implicitWidth + 20
        height: scanhubChipText.implicitHeight + 10
        radius: height / 2
        color: Qt.rgba(0.10, 0.10, 0.12, 0.85)
        border.color: "#4A90E2"
        border.width: 1

        Text {
            id: scanhubChipText
            anchors.centerIn: parent
            font.pixelSize: 12
            color: "#E0E6ED"
            text: {
                var url = MotionInterface.scanhubLastUrl || ""
                var id = url.substring(url.lastIndexOf("/") + 1)
                if (MotionInterface.scanhubBusy === true)
                    return id ? "Uploading to ScanHub…  last: " + id : "Uploading to ScanHub…"
                return "ScanHub ↗  " + id
            }
        }
        MouseArea {
            anchors.fill: parent
            enabled: !!MotionInterface.scanhubLastUrl
            cursorShape: enabled ? Qt.PointingHandCursor : Qt.ArrowCursor
            onClicked: Qt.openUrlExternally(MotionInterface.scanhubLastUrl)
        }
        ToolTip.visible: scanhubChipMouse.containsMouse
        ToolTip.text: MotionInterface.scanhubLastUrl || ""
        MouseArea {
            id: scanhubChipMouse
            anchors.fill: parent
            hoverEnabled: true
            acceptedButtons: Qt.NoButton
        }
    }

    // bottom-left corner of the plot grid, with the same rim margin as
    // the other overlays.
    Rectangle {
        id: profileHud
        visible: MotionInterface.appConfig.engineeringMode === true
                 && viewer.showProfiling
                 && viewer.scanSource !== null
        anchors.left: parent.left
        anchors.bottom: parent.bottom
        anchors.leftMargin: viewer._overlayEdgeMarginPx
        anchors.bottomMargin: viewer._overlayBottomMarginPx
        z: 5
        width: hudColumn.implicitWidth + 16
        height: hudColumn.implicitHeight + 12
        color: Qt.rgba(0.10, 0.10, 0.12, 0.85)
        border.color: "#4A90E2"
        border.width: 1
        radius: 4

        Column {
            id: hudColumn
            anchors.left: parent.left
            anchors.top: parent.top
            anchors.margins: 8
            spacing: 1

            Text {
                text: "PROFILE"
                color: "#4A90E2"
                font.pixelSize: 11
                font.family: "Roboto Mono"
                font.bold: true
            }
            Text {
                text: "rate    " + viewer.profSampleRateHz.toFixed(1) + " Hz"
                color: AppTheme.textSecondary
                font.pixelSize: 10
                font.family: "Roboto Mono"
            }
            Text {
                text: "tick    " + viewer.profPaintTickMsAvg.toFixed(2) + " ms"
                color: AppTheme.textSecondary
                font.pixelSize: 10
                font.family: "Roboto Mono"
            }
            Text {
                text: "canvas  " + viewer.profCanvasMsAvg.toFixed(2) + " ms avg"
                color: AppTheme.textSecondary
                font.pixelSize: 10
                font.family: "Roboto Mono"
            }
            Text {
                text: "points  " + viewer.profPointsLastTick
                color: AppTheme.textSecondary
                font.pixelSize: 10
                font.family: "Roboto Mono"
            }
        }
    }
}
