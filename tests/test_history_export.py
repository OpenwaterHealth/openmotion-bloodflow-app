"""History export slots — exportScanCsv / exportScansToFolder.

Both slots resolve scans by their unique DB session id (issue #254: a
by-label lookup returns the newest session with that label, so a
duplicate label silently exported a different scan than selected).

The QML-facing slots are fire-and-forget since the GUI-freeze fix (the
work runs on a daemon worker and reports via scanCsvExportFinished /
scansExportFinished); the logic tests exercise the synchronous worker
bodies (_export_scan_csv_sync / _export_scans_sync) directly.
"""

import os
import time
from unittest.mock import MagicMock

import pytest

from motion_connector import MotionConnector
from omotion.ScanDatabase import ScanDatabase

pytestmark = pytest.mark.unit


def _connector(tmp_path, scan_db_path=None):
    iface = MagicMock()
    iface.is_device_connected.return_value = (True, True, True)
    iface.scan_workflow.running = False
    iface.scan_workflow.config_running = False
    iface.scan_db_path = scan_db_path  # MagicMock default would be truthy
    return MotionConnector(
        interface=iface, app_config={"engineeringMode": False},
        data_dir=str(tmp_path), config_dir="config",
    )


def _session(db_path, label, start, notes=None):
    db = ScanDatabase(db_path=db_path)
    sid = db.create_session(session_label=label, session_start=start,
                            session_notes=notes, session_meta={})
    db.close()
    return sid


def test_export_scans_to_folder_writes_each_and_skips_missing(
        tmp_path, monkeypatch):
    db_path = str(tmp_path / "scans.db")
    sid_a = _session(db_path, "scanA", 1.0)
    sid_b = _session(db_path, "scanB", 2.0)
    c = _connector(tmp_path, scan_db_path=db_path)

    # Mock the heavy materialize step; capture its output paths instead.
    calls = []
    import omotion.SessionPlayback as sp
    monkeypatch.setattr(
        sp, "materialize_corrected_csv",
        lambda *a, **k: calls.append(a[2]),  # a[2] == output_path
    )

    out_dir = tmp_path / "out"
    out_dir.mkdir()
    res = c._export_scans_sync(
        [sid_a, sid_b, 9999], str(out_dir))

    assert res["exported"] == 2
    assert res["skipped"] == 1            # 9999 has no DB session
    assert len(calls) == 2
    names = sorted(os.path.basename(p) for p in calls)
    assert names == ["scanA_export.csv", "scanB_export.csv"]


def test_export_scans_to_folder_isolates_per_scan_failure(
        tmp_path, monkeypatch):
    """A scan whose materialize raises is counted skipped, and the batch
    keeps going for the remaining scans."""
    db_path = str(tmp_path / "scans.db")
    sid_a = _session(db_path, "scanA", 1.0)
    sid_b = _session(db_path, "scanB", 2.0)
    c = _connector(tmp_path, scan_db_path=db_path)

    exported = []
    import omotion.SessionPlayback as sp

    def _materialize(*a, **k):
        # a[2] == output_path, ends with "<label>_export.csv"
        if os.path.basename(a[2]) == "scanA_export.csv":
            raise RuntimeError("boom")
        exported.append(a[2])

    monkeypatch.setattr(sp, "materialize_corrected_csv", _materialize)

    res = c._export_scans_sync([sid_a, sid_b], str(tmp_path))

    assert res == {"exported": 1, "skipped": 1}
    assert len(exported) == 1  # scanB still ran after scanA failed
    assert os.path.basename(exported[0]) == "scanB_export.csv"


def test_export_scans_to_folder_empty_inputs(tmp_path):
    c = _connector(tmp_path, scan_db_path=str(tmp_path / "scans.db"))
    assert c._export_scans_sync([], str(tmp_path)) == {
        "exported": 0, "skipped": 0}
    assert c._export_scans_sync([1], "") == {
        "exported": 0, "skipped": 0}


def test_export_scans_to_folder_no_db(tmp_path):
    c = _connector(tmp_path, scan_db_path=None)
    errors = []
    c.errorOccurred.connect(errors.append)
    res = c._export_scans_sync([1], str(tmp_path))
    assert res == {"exported": 0, "skipped": 0}
    assert errors  # errorOccurred was emitted


def test_export_batch_slot_is_async_and_reports_via_signal(
        tmp_path, monkeypatch):
    """The QML-facing batch slot returns immediately, runs on a worker
    thread, and reports via scansExportFinished — resolving by id."""
    db_path = str(tmp_path / "scans.db")
    sid_a = _session(db_path, "scanA", 1.0)
    c = _connector(tmp_path, scan_db_path=db_path)
    import omotion.SessionPlayback as sp
    monkeypatch.setattr(sp, "materialize_corrected_csv",
                        lambda *a, **k: None)

    results = []
    c.scansExportFinished.connect(
        lambda e, s, f: results.append((e, s, f)))
    c.exportScansToFolder([sid_a, 9999], str(tmp_path))  # 9999 missing

    # The worker's emit is queued to the main thread — pump the event
    # loop so it can deliver (exactly what the running app's loop does).
    from PyQt6.QtCore import QCoreApplication
    app = QCoreApplication.instance() or QCoreApplication([])
    deadline = time.time() + 5
    while not results and time.time() < deadline:
        app.processEvents()
        time.sleep(0.01)
    assert results == [(1, 1, str(tmp_path))]


def test_export_batch_slot_empty_inputs_signal_immediately(tmp_path):
    c = _connector(tmp_path, scan_db_path=str(tmp_path / "scans.db"))
    results = []
    c.scansExportFinished.connect(
        lambda e, s, f: results.append((e, s, f)))
    c.exportScansToFolder([], str(tmp_path))
    assert results == [(0, 0, str(tmp_path))]


# ── exportScanCsv (single-scan Save As path) ─────────────────────────
# The QML slot is async (emits scanCsvExportFinished); the logic tests
# drive the synchronous worker body _export_scan_csv_sync directly.


def test_export_scan_csv_materializes_the_given_session_id(
        tmp_path, monkeypatch):
    db_path = str(tmp_path / "scans.db")
    sid = _session(db_path, "scanA", 1.0)
    c = _connector(tmp_path, scan_db_path=db_path)

    calls = []
    import omotion.SessionPlayback as sp
    monkeypatch.setattr(
        sp, "materialize_corrected_csv",
        lambda *a, **k: calls.append(a),  # a == (db_path, sid, out_path)
    )

    out = str(tmp_path / "scanA_export.csv")
    assert c._export_scan_csv_sync(sid, out) is True
    assert len(calls) == 1
    assert calls[0][1] == sid
    assert calls[0][2] == out


def test_export_scan_csv_duplicate_labels_export_the_selected_scan(
        tmp_path, monkeypatch):
    """Regression for issue #254: two sessions sharing a label must not
    make the export fall through to the newest one — the id passed from
    the History selection wins."""
    db_path = str(tmp_path / "scans.db")
    older = _session(db_path, "dup_label", 1.0)
    newer = _session(db_path, "dup_label", 2.0)
    assert older != newer
    c = _connector(tmp_path, scan_db_path=db_path)

    exported_ids = []
    import omotion.SessionPlayback as sp
    monkeypatch.setattr(
        sp, "materialize_corrected_csv",
        lambda *a, **k: exported_ids.append(a[1]),  # a[1] == session_id
    )

    assert c._export_scan_csv_sync(older, str(tmp_path / "old.csv")) is True
    assert exported_ids == [older]  # not `newer`, which shares the label


def test_export_scan_csv_missing_session_emits_error(tmp_path, monkeypatch):
    db_path = str(tmp_path / "scans.db")
    _session(db_path, "scanA", 1.0)
    c = _connector(tmp_path, scan_db_path=db_path)

    import omotion.SessionPlayback as sp
    monkeypatch.setattr(
        sp, "materialize_corrected_csv",
        lambda *a, **k: pytest.fail("must not materialize a missing id"),
    )

    errors = []
    c.errorOccurred.connect(errors.append)
    assert c._export_scan_csv_sync(9999, str(tmp_path / "x.csv")) is False
    assert errors  # errorOccurred was emitted


def test_export_scan_csv_slot_invalid_inputs_signal_false(tmp_path):
    """The async slot guards bad inputs and reports failure via signal
    without spawning a worker."""
    c = _connector(tmp_path, scan_db_path=str(tmp_path / "scans.db"))
    results = []
    c.scanCsvExportFinished.connect(lambda ok, p: results.append((ok, p)))
    c.exportScanCsv(-1, str(tmp_path / "x.csv"))
    c.exportScanCsv(1, "")
    assert results == [(False, str(tmp_path / "x.csv")), (False, "")]


# ── Notes sidecar (#644) ─────────────────────────────────────────────
# Every exported CSV gets <csv stem>_notes.txt beside it, so the scan's
# notes (which otherwise live only in scans.db) travel with the data.


def test_export_scan_csv_writes_notes_sidecar(tmp_path, monkeypatch):
    db_path = str(tmp_path / "scans.db")
    notes = "Subject moved at 00:42.\nRight fiber reseated.\n"
    sid = _session(db_path, "scanA", 1.0, notes=notes)
    c = _connector(tmp_path, scan_db_path=db_path)
    import omotion.SessionPlayback as sp
    monkeypatch.setattr(sp, "materialize_corrected_csv",
                        lambda *a, **k: None)

    out = tmp_path / "picked name.csv"
    assert c._export_scan_csv_sync(sid, str(out)) is True
    sidecar = tmp_path / "picked name_notes.txt"
    assert sidecar.read_bytes().decode("utf-8") == notes


def test_export_scans_to_folder_writes_notes_sidecar_per_scan(
        tmp_path, monkeypatch):
    """Each scan gets its own notes file — including an empty one for a
    scan without notes, so every export is a consistent pair."""
    db_path = str(tmp_path / "scans.db")
    sid_a = _session(db_path, "scanA", 1.0, notes="notes for A")
    sid_b = _session(db_path, "scanB", 2.0)  # no notes
    c = _connector(tmp_path, scan_db_path=db_path)
    import omotion.SessionPlayback as sp
    monkeypatch.setattr(sp, "materialize_corrected_csv",
                        lambda *a, **k: None)

    out_dir = tmp_path / "out"
    out_dir.mkdir()
    assert c._export_scans_sync([sid_a, sid_b], str(out_dir)) == {
        "exported": 2, "skipped": 0}
    assert (out_dir / "scanA_export_notes.txt").read_text(
        encoding="utf-8") == "notes for A"
    assert (out_dir / "scanB_export_notes.txt").read_text(
        encoding="utf-8") == ""


def test_export_scan_csv_fails_when_notes_cannot_be_written(
        tmp_path, monkeypatch):
    """A CSV without its notes is not a complete export — report failure."""
    db_path = str(tmp_path / "scans.db")
    sid = _session(db_path, "scanA", 1.0, notes="n")
    c = _connector(tmp_path, scan_db_path=db_path)
    import omotion.SessionPlayback as sp
    monkeypatch.setattr(sp, "materialize_corrected_csv",
                        lambda *a, **k: None)
    (tmp_path / "x_notes.txt").mkdir()  # sidecar path is unwritable

    errors = []
    c.errorOccurred.connect(errors.append)
    assert c._export_scan_csv_sync(sid, str(tmp_path / "x.csv")) is False
    assert errors


def test_export_carries_quality_flag_lists(tmp_path):
    """#589/#600: quality is a ;-separated flag list that can carry the live
    contact-quality verdict. The History export (real SDK materialize, no
    mock) writes it into quality_l1 … quality_r8 as stored, and leaves the
    cells of cameras that weren't scanned empty."""
    import csv

    db_path = str(tmp_path / "scans.db")
    sid = _session(db_path, "scanQ", 1.0)
    db = ScanDatabase(db_path=db_path)
    stored = {10: "ok", 11: "ts_corrected;poor_contact", 12: "poor_contact;ambient_light"}
    db.insert_session_data_rows([
        {"session_id": sid, "cam_id": 0, "side": 0, "frame_id": fid,
         "timestamp_s": fid * 0.025, "bfi": 4.0, "bvi": 6.0, "mean": 100.0,
         "contrast": 0.2, "temp": None, "quality": quality}
        for fid, quality in stored.items()
    ])
    db.close()
    c = _connector(tmp_path, scan_db_path=db_path)

    out_dir = tmp_path / "out"
    out_dir.mkdir()
    assert c._export_scans_sync([sid], str(out_dir)) == {"exported": 1, "skipped": 0}

    with open(out_dir / "scanQ_export.csv", newline="", encoding="utf-8") as fh:
        rows = {int(r["frame_id"]): r for r in csv.DictReader(fh)}
    assert {fid: r["quality_l1"] for fid, r in rows.items()} == stored
    assert all(r["quality_r1"] == "" for r in rows.values())


# ── IMU motion columns (#807) ─────────────────────────────────────────

def _imu_connector(tmp_path, db_path, **cfg):
    c = _connector(tmp_path, scan_db_path=db_path)
    c._app_config.update(cfg)
    return c


def _capture_kwargs(monkeypatch, fake):
    import omotion.SessionPlayback as sp
    calls = []

    def _wrapped(*a, **k):
        calls.append(k)
        return fake(*a, **k)

    _wrapped.__signature__ = __import__("inspect").signature(fake)
    monkeypatch.setattr(sp, "materialize_corrected_csv", _wrapped)
    return calls


def _sdk_with_imu(db_path, session_id, output_path, *,
                  include_quality=False, include_imu=False):
    open(output_path, "w").close()


def _sdk_without_imu(db_path, session_id, output_path, *,
                     include_quality=False):
    open(output_path, "w").close()


@pytest.mark.parametrize("cfg, expect_imu", [
    ({"clinicalMode": False, "engineeringMode": False}, True),
    ({"clinicalMode": True, "engineeringMode": True}, True),
    ({"clinicalMode": True, "engineeringMode": False}, False),
])
def test_export_imu_columns_follow_the_research_gate(
        tmp_path, monkeypatch, cfg, expect_imu):
    """Research, or clinical with the engineering unlock, gets the IMU
    columns (#43 gate); a plain clinical build doesn't."""
    db_path = str(tmp_path / "scans.db")
    sid = _session(db_path, "scanA", 1.0)
    c = _imu_connector(tmp_path, db_path, **cfg)
    calls = _capture_kwargs(monkeypatch, _sdk_with_imu)

    assert c._export_scan_csv_sync(sid, str(tmp_path / "one.csv"))
    c._export_scans_sync([sid], str(tmp_path))
    assert len(calls) == 2
    for kw in calls:
        assert kw.get("include_quality") is True
        assert kw.get("include_imu", False) is expect_imu


def test_export_works_on_an_sdk_without_include_imu(tmp_path, monkeypatch):
    """An SDK whose materialize_corrected_csv predates include_imu
    still exports, without the IMU columns."""
    db_path = str(tmp_path / "scans.db")
    sid = _session(db_path, "scanA", 1.0)
    c = _imu_connector(tmp_path, db_path, clinicalMode=False)
    calls = _capture_kwargs(monkeypatch, _sdk_without_imu)

    assert c._export_scan_csv_sync(sid, str(tmp_path / "one.csv"))
    assert calls == [{"include_quality": True}]


def test_export_writes_imu_columns_end_to_end(tmp_path):
    """With the real SDK: the per-frame IMU averages stored on
    session_data come out as imu_*_left/right columns."""
    import csv
    import inspect
    from omotion.SessionPlayback import materialize_corrected_csv
    if "include_imu" not in inspect.signature(
            materialize_corrected_csv).parameters:
        pytest.skip("installed SDK predates include_imu (sdk#368)")

    db_path = str(tmp_path / "scans.db")
    db = ScanDatabase(db_path=db_path)
    sid = db.create_session(
        session_label="scanA", session_start=1.0, session_notes=None,
        session_meta={"data_semantics": "final",
                      "sdk_flags": {"reduced_mode": False}})
    db.insert_session_data_rows([
        {"session_id": sid, "side": side, "cam_id": 0, "frame_id": 10,
         "timestamp_s": 0.25, "bfi": 4.0, "bvi": 6.0, "mean": 100.0,
         "contrast": 0.02, "temp": None, "quality": "ok",
         "imu_n_samples": 1, "imu_accel_dev_g": 0.01 * (side + 1),
         "imu_gyro_dps": 2.0 * (side + 1)}
        for side in (0, 1)
    ])
    db.close()
    c = _imu_connector(tmp_path, db_path, clinicalMode=False)
    out = str(tmp_path / "scanA_export.csv")

    assert c._export_scan_csv_sync(sid, out)
    with open(out, newline="", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    assert len(rows) == 1
    assert rows[0]["imu_n_samples_left"] == "1"
    assert float(rows[0]["imu_accel_dev_g_left"]) == pytest.approx(0.01)
    assert float(rows[0]["imu_gyro_dps_right"]) == pytest.approx(4.0)
    assert float(rows[0]["bfi_l1"]) == pytest.approx(4.0)
