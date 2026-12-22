"""SNIRF export (snirf_export.py, #820) and its History-export wiring.

Builds a small scans.db with the SDK's ScanDatabase, exports it and reads
the file back with h5py.
"""

import os
from unittest.mock import MagicMock

import numpy as np
import pytest

h5py = pytest.importorskip("h5py")

import snirf_export  # noqa: E402
from omotion.ScanDatabase import ScanDatabase  # noqa: E402

pytestmark = pytest.mark.unit

RATE = 40.0
LABEL = "20261103_120000_SUBJ-7"


def _make_session(db_path, *, n_frames=50, first_fid=10, drop_fids=(),
                  left_cams=range(8), right_cams=range(4), imu=True,
                  reduced=False):
    """One session with predictable values: bfi = side*10 + cam + k/1000,
    bvi = -bfi/2, contrast = 0.3, mean = 100 + channel, temp = 40 + cam."""
    db = ScanDatabase(db_path=db_path)
    sid = db.create_session(
        session_label=LABEL, session_start=1762171200.0,  # 2025-11-03T12:00Z
        session_notes="free text",
        session_meta={"subject_id": "SUBJ-7", "scan_id": "20261103_120000",
                      "operator": "op",
                      "sdk_flags": {"reduced_mode": reduced,
                                    "left_camera_mask": 255,
                                    "right_camera_mask": 15}})
    rows = []
    for k in range(n_frames):
        fid = first_fid + k
        if fid in drop_fids:
            continue
        for side, cams in ((0, left_cams), (1, right_cams)):
            for cam in cams:
                bfi = side * 10 + cam + k / 1000.0
                row = dict(session_id=sid, cam_id=cam, side=side,
                           frame_id=fid, timestamp_s=k / RATE + side * 0.002,
                           bfi=bfi, bvi=-bfi / 2, contrast=0.3,
                           mean=100.0 + side * 8 + cam, temp=40.0 + cam)
                if imu:
                    row.update(imu_n_samples=1,
                               imu_accel_dev_g=0.01 * (side + 1),
                               imu_gyro_dps=1.5)
                rows.append(row)
    db.insert_session_data_rows(rows)
    db.close()
    return sid


def _export(tmp_path, sid, db_path):
    out = str(tmp_path / "scan.snirf")
    with ScanDatabase(db_path=db_path) as db:
        snirf_export.export_session_snirf(db, sid, out, app_version="1.7.0",
                                          sdk_version="9.9.9")
    return out


def _s(ds):
    v = ds[()]
    return v.decode() if isinstance(v, bytes) else str(v)


def _aux(nirs):
    return {_s(g["name"]): g for name, g in nirs.items()
            if name.startswith("aux")}


def test_layout_metadata_and_values(tmp_path):
    db_path = str(tmp_path / "scans.db")
    sid = _make_session(db_path)
    with h5py.File(_export(tmp_path, sid, db_path), "r") as f:
        assert _s(f["formatVersion"]) == "1.1"
        nirs = f["nirs"]
        tags = nirs["metaDataTags"]
        assert _s(tags["SubjectID"]) == "SUBJ-7"
        assert _s(tags["MeasurementDate"]) == "2025-11-03"
        assert _s(tags["MeasurementTime"]) == "12:00:00Z"
        assert (_s(tags["LengthUnit"]), _s(tags["TimeUnit"]),
                _s(tags["FrequencyUnit"])) == ("mm", "s", "Hz")
        assert _s(tags["AppVersion"]) == "1.7.0"
        assert _s(tags["ScanNotes"]) == "free text"

        # data1: mean intensity as CW amplitude, 12 active cameras.
        raw = nirs["data1"]
        assert raw["dataTimeSeries"].shape == (50, 12)
        np.testing.assert_allclose(raw["dataTimeSeries"][0],
                                   100.0 + np.arange(12))
        # Row time is the earliest camera timestamp of the frame.
        np.testing.assert_allclose(raw["time"][:], np.arange(50) / RATE)
        ml = raw["measurementList9"]          # R1: 9th active channel
        assert (ml["sourceIndex"][()], ml["detectorIndex"][()],
                ml["dataType"][()], ml["wavelengthIndex"][()]) == (2, 9, 1, 1)
        assert "measurementList13" not in raw

        # data2: BFi, BVi, contrast blocks of 12 channels each.
        proc = nirs["data2"]
        assert proc["dataTimeSeries"].shape == (50, 36)
        labels = [_s(proc[f"measurementList{k}"]["dataTypeLabel"])
                  for k in range(1, 37)]
        assert labels == ["BFi"] * 12 + ["BVi"] * 12 + ["contrast"] * 12
        assert proc["measurementList1"]["dataType"][()] == 99999
        data = proc["dataTimeSeries"][:]
        assert data[5, 3] == pytest.approx(3 + 0.005)          # BFi L4
        assert data[5, 8] == pytest.approx(10 + 0.005)         # BFi R1
        assert data[5, 12 + 3] == pytest.approx(-(3 + 0.005) / 2)
        assert data[5, 24] == pytest.approx(0.3)

        probe = nirs["probe"]
        assert probe["sourcePos3D"].shape == (2, 3)
        assert probe["detectorPos3D"].shape == (16, 3)
        assert probe["detectorPos2D"].shape == (16, 2)
        assert len(probe["wavelengths"]) == 1
        det = [x.decode() if isinstance(x, bytes) else x
               for x in probe["detectorLabels"][:]]
        assert det[0] == "L1" and det[15] == "R8"

        aux = _aux(nirs)
        assert set(aux) == {"frame_id", "dark_frame", "camera_temperature",
                            "imu_accel_dev", "imu_gyro"}
        np.testing.assert_array_equal(aux["frame_id"]["dataTimeSeries"][:, 0],
                                      np.arange(10, 60))
        dark = aux["dark_frame"]["dataTimeSeries"][:, 0]
        assert dark[0] == 1 and dark[1:].sum() == 0
        temp = aux["camera_temperature"]["dataTimeSeries"][:]
        assert temp.shape == (50, 16)
        assert temp[0, 2] == 42.0 and np.isnan(temp[:, 12:]).all()
        np.testing.assert_allclose(
            aux["imu_accel_dev"]["dataTimeSeries"][0], [0.01, 0.02])


def test_placeholder_geometry_is_flagged(tmp_path):
    """Until the measured geometry is entered (#820) every file must say
    its positions are placeholders."""
    db_path = str(tmp_path / "scans.db")
    sid = _make_session(db_path, n_frames=5)
    with h5py.File(_export(tmp_path, sid, db_path), "r") as f:
        status = _s(f["nirs/metaDataTags/ProbeGeometryStatus"])
        desc = _s(f["nirs/probe/coordinateSystemDescription"])
    if snirf_export.PROBE_GEOMETRY_IS_PLACEHOLDER:
        assert status == "placeholder" and "PLACEHOLDER" in desc
    else:
        assert status == "measured" and "PLACEHOLDER" not in desc


def test_dropped_frames_skip_rows_and_missing_values_are_nan(tmp_path):
    db_path = str(tmp_path / "scans.db")
    sid = _make_session(db_path, n_frames=20, drop_fids={15, 16},
                        right_cams=(), imu=False)
    db = ScanDatabase(db_path=db_path)
    db.insert_session_data_rows([dict(   # one camera with BVI but no BFI
        session_id=sid, cam_id=0, side=1, frame_id=12, timestamp_s=0.05,
        bfi=None, bvi=2.0, contrast=None, mean=50.0)])
    db.close()
    with h5py.File(_export(tmp_path, sid, db_path), "r") as f:
        nirs = f["nirs"]
        assert nirs["data1/dataTimeSeries"].shape == (18, 9)
        fids = _aux(nirs)["frame_id"]["dataTimeSeries"][:, 0]
        assert 15 not in fids and 16 not in fids
        r1 = nirs["data2/dataTimeSeries"][:, 8]          # BFi R1
        assert np.isnan(r1).all()
        bvi_r1 = nirs["data2/dataTimeSeries"][:, 9 + 8]
        assert bvi_r1[2] == 2.0 and np.isnan(bvi_r1[3])
        assert "imu_gyro" not in _aux(nirs)


def test_dark_frame_schedule():
    darks = [f for f in range(1, 1300) if snirf_export.is_dark_frame(f)]
    assert darks == [10, 601, 1201]


def test_unexportable_sessions_raise_and_leave_no_file(tmp_path):
    db_path = str(tmp_path / "scans.db")
    clinical = _make_session(db_path, n_frames=3, reduced=True)
    db = ScanDatabase(db_path=db_path)
    legacy = db.create_session(session_label="old", session_start=1.0,
                               session_notes=None, session_meta={})
    db.insert_session_data(legacy, 0, 0, 0.0, bfi=1.0, bvi=1.0)  # fid -1
    out = str(tmp_path / "x.snirf")
    with pytest.raises(ValueError):
        snirf_export.export_session_snirf(db, 9999, out)
    with pytest.raises(ValueError, match="Clinical"):
        snirf_export.export_session_snirf(db, clinical, out)
    with pytest.raises(RuntimeError):
        snirf_export.export_session_snirf(db, legacy, out)
    db.close()
    assert os.listdir(tmp_path) == ["scans.db"]


def test_file_passes_the_reference_validator(tmp_path):
    snirf = pytest.importorskip("snirf")
    db_path = str(tmp_path / "scans.db")
    sid = _make_session(db_path, n_frames=30)
    result = snirf.validateSnirf(_export(tmp_path, sid, db_path))
    assert result.is_valid()


# ── Connector wiring ───────────────────────────────────────────────────────

def _connector(tmp_path, db_path, **cfg):
    from motion_connector import MotionConnector
    iface = MagicMock()
    iface.is_device_connected.return_value = (True, True, True)
    iface.scan_workflow.running = False
    iface.scan_workflow.config_running = False
    iface.scan_db_path = db_path
    app_config = {"engineeringMode": False}
    app_config.update(cfg)
    return MotionConnector(interface=iface, app_config=app_config,
                           data_dir=str(tmp_path), config_dir="config")


def test_history_export_single_and_batch(tmp_path):
    db_path = str(tmp_path / "scans.db")
    sid = _make_session(db_path, n_frames=10)
    c = _connector(tmp_path, db_path)
    assert c.snirfExportAvailable is True

    out_dir = tmp_path / "out"
    out_dir.mkdir()
    res = c._export_scans_snirf_sync([sid, 9999], str(out_dir))
    assert res == {"exported": 1, "skipped": 1}
    assert (out_dir / f"{LABEL}.snirf").exists()

    single = str(tmp_path / "single.snirf")
    assert c._export_scans_snirf_sync([sid], {sid: single}) == {
        "exported": 1, "skipped": 0}
    assert h5py.is_hdf5(single)


def test_clinical_build_refuses(tmp_path):
    db_path = str(tmp_path / "scans.db")
    sid = _make_session(db_path, n_frames=10)
    c = _connector(tmp_path, db_path, clinicalMode=True)
    assert c.snirfExportAvailable is False
    errors = []
    c.errorOccurred.connect(errors.append)
    out = str(tmp_path / "x.snirf")
    assert c._export_scans_snirf_sync([sid], {sid: out})["exported"] == 0
    assert not os.path.exists(out)
    assert errors


def test_single_failure_reports_error(tmp_path):
    db_path = str(tmp_path / "scans.db")
    _make_session(db_path, n_frames=3)
    c = _connector(tmp_path, db_path)
    errors = []
    c.errorOccurred.connect(errors.append)
    out = str(tmp_path / "x.snirf")
    assert c._export_scans_snirf_sync([9999], {9999: out})["skipped"] == 1
    assert any("SNIRF export failed" in e for e in errors)


# ── Packaging: Research-only, kept out of the clinical bundle ──────────────

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _read(rel):
    with open(os.path.join(_ROOT, rel), encoding="utf-8") as fh:
        return fh.read()


def test_clinical_builds_leave_out_snirf_export_and_h5py():
    assert '_excludes += ["snirf_export", "h5py"]' in _read("openwater.spec")
    nuitka = _read(os.path.join("scripts", "build_nuitka.ps1"))
    assert '"--nofollow-import-to=snirf_export"' in nuitka
    assert '"--nofollow-import-to=h5py"' in nuitka


def test_connector_and_writer_import_h5py_lazily():
    """A top-level import would break the clinical build, which leaves
    both modules out, at startup."""
    for rel, names in (("motion_connector.py", ("snirf_export", "h5py")),
                       ("snirf_export.py", ("h5py",))):
        for line in _read(rel).splitlines():
            if line.startswith(("import ", "from ")):
                assert not any(n in line.split() for n in names), line
