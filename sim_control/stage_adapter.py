"""Z stage adapter boundary for Nikon Ti2 ZDrive integration."""

from __future__ import annotations

import importlib.util
import math
import sys
import threading
from copy import deepcopy
from numbers import Integral
from pathlib import Path
from typing import Any, Protocol, runtime_checkable


@runtime_checkable
class ZStageAdapter(Protocol):
    def connect(self) -> dict[str, Any]: ...

    def disconnect(self) -> None: ...

    def get_position_um(self) -> float: ...

    def move_z_um(self, target_um: float) -> None: ...

    def get_z_ranges_um(self) -> tuple[float, float]: ...


@runtime_checkable
class ZStabilityTestSession(Protocol):
    """Exclusive test capability; does not expand the ordinary stage protocol."""

    @property
    def is_connected(self) -> bool: ...

    @property
    def metadata(self) -> dict[str, Any]: ...

    @property
    def last_move_timing(self) -> dict[str, Any]: ...

    def __enter__(self) -> ZStabilityTestSession: ...

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None: ...

    def get_position_um(self) -> float: ...

    def get_z_ranges_um(self) -> tuple[float, float]: ...

    def prepare_targets_um(self, targets: list[float]) -> None: ...

    def read_position_sample(self) -> dict[str, Any]: ...

    def move_z_um(self, target_um: float) -> None: ...


class SimulatedZStageAdapter:
    """In-memory Z stage for GUI and acquisition simulation."""

    def __init__(self, start_um: float = 0.0, min_um: float = -100.0, max_um: float = 100.0) -> None:
        self._position_um = float(start_um)
        self._min_um = float(min_um)
        self._max_um = float(max_um)
        self._sdk_lock = threading.RLock()
        self._test_session: _ZStabilitySessionBase | None = None
        self.latest_position_um: float | None = self._position_um
        self.is_connected = False

    def connect(self) -> dict[str, Any]:
        with self._sdk_lock:
            self._ensure_no_test_session()
            self.is_connected = True
            return {"mode": "simulated", "position_um": self.get_position_um(), "range_um": self.get_z_ranges_um()}

    def disconnect(self) -> None:
        with self._sdk_lock:
            self._ensure_no_test_session()
            self.is_connected = False
            self.latest_position_um = None

    def get_position_um(self) -> float:
        with self._sdk_lock:
            self._ensure_no_test_session()
            position = float(self._position_um)
            if not math.isfinite(position):
                raise RuntimeError("Simulated Z stage returned an invalid position readback.")
            self.latest_position_um = position
            return position

    def move_z_um(self, target_um: float) -> None:
        with self._sdk_lock:
            self._ensure_no_test_session()
            target = float(target_um)
            if not self._min_um <= target <= self._max_um:
                raise ValueError(f"Z target {target:.3f} um is outside range {self._min_um:.3f}..{self._max_um:.3f} um.")
            self._position_um = target

    def get_z_ranges_um(self) -> tuple[float, float]:
        with self._sdk_lock:
            self._ensure_no_test_session()
            return self._min_um, self._max_um

    def _ensure_no_test_session(self) -> None:
        if self._test_session is not None:
            raise RuntimeError("Z stage is owned by an active stability test session.")

    def z_stability_test_session(self) -> ZStabilityTestSession:
        return _SimulatedZStabilitySession(self)

    @property
    def position_session_active(self) -> bool:
        return self._test_session is not None

    def z_acquisition_session(self) -> ZStabilityTestSession:
        return _SimulatedZStabilitySession(self, acquisition=True)


class Ti2ZStageAdapter:
    """Lazy wrapper around ``z-scan/ti2_sdk.py::Ti2Stage``.

    普通 SDK 调用经 ``_sdk_lock`` 串行化。测试 session 独占该生命周期锁，
    只放行厂商明确支持的一个 DataGet 与一个 DataSet 并发，其余调用不进入
    并发区。``connect`` 会重入调用读数和范围接口，因此使用 ``RLock``。
    """

    def __init__(
        self,
        dll_path: str | Path | None = None,
        sdk_module_path: str | Path | None = None,
        device_index: int = 0,
    ) -> None:
        self.dll_path = Path(dll_path) if dll_path else None
        self.sdk_module_path = Path(sdk_module_path) if sdk_module_path else (
            Path(__file__).resolve().parent.parent / "z-scan" / "ti2_sdk.py"
        )
        self.device_index = int(device_index)
        self._stage: Any | None = None
        self._sdk_lock = threading.RLock()
        self._test_session: _ZStabilitySessionBase | None = None
        self.latest_position_um: float | None = None
        self.is_connected = False

    def connect(self) -> dict[str, Any]:
        with self._sdk_lock:
            self._ensure_no_test_session()
            if self._stage is None:
                module = self._load_ti2_module()
                self._stage = module.Ti2Stage(self.dll_path)
            if not self.is_connected:
                self._stage.open(device_index=self.device_index)
                self.is_connected = True
            return {"mode": "ti2", "position_um": self.get_position_um(), "range_um": self.get_z_ranges_um()}

    def disconnect(self) -> None:
        with self._sdk_lock:
            self._ensure_no_test_session()
            self.latest_position_um = None
            try:
                if self._stage is not None:
                    self._stage.close()
            finally:
                self.is_connected = False

    def get_position_um(self) -> float:
        with self._sdk_lock:
            self._ensure_no_test_session()
            self._ensure_connected()
            position = float(self._stage.read_z_position_um())
            if not math.isfinite(position):
                raise RuntimeError("Ti2 SDK returned an invalid Z position readback.")
            self.latest_position_um = position
            return position

    def move_z_um(self, target_um: float) -> None:
        with self._sdk_lock:
            self._ensure_no_test_session()
            self._ensure_connected()
            result = self._stage.move_z_um(float(target_um))
            retcode = getattr(result, "retcode", 0)
        if retcode != 0:
            raise RuntimeError(f"Ti2 ZDrive move_z_um failed with retcode {retcode}.")

    def get_z_ranges_um(self) -> tuple[float, float]:
        with self._sdk_lock:
            self._ensure_no_test_session()
            self._ensure_connected()
            ranges = self._stage.get_z_ranges_um()
        return _range_bounds(ranges)

    def _ensure_no_test_session(self) -> None:
        if self._test_session is not None:
            raise RuntimeError("Z stage is owned by an active stability test session.")

    def z_stability_test_session(self) -> ZStabilityTestSession:
        return _Ti2ZStabilitySession(self)

    @property
    def position_session_active(self) -> bool:
        return self._test_session is not None

    def z_acquisition_session(self) -> ZStabilityTestSession:
        return _Ti2ZStabilitySession(self, acquisition=True)

    def _ensure_connected(self) -> None:
        if self._stage is None or not self.is_connected:
            raise RuntimeError("Z stage is not connected.")

    def _load_ti2_module(self) -> Any:
        module_path = self.sdk_module_path
        if not module_path.exists():
            raise RuntimeError(f"Ti2 SDK wrapper not found: {module_path}")
        spec = importlib.util.spec_from_file_location("sim_control_ti2_sdk", module_path)
        if spec is None or spec.loader is None:
            raise RuntimeError(f"Cannot load Ti2 SDK wrapper: {module_path}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        return module


def _range_bounds(ranges: dict[str, Any]) -> tuple[float, float]:
    selected = ranges.get("physical") or ranges.get("logical")
    if selected is None:
        raise RuntimeError("Ti2 SDK did not return a ZDrive range.")
    lower = getattr(selected, "lower_um", getattr(selected, "min_um", None))
    upper = getattr(selected, "upper_um", getattr(selected, "max_um", None))
    if lower is None or upper is None:
        raise RuntimeError(f"Ti2 SDK returned an unsupported ZDrive range object: {selected!r}")
    return float(lower), float(upper)


class _ZStabilitySessionBase:
    """Hold lifecycle ownership until the final in-flight SDK call finishes.

    The context owner issues synchronous moves. One reader may run concurrently;
    it never acquires the lifecycle RLock owned by the context thread. Condition
    state rejects overlapping readers, moves, preparation, and expired handles.
    """

    def __init__(self, adapter: Any, *, acquisition: bool = False) -> None:
        self._adapter = adapter
        self._acquisition = acquisition
        self._state = threading.Condition()
        self._entered = False
        self._active = False
        self._closing = False
        self._owner: int | None = None
        self._read_active = False
        self._move_active = False
        self._preparing = False
        self._motion_started = False
        self._targets: dict[float, Any] = {}
        self._ranges = (float("nan"), float("nan"))
        self._metadata: dict[str, Any] = {}
        self._last_move_timing: dict[str, Any] = {}

    @property
    def metadata(self) -> dict[str, Any]:
        return deepcopy(self._metadata)

    @property
    def is_connected(self) -> bool:
        with self._state:
            return self._active and not self._closing

    @property
    def last_move_timing(self) -> dict[str, Any]:
        return dict(self._last_move_timing)

    def __enter__(self) -> _ZStabilitySessionBase:
        with self._state:
            if self._entered:
                raise RuntimeError("A Z stability test session cannot be reused.")
            self._entered = True
        self._adapter._sdk_lock.acquire()
        try:
            self._adapter._ensure_no_test_session()
            if not self._adapter.is_connected:
                raise RuntimeError("Z stage is not connected.")
            self._owner = threading.get_ident()
            self._initialize()
            if self._acquisition:
                self._metadata["session_purpose"] = "image_acquisition_position_monitor"
                self._metadata["concurrent_sdk_calls"] = []
            if not all(math.isfinite(value) for value in self._ranges) or self._ranges[0] > self._ranges[1]:
                raise RuntimeError("SDK returned an invalid Z range for the stability test.")
            self._adapter._test_session = self
            with self._state:
                self._active = True
            return self
        except BaseException:
            self._owner = None
            self._adapter._sdk_lock.release()
            raise

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self._ensure_owner()
        with self._state:
            self._ensure_active()
            self._closing = True
            # A blocked vendor call cannot be killed safely. Do not release the
            # device to Return/disconnect/another move until it has finished.
            while self._read_active or self._move_active or self._preparing:
                self._state.wait()
            self._active = False
        self._adapter._test_session = None
        self._adapter._sdk_lock.release()

    def _ensure_active(self) -> None:
        if not self._active or self._closing:
            raise RuntimeError("Z stability test session is inactive or closing.")

    def _ensure_owner(self) -> None:
        if threading.get_ident() != self._owner:
            raise RuntimeError("Only the Z stability test session owner may move or prepare the stage.")

    def get_position_um(self) -> float:
        return float(self.read_position_sample()["position_um"])

    def get_z_ranges_um(self) -> tuple[float, float]:
        with self._state:
            self._ensure_active()
            return self._ranges

    def prepare_targets_um(self, targets: list[float]) -> None:
        self._ensure_owner()
        with self._state:
            self._ensure_active()
            if self._read_active or self._move_active or self._preparing or (self._motion_started and not self._acquisition):
                raise RuntimeError("Z targets must be prepared before sampling and movement.")
            self._preparing = True
        try:
            values = [float(target) for target in targets]
            if self._acquisition:
                values = list(dict.fromkeys([*self._targets, *values]))
            for target in values:
                if not math.isfinite(target) or not self._ranges[0] <= target <= self._ranges[1]:
                    raise ValueError(f"Z target {target!r} um is outside range {self._ranges!r} um.")
            # Commit only after every target and conversion has passed.
            prepared = self._prepare_targets(values)
            self._targets = prepared
            self._metadata["prepared_target_count"] = len(prepared)
        finally:
            with self._state:
                self._preparing = False
                self._state.notify_all()

    def read_position_sample(self) -> dict[str, Any]:
        with self._state:
            self._ensure_active()
            if self._read_active or self._preparing or (self._acquisition and self._move_active):
                raise RuntimeError("Overlapping Z position reads or target preparation are not allowed.")
            self._read_active = True
        try:
            sample = self._read_position()
            position = float(sample["position_um"])
            if not math.isfinite(position):
                raise RuntimeError("SDK returned an invalid Z position readback.")
            self._adapter.latest_position_um = position
            return sample
        finally:
            with self._state:
                self._read_active = False
                self._state.notify_all()

    def move_z_um(self, target_um: float) -> None:
        self._ensure_owner()
        target = float(target_um)
        with self._state:
            self._ensure_active()
            if self._move_active or self._preparing or (self._acquisition and self._read_active):
                raise RuntimeError("Overlapping Z movements or target preparation are not allowed.")
            if target not in self._targets:
                raise RuntimeError(f"Z target {target!r} um was not prepared before sampling.")
            self._move_active = True
            self._motion_started = True
            self._last_move_timing = {}
        try:
            self._move(self._targets[target])
        finally:
            with self._state:
                self._move_active = False
                self._state.notify_all()

    def _initialize(self) -> None:
        raise NotImplementedError

    def _prepare_targets(self, targets: list[float]) -> dict[float, Any]:
        raise NotImplementedError

    def _read_position(self) -> dict[str, Any]:
        raise NotImplementedError

    def _move(self, target: Any) -> None:
        raise NotImplementedError


class _SimulatedZStabilitySession(_ZStabilitySessionBase):
    def _initialize(self) -> None:
        self._ranges = self._adapter._min_um, self._adapter._max_um
        self._metadata = {
            "backend": "simulated",
            "measurement": "simulated Z position; no physical SDK device",
            "conversion": {"unit": "um", "um_per_device_unit": None},
        }

    def _prepare_targets(self, targets: list[float]) -> dict[float, float]:
        return {target: target for target in targets}

    def _read_position(self) -> dict[str, Any]:
        return {"position_um": float(self._adapter._position_um), "position_dev": None}

    def _move(self, target: float) -> None:
        self._adapter._position_um = target


class _Ti2ZStabilitySession(_ZStabilitySessionBase):
    def _initialize(self) -> None:
        self._stage = self._adapter._stage
        required = ("read_z_position_dev", "move_z_dev", "get_z_conversion_params", "um_to_dev", "dev_to_um")
        if any(not callable(getattr(self._stage, name, None)) for name in required):
            raise RuntimeError("Ti2 SDK wrapper does not support full Z movement readback.")
        coefficient, unit = self._stage.get_z_conversion_params()
        coefficient = float(coefficient)
        normalized_unit = str(unit).strip().lower().replace("μ", "u").replace("µ", "u")
        if not math.isfinite(coefficient) or coefficient <= 0.0:
            raise RuntimeError("Ti2 SDK returned an invalid Z conversion coefficient.")
        if normalized_unit not in {"um", "micrometer", "micrometers", "micrometre", "micrometres", "micron", "microns"}:
            raise RuntimeError(f"Ti2 SDK returned an unsupported Z conversion unit: {unit!r}.")
        self._coefficient = coefficient
        self._ranges = _range_bounds(self._stage.get_z_ranges_um())
        self._verified_values: set[int] = set()
        self._metadata = {
            "backend": "ti2",
            "sdk_concurrency_evidence": "Nikon new_mic_sdk2.h: MIC_DataGet may run from any thread during synchronous MIC_DataSet.",
            "concurrent_sdk_calls": ["MIC_DataGet", "MIC_DataSet"],
            "conversion": {
                "source": "MIC_Convert_GetParams; verified against MIC_Convert_Dev2Phys",
                "unit": str(unit),
                "um_per_device_unit": coefficient,
                "formula": "position_um = position_dev * um_per_device_unit",
                "verified_device_values": [],
            },
            "readback_freshness": "SDK does not provide a per-read hardware timestamp or fresh-data guarantee.",
        }
        current = self._device_value(self._stage.read_z_position_dev())
        self._verify_conversion(0)
        self._verify_conversion(1)
        self._verify_conversion(current)

    @staticmethod
    def _device_value(value: Any) -> int:
        if isinstance(value, bool) or not isinstance(value, Integral) or not -(2**31) <= value < 2**31:
            raise RuntimeError(f"Ti2 SDK returned an invalid int32 Z device position: {value!r}.")
        return int(value)

    def _verify_conversion(self, device_value: int) -> None:
        if device_value in self._verified_values:
            return
        actual = float(self._stage.dev_to_um(device_value))
        expected = device_value * self._coefficient
        if not math.isfinite(actual) or not math.isclose(actual, expected, rel_tol=1e-12, abs_tol=1e-9):
            raise RuntimeError("Ti2 SDK Z conversion is not the validated linear device-to-um mapping.")
        self._verified_values.add(device_value)
        self._metadata["conversion"]["verified_device_values"] = sorted(self._verified_values)

    def _prepare_targets(self, targets: list[float]) -> dict[float, int]:
        prepared: dict[float, int] = {}
        details = []
        for target in dict.fromkeys(targets):
            device_value = self._device_value(self._stage.um_to_dev(target))
            self._verify_conversion(device_value)
            converted_um = device_value * self._coefficient
            if not self._ranges[0] <= converted_um <= self._ranges[1]:
                raise ValueError(f"Converted Z target {converted_um!r} um is outside range {self._ranges!r} um.")
            prepared[target] = device_value
            details.append({"target_um": target, "target_dev": device_value, "quantization_error_um": converted_um - target})
        self._metadata["conversion"]["prepared_targets"] = details
        return prepared

    def _read_position(self) -> dict[str, Any]:
        device_value = self._device_value(self._stage.read_z_position_dev())
        return {"position_um": device_value * self._coefficient, "position_dev": device_value}

    def _move(self, target: int) -> None:
        self._stage.last_z_move_timing = {}
        try:
            result = self._stage.move_z_dev(target)
        finally:
            self._last_move_timing = dict(getattr(self._stage, "last_z_move_timing", {}))
        retcode = getattr(result, "retcode", None)
        if retcode != 0:
            raise RuntimeError(f"Ti2 ZDrive move_z_dev failed with retcode {retcode!r}.")
