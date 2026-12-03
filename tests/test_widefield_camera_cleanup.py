from __future__ import annotations

from enum import IntEnum
from types import SimpleNamespace

import pytest

from sim_control.adapters import FusionBtCameraAdapter, HardwareError
from sim_control.widefield import WidefieldCleanup


class CaptureStatus(IntEnum):
    ERROR = 0
    BUSY = 1
    READY = 2
    STABLE = 3
    UNSTABLE = 4


class Dcam:
    def __init__(self, state):
        self.state = state
        self.calls = []
        self.stop_fails = False
        self.release_fails = False
        self.auto_stop = False
        self.error = 'LOSTFRAME'

    def cap_status(self):
        return self.state

    def cap_stop(self):
        self.calls.append('stop')
        if self.auto_stop:
            self.state = CaptureStatus.READY
            self.error = 'NOTBUSY'
            return False
        if self.stop_fails:
            return False
        self.state = CaptureStatus.READY
        return True

    def buf_release(self):
        self.calls.append('release')
        if self.release_fails:
            return False
        self.state = CaptureStatus.STABLE
        return True

    def lasterr(self):
        return SimpleNamespace(name=self.error)


def camera_with_state(state):
    sdk = Dcam(state)
    camera = FusionBtCameraAdapter()
    camera._dcam_camera = sdk
    camera._dcamapi4 = SimpleNamespace(DCAMCAP_STATUS=CaptureStatus)
    return camera, sdk


def test_widefield_strict_disarm_retries_buffer_release_without_repeating_cap_stop():
    camera, sdk = camera_with_state(CaptureStatus.BUSY)
    sdk.release_fails = True
    cleanup = WidefieldCleanup(None, camera, None, 'Dev1')

    with pytest.raises(HardwareError, match='buf_release.*LOSTFRAME'):
        cleanup.prepare_camera()
    assert cleanup.pending

    sdk.release_fails = False
    cleanup.retry()
    assert sdk.calls == ['stop', 'release', 'release']
    assert not cleanup.pending


def test_widefield_strict_disarm_retries_failed_cap_stop_before_releasing_buffer():
    camera, sdk = camera_with_state(CaptureStatus.BUSY)
    sdk.stop_fails = True
    with pytest.raises(HardwareError, match='cap_stop.*LOSTFRAME'):
        camera.disarm_strict()
    assert sdk.calls == ['stop']
    sdk.stop_fails = False
    camera.disarm_strict()
    assert sdk.calls == ['stop', 'stop', 'release']


def test_widefield_strict_disarm_handles_snapshot_finishing_at_cap_stop():
    camera, sdk = camera_with_state(CaptureStatus.BUSY)
    sdk.auto_stop = True
    camera.disarm_strict()
    camera.disarm_strict()
    assert sdk.calls == ['stop', 'release']


@pytest.mark.parametrize('state', [CaptureStatus.STABLE, CaptureStatus.UNSTABLE])
def test_widefield_strict_disarm_does_not_stop_or_release_an_idle_camera(state):
    camera, sdk = camera_with_state(state)
    camera.disarm_strict()
    assert sdk.calls == []
