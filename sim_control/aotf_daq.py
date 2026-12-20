"""Fail-closed bridge from logical SIM exposure timing to AOTF AO0 and DIO9–12."""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass, replace
from threading import Event, RLock, Thread
from typing import Any

import numpy as np

from .errors import HardwareError
from .models import AppConfig, DaqLineConfig, LASER_ROLE_MAP
from .ni_static_port import AOTF_GATE_BITS, check_aotf_voltage
from .runtime_diagnostics import command_stage
from .waveform import WaveformPlan, parse_line_name, validate_daq_line_config


logger = logging.getLogger(__name__)
_GATE_LINES = {405: 9, 488: 10, 561: 11, 638: 12}


@dataclass(frozen=True)
class _SafeOutputs:
    device: str
    mask: int
    voltage: float
    gates_only: bool = False


@dataclass(frozen=True)
class _Record:
    safe: _SafeOutputs
    wavelength_nm: int
    percent: float
    voltage: float
    camera_line: int


def wrap_aotf_daq(daq: Any, config: AppConfig) -> Any:
    if config.aotf is None or isinstance(daq, AotfDaq):
        return daq
    return AotfDaq(daq, config)


class AotfDaq:
    """One optical output owner; release Live before handing off to Record.

    Positive Live updates on the same wavelength may write AO only. Pattern
    selection does not call the DAQ. A record snapshot is retained across
    repeated per-exposure clears, and failures latch until explicit off().
    """

    def __init__(self, daq: Any, config: AppConfig) -> None:
        self._daq = daq
        self._config = config
        self._aotf = config.aotf
        if self._aotf is None:
            raise ValueError("AotfDaq requires an AOTF configuration.")
        self._simulation = bool(config.backend.simulation_mode)
        if self._simulation and getattr(daq, "aotf_physical_hardware", False):
            raise HardwareError("Refusing to apply simulated AOTF calibration to physical NI outputs.")
        self._lock = RLock()
        self._owned: _SafeOutputs | None = None
        self._live_nm: int | None = None
        self._live_percent: float | None = None
        self._record: _Record | None = None
        self._blocked = False

    @property
    def shutdown_pending(self) -> bool:
        return self._blocked

    @property
    def confirmed_live_output_nm(self) -> int | None:
        """The last acknowledged positive Live command; never wait on NI I/O."""
        if not self._lock.acquire(blocking=False):
            return None
        try:
            if self._blocked or self._owned is None or not self._live_percent:
                return None
            return self._live_nm
        finally:
            self._lock.release()

    def check_live_health(self) -> None:
        """Poll, never wait for NI I/O, and latch a failed active Live session."""
        if self._simulation or not self._lock.acquire(blocking=False):
            return
        try:
            safe = self._owned
            if self._blocked or self._live_nm is None or not self._live_percent or safe is None:
                return
            poll = getattr(self._daq, "aotf_static_alive", None)
            try:
                if callable(poll) and poll(safe.device):
                    return
            except Exception:
                logger.warning("Unable to poll the live AOTF static child", exc_info=True)
            self.latch_live_failure()
            raise HardwareError("AOTF 静态输出子进程已失联，关光未确认。请重试关光。")
        finally:
            self._lock.release()

    def latch_live_failure(self, *, pending_arm: bool = False) -> None:
        """An armed command could not run. Do not leave the previous level on.

        Called only after the command slot became void or the worker returned.
        The fallback thread is independent of the failed Qt dispatch.
        """
        with self._lock:
            if (self._blocked or self._owned is None or self._record is not None
                    or (self._live_nm is None and not pending_arm)):
                return
            self._blocked = True
            try:
                Thread(target=self._recover_lost_live, args=(self._owned,),
                       name="aotf-lost-live", daemon=True).start()
            except RuntimeError:
                logger.exception("Unable to start AOTF safety recovery; retry is required")

    def _recover_lost_live(self, safe: _SafeOutputs) -> None:
        with self._lock:
            # A manual retry may have won the race. Never overwrite a newer
            # session/device's output, or clear the fault latch automatically.
            if not self._blocked or self._owned is not safe:
                return
            try:
                self._clear_outputs(safe)
            except Exception:
                logger.exception("AOTF static child lost; emergency output clear could not be confirmed")

    def list_devices(self, default_device: str = "Dev1") -> list[str]:
        return self._daq.list_devices(default_device=default_device)

    def list_port0_lines(self, device_name: str | None = None, default_device: str | None = None) -> list[str]:
        return self._daq.list_port0_lines(device_name=device_name, default_device=default_device)

    @staticmethod
    def validate_wiring(config: DaqLineConfig) -> None:
        validate_daq_line_config(config)
        for nm, expected in _GATE_LINES.items():
            device, port, line = parse_line_name(getattr(config, LASER_ROLE_MAP[nm]))
            if (device, port, line) != (config.device_name, 0, expected):
                raise HardwareError("AOTF uses fixed DIO9–12 gate wiring on the configured NI device.")

    def _safe_outputs(self) -> _SafeOutputs:
        cfg = self._config.daq
        self.validate_wiring(cfg)
        if self._aotf.ao_channel != "ao0":
            raise HardwareError("AOTF BLK must be configured on AO0.")
        try:
            voltage = self._aotf.off_voltage(simulation=self._simulation)
            check_aotf_voltage(voltage)
            mask = 0
            for nm, line in _GATE_LINES.items():
                high = self._aotf.active_high(nm, simulation=self._simulation)
                if type(high) is not bool:
                    raise HardwareError(f"AOTF gate polarity unknown for {nm} nm.")
                if not high:
                    mask |= 1 << line
        except ValueError as exc:
            raise HardwareError(str(exc)) from exc
        return _SafeOutputs(cfg.device_name, mask, voltage)

    def _ensure_ready(self) -> None:
        if self._blocked:
            raise HardwareError("AOTF shutdown not confirmed. Retry turning off both outputs before enabling light.")

    def _request_power(self, wavelength_nm: int, percent: float) -> float:
        if (type(wavelength_nm) is not int or wavelength_nm not in _GATE_LINES
                or type(percent) not in (int, float) or not math.isfinite(percent) or not 0 <= percent <= 100):
            raise HardwareError("Unsupported AOTF wavelength or power outside 0–100%.")
        try:
            voltage = self._aotf.voltage_for(wavelength_nm, percent, simulation=self._simulation)
        except ValueError as exc:
            raise HardwareError(str(exc)) from exc
        check_aotf_voltage(voltage)
        return voltage

    def _write_static(
        self, safe: _SafeOutputs, mask: int, voltage: float, cancel_event: Event | None = None,
    ) -> bool:
        self._owned = safe
        try:
            return bool(self._daq.write_aotf_static(
                safe.device, off_mask=safe.mask, mask=mask, off_voltage=safe.voltage,
                voltage=voltage, cancel_event=cancel_event, gates_only=safe.gates_only,
            ))
        except BaseException as exc:
            self._blocked = True
            if isinstance(exc, Exception):
                raise
            # A worker may be interrupted after the hardware accepted the
            # first gate write but before set_live recorded its wavelength.
            # Route it through the existing explicit off/retry path.
            raise HardwareError("AOTF 静态输出命令意外中断，关光未确认。") from exc

    def _clear_outputs(self, safe: _SafeOutputs) -> None:
        # Cleanup must not honour cancellation. In particular, quitting or
        # cancelling after dispatch cannot discharge the responsibility to retry.
        error = None
        try:
            if not self._write_static(safe, safe.mask, safe.voltage):
                raise HardwareError("AOTF off command was not confirmed.")
        except Exception as exc:
            error = exc
        try:
            self._daq.close_aotf_static()
        except Exception as exc:
            if error is None:
                error = exc
            else:
                error = HardwareError(f"{error}; additionally failed to release the static NI task: {exc}")
        if error is not None:
            self._blocked = True
            raise HardwareError(f"AOTF AO0/gate shutdown not confirmed: {error}") from error
        self._owned = None
        self._live_nm = None
        self._live_percent = None

    def _clear(self, *, allow_uncommissioned_noop: bool) -> None:
        safe = self._owned
        if safe is None:
            try:
                safe = self._safe_outputs()
            except (HardwareError, ValueError):
                # With no pending writes, NEVER guess active-low gates or BLK
                # voltage at commissioning. No I/O is safer than a guessed mask.
                if allow_uncommissioned_noop and not self._blocked:
                    return
                raise
        self._clear_outputs(safe)

    def off(self, *, cancel_event: Event | None = None, stage: str | None = None) -> bool:
        """Explicit shutdown/retry. Do not acknowledge a cancelled shutdown."""
        with self._lock, command_stage(stage or "确认 AOTF 关光并释放静态任务"):
            self._record = None
            self._clear(allow_uncommissioned_noop=True)
            self._blocked = False
            return True

    def set_live(
        self, wavelength_nm: int, percent: float, *, cancel_event: Event | None = None, stage: str | None = None,
    ) -> bool:
        with self._lock, command_stage(stage or "AOTF Live 功率输出"):
            self._ensure_ready()
            if self._record is not None:
                raise HardwareError("Record is using AOTF outputs.")
            if cancel_event is not None and cancel_event.is_set():
                if self._owned is not None:
                    self._clear_outputs(self._owned)
                return False
            if self._live_nm not in (None, wavelength_nm):
                self._clear(allow_uncommissioned_noop=False)
            try:
                safe = replace(self._safe_outputs(), gates_only=True)
                voltage = self._request_power(wavelength_nm, percent)
            except Exception as initial:
                if self._owned is not None:
                    try:
                        self._clear_outputs(self._owned)
                    except Exception as cleanup:
                        raise HardwareError(f"{initial}; {cleanup}") from cleanup
                raise
            if self._owned is not None and self._owned != safe:
                self._clear_outputs(self._owned)
            if self._live_nm == wavelength_nm and self._live_percent == percent:
                if cancel_event is not None and cancel_event.is_set():
                    self._clear_outputs(safe)
                    return False
                return True
            mask = safe.mask ^ (1 << _GATE_LINES[wavelength_nm]) if percent else safe.mask
            try:
                success = self._write_static(safe, mask, voltage if percent else safe.voltage, cancel_event)
            except Exception as initial:
                try:
                    self._clear_outputs(safe)
                except Exception as cleanup:
                    raise HardwareError(f"{initial}; {cleanup}") from cleanup
                raise
            if not success or (cancel_event is not None and cancel_event.is_set()):
                self._clear_outputs(safe)
                return False
            self._live_nm = wavelength_nm
            self._live_percent = percent
            return True

    def begin_record(self, wavelength_nm: int, percent: float) -> None:
        with self._lock:
            self._ensure_ready()
            if self._record is not None:
                raise HardwareError("An AOTF Record power snapshot already exists.")
            # Even a rejected Record request must not inherit lingering Live
            # illumination. Clear the previously owned device before trusting
            # the proposed capture configuration.
            previous = self._owned
            if previous is not None:
                self._clear_outputs(previous)
            safe = self._safe_outputs()
            voltage = self._request_power(wavelength_nm, percent)
            if previous != safe:
                self._clear_outputs(safe)
            self._record = _Record(safe, wavelength_nm, percent, voltage,
                                   parse_line_name(self._config.daq.camera_trigger_line)[2])

    def end_record(self) -> None:
        with self._lock:
            record, self._record = self._record, None
            if record is not None:
                self._clear_outputs(self._owned or record.safe)

    def set_all_low(self, device_name: str) -> None:
        """Legacy name: sanitize both outputs, without dropping a Record snapshot."""
        with self._lock:
            if device_name != self._config.daq.device_name and device_name != (
                self._owned.device if self._owned else None
            ):
                raise HardwareError("AOTF cleanup requested for an unexpected device.")
            if self._record is not None:
                self._clear_outputs(self._owned or self._record.safe)
            else:
                # Explicit full reset retains its port-wide contract even if
                # Live previously owned a smaller DAQ task.
                if self._owned is not None and self._owned.gates_only:
                    owned = self._owned
                    self._clear_outputs(owned)
                    self._clear_outputs(replace(owned, gates_only=False))
                else:
                    self._clear(allow_uncommissioned_noop=True)

    def play_waveform(self, device_name: str, plan: WaveformPlan, stop_event: Event | None = None) -> None:
        with self._lock:
            self._ensure_ready()
            record = self._record
            if record is None or device_name != record.safe.device:
                raise HardwareError("Cannot play an AOTF waveform without a matching Record snapshot.")
            if stop_event is not None and stop_event.is_set():
                return
            logical = np.asarray(plan.packed_port_values)
            if logical.dtype != np.uint32 or logical.shape != (plan.sample_count,) or plan.sample_count < 2:
                raise HardwareError("Invalid AOTF digital waveform shape or data type.")
            expected_bit = 1 << _GATE_LINES[record.wavelength_nm]
            if plan.metadata.get("active_laser_role") != LASER_ROLE_MAP[record.wavelength_nm]:
                raise HardwareError("AOTF exposure wavelength does not match the Record snapshot.")
            if np.any(logical & np.uint32(AOTF_GATE_BITS ^ expected_bit)):
                raise HardwareError("AOTF waveform drives a second wavelength.")
            if (logical[0] | logical[-1]) & np.uint32(expected_bit) or np.any(
                ((logical & np.uint32(expected_bit)) != 0)
                & ((logical & np.uint32(1 << record.camera_line)) == 0)
            ):
                raise HardwareError("AOTF gates must stay off outside the camera exposure window.")
            # Role matrix remains logical; only the physical port words sent
            # to the NI hardware need polarity encoding. Preserve other bits.
            physical = logical if record.percent else logical & np.uint32(0xFFFFFFFF ^ AOTF_GATE_BITS)
            physical = physical ^ np.uint32(record.safe.mask)
            owned = record.safe
            self._owned = owned
            try:
                self._daq.play_aotf_waveform(
                    device_name, replace(plan, packed_port_values=physical), off_mask=owned.mask,
                    off_voltage=owned.voltage, voltage=record.voltage if record.percent else owned.voltage,
                    stop_event=stop_event,
                )
            except Exception:
                # The timed task might have stopped in its active window or
                # might not have released. Require an explicit retry even if
                # an outer finally later makes a best-effort clear.
                self._blocked = True
                raise
            else:
                self._owned = None

    def set_line(self, device_name: str, line_index: int, high: bool) -> None:
        """Permit non-laser diagnostics only with calibrated all-off outputs."""
        with self._lock:
            self._ensure_ready()
            if type(line_index) is not int or not 0 <= line_index < 32 or (1 << line_index) & AOTF_GATE_BITS:
                raise HardwareError("Independent AOTF laser pulse tests are disabled.")
            if self._record is not None or self._live_nm is not None:
                raise HardwareError("Non-laser diagnostics cannot interrupt Live or Record.")
            safe = self._safe_outputs()
            if safe.device != device_name:
                raise HardwareError("AOTF diagnostic requested for an unexpected device.")
            self._clear_outputs(safe)
            if high:
                self._owned = safe
                try:
                    self._daq.write_aotf_gate_only(device_name, safe.mask | (1 << line_index))
                except Exception:
                    self._blocked = True
                    raise

    def pulse_line(self, device_name: str, line_index: int, duration_s: float, stop_event: Event | None = None) -> None:
        if not math.isfinite(duration_s) or duration_s <= 0:
            raise HardwareError("Pulse duration must be finite and positive.")
        with self._lock:
            if stop_event is not None and stop_event.is_set():
                return
            try:
                self.set_line(device_name, line_index, high=True)
                (stop_event if stop_event is not None else Event()).wait(duration_s)
            finally:
                if self._owned is not None and self._live_nm is None and self._record is None:
                    self._clear_outputs(self._owned)
