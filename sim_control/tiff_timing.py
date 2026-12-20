"""Portable SIM9 acquisition timing, separate from the camera and writer clocks."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone
import math

from tifffile.tifffile import imagej_metadata_tag


SIM9_TIMING_KEY = "sim9_timing"



_DCAM_TIMING_FIELDS = {
    "TIMING_READOUTTIME": "timing_readout_time_s",
    "TIMING_CYCLICTRIGGERPERIOD": "timing_cyclic_trigger_period_s",
    "TIMING_MINTRIGGERBLANKING": "timing_min_trigger_blanking_s",
    "TIMING_MINTRIGGERINTERVAL": "timing_min_trigger_interval_s",
}


def _finite_nonnegative_seconds(value):
    if isinstance(value, (bool, str, bytes)):
        return None
    try:
        seconds = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return seconds if math.isfinite(seconds) and seconds >= 0 else None


def dcam_raw_timing_snapshot(readback, *, camera_context):
    """Snapshot only values identified by the camera adapter as actual DCAM reads."""
    is_readback = isinstance(readback, Mapping) and (
        readback.get("dcam_raw_timing_source") == "dcam_property_readback"
    )
    safe_context = {}
    if isinstance(camera_context, Mapping):
        for key, value in camera_context.items():
            if not isinstance(key, str):
                continue
            if value is None or isinstance(value, (bool, str, int)):
                safe_context[key] = value
            elif isinstance(value, float) and math.isfinite(value):
                safe_context[key] = value
    return {
        "source": "formal_dcam_property_readback" if is_readback else "unavailable",
        "unit": "s",
        "values_s": {
            exact: _finite_nonnegative_seconds(readback.get(legacy, readback.get(exact)))
            if is_readback else None
            for exact, legacy in _DCAM_TIMING_FIELDS.items()
        },
        "camera_context": safe_context,
    }


def dcam_raw_timing_info(snapshot):
    """Render the exact DCAM property names and values without rounding."""
    snapshot = snapshot if isinstance(snapshot, Mapping) else {}
    values = snapshot.get("values_s")
    values = values if isinstance(values, Mapping) else {}
    source = snapshot.get("source", "unavailable")
    lines = [f"Raw DCAM camera properties ({source}; seconds):"]
    for name in _DCAM_TIMING_FIELDS:
        value = values.get(name)
        formatted = "unavailable" if value is None else f"{value!r} s"
        lines.append(f"{name}: {formatted}")
    return "\n".join(lines)


def _frame_values(values, count):
    try:
        result = [float(value) for value in values]
    except (TypeError, ValueError, OverflowError):
        return None
    return result if len(result) == count and all(math.isfinite(value) for value in result) else None


def _adjacent_intervals(values):
    return [round(b - a, 9) for a, b in zip(values, values[1:])]


def build_sim9_timing(started_utc, hardware_times, host_times, plan, camera_line, *, dcam_timing_raw=None, slm_wrap_qualification=None):
    """Build timing from the completed capture, never from the TIFF writer."""
    result = {
        "acquisition_started_utc": started_utc.isoformat(timespec="microseconds"),
        "acquisition_time_source": "host_utc_before_daq_waveform",
        "frame_time_source": "unavailable",
    }
    if dcam_timing_raw is not None:
        result["dcam_timing_raw"] = dcam_timing_raw
    group_count = int(plan.metadata.get('continuous_group_count', 1))
    frame_count = 9 * group_count
    if group_count > 1:
        result.update(
            collection_mode='continuous_ni_waveform', group_count=group_count,
            frames_per_group=9, page_count=frame_count,
            frame_groups=[{'group_index': i, 'first_page': (i - 1) * 9 + 1, 'last_page': i * 9}
                          for i in range(1, group_count + 1)],
            slm_wrap_qualification=dict(slm_wrap_qualification or {}),
        )
        if (slm_wrap_qualification or {}).get("source") == "unverified_wrap":
            result["unverified_wrap"] = True
    device_times = _frame_values(hardware_times, frame_count)
    if device_times is not None and all(b > a for a, b in zip(device_times, device_times[1:])):
        result.update(
            frame_time_source="camera_hardware",
            frame_camera_timestamps_s=device_times,
            frame_camera_adjacent_intervals_s=_adjacent_intervals(device_times),
        )
    else:
        observed_times = _frame_values(host_times, frame_count)
        if observed_times is not None and min(observed_times) > 0:
            try:
                observed_utc = [
                    datetime.fromtimestamp(value, timezone.utc).isoformat(timespec="microseconds")
                    for value in observed_times
                ]
            except (OSError, ValueError, OverflowError):
                pass
            else:
                result.update(
                    frame_time_source="host_buffer_observation", frame_host_observed_utc=observed_utc,
                )
                if all(b >= a for a, b in zip(observed_times, observed_times[1:])):
                    result["frame_host_adjacent_intervals_s"] = _adjacent_intervals(observed_times)

    starts = plan.metadata.get("frame_start_samples", ())
    ends = plan.metadata.get("frame_end_samples", ())
    if group_count > 1 and result.get('frame_time_source') == 'camera_hardware':
        deltas = result['frame_camera_adjacent_intervals_s']
        result['inter_group_gaps_s'] = [deltas[(i * 9) - 1] for i in range(1, group_count)]
    if len(starts) == len(ends) == frame_count:
        rate = int(plan.sample_rate_hz)
        result["planned_daq_trigger"] = {
            "camera_line": camera_line,
            "sample_rate_hz": rate,
            "camera_gate_width_samples": int(ends[0] - starts[0]),
            "camera_trigger_start_samples": [int(sample) for sample in starts],
            "adjacent_trigger_intervals_s": [int(b - a) / rate for a, b in zip(starts, starts[1:])],
        }
    if group_count > 1 and "planned_daq_trigger" in result:
        slm_starts = plan.metadata.get("slm_trigger_start_samples", ())
        if len(slm_starts) == frame_count:
            result["planned_daq_trigger"].update(
                slm_trigger_start_samples=[int(value) for value in slm_starts],
                slm_finish_start_samples=[int(value) for value in ends],
                slm_trigger_to_camera_samples=int(plan.metadata["slm_trigger_to_exposure_delay_samples"]),
                uniform_trigger_period_samples=int(plan.metadata["uniform_trigger_period_samples"]),
                slm_wrap_guard_us=int(plan.metadata["slm_wrap_guard_us"]),
            )
    slm_model = plan.metadata.get("slm_lit_pair_timing")
    if isinstance(slm_model, Mapping):
        result["slm_lit_pair_timing"] = dict(slm_model)
    return result


def tiff_datetime(timing):
    """The standard TIFF DateTime tag stores UTC seconds without a timezone field."""
    if not isinstance(timing, dict):
        return None
    iso_utc = timing.get("acquisition_started_utc")
    try:
        parsed = datetime.fromisoformat(iso_utc)
    except (TypeError, ValueError):
        return None
    return parsed.astimezone(timezone.utc).strftime("%Y:%m:%d %H:%M:%S") if parsed.tzinfo else None


def _grouped_imagej_info(timing):
    lines = [
        f"SIM9: {timing['group_count']} groups × {timing['frames_per_group']} frames; "
        f"{timing['page_count']} pages in this TIFF.",
        "Acquired as consecutive nine-frame sessions; the group boundaries include hardware re-arm gaps.",
    ]
    acquired = timing.get("acquisition_started_utc")
    if acquired:
        lines.append(f"First group acquisition: {acquired} (host UTC before DAQ; not TIFF save time).")
    if timing.get("frame_time_source") == "camera_hardware":
        lines.append("All camera timestamps in page order (s, same device clock): "
                     + ", ".join(f"{v:.6f}" for v in timing["frame_camera_timestamps_s"]))
        lines.append("Observed camera gaps at group boundaries (ms): "
                     + ", ".join(f"{v * 1000:.3f}" for v in timing["inter_group_gaps_s"]))
    else:
        lines.append("Combined hardware clock not verified; use the timing of each group below.")
    for group in timing["frame_groups"]:
        lines.append(f"\nGroup {group['group_index']} · TIFF pages {group['first_page']}–{group['last_page']}")
        child = group.get(SIM9_TIMING_KEY)
        if isinstance(child, dict) and child.get("acquisition_started_utc"):
            lines.append(_imagej_info(child))
        else:
            lines.append("Acquisition timing unavailable for this group.")
    return "\n".join(lines)


def _imagej_info(timing):
    if timing.get("collection_mode") == "sequential_9_frame_groups":
        return _grouped_imagej_info(timing)
    lines = [
        f"SIM9 acquisition: {timing['acquisition_started_utc']}",
        "Source: host UTC immediately before DAQ waveform; not TIFF save time or exact exposure.",
    ]
    if timing.get("collection_mode") == "continuous_ni_waveform":
        lines.append(f"{timing['group_count']} × 9 frames; one camera arm and one NI waveform.")
        qualification = timing.get("slm_wrap_qualification", {})
        lines.append(f"SLM wrap qualification: {qualification.get('source', 'unavailable')}.")
        if qualification.get("source") == "unverified_wrap":
            lines.append("Experimental: optical phase at SLM wrap was not verified. "
                         f"Engineering minimum {qualification['engineering_minimum_us']} µs; "
                         "this is not a measured SLM delay.")
        if timing.get("inter_group_gaps_s"):
            lines.append("Camera intervals at group boundaries (ms): " + ", ".join(
                f"{value * 1000:.3f}" for value in timing["inter_group_gaps_s"]
            ))
    if timing.get("frame_time_source") == "camera_hardware":
        camera = timing["frame_camera_timestamps_s"]
        deltas = timing["frame_camera_adjacent_intervals_s"]
        lines += [
            "Camera timestamps (s, device clock): " + ", ".join(f"{value:.6f}" for value in camera),
            "Adjacent camera-frame intervals (ms): " + ", ".join(f"{value * 1000:.3f}" for value in deltas),
        ]
    elif timing.get("frame_time_source") == "host_buffer_observation":
        lines.append("Camera timestamps unavailable. Host buffer observations (UTC, not exposures):")
        lines += timing["frame_host_observed_utc"]
        if "frame_host_adjacent_intervals_s" in timing:
            lines.append("Adjacent host observation intervals (ms, not exposure periods): " + ", ".join(
                f"{value * 1000:.3f}" for value in timing["frame_host_adjacent_intervals_s"]
            ))
    else:
        lines.append("Per-frame timestamps unavailable.")
    raw_dcam = timing.get("dcam_timing_raw")
    if raw_dcam is not None:
        lines.append(dcam_raw_timing_info(raw_dcam))
    plan = timing.get("planned_daq_trigger")
    if plan:
        lines.append(f"Planned camera trigger intervals (ms; not measured, {plan['camera_line']}): "
                     + ", ".join(f"{value * 1000:.3f}" for value in plan["adjacent_trigger_intervals_s"]))
    slm_model = timing.get("slm_lit_pair_timing")
    if isinstance(slm_model, Mapping):
        if slm_model.get("source") == "unavailable":
            lines.append("SLM timing model unavailable; the interval is not verified for SLM rearm.")
        else:
            lines.append(
                f"SLM local program model (not hardware measured): {slm_model['running_order_name']}; "
                f"loop {slm_model['loop_period_us'] / 1000:.6f} ms; "
                f"modeled next SLM trigger minimum {slm_model['modeled_min_next_trigger_us'] / 1000:.3f} ms."
            )
    return "\n".join(lines)


def imagej_info_tags(text):
    """ImageJ's Info tag pair for a little-endian TIFF."""
    return imagej_metadata_tag({"Info": text}, "<")


def tiff_timing_options(timing):
    """Add shaped JSON, TIFF DateTime, and ImageJ Info without changing pixels/pages."""
    acquired = tiff_datetime(timing)
    grouped = isinstance(timing, dict) and timing.get("collection_mode") == "sequential_9_frame_groups"
    if acquired is None and not grouped:
        return {}
    options = {
        "metadata": {SIM9_TIMING_KEY: timing},
        "byteorder": "<",
        "extratags": imagej_info_tags(_imagej_info(timing)),
    }
    if acquired is not None:
        options["datetime"] = acquired
    return options
