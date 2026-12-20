import csv
from io import StringIO

import pytest

from sim_control.models import DaqLineConfig, TimingConfig
from sim_control.slm_wrap_reference import build_slm_wrap_reference
from tests.test_slm_lit_pair_source import _profile


@pytest.mark.parametrize("groups", [2, 5])
def test_offline_slm_wrap_reference_has_exact_edges_and_no_hardware_claim(groups):
    profile = _profile("1.7")
    label = "561_1.7_2d_50ms"
    index = next(index for index, name in profile.running_orders if name == label)
    ref = build_slm_wrap_reference(
        profile=profile, running_order_index=index, running_order_name=label,
        daq_config=DaqLineConfig(), timing=TimingConfig(sample_rate_hz=400_000, inter_frame_gap_us=100),
        wavelength_nm=561, exposure_us=1000, candidate_finish_to_trigger_us=1901, group_count=groups,
    )
    assert ref.metadata["lit_pair"]["source"] == "matched_local_repertoire_program"
    assert not ref.metadata["hardware_verified"]
    assert not ref.metadata["certified"]
    assert ref.metadata["actual_uniform_period_samples"] > 761
    rows = list(csv.DictReader(StringIO(ref.to_csv())))
    assert len(rows) == 2 + 6 * 9 * groups
    assert {row["status"] for row in rows} == {"OFFLINE_REFERENCE_NOT_MEASURED_NOT_CERTIFIED"}
    ext_run = [row for row in rows if row["reference_signal"] == "SLM_EXT_RUN"]
    assert [row["edge"] for row in ext_run] == ["rise", "fall"]
    assert int(ext_run[0]["sample"]) == 1
    assert int(ext_run[-1]["sample"]) == ref.metadata["sample_count"] - 1
    triggers = [int(row["sample"]) for row in rows
                if row["reference_signal"] == "SLM_TRIGGER" and row["edge"] == "rise"]
    finishes = [int(row["sample"]) for row in rows
                if row["reference_signal"] == "SLM_FINISH" and row["edge"] == "rise"]
    assert {b - a for a, b in zip(triggers, triggers[1:])} == {ref.metadata["actual_uniform_period_samples"]}
    assert {b - a for a, b in zip(finishes, triggers[1:])} == {ref.metadata["actual_finish_to_trigger_samples"]}
    assert set(row["reference_signal"] for row in rows) == {
        "SLM_EXT_RUN", "SLM_TRIGGER", "SLM_FINISH", "EXPOSURE_WINDOW_REFERENCE_ONLY",
    }
