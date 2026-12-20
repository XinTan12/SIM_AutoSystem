"""Read-only commissioning snapshot and non-certifying timing references."""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path

from .errors import HardwareError
from .adapters import find_best_running_order
from .slm_repertoire import validate_slm_repertoire
from .slm_wrap_qualification import (
    WRAP_TRIGGER_POLARITY, _f180_archive_sha256,
    slm_wrap_daq_sha256, slm_wrap_profile_sha256,
)
from .slm_wrap_reference import build_slm_wrap_reference


DEFAULT_TRIAL_FINISH_TO_TRIGGER_US = 10_000


def read_wrap_context(slm, expected_profile, daq, timing, *, wavelength_nm, exposure_us, immediate_indices=()):
    """Only read the connected R11. No select, activate, outputs or camera/DAQ access."""
    profile = validate_slm_repertoire(slm, expected_profile)
    index, name, warnings = find_best_running_order(
        profile.running_orders, wavelength_nm=wavelength_nm, exposure_us=exposure_us,
        exclude_indices=set(immediate_indices), mask_radius_mm=profile.mask_radius_mm,
    )
    if index is None:
        raise HardwareError("; ".join(warnings) or "No matching formal F180 Running Order.")
    archive_sha = _f180_archive_sha256(profile)
    identity = slm.read_wrap_hardware_identity()
    stamp = datetime.now(timezone.utc)
    result = {
        "schema_version": 1,
        "evidence_kind": "context_only",
        "snapshot_utc": stamp.isoformat(),
        "profile_sha256": slm_wrap_profile_sha256(profile),
        "daq_sha256": slm_wrap_daq_sha256(daq),
        "archive_sha256": archive_sha,
        "trigger_polarity": dict(WRAP_TRIGGER_POLARITY),
        "ro_index": index,
        "ro_name": name,
        "exposure_us": exposure_us,
        "sample_rate_hz": timing.sample_rate_hz,
        "edge_pulse_us": timing.edge_pulse_us,
        "slm_enable_guard_us": timing.slm_enable_guard_us,
        "slm_identity": identity,
        "slm_terminal_mapping": {
            "EXT_RUN": daq.slm_enable_line,
            "TRIGGER": daq.slm_trigger_line,
            "FINISH": daq.slm_finish_line,
        },
        "wavelength_nm": wavelength_nm,
    }
    references = {}
    for groups in (2, 5):
        label = f"{groups * 9}_edges_reference_only.csv"
        reference = build_slm_wrap_reference(
            profile=profile, running_order_index=index, running_order_name=name,
            daq_config=daq, timing=timing, wavelength_nm=wavelength_nm, exposure_us=exposure_us,
            candidate_finish_to_trigger_us=DEFAULT_TRIAL_FINISH_TO_TRIGGER_US,
            group_count=groups, required_f180_sha256=archive_sha,
        )
        references[label] = reference
    result["offline_references"] = {label: ref.metadata for label, ref in references.items()}
    return result, references


def export_wrap_context(parent, context_and_references):
    """Save a unique bundle outside the accepted certificate pathname."""
    context, references = context_and_references
    if context.get("evidence_kind") != "context_only":
        raise ValueError("Only unqualified context can be exported here.")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%f")
    folder = Path(parent) / f"sim9_wrap_context.local.{stamp}"
    folder.mkdir(exist_ok=False)
    for label, reference in references.items():
        with (folder / label).open("x", encoding="utf-8", newline="") as out:
            out.write(reference.to_csv())
    with (folder / "sim9_wrap_context.local.json").open("x", encoding="utf-8", newline="\n") as out:
        json.dump(context, out, ensure_ascii=False, indent=2, allow_nan=False)
    return folder
