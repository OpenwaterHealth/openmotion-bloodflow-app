"""The read-only tools the MCP server offers (#818), over a MotionConnector.

Nothing here may change state: no scan control, no device command, no setting,
no delete. ``tests/test_mcp_server.py`` pins the list. The handlers run on the
server's threads, so they read cached connector values, the lock-protected plot
buffers and their own short-lived database connection, and never a device.
"""
from __future__ import annotations

import json
import logging
import math
from contextlib import contextmanager
from typing import Any, Dict, List, Optional

from mcp_server import McpProtocol, McpServer, Tool, ToolError

logger = logging.getLogger("openmotion.bloodflow-app.mcp")

INSTRUCTIONS = (
    "Read-only access to the Open-Motion blood flow app on this computer. "
    "BFI is the blood flow index and BVI the blood volume index. Each of the "
    "two sensors (left, right) has cameras 1 to 8; camera 'average' is the "
    "whole-side average. Times inside a scan are seconds on the scan's own "
    "time axis. Start with get_status, or with list_scans to find a session_id."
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

_SESSION_ID = {"type": "integer", "minimum": 0,
               "description": "session_id from list_scans"}


def _round(value: Any, digits: int = 4) -> Optional[float]:
    if value is None or not math.isfinite(value):
        return None
    return round(float(value), digits)


def _camera_name(cam_id: int):
    """Cameras are 1-8 for people, 0-7 in the data; -1 is the side average."""
    return cam_id + 1 if 0 <= cam_id < 8 else "average"


class ScanTools:
    def __init__(self, connector):
        self._c = connector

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
            "laser_trigger": c._trigger_state,
        }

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


def build_tools(connector) -> List[Tool]:
    t = ScanTools(connector)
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
    ]


def create_server(connector, token: str, port: int) -> McpServer:
    return McpServer(
        McpProtocol(build_tools(connector), connector._app_version, INSTRUCTIONS),
        token, port)


def setup_command(url: str, token: str) -> str:
    """What to paste in a terminal to connect Claude Code."""
    return (f'claude mcp add --transport http open-motion {url} '
            f'--header "Authorization: Bearer {token}"')


def setup_json(url: str, token: str) -> str:
    """The same connection as the ``mcpServers`` JSON most clients read."""
    return json.dumps({"mcpServers": {"open-motion": {
        "type": "http", "url": url,
        "headers": {"Authorization": f"Bearer {token}"}}}}, indent=2)
