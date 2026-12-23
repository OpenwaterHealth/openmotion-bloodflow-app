"""
test_settings_offline_update_row.py — with no network, Settings → About shows
"Unable to check for updates (No network)" in neutral grey, never a red
"Check failed" (openmotion-bloodflow-app#811, fixed by #812, ships in 1.5.5).

Before the fix a Research build that could not reach GitHub showed a red
"Check failed" next to the Application version: red reads as a device fault
and the text did not say what failed. The fix classifies the update-check
exception (app_updater.is_network_error): a failure that never reached the
network makes the connector emit "No network connection", and the About row
then renders "Unable to check for updates (No network)" in the secondary
text colour; any other failure renders "Unable to check for updates".

The app checks for updates exactly once, 3 s after launch
(components/UpdateBanner.qml); 1.5.5 has no "Check for Updates" button. So
the offline condition has to exist when the app starts: the test closes the
app, takes the machine offline, relaunches, reads the row, restores the
network and relaunches once more as the online control.

The row is plain QML Text, which Qt does not expose to UI Automation (the
whole Settings modal shows 19 UIA texts: editable values and buttons only).
The row is therefore read from a screenshot with Windows' built-in OCR
engine (winrt_ocr.ps1), and its colour from the same screenshot's pixels.

Steps:
  1. Record the build under test from the running app's log header
     (version, build variant, SDK) and confirm the machine is online.
  2. Take the machine offline (see OW_OFFLINE_MODE) and confirm it.
  3. Close and relaunch the app offline; the log records
     "Update check failed: <network error>".
  4. Open Settings, scroll to the About card, screenshot it; OCR reads the
     app version and "Unable to check for updates (No network)"; neither
     "Check failed" nor "Up to date" is on the card.
  5. The same screenshot has no accent-red pixels (the old "Check failed"
     colour).
  6. Restore the network and confirm it.
  7. Close and relaunch the app online (control); the log records
     "App is up to date" (or "Update available"), OCR no longer reads the
     offline text, and the card is still not red.
  8. Write the evidence report: tests/test_logs/offline_update_row_<ts>.md
     (+ the two screenshots).

Preconditions
- Open-Motion Research 1.5.5 (or newer) installed and running; a Clinical
  build hides the row, so the test is skipped there.
- OW_OFFLINE_MODE=manual (default): the test asks the operator to turn
  Airplane mode on / off in the Windows quick settings and waits for the
  change (netsh wlan needs elevation on this machine, and Airplane mode is
  the only switch that takes this PC fully offline). This is the real
  offline condition and the one to use for the report.
  OW_OFFLINE_MODE=proxy: no network change; the app is relaunched with
  HTTPS_PROXY pointing at a closed local port, so the update request fails
  with "connection refused" before reaching the network. Automatic, but
  simulated; the report says so.
- Windows OCR with an English language pack (present on a stock en-US
  Windows 11); Windows PowerShell 5.1 runs winrt_ocr.ps1.
- No other test should run in the same session: the test relaunches the
  app twice.

Marked ``dev``: no laser, no scan, no power cycle; ~3 min plus the two
manual Airplane mode toggles.
"""

import os
import re
import socket
import subprocess
import time
from datetime import datetime
from pathlib import Path

import pyautogui
import pytest

from conftest import (
    LOG_DIR,
    SLEEP,
    _find_exe,
    _running_app_exe_path,
    ensure_visible,
    get_app_window,
    log,
    uia_window,
)
from console_bench import _app_processes, close_app
from hil_helpers import (
    RE_CONNECTED,
    click_panel,
    find_app_log,
    move_window_on_screen,
    wait_for_pattern,
)

pytestmark = pytest.mark.dev

STATE: dict = {"steps": [], "screenshots": {}, "pixels": {}, "ocr": {}}

ISSUE = "openmotion-bloodflow-app#811"

# Texts the About card's Application row can show (components/SettingsModal.qml).
OFFLINE_TEXT = "Unable to check for updates (No network)"
GENERIC_TEXT = "Unable to check for updates"
UPTODATE_TEXT = "Up to date"
OLD_TEXT = "Check failed"          # the pre-fix red text — must never appear
ROW_LABEL = "Application"

# components/AppTheme.qml — accentRed is what "Check failed" used to be drawn
# in; statusGreen is "Up to date"; textSecondary (dark) is the fixed row.
ACCENT_RED = (0xE7, 0x4C, 0x3C)
STATUS_GREEN = (0x2E, 0xCC, 0x71)
TEXT_SECONDARY_DARK = (0xBD, 0xC3, 0xC7)
COLOR_TOL = 28          # per-channel tolerance for anti-aliased text pixels
RED_PIXEL_MAX = 25      # anything above this is a red label, not noise

# app_updater.py log lines.
RE_UPDATE_FAILED = re.compile(r"Update check failed: (.*)$")
RE_UPDATE_OK = re.compile(r"App is up to date \(\S+ >= \S+\)|Update available: \S+")
RE_UPDATE_ANY = re.compile(r"Update check failed: |App is up to date \(|Update available: ")
# A failure that never reached the server; an HTTP error means it did.
RE_NETWORK_ERROR = re.compile(r"urlopen error|getaddrinfo|refused|timed out|unreachable|Errno", re.I)
RE_HTTP_ERROR = re.compile(r"HTTP Error \d+", re.I)

PROBE_HOST, PROBE_PORT = "api.github.com", 443
NETWORK_TOGGLE_TIMEOUT = 300    # s to wait for the operator's Airplane mode toggle
UPDATE_CHECK_TIMEOUT = 60       # s from launch to the update-check log line
WINDOW_TIMEOUT = 60             # s from launch to a visible window

OCR_SCRIPT = Path(__file__).resolve().parent / "winrt_ocr.ps1"

OFFLINE_MODE = os.environ.get("OW_OFFLINE_MODE", "manual").strip().lower()
# Port 9 (discard) is closed on this machine: urllib gets ECONNREFUSED from
# the proxy connect, which app_updater.is_network_error classifies as no
# network. The app itself reads no env vars; urllib's proxy lookup does.
PROXY_ENV = {"HTTPS_PROXY": "http://127.0.0.1:9", "HTTP_PROXY": "http://127.0.0.1:9", "NO_PROXY": ""}


# ─────────────────────────────────────────────
# Network
# ─────────────────────────────────────────────
def _online(timeout: float = 4.0) -> bool:
    """True when a TCP connection to api.github.com:443 succeeds — the same
    host the update check talks to."""
    try:
        with socket.create_connection((PROBE_HOST, PROBE_PORT), timeout=timeout):
            return True
    except OSError:
        return False


def _wait_network(want_online: bool, timeout: float) -> bool:
    """Poll the probe until it reports ``want_online``; log every 15 s."""
    deadline = time.monotonic() + timeout
    last = 0.0
    while time.monotonic() < deadline:
        if _online() is want_online:
            return True
        if time.monotonic() - last > 15:
            log.info(f"  waiting for the machine to be {'online' if want_online else 'offline'} "
                     f"({int(deadline - time.monotonic())} s left)")
            last = time.monotonic()
        time.sleep(2)
    return _online() is want_online


def _prompt(msg: str) -> None:
    """Operator instruction — the run is watched live in the Terminal panel."""
    bar = "═" * 70
    for line in (bar, f"  OPERATOR: {msg}", bar):
        log.warning(line)
        print(line, flush=True)


# ─────────────────────────────────────────────
# App launch / log
# ─────────────────────────────────────────────
def _app_running() -> bool:
    """True while an Open-Motion process exists. Not hil_helpers.is_app_alive:
    that matches window titles containing 'openmotion', so a terminal or
    Explorer window titled with the repo path counts as the app (seen on the
    first run of this test, 2026-12-22)."""
    return bool(_app_processes())


def _log_header(path: Path) -> dict:
    """Version / variant / SDK from the first lines of an app log."""
    out = {"version": "", "variant": "", "sdk": "", "install": ""}
    try:
        with path.open("r", encoding="utf-8", errors="replace") as f:
            head = [next(f, "") for _ in range(20)]
    except OSError:
        return out
    for line in head:
        m = re.search(r"Open-Motion (\S+) starting", line)
        if m:
            out["version"] = m.group(1)
        m = re.search(r"Build variant:\s+(\S+)", line)
        if m:
            out["variant"] = m.group(1)
        m = re.search(r"SDK:\s+(\S+)", line)
        if m:
            out["sdk"] = m.group(1)
        m = re.search(r"Install mode:\s+(\w+)", line)
        if m:
            out["install"] = m.group(1)
    return out


def _launch_app(extra_env: dict | None = None) -> Path:
    """Start the exe recorded in test_01 (else the newest install), wait for
    its window and for the new log file it rotates to. Returns that log."""
    exe = STATE.get("exe") or _find_exe()
    assert exe and os.path.exists(exe), "Open-Motion.exe not found — set OPENWATER_EXE"
    prev_log = find_app_log()
    env = os.environ.copy()
    if extra_env:
        env.update(extra_env)
    log.info(f"  launching {exe}" + (f" with {sorted(extra_env)}" if extra_env else ""))
    subprocess.Popen([exe], env=env)
    deadline = time.monotonic() + WINDOW_TIMEOUT
    while time.monotonic() < deadline and not ensure_visible():
        time.sleep(1)
    assert ensure_visible(), f"App window did not appear within {WINDOW_TIMEOUT} s after launching {exe}"
    move_window_on_screen()
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        lp = find_app_log()
        if lp and lp != prev_log:
            log.info(f"  new app log: {lp}")
            return lp
        time.sleep(1)
    pytest.fail(f"The relaunched app did not open a new log within 30 s (last log still {prev_log})")


def _relaunch(extra_env: dict | None = None) -> Path:
    n = close_app()
    log.info(f"  closed {n} app process(es)")
    assert not _app_running(), "An Open-Motion process is still running after close_app()"
    return _launch_app(extra_env)


def _update_outcome(log_path: Path) -> str:
    """The update-check line the launch wrote (any outcome), or ''."""
    line = wait_for_pattern(RE_UPDATE_ANY, log_path, 0, UPDATE_CHECK_TIMEOUT)
    return line or ""


# ─────────────────────────────────────────────
# Window focus / Settings modal
# ─────────────────────────────────────────────
def _focus_app() -> None:
    """Bring the app to the foreground even when Windows refuses
    SetForegroundWindow (error 1314): right after a relaunch the terminal or
    the Quick Settings flyout the operator used for Airplane mode owns the
    foreground lock, and conftest.require_focus() then fails. A real click
    on the header activates the window regardless (synthetic input is user
    input); pywinauto's set_focus() is the second try."""
    ensure_visible()
    for attempt in range(3):
        try:
            w = get_app_window()
            if getattr(w, "isActive", False):
                return
            pyautogui.click(w.left + w.width // 2, w.top + 12)
            time.sleep(0.8)
            w = get_app_window()
            if getattr(w, "isActive", False):
                log.info("  app activated by a header click")
                return
            try:
                uia_window().set_focus()
            except Exception as e:
                log.warning(f"  set_focus() failed: {e}")
            time.sleep(0.8)
        except Exception as e:
            log.warning(f"  _focus_app attempt {attempt + 1}: {e}")
            time.sleep(1)
    log.warning("  app window not reported active after 3 attempts — continuing with coordinate clicks")


def _text_present(title: str) -> bool:
    """Targeted UIA query — only for elements Qt exposes (buttons, editable
    values). Plain QML Text is NOT in the tree; use OCR for that."""
    try:
        return bool(uia_window().descendants(title=title))
    except Exception:
        return False


def _open_settings(timeout: float = 15.0) -> None:
    """Open Settings and wait until the About card's button is in the UIA
    tree ("Send Debug Logs" is a Button, so UIA does see it)."""
    _focus_app()
    click_panel("Settings")
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if _text_present("Send Debug Logs"):
            return
        time.sleep(1)
    pytest.fail(f"Settings modal did not open within {timeout:.0f} s (no 'Send Debug Logs' button in the UIA tree).")


def _close_settings() -> None:
    _focus_app()
    pyautogui.press("escape")
    time.sleep(SLEEP)


def _scroll_settings_to_bottom(max_rounds: int = 12) -> None:
    """Wheel the Settings ScrollView to its end — About is the last card.
    Qt's Flickable moves a bounded distance per wheel event however large
    the delta (six -40 events left the 20:02 run two thirds down), so send
    many small notches and stop when two successive window grabs match."""
    w = get_app_window()
    cx, cy = w.left + w.width // 2, w.top + w.height // 2
    pyautogui.moveTo(cx, cy, duration=0.2)
    prev = None
    for _ in range(max_rounds):
        for _ in range(8):
            pyautogui.scroll(-5)
            time.sleep(0.05)
        time.sleep(0.5)                                      # let the flick settle
        cur = pyautogui.screenshot(region=(w.left, w.top, w.width, w.height)).tobytes()
        if cur == prev:
            break
        prev = cur
    pyautogui.moveTo(w.left + 8, w.top + 8, duration=0.2)   # pointer off the card
    time.sleep(0.8)


# ─────────────────────────────────────────────
# Screenshot, OCR, pixels
# ─────────────────────────────────────────────
def _screenshot(name: str):
    """Window screenshot → tests/test_logs/offline_update_row_<name>.png."""
    LOG_DIR.mkdir(exist_ok=True)
    w = get_app_window()
    out = LOG_DIR / f"offline_update_row_{name}.png"
    img = pyautogui.screenshot(region=(w.left, w.top, w.width, w.height))
    img.save(str(out))
    STATE["screenshots"][name] = out
    log.info(f"  screenshot -> {out}")
    return img


def _ocr_lines(png: Path) -> list[str]:
    """Text lines Windows OCR reads from ``png`` (winrt_ocr.ps1)."""
    try:
        res = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
             "-File", str(OCR_SCRIPT), "-Path", str(png)],
            capture_output=True, text=True, timeout=120)
    except Exception as e:
        log.warning(f"  OCR failed to run: {e}")
        return []
    if res.returncode != 0:
        log.warning(f"  OCR exit {res.returncode}: {(res.stderr or '').strip()[:300]}")
    lines = [ln.strip() for ln in (res.stdout or "").splitlines() if ln.strip()]
    log.info(f"  OCR read {len(lines)} line(s) from {png.name}")
    return lines


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", s).strip().lower()


def _about_card_text(name: str) -> tuple[str, list[str]]:
    """Scroll Settings to the About card, screenshot it as ``name`` and OCR
    it. Returns (normalised joined text, raw OCR lines); the image is kept
    in STATE for the pixel step."""
    # Up to three grabs: the first can catch the card still below the fold
    # or the "System not found" warning toast (devices disconnected, 12 s
    # after launch) sliding over the card's corner; it auto-dismisses.
    lines: list[str] = []
    for attempt in range(3):
        _scroll_settings_to_bottom()
        img = _screenshot(name)
        STATE.setdefault("images", {})[name] = img
        lines = _ocr_lines(STATE["screenshots"][name])
        STATE["ocr"][name] = lines
        joined = _norm(" ".join(lines))
        if ROW_LABEL.lower() in joined and "sdk" in joined and "system not found" not in joined:
            break
        log.info(f"  About rows not clean in grab {attempt + 1} — retrying in 6 s")
        time.sleep(6)
    keep = [ln for ln in lines if re.search(
        r"Application|SDK|Unable|network|Check failed|Up to date|Update|\d+\.\d+\.\d+", ln, re.I)]
    log.info(f"  OCR lines of interest ({name}): {keep}")
    return _norm(" ".join(lines)), lines


def _count_pixels(img, color: tuple[int, int, int], tol: int = COLOR_TOL) -> int:
    import numpy as np
    arr = np.asarray(img.convert("RGB")).astype(int)
    return int((np.abs(arr - np.array(color)).max(axis=2) <= tol).sum())


# ─────────────────────────────────────────────
# Report
# ─────────────────────────────────────────────
def _record(step: str, expected: str, observed: str, ok: bool) -> None:
    STATE["steps"].append({"step": step, "expected": expected,
                           "observed": observed, "result": "PASS" if ok else "FAIL"})
    log.info(f"  [{'PASS' if ok else 'FAIL'}] {step}: {observed}")


def _write_report() -> Path:
    LOG_DIR.mkdir(exist_ok=True)
    ts = STATE.setdefault("ts", datetime.now().strftime("%Y%m%d_%H%M%S"))
    path = LOG_DIR / f"offline_update_row_{ts}.md"
    steps = STATE["steps"]
    all_pass = bool(steps) and all(s["result"] == "PASS" for s in steps)
    overall = "PASS" if all_pass and len(steps) >= 7 else ("INCOMPLETE" if all_pass else "FAIL")
    b = STATE.get("build", {})
    mode_text = ("real offline — Airplane mode turned on by the operator (Wi-Fi off, no other adapter)"
                 if OFFLINE_MODE == "manual" else
                 "simulated — app launched with HTTPS_PROXY=http://127.0.0.1:9 (connection refused before the network)")
    build_label = f"Open-Motion {b.get('version', '?')} {b.get('variant', '?')} (SDK {b.get('sdk', '?')})"
    lines = [
        f"# {build_label} — {ISSUE} — offline update-check row — HIL evidence",
        "",
        f"**Result:** {overall} — {build_label}  ",
        f"**Date:** {datetime.now().strftime('%Y-%m-%d %H:%M')}  ",
        f"**Test script:** `tests/test_settings_offline_update_row.py` (HIL suite, branch test/hil-suite)  ",
        f"**Offline condition:** {mode_text}",
        "",
        "## Build under test",
        "",
        "| Item | Value |",
        "|---|---|",
        f"| Application | {b.get('version', '?')} ({b.get('variant', '?')}, {b.get('install', '?')}) |",
        f"| SDK | {b.get('sdk', '?')} |",
        f"| Executable | `{STATE.get('exe', '?')}` |",
        f"| Host | {socket.gethostname()} |",
        f"| Offline app log | `{STATE.get('log_offline', '?')}` |",
        f"| Online control log | `{STATE.get('log_online', '?')}` |",
        "",
        "## What the fix must do",
        "",
        "With no network, Settings → About shows \"Unable to check for updates (No network)\" "
        "in the secondary text colour instead of a red \"Check failed\"; any other failure shows "
        "\"Unable to check for updates\". The row is Research-only (Clinical hides it).",
        "",
        "## Steps",
        "",
        "| # | Step | Expected | Observed | Result |",
        "|---|---|---|---|---|",
    ]
    for i, s in enumerate(steps, 1):
        obs = s["observed"].replace("|", "\\|").replace("\n", " ")
        exp = s["expected"].replace("|", "\\|")
        lines.append(f"| {i} | {s['step']} | {exp} | {obs} | **{s['result']}** |")
    lines += ["", "## Log evidence", ""]
    for key, label in (("line_offline", "Offline launch"), ("line_online", "Online control launch")):
        if STATE.get(key):
            lines += [f"{label}:", "", "```", STATE[key], "```", ""]
    lines += ["## Visual evidence", ""]
    for name, p in STATE["screenshots"].items():
        px = STATE["pixels"].get(name, {})
        lines.append(f"- `{p}` — accent-red pixels: {px.get('red', '?')}, status-green pixels: {px.get('green', '?')}")
        ocr = [ln for ln in STATE["ocr"].get(name, []) if re.search(
            r"Application|SDK|Unable|network|Check failed|Up to date|\d+\.\d+\.\d+", ln, re.I)]
        if ocr:
            lines.append(f"  - OCR (Windows.Media.Ocr) read on the About card: {ocr}")
    lines += [
        "",
        "The About-row texts are plain QML Text, which Qt does not expose to UI Automation, so "
        "they are read from the screenshot with Windows' built-in OCR. Red pixel count is the number "
        "of window pixels within ±28/channel of AppTheme.accentRed (#E74C3C), the colour the old "
        "\"Check failed\" label used; the Settings modal was scrolled to the About card before each "
        "screenshot.",
        "",
        "## Not covered here",
        "",
        "- The non-network failure branch (\"Unable to check for updates\" without \"(No network)\", "
        "e.g. a GitHub API error) was not produced on hardware; it is covered by the app repo's unit "
        "test `tests/test_update_check_offline.py`.",
        "- Clinical builds hide the Application row entirely; not applicable.",
        "",
    ]
    path.write_text("\n".join(lines), encoding="utf-8")
    STATE["report"] = path
    log.info(f"  report -> {path}")
    return path


# ─────────────────────────────────────────────
# Fixture
# ─────────────────────────────────────────────
@pytest.fixture(scope="class", autouse=True)
def _bench(app):
    """Leave the bench online with the app running, and always write the
    report — a failed step still produces evidence."""
    if OFFLINE_MODE not in ("manual", "proxy"):
        pytest.fail(f"OW_OFFLINE_MODE={OFFLINE_MODE!r}; use 'manual' or 'proxy'")
    if not OCR_SCRIPT.exists():
        pytest.fail(f"{OCR_SCRIPT} is missing — the About row can only be read by OCR")
    yield
    try:
        if OFFLINE_MODE == "manual" and not _online():
            _prompt("Turn Airplane mode OFF now (cleanup).")
            if not _wait_network(True, NETWORK_TOGGLE_TIMEOUT):
                log.warning("  machine still offline at teardown — turn Airplane mode off by hand")
        if STATE.get("settings_open"):
            try:
                _close_settings()
            except Exception as e:
                log.warning(f"  could not close Settings at teardown: {e}")
        if STATE.get("proxied") or not _app_running():
            log.info("  teardown: relaunching the app online")
            if _app_running():
                close_app()
            lp = _launch_app()
            STATE["proxied"] = False
            if not wait_for_pattern(RE_CONNECTED, lp, 0, 90):
                log.warning("  no CONNECTED line after the teardown relaunch — check the console")
    finally:
        if "report" not in STATE:
            _write_report()


# ─────────────────────────────────────────────
# Tests
# ─────────────────────────────────────────────
@pytest.mark.incremental
class TestOfflineUpdateRow:

    def test_01_build_and_baseline(self, app):
        """The running build is a Research app whose version/SDK are recorded from the log header, and the machine is online."""
        lp = find_app_log()
        assert lp, "No app log found — is the app running?"
        build = _log_header(lp)
        STATE["build"] = build
        STATE["exe"] = _running_app_exe_path() or _find_exe()
        log.info(f"  build: {build}  exe: {STATE['exe']}  log: {lp}")
        if build.get("variant", "").lower() == "clinical":
            pytest.skip("Clinical build hides the Application update row (#811 is Research-only)")
        online = _online()
        if not online:
            _prompt("Machine is offline — turn Airplane mode OFF so the baseline starts online.")
            online = _wait_network(True, NETWORK_TOGGLE_TIMEOUT)
        _record("Build and baseline",
                "Research build, version and SDK readable, machine online",
                f"Open-Motion {build.get('version')} {build.get('variant')} / SDK {build.get('sdk')}; online={online}",
                bool(build.get("version")) and online)
        assert build.get("version"), f"Could not read the version from {lp}"
        assert online, (
            f"Cannot reach {PROBE_HOST}:{PROBE_PORT} before the test starts — the baseline must be online "
            f"so the offline/online comparison means something."
        )

    def test_02_go_offline(self, app):
        """The machine is offline (operator turns Airplane mode on) — or, in proxy mode, the simulated condition is armed."""
        if OFFLINE_MODE == "proxy":
            STATE["proxied"] = True
            _record("Go offline", "offline condition in place",
                    "proxy mode: next launch gets HTTPS_PROXY=http://127.0.0.1:9 (simulated)", True)
            return
        _prompt("Turn Airplane mode ON now (Windows quick settings) and leave it on until asked.")
        ok = _wait_network(False, NETWORK_TOGGLE_TIMEOUT)
        _record("Go offline", f"no TCP route to {PROBE_HOST}:{PROBE_PORT}",
                "offline confirmed" if ok else f"still online after {NETWORK_TOGGLE_TIMEOUT} s", ok)
        assert ok, f"Machine still reaches {PROBE_HOST} after {NETWORK_TOGGLE_TIMEOUT} s — Airplane mode was not turned on."

    def test_03_relaunch_offline(self, app):
        """Relaunched offline, the app logs 'Update check failed: <network error>' (never an HTTP error)."""
        extra = PROXY_ENV if OFFLINE_MODE == "proxy" else None
        lp = _relaunch(extra)
        STATE["log_offline"] = lp
        line = _update_outcome(lp)
        STATE["line_offline"] = line
        m = RE_UPDATE_FAILED.search(line)
        reason = m.group(1) if m else ""
        ok = bool(m) and bool(RE_NETWORK_ERROR.search(reason)) and not RE_HTTP_ERROR.search(reason)
        _record("Relaunch offline", "log: Update check failed: <network error>",
                line.split(" - ", 3)[-1] if line else f"no update-check line within {UPDATE_CHECK_TIMEOUT} s", ok)
        assert line, f"No update-check line in {lp} within {UPDATE_CHECK_TIMEOUT} s of launch."
        assert m, f"Expected 'Update check failed' offline, got: {line}"
        assert RE_NETWORK_ERROR.search(reason) and not RE_HTTP_ERROR.search(reason), (
            f"The failure is not a network-class error, so the row would not say '(No network)': {reason}"
        )

    def test_04_about_row_text(self, app):
        """Settings → About (OCR of the screenshot): the Application row shows the version and 'Unable to check for updates (No network)'; no 'Check failed', no 'Up to date'."""
        _open_settings()
        STATE["settings_open"] = True
        text, lines = _about_card_text("offline")
        version = STATE["build"].get("version", "")
        offline_seen = "unable to check for updates" in text and "no network" in text
        old_seen = "check failed" in text
        uptodate_seen = "up to date" in text
        version_seen = bool(version) and version in text
        ok = offline_seen and version_seen and not old_seen and not uptodate_seen
        _record("About row offline (OCR)",
                f"'{ROW_LABEL}' row: {version} + '{OFFLINE_TEXT}'; no '{OLD_TEXT}', no '{UPTODATE_TEXT}'",
                f"OCR: offline text={offline_seen}, version {version}={version_seen}, "
                f"'{OLD_TEXT}'={old_seen}, '{UPTODATE_TEXT}'={uptodate_seen}; "
                f"{STATE['screenshots']['offline'].name}",
                ok)
        if not ok:
            log.warning(f"  OCR lines: {lines}")
        assert lines, f"OCR returned no text for {STATE['screenshots']['offline']} — is the English OCR pack installed?"
        assert not old_seen, f"The old red '{OLD_TEXT}' text is on the About card — #811 not fixed in this build."
        assert offline_seen, (
            f"'{OFFLINE_TEXT}' not read on the About card. OCR lines: {lines}. "
            f"Screenshot: {STATE['screenshots']['offline']}"
        )
        assert version_seen, f"Version {version} not read on the About card. OCR lines: {lines}"
        assert not uptodate_seen, f"'{UPTODATE_TEXT}' is on the card although the update check failed."

    def test_05_about_row_not_red(self, app):
        """The About-card screenshot has no accent-red (#E74C3C) pixels — the row is drawn in the secondary text colour."""
        img = STATE["images"]["offline"]
        red = _count_pixels(img, ACCENT_RED)
        green = _count_pixels(img, STATUS_GREEN)
        grey = _count_pixels(img, TEXT_SECONDARY_DARK)
        STATE["pixels"]["offline"] = {"red": red, "green": green, "grey": grey}
        ok = red <= RED_PIXEL_MAX
        _record("About row colour offline", f"accent-red pixels <= {RED_PIXEL_MAX}",
                f"red={red}, status-green={green}, secondary-text-grey={grey}", ok)
        _close_settings()
        STATE["settings_open"] = False
        assert ok, (
            f"{red} accent-red pixels in the Settings window (limit {RED_PIXEL_MAX}) — a red status label is "
            f"still drawn. See {STATE['screenshots']['offline']}"
        )

    def test_06_restore_network(self, app):
        """The machine is back online (operator turns Airplane mode off)."""
        if OFFLINE_MODE == "proxy":
            _record("Restore network", "online", "proxy mode: network was never changed; online=" + str(_online()), _online())
            assert _online(), f"{PROBE_HOST} unreachable although the network was never changed."
            return
        _prompt("Turn Airplane mode OFF now and wait for Wi-Fi to reconnect.")
        ok = _wait_network(True, NETWORK_TOGGLE_TIMEOUT)
        _record("Restore network", f"TCP route to {PROBE_HOST}:{PROBE_PORT}",
                "online confirmed" if ok else f"still offline after {NETWORK_TOGGLE_TIMEOUT} s", ok)
        assert ok, f"Machine still cannot reach {PROBE_HOST} after {NETWORK_TOGGLE_TIMEOUT} s."

    def test_07_control_online(self, app):
        """Relaunched online, the app logs 'App is up to date' (or 'Update available'); OCR no longer reads the offline text and the card is still not red."""
        time.sleep(3)   # let DNS/Wi-Fi settle after the reconnect
        lp = _relaunch(None)
        STATE["proxied"] = False
        STATE["log_online"] = lp
        line = _update_outcome(lp)
        STATE["line_online"] = line
        log_ok = bool(RE_UPDATE_OK.search(line))
        _open_settings()
        STATE["settings_open"] = True
        text, lines = _about_card_text("online")
        offline_seen = "no network" in text
        old_seen = "check failed" in text
        uptodate_seen = "up to date" in text
        img = STATE["images"]["online"]
        red = _count_pixels(img, ACCENT_RED)
        green = _count_pixels(img, STATUS_GREEN)
        STATE["pixels"]["online"] = {"red": red, "green": green}
        _close_settings()
        STATE["settings_open"] = False
        ok = log_ok and not offline_seen and not old_seen and red <= RED_PIXEL_MAX
        _record("Control online",
                f"log: App is up to date / Update available; card without '(No network)'; no red",
                f"{line.split(' - ', 3)[-1] if line else 'no update-check line'}; OCR: 'No network'={offline_seen}, "
                f"'{UPTODATE_TEXT}'={uptodate_seen}; red={red}, green={green}", ok)
        if not wait_for_pattern(RE_CONNECTED, lp, 0, 60):
            log.warning("  no console CONNECTED line within 60 s of the control relaunch (bench info only)")
        assert line, f"No update-check line in {lp} within {UPDATE_CHECK_TIMEOUT} s of the online launch."
        assert log_ok, f"Online launch did not log a successful check: {line}"
        assert not offline_seen, f"'(No network)' still on the About card with the network back. OCR lines: {lines}"
        assert not old_seen, f"'{OLD_TEXT}' on the card online."
        assert red <= RED_PIXEL_MAX, f"{red} accent-red pixels online (limit {RED_PIXEL_MAX})"

    def test_08_report(self, app):
        """The evidence report (Markdown + screenshots) is written to tests/test_logs."""
        path = _write_report()
        assert path.exists() and path.stat().st_size > 500, f"Report not written: {path}"
        log.info(f"  REPORT: {path}")
        for name, p in STATE["screenshots"].items():
            log.info(f"  SCREENSHOT {name}: {p}")
