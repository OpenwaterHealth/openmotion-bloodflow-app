from PyQt6.QtCore import (
    QObject,
    pyqtSignal,
    pyqtProperty,
    pyqtSlot,
    QVariant,
    QTimer,
    QRecursiveMutex,
)
from PyQt6.QtQml import QJSValue
from pathlib import Path
from typing import Any, Dict, NamedTuple, Optional
import collections
import itertools
import logging
import math
import base58
import threading
import json
import os
import sys
import datetime
import time
import random
import re
import secrets
import string

from omotion import MotionInterface
from omotion.firmware_update import (
    FirmwareKind,
    check_latest,
    is_update_available,
)

from omotion.config import (
    DEBUG_FLAG_USB_PRINTF,
    DEBUG_FLAG_FAKE_DATA,
    DEBUG_FLAG_HISTO_THROTTLE,
    DEBUG_FLAG_HISTO_CMP,
    DEBUG_FLAG_COMM_VERBOSE,
    DEBUG_FLAG_CMD_VERBOSE,
    DEBUG_FLAG_SEND_DEFER,
    DEBUG_FLAG_HISTO_STALL,
)
from omotion.ScanWorkflow import ConfigureRequest, ScanRequest
import dataclasses as _dataclasses
from omotion.contact_quality import CQSettings, CQThresholds, ContactQualityTransitionSink
from motion_config import (
    FW_DEFAULT_CAMERA_SETTINGS,
    TA_PULSE_TICK_US,
    TEC_TRIP_MAX_C,
    TEC_TRIP_MIN_C,
    TecTripOutcome,
    apply_camera_settings,
    camera_settings_from_config,
    ensure_tec_trip,
    laser_pulse_width_from_config,
    tec_voltage_params,
    select_tec_voltage,
    ta_pulse_width_write,
    ALT_PULSE_WIDTH_SAFETY_CEILING_US,
    SAFETY_PULSE_TICK_US,
    safety_pulse_width_ul_writes,
)
import error_codes
import headset_orientation
import bug_report
import firmware_update_errors
import whats_new
from nan_gap_tracker import NanGapTracker, gap_note_line
from utils.resource_path import resource_path
from utils import app_paths, config_store, disk_space, log_tail
from config.app_config import APP_CONFIG as _COMPILED_APP_CONFIG

# The app self-updater is compiled out of clinical builds (#543, tracker
# M-02): openwater.spec excludes ``app_updater`` when CLINICAL_MODE is
# stamped True, and this import is skipped on the same constant, so the
# clinical exe neither ships nor loads that code. The runtime
# ``clinicalMode`` checks on the update slots stay as the backstop for a
# source run launched with ``--clinical`` (the constant is False there).
from config.app_config import CLINICAL_MODE as _CLINICAL_BUILD
if _CLINICAL_BUILD:
    app_updater = None
else:
    try:
        import app_updater
    except ImportError:   # excluded from this bundle
        app_updater = None

# The MCP server (#818) is compiled out of clinical builds like the updater,
# the service tool included.
if _CLINICAL_BUILD:
    mcp_tools = None
else:
    try:
        import mcp_tools
    except ImportError:   # excluded from this bundle
        mcp_tools = None

# The engineering-mode unlock is compiled out of clinical builds the same
# way (#706): openwater.spec / build_nuitka.ps1 leave ``engineering_unlock``
# (and EngineeringUnlockModal.qml) out of a clinical bundle unless it is
# stamped SERVICE_BUILD, and this import is skipped on the same constants.
# Without the module nothing can turn engineeringMode on. A source run
# with ``--clinical`` still has it and relies on the runtime check in
# _engineering_unlock_available().
from config.app_config import SERVICE_BUILD as _SERVICE_BUILD
from warmup import (
    WarmUpState,
    run_warmup_capture,
    wait_for_attestation,
    wait_until_idle,
    warmup_enabled,
    warmup_minutes,
    write_seed_off,
)
if _CLINICAL_BUILD and not _SERVICE_BUILD:
    engineering_unlock = None
else:
    try:
        import engineering_unlock
    except ImportError:   # excluded from this bundle
        engineering_unlock = None
from data_sources import (
    LiveScanSource, PastScanSource, ScanDataSource, buffers_are_empty,
    effective_bvi_lpf_cutoff, load_csv_scan_buffers,
)

# constants for calculations
SCALE_V = 0.0909
SCALE_I = 0.25
# TEC ADC conversion constants + RT lookup moved to omotion.console_telemetry_conversions
# (V_REF / R_1 / R_2 / R_3 / R_s / 10K3CG_R-T.csv).

# Contact-quality quick-check defaults (overridable via app_config keys
# cq_dark_threshold_per_camera / cq_light_threshold_per_camera /
# cq_rolling_avg_window / cq_live_activate_frames / cq_live_clear_frames).
_CQ_DEFAULT_DARK_THRESHOLD_DN = 3.0
_CQ_DEFAULT_LIGHT_THRESHOLD_DN = 15.0
_CQ_DEFAULT_ROLLING_WINDOW = 10
# Asymmetric live debounce (#364): RAISE fast, CLEAR slow.
_CQ_DEFAULT_LIVE_ACTIVATE_FRAMES = 10
_CQ_DEFAULT_LIVE_CLEAR_FRAMES = 80

# Console front-panel RGB LED states — wire values of the firmware's
# OW_CTRL_SET_IND command (console-fw led_driver.c, via
# omotion.MotionConsole.set_rgb_led): 0=off, 1=red, 2=green, 3=blue
# (console-fw led_driver.h: LED_NONE=0, LED_RED=1, LED_GREEN=2, LED_BLUE=3).
# The firmware itself shows solid green when idle and solid blue while the
# trigger/laser is active; its hard-fault Error_Handler blinks blue at
# 500 ms. The app-side error blink below mirrors that error indication.
_RGB_LED_OFF = 0
_RGB_LED_BLUE = 3
_RGB_LED_GREEN = 2
_ERROR_LED_BLINK_MS = 500  # on/off half-period, matches firmware Error_Handler

# The engineering-mode password lives in engineering_unlock.py, which a
# clinical bundle doesn't carry (#706).


# Camera-mask → human config name, mirroring ScanSettingsModal's
# pattern table. Unmapped masks render as hex; -1 (unknown, e.g. a
# clinical-mode scan whose meta lacks sdk_flags) renders as an em dash.
_CONFIG_NAMES = {
    0x00: "None", 0x3C: "Near", 0x66: "Middle", 0xC3: "Far",
    0x99: "Outer", 0x0F: "Left", 0xF0: "Right", 0x42: "Third Row",
    0xFF: "All",
}


def _config_name(mask) -> str:
    if mask is None or mask < 0:
        return "—"
    m = int(mask) & 0xFF
    return _CONFIG_NAMES.get(m, f"0x{m:02X}")


_NOTE_DEVICES = (("Console", "console"), ("Left Sensor", "left"),
                 ("Right Sensor", "right"))


def _scan_identity_note_lines(serials, firmware, left_mask, right_mask, *,
                              app_version, sdk_version) -> str:
    """End-of-scan notes footer lines naming the hardware, the cameras and
    the software the scan ran with (#759), each starting with a newline so
    the caller appends them straight after the duration line.

    ``serials`` and ``firmware`` map console/left/right to the cached
    value, None for a sensor that wasn't connected ("Not connected", as in
    Settings → About). An empty serial reads "Not programmed", any other
    empty value "unknown". The configuration is the left then right camera
    mask as two hex bytes: all 8 cameras on both sides reads FFFF, left
    only FF00."""
    def text(value, empty="unknown"):
        if not isinstance(value, str) or not value.strip():
            return empty
        return value.strip()

    def device(value, empty="unknown"):
        return "Not connected" if value is None else text(value, empty)

    config = f"{int(left_mask) & 0xFF:02X}{int(right_mask) & 0xFF:02X}"
    lines = [f"{name} SN: {device(serials.get(key), 'Not programmed')}"
             for name, key in _NOTE_DEVICES]
    lines += [f"Scan configuration: {config}",
              f"App version: {text(app_version)}",
              f"SDK version: {text(sdk_version)}"]
    lines += [f"{name} FW: {device(firmware.get(key))}"
              for name, key in _NOTE_DEVICES]
    return "".join("\n" + line for line in lines)


def _sdk_meta_dict(session) -> dict:
    """Decode a ScanDatabase session dict's ``session_meta`` into a dict.
    ScanDatabase already json-decodes it, but tolerate a raw JSON string too —
    the same defensive parse the History list uses. Returns an empty dict when
    absent or unparseable so callers can merge into it safely."""
    if not isinstance(session, dict):
        return {}
    meta = session.get("session_meta")
    if isinstance(meta, str):
        try:
            meta = json.loads(meta)
        except Exception:
            return {}
    return meta if isinstance(meta, dict) else {}


def _sdk_flags_from_session(session) -> Optional[dict]:
    """Pull the ``sdk_flags`` block out of a ScanDatabase session dict's
    ``session_meta`` (the camera config / clinical-mode the scan was RUN with,
    written by the SDK's ScanDBSink). Returns None when absent or unparseable.

    Used to lay a replayed scan's plot grid out from its recorded config rather
    than only the cameras that logged data (#175)."""
    flags = _sdk_meta_dict(session).get("sdk_flags")
    return flags if isinstance(flags, dict) else None


logger = logging.getLogger("openmotion.bloodflow-app.connector")

# sdk#357 added ScanRequest.write_imu_csv (#779). Checked once so the connector
# still runs against an SDK that predates it.
try:
    _SCAN_REQUEST_HAS_IMU_CSV = "write_imu_csv" in {
        f.name for f in _dataclasses.fields(ScanRequest)
    }
except TypeError:  # not a dataclass
    _SCAN_REQUEST_HAS_IMU_CSV = False
# sdk#357 also added ScanRequest.imu_motion: per-frame IMU averages (#783).
try:
    _SCAN_REQUEST_HAS_IMU_MOTION = "imu_motion" in {
        f.name for f in _dataclasses.fields(ScanRequest)
    }
except TypeError:
    _SCAN_REQUEST_HAS_IMU_MOTION = False

# Define system states
DISCONNECTED = 0
SENSOR_CONNECTED = 1
CONSOLE_CONNECTED = 2
READY = 3
RUNNING = 4

# Issue #119: a single ``safety_known=False`` poll can be a transient I2C
# miss during a USB disconnect cascade rather than a real safety-chip
# fault. Require a streak before firing the persistent toast. Telemetry
# polls at ~1 Hz, so 3 polls ≈ 3 s — well under the time a user takes to
# reach Check, preserving the #107 contract (latched chip fault must
# surface before the laser can be fired).
SAFETY_UNKNOWN_STREAK_THRESHOLD = 3


def _safety_unknown_streak_decision(snap, prev_streak, threshold=SAFETY_UNKNOWN_STREAK_THRESHOLD):
    """Update the safety-unknown streak counter and decide whether to fire.

    Returns ``(new_streak, should_fire)``.

    - ``safety_known=False`` (chip unresponsive on this poll): increment
      the streak and report ``should_fire=True`` once it reaches the
      threshold. The connector's outer ``if not self._safetyFailure``
      guard prevents the toast from re-firing on every subsequent poll.
    - ``safety_known=True`` (or missing, for backward compat with legacy
      SDK snapshots): reset the streak; the caller handles the
      ``safety_ok`` branch separately.
    """
    if not getattr(snap, "safety_known", True):
        new_streak = prev_streak + 1
        return new_streak, new_streak >= threshold
    return 0, False


def _rearm_dropped_camera(
    side: str,
    cam_id: int,
    dropped: set,
) -> str | None:
    """Un-mark a camera the dropout watchdog flagged 'Connection Lost',
    now that a fresh frame has arrived (issue #85 follow-up).

    Dropout marking used to be permanent for the scan and later samples
    were suppressed, so any transient stall killed the camera's display
    for the rest of the scan. Frames resuming is proof the camera is back
    — re-arm the watchdog and resume display. The watchdog will re-fire
    (with a fresh toast) if the camera goes silent again.

    Returns the recovery message to log when ``(side, cam_id)`` was
    marked, else None. Mutates ``dropped``.
    """
    key = (side, int(cam_id))
    if key not in dropped:
        return None
    dropped.discard(key)
    return (
        f"Camera {side.upper()} {int(cam_id) + 1} resumed sending frames "
        f"after being marked Connection Lost — re-arming the dropout "
        f"watchdog and resuming display."
    )


# Mid-scan free-space poll period (issue #506). At the worst measured write
# rate (16 cameras with raw CSVs, ~2.6 MB/s) this spends ~13 MB of the
# 100 MB stop threshold between polls.
_STORAGE_CHECK_INTERVAL_S = 5.0

# Toast tag shared by the mid-scan low-storage warning and the stop notice,
# so the stop replaces the warning instead of stacking under it (#506).
_LOW_STORAGE_TOAST_TAG = "low_storage"

# Startup connection watchdog (E-104/E-106). When its deadline finds a
# device still mid-handshake, it checks once more this much later (#667):
# a sensor powered on just before the deadline spends ~2 s in CONNECTING,
# and the SDK monitor connects devices one at a time, so two sensors
# arriving together take ~4.5 s.
_CONNECTION_WATCHDOG_CONNECTING_GRACE_SEC = 10
_CONNECTION_WATCHDOG_TOAST_TAG = "connection-watchdog"

# The SDK's stable device handles, by MotionInterface attribute name.
_DEVICES = ("console", "left", "right")


def _scan_data_stall_decision(
    now_mono: float,
    trigger_on_mono: float | None,
    last_seen: dict,
    timeout_sec: float,
) -> float | None:
    """Decide whether data acquisition has completely stopped (issue #248).

    ``last_seen`` is the dropout watchdog's per-camera arrival map
    (``_camera_last_seen``) — its newest value is the last time a frame
    arrived from ANY camera. ``trigger_on_mono`` (the current trigger-ON
    edge) is the floor for the silence measurement: it covers the case
    where no camera ever delivered a frame, and restarts the clock if the
    trigger re-opens after a pause.

    Returns the stall duration in seconds when EVERY camera has been
    silent for longer than ``timeout_sec``, else None. A non-positive
    ``timeout_sec`` disables the check; a None ``trigger_on_mono`` means
    the trigger clock isn't open (no ON edge yet), so there's no baseline
    to measure silence against.
    """
    if timeout_sec <= 0 or trigger_on_mono is None:
        return None
    newest = max(last_seen.values(), default=trigger_on_mono)
    stalled = now_mono - max(newest, trigger_on_mono)
    return stalled if stalled > timeout_sec else None


def _never_started_cameras(
    camera_masks: dict,
    last_seen: dict,
    dropped: set,
    streaming_since: float | None,
    trigger_on_mono: float | None,
    now_mono: float,
    threshold_sec: float,
) -> list:
    """Mask-enabled cameras that have not delivered a single frame
    (issue #585).

    The per-camera dropout pass walks ``last_seen``, which gains an entry
    on a camera's first frame, so a camera that never starts is invisible
    to it. The clock for "never started" is the later of the moment the
    scan was first seen streaming (``streaming_since``: some camera has
    delivered) and the current trigger-ON edge. Until some camera
    delivers, nothing is returned: a scan with no data at all belongs to
    the whole-scan stall abort (E-303, issue #248), not to 16 per-camera
    toasts. Returns ``(side, cam_id)`` keys not already in ``dropped``.
    """
    if streaming_since is None or trigger_on_mono is None:
        return []
    if now_mono - max(streaming_since, trigger_on_mono) <= threshold_sec:
        return []
    out = []
    for side in ("left", "right"):
        mask = int(camera_masks.get(side, 0) or 0) & 0xFF
        for cam_id in range(8):
            key = (side, cam_id)
            if (mask >> cam_id) & 1 and key not in last_seen \
                    and key not in dropped:
                out.append(key)
    return out


def _should_abort_on_disconnect(
    name: str,
    capture_running: bool,
    active_sides: set,
) -> bool:
    """Decide whether losing device ``name`` must abort the scan (issue #387).

    A device unplugged mid-scan aborts with the E-304 critical modal only
    when a capture is actually running AND the dropped device is part of
    THIS scan — the console (always; it drives the trigger/laser) or a
    sensor whose camera mask was non-zero at scan start (``active_sides``,
    snapshotted in startCapture). An idle / masked-out sensor unplugged
    mid-scan, or any disconnect while not capturing, must not abort.
    """
    return bool(capture_running) and name in active_sides


def _disconnect_toast_text(name: str) -> str:
    """Toast copy for a device that dropped off USB (issue #387). Used for the
    low-key notice when the drop does NOT abort a running scan (idle, or a
    non-participating device)."""
    label = {
        "console": "Console",
        "left": "Left sensor",
        "right": "Right sensor",
    }.get(name, name)
    return f"{label} disconnected"


_SIDE_NAMES = ("left", "right")


# The SDK's configure step (ScanWorkflow.start_configure_camera_sensors)
# fails with "Failed to power on cameras on <side> (mask 0x..)" when the
# sensor refuses the camera power-on command it sends before FPGA
# programming. Matched narrowly: the step's wrapper prefix ("Error setting
# camera power for <side>:") also wraps comm exceptions, which are not a
# power fault.
_CAMERA_POWER_ON_FAILED_RE = re.compile(
    r"Failed to power on cameras on (left|right)\b")


def _camera_power_failure_side(error: str) -> Optional[str]:
    """Side ("left"/"right") of a camera power-on refusal named in a
    configure error, else None (#342: routes it to E-105)."""
    m = _CAMERA_POWER_ON_FAILED_RE.search(error or "")
    return m.group(1) if m else None


class _LivePlotSink:
    """Subscribes to the 'live' pipeline channel and feeds per-frame samples
    into the LiveScanSource backing the PlotViewer, for each active camera.

    The 'live' channel carries a FrameBatch after BfiBvi. Each batch may
    contain multiple frames and both sides; we iterate frame × side × cam_id,
    feed the camera-liveness bookkeeping, and append to the source.

    Camera liveness is keyed to FRAME ARRIVAL, not to whether a frame
    yielded a plottable sample. A covered / off-target camera streams
    light-typed frames whose BFI/BVI are NaN (the SDK dark stage suppresses
    realtime emission for unlit frames); that camera is connected and
    healthy. Keying the heartbeat on finite BFI — the old behavior —
    misdiagnosed covered sensors as camera dropouts.

    The 'live_side' channel carries one SideAverageSample per capture per side
    (from the SDK's LiveSideAverageStage, clinical mode) — the realtime per-side
    average, appended under cam_id=-1 for the clinical-mode display.
    """

    channels = {"live", "live_side"}

    # A camera must present this many consecutive frames of the opposite
    # low-light state before we log the transition — one operator-facing
    # line per genuine cover/uncover, not 40 Hz of boundary flapping.
    _LOW_LIGHT_DEBOUNCE_FRAMES = 80  # ~2 s at 40 fps

    def __init__(self, connector: "MotionConnector", plot_t0: float,
                 live_source: "LiveScanSource",
                 nan_gap_tracker: "NanGapTracker | None" = None):
        self._connector = connector
        self._plot_t0 = plot_t0
        self._live_source = live_source
        self._temp_alerted: dict[tuple[str, int], bool] = {}
        # Outside engineering mode the operator gets ONE over-temp toast per
        # scan — the first camera to cross — with airflow advice (#110).
        self._temp_airflow_warned = False
        # Records every arriving frame so the scan-complete handler can
        # report sustained DELIVERY gaps in the notes footer. Optional so
        # the sink works standalone (tests, future callers).
        self._nan_gap_tracker = nan_gap_tracker
        # Per-camera low-light state (from the SDK's batch.low_light_rt):
        # True = camera currently sees no meaningful light (covered / off
        # target). Debounced transitions are logged so an empty plot has an
        # explanation in the capture log.
        self._low_light_state: dict[tuple[str, int], bool] = {}
        self._low_light_streak: dict[tuple[str, int], int] = {}

    def on_scan_start(self, meta) -> None:
        self._temp_alerted.clear()
        self._temp_airflow_warned = False

    def consume(self, channel: str, payload) -> None:
        if channel == "live_side":
            self._consume_side_avg(payload)
            return
        if channel != "live":
            return
        batch = payload
        if batch.bfi_live is None:
            return

        n = batch.bfi_live.shape[0]
        connector = self._connector
        threshold = connector._camera_temp_alert_threshold_c
        # Engineering mode toasts every camera that crosses; everyone else
        # gets a single airflow warning per scan (#110).
        temp_toast_per_camera = connector._app_config.get("engineeringMode", False)
        now_mono = time.monotonic()

        low_light_rt = getattr(batch, "low_light_rt", None)

        for i in range(n):
            ft = str(batch.frame_type[i]) if batch.frame_type is not None else "light"
            # Stale frames are leftover garbage (e.g. an unflushed histogram
            # buffer) — not evidence of a live camera, never displayed.
            if ft == "stale":
                continue
            is_dark = (ft == "dark")
            ts = float(batch.timestamp_s[i])
            abs_frame_id = int(batch.abs_frame_ids[i]) if batch.abs_frame_ids is not None else i
            plot_ts = ts

            side_ids = getattr(batch, "side_ids", None)
            cam_ids = getattr(batch, "cam_ids", None)
            row_addressed = side_ids is not None and cam_ids is not None
            if row_addressed:
                side_idx = int(side_ids[i])
                cam_id = int(cam_ids[i])
                if side_idx < 0 or side_idx >= len(_SIDE_NAMES) or cam_id < 0 or cam_id >= 8:
                    continue
                side_cam_iter = [(side_idx, _SIDE_NAMES[side_idx], cam_id)]
            else:
                side_cam_iter = [
                    (side_idx, side, cam_id)
                    for side_idx, side in enumerate(_SIDE_NAMES)
                    for cam_id in range(8)
                ]

            for side_idx, side, cam_id in side_cam_iter:
                bfi = float(batch.bfi_live[i, side_idx, cam_id])
                bvi = float(batch.bvi_live[i, side_idx, cam_id])
                temp_c = float(batch.temperature_c[i, side_idx, cam_id])

                _key = (side, cam_id)

                # ── Liveness: frame ARRIVAL, not plottability ─────────────
                # An unlit (covered / off-target) camera streams frames whose
                # BFI/BVI are NaN — it is connected and must keep feeding the
                # heartbeat and the delivery-gap tracker. Only the
                # row-addressed path can key on arrival: legacy batches
                # without side_ids/cam_ids fan every row out to all 16
                # cameras, where a finite BFI is the only evidence this
                # camera actually produced the row.
                row_alive = row_addressed or (
                    math.isfinite(bfi) and math.isfinite(bvi))
                if row_alive:
                    connector._camera_last_seen[_key] = now_mono
                    recovery_msg = _rearm_dropped_camera(
                        side, cam_id, connector._camera_dropped)
                    if recovery_msg is not None:
                        logger.warning(recovery_msg)
                        connector._on_camera_dropout_recovered(side, cam_id)
                    # Delivery gaps: every arriving frame counts. "Data
                    # gaps" in the notes footer means frames stopped
                    # arriving — a covered sensor is not a data gap.
                    if self._nan_gap_tracker is not None:
                        self._nan_gap_tracker.record(_key, plot_ts)

                # Warmup frames prove liveness but carry no display signal.
                if ft == "warmup":
                    continue

                # Low-light bookkeeping (SDK ≥ low_light_rt): debounced
                # transition log so an empty plot has an explanation.
                if low_light_rt is not None and not is_dark:
                    self._note_low_light(
                        _key, bool(low_light_rt[i, side_idx, cam_id]))

                # Temperature cache + alert (light frames only — scheduled
                # dark frames have no meaningful camera temperature reading).
                # Deliberately before the NaN gate: a covered camera still
                # reports a real chip temperature and can still overheat.
                if not is_dark and math.isfinite(temp_c):
                    connector._camera_last_temp[_key] = temp_c
                    if temp_c >= threshold and _key not in self._temp_alerted:
                        self._temp_alerted[_key] = True
                        msg = (
                            f"ALERT: Camera {cam_id + 1} ({side}) "
                            f"temperature {temp_c:.1f}°C >= {threshold:.0f}°C threshold."
                        )
                        connector.captureLog.emit(msg)
                        logger.warning(msg)
                        # Every build, clinical included (#702): the
                        # operator sees it and the audit log records it.
                        # AuditLog is thread-safe and the latch above
                        # limits this to one write per camera per scan.
                        connector._audit.log("camera_over_temperature", {
                            "side": side,
                            "camera": cam_id + 1,
                            "temp_c": round(temp_c, 1),
                            "threshold_c": threshold,
                        })
                        # captureLog only reaches the app log (its QML
                        # terminus is console.log), so the operator sees
                        # nothing on screen without this. notify() is safe
                        # from this runner thread — it emits a signal that
                        # is delivered queued onto the GUI thread, same as
                        # _on_camera_dropout_recovered below.
                        if temp_toast_per_camera:
                            connector.notify(
                                f"Camera {side.upper()} {cam_id + 1} temperature "
                                f"{temp_c:.1f}°C — above {threshold:.0f}°C threshold. "
                                f"Check the airflow around the sensor module.",
                                type_="warning",
                                duration_ms=5000,
                                tag=f"temp_{side}_{cam_id}",
                            )
                        elif not self._temp_airflow_warned:
                            # One warning per scan, on the first camera
                            # to cross; later cameras are log-only (#110).
                            self._temp_airflow_warned = True
                            connector.notify(
                                f"A sensor camera is running hot "
                                f"({temp_c:.0f} °C). Check that the sensor's "
                                f"airflow is not blocked (SPEC-18).",
                                type_="warning",
                                duration_ms=5000,
                                tag="temp_airflow",
                            )

                # Non-finite BFI/BVI: row-addressed LIGHT rows are appended
                # anyway (issue #418) — an unlit (covered / off-target)
                # camera must keep advancing its buffers and the source's
                # liveEdge so the time axis scrolls through a contact loss;
                # PlotCell breaks the trace at NaN so the run renders as a
                # blank gap. Dark rows keep the finite gate (a NaN append at
                # every scheduled dark would notch the trace ~each 15 s),
                # and legacy fan-out batches keep it too — without
                # side_ids/cam_ids a finite BFI is the only evidence this
                # camera actually produced the row.
                if not (math.isfinite(bfi) and math.isfinite(bvi)):
                    if is_dark or not row_addressed:
                        continue

                mean_for_source: Optional[float] = None
                contrast_for_source: Optional[float] = None
                temp_for_source: Optional[float] = None
                if not is_dark:
                    # Record the realtime dark-corrected mean (mean_dc_rt) and
                    # shot-noise-corrected contrast (contrast_sn_rt). The
                    # live display is realtime-only by design; the accurate
                    # corrected record lands in the scan DB via the SDK's
                    # ScanDBSink and is what replay shows. Skip NaN samples —
                    # early light frames before the first dark observation
                    # have NaN mean_dc_rt and shouldn't poison the plot.
                    if batch.mean_dc_rt is not None:
                        mean_val = float(batch.mean_dc_rt[i, side_idx, cam_id])
                        if math.isfinite(mean_val):
                            mean_for_source = mean_val
                    if batch.contrast_sn_rt is not None:
                        contrast_val = float(batch.contrast_sn_rt[i, side_idx, cam_id])
                        if math.isfinite(contrast_val):
                            contrast_for_source = contrast_val
                    # Camera temperature — light frames only (dark-frame
                    # readings are meaningless for display, same rule as the
                    # temperature alert above). Feeds the per-cell dev-mode
                    # readout (issue #165).
                    if math.isfinite(temp_c):
                        temp_for_source = temp_c

                # mean/contrast/temp already filtered for is_dark /
                # non-finite above; None here means "metric not available
                # for this sample".
                self._live_source.append_uncorrected(
                    side=side,
                    cam_id=cam_id,
                    frame_id=abs_frame_id,
                    t=plot_ts,
                    bfi=bfi,
                    bvi=bvi,
                    mean=mean_for_source,
                    contrast=contrast_for_source,
                    temp=temp_for_source,
                )

    def _note_low_light(self, key: tuple[str, int], is_low: bool) -> None:
        """Track a camera's low-light state (SDK batch.low_light_rt) and log
        debounced transitions. A camera flipping state must hold the new
        state for _LOW_LIGHT_DEBOUNCE_FRAMES consecutive frames before the
        transition is accepted — one capture-log line per genuine
        cover/uncover event, not 40 Hz of threshold flapping."""
        current = self._low_light_state.get(key, False)
        if is_low == current:
            self._low_light_streak[key] = 0
            return
        streak = self._low_light_streak.get(key, 0) + 1
        if streak < self._LOW_LIGHT_DEBOUNCE_FRAMES:
            self._low_light_streak[key] = streak
            return
        self._low_light_state[key] = is_low
        self._low_light_streak[key] = 0
        side, cam_id = key
        if is_low:
            msg = (
                f"Camera {side.upper()} {cam_id + 1} low light — frames "
                f"arriving but no meaningful signal (sensor covered or "
                f"off target?). Plot paused for this camera."
            )
        else:
            msg = f"Camera {side.upper()} {cam_id + 1} signal restored."
        logger.info(msg)
        self._connector.captureLog.emit(msg)

    def _consume_side_avg(self, sample) -> None:
        """Append one clinical-mode per-side average (SideAverageSample from the
        SDK's LiveSideAverageStage) under cam_id=-1. The stage already emits one
        true spatial average per capture per side at ~40 Hz, so there's no dedup
        or skipping here — we just store what it emits."""
        side_idx = int(getattr(sample, "side", -1))
        if not (0 <= side_idx < len(_SIDE_NAMES)):
            return
        bfi = float(getattr(sample, "bfi", float("nan")))
        bvi = float(getattr(sample, "bvi", float("nan")))
        t = float(getattr(sample, "t", 0.0))
        # Arrival-based, same as the per-camera path: the stage emitted a
        # sample for this capture, so the pipeline is delivering — a NaN
        # average (all cameras unlit, e.g. covered sensors) is not a
        # delivery gap.
        if self._nan_gap_tracker is not None:
            self._nan_gap_tracker.record((_SIDE_NAMES[side_idx], -1), t)
        self._live_source.append_uncorrected(
            side=_SIDE_NAMES[side_idx],
            cam_id=-1,
            frame_id=int(getattr(sample, "frame_id", -1)),
            t=t,
            bfi=bfi,
            bvi=bvi,
        )

    def on_complete(self) -> None:
        # Land the research Average / Aggregate views' last open capture
        # per side (#606, #621); a no-op when the source doesn't derive
        # (clinical).
        self._live_source.flush_side_average()


class _ImuMotionSink:
    """Feeds the SDK's per-frame IMU averages (#783, ``"imu_frame"``
    channel, ``ImuFrameMotion``) into the live plot source, which keeps the
    1/8 s rolling average the movement shading thresholds.

    The runner calls ``consume`` on its own thread, with the batch; this
    only appends under the source's lock, and the plots pick the frames up
    on their next paint tick. The thresholds are applied at draw time, so a
    slider change re-shades the whole scan.
    """

    channels: set = frozenset({"imu_frame"})

    def __init__(self, live_source):
        self._live_source = live_source

    def on_scan_start(self, meta) -> None:
        pass

    def consume(self, channel: str, payload) -> None:
        if channel != "imu_frame":
            return
        try:
            self._live_source.add_motion_frames(payload.side, [(
                payload.timestamp_s, payload.n_samples,
                payload.accel_dev_g, payload.gyro_dps,
            )])
        except Exception:
            logger.debug("IMU frame dropped", exc_info=True)

    def on_complete(self) -> None:
        pass


def _load_motion_frames(db, session_id: int) -> dict:
    """A past scan's per-frame IMU averages (#783) as
    ``{"left"|"right": [(timestamp_s, n_samples, accel_dev_g, gyro_dps)]}``.
    Empty when the SDK predates ``ScanDatabase.get_imu_frames`` or the scan
    was recorded without them; never raises (replay must still open)."""
    getter = getattr(db, "get_imu_frames", None)
    if getter is None:
        return {}
    try:
        rows = getter(int(session_id))
    except Exception:
        logger.warning("Could not read IMU frames for session %s",
                       session_id, exc_info=True)
        return {}
    out: dict = {}
    for r in rows or ():
        try:
            side = "left" if int(r["side"]) == 0 else "right"
            out.setdefault(side, []).append((
                float(r["timestamp_s"]), int(r["n_samples"] or 0),
                r["accel_dev_g"], r["gyro_dps"],
            ))
        except (KeyError, TypeError, ValueError):
            continue
    return out


class _TriggerStateSink:
    """Listens for TriggerStateEvent on the diagnostics channel and mirrors
    the laser-trigger state into the connector so:

      * ``_trigger_state`` ("ON" / "OFF") drives the QML ``triggerState``
        property — which gates the scanTimer's `running:` binding on
        BloodFlow.qml, the per-scan camera-dropout watchdog, and any
        other QML element keyed on trigger status during a scan.
      * ``_trigger_on_mono`` / ``_trigger_cumulative_s`` give
        ``_scan_elapsed_str`` and the scan-notes "duration" line a real
        trigger-ON measurement rather than wall-clock.

    Without this sink, scan-time start_trigger() goes straight to the
    firmware via ScanWorkflow without touching the connector's
    ``_trigger_state``, so the timer never ticks.
    """

    channels: set = frozenset({"diagnostics"})

    def __init__(self, connector: "MotionConnector"):
        self._connector = connector

    def on_scan_start(self, meta) -> None:
        # Reset is already done in startCapture before the sink list is
        # constructed; nothing to do here.
        pass

    def consume(self, channel: str, payload) -> None:
        if channel != "diagnostics":
            return
        # Lazy-import the event type so this module doesn't fail if the
        # SDK version pre-dates TriggerStateEvent.
        try:
            from omotion.pipeline.batch import TriggerStateEvent
        except ImportError:
            return
        if not isinstance(payload, TriggerStateEvent):
            return
        c = self._connector
        if payload.state == "ON":
            c._trigger_state = "ON"
            c._trigger_clock_open(payload.timestamp_s)
            c.triggerStateChanged.emit()
        elif payload.state == "OFF":
            c._trigger_state = "OFF"
            c._trigger_clock_close(payload.timestamp_s)
            c.triggerStateChanged.emit()

    def on_complete(self) -> None:
        pass


class _CompletionSink:
    """Fires the connector's post-scan UI cleanup when the pipeline's
    ScanRunner completes.  Replaces the legacy on_complete_fn callback.

    Wired by startCapture; the scan-done logic runs from the sink's
    on_complete() method.
    """

    channels: set = frozenset()  # no data channels — lifecycle only

    def __init__(self, connector: "MotionConnector", on_complete_cb):
        self._connector = connector
        self._on_complete_cb = on_complete_cb
        self._meta = None

    def on_scan_start(self, meta) -> None:
        self._meta = meta

    def consume(self, channel: str, payload) -> None:
        pass  # no data channels

    def on_complete(self) -> None:
        try:
            self._on_complete_cb(self._meta)
        except Exception:
            logger.exception("_CompletionSink.on_complete callback raised")


# ── Scan-outcome classification (interrupted / empty scans) ────────────────
# Kept Qt-free so it stays unit-testable (tests/test_scan_outcome.py). An
# "interval" is a dark-bounded segment the dark-correction stage emits on the
# pipeline's "final" channel; ScanDBSink persists those frames. The final,
# still-open interval is always discarded (no terminal dark closes it), so an
# unclean shutdown loses its tail — and a scan that ends before *any* interval
# closes persists nothing. classify_scan_outcome turns the two facts the sink
# observes (frames persisted, terminal-dark missing) into a user-facing
# outcome — no wall-clock thresholds.


class ScanOutcome(NamedTuple):
    kind: str       # "ok" | "partial" | "empty" | "skipped"
    severity: str   # "warning" | "error"  ("" when no alert)
    message: str    # "" when no alert should be shown


def classify_scan_outcome(
    *,
    final_frames: int,
    terminal_dark_missing: bool,
    canceled: bool,
    disable_laser: bool,
) -> ScanOutcome:
    """Decide what (if anything) to tell the user after a scan ends.

    - disable_laser scans legitimately produce no BFI/BVI → never alert.
    - final_frames <= 0:
        canceled  → user stopped before any interval closed; not an error.
        otherwise → interrupted before any data (e.g. device disconnect);
                    nothing was saved → error.
    - final_frames > 0:
        terminal_dark_missing and not canceled → final segment could not be
            corrected and was discarded → warning (partial save).
        otherwise → clean → no alert.
    """
    if disable_laser:
        return ScanOutcome("skipped", "", "")
    if final_frames <= 0:
        if canceled:
            return ScanOutcome("skipped", "", "")
        return ScanOutcome(
            "empty", "error",
            "Scan ended unexpectedly and no data was recorded (the device "
            "may have disconnected mid-scan). This scan was not saved.",
        )
    if terminal_dark_missing and not canceled:
        return ScanOutcome(
            "partial", "warning",
            "Scan ended unexpectedly — partial data was saved. The final "
            "segment could not be dark-corrected and was discarded.",
        )
    return ScanOutcome("ok", "", "")


# ── scan_ended audit record (issue #535) ─────────────────────────────────
# The audit trail must say *why* a scan ended, not just what data survived.
# classify_scan_outcome is the data verdict for the end-of-scan toast; every
# app-side abort (E-303 stall, E-304 disconnect, E-202 safety trip) unwinds
# through stopCapture(), which sets the same stop event a user Stop sets, so
# to the classifier a faulted scan looks like a benign cancel ("ok" when an
# interval had already closed, "skipped" when none had). Termination cause is
# recorded separately (MotionConnector._note_scan_abort) and merged here.
SCAN_TERMINATION_OK = "ok"            # ran to its configured end
SCAN_TERMINATION_STOPPED = "stopped"  # operator stop, no fault
SCAN_TERMINATION_ABORTED = "aborted"  # a fault ended it (error_code/reason)


def audit_scan_ended_details(
    *,
    outcome: Optional[ScanOutcome],
    canceled: bool,
    abort_code: Optional[str],
    abort_reason: str = "",
) -> Dict[str, Any]:
    """Termination fields for the ``scan_ended`` audit event.

    Returns ``outcome`` (``ok`` / ``stopped`` / ``aborted``), ``data`` (the
    classify_scan_outcome kind: ``ok`` / ``partial`` / ``empty`` /
    ``skipped``, or None when classification failed), and ``error_code`` /
    ``reason`` — populated only for an abort, null otherwise, so the CSV
    export keeps one stable column set.

    - An app-side abort (``abort_code`` set) always wins: E-303 / E-304 /
      E-202 / E-301 all cancel the SDK scan, so ``canceled`` is True for
      them too and must not be read as an operator stop.
    - No abort code but the classifier flagged an unexpected end (severity
      set — an interrupted scan the SDK tore down before any app-side
      handler claimed it) → ``aborted`` with the classifier's message as the
      reason and no error code.
    - Otherwise ``stopped`` when the stop event was set, else ``ok``.
    """
    data = outcome.kind if outcome is not None else None
    if abort_code:
        return {
            "outcome": SCAN_TERMINATION_ABORTED,
            "data": data,
            "error_code": abort_code,
            "reason": abort_reason or None,
        }
    if outcome is not None and outcome.severity:
        return {
            "outcome": SCAN_TERMINATION_ABORTED,
            "data": data,
            "error_code": None,
            "reason": outcome.message or None,
        }
    return {
        "outcome": (SCAN_TERMINATION_STOPPED if canceled
                    else SCAN_TERMINATION_OK),
        "data": data,
        "error_code": None,
        "reason": None,
    }


class _ScanOutcomeSink:
    """Pipeline sink that tallies the two signals classify_scan_outcome needs.

    Duck-typed like the other sinks above (channels / on_scan_start / consume /
    on_complete). Holds no connector reference, so the completion handler reads
    .final_frames / .terminal_dark_missing directly off the instance.

      "final"       — corrected intervals (EnrichedCorrectedInterval). Each
                      carries .frames; summing their counts = corrected frames
                      persisted by ScanDBSink (same channel, same payloads).
      "diagnostics" — integrity events; a TerminalDarkResult with found=False
                      means a camera's terminal dark was missing/contaminated.
    """

    channels = frozenset({"final", "diagnostics"})

    def __init__(self) -> None:
        self.final_frames = 0
        self.terminal_dark_missing = False

    def on_scan_start(self, meta) -> None:
        self.final_frames = 0
        self.terminal_dark_missing = False

    def consume(self, channel: str, payload) -> None:
        if channel == "final":
            frames = getattr(payload, "frames", None)
            if frames:
                self.final_frames += len(frames)
            return
        if channel == "diagnostics":
            # Lazy-import the event type so this module loads against an SDK
            # that pre-dates TerminalDarkResult (mirrors _TriggerStateSink).
            try:
                from omotion.pipeline.batch import TerminalDarkResult
            except ImportError:
                return
            if isinstance(payload, TerminalDarkResult) and not payload.found:
                self.terminal_dark_missing = True

    def on_complete(self) -> None:
        pass


def _result_outcome(result) -> str:
    """Terminal outcome of a Calibration/TestScan result as a plain string.

    Prefers the SDK's authoritative ``outcome`` field; falls back to
    deriving from the legacy boolean triple for SDKs that predate it
    (pre-outcome SDKs cannot distinguish a watchdog timeout from a
    cancel, so both report "canceled" there).
    """
    out = getattr(result, "outcome", None)
    if out is not None:
        return str(getattr(out, "value", out))
    if result.canceled:
        return "canceled"
    if not result.ok:
        return "error"
    return "passed" if result.passed else "failed"


def _format_threshold_breakdown(rows, tests) -> str:
    """Per-camera FAIL breakdown, e.g. 'L1:mean,contrast; R3:bfi'.
    ``tests`` is a tuple of (label, row_attr) pairs."""
    breakdown = "; ".join(
        f"{'L' if r.side == 'left' else 'R'}{r.cam_id + 1}:"
        f"{','.join(n for n, a in tests if getattr(r, a) == 'FAIL')}"
        for r in rows
        if any(getattr(r, a) == "FAIL" for _, a in tests)
    )
    # #122: call out ambient explicitly so "ambient" isn't misread as a
    # generic test name.
    if any(r.dark_test == "FAIL" for r in rows):
        breakdown = f"too much ambient light — {breakdown}"
    return breakdown


class MotionConnector(QObject):
    # Ensure signals are correctly defined
    signalConnected = pyqtSignal(str, str)  # (descriptor, port)
    signalDisconnected = pyqtSignal(str, str)  # (descriptor, port)

    connectionStatusChanged = pyqtSignal()  # 🔹 New signal for connection updates
    # Notify for ``deviceInitBusy`` (issues #303, #667): a device's
    # connect-time bring-up is scheduled or running. The drain-side emit
    # fires on the init worker thread; Qt auto-queues the cross-thread
    # delivery to QML/main-thread consumers.
    deviceInitBusyChanged = pyqtSignal()
    stateChanged = pyqtSignal()  # Signal to notify QML of state changes
    laserStateChanged = pyqtSignal()  # Signal to notify QML of laser state changes
    consolePowerCycleChanged = pyqtSignal()  # notify for consolePowerCyclePending (#767)
    safetyFailureStateChanged = pyqtSignal()  # Signal to notify QML of safety
    safetyTripDuringCaptureRequested = pyqtSignal()  # Emitted when safety trips while scan running (main-thread slot shows message & schedules cancel)
    scanWorkerFailedDuringCapture = pyqtSignal(str)  # Emitted from the SDK scan worker thread when it aborts after start_scan returned True (main-thread slot raises E-301 & tears down capture). Issue #213.
    triggerStateChanged = pyqtSignal()  # Signal to notify QML of trigger state changes
    directoryChanged = pyqtSignal()  # Signal to notify QML of directory changes
    userLabelChanged = pyqtSignal()  # Signal to notify QML of user label changes
    sensorDeviceInfoReceived = pyqtSignal(str, str)  # (fw_version, device_id)
    consoleDeviceInfoReceived = pyqtSignal(str, str)  # (fw_version, device_id)
    temperatureSensorUpdated = pyqtSignal(float)  # Temperature data
    accelerometerSensorUpdated = pyqtSignal(float, float, float)  # (x, y, z)
    gyroscopeSensorUpdated = pyqtSignal(float, float, float)  # (x, y, z)
    rgbStateReceived = pyqtSignal(int, str)  # (state, state_text)
    errorOccurred = pyqtSignal(str)
    # Critical/showstopper conditions surfaced to the user as a blocking,
    # dismissible modal with a stable error code (see error_codes.py).
    # Payload: (code, title, message, suggestedAction, detail).
    criticalErrorRaised = pyqtSignal(str, str, str, str, str)
    # Private worker→main marshalling: _raise_critical may fire from USB I/O
    # or scanner worker threads, but the console error-LED blink QTimer lives
    # on the GUI thread that owns it (issue #257). Wired in connect_signals.
    _errorLedBlinkRequested = pyqtSignal()
    notificationRequested = pyqtSignal('QVariant')  # toast notification payload dict
    notificationDismissByIdRequested = pyqtSignal(int)   # dismiss the toast with this id
    notificationDismissByTagRequested = pyqtSignal(str)  # dismiss the toast with this tag
    notificationDismissAllRequested = pyqtSignal()       # dismiss every active toast

    # Real-time plot viewer source — see data_sources.py.
    currentScanSourceChanged = pyqtSignal()
    # No device at the startup watchdog → offer the bundled sample scan.
    # Research builds only; see _maybe_offer_sample_scan.
    sampleScanOfferRequested = pyqtSignal()
    liveSourceAvailableChanged = pyqtSignal()
    # History → "View in plot": fires on the GUI thread when an async
    # loadPastScan completes. (session_label, ok). HistoryModal uses it
    # to clear its busy overlay and close only on success (issue #152).
    pastScanLoadFinished = pyqtSignal(str, bool)
    # History → "Export CSV" / "Export to folder": fire on the GUI thread
    # when the async export workers finish. (ok, path) for the single-scan
    # export; (exported, skipped, folder) for the batch. HistoryModal shows
    # the summary toast from these instead of a synchronous return value —
    # a big batch used to freeze the GUI for its whole materialize loop.
    scanCsvExportFinished = pyqtSignal(bool, str)
    scansExportFinished = pyqtSignal(int, int, str)
    # Private worker→main marshalling for loadPastScan results:
    # (seq, session_label, session_id, buffers-or-None, source_tag,
    #  recorded_flags-or-None, display_meta-or-None). recorded_flags is the
    # scan's stored session_meta.sdk_flags so the PastScanSource lays its grid
    # out from the config the scan was RUN with, not just the cameras that
    # logged data (issue #175 reopen). display_meta is {userLabel, dateTime}
    # for the viewer's "Viewing" badge (issue #245), derived from the same
    # session row the History list shows.
    _pastScanBuffersReady = pyqtSignal(
        int, str, int, object, str, object, object)
    # Worker->main: interrupted/empty-scan outcome toast (message, severity).
    # Emitted from _on_pipeline_complete (pipeline worker thread); delivered
    # on the GUI thread via the auto-queued connection wired in connect_signals.
    _scanOutcomeWarningSignal = pyqtSignal(str, str)
    # Worker->main: scan-end auto-export result (#598), (ok, path-or-reason).
    _autoExportFinishedSignal = pyqtSignal(bool, str)
    # ScanHub (#795): notify for the scanhub* properties, and the worker's
    # result marshalled to the GUI thread: (label, ok, url, message).
    scanhubChanged = pyqtSignal()
    _scanhubUploadDoneSignal = pyqtSignal(str, bool, str, str)

    configProgress = pyqtSignal(int)
    configLog = pyqtSignal(str)
    configFinished = pyqtSignal(bool, str)

    # capture signals
    captureProgress = pyqtSignal(int)  # 0..100
    captureLog = pyqtSignal(str)  # log lines
    captureFinished = pyqtSignal(bool, str, str, str)  # ok, error, leftPath, rightPath

    # Calibration procedure signals
    calibrationStateChanged = pyqtSignal()  # any of running/passed/failed/canceled/timed_out/error/idle
    _calibrationCompleteSignal = pyqtSignal(object)  # private worker→main marshalling
    testScanStateChanged = pyqtSignal()                # any of running/passed/failed/canceled/timed_out/error/idle
    _testScanCompleteSignal = pyqtSignal(object)       # private worker→main marshalling
    scanNotesChanged = pyqtSignal()
    # Fires once at the end of _on_complete (after the duration line has
    # been appended to _scan_notes and notes.txt has been written) for any
    # scan that finished normally or was canceled by the user. The UI uses
    # this to auto-open the notes modal at the only moment when scanNotes
    # is guaranteed to reflect the just-completed scan. Not emitted on
    # hard errors — those keep the scan dialog visible with the error — or
    # for a scan that saved no data (issue #725).
    scanNotesReady = pyqtSignal()

    # Contact-quality quick-check signals.
    contactQualityCheckStarted = pyqtSignal(int)  # expected duration in seconds
    contactQualityCheckFinished = pyqtSignal(bool, str, 'QVariantList')  # ok, error, warnings
    contactQualityWarning = pyqtSignal(str, str, str, float)  # camera, typeKey, typeText, value
    # Mid-scan CQ state change (active=True on activation, False on clear).
    # BloodFlow.qml's ``onContactQualityIssueStateChanged`` consumes the
    # ``False`` edge to clear an entry from the live modal.
    contactQualityIssueStateChanged = pyqtSignal(str, str, str, float, bool)
    contactQualityScanInProgress = pyqtSignal(bool)
    # Pre-scan headset orientation from the IMU gravity vector (#809):
    # (state, message). state is "upright" | "inverted" | "unknown"; message
    # is the operator-facing warning, empty unless inverted. Emitted on the
    # GUI thread just before contactQualityCheckFinished.
    headsetOrientationChecked = pyqtSignal(str, str)
    # Runner thread → main thread marshal for live CQ transitions from the
    # SDK's contact-quality stage. Same pattern as _cq_result_signal; QML
    # must never be touched from the pipeline worker thread.
    _cqTransitionSignal = pyqtSignal(str, int, str, float, bool)
    cameraDropoutDetected = pyqtSignal(str, int, str)  # side ("left"/"right"), cam_id (0-7), elapsed HH:MM:SS
    # Frames resumed for a camera previously flagged Connection Lost — the
    # watchdog was re-armed and display resumed. Mirror of cameraDropoutDetected.
    cameraDropoutRecovered = pyqtSignal(str, int, str)  # side, cam_id (0-7), elapsed HH:MM:SS

    # post-processing signals

    pduMonChanged = pyqtSignal()

    tecStatusChanged = pyqtSignal()
    tecDacChanged = pyqtSignal()
    appConfigChanged = pyqtSignal()
    consoleFanChanged = pyqtSignal()
    # Warm-up mode (1.7): state/countdown changes, and the end of a warm-up
    # started by startWarmUp (ok, error; error "Canceled" on cancel).
    warmUpChanged = pyqtSignal()
    warmUpFinished = pyqtSignal(bool, str)
    _warmup_done_signal = pyqtSignal(bool, str)
    # Sensor-module fan state cache (issue #463) — notify for the
    # left/rightSensorFanOn properties behind the Engineering switches.
    sensorFanChanged = pyqtSignal()
    # Per-device firmware versions, refreshed on every (dis)connect by
    # _log_device_stats. Surfaced to Settings → System Information.
    firmwareVersionsChanged = pyqtSignal()
    # Per-device programmed serial numbers, cached on connect and cleared
    # on disconnect (#529). Notify for the *SerialNumber properties behind
    # Settings → About.
    deviceIdentityChanged = pyqtSignal()
    # Firmware autoupdate (Research builds only; engineering mode adds only
    # the beta channel)
    firmwareUpdateInfoChanged = pyqtSignal()                # notify for the properties below
    firmwareUpdateAvailable = pyqtSignal(str, str, str)     # deviceKey, current, latest
    firmwareUpdateProgress = pyqtSignal(str, str, int, str) # deviceKey, stage, percent(-1=indeterminate), msg
    firmwareUpdateFinished = pyqtSignal(str, bool, str)     # deviceKey, ok, msg

    # App update signals
    updateAvailable = pyqtSignal(str, str)   # (latest_version, download_url)
    updateNotAvailable = pyqtSignal()
    updateCheckFailed = pyqtSignal(str)      # error message
    updateProgress = pyqtSignal(str)         # human-readable progress status
    # Unified updates modal (#514): cached app offer + "Update all" batch.
    appUpdateInfoChanged = pyqtSignal()      # notify for appUpdate* properties
    updateBusyChanged = pyqtSignal()         # notify for updateBusy / batchUpdateRunning
    mcpServerChanged = pyqtSignal()          # notify for the mcpServer* properties
    # MCP control (#818): the scan page performs the action as if its own
    # button was pressed and answers through remoteActionAnswered.
    remoteActionRequested = pyqtSignal(int, str, 'QVariantMap')  # id, action, args
    remoteSettingsChanged = pyqtSignal()     # Settings reloads its copies
    batchUpdateStep = pyqtSignal(str)        # step starting: "left"/"right"/"console"/"app"
    batchUpdateFinished = pyqtSignal(bool, str)  # ok, msg (ok+app step = app is quitting)

    def __init__(
        self,
        interface: MotionInterface,
        app_config=None,
        baseline_config=None,
        settings_store=None,
        data_dir=None,
        config_dir="config",
        parent=None,
        log_level=logging.INFO,
        app_version="",
        log_path="",
    ):
        super().__init__(parent)
        cfg = app_config or {}

        # Store the full config dict — exposed to QML as appConfig property
        self._app_config = dict(cfg)
        # Compiled baseline (config/app_config.py + dev launch flags); the
        # PREFERENCE/STATE tiers are persisted as a diff against this into
        # the scans.db settings table (see _save_app_config, #546). No file.
        self._baseline_config = dict(baseline_config or {})
        self._settings_store = settings_store

        # Bug-report context (see sendBugReport). app_version + log_path come
        # from main.py; support_email / bug_report_smtp from app config.
        self._app_version = app_version
        self._log_path = log_path
        self._support_email = cfg.get("support_email", "support@openwater.health")
        self._bug_report_smtp = cfg.get("bug_report_smtp")

        # MCP server (#818): the running server, and why it isn't running
        # although it is switched on.
        self._mcp_server = None
        self._mcp_error = ""
        # Kept in the settings table under a name that is no config key, so
        # it never reaches appConfig, the startup report, the debug bundle
        # or the audit log's settings diff.
        self._mcp_token = ""
        # What the scan page answered to each remoteActionRequested ("" =
        # done, else why not), the scan settings it would start with, and
        # the latest warnings / errors shown, for the MCP tools to report.
        self._remote_answers: dict[int, str] = {}
        self._remote_request_ids = itertools.count(1)
        self._scan_settings: dict = {}
        self._recent_messages: collections.deque = collections.deque(maxlen=20)

        # Incremental app-log reader behind readAppLog() (engineering
        # Logs window). Created lazily on the first poll.
        self._app_log_tail: log_tail.LogTail | None = None

        # Connection watchdog (E-104/E-106): one-shot check armed at startup
        # that flags expected devices that never enumerated. 0 disables it.
        self._connection_timeout_sec = float(cfg.get("connectionTimeoutSec", 12))
        self._require_console = bool(cfg.get("requireConsole", True))
        self._min_sensors = int(cfg.get("minSensors", 1))
        # True while the watchdog's E-104/E-106 toast may still be up, so a
        # device that connects afterwards can take it down (#667).
        self._connection_watchdog_toast_up = False

        self._interface = interface
        self._scan_workflow = self._interface.scan_workflow

        # Audit log constructed early — before connect_signals() — so the
        # connect/disconnect handler and other instrumentation can call
        # self._audit.log(...) safely. No-op if there's no scan_db_path.
        # The system_startup / system_info events are logged later, once
        # self._directory is resolved.
        from audit_log import AuditLog
        self._audit = AuditLog(getattr(self._interface, "scan_db_path", None))
        if self._settings_store is not None and not self._settings_store.enabled:
            self._audit.log("settings_store_unavailable", {
                "path": self._settings_store.path,
            })

        # Unpack operational settings from config
        self._force_laser_fail            = bool(cfg.get("forceLaserFail", False))
        # One threshold, compiled in config/app_config.py (#702): no
        # literal fallback here to drift from it.
        self._camera_temp_alert_threshold_c = float(cfg.get(
            "cameraTempAlertThresholdC",
            _COMPILED_APP_CONFIG["cameraTempAlertThresholdC"]))
        self._camera_dropout_threshold_sec = float(cfg.get("cameraDropoutThresholdSec", 2.0))
        # Whole-scan data-stall watchdog (issue #248): if NO selected camera
        # delivers a frame for this long while the trigger is ON, the scan is
        # aborted with E-303 instead of running to completion on air. Must be
        # comfortably above cameraDropoutThresholdSec (per-camera toast) and
        # the sensor warmup window. <= 0 disables the abort.
        self._scan_data_stall_timeout_sec = float(cfg.get("scanDataStallTimeoutSec", 3.0))
        # Low-storage checks (issue #506), MB free on the data drive. Under
        # minFreeDiskMb: critical error at startup (E-107) and on Start
        # (E-305), one warning toast per running scan. Under
        # scanStopFreeDiskMb: the running scan is stopped (E-306 modal).
        # <= 0 disables the respective checks.
        self._min_free_disk_mb = float(cfg.get("minFreeDiskMb", 1024))
        self._scan_stop_free_disk_mb = float(cfg.get("scanStopFreeDiskMb", 100))
        # Next monotonic time the running scan re-checks free space; the
        # 1 Hz watchdog polls it every _STORAGE_CHECK_INTERVAL_S.
        self._storage_next_check_mono = 0.0
        # True once this scan has shown the low-storage warning toast.
        self._storage_warned = False

        # Camera dropout watchdog state — reset at start of each scan.
        # _camera_last_seen is refreshed on every FRAME ARRIVAL for the
        # camera (see _LivePlotSink.consume), so membership in
        # _camera_dropped means "frames stopped arriving" — a camera
        # streaming unlit frames (covered sensor) is NOT a dropout.
        # Dropped cameras re-arm automatically when frames resume
        # (_rearm_dropped_camera), so the set holds currently-silent
        # cameras, not a permanent per-scan record. A mask-enabled camera
        # that never delivers joins the set too (issue #585), via the
        # scan's masks and the moment the scan was first seen streaming.
        self._capture_camera_masks: dict[str, int] = {}
        self._camera_streaming_since: float | None = None
        self._camera_last_seen: dict[tuple[str, int], float] = {}
        self._camera_last_temp: dict[tuple[str, int], float] = {}
        self._camera_dropped: set[tuple[str, int]] = set()
        # Shared one-shot guard for a scan-ending abort modal — set when the
        # all-camera stall fires E-303 (issue #248) OR a participating device
        # is unplugged mid-scan and fires E-304 (issue #387). Whichever fires
        # first wins so the two can't stack two modals. Cleared at the next
        # startCapture.
        self._scan_abort_notified = False
        # Termination cause of the CURRENT scan for the audit trail (issue
        # #535): the E-code + detail of the fault that ended it, or None when
        # it ran to completion / the operator stopped it. Set by
        # _note_scan_abort from every scan-ending fault path, cleared at
        # startCapture, consumed by the scan_ended audit event.
        self._scan_abort_code: Optional[str] = None
        self._scan_abort_reason: str = ""
        # Subject label of the CURRENT scan, for the E-301 scan_ended record
        # (that path never reaches the completion closure that has it).
        self._capture_subject_id: str = ""
        # Sides participating in the CURRENT scan — {"console"} plus any
        # sensor with a non-zero camera mask at scan start. Snapshotted in
        # startCapture; consulted by the disconnect handler so unplugging an
        # idle / masked-out sensor doesn't abort a good scan (issue #387).
        self._capture_active_sides: set[str] = set()

        # NaN-gap tracker — replaced with a fresh instance at each scan
        # start. Kept on the instance for debugging/introspection only;
        # the scan path (sink + completion closure in startCapture) uses
        # a closure-local binding of the same object.
        self._nan_gap_tracker = NanGapTracker()

        # 1 Hz watchdog timer — started/stopped around the scan lifecycle.
        self._dropout_timer = QTimer(self)
        self._dropout_timer.setInterval(1000)
        self._dropout_timer.timeout.connect(self._on_dropout_check)

        # Console error-LED blink (issue #257): while the critical-error
        # modal is up, blink the console front-panel LED blue instead of
        # leaving it solid green. Started via _errorLedBlinkRequested
        # (queued from worker threads); stopped and restored to idle green
        # by criticalErrorsDismissed() when the modal queue empties.
        self._error_led_timer = QTimer(self)
        self._error_led_timer.setInterval(_ERROR_LED_BLINK_MS)
        self._error_led_timer.timeout.connect(self._on_error_led_tick)
        self._error_led_on = False  # True while the blue half-period is lit
        # Critical-error modal coordination (issue #387). While a critical
        # modal is on screen, the end-of-scan notes modal must not pop under
        # it (it opens seconds after an abort, once the scan unwinds, and
        # would steal keyboard focus behind the error modal). _raise_critical
        # sets _critical_modal_active; _emit_or_defer_scan_notes defers the
        # open when it is set; criticalErrorsDismissed clears it and flushes
        # any deferred open so the notes modal appears once the error is gone.
        self._critical_modal_active = False
        self._scan_notes_pending = False
        self._plot_t0: float = 0.0  # set at scan start; scan-start monotonic anchor

        # Trigger-ON clock (issue #201) — the single scan-time source of
        # truth for the notes duration line, the header elapsed counter and
        # the dropout log timestamps. Managed exclusively through the
        # _trigger_clock_reset/_open/_close helpers; read via
        # _trigger_elapsed_s / scanElapsedSec / scanElapsedStr.
        self._trigger_cumulative_s: float = 0.0
        self._trigger_on_mono: float | None = None
        # Scan-relative timestamp (from the SDK's TriggerStateEvent) of the
        # current ON edge. Preferred over _trigger_on_mono for the final
        # duration measurement because it is immune to host-side event-queue
        # latency — see _TriggerStateSink (issue #201).
        self._trigger_on_ts: float | None = None
        self._sensor_debug_logging        = bool(cfg.get("sensorDebugLogging", False))
        self._camera_fake_data            = bool(cfg.get("cameraFakeData", False))
        self._histo_throttle              = bool(cfg.get("histoThrottle", False))
        self._histo_cmp                   = bool(cfg.get("histoCmp", False))
        self._histo_stall_test           = bool(cfg.get("debugHistoStallTest", False))
        self._send_data_defer             = bool(cfg.get("deferHistoSend", False))
        self._comm_verbose                = bool(cfg.get("commVerbose", False))
        self._verbose_command_handling    = bool(cfg.get("verboseCommandHandling", False))
        # Console USB-printf mirror (DEBUG_FLAG_USB_PRINTF). Separate from the
        # sensor debug flags above — applied to self._interface.console, not the
        # left/right sensors. See setConsoleDebugLogging.
        self._console_debug_logging       = bool(cfg.get("consoleDebugLogging", False))
        # Root directory: caller-supplied (from main.py) wins, else
        # dataDirectory from app config, else the resolved default (see
        # app_paths.writable_root). Scan files, calibrations,
        # debug-bundles, and scans.db all live under self._data_root
        # (self._directory/data — see that property).
        resolved_dir = (
            data_dir
            or cfg.get("dataDirectory")
            or str(app_paths.writable_root(bool(cfg.get("portableMode", False))))
        )
        self._power_off_unused_cameras    = bool(cfg.get("powerOffUnusedCameras", False))
        # Raw CSV is an engineering feature (Settings → Engineering → "Save raw
        # CSV"); default False so a config missing the key fails closed for
        # clinical use (#43).
        self._write_raw_csv               = bool(cfg.get("writeRawCsv", False))
        raw_csv                           = cfg.get("rawCsvDurationSec")
        self._raw_csv_duration_sec        = float(raw_csv) if raw_csv is not None else None
        # Telemetry CSV is engineering-only (#43) and opt-in via Settings →
        # Engineering → "Save telemetry CSV" (#471); default False so a
        # config missing the key fails closed for clinical use.
        self._write_telemetry_csv         = bool(cfg.get("writeTelemetryCsv", False))
        # Per-scan IMU CSV (#779): Settings → Data Output → "Save IMU CSV",
        # same mode gate as the raw CSVs. Default False fails closed.
        self._write_imu_csv               = bool(cfg.get("writeImuCsv", False))

        # Initialize CSV output directory to user's home directory
        self._csv_output_directory = os.path.expanduser("~")

        # Check if console and sensor are connected
        console_connected, left_sensor_connected, right_sensor_connected = (
            self._interface.is_device_connected()
        )

        self._leftSensorConnected = left_sensor_connected
        self._rightSensorConnected = right_sensor_connected
        self._consoleConnected = console_connected
        # Per-device "reached CONNECTED" latch backing the first-loss edge
        # detection in _on_handle_state_changed_impl (issue #489). The
        # _xxxConnected flags above can't serve: the console one is cleared
        # on the intermediate DISCONNECTING event, before the DISCONNECTED
        # event that does the surfacing arrives.
        self._device_was_connected: dict[str, bool] = {
            "console": bool(console_connected),
            "left": bool(left_sensor_connected),
            "right": bool(right_sensor_connected),
        }
        self._config_running = False
        # Connect-time bring-up, per device (see _schedule_device_init).
        # _device_init_pending counts bring-ups scheduled or running, under
        # _device_init_lock: +1 on the GUI thread when one is scheduled, -1
        # on the worker when it drains (success OR failure). Non-zero blocks
        # pipeline starts via _ensure_idle / deviceInitBusy (issue #303).
        # _device_connect_gen counts CONNECTED events, so a bring-up left
        # over from an earlier connection stops at its next step, and
        # _device_init_run_locks runs one bring-up per device at a time.
        self._device_init_pending: dict[str, int] = {n: 0 for n in _DEVICES}
        self._device_init_lock = threading.Lock()
        self._device_connect_gen: dict[str, int] = {n: 0 for n in _DEVICES}
        self._device_init_run_locks = {n: threading.Lock() for n in _DEVICES}
        self._laserOn = False
        self._safetyFailure = False
        self._safety_unknown_streak = 0  # see SAFETY_UNKNOWN_STREAK_THRESHOLD
        # When this launch finished a console flash (#767); None if it
        # didn't (a pending flag persisted by an earlier launch).
        self._console_flash_done_at: float | None = None
        self._running = False
        self._trigger_state = "OFF"
        self._state = DISCONNECTED
        self._last_fan_status: dict[str, bool | None] = {"left": None, "right": None}
        # Console fan on/off cache. Seeded True because the connector
        # forces set_fan_speed(100) at console-connect time (see the
        # connect handler below). Surfaced to QML as ``consoleFanOn`` and
        # toggled via ``setConsoleFan``.
        self._console_fan_on: bool = True
        # ScanHub uploads (#795): engineering-mode auto-upload of every
        # finished scan. One worker so uploads never overlap; state is
        # surfaced to QML through the scanhub* properties.
        self._scanhub_queue = None      # queue.Queue, worker started lazily
        self._scanhub_pending = 0       # jobs queued or running (GUI thread)
        self._scanhub_status = ""
        self._scanhub_last_url = ""
        # Warm-up mode (warmup.py): once per app launch, so this lives as
        # long as the connector. The 1 s tick only refreshes the countdown.
        self._warmup = WarmUpState()
        self._warmup_tick = QTimer(self)
        self._warmup_tick.setInterval(1000)
        self._warmup_tick.timeout.connect(self.warmUpChanged.emit)
        # Per-device firmware version strings (e.g. "v1.2.3"), populated on
        # connect by _log_device_stats and cleared on disconnect. Surfaced
        # to QML as console/left/rightSensorFirmwareVersion for the Settings
        # → System Information card.
        self._firmware_versions: dict[str, str] = {
            "console": "", "left": "", "right": "",
        }
        # Programmed serial numbers (console EEPROM / sensor flash),
        # surfaced to Settings → About (#529). "" = unprogrammed / unknown.
        self._device_serials: dict[str, str] = {
            "console": "", "left": "", "right": "",
        }
        # Firmware autoupdate state (Research builds only).
        self._firmware_latest: dict[str, str] = {"console": "", "left": "", "right": ""}
        self._firmware_update_available: dict[str, bool] = {
            "console": False, "left": False, "right": False,
        }
        self._firmware_latest_by_kind: dict[str, str] = {}   # "console"/"sensor" -> tag
        self._firmware_checking_kinds: set = set()           # in-flight network checks
        self._firmware_check_lock = threading.Lock()         # guards check-then-add on _firmware_checking_kinds
        self._firmware_check_generation: int = 0
        self._firmware_update_in_progress: str | None = None # deviceKey being flashed
        # Last app-update offer from app_updater (#514), cached so the
        # updates modal can list it next to the firmware rows and so
        # "Update all" knows what to install after the firmware flashes.
        self._app_update_latest: str = ""
        self._app_update_url: str = ""
        self._update_in_progress: bool = False       # app download/install running
        self._batch_update_running: bool = False     # "Update all" worker running
        self.updateAvailable.connect(self._on_app_update_available)
        self.updateNotAvailable.connect(self._on_app_update_withdrawn)
        # Track console connection time for safety grace period (issue #107 follow-up)
        self._console_connected_at: float | None = None
        # Real-time plot viewer source — assigned at scan start by startCapture.
        self._current_scan_source: ScanDataSource | None = None
        # The most-recent LiveScanSource is kept alive even after the user
        # navigates to a past scan, so "Back to live" can reassign without
        # reconstructing. None when no scan has run this session.
        self._live_scan_source: LiveScanSource | None = None
        # Monotonic token for async past-scan loads — a result whose seq
        # doesn't match the latest request is stale and dropped.
        self._past_scan_load_seq = 0

        self._tec_voltage_params = tec_voltage_params()
        self._console_mutex = QRecursiveMutex()

        ft_mean     = cfg.get("ft_min_mean_per_camera")
        ft_contrast = cfg.get("ft_min_contrast_per_camera")
        self._ft_min_mean_per_camera     = list(ft_mean)     if isinstance(ft_mean,     (list, tuple)) else None
        self._ft_min_contrast_per_camera = list(ft_contrast) if isinstance(ft_contrast, (list, tuple)) else None

        ft_bfi      = cfg.get("ft_min_bfi_per_camera")
        ft_bfi_max  = cfg.get("ft_max_bfi_per_camera")
        ft_bvi      = cfg.get("ft_min_bvi_per_camera")
        ft_bvi_max  = cfg.get("ft_max_bvi_per_camera")
        self._ft_min_bfi_per_camera = list(ft_bfi)     if isinstance(ft_bfi,     (list, tuple)) else None
        self._ft_max_bfi_per_camera = list(ft_bfi_max) if isinstance(ft_bfi_max, (list, tuple)) else None
        self._ft_min_bvi_per_camera = list(ft_bvi)     if isinstance(ft_bvi,     (list, tuple)) else None
        self._ft_max_bvi_per_camera = list(ft_bvi_max) if isinstance(ft_bvi_max, (list, tuple)) else None
        # #122: per-camera max dark-frame mean — gates FT calibration on
        # ambient light leaking into the validation scan's dark frames.
        ft_dark_max = cfg.get("ft_max_dark_per_camera")
        self._ft_max_dark_per_camera = (
            list(ft_dark_max) if isinstance(ft_dark_max, (list, tuple)) else None
        )
        self._max_calibration_time_sec     = int(cfg.get("max_calibration_time_sec", 600))
        self._calibration_scan_duration_sec = int(cfg.get("calibration_scan_duration_sec", 5))
        self._calibration_scan_delay_sec    = int(cfg.get("calibration_scan_delay_sec", 1))
        self._test_scan_duration_sec = int(
            cfg.get("test_scan_duration_sec", 5)
        )
        # "", "running", "passed", "failed", "canceled", "timed_out", "error"
        self._calibration_status = ""
        self._calibration_failure_reason = ""  # populated only on FAIL in dev mode
        self._calibration_target = None  # last runCalibration() target
        self._test_scan_status = ""              # "", "running", "passed", "failed", "canceled", "timed_out", "error"
        self._test_scan_failure_reason = ""
        self._test_scan_rows: list[dict] = []


        self._capture_thread = None
        self._capture_stop = threading.Event()
        self._capture_running = False
        self._cq_quick_running = False
        # Monotonic id assigned to each notify() call. itertools.count is a
        # single atomic step under the GIL — notify() is reachable from
        # several worker threads (export/bundle/update workers), where a
        # read-modify-write `+= 1` could hand out duplicate ids.
        self._notification_ids = itertools.count(1)
        self._safety_cancel_scheduled = False  # True after scheduling cancel-due-to-safety; cleared when capture ends
        self._capture_left_path = ""
        self._capture_right_path = ""
        self._scan_notes = ""
        # session_label of the just-completed scan's DB session — notes edits
        # persist there (sessions.session_notes); empty until a scan completes.
        self._scan_notes_session_label = ""
        self.connect_signals()

        self._tec_voltage = 0.0
        self._tec_temp = 0.0
        self._tec_monV = 0.0
        self._tec_monC = 0.0
        self._tec_good = False

        self._tec_dac = 0.0

        self._pdu_raws = [0] * 16
        self._pdu_vals = [0.0] * 16

        # Start times for the scan start/end log banners (monotonic, or
        # None when the flow has never run).
        self._calibration_t0 = None
        self._test_scan_t0 = None
        self._cq_t0 = None
        # Headset orientation read by the CQ worker (#809), consumed by
        # _on_cq_result_ready.
        self._cq_orientation = None

        os.makedirs(resolved_dir, exist_ok=True)
        self._directory = resolved_dir

        # ── Audit log startup events (the AuditLog itself was constructed
        #    earlier, before connect_signals). Logged here now that
        #    self._directory is resolved.
        from audit_log import gather_host_info
        try:
            _sdk_version = self._interface.get_sdk_version()
            _sdk_version = (
                _sdk_version if isinstance(_sdk_version, str) else ""
            )
        except Exception:
            _sdk_version = ""
        self._audit.log("system_startup", {
            "app_version": self._app_version,
            "sdk_version": _sdk_version,
            "data_dir": self._directory,
        })
        self._audit.log("system_info", gather_host_info())

        self._user_label = self.generate_user_label()
        logger.info(f"[Connector] Generated user label: {self._user_label}")

        # Note: synthetic startup connect events for already-attached
        # devices are no longer needed. The new SDK lifecycle is:
        #   1. main.py constructs MotionInterface
        #   2. main.py constructs MotionConnector (this); we subscribe
        #      to handle.signal_state_changed in connect_signals()
        #   3. main.py calls motion_interface.start(), which discovers
        #      devices and drives state-machine transitions, firing the
        #      signals we already subscribed to.
        # So every real connection arrives via _on_handle_state_changed.

        self._interface.console.telemetry.add_listener(self._on_telemetry_update)

        # Arm the startup connection watchdog (E-104/E-106). The timer starts
        # once the Qt event loop runs. main.py starts device monitoring with
        # wait=False (issue #223 — no blocking wait before app.exec()), so
        # already-attached devices enumerate concurrently with this timer;
        # the default 12s is a deliberate compromise — it also gates the
        # research-build sample-dataset offer, so it can't be generous, but
        # it leaves ~7s of headroom over a normal ~5s console handshake:
        # short enough that a hardware-free user isn't left staring at an
        # empty scan page, long enough that a normally-enumerating console
        # won't trip a false E-104/E-106 and a spurious sample-dataset offer.
        self._arm_connection_watchdog()

    def set_ft_thresholds(
        self,
        min_mean_per_camera=None,
        min_contrast_per_camera=None,
    ):
        """Set FT thresholds per camera (index 0-7). None or list of up to 8 numbers."""
        self._ft_min_mean_per_camera = (
            min_mean_per_camera
            if isinstance(min_mean_per_camera, (list, tuple))
            else None
        )
        self._ft_min_contrast_per_camera = (
            min_contrast_per_camera
            if isinstance(min_contrast_per_camera, (list, tuple))
            else None
        )

    def _compute_sensor_debug_flags(self) -> int:
        """Compute sensor debug flag bitfield from current config booleans."""
        flags = 0
        if self._sensor_debug_logging:
            flags |= DEBUG_FLAG_USB_PRINTF
        if self._camera_fake_data:
            flags |= DEBUG_FLAG_FAKE_DATA
        if self._histo_throttle:
            flags |= DEBUG_FLAG_HISTO_THROTTLE
        if self._comm_verbose:
            flags |= DEBUG_FLAG_COMM_VERBOSE
        if self._verbose_command_handling:
            flags |= DEBUG_FLAG_CMD_VERBOSE
        if self._histo_cmp:
            flags |= DEBUG_FLAG_HISTO_CMP
        if self._send_data_defer:
            flags |= DEBUG_FLAG_SEND_DEFER
        if self._histo_stall_test:
            flags |= DEBUG_FLAG_HISTO_STALL
        return flags

    def _apply_sensor_debug_flags(self) -> None:
        """Re-push the recomputed debug-flag bitmask to every connected sensor.

        Unlike ``_init_sensor``, this writes even when ``flags == 0`` so
        that turning the last flag off actually clears it on the firmware.
        Used by the live Settings → Engineering toggles (``setSensorDebugFlag``)
        so no reconnect/restart is needed.
        """
        flags = self._compute_sensor_debug_flags()
        for side in ("left", "right"):
            try:
                sensor = (
                    getattr(self._interface, side, None)
                    if self._interface else None
                )
            except Exception:
                sensor = None
            if sensor is None or not sensor.is_connected():
                continue
            logger.info("Re-applying debug flags 0x%x on %s sensor", flags, side)
            if not sensor.set_debug_flags(flags):
                logger.warning("Failed to set debug flags on %s sensor", side)

    # --- CONNECT-TIME BRING-UP ---------------------------------------------
    # Every device gets a command sequence once it reaches CONNECTED. It runs
    # on a worker thread, never in the state-change slot: SDK state changes
    # are queued to the GUI thread, and the console's sequence alone is
    # ~3.7 s of UART round-trips. On the GUI thread that froze the app, and
    # every queued state change and timer waited behind it (#667: the
    # startup watchdog fired late and missed a sensor's CONNECTING event).

    def _device_init_note(self, name: str, delta: int) -> None:
        """Adjust the per-device bring-up counter (issue #303).

        +1 when a bring-up is scheduled (GUI thread), -1 when the worker
        drains — success or failure alike, so a failed bring-up can't leak
        the busy state. Emits deviceInitBusyChanged only on the busy/idle
        edge; the drain-side emission happens on the worker thread and Qt
        auto-queues it to main-thread/QML consumers.
        """
        with self._device_init_lock:
            before = any(v > 0 for v in self._device_init_pending.values())
            new = self._device_init_pending.get(name, 0) + delta
            self._device_init_pending[name] = max(0, new)
            after = any(v > 0 for v in self._device_init_pending.values())
        if before != after:
            self.deviceInitBusyChanged.emit()

    @pyqtProperty(bool, notify=deviceInitBusyChanged)
    def deviceInitBusy(self) -> bool:
        """True while any device's connect-time bring-up is scheduled or
        running (issue #303). QML holds Start/Check disabled on this;
        _ensure_idle refuses pipeline starts with it up. Re-engages on every
        (re)connect because _schedule_device_init re-runs then."""
        with self._device_init_lock:
            return any(v > 0 for v in self._device_init_pending.values())

    def _schedule_device_init(self, name: str) -> None:
        """Run ``name``'s connect-time bring-up on a worker thread.

        The busy gate goes up now (issue #303): a Start clicked before or
        during the bring-up collides with it. For the console that means a
        scan before the laser registers are loaded; for a sensor, a camera
        wedged until a DUT power-cycle. Sensors wait 1 s first for USB to
        settle."""
        gen = self._device_connect_gen[name]
        self._device_init_note(name, +1)
        delay_ms = 0 if name == "console" else 1000
        QTimer.singleShot(
            delay_ms, lambda: self._start_device_init_worker(name, gen))

    def _start_device_init_worker(self, name: str, gen: int) -> None:
        """Spawn the bring-up worker. Worker-safety: the SDK serializes
        per-device command I/O (MotionUart._io_lock for the console,
        CommInterface._io_lock/_send_lock for sensors), every signal
        emitted from the sequence queues to the main thread, _raise_critical
        is worker-safe by contract and the audit log takes its own lock —
        same pattern as the CQ-check and past-scan-load workers."""
        threading.Thread(
            target=self._run_device_init, args=(name, gen),
            name=f"{name}-init", daemon=True,
        ).start()

    def _run_device_init(self, name: str, gen: int) -> None:
        """Run one bring-up, on its worker (unit tests call it directly).

        One at a time per device: the bring-up for a newer connection waits
        for the old one, which stops at its next step (_init_is_current).
        Never raises — an uncaught exception on a plain worker thread would
        vanish to stderr."""
        started = time.monotonic()
        try:
            with self._device_init_run_locks[name]:
                if name == "console":
                    self._init_console(gen)
                else:
                    self._init_sensor(name, gen)
        except Exception:
            logger.exception("connect-time init failed for %s", name)
        finally:
            logger.info("Connect-time init for %s done in %.2f s", name,
                        time.monotonic() - started)
            # Drop the busy gate on success AND failure — a leaked busy
            # state would lock Start/Check forever (issue #303).
            self._device_init_note(name, -1)

    def _init_is_current(self, name: str, gen: int) -> bool:
        """True while the connection a bring-up was scheduled for is still
        up: no newer CONNECTED event, and the SDK still reports the device
        connected."""
        if gen != self._device_connect_gen[name]:
            return False
        try:
            return bool(getattr(self._interface, name).is_connected())
        except Exception:
            return False

    def _init_console(self, gen: int) -> None:
        """Console bring-up, once per connection: the laser-driver FPGA
        registers and the TEC/fan settings do not survive a power cycle.

        Each step stands alone, so one that fails cannot skip the laser
        parameters after it. If the console disconnects mid-sequence the
        rest is skipped; the disconnect has its own notice."""
        # Warm-up mode: while a warm-up is owed this launch, hold the
        # console instead (no TEC setpoint, fan off, no laser load, seed CW
        # current 0); the warm-up releases it. The seed-off write goes last:
        # the TEC-trip step can write the user config, after which the
        # firmware rewrites the stored seed current.
        hold = self._warmup_owed()
        steps = [("identity and calibration", self._interface.log_console_info)]
        if hold:
            steps.append(("warm-up fan off", self._warmup_fan_off))
        else:
            steps += [
                ("TEC voltage", self._init_console_tec_voltage),
                ("fan speed", self._init_console_fan),
            ]
        if self._console_debug_logging:
            steps.append(("debug logging", self._init_console_debug_logging))
        if not hold:
            steps.append(("laser parameters", lambda: self._init_console_laser(gen)))
        steps += [
            ("TEC trip", lambda: self.apply_tec_trip_from_config(self._interface)),
            ("device stats", lambda: self._log_device_stats("console")),
        ]
        if hold:
            steps.append(("warm-up seed off", self._warmup_seed_off))
        for label, step in steps:
            if not self._init_is_current("console", gen):
                logger.info("Console init stopped before %s: the console "
                            "disconnected", label)
                return
            try:
                step()
            except Exception as e:
                logger.warning("Console init: %s failed: %s", label, e)

    def _init_console_tec_voltage(self) -> None:
        # EVT2 consoles (board-ID strap 1) need +1.16 V on the TEC DAC to
        # hold the lasers at 25 C; DVT and beyond use TEC_VOLTAGE_DEFAULT
        # from config/tec_params.py (issue #269).
        voltage, why = select_tec_voltage(
            self._interface.console, self._tec_voltage_params)
        if self._interface.console.tec_voltage(voltage):
            logger.info(f"Console TEC voltage set to {voltage}V ({why})")
        else:
            logger.error(
                f"Failed to set console TEC voltage to {voltage}V ({why})")

    # ── Warm-up mode (1.7, warmup.py) ──────────────────────────────────
    def _warmup_enabled(self) -> bool:
        return warmup_enabled(self._app_config, service_build=_SERVICE_BUILD)

    def _warmup_owed(self) -> bool:
        return self._warmup.owed(self._warmup_enabled())

    def _warmup_fan_off(self) -> None:
        # set_fan_speed returns the duty set (0 here) or -1 on OW_ERROR.
        if self._interface.console.set_fan_speed(fan_speed=0) != -1:
            logger.info("Warm-up: console fan held off")
            self._console_fan_on = False
            self.consoleFanChanged.emit()
        else:
            logger.error("Warm-up: failed to turn the console fan off")

    def _warmup_seed_off(self) -> None:
        console = self._interface.console
        wait_for_attestation(console)
        write_seed_off(console)
        # Held even if the seed write failed: the laser load, TEC setpoint
        # and fan are still waiting for the warm-up.
        self._warmup.held = True
        self.warmUpChanged.emit()
        if not self._warmup_owed():
            # Switched off while the bring-up was holding: release now
            # (a new thread, since this one holds the console init lock).
            self._warmup_release_async()

    def _warmup_hold_error(self) -> str | None:
        """Backstop for the laser-on starts (scan, check): ScanRunner runs
        the warm-up first, so a held console here means it was skipped or
        cancelled."""
        if self._warmup.held:
            return "Warm-up has not finished: the laser is still held off"
        return None

    def _warmup_hold_now(self) -> None:
        """Hold a console that was brought up without the hold (warm-up
        switched on after connect). The TEC setpoint already written stays."""
        logger.info("Warm-up: holding the already-initialized console "
                    "(fan off, seed CW current 0)")
        self._warmup_fan_off()
        self._warmup_seed_off()

    def _warmup_release(self) -> bool:
        """Release the hold: TEC setpoint, fan 100 %, laser load. Worker
        thread only (device I/O). Returns the laser load result."""
        gen = self._device_connect_gen["console"]
        with self._device_init_run_locks["console"]:
            if not self._init_is_current("console", gen):
                logger.warning("Warm-up release skipped: console not connected")
                self._warmup.held = False
                self.warmUpChanged.emit()
                return False
            logger.info("Warm-up: releasing the console hold "
                        "(TEC setpoint, fan, laser load)")
            for label, step in (
                ("TEC voltage", self._init_console_tec_voltage),
                ("fan speed", self._init_console_fan),
            ):
                try:
                    step()
                except Exception as e:
                    logger.warning("Warm-up release: %s failed: %s", label, e)
            try:
                ok = bool(self.set_laser_power_from_config(self._interface))
            except Exception as e:
                logger.error("Warm-up release: laser load raised: %s", e)
                ok = False
            self._warmup.held = False
        self.warmUpChanged.emit()
        if ok:
            logger.info("Warm-up: laser power params applied")
        else:
            logger.error("Warm-up: laser power params not applied")
            self._raise_critical("E-103", detail="laser power params not applied")
        return ok

    def _warmup_release_async(self) -> None:
        if not self._warmup.held or self._warmup.running:
            return
        threading.Thread(target=self._warmup_release, name="warmup-release",
                         daemon=True).start()

    def _on_warmup_setting_changed(self) -> None:
        """warmUpEnabled switched: off releases a held console (and stops a
        running warm-up, whose worker then releases)."""
        if self._warmup_enabled():
            return
        if self._warmup.running:
            self._warmup.stop_evt.set()
        else:
            self._warmup_release_async()
        self.warmUpChanged.emit()

    @pyqtProperty(bool, notify=warmUpChanged)
    def warmUpActive(self) -> bool:
        """True while the warm-up capture runs."""
        return self._warmup.running

    @pyqtProperty(bool, notify=warmUpChanged)
    def warmUpPending(self) -> bool:
        """True while a warm-up is still owed this launch."""
        return self._warmup_owed()

    @pyqtProperty(int, notify=warmUpChanged)
    def warmUpRemainingSec(self) -> int:
        return self._warmup.remaining_s()

    @pyqtProperty(int, notify=warmUpChanged)
    def warmUpTotalSec(self) -> int:
        return int(round(self._warmup.duration_s))

    @pyqtSlot(int, int, result=bool)
    def startWarmUp(self, left_camera_mask: int, right_camera_mask: int) -> bool:
        """Run the warm-up if one is owed. Returns False when none is (the
        caller goes straight on); True when it started or failed to start,
        either way ending in warmUpFinished(ok, error)."""
        if not self._warmup_owed():
            return False
        err = self._ensure_idle()
        if err is None and not self._consoleConnected:
            err = "Console not connected"
        left = int(left_camera_mask) if self._leftSensorConnected else 0x00
        right = int(right_camera_mask) if self._rightSensorConnected else 0x00
        if err is None and not (left or right):
            err = "No sensors connected"
        if err is not None:
            QTimer.singleShot(0, lambda: self.warmUpFinished.emit(False, err))
            return True

        minutes = warmup_minutes(self._app_config.get("warmUpMinutes"))
        st = self._warmup
        st.stop_evt = threading.Event()
        st.duration_s = minutes * 60.0
        st.t0 = time.monotonic()
        st.running = True
        self._warmup_tick.start()
        self.warmUpChanged.emit()
        logger.info("=== Warm-up started: %d min, laser trigger off, "
                    "left=0x%02X right=0x%02X ===", minutes, left, right)
        self._audit.log("warmup_started", {"minutes": minutes})

        def _worker():
            ok, error, rows = False, "", 0
            try:
                if not st.held:
                    self._warmup_hold_now()
                ok, error, rows = run_warmup_capture(
                    self._scan_workflow, duration_s=st.duration_s,
                    left_camera_mask=left, right_camera_mask=right,
                    stop_evt=st.stop_evt,
                )
                wait_until_idle(self._scan_workflow)
                logger.info("Warm-up capture ended after %.0f s: ok=%s, %d "
                            "camera frames discarded%s",
                            time.monotonic() - st.t0, ok, rows,
                            f" ({error})" if error else "")
                if ok:
                    st.done = True
                if ok or not self._warmup_enabled():
                    if not self._warmup_release() and ok:
                        ok, error = False, "Laser power params not applied"
            except Exception as e:
                logger.exception("Warm-up raised")
                ok, error = False, f"Warm-up failed: {e}"
            finally:
                st.running = False
            self._warmup_done_signal.emit(ok, error)

        threading.Thread(target=_worker, name="warmup", daemon=True).start()
        return True

    @pyqtSlot()
    def cancelWarmUp(self) -> None:
        if self._warmup.running:
            logger.info("Warm-up: cancel requested")
            self._warmup.stop_evt.set()

    def _on_warmup_done(self, ok: bool, error: str) -> None:
        self._warmup_tick.stop()
        self._audit.log("warmup_finished", {"ok": bool(ok), "error": error})
        logger.info("=== Warm-up finished: ok=%s%s ===", ok,
                    f" ({error})" if error else "")
        self.warmUpChanged.emit()
        self.warmUpFinished.emit(bool(ok), error or "")

    def _init_console_fan(self) -> None:
        if self._interface.console.set_fan_speed(fan_speed=100):
            logger.info("Console fan speed set to 100%")
            self._console_fan_on = True
            self.consoleFanChanged.emit()
        else:
            logger.error("Failed to set console fan speed")

    def _init_console_debug_logging(self) -> None:
        # The flag is RAM-only on the MCU, so it resets across reconnects
        # and power cycles. Only re-applied when on: the firmware default
        # is off.
        if self._interface.console.enable_usb_printf(True):
            logger.info("Console debug logging re-enabled")
        else:
            logger.error("Failed to re-enable console debug logging")

    def _init_console_laser(self, gen: int) -> None:
        """Load the laser-driver registers (volatile across power cycles;
        scans don't re-apply them). E-103 when they aren't loaded and the
        console is still connected, since a scan would then run dark."""
        try:
            ok = self.set_laser_power_from_config(self._interface)
        except Exception as e:
            logger.error("Applying laser power params raised: %s", e)
            ok = False
        if ok:
            logger.info("Laser power params applied from config")
        elif self._init_is_current("console", gen):
            logger.error("Failed to apply laser power params from config")
            self._raise_critical(
                "E-103", detail="laser power params not applied")
        else:
            logger.warning("Laser power params not applied: the console "
                           "disconnected")

    def _init_sensor(self, side: str, gen: int) -> None:
        """Sensor bring-up: debug flags, I2C health, camera ID cache,
        identity log."""
        if not self._init_is_current(side, gen):
            return

        # Apply sensor debug flags (USB has had time to settle after connection)
        flags = self._compute_sensor_debug_flags()
        try:
            sensor = getattr(self._interface, side, None) if self._interface else None
        except Exception:
            sensor = None
        if flags != 0 and sensor is not None and sensor.is_connected():
            logger.info(
                "Setting debug flags 0x%x on %s sensor "
                "(debug_logging=%s, fake_data=%s, histoThrottle=%s, histoCmp=%s, "
                "deferHistoSend=%s, commVerbose=%s, verboseCommand=%s)",
                flags,
                side,
                self._sensor_debug_logging,
                self._camera_fake_data,
                getattr(self, "_histo_throttle", False),
                getattr(self, "_histo_cmp", False),
                getattr(self, "_send_data_defer", False),
                getattr(self, "_comm_verbose", False),
                getattr(self, "_verbose_command_handling", False),
            )
            if not sensor.set_debug_flags(flags):
                logger.warning("Failed to set debug flags on %s sensor", side)
        elif flags != 0:
            logger.info(
                "Skipping debug flag set on %s sensor (flags=0x%x, sensor_present=%s, connected=%s)",
                side,
                flags,
                sensor is not None,
                getattr(sensor, "is_connected", lambda: False)() if sensor else False,
            )

        self.getFanControlStatus(side)

        # Surface the firmware's boot-time I2C self-check (E-101/E-102) — the
        # canonical "I2C check at the beginning". Best-effort: never blocks
        # init, just raises the modal if the sensor reports trouble.
        self._check_sensor_i2c_health(side)

        # Power on all cameras, fill the ID cache (serial numbers, connection
        # info), then bring them up and leave them powered so the first Start
        # finds them ready (#494). powerOffUnusedCameras is a scan-time rule:
        # the scan-start configure powers off the cameras outside the scan
        # mask. Powering everything off here would undo the warm-up.
        try:
            sensor = getattr(self._interface, side, None) if self._interface else None
            if sensor is not None and sensor.is_connected():
                enable_power = getattr(sensor, "enable_camera_power", None)
                refresh_cache = getattr(sensor, "refresh_id_cache", None)
                if enable_power and refresh_cache:
                    if enable_power(0xFF):
                        time.sleep(0.5)  # settle time
                        refresh_cache()
                        self._warm_up_cameras(side, sensor)
                    else:
                        logger.warning(
                            "Could not power on cameras on %s sensor for ID cache fill",
                            side,
                        )
                        self._raise_critical(
                            "E-105",
                            detail=f"{side} sensor: camera power-on refused "
                                   f"during initialization")
                        refresh_cache()  # try anyway in case some cameras are already on
                elif refresh_cache:
                    refresh_cache()  # fallback: fill cache without power cycle (may get zeros for off cameras)
        except Exception as e:
            logger.debug("Could not refresh sensor ID cache for %s: %s", side, e)

        # Log the sensor's hardware identity (firmware, hw_id, serial, and
        # all 8 camera UIDs) once per sensor connect, after the cache fill.
        # The SDK's log_sensor_info emits the guarded LEFT/RIGHT block; this
        # mirrors log_console_info on console connect and log_system_info at
        # startup — the three "log the configuration" calls.
        self._interface.log_sensor_info(side)
        self._log_device_stats(side)

        self.connectionStatusChanged.emit()

    def _warm_up_cameras(self, side: str, sensor) -> None:
        """Program camera FPGAs + write default registers at connect (#494).

        The cameras were just powered on for the ID-cache fill and stay
        powered until a scan start drops the ones outside its mask, so the
        one-time FPGA bring-up can happen here in the init worker, overlapping
        operator setup,
        instead of inflating the first Start press. This is pre-work, not a
        scan gate: the scan-start configure re-reads the firmware's
        per-camera status (bit 1 programmed / bit 2 configured, both cleared
        whenever a camera loses power — including the firmware's own
        stall-recovery rail-cycle) and redoes whatever is missing, so any
        failure here just falls back to today's behavior. Absent or broken
        cameras log and are left for the scan flow to surface.
        """
        try:
            t0 = time.monotonic()
            status_map = sensor.get_camera_status(0xFF)
            if not status_map:
                logger.warning(
                    "%s sensor: camera warm-up skipped (status read failed)",
                    side,
                )
                return
            to_program = [
                pos
                for pos, st in sorted(status_map.items())
                if (st & 0x01) and not (st & 0x02)
            ]
            for pos in to_program:
                if not sensor.program_fpga(
                    camera_position=1 << pos, manual_process=False
                ):
                    logger.warning(
                        "%s camera %d: connect-time FPGA program failed "
                        "(scan start will retry)",
                        side,
                        pos + 1,
                    )
            # The cameras were just powered up, so every programmed one gets
            # its registers written, whatever its configured bit says. Only
            # programming is conditional. Re-read so only cameras that really
            # hold a programmed FPGA are written: a failed program above must
            # not be configured blind.
            status_map = sensor.get_camera_status(0xFF) or {}
            conf_mask = sum(
                1 << pos for pos, st in status_map.items() if st & 0x02
            )
            configured_ok = True
            if conf_mask:
                configured_ok = bool(
                    sensor.camera_configure_registers(camera_position=conf_mask)
                )
                if not configured_ok:
                    logger.warning(
                        "%s sensor: connect-time camera register configure "
                        "failed (mask 0x%02X, scan start will retry)",
                        side,
                        conf_mask,
                    )
            ready = bin(conf_mask).count("1") if configured_ok else 0
            logger.info(
                "%s sensor: camera warm-up done in %.1f s "
                "(%d FPGA(s) programmed, %d/%d cameras scan-ready)",
                side,
                time.monotonic() - t0,
                len(to_program),
                ready,
                len(status_map),
            )
        except Exception:
            logger.warning(
                "%s sensor: camera warm-up failed; scan start will run the "
                "full configure",
                side,
                exc_info=True,
            )

    def _check_sensor_i2c_health(self, side: str) -> None:
        """Raise E-101/E-102 if a sensor's boot-time I2C self-check is bad.

        Reads the firmware's cached snapshot (no disruptive rescan). Never
        raises out — it's a best-effort surfacing layer over the SDK's
        ``MotionSensor.i2c_health``.
        """
        try:
            sensor = getattr(self._interface, side, None) if self._interface else None
            if sensor is None or not sensor.is_connected():
                return
            health = getattr(sensor, "i2c_health", None)
            if health is None:
                self._raise_critical("E-102", detail=f"{side} sensor")
            elif not health.get("all_present", False):
                missing = self._i2c_missing_devices(health)
                self._raise_critical("E-101", detail=f"{side} sensor: {missing}")
        except Exception:
            logger.exception("I2C health check failed for %s sensor", side)

    def _arm_connection_watchdog(self) -> None:
        """Schedule the one-shot startup connection check (E-104/E-106)."""
        if self._connection_timeout_sec > 0:
            QTimer.singleShot(
                int(self._connection_timeout_sec * 1000),
                self._check_connection_watchdog,
            )

    def _sdk_state(self, name: str):
        """The SDK's live connection state for ``name`` (None if unreadable).

        The startup watchdog reads this rather than the connector's
        ``_xxxConnected`` flags, which only catch up once the queued
        state-change event is handled: a deadline that fires while the GUI
        thread is busy would otherwise miss a device the SDK already reports
        CONNECTING or CONNECTED (#667)."""
        try:
            return getattr(self._interface, name).state
        except Exception:
            return None

    def _sdk_connected(self, name: str) -> bool:
        from omotion import ConnectionState
        return self._sdk_state(name) == ConnectionState.CONNECTED

    def _connection_shortfall(self) -> tuple[bool, int, bool]:
        """``(console_missing, n_sensors, sensors_missing)`` from the SDK's
        live states, against ``requireConsole`` / ``minSensors``."""
        console_missing = self._require_console and not self._sdk_connected("console")
        n_sensors = (int(self._sdk_connected("left"))
                     + int(self._sdk_connected("right")))
        return console_missing, n_sensors, n_sensors < self._min_sensors

    def _check_connection_watchdog(self, final: bool = False) -> None:
        """Warn about devices that never connected within the startup timeout.

        One-shot: reads the SDK's live device states. A missing console
        (E-104) and/or too few sensors (E-106) are non-blocking — they surface
        as a single yellow warning toast (bottom-right), not the critical
        modal, since the fix is usually just "plug it in". If *both* are
        missing the toast collapses to a plain "System not found". Disconnects
        that happen *after* startup are handled by the connection-status UI.

        A device still CONNECTING at the deadline is not missing yet (#667):
        QA powered the system on after launching the app, and E-106 fired
        while the sensor was mid-handshake. The check then runs once more
        (``final``) after ``_CONNECTION_WATCHDOG_CONNECTING_GRACE_SEC`` and
        reports whatever is still not connected, connecting or not, so a
        device that keeps failing its handshake (CONNECTING -> DISCONNECTED
        -> CONNECTING ...) is still reported.
        """
        try:
            from omotion import ConnectionState
            console_missing, n_sensors, sensors_missing = (
                self._connection_shortfall())
            if not console_missing and not sensors_missing:
                return

            if not final:
                expected = ((["console"] if console_missing else [])
                            + (["left", "right"] if sensors_missing else []))
                connecting = [n for n in expected
                              if self._sdk_state(n) == ConnectionState.CONNECTING]
                if connecting:
                    logger.info(
                        "Connection watchdog: %s still connecting at the "
                        "deadline — checking again in %d s",
                        ", ".join(connecting),
                        _CONNECTION_WATCHDOG_CONNECTING_GRACE_SEC)
                    QTimer.singleShot(
                        _CONNECTION_WATCHDOG_CONNECTING_GRACE_SEC * 1000,
                        lambda: self._check_connection_watchdog(final=True))
                    return

            if console_missing and sensors_missing:
                logger.warning(
                    "Connection watchdog: console and sensors missing "
                    "(E-104/E-106: %d of %d sensors)", n_sensors, self._min_sensors)
                msg = ("System not found. Check that the console and sensor "
                       "are connected and powered on.")
            elif console_missing:
                logger.warning("Connection watchdog: console not detected (E-104)")
                msg = ("Console not detected. Check the console USB cable and "
                       "power, then reconnect.")
            else:
                logger.warning(
                    "Connection watchdog: sensor not detected "
                    "(E-106: %d of %d)", n_sensors, self._min_sensors)
                msg = ("Sensor not detected. Check the sensor USB cable and "
                       "power, then reconnect.")
            # Single (tagged) yellow toast — never blocks the UI like the
            # critical modal. Auto-dismisses after 10 s so it doesn't nag while
            # the user explores the no-device sample scan (#314); the user can
            # still dismiss it early via the ✕, and it comes down by itself
            # once the missing devices connect (_withdraw_connection_watchdog_toast).
            self.notify(msg, "warning", duration_ms=10000, dismissible=True,
                        tag=_CONNECTION_WATCHDOG_TOAST_TAG)
            self._connection_watchdog_toast_up = True
            self._maybe_offer_sample_scan()
        except Exception:
            logger.exception("connection watchdog check failed")

    def _withdraw_connection_watchdog_toast(self) -> None:
        """Take the watchdog's E-104/E-106 toast down once nothing it warned
        about is missing any more (#667). It used to stay up for its full
        10 s after the device connected, which read as a disconnection.

        A "System not found" toast stays up when only the console comes
        back: its advice to check the sensor still applies."""
        if not self._connection_watchdog_toast_up:
            return
        console_missing, _n_sensors, sensors_missing = (
            self._connection_shortfall())
        if console_missing or sensors_missing:
            return
        self._connection_watchdog_toast_up = False
        logger.info("Connection watchdog: the devices it warned about have "
                    "connected — withdrawing its warning")
        self.dismissNotification(_CONNECTION_WATCHDOG_TOAST_TAG)

    def _maybe_offer_sample_scan(self) -> None:
        """Offer the bundled sample scan when the watchdog found nothing.

        Three gates, all required:
          * research build — a clinical user must never be shown fabricated
            traces, not even behind a prompt;
          * no device at all (`_any_device_connected`, not merely
            `console_missing`) — a console-less rig with a live sensor is a
            real session, not a demo;
          * nothing already bound to the viewer.

        Emits only. Nothing loads until the user accepts the dialog, which
        calls `loadSampleScan`. One-shot, because the watchdog is: a user
        who declines gets no second offer this launch.

        Every exit logs its reason. The offer is a once-per-launch event
        with three independent gates, so a silent return leaves no way to
        tell "correctly suppressed" from "broken" after the fact. The
        sample file's availability is also probed and logged HERE rather
        than only in `_load_sample_scan`, because a user who declines the
        dialog never reaches the loader — without this, a build shipping
        without the CSV would look identical in the log to a healthy one.
        """
        if bool(self._app_config.get("clinicalMode", False)):
            logger.info("[Plot] sample scan offer suppressed — clinical build")
            return
        if self._any_device_connected():
            logger.info(
                "[Plot] sample scan offer suppressed — a device is connected "
                "(console=%s left=%s right=%s)",
                *(self._sdk_connected(n) for n in _DEVICES))
            return
        if self._current_scan_source is not None:
            logger.info(
                "[Plot] sample scan offer suppressed — viewer already bound "
                "to %s", type(self._current_scan_source).__name__)
            return
        self._log_sample_scan_availability()
        logger.info("[Plot] no device at watchdog — offering sample scan")
        self.sampleScanOfferRequested.emit()

    @staticmethod
    def _sample_scan_path() -> Path:
        """Resolved location of the bundled sample scan.

        Note `resource_path` returns its under-base candidate even when
        nothing exists there, so this path is a *guess* until stat'd — see
        `_log_sample_scan_availability`."""
        return Path(resource_path("resources", "sample_scan.csv"))

    def _log_sample_scan_availability(self) -> None:
        """Record whether the bundled sample scan is actually on disk.

        Logged at WARNING when it isn't: a missing sample in a research
        build is a packaging fault (openwater.spec drops the `datas` entry
        when the CSV is absent at build time), and the resolved absolute
        path is the only clue to where the frozen app searched."""
        path = self._sample_scan_path()
        try:
            size = path.stat().st_size
        except OSError as exc:
            logger.warning(
                "[Plot] sample scan unavailable — cannot stat %s (%s)",
                path, exc)
            return
        logger.info("[Plot] sample scan available: %s (%d bytes)", path, size)

    @staticmethod
    def _i2c_missing_devices(health: dict) -> str:
        """Human-readable summary of which I2C devices didn't respond."""
        parts = []
        if not health.get("mux", True):
            parts.append("mux")
        if not health.get("imu", True):
            parts.append("imu")
        cams = [i for i, ok in enumerate(health.get("cameras", [])) if not ok]
        if cams:
            parts.append("cameras " + ",".join(str(i) for i in cams))
        fpgas = [i for i, ok in enumerate(health.get("fpgas", [])) if not ok]
        if fpgas:
            parts.append("fpgas " + ",".join(str(i) for i in fpgas))
        return "; ".join(parts) or "unknown device"

    # --- GETTERS/SETTERS FOR Qt PROPERTIES ---
    def getUserLabel(self) -> str:
        return self._user_label

    def setUserLabel(self, value: str):
        if not value:
            return
        # normalize to "ow" + alphanumerics (uppercase)
        if value.startswith("ow"):
            rest = value[2:]
        else:
            rest = value
        rest = "".join(ch for ch in rest.upper() if ch.isalnum())
        new_val = "ow" + rest
        if new_val != self._user_label:
            self._user_label = new_val
            self.userLabelChanged.emit()

    userLabel = pyqtProperty(
        str, fget=getUserLabel, fset=setUserLabel, notify=userLabelChanged
    )

    @pyqtProperty(bool, notify=connectionStatusChanged)
    def leftSensorConnected(self):
        """Expose Sensor connection status to QML."""
        return self._leftSensorConnected

    @pyqtProperty(bool, notify=connectionStatusChanged)
    def rightSensorConnected(self):
        """Expose Sensor connection status to QML."""
        return self._rightSensorConnected

    @pyqtProperty(bool, notify=connectionStatusChanged)
    def consoleConnected(self):
        """Expose Console connection status to QML."""
        return self._consoleConnected

    @pyqtProperty(str, notify=firmwareVersionsChanged)
    def consoleFirmwareVersion(self) -> str:
        """Console firmware version cached at connect time (empty when
        unknown / disconnected). Shown in Settings → System Information."""
        return self._firmware_versions["console"]

    @pyqtProperty(str, notify=firmwareVersionsChanged)
    def leftSensorFirmwareVersion(self) -> str:
        """Left sensor firmware version; see consoleFirmwareVersion."""
        return self._firmware_versions["left"]

    @pyqtProperty(str, notify=firmwareVersionsChanged)
    def rightSensorFirmwareVersion(self) -> str:
        """Right sensor firmware version; see consoleFirmwareVersion."""
        return self._firmware_versions["right"]

    @pyqtProperty(str, notify=deviceIdentityChanged)
    def consoleSerialNumber(self) -> str:
        """Console EEPROM serial cached at connect time ("" when
        unprogrammed / disconnected). Shown in Settings → About (#529)."""
        return self._device_serials["console"]

    @pyqtProperty(str, notify=deviceIdentityChanged)
    def leftSensorSerialNumber(self) -> str:
        """Left sensor module serial; see consoleSerialNumber."""
        return self._device_serials["left"]

    @pyqtProperty(str, notify=deviceIdentityChanged)
    def rightSensorSerialNumber(self) -> str:
        """Right sensor module serial; see consoleSerialNumber."""
        return self._device_serials["right"]

    @pyqtProperty(bool, notify=appUpdateInfoChanged)
    def appUpdateAvailable(self) -> bool:
        """True while app_updater's last check offered a newer release."""
        return bool(self._app_update_url)

    @pyqtProperty(str, notify=appUpdateInfoChanged)
    def appUpdateLatest(self) -> str:
        return self._app_update_latest

    @pyqtProperty(str, notify=appUpdateInfoChanged)
    def appUpdateUrl(self) -> str:
        return self._app_update_url

    @pyqtProperty(bool, constant=True)
    def appUpdateInstallable(self) -> bool:
        """False on a portable build (#597): its app updates are offered
        and linked to the release page, never installed in place (the
        Setup bundle would move its data root). Firmware updates are
        unaffected."""
        return not bool(self._app_config.get("portableMode", False))

    @pyqtSlot()
    def openAppReleasePage(self) -> None:
        """Open the offered release's page in the browser (portable builds)."""
        if app_updater is None:
            return
        import webbrowser
        webbrowser.open(app_updater.release_page_url(
            self._app_config, self._app_update_latest))

    @pyqtProperty(bool, notify=updateBusyChanged)
    def updateBusy(self) -> bool:
        """Any flash, app install or "Update all" run is in flight; the
        updates modal disables every Update button while this is true."""
        return (self._batch_update_running
                or self._firmware_update_in_progress is not None
                or self._update_in_progress)

    @pyqtProperty(bool, notify=updateBusyChanged)
    def batchUpdateRunning(self) -> bool:
        return self._batch_update_running

    @pyqtProperty(bool, notify=firmwareUpdateInfoChanged)
    def anyFirmwareUpdateAvailable(self) -> bool:
        return any(self._firmware_update_available.values())

    @pyqtProperty(bool, notify=firmwareUpdateInfoChanged)
    def consoleFirmwareUpdateAvailable(self) -> bool:
        return self._firmware_update_available["console"]

    @pyqtProperty(bool, notify=firmwareUpdateInfoChanged)
    def leftSensorFirmwareUpdateAvailable(self) -> bool:
        return self._firmware_update_available["left"]

    @pyqtProperty(bool, notify=firmwareUpdateInfoChanged)
    def rightSensorFirmwareUpdateAvailable(self) -> bool:
        return self._firmware_update_available["right"]

    @pyqtProperty(str, notify=firmwareUpdateInfoChanged)
    def consoleFirmwareLatest(self) -> str:
        return self._firmware_latest["console"]

    @pyqtProperty(str, notify=firmwareUpdateInfoChanged)
    def leftSensorFirmwareLatest(self) -> str:
        return self._firmware_latest["left"]

    @pyqtProperty(str, notify=firmwareUpdateInfoChanged)
    def rightSensorFirmwareLatest(self) -> str:
        return self._firmware_latest["right"]

    # ── ScanHub (#795) ────────────────────────────────────────────────
    @pyqtProperty(bool, constant=True)
    def scanhubAvailable(self) -> bool:
        """Whether this build may upload to ScanHub at all: Research builds
        only, so a clinical export (patient data) never leaves the machine.
        The Engineering card's ScanHub block shows only when True."""
        return self._app_config.get("clinicalMode") is not True

    @pyqtProperty(bool, notify=scanhubChanged)
    def scanhubTokenSet(self) -> bool:
        return bool(self._scanhub_token())

    @pyqtProperty(bool, notify=scanhubChanged)
    def scanhubBusy(self) -> bool:
        return self._scanhub_pending > 0

    @pyqtProperty(str, notify=scanhubChanged)
    def scanhubStatus(self) -> str:
        """One line on the last upload ('' before the first)."""
        return self._scanhub_status

    @pyqtProperty(str, notify=scanhubChanged)
    def scanhubLastUrl(self) -> str:
        """ScanHub viewer link of the last scan uploaded this session."""
        return self._scanhub_last_url

    @pyqtProperty(str, constant=True)
    def scanhubViewerUrl(self) -> str:
        return str(self._app_config.get("scanhubViewerUrl") or "")

    @pyqtProperty(bool, notify=consoleFanChanged)
    def consoleFanOn(self) -> bool:
        """Cached last-set console-fan state (True=on). Reflects the
        connect-time 100% default and any setConsoleFan call. Read by the
        Engineering settings switch when the Settings modal opens."""
        return self._console_fan_on

    @pyqtProperty(bool, notify=sensorFanChanged)
    def leftSensorFanOn(self) -> bool:
        """Cached left sensor-module fan state (issue #463). Seeded from
        the hardware by the connect-time getFanControlStatus poll, updated
        by setFanControl, and reset to unknown (shown Off) at disconnect.
        Read by the Engineering settings switch."""
        return bool(self._last_fan_status.get("left"))

    @pyqtProperty(bool, notify=sensorFanChanged)
    def rightSensorFanOn(self) -> bool:
        """Right-side counterpart of leftSensorFanOn."""
        return bool(self._last_fan_status.get("right"))

    @pyqtSlot(bool, result=bool)
    def setConsoleFan(self, on: bool) -> bool:
        """Drive the console fan to 100% (on) or 0% (off).

        Updates the cached state + notifies QML on success. Guarded and
        wrapped like the other console slots so a mid-flight disconnect
        can't raise out of the Qt slot and kill the process.
        """
        if not self._consoleConnected:
            logger.error("Console not connected — cannot set console fan")
            return False
        try:
            speed = 100 if on else 0
            # set_fan_speed returns the duty cycle that was set (0..100),
            # or -1 on OW_ERROR. Check against the -1 sentinel — NOT
            # truthiness — because turning the fan off returns 0, which
            # is falsy but successful.
            if self._interface.console.set_fan_speed(fan_speed=speed) != -1:
                self._console_fan_on = bool(on)
                self.consoleFanChanged.emit()
                logger.info("Console fan set to %s", "ON" if on else "OFF")
                return True
            logger.error("Failed to set console fan")
            return False
        except Exception as e:  # noqa: BLE001 — slot must not raise
            logger.error("Error setting console fan: %s", e)
            return False

    @pyqtSlot(bool)
    def setConsoleDebugLogging(self, on: bool) -> None:
        """Toggle the console USB-printf debug log (DEBUG_FLAG_USB_PRINTF).

        Persists ``consoleDebugLogging`` and, when the console is connected,
        pushes the bit live via ``console.enable_usb_printf`` (no restart) —
        the console analogue of the sensor ``setSensorDebugFlag`` toggles. The
        firmware flag is RAM-only, so it is also re-applied on every console
        connect (see the connect handler). When no console is connected the
        value is still persisted and applies on the next connect. Guarded like
        ``setConsoleFan`` so a mid-flight disconnect can't raise out of the
        slot.
        """
        on = bool(on)
        old = self._app_config.get("consoleDebugLogging")
        self._console_debug_logging = on
        self._app_config["consoleDebugLogging"] = on
        self._save_app_config()
        self.appConfigChanged.emit()
        if old != on:
            self._audit.log("settings_changed",
                            {"changes": {"consoleDebugLogging":
                                         {"old": old, "new": on}}})
        if not self._consoleConnected:
            return
        try:
            logger.info("Setting console debug logging %s",
                        "ON" if on else "OFF")
            if not self._interface.console.enable_usb_printf(on):
                logger.warning("Failed to set console debug logging")
        except Exception as e:  # noqa: BLE001 — slot must not raise
            logger.error("Error setting console debug logging: %s", e)

    @pyqtSlot(bool)
    def setForceLaserFail(self, enabled: bool) -> None:
        """Toggle the forceLaserFail flag (Settings → Engineering, issue #464).

        Persists the flag and updates the runtime cache that
        ``set_laser_power_from_config`` reads. Deliberately NOT pushed live:
        the laser param set is written once per console connect, so the
        change takes effect at the next console power-cycle/replug — which
        the interlock test needs anyway, since a tripped interlock stays
        latched until a power-cycle, and that same power-cycle loads the new
        param set. ON selects the SDK's ``laser_params_fault.json``, a set
        engineered to trip the hardware laser-safety interlock at the next
        laser start.
        """
        enabled = bool(enabled)
        old = self._app_config.get("forceLaserFail")
        self._force_laser_fail = enabled
        self._app_config["forceLaserFail"] = enabled
        self._save_app_config()
        self.appConfigChanged.emit()
        if old != enabled:
            self._audit.log("settings_changed",
                            {"changes": {"forceLaserFail":
                                         {"old": old, "new": enabled}}})
        logger.info(
            "forceLaserFail set to %s — applies when laser params load at "
            "the next console connect", enabled,
        )

    @pyqtProperty(bool, notify=laserStateChanged)
    def laserOn(self):
        """Expose the laser-on state to QML."""
        return self._laserOn

    @pyqtProperty(bool, notify=safetyFailureStateChanged)
    def safetyFailure(self):
        """Expose the laser-safety-failure state to QML."""
        return self._safetyFailure

    @safetyFailure.setter
    def safetyFailure(self, value: bool):
        if self._safetyFailure != value:
            self._safetyFailure = value
            self.safetyFailureStateChanged.emit()
            # Clear the persistent laser-safety toast on recovery. The
            # toast is *fired* by ``_fire_safety_notification`` in the
            # call site (readSafetyStatus) where the decoded fault
            # detail is available — we only handle dismissal here so
            # we don't double-fire without context.
            if not value:
                self.dismissNotification("laser_safety")

    def _fire_safety_notification(self, fault_detail: str = ""):
        """Fire the persistent laser-safety toast.

        ``fault_detail`` is appended to the toast text only when
        ``appConfig.engineeringMode`` is enabled, so end users see a
        friendly message and engineers see which fault bits tripped.
        Tagged ``laser_safety`` so re-fires replace rather than stack.
        """
        msg = (
            "Laser safety warning detected. Please restart your "
            "console. If this error persists, please contact support."
        )
        if fault_detail and self._app_config.get("engineeringMode", False):
            msg += f"\n[dev] {fault_detail}"
        self.notify(
            msg,
            type_="error",
            duration_ms=0,
            dismissible=False,
            tag="laser_safety",
        )

    # --- Power cycle after a console firmware update (#767) --------------
    # A console update resets only the STM32; the Safety EE/OPT FPGAs stay
    # powered and latch across the reset. On the board R176 pulls nTRIG
    # (the trigger buffer U56's active-low enable) to ground, so whenever the
    # MCU is not driving it (every reset and the whole DFU session) the
    # floating PC6 trigger fires real TA pulses. The FPGAs sense the drive
    # current (EE) and the photodiode (OPT), so what latches varies from
    # flash to flash: RATE_LOWER_LIMIT_FAIL (0x04, two pulses 9-22.5 ms apart)
    # or PULSE_WIDTH (0x02; PULSE_WIDTH_LL is 0, so an upper-limit pulse)
    # both seen on the bench. Either is an expected consequence of our own
    # flash, so while a power cycle is pending the app asks for one instead
    # of raising E-203. PEAK (0x01) still raises E-203: an over-current
    # reading is never explained away. Scanning stays blocked either way:
    # startCapture refuses while safetyFailure is set, and only a power cycle
    # clears the latch.
    POST_FLASH_LATCH_BITS = 0x04 | 0x02     # RATE_LOWER_LIMIT | PULSE_WIDTH
    POWER_CYCLE_CLEAR_AFTER_S = 10.0        # interlock clear this long => done
    POWER_CYCLE_TOAST_TAG = "console_power_cycle"

    @pyqtProperty(bool, notify=consolePowerCycleChanged)
    def consolePowerCyclePending(self) -> bool:
        return bool(self._app_config.get("consolePowerCyclePending", False))

    def _set_console_power_cycle_pending(self, value: bool) -> None:
        cfg = getattr(self, "_app_config", None)
        if cfg is None or bool(cfg.get("consolePowerCyclePending", False)) == value:
            return
        cfg["consolePowerCyclePending"] = value
        self._save_app_config()
        sig = getattr(self, "consolePowerCycleChanged", None)
        if sig is not None:
            sig.emit()

    def _notify_console_power_cycle(self) -> None:
        self.notify(
            "Power-cycle the console to finish its firmware update: switch "
            "it off, wait 5 seconds, switch it back on. Scanning stays off "
            "until it restarts.",
            type_="warning", duration_ms=0, dismissible=False,
            tag=self.POWER_CYCLE_TOAST_TAG,
        )

    def _mark_console_flashed(self) -> None:
        """A console flash is starting: once the MCU resets, the safety
        FPGAs latch until a power cycle, whether or not the write succeeds.
        The power-cycle toast waits for the flash to finish
        (_flash_device) so it never asks mid-flash."""
        self._console_flash_done_at = time.monotonic()
        self._set_console_power_cycle_pending(True)
        logger.warning("Console flash starting; power cycle required "
                       "before scanning afterwards (#767)")

    def _is_expected_post_flash_latch(self, se: int, so: int) -> bool:
        """Only rate-lower-limit / pulse-width latches, and only while a
        power cycle is pending after our own console flash. The peak bit is
        a real safety event and still raises E-203."""
        cfg = getattr(self, "_app_config", None) or {}
        if not cfg.get("consolePowerCyclePending", False):
            return False
        bits = (se or 0) | (so or 0)
        return bits != 0 and (bits & ~self.POST_FLASH_LATCH_BITS) == 0

    def _maybe_finish_console_power_cycle(self) -> None:
        """Interlock reads clear: once it has stayed that way for a while
        after the console (re)connected, the power cycle is done."""
        cfg = getattr(self, "_app_config", None) or {}
        if not cfg.get("consolePowerCyclePending", False):
            return
        connected_at = getattr(self, "_console_connected_at", None)
        if connected_at is None:
            return
        ref = max(connected_at, getattr(self, "_console_flash_done_at", None) or 0.0)
        if time.monotonic() - ref < self.POWER_CYCLE_CLEAR_AFTER_S:
            return
        logger.info("Console safety interlock reads clear after the firmware "
                    "update; no power cycle needed any more (#767)")
        self._set_console_power_cycle_pending(False)
        self.dismissNotification(self.POWER_CYCLE_TOAST_TAG)

    @pyqtProperty(int, notify=stateChanged)
    def state(self):
        """Expose state as a QML property."""
        return self._state

    @pyqtProperty(str, notify=triggerStateChanged)
    def triggerState(self):
        return self._trigger_state

    # --- Calibration procedure properties (consumed by SettingsModal.qml) ---
    @pyqtProperty(bool, notify=calibrationStateChanged)
    def calibrationRunning(self) -> bool:
        return self._calibration_status == "running"

    @pyqtProperty(str, notify=calibrationStateChanged)
    def calibrationStatus(self) -> str:
        return self._calibration_status

    @pyqtProperty(str, notify=calibrationStateChanged)
    def calibrationFailureReason(self) -> str:
        return self._calibration_failure_reason

    @pyqtProperty(int, notify=calibrationStateChanged)
    def maxCalibrationTimeSec(self) -> int:
        return self._max_calibration_time_sec

    @pyqtProperty(bool, notify=testScanStateChanged)
    def testScanRunning(self) -> bool:
        return self._test_scan_status == "running"

    @pyqtProperty(str, notify=testScanStateChanged)
    def testScanStatus(self) -> str:
        return self._test_scan_status

    @pyqtProperty(str, notify=testScanStateChanged)
    def testScanFailureReason(self) -> str:
        return self._test_scan_failure_reason

    @pyqtProperty('QVariantList', notify=testScanStateChanged)
    def testScanRows(self) -> list:
        return self._test_scan_rows

    # --- DEVICE CONNECTION / DISCONNECTION / STATE MANAGEMENT METHODS ---
    def _on_handle_state_changed(self, handle, old, new, reason):
        """Single state-change handler wired to console/left/right.

        Replaces the old signal_connect/signal_disconnect pair. The handle
        argument is the stable MotionConsole/MotionSensor instance; we
        switch on handle.name. ``new`` is a ConnectionState enum.
        """
        try:
            self._on_handle_state_changed_impl(handle, old, new, reason)
        except Exception as e:
            # Top-level safety net: the SDK emits from its
            # connection-monitor thread, and Qt queues the call to this
            # slot onto the GUI thread (so it runs late whenever the GUI
            # thread is busy, e.g. in console connect setup). Any uncaught
            # exception here propagates as "Unhandled Python exception"
            # at the Qt boundary and terminates the bloodflow process.
            # Log loudly and swallow — the worst case is a stale UI
            # state until the next connection event re-fires the slot.
            logger.exception(
                "_on_handle_state_changed crashed for handle=%s "
                "old=%s new=%s reason=%s — swallowing to keep app alive",
                getattr(handle, "name", "?"), old, new, reason,
            )

    def _on_handle_state_changed_impl(self, handle, old, new, reason):
        from omotion import ConnectionState

        is_now_connected = (new == ConnectionState.CONNECTED)
        is_now_lost = (new == ConnectionState.DISCONNECTED)
        name = handle.name

        # A device we are deliberately flashing drops into DFU and re-enumerates
        # as a different USB device; that disconnect is expected. Suppress it
        # entirely (no state mutation, no UI thrash) so the connector's
        # connected-flags + _state stay consistent until the post-flash
        # power-cycle reconnect re-runs normal connect handling.
        if is_now_lost and self._firmware_update_in_progress == name:
            logger.info("Ignoring expected DFU disconnect for %s during "
                        "firmware update", name)
            return

        if name == "console":
            self._consoleConnected = is_now_connected
        if is_now_connected:
            self._on_device_connected(name, reason)
        elif is_now_lost:
            self._on_device_lost(name, reason)
        # CONNECTING / DISCONNECTING are intermediate; UI doesn't need to
        # fire a connect/disconnect signal for those, and emitting
        # connectionStatusChanged on every intermediate transition would
        # cause QML observers to re-poll device state 4× per disconnect
        # cycle (once for each of CONNECTED→DISCONNECTING→DISCONNECTED→
        # CONNECTING→CONNECTED).
        if is_now_connected or is_now_lost:
            self.connectionStatusChanged.emit()
            self.update_state()

    def _on_device_connected(self, name: str, reason) -> None:
        """Bookkeeping for a device that reached CONNECTED. No device I/O
        here: this runs on the GUI thread, so the bring-up goes to a worker
        (_schedule_device_init)."""
        self._device_connect_gen[name] += 1
        if name == "console":
            # Start of the safety-status grace period (readSafetyStatus).
            self._console_connected_at = time.monotonic()
        elif name == "left":
            self._leftSensorConnected = True
        else:
            self._rightSensorConnected = True
        logger.info("Handle %s -> CONNECTED (%s)", name, reason)
        # Before anything reacts to the connect: this raises the busy gate.
        self._schedule_device_init(name)
        # Re-arm the first-loss edge (issue #489) — the next drop is a
        # real one worth surfacing again.
        self._device_was_connected[name] = True
        # A '<device> disconnected' card must not outlive the reconnect
        # (issue #489): during a console power-cycle the cards kept
        # saying 'disconnected' after the devices were already back.
        self.dismissNotification(f"disconnect_{name}")
        self._withdraw_connection_watchdog_toast()
        self.signalConnected.emit(name, "")
        self._audit.log("device_connected",
                        {"device": name, "reason": str(reason)})

    def _on_device_lost(self, name: str, reason) -> None:
        """Bookkeeping and user-facing surfacing for a device that reached
        DISCONNECTED."""
        if name == "console":
            self._console_connected_at = None
            # A power cycle clears the hold (registers, fan); the next
            # connect holds again while the warm-up is still owed.
            if self._warmup.held:
                self._warmup.held = False
                self.warmUpChanged.emit()
            # A dead console can't be driving the laser trigger, and it
            # can't deliver the SDK's trigger-OFF event either (its
            # stop_trigger raises during teardown). Close the trigger
            # clock at detection time so the notes duration line and the
            # header counter stop here instead of counting several more
            # seconds of scan teardown (issue #201).
            if self._trigger_state == "ON" or self._trigger_on_mono is not None:
                logger.warning(
                    "Console lost while trigger ON — closing the trigger "
                    "clock at disconnect detection (%s)", reason,
                )
                self._trigger_clock_close()
                self._trigger_state = "OFF"
                self.triggerStateChanged.emit()
        else:
            if name == "left":
                self._leftSensorConnected = False
            else:
                self._rightSensorConnected = False
            self._last_fan_status[name] = None
            self.sensorFanChanged.emit()
            try:
                sensor = getattr(self._interface, name)
                if getattr(sensor, "clear_id_cache", None):
                    sensor.clear_id_cache()
            except Exception:
                logger.debug("clear_id_cache failed for %s", name, exc_info=True)

        logger.info(
            "Handle %s -> DISCONNECTED (%s) and state is %s",
            name, reason, self._state,
        )
        self.signalDisconnected.emit(name, "")
        self._audit.log("device_disconnected",
                        {"device": name, "reason": str(reason)})
        # Drop the cached firmware version so System Information no
        # longer reports a stale value for the unplugged device.
        if name in self._firmware_versions and self._firmware_versions[name]:
            self._firmware_versions[name] = ""
            self.firmwareVersionsChanged.emit()
        if self._device_serials.get(name):
            self._device_serials[name] = ""
            self.deviceIdentityChanged.emit()
        if self._firmware_update_available.get(name):
            self._firmware_update_available[name] = False
            self._firmware_latest[name] = ""
            self.firmwareUpdateInfoChanged.emit()
        # Abort an in-flight FPGA flash / sensor-configure pipeline.
        # The SDK does not subscribe to disconnect events for the
        # configure-cameras flow (only start_scan does), so without
        # this hand-off the QML flashTask waits on its 4-min watchdog
        # and the Start button stays stuck on "Stop" through reconnect.
        if self._config_running:
            logger.warning(
                "Aborting in-flight camera configuration: %s disconnected",
                name,
            )
            try:
                self._interface.cancel_configure_camera_sensors()
            except Exception as e:
                logger.debug("cancel_configure_camera_sensors raised: %s", e)
            self._config_running = False
            self.configFinished.emit(
                False, f"Device disconnected during sensor configuration ({name})"
            )
        # User-facing surfacing, gated on the first loss since the
        # device last reached CONNECTED (issue #489) — the SDK monitor
        # keeps retrying an absent device, and each failed retry ends in
        # another CONNECTING -> DISCONNECTED event.
        first_loss = self._device_was_connected.get(name, False)
        self._device_was_connected[name] = False
        self._surface_device_loss(name, first_loss, reason)

    def _log_device_stats(self, name: str) -> None:
        """Best-effort audit of a device's hardware + firmware IDs on
        connect. Missing values are logged as empty strings."""
        handle = getattr(self._interface, name, None)
        hwid = ""
        fw = ""
        try:
            if handle is not None and hasattr(handle, "get_hardware_id"):
                hwid = str(handle.get_hardware_id() or "")
        except Exception:
            logger.debug("device_stats: %s hardware-id lookup failed",
                         name, exc_info=True)
        try:
            if handle is not None and hasattr(handle, "get_version"):
                fw = str(handle.get_version() or "")
        except Exception:
            logger.debug("device_stats: %s firmware-version lookup failed",
                         name, exc_info=True)
        serial = self._refresh_device_identity(name)
        self._audit.log("device_stats", {
            "device": name, "hardware_id": hwid, "firmware_version": fw,
            "serial": serial,
        })
        # Cache for the Settings → System Information card. Runs on the
        # device's bring-up worker; the bound QML rows update via the
        # queued firmwareVersionsChanged emit.
        if name in self._firmware_versions:
            self._firmware_versions[name] = fw
            self.firmwareVersionsChanged.emit()
        self._maybe_check_firmware_update(name)

    def _refresh_device_identity(self, name: str) -> str:
        """Re-read a device's programmed serial number, cache it for
        Settings → About (#529) and return it ("" when unprogrammed or
        unknown). Best-effort like _log_device_stats — identity reads never
        block a connect. Runs on the device's bring-up worker at connect;
        the emit queues to the main thread for QML."""
        handle = getattr(self._interface, name, None)
        serial = ""
        try:
            if handle is not None and hasattr(handle, "read_serial_number"):
                raw = handle.read_serial_number()
                serial = raw.strip() if isinstance(raw, str) else ""
        except Exception:
            logger.debug("device_identity: %s serial lookup failed",
                         name, exc_info=True)
        if name in self._device_serials:
            self._device_serials[name] = serial
            self.deviceIdentityChanged.emit()
        return serial

    @staticmethod
    def _kind_for_device(name: str) -> FirmwareKind:
        return FirmwareKind.CONSOLE if name == "console" else FirmwareKind.SENSOR

    @staticmethod
    def _devices_for_kind(kind: FirmwareKind) -> list[str]:
        return ["console"] if kind == FirmwareKind.CONSOLE else ["left", "right"]

    def _beta_enabled(self) -> bool:
        """Prerelease (beta) channel is active only for a Research build with
        engineering mode unlocked and the beta toggle on. Clinical never opts
        in; disabling engineering mode drops back to stable. Shared by the
        firmware updater and the app self-updater (#386)."""
        return (not self._app_config.get("clinicalMode", False)
                and self._app_config.get("engineeringMode", False)
                and self._app_config.get("downloadBetaUpdates", False))

    def _maybe_check_firmware_update(self, name: str) -> None:
        """In a Research build, ensure this device's firmware-update
        availability is computed — reusing a cached 'latest' for the kind, or
        kicking one background GitHub check per kind per session. Clinical
        builds never check, even with engineering mode unlocked (#386)."""
        if self._app_config.get("clinicalMode", False):
            return   # firmware updates are disabled in clinical builds (#386)
        if name not in self._firmware_versions or not self._firmware_versions[name]:
            return
        kind = self._kind_for_device(name)
        if self._firmware_latest_by_kind.get(kind.value):
            self._recompute_firmware_update(name)   # latest already known; no network
            return
        with self._firmware_check_lock:
            if kind in self._firmware_checking_kinds:
                return                              # a check is already in flight
            self._firmware_checking_kinds.add(kind)
        threading.Thread(
            target=self._firmware_check_worker,
            args=(kind, self._firmware_check_generation),
            daemon=True,
        ).start()

    def _firmware_check_worker(self, kind: FirmwareKind, generation: int | None = None) -> None:
        try:
            beta = self._beta_enabled()
            info = check_latest(kind, include_prerelease=beta)
        except Exception:                           # defensive; check_latest is fail-soft
            info = None
        finally:
            self._firmware_checking_kinds.discard(kind)
        if info is None:
            return                                  # leave kind unchecked so it retries
        # A beta toggle (or other refresh) bumps the generation; a worker that
        # started under an older generation captured a now-stale beta flag, so
        # discard its result rather than clobber the fresh one.
        if generation is not None and generation != self._firmware_check_generation:
            return
        self._firmware_latest_by_kind[kind.value] = info.tag
        for dev in self._devices_for_kind(kind):
            self._recompute_firmware_update(dev)

    def _recompute_firmware_update(self, name: str) -> None:
        if not self._firmware_versions.get(name):
            return  # device not connected / version unknown — nothing to recompute
        kind = self._kind_for_device(name)
        installed = self._firmware_versions.get(name, "")
        latest = self._firmware_latest_by_kind.get(kind.value, "")
        beta = self._beta_enabled()
        avail = (bool(installed) and bool(latest)
                 and is_update_available(installed, latest, prerelease=beta))
        self._firmware_latest[name] = latest
        self._firmware_update_available[name] = avail
        self.firmwareUpdateInfoChanged.emit()
        if avail:
            logger.info("Firmware update available for %s: %s -> %s",
                        name, installed, latest)
            self.firmwareUpdateAvailable.emit(name, installed, latest)

    def _refresh_firmware_update_check(self) -> None:
        """Invalidate the firmware-latest caches and re-run detection for every
        connected device — called when downloadBetaUpdates toggles so the
        banner/Settings card reflect the new release pool immediately."""
        self._firmware_latest_by_kind.clear()
        self._firmware_checking_kinds.clear()
        self._firmware_check_generation += 1
        for name in ("console", "left", "right"):
            self._firmware_latest[name] = ""
            self._firmware_update_available[name] = False
        self.firmwareUpdateInfoChanged.emit()
        for name in ("console", "left", "right"):
            if self._firmware_versions.get(name):
                self._maybe_check_firmware_update(name)

    def _refresh_update_checks(self) -> None:
        """Re-evaluate BOTH updaters after a change to the beta channel or
        engineering mode. Firmware re-detects for connected devices; the app
        self-updater re-checks — but only in a Research build, so a Clinical
        build makes no outbound GitHub call (#96, #386). Also withdraws a stale
        beta offer: the re-check runs on the now-current (post-change) channel,
        and both banners drop the old offer if it no longer qualifies."""
        self._refresh_firmware_update_check()
        if not self._app_config.get("clinicalMode", False):
            # Withdraw any currently-shown app-update offer synchronously (it may
            # be a now-ineligible beta), mirroring the firmware side; the
            # re-check re-offers only if a valid update still exists, so a failed
            # re-check leaves the stale offer withdrawn rather than clickable.
            self.updateNotAvailable.emit()
            self.checkForUpdates()

    @pyqtSlot(str, result=bool)
    def startFirmwareUpdate(self, device_key: str) -> bool:
        """Download the latest firmware for device_key and flash it over DFU.
        Research-only (blocked in clinical builds); refused during a scan or
        while another update runs (#386)."""
        if device_key not in ("console", "left", "right"):
            return False
        if self._app_config.get("clinicalMode", False):
            return False   # firmware updates are disabled in clinical builds (#386)
        if self._state == RUNNING or self._running:
            self.firmwareUpdateFinished.emit(
                device_key, False, "Cannot update firmware during a scan.")
            return False
        if (self._firmware_update_in_progress is not None
                or self._batch_update_running or self._update_in_progress):
            self.firmwareUpdateFinished.emit(
                device_key, False, "Another firmware update is in progress.")
            return False
        if not self._firmware_update_available.get(device_key, False):
            self.firmwareUpdateFinished.emit(
                device_key, False, "No update available for this device.")
            return False
        self._firmware_update_in_progress = device_key
        self.updateBusyChanged.emit()
        threading.Thread(
            target=self._firmware_update_worker, args=(device_key,), daemon=True
        ).start()
        return True

    def _firmware_update_worker(self, device_key: str) -> None:
        self._flash_device(device_key)

    def _flash_device(self, device_key: str) -> bool:
        """Download + flash one device synchronously on the calling worker
        thread. The caller has already set ``_firmware_update_in_progress``;
        this clears it, emits ``firmwareUpdateFinished`` and returns ok."""
        import tempfile
        from omotion.firmware_update import FirmwareUpdater, download_firmware

        ok, msg = False, ""
        updater = None
        boot_mode = None
        try:
            kind = self._kind_for_device(device_key)
            self.firmwareUpdateProgress.emit(
                device_key, "check", -1, "Checking latest release…")
            beta = self._beta_enabled()
            info = check_latest(kind, include_prerelease=beta)
            if info is None:
                raise RuntimeError("Could not reach GitHub to fetch firmware.")
            self.firmwareUpdateProgress.emit(
                device_key, "download", -1, f"Downloading {info.tag}…")
            dest = Path(tempfile.gettempdir()) / "om-firmware"
            bin_path = download_firmware(info, dest)

            handle = getattr(self._interface, device_key, None)
            if handle is None:
                raise RuntimeError("Device handle unavailable.")

            def _prog(p) -> None:
                pct = p.percent if p.percent is not None else -1
                # Emit a clean per-phase label, never the SDK's per-step text:
                # it changes on every erase step and jitters in the UI.
                # update() blocks through the last two phases until the device
                # is back on USB; "power_cycle" waits for the user to do it (#739).
                label = {
                    "erase": "Erasing",
                    "download": "Writing",
                    "verify": "Verifying",
                    "wait": "Waiting for the device to restart…",
                    "power_cycle": "Firmware written. Power-cycle the device "
                                   "now; the update finishes when it reconnects.",
                }.get(p.phase, str(p.phase).capitalize())
                self.firmwareUpdateProgress.emit(device_key, p.phase, pct, label)

            # Never reset a device into DFU in the middle of its connect-time
            # bring-up: on the bench a power cycle reconnected the console 2 s
            # before Update all reached it, the DFU reset cut its laser/TEC
            # writes off and E-103 was raised over the Updates modal. Wait for
            # the bring-up, then hold its run lock through the flash so a
            # bring-up scheduled meanwhile (the reconnect after the flash)
            # starts only once update() has returned.
            run_lock = self._device_init_run_locks[device_key]
            if not self._wait_for_device_init(device_key, run_lock):
                raise RuntimeError(
                    f"{self._device_label(device_key)} is still starting up; "
                    "try the update again in a moment.")
            try:
                # #798: catch the bootloader cases the SDK would only refuse
                # after resetting the unit into DFU, and word them for the user.
                boot_mode = firmware_update_errors.read_boot_mode(handle)
                logger.info("Firmware update for %s: boot mode %s", device_key,
                            boot_mode or "unknown")
                firmware_update_errors.check_before_dfu(
                    device_key, self._device_label(device_key), handle,
                    bin_path, boot_mode)
                if device_key == "console":
                    # #767: entering DFU alone latches the safety FPGAs, and
                    # update() only returns after the console is back and its
                    # telemetry has already reported the latch. Mark the power
                    # cycle as due before the reset, not after.
                    self._mark_console_flashed()
                self.firmwareUpdateProgress.emit(
                    device_key, "flash", -1, "Entering DFU and flashing…")
                updater = FirmwareUpdater()
                result = updater.update(handle, bin_path, progress_cb=_prog)
            finally:
                run_lock.release()
            ok = bool(result.success)
            # needs_power_cycle: the image is written but the device did not
            # come back within the SDK's wait, so it still has to be
            # power-cycled before it runs the new firmware.
            if not ok:
                msg = "The firmware update reported a failure."
            elif result.needs_power_cycle:
                msg = ("Firmware written. Power-cycle the device now — it will "
                       "reconnect with the new version shortly.")
            else:
                msg = "Firmware updated. The device restarted with the new version."
        except Exception as e:                       # noqa: BLE001 - reported to UI
            ok, msg = False, str(e)
            # Prefer what the SDK saw in DFU over the pre-flight reading.
            seen_mode = (getattr(updater, "last_boot_mode", None)
                         if updater is not None else None)
            clear = firmware_update_errors.describe_failure(
                e, self._device_label(device_key),
                boot_mode=seen_mode or boot_mode,
                bootloader_version=getattr(updater, "last_bootloader_version", None))
            if isinstance(e, firmware_update_errors.FirmwareUpdateRefused):
                logger.warning("Firmware update for %s refused: %s", device_key, e)
            else:
                logger.exception("Firmware update failed for %s", device_key)
            if clear:
                msg = clear
        finally:
            self._firmware_update_in_progress = None
            # Force re-detection so the banner/card clear once the new version
            # is read back after the device re-enumerates.
            self._firmware_latest_by_kind.pop(
                self._kind_for_device(device_key).value, None)
            if device_key == "console":
                # The MCU was reset either way, so the latch needs clearing.
                self._console_flash_done_at = time.monotonic()
                self._notify_console_power_cycle()
            if ok and device_key == "console":
                msg = ("Firmware written. Power-cycle the console now to "
                       "finish; scanning stays off until it restarts.")
            if ok:
                # Written, but the device runs the old image until it is
                # power-cycled; stop offering it so neither the banner nor
                # "Update all" tries to flash a device that cannot enter DFU.
                self._firmware_update_available[device_key] = False
                self.firmwareUpdateInfoChanged.emit()
            self.updateBusyChanged.emit()
            self.firmwareUpdateFinished.emit(device_key, ok, msg)
        return ok

    # How long a flash waits for the device's connect-time bring-up before
    # giving up. The console's sequence takes ~4 s; a sensor's ~1-2 s after
    # its 1 s settle delay.
    FLASH_INIT_WAIT_S = 60.0
    # The device must look idle this long before DFU. The SDK reports
    # CONNECTED on its own thread, but the bring-up is only scheduled once
    # the queued state-change slot runs on the GUI thread; in between, a
    # just-reconnected device reads idle with its bring-up not yet counted.
    FLASH_INIT_SETTLE_S = 1.5

    def _wait_for_device_init(self, device_key: str, run_lock) -> bool:
        """Block (on the flash worker) until ``device_key`` has had no bring-up
        scheduled or running for FLASH_INIT_SETTLE_S, then acquire
        ``run_lock`` and return True. The caller releases it. False, with the
        lock not held, after FLASH_INIT_WAIT_S."""
        deadline = time.monotonic() + self.FLASH_INIT_WAIT_S
        announced = False
        idle_since = None
        while True:
            with self._device_init_lock:
                pending = self._device_init_pending.get(device_key, 0)
            now = time.monotonic()
            if pending == 0:
                if idle_since is None:
                    idle_since = now
                if now - idle_since >= self.FLASH_INIT_SETTLE_S:
                    remaining = max(0.0, deadline - now)
                    if run_lock.acquire(timeout=remaining or 0.01):
                        return True
                    return False
                if now >= deadline:
                    return False
                time.sleep(0.1)
                continue
            idle_since = None
            if not announced:
                announced = True
                logger.info("Firmware update for %s waits for its "
                            "connect-time init", device_key)
                self.firmwareUpdateProgress.emit(
                    device_key, "wait_init", -1,
                    f"Waiting for the {self._device_label(device_key).lower()} "
                    "to finish starting up…")
            if time.monotonic() >= deadline:
                logger.warning("Firmware update for %s: connect-time init "
                               "still running after %.0f s", device_key,
                               self.FLASH_INIT_WAIT_S)
                return False
            time.sleep(0.1)

    # Flash order for "Update all" (#514): sensors before the console, so a
    # console reboot into DFU can never take a sensor down mid-flash, and
    # every firmware before the app, because the app install quits us.
    BATCH_FIRMWARE_ORDER = ("left", "right", "console")

    def _batch_update_plan(self) -> list[str]:
        """Steps "Update all" would run right now, in order."""
        steps = [d for d in self.BATCH_FIRMWARE_ORDER
                 if self._firmware_update_available.get(d, False)]
        if (self._app_update_url and app_updater is not None
                and self.appUpdateInstallable):
            steps.append("app")
        return steps

    @pyqtSlot(result=bool)
    def startUpdateAll(self) -> bool:
        """Install every pending update in one run (#514): flash each
        firmware in BATCH_FIRMWARE_ORDER, then hand off to the app
        self-updater, which quits and relaunches. A firmware failure stops
        the run before anything else is touched. Research builds only."""
        if self._app_config.get("clinicalMode", False):
            return False   # clinical builds never update anything (#96, #386)
        if self._state == RUNNING or self._running:
            self.batchUpdateFinished.emit(False, "Cannot update during a scan.")
            return False
        if self.updateBusy:
            self.batchUpdateFinished.emit(False, "An update is already in progress.")
            return False
        steps = self._batch_update_plan()
        if not steps:
            self.batchUpdateFinished.emit(False, "No updates available.")
            return False
        self._batch_update_running = True
        self.updateBusyChanged.emit()
        logger.info("Update all: %s", " -> ".join(steps))
        threading.Thread(
            target=self._batch_update_worker, args=(steps,), daemon=True
        ).start()
        return True

    def _batch_update_worker(self, steps: list[str]) -> None:
        ok, msg = True, ""
        try:
            for step in steps:
                self.batchUpdateStep.emit(step)
                if step == "app":
                    # Firmware is written; the app install quits us, so the
                    # devices get power-cycled after it relaunches.
                    self._update_in_progress = True
                    try:
                        ok = bool(app_updater.apply_update(self, self._app_update_url))
                    finally:
                        self._update_in_progress = False
                    msg = ("Installing the application update; it will relaunch."
                           if ok else "Application update failed.")
                    break
                if self._state == RUNNING or self._running:
                    ok, msg = False, "A scan started; update stopped."
                    break
                self._firmware_update_in_progress = step
                self.updateBusyChanged.emit()
                if not self._flash_device(step):
                    ok, msg = False, (
                        f"{self._device_label(step)} firmware update failed; "
                        "the remaining updates were skipped.")
                    break
            else:
                msg = "Firmware written. Power-cycle the devices to finish."
        except Exception as e:                       # noqa: BLE001 - reported to UI
            logger.exception("Update all failed")
            ok, msg = False, str(e)
        finally:
            self._batch_update_running = False
            self.updateBusyChanged.emit()
            logger.info("Update all finished: ok=%s %s", ok, msg)
            self.batchUpdateFinished.emit(ok, msg)

    @staticmethod
    def _device_label(device_key: str) -> str:
        return {"console": "Console", "left": "Left sensor",
                "right": "Right sensor"}.get(device_key, device_key)

    def update_state(self):
        """Update system state based on connection and configuration."""
        if not self._consoleConnected and (
            (not self._leftSensorConnected) or (not self._rightSensorConnected)
        ):
            self._state = DISCONNECTED
        elif self._leftSensorConnected and not self._consoleConnected:
            self._state = SENSOR_CONNECTED
        elif self._consoleConnected and not self._leftSensorConnected:
            self._state = CONSOLE_CONNECTED
        elif self._consoleConnected and self._leftSensorConnected:
            self._state = READY
        elif self._consoleConnected and self._leftSensorConnected and self._running:
            self._state = RUNNING
        self.stateChanged.emit()  # Notify QML of state update
        logger.debug(f"Updated state: {self._state}")

    def _on_telemetry_update(self, snap) -> None:
        if not snap.read_ok:
            logger.warning("Telemetry poll error: %s", snap.error)
            return

        try:
            self.tec_status(snap)
            logger.debug(
                "TEC Status – temp: %.2f set: %.2f tec_c: %.3f tec_v: %.3f good: %s",
                self._tec_voltage, self._tec_temp,
                snap.tec_curr_raw, snap.tec_volt_raw, snap.tec_good,
            )
        except Exception as exc:
            logger.error("_on_telemetry_update TEC error: %s", exc)

        try:
            self.pdu_mon(snap)
            if snap.pdu_volts:
                logger.debug(
                    "PDU MON ADC0 vals: %s",
                    " ".join(f"{(v / SCALE_V):.3f}" for v in snap.pdu_volts[:8]),
                )
                adc1_scaled = [
                    (v / SCALE_V) if idx == 6 else (v / SCALE_I)
                    for idx, v in enumerate(snap.pdu_volts[8:])
                ]
                logger.debug(
                    "PDU MON ADC1 vals: %s",
                    " ".join(f"{v:.3f}" for v in adc1_scaled),
                )
        except Exception as exc:
            logger.error("_on_telemetry_update PDU error: %s", exc)

        try:
            self.readSafetyStatus(snap)
        except Exception as exc:
            logger.error("_on_telemetry_update safety error: %s", exc)

        try:
            logger.debug(
                "Analog Values – TCM: %d, TCL: %d, PDC: %.3f",
                snap.tcm, snap.tcl, snap.pdc,
            )
        except Exception as exc:
            logger.error("_on_telemetry_update analog error: %s", exc)

    @pyqtSlot(str)
    def handleUpdateCapStatus(self, status_msg: str):
        logger.debug(f"Console status update: {status_msg}")

    @pyqtSlot()
    def stopCapture(self):
        """Stop capture (Cancel button or app close). Ceases scan, disables cameras, waits for worker."""
        if self._capture_running:
            self.captureLog.emit("Stop requested.")

        self._dropout_timer.stop()
        self._capture_stop.set()
        try:
            if self._interface:
                self._interface.cancel_scan()
            self._trigger_state = "OFF"
            self.triggerStateChanged.emit()
        except Exception as e:
            logger.warning("Error stopping trigger: %s", e)

        self._capture_thread = None

    @pyqtSlot()
    def shutdown(self):
        """Shutdown connector. Stops any capture in flight; main.py's
        handle_exit stops the MotionInterface (monitoring + device
        teardown) right after this returns."""
        logger.info("Shutting down MotionConnector...")
        self._stop_mcp_server()
        self.stopCapture()
        try:
            self._audit.log("system_shutdown", {"clean": True})
            self._audit.close()
        except Exception:
            logger.warning("audit shutdown log failed", exc_info=True)
        logger.info("MotionConnector shutdown complete.")

    # --- SCAN MANAGEMENT METHODS ---
    # Suffix patterns that distinguish the corrected (canonical) CSV
    # from per-scan auxiliary CSVs (raw histo, telemetry). Issue #44:
    # the canonical file dropped its ``_corrected`` suffix so the
    # previous ``*_corrected.csv`` glob no longer matches new scans.
    # Discovery now globs all CSVs and excludes anything matching one
    # of these aux patterns. Order matters: longer / more-specific
    # patterns first so an aux file isn't mistaken for canonical.
    _AUX_CSV_RE = re.compile(
        r"_("
        r"telemetry"                                  # _telemetry.csv
        r"|(?:left|right)_mask[0-9A-Fa-f]+(?:_raw)?"  # raw histo, new + legacy
        r")$"
    )

    @pyqtSlot(result=list)
    def get_scan_list(self):
        """Return sorted list of scan IDs from BOTH the corrected CSVs on disk
        and the scan database's sessions.

        The scan DB is the system of record: clinical-mode scans (and any scan
        with writeCorrectedCsv off) write no corrected CSV, so they exist only
        as DB sessions. A session_label has the same shape as the CSV-derived
        scan id (``YYYYMMDD_HHMMSS_userLabel``), so the two sources merge by id.

        CSV filename formats supported (legacy / corrected-CSV scans):
          New (post-#44): {YYYYMMDD_HHMMSS}_{sessionId}.csv
          Mid:            {YYYYMMDD_HHMMSS}_{sessionId}_corrected.csv
          Legacy:         scan_{sessionId}_{YYYYMMDD_HHMMSS}_corrected.csv
        """
        seen: set[str] = set()
        ids: list[str] = []

        base_path = Path(self._data_root)
        if base_path.exists():
            for f in base_path.glob("*.csv"):
                if not f.is_file():
                    continue
                stem = f.stem
                # Skip per-scan auxiliary files (raw histo, telemetry).
                if self._AUX_CSV_RE.search(stem):
                    continue
                # Mid format: strip the ``_corrected`` suffix to get the
                # canonical scan id.
                if stem.endswith("_corrected"):
                    stem = stem[:-10]
                # Legacy format: ``scan_{sessionId}_{ts}`` — strip the
                # ``scan_`` prefix.
                if stem.startswith("scan_"):
                    stem = stem[5:]
                if stem in seen:
                    continue
                seen.add(stem)
                ids.append(stem)

        # DB-backed scans (no corrected CSV on disk). Best-effort: a missing or
        # unreadable DB just leaves the CSV-derived list.
        db_path = getattr(self._interface, "scan_db_path", None)
        if db_path:
            try:
                from omotion.ScanDatabase import ScanDatabase
                db = ScanDatabase(db_path)
                try:
                    for session in db.iter_sessions():
                        label = (session.get("session_label") or "").strip()
                        if label and label not in seen:
                            seen.add(label)
                            ids.append(label)
                finally:
                    db.close()
            except Exception:
                logger.warning("get_scan_list: could not read scan DB sessions",
                               exc_info=True)

        def ts_key(s):
            # New / mid format starts with YYYYMMDD (8 digits)
            if re.match(r'^\d{8}_\d{6}', s):
                return s[:15]       # YYYYMMDD_HHMMSS
            # Legacy format: sessionId_YYYYMMDD_HHMMSS
            parts = s.split("_", 1)
            return parts[1] if len(parts) == 2 else s

        return sorted(ids, key=ts_key, reverse=True)

    @pyqtSlot(str, result=QVariant)
    def get_scan_details(self, scan_id: str, session_id: int = -1):
        """
        scan_id is either:
          New / mid format: 'YYYYMMDD_HHMMSS_userLabel'
          Legacy format:    'userLabel_YYYYMMDD_HHMMSS'

        session_id, when >= 0, is the unique DB session id: the DB-side
        fields (notes, row-count) are resolved by it instead of by
        label — a by-label lookup returns the newest session with that
        label, so duplicate labels silently read a different session's
        notes (issue #254). File resolution always keys off scan_id;
        the CSVs are named by label on disk.

        For each format we try to resolve the canonical CSV across
        all naming generations (#44):
          New:    {scan_id}.csv
          Mid:    {scan_id}_corrected.csv
          Legacy: scan_{scan_id}_corrected.csv
        And the raw histo CSVs across two generations:
          New:    {scan_id}_(left|right)_mask*_raw.csv
          Legacy: {scan_id}_(left|right)_mask*.csv
        """
        base = Path(self._data_root)

        # Detect format by checking if it starts with a date
        if re.match(r'^\d{8}_\d{6}_', scan_id):
            # New / mid: YYYYMMDD_HHMMSS_userLabel
            parts = scan_id.split("_", 2)
            ts = parts[0] + "_" + parts[1]
            subject = parts[2] if len(parts) > 2 else ""
            notes_path = base / f"{scan_id}_notes.txt"
            left      = (next(base.glob(f"{scan_id}_left_mask*_raw.csv"), None)
                         or next(base.glob(f"{scan_id}_left_mask*.csv"), None))
            right     = (next(base.glob(f"{scan_id}_right_mask*_raw.csv"), None)
                         or next(base.glob(f"{scan_id}_right_mask*.csv"), None))
            # Prefer new naming (no suffix); fall back to mid format
            # (_corrected). Filter out files that match the raw
            # mask pattern so they aren't picked up as the canonical
            # CSV.
            corrected = next(
                (p for p in base.glob(f"{scan_id}.csv") if p.is_file()),
                None,
            )
            if corrected is None:
                corrected = next(base.glob(f"{scan_id}_corrected.csv"), None)
        else:
            # Legacy: userLabel_YYYYMMDD_HHMMSS
            parts = scan_id.split("_", 1)
            subject = parts[0]
            ts = parts[1] if len(parts) > 1 else ""
            notes_path = base / f"scan_{scan_id}_notes.txt"
            left      = next(base.glob(f"scan_{scan_id}_left_mask*.csv"), None)
            right     = next(base.glob(f"scan_{scan_id}_right_mask*.csv"), None)
            corrected = next(base.glob(f"scan_{scan_id}_corrected.csv"), None)

        left_mask = ""
        right_mask = ""
        if left:
            m = re.search(r"_mask([0-9A-Fa-f]+)(?:_raw)?\.csv$", left.name)
            if m:
                left_mask = m.group(1)
        if right:
            m = re.search(r"_mask([0-9A-Fa-f]+)(?:_raw)?\.csv$", right.name)
            if m:
                right_mask = m.group(1)

        # Notes live in the scan DB (sessions.session_notes). Scans from
        # before the DB migration only have a *_notes.txt on disk — fall
        # back to that.
        notes = ""
        has_db_rows = False
        db_path = getattr(self._interface, "scan_db_path", None)
        if db_path:
            try:
                from omotion.ScanDatabase import ScanDatabase
                db = ScanDatabase(db_path)
                try:
                    if session_id >= 0:
                        session = db.get_session(int(session_id))
                    else:
                        session = db.get_session_by_label(scan_id)
                    if session and session.get("session_notes"):
                        notes = session["session_notes"]
                    if session:
                        row = next(
                            db._connection().execute(
                                "SELECT EXISTS(SELECT 1 FROM session_data "
                                "WHERE session_id = ? LIMIT 1)",
                                (int(session["id"]),),
                            ),
                            None,
                        )
                        has_db_rows = bool(row[0]) if row else False
                finally:
                    db.close()
            except Exception:
                logger.warning("get_scan_details: could not read notes/rows from DB",
                               exc_info=True)
        if not notes:
            try:
                notes = notes_path.read_text(encoding="utf-8")
            except OSError:
                # No legacy *_notes.txt fallback for this scan — expected
                # for anything recorded since notes moved into scans.db.
                logger.debug("no legacy notes file at %s", notes_path)

        return {
            "userLabel": subject,
            "sessionId": f"{ts}_{subject}",
            "timestamp": ts,
            "leftMask": left_mask,
            "rightMask": right_mask,
            "leftPath": str(left) if left else "",
            "rightPath": str(right) if right else "",
            "correctedPath": str(corrected) if corrected else "",
            "notesPath": str(notes_path),
            "notes": notes,
            "hasData": bool(has_db_rows or corrected or left or right),
        }

    @staticmethod
    def _friendly_ts(ts: str, tz=None) -> str:
        """Convert a UTC scan timestamp to local time for display."""
        if not ts or len(ts) != 15:
            return ts or "-"

        try:
            utc_dt = datetime.datetime.strptime(
                ts, "%Y%m%d_%H%M%S"
            ).replace(tzinfo=datetime.timezone.utc)
        except ValueError:
            return ts

        local_dt = utc_dt.astimezone(tz)
        return local_dt.strftime("%Y-%m-%d %H:%M:%S")

    def _session_to_row(self, s: dict) -> dict:
        """Flatten one ScanDatabase session dict into the QVariantMap the
        History table consumes. Masks/operator come from session_meta
        (written by ScanDBSink); duration from session_start/end."""
        label = (s.get("session_label") or "").strip()
        meta = s.get("session_meta")
        if isinstance(meta, str):
            try:
                meta = json.loads(meta)
            except Exception:
                meta = {}
        if not isinstance(meta, dict):
            meta = {}
        flags = meta.get("sdk_flags") or {}

        left_mask = flags.get("left_camera_mask", -1)
        right_mask = flags.get("right_camera_mask", -1)
        if left_mask is None:
            left_mask = -1
        if right_mask is None:
            right_mask = -1

        user_label = meta.get("subject_id") or ""
        timestamp = ""
        m = re.match(r"^(\d{8}_\d{6})_?(.*)$", label)
        if m:
            timestamp = m.group(1)
            if not user_label:
                user_label = m.group(2)

        start = s.get("session_start")
        end = s.get("session_end")
        # Prefer the actual trigger-ON duration stamped by the completion
        # handler (issue #335). session_end - session_start brackets the whole
        # pipeline lifetime — pre-trigger setup + post-trigger USB drain — which
        # runs ~3 s longer than the laser-on window, so the raw delta reads e.g.
        # "2:03" for a 2:00 scan. Old rows lack the key; fall back to wall-clock.
        actual = meta.get("actual_duration_sec")
        duration = None
        if actual is not None:
            try:
                duration = float(actual)
            except (TypeError, ValueError):
                duration = None
        if duration is None:
            if start is not None and end is not None:
                duration = float(end) - float(start)
            else:
                duration = -1.0

        return {
            "sessionId": int(s.get("id")),
            "label": label,
            "userLabel": user_label,
            "operator": meta.get("operator") or "",
            "timestamp": timestamp or label,
            "dateTime": self._friendly_ts(timestamp),
            "durationSec": duration,
            "leftMask": int(left_mask),
            "rightMask": int(right_mask),
            "configL": _config_name(left_mask),
            "configR": _config_name(right_mask),
            "clinicalMode": bool(flags.get("reduced_mode", False)),
            "notes": s.get("session_notes") or "",
            "interrupted": end is None,
        }

    @pyqtSlot(result="QVariantList")
    def get_scan_sessions(self):
        """Return one row per scan-DB session, newest first, for the
        History table. DB-only — does not list CSV-derived scans.
        Best-effort: a missing/unreadable DB yields []."""
        db_path = getattr(self._interface, "scan_db_path", None)
        if not db_path:
            return []
        rows = []
        try:
            from omotion.ScanDatabase import ScanDatabase
            db = ScanDatabase(db_path)
            try:
                for s in db.iter_sessions():
                    # Per-row guard: one malformed session must not blank the
                    # whole History view — skip it and keep the rest.
                    try:
                        rows.append(self._session_to_row(s))
                    except Exception:
                        logger.warning(
                            "get_scan_sessions: skipping malformed session %s",
                            s.get("id"), exc_info=True)
            finally:
                db.close()
        except Exception:
            logger.warning("get_scan_sessions: could not read scan DB",
                           exc_info=True)
            return []
        rows.sort(key=lambda r: r["timestamp"], reverse=True)
        return rows

    @pyqtSlot(int, result="QVariantMap")
    def get_session_stats(self, session_id: int):
        """Lazily fetch heavier per-scan stats (row count) when a History
        row is focused, so the list query itself stays cheap."""
        db_path = getattr(self._interface, "scan_db_path", None)
        if not db_path:
            return {"sampleCount": 0}
        try:
            from omotion.ScanDatabase import ScanDatabase
            db = ScanDatabase(db_path)
            try:
                # Raw COUNT via the connection — ScanDatabase exposes no
                # public row-count API; get_scan_details reaches for
                # _connection() the same way for its EXISTS probe.
                row = next(
                    db._connection().execute(
                        "SELECT COUNT(*) FROM session_data"
                        " WHERE session_id = ?",
                        (int(session_id),),
                    ),
                    None,
                )
                return {"sampleCount": int(row[0]) if row else 0}
            finally:
                db.close()
        except Exception:
            logger.warning(
                "get_session_stats failed for %s", session_id,
                exc_info=True)
            return {"sampleCount": 0}

    # ── Engineering-mode unlock (#706) ───────────────────────────────────
    def _engineering_unlock_available(self) -> bool:
        """True when this build carries the unlock: a Research build or the
        clinical service build. A ``--clinical`` source run counts as
        clinical, so it behaves like the shipped clinical exe."""
        if engineering_unlock is None:
            return False
        return _SERVICE_BUILD or not self._app_config.get("clinicalMode", False)

    @pyqtProperty(bool, constant=True)
    def engineeringUnlockAvailable(self) -> bool:
        """main.qml loads EngineeringUnlockModal.qml only when True; a
        clinical bundle doesn't carry that file."""
        return self._engineering_unlock_available()

    @pyqtProperty(bool, constant=True)
    def serviceBuild(self) -> bool:
        """The clinical service tool (SERVICE_BUILD stamp): a clinical build
        that keeps the engineering unlock. The header labels it."""
        return bool(_SERVICE_BUILD and self._app_config.get("clinicalMode", False))

    @pyqtSlot(str, result=bool)
    def unlockEngineeringMode(self, password: str) -> bool:
        """Turn engineering mode on for this session once the engineering
        password checks out (engineering_unlock). This is the only way to
        turn it on (setConfig / saveConfigs refuse True), and a build
        without the unlock refuses every call. Every attempt is audited."""
        if not self._engineering_unlock_available():
            logger.warning("[Connector] Engineering unlock refused: "
                           "this build has no engineering unlock")
            self._audit.log("engineering_unlock_refused",
                            {"reason": "not available in this build"})
            return False
        return engineering_unlock.unlock(self, password)

    def _refuse_engineering_mode_write(self, source: str) -> None:
        logger.warning("[Connector] %s refused engineeringMode=true: only "
                       "unlockEngineeringMode turns engineering mode on", source)
        self._audit.log("config_write_refused", {
            "source": source, "keys": ["engineeringMode"],
            "reason": "engineering unlock required",
        })

    def _require_engineering_mode(self, action: str) -> bool:
        """Calibrate and Test are engineering actions. The UI hides them,
        and this refuses a direct slot call without engineering mode."""
        if self._app_config.get("engineeringMode") is True:
            return True
        logger.warning("[Connector] %s refused: engineering mode is off", action)
        self._audit.log("engineering_action_refused", {"action": action})
        return False

    @pyqtSlot("QVariantList", result=int)
    def deleteScans(self, session_ids):
        """Delete the given scan-DB sessions (CASCADE removes their
        session_data). Returns the count actually deleted. No password in
        any build (#703): HistoryModal asks "are you sure" before calling
        this, and the delete is audited (scan_deleted)."""
        db_path = getattr(self._interface, "scan_db_path", None)
        if not db_path:
            return 0
        deleted = 0
        try:
            from omotion.ScanDatabase import ScanDatabase
            db = ScanDatabase(db_path)
            try:
                for sid in session_ids:
                    try:
                        if db.delete_session(int(sid)):
                            deleted += 1
                            logger.info(
                                "deleteScans: removed session %s", sid)
                    except Exception:
                        logger.warning(
                            "deleteScans: failed to delete %s", sid,
                            exc_info=True)
            finally:
                db.close()
        except Exception:
            logger.warning(
                "deleteScans: could not open scan DB", exc_info=True)
        # Tolerate non-int ids the same way the delete loop above does —
        # this comprehension runs outside AuditLog.log's fail-soft wrapper.
        _ids = []
        for s in session_ids:
            try:
                _ids.append(int(s))
            except (TypeError, ValueError):
                pass
        self._audit.log("scan_deleted", {
            "session_ids": _ids,
            "count": deleted,
        })
        return deleted

    # ── Audit log (QML-facing) ───────────────────────────────────────────
    @pyqtSlot(result="QVariantList")
    @pyqtSlot(int, result="QVariantList")
    def auditLogEntries(self, limit: int = 500):
        """Audit-log rows (newest first) for the Logs modal. Pure read —
        does not itself log, so refreshing never double-logs."""
        try:
            return self._audit.query(int(limit))
        except Exception:
            logger.warning("auditLogEntries failed", exc_info=True)
            return []

    @pyqtSlot("QVariantMap", result="QVariantList")
    def filteredAuditLogEntries(self, filters):
        """Audit-log rows (newest first) matching the Logs modal's filter
        bar (#226). ``filters`` keys, all optional: ``eventType`` (exact
        event type), ``dateFrom`` / ``dateTo`` (``YYYY-MM-DD``, local,
        inclusive whole days), ``text`` (case-insensitive substring
        across event type + details), ``limit`` (int, default 500).
        Empty/invalid values are ignored. Pure read — does not itself
        log, so refreshing never double-logs."""
        try:
            from audit_log import parse_date_bound
            f = dict(filters or {})
            return self._audit.query(
                limit=int(f.get("limit") or 500),
                event_type=str(f.get("eventType") or "") or None,
                since_epoch=parse_date_bound(f.get("dateFrom")),
                until_epoch=parse_date_bound(f.get("dateTo"), end=True),
                contains=str(f.get("text") or "") or None,
            )
        except Exception:
            logger.warning("filteredAuditLogEntries failed", exc_info=True)
            return []

    @pyqtSlot(result="QVariantList")
    def auditEventTypes(self):
        """Distinct event types present in the audit log (sorted), for
        the Logs modal's filter dropdown (#226)."""
        try:
            return self._audit.distinct_event_types()
        except Exception:
            logger.warning("auditEventTypes failed", exc_info=True)
            return []

    @pyqtSlot()
    def recordAuditLogViewed(self):
        """Record that the audit log was opened. Called once from
        LogsModal.open()."""
        try:
            n = self._audit.count()
        except Exception:
            n = 0
        self._audit.log("audit_log_viewed", {"entry_count": n})

    @pyqtSlot(str, result=str)
    def exportAuditLogCsv(self, dest_path: str) -> str:
        """Export the full audit log to CSV. Accepts a plain path or a
        file:// URL. Records an ``audit_log_exported`` event. Returns the
        written path, or '' on failure."""
        if not dest_path:
            return ""
        path = dest_path.replace("file:///", "").replace("file://", "")
        try:
            n = self._audit.export_csv(path)
            self._audit.log(
                "audit_log_exported", {"dest": path, "row_count": n}
            )
            logger.info("exportAuditLogCsv: wrote %d rows -> %s", n, path)
            return path
        except Exception:
            logger.exception("exportAuditLogCsv failed for %r", path)
            self.errorOccurred.emit("Audit log export failed.")
            return ""

    @pyqtSlot()
    def prepareDebugLogBundle(self) -> None:
        """Zip the last 48h of app logs (+ config + system info) into
        data/debug-bundles/, reveal it in the file explorer, and toast
        the support address — on a worker thread. Zipping 48 h of logs
        is multi-second and used to freeze the GUI for the whole build.

        Fire-and-forget: Settings never used the old return value. The
        immediate toast gives feedback while the worker runs; the
        success toast (same tag) replaces it. notify/errorOccurred emit
        queued signals, so the worker path is safe."""
        self.notify("Preparing debug logs…", type_="info",
                    tag="debug-bundle")
        threading.Thread(
            target=self._prepare_debug_bundle_sync,
            name="debug-bundle", daemon=True,
        ).start()

    def _prepare_debug_bundle_sync(self) -> str:
        """Build + reveal + audit + toast the debug bundle. Returns the
        zip path, or '' on failure. Worker body of prepareDebugLogBundle;
        unit tests call it synchronously."""
        try:
            from debug_bundle import build_debug_bundle, WINDOW_HOURS
            app_version = self._app_version
            try:
                sdk_version = self._interface.get_sdk_version()
                sdk_version = (
                    sdk_version if isinstance(sdk_version, str) else ""
                )
            except Exception:
                sdk_version = ""
            dest_dir = os.path.join(self._data_root, "debug-bundles")
            meta = build_debug_bundle(
                self._directory,
                dest_dir,
                time.time(),
                config_json=self._effective_config_json(),
                extra_info={
                    "app_version": app_version,
                    "sdk_version": sdk_version,
                },
            )
        except Exception:
            logger.exception("prepareDebugLogBundle: failed to build bundle")
            self.errorOccurred.emit("Could not create the debug log bundle.")
            self.dismissNotification("debug-bundle")
            return ""

        path = meta["path"]
        self._reveal_in_explorer(path)
        from audit_log import EV_DEBUG_BUNDLE_CREATED
        self._audit.log(EV_DEBUG_BUNDLE_CREATED, {
            "dest": path,
            "file_count": meta["file_count"],
            "log_count": meta["log_count"],
            "bytes": meta["bytes"],
            "window_hours": WINDOW_HOURS,
        })
        self.notify(
            "Debug logs saved to " + path
            + ". Please email this file to " + self._support_email + ".",
            type_="success", duration_ms=0, dismissible=True,
            tag="debug-bundle",
        )
        return path

    def _reveal_in_explorer(self, path: str) -> None:
        """Best-effort: open the OS file browser with the file selected.
        Never raises — a failed reveal must not lose the bundle."""
        try:
            import subprocess
            if sys.platform.startswith("win"):
                subprocess.Popen(
                    ["explorer", "/select,", os.path.normpath(path)]
                )
            elif sys.platform == "darwin":
                subprocess.Popen(["open", "-R", path])
            else:
                subprocess.Popen(["xdg-open", os.path.dirname(path)])
        except Exception:
            logger.warning(
                "could not reveal %s in file explorer", path, exc_info=True
            )

    # ── Engineering log viewer (LogViewerWindow.qml) ─────────────────────
    @pyqtSlot(result=str)
    def appLogPath(self) -> str:
        """Absolute path of this launch's app log file, or ''.

        Prefers the exact path main.py handed in (log_path); falls back
        to the newest logs/open-motion-*.log under the data root for
        callers that construct the connector without one (tests).
        """
        if self._log_path and os.path.isfile(self._log_path):
            return self._log_path
        return log_tail.latest_log_path(
            os.path.join(self._directory, app_paths.LOGS_DIRNAME))

    @pyqtSlot(result=str)
    def readAppLog(self) -> str:
        """New app-log text since the last call (see utils/log_tail.py).

        Bounded, shared-read, opens the file per call — safe for the
        Logs window's GUI-thread QTimer poll. The first call returns
        the tail of the file; '' means nothing new (or no log file
        yet). Re-resolves the path each call so the viewer recovers if
        the log only appears after the connector was constructed.
        """
        path = self.appLogPath()
        if not path:
            return ""
        if self._app_log_tail is None or self._app_log_tail.path != path:
            self._app_log_tail = log_tail.LogTail(path)
        return self._app_log_tail.read_new()

    @pyqtProperty(str, notify=directoryChanged)
    def directory(self):
        return self._directory

    @directory.setter
    def directory(self, path):
        # Normalize incoming QML "file:///" path. The data directory is a
        # compiled constant since #546 (the settings table lives under it,
        # so it cannot be a saved preference); this setter only re-points
        # the running instance and persists nothing.
        if path.startswith("file:///"):
            path = path[8:] if path[9] != ":" else path[8:]
        self._directory = path
        logger.debug(f"[Connector] Directory set to: {self._directory}")
        self.directoryChanged.emit()

    @property
    def _data_root(self) -> str:
        """Where scan files, calibrations, debug-bundles, and
        the scan DB live: self._directory/data. A sibling of the app-wide
        logs/ folder (written by main.py only; the connector reads it for
        the engineering log viewer — see appLogPath)."""
        return os.path.join(self._directory, app_paths.DATA_DIRNAME)

    # ── App config — generic read/write API ──────────────────────────────────

    @pyqtProperty('QVariantMap', notify=appConfigChanged)
    def appConfig(self):
        return self._app_config

    @pyqtProperty('QVariantMap', constant=True)
    def defaultConfig(self):
        """The compiled baseline (config/app_config.py + dev launch flags)
        that the settings table diffs against. QML "Reset" buttons read
        their targets here (#630), so a reset lands on exactly the value a
        fresh install shows and its persisted row is deleted, not rewritten."""
        return self._baseline_config

    def _effective_config_json(self) -> str:
        """The running config as pretty JSON, for the debug bundle (there is
        no config file to copy any more — this is what the app actually
        runs with, tier per key included)."""
        payload = {
            k: {"value": v, "tier": config_store.tier_of(k)}
            for k, v in sorted(self._app_config.items())
        }
        return json.dumps(payload, indent=2, sort_keys=True, default=str)

    def _save_app_config(self):
        """Persist the PREFERENCE / STATE tiers as a diff vs the compiled
        baseline into the scans.db settings table (#546).

        SESSION keys (engineering mode, debug flags, alt settings) and
        CONSTANT keys are never written anywhere; a key back at its
        compiled value has its row deleted. No-op without a store (unit
        tests that build the connector with __new__).
        """
        store = getattr(self, "_settings_store", None)
        if store is None:
            return
        to_save, to_delete = config_store.persistable_diff(
            self._app_config, self._baseline_config
        )
        if to_save:
            store.save(to_save)
        if to_delete:
            store.delete(to_delete)

    def _refuse_config_write(self, keys, source: str) -> None:
        """A runtime write to a compiled CONSTANT (or a key that is not in
        the compiled config at all) is refused and recorded — that is the
        tier-1 contract (#546). The tier table is the authority, not this
        instance's dict, so a connector built with a partial config in a
        test can still set any session/preference key."""
        keys = sorted(keys)
        logger.warning(
            "[Connector] %s refused for compiled/unknown config key(s) %s",
            source, keys,
        )
        self._audit.log("config_write_refused",
                        {"source": source, "keys": keys})

    @pyqtSlot(str, 'QVariant')
    def setConfig(self, key: str, value):
        """Update a single config key, persist to disk, and notify QML."""
        # QML arrays/objects reach 'QVariant' slots as QJSValue, which is
        # not JSON-serializable — the first array-valued key (#446's
        # altCameraGains) crashed the app inside the JSON persist. Unwrap to
        # plain Python at the bridge, once, for every caller.
        if isinstance(value, QJSValue):
            value = value.toVariant()
        if config_store.tier_of(key) is None or config_store.refused_keys([key]):
            self._refuse_config_write([key], "setConfig")
            return
        # Engineering mode can be switched off here ("Disable engineering
        # mode") but only unlockEngineeringMode switches it on (#706).
        if key == "engineeringMode" and value is not False:
            self._refuse_engineering_mode_write("setConfig")
            return
        old = self._app_config.get(key)
        self._app_config[key] = value
        self._save_app_config()
        self.appConfigChanged.emit()
        logger.debug(f"[Connector] Config set: {key} = {value!r}")
        if old != value:
            self._audit.log("settings_changed",
                            {"changes": {key: {"old": old, "new": value}}})
        if old != value and key in ("downloadBetaUpdates", "engineeringMode"):
            self._refresh_update_checks()
        if old != value and key == "bviLowPassEnabled":
            self._apply_bvi_lpf_setting()
        if old != value and key in ("mcpServerEnabled", "mcpControlEnabled"):
            self.apply_mcp_setting()
        if old != value and key == "warmUpEnabled":
            self._on_warmup_setting_changed()

    @pyqtSlot('QVariantMap')
    def saveConfigs(self, configs: dict):
        """Update multiple config keys at once, persist to disk, and notify QML."""
        # Same QJSValue unwrap as setConfig — a QVariantMap converts its
        # top level, but array/object VALUES still arrive as QJSValue.
        configs = {
            k: (v.toVariant() if isinstance(v, QJSValue) else v)
            for k, v in configs.items()
        }
        refused = [
            k for k in configs
            if config_store.tier_of(k) is None or config_store.refused_keys([k])
        ]
        if refused:
            self._refuse_config_write(refused, "saveConfigs")
            configs = {k: v for k, v in configs.items() if k not in refused}
        if "engineeringMode" in configs and configs["engineeringMode"] is not False:
            self._refuse_engineering_mode_write("saveConfigs")
            del configs["engineeringMode"]
        changes = {}
        for k, v in configs.items():
            old = self._app_config.get(k)
            if old != v:
                changes[k] = {"old": old, "new": v}
        self._app_config.update(configs)
        self._save_app_config()
        self.appConfigChanged.emit()
        logger.debug(f"[Connector] Config saved: {sorted(configs.keys())}")
        if changes:
            self._audit.log("settings_changed", {"changes": changes})
        if any(k in changes for k in ("downloadBetaUpdates", "engineeringMode")):
            self._refresh_update_checks()
        if "warmUpEnabled" in changes:
            self._on_warmup_setting_changed()
        if "bviLowPassEnabled" in changes:
            self._apply_bvi_lpf_setting()
        if "mcpServerEnabled" in changes or "mcpControlEnabled" in changes:
            self.apply_mcp_setting()

    # ── MCP server for AI assistants (#818) ───────────────────────────
    # The server and its tools live in mcp_server.py / mcp_tools.py.
    _MCP_TOKEN_KEY = "mcpToken"

    @pyqtProperty(bool, constant=True)
    def mcpServerAvailable(self) -> bool:
        """Research builds only; a --clinical source run counts as clinical."""
        return (mcp_tools is not None
                and not self._app_config.get("clinicalMode", False))

    @pyqtProperty(bool, notify=mcpServerChanged)
    def mcpServerRunning(self) -> bool:
        return self._mcp_server is not None

    @pyqtProperty(str, notify=mcpServerChanged)
    def mcpServerUrl(self) -> str:
        return self._mcp_server.url if self._mcp_server is not None else ""

    @pyqtProperty(str, notify=mcpServerChanged)
    def mcpServerError(self) -> str:
        return self._mcp_error

    def apply_mcp_setting(self) -> None:
        """Start or stop the server to match mcpServerEnabled. main.py calls
        it once at launch, setConfig on every change."""
        self._stop_mcp_server()
        self._mcp_error = ""
        if self.mcpServerAvailable and self._app_config.get("mcpServerEnabled"):
            port = int(self._app_config.get(
                "mcpServerPort", _COMPILED_APP_CONFIG["mcpServerPort"]))
            try:
                server = mcp_tools.create_server(
                    self, self._load_mcp_token(), port)
                server.start()
                self._mcp_server = server
            except OSError as exc:
                logger.warning("MCP server could not start on port %s: %s",
                               port, exc)
                self._mcp_error = (f"Could not start: port {port} is in use "
                                   "by another program.")
        self.mcpServerChanged.emit()

    def _stop_mcp_server(self) -> None:
        server, self._mcp_server = self._mcp_server, None
        if server is not None:
            server.stop()

    def _load_mcp_token(self) -> str:
        """The saved access token, created on first use."""
        if not self._mcp_token and self._settings_store is not None:
            saved = self._settings_store.load().get(self._MCP_TOKEN_KEY)
            self._mcp_token = saved if isinstance(saved, str) else ""
        return self._mcp_token or self._new_mcp_token()

    def _new_mcp_token(self) -> str:
        self._mcp_token = secrets.token_urlsafe(32)
        if self._settings_store is not None:
            self._settings_store.save({self._MCP_TOKEN_KEY: self._mcp_token})
        return self._mcp_token

    @pyqtSlot()
    def resetMcpToken(self) -> None:
        """Replace the access token, which disconnects every assistant that
        was set up with the old one."""
        if not self.mcpServerAvailable:
            return
        self._new_mcp_token()
        self._audit.log("mcp_token_reset")
        self.apply_mcp_setting()

    def request_remote_action(self, action: str, args: dict) -> str:
        """Ask the scan page to do what its Start / Stop / Check button does.
        GUI thread only. Returns "" when it did, else why it did not."""
        request_id = next(self._remote_request_ids)
        self.remoteActionRequested.emit(request_id, action, args)
        return self._remote_answers.pop(
            request_id, "The app's scan page did not respond.")

    @pyqtSlot(int, str)
    def remoteActionAnswered(self, request_id: int, refusal: str) -> None:
        self._remote_answers[request_id] = refusal

    @pyqtSlot(int, int, int)
    def noteScanSettings(self, left_mask: int, right_mask: int,
                         duration_sec: int) -> None:
        """The scan page reports what the next scan would use (0 s = no
        time limit)."""
        self._scan_settings = {"left_mask": left_mask, "right_mask": right_mask,
                               "duration_sec": duration_sec}

    def _note_message(self, kind: str, text: str) -> None:
        self._recent_messages.append((time.monotonic(), time.time(), kind, text))

    @pyqtSlot(str)
    def copyMcpSetup(self, kind: str) -> None:
        """Copy how to connect: "command" for Claude Code, else JSON."""
        if self._mcp_server is None:
            return
        build = (mcp_tools.setup_command if kind == "command"
                 else mcp_tools.setup_json)
        self.copyToClipboard(build(self._mcp_server.url, self._mcp_token))

    # ── Research Average / Aggregate views (#606, #621) ───────────────
    def _derive_side_average(self) -> bool:
        """Whether plot sources derive the per-side average and mirrored-
        pair streams the research Average and Aggregate views (⋯ menu,
        plotViewMode) draw. Research builds
        always derive, whichever view is showing, so switching is instant
        and has full history; clinical builds never do (their side average
        is the SDK's reduced-mode stream). Safe from the past-scan loader
        thread: a plain dict read."""
        return self._app_config.get("clinicalMode") is not True

    # ── BVI display low-pass (#228, #552) ─────────────────────────────
    def _bvi_lpf_cutoff_hz(self) -> float:
        """Effective display low-pass cutoff: the compiled
        bviLowPassCutoffHz constant, gated by the research-only Settings
        switch. A clinical build has no switch, so a persisted
        bviLowPassEnabled=false can never turn the filter off there — the
        same forcing BloodFlow.qml applies to autoScale."""
        enabled = self._app_config.get("bviLowPassEnabled")
        if self._app_config.get("clinicalMode") is True:
            enabled = True
        return effective_bvi_lpf_cutoff(
            enabled, self._app_config.get("bviLowPassCutoffHz"))

    @staticmethod
    def _describe_bvi_lpf(cutoff_hz: float) -> str:
        return (f"{cutoff_hz:g} Hz cutoff" if cutoff_hz > 0.0
                else "off (bviLowPassEnabled false or cutoff <= 0)")

    def _apply_bvi_lpf_setting(self) -> None:
        """Push the Settings switch to the running live source so the
        toggle takes effect mid-scan (#552). No-op without a live scan;
        the next startCapture reads the config afresh anyway."""
        src = self._live_scan_source
        if src is None:
            return
        cutoff = self._bvi_lpf_cutoff_hz()
        src.set_bvi_lpf_cutoff_hz(cutoff)
        logger.info("BVI display low-pass (live): %s",
                    self._describe_bvi_lpf(cutoff))

    # Sensor debug-flag config keys surfaced as live Settings → Engineering
    # toggles, mapped to the runtime cache attribute that
    # _compute_sensor_debug_flags() reads.
    _SENSOR_DEBUG_FLAG_ATTRS = {
        "histoCmp": "_histo_cmp",
        "sensorDebugLogging": "_sensor_debug_logging",
        "debugHistoStallTest": "_histo_stall_test",
    }

    @pyqtSlot(str, bool)
    def setSensorDebugFlag(self, key: str, enabled: bool) -> None:
        """Toggle a sensor debug-flag config key, persist it, and re-push the
        recomputed debug-flag bitmask to every connected sensor immediately.

        Mirrors the live ``setConsoleFan`` engineering toggle — no app restart
        or reconnect needed. Unknown keys are ignored. When no sensor is
        connected the value is still persisted and applies on the next
        connect via ``_init_sensor``.
        """
        attr = self._SENSOR_DEBUG_FLAG_ATTRS.get(key)
        if attr is None:
            logger.warning("setSensorDebugFlag: unknown key %r", key)
            return
        enabled = bool(enabled)
        old = self._app_config.get(key)
        setattr(self, attr, enabled)
        self._app_config[key] = enabled
        self._save_app_config()
        self.appConfigChanged.emit()
        if old != enabled:
            self._audit.log("settings_changed",
                            {"changes": {key: {"old": old, "new": enabled}}})
        self._apply_sensor_debug_flags()

    @pyqtSlot(bool)
    def setWriteRawCsv(self, enabled: bool) -> None:
        """Update writeRawCsv in both the runtime cache and persisted config."""
        self._write_raw_csv = bool(enabled)
        self._app_config["writeRawCsv"] = self._write_raw_csv
        self._save_app_config()
        self.appConfigChanged.emit()
        logger.debug(f"[Connector] writeRawCsv set to {self._write_raw_csv}")

    @pyqtSlot(bool)
    def setWriteImuCsv(self, enabled: bool) -> None:
        """Update writeImuCsv in both the runtime cache and persisted config (#779)."""
        self._write_imu_csv = bool(enabled)
        self._app_config["writeImuCsv"] = self._write_imu_csv
        self._save_app_config()
        self.appConfigChanged.emit()
        logger.debug(f"[Connector] writeImuCsv set to {self._write_imu_csv}")

    @pyqtSlot(bool)
    def setWriteTelemetryCsv(self, enabled: bool) -> None:
        """Update writeTelemetryCsv in both the runtime cache and persisted config."""
        self._write_telemetry_csv = bool(enabled)
        self._app_config["writeTelemetryCsv"] = self._write_telemetry_csv
        self._save_app_config()
        self.appConfigChanged.emit()
        logger.debug(f"[Connector] writeTelemetryCsv set to {self._write_telemetry_csv}")

    @pyqtSlot('QVariant')
    def setRawCsvDurationSec(self, value) -> None:
        """Update rawCsvDurationSec in both the runtime cache and persisted config.

        Pass ``None`` / ``null`` / empty string to disable the limit (full scan duration).
        """
        if value is None or str(value).strip() in ("", "null", "undefined"):
            self._raw_csv_duration_sec = None
        else:
            try:
                self._raw_csv_duration_sec = float(value)
            except (TypeError, ValueError):
                self._raw_csv_duration_sec = None
        self._app_config["rawCsvDurationSec"] = self._raw_csv_duration_sec
        self._save_app_config()
        self.appConfigChanged.emit()
        logger.debug(f"[Connector] rawCsvDurationSec set to {self._raw_csv_duration_sec}")

    @pyqtProperty(str, notify=scanNotesChanged)  # <-- add notify
    def scanNotes(self):
        return self._scan_notes

    @scanNotes.setter
    def scanNotes(self, value: str):
        value = value or ""
        if value != self._scan_notes:
            self._scan_notes = value
            self.scanNotesChanged.emit()
        # Always persist when a scan's DB session exists, even if the
        # in-memory value didn't change (covers the first save after capture).
        if self._scan_notes_session_label:
            self._persist_scan_notes(self._scan_notes_session_label)

    def _persist_scan_notes(
        self, session_label: str, actual_duration_sec: float | None = None
    ) -> bool:
        """Write the in-memory notes buffer to sessions.session_notes of the
        scan DB session whose session_label matches. Returns True on success.
        ScanDBSink (critical) creates the session at scan start, so every scan
        that ran has a row to update.

        When ``actual_duration_sec`` is given, merge it into session_meta as
        ``actual_duration_sec`` so History reports the actual trigger-ON scan
        time rather than the pipeline wall-clock (issue #335). This runs from
        the app's _CompletionSink, which fires *after* the SDK's ScanDBSink has
        finalised session_end + any diagnostics meta, so a read-modify-write
        here is race-free and preserves the existing meta."""
        db_path = getattr(self._interface, "scan_db_path", None)
        if not db_path or not session_label:
            return False
        try:
            from omotion.ScanDatabase import ScanDatabase
            db = ScanDatabase(db_path)
            try:
                session = db.get_session_by_label(session_label)
                if session is None:
                    logger.error(
                        "Scan notes: no DB session with label %r", session_label
                    )
                    return False
                update_kwargs: dict = {
                    "session_notes": self._scan_notes.strip()
                }
                if actual_duration_sec is not None:
                    meta = _sdk_meta_dict(session)
                    meta["actual_duration_sec"] = float(actual_duration_sec)
                    update_kwargs["session_meta"] = meta
                db.update_session(session["id"], **update_kwargs)
                logger.info("Scan notes saved to DB session %r",
                            session_label)
                return True
            finally:
                db.close()
        except Exception:
            logger.exception(
                "Failed to save scan notes to DB (label %r)", session_label
            )
            return False

    @pyqtProperty(QObject, notify=currentScanSourceChanged)
    def currentScanSource(self) -> ScanDataSource | None:
        """Current ScanDataSource bound to the PlotViewer. Usually the
        live source during a scan; can be a PastScanSource while the
        user is reviewing history via loadPastScan."""
        return self._current_scan_source

    @pyqtProperty(bool, notify=liveSourceAvailableChanged)
    def liveSourceAvailable(self) -> bool:
        """True when a LiveScanSource is held (i.e. at least one scan
        has run this session). PlotToolbar uses this to decide whether
        the "Back to live" button should switch sources back to live."""
        return self._live_scan_source is not None

    def _retire_scan_source(self, source: ScanDataSource | None) -> None:
        """Tear down a source QML can no longer reach: stop its flush
        timer, close any scan-DB handle, and queue C++ deletion. Sources
        are parented to the connector, so without this every superseded
        source (one per scan / History view) stays alive for the app's
        lifetime — up to ~46 MB of buffers plus a running 10 Hz timer
        each. deleteLater (not a direct delete) so any in-flight QML
        paint against the old source finishes before the object dies."""
        if source is None:
            return
        try:
            source.release()
        except Exception:
            logger.warning("scan source release failed", exc_info=True)
        source.deleteLater()

    def _set_current_scan_source(self, source: ScanDataSource | None) -> None:
        """Replace the active source. Dedupes identical-instance assignments
        so the notify signal only fires on real transitions. The previous
        source is retired unless it is the held live source, which must
        survive History navigation for "Back to live"."""
        if source is self._current_scan_source:
            return
        prev = self._current_scan_source
        self._current_scan_source = source
        self.currentScanSourceChanged.emit()
        if prev is not None and prev is not self._live_scan_source:
            self._retire_scan_source(prev)

    @pyqtSlot()
    def showLiveSource(self) -> None:
        """Switch the viewer back to the held live source, if any.
        No-op when no LiveScanSource has been created this session."""
        if self._live_scan_source is None:
            return
        self._set_current_scan_source(self._live_scan_source)
        logger.info("[Plot] viewer switched back to live source")

    def _any_device_connected(self) -> bool:
        """True when the console OR either sensor is currently connected.

        A lone sensor (no console) still counts as a device, so this gates
        on the SDK's per-device states rather than the DISCONNECTED FSM
        state (which reads DISCONNECTED for a single sensor with no
        console)."""
        return any(self._sdk_connected(n) for n in _DEVICES)

    # --- What's new (#597) -------------------------------------------------
    def _whats_new_notes(self, last_seen) -> str:
        return whats_new.notes_between(
            whats_new.load_notes_text(), self._app_version, last_seen,
            clinical=bool(self._app_config.get("clinicalMode", False)),
        )

    @pyqtSlot(result=str)
    def pendingWhatsNew(self) -> str:
        """Notes for every release since the last one dismissed, or "".

        Pulled by BloodFlow.qml once at startup. Every outcome is logged:
        the modal is a once-per-release event, so a silent "" would leave
        no way to tell "nothing new" from "notes missing from the build".
        """
        last_seen = self._app_config.get(whats_new.SEEN_KEY)
        if last_seen == self._app_version:
            return ""
        notes = self._whats_new_notes(last_seen)
        if notes:
            logger.info("[WhatsNew] showing notes for %s (last seen %s)",
                        self._app_version, last_seen)
        else:
            logger.info("[WhatsNew] no notes for %s (last seen %s); nothing "
                        "to show", self._app_version, last_seen)
        return notes

    @pyqtSlot(result=str)
    def currentWhatsNew(self) -> str:
        """The running release's own notes (Settings -> "What's new")."""
        return self._whats_new_notes(None)

    @pyqtSlot()
    def markWhatsNewSeen(self) -> None:
        """Record the running version once the operator dismisses the modal."""
        if self._app_config.get(whats_new.SEEN_KEY) == self._app_version:
            return
        self._app_config[whats_new.SEEN_KEY] = self._app_version
        self._save_app_config()

    @pyqtSlot()
    def loadSampleScan(self) -> None:
        """Load the bundled sample scan into the replay viewer (#314).

        Called from SampleScanOfferModal when the user accepts the offer
        the startup watchdog raised — never automatically, and never in a
        clinical build (the connector doesn't emit the offer there). The
        sample is never written anywhere, so real scan data is never
        polluted; once the user runs a scan, startCapture's fresh
        LiveScanSource retires it.

        Guarded so it can't clobber a source that got bound between the
        offer and the user's click.
        """
        if self._current_scan_source is not None:
            logger.info(
                "[Plot] sample scan request ignored — viewer already bound "
                "to %s", type(self._current_scan_source).__name__)
            return
        self._load_sample_scan(str(self._sample_scan_path()))

    def _load_sample_scan(self, csv_path: str) -> None:
        """Parse a scan-export CSV and bind it to the viewer as a DB-free
        PastScanSource. Fail-soft: a missing/unreadable/empty CSV logs a
        warning and leaves the viewer untouched (never raises — a bad
        sample file must not break boot). Split from the slot so unit tests
        can drive it with an arbitrary path.

        Every failure exit names the resolved path and distinguishes WHY.
        The three causes need different fixes — file absent is a packaging
        fault, unreadable is a permissions/IO fault, parsed-but-empty is a
        bad dataset — and the user-visible symptom is identical in all
        three (an empty viewer), so the log is the only place they can be
        told apart."""
        # Stat first: the loader below is fail-soft on a missing file
        # (`_load_corrected_csv_into` swallows OSError), which would
        # otherwise land a packaging fault in the generic empty-buffers
        # branch and read as a bad dataset.
        try:
            size = os.stat(csv_path).st_size
        except OSError as exc:
            logger.warning(
                "[Plot] sample scan unavailable — cannot read %s (%s)",
                csv_path, exc)
            return
        if size == 0:
            logger.warning(
                "[Plot] sample scan unavailable — file is empty (0 bytes): %s",
                csv_path)
            return
        try:
            buffers = load_csv_scan_buffers(
                csv_path, derive_side_average=self._derive_side_average())
        except Exception:
            logger.warning(
                "[Plot] sample scan load failed: %s", csv_path, exc_info=True)
            return
        if buffers_are_empty(buffers):
            logger.warning(
                "[Plot] sample scan unavailable — %s (%d bytes) parsed but "
                "held no usable samples; expected a per-cam scan-export CSV "
                "with bfi_l1..contrast_r8 columns", csv_path, size)
            return
        try:
            sample = PastScanSource(
                scan_db=None,
                session_id=-1,
                parent=self,
                preloaded_buffers=buffers,
                user_label="Sample scan",
                date_time="",
            )
        except Exception:
            logger.warning(
                "[Plot] sample scan source construction failed",
                exc_info=True)
            return
        self._set_current_scan_source(sample)
        n_samples = sum(b.n for b in sample.buffers.values())
        logger.info(
            "[Plot] loaded sample scan: buffers=%d samples=%d from %s",
            len(sample.buffers), n_samples, csv_path)

    @pyqtSlot(int, str)
    def loadPastScan(self, session_id: int, session_label: str) -> None:
        """Open the saved scan with the given unique DB session id and
        display it in the PlotViewer. The held live source is left
        intact so a subsequent showLiveSource() can return to it.

        session_label (the YYYYMMDD_HHMMSS_userLabel string used
        elsewhere in the UI) still names the scan's CSVs on disk and the
        log/signal payloads, but the DB session is resolved by id — a
        by-label lookup returns the newest session with that label, so
        duplicate labels silently loaded a different scan than the one
        selected in History (issue #254, same fix as the exports).

        Asynchronous load (issue #152): the bulk SQLite walk / CSV parse
        is multi-second for long scans (a ~70-min scan measured ~8.3M
        samples ≈ 20 s) and used to freeze the GUI thread. The heavy
        load now runs on a daemon worker thread; the finished buffers
        are marshalled back to the GUI thread via _pastScanBuffersReady,
        where the PastScanSource QObject is constructed and bound to the
        viewer. pastScanLoadFinished(label, ok) fires on completion
        either way so the History modal can clear its busy state."""
        if session_id < 0 or not session_label:
            logger.warning(
                "loadPastScan: invalid session_id %r / label %r",
                session_id, session_label,
            )
            self.pastScanLoadFinished.emit(session_label or "", False)
            return
        db_path = getattr(self._interface, "scan_db_path", None)
        if not db_path:
            logger.warning(
                "loadPastScan: scan_db_path unavailable on interface"
            )
            self.pastScanLoadFinished.emit(session_label, False)
            return
        self._audit.log("scan_viewed", {"label": session_label,
                                        "session_id": int(session_id)})
        # Per-cam corrected CSV ({scan_id}.csv, 82-col wide format)
        # is the only source of per-cam BFI/BVI/mean/contrast for
        # past replay — the DB's session_data only holds side-
        # aggregated corrected-frame placeholders. CsvSink writes
        # this CSV unconditionally for every scan, so it's reliably
        # available. Resolving the path is a cheap directory glob —
        # fine on the GUI thread (the modal already does it per
        # selection); the heavy parse happens on the worker.
        details = self.get_scan_details(
            session_label, session_id=int(session_id)) or {}
        corrected_csv = details.get("correctedPath") or None
        self._past_scan_load_seq += 1
        seq = self._past_scan_load_seq
        threading.Thread(
            target=self._load_past_scan_worker,
            args=(seq, int(session_id), session_label, str(db_path),
                  corrected_csv),
            name=f"past-scan-load-{seq}",
            daemon=True,
        ).start()

    def _load_past_scan_worker(
        self,
        seq: int,
        session_id: int,
        session_label: str,
        db_path: str,
        corrected_csv: Optional[str],
    ) -> None:
        """Worker thread: bulk-load a past scan's samples (the heavy,
        Qt-free part of loadPastScan). Opens its own ScanDatabase handle;
        results cross back to the GUI thread via _pastScanBuffersReady
        (cross-thread signal → queued delivery)."""
        try:
            from omotion.ScanDatabase import ScanDatabase
            from data_sources import load_past_scan_buffers
            db = ScanDatabase(db_path)
            try:
                session = db.get_session(session_id)
                if not session:
                    logger.warning(
                        "loadPastScan: no session found for id %d "
                        "(label %r)",
                        session_id, session_label,
                    )
                    self._pastScanBuffersReady.emit(
                        seq, session_label, -1, None, "", None, None
                    )
                    return
                # The camera config the scan was RUN with lives in
                # session_meta.sdk_flags (written by ScanDBSink). Thread it to
                # the GUI thread so PastScanSource lays its grid out from the
                # recorded config, not just the cameras that logged data
                # (issue #175 reopen). Same parse the History list uses.
                recorded_flags = _sdk_flags_from_session(session)
                # The viewer's "Viewing" badge (issue #245) names the scan with
                # the user label + date/time. Derive them from the SAME row the
                # History list renders (_session_to_row prefers subject_id over
                # the label suffix) so the badge can't disagree with the row the
                # user clicked. Best-effort: a parse failure just hides the
                # badge — it must never block the load.
                display_meta = None
                try:
                    row = self._session_to_row(session)
                    display_meta = {
                        "userLabel": row["userLabel"],
                        "dateTime": row["dateTime"],
                    }
                except Exception:
                    logger.warning(
                        "loadPastScan: could not derive badge meta for %r",
                        session_label, exc_info=True,
                    )
                buffers, _ = load_past_scan_buffers(
                    db, session_id, corrected_csv,
                    derive_side_average=self._derive_side_average(),
                )
                # Per-frame IMU averages for the movement shading (#783);
                # older SDKs and scans recorded without them have none.
                motion = _load_motion_frames(db, session_id)
                if motion:
                    display_meta = dict(display_meta or {})
                    display_meta["motionFrames"] = motion
            finally:
                db.close()
            # Detect which source actually populated per-cam BFI: if
            # any (side, cam_id != -1, bfi) buffer exists, the DB was
            # sufficient and the CSV fallback was skipped.
            db_had_per_cam = any(k[1] >= 0 and k[2] == "bfi" for k in buffers)
            source_tag = (
                "db" if db_had_per_cam
                else ("csv" if corrected_csv else "db-only-sentinel")
            )
            self._pastScanBuffersReady.emit(
                seq, session_label, session_id, buffers, source_tag,
                recorded_flags, display_meta,
            )
        except Exception:
            logger.exception("loadPastScan failed for label %r", session_label)
            self._pastScanBuffersReady.emit(
                seq, session_label, -1, None, "", None, None
            )

    @pyqtSlot(str, str)
    def _on_scan_outcome_warning(self, message: str, severity: str) -> None:
        """GUI thread: surface an interrupted/empty-scan toast. Errors are
        sticky (duration_ms=0) so a 'not saved' scan can't be missed."""
        duration = 0 if severity == "error" else 8000
        self.notify(message, severity, duration_ms=duration, tag="scan-outcome")

    def _on_past_scan_buffers_ready(
        self,
        seq: int,
        session_label: str,
        session_id: int,
        buffers,
        source_tag: str,
        recorded_flags=None,
        display_meta=None,
    ) -> None:
        """GUI thread: bind a worker-loaded past scan to the viewer.
        Results from a superseded request (user clicked another scan
        while this one was loading) are dropped."""
        if seq != self._past_scan_load_seq:
            logger.info(
                "loadPastScan: dropping stale result for %r "
                "(seq %d, latest %d)",
                session_label, seq, self._past_scan_load_seq,
            )
            return
        if buffers is None:
            self.errorOccurred.emit(
                f"Could not load scan '{session_label}' for plotting.\n"
                "See the app log for details."
            )
            self.pastScanLoadFinished.emit(session_label, False)
            return
        if buffers_are_empty(buffers):
            logger.info(
                "loadPastScan: %r contains no samples — not displaying",
                session_label,
            )
            self.errorOccurred.emit(
                f"Scan '{session_label}' contains no data.\n"
                "It was interrupted before any data could be recorded."
            )
            self.pastScanLoadFinished.emit(session_label, False)
            return
        try:
            dm = display_meta or {}
            past = PastScanSource(
                scan_db=None,
                session_id=session_id,
                parent=self,
                preloaded_buffers=buffers,
                recorded_flags=recorded_flags,
                user_label=dm.get("userLabel", ""),
                date_time=dm.get("dateTime", ""),
            )
            for side, frames in (dm.get("motionFrames") or {}).items():
                past.add_motion_frames(side, frames)
            self._set_current_scan_source(past)
            # Diagnostic — left in for now so we can spot regressions
            # in past-scan loading. Cheap (one log line per click).
            n_buffers = len(past.buffers)
            n_samples = sum(b.n for b in past.buffers.values())
            sample_keys = sorted(past.buffers.keys())[:8]
            # Grid masks are what the viewer actually lays out from; log them
            # next to the data shape so a config/data mismatch (issue #175) is
            # diagnosable from one line. flags=no means an older scan with no
            # stored sdk_flags (masks derived from data instead). -1 prints as
            # "unknown" (viewer falls back to the live selection).
            def _mstr(v):
                return f"0x{v & 0xFF:02X}" if v >= 0 else "unknown"
            logger.info(
                "[Plot] loaded past scan %r (session_id=%d) source=%s: "
                "buffers=%d samples=%d liveEdge=%.3f gridMasks=L%s/R%s "
                "clinical=%d flags=%s sample_keys=%s",
                session_label, session_id, source_tag,
                n_buffers, n_samples, past.liveEdge,
                _mstr(past.leftMask), _mstr(past.rightMask),
                past.clinicalMode,
                "yes" if recorded_flags else "no",
                sample_keys,
            )
            self.pastScanLoadFinished.emit(session_label, True)
        except Exception:
            logger.exception("loadPastScan failed for label %r", session_label)
            self.pastScanLoadFinished.emit(session_label, False)

    @staticmethod
    def _write_export_notes(csv_path: str, session: dict) -> str:
        """Write the scan's notes next to an exported CSV as
        ``<csv stem>_notes.txt`` (#644) — notes otherwise live only in
        scans.db and would not leave the machine with the CSV. Written
        even when the scan has no notes, so every export is a consistent
        pair. Returns the notes path; raises on a write failure."""
        notes_path = os.path.splitext(csv_path)[0] + "_notes.txt"
        with open(notes_path, "w", encoding="utf-8", newline="") as f:
            f.write(session.get("session_notes") or "")
        return notes_path

    @pyqtSlot(int, str)
    def exportScanCsv(self, session_id: int, output_path: str) -> None:
        """Export a scan's session_data to a corrected-format CSV, on a
        worker thread. Called from the History modal's "Export CSV"
        button after the user picks a save path; the result arrives via
        scanCsvExportFinished(ok, path) — materializing a long scan is
        multi-second and used to freeze the GUI for the duration.
        Resolves the scan by its unique DB id — a by-label lookup can
        silently pick a different session when labels collide (#254)."""
        if session_id < 0 or not output_path:
            self.scanCsvExportFinished.emit(False, output_path or "")
            return
        threading.Thread(
            target=self._export_scan_csv_worker,
            args=(int(session_id), output_path),
            name="scan-csv-export", daemon=True,
        ).start()

    def _export_scan_csv_worker(self, session_id: int,
                                output_path: str) -> None:
        ok = self._export_scan_csv_sync(session_id, output_path)
        self.scanCsvExportFinished.emit(ok, output_path)

    def _export_scan_csv_sync(self, session_id: int,
                              output_path: str) -> bool:
        """Worker body of exportScanCsv; unit tests call it directly."""
        try:
            from omotion.ScanDatabase import ScanDatabase
            from omotion.SessionPlayback import materialize_corrected_csv

            db_path = getattr(self._interface, "scan_db_path", None)
            if not db_path:
                self.errorOccurred.emit("No scan database available.")
                return False
            with ScanDatabase(db_path) as db:
                session = db.get_session(int(session_id))
            if not session:
                self.errorOccurred.emit(
                    f"No database session found for id {session_id}."
                )
                return False
            materialize_corrected_csv(
                str(db_path), int(session_id), output_path,
                include_quality=True,
            )
            self._write_export_notes(output_path, session)
            logger.info(
                "exportScanCsv: exported %r (sid=%d) → %s",
                session.get("session_label"), session_id, output_path,
            )
            return True
        except Exception as exc:
            logger.exception("exportScanCsv failed for sid %s", session_id)
            self.errorOccurred.emit(f"Export failed:\n{exc}")
            return False

    @pyqtSlot('QVariantList', str)
    def exportScansToFolder(self, session_ids, folder) -> None:
        """Export several scans, one CSV each, into ``folder`` — on a
        worker thread. Completion arrives via
        scansExportFinished(exported, skipped, folder); a big batch used
        to freeze the GUI for its whole materialize loop. Takes each
        label from the id-resolved DB session (ids are unique; labels
        can collide — #254). (Callers pre-filter interrupted scans,
        which can't be materialized.)"""
        session_ids = [int(x) for x in (session_ids or [])]
        if not session_ids or not folder:
            self.scansExportFinished.emit(0, 0, str(folder or ""))
            return
        self.notify(f"Exporting {len(session_ids)} scan(s)…", type_="info",
                    tag="scan-export")
        threading.Thread(
            target=self._export_scans_worker, args=(session_ids, str(folder)),
            name="scan-batch-export", daemon=True,
        ).start()

    def _export_scans_worker(self, session_ids, folder) -> None:
        result = self._export_scans_sync(session_ids, folder)
        self.scansExportFinished.emit(
            result["exported"], result["skipped"], folder)

    def _export_scans_sync(self, session_ids, folder) -> dict:
        """Worker body of exportScansToFolder. Writes
        ``<folder>/<label>_export.csv`` for every session id; opens the
        scan DB once for the whole batch. Missing or failing scans are
        counted as skipped and never raise. Returns
        ``{"exported": int, "skipped": int}``. Unit tests call it
        directly."""
        result = {"exported": 0, "skipped": 0}
        if not session_ids or not folder:
            return result
        try:
            from omotion.ScanDatabase import ScanDatabase
            from omotion.SessionPlayback import materialize_corrected_csv

            db_path = getattr(self._interface, "scan_db_path", None)
            if not db_path:
                self.errorOccurred.emit("No scan database available.")
                return result
            with ScanDatabase(db_path) as db:
                for sid in session_ids:
                    try:
                        sid = int(sid)
                        session = db.get_session(sid)
                        if not session:
                            result["skipped"] += 1
                            continue
                        label = session.get("session_label") or f"scan_{sid}"
                        out_path = os.path.join(
                            folder, f"{label}_export.csv")
                        materialize_corrected_csv(
                            str(db_path), sid, out_path,
                            include_quality=True,
                        )
                        self._write_export_notes(out_path, session)
                        result["exported"] += 1
                        logger.info(
                            "exportScansToFolder: exported %r (sid=%d) -> %s",
                            label, sid, out_path,
                        )
                    except Exception:
                        logger.exception(
                            "exportScansToFolder: failed for %r", sid)
                        result["skipped"] += 1
            return result
        except Exception as exc:
            logger.exception("exportScansToFolder failed")
            self.errorOccurred.emit(f"Export failed:\n{exc}")
            return result

    # ── Scan-end CSV auto-export (#598) ─────────────────────────────────
    def _auto_export_enabled(self) -> bool:
        """The Research-only Settings switch, re-checked at every scan end
        so a persisted autoExportCsv=true never exports on a clinical
        build (which has no switch to turn it off)."""
        return (self._app_config.get("autoExportCsv") is True
                and self._app_config.get("clinicalMode") is not True)

    def _maybe_auto_export_scan_csv(self, session_label: str):
        """Start the scan-end export when enabled. Returns the worker
        thread (None when nothing was started) so tests can join it."""
        if not session_label or not self._auto_export_enabled():
            return None
        out_path = os.path.join(self._data_root,
                                f"{session_label}_export.csv")
        t = threading.Thread(
            target=self._auto_export_scan_csv_worker,
            args=(session_label, out_path),
            name="scan-csv-auto-export", daemon=True,
        )
        t.start()
        return t

    def _auto_export_scan_csv_worker(self, session_label: str,
                                     out_path: str) -> None:
        ok, detail = self._auto_export_scan_csv_sync(session_label, out_path)
        if detail:
            self._autoExportFinishedSignal.emit(ok, detail)

    def _auto_export_scan_csv_sync(self, session_label: str,
                                   out_path: str) -> tuple[bool, str]:
        """Export the just-finished scan to ``out_path``. Returns
        ``(ok, detail)``: ``(True, path)`` on success, ``(False, reason)``
        on failure, ``(False, "")`` when there is nothing to export (an
        empty scan, whose session row ScanDBSink already deleted — the
        scan-outcome toast covers that case). Writes a ``.partial`` file
        and renames it, so an export cut short by an app exit never leaves
        a truncated CSV under the final name. Never raises."""
        tmp_path = out_path + ".partial"
        try:
            from omotion.ScanDatabase import ScanDatabase
            from omotion.SessionPlayback import materialize_corrected_csv

            db_path = getattr(self._interface, "scan_db_path", None)
            if not db_path:
                return False, "no scan database available"
            with ScanDatabase(db_path) as db:
                session = db.get_session_by_label(session_label)
            if not session:
                logger.info("Auto-export: no saved data for %r; skipped",
                            session_label)
                return False, ""
            os.makedirs(os.path.dirname(out_path), exist_ok=True)
            materialize_corrected_csv(
                str(db_path), int(session["id"]), tmp_path,
                include_quality=True,
            )
            os.replace(tmp_path, out_path)
            # Runs after _persist_scan_notes, so the notes (incl. the
            # scan-end footer) are already in the session row read above.
            self._write_export_notes(out_path, session)
            logger.info("Auto-export: %r (sid=%d) -> %s",
                        session_label, session["id"], out_path)
            return True, out_path
        except Exception as exc:
            logger.exception("Auto-export failed for %r", session_label)
            try:
                os.remove(tmp_path)
            except OSError:
                pass
            return False, str(exc) or type(exc).__name__

    def _on_auto_export_finished(self, ok: bool, detail: str) -> None:
        """GUI thread: toast the auto-export result."""
        if ok:
            self.notify(f"Scan CSV exported to {detail}", "success",
                        duration_ms=6000, tag="scan-auto-export")
        else:
            self.notify(f"Automatic CSV export failed: {detail}", "warning",
                        duration_ms=0, tag="scan-auto-export")

    # ── ScanHub upload (#795) ───────────────────────────────────────────
    # The protocol and the per-scan job live in utils/scanhub.py; this is
    # the gate, the token, the single worker and the QML state.
    SCANHUB_TOKEN_KEY = "scanhubToken"

    def _scanhub_token(self) -> str:
        """The personal access token, read from the settings table. Kept
        out of the app config on purpose: the config is dumped by the
        startup report, diffed into the audit log and handed to QML."""
        store = getattr(self, "_settings_store", None)
        if store is None:
            return ""
        value = store.load().get(self.SCANHUB_TOKEN_KEY)
        return value.strip() if isinstance(value, str) else ""

    @pyqtSlot(str)
    def setScanhubToken(self, token: str) -> None:
        """Save (or with '' forget) the ScanHub access token. Audited
        without the value."""
        store = getattr(self, "_settings_store", None)
        token = (token or "").strip()
        if store is None or not store.enabled:
            self.notify("Cannot save the ScanHub token: the settings store "
                        "is unavailable.", "warning", tag="scanhub")
            return
        if token:
            store.save({self.SCANHUB_TOKEN_KEY: token})
        else:
            store.delete([self.SCANHUB_TOKEN_KEY])
        self._audit.log("scanhub_token_changed", {"set": bool(token)})
        logger.info("ScanHub: access token %s", "saved" if token else "cleared")
        self.scanhubChanged.emit()

    def _scanhub_enabled(self) -> bool:
        """Auto-upload gate, re-checked at every scan end: engineering mode
        on, a Research build, the switch on and a token saved."""
        cfg = self._app_config
        return (cfg.get("engineeringMode") is True
                and cfg.get("clinicalMode") is not True
                and cfg.get("scanhubAutoUpload") is True
                and bool(self._scanhub_token()))

    def _scanhub_client(self):
        from utils import scanhub
        return scanhub.ScanhubClient(
            str(self._app_config.get("scanhubUploadUrl") or ""),
            self._scanhub_token(), scanhub.default_uploader(),
            str(self._app_config.get("scanhubCollection") or ""))

    def _scanhub_submit(self, labels, batch: bool) -> threading.Event:
        """Queue one job for the single ScanHub worker, a daemon thread
        started on first use (daemon so an upload in flight never holds up
        quitting; "Upload all scans" re-sends whatever it cut short).
        Each job ends in exactly one _scanhubUploadDoneSignal. Returns an
        Event set when the job is finished, for tests."""
        import queue
        if self._scanhub_queue is None:
            self._scanhub_queue = queue.Queue()
            threading.Thread(target=self._scanhub_worker_loop,
                             name="scanhub-upload", daemon=True).start()
        finished = threading.Event()
        self._scanhub_pending += 1
        self.scanhubChanged.emit()
        self._scanhub_queue.put((list(labels), batch, finished))
        return finished

    def _scanhub_worker_loop(self) -> None:
        while True:
            labels, batch, finished = self._scanhub_queue.get()
            try:
                self._scanhub_upload_worker(labels, batch)
            finally:
                finished.set()

    def _maybe_upload_scan_to_scanhub(self, session_label: str):
        """Queue the just-finished scan when the gate allows. Returns the
        job's Event (None when nothing was queued) so tests can wait."""
        if not session_label or not self._scanhub_enabled():
            return None
        return self._scanhub_submit([session_label], False)

    @pyqtSlot()
    def uploadAllScansToScanhub(self) -> None:
        """Settings → Engineering → ScanHub → "Upload all scans": every
        saved scan, oldest first. Files ScanHub already has cost one status
        call each, so a re-run only sends what is missing."""
        if self._app_config.get("clinicalMode") is True:
            return
        if not self._scanhub_token():
            self.notify("Save a ScanHub access token first.", "warning",
                        tag="scanhub")
            return
        db_path = getattr(self._interface, "scan_db_path", None)
        labels = []
        try:
            from omotion.ScanDatabase import ScanDatabase
            if db_path:
                with ScanDatabase(db_path) as db:
                    labels = [s.get("session_label") for s in db.iter_sessions()
                              if s.get("session_label")]
        except Exception:
            logger.exception("ScanHub: could not list the saved scans")
        if not labels:
            self.notify("No saved scans to upload.", "info", tag="scanhub")
            return
        self.notify(f"Uploading {len(labels)} scan(s) to ScanHub…", "info",
                    tag="scanhub")
        self._scanhub_submit(labels, True)

    def _scanhub_upload_worker(self, labels, batch: bool) -> None:
        """Worker body: upload each scan, report each (single) or a summary
        (batch) through _scanhubUploadDoneSignal. Never raises."""
        from utils import scanhub
        staging = os.path.join(self._data_root, "scanhub-staging")
        done = failed = 0
        last_url, last_msg = "", ""
        client = None
        try:
            client = self._scanhub_client()
            client.check_access()
            for label in labels:
                up = scanhub.upload_scan(
                    client, session_label=label,
                    export_csv=lambda out, _l=label:
                        self._auto_export_scan_csv_sync(_l, out),
                    data_dir=self._data_root, staging_dir=staging,
                    viewer_url=str(self._app_config.get("scanhubViewerUrl") or ""),
                    log_path=self.appLogPath())
                r = up.result
                if up.ok:
                    done += 1
                    last_url = up.url or last_url
                    last_msg = (f"{label}: {r.sent_files} sent, "
                                f"{r.skipped_files} already on ScanHub")
                    logger.info("ScanHub: uploaded %s (%d sent, %d already "
                                "there, %d bytes) -> %s", label, r.sent_files,
                                r.skipped_files, r.sent_bytes, up.url)
                else:
                    failed += 1
                    last_msg = f"{label}: " + (up.error or "; ".join(r.failures[:3]))
                    logger.warning("ScanHub: upload of %s failed: %s", label,
                                   up.error or r.failures)
                if not batch:
                    self._scanhubUploadDoneSignal.emit(
                        label, up.ok, up.url, last_msg)
            if batch:
                ok = failed == 0
                msg = (f"ScanHub: {done} scan(s) uploaded"
                       + (f", {failed} failed (last: {last_msg})" if failed else ""))
                self._scanhubUploadDoneSignal.emit("", ok, last_url, msg)
        except Exception as exc:
            logger.warning("ScanHub upload failed", exc_info=True)
            self._scanhubUploadDoneSignal.emit(
                "" if batch else labels[0], False, "", str(exc) or type(exc).__name__)
        finally:
            if client is not None:
                client.close()

    def _on_scanhub_upload_done(self, label: str, ok: bool, url: str,
                                message: str) -> None:
        """GUI thread: update the ScanHub state and toast the result."""
        self._scanhub_pending = max(0, self._scanhub_pending - 1)
        if url:
            self._scanhub_last_url = url
        self._scanhub_status = message
        self.scanhubChanged.emit()
        if ok:
            text = (f"Uploaded to ScanHub: {url}" if label and url
                    else message)
            self.notify(text, "success", duration_ms=8000, tag="scanhub")
        else:
            self.notify(f"ScanHub upload failed: {message}", "warning",
                        duration_ms=0, tag="scanhub")

    @pyqtSlot(str, result=int)
    @pyqtSlot(str, str, result=int)
    @pyqtSlot(str, str, int, result=int)
    @pyqtSlot(str, str, int, bool, result=int)
    @pyqtSlot(str, str, int, bool, str, result=int)
    def notify(self, text: str, type_: str = "info", duration_ms: int = 4000,
               dismissible: bool = True, tag: str = "") -> int:
        """Fire a toast notification. Reachable from QML as MotionInterface.notify(...)
        and from any Python code holding the connector instance.

        Args:
            text: message shown in the toast
            type_: one of "info", "success", "warning", "error"
            duration_ms: auto-dismiss after N ms; 0 = sticky until user dismisses
            dismissible: whether to show the ✕ close button
            tag: optional stable identifier. If non-empty, calling notify with the
                same tag again replaces the existing toast (no duplicate stacking),
                and dismissNotification(tag) can later target it.

        Returns:
            The integer id assigned to this notification. Pass to
            dismissNotification(id) to dismiss it later.
        """
        if type_ not in ("info", "success", "warning", "error"):
            logger.warning(f"notify: unknown type '{type_}', falling back to 'info'")
            type_ = "info"
        nid = next(self._notification_ids)
        if type_ in ("warning", "error"):
            self._note_message(type_, text)
        # Every toast the user sees leaves a log line — field debug bundles
        # must let us reconstruct the notification stack (issue #489).
        logger.info(
            "Toast #%d [%s] tag=%r duration_ms=%d: %s",
            nid, type_, tag, int(duration_ms), text,
        )
        self.notificationRequested.emit({
            "id": nid,
            "tag": str(tag),
            "text": text,
            "type": type_,
            "durationMs": int(duration_ms),
            "dismissible": bool(dismissible),
        })
        return nid

    @pyqtSlot(int)
    @pyqtSlot(str)
    def dismissNotification(self, value):
        """Dismiss a single notification by id (int) or tag (str). Animated.

        Safe to call with an id/tag that no longer exists — it's a no-op.
        """
        if isinstance(value, bool):
            # bool is a subclass of int in Python; reject explicitly to avoid
            # surprising callers who pass True/False expecting different semantics.
            logger.warning("dismissNotification: bool is not a valid id/tag")
            return
        if isinstance(value, int):
            logger.info("Toast dismiss requested: #%d", value)
            self.notificationDismissByIdRequested.emit(value)
        else:
            logger.info("Toast dismiss requested: tag=%r", str(value))
            self.notificationDismissByTagRequested.emit(str(value))

    @pyqtSlot()
    def dismissAllNotifications(self):
        """Dismiss every active toast. Animated."""
        logger.info("Toast dismiss-all requested")
        self.notificationDismissAllRequested.emit()

    def generate_user_label(self) -> str:
        suffix = "".join(random.choices(string.ascii_uppercase + string.digits, k=6))
        return f"ow{suffix}"

    def _apply_alt_camera_settings(self, left_mask: int, right_mask: int):
        """Write the Engineering-mode alternative camera settings (#446).

        Runs just before every scan start and every preflight
        signal-quality check (via _sync_alt_scan_settings, #510), after
        the scan flow's configure/trigger-config steps — so the writes
        land on configured, idle cameras and are re-asserted every run (a
        camera power-cycle between scans silently reverts registers to
        firmware defaults; OW_CAMERA_SET_CONFIG skips already-configured
        cameras, so nothing else rewrites them mid-session).

        Camera registers persist until the camera loses power, so turning
        the toggle OFF must actively restore the firmware defaults: the
        persisted ``altCameraSettingsDirty`` flag makes the first scan
        after disabling write the firmware values back once (redundant but
        harmless if the cameras were really power-cycled meanwhile).

        Fail-soft throughout: a failed write logs and the scan proceeds —
        this is an engineering lever, not a scan gate.
        """
        enabled = self._app_config.get("altCameraSettingsEnabled") is True
        dirty = self._app_config.get("altCameraSettingsDirty") is True
        if not enabled and not dirty:
            return

        if enabled:
            settings, reason = camera_settings_from_config(
                self._app_config.get("altCameraExposureUs"),
                self._app_config.get("altCameraGains"),
            )
            if settings is None:
                logger.warning(
                    "Alternative camera settings enabled but invalid (%s); "
                    "NOT writing camera registers for this scan", reason
                )
                return
            label = "alternative"
        else:
            settings = FW_DEFAULT_CAMERA_SETTINGS
            label = "firmware-default restore"

        t0 = time.monotonic()
        failures = []
        wrote_any = False
        for side, mask, connected in (
            ("left", left_mask, self._leftSensorConnected),
            ("right", right_mask, self._rightSensorConnected),
        ):
            if not connected or not mask:
                continue
            sensor = getattr(self._interface, side, None)
            if sensor is None:
                continue
            wrote_any = True
            failures.extend(
                f"{side} {f}"
                for f in apply_camera_settings(sensor, mask, settings)
            )
        logger.info(
            "Camera settings (%s): exposure %d rows (%g us), gains %s -> "
            "left=0x%02X right=0x%02X in %.0f ms",
            label, settings.exposure_rows, settings.exposure_us,
            list(settings.gains), left_mask, right_mask,
            (time.monotonic() - t0) * 1000.0,
        )
        if failures:
            logger.warning(
                "Camera settings: %d register write(s) failed: %s",
                len(failures), "; ".join(failures),
            )

        # Dirty bookkeeping, persisted so an app restart can't strand stale
        # registers. Enabled + wrote → registers differ from firmware
        # defaults. Restore pass with zero failures → clean (a module that
        # wasn't connected lost camera power with its USB, which reset its
        # registers anyway); any failure keeps dirty so the next scan
        # retries the restore.
        if enabled and wrote_any:
            new_dirty = True
        elif not enabled and not failures:
            new_dirty = False
        else:
            new_dirty = dirty
        if new_dirty != dirty:
            self._app_config["altCameraSettingsDirty"] = new_dirty
            self._save_app_config()

    def _apply_alt_laser_pulse_width(self, trigger_data: dict) -> dict:
        """Engineering override: alternative laser pulse width (#449).

        Replaces ``LaserPulseWidthUsec`` in the resolved trigger config
        just before it is pushed to the console — every push, while
        enabled. Experiments only. The safety FPGAs' PULSE_WIDTH_UL
        ceiling is raised to cover the whole width range at scan start
        while this is enabled (#483, ``_apply_alt_safety_pulse_width_ul``),
        so nobody edits the laser-safety config by hand for it any more.

        Unlike the camera-register overrides there is no restore path:
        the scan flow re-resolves the full trigger config from the SDK
        defaults on every push, so disabling the toggle is sufficient.

        Fail-closed on a plain clinical build (#43/#234 pattern): a
        hand-edited config key must never change laser emission for a
        clinical user; the UI to enable this only exists behind the
        engineering unlock anyway.
        """
        if self._app_config.get("altLaserPulseWidthEnabled") is not True:
            return trigger_data
        if (self._app_config.get("clinicalMode", False)
                and not self._app_config.get("engineeringMode", False)):
            logger.warning(
                "altLaserPulseWidthEnabled is set but this is a clinical "
                "build without engineering mode — ignoring the override"
            )
            return trigger_data
        width, reason = laser_pulse_width_from_config(
            self._app_config.get("altLaserPulseWidthUsec")
        )
        if width is None:
            logger.warning(
                "Alternative laser pulse width enabled but invalid (%s); "
                "keeping the resolved trigger config", reason
            )
            return trigger_data
        old = trigger_data.get("LaserPulseWidthUsec")
        trigger_data = dict(trigger_data)
        trigger_data["LaserPulseWidthUsec"] = width
        # WARNING on purpose — an active laser-emission override must be
        # unmissable in any log this scan appears in.
        logger.warning(
            "ALT LASER PULSE WIDTH ACTIVE (experiments only): %s -> %d µs "
            "(safety PULSE_WIDTH_UL ceiling %d µs while enabled)",
            old, width, ALT_PULSE_WIDTH_SAFETY_CEILING_US,
        )
        return trigger_data

    def _apply_alt_ta_pulse_width(self):
        """Write the TA driver FPGA's pulse_width register (#449).

        This register — not the trigger config — shapes the optical
        pulse: the TA driver edge-detects the console's laser trigger and
        times the drive itself (driver_control.v), which is why
        LaserPulseWidthUsec alone changed nothing on the bench
        (2026-08-10: 500/700/1100 µs gates → identical means). The
        setTrigger override stays purely so the console's echoed config
        records the commanded width alongside the scan.

        Same persistence shape as the camera registers: the TA FPGA holds
        the value until console power-off or the next apply_laser_power
        (console connect re-applies laser_params.json), so disabling the
        toggle restores the laser_params baseline once via the persisted
        ``altLaserPulseWidthDirty`` flag. Runs before every scan start
        and preflight signal-quality check (#510), with the trigger off.
        Fail-soft: a failed write logs and the scan proceeds; a failed
        restore keeps the dirty flag for retry.
        """
        enabled = self._app_config.get("altLaserPulseWidthEnabled") is True
        dirty = self._app_config.get("altLaserPulseWidthDirty") is True
        if not enabled and not dirty:
            return
        if (self._app_config.get("clinicalMode", False)
                and not self._app_config.get("engineeringMode", False)):
            return  # same fail-closed gate as the trigger override
        console = getattr(self._interface, "console", None)
        if console is None:
            return

        if enabled:
            width, reason = laser_pulse_width_from_config(
                self._app_config.get("altLaserPulseWidthUsec"))
            if width is None:
                logger.warning(
                    "Alternative laser pulse width enabled but invalid "
                    "(%s); NOT writing TA_PULSE_WIDTH for this scan", reason
                )
                return
            write_kwargs, ticks = ta_pulse_width_write(width)
            label = f"{width} µs = {ticks} ticks (alternative)"
        else:
            write_kwargs, ticks = ta_pulse_width_write(None)
            label = (f"{ticks * TA_PULSE_TICK_US:.1f} µs = {ticks} ticks "
                     f"(laser_params baseline restore)")

        try:
            ok = console.write_i2c_packet(**write_kwargs) is not False
        except Exception as e:
            logger.warning("TA_PULSE_WIDTH write raised: %s", e)
            ok = False
        if ok:
            # WARNING on purpose — this changes actual laser emission.
            logger.warning("TA_PULSE_WIDTH WRITTEN: %s", label)
        else:
            logger.warning(
                "TA_PULSE_WIDTH write FAILED (%s); laser drive keeps its "
                "previous pulse width", label,
            )

        new_dirty = dirty
        if enabled and ok:
            new_dirty = True
        elif not enabled and ok:
            new_dirty = False
        if new_dirty != dirty:
            self._app_config["altLaserPulseWidthDirty"] = new_dirty
            self._save_app_config()

    def _apply_alt_safety_pulse_width_ul(self) -> bool:
        """Raise / restore the safety FPGAs' pulse-width ceiling (#483).

        The Safety EE / OPT FPGAs trip and LATCH the laser (E-202, console
        power-cycle to clear) when the actual pulse exceeds their
        PULSE_WIDTH_UL — 1000 µs stock, ~550 µs on a WI-15-calibrated
        console — so an alternative pulse width above that cannot be
        written safely without raising the ceiling first. While the
        toggle is on this writes ALT_PULSE_WIDTH_SAFETY_CEILING_US
        (2200 µs, the dropdown max) to both registers before every scan
        start and preflight signal-quality check (#510); on the first
        run after the toggle is turned off it restores the unit's
        baseline once — the flash user-config value when the console has
        one, else the laser_params.json stock — via the persisted
        ``altLaserSafetyCeilingDirty`` flag. Runs with the trigger off.

        Returns False only when a write this scan needed actually failed
        (the caller then skips widening the TA pulse); gated no-ops
        return True. Never writes while ``forceLaserFail`` is armed: that
        test stages EE_PULSE_WIDTH_UL = 0 through apply_laser_power, and a
        raise OR a restore here would neutralize it (the sdk#252 bug
        class) — the dirty flag is carried until the flag is cleared.
        Same clinical fail-closed gate as the TA write.
        """
        enabled = self._app_config.get("altLaserPulseWidthEnabled") is True
        dirty = self._app_config.get("altLaserSafetyCeilingDirty") is True
        if not enabled and not dirty:
            return True
        if (self._app_config.get("clinicalMode", False)
                and not self._app_config.get("engineeringMode", False)):
            return True  # same fail-closed gate as the trigger override
        console = getattr(self._interface, "console", None)
        if console is None:
            return True
        if self._force_laser_fail:
            logger.warning(
                "forceLaserFail is armed; leaving the safety PULSE_WIDTH_UL "
                "registers alone (%s deferred)",
                "ceiling raise" if enabled else "ceiling restore",
            )
            return True

        if enabled:
            writes = safety_pulse_width_ul_writes(
                ALT_PULSE_WIDTH_SAFETY_CEILING_US)
        else:
            user_cfg = None
            try:
                cfg_obj = console.read_config()
                json_data = getattr(cfg_obj, "json_data", None)
                if isinstance(json_data, dict):
                    user_cfg = json_data
            except Exception as e:
                logger.warning(
                    "Could not read the console user config before the "
                    "safety PULSE_WIDTH_UL restore (%s); restoring the "
                    "laser_params baseline", e,
                )
            writes = safety_pulse_width_ul_writes(None, user_config=user_cfg)

        failures = []
        wrote_any = False
        for name, write_kwargs, ticks, source in writes:
            label = (f"{name} {ticks * SAFETY_PULSE_TICK_US:.0f} µs = "
                     f"{ticks} ticks ({source})")
            try:
                ok = console.write_i2c_packet(**write_kwargs) is not False
            except Exception as e:
                logger.warning("%s write raised: %s", name, e)
                ok = False
            if ok:
                wrote_any = True
                # WARNING on purpose — this moves a laser-safety limit.
                logger.warning("SAFETY PULSE_WIDTH_UL WRITTEN: %s", label)
            else:
                failures.append(label)
                logger.warning(
                    "SAFETY PULSE_WIDTH_UL write FAILED (%s); the register "
                    "keeps its previous limit", label,
                )

        new_dirty = dirty
        if enabled and wrote_any:
            new_dirty = True
        elif not enabled and not failures:
            new_dirty = False
        if new_dirty != dirty:
            self._app_config["altLaserSafetyCeilingDirty"] = new_dirty
            self._save_app_config()
        return not failures

    def _apply_alt_laser_pulse_width_registers(self):
        """Orchestration for the alt-pulse-width register pair, run before
        every scan start and preflight signal-quality check (#510).

        Order matters because the safety FPGAs act on the actual pulse:
        raise the ceiling BEFORE widening the TA pulse, and narrow the
        pulse BEFORE lowering the ceiling. If raising the ceiling fails,
        the TA override is skipped for this scan — the laser keeps its
        previous width rather than pulsing wider than the interlock
        allows and latching the console.
        """
        if self._app_config.get("altLaserPulseWidthEnabled") is True:
            if not self._apply_alt_safety_pulse_width_ul():
                logger.warning(
                    "NOT writing TA_PULSE_WIDTH this scan: the safety "
                    "PULSE_WIDTH_UL ceiling could not be raised, so a wider "
                    "pulse would latch the laser-safety interlock (E-202)"
                )
                return
            self._apply_alt_ta_pulse_width()
        else:
            self._apply_alt_ta_pulse_width()
            self._apply_alt_safety_pulse_width_ul()

    def _sync_alt_scan_settings(self, left_mask: int, right_mask: int):
        """Bring the hardware in line with the Engineering-mode alternative
        settings toggles — the ONE place those registers are written (#510).

        "Sync", not "apply": each sub-step is apply-or-restore-or-no-op.
        Toggle on → write the alternative values; toggle freshly off
        (persisted dirty flag) → write the firmware/baseline values back
        once; off and clean → no hardware I/O at all, three config reads
        and out.

        Called immediately before each capture start AND before each
        preflight signal-quality check, so the preflight evaluates
        contact under exactly the registers the scan it gates will run
        with. Issue #510: the alt writes used to live only in
        startCapture, so after an app restart (console connect restores
        the ~500 µs laser_params baseline) a 20 µs alt pulse passed the
        preflight at full baseline light, then failed live CQ the moment
        the scan applied the ~3 µs optical pulse. The restore-on-disable
        dirty paths ride along for the same reason: the first preflight
        after a toggle is turned off already runs at the restored
        baseline.
        """
        # #446: write exposure + per-camera analog gain via the SDK, every
        # time — or restore firmware defaults on the first run after the
        # toggle was turned off. No-op when disabled and clean.
        self._apply_alt_camera_settings(left_mask, right_mask)

        # #449: the TA driver FPGA times the optical pulse itself, so the
        # alternative pulse width must be written to its pulse_width
        # register — the setTrigger gate override alone is record-keeping.
        # #483: bracketed by the safety FPGAs' PULSE_WIDTH_UL ceiling —
        # raised before the pulse is widened, restored after it's narrowed.
        self._apply_alt_laser_pulse_width_registers()

    # --- CONSOLE COMMUNICATION METHODS ---
    @pyqtSlot()
    def queryConsoleInfo(self):
        """Fetch and emit device information."""
        try:
            fw_version = self._interface.console.get_version()
            logger.info(f"Version: {fw_version}")
            hw_id = self._interface.console.get_hardware_id()
            device_id = base58.b58encode(bytes.fromhex(hw_id)).decode()
            self.consoleDeviceInfoReceived.emit(fw_version, device_id)
            logger.info(
                f"Console Device Info - Firmware: {fw_version}, Device ID: {device_id}"
            )
        except Exception as e:
            logger.error(f"Error querying device info: {e}")

    @pyqtSlot(str, int, int, int, bool, result=bool)
    def startCapture(
        self,
        subject_id: str,
        duration_sec: int,
        left_camera_mask: int,
        right_camera_mask: int,
        disable_laser: bool,
    ) -> bool:
        """Start capture asynchronously; returns True if kicked off."""
        logger.info(
            f"startCapture(subject_id={subject_id}, dur={duration_sec}s, "
            f"left_mask=0x{left_camera_mask:02X}, right_mask=0x{right_camera_mask:02X}, "
            f"disable_laser={disable_laser})"
        )

        # Issue #352: a disconnected side's mask must be recorded as 0x00
        # ("None"), not the UI's pending selection — the SDK persists the
        # ScanRequest masks verbatim into session_meta.sdk_flags, which
        # History and the replay grid trust (#175), so an ungated mask shows
        # a phantom config and empty panes for hardware that was never
        # there. The UI keeps the pending selection (it applies if the
        # sensor is plugged in before scanning; zeroing it would regress the
        # #127 preserve-across-power-cycle behavior), so the gate lives
        # here — mirroring runContactQualityCheck and calibration/test.
        left_camera_mask = (
            int(left_camera_mask) if self._leftSensorConnected else 0x00
        )
        right_camera_mask = (
            int(right_camera_mask) if self._rightSensorConnected else 0x00
        )

        if duration_sec <= 0:
            logger.warning("duration_sec was %s, clamping to 3600", duration_sec)
            duration_sec = 3600

        if self._capture_running or self._capture_thread is not None:
            self.captureLog.emit("Capture already running.")
            return False

        if self._safetyFailure:
            self.captureLog.emit(
                "Scan cannot start: laser safety system is tripped. Clear the safety interlock first."
            )
            return False

        err = self._ensure_idle() or self._warmup_hold_error()
        if err is not None:
            logger.warning("startCapture refused: %s", err)
            self.captureLog.emit(err)
            return False

        try:
            os.makedirs(self._data_root, exist_ok=True)
        except Exception as e:
            self.captureLog.emit(f"Failed to create data dir: {e}")
            return False

        # Backstop for the Start-button check (checkStorageForScan): space
        # can run out between the click and here (clinical pre-scan check).
        if not self.checkStorageForScan():
            return False

        self._capture_stop = threading.Event()
        # Each new scan starts with a fresh notes buffer
        self._scan_notes = ""
        self._scan_notes_session_label = ""
        self.scanNotesChanged.emit()
        self._capture_running = True
        self._capture_start_time = time.time()
        self._audit.log("scan_started", {
            "label": subject_id,
            "left_mask": int(left_camera_mask),
            "right_mask": int(right_camera_mask),
        })
        # Per-scan monotonic zero for plot timestamps. sample.timestamp_s comes
        # from each sensor's firmware clock, which resets on sensor reboot — so
        # after a mid-scan unplug/replug, the two sides' clocks diverge and the
        # QML plot's shared `latestTimestamp` prunes the lagging side to empty.
        plot_t0 = time.monotonic()
        self._plot_t0 = plot_t0  # scan-start anchor (NOT the sample t axis —
        # samples carry SDK-normalized timestamps, t=0 at the first frame,
        # which arrives seconds after this line; see issue #284)
        # Real-time plot viewer: construct a fresh LiveScanSource for this scan
        # and install it on the connector. Phase 1 has no QML consumer yet —
        # the sinks (added in subsequent tasks) accumulate samples here in
        # parallel with the legacy Qt signal emissions.
        # Pass the scan DB path so the live source can lazily load older
        # samples from the DB tail when the user pans before the in-memory
        # ring-trim window (>30 min into a long scan). None-safe: if the
        # interface has no scan_db_path the source stays in-memory-only.
        # In-memory cache size before ring-trim → DB tail. Default 30 min
        # (1800 s × 40 Hz). Shrink liveCacheMaxSeconds in app_config to
        # exercise the DB lazy-load quickly (e.g. 60 → eviction after 1 min).
        _live_cache_sec = self._app_config.get("liveCacheMaxSeconds", 1800)
        _live_cache_samples = max(2, int(float(_live_cache_sec) * 40))
        # BVI display low-pass (#228, #552): the compiled cutoff, gated by
        # the research-only Settings switch (see _bvi_lpf_cutoff_hz).
        # Applied at live ingest only; scans.db / CSVs / replay stay raw.
        _bvi_lpf_cutoff = self._bvi_lpf_cutoff_hz()
        logger.info("BVI display low-pass: %s",
                    self._describe_bvi_lpf(_bvi_lpf_cutoff))
        live_source = LiveScanSource(
            plot_t0=plot_t0,
            parent=self,
            scan_db_path=getattr(self._interface, "scan_db_path", None),
            cache_max_samples=_live_cache_samples,
            bvi_lpf_cutoff_hz=_bvi_lpf_cutoff,
            derive_side_average=self._derive_side_average(),
        )
        # Track the live source separately so the user can navigate
        # to a past scan and return; emit so QML rebinds the
        # PlotToolbar's "Back to live" visibility. The previous scan's
        # live source is retired below — release() is idempotent, so it
        # doesn't matter if _set_current_scan_source already retired it
        # as the outgoing current source.
        prev_live = self._live_scan_source
        self._live_scan_source = live_source
        if prev_live is None:
            self.liveSourceAvailableChanged.emit()
        self._set_current_scan_source(live_source)
        self._retire_scan_source(prev_live)
        self._capture_left_path = ""
        self._capture_right_path = ""

        # Camera dropout watchdog state — fresh per scan.
        self._camera_last_seen = {}
        self._camera_last_temp = {}
        self._camera_dropped = set()
        # Never-started detection (issue #585): which cameras this scan
        # expects, and when the scan was first seen streaming.
        self._capture_camera_masks = {
            "left": int(left_camera_mask), "right": int(right_camera_mask)}
        self._camera_streaming_since = None
        self._scan_abort_notified = False
        self._scan_abort_code = None
        self._scan_abort_reason = ""
        self._capture_subject_id = subject_id
        # Snapshot the devices participating in THIS scan for the mid-scan
        # disconnect abort (issue #387): the console always participates;
        # a sensor participates only when its gated camera mask is non-zero.
        self._capture_active_sides = (
            {"console"}
            | ({"left"} if left_camera_mask else set())
            | ({"right"} if right_camera_mask else set())
        )
        self._storage_next_check_mono = 0.0
        self._storage_warned = False
        self._dropout_timer.start()

        # Device serials and firmware for the notes footer (#759), read now:
        # a mid-scan disconnect clears both caches before the scan
        # completes. None marks a sensor that isn't connected.
        connected = {"console": True, "left": self._leftSensorConnected,
                     "right": self._rightSensorConnected}
        scan_serials = {d: self._device_serials.get(d, "") if on else None
                        for d, on in connected.items()}
        scan_firmware = {d: self._firmware_versions.get(d, "") if on else None
                         for d, on in connected.items()}
        try:
            scan_sdk_version = self._interface.get_sdk_version()
        except Exception:
            scan_sdk_version = ""

        # NaN-gap tracker — fresh per scan (same lifecycle as the watchdog).
        # Bound to a local so the completion closure and the sink provably
        # share THIS scan's tracker even if the attribute is reset elsewhere.
        nan_gap_tracker = NanGapTracker()
        self._nan_gap_tracker = nan_gap_tracker

        # Interrupted-scan outcome tracker — bound to a local so the
        # completion closure and the sink list provably share THIS scan's
        # instance (same pattern as nan_gap_tracker above).
        outcome_sink = _ScanOutcomeSink()

        # Reset the trigger-ON clock so _scan_elapsed_str starts from zero.
        self._trigger_clock_reset()

        # _CompletionSink calls this from its on_complete() method once the
        # ScanRunner finishes.
        def _on_pipeline_complete(meta):
            """Fires from _CompletionSink.on_complete() at the end of the scan."""
            # Determine whether the user requested a stop (cancellation).
            canceled = self._capture_stop.is_set()

            if canceled:
                self.captureLog.emit("Scan stopped.")
            else:
                self.captureLog.emit("Capture session complete.")

            # Trigger-ON duration sourced from _TriggerStateSink so notes
            # report the actual laser-on time, not wall-clock (which includes
            # pre-scan setup + post-scan USB drain). Falls back to wall-clock
            # if the sink never saw a TriggerStateEvent (e.g. cancel before
            # trigger fired).
            if self._trigger_on_mono is not None:
                # No OFF event and no disconnect-close reached us before
                # completion — close here as a last resort, knowing the
                # measurement now includes scan-teardown time.
                logger.warning(
                    "Scan completed with the trigger clock still open "
                    "(no TriggerStateEvent OFF received); duration may "
                    "include teardown time."
                )
                self._trigger_clock_close()
            trigger_elapsed = self._trigger_cumulative_s
            if trigger_elapsed > 0:
                elapsed = trigger_elapsed
            else:
                elapsed = time.time() - self._capture_start_time
            hours = int(elapsed // 3600)
            minutes = int((elapsed % 3600) // 60)
            seconds = int(elapsed % 60)
            duration_str = f"{hours:02d}:{minutes:02d}:{seconds:02d}"
            status = "stopped" if canceled else "completed"
            logger.info(
                "=== Full scan ended: %s — duration %s ===", status, duration_str
            )
            duration_line = f"\n---\nScan {status} — duration: {duration_str}"
            # Masks as gated above: a side without a sensor reads 00.
            identity_lines = _scan_identity_note_lines(
                scan_serials, scan_firmware, left_camera_mask,
                right_camera_mask, app_version=self._app_version,
                sdk_version=scan_sdk_version)
            self._scan_notes = (self._scan_notes.strip() + duration_line
                                + identity_lines)
            # Data-gap footer: aggregate ranges where any camera went >1 s
            # without a finite BFI/BVI sample (sustained NaN-fill/dropout).
            # Empty string when the scan was clean. Fail-soft like the rest
            # of this handler — a tracker bug must never block notes
            # persistence.
            try:
                gap_line = gap_note_line(nan_gap_tracker)
                if gap_line:
                    logger.warning("Scan data gaps detected: %s", gap_line.strip())
                    self._scan_notes += gap_line
            except Exception:
                logger.exception("NaN-gap footer computation failed")
            self.scanNotesChanged.emit()

            # Persist notes to the scan DB session ScanDBSink created at
            # scan start (label = scan_id_subject_id). Later edits via the
            # Notes modal update the same row through the scanNotes setter.
            scan_id = getattr(meta, "scan_id", "") if meta else ""
            session_label = f"{scan_id}_{subject_id}" if scan_id else ""
            self._scan_notes_session_label = session_label
            # Stamp the actual trigger-ON duration (same value as the notes
            # line above) so History shows the real scan time, not the pipeline
            # wall-clock session_end - session_start (issue #335).
            notes_saved = self._persist_scan_notes(
                session_label, actual_duration_sec=elapsed)

            # Research auto-export (#598): same file as History → Export
            # CSV, on its own thread so the scan-done flow isn't held up
            # by a multi-second materialize.
            self._maybe_auto_export_scan_csv(session_label)
            # Engineering mode: send the scan to ScanHub (#795), after the
            # auto-export so both read the same saved session.
            self._maybe_upload_scan_to_scanhub(session_label)

            # Interrupted-scan outcome. An interrupted scan loses its open
            # interval; one that ends before any interval closes saves
            # nothing. Surface a toast; ScanDBSink deletes the empty session
            # row and the History viewer guards against loading it.
            try:
                outcome = classify_scan_outcome(
                    final_frames=outcome_sink.final_frames,
                    terminal_dark_missing=outcome_sink.terminal_dark_missing,
                    canceled=canceled,
                    disable_laser=disable_laser,
                )
                if outcome.severity:
                    logger.warning(
                        "Scan outcome: %s — %s", outcome.kind, outcome.message
                    )
                    self._scanOutcomeWarningSignal.emit(
                        outcome.message, outcome.severity
                    )
            except Exception:
                logger.exception("scan-outcome classification failed")

            # The pipeline writes its own output; there is no .raw→.csv
            # post-processing step, so captureFinished carries empty paths.
            self._capture_left_path = ""
            self._capture_right_path = ""
            self._capture_running = False
            self._safety_cancel_scheduled = False
            self._capture_thread = None
            try:
                _outcome = outcome
            except Exception:
                _outcome = None  # classification raised above
            try:
                _dur = (time.time() - self._capture_start_time
                        if self._capture_start_time else None)
            except Exception:
                _dur = None
            # Termination cause + data verdict (issue #535): a fault-aborted
            # scan is recorded as "aborted" with its error code, never as an
            # operator stop.
            self._log_scan_ended_audit(
                subject_id, session_label, _dur, _outcome, canceled,
            )
            self.captureFinished.emit(True, "", "", "")
            # Open the notes modal now, UNLESS a critical-error modal is on
            # screen (e.g. an E-304 device-disconnect abort raised it seconds
            # ago): defer the open until the error is dismissed so the error
            # modal stays on top and doesn't lose focus to the notes field
            # behind it (issue #387). Not for a scan that saved no data:
            # ScanDBSink deleted its empty session, so there is nowhere to
            # store a note (issue #725).
            if notes_saved:
                self._emit_or_defer_scan_notes()

        # Issue #43: telemetry CSVs are engineering diagnostics — clinical
        # users must not get them. Default False (fail closed). Raw
        # histogram CSVs are research data (#234): allowed whenever the
        # build is not clinical (clinicalMode false) or engineeringMode is
        # unlocked — never on a plain clinical build.
        engineering_mode = self._app_config.get("engineeringMode", False)
        raw_csv_allowed = (
            not self._app_config.get("clinicalMode", False)
            or engineering_mode
        )

        # Contact-quality config for the live monitor sink below (issue
        # #364). Nothing in Settings writes these keys today, so the only
        # way to hit a bad value is a hand-edited config — but a malformed
        # one (wrong type, a null/non-numeric element, a null scalar) must
        # degrade to the shipped defaults rather than raise on the clinical
        # scan path, before the SDK's own non-critical/safe-consume
        # protections for this sink ever get a chance to apply.
        try:
            _cq_thresholds = CQThresholds.from_sequences(
                self._app_config.get("cq_dark_threshold_per_camera")
                or [_CQ_DEFAULT_DARK_THRESHOLD_DN] * 8,
                self._app_config.get("cq_light_threshold_per_camera")
                or [_CQ_DEFAULT_LIGHT_THRESHOLD_DN] * 8,
            )
        except Exception as exc:
            logger.warning(
                "Invalid cq_dark_threshold_per_camera / "
                "cq_light_threshold_per_camera config (%s); falling back "
                "to default CQ thresholds", exc,
            )
            _cq_thresholds = CQThresholds.from_sequences(
                [_CQ_DEFAULT_DARK_THRESHOLD_DN] * 8,
                [_CQ_DEFAULT_LIGHT_THRESHOLD_DN] * 8,
            )

        def _cq_int_or(key, default):
            """int(app_config[key]) with a fallback for a missing/null
            config key (value is None — cfg.get(key, default) only
            substitutes default when the key is *absent*, not when it's
            present as JSON null) and for a present-but-malformed one
            (non-numeric string, wrong type) alike. Checking `is not None`
            rather than `value or default` also means an explicit 0
            converts to 0, not default — ContactQualityMonitor's own
            max(1, int(...)) clamp is what turns a deliberate 0 into "no
            debounce", not this fallback.
            """
            value = self._app_config.get(key)
            if value is None:
                return default
            try:
                return int(value)
            except (TypeError, ValueError):
                logger.warning(
                    "Invalid %s config value %r; using default %s",
                    key, value, default,
                )
                return default

        _cq_rolling_window = _cq_int_or(
            "cq_rolling_avg_window", _CQ_DEFAULT_ROLLING_WINDOW)
        # Asymmetric debounce (#364): RAISE the warning fast, CLEAR it slow.
        _cq_light_activate = _cq_int_or(
            "cq_live_activate_frames", _CQ_DEFAULT_LIVE_ACTIVATE_FRAMES)
        _cq_light_clear = _cq_int_or(
            "cq_live_clear_frames", _CQ_DEFAULT_LIVE_CLEAR_FRAMES)

        # Engineering-mode alternative camera + laser settings (#446/#449),
        # shared with the preflight signal-quality check (#510).
        self._sync_alt_scan_settings(left_camera_mask, right_camera_mask)

        # Per-scan IMU CSV (#779): same mode gate as the raw CSVs (#234/#43),
        # re-checked here so a stale writeImuCsv=true never writes on a plain
        # clinical build. Only passed when the installed SDK knows the field
        # (sdk#357), so an older SDK still starts the scan without it.
        imu_csv_kwargs = {}
        if raw_csv_allowed and self._write_imu_csv:
            if _SCAN_REQUEST_HAS_IMU_CSV:
                imu_csv_kwargs["write_imu_csv"] = True
            else:
                logger.warning(
                    "Save IMU CSV is on but the installed SDK has no "
                    "ScanRequest.write_imu_csv; no IMU CSV for this scan"
                )

        # Per-frame IMU averages (#783) are recorded on every scan, every build:
        # the SDK writes them to scans.db, and the movement shading reads
        # them live (the sink below) and on replay. Whether they are drawn
        # is a display setting (motionShadingEnabled, research or clinical
        # with the engineering unlock), so the switch can change mid-scan.
        imu_motion_on = _SCAN_REQUEST_HAS_IMU_MOTION
        if imu_motion_on:
            imu_csv_kwargs["imu_motion"] = True

        req = ScanRequest(
            **imu_csv_kwargs,
            subject_id=subject_id,
            duration_sec=duration_sec,
            left_camera_mask=left_camera_mask,
            right_camera_mask=right_camera_mask,
            disable_laser=disable_laser,
            reduced_mode=self._app_config.get("clinicalMode", False),
            # Corrected CSV is opt-in now that per-cam BFI/BVI lands in
            # the scan DB (the new viewer + past replay read from there).
            # Default False to skip the redundant {scan_id}.csv; flip
            # writeCorrectedCsv:true in app_config to keep exporting it.
            # The SDK still forces it on if no DB is configured.
            write_corrected_csv=self._app_config.get("writeCorrectedCsv", False),
            # Issue #43 (regression): the SDK defaults write_telemetry_csv
            # to True, so the per-scan {scan_id}_{subject}_telemetry.csv
            # must be explicitly gated on engineeringMode here. The original
            # gate was dropped in the sink-refactor follow-up (93c2feb).
            # #471 made it additionally opt-in: the persisted toggle is
            # re-checked at scan start alongside the mode flag, so a stale
            # writeTelemetryCsv=true never writes on a plain clinical build.
            write_telemetry_csv=engineering_mode and self._write_telemetry_csv,
            # Raw CSV duration forwarded to the pipeline's Tee("raw") gate
            # via raw_save_max_duration_s. None means unbounded (write entire
            # scan); 0 omits raw tee entirely. The persisted writeRawCsv
            # toggle is additionally gated on the mode flags (#234: research
            # users get raw CSVs) so a Clinical build never writes raw CSVs
            # even if a prior research/engineering session left the toggle
            # on (#43 invariant).
            raw_save_max_duration_s=(
                self._raw_csv_duration_sec
                if (raw_csv_allowed and self._write_raw_csv) else 0
            ),
            # Live contact quality (issues #364, #589): the SDK judges it in
            # the pipeline, raises/clears the live warning through the
            # ContactQualityTransitionSink below, and records the warning
            # in each per-camera row's quality flags in scans.db.
            contact_quality=CQSettings(
                thresholds=_cq_thresholds,
                rolling_window=_cq_rolling_window,
                light_activate_debounce=_cq_light_activate,
                light_clear_debounce=_cq_light_clear,
            ),
            sinks=[
                _LivePlotSink(connector=self, plot_t0=plot_t0, live_source=live_source,
                              nan_gap_tracker=nan_gap_tracker),
                _TriggerStateSink(connector=self),
                outcome_sink,
                _CompletionSink(connector=self, on_complete_cb=_on_pipeline_complete),
                # Live mid-scan contact-quality warnings (issue #364). This
                # is the sink that was never written when the app's
                # callbacks were ported to sink classes in 2026-05 — the
                # QML modal and both Qt signals have been waiting for it
                # since. Not `critical`: a contact fault must never abort a
                # clinical scan in progress.
                ContactQualityTransitionSink(on_transition=self._on_cq_transition),
            ] + ([_ImuMotionSink(live_source)] if imu_motion_on else []),
            # Async backstop (#213): if the worker aborts after start_scan
            # returned True (e.g. a critical sink dies because the scan DB
            # became unwritable past the preflight), it can't ride the return
            # value. Fires on the worker thread, so just hop to the main thread
            # via a queued signal — see _on_scan_worker_failed.
            on_error=lambda exc: self.scanWorkerFailedDuringCapture.emit(str(exc)),
        )

        started = self._interface.start_scan(req)
        if started:
            logger.info(
                "=== Full scan started: subject=%s duration=%ss "
                "left=0x%02X right=0x%02X laser=%s ===",
                subject_id, duration_sec, left_camera_mask, right_camera_mask,
                "off" if disable_laser else "on",
            )
            if self._sensor_debug_logging:
                # DEBUG_FLAG_USB_PRINTF is set, so this scan carries an
                # elevated camera-dropout risk on firmware without
                # sensor-fw#115: the firmware's queue-full diagnostic is
                # transmitted over COMM, and if the host stops draining COMM
                # that send busy-waits the firmware main loop, starving the
                # 25 ms camera DMA re-arm. Logged at WARNING so a scan taken
                # in this state is identifiable after the fact.
                logger.warning(
                    "Scan started with sensor debug logging ENABLED "
                    "(DEBUG_FLAG_USB_PRINTF) — elevated camera-dropout risk; "
                    "not recommended for clinical acquisition"
                )
            # Bind the live source's DB tail to THIS scan's session row by its
            # exact label (set synchronously inside start_scan), so a later
            # pan-into-past resolves the right session instead of guessing the
            # newest one.
            label = getattr(self._scan_workflow, "current_scan_label", None)
            if label:
                live_source.set_scan_label(label)
        if not started:
            self._capture_running = False
            # Unbind the viewer. The orphaned LiveScanSource itself stays
            # held as _live_scan_source (it is NOT freed by dropping the
            # current-source reference — it's parented to the connector)
            # until the next startCapture retires it.
            self._set_current_scan_source(None)
            # start_scan refuses for two reasons: a prior worker still alive,
            # or a pre-flight failure (e.g. the scan DB couldn't be opened, in
            # which case the scan is aborted before the laser fires so its data
            # isn't silently lost). last_scan_error carries the specific reason
            # when it's the latter.
            reason = getattr(self._scan_workflow, "last_scan_error", None)
            # Log at WARNING so this is visible in the run log file —
            # captureLog signal goes through QML console.log which is
            # filtered out by default.
            if reason:
                logger.warning("startCapture aborted: %s", reason)
                self.captureLog.emit(f"Scan aborted: {reason}")
                self.errorOccurred.emit(reason)
                self._raise_critical("E-301", detail=reason)
            else:
                logger.warning(
                    "startCapture aborted: SDK refused to spawn a new scan "
                    "(usually a previous worker thread that didn't exit cleanly)."
                )
                self.captureLog.emit("Capture already running.")
                self._raise_critical("E-302")
        return bool(started)

    def _on_safety_trip_during_capture(self):
        """Called on main thread when safety tripped while scan was running: show message and cancel scan in 5 s."""
        if not self._capture_running or self._safety_cancel_scheduled:
            return
        self._safety_cancel_scheduled = True
        self.captureLog.emit(
            "Laser safety system tripped. Scan will be cancelled in 5 seconds."
        )
        self._note_scan_abort(
            "E-202",
            f"laser safety system tripped mid-scan "
            f"(scan elapsed {self._scan_elapsed_str()})",
        )
        self._raise_critical("E-202")
        QTimer.singleShot(5000, self.stopCapture)

    def _surface_safety_trip(self, fault_detail: str) -> None:
        """Raise the blocking modal for a laser-safety FPGA trip (#431).

        Called once per trip, on the transition into ``safetyFailure``. A
        trip during a scan goes through ``_on_safety_trip_during_capture``
        (E-202, which also cancels the scan); a trip at any other time —
        idle, preflight signal-quality check, test/calibrate — raises E-203.
        Before #431 that second case showed only the persistent toast, which
        an operator can miss.
        """
        if self._capture_running:
            if not self._safety_cancel_scheduled:
                self.safetyTripDuringCaptureRequested.emit()
        else:
            self._raise_critical("E-203", detail=fault_detail)

    @pyqtSlot(str)
    def _on_scan_worker_failed(self, detail: str):
        """Main-thread handler for an async scan-worker abort (#213).

        The SDK worker invokes ScanRequest.on_error after start_scan already
        returned True — typically a critical sink (ScanDBSink) dying because
        the scan DB became unwritable in the race window past the synchronous
        preflight. Surface E-301 and tear the capture down so the app doesn't
        sit 'capturing' forever with a dead worker.
        """
        if not self._capture_running:
            return  # already torn down (e.g. user cancelled first)
        logger.warning("scan worker aborted mid-capture: %s", detail)
        self.captureLog.emit(f"Scan aborted: {detail}")
        self._note_scan_abort("E-301", detail)
        self._raise_critical("E-301", detail=detail)
        # Tear down: stop the dropout watchdog and cancel the (dead) scan, then
        # clear running state and unblock QML, mirroring the completion path.
        self.stopCapture()
        self._capture_running = False
        self._safety_cancel_scheduled = False
        self._set_current_scan_source(None)
        # The pipeline never completed, so _on_pipeline_complete — which
        # records scan_ended for every other ending — will not run for this
        # scan: record the abort here or the audit trail carries a
        # scan_started with no end (issue #535). No double-log risk: when the
        # runner does reach the completion sink (mid-scan exception, or the
        # critical-sink rollback) it does so synchronously on the worker
        # BEFORE on_error fires, and that handler clears _capture_running,
        # which the guard at the top of this slot honours.
        try:
            _dur = (time.time() - self._capture_start_time
                    if self._capture_start_time else None)
        except Exception:
            _dur = None
        self._log_scan_ended_audit(
            self._capture_subject_id, "", _dur, None, True,
        )
        self.captureFinished.emit(False, detail, "", "")

    @pyqtSlot(result=QVariant)
    def tec_status(self, snap=None):
        if snap is None:
            snap = self._interface.console.telemetry.get_snapshot()
        if snap is None or not snap.read_ok:
            return False

        from omotion.console_telemetry_conversions import (
            tec_thermistor_voltage_to_celsius,
            tec_current_to_amps,
            tec_voltage_to_volts,
        )

        self._tec_voltage = round(
            tec_thermistor_voltage_to_celsius(snap.tec_v_raw), 2
        )
        self._tec_temp = round(
            tec_thermistor_voltage_to_celsius(snap.tec_set_raw), 2
        )
        self._tec_monC = round(tec_current_to_amps(snap.tec_curr_raw), 3)
        self._tec_monV = round(tec_voltage_to_volts(snap.tec_volt_raw), 3)
        self._tec_good = bool(snap.tec_good)

        self.tecStatusChanged.emit()
        return True

    @pyqtSlot(result=QVariant)
    def pdu_mon(self, snap=None):
        if snap is None:
            snap = self._interface.console.telemetry.get_snapshot()
        if snap is None or not snap.read_ok or not snap.pdu_raws:
            return {"ok": False, "error": "no data"}

        self._pdu_raws = list(snap.pdu_raws)
        self._pdu_vals = list(snap.pdu_volts)
        self.pduMonChanged.emit()

        return {
            "ok": True,
            "adc0": {"raws": self._pdu_raws[:8], "vals": self._pdu_vals[:8]},
            "adc1": {"raws": self._pdu_raws[8:], "vals": self._pdu_vals[8:]},
        }

    @pyqtSlot()
    def readSafetyStatus(self, snap=None):
        if snap is None:
            snap = self._interface.console.telemetry.get_snapshot()
        if snap is None:
            logger.warning("readSafetyStatus: no telemetry snapshot yet")
            return
        try:
            # If the safety interlock chip didn't respond on this poll,
            # ``safety_ok`` is the dataclass default ``True`` — not a
            # verified clear signal. Earlier #107 fix tripped on the
            # first unresponsive poll, but #119 showed that a single
            # missed I2C read can be a transient during a USB
            # disconnect cascade rather than a real chip fault. Require
            # a streak (~3 s at 1 Hz) before firing; still well under
            # the time a user takes to reach Check.
            #
            # **GRACE PERIOD**: During the first 5 seconds after console
            # connection (power-on or reconnect), allow transient
            # unresponsiveness without triggering a safety failure. This
            # prevents spurious warnings during rapid power cycles where
            # the safety chip may not respond immediately while hardware
            # initializes. After the grace period, any unresponsiveness
            # is treated as a persistent fault.
            #
            # Backward compat: snapshots from older SDK builds without
            # ``safety_known`` keep the existing (less safe) behavior
            # of trusting the default ``True``.
            self._safety_unknown_streak, should_fire_unknown = (
                _safety_unknown_streak_decision(snap, self._safety_unknown_streak)
            )
            if not getattr(snap, "safety_known", True):
                # Grace period: suppress all trips during first 5 s after connect
                if self._console_connected_at is not None:
                    time_since_connect = time.monotonic() - self._console_connected_at
                    if time_since_connect < 5.0:
                        logger.debug(
                            f"readSafetyStatus: safety chip unresponsive "
                            f"{time_since_connect:.1f}s after connect (within grace period)"
                        )
                        return
                # After grace period: require streak before firing
                if not should_fire_unknown:
                    return  # transient miss; wait for streak to confirm
                if not self._safetyFailure:
                    fault_detail = (
                        "safety interlock chip unresponsive — cannot "
                        "verify laser safety state"
                    )
                    logger.error(f"Laser safety failure: {fault_detail}")
                    self.safetyFailure = True
                    self._fire_safety_notification(fault_detail)
                    self._raise_critical("E-201", detail=fault_detail)
                    self.stopTrigger()
                    self._laserOn = False
                    self.laserStateChanged.emit()
                    if self._capture_running and not self._safety_cancel_scheduled:
                        self.safetyTripDuringCaptureRequested.emit()
                return
            if snap.safety_ok:
                if self._safetyFailure:
                    self.safetyFailure = False
                self._maybe_finish_console_power_cycle()
            else:
                if not self._safetyFailure and self._is_expected_post_flash_latch(
                        snap.safety_se, snap.safety_so):
                    # #767: the latch our own console flash causes. Same
                    # shutdown, but ask for the power cycle instead of
                    # alarming the operator with E-203 / "contact support".
                    logger.warning(
                        "Safety interlock latched after console firmware "
                        "update (safety_se=0x%02X safety_so=0x%02X); waiting "
                        "for a power cycle", snap.safety_se, snap.safety_so)
                    self.safetyFailure = True
                    self.stopTrigger()
                    self._laserOn = False
                    self.laserStateChanged.emit()
                    # Mid-flash the console row is still showing progress;
                    # _flash_device asks for the power cycle when it ends.
                    if getattr(self, "_firmware_update_in_progress", None) != "console":
                        self._notify_console_power_cycle()
                elif not self._safetyFailure:
                    # Decode which safety bits tripped so the engineering-
                    # mode toast (and the log) can name them. The SDK
                    # owns the bit→label mapping in ConsoleTelemetry.
                    from omotion.ConsoleTelemetry import _decode_safety_faults
                    se_faults = _decode_safety_faults(snap.safety_se)
                    so_faults = _decode_safety_faults(snap.safety_so)
                    fault_detail = (
                        f"safety_se=0x{snap.safety_se:02X} "
                        f"({', '.join(se_faults) or 'no faults'}); "
                        f"safety_so=0x{snap.safety_so:02X} "
                        f"({', '.join(so_faults) or 'no faults'})"
                    )
                    logger.error(f"Laser safety failure: {fault_detail}")
                    self.safetyFailure = True
                    self._fire_safety_notification(fault_detail)
                    self.stopTrigger()
                    # laserStateChanged is the notify signal for the
                    # zero-arg laserOn pyqtProperty — set the underlying
                    # state and emit() without args so QML re-reads the
                    # property. Previous form passed `False` and PyQt
                    # raised "signal has 0 arguments but 1 provided",
                    # which surfaced via the dev-mode safety toast.
                    self._laserOn = False
                    self.laserStateChanged.emit()
                    self._surface_safety_trip(fault_detail)
        except Exception as e:
            logger.error(f"readSafetyStatus failed: {e}")
            self.safetyFailure = True
            self._fire_safety_notification(f"telemetry exception: {e}")
            if self._capture_running and not self._safety_cancel_scheduled:
                self.safetyTripDuringCaptureRequested.emit()

    @pyqtSlot(str, int, int, int, int, int, result=QVariant)
    def i2cReadBytes(
        self,
        target: str,
        mux_idx: int,
        channel: int,
        i2c_addr: int,
        offset: int,
        data_len: int,
    ):
        """Send i2c read to device"""
        try:
            if target == "console":
                fpga_data, fpga_data_len = (
                    self._interface.console.read_i2c_packet(
                        mux_index=mux_idx,
                        channel=channel,
                        device_addr=i2c_addr,
                        reg_addr=offset,
                        read_len=data_len,
                    )
                )
                if fpga_data is None or fpga_data_len == 0:
                    logger.error("readI2CBytes failed (I2C read error)")
                    return []
                else:
                    return list(fpga_data[:fpga_data_len])

            elif target in ("left", "right"):
                logger.error("I2C Read Not Implemented")
                return []
        except Exception as e:
            logger.error(f"Error sending i2c read command: {e}")
            return []

    @pyqtSlot(int)
    def setRGBState(self, state):
        """Set the RGB state using integer values."""
        try:
            valid_states = [0, 1, 2, 3]
            if state not in valid_states:
                logger.error(f"Invalid RGB state value: {state}")
                return
            if self._interface.console.set_rgb_led(state) == state:
                logger.info(f"RGB state set to: {state}")
            else:
                logger.error(f"Failed to set RGB state to: {state}")
        except Exception as e:
            logger.error(f"Error setting RGB state: {e}")

    @pyqtSlot()
    def queryRGBState(self):
        """Fetch and emit RGB state."""
        try:
            state = self._interface.console.get_rgb_led()
            state_text = {0: "Off", 1: "IND1", 2: "IND2", 3: "IND3"}.get(
                state, "Unknown"
            )

            logger.info(f"RGB State: {state_text}")
            self.rgbStateReceived.emit(state, state_text)  # Emit both values
        except Exception as e:
            logger.error(f"Error querying RGB state: {e}")

    @pyqtSlot(result=QVariant)
    def queryTriggerConfig(self):
        trigger_setting = self._interface.console.get_trigger_json()
        if trigger_setting:
            if isinstance(trigger_setting, str):
                updateTrigger = json.loads(trigger_setting)
            else:
                updateTrigger = trigger_setting
            if updateTrigger["TriggerStatus"] == 2:
                self._trigger_state = "ON"
                self.triggerStateChanged.emit()
                return trigger_setting or {}

        self._trigger_state = "OFF"
        self.triggerStateChanged.emit()

        return trigger_setting or {}

    @pyqtSlot(str, result=bool)
    def setTrigger(self, triggerjson):  # Lock auto-released at function exit
        try:
            json_trigger_data = json.loads(triggerjson)

            # Resolve to (interface default ⊕ override). QML callers
            # only need to specify the fields they want to change
            # (typically just ``TriggerStatus``); absent fields fall
            # through to the SDK's resolved default rather than being
            # sent as missing keys.
            json_trigger_data = self._interface.resolve_trigger_config(
                json_trigger_data
            )

            # Engineering override (#446 family): alternative laser pulse
            # width, applied to every trigger push while enabled. (The
            # dark-frame skip needs no counterpart here — it lives in the
            # interface's default_trigger_config (main.py, #449), so the
            # resolve above already carries it.)
            json_trigger_data = self._apply_alt_laser_pulse_width(
                json_trigger_data
            )

            trigger_setting = self._interface.console.set_trigger_json(
                data=json_trigger_data
            )
            if trigger_setting:
                logger.info(f"Trigger Setting: {trigger_setting}")
                return True
            else:
                logger.error("Failed to set trigger setting.")
                return False

        except json.JSONDecodeError as e:
            logger.error(f"Failed to parse JSON data: {e}")
            return False

        except AttributeError as e:
            logger.error(f"Invalid interface or method: {e}")
            return False

        except Exception as e:
            logger.error(f"Unexpected error while setting trigger: {e}")
            return False

    @pyqtSlot(result=bool)
    def startTrigger(self):
        success = self._interface.console.start_trigger()
        if success:
            self._trigger_state = "ON"
            self.triggerStateChanged.emit()
            logger.info("Trigger started successfully.")
        return success

    @pyqtSlot()
    def stopTrigger(self):
        self._interface.console.stop_trigger()
        self._trigger_state = "OFF"
        self.triggerStateChanged.emit()
        logger.info("Trigger stopped.")

    @pyqtSlot(result=int)
    def getFsyncCount(self):
        """Get the Fsync count from the console."""
        try:
            fsync_count = self._interface.console.get_fsync_pulsecount()
            logger.info(f"Fsync Count: {fsync_count}")
            return fsync_count
        except Exception as e:
            logger.error(f"Error getting Fsync count: {e}")
            return -1

    @pyqtSlot(result=int)
    def getLsyncCount(self):
        """Get the Lsync count from the console."""
        try:
            lsync_count = self._interface.console.get_lsync_pulsecount()
            logger.debug(f"Lsync Count: {lsync_count}")
            return lsync_count
        except Exception as e:
            logger.error(f"Error getting Lsync count: {e}")
            return -1

    def set_laser_power_from_config(self, interface):
        # Laser-power config now lives in the SDK (omotion.laser): it bundles
        # the FPGA register map + the laser param set and writes them over I2C.
        # force_fault honors the forceLaserFail app flag (loads the
        # safety-trip param set to exercise the interlock).
        return interface.apply_laser_power(force_fault=self._force_laser_fail)

    def apply_tec_trip_from_config(self, interface) -> TecTripOutcome:
        """Push the configured TEC over-temp trip (tecTripTempC, °C) into the
        console user config. Read-modify-write touching only the TEC_TRIP key
        (calibration + OPT_*/EE_* preserved), serialized under _console_mutex.
        Today this connect-time push is the only holder of that mutex (so it is
        not yet load-bearing); a future concurrent console-config writer must
        take the same mutex for the read+write pair to stay atomic.

        Non-fatal: a bad config value or a device read/write failure is logged
        at ERROR and the device keeps its existing trip — never blocks scanning
        and never writes 0 (which would disable the firmware over-temp trip)."""
        temp_c = self._app_config.get("tecTripTempC", 40)
        self._console_mutex.lock()
        try:
            outcome = ensure_tec_trip(interface.console, temp_c)
        finally:
            self._console_mutex.unlock()

        if outcome is TecTripOutcome.WROTE:
            logger.info(f"Console TEC_TRIP set to {temp_c} °C")
        elif outcome is TecTripOutcome.UNCHANGED:
            logger.info(f"Console TEC_TRIP already {temp_c} °C, skipping write")
        elif outcome is TecTripOutcome.SKIPPED_INVALID:
            logger.error(
                f"Invalid tecTripTempC={temp_c!r}; leaving console over-temp "
                f"trip untouched (expected a number in "
                f"{TEC_TRIP_MIN_C}-{TEC_TRIP_MAX_C} °C)"
            )
        else:  # TecTripOutcome.FAILED
            logger.error(f"Failed to apply TEC_TRIP={temp_c} °C to console")
        return outcome

    # ------------------------------------------------------------------
    # Contact-quality quick-check
    # ------------------------------------------------------------------
    @staticmethod
    def _camera_label(side: str, cam_id: int) -> str:
        prefix = "L" if side == "left" else "R"
        return f"{prefix}{int(cam_id) + 1}"

    @staticmethod
    def _warning_text(type_key: str) -> str:
        # no_signal (#731): the camera delivered no usable frames, so there
        # is no reading to judge contact by. Worded as a data problem —
        # re-seating a sensor cannot fix it.
        return {
            "ambient_light": "Ambient light detected",
            "poor_contact": "Poor sensor contact",
            "no_signal": "No data from camera",
        }.get(type_key, type_key)

    @staticmethod
    def _threshold_for(thresholds, cam_id: int, default_value: float) -> float:
        if isinstance(thresholds, (list, tuple)) and 0 <= int(cam_id) < len(thresholds):
            try:
                return float(thresholds[int(cam_id)])
            except Exception:
                return float(default_value)
        return float(default_value)

    def _ensure_idle(self) -> str | None:
        """Gate for pipeline-starting slots (capture / configure / check)."""
        # Issue #303: the connect-time bring-up runs async for a few
        # seconds after the handles report READY. A capture/CQ/configure
        # started inside that window collides with it: on a sensor,
        # "Failed to program FPGA" and a camera wedged until power-cycle;
        # on the console, a scan before the laser registers are loaded.
        # The UI start gate polls isPipelineIdle and defers past this.
        if self.deviceInitBusy:
            return ("The system is still initializing — wait a few seconds "
                    "and try again")
        if self._cq_quick_running:
            return "Contact-quality check already in progress"
        if self._warmup.running:
            return "Warm-up in progress"
        if self._capture_running or self._capture_thread is not None:
            return "Scan already running"
        if self._config_running:
            return "Camera configuration already in progress"
        workflow = getattr(self, "_scan_workflow", None)
        if workflow is not None and getattr(workflow, "running", False):
            return "Scan already running"
        if workflow is not None and getattr(workflow, "config_running", False):
            return "Camera configuration already in progress"
        return None

    @pyqtSlot(result=bool)
    def isPipelineIdle(self) -> bool:
        """QML probe: True when a pipeline-starting slot called right now
        would not be refused by _ensure_idle. The pre-scan CQ check's SDK
        worker keeps unwinding for ~2 s after results are displayed, so a
        fast Start Scan click used to be refused synchronously and silently
        — BloodFlow's scan-start gate polls this instead of firing blind."""
        return self._ensure_idle() is None

    @pyqtSlot(result=bool)
    def isConfigInFlight(self) -> bool:
        """QML probe: True while a camera-sensor configuration (FPGA
        flash) is in flight or still draining after a cancel. Unlike the
        other _ensure_idle busy states (a few seconds at most), a config
        holds the pipeline for ~50 s — BloodFlow's start gate (issue #283)
        stretches its wait deadline to flash timescale while this is True
        instead of erroring out at the short deadline."""
        if self._config_running:
            return True
        workflow = getattr(self, "_scan_workflow", None)
        return bool(workflow is not None and getattr(workflow, "config_running", False))

    # ──────────────────────────────────────────────────────────────────
    @pyqtSlot(int, int)
    def runContactQualityCheck(self, left_camera_mask: int, right_camera_mask: int):
        """Run the contact-quality check via the SDK's ContactQualityWorkflow.

        Delegates to interface.contact_quality_workflow.check(), which runs
        a short scan internally and returns a ContactQualityResult with
        per-camera BFI statistics. The SDK call is synchronous/blocking, so
        we run it in a background thread and marshal results back via a
        private signal.

        left_camera_mask / right_camera_mask: the *configured scan* mask
        (bloodFlow.leftMask/rightMask — cameras the user actually selected,
        with any camera set to "None" cleared). Only these cameras are
        evaluated; a camera excluded from the scan must not be required to
        pass contact quality. Still AND-gated on sensor-connected state
        below, matching the pre-existing safety check.
        """
        err = self._ensure_idle() or self._warmup_hold_error()
        if err is not None:
            self.contactQualityCheckFinished.emit(False, err, [])
            return

        cfg = self._app_config or {}
        duration_s = float(cfg.get("cq_check_duration_sec", 1.0))
        dark_thresholds = list(
            cfg.get("cq_dark_threshold_per_camera") or [_CQ_DEFAULT_DARK_THRESHOLD_DN] * 8
        )
        light_thresholds = list(
            cfg.get("cq_light_threshold_per_camera") or [_CQ_DEFAULT_LIGHT_THRESHOLD_DN] * 8
        )
        rolling_window = int(cfg.get("cq_rolling_avg_window", _CQ_DEFAULT_ROLLING_WINDOW))

        if not (self._leftSensorConnected or self._rightSensorConnected):
            self.contactQualityCheckFinished.emit(False, "No sensors connected", [])
            return

        self._cq_quick_running = True
        self.contactQualityScanInProgress.emit(True)
        self.contactQualityCheckStarted.emit(int(round(duration_s + 3)))

        left_mask = int(left_camera_mask) if self._leftSensorConnected else 0x00
        right_mask = int(right_camera_mask) if self._rightSensorConnected else 0x00

        # #510: the preflight must run under the same registers the scan it
        # gates will use — apply (or restore) the Engineering-mode
        # alternative camera + laser settings before the check scan, exactly
        # as startCapture does. Synchronous on this thread, before the SDK
        # worker spawns, mirroring the scan-start call.
        self._sync_alt_scan_settings(left_mask, right_mask)

        self._cq_t0 = time.monotonic()
        logger.info(
            "=== Contact-quality check started: duration=%.1fs "
            "left=0x%02X right=0x%02X ===",
            duration_s, left_mask, right_mask,
        )

        self._cq_orientation = None
        orientation_sides = [
            side for side, mask in (("left", left_mask), ("right", right_mask))
            if mask
        ]

        def _worker():
            # Headset orientation (#809) first, while no scan is streaming.
            # Never allowed to fail the check: any problem reads "unknown".
            self._cq_orientation = self._read_headset_orientation(
                orientation_sides)
            try:
                result = self._interface.contact_quality_workflow.check(
                    duration_sec=duration_s,
                    rolling_window=rolling_window,
                    dark_threshold_per_camera=dark_thresholds,
                    light_threshold_per_camera=light_thresholds,
                    left_camera_mask=left_mask,
                    right_camera_mask=right_mask,
                )
                self._cq_result_signal.emit(result)
            except Exception as exc:
                logger.exception("CQ workflow check raised: %s", exc)
                self._cq_result_signal.emit(None)

        t = threading.Thread(target=_worker, daemon=True, name="CQWorkflow-check")
        t.start()

    def _read_headset_orientation(self, sides):
        """Worker thread: read each listed sensor's accelerometer and judge
        the headset orientation (#809). Returns an OrientationResult, or None
        when nothing could be judged at all."""
        try:
            accel = {}
            for side in sides:
                sensor = getattr(self._interface, side, None)
                accel[side] = (
                    headset_orientation.read_mean_accel_g(sensor)
                    if sensor is not None else None
                )
            if not accel:
                return None
            return headset_orientation.assess_orientation(accel)
        except Exception:
            logger.warning("Headset orientation check failed", exc_info=True)
            return None

    def _report_headset_orientation(self, result):
        """GUI thread: log, audit and signal the pre-scan orientation (#809).
        Only an inverted headset warns; it never fails the check."""
        if result is None:
            self.headsetOrientationChecked.emit(headset_orientation.UNKNOWN, "")
            return
        summary = result.summary()
        if result.inverted:
            logger.warning("Headset orientation: %s", summary)
            try:
                self._audit.log("headset_orientation_inverted", {
                    "summary": summary,
                })
            except Exception:
                logger.debug("audit of headset orientation failed",
                             exc_info=True)
            self.headsetOrientationChecked.emit(
                result.state, headset_orientation.WARNING_TEXT)
        else:
            logger.info("Headset orientation: %s", summary)
            self.headsetOrientationChecked.emit(result.state, "")

    # Private signal used to marshal ContactQualityResult from the CQ worker
    # thread back to the main Qt thread (emitted by the _worker closure in
    # runContactQualityCheck, consumed by _on_cq_result_ready).
    _cq_result_signal = pyqtSignal(object)

    @pyqtSlot(object)
    def _on_cq_result_ready(self, result):
        """Main-thread slot: convert ContactQualityResult → UI warning list and
        emit contactQualityCheckFinished.  Connected to _cq_result_signal in
        __init__ (via connect_signals).
        """
        cfg = self._app_config or {}
        dark_thresholds = list(
            cfg.get("cq_dark_threshold_per_camera") or [_CQ_DEFAULT_DARK_THRESHOLD_DN] * 8
        )
        light_thresholds = list(
            cfg.get("cq_light_threshold_per_camera") or [_CQ_DEFAULT_LIGHT_THRESHOLD_DN] * 8
        )

        self._cq_quick_running = False
        self.contactQualityScanInProgress.emit(False)
        self._report_headset_orientation(self._cq_orientation)
        self._cq_orientation = None

        elapsed_s = (
            time.monotonic() - self._cq_t0 if self._cq_t0 is not None else 0.0
        )
        if result is None:
            logger.info(
                "=== Contact-quality check ended: failed after %.1fs ===",
                elapsed_s,
            )
            self.contactQualityCheckFinished.emit(False, "CQ check failed", [])
            return
        logger.info(
            "=== Contact-quality check ended: completed after %.1fs ===",
            elapsed_s,
        )

        # Convert CamCQResult.reason → (typeKey, warning dict) that the QML
        # ContactQualityModal expects.
        warnings_by_key: dict[tuple[str, str], dict] = {}
        table_rows: list[dict] = []

        # Iterate over active cameras in mask order for consistent logging.
        for side_idx, (side, mask) in enumerate((("left", 0xFF), ("right", 0xFF))):
            for cam_id in range(8):
                cam_res = result.per_camera.get((side, cam_id))
                if cam_res is None:
                    continue  # camera not evaluated (outside mask)
                camera = self._camera_label(side, cam_id)
                dark_threshold = (
                    dark_thresholds[cam_id] if cam_id < len(dark_thresholds)
                    else _CQ_DEFAULT_DARK_THRESHOLD_DN
                )
                light_threshold = (
                    light_thresholds[cam_id] if cam_id < len(light_thresholds)
                    else _CQ_DEFAULT_LIGHT_THRESHOLD_DN
                )
                light_avg_dn = cam_res.light_avg_dn
                dark_max_dn = cam_res.dark_max_dn
                reason = cam_res.reason
                warn_tags = []

                if reason == "ambient_light":
                    warnings_by_key[(camera, "ambient_light")] = {
                        "camera": camera,
                        "typeKey": "ambient_light",
                        "typeText": self._warning_text("ambient_light"),
                        "value": float(dark_max_dn) if dark_max_dn == dark_max_dn else 0.0,
                    }
                    warn_tags.append("ambient_light")
                elif reason in ("poor_contact", "no_signal"):
                    # Each keeps its own type (#731): a no_signal camera sent
                    # no usable frames, so it must not read as poor contact.
                    warnings_by_key[(camera, reason)] = {
                        "camera": camera,
                        "typeKey": reason,
                        "typeText": self._warning_text(reason),
                        "value": float(light_avg_dn) if light_avg_dn == light_avg_dn else 0.0,
                    }
                    warn_tags.append(reason)

                table_rows.append({
                    "camera": camera,
                    "light_avg_dn": f"{light_avg_dn:.2f}" if light_avg_dn == light_avg_dn else "n/a",
                    "dark_max_dn":  f"{dark_max_dn:.2f}"  if dark_max_dn  == dark_max_dn  else "n/a",
                    "dark_threshold": dark_threshold,
                    "light_threshold": light_threshold,
                    "reason": reason,
                    "warnings": ",".join(warn_tags) if warn_tags else "-",
                })

        logger.info("CQ Final Compare (DN, pedestal-subtracted; rolling-avg light, max dark):")
        logger.info(
            "| Camera | LightAvg | DarkMax | DarkThr | LightThr | Reason         | Warnings |"
        )
        logger.info(
            "|--------|----------|---------|---------|----------|----------------|----------|"
        )
        for row in table_rows:
            logger.info(
                "| %-6s | %8s | %7s | %7.2f | %8.2f | %-14s | %-8s |",
                row["camera"],
                row["light_avg_dn"],
                row["dark_max_dn"],
                row["dark_threshold"],
                row["light_threshold"],
                row["reason"],
                row["warnings"],
            )

        warning_list = list(warnings_by_key.values())
        ok = result.passed
        err_msg = "" if ok else "Contact quality check failed"
        self.contactQualityCheckFinished.emit(ok, err_msg, warning_list)

    def _on_cq_transition(self, side, cam_id, reason, value, active):
        """Runner-thread callback from the SDK's contact-quality stage
        (delivered by ContactQualityTransitionSink).

        Does nothing but hop to the main thread — see the cross-thread
        gotcha in CLAUDE.md. Never raises: an exception escaping a sink's
        consume() aborts that batch mid-flight and the loss is invisible,
        which is exactly the regression this feature exists to fix (#364).
        """
        try:
            self._cqTransitionSignal.emit(
                str(side), int(cam_id), str(reason), float(value), bool(active)
            )
        except Exception as exc:
            logger.warning("contact-quality transition marshal failed: %s", exc)

    @pyqtSlot(str, int, str, float, bool)
    def _on_cq_transition_main(self, side, cam_id, reason, value, active):
        """Main thread: adapt an SDK CQ transition to the modal's signals.

        Mirrors the deleted _on_cq_warning closure. contactQualityWarning
        fires on activation only; contactQualityIssueStateChanged fires on
        every edge so QML can clear the entry.
        """
        label = self._camera_label(side, cam_id)
        # SDK reasons pass through as the modal's type keys. "no_signal" is
        # defensive, not a live path today: the SDK's ContactQualityMonitor
        # skips non-finite readings before on_transition ever fires. If that
        # contract changes it keeps its own type, as in _on_cq_result_ready's
        # preflight mapping, so live and preflight wording stay identical
        # (#731).
        type_key = reason
        type_text = self._warning_text(type_key)
        try:
            if active:
                self.contactQualityWarning.emit(label, type_key, type_text, value)
            self.contactQualityIssueStateChanged.emit(
                label, type_key, type_text, value, active
            )
        except Exception as exc:
            logger.warning("contact-quality signal emit failed: %s", exc)

    @pyqtSlot()
    def _on_dropout_check(self):
        """1 Hz watchdog: emit cameraDropoutDetected for any camera silent > threshold."""
        if not self._capture_running:
            return
        # Low-storage stop (issue #506). Ahead of the trigger-state gate
        # below: the pipeline writes scans.db for the whole capture, not
        # only while the trigger is ON.
        if not self._scan_abort_notified and self._storage_check_due():
            if self._check_scan_storage():
                return
        # Also bail when the trigger is OFF. _capture_running only
        # flips false in _on_complete after the post-scan cleanup
        # finishes, so between trigger-stop and that flip there's a
        # 2+ s window where samples have legitimately stopped arriving
        # but the watchdog still considers the cameras 'live'. Without
        # this gate, every natural scan end fires a spurious 'Camera
        # X connection lost at HH:MM:SS' toast on every active cam.
        if self._trigger_state != "ON":
            return
        # Once a scan-ending abort has fired (E-303 stall / E-304 device
        # disconnect), the critical modal IS the notification — stop
        # emitting per-camera 'connection lost' toasts for a scan that is
        # already tearing down. Without this gate a system-wide unplug
        # buries the device-level cards under up to 16 camera cards
        # (issue #489).
        if self._scan_abort_notified:
            return
        now = time.monotonic()
        threshold = self._camera_dropout_threshold_sec
        for key, last_t in list(self._camera_last_seen.items()):
            if key in self._camera_dropped:
                continue
            if now - last_t > threshold:
                side, cam_id = key
                temp = self._camera_last_temp.get(key, float("nan"))
                elapsed_str = self._scan_elapsed_str()
                msg = (
                    f"[{elapsed_str}] Camera {side.upper()} {cam_id + 1} dropout detected "
                    f"(no frames for >{threshold:.0f} s). Last temperature: {temp:.1f}°C"
                )
                logger.warning(msg)
                self.notify(
                    f"Camera {side.upper()} {cam_id + 1} connection lost at {elapsed_str}"
                    f" — last temp {temp:.1f}°C",
                    type_="warning",
                    duration_ms=30000,
                    tag=f"dropout_{side}_{cam_id}",
                )
                self._camera_dropped.add(key)
                self.cameraDropoutDetected.emit(side, cam_id, elapsed_str)
                # Also feed the LiveScanSource so the PlotViewer renders a
                # dropout bar. The marker must live on the SAME time axis
                # as the plotted samples — SDK-normalized timestamps, t=0
                # at the scan's FIRST FRAME. (`now - self._plot_t0` counted
                # from startCapture instead, which runs seconds of sensor
                # setup before the first frame, so the marker landed past
                # the live edge — clipped invisible while following live —
                # and at a wrong x afterwards; issue #284.) Anchor at the
                # camera's own newest sample: exactly where its trace
                # stops. NaN (no plottable samples ever, e.g. a covered
                # camera) means there is no trace to mark — skip the bar,
                # the toast/signal above still surface the dropout.
                src = self._current_scan_source
                if src is not None and getattr(src, "live", False):
                    drop_t = src.last_sample_t(side, cam_id)
                    if math.isfinite(drop_t):
                        src.mark_dropped(side=side, cam_id=cam_id, t=drop_t)

        # ── Cameras that never started (issue #585) ───────────────────
        # The loop above only sees cameras that delivered at least once.
        # A mask-enabled camera that never sent a frame is offline too:
        # same dropped set / signal / toast tag, so the plot badges (per
        # camera and on the averaged side plot) and the toast dismissal
        # treat it exactly like a dropout. No plot marker — there is no
        # trace to end. A late first frame re-arms it through the sink's
        # _rearm_dropped_camera, like any recovered camera.
        if self._camera_streaming_since is None and self._camera_last_seen:
            self._camera_streaming_since = now
        for key in _never_started_cameras(
            self._capture_camera_masks,
            self._camera_last_seen,
            self._camera_dropped,
            self._camera_streaming_since,
            self._trigger_on_mono,
            now,
            threshold,
        ):
            side, cam_id = key
            elapsed_str = self._scan_elapsed_str()
            logger.warning(
                f"[{elapsed_str}] Camera {side.upper()} {cam_id + 1} offline: "
                f"enabled for this scan but never delivered a frame "
                f"(>{threshold:.0f} s after the other cameras started)."
            )
            self.notify(
                f"Camera {side.upper()} {cam_id + 1} never started"
                f" — no data from it since the scan began",
                type_="warning",
                duration_ms=30000,
                tag=f"dropout_{side}_{cam_id}",
            )
            self._camera_dropped.add(key)
            self.cameraDropoutDetected.emit(side, cam_id, elapsed_str)

        # ── All-camera stall (issue #248) ─────────────────────────────
        # Per-camera dropouts above are informational (fail-soft: the
        # scan keeps running on the remaining cameras). Total data loss
        # is NOT fail-soft: if no camera has delivered a frame for
        # scanDataStallTimeoutSec the scan is dead air — abort it and
        # tell the user instead of counting down to a hollow "complete".
        # (An already-notified abort can't reach here — the issue-#489
        # early return above bailed, and nothing in the per-camera loop
        # sets the flag synchronously.)
        stalled_s = _scan_data_stall_decision(
            now,
            self._trigger_on_mono,
            self._camera_last_seen,
            self._scan_data_stall_timeout_sec,
        )
        if stalled_s is not None:
            self._abort_scan_data_stall(stalled_s)

    def _dismiss_dropout_toasts(self, side: str | None = None) -> None:
        """Dismiss per-camera 'connection lost' toasts (issue #489).

        With ``side`` given, clears that sensor's 8 possible camera tags —
        used on a sensor disconnect, where the device-level notification
        subsumes its cameras' cards (including a card lingering from a scan
        that already ended, and cards that fired in the window before the
        USB drop was detected). With no ``side``, clears every camera the
        current scan flagged dropped — used by the scan-abort paths, where
        the E-303/E-304 modal is the notification. Dismissing a tag with no
        matching toast is a no-op, so over-clearing is harmless.
        """
        if side is not None:
            keys = [(side, cam_id) for cam_id in range(8)]
        else:
            keys = sorted(self._camera_dropped)
        if not keys:
            return
        tags = [f"dropout_{s}_{cam_id}" for s, cam_id in keys]
        # One summary line, emitting directly instead of routing through
        # dismissNotification's per-call INFO — a system unplug would
        # otherwise print 16 mostly-no-op dismiss lines.
        logger.info("Dismissing per-camera dropout toasts: %s",
                    ", ".join(tags))
        for tag in tags:
            self.notificationDismissByTagRequested.emit(tag)

    def _note_scan_abort(self, code: str, detail: str = "") -> None:
        """Record that a fault is ending the current scan (issue #535).

        Called from every scan-ending fault path — E-303 stall, E-304
        device disconnect, E-202 safety trip, E-301 worker death — right
        before the critical modal is raised and the scan is cancelled, so
        the scan_ended audit event can name the cause instead of reporting
        the cancel it triggers as an operator stop. First fault wins: a
        disconnect that also trips the stall watchdog keeps its own code.
        """
        if self._scan_abort_code:
            logger.info(
                "Scan abort %s (%s) after %s already recorded — keeping "
                "the first", code, detail, self._scan_abort_code,
            )
            return
        self._scan_abort_code = code
        self._scan_abort_reason = detail or ""

    def _log_scan_ended_audit(
        self,
        subject_id: str,
        session_label: str,
        duration_s: Optional[float],
        outcome: Optional[ScanOutcome],
        canceled: bool,
    ) -> None:
        """Append the ``scan_ended`` audit event (issue #535). Never raises —
        the audit log is fail-soft and so is this."""
        try:
            details: Dict[str, Any] = {
                "label": subject_id,
                "session_label": session_label or None,
                "duration_s": (round(duration_s, 1)
                               if duration_s is not None else None),
            }
            details.update(audit_scan_ended_details(
                outcome=outcome,
                canceled=canceled,
                abort_code=self._scan_abort_code,
                abort_reason=self._scan_abort_reason,
            ))
            self._audit.log("scan_ended", details)
        except Exception:
            logger.warning("scan_ended audit log failed", exc_info=True)

    def _abort_scan_data_stall(self, stalled_s: float) -> None:
        """Abort the running scan because data acquisition has completely
        stopped (issue #248). Runs on the main thread from the 1 Hz
        dropout watchdog. Mirrors the safety-trip path: capture-log line,
        critical-error modal (E-303), then stopCapture() — which cancels
        the SDK scan; the pipeline's completion sink then finalizes the
        data files and emits captureFinished, returning the QML scan flow
        (and the state machine) to idle exactly like a user Stop.
        """
        self._scan_abort_notified = True
        # The modal supersedes any per-camera 'connection lost' toasts the
        # watchdog already fired for this scan (issue #489).
        self._dismiss_dropout_toasts()
        elapsed_str = self._scan_elapsed_str()
        msg = (
            f"[{elapsed_str}] No data from any camera for "
            f">{self._scan_data_stall_timeout_sec:.0f} s — data acquisition "
            f"has stopped. Stopping the scan; data captured before the loss "
            f"is saved."
        )
        logger.error(msg)
        self.captureLog.emit(msg)
        detail = (
            f"no camera frames for {stalled_s:.0f} s "
            f"(scan elapsed {elapsed_str})"
        )
        self._note_scan_abort("E-303", detail)
        self._raise_critical("E-303", detail=detail)
        self.stopCapture()

    def _storage_detail(self, free: Optional[int]) -> str:
        return (f"{(free or 0) / disk_space.MB:.0f} MB free on the data "
                f"drive ({self._data_root})")

    def check_startup_storage(self) -> None:
        """Startup free-space check (issue #506): raise the E-107 critical
        modal when the data drive has under minFreeDiskMb free. Called
        once by main.py after the QML window has loaded."""
        free = disk_space.free_bytes(self._data_root)
        if free is not None:
            logger.info("Startup storage check: %.0f MB free on %s",
                        free / disk_space.MB, self._data_root)
        if disk_space.below(free, self._min_free_disk_mb):
            self._raise_critical("E-107", detail=self._storage_detail(free))

    def raise_startup_error(self, code: str, detail: str = "") -> None:
        """Raise the critical modal for a condition main.py found before
        the connector existed, e.g. a plaintext scans.db on a clinical
        build (E-108, #683). Called once the QML window has loaded."""
        self._raise_critical(code, detail=detail)

    @pyqtSlot(result=bool)
    def checkStorageForScan(self) -> bool:
        """Start-button free-space check (issue #506). Returns False —
        after raising the E-305 critical modal — when the data drive has
        under minFreeDiskMb free; the scan (and its pre-scan contact
        check) must not start. A failed free-space query never blocks:
        the mid-scan stop still protects the drive."""
        free = disk_space.free_bytes(self._data_root)
        if not disk_space.below(free, self._min_free_disk_mb):
            return True
        detail = self._storage_detail(free)
        logger.warning("Scan start refused: %s", detail)
        self.captureLog.emit(f"Scan not started: {detail}.")
        self._raise_critical("E-305", detail=detail)
        return False

    def _storage_check_due(self) -> bool:
        """Rate-limit the mid-scan free-space query (issue #506) to one
        every _STORAGE_CHECK_INTERVAL_S; the first watchdog tick of a scan
        always checks."""
        now = time.monotonic()
        if now < self._storage_next_check_mono:
            return False
        self._storage_next_check_mono = now + _STORAGE_CHECK_INTERVAL_S
        return True

    def _check_scan_storage(self) -> bool:
        """Mid-scan free-space check (issue #506), from the 1 Hz watchdog.
        Under scanStopFreeDiskMb the scan is stopped (returns True); under
        minFreeDiskMb the operator gets one warning toast per scan."""
        free = disk_space.free_bytes(self._data_root)
        if disk_space.below(free, self._scan_stop_free_disk_mb):
            self._stop_scan_low_storage(free)
            return True
        if not self._storage_warned and disk_space.below(
                free, self._min_free_disk_mb):
            self._storage_warned = True
            free_mb = free / disk_space.MB
            logger.warning(
                "[%s] Data drive below %.0f MB free (%.0f MB) during scan",
                self._scan_elapsed_str(), self._min_free_disk_mb, free_mb)
            self.notify(
                f"Storage is running low: {free_mb:.0f} MB free on the data "
                f"drive. The scan will stop automatically at "
                f"{self._scan_stop_free_disk_mb:.0f} MB.",
                type_="warning", duration_ms=0,
                tag=_LOW_STORAGE_TOAST_TAG,
            )
        return False

    def _stop_scan_low_storage(self, free: Optional[int]) -> None:
        """Stop the running scan because the data drive is nearly full
        (issue #506). Twin of _abort_scan_data_stall: capture-log line,
        the E-306 critical modal, then stopCapture() — the pipeline
        finalizes scans.db in the space the threshold kept free. Shares
        the one-shot abort guard with E-303/E-304. The modal is the
        notification, so it supersedes the earlier "running low" toast
        and any per-camera dropout toasts.
        """
        self._scan_abort_notified = True
        self._dismiss_dropout_toasts()
        self.notificationDismissByTagRequested.emit(_LOW_STORAGE_TOAST_TAG)
        elapsed_str = self._scan_elapsed_str()
        free_mb = (free or 0) / disk_space.MB
        msg = (
            f"[{elapsed_str}] Data drive almost full ({free_mb:.0f} MB "
            f"free, stop threshold {self._scan_stop_free_disk_mb:.0f} MB). "
            f"Stopping the scan; data captured so far is saved."
        )
        logger.error(msg)
        self.captureLog.emit(msg)
        detail = f"{self._storage_detail(free)}; scan elapsed {elapsed_str}"
        self._note_scan_abort("E-306", detail)
        self._raise_critical("E-306", detail=detail)
        self.stopCapture()

    def _abort_scan_device_disconnect(self, name: str) -> None:
        """Abort the running scan because a participating device was
        unplugged mid-scan (issue #387). Runs on the main thread from the
        connection handler. Twin of _abort_scan_data_stall: it shares the
        one-shot guard (so a disconnect + a stall — or two devices dropping
        — can't stack two modals), writes a capture-log line, raises the
        E-304 critical modal, then stopCapture(). The SDK is already tearing
        the scan down via its own mid-scan disconnect subscription; the
        stopCapture() here cancels it app-side too and, by marking the scan
        canceled, suppresses the redundant end-of-scan outcome toast — the
        modal is the notification.
        """
        if self._scan_abort_notified:
            return
        self._scan_abort_notified = True
        # The modal supersedes any per-camera 'connection lost' toasts the
        # watchdog already fired for this scan (issue #489).
        self._dismiss_dropout_toasts()
        elapsed_str = self._scan_elapsed_str()
        msg = (
            f"[{elapsed_str}] {name} disconnected during the scan — "
            f"stopping the scan; data captured before the disconnection "
            f"is saved."
        )
        logger.error(msg)
        self.captureLog.emit(msg)
        detail = f"{name} disconnected mid-scan (scan elapsed {elapsed_str})"
        self._note_scan_abort("E-304", detail)
        self._raise_critical("E-304", detail=detail)
        self.stopCapture()

    def _surface_device_loss(self, name: str, first_loss: bool,
                             reason="") -> None:
        """User-facing surfacing for a device drop, gated on the first loss
        since the device last reached CONNECTED (issues #387/#489).

        After a real unplug the SDK monitor keeps retrying the absent device
        for a while, and every failed retry ends in another CONNECTING ->
        DISCONNECTED transition. Bench trace 2026-08-27: one power-off
        produced repeat DISCONNECTED events at ~2 s intervals per device
        (four in a row for the console) — each re-fired the disconnect
        toast, visibly recreating the card and resetting its 6 s clock, and
        a card whose original had just expired re-appeared at the bottom of
        the stack. Only the first loss notifies; repeats are logged and
        dropped. On a sensor's first loss, its cameras' per-camera
        'connection lost' cards are dismissed too — the device-level card
        subsumes them (a card lingering from a scan that already ended, or
        fired in the window before the USB drop was detected).
        """
        if not first_loss:
            logger.info(
                "Repeat DISCONNECTED for %s while already down (%s) — "
                "not re-surfacing", name, reason,
            )
            return
        if name in _SIDE_NAMES:
            self._dismiss_dropout_toasts(side=name)
        # A device dropped off USB (issue #387). If it's a device taking
        # part in a running scan, raise the E-304 critical modal and abort;
        # otherwise (idle, or a non-participating device) show a low-key
        # disconnect toast. The SDK's own mid-scan disconnect subscription
        # is already tearing a running scan down; the E-304 modal is the
        # operator-facing notice the app would otherwise omit (a real
        # unplug rarely trips the E-303 stall watchdog).
        self._surface_disconnect(name)

    def _surface_disconnect(self, name: str) -> None:
        """Surface a device dropping off USB (issue #387). If the drop aborts a
        running scan (a participating device lost mid-scan), raise the E-304
        modal; otherwise show a low-key toast (an idle disconnect, or a
        non-participating device). Exactly one notification per event."""
        if _should_abort_on_disconnect(
            name, self._capture_running, self._capture_active_sides
        ):
            self._abort_scan_device_disconnect(name)
        else:
            self.notify(
                _disconnect_toast_text(name),
                type_="warning",
                duration_ms=6000,
                tag=f"disconnect_{name}",
            )

    def _emit_or_defer_scan_notes(self) -> None:
        """Open the end-of-scan notes modal, or defer it if a critical-error
        modal is currently on screen (issue #387).

        On an E-304 device-disconnect abort (and E-303 / E-202) the critical
        modal is raised, then the scan unwinds for a second or two before
        this completion handler runs. The notes modal opening now would pop
        UNDER the error modal and steal keyboard focus. Deferring holds the
        open until criticalErrorsDismissed() flushes it, so the error modal
        stays on top and only one modal is on screen at a time.

        Called from the pipeline completion handler (worker thread). The
        re-check after setting the pending flag closes the tiny race where
        the modal is dismissed between the check and the set.
        """
        if not self._critical_modal_active:
            self.scanNotesReady.emit()
            return
        self._scan_notes_pending = True
        if not self._critical_modal_active:
            self._scan_notes_pending = False
            self.scanNotesReady.emit()

    def _on_camera_dropout_recovered(self, side: str, cam_id: int) -> None:
        """Frames resumed for a camera the watchdog had flagged Connection
        Lost — surface the recovery. Called from _LivePlotSink.consume on
        the pipeline runner thread right after _rearm_dropped_camera
        un-marked the key (signal emits and notify() are thread-safe: both
        go through queued signal delivery).

        Reuses the dropout toast's tag so the "connection lost" toast is
        replaced in place rather than stacking a second one.
        """
        elapsed_str = self._scan_elapsed_str()
        self.notify(
            f"Camera {side.upper()} {cam_id + 1} reconnected at {elapsed_str}",
            type_="success",
            duration_ms=8000,
            tag=f"dropout_{side}_{cam_id}",
        )
        self.captureLog.emit(
            f"[{elapsed_str}] Camera {side.upper()} {cam_id + 1} frames "
            f"resumed — dropout watchdog re-armed."
        )
        self.cameraDropoutRecovered.emit(side, cam_id, elapsed_str)

    # --- TRIGGER-ON CLOCK (issue #201) ---
    # Single scan-time clock backing the notes duration line, the header
    # elapsed counter (scanElapsedSec) and dropout log timestamps. Opened /
    # closed by _TriggerStateSink from SDK TriggerStateEvents; also closed
    # by the console-disconnect handler because a dead console can't deliver
    # its OFF event (stop_trigger raises before _emit_trigger_event runs).

    def _trigger_clock_reset(self) -> None:
        """Zero the clock. Called once per scan from startCapture."""
        self._trigger_cumulative_s = 0.0
        self._trigger_on_mono = None
        self._trigger_on_ts = None

    def _trigger_clock_open(self, ts_s: float | None) -> None:
        """Start an ON interval. No-op if one is already open."""
        if self._trigger_on_mono is None:
            self._trigger_on_mono = time.monotonic()
            self._trigger_on_ts = ts_s

    def _trigger_clock_close(self, ts_s: float | None = None) -> None:
        """Bank the open ON interval into the cumulative total.

        Prefers the SDK-stamped, scan-relative timestamp pair: the OFF event
        can sit queued behind histogram batches in the runner's diagnostics
        channel and be consumed ~1 s after it was emitted, which inflates a
        receive-time measurement (a 16:00 scan shows as 16:01 — issue #201).
        Falls back to host receive-time when the timestamps are unusable
        (the SDK's t0-None path emits 0.0 for both edges, giving a
        non-positive delta) or when closing without an event (console lost).
        No-op when the clock is already closed, so a late OFF event after a
        disconnect-close can't double-count.
        """
        if self._trigger_on_mono is None:
            return
        ts_delta = (
            ts_s - self._trigger_on_ts
            if ts_s is not None and self._trigger_on_ts is not None
            else 0.0
        )
        if ts_delta > 0:
            self._trigger_cumulative_s += ts_delta
        else:
            self._trigger_cumulative_s += time.monotonic() - self._trigger_on_mono
        self._trigger_on_mono = None
        self._trigger_on_ts = None

    def _trigger_elapsed_s(self) -> float:
        """Trigger-ON seconds so far this scan, including any open interval."""
        elapsed = self._trigger_cumulative_s
        if self._trigger_on_mono is not None:
            elapsed += time.monotonic() - self._trigger_on_mono
        return elapsed

    @pyqtSlot(result=int)
    def scanElapsedSec(self) -> int:
        """QML-facing accessor for trigger-ON elapsed whole seconds.

        The header counter polls this once a second instead of counting its
        own Timer ticks — a QML Timer fires late under GUI load and a
        tick-counting clock drifts behind real time, disagreeing with the
        notes duration line written from this same clock.
        """
        return int(self._trigger_elapsed_s())

    @pyqtSlot(result=str)
    def scanElapsedStr(self) -> str:
        """QML-facing accessor for trigger-ON elapsed time (HH:MM:SS)."""
        return self._scan_elapsed_str()

    def _scan_elapsed_str(self) -> str:
        """Return current scan elapsed trigger-ON time as HH:MM:SS."""
        total_s = int(self._trigger_elapsed_s())
        h = total_s // 3600
        m = (total_s % 3600) // 60
        s = total_s % 60
        return f"{h:02d}:{m:02d}:{s:02d}"

    # --- SENSOR COMMUNICATION METHODS ---
    @pyqtSlot(int, int, result=bool)
    def startConfigureCameraSensors(
        self, left_camera_mask: int, right_camera_mask: int
    ) -> bool:
        err = self._ensure_idle()
        if err is not None:
            logger.warning("startConfigureCameraSensors refused: %s", err)
            self.configFinished.emit(False, err)
            return False
        self._config_running = True
        req = ConfigureRequest(
            left_camera_mask=left_camera_mask,
            right_camera_mask=right_camera_mask,
            power_off_unused_cameras=bool(self._power_off_unused_cameras),
        )
        started = self._interface.start_configure_camera_sensors(
            req,
            on_progress_fn=lambda pct: self.configProgress.emit(int(pct)),
            on_log_fn=lambda msg: self.configLog.emit(msg),
            on_complete_fn=self._on_config_finished,
        )
        if not started:
            self._config_running = False
            self.configFinished.emit(False, "Configuration could not start")
        return bool(started)

    @pyqtSlot()
    def cancelConfigureCameraSensors(self):
        if self._config_running:
            self._interface.cancel_configure_camera_sensors()

    def _on_config_finished(self, result):
        # If a disconnect already finalized this run via _on_handle_state_changed,
        # the SDK's late callback would otherwise re-emit configFinished and
        # re-fire the QML flashTask handler. Guard so we emit exactly once.
        if not self._config_running:
            return
        self._config_running = False
        err = result.error or ""
        if not result.ok:
            side = _camera_power_failure_side(err)
            if side is not None:
                # Same fault as the connect-time power-on refusal: surface
                # it as E-105, not only as the scan-failed toast (#342).
                self._raise_critical(
                    "E-105",
                    detail=f"{side} sensor: camera power-on refused before "
                           f"scan/check configuration")
        self.configFinished.emit(bool(result.ok), err)

    @pyqtSlot(str)
    def querySensorAccelerometer(self, target: str):
        """Fetch and emit Accelerometer data. ``target`` is "left" or "right"."""
        try:
            if target not in ("left", "right"):
                logger.error(f"Invalid target for sensor info query: {target}")
                return

            # Check if sensor is connected
            if (target == "left" and not self._leftSensorConnected) or (
                target == "right" and not self._rightSensorConnected
            ):
                logger.error(f"{target.capitalize()} sensor not connected")
                return

            sensor = getattr(self._interface, target)
            if sensor is None:
                logger.error(f"{target.capitalize()} sensor object is None")
                return
            accel = sensor.imu_get_accelerometer()
            logger.info(f"Accel (raw): X={accel[0]}, Y={accel[1]}, Z={accel[2]}")
            self.accelerometerSensorUpdated.emit(accel[0], accel[1], accel[2])
        except Exception as e:
            logger.error(f"Error querying Accelerometer data: {e}")

    @pyqtSlot(str)
    def querySensorGyroscope(self, target: str):
        """Fetch and emit Gyroscope data. ``target`` is "left" or "right"."""
        try:
            if target not in ("left", "right"):
                logger.error(f"Invalid target for sensor info query: {target}")
                return

            gyro = getattr(self._interface, target).imu_get_gyroscope()
            logger.info(f"Gyro  (raw): X={gyro[0]}, Y={gyro[1]}, Z={gyro[2]}")
            self.gyroscopeSensorUpdated.emit(gyro[0], gyro[1], gyro[2])
        except Exception as e:
            logger.error(f"Error querying Gyroscope data: {e}")

    @pyqtSlot(str)
    def softResetSensor(self, target: str):
        """Reset a device. ``target`` is "console", "left", or "right"."""
        try:
            if target == "console":
                if self._interface.console.soft_reset():
                    logger.info("Software Reset Sent")
                else:
                    logger.error("Failed to send Software Reset")
            elif target in ("left", "right"):
                if getattr(self._interface, target).soft_reset():
                    logger.info("Software Reset Sent")
                else:
                    logger.error("Failed to send Software Reset")
        except Exception as e:
            logger.error(f"Error Sending Software Reset: {e}")

    @pyqtSlot(str)
    def querySensorTemperature(self, target: str):
        """Fetch and emit Temperature data. ``target`` is "left" or "right"."""
        try:
            if target not in ("left", "right"):
                logger.error(f"Invalid target for sensor info query: {target}")
                return

            if (target == "left" and not self._leftSensorConnected) or (
                target == "right" and not self._rightSensorConnected
            ):
                logger.error(f"{target.capitalize()} sensor not connected")
                return

            sensor = getattr(self._interface, target)
            if sensor is None:
                logger.error(f"{target.capitalize()} sensor object is None")
                return

            imu_temp = sensor.imu_get_temperature()
            logger.info(f"Temperature Data - IMU Temp: {imu_temp}")
            self.temperatureSensorUpdated.emit(imu_temp)
        except Exception as e:
            logger.error(f"Error querying Temperature data: {e}")

    @pyqtSlot(str)
    def querySensorInfo(self, target: str):
        """Fetch and emit device information. ``target`` is "left" or "right"."""
        try:
            if target not in ("left", "right"):
                logger.error(f"Invalid target for sensor info query: {target}")
                return

            if (target == "left" and not self._leftSensorConnected) or (
                target == "right" and not self._rightSensorConnected
            ):
                logger.error(f"{target.capitalize()} sensor not connected")
                return

            sensor = getattr(self._interface, target)
            if sensor is None:
                logger.error(f"{target.capitalize()} sensor object is None")
                return

            fw_version = sensor.get_version()
            logger.info(f"Version: {fw_version}")
            hw_id = sensor.get_hardware_id()
            device_id = base58.b58encode(bytes.fromhex(hw_id)).decode()
            self.sensorDeviceInfoReceived.emit(fw_version, device_id)
            logger.info(
                f"Sensor Device Info - Firmware: {fw_version}, Device ID: {device_id}"
            )
        except Exception as e:
            logger.error(f"Error querying device info: {e}")

    # Fan control methods
    @pyqtSlot(str, bool, result=bool)
    def setFanControl(self, sensor_side: str, fan_on: bool) -> bool:
        """
        Set fan control for the specified sensor.

        Args:
            sensor_side (str): "left" or "right"
            fan_on (bool): True to turn fan ON, False to turn fan OFF

        Returns:
            bool: True if command was sent successfully, False otherwise
        """
        side = sensor_side.lower()
        try:
            if side == "left":
                if not self._leftSensorConnected:
                    logger.error("Left sensor not connected")
                    return False
                result = self._interface.left.set_fan_control(fan_on)
            elif side == "right":
                if not self._rightSensorConnected:
                    logger.error("Right sensor not connected")
                    return False
                result = self._interface.right.set_fan_control(fan_on)
            else:
                logger.error(f"Invalid sensor side: {sensor_side}")
                return False

            if result:
                logger.info(
                    f"Fan control set to {'ON' if fan_on else 'OFF'} for {sensor_side} sensor"
                )
                # Keep the QML-facing cache truthful (issue #463) — the
                # Engineering switches bind to left/rightSensorFanOn.
                self._last_fan_status[side] = bool(fan_on)
                self.sensorFanChanged.emit()
            else:
                logger.error(f"Failed to set fan control for {sensor_side} sensor")

            return result

        except Exception as e:
            logger.error(f"Error setting fan control: {e}")
            return False

    @pyqtSlot(str, result=bool)
    def getFanControlStatus(self, sensor_side: str) -> bool:
        """
        Get fan control status for the specified sensor.

        Args:
            sensor_side (str): "left" or "right"

        Returns:
            bool: True if fan is ON, False if fan is OFF
        """
        side = sensor_side.lower()
        if side not in ("left", "right"):
            logger.error(f"Invalid sensor side: {sensor_side}")
            return False

        sensor = self._interface.left if side == "left" else self._interface.right
        if not sensor.is_connected():
            # Polled while disconnected/disconnecting — silent, expected.
            return False

        try:
            status = sensor.get_fan_control_status()
            if status != self._last_fan_status.get(side):
                self._last_fan_status[side] = status
                self.sensorFanChanged.emit()
                logger.info(
                    f"Fan status for {sensor_side} sensor: {'ON' if status else 'OFF'}"
                )
            return status
        except Exception as e:
            # Disconnect raced with the in-flight call. Log at DEBUG;
            # the SDK's state machine already logs the disconnect at INFO.
            logger.debug(f"Fan status read on {side} failed during disconnect: {e}")
            return False

    # --- ERROR HANDLING METHODS / MISCELLANEOUS METHODS ---
    @pyqtSlot(str)
    def emitError(self, msg):
        self.errorOccurred.emit(msg)

    @pyqtSlot(result=str)
    def get_sdk_version(self):
        return self._interface.get_sdk_version()

    @pyqtSlot(str)
    def copyToClipboard(self, text: str) -> None:
        """Push a string to the system clipboard via Qt — used by the
        Test Results window's Copy button. Centralised here so QML
        doesn't need a direct dependency on PyQt6.QtGui."""
        from PyQt6.QtGui import QGuiApplication
        cb = QGuiApplication.clipboard()
        if cb is not None:
            cb.setText(text)

    # --- CRITICAL ERROR SURFACING -----------------------------------------
    def _raise_critical(self, code: str, detail: str = "") -> None:
        """Surface a showstopper to the user via the critical-error modal.

        Looks ``code`` up in :mod:`error_codes`, logs it, and emits
        ``criticalErrorRaised``. Safe to call from worker threads — the QML
        side connects with a queued connection. Never raises.

        Also starts the console error-LED blink (issue #257) so the hardware
        mirrors the on-screen error state until the modal is dismissed.
        """
        try:
            err = error_codes.lookup(code)
            logger.error("CRITICAL %s — %s%s", code, err.title,
                         f" ({detail})" if detail else "")
            self.criticalErrorRaised.emit(
                code, err.title, err.message, err.suggested_action, detail)
            self._note_message("critical", f"{code} {err.title}: {err.message}")
            # A critical modal is now on screen; hold back the end-of-scan
            # notes modal until it is dismissed (issue #387).
            self._critical_modal_active = True
            self._errorLedBlinkRequested.emit()
        except Exception:
            logger.exception("Failed to raise critical error %s", code)

    # --- Console error-LED blink (issue #257) -----------------------------
    # While the critical-error modal is showing, the console front-panel LED
    # blinks blue (mirroring the firmware Error_Handler's 500 ms blink)
    # instead of staying solid green. There is no firmware "blink" command —
    # OW_CTRL_SET_IND only sets solid states — so the app toggles blue/off on
    # a GUI-thread QTimer and restores idle green on dismissal.

    def _start_error_led_blink(self) -> None:
        """Main-thread slot: begin blinking the console LED blue.

        Idempotent — additional critical errors queued while the modal is
        already up keep the one running timer.
        """
        if self._error_led_timer.isActive():
            return
        self._error_led_on = False
        self._error_led_timer.start()
        self._on_error_led_tick()  # first (blue) edge now, not after 500 ms

    def _on_error_led_tick(self) -> None:
        """Toggle the console LED between blue and off; stop on failure."""
        self._error_led_on = not self._error_led_on
        state = _RGB_LED_BLUE if self._error_led_on else _RGB_LED_OFF
        if not self._set_console_led(state):
            # Console unreachable (e.g. disconnected while the modal is up)
            # — stop retrying rather than spamming failing UART writes.
            self._error_led_timer.stop()
            self._error_led_on = False

    def _set_console_led(self, state: int) -> bool:
        """Best-effort console RGB LED write. True on success; never raises."""
        try:
            return self._interface.console.set_rgb_led(state) == state
        except Exception:
            logger.debug("console LED write failed (state %d)", state,
                         exc_info=True)
            return False

    @pyqtSlot()
    def criticalErrorsDismissed(self):
        """Called from CriticalErrorModal when the last queued error is
        dismissed: release the notes modal deferred behind it (issue #387),
        then stop the error blink and restore the idle green LED (issue
        #257)."""
        # The error modal is gone — open the notes modal if a scan finished
        # behind it (E-304 device disconnect, or E-303 / E-202). Must run
        # before the LED early-return below, which returns when no blink was
        # ever started (e.g. the console itself was the disconnected device).
        self._critical_modal_active = False
        if self._scan_notes_pending:
            self._scan_notes_pending = False
            self.scanNotesReady.emit()
        if not self._error_led_timer.isActive() and not self._error_led_on:
            return
        self._error_led_timer.stop()
        self._error_led_on = False
        self._set_console_led(_RGB_LED_GREEN)

    def _device_info_str(self) -> str:
        """Best-effort one-line device identity for bug reports."""
        try:
            console, left, right = self._interface.is_device_connected()
            return f"console={'yes' if console else 'no'} " \
                   f"left={'yes' if left else 'no'} " \
                   f"right={'yes' if right else 'no'}"
        except Exception:
            return "unknown"

    @pyqtSlot(str)
    def sendBugReport(self, code: str) -> None:
        """Send the current session log + error context to Openwater support.

        If a complete ``bug_report_smtp`` block is configured the email is sent
        directly (with the log attached) on a background thread. Otherwise we
        fall back to opening the user's mail client and revealing the log file
        so they can attach it manually.
        """
        err = error_codes.lookup(code)
        timestamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        subject = f"Open-Motion Bug Report — {code} {err.title}"
        body = bug_report.build_report_text(
            code=code, title=err.title, message=err.message,
            timestamp=timestamp, app_version=self._app_version or "unknown",
            device_info=self._device_info_str(),
            log_path=self._log_path or "(no log file)",
        )
        if bug_report.smtp_config_complete(self._bug_report_smtp):
            self._send_bug_report_smtp(subject, body)
        else:
            self._send_bug_report_fallback(subject, body)

    def _send_bug_report_smtp(self, subject: str, body: str) -> None:
        """Send the report via SMTP on a daemon thread; toast the result."""
        def _worker():
            try:
                bug_report.send_via_smtp(
                    self._bug_report_smtp, to_addr=self._support_email,
                    subject=subject, body=body, log_path=self._log_path or None,
                )
                self.notify("Bug report sent to Openwater.", "success")
            except Exception as exc:
                logger.exception("SMTP bug report failed")
                self.notify(f"Could not send bug report: {exc}", "error")
                # Fall back so the user can still get the report out.
                self._send_bug_report_fallback(subject, body)
        threading.Thread(target=_worker, daemon=True).start()

    def _send_bug_report_fallback(self, subject: str, body: str) -> None:
        """Open the mail client, copy the report, and reveal the log file."""
        import webbrowser
        self.copyToClipboard(body)
        if self._log_path:
            bug_report.reveal_in_file_manager(self._log_path)
        try:
            webbrowser.open(bug_report.build_mailto_url(
                self._support_email, subject=subject, body=body))
        except Exception:
            logger.exception("Could not open mail client for bug report")
        self.notify(
            "Bug report copied to clipboard. Attach the highlighted log "
            "file and send the email to Openwater.", "info", 8000, True)

    def connect_signals(self):
        """Subscribe to per-handle state changes on the SDK interface."""
        for handle in (
            self._interface.console,
            self._interface.left,
            self._interface.right,
        ):
            handle.signal_state_changed.connect(self._on_handle_state_changed)
        self.safetyTripDuringCaptureRequested.connect(
            self._on_safety_trip_during_capture
        )
        # Worker → Qt main thread for an async scan-worker abort (#213).
        # Default (auto) connection like safetyTripDuringCaptureRequested above:
        # resolves to a queued connection for the cross-thread emit, so the
        # slot's QML-touching teardown runs on the main thread.
        self.scanWorkerFailedDuringCapture.connect(
            self._on_scan_worker_failed
        )
        # Worker → Qt main thread: start the console error-LED blink for a
        # critical error (issue #257). The QTimer must be driven from the
        # GUI thread that owns it.
        self._errorLedBlinkRequested.connect(self._start_error_led_blink)
        # Worker → Qt main thread for the calibration completion callback.
        self._calibrationCompleteSignal.connect(self._on_calibration_complete)
        self._testScanCompleteSignal.connect(self._on_test_scan_complete)
        # Worker → Qt main thread for the CQ workflow result.
        self._cq_result_signal.connect(self._on_cq_result_ready)
        self._warmup_done_signal.connect(self._on_warmup_done)
        # Runner thread → Qt main thread for live contact-quality transitions.
        self._cqTransitionSignal.connect(self._on_cq_transition_main)
        # Worker → Qt main thread for async past-scan loads (issue #152).
        self._pastScanBuffersReady.connect(self._on_past_scan_buffers_ready)
        # Auto-queued: emitted on the pipeline worker thread, runs the toast
        # on the GUI thread (same marshalling pattern as _pastScanBuffersReady).
        self._scanOutcomeWarningSignal.connect(self._on_scan_outcome_warning)
        self._autoExportFinishedSignal.connect(self._on_auto_export_finished)
        self._scanhubUploadDoneSignal.connect(self._on_scanhub_upload_done)

    def _ft_thresholds(self):
        """``CalibrationThresholds`` from the ft_* config values, falling
        back per-field to the SDK's factory acceptance thresholds.

        The fallback used to be ``[0.0]*8`` — bars that can never fail,
        which turned the SDK's calibration pre-write gate, rollback, and
        PASS verdict into no-ops (#473). The SDK now also refuses to start
        a run whose gate cannot fail, so a config that somehow still zeroes
        the thresholds surfaces as a loud refusal in the capture log
        instead of a below-spec EEPROM write displayed as PASSED.
        """
        from omotion import CalibrationThresholds, factory_calibration_thresholds

        f = factory_calibration_thresholds()
        return CalibrationThresholds(
            min_mean_per_camera=list(
                self._ft_min_mean_per_camera or f.min_mean_per_camera),
            min_contrast_per_camera=list(
                self._ft_min_contrast_per_camera or f.min_contrast_per_camera),
            min_bfi_per_camera=list(
                self._ft_min_bfi_per_camera or f.min_bfi_per_camera),
            min_bvi_per_camera=list(
                self._ft_min_bvi_per_camera or f.min_bvi_per_camera),
            max_bfi_per_camera=(
                list(self._ft_max_bfi_per_camera)
                if self._ft_max_bfi_per_camera is not None
                else f.max_bfi_per_camera
            ),
            max_bvi_per_camera=(
                list(self._ft_max_bvi_per_camera)
                if self._ft_max_bvi_per_camera is not None
                else f.max_bvi_per_camera
            ),
            max_dark_per_camera=(
                list(self._ft_max_dark_per_camera)
                if self._ft_max_dark_per_camera is not None
                else f.max_dark_per_camera
            ),
        )

    @pyqtSlot()
    @pyqtSlot(str)
    def runCalibration(self, target: str = "both"):
        """Kick off the SDK calibration procedure. Idempotent if already
        running. Marshals the worker-thread completion back onto the Qt
        event loop via _calibrationCompleteSignal.

        ``target`` selects which side(s) to calibrate: ``"left"``,
        ``"right"``, or ``"both"`` (default). Issue #117 — test stations
        with only one static phantom need to calibrate one side at a time.
        Camera mask is still ``0xFF`` per side (every camera on the chosen
        sensor); the app config's leftMask/rightMask still don't apply.

        Refused without engineering mode (#706): Calibrate lives in the
        engineering card, and the unlock is its only gate.
        """
        from omotion import CalibrationRequest

        if self._calibration_status == "running":
            return

        if not self._require_engineering_mode("calibrate"):
            return
        if self._warmup.held or self._warmup.running:
            self.captureLog.emit(
                "⚠️ Cannot calibrate: warm-up mode is holding the laser off "
                "until the first scan or check finishes its warm-up.")
            return

        if not self._consoleConnected:
            self.captureLog.emit("⚠️ Cannot calibrate: console not connected.")
            return
        if self.deviceInitBusy:
            # The laser registers may not be loaded yet (_init_console).
            self.captureLog.emit(
                "⚠️ Cannot calibrate: the system is still initializing.")
            return

        target = (target or "both").lower().strip()
        if target not in ("left", "right", "both"):
            self.captureLog.emit(
                f"⚠️ Cannot calibrate: invalid target '{target}'."
            )
            return

        want_left  = target in ("left", "both")
        want_right = target in ("right", "both")
        left_mask  = 0xFF if (want_left  and self._leftSensorConnected)  else 0x00
        right_mask = 0xFF if (want_right and self._rightSensorConnected) else 0x00
        if (left_mask | right_mask) == 0:
            # #362 — the dropdown now filters disconnected targets, but keep
            # the guard for programmatic callers and races (sensor unplugged
            # between selection and click). Surface it in the persistent
            # status label too: a captureLog line alone is invisible to an
            # operator sitting in the Settings overlay, which is exactly why
            # #362 read as "no action is performed".
            if target == "left" and not self._leftSensorConnected:
                reason = "left sensor not connected"
            elif target == "right" and not self._rightSensorConnected:
                reason = "right sensor not connected"
            else:
                reason = "no sensors connected"
            self.captureLog.emit(f"⚠️ Cannot calibrate: {reason}.")
            self._calibration_status = "error"
            self._calibration_failure_reason = reason
            self.calibrationStateChanged.emit()
            return

        thresholds = self._ft_thresholds()
        output_dir = os.path.join(self._data_root, "calibrations")
        os.makedirs(output_dir, exist_ok=True)
        # CalibrationWorkflow resolves the trigger config to the
        # interface's default (SDK ⊕ app override at construction)
        # when the request doesn't override — matches what the QML
        # scan / CQ flows do via SetTriggerTask. Pass None so
        # the workflow always sees the canonical config.
        req = CalibrationRequest(
            operator_id="bloodflow-app",
            output_dir=output_dir,
            left_camera_mask=left_mask,
            right_camera_mask=right_mask,
            thresholds=thresholds,
            duration_sec=self._calibration_scan_duration_sec,
            scan_delay_sec=self._calibration_scan_delay_sec,
            max_duration_sec=self._max_calibration_time_sec,
        )

        self._calibration_status = "running"
        self._calibration_target = target
        self.calibrationStateChanged.emit()
        self.captureLog.emit("Calibration: starting…")
        self._calibration_t0 = time.monotonic()
        self._audit.log("calibration_started", {"target": target})
        logger.info(
            "=== Calibration started: target=%s left=0x%02X right=0x%02X "
            "scan_duration=%ss ===",
            target, left_mask, right_mask, self._calibration_scan_duration_sec,
        )

        # The SDK enforces the never-write rule itself: any camera outside
        # any threshold means the run FAILS and the console EEPROM is never
        # touched — there is no consent hook to wire up.
        started = self._interface.start_calibration(
            req,
            on_log_fn=lambda msg: self.captureLog.emit(msg),
            on_complete_fn=self._calibrationCompleteSignal.emit,
        )
        if not started:
            self._calibration_status = ""
            self.calibrationStateChanged.emit()
            self.captureLog.emit("⚠️ Calibration failed to start.")

    @pyqtSlot()
    def cancelCalibration(self):
        """Cancel the in-flight calibration or Test scan. Non-blocking:
        join_timeout=0 skips the SDK's thread join (up to 10 s by default,
        which would freeze the GUI thread); completion still arrives via
        the normal on_complete callback with outcome=canceled."""
        if (self._calibration_status != "running"
                and self._test_scan_status != "running"):
            return
        self.captureLog.emit("Canceling…")
        self._interface.cancel_calibration(join_timeout=0)

    @pyqtSlot()
    @pyqtSlot(str)
    def runTestScan(self, target: str = "both"):
        """Run just the calibration scan (phase 1) as a Test diagnostic.
        Mirrors runCalibration but does NOT write calibration to the
        console EEPROM and does NOT run a validation scan. Idempotent
        if a calibration or test scan is already in flight.

        ``target`` selects which side(s) to test: ``"left"``,
        ``"right"``, or ``"both"`` (default). Issue #117 — test stations
        with only one static phantom need to test one side at a time.

        Refused without engineering mode, like runCalibration (#706).
        """
        from omotion import CalibrationRequest

        # Mutual exclusion with the Calibrate flow.
        if self._test_scan_status == "running":
            return
        if not self._require_engineering_mode("test_scan"):
            return
        if self._warmup.held or self._warmup.running:
            self.captureLog.emit(
                "⚠️ Cannot run Test scan: warm-up mode is holding the laser "
                "off until the first scan or check finishes its warm-up.")
            return
        if self._calibration_status == "running":
            self.captureLog.emit(
                "⚠️ Cannot run Test scan: calibration in progress."
            )
            return

        if not self._consoleConnected:
            self.captureLog.emit(
                "⚠️ Cannot run Test scan: console not connected."
            )
            return
        if self.deviceInitBusy:
            # The laser registers may not be loaded yet (_init_console).
            self.captureLog.emit(
                "⚠️ Cannot run Test scan: the system is still initializing.")
            return

        target = (target or "both").lower().strip()
        if target not in ("left", "right", "both"):
            self.captureLog.emit(
                f"⚠️ Cannot run Test scan: invalid target '{target}'."
            )
            return

        want_left  = target in ("left", "both")
        want_right = target in ("right", "both")
        left_mask  = 0xFF if (want_left  and self._leftSensorConnected)  else 0x00
        right_mask = 0xFF if (want_right and self._rightSensorConnected) else 0x00
        if (left_mask | right_mask) == 0:
            # #362 — same visibility fix as runCalibration: the Test row's
            # status lives in the results window, so park the reason there
            # instead of only in the transient capture log.
            if target == "left" and not self._leftSensorConnected:
                reason = "left sensor not connected"
            elif target == "right" and not self._rightSensorConnected:
                reason = "right sensor not connected"
            else:
                reason = "no sensors connected"
            self.captureLog.emit(f"⚠️ Cannot run Test scan: {reason}.")
            self._test_scan_status = "error"
            self._test_scan_failure_reason = reason
            self.testScanStateChanged.emit()
            return

        thresholds = self._ft_thresholds()
        output_dir = os.path.join(self._data_root, "calibrations")
        os.makedirs(output_dir, exist_ok=True)
        req = CalibrationRequest(
            operator_id="bloodflow-app",
            output_dir=output_dir,
            left_camera_mask=left_mask,
            right_camera_mask=right_mask,
            thresholds=thresholds,
            duration_sec=self._test_scan_duration_sec,   # OQ8: Test uses shorter duration (default 5s), NOT _calibration_scan_duration_sec (15s)
            scan_delay_sec=self._calibration_scan_delay_sec,
            max_duration_sec=self._max_calibration_time_sec,
        )

        self._test_scan_status = "running"
        self._test_scan_rows = []
        self._test_scan_failure_reason = ""
        self.testScanStateChanged.emit()
        self.captureLog.emit("Test scan: starting…")
        self._test_scan_t0 = time.monotonic()
        logger.info(
            "=== Test scan started: target=%s left=0x%02X right=0x%02X "
            "duration=%ss ===",
            target, left_mask, right_mask, self._test_scan_duration_sec,
        )

        started = self._interface.start_test_scan(
            req,
            on_log_fn=lambda msg: self.captureLog.emit(msg),
            on_complete_fn=self._testScanCompleteSignal.emit,
        )
        if not started:
            self._test_scan_status = ""
            self.testScanStateChanged.emit()
            self.captureLog.emit("⚠️ Test scan failed to start.")

    @pyqtSlot(object)
    def _on_test_scan_complete(self, result):
        """Runs on the Qt main thread (queued from the SDK worker via
        _testScanCompleteSignal). Translates a TestScanResult into the
        QML-friendly _test_scan_rows model and updates _test_scan_status.
        """
        self._test_scan_failure_reason = ""  # reset each run
        outcome = _result_outcome(result)
        self._test_scan_status = outcome
        if outcome == "passed":
            self.captureLog.emit(
                f"✅ Test scan: PASS  (CSV: {result.csv_path})"
            )
        elif outcome == "failed":
            if self._app_config.get("engineeringMode", False):
                tests = (("mean", "mean_test"), ("contrast", "contrast_test"),
                         ("ambient", "dark_test"))
                self._test_scan_failure_reason = _format_threshold_breakdown(
                    result.rows, tests)
            self.captureLog.emit(
                f"❌ Test scan: FAIL  (CSV: {result.csv_path})"
            )
        else:
            # canceled / timed_out / error — surface the SDK's reason in the
            # persistent status label, not just this transient log line.
            self._test_scan_failure_reason = result.error or ""
            icon = "⚠️" if outcome in ("canceled", "timed_out") else "❌"
            self.captureLog.emit(
                f"{icon} Test scan {outcome.replace('_', ' ')}: "
                f"{result.error or 'unknown'}"
            )

        elapsed_s = (
            time.monotonic() - self._test_scan_t0
            if self._test_scan_t0 is not None
            else 0.0
        )
        logger.info(
            "=== Test scan ended: %s after %.1fs ===",
            self._test_scan_status, elapsed_s,
        )

        # Build the QML-friendly row dicts.
        self._test_scan_rows = [
            {
                "side": r.side,
                "cam": r.cam_id + 1,
                "light_mean": r.mean,
                "min_mean": (
                    self._ft_min_mean_per_camera[r.cam_id]
                    if self._ft_min_mean_per_camera
                    and r.cam_id < len(self._ft_min_mean_per_camera)
                    else None
                ),
                "mean_pf": r.mean_test,
                "dark_mean": r.dark,
                "max_dark": (
                    self._ft_max_dark_per_camera[r.cam_id]
                    if self._ft_max_dark_per_camera
                    and r.cam_id < len(self._ft_max_dark_per_camera)
                    else None
                ),
                "dark_pf": r.dark_test,
                "contrast": r.avg_contrast,
                "min_contrast": (
                    self._ft_min_contrast_per_camera[r.cam_id]
                    if self._ft_min_contrast_per_camera
                    and r.cam_id < len(self._ft_min_contrast_per_camera)
                    else None
                ),
                "contrast_pf": r.contrast_test,
                "overall": (
                    "PASS"
                    if r.mean_test == "PASS"
                    and r.contrast_test == "PASS"
                    and r.dark_test != "FAIL"
                    else "FAIL"
                ),
            }
            for r in result.rows
        ]
        self.testScanStateChanged.emit()

    @pyqtSlot(object)
    def _on_calibration_complete(self, result):
        """Runs on the Qt main thread (queued from worker via signal)."""
        self._calibration_failure_reason = ""  # reset each run
        outcome = _result_outcome(result)
        self._calibration_status = outcome
        if outcome == "passed":
            self.captureLog.emit(f"✅ Calibration: PASS  (CSV: {result.csv_path})")
        elif outcome == "failed":
            if self._app_config.get("engineeringMode", False):
                tests = (("mean", "mean_test"), ("contrast", "contrast_test"),
                         ("bfi", "bfi_test"), ("bvi", "bvi_test"),
                         ("ambient", "dark_test"))
                self._calibration_failure_reason = _format_threshold_breakdown(
                    result.rows, tests)
            # A FAILED run never touches the console (the SDK writes the
            # EEPROM only after a fully-passing validation); result.error
            # carries the gate's below-threshold detail when the run failed
            # at the pre-write gate.
            if getattr(result, "error", ""):
                self._calibration_failure_reason = (
                    f"{self._calibration_failure_reason} — {result.error}"
                    if self._calibration_failure_reason
                    else result.error
                )
            self.captureLog.emit(f"❌ Calibration: FAIL  (CSV: {result.csv_path})")
            self.captureLog.emit(
                "Nothing was written to the console — it keeps its "
                "existing calibration."
            )
        else:
            # canceled / timed_out / error — surface the SDK's reason in the
            # persistent status label, not just this transient log line.
            self._calibration_failure_reason = result.error or ""
            icon = "⚠️" if outcome in ("canceled", "timed_out") else "❌"
            self.captureLog.emit(
                f"{icon} Calibration {outcome.replace('_', ' ')}: "
                f"{result.error or 'unknown'}"
            )
        elapsed_s = (
            time.monotonic() - self._calibration_t0
            if self._calibration_t0 is not None
            else 0.0
        )
        logger.info(
            "=== Calibration ended: %s after %.1fs ===",
            self._calibration_status, elapsed_s,
        )
        self._audit.log("calibration_ended", {
            "target": self._calibration_target,
            "outcome": self._calibration_status,
            "reason": self._calibration_failure_reason or None,
        })
        self.calibrationStateChanged.emit()

    @property
    def interface(self):
        return self._interface

    # ── App update checking ─────────────────────────────────────────────
    # The implementation lives in app_updater.py, which clinical builds do
    # not ship (#543). These slots and the update signals keep the QML
    # contract identical in every variant; without the module they are
    # no-ops, and the runtime clinicalMode guard still applies first.

    @pyqtSlot()
    def checkForUpdates(self):
        """Check GitHub releases for a newer version (runs in a background thread)."""
        t = threading.Thread(target=self._check_for_updates_worker, daemon=True)
        t.start()

    def _check_for_updates_worker(self):
        if self._app_config.get("clinicalMode", False):
            return   # clinical builds never check for app updates (#96, #386)
        if app_updater is None:
            logger.info("App updater is not part of this build; update check skipped")
            return
        app_updater.check_for_updates(self)

    def _on_app_update_available(self, version: str, url: str) -> None:
        self._app_update_latest, self._app_update_url = version, url
        self.appUpdateInfoChanged.emit()

    def _on_app_update_withdrawn(self) -> None:
        if self._app_update_url or self._app_update_latest:
            self._app_update_latest, self._app_update_url = "", ""
            self.appUpdateInfoChanged.emit()

    @pyqtSlot(str)
    def openDownloadUrl(self, url: str):
        """Open the download URL in the system browser."""
        import webbrowser
        webbrowser.open(url)

    @pyqtSlot(str)
    def applyUpdate(self, download_url: str):
        """Download the update bundle, verify it, and launch the upgrade.

        Guarded against re-entry so repeated clicks can't spawn racing
        download threads against the same file.
        """
        if self._app_config.get("clinicalMode", False):
            return   # clinical builds never install app updates (#96, #386)
        if self._update_in_progress or self._batch_update_running:
            logger.info("Update already in progress; ignoring repeat request")
            return
        self._update_in_progress = True
        self.updateBusyChanged.emit()
        t = threading.Thread(
            target=self._apply_update_worker, args=(download_url,), daemon=True
        )
        t.start()

    def _apply_update_worker(self, download_url: str):
        try:
            if app_updater is None:
                logger.info("App updater is not part of this build; applyUpdate ignored")
                return
            app_updater.apply_update(self, download_url)
        finally:
            # Cleared so a failed attempt can be retried (on success the app
            # is already quitting).
            self._update_in_progress = False
            self.updateBusyChanged.emit()
