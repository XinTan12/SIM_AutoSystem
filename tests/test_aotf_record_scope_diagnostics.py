from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from sim_control.acquisition_core import AcquisitionCancelled
from sim_control.aotf_live import record_scope
from sim_control.errors import HardwareError


@pytest.mark.parametrize("cleanup", ["confirmed", "latched", "failed"])
@pytest.mark.parametrize("error_type", [RuntimeError, AcquisitionCancelled])
def test_record_scope_preserves_error_and_enforces_shutdown(cleanup, error_type):
    daq = Mock(shutdown_pending=cleanup != "confirmed")
    payload = dict(record_percent=0, daq_adapter=daq, task=SimpleNamespace(laser_wavelength_nm=561))
    original = error_type("original acquisition failure")
    off_failure = RuntimeError("NI off acknowledgement missing")
    if cleanup == "failed":
        daq.end_record.side_effect = off_failure
    with pytest.raises(error_type if cleanup == "confirmed" else HardwareError) as result:
        with record_scope(payload):
            raise original
    assert str(original) in str(result.value)
    if cleanup == "confirmed":
        assert result.value is original
    elif cleanup == "failed":
        assert str(off_failure) in str(result.value)
        assert result.value.__cause__ is off_failure
        assert off_failure.__context__ is original
    else:
        assert result.value.__cause__ is original
        assert str(off_failure) not in str(result.value)
    daq.end_record.assert_called_once_with()
    daq.off.assert_not_called()


@pytest.mark.parametrize("cleanup_fails", [False, True])
def test_record_scope_preserves_completed_batch_and_z_outcome_on_fault(cleanup_fails):
    daq = Mock(shutdown_pending=True)
    payload = dict(record_percent=0, daq_adapter=daq, task=SimpleNamespace(laser_wavelength_nm=561))
    original = HardwareError("position error after frame validation")
    original.completed_batch = object()
    original.z_return_outcome = object()
    if cleanup_fails:
        daq.end_record.side_effect = RuntimeError("output shutdown failed")
    with pytest.raises(HardwareError) as result:
        with record_scope(payload):
            raise original
    assert result.value.completed_batch is original.completed_batch
    assert result.value.z_return_outcome is original.z_return_outcome
    assert daq.shutdown_pending
    daq.off.assert_not_called()


def test_record_scope_preserves_native_stop_failure_through_cancel_translation():
    daq = Mock(shutdown_pending=True)
    payload = dict(record_percent=0, daq_adapter=daq, task=SimpleNamespace(laser_wavelength_nm=561))
    native = HardwareError("AOTF NI · 定时 DIO 停止未确认: access violation")
    with pytest.raises(HardwareError, match="AOTF 故障仍锁定") as result:
        with record_scope(payload):
            raise AcquisitionCancelled("Acquisition cancelled.") from native
    assert str(native) in str(result.value)
    daq.end_record.assert_called_once_with()
    daq.off.assert_not_called()
