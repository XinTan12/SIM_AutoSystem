"""Readback gate between a synchronous Z move and the first camera exposure.

This module never moves the stage. Formal acquisition and Test Z-Scan share
timed readback helpers with their respective single-read policies. The legacy
continuous-window gate remains available for compatibility. These configurable
software criteria are not a guarantee
that the specimen or optical focus is physically stable between samples.

Cancellation and timeout are checked between synchronous calls. Neither this
gate nor its timeout can interrupt a blocked move or a blocked SDK readback;
a readback that returns after the deadline cannot produce a successful result.
"""

from __future__ import annotations

import math
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from numbers import Real
from typing import Any, Literal

from .errors import HardwareError


# A fixed numerical allowance in micrometres; never scale with absolute Z.
_POSITION_EPSILON_UM = 1e-12


@dataclass(frozen=True)
class ZStabilitySettings:
    """Initial experimental thresholds; callers may persist calibrated values."""

    position_tolerance_um: float = 0.01
    stability_band_um: float = 0.02
    stable_duration_ms: float = 10.0
    poll_interval_ms: float = 1.0
    timeout_ms: float = 2000.0


def test_z_stability_settings() -> ZStabilitySettings:
    """Legacy v2 position-test policy, retained for report compatibility."""
    return ZStabilitySettings(0.01, 0.02, 10.0, 1.0, 2000.0)


@dataclass(frozen=True)
class ZPositionCheckSettings:
    """Fixed Test Z-Scan policy, independent of acquisition configuration."""

    mode: str = "single_read_after_return"
    position_tolerance_um: float = 0.01
    first_query_delay_ms: float = 0.0
    poll_interval_ms: float = 1.0
    timeout_ms: float = 2000.0
    timeout_action: str = "stop"
    observation_enabled: bool = False


@dataclass(frozen=True)
class ZAcquisitionPositionSettings:
    """Single-read gates and sampling cadence for image acquisition."""

    position_tolerance_um: float = 0.01
    poll_interval_ms: float = 1.0
    timeout_ms: float = 2000.0


def validate_z_acquisition_position_settings(settings: ZAcquisitionPositionSettings) -> None:
    if not isinstance(settings, ZAcquisitionPositionSettings):
        raise ValueError("z_scan.acquisition_position_check must contain ZAcquisitionPositionSettings.")
    values = {name: _finite_number(value, name) for name, value in asdict(settings).items()}
    if values["position_tolerance_um"] < 0.0:
        raise ValueError("position_tolerance_um must be >= 0.")
    if values["poll_interval_ms"] <= 0.0 or values["timeout_ms"] <= 0.0:
        raise ValueError("poll_interval_ms and timeout_ms must be > 0.")
    if values["poll_interval_ms"] > values["timeout_ms"]:
        raise ValueError("poll_interval_ms must be <= timeout_ms.")


def test_z_position_check_settings() -> ZPositionCheckSettings:
    return ZPositionCheckSettings()


@dataclass(frozen=True)
class ZPositionCheckResult:
    """One post-return position check, including attempted and failed queries."""

    status: str
    target_z_um: float
    final_z_um: float | None
    started_monotonic_s: float | None
    finished_monotonic_s: float
    elapsed_ms: float | None
    settings: ZPositionCheckSettings
    first_query_started_monotonic_s: float | None
    first_query_finished_monotonic_s: float | None
    first_query_delay_ms: float | None
    query_count: int
    passed_query_index: int | None
    passed_error_nm: float | None
    samples: tuple[dict[str, Any], ...]

    def as_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["samples"] = list(payload["samples"])
        return payload


def z_clock_metadata(clock: Callable[[], float] = time.perf_counter) -> dict[str, Any]:
    if clock is not time.perf_counter:
        return {"name": "injected", "implementation": None, "resolution_ms": None}
    info = time.get_clock_info("perf_counter")
    return {
        "name": "perf_counter", "implementation": info.implementation,
        "resolution_ms": info.resolution * 1000.0,
        "monotonic": info.monotonic, "adjustable": info.adjustable,
    }


def _finite_number(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, Real):
        raise ValueError(f"{name} must be a finite number; got {value!r}.")
    try:
        converted = float(value)
    except (OverflowError, TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a finite number; got {value!r}.") from exc
    if not math.isfinite(converted):
        raise ValueError(f"{name} must be a finite number; got {value!r}.")
    return converted


def validate_z_stability_settings(settings: ZStabilitySettings) -> None:
    """Reject invalid settings before any readback or motion is attempted.

    A zero stable duration selects a single valid, in-tolerance reading. Zero
    position tolerance or band means exact readback equality, not a bypass.
    """

    if not isinstance(settings, ZStabilitySettings):
        raise ValueError("z_scan.stability must contain ZStabilitySettings.")
    values = {name: _finite_number(value, name) for name, value in asdict(settings).items()}
    for name, value in values.items():
        if value < 0.0:
            raise ValueError(f"{name} must be >= 0.")
    if values["poll_interval_ms"] <= 0.0:
        raise ValueError("poll_interval_ms must be > 0.")
    if values["timeout_ms"] <= 0.0:
        raise ValueError("timeout_ms must be > 0.")
    if values["timeout_ms"] < values["stable_duration_ms"]:
        raise ValueError("timeout_ms must be >= stable_duration_ms.")
    if values["poll_interval_ms"] > values["timeout_ms"]:
        raise ValueError("poll_interval_ms must be <= timeout_ms.")


@dataclass(frozen=True)
class ZStabilitySample:
    monotonic_s: float
    elapsed_ms: float
    position_um: float | None
    error: str | None = None
    read_started_monotonic_s: float | None = None
    read_finished_monotonic_s: float | None = None
    read_duration_ms: float | None = None
    actual_interval_ms: float | None = None
    position_error_um: float | None = None
    within_tolerance: bool | None = None
    position_dev: int | None = None


ZStabilityStatus = Literal["stable", "timeout", "cancelled", "readback_failed", "invalid_readback", "check_failed"]


@dataclass(frozen=True)
class ZStabilityResult:
    status: ZStabilityStatus
    target_z_um: float
    final_z_um: float | None
    started_monotonic_s: float
    finished_monotonic_s: float
    elapsed_ms: float
    stable_for_ms: float
    samples: tuple[ZStabilitySample, ...]
    settings: ZStabilitySettings

    @property
    def required_samples(self) -> int:
        return required_stable_samples(self.settings)

    def as_dict(self) -> dict[str, Any]:
        """JSON-safe trace, including failed reads without NaN/Infinity values."""

        payload = asdict(self)
        payload["samples"] = [asdict(sample) for sample in self.samples]
        payload["required_samples"] = self.required_samples
        return payload


def required_stable_samples(settings: ZStabilitySettings) -> int:
    """Require both elapsed stable time and enough actual, distinct queries."""
    return max(1, math.ceil(settings.stable_duration_ms / settings.poll_interval_ms - 1e-12) + 1)


class ZStabilityWindow:
    """Pure, incremental sampled-position window for the formal stability gate.

    A matured window remains valid until a later read breaks it. The owner must
    enforce motion completion, deadlines and whether the latest query is fresh.
    """

    def __init__(self, target_z_um: float, settings: ZStabilitySettings) -> None:
        validate_z_stability_settings(settings)
        self.target_z_um = _finite_number(target_z_um, "target_z_um")
        self.settings = settings
        self.started_s: float | None = None
        self.finished_s: float | None = None
        self.criteria_met_s: float | None = None
        self.sample_count = 0
        self.minimum_um = self.maximum_um = 0.0

    @property
    def stable_for_ms(self) -> float:
        if self.started_s is None or self.finished_s is None:
            return 0.0
        return (self.finished_s - self.started_s) * 1000.0

    @property
    def qualified(self) -> bool:
        return self.criteria_met_s is not None

    def feed(self, sample: ZStabilitySample) -> bool:
        position = sample.position_um
        tolerance = self.settings.position_tolerance_um
        epsilon = _POSITION_EPSILON_UM if tolerance > 0.0 else 0.0
        if (
            position is None or sample.error is not None
            or not self.target_z_um - tolerance - epsilon <= position <= self.target_z_um + tolerance + epsilon
        ):
            self.started_s = self.finished_s = self.criteria_met_s = None
            self.sample_count = 0
            return False
        band = self.settings.stability_band_um
        band_epsilon = _POSITION_EPSILON_UM if band > 0.0 else 0.0
        next_min = min(self.minimum_um, position)
        next_max = max(self.maximum_um, position)
        if self.started_s is None or next_max > next_min + band + band_epsilon:
            self.started_s = sample.monotonic_s
            self.minimum_um = self.maximum_um = position
            self.sample_count = 1
            self.criteria_met_s = None
        else:
            self.minimum_um, self.maximum_um = next_min, next_max
            self.sample_count += 1
        self.finished_s = sample.monotonic_s
        if (
            self.criteria_met_s is None
            and self.sample_count >= required_stable_samples(self.settings)
            and self.finished_s >= self.started_s + self.settings.stable_duration_ms / 1000.0
        ):
            self.criteria_met_s = self.finished_s
        return self.qualified


def next_z_sample_time(read_started_s: float, now_s: float, poll_interval_s: float) -> float:
    """Schedule from query start, skipping elapsed slots without catch-up bursts."""
    next_due = read_started_s + poll_interval_s
    if next_due < now_s:
        missed = math.ceil((now_s - next_due) / poll_interval_s)
        next_due += missed * poll_interval_s
    return max(next_due, now_s)


def read_z_sample(
    stage_adapter: Any,
    target_z_um: float,
    *,
    started_s: float,
    previous_read_started_s: float | None,
    position_tolerance_um: float,
    clock: Callable[[], float],
    read_position: Callable[[], dict[str, Any]] | None = None,
) -> tuple[ZStabilitySample, ZStabilityStatus | None, Exception | None]:
    """Read once and retain timing and JSON-safe diagnostics even on SDK errors.

    Shared by the exposure gate and the fixed observation window. ``monotonic_s``
    remains the query-return time for compatibility with previously saved traces.
    """
    read_started = clock()
    failure: ZStabilityStatus | None = None
    error: Exception | None = None
    position: float | None = None
    position_dev: int | None = None
    try:
        if read_position is None:
            raw_position = stage_adapter.get_position_um()
        else:
            reading = read_position()
            raw_position = reading["position_um"]
            raw_dev = reading.get("position_dev")
            if raw_dev is not None and (isinstance(raw_dev, bool) or not isinstance(raw_dev, int)):
                raise ValueError("Z raw device readback must be an integer or None.")
            position_dev = raw_dev
    except Exception as exc:
        failure, error = "readback_failed", exc
    finally:
        finished = clock()
    if failure is None:
        try:
            position = _finite_number(raw_position, "Z readback")
        except ValueError as exc:
            failure, error = "invalid_readback", exc
    offset = position - target_z_um if position is not None else None
    if offset is not None and not math.isfinite(offset):
        offset = None
    epsilon = _POSITION_EPSILON_UM if position_tolerance_um > 0.0 else 0.0
    within = (
        target_z_um - position_tolerance_um - epsilon <= position <= target_z_um + position_tolerance_um + epsilon
        if position is not None else None
    )
    return ZStabilitySample(
        monotonic_s=finished,
        elapsed_ms=(finished - started_s) * 1000.0,
        position_um=position,
        error=str(error) if error is not None else None,
        read_started_monotonic_s=read_started,
        read_finished_monotonic_s=finished,
        read_duration_ms=(finished - read_started) * 1000.0,
        actual_interval_ms=(read_started - previous_read_started_s) * 1000.0
        if previous_read_started_s is not None else None,
        position_error_um=offset,
        within_tolerance=within,
        position_dev=position_dev,
    ), failure, error


class ZStabilityError(HardwareError):
    """The stage did not meet the gate; callers must not begin exposure."""

    def __init__(self, message: str, result: ZStabilityResult) -> None:
        super().__init__(message)
        self.result = result


class ZStabilityCancelled(RuntimeError):
    """Cancelled gate; the acquisition layer maps this to its own cancellation."""

    def __init__(self, message: str, result: ZStabilityResult) -> None:
        super().__init__(message)
        self.result = result


def wait_for_z_stable(
    stage_adapter: Any,
    target_z_um: float,
    *,
    position_tolerance_um: float = 0.01,
    stability_band_um: float = 0.02,
    stable_duration_ms: float = 10.0,
    poll_interval_ms: float = 1.0,
    timeout_ms: float = 2000.0,
    stop_event: Any | None = None,
    on_sample: Callable[[ZStabilitySample], None] | None = None,
    check_health: Callable[[], None] | None = None,
    clock: Callable[[], float] = time.perf_counter,
    sleep: Callable[[float], None] = time.sleep,
) -> ZStabilityResult:
    """Wait for sampled Z to stay near target with bounded peak-to-peak motion.

    Every reading in an accepted interval must be within the target tolerance,
    and the maximum minus minimum of the whole interval must fit the band.
    An out-of-tolerance read clears the interval. Excessive variation starts a
    fresh interval at the latest sample, conservatively requiring another full
    duration and ``ceil(duration / poll_interval) + 1`` actual good readings.
    ``stable_duration_ms=0`` still requires a valid in-tolerance read.

    ``clock`` must be monotonic and ``sleep`` accepts seconds; injecting both
    supports deterministic tests. The measured duration starts on entry, after
    the caller's synchronous move, and includes readback latency. Polling may be
    delayed by the OS or SDK; this is not a real-time or optical stability claim.
    """

    settings = ZStabilitySettings(
        position_tolerance_um=position_tolerance_um,
        stability_band_um=stability_band_um,
        stable_duration_ms=stable_duration_ms,
        poll_interval_ms=poll_interval_ms,
        timeout_ms=timeout_ms,
    )
    validate_z_stability_settings(settings)
    settings = ZStabilitySettings(**{name: float(value) for name, value in asdict(settings).items()})
    target = _finite_number(target_z_um, "target_z_um")
    started = clock()
    deadline = started + settings.timeout_ms / 1000.0
    samples: list[ZStabilitySample] = []
    window = ZStabilityWindow(target, settings)

    def result(status: ZStabilityStatus, finished: float) -> ZStabilityResult:
        return ZStabilityResult(
            status=status,
            target_z_um=target,
            final_z_um=samples[-1].position_um if samples else None,
            started_monotonic_s=started,
            finished_monotonic_s=finished,
            elapsed_ms=(finished - started) * 1000.0,
            stable_for_ms=window.stable_for_ms,
            samples=tuple(samples),
            settings=settings,
        )

    def check_cancelled(now: float) -> None:
        if stop_event is not None and stop_event.is_set():
            raise ZStabilityCancelled("Z stability wait cancelled.", result("cancelled", now))

    def timeout_error(now: float) -> ZStabilityError:
        return ZStabilityError(
            f"Z did not meet stability criteria within {settings.timeout_ms:g} ms "
            f"at target {target:.6f} um.",
            result("timeout", now),
        )

    while True:
        now = clock()
        check_cancelled(now)
        if now > deadline:
            raise timeout_error(now)

        try:
            if check_health is not None:
                check_health()
        except Exception as exc:
            raise ZStabilityError(str(exc), result("check_failed", clock())) from exc
        now = clock()
        check_cancelled(now)
        if now > deadline:
            raise timeout_error(now)
        sample, failure, read_error = read_z_sample(
            stage_adapter, target, started_s=started,
            previous_read_started_s=samples[-1].read_started_monotonic_s if samples else None,
            position_tolerance_um=settings.position_tolerance_um, clock=clock,
        )
        samples.append(sample)
        now = sample.monotonic_s
        if failure is not None:
            raise ZStabilityError(f"Z readback failed: {read_error}", result(failure, now)) from read_error
        position = sample.position_um
        assert position is not None
        try:
            if on_sample is not None:
                on_sample(sample)
        except Exception as exc:
            raise ZStabilityError(str(exc), result("check_failed", clock())) from exc
        check_cancelled(clock())

        window.feed(sample)

        # Slow synchronous readback is not interruptible, but must never turn
        # an expired deadline into permission to expose after it returns.
        if clock() > deadline:
            raise timeout_error(clock())
        if window.qualified:
            return result("stable", clock())
        if now >= deadline:
            raise timeout_error(now)
        next_due = next_z_sample_time(float(sample.read_started_monotonic_s), clock(), settings.poll_interval_ms / 1000.0)
        sleep(max(0.0, min(next_due, deadline) - clock()))


__all__ = [
    "ZPositionCheckResult",
    "ZPositionCheckSettings",
    "ZStabilityCancelled",
    "ZStabilityError",
    "ZStabilityResult",
    "ZStabilitySample",
    "ZStabilitySettings",
    "ZStabilityWindow",
    "next_z_sample_time",
    "read_z_sample",
    "required_stable_samples",
    "test_z_position_check_settings",
    "test_z_stability_settings",
    "validate_z_stability_settings",
    "wait_for_z_stable",
    "z_clock_metadata",
]
