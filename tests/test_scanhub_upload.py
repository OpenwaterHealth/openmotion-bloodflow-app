"""ScanHub upload (#795).

Engineering mode uploads every finished scan to the lab's ScanHub server.
``utils/scanhub.py`` speaks the upload portal's resumable protocol (the one
ScanHub's ``scan-push.py`` uses); these tests run it against a small
in-process stand-in for the portal that keeps the same rules: ``/api/me``
checks the token, ``/api/status`` answers done / linked / new / partial with
an offset, ``/api/upload`` takes a chunk at exactly that offset (409 with the
right offset otherwise) and checks the sha256 on the last byte.

The connector side is tested with the same mocks as the #598 auto-export:
the gate, the token kept out of the app config, and a scan upload end to end.
"""

import hashlib
import json
import os
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import MagicMock

import pytest
from PyQt6.QtCore import Qt

from utils import scanhub

pytestmark = pytest.mark.unit

TOKEN = "tok-123"


class FakePortal:
    """Enough of ScanHub's upload/app.py to exercise the client."""

    def __init__(self):
        self.files = {}        # (uploader, collection, relpath) -> bytes
        self.parts = {}        # same key -> bytes received so far
        self.puts = 0
        self.headers_seen = []
        self.can_upload = True
        portal = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, obj):
                body = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _route(self, method):
                u = urllib.parse.urlparse(self.path)
                q = dict(urllib.parse.parse_qsl(u.query))
                portal.headers_seen.append(dict(self.headers))
                body = b""
                if method == "PUT":
                    body = self.rfile.read(int(self.headers["Content-Length"]))
                if self.headers.get("X-Upload-Token") != TOKEN:
                    return self._send(401, {"detail": "sign in"})
                if u.path == "/api/me":
                    return self._send(200, {"username": "ethan",
                                            "can_upload": portal.can_upload})
                key = (q["uploader"], q["collection"], q["path"])
                size = int(q["size"])
                if u.path == "/api/status":
                    have = portal.files.get(key)
                    if have is not None and len(have) == size:
                        return self._send(200, {"state": "done", "offset": size})
                    for data in portal.files.values():
                        if hashlib.sha256(data).hexdigest() == q.get("sha256"):
                            portal.files[key] = data
                            return self._send(200, {"state": "linked",
                                                    "offset": size})
                    off = len(portal.parts.get(key, b""))
                    return self._send(200, {"state": "partial" if off else "new",
                                            "offset": off})
                if u.path == "/api/upload":
                    portal.puts += 1
                    have = portal.parts.get(key, b"")
                    offset = int(q["offset"])
                    if offset == 0:
                        have = b""
                    if offset != len(have):
                        return self._send(409, {"state": "offset_mismatch",
                                                "offset": len(have)})
                    have += body
                    if len(have) < size:
                        portal.parts[key] = have
                        return self._send(200, {"state": "partial",
                                                "offset": len(have)})
                    portal.parts.pop(key, None)
                    if hashlib.sha256(have).hexdigest() != q["sha256"]:
                        return self._send(422, {"detail": "checksum mismatch"})
                    portal.files[key] = have
                    return self._send(200, {"state": "done", "offset": size})
                return self._send(404, {"detail": "no route"})

            def do_GET(self):
                self._route("GET")

            def do_PUT(self):
                self._route("PUT")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def portal():
    p = FakePortal()
    yield p
    p.close()


def _client(portal, token=TOKEN):
    return scanhub.ScanhubClient(portal.url, token, "bench-pc", "open-motion-app")


# ── naming ─────────────────────────────────────────────────────────────────

def test_scan_uid_follows_scanhubs_rule():
    """pipeline/scanhub/manifest.py: scan_uid(uploader, collection, folder,
    ts) = ts + '-' + sha1('<uploader>/<collection>/<folder>')[:6]."""
    digest = hashlib.sha1(b"bench-pc/open-motion-app/data").hexdigest()[:6]
    assert scanhub.scan_uid("bench-pc", "open-motion-app",
                            "20261201_041800") == f"20261201_041800-{digest}"


def test_scan_url_and_stamp():
    assert scanhub.scan_stamp("20261201_041800_SUBJ-1") == "20261201_041800"
    assert scanhub.scan_stamp("no stamp here") is None
    assert (scanhub.scan_url("http://hub:8090/", "20261201_041800-abc123")
            == "http://hub:8090/#/scan/20261201_041800-abc123")


def test_slug_matches_the_portal():
    assert scanhub.slug("Bench PC #2") == "Bench-PC-2"
    assert scanhub.slug("...") == ""


# ── protocol ───────────────────────────────────────────────────────────────

def test_send_file_chunks_and_resends_nothing_the_second_time(
        portal, tmp_path, monkeypatch):
    monkeypatch.setattr(scanhub, "CHUNK_BYTES", 1000)
    f = tmp_path / "20261201_041800_S1_export.csv"
    f.write_bytes(os.urandom(2500))
    c = _client(portal)
    assert c.check_access() == "ethan"
    state, sent = c.send_file(f, "data/" + f.name)
    assert (state, sent) == ("done", 2500)
    assert portal.puts == 3
    assert portal.files[("bench-pc", "open-motion-app",
                         "data/" + f.name)] == f.read_bytes()
    assert portal.headers_seen[-1]["X-Upload-Token"] == TOKEN

    assert c.send_file(f, "data/" + f.name) == ("done-before", 0)
    assert portal.puts == 3


def test_identical_content_is_linked_not_sent(portal, tmp_path):
    a = tmp_path / "a.csv"
    a.write_bytes(b"same bytes")
    b = tmp_path / "b.csv"
    b.write_bytes(b"same bytes")
    c = _client(portal)
    c.send_file(a, "data/a.csv")
    puts = portal.puts
    assert c.send_file(b, "data/b.csv") == ("linked", 0)
    assert portal.puts == puts


def test_resumes_at_the_servers_offset(portal, tmp_path, monkeypatch):
    """A part left by an interrupted upload is continued, not restarted."""
    monkeypatch.setattr(scanhub, "CHUNK_BYTES", 1000)
    f = tmp_path / "big.csv"
    data = os.urandom(2500)
    f.write_bytes(data)
    portal.parts[("bench-pc", "open-motion-app", "data/big.csv")] = data[:1000]
    state, sent = _client(portal).send_file(f, "data/big.csv")
    assert state == "done" and sent == 1500


def test_refused_token_says_what_to_do(portal):
    with pytest.raises(scanhub.ScanhubError, match="Account"):
        _client(portal, token="wrong").check_access()
    portal.can_upload = False
    with pytest.raises(scanhub.ScanhubError, match="cannot upload"):
        _client(portal).check_access()


def test_unreachable_server_is_a_scanhub_error(monkeypatch):
    monkeypatch.setattr(scanhub, "RETRIES", 0)
    c = scanhub.ScanhubClient("http://127.0.0.1:1", TOKEN, "pc", "coll")
    with pytest.raises(scanhub.ScanhubError, match="cannot reach"):
        c.check_access()


def test_bad_address_is_refused():
    with pytest.raises(scanhub.ScanhubError):
        scanhub.ScanhubClient("ftp://x", TOKEN, "pc", "coll")


# ── one scan ──────────────────────────────────────────────────────────────

LABEL = "20261201_041800_SUBJ-1"


def _fake_export(out_path):
    with open(out_path, "w") as fh:
        fh.write("frame_id,timestamp_s,bfi_l1\n1,0.0,1.0\n")
    notes = os.path.splitext(out_path)[0] + "_notes.txt"
    with open(notes, "w") as fh:
        fh.write("notes\n")
    return True, out_path


def test_upload_scan_sends_export_scan_files_and_log(portal, tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    (data / f"{LABEL}_left_mask66_raw.csv").write_text("raw\n")
    (data / f"{LABEL}_telemetry.csv").write_text("tele\n")
    (data / f"{LABEL}_export.csv").write_text("auto-export copy\n")
    (data / "20261201_050000_OTHER_raw.csv").write_text("other scan\n")
    (data / "scans.db").write_text("db\n")
    log = tmp_path / "open-motion-20261201_040000.log"
    log.write_text("host line\n")
    staging = tmp_path / "staging"

    up = scanhub.upload_scan(
        _client(portal), session_label=LABEL, export_csv=_fake_export,
        data_dir=str(data), staging_dir=str(staging),
        viewer_url="http://hub:8090", log_path=str(log))

    assert up.ok, (up.error, up.result.failures)
    sent = {k[2] for k in portal.files}
    assert sent == {
        f"data/{LABEL}_export.csv", f"data/{LABEL}_export_notes.txt",
        f"data/{LABEL}_left_mask66_raw.csv", f"data/{LABEL}_telemetry.csv",
        "logs/open-motion-20261201_040000.log",
    }
    # The fresh export wins over the auto-export copy of the same name.
    assert portal.files[("bench-pc", "open-motion-app",
                         f"data/{LABEL}_export.csv")].startswith(b"frame_id")
    uid = scanhub.scan_uid("bench-pc", "open-motion-app", "20261201_041800")
    assert up.url == f"http://hub:8090/#/scan/{uid}"
    assert list(staging.iterdir()) == []      # staging cleaned up


def test_upload_scan_with_no_saved_data_sends_nothing(portal, tmp_path):
    up = scanhub.upload_scan(
        _client(portal), session_label=LABEL,
        export_csv=lambda out: (False, ""), data_dir=str(tmp_path),
        staging_dir=str(tmp_path / "s"), viewer_url="http://hub")
    assert not up.ok and "no data" in up.error
    assert portal.files == {}


def test_upload_scan_keeps_going_past_a_failed_file(portal, tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    (data / f"{LABEL}_imu.csv").write_text("imu\n")
    up = scanhub.upload_scan(
        _client(portal), session_label=LABEL, export_csv=_fake_export,
        data_dir=str(data), staging_dir=str(tmp_path / "s"),
        viewer_url="http://hub", log_path=str(tmp_path / "missing.log"))
    assert up.ok
    assert ("bench-pc", "open-motion-app", f"data/{LABEL}_imu.csv") in portal.files


# ── connector ─────────────────────────────────────────────────────────────

class _Store:
    enabled = True

    def __init__(self):
        self.rows = {}

    def load(self):
        return dict(self.rows)

    def save(self, values):
        self.rows.update(values)
        return True

    def delete(self, keys):
        for k in keys:
            self.rows.pop(k, None)
        return True


def _connector(tmp_path, store=None, **cfg):
    from motion_connector import MotionConnector

    iface = MagicMock()
    iface.is_device_connected.return_value = (True, True, True)
    iface.scan_workflow.running = False
    iface.scan_workflow.config_running = False
    iface.scan_db_path = None
    config = {"engineeringMode": True, "clinicalMode": False,
              "scanhubAutoUpload": True,
              "scanhubUploadUrl": "http://127.0.0.1:1",
              "scanhubViewerUrl": "http://hub:8090",
              "scanhubCollection": "open-motion-app"}
    config.update(cfg)
    return MotionConnector(interface=iface, app_config=config,
                           data_dir=str(tmp_path), config_dir="config",
                           settings_store=store)


def test_config_defaults_and_tiers():
    from config import app_config as ac
    assert ac.APP_CONFIG["scanhubAutoUpload"] is True
    assert ac.tier_of("scanhubAutoUpload") == ac.PREFERENCE
    for key in ("scanhubUploadUrl", "scanhubViewerUrl", "scanhubCollection"):
        assert ac.tier_of(key) == ac.CONSTANT
    # The token is deliberately not a config key.
    assert "scanhubToken" not in ac.APP_CONFIG


@pytest.mark.parametrize("cfg, token", [
    ({"engineeringMode": False}, TOKEN),
    ({"clinicalMode": True}, TOKEN),
    ({"scanhubAutoUpload": False}, TOKEN),
    ({}, None),
])
def test_gate_needs_engineering_research_switch_and_token(tmp_path, cfg, token):
    store = _Store()
    if token:
        store.rows["scanhubToken"] = token
    conn = _connector(tmp_path, store=store, **cfg)
    assert conn._maybe_upload_scan_to_scanhub(LABEL) is None


def test_token_is_stored_outside_config_and_audited_without_value(tmp_path):
    store = _Store()
    conn = _connector(tmp_path, store=store)
    conn._audit = MagicMock()
    assert conn.scanhubTokenSet is False
    conn.setScanhubToken("  " + TOKEN + " ")
    assert store.rows == {"scanhubToken": TOKEN}
    assert conn.scanhubTokenSet is True
    assert "scanhubToken" not in conn._app_config
    conn._audit.log.assert_called_with("scanhub_token_changed", {"set": True})
    assert TOKEN not in json.dumps([c.args for c in conn._audit.log.call_args_list])
    conn.setScanhubToken("")
    assert store.rows == {}
    assert conn.scanhubTokenSet is False


def test_clinical_build_has_no_scanhub(tmp_path):
    assert _connector(tmp_path, clinicalMode=True).scanhubAvailable is False
    assert _connector(tmp_path).scanhubAvailable is True


def test_scan_end_upload_end_to_end(portal, tmp_path, monkeypatch):
    store = _Store()
    store.rows["scanhubToken"] = TOKEN
    conn = _connector(tmp_path, store=store, scanhubUploadUrl=portal.url)
    monkeypatch.setattr(scanhub, "default_uploader", lambda: "bench-pc")
    monkeypatch.setattr(conn, "_auto_export_scan_csv_sync",
                        lambda label, out: _fake_export(out))
    results = []
    conn._scanhubUploadDoneSignal.disconnect()
    conn._scanhubUploadDoneSignal.connect(
        lambda *a: results.append(a), Qt.ConnectionType.DirectConnection)

    done = conn._maybe_upload_scan_to_scanhub(LABEL)
    assert conn.scanhubBusy is True
    assert done.wait(10)
    assert len(results) == 1
    label, ok, url, message = results[0]
    uid = scanhub.scan_uid("bench-pc", "open-motion-app", "20261201_041800")
    assert (label, ok, url) == (LABEL, True, f"http://hub:8090/#/scan/{uid}")
    assert ("bench-pc", "open-motion-app",
            f"data/{LABEL}_export.csv") in portal.files

    conn._on_scanhub_upload_done(*results[0])
    assert conn.scanhubBusy is False
    assert conn.scanhubLastUrl == url


def test_failed_upload_reports_and_never_raises(tmp_path, monkeypatch):
    monkeypatch.setattr(scanhub, "RETRIES", 0)
    store = _Store()
    store.rows["scanhubToken"] = TOKEN
    conn = _connector(tmp_path, store=store)
    results = []
    conn._scanhubUploadDoneSignal.disconnect()
    conn._scanhubUploadDoneSignal.connect(
        lambda *a: results.append(a), Qt.ConnectionType.DirectConnection)
    assert conn._maybe_upload_scan_to_scanhub(LABEL).wait(10)
    assert results[0][0] == LABEL and results[0][1] is False
    assert "cannot reach" in results[0][3]
