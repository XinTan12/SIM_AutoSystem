"""The MF entry never treats a timed NI fault as a Live pattern failure."""

import os
from contextlib import nullcontext
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import numpy as np
import pytest
import tifffile
from PyQt5.QtWidgets import QMessageBox

from sim_control import adapters
from sim_control.main_window import SimMainWindow
from tests.test_aotf_daq import _fake_task_type
from tests.test_aotf_live_controller import off_confirmed
from tests.microfluidics.test_aotf_sim9_pattern_handoff import mf_live  # noqa: F401 - shared fixture
from tests.test_aotf_standalone_gui import _lit, _observe


@pytest.mark.parametrize("mode", ["confirmed", "miss_dark_ack", "native_stages"])
def test_formal_sim9_native_fault_with_live_off_requires_explicit_dark_reset(
    mf_live, monkeypatch, mode,
):
    window, live, controller, backend = mf_live
    cfg = window.sim_app_config
    folder = Path(cfg.config_path).parent / "captures"
    folder.mkdir()
    window._set_sim_save_path_controls(folder=str(folder))
    monkeypatch.setattr(SimMainWindow, "_sim_save_folder_gate", lambda *a, **kw: True)
    monkeypatch.setattr(SimMainWindow, "_reject_when_daq_unsynced", lambda *a, **kw: False)
    warnings = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: warnings.append(str(args[-1])))
    monkeypatch.setattr(QMessageBox, "information", lambda *args: warnings.append(str(args[-1])))
    controller.connect_slm()
    controller.refresh_slm_repertoire()
    window.sim_slm_connected = True

    native_error = "exception: access violation reading 0x0000000000000000"
    timed_calls = []
    cleanup_fails = False
    miss_dark_ack = mode == "miss_dark_ack"
    original_static = backend.write_aotf_static

    def fail_timed(device, plan, **kwargs):
        nonlocal cleanup_fails
        timed_calls.append((device, plan.sample_count))
        cleanup_fails = miss_dark_ack
        raise OSError(native_error)

    def fail_cleanup_if_needed(*args, **kwargs):
        if cleanup_fails:
            raise OSError("simulated NI output-off ACK missing")
        return original_static(*args, **kwargs)

    monkeypatch.setattr(backend, "write_aotf_static", fail_cleanup_if_needed)
    if mode == "native_stages":
        native_calls = []
        def make_task_driver():
            return SimpleNamespace(
                Task=_fake_task_type(native_calls, fail_off=True, exclusive_cleanup=True),
            )

        monkeypatch.setattr(adapters, "nidaqmx", make_task_driver())
        monkeypatch.setattr(adapters, "ni_driver_access", nullcontext)
        monkeypatch.setattr(adapters, "LineGrouping", SimpleNamespace(CHAN_FOR_ALL_LINES=1))
        ni = adapters.NIDaqAdapter()
        monkeypatch.setattr(ni, "play_waveform", fail_timed)
        # Only the timed method uses fake native task objects; all other
        # operations retain the MF fixture's fully simulated backend.
        monkeypatch.setattr(backend, "play_aotf_waveform", ni._play_aotf_waveform_in_driver)
    else:
        monkeypatch.setattr(backend, "play_waveform", fail_timed)
    assert controller.aotf_pattern_wavelength_nm is None
    assert not controller.live_laser_enabled and not _lit(backend)
    try:
        window.ui.btn_sim9_acquire.click()
        _observe(lambda: warnings and not window.sim_acquisition_in_progress)
        assert len(timed_calls) == 1, warnings
        assert any(native_error in text for text in warnings)
        assert controller.aotf_shutdown_pending
        if mode == "native_stages":
            popup = next(text for text in warnings if native_error in text)
            stage_lines = [line for line in popup.splitlines() if "AOTF NI \u00b7" in line]
            assert len(stage_lines) == 2, popup
            assert native_error in stage_lines[0]
            assert "gate clear failed" in stage_lines[1]
            ao_closed = native_calls.index(("close", "ao0"))
            assert ("gate", 0) in native_calls[ao_closed + 1:]
        if miss_dark_ack:
            assert any("simulated NI output-off ACK missing" in text for text in warnings)
        else:
            off_confirmed(backend.aotf_calls)
            assert not _lit(backend)

        window.ui.btn_sim9_acquire.click()
        assert len(timed_calls) == 1
        assert controller.aotf_shutdown_pending

        _observe(lambda: live.ui.button_live_laser.text() == "Retry Laser Off")
        cleanup_fails = False
        live.ui.button_live_laser.click()
        _observe(lambda: not controller.aotf_shutdown_pending)
        off_confirmed(backend.aotf_calls)
        assert not controller.live_laser_enabled and not _lit(backend)

        if mode == "native_stages":
            native_calls.clear()
            monkeypatch.setattr(adapters, "nidaqmx", make_task_driver())
        window.ui.btn_sim9_acquire.click()
        _observe(lambda: len(timed_calls) == 2 and not window.sim_acquisition_in_progress)
    finally:
        cleanup_fails = False
        if controller.aotf_shutdown_pending:
            controller.stop_immediate_live()



@pytest.mark.skipif(os.name != "nt", reason="Formal NI subprocess routing is Windows-only.")
@pytest.mark.parametrize("crash", [False, True])
def test_formal_sim9_submits_to_isolated_transport_and_waits_for_ack(mf_live, monkeypatch, crash):
    from sim_control import ni_formal_aotf

    window, live, controller, backend = mf_live
    cfg = window.sim_app_config
    folder = Path(cfg.config_path).parent / "isolated-captures"
    folder.mkdir()
    window._set_sim_save_path_controls(folder=str(folder))
    monkeypatch.setattr(SimMainWindow, "_sim_save_folder_gate", lambda *a, **kw: True)
    monkeypatch.setattr(SimMainWindow, "_reject_when_daq_unsynced", lambda *a, **kw: False)
    monkeypatch.setattr(SimMainWindow, "_show_sim_raw_stack_saved_dialog", lambda *a, **kw: None)
    warnings = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *a: warnings.append(str(a[-1])))
    monkeypatch.setattr(QMessageBox, "information", lambda *a: warnings.append(str(a[-1])))
    controller.connect_slm()
    controller.refresh_slm_repertoire()
    window.sim_slm_connected = True
    assert not controller.live_laser_enabled and controller.aotf_pattern_wavelength_nm is None

    entered, acknowledge = Event(), Event()
    records, parent_tasks = [], []

    def parent_task():
        parent_tasks.append(True)
        raise AssertionError("Formal SIM9 must not create a native NI task in the GUI process.")

    def child_transport(device, plan, *, off_mask, off_voltage, voltage, stop_event):
        records.append((device, plan, off_mask, off_voltage, voltage))
        entered.set()
        assert acknowledge.wait(5)
        if crash:
            raise OSError("simulated formal NI child EOF before output-off ACK")

    monkeypatch.setattr(adapters, "nidaqmx", SimpleNamespace(Task=parent_task))
    monkeypatch.setattr(ni_formal_aotf, "run_formal_aotf", child_transport)
    # Support a module import as well as an eagerly imported member in adapters.
    if hasattr(adapters, "run_formal_aotf"):
        monkeypatch.setattr(adapters, "run_formal_aotf", child_transport)
    ni = adapters.NIDaqAdapter()
    monkeypatch.setattr(backend, "play_aotf_waveform", ni.play_aotf_waveform)

    try:
        window.ui.btn_sim9_acquire.click()
        _observe(entered.is_set)
        assert not parent_tasks
        assert len(records) == 1
        device, plan, off_mask, off_voltage, voltage = records[0]
        assert (device, off_mask, off_voltage) == (cfg.daq.device_name, 0, 0)
        assert voltage == pytest.approx(cfg.aotf.voltage_for(488, 31, simulation=True))
        words = plan.packed_port_values
        camera = bool_mask(words, cfg.daq.camera_trigger_line)
        laser = bool_mask(words, cfg.daq.laser_488_line)
        assert len(words) == plan.sample_count and words.dtype == np.uint32
        assert np.count_nonzero(~camera[:-1] & camera[1:]) == 9
        assert np.any(laser) and not np.any(laser & ~camera)
        assert not np.any(words & np.uint32((1 << 9) | (1 << 11) | (1 << 12)))
        assert window.sim_acquisition_in_progress and not list(folder.glob("*.tif"))

        acknowledge.set()
        if crash:
            _observe(lambda: warnings and not window.sim_acquisition_in_progress)
            assert any("EOF before output-off ACK" in text for text in warnings)
            assert controller.aotf_shutdown_pending
            assert not list(folder.glob("*.tif"))
            window.ui.btn_sim9_acquire.click()
            assert len(records) == 1
            _observe(lambda: live.ui.button_live_laser.text() == "Retry Laser Off")
            live.ui.button_live_laser.click()
            _observe(lambda: not controller.aotf_shutdown_pending)
        else:
            _observe(lambda: len(list(folder.glob("*.tif"))) == 1)
            with tifffile.TiffFile(next(folder.glob("*.tif"))) as saved:
                assert len(saved.pages) == 9
            assert not controller.aotf_shutdown_pending
        assert not parent_tasks
    finally:
        acknowledge.set()
        _observe(lambda: not window.sim_acquisition_in_progress)
        if controller.aotf_shutdown_pending:
            controller.stop_immediate_live()


def bool_mask(words, ni_line):
    bit = int(ni_line.rsplit("line", 1)[1])
    return (words & np.uint32(1 << bit)) != 0
