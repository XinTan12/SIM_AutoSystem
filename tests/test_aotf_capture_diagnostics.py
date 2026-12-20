"""SIM diagnostic tests with injectable fakes. Never instantiate hardware."""

from __future__ import annotations

import threading
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import numpy as np
import pytest

from sim_control.adapters import HardwareError
from sim_control.aotf import AotfConfig
from sim_control.daq_testing import (
    DAQ_PULSE_TEST_ROLES,
    SIM_ACQUISITION_TEST_ID,
    SLM_ACTIVATION_TIMING_TEST_ID,
    DaqTestRunner,
    build_daq_test_target_items,
)
from sim_control.models import AppConfig, BackendConfig, PatternPreparationResult


@pytest.fixture
def rig(monkeypatch):
    config = AppConfig(
        config_version=26,
        backend=BackendConfig(simulation_mode=True),
        aotf=AotfConfig(live_percent={488: 87, 561: 99}, record_percent={488: 37, 561: 52}),
    )
    name = "561_1.75_2d_50ms"
    camera, slm, daq = [mock.Mock() for _ in range(3)]
    camera.apply_config.return_value = {"recommended_inter_frame_gap_us": 6500}
    camera.read_frame_sequence.return_value = (np.zeros((9, 2, 2), dtype=np.uint16), [])
    slm.select_running_order.return_value = {
        "running_order_index": 1,
        "running_order_name": name,
        "pattern_result": PatternPreparationResult(
            pattern_files=[name] * 9,
            handles=[-1],
            metadata={"running_order_name": name, "running_order_index": 1},
        ),
    }
    calls = mock.Mock()
    for label, device in (("camera", camera), ("slm", slm), ("daq", daq)):
        calls.attach_mock(device, label)
    runner = DaqTestRunner(camera, slm, daq, config, selected_laser_nm=488)
    monkeypatch.setattr(runner, "_validate_slm_repertoire", lambda: SimpleNamespace(
        repertoire_name="simulated", running_orders=[(1, name)], mask_radius_mm=1.75,
    ))
    monkeypatch.setattr(runner, "_test_capture_path", lambda *_: Path("fake.tiff"))
    monkeypatch.setattr(runner, "_write_uint16_tiff", calls.write)
    return runner, config, calls


def test_aotf_daq_page_does_not_offer_or_run_independent_laser_pulse(rig):
    runner, config, calls = rig
    assert [target for target, _ in build_daq_test_target_items(config.daq, aotf_enabled=True)] == [
        SIM_ACQUISITION_TEST_ID, SLM_ACTIVATION_TIMING_TEST_ID,
    ]
    for role in DAQ_PULSE_TEST_ROLES:
        with pytest.raises(HardwareError, match="禁止独立激光脉冲"):
            runner.run_test(role, config.daq, selected_laser_nm=561, stop_event=threading.Event())
    assert calls.mock_calls == []


@pytest.mark.parametrize("power", [0, 52])
def test_aotf_diagnostic_uses_locked_record_not_live_and_keeps_nine_windows(rig, power):
    initial, config, calls = rig
    config.aotf.record_percent[561] = power
    runner = DaqTestRunner(initial.camera_adapter, initial.slm_adapter, initial.daq_adapter,
                           config, selected_laser_nm=488)
    runner._validate_slm_repertoire = initial._validate_slm_repertoire
    runner._test_capture_path = initial._test_capture_path
    runner._write_uint16_tiff = initial._write_uint16_tiff
    config.aotf.record_percent[561] = 95
    runner.run_test(SIM_ACQUISITION_TEST_ID, config.daq, selected_laser_nm=561, stop_event=threading.Event())
    calls.daq.begin_record.assert_called_once_with(561, power)
    calls.daq.end_record.assert_called_once_with()
    calls.daq.set_all_low.assert_not_called()
    names = [event[0] for event in calls.mock_calls]
    assert names.index("daq.begin_record") < names.index("camera.arm") < names.index("daq.play_waveform")
    assert names.index("daq.play_waveform") < names.index("daq.end_record") < names.index("write")
    assert calls.camera.read_frame_sequence.call_args.kwargs["laser_wavelength_nm"] == 561
    plan = calls.daq.play_waveform.call_args.args[1]
    assert len(plan.metadata["frame_start_samples"]) == 9
    expected = np.zeros(plan.sample_count, dtype=bool)
    for first, last in zip(plan.metadata["frame_start_samples"], plan.metadata["frame_end_samples"]):
        expected[first:last] = True
    assert np.array_equal((plan.packed_port_values & (1 << 8)) != 0, expected)
    assert np.array_equal((plan.packed_port_values & (1 << 11)) != 0, expected)


@pytest.mark.parametrize("operation", ["begin_record", "play_waveform", "end_record"])
def test_aotf_diagnostic_failure_is_not_reported_as_capture_success(rig, operation):
    runner, config, calls = rig
    getattr(calls.daq, operation).side_effect = HardwareError(operation)
    with pytest.raises(HardwareError, match=operation):
        runner.run_test(SIM_ACQUISITION_TEST_ID, config.daq, selected_laser_nm=561, stop_event=threading.Event())
    assert calls.daq.end_record.call_count == (0 if operation == "begin_record" else 1)
    calls.daq.set_all_low.assert_not_called()
    calls.write.assert_not_called()
    calls.camera.disarm.assert_called_once()


def test_aotf_diagnostic_rejects_locked_wavelength_before_starting_daq(rig):
    runner, config, calls = rig
    config.backend.simulation_mode = False  # Uncommissioned configuration, adapters still mocks.
    with pytest.raises(HardwareError, match="尚未验证"):
        runner.run_test(SIM_ACQUISITION_TEST_ID, config.daq, selected_laser_nm=561, stop_event=threading.Event())
    calls.daq.begin_record.assert_not_called()
    calls.slm.select_running_order.assert_not_called()
