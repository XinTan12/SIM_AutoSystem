"""Actual microfluidics window with enumerated fake ports and no serial opens."""

from PyQt5.QtCore import QSettings

from .test_main_window_hooks_integration import app, harness, legacy_main  # noqa: F401
from tests.sim_main_window_support import wait_for_qt_condition


def refresh(window):
    window.ui.btn_refresh.click()
    assert wait_for_qt_condition(lambda: window._legacy_camera_refresh_thread is None, 5)


def test_smc_defaults_to_com10_then_remembers_the_name_across_windows(harness, monkeypatch):
    key = harness.main._SMC_PORT_SETTING
    harness.smc_settings.clear()
    harness.ports = ["COM7", "COM10", "COM9"]
    window = harness.build_window()
    assert window.ui.cmb_singleChip.currentText() == "COM10"
    assert not harness.smc_settings.contains(key)  # A default is not an explicit choice.
    assert not harness.mcu_threads

    combo = window.ui.cmb_singleChip
    combo.setCurrentIndex(combo.findText("COM9"))
    combo.activated[str].emit("COM9")  # The same signal a manual dropdown selection emits.
    # New QSettings object reads the same on-disk preference, not the old combo.
    restored = QSettings(harness.smc_settings.fileName(), QSettings.IniFormat)
    assert restored.value(key) == "COM9"
    monkeypatch.setattr(harness.main, "_smc_port_preferences", lambda: restored)
    window.close()
    assert wait_for_qt_condition(lambda: not window.isVisible(), 5)

    harness.ports = ["COM9", "COM7", "COM10"]
    reopened = harness.build_window()
    assert reopened.ui.cmb_singleChip.currentIndex() == 0
    assert reopened.ui.cmb_singleChip.currentText() == "COM9"
    assert not harness.mcu_port_parameters and not harness.mcu_threads


def test_smc_missing_preference_is_never_replaced_by_a_fallback(harness, monkeypatch):
    key = harness.main._SMC_PORT_SETTING
    harness.smc_settings.setValue(key, "COM9")
    harness.ports = ["COM3", "COM10"]
    window = harness.build_window()
    assert window.ui.cmb_singleChip.currentText() == "COM10"
    assert harness.smc_settings.value(key) == "COM9"

    # Serial enumeration still works even if the optional camera scan fails.
    def optional_camera_unavailable():
        raise RuntimeError("fake camera SDK failure")

    monkeypatch.setattr(harness.main.mvsdk, "CameraEnumerateDevice", optional_camera_unavailable)
    harness.ports = ["COM3"]
    refresh(window)
    assert window.ui.cmb_singleChip.currentText() == ""
    window.ui.btn_portConnect.click()
    harness.dialogs["warning"].assert_called_once()
    assert not harness.mcu_port_parameters and not harness.mcu_threads
    assert harness.smc_settings.value(key) == "COM9"

    harness.ports = ["COM10", "COM9", "COM3"]
    refresh(window)
    assert window.ui.cmb_singleChip.currentText() == "COM9"
    assert not harness.mcu_port_parameters and not harness.mcu_threads
