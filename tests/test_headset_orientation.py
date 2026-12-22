"""Unit tests for the upside-down headset check (#809).

The pure verdict (headset_orientation.py) is exercised with accelerometer
means measured on the bench, and the connector wiring with a faked
interface: the CQ worker thread runs inline (test_contact_quality_mask's
_SyncThread), so runContactQualityCheck → headsetOrientationChecked →
contactQualityCheckFinished all run on the test thread.
"""
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import headset_orientation as ho
from test_contact_quality_mask import _SyncThread  # noqa: E402

pytestmark = pytest.mark.unit

# Per-side mean accel (g) from 20261119_220304_ow2PROIT's IMU CSV: a
# 13-minute bench scan worn normally, seated.
LEFT_UPRIGHT = (-0.04, -0.95, 0.24)
RIGHT_UPRIGHT = (-0.15, 0.92, 0.24)
# 20261118_233518_owTL71J2: lying back, gravity along Z.
LEFT_SUPINE = (0.16, -0.06, -0.96)
RIGHT_SUPINE = (0.39, 0.14, 0.94)


def _flip(v):
    """The same module's reading after the headset is turned upside down: it
    now sits on the other side of the head, rotated 180 degrees about the
    face normal (Z), so X and Y change sign."""
    x, y, z = v
    return (-x, -y, z)


def _raw(v):
    return [round(c * ho.ACCEL_LSB_PER_G) for c in v]


# ── pure verdict ────────────────────────────────────────────────────────────

def test_worn_normally_reads_upright():
    r = ho.assess_orientation({"left": LEFT_UPRIGHT, "right": RIGHT_UPRIGHT})
    assert r.state == ho.UPRIGHT
    assert not r.inverted


def test_upside_down_reads_inverted():
    r = ho.assess_orientation({"left": _flip(LEFT_UPRIGHT),
                               "right": _flip(RIGHT_UPRIGHT)})
    assert r.state == ho.INVERTED
    assert r.sides["left"].state == ho.INVERTED
    assert r.sides["right"].state == ho.INVERTED


@pytest.mark.parametrize("side,vec,expected", [
    ("left", LEFT_UPRIGHT, ho.UPRIGHT),
    ("left", _flip(LEFT_UPRIGHT), ho.INVERTED),
    ("right", RIGHT_UPRIGHT, ho.UPRIGHT),
    ("right", _flip(RIGHT_UPRIGHT), ho.INVERTED),
])
def test_one_module_alone_decides(side, vec, expected):
    assert ho.assess_orientation({side: vec}).state == expected


def test_lying_down_is_unknown_and_never_warns():
    r = ho.assess_orientation({"left": LEFT_SUPINE, "right": RIGHT_SUPINE})
    assert r.state == ho.UNKNOWN
    assert r.sides["left"].reason == "head not upright"


def test_modules_that_disagree_are_unknown():
    r = ho.assess_orientation({"left": LEFT_UPRIGHT,
                               "right": _flip(RIGHT_UPRIGHT)})
    assert r.state == ho.UNKNOWN


def test_one_unreadable_module_defers_to_the_other():
    r = ho.assess_orientation({"left": None, "right": _flip(RIGHT_UPRIGHT)})
    assert r.state == ho.INVERTED
    assert r.sides["left"].state == ho.UNKNOWN


@pytest.mark.parametrize("vec", [
    (0.0, -0.4, 0.0),          # far under 1 g: bad read
    (0.0, -2.0, 0.5),          # moving
    (float("nan"), -1.0, 0.0),
])
def test_implausible_readings_are_unknown(vec):
    assert ho.assess_side("left", vec).state == ho.UNKNOWN


def test_tilt_boundary():
    # 0.5 g vertical (60 degrees off upright) still decides; just under
    # does not.
    assert ho.assess_side("right", (0.0, 0.5, 0.866)).state == ho.UPRIGHT
    assert ho.assess_side("right", (0.0, 0.49, 0.87)).state == ho.UNKNOWN


def test_mean_accel_converts_raw_counts_and_skips_bad_rows():
    m = ho.mean_accel_g([[0, -2048, 1024], [0, -2048, 0], None, [1, 2]])
    assert m == pytest.approx((0.0, -1.0, 0.25))
    assert ho.mean_accel_g([]) is None


def test_read_mean_accel_skips_failed_reads(monkeypatch):
    monkeypatch.setattr("time.sleep", lambda s: None)
    sensor = MagicMock()
    sensor.imu_get_accelerometer.side_effect = [
        ValueError("bad length"), [0, 2048, 0], [0, 2048, 0], None, [0, 2048, 0],
    ]
    assert ho.read_mean_accel_g(sensor) == pytest.approx((0.0, 1.0, 0.0))
    assert sensor.imu_get_accelerometer.call_count == ho.READ_SAMPLES

    dead = MagicMock()
    dead.imu_get_accelerometer.side_effect = RuntimeError("no device")
    assert ho.read_mean_accel_g(dead) is None


def test_summary_names_each_side():
    r = ho.assess_orientation({"left": _flip(LEFT_UPRIGHT), "right": None})
    s = r.summary()
    assert s.startswith("inverted: ")
    assert "left=(" in s and "right=unread" in s


# ── connector wiring ────────────────────────────────────────────────────────

@pytest.fixture
def connector(monkeypatch):
    from motion_connector import MotionConnector

    iface = MagicMock()
    iface.scan_db_path = None  # a MagicMock path becomes a DB file in cwd (#620)
    iface.is_device_connected.return_value = (True, True, True)
    iface.scan_workflow.running = False
    iface.scan_workflow.config_running = False
    iface.contact_quality_workflow.check.return_value = SimpleNamespace(
        per_camera={}, passed=True)

    c = MotionConnector(
        interface=iface,
        app_config={"engineeringMode": False},
        data_dir=".",
        config_dir="config",
    )
    c._consoleConnected = True
    c._leftSensorConnected = True
    c._rightSensorConnected = True
    c._audit = MagicMock()

    monkeypatch.setattr("motion_connector.threading.Thread", _SyncThread)
    monkeypatch.setattr("time.sleep", lambda s: None)
    return c


def _run(connector, left, right, left_mask=0xFF, right_mask=0xFF):
    connector._interface.left.imu_get_accelerometer.return_value = left
    connector._interface.right.imu_get_accelerometer.return_value = right
    events = []
    connector.headsetOrientationChecked.connect(
        lambda state, msg: events.append(("orientation", state, msg)))
    connector.contactQualityCheckFinished.connect(
        lambda ok, err, w: events.append(("finished", ok)))
    connector.runContactQualityCheck(left_mask, right_mask)
    return events


def test_inverted_headset_warns_before_the_result_and_still_passes(connector):
    events = _run(connector, _raw(_flip(LEFT_UPRIGHT)), _raw(_flip(RIGHT_UPRIGHT)))
    assert events == [
        ("orientation", ho.INVERTED, ho.WARNING_TEXT),
        ("finished", True),
    ]
    connector._audit.log.assert_called_once()
    assert connector._audit.log.call_args[0][0] == "headset_orientation_inverted"


def test_upright_headset_sends_no_warning(connector):
    events = _run(connector, _raw(LEFT_UPRIGHT), _raw(RIGHT_UPRIGHT))
    assert events[0] == ("orientation", ho.UPRIGHT, "")
    connector._audit.log.assert_not_called()


def test_unreadable_imus_are_unknown_and_do_not_fail_the_check(connector):
    connector._interface.left.imu_get_accelerometer.side_effect = RuntimeError
    connector._interface.right.imu_get_accelerometer.side_effect = RuntimeError
    events = _run(connector, None, None)
    assert events == [("orientation", ho.UNKNOWN, ""), ("finished", True)]


def test_only_sensors_in_the_check_are_read(connector):
    connector._rightSensorConnected = False
    _run(connector, _raw(LEFT_UPRIGHT), _raw(RIGHT_UPRIGHT))
    assert connector._interface.left.imu_get_accelerometer.called
    assert not connector._interface.right.imu_get_accelerometer.called
