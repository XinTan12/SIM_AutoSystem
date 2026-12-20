import pytest

from sim_control.daq_testing import build_daq_test_target_items
from sim_control.models import DaqLineConfig


def test_wrap_probe_is_not_in_default_or_direct_daq_targets():
    cfg = DaqLineConfig()
    target = "slm_wrap_qualification"
    assert target not in dict(build_daq_test_target_items(cfg, aotf_enabled=True))
    assert target not in dict(build_daq_test_target_items(cfg, include_slm_wrap_qualification=True))
    assert target in dict(build_daq_test_target_items(
        cfg, aotf_enabled=True, include_slm_wrap_qualification=True,
    ))


@pytest.mark.parametrize('groups', [2, 5])
def test_dark_wrap_only_outputs_slm_bits_and_never_touches_camera(monkeypatch, groups):
    from decimal import Decimal
    from threading import Event
    from unittest.mock import Mock
    import numpy as np
    import pytest
    import sim_control.daq_testing as target_module
    from sim_control.aotf_daq import AotfDaq
    from sim_control.errors import HardwareError
    from sim_control.models import AppConfig
    from sim_control.slm_lit_pair_source import SlmLitPairTiming
    from sim_control.slm_repertoire import SlmRepertoireProfile

    ro_name = "561_1.7_2d_50ms"
    profile = SlmRepertoireProfile("2d_1.7", ((0, ro_name),), 1.7, "fake")
    cfg = AppConfig(system="microfluidics")
    cfg.aotf = Mock(record_percent={561: 20})
    cfg.camera.exposure_us = 50_000
    camera, slm, daq = Mock(), Mock(), Mock(spec=AotfDaq)
    daq.shutdown_pending = False
    runner = target_module.DaqTestRunner(camera, slm, daq, cfg)
    monkeypatch.setattr(runner, "_validate_slm_repertoire", lambda: profile)
    monkeypatch.setattr(target_module, "_f180_archive_sha256", lambda _: "a" * 64)
    monkeypatch.setattr(target_module, "resolve_slm_lit_pair_timing", lambda *args, **kwargs:
        SlmLitPairTiming("2d_1.7", ro_name, Decimal(20), Decimal(50_000), "fake"))
    slm.select_running_order.return_value = {
        "running_order_index": 0, "running_order_name": ro_name, "activation_type": 4,
    }
    kwargs = dict(selected_laser_nm=561, stop_event=Event(), wrap_groups=groups, wrap_trial_guard_us=2000)

    with pytest.raises(HardwareError, match="on-site"):
        runner.run_test("slm_wrap_qualification", cfg.daq, **kwargs)
    daq.begin_record.assert_not_called()
    slm.select_running_order.assert_not_called()

    slm.get_running_order_activation_state.return_value = {"code": 0x41}
    with pytest.raises(HardwareError, match="0x54 MHW"):
        runner.run_test("slm_wrap_qualification", cfg.daq, wrap_dark_authorized=True, **kwargs)
    daq.play_waveform.assert_not_called()
    daq.end_record.assert_called_once()
    daq.reset_mock()

    slm.get_running_order_activation_state.return_value = {"code": 0x54}
    result = runner.run_test("slm_wrap_qualification", cfg.daq, wrap_dark_authorized=True, **kwargs)
    assert "not an optical phase measurement or qualification" in result
    daq.begin_record.assert_called_once_with(561, 0)
    daq.set_all_low.assert_called_once_with(cfg.daq.device_name)
    daq.end_record.assert_called_once()
    daq.play_waveform.assert_called_once()
    words = daq.play_waveform.call_args.args[1].packed_port_values
    assert np.bitwise_or.reduce(words) == 0b111  # Default routing: only SLM lines 0, 1, and 2.
    assert words[0] == words[-1] == 0
    for bit in (1, 2):
        high = words & (1 << bit) != 0
        assert np.count_nonzero(high[1:] & ~high[:-1]) == 9 * groups
    assert camera.mock_calls == []
