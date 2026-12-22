"""The tools the MCP server offers (#818), over a MotionConnector.

Two groups, and ``tests/test_mcp_server.py`` pins both lists:

* Reading: status, live values, scans, settings, the app and audit logs.
* Control (only while ``mcpControlEnabled``): what an operator can do from the
  scan page. Start, Stop and Check go through the page's own buttons
  (``MotionConnector.request_remote_action``), so every check and every audit
  event of a click applies, and each call is also audited as ``mcp_action``.

Out of bounds on purpose: deleting scans, anything that writes to or removes
the audit log, firmware and app updates, calibration, the engineering unlock,
and this server's own switches and token.

The handlers run on the server's threads. Reading uses cached connector
values, the lock-protected plot buffers and a short-lived database connection.
Anything that touches the connector's state or the UI runs on the GUI thread
through ``_GuiThread``. No handler talks to a device.
"""
from __future__ import annotations

import json
import logging
import math
import os
import re
import threading
import time
from contextlib import contextmanager
from typing import Any, Dict, List, Optional

from PyQt6.QtCore import QObject, pyqtSignal

from config import app_config
from mcp_server import McpProtocol, McpServer, Tool, ToolError

logger = logging.getLogger("openmotion.bloodflow-app.mcp")

INSTRUCTIONS = (
    "Access to the Open-Motion blood flow app on this computer. "
    "BFI is the blood flow index and BVI the blood volume index. Each of the "
    "two sensors (left, right) has cameras 1 to 8; camera 'average' is the "
    "whole-side average. Times inside a scan are seconds on the scan's own "
    "time axis. Start with get_status, or with list_scans to find a session_id."
)
CONTROL_INSTRUCTIONS = (
    " You can also operate the app. start_scan and run_contact_check switch "
    "the laser on with the sensors on a person's head, so only call them when "
    "the user asks for it."
)

METRICS = ("bfi", "bvi", "mean", "contrast")
SIDES = ("left", "right")
DEFAULT_POINTS = 60
MAX_POINTS = 2000
# Cap on the numbers one get_scan_data answer holds, so a wide request is
# averaged more coarsely instead of flooding the assistant's context.
MAX_VALUES = 8000
MAX_LOG_LINES = 1000
LOG_TAIL_BYTES = 1024 * 1024
MAX_AUDIT_ROWS = 500
MAX_NOTES_CHARS = 20000
MAX_SCAN_S = 99 * 3600 + 59 * 60 + 59      # what Scan Settings can hold

GUI_TIMEOUT_S = 10
START_WAIT_S = 45
STOP_WAIT_S = 30
CHECK_WAIT_S = 90

# Settings change_setting may write: the saved preferences, less this server's
# own switches and the camera masks (start_scan takes the cameras). The
# engineering ones need engineering mode, as in Settings.
_NOT_SETTINGS = {"mcpServerEnabled", "mcpControlEnabled", "leftMask", "rightMask"}
ENGINEERING_SETTINGS = {"warmUpEnabled", "warmUpMinutes", "scanhubAutoUpload"}
SETTINGS = sorted(app_config.PREFERENCE_KEYS - _NOT_SETTINGS)
# Settings with a slot of their own, which also updates what a scan reads.
_SETTING_SLOTS = {"writeRawCsv": "setWriteRawCsv", "writeImuCsv": "setWriteImuCsv",
                  "rawCsvDurationSec": "setRawCsvDurationSec"}
_SETTING_CHOICES = {"plotViewMode": ("individual", "aggregate", "average")}
_SETTING_RANGES = {"plotWindowSec": (1, 3600), "warmUpMinutes": (1, 120),
                   "rawCsvDurationSec": (1, MAX_SCAN_S),
                   "motionAccelYellowG": (0, 0.2), "motionAccelRedG": (0, 0.2),
                   "motionGyroYellowDps": (0, 50), "motionGyroRedDps": (0, 50)}
_CAMERAS = {"type": "array", "items": {"type": "integer", "minimum": 1,
                                       "maximum": 8}}

_SESSION_ID = {"type": "integer", "minimum": 0,
               "description": "session_id from list_scans"}


def _round(value: Any, digits: int = 4) -> Optional[float]:
    if value is None or not math.isfinite(value):
        return None
    return round(float(value), digits)


def _camera_name(cam_id: int):
    """Cameras are 1-8 for people, 0-7 in the data; -1 is the side average."""
    return cam_id + 1 if 0 <= cam_id < 8 else "average"


def _mask(cameras: list) -> int:
    return sum(1 << (cam - 1) for cam in set(cameras))


def _cameras(mask: int) -> list:
    return [cam + 1 for cam in range(8) if mask >> cam & 1]


class _GuiThread(QObject):
    """Runs a callable on the GUI thread and hands back its result."""

    _run = pyqtSignal(object)

    def __init__(self, connector):
        QObject.__init__(self, connector)
        self._run.connect(self._on_run)
        # The last contact check's result, with when it arrived.
        self.check_result: Optional[tuple] = None
        connector.contactQualityCheckFinished.connect(self._on_check_finished)

    def _on_run(self, job) -> None:
        job()

    def _on_check_finished(self, ok, error, warnings) -> None:
        self.check_result = (time.monotonic(), bool(ok), str(error),
                             list(warnings))

    def call(self, fn):
        done = threading.Event()
        box: Dict[str, Any] = {}

        def job():
            try:
                box["value"] = fn()
            except BaseException as exc:
                box["error"] = exc
            finally:
                done.set()

        self._run.emit(job)        # queued when called from a server thread
        if not done.wait(GUI_TIMEOUT_S):
            raise ToolError("The app is busy and did not respond. Try again.")
        if "error" in box:
            raise box["error"]
        return box["value"]


class ScanTools:
    def __init__(self, connector):
        self._c = connector
        self._gui = _GuiThread(connector)

    def close(self) -> None:
        self._gui.deleteLater()

    # ── device and live scan ─────────────────────────────────────────────
    def get_status(self) -> dict:
        c = self._c
        connected = {"console": c._consoleConnected,
                     "left": c._leftSensorConnected,
                     "right": c._rightSensorConnected}
        return {
            "app_version": c._app_version,
            "sdk_version": str(c._interface.get_sdk_version()),
            "engineering_mode": c._app_config.get("engineeringMode") is True,
            "devices": {
                name: {
                    "connected": bool(is_connected),
                    "firmware_version": c._firmware_versions[name] or None,
                    "serial_number": c._device_serials[name] or None,
                } for name, is_connected in connected.items()
            },
            "scan_running": bool(c._capture_running),
            "scan_elapsed_s": (_round(c._trigger_elapsed_s(), 1)
                               if c._capture_running else None),
            "contact_check_running": bool(c._cq_quick_running),
            "warm_up_running": bool(c._warmup.running),
            "devices_getting_ready": bool(c.deviceInitBusy),
            "laser_trigger": c._trigger_state,
            "subject": c._user_label,
            "next_scan": self._next_scan(),
            "control_allowed": c._app_config.get("mcpControlEnabled") is True,
            "recent_warnings_and_errors": [
                {"time": time.strftime("%H:%M:%S", time.localtime(wall)),
                 "kind": kind, "text": text}
                for _, wall, kind, text in list(c._recent_messages)[-5:]],
        }

    def _next_scan(self) -> Optional[dict]:
        s = self._c._scan_settings
        if not s:
            return None
        return {"left_cameras": _cameras(s["left_mask"]),
                "right_cameras": _cameras(s["right_mask"]),
                "duration_s": s["duration_sec"] or None}

    def get_live_readings(self, window_s: float = 5.0) -> dict:
        if not self._c._capture_running:
            raise ToolError("No scan is running. Use list_scans and get_scan "
                            "for recorded scans.")
        source = self._c._live_scan_source
        streams = []
        for (side, cam_id, metric), buf in (
                list(source.buffers.items()) if source is not None else []):
            if metric in METRICS and cam_id < 8 and not buf.derived:
                with buf._lock:
                    if buf.n:
                        streams.append((side, cam_id, metric, buf,
                                        float(buf.t[buf.n - 1])))
        if not streams:
            raise ToolError("The scan has started but no camera data has "
                            "arrived yet.")
        edge = max(last for *_, last in streams)
        cameras: Dict[tuple, dict] = {}
        for side, cam_id, metric, buf, last in streams:
            row = cameras.setdefault((side, cam_id), {
                "side": side, "camera": _camera_name(cam_id),
                "last_sample_s": 0.0})
            row["last_sample_s"] = max(row["last_sample_s"], _round(last, 2))
            values = buf.window_finite_values(edge - window_s, edge)
            row[metric] = {
                "latest": _round(buf.value_near(edge)) if last >= edge - 1 else None,
                "average": _round(values.mean()) if values.size else None,
            }
        return {"scan_time_s": _round(edge, 2), "window_s": window_s,
                "note": "Uncorrected real-time values; the recorded scan is "
                        "dark-corrected.",
                "cameras": [cameras[k] for k in sorted(cameras)]}

    # ── recorded scans ───────────────────────────────────────────────────
    def list_scans(self, search: str = "", limit: int = 20,
                   offset: int = 0) -> dict:
        self._audit("list_scans")
        needle = search.strip().lower()
        with self._db() as db:
            rows = [self._scan_row(s) for s in db.iter_sessions()]
        rows = [r for r in rows if needle in
                f"{r['label']} {r['subject']} {r['notes']}".lower()]
        rows.sort(key=lambda r: (r["started"], r["session_id"]), reverse=True)
        return {"total": len(rows), "scans": rows[offset:offset + limit]}

    def get_scan(self, session_id: int) -> dict:
        with self._db() as db:
            scan = self._scan_row(self._session(db, session_id))
            columns = ", ".join(
                f"COUNT({m}), AVG({m}), AVG({m} * {m}), MIN({m}), MAX({m})"
                for m in METRICS)
            conn = db._connection()
            rows = conn.execute(
                f"SELECT side, cam_id, COUNT(*), MIN(timestamp_s),"
                f" MAX(timestamp_s), {columns} FROM session_data"
                " WHERE session_id = ? GROUP BY side, cam_id"
                " ORDER BY side, cam_id", (session_id,)).fetchall()
            quality: Dict[tuple, dict] = {}
            for side, cam_id, flag, count in conn.execute(
                    "SELECT side, cam_id, quality, COUNT(*) FROM session_data"
                    " WHERE session_id = ? GROUP BY side, cam_id, quality",
                    (session_id,)):
                quality.setdefault((side, cam_id), {})[flag or "unknown"] = count
        self._audit("get_scan", session_id)
        cameras = []
        for row in rows:
            side, cam_id, samples, t_lo, t_hi = tuple(row)[:5]
            entry = {"side": SIDES[side], "camera": _camera_name(cam_id),
                     "samples": samples, "start_s": _round(t_lo, 2),
                     "end_s": _round(t_hi, 2),
                     "quality": quality.get((side, cam_id), {})}
            for i, metric in enumerate(METRICS):
                n, mean, mean_sq, low, high = tuple(row)[5 + 5 * i:10 + 5 * i]
                entry[metric] = None if not n else {
                    "average": _round(mean),
                    "std": _round(math.sqrt(max(0.0, mean_sq - mean * mean))),
                    "min": _round(low), "max": _round(high)}
            cameras.append(entry)
        return dict(scan, cameras=cameras)

    def get_scan_data(self, session_id: int, metrics: Optional[list] = None,
                      side: Optional[str] = None, camera: Optional[int] = None,
                      start_s: Optional[float] = None,
                      end_s: Optional[float] = None,
                      points: int = DEFAULT_POINTS) -> dict:
        metrics = [m for m in METRICS if m in (metrics or ("bfi", "bvi"))]
        where, binds = ["session_id = ?"], [session_id]
        for clause, value in (
                ("side = ?", None if side is None else SIDES.index(side)),
                ("cam_id = ?", None if camera is None else camera - 1),
                ("timestamp_s >= ?", start_s), ("timestamp_s <= ?", end_s)):
            if value is not None:
                where.append(clause)
                binds.append(value)
        where_sql = " AND ".join(where)
        with self._db() as db:
            self._session(db, session_id)
            conn = db._connection()
            t_lo, t_hi, streams = conn.execute(
                "SELECT MIN(timestamp_s), MAX(timestamp_s),"
                " COUNT(DISTINCT side * 100 + cam_id)"
                f" FROM session_data WHERE {where_sql}", binds).fetchone()
            if t_lo is None:
                raise ToolError("The scan has no data for that selection.")
            points = max(1, min(points, MAX_VALUES // (streams * len(metrics))))
            # A hair wider than the span / points, so the last sample falls
            # in the last bin rather than in one of its own.
            bin_s = max((t_hi - t_lo) / points * (1 + 1e-9), 1e-6)
            rows = conn.execute(
                "SELECT side, cam_id, CAST((timestamp_s - ?) / ? AS INTEGER) AS b,"
                f" {', '.join(f'AVG({m})' for m in metrics)}"
                f" FROM session_data WHERE {where_sql}"
                " GROUP BY side, cam_id, b ORDER BY side, cam_id, b",
                [t_lo, bin_s, *binds]).fetchall()
        self._audit("get_scan_data", session_id)
        series: Dict[tuple, dict] = {}
        for row in rows:
            side_i, cam_id, index, *values = tuple(row)
            out = series.setdefault((side_i, cam_id), {
                "side": SIDES[side_i], "camera": _camera_name(cam_id),
                "time_s": [], **{m: [] for m in metrics}})
            out["time_s"].append(_round(t_lo + (index + 0.5) * bin_s, 3))
            for metric, value in zip(metrics, values):
                out[metric].append(_round(value))
        return {"session_id": session_id, "start_s": _round(t_lo, 3),
                "end_s": _round(t_hi, 3), "seconds_per_point": _round(bin_s),
                "note": "Each value is the average over seconds_per_point; "
                        "time_s is the middle of that span.",
                "series": list(series.values())}

    # ── app log ──────────────────────────────────────────────────────────
    def read_app_log(self, lines: int = 200, search: str = "") -> dict:
        # Same gate as the app's own live log viewer.
        if self._c._app_config.get("engineeringMode") is not True:
            raise ToolError("The app log needs engineering mode, which the "
                            "operator turns on in the app.")
        path = self._c.appLogPath()
        if not path:
            raise ToolError("This launch has no log file.")
        with open(path, "rb") as f:
            size = f.seek(0, 2)
            f.seek(max(0, size - LOG_TAIL_BYTES))
            text = f.read(LOG_TAIL_BYTES).decode("utf-8", errors="replace")
        found = text.splitlines()
        if size > LOG_TAIL_BYTES:
            found = found[1:]     # the first line is cut
        needle = search.lower()
        found = [line for line in found if needle in line.lower()]
        return {"lines": found[-lines:], "matching_lines": len(found),
                "searched_whole_log": size <= LOG_TAIL_BYTES}

    def read_audit_log(self, limit: int = 50, search: str = "",
                       event_type: str = "") -> dict:
        rows = self._c._audit.query(limit=limit, event_type=event_type or None,
                                    contains=search or None)
        # Opening the log in the app is audited too.
        self._c._audit.log("audit_log_viewed",
                           {"entry_count": len(rows), "source": "mcp"})
        entries = []
        for row in rows:
            try:
                details = json.loads(row.get("details") or "null")
            except ValueError:
                details = row.get("details")
            entries.append({"time": row.get("ts_iso"),
                            "event": row.get("event_type"), "details": details})
        return {"entries": entries}

    def get_settings(self) -> dict:
        cfg = self._c._app_config
        return {"settings": {key: cfg.get(key) for key in SETTINGS},
                "need_engineering_mode": sorted(ENGINEERING_SETTINGS)}

    # ── control ──────────────────────────────────────────────────────────
    def start_scan(self, duration_s: Optional[int] = None,
                   left_cameras: Optional[list] = None,
                   right_cameras: Optional[list] = None,
                   subject: Optional[str] = None) -> dict:
        args: Dict[str, Any] = {}
        if duration_s is not None:
            args["durationSec"] = duration_s
        if left_cameras is not None:
            args["leftMask"] = _mask(left_cameras)
        if right_cameras is not None:
            args["rightMask"] = _mask(right_cameras)

        def start():
            if subject is not None:
                self._set_subject(subject)
            self._press("start_scan", args)
            self._c.notify("Scan started by an AI assistant (MCP).", "info", 6000)

        since = time.monotonic()
        self._gui.call(start)
        if self._wait(lambda: self._c._capture_running, START_WAIT_S, since):
            return {"state": "running", "subject": self._c._user_label,
                    **(self._next_scan() or {})}
        return {"state": "starting",
                "note": "The scan has not started yet (the cameras are being "
                        "set up, or a warm-up is running). Check get_status."}

    def stop_scan(self) -> dict:
        since = time.monotonic()
        self._gui.call(lambda: self._press("stop_scan", {}))
        if self._wait(lambda: not self._c._capture_running, STOP_WAIT_S, since):
            return {"state": "stopped", "note": "list_scans has the recording."}
        return {"state": "stopping"}

    def run_contact_check(self) -> dict:
        since = time.monotonic()
        self._gui.call(lambda: self._press("run_contact_check", {}))

        def finished():
            result = self._gui.check_result
            return result is not None and result[0] >= since

        if not self._wait(finished, CHECK_WAIT_S, since):
            raise ToolError("The contact check is still running. The app "
                            "shows its result.")
        _, passed, error, warnings = self._gui.check_result
        return {"passed": passed, "error": error or None,
                "problems": [{"camera": w.get("camera"),
                              "problem": w.get("typeText"),
                              "value": _round(w.get("value"), 2)}
                             for w in warnings]}

    def set_subject(self, subject: str) -> dict:
        return {"subject": self._gui.call(lambda: self._set_subject(subject))}

    def set_scan_notes(self, text: str, mode: str = "append") -> dict:
        def write():
            old = self._c.scanNotes
            new = text if mode == "replace" or not old else f"{old}\n{text}"
            if len(new) > MAX_NOTES_CHARS:
                raise ToolError(f"Notes are limited to {MAX_NOTES_CHARS} "
                                "characters.")
            self._c.scanNotes = new
            return {"notes": new}

        return self._gui.call(write)

    def change_setting(self, key: str, value: Any = None) -> dict:
        def change():
            self._check_setting(key, value)
            c = self._c
            old = c._app_config.get(key)
            if key in _SETTING_SLOTS:
                getattr(c, _SETTING_SLOTS[key])(value)
                if old != value:
                    c._audit.log("settings_changed",
                                 {"changes": {key: {"old": old, "new": value}}})
            else:
                c.setConfig(key, value)     # audits settings_changed itself
            c.remoteSettingsChanged.emit()
            return {key: c._app_config.get(key)}

        return self._gui.call(change)

    def _check_setting(self, key: str, value: Any) -> None:
        cfg = self._c._app_config
        if key not in SETTINGS:
            raise ToolError(f"{key} can't be changed here. get_settings lists "
                            "what can.")
        if key in ENGINEERING_SETTINGS and cfg.get("engineeringMode") is not True:
            raise ToolError(f"{key} needs engineering mode, which the operator "
                            "turns on in the app.")
        default = app_config.APP_CONFIG[key]
        number = isinstance(value, (int, float)) and not isinstance(value, bool)
        if isinstance(default, bool):
            ok = isinstance(value, bool)
        elif isinstance(default, int):
            ok = number and float(value).is_integer()
        elif isinstance(default, float):
            ok = number and math.isfinite(value)
        elif isinstance(default, str):
            ok = isinstance(value, str) and len(value) <= 64
        else:                       # no default: a whole number, or none
            ok = value is None or (number and float(value).is_integer())
        if not ok:
            raise ToolError(f"{key} needs a value like {json.dumps(default)}.")
        if key in _SETTING_CHOICES and value not in _SETTING_CHOICES[key]:
            raise ToolError(f"{key} must be one of "
                            f"{', '.join(_SETTING_CHOICES[key])}.")
        low, high = _SETTING_RANGES.get(key, (None, None))
        if low is not None and value is not None and not low <= value <= high:
            raise ToolError(f"{key} must be between {low} and {high}.")
        if key.endswith("Color") and not re.fullmatch(r"#[0-9a-fA-F]{6}", value):
            raise ToolError(f"{key} must look like #1a2b3c.")

    def export_scan(self, session_id: int) -> dict:
        with self._db() as db:
            label = self._session(db, session_id).get("session_label") or ""
        name = re.sub(r"[^A-Za-z0-9_.-]", "_", label) or f"session_{session_id}"
        os.makedirs(self._c._data_root, exist_ok=True)
        path = os.path.join(self._c._data_root, f"{name}_export.csv")
        if not self._c._export_scan_csv_sync(session_id, path):
            raise ToolError("The export failed. The app log has the details.")
        return {"csv": path, "notes": os.path.splitext(path)[0] + "_notes.txt"}

    def show_scan(self, session_id: Optional[int] = None) -> dict:
        if session_id is None:
            def live():
                if self._c._live_scan_source is None:
                    raise ToolError("No scan has run since the app started.")
                self._c.showLiveSource()

            self._gui.call(live)
            return {"showing": "live"}
        with self._db() as db:
            label = self._session(db, session_id).get("session_label") or ""
        if not label:
            raise ToolError("That scan has no label and can't be opened.")
        self._gui.call(lambda: self._c.loadPastScan(session_id, label))
        return {"showing": label,
                "note": "The plot viewer is loading it; a long scan takes "
                        "several seconds."}

    def _press(self, action: str, args: dict) -> None:
        """GUI thread: have the scan page press its own button."""
        refusal = self._c.request_remote_action(action, args)
        if refusal:
            raise ToolError(refusal)

    def _set_subject(self, subject: str) -> str:
        if self._c._capture_running:
            raise ToolError("The subject can't change during a scan.")
        if not any(ch.isalnum() for ch in subject):
            raise ToolError("The subject needs letters or digits.")
        self._c.userLabel = subject
        return self._c._user_label

    def _wait(self, reached, timeout_s: float, since: float) -> bool:
        """Poll until ``reached()``. An error the app raised in the meantime
        ends the wait with that text."""
        deadline = time.monotonic() + timeout_s
        while not reached():
            problems = [text for at, _, kind, text
                        in list(self._c._recent_messages)
                        if at >= since and kind != "warning"]
            if problems:
                raise ToolError(problems[-1])
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.1)
        return True

    def audited(self, tool: str, handler, args: dict):
        """Run a control tool and record it in the audit log either way."""
        details = {"tool": tool, "arguments": {
            key: (f"{len(value)} characters" if key == "text" else value)
            for key, value in args.items()}}
        try:
            result = handler(**args)
        except ToolError as exc:
            self._c._audit.log("mcp_action", dict(details, refused=str(exc)))
            raise
        except Exception:
            self._c._audit.log("mcp_action", dict(details, failed=True))
            raise
        self._c._audit.log("mcp_action", details)
        return result

    # ── helpers ──────────────────────────────────────────────────────────
    @contextmanager
    def _db(self):
        path = getattr(self._c._interface, "scan_db_path", None)
        if not path:
            raise ToolError("No scan database is available.")
        from omotion.ScanDatabase import ScanDatabase
        db = ScanDatabase(path)
        try:
            yield db
        finally:
            db.close()

    @staticmethod
    def _session(db, session_id: int) -> dict:
        session = db.get_session(session_id)
        if not session:
            raise ToolError(f"No scan with session_id {session_id}.")
        return session

    def _scan_row(self, session: dict) -> dict:
        row = self._c._session_to_row(session)
        return {
            "session_id": row["sessionId"], "label": row["label"],
            "subject": row["userLabel"], "started": row["dateTime"],
            "duration_s": (_round(row["durationSec"], 1)
                           if row["durationSec"] >= 0 else None),
            "left_cameras": row["configL"], "right_cameras": row["configR"],
            # No end time: still recording, or the app closed mid-scan.
            "ended": not row["interrupted"],
            "notes": row["notes"],
        }

    def _audit(self, tool: str, session_id: Optional[int] = None) -> None:
        details: Dict[str, Any] = {"tool": tool}
        if session_id is not None:
            details["session_id"] = session_id
        self._c._audit.log("mcp_scan_data_read", details)


def build_tools(connector, tools: Optional["ScanTools"] = None) -> List[Tool]:
    t = tools or ScanTools(connector)
    found = _read_tools(t)
    if connector._app_config.get("mcpControlEnabled") is True:
        found += _control_tools(t)
    return found


def _read_tools(t: "ScanTools") -> List[Tool]:
    return [
        Tool("get_status", "Device and app status",
             "App version, which devices are connected with their firmware and "
             "serial numbers, and whether a scan is running.", t.get_status),
        Tool("get_live_readings", "Live readings",
             "Latest and recent-average values per camera of the scan that is "
             "running now. Fails when no scan is running.", t.get_live_readings,
             {"window_s": {"type": "number", "minimum": 0.1, "maximum": 60,
                           "description": "Seconds to average over (default 5)"}}),
        Tool("list_scans", "List scans",
             "Recorded scans, newest first, with label, subject, local start "
             "time, duration, cameras and notes.", t.list_scans,
             {"search": {"type": "string",
                         "description": "Only scans whose label, subject or "
                                        "notes contain this text"},
              "limit": {"type": "integer", "minimum": 1, "maximum": 200,
                        "description": "Scans to return (default 20)"},
              "offset": {"type": "integer", "minimum": 0,
                         "description": "Scans to skip, for paging"}}),
        Tool("get_scan", "Scan summary",
             "One recorded scan: its details, and per camera the average, "
             "standard deviation, minimum and maximum of BFI, BVI, image mean "
             "and contrast, plus how many samples had each quality flag.",
             t.get_scan, {"session_id": _SESSION_ID}, ("session_id",)),
        Tool("get_scan_data", "Scan time series",
             "Values over time from one recorded scan, averaged down to a "
             "number of points per camera. Narrow start_s / end_s, side and "
             "camera for finer detail.", t.get_scan_data,
             {"session_id": _SESSION_ID,
              "metrics": {"type": "array",
                          "items": {"type": "string", "enum": list(METRICS)},
                          "description": "Default bfi and bvi"},
              "side": {"type": "string", "enum": list(SIDES)},
              "camera": {"type": "integer", "minimum": 0, "maximum": 8,
                         "description": "1-8, or 0 for the side average that "
                                        "some scans record instead"},
              "start_s": {"type": "number"},
              "end_s": {"type": "number"},
              "points": {"type": "integer", "minimum": 1, "maximum": MAX_POINTS,
                         "description": f"Points per camera (default "
                                        f"{DEFAULT_POINTS}); lowered when the "
                                        "answer would be too large"}},
             ("session_id",)),
        Tool("read_app_log", "App log",
             "The last lines of this launch's app log. Needs engineering mode "
             "in the app.", t.read_app_log,
             {"lines": {"type": "integer", "minimum": 1, "maximum": MAX_LOG_LINES,
                        "description": "Lines to return (default 200)"},
              "search": {"type": "string",
                         "description": "Only lines containing this text"}}),
        Tool("read_audit_log", "Audit log",
             "The newest entries of the audit log: scans, device connections, "
             "setting changes and everything done through this server.",
             t.read_audit_log,
             {"limit": {"type": "integer", "minimum": 1,
                        "maximum": MAX_AUDIT_ROWS,
                        "description": "Entries to return (default 50)"},
              "search": {"type": "string",
                         "description": "Only entries containing this text"},
              "event_type": {"type": "string",
                             "description": "Only this event, such as "
                                            "scan_started"}}),
        Tool("get_settings", "Settings",
             "The app settings change_setting can write, with their values.",
             t.get_settings),
    ]


def _control_tools(t: "ScanTools") -> List[Tool]:
    def control(name, title, description, handler, properties=None, required=()):
        return Tool(name, title, description,
                    lambda **args: t.audited(name, handler, args),
                    properties or {}, required, read_only=False)

    return [
        control("start_scan", "Start a scan",
                "Start a scan, like the Start button: the laser switches on "
                "and recording begins. Anything left out stays as the app has "
                "it (get_status shows next_scan). Waits until the scan runs.",
                t.start_scan,
                {"duration_s": {"type": "integer", "minimum": 0,
                                "maximum": MAX_SCAN_S,
                                "description": "Seconds to record; 0 = until "
                                               "stopped"},
                 "left_cameras": dict(_CAMERAS, description="Left sensor "
                                      "cameras to record, 1-8; [] for none"),
                 "right_cameras": dict(_CAMERAS, description="Right sensor "
                                       "cameras to record, 1-8; [] for none"),
                 "subject": {"type": "string",
                             "description": "Subject label for this scan"}}),
        control("stop_scan", "Stop the scan",
                "Stop the running scan, like the Stop button. The recording "
                "is kept.", t.stop_scan),
        control("run_contact_check", "Contact check",
                "Run the contact-quality check, like the Check button: about "
                "a second of laser light, then which cameras have poor "
                "contact or too much ambient light.", t.run_contact_check),
        control("set_subject", "Set the subject",
                "Set the subject label that the next scan is recorded under. "
                "The app normalizes it to 'ow' plus capital letters and digits.",
                t.set_subject, {"subject": {"type": "string"}}, ("subject",)),
        control("set_scan_notes", "Write scan notes",
                "Add to or replace the notes of the current scan (or of the "
                "next one, when none has run yet).", t.set_scan_notes,
                {"text": {"type": "string"},
                 "mode": {"type": "string", "enum": ["append", "replace"],
                          "description": "Default append"}}, ("text",)),
        control("change_setting", "Change a setting",
                "Change one app setting from get_settings.", t.change_setting,
                {"key": {"type": "string"},
                 "value": {"description": "The new value, of the same kind as "
                                          "the current one"}}, ("key", "value")),
        control("export_scan", "Export a scan",
                "Write one recorded scan to a CSV file, with its notes beside "
                "it, in the app's data folder. Returns the file paths.",
                t.export_scan, {"session_id": _SESSION_ID}, ("session_id",)),
        control("show_scan", "Show a scan in the app",
                "Open a recorded scan in the app's plot viewer, or go back to "
                "the live view when session_id is left out.", t.show_scan,
                {"session_id": _SESSION_ID}),
    ]


def create_server(connector, token: str, port: int) -> McpServer:
    tools = ScanTools(connector)
    instructions = INSTRUCTIONS
    if connector._app_config.get("mcpControlEnabled") is True:
        instructions += CONTROL_INSTRUCTIONS
    protocol = McpProtocol(build_tools(connector, tools),
                           connector._app_version, instructions)
    return McpServer(protocol, token, port, on_stop=tools.close)


def setup_command(url: str, token: str) -> str:
    """What to paste in a terminal to connect Claude Code."""
    return (f'claude mcp add --transport http open-motion {url} '
            f'--header "Authorization: Bearer {token}"')


def setup_json(url: str, token: str) -> str:
    """The same connection as the ``mcpServers`` JSON most clients read."""
    return json.dumps({"mcpServers": {"open-motion": {
        "type": "http", "url": url,
        "headers": {"Authorization": f"Bearer {token}"}}}}, indent=2)
