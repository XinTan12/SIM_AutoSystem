"""Regression tests for the modeled formal SIM9 FINISH-to-TRIGGER floor."""

from decimal import Decimal
import math

import numpy as np
import pytest

from sim_control.models import DaqLineConfig, TimingConfig
from sim_control.slm_lit_pair_source import SlmLitPairTiming
from sim_control.waveform import NIDaqWaveformBuilder, build_formal_sim9_waveform


DAQ = DaqLineConfig()
RO_C = "561_1.7_2d_50ms"
RO_B = "561_1.7_2d_10ms"


def build(exposure, *, gap=11_629, rate=1_000_000, ro=RO_C, period="50621.44", wait="20", use_model=True):
    timing = TimingConfig(
        sample_rate_hz=rate, edge_pulse_us=50, inter_frame_gap_us=gap, slm_enable_guard_us=1000,
    )
    model = SlmLitPairTiming(
        repertoire_name="2d_1.7", running_order_name=ro, preloop_us=Decimal(wait),
        loop_period_us=Decimal(period), source="matched_local_repertoire_program",
    )
    plan = build_formal_sim9_waveform(
        NIDaqWaveformBuilder(), daq_config=DAQ, timing=timing, laser_wavelength_nm=561,
        exposure_us=exposure, lit_pair=model if use_model else None, running_order_name=ro,
    )
    assert timing.inter_frame_gap_us == gap
    return plan


def check_pulses(plan, exposure_us, rate=1_000_000):
    starts = np.asarray(plan.metadata["frame_start_samples"])
    ends = np.asarray(plan.metadata["frame_end_samples"])
    triggers = np.asarray(plan.metadata["slm_trigger_start_samples"])
    nsamp = lambda us: math.ceil(us * rate / 1_000_000)
    assert all(len(xs) == 9 for xs in (triggers, starts, ends))
    np.testing.assert_array_equal(starts - triggers, np.full(9, nsamp(300)))
    np.testing.assert_array_equal(ends - starts, np.full(9, nsamp(exposure_us)))
    roles = {
        "camera_trigger_line": (starts, nsamp(exposure_us)),
        "laser_561_line": (starts, nsamp(exposure_us)),
        "slm_trigger_line": (triggers, nsamp(50)),
        "slm_finish_line": (ends, nsamp(50)),
    }
    for name, (pulse_starts, width) in roles.items():
        line = int(getattr(DAQ, name).split("line")[-1])
        active = (plan.packed_port_values & (1 << line)) != 0
        assert int(active.sum()) == 9 * width
        assert not active[0] and not active[-1]
        np.testing.assert_array_equal(np.flatnonzero(~active[:-1] & active[1:]) + 1, pulse_starts)
        np.testing.assert_array_equal(np.flatnonzero(active[:-1] & ~active[1:]) + 1, pulse_starts + width)


def test_1000ms_f180_archive_c_floor_changes_only_finish_to_trigger_gap():
    plan = build(1_000_000)
    model = plan.metadata["slm_lit_pair_timing"]
    assert model["source"] == "matched_local_repertoire_program"
    assert model["loop_period_us"] == pytest.approx(50_621.44)
    assert model["nominal_ready_us_after_trigger"] == pytest.approx(1_012_448.8)
    assert model["modeled_min_next_trigger_us"] == pytest.approx(1_012_498.8)
    assert model["camera_based_gap_samples"] == 11_629
    assert model["selected_finish_to_trigger_samples"] == 12_199
    assert model["slm_floor_applied"] is True
    assert model["hardware_verified"] is False
    np.testing.assert_array_equal(np.diff(plan.metadata["slm_trigger_start_samples"]),
                                  np.full(8, 1_012_499))
    check_pulses(plan, 1_000_000)


@pytest.mark.parametrize(("exposure", "ro", "period", "gap"), [
    (20_000, RO_B, "10621.44", 11_629),
    (100_000, RO_C, "50621.44", 11_629),
    (1_000_000, RO_C, "50621.44", 14_000),  # camera requirement dominates even for this long gate
])
def test_when_camera_dominates_waveform_is_bit_for_bit_unchanged(exposure, ro, period, gap):
    plan = build(exposure, gap=gap, ro=ro, period=period)
    baseline = build(exposure, gap=gap, ro=ro, period=period, use_model=False)
    assert plan.metadata["slm_lit_pair_timing"]["slm_floor_applied"] is False
    assert plan.metadata["inter_frame_gap_samples"] == gap
    np.testing.assert_array_equal(plan.packed_port_values, baseline.packed_port_values)
    check_pulses(plan, exposure)


def test_recognition_exactly_at_loop_end_uses_next_iteration():
    plan = build(10_000, gap=1000, period="10350", wait="0")
    model = plan.metadata["slm_lit_pair_timing"]
    assert model["nominal_ready_us_after_trigger"] == 10_350
    # FINISH at 10300 + one pulse-width 50 = exactly first iteration end.
    assert model["modeled_min_next_trigger_us"] == 20_750
    np.testing.assert_array_equal(np.diff(plan.metadata["slm_trigger_start_samples"]), np.full(8, 20_750))
    check_pulses(plan, 10_000)


def test_sub_megahertz_quantization_never_rounds_below_source_boundary():
    rate = 370_000
    plan = build(1_000_000, rate=rate)
    model = plan.metadata["slm_lit_pair_timing"]
    # The 50 us command pulse rounds to 19 ticks. Keep that full sampled margin
    # after the 20-loop boundary 1012448.8 us rather than truncating to 50 us.
    modeled_ticks = Decimal("1012448.8") * Decimal("0.37") + 19
    previous_tick = math.floor(modeled_ticks)
    periods = np.diff(plan.metadata["slm_trigger_start_samples"])
    assert previous_tick < modeled_ticks
    # TimingConfig accepts whole microseconds; two conservative ceilings
    # (whole-us setting, then NI ticks) may add one additional tick.
    assert len(set(periods)) == 1
    assert previous_tick + 1 <= periods[0] <= previous_tick + 2
    assert model["engineering_margin_us"] == pytest.approx(19 / 0.37)
    check_pulses(plan, 1_000_000, rate)
