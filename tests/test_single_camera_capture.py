from __future__ import annotations

from threading import Event
from types import SimpleNamespace

import numpy as np
import pytest

from sim_control.adapters import FusionBtCameraAdapter
from sim_control.errors import HardwareError, SingleCaptureCleanupError
from sim_control.models import CameraConfig
from sim_control.sim_adapters import SimulatedCameraAdapter


class FakeDcam:
    def __init__(self) -> None:
        self.states = SimpleNamespace(BUSY=1, READY=2, STABLE=3, UNSTABLE=4)
        self.status = self.states.STABLE
        self.calls = []
        self.properties = {}
        self.pixels = np.arange(12, dtype=np.uint16).reshape(3, 4)
        self.frame_ready = False
        self.wait_count = 0
        self.wait_error = 'TIMEOUT'
        self.on_wait = None
        self.release_ok = True

    def lasterr(self):
        return SimpleNamespace(name=self.wait_error)

    def cap_status(self):
        return self.status

    def cap_stop(self):
        self.calls.append('stop')
        self.status = self.states.READY
        return True

    def buf_release(self):
        self.calls.append('release')
        if self.release_ok:
            self.status = self.states.STABLE
        return self.release_ok

    def prop_setgetvalue(self, prop_id, value):
        self.calls.append((prop_id, value))
        self.properties[prop_id] = value - 0.000002 if prop_id == 'EXPOSURETIME' else value
        return self.properties[prop_id]

    def prop_getvalue(self, prop_id):
        return self.properties[prop_id]

    def buf_alloc(self, count):
        self.calls.append(('allocate', count))
        self.status = self.states.READY
        self.frame_ready = False
        return True

    def cap_snapshot(self):
        self.calls.append('snapshot')
        self.status = self.states.BUSY
        return True

    def cap_transferinfo(self):
        return SimpleNamespace(nFrameCount=int(self.frame_ready))

    def wait_capevent_frameready(self, timeout_ms):
        self.calls.append(('wait', timeout_ms))
        self.wait_count += 1
        if self.on_wait is not None:
            self.on_wait()
        if self.wait_error == 'TIMEOUT' and self.wait_count == 3:
            self.frame_ready = True
            self.status = self.states.READY
        return self.frame_ready

    def buf_getframedata(self, index):
        self.calls.append(('read', index))
        return self.pixels


@pytest.fixture
def connected_dcam(monkeypatch):
    camera = FakeDcam()
    adapter = FusionBtCameraAdapter()
    adapter._dcam_camera = camera
    adapter._device_open = True
    adapter._initialized = True
    adapter._dcamapi4 = SimpleNamespace(
        DCAMCAP_STATUS=camera.states,
        DCAM_IDPROP=SimpleNamespace(**{
            name: name for name in (
                'TRIGGERSOURCE', 'TRIGGERACTIVE', 'TRIGGER_MODE', 'TRIGGERPOLARITY',
                'EXPOSURETIME', 'READOUTSPEED',
            )
        }),
        # 取值与 DCAM-SDK4 的 dcamapi4.py 一致。
        DCAMPROP=SimpleNamespace(
            TRIGGERSOURCE=SimpleNamespace(INTERNAL=1),
            TRIGGERACTIVE=SimpleNamespace(EDGE=1, LEVEL=2, SYNCREADOUT=3, POINT=4),
            TRIGGER_MODE=SimpleNamespace(NORMAL=1),
            TRIGGERPOLARITY=SimpleNamespace(POSITIVE=2),
        ),
    )
    monkeypatch.setattr(adapter, '_fixed_readout_speed_value', lambda: 1)
    monkeypatch.setattr(adapter, '_resolve_bit_depth', lambda bit_depth: ([16], 16))
    monkeypatch.setattr(adapter, '_apply_bit_depth', lambda bit_depth: None)
    monkeypatch.setattr(adapter, '_resolve_roi_config', lambda config: {
        'applied_roi': {'width': 4, 'height': 3, 'x': 0, 'y': 0},
    })
    monkeypatch.setattr(adapter, '_apply_roi_config', lambda roi: None)
    monkeypatch.setattr(adapter, '_read_timing_summary', lambda *args, **kwargs: {})
    return adapter, camera


@pytest.mark.parametrize('adapter_type', [FusionBtCameraAdapter, SimulatedCameraAdapter])
def test_single_capture_requires_connected_camera(adapter_type):
    adapter = adapter_type()

    with pytest.raises(HardwareError, match='Connect'):
        adapter.capture_single_frame(CameraConfig(), stop_event=Event())

    assert not adapter.is_connected()


def test_dcam_single_capture_on_another_device_does_not_stop_live(connected_dcam):
    adapter, camera = connected_dcam
    adapter._preview_active = True
    camera.status = camera.states.BUSY

    with pytest.raises(HardwareError, match='connected camera'):
        adapter.capture_single_frame(CameraConfig(device_index=1), stop_event=Event())

    assert adapter.preview_active
    assert camera.calls == []


def test_dcam_single_capture_uses_internal_snapshot_and_driver_exposure(connected_dcam):
    adapter, camera = connected_dcam
    adapter._preview_active = True
    camera.status = camera.states.BUSY
    config = CameraConfig(exposure_us=500_000, timeout_ms=10)

    raw, applied_exposure_us = adapter.capture_single_frame(config, stop_event=Event())

    assert camera.calls[:2] == ['stop', 'release']
    assert camera.properties['TRIGGERSOURCE'] == adapter._dcamapi4.DCAMPROP.TRIGGERSOURCE.INTERNAL
    assert camera.properties['TRIGGERACTIVE'] == adapter._dcamapi4.DCAMPROP.TRIGGERACTIVE.EDGE
    assert ('EXPOSURETIME', 0.5) in camera.calls
    assert camera.calls[-7:] == [
        ('allocate', 1), 'snapshot', ('wait', 50), ('wait', 50), ('wait', 50), ('read', 0), 'release',
    ]
    assert raw.dtype == np.uint16
    assert not np.shares_memory(raw, camera.pixels)
    np.testing.assert_array_equal(raw, camera.pixels)
    assert applied_exposure_us == 499_998
    assert config.exposure_us == 500_000
    assert not adapter.preview_active
    assert camera.status == camera.states.STABLE


def test_dcam_single_capture_cancels_in_a_wait_slice_and_stops_camera(connected_dcam):
    adapter, camera = connected_dcam
    stop_event = Event()
    camera.on_wait = stop_event.set

    with pytest.raises(HardwareError, match='cancelled'):
        adapter.capture_single_frame(CameraConfig(), stop_event=stop_event)

    assert camera.wait_count == 1
    assert camera.calls[-2:] == ['stop', 'release']
    assert camera.status == camera.states.STABLE


def test_dcam_single_capture_does_not_report_external_trigger_failure(connected_dcam):
    adapter, camera = connected_dcam
    camera.wait_error = 'NOTREADY'

    with pytest.raises(HardwareError, match='NOTREADY') as exc:
        adapter.capture_single_frame(CameraConfig(), stop_event=Event())

    assert 'TTL' not in str(exc.value)
    assert camera.status == camera.states.STABLE


def test_dcam_single_capture_reports_unconfirmed_cleanup(connected_dcam):
    adapter, camera = connected_dcam
    camera.release_ok = False

    with pytest.raises(SingleCaptureCleanupError, match='cleanup.*buf_release failed'):
        adapter.capture_single_frame(CameraConfig(), stop_event=Event())

    assert camera.status == camera.states.READY


def test_simulated_single_capture_delivers_one_raw_frame():
    adapter = SimulatedCameraAdapter(strict_connection=True)
    adapter.connect()
    config = CameraConfig(roi_width=20, roi_height=12, exposure_us=8_000)

    raw, applied_exposure_us = adapter.capture_single_frame(config, stop_event=Event())

    assert raw.shape == (12, 20)
    assert raw.dtype == np.uint16
    assert applied_exposure_us == 8_000
    assert adapter.is_connected()
    assert not adapter.preview_active
