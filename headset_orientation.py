"""Is the headset on upside down? (#809)

Each sensor module has an IMU. Before a scan the connector reads both
accelerometers and asks :func:`assess_orientation` whether gravity points the
way it does when the headset is worn normally.

The two modules are mounted mirrored, so worn normally on a seated or standing
patient gravity lies along the IMU Y axis with opposite signs: about -1 g on
the left module and +1 g on the right (every IMU CSV from the November 2026
bench scans: e.g. 20261119_220304_ow2PROIT, left Y -0.95 g, right Y +0.92 g,
with a +0.3 g Z share from the head's forward tilt). Put the headset on upside
down and the modules trade sides rotated 180 degrees about the face normal,
so both Y signs flip. The check therefore needs only the sign of Y on each
side; X and Z are ignored.

It decides only when the answer is clear:

* the reading must be a static ~1 g (``MAGNITUDE_RANGE_G``): a module being
  moved or a bad read is not evidence;
* the vertical (Y) share must be at least ``MIN_VERTICAL_G``, i.e. the head
  is within ~60 degrees of upright. A patient lying down puts gravity along
  Z, where an upright and an inverted headset look the same;
* when both modules decide, they must agree (the headset is rigid). A
  disagreement means one module is not where we think it is, and that is
  not a reason to tell the operator to flip the headset.

Anything else is ``UNKNOWN`` and never warns. Pure functions, no Qt, no
device I/O: unit-tested in ``tests/test_headset_orientation.py``.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Dict, Mapping, Optional, Sequence

# Accelerometer scale: the sensor firmware runs the IMU at +/-16 g, the same
# raw counts the SDK's IMU stream converts with omotion.imu_csv.ACCEL_LSB_PER_G.
ACCEL_LSB_PER_G: float = 2048.0

# Sign of the Y axis reading (in g) on each module when the headset is worn
# the right way up. Flip both if a bench check ever shows the opposite.
UPRIGHT_Y_SIGN: Dict[str, int] = {"left": -1, "right": +1}

# Smallest |Y| (g) that counts as a decision: cos(60 deg) = 0.5.
MIN_VERTICAL_G: float = 0.5

# A static accelerometer reads 1 g; outside this band the module is moving or
# the read is bad.
MAGNITUDE_RANGE_G = (0.75, 1.25)

# Reads averaged per module. The firmware's accelerometer DLPF is 11.5 Hz,
# so reads ~20 ms apart are close to independent.
READ_SAMPLES: int = 5
READ_INTERVAL_S: float = 0.02

UPRIGHT = "upright"
INVERTED = "inverted"
UNKNOWN = "unknown"

WARNING_TEXT = (
    "The headset appears to be upside down: the left and right sensors are "
    "on the wrong sides. Turn the headset around before scanning."
)


@dataclass(frozen=True)
class SideOrientation:
    side: str
    state: str
    accel_g: Optional[tuple]      # (x, y, z) in g, None when not read
    vertical_g: float             # Y in g, signed so + means upright; NaN if unread
    reason: str = ""


@dataclass(frozen=True)
class OrientationResult:
    state: str
    sides: Dict[str, SideOrientation] = field(default_factory=dict)

    @property
    def inverted(self) -> bool:
        return self.state == INVERTED

    def summary(self) -> str:
        """One line for the log and the audit record."""
        parts = []
        for side in ("left", "right"):
            s = self.sides.get(side)
            if s is None:
                continue
            if s.accel_g is None:
                parts.append(f"{side}=unread")
                continue
            x, y, z = s.accel_g
            parts.append(
                f"{side}=({x:+.2f},{y:+.2f},{z:+.2f})g {s.state}"
                + (f" [{s.reason}]" if s.reason else "")
            )
        return f"{self.state}: " + ", ".join(parts) if parts else self.state


def mean_accel_g(samples: Sequence[Sequence[float]]) -> Optional[tuple]:
    """Average raw ``[x, y, z]`` accelerometer counts and convert to g.
    ``None`` when there are no samples."""
    rows = [tuple(float(v) for v in s) for s in samples if s is not None and len(s) == 3]
    if not rows:
        return None
    n = float(len(rows))
    return tuple(sum(r[i] for r in rows) / n / ACCEL_LSB_PER_G for i in range(3))


def read_mean_accel_g(sensor, samples: int = READ_SAMPLES,
                      interval_s: float = READ_INTERVAL_S) -> Optional[tuple]:
    """Read ``sensor.imu_get_accelerometer()`` (raw ``[x, y, z]`` counts; the
    firmware initialises the IMU at boot, so a one-shot read needs no
    ``imu_on``) a few times and return the mean in g. Failed reads are
    skipped; ``None`` when none succeeded. Blocking: call it off the GUI
    thread."""
    import time

    rows = []
    for i in range(samples):
        if i:
            time.sleep(interval_s)
        try:
            raw = sensor.imu_get_accelerometer()
        except Exception:
            continue
        if raw is not None and len(raw) == 3:
            rows.append(raw)
    return mean_accel_g(rows)


def assess_side(side: str, accel_g: Optional[Sequence[float]]) -> SideOrientation:
    """Orientation of one module from its mean accelerometer reading (g)."""
    if accel_g is None:
        return SideOrientation(side, UNKNOWN, None, math.nan, "no reading")
    x, y, z = (float(v) for v in accel_g)
    vec = (x, y, z)
    if not all(math.isfinite(v) for v in vec):
        return SideOrientation(side, UNKNOWN, vec, math.nan, "non-finite reading")
    vertical = y * UPRIGHT_Y_SIGN[side]
    mag = math.sqrt(x * x + y * y + z * z)
    lo, hi = MAGNITUDE_RANGE_G
    if not lo <= mag <= hi:
        return SideOrientation(side, UNKNOWN, vec, vertical,
                               f"|a|={mag:.2f} g, not static")
    if vertical >= MIN_VERTICAL_G:
        return SideOrientation(side, UPRIGHT, vec, vertical)
    if vertical <= -MIN_VERTICAL_G:
        return SideOrientation(side, INVERTED, vec, vertical)
    return SideOrientation(side, UNKNOWN, vec, vertical, "head not upright")


def assess_orientation(
    accel_by_side: Mapping[str, Optional[Sequence[float]]],
) -> OrientationResult:
    """Combine the per-module verdicts. ``accel_by_side`` maps "left" /
    "right" to a mean ``(x, y, z)`` in g, or ``None`` for a module that is
    absent or could not be read. Upright or inverted needs at least one
    deciding module and no module deciding the other way."""
    sides = {
        side: assess_side(side, accel_by_side.get(side))
        for side in ("left", "right") if side in accel_by_side
    }
    states = {s.state for s in sides.values()} - {UNKNOWN}
    state = states.pop() if len(states) == 1 else UNKNOWN
    return OrientationResult(state, sides)
