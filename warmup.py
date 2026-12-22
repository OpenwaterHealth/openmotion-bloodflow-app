"""Warm-up mode (1.7): run the cameras with the laser held off before the
first scan or check of an app launch.

While warm-up is owed, the console is *held* from the moment it connects:

* the TA laser trigger is not fired: the warm-up capture runs the console
  trigger with ``EnableTaTrigger: false``, so the console still sends frame
  sync at the scan rate (the cameras run exactly as in a scan) but the TA
  trigger buffer (``nTRIG``) stays disabled and no laser pulse fires;
* the seed laser's CW current is set to 0 (``SEED_CW_GAIN``). The seed FPGA
  starts its CW current at reset (registers.v: ~140 mA) and the console
  firmware then writes the stored operating point, so without this write
  the seed is warming up from console power-on. It is written only after
  the console's FPGA attestation has finished, because the firmware writes
  the operating point again when attestation completes;
* the laser-driver load (``apply_laser_power``) and the app's TEC setpoint
  are not written;
* the console fan is set to 0 % instead of 100 %.

When the warm-up capture ends, the hold is released: TEC setpoint, fan
100 %, then the normal laser load (which writes ``SEED_CW_GAIN`` back). The
scan or check that asked for the warm-up then continues as usual.

What the app cannot hold off: the TEC. The console's ADN8831 TEC controller
regulates from power-on at the setpoint the firmware writes at boot (0 V on
the DAC), and the MCU has no shutdown line to it (console-fw
``Error_Handler``). Skipping the app's setpoint (-0.07 V on DVT) changes
the target slightly; it does not stop the TEC.

Warm-up happens once per app launch. A cancelled or failed warm-up is still
owed. Turning the setting off releases a held console at once.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Callable, Optional

logger = logging.getLogger("openmotion.bloodflow-app.warmup")

# Merged onto the interface-resolved trigger config for the warm-up capture.
# The console firmware drives nTRIG high (TA trigger disabled) when this is
# false and still generates FSYNC for the cameras (console-fw trigger.c).
WARMUP_TRIGGER_OVERRIDES = {"EnableTaTrigger": False}

WARMUP_MINUTES_DEFAULT = 5
WARMUP_MINUTES_MIN = 1
WARMUP_MINUTES_MAX = 60

# Seed CW current register (Seed FPGA, mux 1 ch 5, I2C 0x41, offset 0x04,
# 16-bit LE). Host-writable on every console firmware (it is one of
# omotion.fpga_attest.HOST_LASER_REGISTERS; its range starts at 0 mA).
SEED_CW_GAIN_NAME = "SEED_CW_GAIN"
_SEED_FALLBACK = {"mux_idx": 1, "channel": 5, "i2c_addr": 0x41, "start_address": 0x04}

# How long to wait for the console's FPGA attestation before the seed-off
# write (it takes ~6.5 s after boot; omotion.laser waits up to 15 s).
ATTEST_WAIT_S = 15.0
_ATTEST_POLL_S = 0.25

# After the warm-up scan returns, the SDK worker can take a moment to wind
# down; the next step (check or capture) is refused while it is running.
IDLE_WAIT_S = 10.0


def warmup_minutes(value: Any) -> int:
    """The configured warm-up length in whole minutes, clamped to
    ``WARMUP_MINUTES_MIN..WARMUP_MINUTES_MAX``; anything unusable gives the
    default."""
    try:
        minutes = int(round(float(value)))
    except (TypeError, ValueError):
        return WARMUP_MINUTES_DEFAULT
    return max(WARMUP_MINUTES_MIN, min(WARMUP_MINUTES_MAX, minutes))


def warmup_enabled(cfg: dict, *, service_build: bool = False) -> bool:
    """True when the setting is on and this build honours it. A plain
    clinical build ignores it: it has no engineering settings to turn it
    off from. The clinical service tool keeps it."""
    if not cfg.get("warmUpEnabled", False):
        return False
    if cfg.get("clinicalMode", False) and not service_build:
        return False
    return True


def seed_cw_gain_off_write() -> dict:
    """``console.write_i2c_packet`` kwargs that set the seed CW current to 0."""
    entry = None
    try:
        from omotion.laser import FpgaMap
        entry = FpgaMap().get_entry_by_friendly_name(SEED_CW_GAIN_NAME)
    except Exception:
        entry = None
    entry = entry or _SEED_FALLBACK
    return {
        "mux_index": entry["mux_idx"],
        "channel": entry["channel"],
        "device_addr": entry["i2c_addr"],
        "reg_addr": entry["start_address"],
        "data": bytearray(b"\x00\x00"),
    }


def wait_for_attestation(console: Any, timeout_s: float = ATTEST_WAIT_S,
                         sleep: Callable[[float], None] = time.sleep) -> None:
    """Wait until the console reports its FPGA attestation finished (pass or
    fail), or ``timeout_s``. Consoles whose firmware predates attestation
    (no boot info, or no attestation field) return at once."""
    try:
        from omotion.fpga_attest import ATTEST_FAIL, ATTEST_PASS
    except Exception:
        return
    get = getattr(console, "get_boot_info", None)
    if not callable(get):
        return
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            info = get()
        except Exception:
            return
        state = getattr(info, "fpga_attest", None) if info is not None else None
        if state is None or state in (ATTEST_PASS, ATTEST_FAIL):
            return
        if time.monotonic() >= deadline:
            logger.warning("Warm-up: FPGA attestation still running after "
                           "%.0f s; writing the seed-off register anyway",
                           timeout_s)
            return
        sleep(_ATTEST_POLL_S)


def write_seed_off(console: Any) -> bool:
    """Set the seed laser's CW current to 0. Returns True on success."""
    try:
        ok = console.write_i2c_packet(**seed_cw_gain_off_write()) is not False
    except Exception as e:
        logger.warning("Warm-up: SEED_CW_GAIN=0 write raised: %s", e)
        ok = False
    if ok:
        logger.info("Warm-up: seed laser CW current set to 0 (SEED_CW_GAIN)")
    else:
        logger.error("Warm-up: failed to set SEED_CW_GAIN=0; the seed laser "
                     "keeps its boot current during warm-up")
    return ok


class _FrameCounter:
    """Scan sink for the warm-up capture: counts camera rows and keeps
    nothing else, so the warm-up frames are discarded."""

    def __init__(self):
        self.rows = 0

    def on_scan_start(self, meta) -> None:
        pass

    def consume(self, channel: str, batch) -> None:
        if channel != "live":
            return
        try:
            self.rows += sum(1 for _ in batch.iter_rows())
        except Exception:
            pass

    def on_complete(self) -> None:
        pass


def run_warmup_capture(scan_workflow: Any, *, duration_s: float,
                       left_camera_mask: int, right_camera_mask: int,
                       stop_evt: threading.Event,
                       poll_s: float = 0.2) -> tuple[bool, str, int]:
    """Run the laser-off warm-up capture and wait for it to end.

    Returns ``(ok, error, camera_rows)``. ``ok`` is False when the capture
    was refused, failed or was cancelled (``error`` is then "Canceled")."""
    from omotion.ScanWorkflow import ScanRequest

    counter = _FrameCounter()
    request = ScanRequest(
        subject_id="warmup",
        duration_sec=max(1, int(round(duration_s))),
        left_camera_mask=int(left_camera_mask),
        right_camera_mask=int(right_camera_mask),
        sinks=[counter],
        skip_default_storage=True,
        write_corrected_csv=False,
        write_telemetry_csv=False,
        trigger_config=dict(WARMUP_TRIGGER_OVERRIDES),
    )
    if not scan_workflow.start_scan(request):
        err = getattr(scan_workflow, "last_scan_error", None) or "start refused"
        return False, f"Warm-up capture could not start: {err}", counter.rows

    canceled = False
    while scan_workflow.running:
        scan_workflow.await_complete(timeout_sec=poll_s)
        if stop_evt.is_set() and scan_workflow.running:
            canceled = True
            try:
                scan_workflow.cancel_scan()
            except Exception:
                logger.warning("Warm-up: cancel_scan raised", exc_info=True)
            scan_workflow.await_complete(timeout_sec=5.0)
            break

    if canceled or stop_evt.is_set() or getattr(scan_workflow, "last_scan_canceled", False):
        return False, "Canceled", counter.rows
    err = getattr(scan_workflow, "last_scan_error", None)
    if err:
        return False, f"Warm-up capture failed: {err}", counter.rows
    return True, "", counter.rows


def wait_until_idle(scan_workflow: Any, timeout_s: float = IDLE_WAIT_S,
                    sleep: Callable[[float], None] = time.sleep) -> bool:
    """Wait for the SDK scan worker to wind down after the warm-up capture."""
    deadline = time.monotonic() + timeout_s
    while getattr(scan_workflow, "running", False):
        if time.monotonic() >= deadline:
            return False
        sleep(0.1)
    return True


class WarmUpState:
    """Per-launch warm-up bookkeeping, owned by the connector.

    ``done``: the warm-up ran to completion this launch; never owed again.
    ``held``: the connected console is currently held (seed off, laser and
    TEC setpoint not loaded, fan off). Cleared at console disconnect.
    ``running``: the warm-up capture is in progress.
    """

    def __init__(self):
        self.done = False
        self.held = False
        self.running = False
        self.t0: Optional[float] = None
        self.duration_s = 0.0
        self.stop_evt = threading.Event()

    def owed(self, enabled: bool) -> bool:
        return enabled and not self.done

    def remaining_s(self, now: Optional[float] = None) -> int:
        if not self.running or self.t0 is None:
            return 0
        now = time.monotonic() if now is None else now
        return max(0, int(round(self.duration_s - (now - self.t0))))
