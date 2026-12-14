"""Offscreen checks for the standalone AOTF Live View controls."""

import pytest
from PyQt5 import QtCore, QtTest, QtWidgets

from sim_control.live_view import SimLiveViewWindow


@pytest.fixture
def live():
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    window = SimLiveViewWindow()
    yield window
    window.hide()
    window.deleteLater()
    app.processEvents()


def test_only_explicit_live_laser_click_requests_output(live):
    ui = live.ui
    laser = QtTest.QSignalSpy(live.live_laser_requested)
    assert ui.group_aotf_power.isHidden()
    assert not hasattr(ui, "check_standalone_laser")

    live.set_aotf_controls(visible=True, toggle_enabled=True)
    assert ui.button_live_laser.text() == "Live Laser: Off"
    assert not laser
    QtTest.QTest.keyClick(ui.button_live_laser, QtCore.Qt.Key_Return)
    assert not laser
    ui.button_live_laser.click()
    assert list(laser) == [[True]]
    live.set_aotf_controls(visible=False)
    assert ui.group_aotf_power.isHidden()
