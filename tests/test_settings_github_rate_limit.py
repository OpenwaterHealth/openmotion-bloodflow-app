"""Settings -> About displays GitHub rate-limit status and wait time (#803).

Loads the real components/SettingsModal.qml offscreen with a stubbed
MotionInterface exposing ``githubRateLimited``, ``githubRateLimitMessage``,
and ``refreshGitHubRateLimit()``.

Unit-marked: no app launch, no hardware, offscreen Qt platform.
"""

import pytest
from PyQt6.QtCore import QObject, QUrl, pyqtProperty, pyqtSignal, pyqtSlot
from PyQt6.QtQml import QQmlComponent, QQmlEngine, qmlRegisterSingletonInstance
from PyQt6.QtQuick import QQuickWindow

from test_settings_modal_mode_gates import (  # noqa: E402
    SETTINGS_MODAL_QML,
    _basic_controls_style,
    _find_card,
    _invoke,
)
from test_settings_firmware_target_version import _FirmwareStub  # noqa: E402

pytestmark = pytest.mark.unit


class _RateLimitStub(_FirmwareStub):
    githubRateLimitChanged = pyqtSignal()
    updateAvailable = pyqtSignal(str, str)
    updateNotAvailable = pyqtSignal()
    updateProgress = pyqtSignal(str)
    updateCheckFailed = pyqtSignal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._rl_active = False
        self._rl_msg = ""
        self._rl_scopes = frozenset()
        self.refresh_calls = 0

    def setRateLimit(self, active: bool, message: str = "",
                     scopes=("app", "firmware")):
        """``scopes`` says which checks were refused; both, by default."""
        self._rl_active = active
        self._rl_msg = message
        self._rl_scopes = frozenset(scopes) if active else frozenset()
        self.githubRateLimitChanged.emit()

    @pyqtProperty(bool, notify=githubRateLimitChanged)
    def githubRateLimited(self) -> bool:
        return self._rl_active

    @pyqtProperty(bool, notify=githubRateLimitChanged)
    def githubAppRateLimited(self) -> bool:
        return self._rl_active and "app" in self._rl_scopes

    @pyqtProperty(bool, notify=githubRateLimitChanged)
    def githubFirmwareRateLimited(self) -> bool:
        return self._rl_active and "firmware" in self._rl_scopes

    @pyqtProperty(str, notify=githubRateLimitChanged)
    def githubRateLimitMessage(self) -> str:
        return self._rl_msg

    @pyqtSlot()
    def refreshGitHubRateLimit(self) -> None:
        self.refresh_calls += 1


@pytest.fixture(scope="module")
def modal():
    stub = _RateLimitStub()
    qmlRegisterSingletonInstance("OpenMotion", 1, 0, "MotionInterface", stub)
    engine = QQmlEngine()
    with _basic_controls_style():
        component = QQmlComponent(engine, QUrl.fromLocalFile(str(SETTINGS_MODAL_QML)))
    if component.isError():
        raise RuntimeError("\n".join(e.toString() for e in component.errors()))
    window = QQuickWindow()
    window.resize(1200, 800)
    window.show()
    obj = component.create()
    assert obj is not None, "\n".join(e.toString() for e in component.errors())
    obj.setParentItem(window.contentItem())
    obj.stub = stub
    yield obj
    obj.setParentItem(None)
    obj.deleteLater()
    window.close()
    del engine
    del stub


def _visible_texts(parent):
    out = []
    for child in parent.findChildren(QObject):
        try:
            text = child.property("text")
            vis = child.property("visible")
        except RuntimeError:
            continue
        if isinstance(text, str) and text and vis is True:
            out.append(text)
    return out


def test_about_card_shows_rate_limit_notice_and_suppresses_false_uptodate(modal):
    stub = modal.stub
    stub.setFlags(clinical=False, engineering=False)
    stub.setIdentity(connected={"console": True, "left": False, "right": False}, serials={})
    # Firmware check failed due to rate limit -> latest is empty, avail is False.
    stub.setFirmware("console", "1.8.2", "", False)
    msg = "GitHub request limit reached, try again in ~15 minutes."
    stub.setRateLimit(True, msg)

    before = stub.refresh_calls
    _invoke(modal, "open")
    try:
        assert stub.refresh_calls == before + 1
        about = _find_card(modal, "About")
        notice = about.findChild(QObject, "githubRateLimitNotice")
        assert notice is not None
        assert notice.property("visible") is True
        assert msg in notice.property("text")

        texts = _visible_texts(about)
        assert "Rate limited" in texts
        assert "Up to date" not in texts
    finally:
        stub.setRateLimit(False, "")
        _invoke(modal, "close")


def test_application_row_and_firmware_uptodate_gate_on_rate_limit(modal):
    stub = modal.stub
    stub.setFlags(clinical=False, engineering=False)
    stub.setIdentity(connected={"console": True, "left": False, "right": False}, serials={})
    stub.setFirmware("console", "1.8.2", "", False)

    # Rate-limited failure on Application check -> shows "Rate limited" + notice.
    msg = "GitHub request limit reached, try again in ~10 minutes."
    stub.setRateLimit(True, msg)
    stub.updateCheckFailed.emit(msg)
    _invoke(modal, "open")
    try:
        about = _find_card(modal, "About")
        notice = about.findChild(QObject, "githubRateLimitNotice")
        assert notice.property("visible") is True
        texts = _visible_texts(about)
        assert "Rate limited" in texts
        assert "Check failed" not in texts

        # Rate limit clears before firmware check resolves: notice hides,
        # unchecked firmware (latest == "") must NOT falsely show "Up to date",
        # and Application failure falls back to "Check failed".
        stub.setRateLimit(False, "")
        assert notice.property("visible") is False
        texts = _visible_texts(about)
        assert "Up to date" not in texts
        assert "Check failed" in texts

        # Once firmware check actually resolves with latest == installed, "Up to date" appears.
        stub.setFirmware("console", "1.8.2", "1.8.2", False)
        texts = _visible_texts(about)
        assert "Up to date" in texts
    finally:
        stub.updateNotAvailable.emit()
        stub.setRateLimit(False, "")
        _invoke(modal, "close")


def test_about_card_hides_rate_limit_notice_in_clinical_mode(modal):
    stub = modal.stub
    stub.setFlags(clinical=True, engineering=False)
    stub.setRateLimit(True, "GitHub request limit reached, try again in ~15 minutes.")
    _invoke(modal, "open")
    try:
        about = _find_card(modal, "About")
        notice = about.findChild(QObject, "githubRateLimitNotice")
        assert notice is not None
        assert notice.property("visible") is False
    finally:
        stub.setFlags(clinical=False, engineering=False)
        stub.setRateLimit(False, "")
        _invoke(modal, "close")


def test_a_firmware_rate_limit_does_not_relabel_the_application_row(modal):
    """The app check failed on its own (offline, say) while only the firmware
    check was throttled: the app row must still read "Check failed" (#803
    review, finding 7)."""
    stub = modal.stub
    stub.setFlags(clinical=False, engineering=False)
    stub.setIdentity(connected={"console": True, "left": False, "right": False}, serials={})
    stub.setFirmware("console", "1.8.2", "", False)

    msg = "GitHub request limit reached, try again in ~12 minutes."
    stub.setRateLimit(True, msg, scopes=("firmware",))
    stub.updateCheckFailed.emit("urlopen error [Errno 8] nodename nor servname provided")
    _invoke(modal, "open")
    try:
        about = _find_card(modal, "About")
        # The shared notice still appears — something was rate-limited.
        assert about.findChild(QObject, "githubRateLimitNotice").property("visible") is True
        texts = _visible_texts(about)
        assert "Check failed" in texts      # the app row tells the truth
        assert "Rate limited" in texts      # ...and the firmware row does too
    finally:
        stub.updateNotAvailable.emit()
        stub.setRateLimit(False, "")
        _invoke(modal, "close")
