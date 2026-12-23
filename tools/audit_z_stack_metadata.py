"""Audit SIM9 Z-stack TIFF descriptions without decoding or changing image data.

Example::

    python tools/audit_z_stack_metadata.py stack-up.tif stack-down.tif
    python tools/audit_z_stack_metadata.py stack-up.tif stack-down.tif --output-dir audit-results

Coordinates come from per-page acquisition JSON descriptions or validated
primary TIFF ImageJ Info metadata. Filename
tokens are never used to manufacture missing positions, directions, or counts.
"""

from __future__ import annotations

import argparse
import csv
import itertools
import json
import math
import statistics
import sys
from pathlib import Path
from typing import Any, Sequence

import tifffile

# Also support running this tool directly as a script from any directory.
_PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))
from reconstruction.sim9_primary_metadata import read_primary_metadata


_CORE_FIELDS = {"plane_index", "frame_index", "requested_z_um", "measured_z_um"}
_KNOWN_FIELDS = _CORE_FIELDS | {
    "parent_task_id", "batch_id", "wavelength_nm", "exposure_us", "timestamp",
    "running_order", "total_layers", "anchor_z_um",
}
_COORDINATE_TOLERANCE_UM = 1e-6
_TIMESTAMP_NOTE = (
    "The current writer's timestamp is a layer submission timestamp, repeated "
    "across its nine pages. It does not establish exposure times, motion duration, "
    "or mechanical settling. Position readback alone does not prove stability."
)


def _finite_number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


def _json_finite_float(value: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("Non-finite JSON number")
    return number


def _integer(value: Any, *, minimum: int = 0) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        return None
    return value


def _unique(values: Sequence[Any]) -> list[Any]:
    result: list[Any] = []
    for value in values:
        if value not in result:
            result.append(value)
    return result


def _consistent_value(records: list[dict[str, Any]], key: str) -> Any:
    values = _unique([record["metadata"].get(key) for record in records])
    return values[0] if len(values) == 1 else None


def _coordinate_summary(values: list[float | None]) -> dict[str, Any]:
    known = [value for value in values if value is not None]
    complete = bool(values) and len(known) == len(values)
    steps = [right - left for left, right in zip(known, known[1:])] if complete else []
    direction = "unknown"
    if steps:
        if all(step > _COORDINATE_TOLERANCE_UM for step in steps):
            direction = "ascending"
        elif all(step < -_COORDINATE_TOLERANCE_UM for step in steps):
            direction = "descending"
        elif all(abs(step) <= _COORDINATE_TOLERANCE_UM for step in steps):
            direction = "stationary"
        else:
            direction = "nonmonotonic"
    median_step = statistics.median(steps) if steps else None
    uniform = (
        all(abs(step - median_step) <= _COORDINATE_TOLERANCE_UM for step in steps)
        if median_step is not None else None
    )
    return {
        "known_layers": len(known),
        "all_observed_layers_known": complete,
        "first_um": values[0] if values else None,
        "last_um": values[-1] if values else None,
        "range_um": [min(known), max(known)] if known else None,
        "coverage_midpoint_um": (min(known) + max(known)) / 2.0 if known else None,
        "direction": direction,
        "adjacent_steps_um": steps,
        "uniform_step": uniform,
        "step_um": median_step if uniform else None,
        "median_step_um": median_step,
    }


def _read_page_metadata(description: str | None) -> tuple[dict[str, Any] | None, str]:
    if not description:
        return None, "missing_description"
    try:
        metadata = json.loads(
            description, parse_float=_json_finite_float, parse_constant=_json_finite_float,
        )
    except (TypeError, ValueError):
        return None, "description_is_not_json"
    if not isinstance(metadata, dict) or not (_CORE_FIELDS & metadata.keys()):
        return None, "no_sim9_z_metadata"
    if not _CORE_FIELDS.issubset(metadata):
        return None, "missing_required_z_metadata"
    if _integer(metadata["plane_index"]) is None or _integer(metadata["frame_index"]) is None:
        return None, "invalid_plane_or_frame_index"
    for field in ("requested_z_um", "measured_z_um"):
        if _finite_number(metadata[field]) is None:
            return None, f"invalid_{field}"
    return metadata, ""


def _summarize_layer(records: list[dict[str, Any]], group_index: int) -> dict[str, Any]:
    frame_indices = [record["metadata"]["frame_index"] for record in records]
    pages = [record["page_index"] for record in records]
    logical_pages = [record.get("acquisition_index", record["page_index"]) for record in records]
    inconsistent = [
        key for key in ("requested_z_um", "measured_z_um", "parent_task_id", "batch_id",
                        "wavelength_nm", "exposure_us", "running_order")
        if len(_unique([record["metadata"].get(key) for record in records])) > 1
    ]
    requested = _consistent_value(records, "requested_z_um")
    measured = _consistent_value(records, "measured_z_um")
    complete = (
        frame_indices == list(range(9))
        and logical_pages == list(range(logical_pages[0], logical_pages[0] + 9))
        and not inconsistent
    )
    return {
        "group_index": group_index,
        "plane_index": records[0]["metadata"]["plane_index"],
        "page_indices": pages,
        "frame_indices": frame_indices,
        "complete_sim9": complete,
        "inconsistent_fields": inconsistent,
        "requested_z_um": requested,
        "measured_z_um": measured,
        "readback_error_um": measured - requested if requested is not None and measured is not None else None,
        "batch_id": _consistent_value(records, "batch_id"),
        "wavelength_nm": _consistent_value(records, "wavelength_nm"),
        "exposure_us": _consistent_value(records, "exposure_us"),
        "submission_timestamps": _unique([record["metadata"].get("timestamp") for record in records]),
        "optional_metadata_by_page": [
            {"page_index": record["page_index"], "metadata": extras}
            for record in records
            if (extras := {key: value for key, value in record["metadata"].items() if key not in _KNOWN_FIELDS})
        ],
    }


def audit_tiff(path: str | Path) -> dict[str, Any]:
    """Return an audit of TIFF IFD descriptions; never call a pixel reader."""
    source = Path(path).expanduser().resolve()
    result: dict[str, Any] = {
        "path": str(source), "status": "unknown", "page_count": 0,
        "valid_metadata_pages": 0, "rejected_metadata_pages": [], "layers": [],
        "complete_sim9_layers": 0, "declared_total_layers": None,
        "acquisition_completion": "unknown", "initial_anchor_z_um": None,
        "initial_anchor_source": "unknown", "issues": [],
        "timestamp_interpretation": _TIMESTAMP_NOTE,
    }
    records: list[dict[str, Any]] = []
    try:
        with tifffile.TiffFile(source) as tiff:
            primary = read_primary_metadata(tiff)
            if primary is None:
                entries = ((index, page.description) for index, page in enumerate(tiff.pages))
            else:
                payload, mapping = primary
                if payload.get("source_page_order") != "z_then_acquisition_frame":
                    raise ValueError("SIM9 primary TIFF does not contain Z-stack acquisition metadata")
                raw = payload.get("source_page_metadata")
                if not isinstance(raw, list) or len(raw) != len(mapping):
                    raise ValueError("Missing source page metadata for SIM9 primary TIFF")
                # Iterate logical acquisition order (all nine phases for each
                # Z), but report each physical IFD index to the caller.
                entries = []
                for acquisition_index, physical_index in enumerate(mapping):
                    metadata = raw[acquisition_index]
                    if not isinstance(metadata, dict) or (
                        type(metadata.get("plane_index")) is not int
                        or type(metadata.get("frame_index")) is not int
                        or metadata["plane_index"] != acquisition_index // 9
                        or metadata["frame_index"] != acquisition_index % 9
                    ):
                        raise ValueError("SIM9 source metadata does not match validated acquisition order")
                    entries.append((physical_index, json.dumps(metadata, allow_nan=False)))
            for logical_index, (page_index, description) in enumerate(entries):
                result["page_count"] += 1
                metadata, reason = _read_page_metadata(description)
                if metadata is None:
                    result["rejected_metadata_pages"].append({"page_index": page_index, "reason": reason})
                else:
                    record = {"page_index": page_index, "metadata": metadata}
                    if primary is not None:
                        record["acquisition_index"] = logical_index
                    records.append(record)
    except FileNotFoundError:
        result["status"] = "missing"
        result["issues"].append("Source file does not exist.")
        return result
    except (OSError, ValueError, tifffile.TiffFileError) as exc:
        result["status"] = "read_error"
        result["issues"].append(f"Cannot read TIFF metadata: {exc}")
        return result

    result["valid_metadata_pages"] = len(records)
    if not records:
        result["issues"].append("SIM9 Z metadata is unavailable; position, direction, and layer count are unknown.")
        return result

    groups: list[list[dict[str, Any]]] = []
    for record in records:
        if not groups or groups[-1][-1]["metadata"]["plane_index"] != record["metadata"]["plane_index"]:
            groups.append([])
        groups[-1].append(record)
    layers = [_summarize_layer(group, index) for index, group in enumerate(groups)]
    result["layers"] = layers
    result["complete_sim9_layers"] = sum(layer["complete_sim9"] for layer in layers)
    result["status"] = "ok"
    if result["rejected_metadata_pages"]:
        result["status"] = "invalid"
        result["issues"].append("Some pages have missing or invalid Z metadata; the stack cannot be audited as a complete sequence.")
    if [layer["plane_index"] for layer in layers] != list(range(len(layers))):
        result["status"] = "invalid"
        result["issues"].append("Plane indices are not contiguous from zero in acquisition order.")
    for layer in layers:
        if not layer["complete_sim9"]:
            if result["status"] == "ok":
                result["status"] = "incomplete"
            result["issues"].append(
                f"Plane {layer['plane_index']}: expected nine contiguous acquisition frames with frame_index 0..8 "
                f"and consistent metadata; got {layer['frame_indices']}, conflicts={layer['inconsistent_fields']}."
            )
            if (
                layer["inconsistent_fields"]
                or layer["frame_indices"] != list(range(len(layer["frame_indices"])))
                or len(layer["frame_indices"]) > 9
            ):
                result["status"] = "invalid"
    for field in ("parent_task_id", "wavelength_nm", "exposure_us", "running_order"):
        values = _unique([record["metadata"].get(field) for record in records])
        result[field] = values[0] if len(values) == 1 else None
        if len(values) > 1:
            result["status"] = "invalid"
            result["issues"].append(f"Mixed {field} metadata within one stack.")

    declarations = _unique([record["metadata"].get("total_layers") for record in records])
    if len(declarations) == 1 and _integer(declarations[0], minimum=1) is not None:
        result["declared_total_layers"] = declarations[0]
        if result["status"] == "ok" and len(layers) == declarations[0]:
            result["acquisition_completion"] = "complete_by_metadata"
        else:
            result["acquisition_completion"] = "incomplete_or_invalid"
            if result["status"] == "ok":
                result["status"] = "incomplete"
            result["issues"].append("Observed complete layers do not match the declared total_layers.")
    elif declarations != [None]:
        result["status"] = "invalid"
        result["issues"].append("The optional total_layers metadata is invalid or inconsistent; planned coverage is unknown.")
    page_anchors = []
    anchor_declared = False
    anchor_conflict = False
    for record in records:
        metadata = record["metadata"]
        diagnostics = metadata.get("z_diagnostics")
        nested = diagnostics if isinstance(diagnostics, dict) else {}
        has_top, has_nested = "anchor_z_um" in metadata, "anchor_z_um" in nested
        anchor_declared |= has_top or has_nested
        if has_top and has_nested and metadata["anchor_z_um"] != nested["anchor_z_um"]:
            anchor_conflict = True
        page_anchors.append(metadata.get("anchor_z_um") if has_top else nested.get("anchor_z_um"))
    anchors = _unique(page_anchors)
    if not anchor_conflict and len(anchors) == 1 and _finite_number(anchors[0]) is not None:
        result["initial_anchor_z_um"] = float(anchors[0])
        result["initial_anchor_source"] = "explicit_page_metadata"
    elif anchor_declared:
        result["status"] = "invalid"
        if result["acquisition_completion"] == "complete_by_metadata":
            result["acquisition_completion"] = "incomplete_or_invalid"
        result["issues"].append("Explicit task anchors are invalid, missing on some pages, or inconsistent.")
    result["requested"] = _coordinate_summary([layer["requested_z_um"] for layer in layers])
    result["measured"] = _coordinate_summary([layer["measured_z_um"] for layer in layers])
    errors = [layer["readback_error_um"] for layer in layers if layer["readback_error_um"] is not None]
    result["readback_errors"] = {
        "known_layers": len(errors),
        "mean_error_um": statistics.mean(errors) if errors else None,
        "max_abs_error_um": max(abs(error) for error in errors) if errors else None,
    }
    if result["initial_anchor_z_um"] is None:
        result["issues"].append("The coverage midpoint is a coordinate summary; the initial task anchor is unknown.")
    result["issues"].append("Return outcome is not persisted by this TIFF writer; inspect the run result separately.")
    return result


def _compare_stacks(left: dict[str, Any], right: dict[str, Any]) -> dict[str, Any]:
    comparison: dict[str, Any] = {
        "left_path": left["path"], "right_path": right["path"], "status": "unknown",
        "same_requested_grid": None, "opposite_directions": None,
        "requested_range_delta_um": None, "coverage_midpoint_shift_um": None,
        "matched_requested_layers": 0, "aligned_readback_differences": [],
        "note": "Comparison uses observed metadata coordinates, not image registration or inferred filename coordinates.",
    }
    if left["status"] != "ok" or right["status"] != "ok":
        comparison["note"] += " Missing, incomplete, or invalid stack metadata prevents a full-grid comparison."
        return comparison
    left_z, right_z = left["requested"], right["requested"]
    if not left_z["all_observed_layers_known"] or not right_z["all_observed_layers_known"]:
        return comparison
    comparison["status"] = "compared"
    comparison["opposite_directions"] = {left_z["direction"], right_z["direction"]} == {"ascending", "descending"}
    comparison["requested_range_delta_um"] = [right_edge - left_edge for left_edge, right_edge in zip(left_z["range_um"], right_z["range_um"])]
    comparison["coverage_midpoint_shift_um"] = right_z["coverage_midpoint_um"] - left_z["coverage_midpoint_um"]
    left_layers = sorted(left["layers"], key=lambda layer: layer["requested_z_um"])
    right_layers = sorted(right["layers"], key=lambda layer: layer["requested_z_um"])
    left_index = right_index = 0
    aligned: list[dict[str, Any]] = []
    while left_index < len(left_layers) and right_index < len(right_layers):
        left_layer, right_layer = left_layers[left_index], right_layers[right_index]
        delta = right_layer["requested_z_um"] - left_layer["requested_z_um"]
        if abs(delta) <= _COORDINATE_TOLERANCE_UM:
            aligned.append({
                "requested_z_um": left_layer["requested_z_um"],
                "left_plane_index": left_layer["plane_index"],
                "right_plane_index": right_layer["plane_index"],
                "right_minus_left_measured_um": right_layer["measured_z_um"] - left_layer["measured_z_um"],
            })
            left_index += 1
            right_index += 1
        elif delta > 0:
            left_index += 1
        else:
            right_index += 1
    comparison["matched_requested_layers"] = len(aligned)
    comparison["same_requested_grid"] = len(aligned) == len(left_layers) == len(right_layers)
    comparison["aligned_readback_differences"] = aligned
    return comparison


def audit_stacks(paths: Sequence[str | Path]) -> dict[str, Any]:
    """Audit each source independently, then compare all observed coordinate grids."""
    stacks = [audit_tiff(path) for path in paths]
    return {
        "report_version": 1,
        "coordinate_comparison_tolerance_um": _COORDINATE_TOLERANCE_UM,
        "pixel_data_read": False,
        "filename_coordinates_used": False,
        "timestamp_interpretation": _TIMESTAMP_NOTE,
        "stacks": stacks,
        "comparisons": [_compare_stacks(left, right) for left, right in itertools.combinations(stacks, 2)],
    }


def write_reports(report: dict[str, Any], output_dir: str | Path) -> list[Path]:
    """Write new JSON and CSV reports, refusing to overwrite existing files."""
    directory = Path(output_dir).expanduser().resolve()
    paths = [directory / name for name in (
        "z_stack_metadata_audit.json", "z_stack_metadata_layers.csv", "z_stack_metadata_comparisons.csv",
    )]
    if any(path.exists() for path in paths):
        raise FileExistsError("An audit report already exists in the output directory; choose a new directory.")
    directory.mkdir(parents=True, exist_ok=True)
    with paths[0].open("x", encoding="utf-8") as output:
        json.dump(report, output, ensure_ascii=False, indent=2, allow_nan=False)
        output.write("\n")
    layer_fields = ["path", "stack_status", "plane_index", "complete_sim9", "requested_z_um", "measured_z_um", "readback_error_um", "exposure_us", "submission_timestamps"]
    with paths[1].open("x", encoding="utf-8-sig", newline="") as output:
        writer = csv.DictWriter(output, fieldnames=layer_fields)
        writer.writeheader()
        for stack in report["stacks"]:
            for layer in stack["layers"]:
                row = {key: layer[key] for key in layer_fields if key in layer}
                row.update(path=stack["path"], stack_status=stack["status"])
                row["submission_timestamps"] = json.dumps(layer["submission_timestamps"], ensure_ascii=False)
                writer.writerow(row)
    comparison_fields = ["left_path", "right_path", "status", "same_requested_grid", "opposite_directions", "requested_range_delta_um", "coverage_midpoint_shift_um", "matched_requested_layers", "note"]
    with paths[2].open("x", encoding="utf-8-sig", newline="") as output:
        writer = csv.DictWriter(output, fieldnames=comparison_fields)
        writer.writeheader()
        for comparison in report["comparisons"]:
            writer.writerow({key: comparison[key] for key in comparison_fields})
    return paths


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("paths", nargs="+", type=Path, help="TIFF files to inspect; image pixels are never decoded")
    parser.add_argument("--output-dir", type=Path, help="optional directory for new JSON/CSV reports")
    arguments = parser.parse_args(argv)
    report = audit_stacks(arguments.paths)
    for stack in report["stacks"]:
        requested = stack.get("requested", {})
        error_um = stack.get("readback_errors", {}).get("max_abs_error_um")
        error_nm = f"{error_um * 1000:.6g}" if error_um is not None else "unknown"
        print(
            f"{Path(stack['path']).name}: status={stack['status']}; pages={stack['page_count']}; "
            f"complete_SIM9_layers={stack['complete_sim9_layers']}; "
            f"direction={requested.get('direction', 'unknown')}; "
            f"range_um={requested.get('range_um', 'unknown')}; step_um={requested.get('step_um', 'unknown')}; "
            f"max_readback_error_nm={error_nm}; acquisition_completion={stack['acquisition_completion']}"
        )
        for issue in stack["issues"]:
            print(f"  {issue}")
    for comparison in report["comparisons"]:
        print(
            f"{Path(comparison['left_path']).name} / {Path(comparison['right_path']).name}: "
            f"comparison={comparison['status']}; same_grid={comparison['same_requested_grid']}; "
            f"opposite_directions={comparison['opposite_directions']}; "
            f"coverage_midpoint_shift_um={comparison['coverage_midpoint_shift_um']}"
        )
    print(_TIMESTAMP_NOTE)
    if arguments.output_dir is not None:
        try:
            for path in write_reports(report, arguments.output_dir):
                print(f"Report: {path}")
        except OSError as exc:
            print(f"Report output failed: {exc}")
            return 1
    if any(stack["status"] in {"missing", "read_error", "invalid", "incomplete"} for stack in report["stacks"]):
        return 1
    return 2 if any(stack["status"] == "unknown" for stack in report["stacks"]) else 0


if __name__ == "__main__":
    raise SystemExit(main())
