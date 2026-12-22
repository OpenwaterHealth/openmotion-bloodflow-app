# tests/test_firmware_update_detection.py
"""engineeringMode-gated firmware update detection on the connector."""
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import motion_connector
from motion_connector import MotionConnector
from omotion.firmware_update import FirmwareKind, LatestInfo

pytestmark = pytest.mark.unit


def _connector(tmp_path, dev_mode=False, clinical=False):
    iface = MagicMock()
    iface.is_device_connected.return_value = (False, False, False)
    iface.scan_workflow.running = False
    iface.scan_workflow.config_running = False
    iface.scan_db_path = str(tmp_path / "scans.db")
    iface.get_sdk_version.return_value = "9.9.9"
    return MotionConnector(
        interface=iface,
        app_config={"engineeringMode": dev_mode, "clinicalMode": clinical},
        data_dir=str(tmp_path), config_dir="config",
    )


def test_no_check_in_clinical_mode(tmp_path, monkeypatch):
    """Clinical build must never spawn a firmware check — even with
    engineering mode unlocked (#386)."""
    monkeypatch.setattr(motion_connector, "check_latest", lambda k, **_: None)
    c = _connector(tmp_path, dev_mode=True, clinical=True)   # eng ON, clinical
    c._firmware_versions["left"] = "v1.0.0"
    spawned = []
    monkeypatch.setattr(
        motion_connector.threading, "Thread",
        lambda **k: MagicMock(start=lambda: spawned.append(1)))
    c._maybe_check_firmware_update("left")
    assert spawned == [], "clinical build must not check firmware, even with eng mode on"


def test_check_runs_in_research_without_eng(tmp_path, monkeypatch):
    """Research build checks firmware on the stable channel with no
    engineering mode required (#386)."""
    monkeypatch.setattr(motion_connector, "check_latest", lambda k, **_: None)
    c = _connector(tmp_path, dev_mode=False, clinical=False)  # research, eng OFF
    c._firmware_versions["left"] = "v1.0.0"
    spawned = []
    monkeypatch.setattr(
        motion_connector.threading, "Thread",
        lambda **k: MagicMock(start=lambda: spawned.append(k.get("args"))))
    c._maybe_check_firmware_update("left")
    assert spawned, "research build must check firmware even with eng mode off"


def test_worker_flags_update_and_emits(tmp_path, monkeypatch):
    monkeypatch.setattr(
        motion_connector, "check_latest",
        lambda k, **_: LatestInfo(FirmwareKind.SENSOR, "1.5.0", "motion-sensor-fw.bin"),
    )
    c = _connector(tmp_path, dev_mode=True)
    c._firmware_versions["left"] = "v1.0.0"
    c._firmware_versions["right"] = "v1.5.0"  # already current
    events = []
    c.firmwareUpdateAvailable.connect(lambda d, cur, lat: events.append((d, cur, lat)))

    c._firmware_check_worker(FirmwareKind.SENSOR)

    assert c._firmware_update_available["left"] is True
    assert c._firmware_update_available["right"] is False
    assert c.leftSensorFirmwareLatest == "1.5.0"
    assert ("left", "v1.0.0", "1.5.0") in events


def test_worker_none_result_is_soft(tmp_path, monkeypatch):
    monkeypatch.setattr(motion_connector, "check_latest", lambda k, **_: None)
    c = _connector(tmp_path, dev_mode=True)
    c._firmware_versions["console"] = "v1.0.0"
    c._firmware_check_worker(FirmwareKind.CONSOLE)
    assert c._firmware_update_available["console"] is False
    assert FirmwareKind.CONSOLE not in c._firmware_checking_kinds  # cleared for retry


# ── #822: no update offer for a unit with the Openwater bootloader ──────────

def _sensor_release(monkeypatch, tag="1.5.0"):
    monkeypatch.setattr(
        motion_connector, "check_latest",
        lambda k, **_: LatestInfo(FirmwareKind.SENSOR, tag, "motion-sensor-fw.bin"),
    )


def test_bootloader_unit_gets_no_offer(tmp_path, monkeypatch):
    """An outdated module that reported boot mode "bootloader" is not offered
    the update; an equally outdated bare-metal one still is."""
    _sensor_release(monkeypatch)
    c = _connector(tmp_path)
    c._firmware_versions["left"] = "v1.0.0"
    c._firmware_versions["right"] = "v1.0.0"
    c._device_boot_modes["left"] = "bootloader"
    c._device_boot_modes["right"] = "bare_metal"
    events = []
    c.firmwareUpdateAvailable.connect(lambda d, cur, lat: events.append(d))

    c._firmware_check_worker(FirmwareKind.SENSOR)

    assert c._firmware_update_available["left"] is False
    assert c._firmware_update_available["right"] is True
    assert events == ["right"]
    assert c.leftSensorHasBootloader is True
    assert c.rightSensorHasBootloader is False
    assert c._batch_update_plan() == ["right"]


def test_unknown_boot_mode_is_offered_as_before(tmp_path, monkeypatch):
    _sensor_release(monkeypatch)
    c = _connector(tmp_path)
    c._firmware_versions["left"] = "v1.0.0"
    c._firmware_check_worker(FirmwareKind.SENSOR)
    assert c._firmware_update_available["left"] is True


def test_start_update_refused_for_bootloader_unit(tmp_path, monkeypatch):
    _sensor_release(monkeypatch)
    c = _connector(tmp_path)
    c._firmware_versions["left"] = "v1.0.0"
    c._device_boot_modes["left"] = "bootloader"
    c._firmware_check_worker(FirmwareKind.SENSOR)
    finished = []
    c.firmwareUpdateFinished.connect(lambda d, ok, msg: finished.append((d, ok)))
    assert c.startFirmwareUpdate("left") is False
    assert finished == [("left", False)]
    assert c._firmware_update_in_progress is None


@pytest.mark.parametrize("reported, expected", [
    ("bootloader", "bootloader"),
    ("bare_metal", "bare_metal"),
    (None, ""),
])
def test_boot_mode_cached_at_connect(tmp_path, reported, expected):
    c = _connector(tmp_path)
    handle = MagicMock()
    handle.get_boot_mode.return_value = reported
    c._refresh_boot_mode("left", handle)
    assert c._device_boot_modes["left"] == expected


def test_boot_mode_read_failure_is_unknown(tmp_path):
    c = _connector(tmp_path)
    handle = MagicMock()
    handle.get_boot_mode.side_effect = RuntimeError("no such command")
    c._refresh_boot_mode("console", handle)
    assert c._device_boot_modes["console"] == ""
    assert c.consoleHasBootloader is False


def test_clinical_build_never_asks_boot_mode(tmp_path):
    c = _connector(tmp_path, clinical=True)
    handle = MagicMock()
    c._refresh_boot_mode("left", handle)
    handle.get_boot_mode.assert_not_called()


def test_settings_rows_do_not_claim_up_to_date_for_bootloader_unit():
    from pathlib import Path
    qml = (Path(__file__).resolve().parent.parent
           / "components" / "SettingsModal.qml").read_text(encoding="utf-8")
    for prefix in ("console", "leftSensor", "rightSensor"):
        assert f"bootloader: MotionInterface.{prefix}HasBootloader === true" in qml
    assert "&& !bootloader" in qml
