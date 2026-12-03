"""Resolve the physical mask radius from the currently loaded SLM repertoire."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Iterable

from .errors import HardwareError
from .models import normalize_mask_radius_mm


_REPERTOIRE_RADIUS = re.compile(
    r"^2d_(?P<radius>\d+(?:\.\d+)?)(?=$|_|\.repz11$|\.rep$|\.zip$)", re.IGNORECASE
)
_PROJECT_RUNNING_ORDER = re.compile(
    r"^\d+_(?P<radius>\d+(?:\.\d+)?)_2d_"
    r"(?:\d+ms(?:_ang0)?|zscan3p_\d+ms|imm_(?:f[1-9]|3dir))$"
)


@dataclass(frozen=True)
class SlmRepertoireProfile:
    repertoire_name: str
    running_orders: tuple[tuple[int, str], ...]
    mask_radius_mm: float
    source: str


def identify_slm_repertoire(
    repertoire_name: str,
    running_orders: Iterable[tuple[int, str]],
) -> SlmRepertoireProfile:
    """Require one supported radius shared by the package and project RO names."""
    name = str(repertoire_name).strip()
    orders = tuple((int(index), str(ro_name)) for index, ro_name in running_orders)
    if len({index for index, _ in orders}) != len(orders):
        raise HardwareError("SLM Running Order indices are duplicated. Refresh SLM.")
    package_match = _REPERTOIRE_RADIUS.match(name.replace("\\", "/").rsplit("/", 1)[-1])
    package_radius = None
    if package_match is not None:
        try:
            package_radius = normalize_mask_radius_mm(package_match.group("radius"))
        except ValueError as exc:
            raise HardwareError(f"Unsupported mask radius in SLM repertoire '{name}'. Refresh SLM.") from exc
    radii: set[float] = set()
    for _index, ro_name in orders:
        match = _PROJECT_RUNNING_ORDER.fullmatch(ro_name)
        if match is None:
            continue
        try:
            radii.add(normalize_mask_radius_mm(match.group("radius")))
        except ValueError as exc:
            raise HardwareError(f"Unsupported mask radius in SLM Running Order '{ro_name}'. Refresh SLM.") from exc
    if len(radii) != 1:
        reason = "multiple mask radii" if radii else "no supported project Running Orders"
        raise HardwareError(f"SLM repertoire contains {reason}. Refresh SLM after loading a single-radius package.")
    radius = next(iter(radii))
    if package_radius is not None and package_radius != radius:
        raise HardwareError("SLM repertoire name and Running Orders disagree about mask radius. Refresh SLM.")
    return SlmRepertoireProfile(name, orders, radius, "repertoire_name" if package_radius is not None else "running_orders")


def read_slm_repertoire(slm: Any) -> SlmRepertoireProfile:
    """Read fresh names without selecting or activating any Running Order."""
    if not slm.is_connected():
        raise HardwareError("Connect SLM and Refresh its patterns before acquisition.")
    name = slm.read_repertoire_name()
    orders = slm.list_running_orders()
    if slm.read_repertoire_name() != name:
        raise HardwareError("SLM repertoire changed while reading patterns. Refresh SLM.")
    return identify_slm_repertoire(name, orders)


def validate_slm_repertoire(slm: Any, expected: SlmRepertoireProfile) -> SlmRepertoireProfile:
    """Reject a stale connection snapshot before any capture or illumination."""
    if not isinstance(expected, SlmRepertoireProfile):
        raise HardwareError("SLM patterns have not been identified. Connect SLM or click Refresh.")
    current = read_slm_repertoire(slm)
    if current != expected:
        raise HardwareError("SLM patterns changed after identification. Click Refresh before acquisition.")
    return current


def verify_running_order_selection(result: Any, index: int, name: str) -> None:
    """Check the adapter's actual identity before using a formal or Z-scan RO."""
    if not isinstance(result, dict):
        return
    prepared = result.get("pattern_result")
    metadata = getattr(prepared, "metadata", {})
    for actual in (result, metadata):
        selected_name = actual.get("running_order_name")
        selected_index = actual.get("running_order_index")
        if selected_name and str(selected_name) != name:
            raise HardwareError(f"Selected Running Order changed from '{name}' to '{selected_name}'. Click Refresh.")
        if selected_index is not None and int(selected_index) != int(index):
            raise HardwareError("Selected Running Order index changed. Click Refresh.")
    if result.get("activation_type") in (1, "1"):
        raise HardwareError("Formal SIM Running Order uses ACT_IMMEDIATE. Recompile and reload SLM patterns.")
