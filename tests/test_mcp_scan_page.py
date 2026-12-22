"""The scan page's side of the MCP control tools (#818).

``MotionConnector.request_remote_action`` asks the page to press its own
Start / Stop / Check button. This loads the real pages/BloodFlow.qml (the
harness of ``test_notes_space_shortcut``) and checks what the page answers
and does: the same refusals a greyed-out button stands for, and a start
that goes through the button's handler.
"""

from PyQt6.QtCore import pyqtProperty, pyqtSignal, pyqtSlot

import pytest

from tests import test_notes_space_shortcut as harness

pytestmark = pytest.mark.unit


class _Stub(harness._StubMotionInterface):
    remoteActionRequested = pyqtSignal(int, str, "QVariantMap")
    connectionChanged = pyqtSignal()
    configLog = pyqtSignal(str)
    configProgress = pyqtSignal(int)
    configFinished = pyqtSignal(bool, str)

    def __init__(self, parent=None):
        super(_Stub, self).__init__(parent)
        self.connected = False
        self.answers = {}
        self.scan_settings = None
        self.storage_checks = 0
        self.configured = []

    @pyqtProperty(bool, notify=connectionChanged)
    def consoleConnected(self):
        return self.connected

    @pyqtProperty(bool, notify=connectionChanged)
    def leftSensorConnected(self):
        return self.connected

    @pyqtProperty(bool, notify=connectionChanged)
    def rightSensorConnected(self):
        return False

    @pyqtProperty(bool, notify=connectionChanged)
    def deviceInitBusy(self):
        return False

    def connect_devices(self):
        self.connected = True
        self.connectionChanged.emit()

    @pyqtSlot(int, str)
    def remoteActionAnswered(self, request_id, refusal):
        self.answers[request_id] = refusal

    @pyqtSlot(int, int, int)
    def noteScanSettings(self, left_mask, right_mask, duration_sec):
        self.scan_settings = (left_mask, right_mask, duration_sec)

    @pyqtSlot(result=bool)
    def checkStorageForScan(self):
        self.storage_checks += 1
        return True

    @pyqtSlot(int, int)
    def startConfigureCameraSensors(self, left_mask, right_mask):
        """The scan's first step. It never finishes here, so the page stays
        in a started scan."""
        self.configured.append((left_mask, right_mask))

    @pyqtSlot()
    def cancelConfigureCameraSensors(self):
        pass

    @pyqtSlot(result=bool)
    def isPipelineIdle(self):
        return True

    @pyqtSlot(result=bool)
    def isConfigInFlight(self):
        return False


@pytest.fixture
def page(monkeypatch):
    monkeypatch.setattr(harness, "_StubMotionInterface", _Stub)
    p = harness._load_page()
    yield p
    p.view.close()
    p.view.deleteLater()
    harness.QTest.qWait(0)


def _ask(page, action, **args):
    request_id = len(page.stub.answers) + 1
    page.stub.remoteActionRequested.emit(request_id, action, args)
    page.pump()
    return page.stub.answers[request_id]


def test_the_page_reports_its_scan_settings(page):
    assert page.stub.scan_settings == (
        page.root.property("leftMask"), page.root.property("rightMask"), 3600)


def test_nothing_starts_without_devices(page):
    assert "must be connected" in _ask(page, "start_scan")
    assert "must be connected" in _ask(page, "run_contact_check")
    assert _ask(page, "stop_scan") == "No scan is running."
    assert page.root.property("scanning") is False
    assert page.stub.storage_checks == 0


def test_start_goes_through_the_start_button(page):
    page.stub.connect_devices()
    page.pump()
    assert _ask(page, "start_scan", leftMask=129, rightMask=0, durationSec=30) == ""
    assert page.stub.storage_checks == 1          # the button's own gate ran
    assert page.root.property("scanning") is True
    assert page.stub.configured == [(129, 0)]
    assert (page.root.property("leftMask"), page.root.property("rightMask"),
            page.root.property("durationSec"),
            page.root.property("freeRun")) == (129, 0, 30, False)
    assert page.stub.scan_settings == (129, 0, 30)
    assert "already running" in _ask(page, "start_scan")
    assert "already running" in _ask(page, "run_contact_check")


def test_start_refuses_an_empty_camera_selection(page):
    page.stub.connect_devices()
    page.pump()
    assert _ask(page, "start_scan", leftMask=0, rightMask=0) == (
        "No cameras are selected.")
    assert page.root.property("scanning") is False


def test_duration_zero_means_until_stopped(page):
    page.stub.connect_devices()
    page.pump()
    assert _ask(page, "start_scan", durationSec=0) == ""
    assert page.root.property("freeRun") is True
    assert page.stub.scan_settings[2] == 0


def test_stop_goes_through_the_stop_button(page):
    page.stub.connect_devices()
    page.pump()
    assert _ask(page, "start_scan") == ""
    assert _ask(page, "stop_scan") == ""
    page.pump(300)
    assert page.root.property("scanning") is False
