"""GitHub API rate-limit detection and reset-time formatting (#803).

Shared by both GitHub-backed features in the app:
  * ``app_updater.py`` (uses ``urllib.request``)
  * ``motion_connector.py`` firmware checks/downloads (uses ``omotion.GitHubReleases``
    over ``requests``)

Every request here is **unauthenticated**. The app reads no environment
variables (see "Environment variables — the app reads none" in CLAUDE.md), so
there is no ``GITHUB_TOKEN`` / ``GH_TOKEN`` path: a packaged artifact must hit
GitHub identically no matter what the host machine carries. That caps us at
GitHub's 60 requests/hour per IP, which is exactly the limit this module
exists to explain to the user.

Pure Python (no Qt dependency) so it stays easy to unit-test and safe to import
in every build variant.
"""

from __future__ import annotations

import email.utils
import json
import logging
import math
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import timezone
from pathlib import Path
from typing import Any, Mapping, Optional

logger = logging.getLogger("openmotion.bloodflow-app.github_rate_limit")

GITHUB_API_HOST = "api.github.com"
RATE_LIMIT_URL = "https://api.github.com/rate_limit"
USER_AGENT = "openmotion-bloodflow-app"


@dataclass(frozen=True)
class RateLimitInfo:
    """Parsed rate-limit metadata from a GitHub 403/429 response or /rate_limit."""

    reset_at: Optional[float]
    limit: Optional[int] = None
    remaining: Optional[int] = None
    status_code: int = 403
    source: str = "header"


class GitHubRateLimitError(RuntimeError):
    """Raised when a GitHub API request is rejected due to rate limiting."""

    def __init__(self, info: RateLimitInfo, message: Optional[str] = None):
        self.info = info
        super().__init__(message or format_rate_limit_message(info.reset_at))


# ── Request construction (unauthenticated; see the module docstring) ────────

def is_github_api_url(url: str) -> bool:
    """True only for ``https://api.github.com/...`` URLs (default HTTPS port, no userinfo).

    Tells a real GitHub API call apart from a plain-HTTP URL, a non-standard
    port, an embedded-credential URL, or a local ``updateApiUrl`` test
    override — so the free ``/rate_limit`` lookup is only attempted against
    GitHub itself.
    """
    try:
        parsed = urllib.parse.urlparse(str(url or ""))
        port = parsed.port
    except ValueError:
        return False
    return (
        parsed.scheme.lower() == "https"
        and (parsed.hostname or "").lower() == GITHUB_API_HOST
        and port in (None, 443)
        and parsed.username is None
        and parsed.password is None
    )


def github_api_headers(url: str) -> dict[str, str]:
    """Standard GitHub API headers. No credentials: see the module docstring."""
    return {
        "Accept": "application/vnd.github+json",
        "User-Agent": USER_AGENT,
    }


def _build_github_request(url: str) -> urllib.request.Request:
    """Build an unauthenticated ``urllib.request.Request`` for a GitHub URL."""
    return urllib.request.Request(url, headers=github_api_headers(url))


def _close_http_error(exc: urllib.error.HTTPError) -> None:
    try:
        exc.close()
    except Exception:
        pass


# ── Header / response inspection ────────────────────────────────────────────

def _get_header(headers: Any, name: str) -> Optional[str]:
    """Case-insensitive header lookup across dict, HTTPMessage, and requests dicts."""
    if headers is None:
        return None
    if isinstance(headers, Mapping):
        if name in headers:
            val = headers[name]
            return str(val).strip() if val is not None else None
        target = name.lower()
        for k, v in headers.items():
            if str(k).lower() == target:
                return str(v).strip() if v is not None else None
        return None
    getter = getattr(headers, "get", None)
    if callable(getter):
        val = getter(name)
        if val is None:
            val = getter(name.lower())
        return str(val).strip() if val is not None else None
    return None


def _parse_int(value: Optional[str]) -> Optional[int]:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _parse_epoch_seconds(value: Optional[str]) -> Optional[float]:
    if value is None or value == "":
        return None
    try:
        ts = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(ts) or ts <= 0:
        return None
    return ts


def _parse_http_date(value: Optional[str]) -> Optional[float]:
    if not value:
        return None
    try:
        dt = email.utils.parsedate_to_datetime(value)
        if dt is None:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except (TypeError, ValueError, OverflowError):
        return None


def _parse_retry_after(value: Optional[str], *, now: float) -> Optional[float]:
    """Parse HTTP ``Retry-After`` (delta-seconds or RFC 7231 HTTP-date) into epoch seconds."""
    if not value:
        return None
    try:
        seconds = float(value)
        if math.isfinite(seconds):
            return now + max(0.0, seconds)
    except ValueError:
        pass
    return _parse_http_date(value)


def is_rate_limit_response(
    status_code: Optional[int],
    headers: Any,
    body_or_reason: str = "",
) -> bool:
    """True when an HTTP response represents a GitHub primary or secondary rate limit."""
    if status_code == 429:
        return True
    if status_code != 403:
        return False
    if _get_header(headers, "X-RateLimit-Remaining") == "0":
        return True
    if _get_header(headers, "Retry-After"):
        return True
    lower = (body_or_reason or "").lower()
    if "rate limit" in lower or "abuse detection" in lower:
        return True
    return False


def parse_reset_timestamp(
    headers: Any,
    *,
    now: Optional[float] = None,
) -> tuple[Optional[float], str]:
    """Extract the rate-limit reset Unix timestamp and source from response headers.

    When the HTTP ``Date`` header is present alongside ``X-RateLimit-Reset``,
    anchors the remaining delta to local ``now`` so client clock skew does not
    distort or immediately expire the countdown.
    """
    current = time.time() if now is None else now
    remaining = _get_header(headers, "X-RateLimit-Remaining")
    reset_ts = _parse_epoch_seconds(_get_header(headers, "X-RateLimit-Reset"))
    if reset_ts is not None:
        server_date = _parse_http_date(_get_header(headers, "Date"))
        if server_date is not None:
            reset_ts = current + (reset_ts - server_date)
    retry_ts = _parse_retry_after(_get_header(headers, "Retry-After"), now=current)

    # Primary rate limit (remaining == 0): X-RateLimit-Reset is authoritative.
    if remaining == "0" and reset_ts is not None:
        return reset_ts, "header"
    # Secondary / abuse rate limit: Retry-After is more accurate than the
    # primary window's X-RateLimit-Reset.
    if retry_ts is not None:
        return retry_ts, "retry-after"
    if reset_ts is not None:
        return reset_ts, "header"
    return None, "unknown"


def inspect_response(
    status_code: Optional[int],
    headers: Any,
    body_or_reason: str = "",
    *,
    now: Optional[float] = None,
) -> Optional[RateLimitInfo]:
    """Return :class:`RateLimitInfo` if the response is rate-limited, else ``None``."""
    if not is_rate_limit_response(status_code, headers, body_or_reason):
        return None
    reset_at, source = parse_reset_timestamp(headers, now=now)
    return RateLimitInfo(
        reset_at=reset_at,
        limit=_parse_int(_get_header(headers, "X-RateLimit-Limit")),
        remaining=_parse_int(_get_header(headers, "X-RateLimit-Remaining")),
        status_code=int(status_code),
        source=source,
    )


def response_quota_exhausted(headers: Any) -> bool:
    """True when response headers already indicate 0 remaining GitHub API calls."""
    return _get_header(headers, "X-RateLimit-Remaining") == "0"


def extract_rate_limit(
    exc: BaseException,
    *,
    now: Optional[float] = None,
) -> Optional[RateLimitInfo]:
    """Inspect an exception from ``urllib`` or ``requests`` for a GitHub rate limit."""
    if isinstance(exc, GitHubRateLimitError):
        return exc.info

    if isinstance(exc, urllib.error.HTTPError):
        reason = f"{getattr(exc, 'reason', '') or ''} {exc}".strip()
        info = inspect_response(exc.code, exc.headers, reason, now=now)
        if info is not None:
            return info
        if exc.code == 403:
            body = ""
            try:
                raw = exc.read(4096)
                if isinstance(raw, bytes):
                    body = raw.decode("utf-8", errors="replace")
                elif isinstance(raw, str):
                    body = raw
            except Exception:
                body = ""
            if body:
                return inspect_response(exc.code, exc.headers, body, now=now)
        return None

    resp = getattr(exc, "response", None)
    if resp is not None:
        status = getattr(resp, "status_code", None)
        headers = getattr(resp, "headers", None)
        reason = getattr(resp, "reason", "") or ""
        try:
            body = (getattr(resp, "text", "") or "")[:4096]
        except Exception:
            body = ""
        return inspect_response(status, headers, f"{reason} {body}".strip(), now=now)

    return None


# ── Formatting ──────────────────────────────────────────────────────────────

def format_rate_limit_message(
    reset_at: Optional[float],
    *,
    now: Optional[float] = None,
) -> str:
    """Format a user-facing rate-limit message showing remaining wait time."""
    if reset_at is None:
        return "GitHub request limit reached, try again later."
    current = time.time() if now is None else now
    remaining_s = reset_at - current
    if remaining_s <= 0:
        return "GitHub request limit reached, try again shortly."
    if remaining_s < 60:
        return "GitHub request limit reached, try again in less than a minute."
    minutes = math.ceil(remaining_s / 60)
    unit = "minute" if minutes == 1 else "minutes"
    return f"GitHub request limit reached, try again in ~{minutes} {unit}."


# ── Free /rate_limit fallback + HTTP helpers ────────────────────────────────

def fetch_rate_limit(*, timeout: float = 5.0) -> Optional[RateLimitInfo]:
    """Query ``GET https://api.github.com/rate_limit`` (does not count against quota).

    Returns ``RateLimitInfo`` for the ``core`` resource, or ``None`` on any error.
    """
    req = _build_github_request(RATE_LIMIT_URL)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            server_date = _parse_http_date(
                _get_header(getattr(resp, "headers", None), "Date")
            )
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        _close_http_error(e)
        return None
    except Exception:
        return None

    try:
        core = data["resources"]["core"]
        reset_ts = _parse_epoch_seconds(str(core.get("reset", "")))
        limit = _parse_int(str(core.get("limit", "")))
        remaining = _parse_int(str(core.get("remaining", "")))
    except (KeyError, TypeError, AttributeError):
        return None

    # Same clock-skew anchoring parse_reset_timestamp() applies to the headers:
    # a client clock minutes off would otherwise distort or instantly expire the
    # countdown this very endpoint exists to supply.
    if reset_ts is not None and server_date is not None:
        reset_ts = time.time() + (reset_ts - server_date)

    return RateLimitInfo(
        reset_at=reset_ts,
        limit=limit,
        remaining=remaining,
        status_code=200,
        source="rate_limit_api",
    )


def resolve_rate_limit_reset(
    info: RateLimitInfo,
    *,
    api_url: str = "",
    timeout: float = 5.0,
) -> RateLimitInfo:
    """If ``info`` lacks a reset timestamp and the request targeted ``api.github.com``,
    query ``GET /rate_limit`` once to obtain the reset time.

    Only adopts ``resources.core.reset`` when primary quota is actually exhausted
    (``remaining == 0``), so a secondary rate limit without ``Retry-After`` does
    not falsely inherit a ~60-minute primary window reset.
    """
    if info.reset_at is not None:
        return info
    if api_url and not is_github_api_url(api_url):
        return info
    fetched = fetch_rate_limit(timeout=timeout)
    if (
        fetched is not None
        and fetched.reset_at is not None
        and (fetched.remaining == 0 or info.remaining == 0)
    ):
        return RateLimitInfo(
            reset_at=fetched.reset_at,
            limit=fetched.limit if fetched.limit is not None else info.limit,
            remaining=fetched.remaining if fetched.remaining is not None else info.remaining,
            status_code=info.status_code,
            source="rate_limit_api",
        )
    return info


def urlopen_github(api_url: str, *, timeout: float = 10.0):
    """Open ``api_url`` via ``urllib.request.urlopen`` with GitHub headers,
    translating a rate-limited response into :class:`GitHubRateLimitError`."""
    req = _build_github_request(api_url)
    try:
        return urllib.request.urlopen(req, timeout=timeout)
    except urllib.error.HTTPError as e:
        info = extract_rate_limit(e)
        if info is not None:
            _close_http_error(e)
            info = resolve_rate_limit_reset(info, api_url=api_url)
            raise GitHubRateLimitError(info) from e
        raise


def make_github_releases(owner: str, repo: str, timeout: int = 10):
    """Create a ``GitHubReleases`` client that captures 403/429 rate-limit
    metadata on ``client.rate_limit``.

    Used with ``omotion.firmware_update.check_latest(..., releases=client)``
    and ``download_firmware(..., releases=client)``. Because ``check_latest``
    and ``download_firmware``'s per-asset loop catch generic exceptions,
    inspecting ``client.rate_limit`` afterward lets the caller distinguish a
    rate limit from offline/parse errors without modifying the SDK.
    """
    import requests
    from omotion.GitHubReleases import GitHubReleases

    class _RateLimitGitHubReleases(GitHubReleases):
        def __init__(self, owner_: str, repo_: str, timeout_: int = 10):
            super().__init__(owner_, repo_, timeout=timeout_)
            self.rate_limit: Optional[RateLimitInfo] = None

        def _get(self, endpoint: str) -> dict:
            url = f"{self.base_url}{endpoint}"
            resp = requests.get(
                url, headers=github_api_headers(url), timeout=self.timeout
            )
            if resp.status_code in (403, 429):
                reason = getattr(resp, "reason", "") or ""
                try:
                    body = (getattr(resp, "text", "") or "")[:4096]
                except Exception:
                    body = ""
                info = inspect_response(
                    resp.status_code, resp.headers, f"{reason} {body}".strip()
                )
                if info is not None:
                    info = resolve_rate_limit_reset(info, api_url=url)
                    self.rate_limit = info
                    raise GitHubRateLimitError(info)
            resp.raise_for_status()
            return resp.json()

        def download_asset(
            self,
            release: dict,
            asset_name: str,
            output_dir: Path = Path("."),
        ) -> Path:
            """Delegate to the SDK and translate a rate-limited failure.

            The SDK's own ``download_asset`` calls ``raise_for_status()``
            before it writes a single byte, so a 403/429 body never reaches
            the disk and there is nothing to re-implement here — and anything
            it grows later (a checksum, a signature check) applies to us too.

            ``self.rate_limit`` is set before re-raising because
            ``download_firmware``'s per-asset loop swallows our exception and
            raises ``FirmwareUpdateError`` instead, so the caller recovers the
            rate limit from the attribute rather than the traceback.
            """
            try:
                return super().download_asset(
                    release, asset_name, output_dir=output_dir
                )
            except Exception as e:
                info = extract_rate_limit(e)
                if info is None:
                    raise
                # No /rate_limit lookup: assets come from a download host, and
                # the API quota that endpoint reports doesn't govern them. A
                # reset here can only come from the response's own headers.
                self.rate_limit = info
                raise GitHubRateLimitError(info) from e

    return _RateLimitGitHubReleases(owner, repo, timeout_=timeout)
