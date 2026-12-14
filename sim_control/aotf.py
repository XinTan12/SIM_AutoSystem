"""Pure AOTF commissioning state and power interpolation; no hardware dependencies."""

from __future__ import annotations

from bisect import bisect_left
from csv import DictReader
from dataclasses import dataclass, field
from math import isfinite
from typing import TextIO

AOTF_WAVELENGTHS = (405, 488, 561, 638)
AOTF_GATE_CHANNELS = dict(zip(AOTF_WAVELENGTHS, (1, 2, 3, 4), strict=True))
AOTF_AO_CHANNEL = "ao0"
AOTF_MAX_VOLTAGE = 5.0


def _finite(value: object, name: str, *, maximum: float | None = None) -> float:
    if type(value) not in (int, float):
        raise ValueError(f"{name} must be a number")
    try:
        result = float(value)
    except OverflowError as exc:
        raise ValueError(f"{name} is outside the allowed range") from exc
    if not isfinite(result) or result < 0 or (maximum is not None and result > maximum):
        limit = "nonnegative" if maximum is None else f"within 0–{maximum:g}"
        raise ValueError(f"{name} must be finite and {limit}")
    return result


def _wave_key(key: object) -> int:
    if type(key) is str and key in tuple(map(str, AOTF_WAVELENGTHS)):
        key = int(key)
    if type(key) is not int or key not in AOTF_WAVELENGTHS:
        raise ValueError(f"Unsupported AOTF wavelength: {key!r}")
    return key


def _wave_dict(raw: object, name: str) -> dict[int, object]:
    if not isinstance(raw, dict):
        raise ValueError(f"aotf.{name} must be an object keyed by wavelength")
    result: dict[int, object] = {}
    for key, value in raw.items():
        nm = _wave_key(key)
        if nm in result:
            raise ValueError(f"Duplicate wavelength in aotf.{name}: {nm}")
        result[nm] = value
    return result


def _zero_presets() -> dict[int, int]:
    return dict.fromkeys(AOTF_WAVELENGTHS, 0)


@dataclass(frozen=True)
class AotfCurve:
    """One measured branch, sorted by power, anchored at a measured zero."""

    points: tuple[tuple[float, float], ...]

    def __post_init__(self) -> None:
        if not isinstance(self.points, (tuple, list)):
            raise ValueError("AOTF curve must contain [voltage, measured power] pairs")
        normalized: list[tuple[float, float]] = []
        for point in self.points:
            if not isinstance(point, (tuple, list)) or len(point) != 2:
                raise ValueError("AOTF curve must contain [voltage, measured power] pairs")
            normalized.append((
                _finite(point[0], "AOTF calibration voltage", maximum=AOTF_MAX_VOLTAGE),
                _finite(point[1], "AOTF first-order measured power"),
            ))
        points = sorted(normalized, key=lambda point: point[1])
        if len(points) < 2 or points[0][1] != 0.0:
            raise ValueError("AOTF curve needs a measured zero and a positive measured safe maximum")
        if any(a[1] >= b[1] for a, b in zip(points, points[1:])):
            raise ValueError("AOTF measured power must be strictly monotonic on the imported branch")
        voltages = [point[0] for point in points]
        steps = list(zip(voltages, voltages[1:]))
        if not (all(a < b for a, b in steps) or all(a > b for a, b in steps)):
            raise ValueError("AOTF voltage must be strictly monotonic on the imported branch")
        object.__setattr__(self, "points", tuple(points))

    def voltage_for(self, percent: float) -> float:
        percent = _finite(percent, "AOTF percent", maximum=100)
        target = self.points[-1][1] * (percent / 100)
        powers = [power for _, power in self.points]
        upper = bisect_left(powers, target)
        if upper == 0 or powers[upper] == target:
            return self.points[upper][0]
        lo_v, lo_p = self.points[upper - 1]
        hi_v, hi_p = self.points[upper]
        return lo_v + (hi_v - lo_v) * ((target - lo_p) / (hi_p - lo_p))


@dataclass
class AotfConfig:
    """Real gate/BLK state is usable only after all four routes are verified.

    A boolean in gate_polarities means the operator confirmed channel, actual
    wavelength and polarity; None or absence means unverified. The BLK off
    voltage is separate from the measured calibration branch. Simulation does
    not use real commissioning fields and cannot set any of them.
    """

    ao_channel: str = AOTF_AO_CHANNEL
    gate_polarities: dict[int, bool | None] = field(default_factory=dict)
    blk_off_voltage: float | None = None
    curves: dict[int, AotfCurve] = field(default_factory=dict)
    live_percent: dict[int, int] = field(default_factory=_zero_presets)
    record_percent: dict[int, int] = field(default_factory=_zero_presets)

    def __post_init__(self) -> None:
        self.gate_polarities = _wave_dict(self.gate_polarities, "gate_polarities")
        self.curves = _wave_dict(self.curves, "curves")
        self.live_percent = _zero_presets() | _wave_dict(self.live_percent, "live_percent")
        self.record_percent = _zero_presets() | _wave_dict(self.record_percent, "record_percent")
        self.validate()

    def validate(self) -> None:
        if self.ao_channel != AOTF_AO_CHANNEL:
            raise ValueError("AOTF must use AO0 for the MPDS BLK input")
        if self.blk_off_voltage is not None:
            _finite(self.blk_off_voltage, "AOTF BLK off voltage", maximum=AOTF_MAX_VOLTAGE)
        for key, polarity in self.gate_polarities.items():
            _wave_key(key)
            if polarity is not None and type(polarity) is not bool:
                raise ValueError("AOTF gate polarity must be true, false or null")
        for key, curve in self.curves.items():
            _wave_key(key)
            if not isinstance(curve, AotfCurve):
                raise ValueError("Invalid AOTF calibration curve")
        for name in ("live_percent", "record_percent"):
            for key, value in getattr(self, name).items():
                _wave_key(key)
                if type(value) is not int or not 0 <= value <= 100:
                    raise ValueError(f"aotf.{name} values must be integers in 0–100")

    def _real_gates_ready(self) -> bool:
        if self.ao_channel != AOTF_AO_CHANNEL or not all(
            type(self.gate_polarities.get(nm)) is bool for nm in AOTF_WAVELENGTHS
        ):
            return False
        try:
            _finite(self.blk_off_voltage, "AOTF BLK off voltage", maximum=AOTF_MAX_VOLTAGE)
        except ValueError:
            return False
        return True

    def available(self, wavelength_nm: int, *, simulation: bool) -> bool:
        if type(wavelength_nm) is not int or wavelength_nm not in AOTF_WAVELENGTHS:
            return False
        return simulation or (
            self._real_gates_ready() and isinstance(self.curves.get(wavelength_nm), AotfCurve)
        )

    def off_voltage(self, *, simulation: bool) -> float:
        if simulation:
            return 0.0
        if not self._real_gates_ready():
            raise ValueError("AOTF output is locked: verify all CH1–4 gates and the BLK off voltage")
        return float(self.blk_off_voltage)

    def active_high(self, wavelength_nm: int, *, simulation: bool) -> bool:
        nm = _wave_key(wavelength_nm)
        if simulation:
            return True
        self.off_voltage(simulation=False)
        return self.gate_polarities[nm]

    def voltage_for(self, wavelength_nm: int, percent: float, *, simulation: bool) -> float:
        if not self.available(wavelength_nm, simulation=simulation):
            raise ValueError(f"AOTF {wavelength_nm} nm output is locked: commissioning/calibration incomplete")
        percent = _finite(percent, "AOTF percent", maximum=100)
        if percent == 0:
            return self.off_voltage(simulation=simulation)
        if simulation:
            return AOTF_MAX_VOLTAGE * (percent / 100)
        return self.curves[wavelength_nm].voltage_for(percent)

    def to_payload(self) -> dict:
        self.validate()
        return {
            "ao_channel": self.ao_channel,
            "gate_channels": {str(nm): channel for nm, channel in AOTF_GATE_CHANNELS.items()},
            "gate_polarities": {str(nm): self.gate_polarities.get(nm) for nm in AOTF_WAVELENGTHS},
            "blk_off_voltage": self.blk_off_voltage,
            "curves": {str(nm): [list(point) for point in curve.points] for nm, curve in sorted(self.curves.items())},
            "live_percent": {str(nm): self.live_percent.get(nm, 0) for nm in AOTF_WAVELENGTHS},
            "record_percent": {str(nm): self.record_percent.get(nm, 0) for nm in AOTF_WAVELENGTHS},
        }

    @classmethod
    def from_payload(cls, raw: object) -> AotfConfig:
        required = {
            "ao_channel", "gate_channels", "gate_polarities", "blk_off_voltage",
            "curves", "live_percent", "record_percent",
        }
        if not isinstance(raw, dict) or raw.keys() != required:
            raise ValueError(f"aotf must contain exactly: {', '.join(sorted(required))}")
        channels = _wave_dict(raw["gate_channels"], "gate_channels")
        if channels != AOTF_GATE_CHANNELS or any(type(value) is not int for value in channels.values()):
            raise ValueError("AOTF gates must map 405/488/561/638 nm to MPDS CH1–4")
        return cls(
            ao_channel=raw["ao_channel"],
            gate_polarities=_wave_dict(raw["gate_polarities"], "gate_polarities"),
            blk_off_voltage=raw["blk_off_voltage"],
            curves={nm: AotfCurve(points) for nm, points in _wave_dict(raw["curves"], "curves").items()},
            live_percent=_wave_dict(raw["live_percent"], "live_percent"),
            record_percent=_wave_dict(raw["record_percent"], "record_percent"),
        )


CSV_FIELDS = ("wavelength_nm", "ao0_voltage_v", "first_order_power_mw")


def read_aotf_csv(source: TextIO) -> dict[int, AotfCurve]:
    """Import one explicitly selected monotonic safe branch per supplied wavelength."""
    reader = DictReader(source, strict=True)
    if reader.fieldnames is None or tuple(reader.fieldnames) != CSV_FIELDS:
        raise ValueError(f"AOTF CSV header must be: {','.join(CSV_FIELDS)}")
    measurements: dict[int, list[tuple[float, float]]] = {}
    for row in reader:
        try:
            if None in row or any(row[name] is None for name in CSV_FIELDS):
                raise ValueError("wrong number of columns")
            nm = _wave_key(row["wavelength_nm"].strip())
            voltage = _finite(float(row["ao0_voltage_v"]), "AO0 voltage", maximum=AOTF_MAX_VOLTAGE)
            power = _finite(float(row["first_order_power_mw"]), "first-order power")
            measurements.setdefault(nm, []).append((voltage, power))
        except ValueError as exc:
            raise ValueError(f"AOTF CSV line {reader.line_num}: {exc}") from exc
    if not measurements:
        raise ValueError("AOTF CSV has no measurements")
    curves: dict[int, AotfCurve] = {}
    for nm, points in measurements.items():
        try:
            curves[nm] = AotfCurve(points)
        except ValueError as exc:
            raise ValueError(f"AOTF {nm} nm: {exc}") from exc
    return curves
