from __future__ import annotations

import threading

import numpy as np
import pytest

from sim_control.adapters import HardwareError
from sim_control.models import CameraConfig, DaqLineConfig, SimTaskConfig, TimingConfig, ZScanConfig
from sim_control.stage_adapter import SimulatedZStageAdapter
from sim_control.waveform import NIDaqWaveformBuilder


def test_widefield_waveform_only_drives_camera_and_selected_laser():
    daq = DaqLineConfig()
    timing = TimingConfig(sample_rate_hz=100_000)
    build = NIDaqWaveformBuilder().build_widefield
    plan = build(daq, timing, exposure_us=1375, laser_wavelength_nm=647)
    packed = build(daq, timing, exposure_us=1375, laser_wavelength_nm=647, include_role_matrix=False)
    samples = plan.packed_port_values
    assert samples[0] == samples[-1] == 0
    assert set(samples) == {0, (1 << 8) | (1 << 12)}
    assert np.count_nonzero(samples) == 138
    np.testing.assert_array_equal(samples, packed.packed_port_values)
    assert sum(plan.role_matrix['slm_enable_line']) == 0


class Rig:
    def __init__(self):
        self.events = []
        self.layers = []
        self.stop_event = threading.Event()
        self.fail_white_off = False
        self.fail_low_after_pulse = False
        self.fail_disarm = False
        self.cancel_during_io = None
        self.cancel_after_first_layer = False

    def is_connected(self):
        return True

    def set_all_low(self, _device):
        pulse_seen = ('pulse', 1375) in self.events
        self.events.append('low')
        if pulse_seen and self.fail_low_after_pulse:
            raise RuntimeError('DAQ low failed')

    def set_white_test_pattern(self, enabled):
        self.events.append(('white', enabled))
        if not enabled and self.fail_white_off:
            raise RuntimeError('white readback failed')

    def arm(self, frame_count):
        self.events.append(('arm', frame_count))

    def disarm(self):
        self.events.append('disarm')
        if self.fail_disarm:
            raise HardwareError('camera could not disarm')

    def play_waveform(self, _device, plan, **_kwargs):
        self.events.append(('pulse', plan.metadata['exposure_us']))
        if self.cancel_during_io == 'play':
            self.stop_event.set()
            raise HardwareError('DAQ aborted while playing wave')

    def read_frame_sequence(self, **kwargs):
        assert kwargs['frame_count'] == 1
        if self.cancel_during_io == 'read':
            self.stop_event.set()
            raise HardwareError('Acquisition cancelled while waiting for Fusion BT frames.')
        return np.zeros((1, 2, 3), dtype=np.uint16), [1.0]

    def submit_z_layer(self, **kwargs):
        self.layers.append(kwargs)
        if self.cancel_after_first_layer:
            self.stop_event.set()

    def capture(self, **kwargs):
        from sim_control.widefield import WidefieldCleanup, run_widefield_acquisition

        daq_config = DaqLineConfig()
        self.cleanup = WidefieldCleanup(self, self, self, daq_config.device_name)
        return run_widefield_acquisition(
            task=SimTaskConfig(camera=CameraConfig(exposure_us=1375)), daq_config=daq_config,
            camera=self, slm=self, daq=self, cleanup=self.cleanup, layer_sink=self,
            stop_event=self.stop_event, **kwargs,
        )


def test_widefield_single_shot_has_no_z_coordinate_and_disables_white():
    rig = Rig()
    result = rig.capture()
    assert result.completed_layers == 1
    assert rig.layers[0]['requested_z_um'] is None
    assert rig.layers[0]['frames'].shape == (1, 2, 3)
    assert rig.events == ['low', ('white', True), ('arm', 1), ('pulse', 1375), 'low', 'disarm', ('white', False)]
    assert not rig.cleanup.pending


def test_widefield_keeps_completed_layer_when_cancelled_and_returns():
    from sim_control.acquisition_core import ZStackAcquisitionCancelled

    rig = Rig()
    rig.cancel_after_first_layer = True
    stage = SimulatedZStageAdapter()
    stage.connect()
    anchor = stage.get_position_um()
    z_scan = ZScanConfig(enabled=True, direction='center_down', num_steps=2, step_um=.1, return_to_initial_z=True)
    with pytest.raises(ZStackAcquisitionCancelled) as cancelled:
        rig.capture(stage_adapter=stage, z_scan_config=z_scan)

    result = cancelled.value.partial_result
    assert result.requested_z_um == pytest.approx((anchor + .1, anchor, anchor - .1))
    assert result.measured_z_um == pytest.approx((anchor + .1,))
    assert result.return_outcome.succeeded
    assert stage.get_position_um() == pytest.approx(anchor)
    assert rig.events.count(('white', True)) == rig.events.count(('white', False)) == 1


def test_widefield_images_every_layer_at_camera_exposure_with_white_held_on():
    rig = Rig()
    stage = SimulatedZStageAdapter(start_um=1.0)
    z_scan = ZScanConfig(
        enabled=True, select_focus_plane=True, direction='negative_z', num_steps=2, step_um=.2,
        exposure_preset_ms=20, return_to_initial_z=False,
    )
    result = rig.capture(stage_adapter=stage, z_scan_config=z_scan)

    assert [layer['measured_z_um'] for layer in rig.layers] == pytest.approx([1, .8, .6])
    assert all(layer['frames'].shape == (1, 2, 3) for layer in rig.layers)
    assert [event for event in rig.events if isinstance(event, tuple) and event[0] != 'arm'] == [
        ('white', True), ('pulse', 1375), ('pulse', 1375), ('pulse', 1375), ('white', False),
    ]
    assert not result.return_outcome.attempted
    assert stage.get_position_um() == pytest.approx(.6)


def test_widefield_preserves_cleanup_obligation_after_white_off_readback_failure():
    from sim_control.acquisition_core import ZStackAcquisitionFailed

    rig = Rig()
    rig.fail_white_off = True
    with pytest.raises(ZStackAcquisitionFailed, match='white readback failed') as failure:
        rig.capture()
    assert failure.value.partial_result.completed_layers == 1
    assert rig.cleanup.pending
    rig.fail_white_off = False
    rig.cleanup.retry()
    assert not rig.cleanup.pending


def test_widefield_daq_low_failure_blocks_return_and_white_disable_until_retry():
    from sim_control.acquisition_core import ZStackAcquisitionFailed

    rig = Rig()
    rig.fail_low_after_pulse = True
    stage = SimulatedZStageAdapter(start_um=1.0)
    z_scan = ZScanConfig(enabled=True, direction='center', num_steps=2, step_um=.1)
    with pytest.raises(ZStackAcquisitionFailed, match='DAQ low failed') as failure:
        rig.capture(stage_adapter=stage, z_scan_config=z_scan)

    assert rig.cleanup.pending
    assert not failure.value.partial_result.return_outcome.attempted
    assert stage.get_position_um() == pytest.approx(.9)
    assert 'disarm' not in rig.events
    assert ('white', False) not in rig.events
    rig.fail_low_after_pulse = False
    rig.cleanup.retry()
    assert ('white', False) in rig.events
    assert not rig.cleanup.pending


@pytest.mark.parametrize('phase', ['play', 'read'])
def test_widefield_converts_hardware_io_abort_to_user_cancellation_after_safe_cleanup(phase):
    from sim_control.acquisition_core import ZStackAcquisitionCancelled

    rig = Rig()
    rig.cancel_during_io = phase
    with pytest.raises(ZStackAcquisitionCancelled):
        rig.capture()
    assert not rig.cleanup.pending
    assert rig.events[-3:] == ['low', 'disarm', ('white', False)]


def test_widefield_disarm_fault_overrides_user_cancellation_and_keeps_white_ownership():
    from sim_control.acquisition_core import ZStackAcquisitionFailed

    rig = Rig()
    rig.cancel_during_io = 'read'
    rig.fail_disarm = True
    with pytest.raises(ZStackAcquisitionFailed, match='camera could not disarm'):
        rig.capture()
    assert rig.cleanup.pending
    assert ('white', False) not in rig.events
    rig.fail_disarm = False
    rig.cleanup.retry()
    assert rig.events[-2:] == ['disarm', ('white', False)]


def test_widefield_position_monitor_fault_overrides_user_cancellation_from_camera():
    from sim_control.acquisition_core import ZStackAcquisitionFailed

    rig = Rig()
    rig.cancel_during_io = 'read'

    class PositionSink:
        def check_health(self):
            if rig.stop_event.is_set():
                raise OSError('position writer fault')

        def submit_record(self, _record):
            pass

    with pytest.raises(ZStackAcquisitionFailed, match='position writer fault'):
        rig.capture(
            stage_adapter=SimulatedZStageAdapter(),
            z_scan_config=ZScanConfig(enabled=True, num_steps=1),
            position_record_sink=PositionSink(),
        )
    assert not rig.cleanup.pending


def test_widefield_preflights_every_z_target_before_touching_illumination():
    from sim_control.adapters import HardwareError

    rig = Rig()
    stage = SimulatedZStageAdapter(start_um=.9, min_um=0, max_um=1)
    z_scan = ZScanConfig(enabled=True, direction='positive_z', num_steps=2, step_um=.1)
    with pytest.raises(HardwareError, match='超出位移台量程'):
        rig.capture(stage_adapter=stage, z_scan_config=z_scan)

    assert rig.events == []
    assert stage.get_position_um() == pytest.approx(.9)
