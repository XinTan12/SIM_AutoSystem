"""Qualified continuous SIM9: exercise the core with fake adapters only."""

from decimal import Decimal
from unittest.mock import Mock

import numpy as np
import pytest

from sim_control.acquisition_core import run_single_acquisition
from sim_control.errors import HardwareError
from sim_control.models import CameraConfig, DaqLineConfig, PatternPreparationResult, SimTaskConfig
from sim_control.slm_lit_pair_source import SlmLitPairTiming


@pytest.mark.parametrize("r11_state", [0x54, 0x41])
def test_continuous_sim9_runs_only_with_r11_mhw(r11_state):
    ro_name = "561_1.7_2d_50ms"
    task = SimTaskConfig(
        continuous_group_count=2,
        laser_wavelength_nm=561,
        mask_radius_mm=1.7,
        running_order_name=ro_name,
        camera=CameraConfig(roi_width=2, roi_height=2, exposure_us=50_000),
    )
    pattern = PatternPreparationResult(
        pattern_files=["p"] * 9,
        handles=[-1],
        metadata={"running_order_index": 3, "running_order_name": ro_name, "repertoire_name": "2d_1.7"},
        slm_lit_pair_timing=SlmLitPairTiming(
            "2d_1.7", ro_name, Decimal(20), Decimal(50_000), "matched_local_repertoire_program",
        ),
    )
    camera, slm, daq = Mock(), Mock(), Mock()
    camera.apply_config.return_value = {}
    camera.get_last_hardware_timestamps.return_value = None
    camera.read_frame_sequence.return_value = np.zeros((18, 2, 2), dtype=np.uint16), list(range(18))
    slm.get_running_order_activation_state.return_value = {"code": r11_state}
    args = dict(
        task=task, daq_config=DaqLineConfig(), pattern_result=pattern, camera=camera, slm=slm, daq=daq,
        slm_wrap_qualification={
            "source": "local_operator_attested_measurement",
            "guard_us": 2000,
            "exposure_us": task.camera.exposure_us,
            "sample_rate_hz": task.timing.sample_rate_hz,
        },
    )
    if r11_state == 0x54:
        result = run_single_acquisition(**args)
        assert result.stack.shape == (18, 2, 2)
        daq.play_waveform.assert_called_once()
        plan = daq.play_waveform.call_args.args[1]
        assert len(plan.metadata["frame_start_samples"]) == 18
        camera.read_frame_sequence.assert_called_once()
    else:
        with pytest.raises(HardwareError, match="0x54 MHW"):
            run_single_acquisition(**args)
        daq.play_waveform.assert_not_called()
        camera.read_frame_sequence.assert_not_called()
    camera.arm.assert_called_once_with(frame_count=18)
    camera.disarm.assert_called_once()
    slm.verify_selected_running_order.assert_called_once_with(3)
    slm.activate_prepared_patterns.assert_called_once()
