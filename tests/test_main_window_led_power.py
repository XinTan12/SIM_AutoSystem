from __future__ import annotations

import importlib
import sys
import types
from pathlib import Path
from unittest import mock

import pytest
from PyQt5 import QtCore, QtWidgets

from sim_control.models import AppConfig


CONTROL_ROOT = Path(__file__).resolve().parents[1] / "control_wangbo"
if str(CONTROL_ROOT) not in sys.path:
    sys.path.insert(0, str(CONTROL_ROOT))
for module in ("MCUTriggerThread", "mvsdk", "FastCameraThread"):
    sys.modules.setdefault(module, types.ModuleType(module))
legacy_main = importlib.import_module("control_wangbo.main")


@pytest.fixture(scope="module")
def app():
    return QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


class FakeController(QtCore.QObject):
    state_changed = QtCore.pyqtSignal(object)
    busy_changed = QtCore.pyqtSignal(bool)
    error = QtCore.pyqtSignal(str)
    shutdown_finished = QtCore.pyqtSignal()

    def __init__(self, config, backend, parent):
        super().__init__(parent)
        self.is_closing = False
        self.is_shutdown = False
        self.initialize = mock.Mock()
        self.toggle = mock.Mock()
        self.shutdown = mock.Mock(side_effect=self._shutdown)

    def _shutdown(self):
        self.is_closing = True


class Host(QtWidgets.QWidget):
    setup_led_power_control = legacy_main.MainWindow.setup_led_power_control
    _on_led_power_state_changed = legacy_main.MainWindow._on_led_power_state_changed
    _on_led_power_busy_changed = legacy_main.MainWindow._on_led_power_busy_changed
    _on_led_power_error = legacy_main.MainWindow._on_led_power_error
    _on_led_power_shutdown_finished = legacy_main.MainWindow._on_led_power_shutdown_finished

    def __init__(self):
        super().__init__()
        from control_wangbo.CellSorting_ui import Ui_Single_Cell_Sorting
        self.ui = Ui_Single_Cell_Sorting()
        legacy_main.setup_scrollable_cellsorting_ui(self, self.ui)
        self.sim_app_config = AppConfig()
        self.sim_acquisition_controller = None


@pytest.fixture
def host(app):
    widget = Host()
    with mock.patch.object(legacy_main, "LedPowerController", FakeController):
        widget.setup_led_power_control()
    app.processEvents()
    yield widget
    widget.close()


def test_static_button_fits_right_of_sim9_and_scrolls_with_content(app):
    widget = Host()
    try:
        led, sim9 = widget.ui.btn_led_power, widget.ui.btn_sim9_acquire
        assert led.geometry() == QtCore.QRect(1370, 158, 100, 36)
        assert led.text() == "LED：OFF"
        assert led.font().family() == sim9.font().family()
        assert led.font().pointSize() == sim9.font().pointSize()
        assert led.parentWidget() is sim9.parentWidget()
        assert led.geometry().left() - sim9.geometry().right() - 1 == 10
        assert led.geometry().right() < widget.ui.grp_simConfiguration.geometry().left()
    finally:
        widget.close()


def test_wiring_is_idempotent_and_text_uses_confirmed_state(host):
    controller = host.led_power_controller
    host.setup_led_power_control()
    controller.initialize.assert_called_once()
    assert not host.ui.btn_led_power.isEnabled()
    controller.state_changed.emit(False)
    controller.busy_changed.emit(False)
    host.ui.btn_led_power.click()
    controller.toggle.assert_called_once()
    assert host.ui.btn_led_power.text() == "LED：OFF"
    controller.busy_changed.emit(True)
    host.ui.btn_led_power.click()
    controller.toggle.assert_called_once()
    controller.state_changed.emit(True)
    controller.busy_changed.emit(False)
    assert host.ui.btn_led_power.text() == "LED：ON"
    controller.state_changed.emit(False)
    assert host.ui.btn_led_power.text() == "LED：OFF"


def test_error_is_visible_and_unknown_remains_retryable(host):
    controller = host.led_power_controller
    controller.state_changed.emit(None)
    controller.busy_changed.emit(False)
    with mock.patch.object(legacy_main.qw.QMessageBox, "warning") as warning:
        controller.error.emit("LED 电源控制失败：status timeout")
    warning.assert_called_once()
    assert host.ui.btn_led_power.text() == "LED：未知"
    assert "status timeout" in host.ui.btn_led_power.toolTip()
    assert host.ui.btn_led_power.isEnabled()


def test_close_waits_for_led_before_saving_and_other_hardware_cleanup(host):
    controller = host.led_power_controller
    host.persist_sim_app_config_from_ui = mock.Mock()
    host.stop_immediate_live_mode = mock.Mock()
    event = mock.Mock()
    legacy_main.MainWindow.closeEvent(host, event)
    controller.shutdown.assert_called_once()
    event.ignore.assert_called_once()
    host.persist_sim_app_config_from_ui.assert_not_called()
    host.stop_immediate_live_mode.assert_called_once_with(reset_dropdown=False)
    assert not host.ui.btn_led_power.isEnabled()
    controller.is_shutdown = True
    with mock.patch.object(legacy_main.QTimer, "singleShot") as later:
        controller.shutdown_finished.emit()
    later.assert_called_once_with(0, host.close)


def test_close_starts_led_off_alongside_existing_acquisition_cancel(host):
    acquisition = types.SimpleNamespace(is_busy=True, stop=mock.Mock(), stage_adapter=None)
    host.sim_acquisition_controller = acquisition
    event = mock.Mock()
    with mock.patch.object(legacy_main.QTimer, "singleShot"):
        legacy_main.MainWindow.closeEvent(host, event)
    acquisition.stop.assert_called_once()
    host.led_power_controller.shutdown.assert_called_once()
    event.ignore.assert_called_once()


def test_loading_legacy_experiment_preserves_machine_led_settings():
    config = AppConfig()
    config.led_power.port = "COM4"
    merged = legacy_main.merge_legacy_sim_control_payload(
        config, {"led_power": {"port": "COM99"}},
    )
    assert merged.led_power.port == "COM4"
    assert merged.led_power is not config.led_power
