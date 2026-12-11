"""Offline app-update check (#811): the Settings row says "Unable to check
for updates (No network)" in a neutral color, never a red "Check failed"."""
import socket
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import MagicMock

import pytest

import app_updater

pytestmark = pytest.mark.unit

SETTINGS_QML = Path(__file__).resolve().parent.parent / "components" / "SettingsModal.qml"


@pytest.mark.parametrize("exc,expected", [
    (urllib.error.URLError(socket.gaierror(11001, "getaddrinfo failed")), True),
    (urllib.error.URLError(ConnectionRefusedError()), True),
    (urllib.error.URLError(TimeoutError("timed out")), True),
    (TimeoutError("The read operation timed out"), True),
    (ConnectionResetError(), True),
    (urllib.error.HTTPError("u", 403, "rate limited", {}, None), False),
    (urllib.error.URLError("unknown url type: x"), False),
    (ValueError("bad json"), False),
])
def test_is_network_error(exc, expected):
    assert app_updater.is_network_error(exc) is expected


def _connector():
    c = MagicMock()
    c._app_config = {"clinicalMode": False}
    c._beta_enabled.return_value = False
    return c


def _failed_with(monkeypatch, exc):
    def boom(*a, **k):
        raise exc
    monkeypatch.setattr(urllib.request, "urlopen", boom)
    c = _connector()
    app_updater.check_for_updates(c)
    c.updateCheckFailed.emit.assert_called_once()
    return c.updateCheckFailed.emit.call_args.args[0]


def test_offline_check_emits_no_network_message(monkeypatch):
    msg = _failed_with(monkeypatch, urllib.error.URLError(socket.gaierror(11001, "getaddrinfo failed")))
    assert msg == app_updater.NO_NETWORK_MESSAGE


def test_server_error_keeps_its_own_message(monkeypatch):
    msg = _failed_with(monkeypatch, urllib.error.HTTPError("u", 403, "rate limited", {}, None))
    assert msg != app_updater.NO_NETWORK_MESSAGE


def test_settings_row_matches_message_and_is_not_red():
    qml = SETTINGS_QML.read_text(encoding="utf-8")
    assert f'msg === "{app_updater.NO_NETWORK_MESSAGE}"' in qml, \
        "SettingsModal must match app_updater.NO_NETWORK_MESSAGE exactly"
    assert '"Check failed"' not in qml
    row = qml[qml.index('root.appUpdateStatus === "failed"'):]
    row = row[:row.index("}")]
    assert "Unable to check for updates (No network)" in row
    assert "accentRed" not in row and "colTextSec" in row
