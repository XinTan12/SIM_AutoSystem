"""The MF DAQ dialog never executes a wrap trial without current dark consent."""

import pytest
from PyQt5 import QtCore, QtWidgets

from sim_control.main_window import SimMainWindow
from sim_control.main_window import daq as daq_gui
from tests.microfluidics.test_aotf_sim9_pattern_handoff import mf_live  # noqa: F401
from tests.test_aotf_standalone_gui import _observe


def test_dark_dialog_initially_cancels_and_requires_local_ack(mf_live):
    window, *_ = mf_live
    results = []

    def inspect():
        dialog = QtWidgets.QApplication.activeModalWidget()
        box = dialog.findChild(QtWidgets.QDialogButtonBox)
        run = box.button(QtWidgets.QDialogButtonBox.Ok)
        cancel = box.button(QtWidgets.QDialogButtonBox.Cancel)
        groups = dialog.findChild(QtWidgets.QComboBox)
        gap = dialog.findChild(QtWidgets.QDoubleSpinBox)
        dark = dialog.findChild(QtWidgets.QCheckBox)
        results.append((run.isEnabled(), cancel.isDefault(), groups.currentData(), gap.value()))
        dark.setChecked(True)
        groups.setCurrentIndex(1)
        run.click()

    QtCore.QTimer.singleShot(0, inspect)
    assert window._confirm_main_daq_wrap_test("488_1.75_2d_10ms") == (5, 10_000)
    assert results == [(False, True, 2, 10.0)]


@pytest.mark.parametrize("mode", ["cancel_dialog", "same", "changed_in_dialog", "active_live", "active_preview", "runtime_not_ready"])
def test_wrap_dark_consent_is_bound_to_current_config(mf_live, monkeypatch, mode):
    window, _, controller, _ = mf_live
    controller.connect_slm()
    controller.refresh_slm_repertoire()
    window.sim_slm_connected = True
    combo = window.ui.cmb_main_daq_test_target
    window._refresh_main_daq_test_targets()
    assert combo.findData("slm_wrap_qualification") >= 0
    combo.setCurrentIndex(combo.findData("slm_wrap_qualification"))
    confirmations, starts, runtime_calls = [], [], []
    monkeypatch.setattr(SimMainWindow, "_main_daq_inventory_block_reason", lambda _owner: "")
    monkeypatch.setattr(daq_gui, "read_daq_config_from_line_combos", lambda *_a, **_kw: window.sim_app_config.daq)
    monkeypatch.setattr(QtWidgets.QMessageBox, "information", lambda *_: None)
    monkeypatch.setattr(QtWidgets.QMessageBox, "warning", lambda *_: None)
    def confirm(_owner, name):
        confirmations.append(name)
        if mode == "changed_in_dialog":
            window.sim_app_config.camera.exposure_us += 1000
        return None if mode == "cancel_dialog" else (2, 10_000)

    def fake_runner(_runner, target, config, **kwargs):
        starts.append((target, config, kwargs))
        return "Synthetic dark trial"

    def runtime_ready(_owner, retry=None):
        runtime_calls.append(retry)
        return mode != "runtime_not_ready" or len(runtime_calls) == 1

    monkeypatch.setattr(SimMainWindow, "_confirm_main_daq_wrap_test", confirm)
    monkeypatch.setattr(daq_gui.DaqTestRunner, "run_test", fake_runner)
    monkeypatch.setattr(SimMainWindow, "_sim_runtime_ready", runtime_ready)
    monkeypatch.setattr(SimMainWindow, "_defer_aotf_record",
                        lambda *_: pytest.fail("Dark trial must never defer."))
    window.sim_immediate_live_active = mode == "active_live"
    window.sim_preview_active = mode == "active_preview"
    with monkeypatch.context() as patch:
        patch.setattr(window, "stop_immediate_live_mode", lambda **_: pytest.fail("Dark trial must not stop Live."))
        patch.setattr(window, "stop_sim_preview", lambda **_: pytest.fail("Dark trial must not stop preview."))
        window.ui.btn_main_daq_test.click()
    window.sim_immediate_live_active = window.sim_preview_active = False
    if mode in {"active_live", "active_preview"}:
        assert not confirmations and not runtime_calls
        assert "then click Test again" in window.ui.lbl_main_daq_status.text()
    else:
        assert len(confirmations) == 1
    assert all(retry is None for retry in runtime_calls)
    if mode == "same":
        _observe(lambda: len(starts) == 1 and window._daq_test_thread is None)
        target, config, kwargs = starts[0]
        assert target == "slm_wrap_qualification" and config == window.sim_app_config.daq
        assert kwargs["wrap_groups"] == 2 and kwargs["wrap_trial_guard_us"] == 10_000
        assert kwargs["wrap_dark_authorized"] is True
    elif mode in {"changed_in_dialog", "runtime_not_ready"}:
        assert "confirm again" in window.ui.lbl_main_daq_status.text()
    if mode != "same":
        assert not starts and window._daq_test_thread is None
