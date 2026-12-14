"""Controller-to-waveform Record integration. All devices are simulation adapters."""

from __future__ import annotations

import time

import numpy as np
import pytest
from PyQt5 import QtTest, QtWidgets

from sim_control.aotf import AotfConfig
from sim_control.controller import SimAcquisitionController
from sim_control.models import (
    AppConfig, BackendConfig, CameraConfig, ReconstructionConfig, SimTaskConfig, ZScanConfig,
)


@pytest.fixture(scope="module")
def app():
    return QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


def wait(app, predicate):
    until = time.monotonic() + 8
    while not predicate() and time.monotonic() < until:
        app.processEvents()
        QtTest.QTest.qWait(2)
    assert predicate(), "simulated acquisition did not complete"


@pytest.mark.parametrize(("mode", "power", "frame_counts"), [
    ("sim9", 37, [9]),
    ("autofocus", 37, [1, 1, 9]),
    ("z_stack", 37, [9, 9]),
    ("widefield", 0, [1, 1]),
])
def test_record_power_is_snapshotted_and_gates_follow_exposure(app, tmp_path, mode, power, frame_counts):
    aotf = AotfConfig()
    aotf.live_percent[488] = 89
    aotf.record_percent[488] = power
    config = AppConfig(aotf=aotf, config_version=26,
                       backend=BackendConfig(simulation_mode=True))
    owner = SimAcquisitionController(config.backend, app_config=config)
    try:
        owner.connect_camera()
        owner.connect_slm()
        if mode in {"autofocus", "z_stack", "widefield"}:
            owner.connect_stage()
        result, errors, payloads = [], [], []
        owner.signal_acquisition_failed.connect(lambda _, message: errors.append(message))
        if mode == "widefield":
            owner.signal_widefield_result_ready.connect(lambda notice: result.append(notice["result"]))
        elif mode == "z_stack":
            owner.signal_z_stack_result_ready.connect(result.append)
        else:
            owner.signal_acquisition_ready.connect(result.append)
        worker_slot = owner._worker.slot_start
        owner.signal_start_worker.disconnect(worker_slot)
        sample_payload = payloads.append
        owner.signal_start_worker.connect(sample_payload)

        focus = ZScanConfig(enabled=(mode != "sim9"), num_steps=1, step_um=0.2,
                            select_focus_plane=(mode == "autofocus"), exposure_preset_ms=8,
                            return_to_initial_z=False)
        task = SimTaskConfig(laser_wavelength_nm=488,
                             camera=CameraConfig(roi_width=16, roi_height=16, exposure_us=10_000))
        if mode == "widefield":
            owner.start_widefield_acquisition(task, output_path=tmp_path / "widefield.tif", z_scan_config=focus)
        elif mode == "z_stack":
            owner.start_z_stack_acquisition(task, output_path=tmp_path / "stack.tif", z_scan_config=focus,
                                            position_output_directory=tmp_path, raw_output_path=tmp_path / "stack.tif")
        elif mode == "autofocus":
            owner.start_single_acquisition(task, z_scan_config=focus, position_output_directory=tmp_path,
                                           raw_output_path=tmp_path / "image.tif",
                                           reconstruction_config=ReconstructionConfig(enabled=False))
        else:
            owner.start_single_acquisition(task, prepare_running_order=True, z_scan_enabled=False,
                                           reconstruction_config=ReconstructionConfig(enabled=False))

        assert len(payloads) == 1
        assert payloads[0]["record_percent"] == power
        # Change the preset before the payload is delivered, making the race deterministic.
        aotf.record_percent[488] = 95
        owner.signal_start_worker.disconnect(sample_payload)
        owner.signal_start_worker.connect(worker_slot)
        events = owner.daq_adapter._daq.aotf_calls
        events.clear()
        owner.signal_start_worker.emit(payloads[0])
        wait(app, lambda: bool((result or errors) and not owner.is_busy))
        assert not errors, errors
        assert result and getattr(result[0], "status", "complete") == "complete", result

        positions = [i for i, event in enumerate(events) if event[0] == "waveform"]
        assert [events[i][-1].metadata["frame_count"] for i in positions] == frame_counts
        off_v = aotf.off_voltage(simulation=True)
        power_v = aotf.voltage_for(488, power, simulation=True)
        last = -1
        for i in positions:
            earlier = events[last + 1 : i]
            ao_indices = [j for j, event in enumerate(earlier) if event[0] == "ao0"]
            assert ao_indices
            last_ao = ao_indices[-1]
            assert earlier[last_ao][-1] == pytest.approx(power_v)
            assert any(event[0] == "gate" and event[-1] == 0 for event in earlier[:last_ao])
            plan = events[i][-1]
            expected = np.zeros(plan.sample_count, dtype=bool)
            for first, past in zip(plan.metadata["frame_start_samples"], plan.metadata["frame_end_samples"]):
                expected[first:past] = True
            packed = plan.packed_port_values
            assert np.array_equal((packed & (1 << 8)) != 0, expected)
            assert np.array_equal((packed & (1 << 10)) != 0, expected if power else np.zeros_like(expected))
            assert not np.any(packed & ((1 << 9) | (1 << 11) | (1 << 12)))
            last = i
        assert [item[-1] for item in events[positions[-1]+1:] if item[0] == "ao0"][-1] == pytest.approx(off_v)
        assert [item[-1] for item in events[positions[-1]+1:] if item[0] == "gate"][-1] == 0
        assert not owner.aotf_shutdown_pending
    finally:
        assert owner.shutdown()
