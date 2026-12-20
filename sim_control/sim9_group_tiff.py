"""Validated, page-iterable payload for sequential nine-frame acquisition groups."""

from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime
from math import isfinite
from numbers import Real

import numpy as np

from .models import AcquisitionBatch
from .tiff_timing import SIM9_TIMING_KEY

MAX_SIM9_GROUPS = 10
MAX_SIM9_GROUP_BYTES = 512 * 1024 * 1024
_FRAMES = 9


def _camera_clock(timing, metadata):
    if not timing or timing.get("frame_time_source") != "camera_hardware":
        return None
    raw = timing.get("dcam_timing_raw")
    context = raw.get("camera_context") if isinstance(raw, dict) else None
    if not isinstance(context, dict) or not context.get("camera_id"):
        context = metadata.get("camera_context")
    if not isinstance(context, dict):
        return None
    model, camera_id = context.get("camera_model"), context.get("camera_id")
    if not all(isinstance(x, str) and x.strip() for x in (model, camera_id)):
        return None
    domain = timing.get("frame_camera_clock_domain", context.get("camera_clock_domain", "camera_hardware"))
    return model, camera_id, context.get("camera_index"), domain


def _camera_times(timing):
    values = timing.get("frame_camera_timestamps_s")
    if not isinstance(values, (tuple, list)) or len(values) != _FRAMES:
        return None
    if any(isinstance(x, bool) or not isinstance(x, Real) or not isfinite(x) for x in values):
        return None
    result = [float(x) for x in values]
    return result if all(a < b for a, b in zip(result, result[1:])) else None


def _start(timing):
    if timing is None:
        return None
    text = timing.get("acquisition_started_utc")
    if not isinstance(text, str):
        return None
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return text if parsed.tzinfo is not None else None


@dataclass(frozen=True)
class GroupedSim9Tiff:
    task_id: str
    stacks: tuple[np.ndarray, ...]
    child_timings: tuple[dict | None, ...]
    metadata: dict
    laser_wavelength_nm: int
    exposure_us: int

    @property
    def shape(self):
        return len(self.stacks) * _FRAMES, *self.stacks[0].shape[1:]

    def iter_pages(self):
        for stack in self.stacks:
            yield from stack

    @classmethod
    def from_continuous(cls, task_id, capture, expected_groups):
        """Wrap the original contiguous camera buffer as TIFF pages, without copying it."""
        if type(expected_groups) is not int or not 2 <= expected_groups <= MAX_SIM9_GROUPS:
            raise ValueError("Invalid continuous SIM9 group count.")
        stack = capture.stack
        pages = _FRAMES * expected_groups
        if (not isinstance(stack, np.ndarray) or stack.ndim != 3 or stack.shape[0] != pages
                or not stack.size or stack.dtype != np.uint16 or stack.nbytes > MAX_SIM9_GROUP_BYTES):
            raise ValueError("Continuous SIM9 requires a complete, in-budget uint16 stack.")
        timing = capture.metadata.get(SIM9_TIMING_KEY, {})
        if (timing.get("collection_mode") != "continuous_ni_waveform"
                or timing.get("page_count") != pages or timing.get("group_count") != expected_groups):
            raise ValueError("Continuous SIM9 TIFF is missing complete waveform metadata.")
        metadata = {"running_order_name": capture.metadata.get("running_order_name", ""),
                    SIM9_TIMING_KEY: timing}
        views = tuple(stack[i:i+_FRAMES] for i in range(0, pages, _FRAMES))
        return cls(task_id, views, (), metadata, capture.laser_wavelength_nm, capture.exposure_us)

    @classmethod
    def from_batches(cls, task_id, child_batches, expected_groups):
        if type(expected_groups) is not int or not 2 <= expected_groups <= MAX_SIM9_GROUPS:
            raise ValueError("Invalid SIM9 group count.")
        batches = tuple(child_batches)
        if len(batches) != expected_groups or not all(isinstance(batch, AcquisitionBatch) for batch in batches):
            raise ValueError("The expected complete SIM9 batches were not collected.")
        first = batches[0]
        shape = getattr(first.stack, "shape", None)
        stacks, timings, group_details, clocks, frame_times, starts = [], [], [], [], [], []
        total_bytes = 0
        for group, batch in enumerate(batches, 1):
            stack = batch.stack
            if (not isinstance(stack, np.ndarray) or stack.ndim != 3 or stack.shape[0] != _FRAMES
                    or stack.size == 0 or stack.shape != shape or stack.dtype != np.dtype(np.uint16)):
                raise ValueError("SIM9 groups require equal (9, H, W) native uint16 stacks.")
            if (batch.laser_wavelength_nm, batch.exposure_us) != (first.laser_wavelength_nm, first.exposure_us):
                raise ValueError("SIM9 groups must have matching wavelength and exposure.")
            total_bytes += stack.nbytes
            if total_bytes > MAX_SIM9_GROUP_BYTES:
                raise ValueError("SIM9 group pixel data exceed the stack memory budget.")
            stacks.append(stack)

            child = batch.metadata.get(SIM9_TIMING_KEY)
            child = deepcopy(child) if isinstance(child, dict) else None
            timings.append(child)
            group_details.append({
                "group_index": group,
                "first_page": (group - 1) * _FRAMES + 1,
                "last_page": group * _FRAMES,
                "task_id": batch.task_id,
                SIM9_TIMING_KEY: child,
            })
            clocks.append(_camera_clock(child, batch.metadata))
            frame_times.append(_camera_times(child) if child else None)
            starts.append(_start(child))

        aggregate = {
            "collection_mode": "sequential_9_frame_groups",
            "group_count": expected_groups,
            "frames_per_group": _FRAMES,
            "page_count": expected_groups * _FRAMES,
            "frame_groups": group_details,
        }
        # A later group's time must not masquerade as the start of page 1.
        if starts[0] is not None:
            aggregate["acquisition_started_utc"] = starts[0]
            if timings[0].get("acquisition_time_source"):
                aggregate["acquisition_time_source"] = timings[0]["acquisition_time_source"]
        if clocks[0] is not None and all(clock == clocks[0] for clock in clocks) and all(frame_times):
            flat = [value for values in frame_times for value in values]
            if all(a < b for a, b in zip(flat, flat[1:])):
                aggregate.update(
                    frame_time_source="camera_hardware",
                    frame_camera_timestamps_s=flat,
                    frame_camera_adjacent_intervals_s=[round(b-a, 9) for a, b in zip(flat, flat[1:])],
                    inter_group_gaps_s=[round(b[0]-a[-1], 9) for a, b in zip(frame_times, frame_times[1:])],
                )
        metadata = {"running_order_name": first.metadata.get("running_order_name", ""), SIM9_TIMING_KEY: aggregate}
        return cls(task_id, tuple(stacks), tuple(timings), metadata, first.laser_wavelength_nm, first.exposure_us)
