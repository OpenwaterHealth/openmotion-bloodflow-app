"""The MCP server for AI assistants (#818): protocol, access checks, the
reading and control tools, what stays out of reach, and the Research-only /
off-by-default gates."""

import http.client
import json
import re
import socket
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from omotion.ScanDatabase import ScanDatabase
from PyQt6.QtCore import QCoreApplication

import mcp_server
import mcp_tools
import motion_connector
from config import app_config
from data_sources import LiveScanSource
from motion_connector import MotionConnector
from utils.settings_store import SettingsStore

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[1]
MODERN = "2026-07-28"


@pytest.fixture
def make(tmp_path):
    """Connectors on a real scan DB, with the server on a free port."""
    made = []

    def _make(**cfg):
        iface = MagicMock()
        iface.is_device_connected.return_value = (False, False, False)
        iface.scan_workflow.running = False
        iface.scan_workflow.config_running = False
        iface.scan_db_path = str(tmp_path / "scans.db")
        iface.get_sdk_version.return_value = "9.9.9"
        cfg = {"clinicalMode": False, "mcpServerEnabled": True,
               "mcpControlEnabled": True, "mcpServerPort": 0,
               "connectionTimeoutSec": 0, **cfg}
        c = MotionConnector(
            interface=iface, app_config=cfg, baseline_config={},
            settings_store=SettingsStore(iface.scan_db_path),
            data_dir=str(tmp_path), app_version="1.7.0")
        made.append(c)
        c.apply_mcp_setting()
        return c

    yield _make
    for c in made:
        c.shutdown()


@pytest.fixture
def scan(tmp_path):
    """One 10 s scan at 10 Hz, left camera 1 and right camera 8."""
    with ScanDatabase(str(tmp_path / "scans.db")) as db:
        sid = db.create_session(
            session_label="20261201_120000_owTEST", session_start=1000.0,
            session_notes="resting", session_meta={
                "subject_id": "owTEST", "actual_duration_sec": 10.0,
                "sdk_flags": {"left_camera_mask": 1, "right_camera_mask": 128}})
        db.close_session(sid, 1012.0)
        db.insert_session_data_rows([
            dict(session_id=sid, cam_id=cam, side=side, frame_id=i,
                 timestamp_s=i / 10, bfi=float(i % 2), bvi=5.0, contrast=0.3,
                 mean=100.0, quality="ok" if i else "low_light")
            for side, cam in ((0, 0), (1, 7)) for i in range(101)])
    return sid


def _post(c, body, headers=None, token=None, path="/mcp", method="POST"):
    conn = http.client.HTTPConnection("127.0.0.1", c._mcp_server.port, timeout=5)
    token = c._mcp_token if token is None else token
    head = {"Content-Type": "application/json",
            "Authorization": f"Bearer {token}", **(headers or {})}
    data = body if isinstance(body, (bytes, str)) else json.dumps(body)
    conn.request(method, path, data, head)
    resp = conn.getresponse()
    raw = resp.read()
    conn.close()
    return resp.status, json.loads(raw) if raw else None


def _rpc(method, params=None, **extra):
    return {"jsonrpc": "2.0", "id": 1, "method": method,
            "params": params or {}, **extra}


def _modern(c, method, params=None, headers=None):
    params = dict(params or {}, _meta={
        "io.modelcontextprotocol/protocolVersion": MODERN,
        "io.modelcontextprotocol/clientCapabilities": {}})
    head = {"MCP-Protocol-Version": MODERN, "Mcp-Method": method}
    if "name" in params:
        head["Mcp-Name"] = params["name"]
    head.update(headers or {})
    return _post(c, _rpc(method, params), head)


def _call(c, tool, **args):
    status, body = _post(c, _rpc("tools/call", {"name": tool, "arguments": args}))
    assert status == 200, body
    result = body["result"]
    if result["isError"]:
        return result["content"][0]["text"]
    assert json.loads(result["content"][0]["text"]) == result["structuredContent"]
    return result["structuredContent"]


def _operate(c, tool, **args):
    """A control tool: the request waits on a worker thread while this one,
    the GUI thread, runs the queued work."""
    box = {}
    worker = threading.Thread(
        target=lambda: box.update(result=_call(c, tool, **args)))
    worker.start()
    deadline = time.monotonic() + 10
    while worker.is_alive() and time.monotonic() < deadline:
        QCoreApplication.processEvents()
        time.sleep(0.005)
    worker.join(1)
    return box["result"]


@pytest.fixture
def page():
    """Stands in for the scan page: answers the connector's requests the way
    pages/BloodFlow.qml does, and records them."""
    def attach(c, refusal="", on_action=None):
        asked = []

        def answer(request_id, action, args):
            asked.append((action, dict(args)))
            if on_action and not refusal:
                on_action(action)
            c.remoteActionAnswered(request_id, refusal)

        c.remoteActionRequested.connect(answer)
        return asked
    return attach


def _events(c, event):
    return [json.loads(d or "null") for (d,) in c._audit._conn.execute(
        "SELECT details FROM logs WHERE event_type = ? ORDER BY id", (event,))]


# ── who may connect ─────────────────────────────────────────────────────
@pytest.mark.parametrize("token", ["", "wrong", "é"])
def test_a_wrong_token_is_refused(make, token):
    c = make()
    headers = {"Authorization": f"Bearer {token}".encode("utf-8")}
    assert _post(c, _rpc("tools/list"), headers)[0] == 401


@pytest.mark.parametrize("headers", [
    {"Origin": "https://evil.example"}, {"Origin": "null"},
    {"Host": "evil.example:8765"}, {"Host": "127.0.0.1.evil.example"}])
def test_web_pages_and_rebound_hosts_are_refused(make, headers):
    assert _post(make(), _rpc("tools/list"), headers)[0] == 403


def test_a_local_origin_is_allowed(make):
    assert _post(make(), _rpc("tools/list"),
                 {"Origin": "http://localhost:6274"})[0] == 200


def test_it_listens_on_loopback_only(make):
    assert make()._mcp_server._httpd.server_address[0] == "127.0.0.1"


def test_http_errors(make):
    c = make()
    assert _post(c, "", method="GET")[0] == 405
    assert _post(c, "", method="DELETE")[0] == 405
    assert _post(c, _rpc("tools/list"), path="/other")[0] == 404
    assert _post(c, b"x" * 10, {"Content-Length": str(2 ** 21)})[0] == 413
    assert _post(c, "{not json")[1]["error"]["code"] == -32700
    assert _post(c, [_rpc("ping")])[1]["error"]["code"] == -32600


# ── protocol ────────────────────────────────────────────────────────────
@pytest.mark.parametrize("asked,answered", [
    ("2025-06-18", "2025-06-18"), ("2025-11-25", "2025-11-25"),
    ("2024-11-05", "2025-11-25")])
def test_handshake_clients(make, asked, answered):
    c = make()
    status, body = _post(c, _rpc("initialize", {
        "protocolVersion": asked, "capabilities": {},
        "clientInfo": {"name": "t", "version": "1"}}))
    assert status == 200
    assert body["result"]["protocolVersion"] == answered
    assert body["result"]["serverInfo"]["version"] == "1.7.0"
    note = {"jsonrpc": "2.0", "method": "notifications/initialized"}
    assert _post(c, note) == (202, None)
    version = {"MCP-Protocol-Version": answered}
    assert _post(c, _rpc("ping"), version)[1]["result"] == {}
    assert _post(c, _rpc("tools/list"), version)[1]["result"]["tools"]
    assert _post(c, _rpc("nope"), version)[1]["error"]["code"] == -32601


def test_stateless_clients(make):
    c = make()
    status, body = _modern(c, "server/discover")
    assert status == 200
    assert body["result"]["supportedVersions"][0] == MODERN
    assert body["result"]["resultType"] == "complete"
    listed = _modern(c, "tools/list")[1]["result"]
    assert listed["cacheScope"] == "private" and listed["ttlMs"] == 0
    called = _modern(c, "tools/call", {"name": "get_status"})[1]["result"]
    assert called["structuredContent"]["app_version"] == "1.7.0"
    encoded = {"Mcp-Name": "=?base64?Z2V0X3N0YXR1cw==?="}
    assert _modern(c, "tools/call", {"name": "get_status"}, encoded)[0] == 200


@pytest.mark.parametrize("headers,code", [
    ({"Mcp-Method": "tools/list"}, -32020), ({"Mcp-Name": "get_scan"}, -32020),
    ({"Mcp-Name": "=?base64?!?="}, -32020),
    ({"MCP-Protocol-Version": "2025-11-25"}, -32020)])
def test_headers_must_match_the_body(make, headers, code):
    status, body = _modern(make(), "tools/call", {"name": "get_status"}, headers)
    assert (status, body["error"]["code"]) == (400, code)


def test_stateless_errors(make):
    c = make()
    status, body = _modern(c, "ping")
    assert (status, body["error"]["code"]) == (404, -32601)
    status, body = _post(c, _rpc("tools/list"),
                         {"MCP-Protocol-Version": "2099-01-01"})
    assert (status, body["error"]["code"]) == (400, -32022)
    assert MODERN in body["error"]["data"]["supported"]
    status, body = _post(c, _rpc("tools/list"),
                         {"MCP-Protocol-Version": MODERN})
    assert (status, body["error"]["code"]) == (400, -32602)


# ── tools ───────────────────────────────────────────────────────────────
READ_TOOLS = ["get_status", "get_live_readings", "list_scans", "get_scan",
              "get_scan_data", "read_app_log", "read_audit_log", "get_settings"]
CONTROL_TOOLS = ["start_scan", "stop_scan", "run_contact_check", "set_subject",
                 "set_scan_notes", "change_setting", "export_scan", "show_scan"]


def test_the_tool_list_is_exactly_these(make):
    """A new tool needs a decision, not a merge: nothing here deletes a scan,
    touches the audit log, updates firmware or the app, or calibrates."""
    tools = _post(make(), _rpc("tools/list"))[1]["result"]["tools"]
    assert [t["name"] for t in tools] == READ_TOOLS + CONTROL_TOOLS
    assert [t["name"] for t in tools
            if t["annotations"]["readOnlyHint"]] == READ_TOOLS


def test_control_can_be_switched_off(make):
    c = make(mcpControlEnabled=False)
    tools = _post(c, _rpc("tools/list"))[1]["result"]["tools"]
    assert [t["name"] for t in tools] == READ_TOOLS
    body = _post(c, _rpc("tools/call", {"name": "start_scan"}))[1]
    assert body["error"]["code"] == -32602
    assert _call(c, "get_status")["control_allowed"] is False
    c.setConfig("mcpControlEnabled", True)       # applies without a relaunch
    tools = _post(c, _rpc("tools/list"))[1]["result"]["tools"]
    assert [t["name"] for t in tools] == READ_TOOLS + CONTROL_TOOLS


# ── control ─────────────────────────────────────────────────────────────
def test_start_scan_presses_the_start_button(make, page):
    c = make()
    asked = page(c, on_action=lambda _: setattr(c, "_capture_running", True))
    toasts = []
    c.notificationRequested.connect(lambda toast: toasts.append(toast["text"]))
    out = _operate(c, "start_scan", duration_s=30, left_cameras=[1, 8],
                   right_cameras=[], subject="p 07")
    assert asked == [("start_scan",
                      {"durationSec": 30, "leftMask": 129, "rightMask": 0})]
    assert (out["state"], out["subject"]) == ("running", "owP07")
    assert any("AI assistant" in text for text in toasts)
    assert _events(c, "mcp_action") == [{"tool": "start_scan", "arguments": {
        "duration_s": 30, "left_cameras": [1, 8], "right_cameras": [],
        "subject": "p 07"}}]


def test_a_refused_start_says_why_and_is_audited(make, page):
    c = make()
    page(c, refusal="The console and at least one sensor must be connected.")
    out = _operate(c, "start_scan")
    assert out == "The console and at least one sensor must be connected."
    assert _events(c, "mcp_action") == [
        {"tool": "start_scan", "arguments": {}, "refused": out}]


def test_a_start_that_fails_reports_the_apps_error(make, page):
    c = make()
    page(c, on_action=lambda _: c.notify("Laser safety check failed.", "error"))
    assert _operate(c, "start_scan") == "Laser safety check failed."


def test_without_the_scan_page_nothing_starts(make):
    assert "did not respond" in _operate(make(), "start_scan")


def test_stop_scan(make, page):
    c = make()
    c._capture_running = True
    asked = page(c, on_action=lambda _: setattr(c, "_capture_running", False))
    assert _operate(c, "stop_scan")["state"] == "stopped"
    assert asked == [("stop_scan", {})]


def test_contact_check_returns_the_result(make, page):
    c = make()
    page(c, on_action=lambda _: c.contactQualityCheckFinished.emit(
        False, "", [{"camera": "Left 3", "typeKey": "poor_contact",
                     "typeText": "Poor contact", "value": 1.234}]))
    assert _operate(c, "run_contact_check") == {
        "passed": False, "error": None, "problems": [
            {"camera": "Left 3", "problem": "Poor contact", "value": 1.23}]}


def test_subject_and_notes(make):
    c = make()
    assert _operate(c, "set_subject", subject="ab-12") == {"subject": "owAB12"}
    assert "letters or digits" in _operate(c, "set_subject", subject="--")
    _operate(c, "set_scan_notes", text="first")
    assert _operate(c, "set_scan_notes", text="second") == {
        "notes": "first\nsecond"}
    assert _operate(c, "set_scan_notes", text="only", mode="replace") == {
        "notes": "only"}
    assert c.scanNotes == "only"
    # The notes themselves stay out of the audit log.
    assert _events(c, "mcp_action")[-1]["arguments"] == {
        "text": "4 characters", "mode": "replace"}
    c._capture_running = True
    assert "during a scan" in _operate(c, "set_subject", subject="x1")


def test_change_setting(make):
    c = make(plotWindowSec=5, writeRawCsv=False)
    reloads = []
    c.remoteSettingsChanged.connect(lambda: reloads.append(1))
    assert _operate(c, "change_setting", key="plotWindowSec", value=10) == {
        "plotWindowSec": 10}
    assert _operate(c, "change_setting", key="writeRawCsv", value=True) == {
        "writeRawCsv": True}
    assert c._write_raw_csv is True and len(reloads) == 2
    assert _events(c, "settings_changed")[-2:] == [
        {"changes": {"plotWindowSec": {"old": 5, "new": 10}}},
        {"changes": {"writeRawCsv": {"old": False, "new": True}}}]
    assert _call(c, "get_settings")["settings"]["plotWindowSec"] == 10


@pytest.mark.parametrize("key, value, message", [
    ("mcpServerEnabled", False, "can't be changed"),
    ("mcpControlEnabled", False, "can't be changed"),
    ("engineeringMode", True, "can't be changed"),
    ("clinicalMode", True, "can't be changed"),
    ("forceLaserFail", True, "can't be changed"),
    ("scanDataStallTimeoutSec", 0, "can't be changed"),
    ("warmUpEnabled", True, "needs engineering mode"),
    ("plotWindowSec", "ten", "needs a value like"),
    ("plotWindowSec", 0, "between 1 and 3600"),
    ("darkMode", 1, "needs a value like"),
    ("plotViewMode", "sideways", "must be one of"),
    ("bfiColor", "red", "must look like"),
    ("bfiMax", float("nan"), "needs a value like")])
def test_settings_it_may_not_change(make, key, value, message):
    c = make()
    before = dict(c._app_config)
    out = _operate(c, "change_setting", key=key, value=value)
    assert message in out
    assert c._app_config == before


def test_engineering_settings_follow_engineering_mode(make):
    c = make(engineeringMode=True)
    assert _operate(c, "change_setting", key="warmUpMinutes", value=3) == {
        "warmUpMinutes": 3}


def test_export_scan(make, scan, tmp_path):
    c = make()
    out = _call(c, "export_scan", session_id=scan)
    assert Path(out["csv"]).parent == tmp_path / "data"
    assert Path(out["csv"]).name == "20261201_120000_owTEST_export.csv"
    assert Path(out["csv"]).stat().st_size > 0
    assert Path(out["notes"]).read_text(encoding="utf-8").strip() == "resting"
    assert "No scan" in _call(c, "export_scan", session_id=scan + 5)


def test_show_scan(make, scan, monkeypatch):
    c = make()
    opened = []
    monkeypatch.setattr(c, "loadPastScan", lambda *a: opened.append(a))
    assert _operate(c, "show_scan", session_id=scan)["showing"] == (
        "20261201_120000_owTEST")
    assert opened == [(scan, "20261201_120000_owTEST")]
    assert "No scan has run" in _operate(c, "show_scan")


def test_the_audit_log_can_be_read_and_nothing_removes_it(make, page):
    c = make()
    page(c, refusal="No scan is running.")
    _operate(c, "stop_scan")
    count = c._audit._conn.execute("SELECT COUNT(*) FROM logs").fetchone()[0]
    entries = _call(c, "read_audit_log", event_type="mcp_action")["entries"]
    assert [e["details"]["tool"] for e in entries] == ["stop_scan"]
    assert entries[0]["event"] == "mcp_action" and entries[0]["time"]
    # Reading adds an entry, like opening the log in the app does.
    assert _events(c, "audit_log_viewed")[-1]["source"] == "mcp"
    after = c._audit._conn.execute("SELECT COUNT(*) FROM logs").fetchone()[0]
    assert after == count + 1


def test_status_carries_what_an_operator_sees(make):
    c = make()
    c.noteScanSettings(129, 0, 0)
    c.notify("Left sensor disconnected.", "warning")
    c.notify("Scan saved.", "info")
    status = _call(c, "get_status")
    assert status["next_scan"] == {
        "left_cameras": [1, 8], "right_cameras": [], "duration_s": None}
    assert [m["text"] for m in status["recent_warnings_and_errors"]] == [
        "Left sensor disconnected."]
    assert status["subject"].startswith("ow")


def test_status(make):
    c = make()
    c._leftSensorConnected = True
    c._firmware_versions["left"] = "v1.2.3"
    status = _call(c, "get_status")
    assert status["devices"]["left"] == {
        "connected": True, "firmware_version": "v1.2.3", "serial_number": None}
    assert status["devices"]["console"]["connected"] is False
    assert status["scan_running"] is False and status["scan_elapsed_s"] is None


def test_list_scans(make, scan, tmp_path):
    with ScanDatabase(str(tmp_path / "scans.db")) as db:
        db.create_session(session_label="20261202_120000_owTWO",
                          session_start=2000.0)
    c = make()
    out = _call(c, "list_scans")
    assert [s["subject"] for s in out["scans"]] == ["owTWO", "owTEST"]
    assert [s["ended"] for s in out["scans"]] == [False, True]
    assert out["scans"][0]["duration_s"] is None
    assert out["scans"][1]["duration_s"] == 10.0
    assert _call(c, "list_scans", limit=1, offset=1)["scans"][0]["session_id"] == scan
    assert _call(c, "list_scans", search="REST")["total"] == 1


def test_scan_summary(make, scan):
    out = _call(make(), "get_scan", session_id=scan)
    assert out["notes"] == "resting"
    assert [(c["side"], c["camera"]) for c in out["cameras"]] == [
        ("left", 1), ("right", 8)]
    cam = out["cameras"][0]
    assert cam["samples"] == 101 and cam["end_s"] == 10.0
    assert cam["bfi"] == {"average": 0.495, "std": 0.5, "min": 0.0, "max": 1.0}
    assert cam["quality"] == {"ok": 100, "low_light": 1}


def test_scan_data(make, scan):
    c = make()
    out = _call(c, "get_scan_data", session_id=scan, points=10)
    assert [s["camera"] for s in out["series"]] == [1, 8]
    assert set(out["series"][0]) == {"side", "camera", "time_s", "bfi", "bvi"}
    assert out["series"][0]["bvi"] == [5.0] * 10
    out = _call(c, "get_scan_data", session_id=scan, metrics=["mean"],
                side="right", camera=8, start_s=2, end_s=3, points=2000)
    (series,) = out["series"]
    assert (out["start_s"], out["end_s"]) == (2.0, 3.0)
    assert series["mean"] == [100.0] * 11


def test_scan_data_size_is_capped(make, scan, monkeypatch):
    monkeypatch.setattr(mcp_tools, "MAX_VALUES", 40)
    out = _call(make(), "get_scan_data", session_id=scan, points=2000)
    assert sum(len(s["bfi"]) + len(s["bvi"]) for s in out["series"]) == 40


def test_scan_data_side_average_and_single_sample(make, tmp_path):
    with ScanDatabase(str(tmp_path / "scans.db")) as db:
        sid = db.create_session(session_label="x", session_start=1.0)
        db.insert_session_data(sid, -1, 0, 1.0, bfi=2.0)
    out = _call(make(), "get_scan_data", session_id=sid, camera=0)
    assert out["series"] == [{"side": "left", "camera": "average",
                              "time_s": [1.0], "bfi": [2.0], "bvi": [None]}]


@pytest.mark.parametrize("tool,args,message", [
    ("get_scan", {}, "Missing argument: session_id"),
    ("get_scan", {"session_id": 999}, "No scan with session_id 999."),
    ("get_scan", {"session_id": "1"}, "session_id must be of type integer"),
    ("get_scan", {"session_id": 1, "x": 1}, "Unknown argument: x"),
    ("get_scan_data", {"session_id": 1, "side": "top"},
     "side must be one of left, right"),
    ("get_scan_data", {"session_id": 1, "metrics": ["bfi; DROP"]},
     "metrics must be one of bfi, bvi, mean, contrast"),
    ("get_scan_data", {"session_id": 1, "points": 0}, "points must be at least 1"),
    ("get_scan_data", {"session_id": 1, "camera": 5},
     "The scan has no data for that selection."),
])
def test_bad_arguments_are_explained(make, scan, tool, args, message):
    assert _call(make(), tool, **args) == message


def test_unknown_tool(make):
    body = _post(make(), _rpc("tools/call", {"name": "delete_scan"}))[1]
    assert body["error"]["code"] == -32602


def test_a_tool_failure_does_not_leak_details(make, monkeypatch):
    c = make()
    monkeypatch.setattr(c._interface, "get_sdk_version",
                        MagicMock(side_effect=RuntimeError("secret path")))
    assert _call(c, "get_status") == ("get_status failed. The app log has the "
                                      "details.")


def test_live_readings(make):
    c = make()
    assert _call(c, "get_live_readings").startswith("No scan is running")
    c._capture_running = True
    assert "no camera data" in _call(c, "get_live_readings")
    source = LiveScanSource(plot_t0=0.0)
    c._live_scan_source = source
    for i in range(11):
        source.append_uncorrected("left", 0, i, float(i), float(i),
                                  float("nan"), mean=50.0)
    source.append_uncorrected("right", 7, 0, 1.0, 3.0, 3.0)
    out = _call(c, "get_live_readings", window_s=2)
    left, right = out["cameras"]
    assert (out["scan_time_s"], left["camera"], right["camera"]) == (10.0, 1, 8)
    assert left["bfi"] == {"latest": 10.0, "average": 9.0}
    assert left["bvi"] == {"latest": None, "average": None}
    # A camera that stopped sending has no current value.
    assert right["bfi"] == {"latest": None, "average": None}
    assert right["last_sample_s"] == 1.0
    c._capture_running = False
    c._live_scan_source = None
    source.release()


def test_app_log_needs_engineering_mode(make, tmp_path):
    c = make()
    log = tmp_path / "app.log"
    log.write_text("one\nTWO x\nthree x\n", encoding="utf-8")
    c._log_path = str(log)
    assert "needs engineering mode" in _call(c, "read_app_log")
    c._app_config["engineeringMode"] = True
    assert _call(c, "read_app_log", lines=1, search="X") == {
        "lines": ["three x"], "matching_lines": 2, "searched_whole_log": True}


def test_reading_scans_is_audited(make, scan):
    c = make()
    _call(c, "get_status")
    _call(c, "list_scans")
    _call(c, "get_scan", session_id=scan)
    _call(c, "get_scan_data", session_id=scan)
    assert _events(c, "mcp_scan_data_read") == [
        {"tool": "list_scans"}, {"tool": "get_scan", "session_id": scan},
        {"tool": "get_scan_data", "session_id": scan}]


# ── switch, token, build variant ────────────────────────────────────────
def test_off_by_default_and_toggled_live(make):
    assert app_config.APP_CONFIG["mcpServerEnabled"] is False
    assert app_config.tier_of("mcpServerPort") == app_config.CONSTANT
    c = make(mcpServerEnabled=False)
    assert not c.mcpServerRunning and c.mcpServerUrl == ""
    c.setConfig("mcpServerEnabled", True)
    port = c._mcp_server.port
    assert c.mcpServerUrl == f"http://127.0.0.1:{port}/mcp"
    c.saveConfigs({"mcpServerEnabled": False})
    assert not c.mcpServerRunning
    with pytest.raises(OSError):
        socket.create_connection(("127.0.0.1", port), timeout=1)


def test_a_taken_port_is_reported(make):
    with socket.socket() as other:
        other.bind(("127.0.0.1", 0))
        other.listen()
        port = other.getsockname()[1]
        c = make(mcpServerPort=port)
    assert not c.mcpServerRunning
    assert str(port) in c.mcpServerError
    c.setConfig("mcpServerEnabled", False)
    assert c.mcpServerError == ""


def test_the_token_survives_a_relaunch_and_can_be_reset(make):
    c = make()
    old = c._mcp_token
    assert len(old) >= 32
    again = make()
    assert again._mcp_token == old
    again.resetMcpToken()
    assert again._mcp_token != old
    assert _post(again, _rpc("ping"), token=old)[0] == 401
    assert _post(again, _rpc("ping"))[0] == 200
    assert _events(again, "mcp_token_reset") == [None]


def test_the_token_stays_out_of_config_and_audit(make):
    c = make()
    c.setConfig("mcpServerEnabled", False)
    c.setConfig("mcpServerEnabled", True)
    assert c._mcp_token not in c._effective_config_json()
    rows = c._audit._conn.execute("SELECT details FROM logs").fetchall()
    assert not any(c._mcp_token in (r[0] or "") for r in rows)


def test_copied_setup(make, monkeypatch):
    c = make()
    copied = []
    monkeypatch.setattr(c, "copyToClipboard", copied.append)
    c.copyMcpSetup("command")
    c.copyMcpSetup("json")
    assert copied[0].startswith("claude mcp add --transport http open-motion ")
    server = json.loads(copied[1])["mcpServers"]["open-motion"]
    assert server["url"] == c.mcpServerUrl and server["url"] in copied[0]
    assert server["headers"]["Authorization"] == f"Bearer {c._mcp_token}"
    assert c._mcp_token in copied[0]


@pytest.mark.parametrize("without_module", [False, True])
def test_never_in_clinical(make, monkeypatch, without_module):
    if without_module:     # what a clinical exe looks like
        monkeypatch.setattr(motion_connector, "mcp_tools", None)
    c = make(clinicalMode=not without_module)
    assert c.mcpServerAvailable is False
    assert c.mcpServerRunning is False
    c.resetMcpToken()
    c.copyMcpSetup("command")
    assert c._mcp_token == ""


def test_builds_leave_it_out_of_clinical():
    src = (REPO_ROOT / "motion_connector.py").read_text(encoding="utf-8")
    assert re.search(r"if _CLINICAL_BUILD:\n    mcp_tools = None\nelse:\n"
                     r"    try:\n        import mcp_tools\n", src)
    assert src.count("import mcp_tools") == 1 and "import mcp_server" not in src
    spec = (REPO_ROOT / "openwater.spec").read_text(encoding="utf-8")
    assert re.search(r'if _is_clinical:\n(?:    .*\n)*?'
                     r'    _excludes \+= \["mcp_server", "mcp_tools"\]', spec)
    ps1 = (REPO_ROOT / "scripts" / "build_nuitka.ps1").read_text(
        encoding="utf-8-sig")
    assert ('if ($Variant -eq "clinical") { $args += '
            '"--nofollow-import-to=mcp_server,mcp_tools" }') in ps1


def test_the_server_module_refuses_an_empty_token():
    with pytest.raises(ValueError):
        mcp_server.McpServer(SimpleNamespace(), "", 0)
