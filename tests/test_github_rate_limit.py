"""GitHub API rate-limit detection, formatting, token auth, and updater wiring (#803)."""

from __future__ import annotations

import email.message
import email.utils
import io
import json
import time
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import requests

import app_updater
import github_rate_limit
import motion_connector
import version as version_mod
from motion_connector import MotionConnector
from omotion.firmware_update import FirmwareKind, LatestInfo

pytestmark = pytest.mark.unit


def _connector(tmp_path, **cfg):
    iface = MagicMock()
    iface.is_device_connected.return_value = (False, False, False)
    iface.scan_workflow.running = False
    iface.scan_workflow.config_running = False
    iface.scan_db_path = str(tmp_path / "scans.db")
    iface.get_sdk_version.return_value = "9.9.9"
    return MotionConnector(
        interface=iface,
        app_config=cfg,
        data_dir=str(tmp_path),
        config_dir="config",
    )


def _http_error(url: str, code: int, reason: str, headers: dict[str, str], body: bytes = b""):
    hdrs = email.message.Message()
    for k, v in headers.items():
        hdrs[k] = v
    return urllib.error.HTTPError(url, code, reason, hdrs, io.BytesIO(body))


class _FakeRequestsResp:
    def __init__(self, status_code: int, headers: dict[str, str] | None = None,
                 payload=None, text: str = "", reason: str = ""):
        self.status_code = status_code
        self.headers = headers or {}
        self._payload = payload
        self.text = text or (json.dumps(payload) if payload is not None else "")
        self.reason = reason

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            err = requests.HTTPError(f"{self.status_code} {self.reason}", response=self)
            raise err

    def iter_content(self, chunk_size=8192):
        yield self.text.encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


# ── Pure parsing & formatting ───────────────────────────────────────────────

def test_inspect_primary_rate_limit_403():
    now = 1_700_000_000.0
    info = github_rate_limit.inspect_response(
        403,
        {
            "X-RateLimit-Limit": "60",
            "X-RateLimit-Remaining": "0",
            "X-RateLimit-Reset": str(int(now + 12 * 60)),
        },
        now=now,
    )
    assert info is not None
    assert info.status_code == 403
    assert info.limit == 60
    assert info.remaining == 0
    assert info.reset_at == pytest.approx(now + 12 * 60)
    assert info.source == "header"


def test_inspect_case_insensitive_headers_and_429_retry_after():
    now = 1_700_000_000.0
    info = github_rate_limit.inspect_response(
        429,
        {"retry-after": "180"},
        now=now,
    )
    assert info is not None
    assert info.status_code == 429
    assert info.reset_at == pytest.approx(now + 180)
    assert info.source == "retry-after"


def test_inspect_retry_after_http_date():
    now = 1_700_000_000.0
    # 1_700_000_600 = Tue, 14 Nov 2023 22:23:20 GMT
    info = github_rate_limit.inspect_response(
        429,
        {"Retry-After": "Tue, 14 Nov 2023 22:23:20 GMT"},
        now=now,
    )
    assert info is not None
    assert info.reset_at == pytest.approx(1_700_000_600.0)


def test_inspect_secondary_rate_limit_prefers_retry_after():
    now = 1_700_000_000.0
    info = github_rate_limit.inspect_response(
        403,
        {
            "X-RateLimit-Remaining": "42",
            "X-RateLimit-Reset": str(int(now + 3000)),
            "Retry-After": "90",
        },
        now=now,
    )
    assert info is not None
    assert info.reset_at == pytest.approx(now + 90)
    assert info.source == "retry-after"


def test_inspect_non_rate_limit_403_returns_none():
    info = github_rate_limit.inspect_response(
        403,
        {"X-RateLimit-Remaining": "59", "X-RateLimit-Reset": "1700003600"},
        body_or_reason="Resource not accessible by integration",
    )
    assert info is None


def test_inspect_403_with_rate_limit_body_only():
    info = github_rate_limit.inspect_response(
        403,
        {},
        body_or_reason='{"message": "API rate limit exceeded for 1.2.3.4"}',
    )
    assert info is not None
    assert info.reset_at is None
    assert info.source == "unknown"


def test_extract_rate_limit_reads_urllib_403_json_body():
    err = _http_error(
        "https://api.github.com/repos/o/r/releases/latest",
        403,
        "Forbidden",
        {},
        body=b'{"message": "You have triggered an abuse detection mechanism."}',
    )
    info = github_rate_limit.extract_rate_limit(err)
    assert info is not None
    assert info.status_code == 403
    assert info.reset_at is None


def test_parse_reset_timestamp_adjusts_for_client_clock_skew():
    # Server Date is 1_700_000_000 (Tue, 14 Nov 2023 22:13:20 GMT),
    # reset is 10 minutes later (1_700_000_600). Client clock is 20 minutes fast.
    client_now = 1_700_001_200.0
    info = github_rate_limit.inspect_response(
        403,
        {
            "Date": "Tue, 14 Nov 2023 22:13:20 GMT",
            "X-RateLimit-Remaining": "0",
            "X-RateLimit-Reset": "1700000600",
        },
        now=client_now,
    )
    assert info is not None
    assert info.reset_at == pytest.approx(client_now + 600.0)
    assert (
        github_rate_limit.format_rate_limit_message(info.reset_at, now=client_now)
        == "GitHub request limit reached, try again in ~10 minutes."
    )


@pytest.mark.parametrize("delta_s,expected", [
    (None, "GitHub request limit reached, try again later."),
    (-5, "GitHub request limit reached, try again shortly."),
    (0, "GitHub request limit reached, try again shortly."),
    (15, "GitHub request limit reached, try again in less than a minute."),
    (59, "GitHub request limit reached, try again in less than a minute."),
    (60, "GitHub request limit reached, try again in ~1 minute."),
    (61, "GitHub request limit reached, try again in ~2 minutes."),
    (12 * 60, "GitHub request limit reached, try again in ~12 minutes."),
    (3599, "GitHub request limit reached, try again in ~60 minutes."),
])
def test_format_rate_limit_message(delta_s, expected):
    now = 1_700_000_000.0
    reset_at = None if delta_s is None else now + delta_s
    assert github_rate_limit.format_rate_limit_message(reset_at, now=now) == expected


# ── Every request is unauthenticated; the app reads no env vars ─────────────

def test_requests_are_never_authenticated(monkeypatch):
    """The app reads no environment variables (CLAUDE.md), so a host that
    exports a GitHub token must not change what this module sends."""
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_secret_test_token")
    monkeypatch.setenv("GH_TOKEN", "gho_secret_test_token")

    for url in (
        "https://api.github.com/repos/OpenwaterHealth/openmotion-bloodflow-app/releases/latest",
        "https://api.github.com/rate_limit",
        "http://127.0.0.1:8077/releases/latest",
    ):
        hdrs = github_rate_limit.github_api_headers(url)
        assert "Authorization" not in hdrs
        assert hdrs["User-Agent"] == github_rate_limit.USER_AGENT

    captured = {}

    class _OkResp:
        def read(self):
            return b"{}"

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(req, timeout=0):
        captured["req"] = req
        return _OkResp()

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    with github_rate_limit.urlopen_github("https://api.github.com/repos/o/r/releases/latest"):
        pass

    req = captured["req"]
    assert req.get_header("Authorization") is None
    assert req.unredirected_hdrs == {}


def test_module_reads_no_environment_variables():
    """Guards the rule in CLAUDE.md's "Environment variables — the app reads
    none": a packaged artifact must hit GitHub identically on every host."""
    src = (Path(github_rate_limit.__file__).read_text(encoding="utf-8"))
    body = "\n".join(
        line for line in src.splitlines() if not line.lstrip().startswith("#")
    )
    # Strip the module docstring, which names the retired env vars on purpose.
    body = body.split('"""', 2)[-1]
    assert "os.environ" not in body
    assert "getenv" not in body


def test_is_github_api_url_rejects_lookalikes():
    assert github_rate_limit.is_github_api_url(
        "https://api.github.com/repos/o/r/releases/latest"
    )
    for bad_url in (
        "http://api.github.com/repos/o/r/releases",
        "https://api.github.com:8443/repos/o/r/releases",
        "https://user:pass@api.github.com/repos/o/r/releases",
        "http://127.0.0.1:8077/releases/latest",
        "https://evil.example.com/api.github.com/releases",
    ):
        assert not github_rate_limit.is_github_api_url(bad_url)


def test_urlopen_github_queries_rate_limit_endpoint_when_reset_header_missing(monkeypatch):
    reset_ts = int(time.time()) + 15 * 60
    urls = []

    class _RateLimitResp:
        def read(self):
            return json.dumps({
                "resources": {"core": {"limit": 60, "remaining": 0, "reset": reset_ts}}
            }).encode()

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(req, timeout=0):
        urls.append(req.full_url)
        if req.full_url == github_rate_limit.RATE_LIMIT_URL:
            return _RateLimitResp()
        raise _http_error(req.full_url, 403, "rate limit exceeded", {"X-RateLimit-Remaining": "0"})

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(github_rate_limit.GitHubRateLimitError) as exc_info:
        github_rate_limit.urlopen_github("https://api.github.com/repos/o/r/releases/latest")
    assert exc_info.value.info.reset_at == pytest.approx(reset_ts)
    assert exc_info.value.info.source == "rate_limit_api"
    assert github_rate_limit.RATE_LIMIT_URL in urls


def test_resolve_does_not_call_live_rate_limit_for_local_override(monkeypatch):
    called = []
    monkeypatch.setattr(github_rate_limit, "fetch_rate_limit", lambda **kw: called.append(1))
    info = github_rate_limit.RateLimitInfo(reset_at=None, status_code=429, source="unknown")
    out = github_rate_limit.resolve_rate_limit_reset(
        info, api_url="http://127.0.0.1:8077/releases/latest"
    )
    assert out is info
    assert called == []


def test_resolve_ignores_primary_reset_for_secondary_rate_limit(monkeypatch):
    monkeypatch.setattr(
        github_rate_limit,
        "fetch_rate_limit",
        lambda **kw: github_rate_limit.RateLimitInfo(
            reset_at=1_700_003_600.0, limit=60, remaining=55, status_code=200,
            source="rate_limit_api",
        ),
    )
    info = github_rate_limit.RateLimitInfo(
        reset_at=None, remaining=55, status_code=403, source="unknown"
    )
    out = github_rate_limit.resolve_rate_limit_reset(
        info, api_url="https://api.github.com/repos/o/r/releases/latest"
    )
    assert out.reset_at is None


def test_fetch_rate_limit_anchors_reset_to_the_server_clock(monkeypatch):
    """A skewed client clock must not distort the countdown the /rate_limit
    fallback supplies — same anchoring parse_reset_timestamp() does."""
    now = time.time()
    server_now = now + 20 * 60          # client clock runs 20 minutes slow
    reset_ts = server_now + 10 * 60     # ...so the real wait is ~10 minutes

    class _RateLimitResp:
        headers = {"Date": email.utils.formatdate(server_now, usegmt=True)}

        def read(self):
            return json.dumps({
                "resources": {"core": {"limit": 60, "remaining": 0, "reset": reset_ts}}
            }).encode()

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=0: _RateLimitResp())
    info = github_rate_limit.fetch_rate_limit()
    assert info is not None
    assert info.reset_at == pytest.approx(now + 10 * 60, abs=5)
    # Without the anchoring this reads as ~30 minutes (the raw server epoch).
    assert "10 minutes" in github_rate_limit.format_rate_limit_message(
        info.reset_at, now=info.reset_at - 10 * 60
    )


def test_fetch_rate_limit_without_a_date_header_uses_the_raw_reset(monkeypatch):
    reset_ts = int(time.time()) + 600

    class _RateLimitResp:          # no .headers at all
        def read(self):
            return json.dumps({
                "resources": {"core": {"limit": 60, "remaining": 0, "reset": reset_ts}}
            }).encode()

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=0: _RateLimitResp())
    info = github_rate_limit.fetch_rate_limit()
    assert info is not None
    assert info.reset_at == pytest.approx(reset_ts)


# ── app_updater + MotionConnector integration ───────────────────────────────

def test_app_update_check_rate_limit_notifies_and_emits_wait_time(tmp_path, monkeypatch):
    reset_ts = int(time.time()) + 10 * 60

    def fake_urlopen(req, timeout=0):
        raise _http_error(
            req.full_url,
            403,
            "rate limit exceeded",
            {
                "X-RateLimit-Limit": "60",
                "X-RateLimit-Remaining": "0",
                "X-RateLimit-Reset": str(reset_ts),
            },
        )

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    c = _connector(tmp_path, clinicalMode=False)
    failed = []
    toasts = []
    rl_changed = []
    c.updateCheckFailed.connect(lambda m: failed.append(m))
    c.notificationRequested.connect(lambda p: toasts.append(p))
    c.githubRateLimitChanged.connect(lambda: rl_changed.append(1))

    c._check_for_updates_worker()

    assert len(failed) == 1
    assert "GitHub request limit reached" in failed[0]
    assert "minute" in failed[0]
    assert c.githubRateLimited is True
    assert "GitHub request limit reached" in c.githubRateLimitMessage
    assert rl_changed
    assert any(
        t["tag"] == MotionConnector.GITHUB_RATE_LIMIT_TOAST_TAG and t["type"] == "warning"
        for t in toasts
    )

    # A later successful check clears the rate-limit state and dismisses the toast.
    class _OkResp:
        def read(self):
            return json.dumps({"tag_name": "1.5.0", "assets": []}).encode()

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=0: _OkResp())
    monkeypatch.setattr(version_mod, "get_version", lambda: "1.5.0")
    dismissed = []
    c.notificationDismissByTagRequested.connect(lambda v: dismissed.append(v))
    c._check_for_updates_worker()

    assert c.githubRateLimited is False
    assert c.githubRateLimitMessage == ""
    assert MotionConnector.GITHUB_RATE_LIMIT_TOAST_TAG in dismissed


def test_apply_update_rate_limit_emits_formatted_message(tmp_path, monkeypatch):
    reset_ts = int(time.time()) + 5 * 60

    def fake_urlretrieve(url, dest):
        raise _http_error(
            url, 429, "Too Many Requests", {"X-RateLimit-Reset": str(reset_ts)}
        )

    monkeypatch.setattr(urllib.request, "urlretrieve", fake_urlretrieve)
    c = _connector(tmp_path, clinicalMode=False, portableMode=False)
    failed = []
    c.updateCheckFailed.connect(lambda m: failed.append(m))

    ok = app_updater.apply_update(c, "https://github.com/o/r/releases/download/1.6.0/Open-Motion-Research-Setup-1.6.0.exe")
    assert ok is False
    assert len(failed) == 1
    assert "GitHub request limit reached" in failed[0]
    assert "minute" in failed[0]
    assert c.githubRateLimited is True


# ── Firmware check & download rate-limit integration ────────────────────────

def test_firmware_check_captures_rate_limit_despite_sdk_fail_soft(tmp_path, monkeypatch):
    reset_ts = int(time.time()) + 14 * 60

    def fake_requests_get(url, headers=None, timeout=10):
        return _FakeRequestsResp(
            403,
            headers={
                "X-RateLimit-Limit": "60",
                "X-RateLimit-Remaining": "0",
                "X-RateLimit-Reset": str(reset_ts),
            },
            reason="rate limit exceeded",
        )

    monkeypatch.setattr(requests, "get", fake_requests_get)
    c = _connector(tmp_path, clinicalMode=False)
    c._firmware_versions["console"] = "1.8.0"
    c._firmware_versions["left"] = "1.8.0"
    toasts = []
    c.notificationRequested.connect(lambda p: toasts.append(p))

    # Run both console and sensor checks back-to-back with the real SDK check_latest.
    c._firmware_check_worker(FirmwareKind.CONSOLE)
    c._firmware_check_worker(FirmwareKind.SENSOR)

    assert c.githubRateLimited is True
    assert "GitHub request limit reached" in c.githubRateLimitMessage
    assert "minute" in c.githubRateLimitMessage
    assert c._firmware_update_available["console"] is False
    assert c._firmware_latest["console"] == ""
    # Second check within cooldown with the same reset_at doesn't spam a duplicate toast.
    rl_toasts = [t for t in toasts if t["tag"] == MotionConnector.GITHUB_RATE_LIMIT_TOAST_TAG]
    assert len(rl_toasts) == 1


def test_firmware_flash_surfaces_rate_limit_during_check(tmp_path, monkeypatch):
    reset_ts = int(time.time()) + 8 * 60

    def fake_requests_get(url, headers=None, timeout=10):
        return _FakeRequestsResp(
            403,
            headers={
                "X-RateLimit-Remaining": "0",
                "X-RateLimit-Reset": str(reset_ts),
            },
            reason="rate limit exceeded",
        )

    monkeypatch.setattr(requests, "get", fake_requests_get)
    c = _connector(tmp_path, clinicalMode=False)
    finished = []
    c.firmwareUpdateFinished.connect(lambda dev, ok, msg: finished.append((dev, ok, msg)))

    c._firmware_update_in_progress = "left"
    ok = c._flash_device("left")

    assert ok is False
    assert len(finished) == 1
    dev, res_ok, msg = finished[0]
    assert dev == "left" and res_ok is False
    assert "GitHub request limit reached" in msg
    assert "minute" in msg
    assert c.githubRateLimited is True


def test_firmware_flash_surfaces_rate_limit_during_download(tmp_path, monkeypatch):
    reset_ts = int(time.time()) + 7 * 60
    info = LatestInfo(FirmwareKind.SENSOR, "1.9.0", "motion-sensor-fw.bin")
    monkeypatch.setattr(motion_connector, "check_latest", lambda kind, **_: info)

    def fake_requests_get(url, headers=None, timeout=10):
        return _FakeRequestsResp(
            429,
            headers={"X-RateLimit-Reset": str(reset_ts)},
            reason="Too Many Requests",
        )

    monkeypatch.setattr(requests, "get", fake_requests_get)
    c = _connector(tmp_path, clinicalMode=False)
    finished = []
    c.firmwareUpdateFinished.connect(lambda dev, ok, msg: finished.append((dev, ok, msg)))

    c._firmware_update_in_progress = "right"
    ok = c._flash_device("right")

    assert ok is False
    assert len(finished) == 1
    assert "GitHub request limit reached" in finished[0][2]
    assert "minute" in finished[0][2]


def test_firmware_releases_send_no_credentials(monkeypatch):
    """The firmware client goes out unauthenticated too, whatever the host
    environment exports."""
    monkeypatch.setenv("GITHUB_TOKEN", "bad_token")
    seen = []

    def fake_requests_get(url, headers=None, timeout=10):
        seen.append(headers or {})
        return _FakeRequestsResp(200, payload=[])

    monkeypatch.setattr(requests, "get", fake_requests_get)
    client = github_rate_limit.make_github_releases("OpenwaterHealth", "openmotion-sensor-fw")
    assert client.get_all_releases(include_prerelease=True) == []
    assert seen and all("Authorization" not in h for h in seen)
    assert all(h.get("User-Agent") == github_rate_limit.USER_AGENT for h in seen)


def test_firmware_repo_falls_back_when_the_sdk_map_changes_shape(monkeypatch):
    """A renamed key type or value shape in the SDK's private _REPO must not
    take firmware checks down silently — we log and use the built-in map."""
    import omotion.firmware_update as fw_mod

    monkeypatch.setattr(fw_mod, "_REPO", {"console": "OpenwaterHealth/x"}, raising=False)
    assert MotionConnector._firmware_repo(FirmwareKind.CONSOLE) == (
        "OpenwaterHealth", "openmotion-console-fw"
    )

    monkeypatch.delattr(fw_mod, "_REPO", raising=False)
    assert MotionConnector._firmware_repo(FirmwareKind.SENSOR) == (
        "OpenwaterHealth", "openmotion-sensor-fw"
    )


def test_make_github_releases_non_rate_limit_403_raises_http_error(monkeypatch):
    monkeypatch.setattr(
        requests,
        "get",
        lambda url, headers=None, timeout=10: _FakeRequestsResp(
            403,
            headers={"X-RateLimit-Remaining": "58"},
            reason="Forbidden",
            text="Access denied",
        ),
    )
    client = github_rate_limit.make_github_releases("OpenwaterHealth", "openmotion-sensor-fw")
    with pytest.raises(requests.HTTPError):
        client.get_all_releases(include_prerelease=True)
    assert client.rate_limit is None


def test_firmware_flash_surfaces_rate_limit_on_download_asset_after_200_release(
    tmp_path, monkeypatch
):
    """When get_release_by_tag returns 200 and download_asset hits 429,
    download_firmware swallows the per-asset exception — _flash_device must
    still recover the rate limit from gh_dl.rate_limit."""
    info = LatestInfo(FirmwareKind.SENSOR, "1.9.0", "motion-sensor-fw.bin")
    monkeypatch.setattr(motion_connector, "check_latest", lambda kind, **_: info)

    asset_url = "https://github.com/OpenwaterHealth/openmotion-sensor-fw/releases/download/1.9.0/motion-sensor-fw.bin"

    def fake_requests_get(url, headers=None, timeout=10, stream=False):
        if url == asset_url:
            return _FakeRequestsResp(
                429,
                headers={"Retry-After": "120"},
                reason="Too Many Requests",
            )
        return _FakeRequestsResp(
            200,
            payload={
                "tag_name": "1.9.0",
                "assets": [{"name": "motion-sensor-fw.bin", "browser_download_url": asset_url}],
            },
        )

    monkeypatch.setattr(requests, "get", fake_requests_get)
    c = _connector(tmp_path, clinicalMode=False)
    finished = []
    c.firmwareUpdateFinished.connect(lambda dev, ok, msg: finished.append((dev, ok, msg)))

    c._firmware_update_in_progress = "left"
    ok = c._flash_device("left")

    assert ok is False
    assert len(finished) == 1
    assert "GitHub request limit reached, try again in ~2 minutes." == finished[0][2]
    assert c.githubRateLimited is True


def test_older_inflight_200_and_local_override_do_not_clear_active_rate_limit(
    tmp_path, monkeypatch
):
    fake_now = [1_700_000_000.0]
    monkeypatch.setattr(motion_connector.time, "time", lambda: fake_now[0])
    c = _connector(tmp_path, clinicalMode=False, updateApiUrl="http://127.0.0.1:8077/releases/latest")

    # Request A starts at t=0; at t=0.1 Request B hits a 403 rate limit.
    req_a_started = fake_now[0]
    fake_now[0] += 0.1
    c._record_github_rate_limit(
        github_rate_limit.RateLimitInfo(reset_at=fake_now[0] + 600.0, status_code=403),
        scope=MotionConnector.GITHUB_SCOPE_APP,
        notify_user=False,
    )
    assert c.githubRateLimited is True

    # Request A finishes at t=0.4 — older started_at must NOT clear the newer rate limit.
    fake_now[0] += 0.3
    c._clear_github_rate_limit(
        scope=MotionConnector.GITHUB_SCOPE_APP, started_at=req_a_started)
    assert c.githubRateLimited is True

    # A 200 from a local updateApiUrl override must NOT clear a real GitHub rate limit.
    class _OkResp:
        def read(self):
            return json.dumps({"tag_name": "1.5.0", "assets": []}).encode()

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=0: _OkResp())
    monkeypatch.setattr(version_mod, "get_version", lambda: "1.5.0")
    c._check_for_updates_worker()
    assert c.githubRateLimited is True


def test_firmware_check_worker_does_not_double_record_on_raised_rate_limit(
    tmp_path, monkeypatch
):
    reset_ts = time.time() + 600.0

    def raising_check(kind, *, include_prerelease=False, releases=None):
        info = github_rate_limit.RateLimitInfo(reset_at=reset_ts, status_code=403)
        if releases is not None:
            releases.rate_limit = info
        raise github_rate_limit.GitHubRateLimitError(info)

    monkeypatch.setattr(motion_connector, "check_latest", raising_check)
    c = _connector(tmp_path, clinicalMode=False)
    changes = []
    c.githubRateLimitChanged.connect(lambda: changes.append(1))

    c._firmware_check_worker(FirmwareKind.CONSOLE)
    assert len(changes) == 1
    assert FirmwareKind.CONSOLE not in c._firmware_checking_kinds


def test_retry_after_jitter_within_cooldown_does_not_spam_toasts(tmp_path, monkeypatch):
    fake_now = [1_700_000_000.0]
    monkeypatch.setattr(motion_connector.time, "time", lambda: fake_now[0])
    c = _connector(tmp_path, clinicalMode=False)
    toasts = []
    c.notificationRequested.connect(lambda p: toasts.append(p))

    c._record_github_rate_limit(
        github_rate_limit.RateLimitInfo(
            reset_at=fake_now[0] + 60.0, status_code=429, source="retry-after"
        ),
        scope=MotionConnector.GITHUB_SCOPE_APP,
        notify_user=True,
    )
    # 50ms later, a second concurrent check receives Retry-After: 60 (reset_at +0.05s).
    fake_now[0] += 0.05
    c._record_github_rate_limit(
        github_rate_limit.RateLimitInfo(
            reset_at=fake_now[0] + 60.0, status_code=429, source="retry-after"
        ),
        scope=MotionConnector.GITHUB_SCOPE_FIRMWARE,
        notify_user=True,
    )
    rl_toasts = [t for t in toasts if t["tag"] == MotionConnector.GITHUB_RATE_LIMIT_TOAST_TAG]
    assert len(rl_toasts) == 1
    # Both features are labelled, from the one shared window.
    assert c.githubAppRateLimited is True
    assert c.githubFirmwareRateLimited is True


def test_refresh_github_rate_limit_clears_and_rechecks_after_expiry(tmp_path, monkeypatch):
    fake_now = [1_700_000_000.0]
    monkeypatch.setattr(motion_connector.time, "time", lambda: fake_now[0])
    c = _connector(tmp_path, clinicalMode=False)
    c._firmware_versions["console"] = "1.8.0"
    app_rechecks = []
    fw_rechecks = []
    dismissed = []
    c.checkForUpdates = lambda: app_rechecks.append(1)
    c._maybe_check_firmware_update = lambda dev: fw_rechecks.append(dev)
    c.notificationDismissByTagRequested.connect(lambda tag: dismissed.append(tag))

    c._record_github_rate_limit(
        github_rate_limit.RateLimitInfo(reset_at=fake_now[0] + 180.0, status_code=403),
        scope=MotionConnector.GITHUB_SCOPE_APP,
        notify_user=False,
    )
    assert c.githubRateLimited is True
    assert "~3 minutes" in c.githubRateLimitMessage

    # Advance 2 minutes -> remaining wait shrinks to ~1 minute (no re-check yet).
    fake_now[0] += 120.0
    changed = []
    c.githubRateLimitChanged.connect(lambda: changed.append(1))
    c.refreshGitHubRateLimit()
    assert c.githubRateLimited is True
    assert "~1 minute." in c.githubRateLimitMessage
    assert changed == [1]
    assert app_rechecks == [] and fw_rechecks == []

    # Advance past reset -> clears, dismisses toast, and re-triggers update checks.
    fake_now[0] += 61.0
    c.refreshGitHubRateLimit()
    assert c.githubRateLimited is False
    assert c.githubRateLimitMessage == ""
    assert MotionConnector.GITHUB_RATE_LIMIT_TOAST_TAG in dismissed
    assert app_rechecks == [1]
    assert fw_rechecks == ["console"]


def test_rate_limit_scope_does_not_label_the_other_check(tmp_path, monkeypatch):
    """A throttled firmware check must not make the app row read "Rate
    limited", and clearing one scope leaves the other labelled (#803 review)."""
    fake_now = [1_700_000_000.0]
    monkeypatch.setattr(motion_connector.time, "time", lambda: fake_now[0])
    c = _connector(tmp_path, clinicalMode=False)
    dismissed = []
    c.notificationDismissByTagRequested.connect(lambda tag: dismissed.append(tag))

    c._record_github_rate_limit(
        github_rate_limit.RateLimitInfo(reset_at=fake_now[0] + 600.0, status_code=403),
        scope=MotionConnector.GITHUB_SCOPE_FIRMWARE,
        notify_user=False,
    )
    assert c.githubRateLimited is True
    assert c.githubFirmwareRateLimited is True
    assert c.githubAppRateLimited is False          # the app check wasn't refused

    # The app check is refused too; now both rows are honest.
    fake_now[0] += 1.0
    c._record_github_rate_limit(
        github_rate_limit.RateLimitInfo(reset_at=fake_now[0] + 600.0, status_code=403),
        scope=MotionConnector.GITHUB_SCOPE_APP,
        notify_user=False,
    )
    assert c.githubAppRateLimited is True
    assert c.githubFirmwareRateLimited is True

    # An app request gets through: its label goes, firmware keeps its own, and
    # the shared toast stays up because something is still limited.
    fake_now[0] += 1.0
    c._clear_github_rate_limit(
        scope=MotionConnector.GITHUB_SCOPE_APP, started_at=fake_now[0])
    assert c.githubAppRateLimited is False
    assert c.githubFirmwareRateLimited is True
    assert c.githubRateLimited is True
    assert dismissed == []

    # The firmware check gets through too: the window and the toast go.
    fake_now[0] += 1.0
    c._clear_github_rate_limit(
        scope=MotionConnector.GITHUB_SCOPE_FIRMWARE, started_at=fake_now[0])
    assert c.githubRateLimited is False
    assert c.githubRateLimitMessage == ""
    assert MotionConnector.GITHUB_RATE_LIMIT_TOAST_TAG in dismissed


def test_download_asset_delegates_to_the_sdk(monkeypatch, tmp_path):
    """The override adds rate-limit capture and nothing else: a good download
    goes through the SDK's own implementation (#803 review, finding 4)."""
    from omotion.GitHubReleases import GitHubReleases

    calls = []
    real = GitHubReleases.download_asset

    def spy(self, release, asset_name, output_dir=Path(".")):
        calls.append(asset_name)
        return real(self, release, asset_name, output_dir)

    monkeypatch.setattr(GitHubReleases, "download_asset", spy)
    monkeypatch.setattr(
        requests, "get",
        lambda url, headers=None, timeout=10, stream=False: _FakeRequestsResp(
            200, text="firmware-bytes"),
    )
    client = github_rate_limit.make_github_releases("OpenwaterHealth", "openmotion-sensor-fw")
    release = {"assets": [{"name": "fw.bin",
                           "browser_download_url": "https://example.invalid/fw.bin"}]}

    out = client.download_asset(release, "fw.bin", output_dir=tmp_path)

    assert calls == ["fw.bin"]
    assert out == tmp_path / "fw.bin"
    assert out.read_bytes() == b"firmware-bytes"
    assert client.rate_limit is None
