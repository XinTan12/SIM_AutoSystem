"""Offline, non-certifying edge reference for an identity-matched R11 running order."""

from __future__ import annotations

import csv
from dataclasses import dataclass
from fractions import Fraction
from io import StringIO

from .slm_lit_pair_source import resolve_slm_lit_pair_timing
from .waveform import NIDaqWaveformBuilder, build_formal_sim9_waveform


@dataclass(frozen=True)
class SlmWrapReference:
    metadata: dict
    # sample, time in microseconds as display text, signal, edge, group, frame
    edge_rows: tuple[tuple[int, str, str, str, int | None, int | None], ...]

    def to_csv(self) -> str:
        output = StringIO(newline="")
        writer = csv.writer(output, lineterminator="\n")
        writer.writerow(("sample", "offset_us", "reference_signal", "edge", "group", "frame_in_group", "status"))
        for row in self.edge_rows:
            writer.writerow((*row, "OFFLINE_REFERENCE_NOT_MEASURED_NOT_CERTIFIED"))
        return output.getvalue()


def build_slm_wrap_reference(
    *, profile, running_order_index, running_order_name, daq_config, timing,
    wavelength_nm, exposure_us, candidate_finish_to_trigger_us, group_count,
    required_f180_sha256=None,
) -> SlmWrapReference:
    if type(group_count) is not int or group_count not in (2, 5):
        raise ValueError("SLM wrap reference supports exactly two or five groups.")
    if type(candidate_finish_to_trigger_us) is not int or candidate_finish_to_trigger_us <= 0:
        raise ValueError("An explicit positive trial FINISH-to-TRIGGER minimum is required.")
    model = resolve_slm_lit_pair_timing(
        profile, running_order_index, running_order_name, required_f180_sha256=required_f180_sha256,
    )
    if model is None:
        raise ValueError("The selected Running Order has no identity-matched local lit-pair model.")
    plan = build_formal_sim9_waveform(
        NIDaqWaveformBuilder(), daq_config=daq_config, timing=timing,
        laser_wavelength_nm=wavelength_nm, exposure_us=exposure_us, lit_pair=model,
        running_order_name=running_order_name, running_order_index=running_order_index,
        repertoire_name=model.repertoire_name, group_count=group_count,
        slm_wrap_guard_us=candidate_finish_to_trigger_us,
    )
    md = plan.metadata
    period = md["uniform_trigger_period_samples"]
    gap = md["inter_frame_gap_samples"]
    rate = plan.sample_rate_hz
    pulse = md["edge_pulse_samples"]
    ext_run_end = plan.sample_count - 1
    events = [(1, "SLM_EXT_RUN", "rise", None, None),
              (ext_run_end, "SLM_EXT_RUN", "fall", None, None)]
    for number, (trigger, start, stop) in enumerate(zip(
        md["slm_trigger_start_samples"], md["frame_start_samples"], md["frame_end_samples"], strict=True,
    )):
        group, frame = number // 9 + 1, number % 9 + 1
        events.extend((sample, signal, edge, group, frame) for sample, signal, edge in (
            (trigger, "SLM_TRIGGER", "rise"),
            (trigger + pulse, "SLM_TRIGGER", "fall"),
            (start, "EXPOSURE_WINDOW_REFERENCE_ONLY", "start"),
            (stop, "EXPOSURE_WINDOW_REFERENCE_ONLY", "end"),
            (stop, "SLM_FINISH", "rise"),
            (stop + pulse, "SLM_FINISH", "fall"),
        ))
    if any(not 0 <= event[0] < plan.sample_count for event in events):
        raise ValueError("An edge falls outside the offline sample plan.")
    offsets = tuple(
        (sample, f"{sample * 1_000_000 / rate:.9f}", signal, edge, group, frame)
        for sample, signal, edge, group, frame in sorted(events, key=lambda event: event[0])
    )
    return SlmWrapReference(
        metadata={
            "source": "offline_quantized_plan_only",
            "hardware_verified": False,
            "measured": False,
            "certified": False,
            "credential": False,
            "candidate_finish_to_trigger_us": candidate_finish_to_trigger_us,
            "group_count": group_count,
            "frames_per_group": 9,
            "sample_count": plan.sample_count,
            "sample_rate_hz": rate,
            "actual_uniform_period_samples": period,
            "actual_finish_to_trigger_samples": gap,
            "actual_uniform_period_us_exact": str(Fraction(period * 1_000_000, rate)),
            "actual_finish_to_trigger_us_exact": str(Fraction(gap * 1_000_000, rate)),
            "lit_pair": dict(md["slm_lit_pair_timing"]),
        },
        edge_rows=offsets,
    )
