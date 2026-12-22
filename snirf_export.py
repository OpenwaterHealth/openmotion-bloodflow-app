"""SNIRF export of a recorded scan (#820).

Writes one scan from ``scans.db`` as a SNIRF v1.1 file (the HDF5-based
fNIRS format, https://github.com/fNIRS/snirf). Research builds only: the
connector imports this module lazily, and clinical bundles carry neither it
nor h5py.

Layout of the file (one ``/nirs`` group):

``data1``  dark-subtracted mean intensity per camera, ``dataType`` 1
           (continuous-wave amplitude), unit DN.
``data2``  processed values (``dataType`` 99999), per camera: ``BFi``
           (the spec's label for a blood flow index), then ``BVi`` and
           ``contrast`` (our labels; the spec defines none for them).
``aux``    ``frame_id``, ``dark_frame``, ``camera_temperature`` (16 columns,
           L1..L8 then R1..R8) and, when the scan recorded it, the
           per-frame IMU motion (``imu_accel_dev``, ``imu_gyro``; columns
           left, right).
``probe``  one laser source and eight camera detectors per module.

Rows are the rows of the CSV export: one per frame that has at least one
value, with the earliest camera timestamp of the frame as its time. A
missing value is NaN. Only cameras that delivered data get a channel; the
probe always lists all sixteen detectors.

**The probe geometry and the wavelength below are placeholders** until the
measured values are entered (#820). Every file says so in its
``ProbeGeometryStatus`` tag and in ``coordinateSystemDescription``.
"""
from __future__ import annotations

import datetime as _dt
import json
import logging
import os
from typing import Any, Dict, List, Optional

import numpy as np

logger = logging.getLogger(__name__)

SNIRF_FORMAT_VERSION = "1.1"

SIDES = ("L", "R")
CAMS_PER_SIDE = 8
N_DETECTORS = len(SIDES) * CAMS_PER_SIDE

DATATYPE_CW_AMPLITUDE = 1
DATATYPE_PROCESSED = 99999
#: (session_data column, SNIRF dataTypeLabel) for the processed block.
PROCESSED_SIGNALS = (("bfi", "BFi"), ("bvi", "BVi"), ("contrast", "contrast"))

# Frame schedule, as documented in docs/csv-formats.md: frames 1-9 are
# warm-up, frame 10 and then every 600th frame (601, 1201, ...) is dark.
FIRST_DARK_FRAME = 10
DARK_FRAME_INTERVAL = 600

# ── Placeholders (#820) ────────────────────────────────────────────────────
# Neither repo records the optode positions or the laser wavelength. These
# values make a structurally valid file; they are NOT measurements.
PROBE_GEOMETRY_IS_PLACEHOLDER = True
LASER_WAVELENGTH_NM = 785.0
_GRID_PITCH_MM = 10.0
_MODULE_OFFSET_MM = 60.0


def _placeholder_probe() -> Dict[str, np.ndarray]:
    """Schematic layout: per module a 4 x 2 camera grid in the serpentine
    order of the contact-quality diagram (top row 1-4, bottom row 8-5) with
    the source at its centre; left module at -x, right at +x."""
    det = np.zeros((N_DETECTORS, 3))
    src = np.zeros((len(SIDES), 3))
    for s in range(len(SIDES)):
        x0 = (-1 if s == 0 else 1) * _MODULE_OFFSET_MM
        src[s] = (x0, 0.0, 0.0)
        for cam in range(CAMS_PER_SIDE):
            col = cam if cam < 4 else 7 - cam
            row = 0 if cam < 4 else 1
            det[s * CAMS_PER_SIDE + cam] = (
                x0 + (col - 1.5) * _GRID_PITCH_MM,
                (0.5 - row) * _GRID_PITCH_MM,
                0.0,
            )
    return {"source": src, "detector": det}


def detector_labels() -> List[str]:
    return [f"{s}{c + 1}" for s in SIDES for c in range(CAMS_PER_SIDE)]


def is_dark_frame(frame_id: int) -> bool:
    return frame_id == FIRST_DARK_FRAME or (
        frame_id > FIRST_DARK_FRAME
        and (frame_id - 1) % DARK_FRAME_INTERVAL == 0)


# ── Reading the scan ───────────────────────────────────────────────────────

def _decode_meta(session: Dict[str, Any]) -> Dict[str, Any]:
    meta = session.get("session_meta")
    if isinstance(meta, str):
        try:
            meta = json.loads(meta)
        except ValueError:
            meta = None
    return meta if isinstance(meta, dict) else {}


def read_session(db, session_id: int) -> Dict[str, Any]:
    """Load one session into per-frame arrays.

    Returns ``session``, ``meta``, ``frame_id`` (n,), ``time`` (n,), one
    (n, 16) array per value column (``bfi``, ``bvi``, ``contrast``, ``mean``,
    ``temp``; column = side * 8 + cam) and ``imu_accel`` / ``imu_gyro``
    ((n, 2), or None when the scan has no IMU data).

    Raises ``ValueError`` for an unknown session, a scan recorded on a
    Clinical build (side averages only) or one with no data, and
    ``RuntimeError`` for a legacy session without frame numbers.
    """
    session = db.get_session(int(session_id))
    if not session:
        raise ValueError(f"No database session found for id {session_id}.")
    meta = _decode_meta(session)
    if bool((meta.get("sdk_flags") or {}).get("reduced_mode", False)):
        raise ValueError(
            "This scan was recorded on a Clinical build and holds no "
            "per-camera data, so it can't be exported as SNIRF.")

    rows = list(db.iter_session_data(int(session_id)))
    if not rows:
        raise ValueError("This scan has no data to export.")
    if all(int(r.get("frame_id", -1)) < 0 for r in rows):
        raise RuntimeError(
            "This scan was recorded before frame numbers were stored and "
            "can't be exported.")

    frame_ids = sorted({int(r["frame_id"]) for r in rows
                        if int(r["frame_id"]) >= 0})
    index = {fid: i for i, fid in enumerate(frame_ids)}
    n = len(frame_ids)
    cols = ("bfi", "bvi", "contrast", "mean", "temp")
    out: Dict[str, Any] = {
        c: np.full((n, N_DETECTORS), np.nan) for c in cols}
    time = np.full(n, np.inf)
    accel = np.full((n, len(SIDES)), np.nan)
    gyro = np.full((n, len(SIDES)), np.nan)
    has_imu = False

    for r in rows:
        i = index.get(int(r["frame_id"]))
        side, cam = int(r["side"]), int(r["cam_id"])
        if i is None or not 0 <= cam < CAMS_PER_SIDE:
            continue
        ch = side * CAMS_PER_SIDE + cam
        for c in cols:
            v = r.get(c)
            if v is not None:
                out[c][i, ch] = float(v)
        ts = r.get("timestamp_s")
        if ts is not None and float(ts) < time[i]:
            time[i] = float(ts)
        if r.get("imu_n_samples") is not None:
            has_imu = True
            if r.get("imu_accel_dev_g") is not None:
                accel[i, side] = float(r["imu_accel_dev_g"])
            if r.get("imu_gyro_dps") is not None:
                gyro[i, side] = float(r["imu_gyro_dps"])

    # A frame holding only NULL values has no row in the CSV export either.
    keep = np.zeros(n, dtype=bool)
    for c in cols:
        keep |= np.isfinite(out[c]).any(axis=1)
    if not keep.any():
        raise ValueError("This scan has no data to export.")
    for c in cols:
        out[c] = out[c][keep]
    out.update(
        session=session, meta=meta,
        frame_id=np.asarray(frame_ids, dtype=np.int64)[keep],
        time=time[keep],
        imu_accel=accel[keep] if has_imu else None,
        imu_gyro=gyro[keep] if has_imu else None,
    )
    return out


# ── Writing the file ───────────────────────────────────────────────────────

def _put_str(group, name: str, value: Any) -> None:
    import h5py
    text = "" if value is None else str(value)
    group.create_dataset(
        name, dtype=h5py.string_dtype(encoding="utf-8", length=None),
        data=text)


def _put_str_array(group, name: str, values: List[str]) -> None:
    import h5py
    group.create_dataset(
        name, dtype=h5py.string_dtype(encoding="utf-8", length=None),
        data=np.array(values, dtype=object))


def _put_series(group, name: str, values: np.ndarray) -> None:
    arr = np.asarray(values, dtype="f8")
    if arr.ndim == 2 and arr.size:
        group.create_dataset(name, data=arr, compression="gzip",
                             compression_opts=4, shuffle=True)
    else:
        group.create_dataset(name, data=arr)


def _write_measurement(group, k: int, detector: int, data_type: int,
                       label: Optional[str] = None,
                       unit: Optional[str] = None) -> None:
    """``measurementList<k>``; ``detector`` is the 0-based column
    (side * 8 + cam). The source is the detector's own module."""
    ml = group.create_group(f"measurementList{k}")
    ml.create_dataset("sourceIndex", dtype="i4",
                      data=detector // CAMS_PER_SIDE + 1)
    ml.create_dataset("detectorIndex", dtype="i4", data=detector + 1)
    ml.create_dataset("wavelengthIndex", dtype="i4", data=1)
    ml.create_dataset("dataType", dtype="i4", data=data_type)
    ml.create_dataset("dataTypeIndex", dtype="i4", data=1)
    if label is not None:
        _put_str(ml, "dataTypeLabel", label)
    if unit is not None:
        _put_str(ml, "dataUnit", unit)


def _write_aux(nirs, j: int, name: str, values: np.ndarray,
               time: np.ndarray, unit: Optional[str] = None) -> None:
    aux = nirs.create_group(f"aux{j}")
    _put_str(aux, "name", name)
    arr = np.asarray(values, dtype="f8")
    _put_series(aux, "dataTimeSeries",
                arr.reshape(len(arr), -1))
    aux.create_dataset("time", data=np.asarray(time, dtype="f8"))
    if unit is not None:
        _put_str(aux, "dataUnit", unit)


def _measurement_datetime(session: Dict[str, Any]):
    start = session.get("session_start")
    try:
        t = _dt.datetime.fromtimestamp(float(start), tz=_dt.timezone.utc)
    except (TypeError, ValueError, OverflowError, OSError):
        return "unknown", "unknown"
    return t.strftime("%Y-%m-%d"), t.strftime("%H:%M:%S") + "Z"


def write_snirf(scan: Dict[str, Any], output_path: str, *,
                app_version: str = "", sdk_version: str = "") -> str:
    """Write a ``read_session`` result to ``output_path``. Writes
    ``<output_path>.partial`` and renames it, so a failed export never
    leaves a truncated file under the final name."""
    import h5py

    session, meta = scan["session"], scan["meta"]
    time = scan["time"]
    active = [ch for ch in range(N_DETECTORS)
              if any(np.isfinite(scan[c][:, ch]).any()
                     for c in ("mean", "bfi", "bvi", "contrast"))]
    labels = detector_labels()
    probe = _placeholder_probe()
    date, clock = _measurement_datetime(session)
    flags = meta.get("sdk_flags") or {}

    tmp_path = output_path + ".partial"
    try:
        with h5py.File(tmp_path, "w") as f:
            _put_str(f, "formatVersion", SNIRF_FORMAT_VERSION)
            nirs = f.create_group("nirs")

            tags = nirs.create_group("metaDataTags")
            for key, value in (
                ("SubjectID", meta.get("subject_id") or "unknown"),
                ("MeasurementDate", date),
                ("MeasurementTime", clock),
                ("LengthUnit", "mm"),
                ("TimeUnit", "s"),
                ("FrequencyUnit", "Hz"),
                ("ManufacturerName", "Openwater"),
                ("Model", "Open-Motion"),
                ("AppVersion", app_version),
                ("SdkVersion", sdk_version),
                ("ScanID", meta.get("scan_id") or ""),
                ("SessionLabel", session.get("session_label") or ""),
                ("Operator", meta.get("operator") or ""),
                ("LeftCameraMask", flags.get("left_camera_mask", "")),
                ("RightCameraMask", flags.get("right_camera_mask", "")),
                ("ScanNotes", session.get("session_notes") or ""),
                ("DataDescription",
                 "data1: dark-subtracted mean intensity in DN. data2: BFi "
                 "and BVi are the device's calibrated indices (nominally 0 "
                 "to 10, not clamped), contrast is the speckle contrast "
                 "corrected for dark level and shot noise. Rows flagged in "
                 "aux dark_frame hold values interpolated from the "
                 "neighbouring frames."),
                ("AuxCameraTemperatureColumns", ",".join(labels)),
                ("ProbeGeometryStatus",
                 "placeholder" if PROBE_GEOMETRY_IS_PLACEHOLDER
                 else "measured"),
            ):
                _put_str(tags, key, value)

            raw = nirs.create_group("data1")
            _put_str(raw, "name", "Mean intensity")
            _put_series(raw, "dataTimeSeries", scan["mean"][:, active])
            raw.create_dataset("time", data=time.astype("f8"))
            for k, ch in enumerate(active, start=1):
                _write_measurement(raw, k, ch, DATATYPE_CW_AMPLITUDE)

            proc = nirs.create_group("data2")
            _put_str(proc, "name", "Blood flow and volume indices")
            _put_series(proc, "dataTimeSeries", np.hstack(
                [scan[col][:, active] for col, _ in PROCESSED_SIGNALS]))
            proc.create_dataset("time", data=time.astype("f8"))
            k = 0
            for _, label in PROCESSED_SIGNALS:
                for ch in active:
                    k += 1
                    _write_measurement(proc, k, ch, DATATYPE_PROCESSED,
                                       label=label)

            p = nirs.create_group("probe")
            p.create_dataset("wavelengths", dtype="f8",
                             data=[LASER_WAVELENGTH_NM])
            p.create_dataset("sourcePos2D", data=probe["source"][:, :2])
            p.create_dataset("sourcePos3D", data=probe["source"])
            p.create_dataset("detectorPos2D", data=probe["detector"][:, :2])
            p.create_dataset("detectorPos3D", data=probe["detector"])
            _put_str_array(p, "sourceLabels", [f"S{s}" for s in SIDES])
            _put_str_array(p, "detectorLabels", labels)
            _put_str(p, "coordinateSystem", "Other")
            _put_str(p, "coordinateSystemDescription", (
                "PLACEHOLDER schematic layout and wavelength, not measured "
                "positions. " if PROBE_GEOMETRY_IS_PLACEHOLDER else "") + (
                "Module-local flat layout in mm; left module at -x, right "
                "module at +x, cameras L1..L8 and R1..R8."))

            frame_ids = scan["frame_id"]
            j = 1
            _write_aux(nirs, j, "frame_id", frame_ids, time)
            j += 1
            _write_aux(nirs, j, "dark_frame",
                       [1.0 if is_dark_frame(int(x)) else 0.0
                        for x in frame_ids], time)
            if np.isfinite(scan["temp"]).any():
                j += 1
                _write_aux(nirs, j, "camera_temperature", scan["temp"],
                           time, unit="Cel")
            if scan.get("imu_accel") is not None:
                j += 1
                _write_aux(nirs, j, "imu_accel_dev", scan["imu_accel"],
                           time, unit="g")
                j += 1
                _write_aux(nirs, j, "imu_gyro", scan["imu_gyro"], time,
                           unit="deg/s")
        os.replace(tmp_path, output_path)
    except BaseException:
        try:
            os.remove(tmp_path)
        except OSError:
            pass
        raise
    return output_path


def export_session_snirf(db, session_id: int, output_path: str, *,
                         app_version: str = "",
                         sdk_version: str = "") -> str:
    """Export one session of an open ``ScanDatabase`` to ``output_path``."""
    scan = read_session(db, session_id)
    return write_snirf(scan, output_path, app_version=app_version,
                       sdk_version=sdk_version)
