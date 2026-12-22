# tests/test_firmware_update_orchestration.py
"""Guard logic for startFirmwareUpdate + disconnect suppression during flash."""
from unittest.mock import MagicMock

import pytest

import firmware_update_errors
import motion_connector
from motion_connector import (
    MotionConnector, RUNNING, READY, DISCONNECTED, CONSOLE_CONNECTED,
)
from omotion import ConnectionState

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _no_network_check(monkeypatch):
    # Unit tests must not hit GitHub. _maybe_check_firmware_update may spawn a
    # background thread; stub check_latest so it returns immediately with no emit.
    monkeypatch.setattr(motion_connector, "check_latest", lambda kind, **_: None)
    # Never enumerate real USB for the #798 "already in DFU" pre-check.
    monkeypatch.setattr(firmware_update_errors, "dfu_devices_present", lambda: 0)


def _connector(tmp_path, dev_mode=True, clinical=False):
    iface = MagicMock()
    iface.is_device_connected.return_value = (True, True, True)
    iface.scan_workflow.running = False
    iface.scan_workflow.config_running = False
    iface.scan_db_path = str(tmp_path / "scans.db")
    iface.get_sdk_version.return_value = "9.9.9"
    return MotionConnector(
        interface=iface,
        app_config={"engineeringMode": dev_mode, "clinicalMode": clinical},
        data_dir=str(tmp_path), config_dir="config",
    )


def _finished(c):
    out = []
    c.firmwareUpdateFinished.connect(lambda d, ok, m: out.append((d, ok, m)))
    return out


def test_refuses_in_clinical_mode(tmp_path, monkeypatch):
    """Clinical build refuses to flash firmware even with engineering mode
    unlocked and an update available (#386)."""
    c = _connector(tmp_path, dev_mode=True, clinical=True)   # eng ON, clinical
    c._state = READY
    c._firmware_update_available["left"] = True
    # Defensive: if the gate were wrong, this stops a real DFU flash from a test.
    monkeypatch.setattr(c, "_firmware_update_worker", lambda dev: None)
    monkeypatch.setattr(
        motion_connector.threading, "Thread",
        lambda **k: MagicMock(start=lambda: k["target"](*k["args"])))
    assert c.startFirmwareUpdate("left") is False


def test_allowed_in_research_without_eng(tmp_path, monkeypatch):
    """Research build flashes firmware with no engineering mode required (#386)."""
    c = _connector(tmp_path, dev_mode=False, clinical=False)  # research, eng OFF
    c._state = READY
    c._firmware_update_available["left"] = True
    started = []
    monkeypatch.setattr(c, "_firmware_update_worker", lambda dev: started.append(dev))
    monkeypatch.setattr(
        motion_connector.threading, "Thread",
        lambda **k: MagicMock(start=lambda: k["target"](*k["args"])))
    assert c.startFirmwareUpdate("left") is True
    assert c._firmware_update_in_progress == "left"
    assert started == ["left"]


def test_refuses_during_scan(tmp_path):
    c = _connector(tmp_path)
    c._firmware_update_available["left"] = True
    c._state = RUNNING
    out = _finished(c)
    assert c.startFirmwareUpdate("left") is False
    assert out and out[0][1] is False and "scan" in out[0][2].lower()


def test_refuses_when_no_update_available(tmp_path):
    c = _connector(tmp_path)
    c._state = READY
    c._firmware_update_available["left"] = False
    assert c.startFirmwareUpdate("left") is False


def test_refuses_second_concurrent_update(tmp_path):
    c = _connector(tmp_path)
    c._state = READY
    c._firmware_update_available["left"] = True
    c._firmware_update_in_progress = "console"   # already flashing
    out = _finished(c)
    assert c.startFirmwareUpdate("left") is False
    assert out and "in progress" in out[0][2].lower()


def test_disconnect_suppressed_during_flash(tmp_path):
    c = _connector(tmp_path)
    handle = MagicMock(); handle.name = "console"
    handle.get_hardware_id.return_value = "DEAD"
    handle.get_version.return_value = "v1.0.0"
    c._interface.console = handle
    # cache a version, then start "flashing"
    c._log_device_stats("console")
    c._consoleConnected = True
    c._state = CONSOLE_CONNECTED
    c._firmware_update_in_progress = "console"

    c._on_handle_state_changed_impl(
        handle, ConnectionState.CONNECTED, ConnectionState.DISCONNECTED, "dfu")

    assert c.consoleFirmwareVersion == "v1.0.0", "expected DFU drop must not clear version"
    assert c._consoleConnected is True, "DFU disconnect must not clear the connected flag"
    assert c._state != DISCONNECTED, "state machine must not transition during a flash"


def _run_worker(tmp_path, monkeypatch, phases, needs_power_cycle, device="left"):
    """Run the flash worker inline against a stubbed SDK updater that reports
    ``phases`` and then returns a 1.14.0-style FirmwareUpdateResult (#739)."""
    import omotion.firmware_update as fwu
    from omotion.dfu.progress import DFUProgress

    c = _connector(tmp_path, dev_mode=False)
    monkeypatch.setattr(motion_connector, "check_latest",
                        lambda kind, **_: MagicMock(tag="9.9.9"))
    monkeypatch.setattr(fwu, "download_firmware",
                        lambda info, dest: tmp_path / "fw.bin")

    class _Updater:
        def update(self, handle, bin_path, progress_cb=None):
            for phase in phases:
                progress_cb(DFUProgress(phase=phase, percent=None, bytes_written=None,
                                        message="raw SDK text", elapsed_s=0.0))
            return MagicMock(success=True, needs_power_cycle=needs_power_cycle)

    monkeypatch.setattr(fwu, "FirmwareUpdater", _Updater)
    progress = []
    c.firmwareUpdateProgress.connect(lambda d, s, p, m: progress.append((s, m)))
    out = _finished(c)
    c._firmware_update_in_progress = device
    c._firmware_update_worker(device)
    _run_worker.connector = c
    return dict(progress), out


def test_power_cycle_wait_tells_the_user(tmp_path, monkeypatch):
    """update() blocks while it waits for a manual power-cycle; the status
    line must say so instead of showing the bare phase name."""
    progress, out = _run_worker(tmp_path, monkeypatch,
                                ["verify", "wait", "power_cycle"], False)
    assert progress["verify"] == "Verifying"
    assert "restart" in progress["wait"].lower()
    assert "power-cycle" in progress["power_cycle"].lower()
    assert out == [("left", True,
                    "Firmware updated. The device restarted with the new version.")]


def test_finished_message_follows_needs_power_cycle(tmp_path, monkeypatch):
    _, out = _run_worker(tmp_path, monkeypatch, ["download"], True)
    assert out[0][1] is True and "power-cycle" in out[0][2].lower()


def test_console_flash_asks_for_power_cycle_and_marks_it_pending(tmp_path, monkeypatch):
    """#767: a console update ends with the safety FPGAs latched until a
    power cycle, even when the console restarted on its own."""
    _, out = _run_worker(tmp_path, monkeypatch, ["download"], False, device="console")
    c = _run_worker.connector
    assert out[0][0] == "console" and out[0][1] is True
    assert "power-cycle the console" in out[0][2].lower()
    assert c.consolePowerCyclePending is True


def test_sensor_flash_does_not_mark_console_power_cycle(tmp_path, monkeypatch):
    _run_worker(tmp_path, monkeypatch, ["download"], False)
    assert _run_worker.connector.consolePowerCyclePending is False


def test_console_power_cycle_is_marked_before_the_flash_runs(tmp_path, monkeypatch):
    """update() returns only after the console is back, by which time its
    telemetry has already reported the latch: the flag must be set first."""
    import omotion.firmware_update as fwu
    c = _connector(tmp_path, dev_mode=False)
    monkeypatch.setattr(motion_connector, "check_latest",
                        lambda kind, **_: MagicMock(tag="9.9.9"))
    monkeypatch.setattr(fwu, "download_firmware", lambda info, dest: tmp_path / "fw.bin")
    seen, toasts = [], []
    c.notificationRequested.connect(lambda n: toasts.append(n.get("tag")))

    class _Updater:
        def update(self, handle, bin_path, progress_cb=None):
            seen.append((c.consolePowerCyclePending, list(toasts)))
            raise RuntimeError("DFU write failed")

    monkeypatch.setattr(fwu, "FirmwareUpdater", _Updater)
    c._firmware_update_in_progress = "console"
    c._firmware_update_worker("console")
    assert seen == [(True, [])], "pending before the flash, but no prompt mid-flash"
    assert c.consolePowerCyclePending is True, "a failed flash still reset the MCU"
    assert "console_power_cycle" in toasts, "asked once the flash ended"
