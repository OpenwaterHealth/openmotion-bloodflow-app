"""Warm-up mode (warmup.py): the first scan or check of an app launch runs
the cameras with the laser held off for N minutes, then loads the laser,
TEC setpoint and fan and continues.

Pins: the connect-time hold (no TEC setpoint, fan 0, no laser load, seed
CW current 0 written last), the laser-off warm-up capture request (TA
trigger disabled, nothing stored), the release at the end, once per
launch, cancel keeps it owed, switching the setting off releases, and the
laser-on starts refuse a held console.
"""

import threading
import time
from unittest.mock import MagicMock

import pytest
from PyQt6.QtCore import QCoreApplication

import motion_connector
import warmup
from motion_connector import MotionConnector

pytestmark = pytest.mark.unit


def _connector(tmp_path, **cfg):
    iface = MagicMock()
    iface.is_device_connected.return_value = (True, True, True)
    iface.scan_workflow.running = False
    iface.scan_workflow.config_running = False
    iface.scan_db_path = None
    iface.console.get_version.return_value = ""
    iface.console.set_fan_speed.side_effect = lambda fan_speed: fan_speed
    iface.console.get_boot_info.return_value = None
    app_config = {"engineeringMode": False}
    app_config.update(cfg)
    conn = MotionConnector(
        interface=iface, app_config=app_config,
        data_dir=str(tmp_path), config_dir="config",
    )
    # The tests run the bring-up themselves (_console_init); keep the
    # scheduled worker from running it again while events are pumped.
    conn._start_device_init_worker = lambda name, gen: None
    conn._rightSensorConnected = False
    return conn


def _connect(conn, name="console"):
    from omotion import ConnectionState as S
    handle = MagicMock()
    handle.name = name
    conn._on_handle_state_changed_impl(handle, S.CONNECTING, S.CONNECTED, "ping_ok")


def _console_init(conn):
    conn._run_device_init("console", conn._device_connect_gen["console"])


def _pump_until(pred, timeout=5.0):
    app = QCoreApplication.instance()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents()
        if pred():
            return True
        time.sleep(0.01)
    return pred()


def _seed_off_writes(console):
    return [c for c in console.write_i2c_packet.call_args_list
            if c.kwargs.get("channel") == 5 and c.kwargs.get("reg_addr") == 0x04
            and bytes(c.kwargs.get("data")) == b"\x00\x00"]


# ── helpers ────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("value, expected", [
    (5, 5), ("10", 10), (0, 1), (-3, 1), (999, 60), (None, 5), ("x", 5), (2.6, 3),
])
def test_warmup_minutes_clamps(value, expected):
    assert warmup.warmup_minutes(value) == expected


def test_warmup_enabled_ignored_on_plain_clinical_builds():
    on = {"warmUpEnabled": True}
    assert warmup.warmup_enabled(on)
    assert not warmup.warmup_enabled({"warmUpEnabled": False})
    assert not warmup.warmup_enabled({**on, "clinicalMode": True})
    assert warmup.warmup_enabled({**on, "clinicalMode": True}, service_build=True)


def test_seed_off_write_targets_the_seed_cw_gain_register():
    from omotion.fpga_attest import HOST_LASER_REGISTERS
    from omotion.laser import FpgaMap

    entry = FpgaMap().get_entry_by_friendly_name("SEED_CW_GAIN")
    w = warmup.seed_cw_gain_off_write()
    assert (w["mux_index"], w["channel"], w["device_addr"], w["reg_addr"]) == (
        entry["mux_idx"], entry["channel"], entry["i2c_addr"], entry["start_address"])
    assert bytes(w["data"]) == b"\x00\x00"
    # Console firmware lets the host write it (the others are refused).
    assert "SEED_CW_GAIN" in HOST_LASER_REGISTERS


def test_warmup_capture_request_has_the_ta_trigger_off_and_stores_nothing():
    wf = MagicMock()
    wf.running = False
    wf.last_scan_error = None
    wf.last_scan_canceled = False
    ok, err, rows = warmup.run_warmup_capture(
        wf, duration_s=300, left_camera_mask=0x99, right_camera_mask=0x00,
        stop_evt=threading.Event())
    assert (ok, err) == (True, "")
    req = wf.start_scan.call_args[0][0]
    assert req.trigger_config == {"EnableTaTrigger": False}
    assert req.skip_default_storage is True
    assert req.write_corrected_csv is False and req.write_telemetry_csv is False
    assert req.duration_sec == 300
    assert req.disable_laser is False  # cameras on the console's frame sync
    assert len(req.sinks) == 1


def test_warmup_capture_cancel():
    wf = MagicMock()
    state = {"running": True}
    type(wf).running = property(lambda self: state["running"])
    wf.cancel_scan.side_effect = lambda: state.update(running=False)
    wf.last_scan_error = None
    stop = threading.Event()
    stop.set()
    ok, err, _ = warmup.run_warmup_capture(
        wf, duration_s=60, left_camera_mask=1, right_camera_mask=0,
        stop_evt=stop)
    assert (ok, err) == (False, "Canceled")
    wf.cancel_scan.assert_called_once()


def test_warmup_capture_refused_start():
    wf = MagicMock()
    wf.start_scan.return_value = False
    wf.last_scan_error = "busy"
    ok, err, _ = warmup.run_warmup_capture(
        wf, duration_s=60, left_camera_mask=1, right_camera_mask=0,
        stop_evt=threading.Event())
    assert not ok and "busy" in err


# ── connect-time hold ─────────────────────────────────────────────────────

def test_console_init_holds_while_a_warmup_is_owed(tmp_path):
    c = _connector(tmp_path, warmUpEnabled=True)
    console = c._interface.console
    _connect(c)
    _console_init(c)

    console.tec_voltage.assert_not_called()
    console.set_fan_speed.assert_called_once_with(fan_speed=0)
    c._interface.apply_laser_power.assert_not_called()
    assert len(_seed_off_writes(console)) == 1
    assert c._warmup.held is True
    assert c.warmUpPending is True
    assert c.consoleFanOn is False


def test_seed_off_is_written_after_the_tec_trip_step(tmp_path, monkeypatch):
    """A TEC-trip config write makes the firmware rewrite the stored seed
    current, so the seed-off write must come after it."""
    order = []
    c = _connector(tmp_path, warmUpEnabled=True)
    monkeypatch.setattr(c, "apply_tec_trip_from_config",
                        lambda iface: order.append("tec_trip"))
    c._interface.console.write_i2c_packet.side_effect = (
        lambda **kw: order.append("seed_off") or True)
    _connect(c)
    _console_init(c)
    assert order == ["tec_trip", "seed_off"]


def test_console_init_unchanged_without_warmup(tmp_path):
    c = _connector(tmp_path, warmUpEnabled=False)
    _connect(c)
    _console_init(c)
    c._interface.console.tec_voltage.assert_called_once()
    c._interface.console.set_fan_speed.assert_called_once_with(fan_speed=100)
    c._interface.apply_laser_power.assert_called_once()
    assert _seed_off_writes(c._interface.console) == []
    assert c._warmup.held is False


def test_plain_clinical_build_ignores_the_setting(tmp_path):
    c = _connector(tmp_path, warmUpEnabled=True, clinicalMode=True)
    _connect(c)
    _console_init(c)
    c._interface.apply_laser_power.assert_called_once()
    assert c._warmup.held is False


def test_console_disconnect_clears_the_hold(tmp_path):
    from omotion import ConnectionState as S
    c = _connector(tmp_path, warmUpEnabled=True)
    _connect(c)
    _console_init(c)
    handle = MagicMock()
    handle.name = "console"
    c._on_handle_state_changed_impl(handle, S.CONNECTED, S.DISCONNECTED, "lost")
    assert c._warmup.held is False
    assert c.warmUpPending is True  # still owed at the next connect


# ── the warm-up run ───────────────────────────────────────────────────────

def _run_warmup(c, monkeypatch, result=(True, "", 1234)):
    calls = []

    def fake_capture(wf, **kw):
        calls.append(kw)
        return result

    monkeypatch.setattr(motion_connector, "run_warmup_capture", fake_capture)
    monkeypatch.setattr(motion_connector, "wait_until_idle", lambda wf: True)
    finished = []
    c.warmUpFinished.connect(lambda ok, err: finished.append((ok, err)))
    started = c.startWarmUp(0x99, 0x99)
    assert started is True
    assert _pump_until(lambda: finished), "warmUpFinished never came"
    return finished[0], calls


def test_startwarmup_is_a_noop_when_none_is_owed(tmp_path):
    c = _connector(tmp_path, warmUpEnabled=False)
    _connect(c)
    _console_init(c)
    assert c.startWarmUp(0x99, 0x99) is False


def test_warmup_runs_then_releases_the_hold_once_per_launch(tmp_path, monkeypatch):
    c = _connector(tmp_path, warmUpEnabled=True, warmUpMinutes=2)
    console = c._interface.console
    c._leftSensorConnected = True
    _connect(c)
    _console_init(c)
    console.set_fan_speed.reset_mock()

    (ok, err), calls = _run_warmup(c, monkeypatch)

    assert (ok, err) == (True, "")
    assert calls[0]["duration_s"] == 120
    assert calls[0]["left_camera_mask"] == 0x99
    assert calls[0]["right_camera_mask"] == 0x00  # right sensor not connected
    console.tec_voltage.assert_called_once()
    console.set_fan_speed.assert_called_once_with(fan_speed=100)
    c._interface.apply_laser_power.assert_called_once()
    assert c._warmup.held is False and c._warmup.done is True
    assert c.warmUpPending is False and c.warmUpActive is False
    # Once per launch: a later scan goes straight on.
    assert c.startWarmUp(0x99, 0x99) is False


def test_cancelled_warmup_stays_owed_and_held(tmp_path, monkeypatch):
    c = _connector(tmp_path, warmUpEnabled=True)
    c._leftSensorConnected = True
    _connect(c)
    _console_init(c)

    (ok, err), _ = _run_warmup(c, monkeypatch, result=(False, "Canceled", 10))

    assert (ok, err) == (False, "Canceled")
    c._interface.apply_laser_power.assert_not_called()
    assert c._warmup.held is True and c.warmUpPending is True
    # Laser-on starts refuse a held console (ScanRunner warms up first).
    assert c._warmup_hold_error() is not None


def test_warmup_holds_a_console_that_was_initialized_without_it(tmp_path, monkeypatch):
    """Setting switched on after the console came up normally: the warm-up
    turns the seed and fan off before capturing."""
    c = _connector(tmp_path, warmUpEnabled=False)
    console = c._interface.console
    c._leftSensorConnected = True
    _connect(c)
    _console_init(c)
    c._app_config["warmUpEnabled"] = True

    (ok, _), _ = _run_warmup(c, monkeypatch)

    assert ok
    assert len(_seed_off_writes(console)) == 1
    fan_calls = [call.kwargs["fan_speed"] for call in console.set_fan_speed.call_args_list]
    assert fan_calls == [100, 0, 100]


def test_switching_off_releases_a_held_console(tmp_path):
    c = _connector(tmp_path, warmUpEnabled=True)
    _connect(c)
    _console_init(c)
    assert c._warmup.held

    c.setConfig("warmUpEnabled", False)

    assert _pump_until(lambda: not c._warmup.held)
    c._interface.apply_laser_power.assert_called_once()
    c._interface.console.tec_voltage.assert_called_once()
    assert c.warmUpPending is False


def test_warmup_busy_gates_other_starts(tmp_path):
    c = _connector(tmp_path, warmUpEnabled=True)
    c._warmup.running = True
    assert c._ensure_idle() == "Warm-up in progress"
    assert c.isPipelineIdle() is False


def test_warmup_keys_are_persisted_preferences():
    from config import app_config
    assert app_config.APP_CONFIG["warmUpEnabled"] is False
    assert app_config.APP_CONFIG["warmUpMinutes"] == warmup.WARMUP_MINUTES_DEFAULT
    assert {"warmUpEnabled", "warmUpMinutes"} <= app_config.PREFERENCE_KEYS
