# tests/test_firmware_update_bootloader_errors.py
"""#798: a firmware update that meets a module in the bootloader ends with a
plain message, not the SDK's developer text, and the two cases that can be
seen up front are refused before the module is reset into DFU."""
from unittest.mock import MagicMock

import pytest

import firmware_update_errors as fue
import motion_connector
from motion_connector import MotionConnector
import omotion.firmware_update as fwu
from omotion.boot_mode import BootMode

pytestmark = pytest.mark.unit

# SDK vocabulary that must never reach the user.
_DEV_WORDS = ("acknowledge_irreversible", "handle=None", "updater_image",
              "production_image", "SWD", ".bin", "kind=")


def _assert_plain(msg):
    assert msg
    for word in _DEV_WORDS:
        assert word not in msg, f"{word!r} leaked into {msg!r}"


# ── describe_failure ──────────────────────────────────────────────────────

def test_old_bootloader_names_version_and_next_step():
    e = fwu.BootloaderChangeRequired(
        "this unit runs bootloader 1.1.0, which does not accept "
        "motion-sensor-fw-signed.bin ... acknowledge_irreversible=True",
        boot_mode=BootMode.BOOTLOADER, bootloader_version="1.1.0",
        needs=("updater_image", "acknowledge_irreversible"))
    msg = fue.describe_failure(e, "Left sensor")
    _assert_plain(msg)
    assert msg.startswith("Left sensor was not updated")
    assert "1.1.0" in msg and "Nothing was written" in msg
    assert "Power-cycle the left sensor" in msg
    assert "support" in msg


def test_signed_image_on_bare_metal_module():
    e = fwu.BootloaderChangeRequired(
        "x is a signed image for the bootloader, and this unit has no bootloader",
        boot_mode=BootMode.BARE_METAL, bootloader_version=None,
        needs=("production_image",))
    msg = fue.describe_failure(e, "Console")
    _assert_plain(msg)
    assert "doesn't have one" in msg and "Nothing was written" in msg


def test_release_without_signed_image_for_bootloader_module():
    with pytest.raises(fwu.UnsupportedReleaseError) as ei:
        fwu.resolve_asset(fwu.FirmwareKind.SENSOR, BootMode.BOOTLOADER,
                          ["motion-sensor-fw.bin"])
    msg = fue.describe_failure(ei.value, "Right sensor")
    _assert_plain(msg)
    assert "only accepts signed firmware" in msg


def test_unsupported_release_on_bare_metal_keeps_default():
    e = fwu.UnsupportedReleaseError("this release has none of ...")
    assert fue.describe_failure(e, "Console", boot_mode="bare_metal") is None


def test_dfu_already_attached_from_sdk():
    e = fwu.FirmwareUpdateError(
        "a DFU device is already attached, so the unit to update would be "
        "ambiguous. Unplug it, or pass handle=None to update the unit that "
        "is already in DFU")
    msg = fue.describe_failure(e, "Console")
    _assert_plain(msg)
    assert "already in bootloader" in msg and "Power-cycle" in msg


def test_image_rejected_by_bootloader():
    e = fwu.ImageRejectedError("the bootloader refused the download: x")
    msg = fue.describe_failure(e, "Left sensor", boot_mode=BootMode.BOOTLOADER)
    _assert_plain(msg)
    assert "rejected" in msg and "power-cycle" in msg


def test_other_bootloader_failure_is_still_worded():
    msg = fue.describe_failure(RuntimeError("DFU timeout in state 4"),
                               "Left sensor", boot_mode="bootloader")
    _assert_plain(msg)
    assert "bootloader" in msg and "app log" in msg


def test_bare_metal_failure_keeps_default():
    assert fue.describe_failure(RuntimeError("DFU write failed"),
                                "Left sensor", boot_mode="bare_metal") is None
    assert fue.describe_failure(RuntimeError("DFU write failed"),
                                "Left sensor") is None


def test_junk_boot_mode_and_version_are_ignored():
    e = fwu.BootloaderChangeRequired("x", boot_mode=BootMode.BOOTLOADER,
                                     bootloader_version=None, needs=())
    msg = fue.describe_failure(e, "Console", boot_mode=MagicMock(),
                               bootloader_version=MagicMock())
    assert "bootloader that" in msg and "Mock" not in msg


# ── read_boot_mode ────────────────────────────────────────────────────────

def test_read_boot_mode():
    h = MagicMock()
    h.get_boot_mode.return_value = BootMode.BOOTLOADER
    assert fue.read_boot_mode(h) == "bootloader"
    h.get_boot_mode.return_value = BootMode.UNKNOWN
    assert fue.read_boot_mode(h) is None
    h.get_boot_mode.side_effect = OSError("gone")
    assert fue.read_boot_mode(h) is None
    assert fue.read_boot_mode(object()) is None


# ── The flash worker ──────────────────────────────────────────────────────

def _connector(tmp_path):
    iface = MagicMock()
    iface.is_device_connected.return_value = (True, True, True)
    iface.scan_workflow.running = False
    iface.scan_workflow.config_running = False
    iface.scan_db_path = str(tmp_path / "scans.db")
    iface.get_sdk_version.return_value = "9.9.9"
    return MotionConnector(
        interface=iface,
        app_config={"engineeringMode": False, "clinicalMode": False},
        data_dir=str(tmp_path), config_dir="config",
    )


@pytest.fixture
def rig(tmp_path, monkeypatch):
    """A connector whose flash downloads into tmp_path/dl and whose updater
    is a stub recording update() calls."""
    dl = tmp_path / "dl"
    dl.mkdir()
    state = {"files": ["motion-sensor-fw-baremetal-fpga.bin",
                       "motion-console-fw-baremetal.bin"],
             "dfu": 0, "raise": None, "seen_mode": None, "bl_version": None}
    calls = []

    def download(info, dest):
        for name in state["files"]:
            (dl / name).write_bytes(b"x")
        return dl / state["files"][0]

    class _Updater:
        def __init__(self):
            self.last_boot_mode = None
            self.last_bootloader_version = None

        def update(self, handle, bin_path, progress_cb=None):
            calls.append(bin_path)
            self.last_boot_mode = state["seen_mode"]
            self.last_bootloader_version = state["bl_version"]
            if state["raise"] is not None:
                raise state["raise"]
            return MagicMock(success=True, needs_power_cycle=False)

    monkeypatch.setattr(motion_connector, "check_latest",
                        lambda kind, **_: MagicMock(tag="9.9.9"))
    monkeypatch.setattr(fwu, "download_firmware", download)
    monkeypatch.setattr(fwu, "FirmwareUpdater", _Updater)
    monkeypatch.setattr(fue, "dfu_devices_present", lambda: state["dfu"])
    monkeypatch.setattr(MotionConnector, "FLASH_INIT_SETTLE_S", 0.0)

    c = _connector(tmp_path)
    for key in ("console", "left", "right"):
        handle = MagicMock()
        handle.get_boot_mode.return_value = BootMode.BARE_METAL
        setattr(c._interface, key, handle)
    out = []
    c.firmwareUpdateFinished.connect(lambda d, ok, m: out.append((d, ok, m)))

    def flash(key):
        c._firmware_update_in_progress = key
        c._firmware_update_available[key] = True
        return c._flash_device(key)

    return c, state, calls, out, flash


def test_module_already_in_dfu_is_refused_before_reset(rig):
    c, state, calls, out, flash = rig
    state["dfu"] = 1
    assert flash("console") is False
    assert calls == [], "the console must not be reset into DFU"
    assert c.consolePowerCyclePending is False, "nothing was reset"
    _, ok, msg = out[-1]
    assert ok is False
    _assert_plain(msg)
    assert msg.startswith("Console was not updated") and "already in bootloader" in msg
    assert c._firmware_update_available["console"] is True, "still offered"


def test_bootloader_module_without_signed_image_is_refused_before_reset(rig):
    c, state, calls, out, flash = rig
    c._interface.left.get_boot_mode.return_value = BootMode.BOOTLOADER
    assert flash("left") is False
    assert calls == []
    _assert_plain(out[-1][2])
    assert "only accepts signed firmware" in out[-1][2]


def test_bootloader_module_with_signed_image_is_flashed(rig):
    c, state, calls, out, flash = rig
    state["files"].append("motion-sensor-fw-signed.bin")
    c._interface.left.get_boot_mode.return_value = BootMode.BOOTLOADER
    assert flash("left") is True
    assert len(calls) == 1
    assert out[-1][1] is True


def test_old_bootloader_refusal_is_worded(rig):
    c, state, calls, out, flash = rig
    state["files"].append("motion-sensor-fw-signed.bin")
    c._interface.right.get_boot_mode.return_value = BootMode.BOOTLOADER
    state["seen_mode"] = BootMode.BOOTLOADER
    state["bl_version"] = "1.0.4"
    state["raise"] = fwu.BootloaderChangeRequired(
        "this unit runs bootloader 1.0.4 ... acknowledge_irreversible=True",
        boot_mode=BootMode.BOOTLOADER, bootloader_version="1.0.4",
        needs=("updater_image", "acknowledge_irreversible"))
    assert flash("right") is False
    _assert_plain(out[-1][2])
    assert "1.0.4" in out[-1][2] and "Power-cycle the right sensor" in out[-1][2]


def test_boot_mode_seen_in_dfu_wins_over_the_preflight_reading(rig):
    """Firmware without OW_CMD_BOOT_INFO reads as unknown before the update;
    the SDK's DFU reading still selects the bootloader wording."""
    c, state, calls, out, flash = rig
    c._interface.left.get_boot_mode.return_value = BootMode.UNKNOWN
    state["seen_mode"] = BootMode.BOOTLOADER
    state["raise"] = fwu.FirmwareUpdateError("DFU timeout")
    assert flash("left") is False
    assert "while the module was in its bootloader" in out[-1][2]


def test_bare_metal_failure_message_is_unchanged(rig):
    c, state, calls, out, flash = rig
    state["raise"] = RuntimeError("DFU write failed")
    assert flash("left") is False
    assert out[-1][2] == "DFU write failed"
