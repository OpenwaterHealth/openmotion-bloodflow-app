"""ScanHub upload client (#795).

ScanHub (OpenwaterHealth/scanhub, on the lab server "guardian") collects scan
data from every Open-Motion machine: an upload portal receives files, a
pipeline processes them, a viewer shows them. This module speaks the upload
portal's protocol, the same one its ``scan-push.py`` uses, so the app can
send a finished scan without anyone running that script:

* ``GET  /api/me``      who the token belongs to (checked once per batch);
* ``GET  /api/status``  where one file stands: ``done`` (stored before),
  ``linked`` (identical content already stored, nothing to send), or
  ``new`` / ``partial`` with the byte offset to resume from;
* ``PUT  /api/upload``  one chunk at that offset; the last chunk returns
  ``done`` / ``linked``, a ``409`` returns the offset the server wants.

Every request carries the personal access token (made on the viewer's
Account page) in ``X-Upload-Token``. Files land at
``raw/<uploader>/<collection>/<relpath>`` on the server; re-sending an
unchanged file costs one status call.

ScanHub groups files into scans by the ``YYYYMMDD_HHMMSS`` stamp in their
names and the folder they sit in, and names the scan
``<stamp>-<first 6 hex of sha1("<uploader>/<collection>/<folder>")>``
(``pipeline/scanhub/manifest.py: scan_uid``). :func:`scan_uid` mirrors that
rule, so the app knows the viewer link before ScanHub has processed the
upload; the page fills in once the pipeline has run (usually within a
minute or two).

Standard library only, no Qt: the connector runs it on a worker thread.
"""
from __future__ import annotations

import hashlib
import http.client
import json
import os
import platform
import re
import time
import urllib.parse
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterable, Optional

CHUNK_BYTES = 8 * 2**20
TIMEOUT_SEC = 60
RETRIES = 4

# The folder under the collection that scan files go into, and the one
# for app logs. ScanHub reads any uploaded *.log for the recording
# computer's hostname; logs are not scan members, so their own stamp never
# makes a scan of its own.
DATA_FOLDER = "data"
LOGS_FOLDER = "logs"

_SLUG = re.compile(r"[^A-Za-z0-9._-]+")
_STAMP = re.compile(r"(?<!\d)(\d{8}_\d{6})(?!\d)")


class ScanhubError(RuntimeError):
    """An upload could not be completed; the message is user-facing."""


def slug(text: str) -> str:
    """The portal's own slug rule for uploader / collection names."""
    return _SLUG.sub("-", (text or "").strip()).strip("-.")[:64]


def default_uploader() -> str:
    """This computer's name, which is what scan-push.py uploads under."""
    return slug(platform.node()) or "open-motion"


def scan_stamp(session_label: str) -> Optional[str]:
    """The ``YYYYMMDD_HHMMSS`` scan id at the front of a session label."""
    hit = _STAMP.search(session_label or "")
    return hit.group(1) if hit else None


def scan_uid(uploader: str, collection: str, stamp: str,
             folder: str = DATA_FOLDER) -> str:
    """ScanHub's id for the scan whose files are in ``folder``."""
    digest = hashlib.sha1(
        f"{uploader}/{collection}/{folder}".encode()).hexdigest()[:6]
    return f"{stamp}-{digest}"


def scan_url(viewer_url: str, uid: str) -> str:
    """Viewer link for one scan (the viewer routes on the URL fragment)."""
    return f"{viewer_url.rstrip('/')}/#/scan/{uid}"


def scan_files(data_dir: str, session_label: str) -> list[Path]:
    """The per-scan files the app wrote for ``session_label`` in data/.

    Raw histogram, IMU and telemetry CSVs, an auto-export and its notes:
    every file whose name starts with the label. Partial files (an export
    still being written) are skipped.
    """
    if not session_label:
        return []
    try:
        entries = sorted(Path(data_dir).iterdir())
    except OSError:
        return []
    prefix = session_label + "_"
    return [p for p in entries
            if p.is_file() and p.name.startswith(prefix)
            and not p.name.endswith(".partial")]


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(4 * 2**20):
            h.update(chunk)
    return h.hexdigest()


@dataclass
class UploadResult:
    sent_files: int = 0          # files whose bytes went over the wire
    skipped_files: int = 0       # already on the server (done or linked)
    sent_bytes: int = 0
    failures: list = field(default_factory=list)   # "name: reason"

    @property
    def ok(self) -> bool:
        return not self.failures


class ScanhubClient:
    """One connection to the upload portal. Not thread-safe: one per worker."""

    def __init__(self, upload_url: str, token: str, uploader: str,
                 collection: str, connection_factory: Callable = None) -> None:
        u = urllib.parse.urlparse(upload_url or "")
        if u.scheme not in ("http", "https") or not u.hostname:
            raise ScanhubError(f"bad ScanHub upload address: {upload_url!r}")
        self._https = u.scheme == "https"
        self._host = u.hostname
        self._port = u.port or (443 if self._https else 80)
        self._token = token or ""
        self.uploader = slug(uploader)
        self.collection = slug(collection)
        if not self.uploader or not self.collection:
            raise ScanhubError("ScanHub uploader and collection must not be empty")
        self._factory = connection_factory
        self._conn = None
        self._host_name = platform.node() or "unknown"
        self._os_name = f"{platform.system()} {platform.release()}".strip()

    # ── transport ──────────────────────────────────────────────────────
    def _connection(self):
        if self._conn is None:
            if self._factory is not None:
                self._conn = self._factory(self._host, self._port)
            elif self._https:
                self._conn = http.client.HTTPSConnection(
                    self._host, self._port, timeout=TIMEOUT_SEC)
            else:
                self._conn = http.client.HTTPConnection(
                    self._host, self._port, timeout=TIMEOUT_SEC)
        return self._conn

    def close(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = None

    def call(self, method: str, path: str, params: dict,
             body: bytes = None) -> tuple[int, dict]:
        url = path + ("?" + urllib.parse.urlencode(params) if params else "")
        headers = {"X-Upload-Token": self._token} if self._token else {}
        if body is not None:
            headers["Content-Length"] = str(len(body))
            headers["Content-Type"] = "application/octet-stream"
        for attempt in range(RETRIES + 1):
            try:
                conn = self._connection()
                conn.request(method, url, body=body, headers=headers)
                resp = conn.getresponse()
                raw = resp.read()
                try:
                    return resp.status, json.loads(raw or b"{}")
                except ValueError:
                    return resp.status, {
                        "detail": raw[:200].decode("utf-8", "replace")}
            except (OSError, http.client.HTTPException) as exc:
                self.close()
                if attempt == RETRIES:
                    raise ScanhubError(
                        f"cannot reach ScanHub at {self._host}:{self._port} "
                        f"({exc})") from exc
                time.sleep(min(2 ** attempt, 8))
        raise AssertionError("unreachable")

    # ── protocol ───────────────────────────────────────────────────────
    def check_access(self) -> str:
        """Fail early, with a readable reason, when the token is refused.
        Returns the account name the portal sees ('' when it names none)."""
        code, info = self.call("GET", "/api/me", {})
        if code in (401, 403):
            raise ScanhubError(
                "ScanHub refused the access token "
                f"({info.get('detail', code)}). Make a new one under Account "
                "in the ScanHub viewer and save it in Settings → Engineering.")
        if code != 200:
            raise ScanhubError(f"ScanHub answered {code}: "
                               f"{info.get('detail', info)}")
        if info.get("can_upload") is False:
            raise ScanhubError("this ScanHub account cannot upload; "
                               "ask a ScanHub admin")
        return info.get("username") or ""

    def send_file(self, path: Path, relpath: str) -> tuple[str, int]:
        """Upload one file to ``relpath`` under the collection. Returns
        ``(state, bytes_sent)`` with state ``done-before``, ``linked`` or
        ``done``. Raises ScanhubError."""
        st = path.stat()
        params = {
            "uploader": self.uploader, "collection": self.collection,
            "path": relpath, "size": st.st_size,
            "mtime": f"{st.st_mtime:.3f}", "sha256": _sha256(path),
            # Provenance, as scan-push.py sends it: ScanHub uses the host,
            # the original path and the creation time to name the
            # computer that recorded the scan.
            "host": self._host_name, "os": self._os_name, "src": str(path),
        }
        born = getattr(st, "st_birthtime", None) or (
            st.st_ctime if os.name == "nt" else None)
        if born:
            params["ctime"] = f"{born:.3f}"
            try:
                off = datetime.fromtimestamp(born).astimezone().utcoffset()
                params["tzoff"] = str(int(off.total_seconds()))
            except (OSError, OverflowError, ValueError, AttributeError):
                pass
        code, info = self.call("GET", "/api/status", params)
        if code != 200:
            raise ScanhubError(f"status {code}: {info.get('detail', info)}")
        if info.get("state") == "done":
            return "done-before", 0
        if info.get("state") == "linked":
            return "linked", 0
        offset, sent = int(info.get("offset", 0)), 0
        with open(path, "rb") as f:
            for _ in range(100000):
                f.seek(offset)
                chunk = f.read(CHUNK_BYTES)
                code, info = self.call(
                    "PUT", "/api/upload", {**params, "offset": offset}, chunk)
                if code == 409:
                    offset = int(info.get("offset", 0))
                    continue
                if code != 200:
                    raise ScanhubError(
                        f"upload {code}: {info.get('detail', info)}")
                sent += len(chunk)
                offset = int(info.get("offset", offset))
                if info.get("state") in ("done", "linked"):
                    return info["state"], sent
                if not chunk:
                    raise ScanhubError("the server wants more bytes than "
                                       "the file has (it changed while "
                                       "uploading?)")
        raise ScanhubError("upload did not finish")

    def send_files(self, items: Iterable[tuple[Path, str]]) -> UploadResult:
        """Send each ``(path, relpath)``; one failure never stops the rest."""
        result = UploadResult()
        for path, relpath in items:
            try:
                state, sent = self.send_file(path, relpath)
            except (ScanhubError, OSError) as exc:
                result.failures.append(f"{path.name}: {exc}")
                continue
            result.sent_bytes += sent
            if state == "done":
                result.sent_files += 1
            else:
                result.skipped_files += 1
        return result


# ── one scan ──────────────────────────────────────────────────────────────

@dataclass
class ScanUpload:
    """What one scan's upload did; ``url`` is set whenever the scan had a
    stamp, even on failure, so the operator can still look it up."""
    session_label: str
    url: str = ""
    result: UploadResult = field(default_factory=UploadResult)
    error: str = ""             # set when nothing could be sent at all

    @property
    def ok(self) -> bool:
        return not self.error and self.result.ok


def upload_scan(client: ScanhubClient, *, session_label: str,
                export_csv: Callable[[str], tuple[bool, str]],
                data_dir: str, staging_dir: str, viewer_url: str,
                log_path: str = "") -> ScanUpload:
    """Upload one finished scan.

    ``export_csv(out_path)`` writes the History export of the scan to
    ``out_path`` and its notes beside it (``<stem>_notes.txt``) and returns
    ``(ok, detail)`` like the connector's auto-export. The export goes to
    ``staging_dir`` and is removed once sent; the per-scan files the app
    already wrote in ``data_dir`` (raw / IMU / telemetry CSVs) are sent as
    they are. All of them go to ``data/<name>`` so ScanHub groups them into
    one scan, whose id :func:`scan_uid` gives. ``log_path``, this launch's
    app log, goes to ``logs/`` so ScanHub can name the recording computer;
    it grows, so later uploads replace it with the longer copy.
    """
    up = ScanUpload(session_label)
    stamp = scan_stamp(session_label)
    if not stamp:
        up.error = f"{session_label!r} has no YYYYMMDD_HHMMSS scan id"
        return up
    up.url = scan_url(viewer_url, scan_uid(client.uploader, client.collection,
                                           stamp))
    os.makedirs(staging_dir, exist_ok=True)
    export_path = Path(staging_dir) / f"{session_label}_export.csv"
    notes_path = export_path.with_name(export_path.stem + "_notes.txt")
    try:
        ok, detail = export_csv(str(export_path))
        if not ok:
            up.error = (f"could not export the scan: {detail}" if detail
                        else "the scan saved no data")
            return up
        staged = [p for p in (export_path, notes_path) if p.is_file()]
        names = {p.name for p in staged}
        items = [(p, f"{DATA_FOLDER}/{p.name}") for p in staged]
        items += [(p, f"{DATA_FOLDER}/{p.name}")
                  for p in scan_files(data_dir, session_label)
                  if p.name not in names]
        if log_path and os.path.isfile(log_path):
            items.append((Path(log_path),
                          f"{LOGS_FOLDER}/{os.path.basename(log_path)}"))
        up.result = client.send_files(items)
        return up
    finally:
        for p in (export_path, notes_path,
                  Path(str(export_path) + ".partial")):
            try:
                p.unlink()
            except OSError:
                pass
