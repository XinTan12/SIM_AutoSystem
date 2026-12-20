"""Actual integrated MF controls using real QThread but no physical devices."""
import importlib

from PyQt5.QtSerialPort import QSerialPort

from .test_main_window_hooks_integration import app, harness, legacy_main  # noqa: F401
from .test_mcu_trigger_shutdown import FakeSerialPort
from tests.sim_main_window_support import wait_for_qt_condition


def test_capture_and_release_after_serial_connect_without_fast_camera(harness, monkeypatch):
    # Use the actual MCU worker but with a fake Qt serial port whose class never opens a device.
    mcu = importlib.import_module("control_wangbo.MCUTriggerThread")
    ports = []

    class Serial(FakeSerialPort):
        ReadWrite = QSerialPort.ReadWrite
        NoError = QSerialPort.NoError
        TimeoutError = QSerialPort.TimeoutError
        Input = QSerialPort.Input

        def __init__(self, parent):
            super().__init__(is_open=False)
            self.setParent(parent)
            self.name = ""
            self.settings = {}
            ports.append(self)

        def setPortName(self, name):
            self.name = name

        def portName(self):
            return self.name

        def setBaudRate(self, val):
            self.settings["baud"] = int(val)

        def setDataBits(self, val):
            self.settings["data"] = int(val)

        def setStopBits(self, val):
            self.settings["stop"] = int(val)

        def setParity(self, val):
            self.settings["parity"] = int(val)

        def open(self, mode):
            assert self.name == "COM-test"
            assert mode == self.ReadWrite
            self.open_state = True
            return True

        def flush(self):
            self.calls.append(("flush",))
            self.drain()
            return True

        def clear(self, direction=QSerialPort.AllDirections):
            if direction != QSerialPort.Input:
                return super().clear()
            return True

    harness.camera_names = []
    harness.ports = ["COM-test"]
    monkeypatch.setattr(mcu, "QSerialPort", Serial)
    monkeypatch.setattr(harness.main, "MCUTriggerThread", mcu)
    window = harness.build_window()
    window.ui.cmb_singleChip.setCurrentIndex(0)
    assert not window.ui.btn_triggerCapture.isEnabled()
    assert not window.ui.btn_triggerRelease.isEnabled()
    window.ui.btn_triggerCapture.click()
    window.ui.btn_triggerRelease.click()
    assert not ports
    # Values are set only BEFORE the connection. No Fast Camera callback or
    # valueChanged signal should be needed to initialize the MCU after it opens.
    window.ui.spb_triggerCapture_time.setValue(20)
    window.ui.spb_triggerRelease_time.setValue(29)
    window.ui.btn_portConnect.click()
    assert wait_for_qt_condition(lambda: window.ui.btn_triggerCapture.isEnabled(), 5)
    assert window.FastCameraThread is None
    assert len(ports) == 1
    port = ports[0]
    assert port.settings == {"baud": 115200, "data": 8, "stop": 1, "parity": 0}
    window.ui.btn_triggerCapture.click()
    assert wait_for_qt_condition(lambda: bytes(port.transmitted) == bytes.fromhex("FE 14"), 5)
    window.ui.btn_triggerRelease.click()
    assert wait_for_qt_condition(lambda: bytes(port.transmitted) == bytes.fromhex("FE 14 FB 1D"), 5)
    window.ui.btn_portConnect.click()
    assert wait_for_qt_condition(lambda: window.MCUTriggerThread is None, 5)
    assert bytes(port.transmitted) == bytes.fromhex("FE 14 FB 1D FF FF")
    assert not window.ui.btn_triggerCapture.isEnabled()
    assert not window.ui.btn_triggerRelease.isEnabled()
