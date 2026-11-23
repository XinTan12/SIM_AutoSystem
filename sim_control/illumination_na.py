"""Illumination numerical-aperture calculation for SIM Running Orders."""

from __future__ import annotations

import math
import re

from .models import (
    DEFAULT_SIM_OBJECTIVE_ID, SIM_OBJECTIVES, ReconstructionConfig, normalize_mask_radius_mm,
)

_RUNNING_ORDER_MASK_RADIUS = re.compile(r"^\d+_(\d+(?:\.\d+)?)_")

# Huairou first-floor SIM, r_mask求 worksheet (rows 8, 42 and 77).
_ACTUAL_ILLUMINATION_TUBE_LENS_FOCAL_LENGTH_MM = 300.0  # J
_ILLUMINATION_SIDE_LENS_FOCAL_LENGTH_MM = 200.0  # L


def illumination_na_from_running_order_name(
    running_order_name: str | None,
    objective_id: str = DEFAULT_SIM_OBJECTIVE_ID,
) -> float | None:
    """Calculate ``NAill`` from the mask-hole-circle radius encoded in an R11 name.

    The second Running Order token is the mask-hole-circle radius in mm, such as
    ``1.75`` in ``488_1.75_2d_10ms``. The confirmed worksheet formula is
    ``NAill = A * J / (L * (I / G))``, where ``A`` is that radius.
    Wavelength is intentionally not part of this formula.

    Invalid, missing, non-finite or legacy diameter (3.5 mm) names return ``None``
    so callers can preserve image saving and represent the unavailable value
    in the filename.
    """
    if not running_order_name:
        return None

    match = _RUNNING_ORDER_MASK_RADIUS.match(str(running_order_name).strip())
    if match is None:
        return None

    try:
        mask_radius_mm = float(match.group(1))
    except (TypeError, ValueError):
        return None
    return illumination_na_from_radius(mask_radius_mm, objective_id)


def illumination_na_from_radius(
    mask_radius_mm: float, objective_id: str = DEFAULT_SIM_OBJECTIVE_ID,
) -> float | None:
    """Evaluate the worksheet's Q column for a mask radius in millimetres."""
    objective = SIM_OBJECTIVES.get(objective_id)
    if (
        objective is None or not math.isfinite(mask_radius_mm)
        or mask_radius_mm <= 0 or mask_radius_mm == 3.5
    ):
        return None

    illumination_na = (
        mask_radius_mm * _ACTUAL_ILLUMINATION_TUBE_LENS_FOCAL_LENGTH_MM
        / (
            _ILLUMINATION_SIDE_LENS_FOCAL_LENGTH_MM
            * (objective.design_tube_lens_mm / objective.magnification)
        )
    )
    return illumination_na if math.isfinite(illumination_na) and illumination_na > 0 else None


def mask_radius_from_running_order_name(running_order_name: str | None) -> float | None:
    """Read a supported radius from actual RO identity, without diameter fallback."""
    match = _RUNNING_ORDER_MASK_RADIUS.match(str(running_order_name or "").strip())
    if match is None:
        return None
    try:
        return normalize_mask_radius_mm(match.group(1))
    except ValueError:
        return None


def effective_reconstruction_config(
    config: ReconstructionConfig,
    mask_radius_mm: float,
) -> ReconstructionConfig:
    """Use a radius-specific estimation snapshot for every F180 repertoire."""
    radius = normalize_mask_radius_mm(mask_radius_mm)
    effective = config.snapshot()
    effective.use_saved_params = False
    illumination_na = illumination_na_from_radius(radius, effective.objective_id)
    if illumination_na is None:
        raise ValueError(f"Unknown SIM objective: {effective.objective_id!r}")
    effective.excitation_na = illumination_na
    return effective
