"""Truthful, JSON-safe optional optical metadata for raw SIM9 TIFFs."""

from math import isfinite


def positive_finite(value):
    """Reject booleans, bad values and measurements unavailable at acquisition."""
    if type(value) in (int, float):
        try:
            if isfinite(value) and value > 0:
                return value
        except OverflowError:
            pass
    return None


def sanitized_sim9_optics(optics):
    """Validate only documented metadata keys without affecting raw save."""
    identity = ("objective_id", "immersion", "mode", "lateral_pixel_size_source",
                "lateral_pixel_size_confirmed_utc")
    numeric = ("emission_nm", "magnification", "numerical_aperture", "lateral_pixel_size_um")
    return {
        **({"finer_export_enabled": optics["finer_export_enabled"] is True}
           if "finer_export_enabled" in optics else {}),
        **{key: optics[key].strip() if isinstance(optics[key], str) and optics[key].strip() else None
           for key in identity if key in optics},
        **{key: positive_finite(optics[key]) for key in numeric if key in optics},
    }
