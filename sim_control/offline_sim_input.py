"""Header-only validation and logical page mapping for offline SIM9 input.

Never infer multi-group order from divisibility by nine alone.  The caller may
explicitly select an order for an otherwise unlabelled stack; that never
overrides contradictory recognized acquisition metadata.
"""
from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import tifffile

from reconstruction.sim9_primary_metadata import read_primary_metadata


_ORDERS = {
    "auto", "group_then_acquisition_frame", "z_then_acquisition_frame",
    "phase_then_z",
}
_SENTINEL = "SIM9_ACQUISITION_JSON_V1"
_LASERS = {405, 488, 561, 638, 647}


class AmbiguousSimInputError(ValueError):
    """An otherwise valid raw TIFF requires the operator to choose its page order."""


@dataclass(frozen=True)
class SimInput:
    path: Path
    page_groups: tuple[tuple[int, ...], ...]
    height: int
    width: int
    axes: str
    metadata: dict
    wavelength_nm: int | None
    pixel_size_nm: float | None
    excitation_na: float | None
    z_step_um: float | None


def _positive(value):
    if isinstance(value, bool):
        return None
    try:
        value = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return value if math.isfinite(value) and value > 0 else None


def _json_description(page):
    description = page.description
    if not isinstance(description, str) or not description.lstrip().startswith("{"):
        return {}
    try:
        payload = json.loads(description)
    except ValueError as exc:
        raise ValueError("Malformed TIFF JSON metadata") from exc
    if not isinstance(payload, dict):
        raise ValueError("Invalid TIFF JSON metadata")
    return payload


def _tag_text(page, code):
    tag = page.tags.get(code)
    if tag is None:
        return None
    value = tag.value
    if isinstance(value, bytes):
        try:
            return value.split(b"\0", 1)[0].decode("ascii")
        except UnicodeError as exc:
            raise ValueError(f"Invalid TIFF tag {code}") from exc
    return str(value).split("\0", 1)[0]


def _one_value(values, field, *, tolerance=1e-6):
    recognized = [v for v in values if v is not None]
    if not recognized:
        return None
    first = recognized[0]
    if any(not math.isclose(v, first, rel_tol=tolerance, abs_tol=tolerance)
           for v in recognized[1:]):
        raise ValueError(f"Conflicting {field} in TIFF metadata")
    return first


def _optics_from_payload(payload):
    optics = payload.get("sim9_optics")
    if optics is None:
        return {}
    if not isinstance(optics, dict):
        raise ValueError("Invalid SIM9 optics metadata")
    return optics


def _grouped_timing(payload, count):
    timing = payload.get("sim9_timing")
    if not isinstance(timing, dict):
        return False
    fields = ("group_count", "frames_per_group", "page_count", "frame_groups")
    if not any(key in timing for key in fields):
        return False
    groups = count // 9
    expected = [(j + 1, 9*j + 1, 9*j + 9) for j in range(groups)]
    records = timing.get("frame_groups")
    if (
        timing.get("collection_mode") not in ("continuous_ni_waveform", "sequential_9_frame_groups")
        or timing.get("group_count") != groups
        or timing.get("frames_per_group") != 9
        or timing.get("page_count") != count
        or not isinstance(records, list)
        or any(not isinstance(row, dict) for row in records)
        or [(row.get("group_index"), row.get("first_page"), row.get("last_page"))
            for row in records] != expected
    ):
        raise ValueError("Invalid or incomplete SIM9 time-group metadata")
    return True


def _z_metadata(pages):
    records = []
    parent = None
    for index, page in enumerate(pages):
        row = _json_description(page)
        if row.get("plane_index") != index // 9 or row.get("frame_index") != index % 9:
            raise ValueError("SIM9 Z-stack has missing, duplicate, or reordered frame indices")
        if index == 0:
            parent = row.get("parent_task_id")
        elif row.get("parent_task_id") != parent:
            raise ValueError("Mixed acquisition IDs in SIM9 Z-stack")
        records.append(row)
    return records


def _z_spacing(records):
    if not records:
        return None
    positions = []
    for start in range(0, len(records), 9):
        try:
            z = [float(row["requested_z_um"]) for row in records[start:start+9]]
        except (ValueError, TypeError, KeyError):
            return None
        if not all(math.isfinite(p) and math.isclose(p, z[0], abs_tol=1e-6) for p in z):
            return None
        positions.append(z[0])
    if len(positions) < 2:
        return None
    steps = [b - a for a, b in zip(positions, positions[1:])]
    if steps[0] and all(math.isclose(s, steps[0], abs_tol=1e-6) for s in steps):
        return abs(steps[0])
    return None


def _resolution_nm(page, ij):
    if not all(k in page.tags for k in ("XResolution", "YResolution", "ResolutionUnit")):
        return None
    unit = int(page.tags["ResolutionUnit"].value)
    if unit == 2:
        factor = 25_400_000.0
    elif unit == 3:
        factor = 10_000_000.0
    elif unit == 1:
        factor = _unit_nm(ij.get("unit", ""))
    else:
        return None
    if not factor:
        return None
    try:
        xn, xd = page.tags["XResolution"].value
        yn, yd = page.tags["YResolution"].value
        x, y = factor * xd / xn, factor * yd / yn
    except (ValueError, TypeError, ZeroDivisionError):
        return None
    # Ordinary TIFF default resolution tags are not microscopy calibrations.
    if not (1 <= x <= 10000 and 1 <= y <= 10000):
        return None
    if not math.isclose(x, y, rel_tol=1e-5):
        raise ValueError("Unequal XY pixel sizes; current Wiener backend assumes square sampling")
    return x


def _unit_nm(unit):
    unit = str(unit).lower().strip().replace("μ", "u").replace("µ", "u")
    return {"nm": 1.0, "nanometer": 1.0, "um": 1000.0, "micron": 1000.0,
            "micrometer": 1000.0, "mm": 1e6, "cm": 1e7}.get(unit)


def _ij_dimensions(ij, count):
    if not ij:
        return None
    try:
        c, z, t = (int(ij.get(k, 1)) for k in ("channels", "slices", "frames"))
        n = int(ij.get("images", c*z*t))
    except (ValueError, TypeError, OverflowError) as exc:
        raise ValueError("Invalid ImageJ TIFF dimensions") from exc
    if min(c, z, t) < 1 or c*z*t != count or n != count:
        raise ValueError("ImageJ dimensions conflict with TIFF page count")
    if c != 1:
        raise ValueError("Multi-channel TIFF cannot be interpreted as a single SIM9 cycle")
    return z, t


def _filename_hints(path):
    # Explicit indexed manual naming format used in the project; in contrast
    # the old auto-generated wavelength_radius_exposure name contains mask mm,
    # not illumination NA, in its second token.
    name = path.stem
    result = {}
    match = re.match(r"^\d+_(405|488|561|638|647)_2D-SIM_(\d+(?:\.\d+)?)(?:_|$)", name, re.I)
    if not match and re.search(r"(?:^|_)(?:WI|Oil|Sil)(?:_|$)", name, re.I):
        match = re.match(r"^\d+_(405|488|561|638|647)_(\d+(?:\.\d+)?)(?:_|$)", name, re.I)
    if match:
        result["wavelength_nm"] = int(match.group(1))
        result["excitation_na"] = float(match.group(2))
    else:
        match = re.match(r"^(?:\d+_)?(405|488|561|638|647)(?:_|$)", name)
        if match is not None:
            result["wavelength_nm"] = int(match.group(1))
    objective = re.search(r"(\d+(?:\.\d+)?)X-NA(\d+(?:\.\d+)?)-(WI|Oil|Sil)(?:_|$)", name, re.I)
    if objective:
        result.update(magnification=float(objective[1]), numerical_aperture=float(objective[2]),
                      immersion={"wi":"water", "oil":"oil", "sil":"silicone"}[objective[3].lower()])
    return result


def inspect_sim_input(path, order: str = "auto") -> SimInput:
    """Validate page headers and return exactly nine IFD indices per reconstruction.

    Explicit order is required for a foreign unlabelled multi-stack.  A plain
    nine-page legacy file selected by the operator is assumed to be one SIM raw
    cycle, not proof of its illumination or actual phase order.
    """
    if order not in _ORDERS:
        raise ValueError("Unsupported SIM9 page order")
    path = Path(path).expanduser().resolve(strict=True)
    if path.suffix.lower() not in (".tif", ".tiff"):
        raise ValueError("Select a SIM raw TIFF")
    if (re.match(r"^(?:Wiener|Sparse|Recon(?:structed)?)(?:_|$)", path.stem, re.I)
            or re.search(r"_(?:Wiener|Sparse|Recon(?:structed)?)(?:_\d+)?$", path.stem, re.I)):
        raise ValueError("The filename indicates a reconstructed image, not SIM raw frames")
    stat = path.stat()
    with tifffile.TiffFile(path) as tif:
        pages = tif.pages
        count = len(pages)
        if count < 9 or count % 9:
            raise ValueError("SIM9 raw TIFF must contain a complete multiple of nine pages")
        depth = count // 9
        first = pages[0]
        height, width = first.shape if len(first.shape) == 2 else (0, 0)
        if height <= 0 or width <= 0 or len(first.shape) != 2:
            raise ValueError("SIM9 requires monochrome two-dimensional pages")
        for page in pages:
            if (page.shape != (height, width) or np.dtype(page.dtype).kind != "u"
                    or np.dtype(page.dtype).itemsize != 2 or page.samplesperpixel != 1):
                raise ValueError("SIM9 TIFF must have identically sized uint16 grayscale pages")
        if first.tags.get("SubIFDs") is not None:
            raise ValueError("Pyramidal TIFF is not supported as SIM raw input")

        if tif.is_ome:
            raise ValueError("OME TIFF channel/time/phase axes are not qualified for this SIM9 reader")
        ij = tif.imagej_metadata or {}
        ij_dims = _ij_dimensions(ij, count)
        payload = _json_description(first)
        if (any(key in payload for key in ("offline_wiener", "wiener_reconstruction", "reconstruction",
                                               "source_page_groups_zero_based"))
                or payload.get("algorithm") == "sim_wiener_gpu"):
            raise ValueError("TIFF contains reconstruction metadata, not original raw images")
        native_type = _tag_text(first, 65008)
        if native_type is not None and native_type != "0":
            raise ValueError("FINER TIFF is not marked as a raw SIM image")
        marker = _tag_text(first, 65091)
        if marker is not None and marker != f"1-1-9-{depth}-1-1":
            raise ValueError("FINER dimension marker is not a complete 9-phase single-channel stack")
        info = ij.get("Info")
        if isinstance(info, str) and _SENTINEL in info and "\n" + _SENTINEL + "\n" not in info:
            raise ValueError("Malformed SIM9 acquisition metadata marker")
        primary = read_primary_metadata(tif)
        records = []
        selected_group = None
        if primary is not None:
            payload, indices = primary
            records = payload.get("source_page_metadata") or []
            if not isinstance(records, list) or (records and len(records) != count):
                raise ValueError("Invalid SIM9 source page metadata")
            if any(not isinstance(row, dict) for row in records):
                raise ValueError("Invalid SIM9 source page metadata")
            selected_group = payload.get("selected_group_index_0based")
            source_order = payload["source_page_order"]
            physical_order = "phase_then_z"
            layout_source = "validated_sim9_finer_primary_v1"
        elif ("plane_index" in payload or "frame_index" in payload or
              (count > 9 and any("plane_index" in d or "frame_index" in d
                                 for d in (_json_description(p) for p in pages[1:])))):
            if marker is not None or ij_dims is not None:
                raise ValueError("Physical Z metadata conflicts with phase-major markers")
            records = _z_metadata(pages)
            source_order = physical_order = "z_then_acquisition_frame"
            indices = list(range(count))
            layout_source = "per_page_z_frame_indices"
        else:
            optics = _optics_from_payload(payload)
            metadata_order = optics.get("page_order")
            known_time = _grouped_timing(payload, count)
            if metadata_order is not None:
                if metadata_order != "group_then_acquisition_frame":
                    raise ValueError("Unverified physical SIM9 page order metadata")
                if (optics.get("group_count") != depth or optics.get("frames_per_group") != 9
                        or optics.get("z_layers") != 1):
                    raise ValueError("SIM9 optics page count/order is inconsistent")
                known_time = True
            if known_time:
                if marker is not None or (ij_dims and ij_dims != (1, count)):
                    raise ValueError("SIM9 time-group metadata conflicts with Z/phase markers")
                source_order = physical_order = "group_then_acquisition_frame"
                indices = list(range(count))
                layout_source = "verified_time_group_metadata"
            elif depth == 1 and order == "auto":
                if ij_dims is not None and ij_dims != (1, 9):
                    raise AmbiguousSimInputError("Unlabelled nine-page ImageJ Z stack is ambiguous; choose an explicit order")
                source_order = physical_order = "group_then_acquisition_frame"
                indices = list(range(count))
                layout_source = "operator_selected_legacy_nine_pages"
            elif order == "auto":
                raise AmbiguousSimInputError("Ambiguous multi-page SIM TIFF; explicitly select verified acquisition page order")
            else:
                if marker is not None and order != "phase_then_z":
                    raise ValueError("Explicit page order conflicts with FINER phase-major marker")
                if ij_dims:
                    expected_ij_dims = ((depth, 9) if order == "phase_then_z" else
                                        (1, count) if order == "group_then_acquisition_frame" else None)
                    # Flattened ImageJ Z-only stack does not tell us where its
                    # phases are; an operator may explicitly specify z-major.
                    if expected_ij_dims is None:
                        if ij_dims != (count, 1):
                            raise ValueError("Explicit page order conflicts with ImageJ dimensions")
                    elif ij_dims != expected_ij_dims:
                        raise ValueError("Explicit page order conflicts with ImageJ dimensions")
                source_order = "z_then_acquisition_frame" if order == "phase_then_z" else order
                physical_order = order
                indices = ([p*depth + z for z in range(depth) for p in range(9)]
                           if order == "phase_then_z" else list(range(count)))
                layout_source = "operator_confirmed_page_order"
        if order != "auto" and order != physical_order:
            # A nine-page raw group and one-Z acquisitions are byte-order
            # equivalent; verified primary data still preserve its provenance.
            if depth != 1:
                raise ValueError("Explicit order conflicts with verified TIFF acquisition metadata")

        groups = tuple(tuple(indices[i:i+9]) for i in range(0, count, 9))
        axes = "YX" if depth == 1 else ("ZYX" if source_order == "z_then_acquisition_frame" else "TYX")
        optics = _optics_from_payload(payload)
        hint = _filename_hints(path)
        wave = _one_value(
            [_positive(optics.get("excitation_nm")), _positive(payload.get("wavelength_nm")),
             _positive(_tag_text(first, 65005)), _positive(_tag_text(first, 65104))]
            + [_positive(row.get("wavelength_nm")) for row in records], "excitation wavelength")
        if wave is not None and (int(wave) != wave or int(wave) not in _LASERS):
            raise ValueError(f"Unsupported excitation wavelength {wave:g} nm")
        wavelength = int(wave) if wave is not None else hint.get("wavelength_nm")
        wave_source = "TIFF acquisition metadata" if wave is not None else ("filename hint" if wavelength else None)
        px = _positive(optics.get("lateral_pixel_size_um"))
        px = px * 1000 if px is not None else None
        tiff_px = _resolution_nm(first, ij)
        px = _one_value([px, tiff_px], "lateral pixel size", tolerance=1e-4)
        px_source = optics.get("lateral_pixel_size_source") if _positive(optics.get("lateral_pixel_size_um")) else None
        if px is not None and not px_source:
            px_source = "TIFF physical resolution" if tiff_px is not None else "TIFF acquisition metadata"

        metadata = {
            "source_size": stat.st_size, "source_mtime_ns": stat.st_mtime_ns,
            "page_order": physical_order, "source_page_order": source_order,
            "layout_source": layout_source, "sim9_optics": dict(optics),
            "pixel_size_source": px_source, "wavelength_source": wave_source,
            "filename_hints": hint,
        }
        for key in ("magnification", "numerical_aperture", "emission_nm"):
            tag = {"magnification": 65037, "numerical_aperture": 65108, "emission_nm": 65105}[key]
            confirmed = _one_value([_positive(optics.get(key)), _positive(_tag_text(first, tag))], key)
            if confirmed is not None:
                metadata[key] = confirmed
            elif key in hint:
                metadata[key] = hint[key]
        for key in ("objective_id", "immersion"):
            value = optics.get(key) or hint.get(key)
            if value:
                metadata[key] = value
        if not metadata.get("objective_id"):
            profiles = {(60.0, 1.2): "wi_60x", (100.0, 1.35): "sil_100x",
                        (100.0, 1.49): "oil_100x"}
            profile = profiles.get((metadata.get("magnification"), metadata.get("numerical_aperture")))
            if profile is not None:
                metadata["objective_id"] = profile
        if selected_group is not None:
            metadata["source_selected_group_index_0based"] = selected_group
        na = _positive(optics.get("excitation_na"))
        if na is None:
            na = _positive(payload.get("excitation_na"))
        na_source = "TIFF acquisition metadata" if na is not None else None
        if na is None and hint.get("excitation_na"):
            na = _positive(hint["excitation_na"])
            na_source = "filename hint"
        metadata["excitation_na_source"] = na_source
        z_step = None
        if axes == "ZYX":
            z_step = _z_spacing(records)
            nominal = _positive(optics.get("z_step_nominal_um"))
            factor = _unit_nm(ij.get("zUnit", ij.get("unit", "")))
            spacing = _positive(ij.get("spacing"))
            ij_step = spacing * factor / 1000 if spacing and factor else None
            # Cropped/resaved historical stacks with no spacing must not
            # inherit a nominal filename step without known plane continuity.
            if records and z_step is None:
                # A real set of nominal positions that is missing or not
                # regularly spaced cannot establish a regular output lattice.
                z_step = None
            else:
                z_step = _one_value([z_step, nominal if records else None, ij_step], "Z spacing", tolerance=1e-4)

        if path.stat().st_size != stat.st_size or path.stat().st_mtime_ns != stat.st_mtime_ns:
            raise ValueError("Input TIFF changed while inspecting headers")
        return SimInput(path, groups, height, width, axes, metadata, wavelength, px, na, z_step)

