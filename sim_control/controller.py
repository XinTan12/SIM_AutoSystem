"""SIM 采集控制器与后台 worker。

作用：
    本文件是 GUI 与 SIM 硬件 / 采集核心之间的"调度门面"：
        - ``SimAcquisitionWorker``：``QObject``，运行在独立 ``QThread`` 中，
          负责"初始化硬件 → 应用 DAQ 与相机配置 → 选择 SLM Running Order →
          调用 ``run_single_acquisition`` 或仅做 prepare-only"。所有可能阻塞的硬件
          调用都放在这里，避免阻塞 GUI 主线程。
        - ``SimAcquisitionController``：``QObject``，由 GUI 直接持有；
          组装 worker payload、管理 ``stop_event``、转发 worker 的状态/结果/失败/
          取消信号给 GUI。

协作关系：
    上游：``sim_control/gui.py``、``control_wangbo/main.py`` 的 SIM 集成模块。
    下游：``acquisition_core.run_single_acquisition``、``adapters.*``、
          ``sim_adapters.*``、``waveform.NIDaqWaveformBuilder``。
    相关：``config_store.validate_app_config`` 在每次启动 worker 前校验配置。

关键概念：
    - ``stop_event``（``threading.Event``）：每次启动一个 worker task 都建一个；
      ``stop()`` 把它置位；worker 与 ``acquisition_core`` 内部都会检查它，最大程度
      缩短取消响应延迟。
    - ``signal_start_worker``：跨线程 Qt 信号，把 payload 投递到 worker。
    - ``effective_inter_frame_gap_us``：只在相机回报与当前 CameraConfig 签名一致时
      使用推荐 gap；缺失、非法或陈旧 preview timing 都回退 50 ms。

维护要点：
    - 任何新增硬件分支（如多相机）都必须保证：worker payload 中所有 adapter
      引用都来自 controller 实例（避免 SLM/相机重复打开）。
    - ``stop_event`` 在 worker 完成/失败/取消三种路径里都要清理；本文件通过
      ``_clear_stop_event_for_*`` 集中处理。
    - GUI 侧（集成主界面及其 DAQ 诊断测试 ``daq_testing.DaqTestRunner`` 等）不可
      自己持有 SLM/相机生命周期，必须共享本 controller 的 ``camera_adapter`` /
      ``slm_adapter``（决策日志 2026-04-26 的硬约束）。
"""

from __future__ import annotations

import copy
import logging
import re
import threading
import traceback
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, replace
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from PyQt5.QtCore import QObject, QThread, pyqtSignal, pyqtSlot

from .acquisition_core import (
    AcquisitionCancelled,
    ZStackAcquisitionCancelled,
    ZStackAcquisitionFailed,
    ZStackAcquisitionResult,
    run_single_acquisition,
    run_z_stack_acquisition,
)
from .adapter_factory import create_adapter_bundle
from .adapters import (
    HardwareError,
    KopinSlmAdapter,
    NIDaqAdapter,
    R11_ACTIVATION_TYPE_NAMES,
    SlmTestPatternUnsupported,
    find_best_running_order,
    find_z_scan_running_order,
    is_immediate_activation_type,
)
from .camera_timing import camera_config_signature
from .config_store import validate_app_config, validate_aotf_installation
from .aotf_daq import wrap_aotf_daq
from .aotf_live import AotfLiveSession, record_scope
from .models import (
    AppConfig,
    BackendConfig,
    CameraConfig,
    DaqLineConfig,
    DEFAULT_RED_LASER_NM,
    normalize_mask_radius_mm,
    LASER_ROLE_MAP,
    PatternPreparationResult,
    ReconstructionConfig,
    SimTaskConfig,
    ZScanConfig,
    effective_inter_frame_gap_us,
    new_task_id,
)
from .illumination_na import effective_reconstruction_config, mask_radius_from_running_order_name
from .runtime_diagnostics import command_stage, command_trace_scope
from .slm_lit_pair_source import resolve_slm_lit_pair_timing
from .slm_wrap_qualification import resolve_physical_slm_wrap
from .sim_adapters import SimulatedCameraAdapter, SimulatedDaqAdapter, SimulatedSlmAdapter
from .sim9_group_tiff import MAX_SIM9_GROUPS
from .slm_repertoire import (
    SlmRepertoireProfile,
    read_slm_repertoire,
    validate_slm_repertoire,
    verify_running_order_selection,
)
from .waveform import NIDaqWaveformBuilder, parse_line_name, validate_daq_line_config
from .widefield import WidefieldCleanup, run_widefield_acquisition
from .z_scan_core import (
    FocusFrameRecord,
    ZReturnOutcome,
    ZScanPlan,
    preflight_z_scan_plan,
    scan_positions,
)
from .z_position_records import ZPositionAsyncWriter, ZPositionSaveError, position_summary
from .z_stack_io import (
    SeriesWriteJob,
    SeriesWriteResult,
    SeriesWriteTimeout,
    ZStackAsyncWriter,
)


logger = logging.getLogger(__name__)

_IMMEDIATE_LIVE_RO_RE = re.compile(r"^(?P<wavelength>\d+)_(?P<radius>\d+(?:\.\d+)?)_2d_imm_(?P<slot>f[1-9]|3dir)$")
WHITE_TEST_PATTERN = "white_test_pattern"


class NoMatchingFormalRunningOrder(HardwareError):
    """The SLM repertoire is valid but has no formal RO for the requested settings."""


def _parse_immediate_live_ro_name(name: str) -> dict[str, Any] | None:
    match = _IMMEDIATE_LIVE_RO_RE.match(str(name))
    if not match:
        return None
    try:
        normalize_mask_radius_mm(match.group("radius"))
    except ValueError:
        return None
    return {"wavelength_nm": int(match.group("wavelength")), "slot": match.group("slot")}


def immediate_live_wavelength_matches(parsed_wavelength_nm: Any, selected_wavelength_nm: Any) -> bool:
    """判断 immediate RO 名前导波长是否兼容当前选择的激光波长。

    红光兼容是双向的：638 与 647 互为等价，任一为选择波长、另一为 RO 前缀都算兼容
    （支持两台机器分别只烧录 638 或 647 命名的 RO）；其它波长仍必须严格等值匹配。
    ``parsed_wavelength_nm`` 为 None 或无法解析时返回 False（不放行未知前缀）。
    """
    try:
        parsed = int(parsed_wavelength_nm)
        selected = int(selected_wavelength_nm)
    except (TypeError, ValueError):
        return False
    return parsed == selected or {parsed, selected} == {638, 647}


def _activation_type_label(value: Any) -> str:
    if value is None:
        return "None"
    try:
        numeric = int(value)
    except (TypeError, ValueError):
        return str(value)
    return f"{R11_ACTIVATION_TYPE_NAMES.get(numeric, f'0x{numeric:02X}')} (0x{numeric:02X})"


def _acquisition_summary_payload(batch: Any) -> dict[str, Any]:
    """Build the GUI-facing acquisition summary without copying image data."""
    stack = getattr(batch, "stack", None)
    shape = getattr(stack, "shape", ())
    dtype = getattr(stack, "dtype", "")
    metadata = getattr(batch, "metadata", {}) or {}
    return {
        "task_id": str(getattr(batch, "task_id", "")),
        "stack_shape": list(shape),
        "stack_dtype": str(dtype),
        "metadata": position_summary(metadata),
    }


def _position_report_directory(base: str | Path, task_id: str) -> Path:
    return Path(base) / "z_position_records" / f"{datetime.now():%Y%m%d_%H%M%S_%f}_{task_id}"


def _finalize_series_writer(
    writer: Any,
    outcome: str,
    *,
    best_plane_index: int | None = None,
    message: str = "",
) -> SeriesWriteResult:
    """Finalize once and poll the same terminal command until a large merge ends.

    A multi-gigabyte TIFF merge can legitimately exceed the writer's ordinary
    synchronous timeout.  The terminal command is already queued at that point,
    so it must never be resubmitted or converted into a false acquisition
    failure merely because one wait window elapsed.  ``wait_for_terminal``
    checks writer-thread liveness and therefore still raises on a real failure.
    """
    kwargs: dict[str, Any] = {"message": str(message)}
    if best_plane_index is not None:
        kwargs["best_plane_index"] = int(best_plane_index)
    try:
        return writer.finalize(outcome, **kwargs)
    except SeriesWriteTimeout as timeout_error:
        last_timeout = timeout_error
        while True:
            try:
                result = writer.wait_for_terminal(timeout=10.0)
            except SeriesWriteTimeout as wait_timeout:
                last_timeout = wait_timeout
                continue
            except Exception as recovery_error:
                raise recovery_error from last_timeout
            if not isinstance(result, SeriesWriteResult):
                raise RuntimeError(
                    "Series writer terminal recovery returned no result."
                ) from last_timeout
            return result


def _merge_z_stack_write_result(
    result: ZStackAcquisitionResult,
    writer_result: SeriesWriteResult,
) -> ZStackAcquisitionResult:
    """Make writer-committed progress authoritative without retaining image arrays."""
    committed_layers = max(
        0,
        min(
            int(writer_result.completed_layers),
            int(result.total_layers),
            len(result.measured_z_um),
        ),
    )
    return replace(
        result,
        measured_z_um=tuple(result.measured_z_um[:committed_layers]),
        completed_layers=committed_layers,
        status=str(writer_result.outcome),
        output_paths=tuple(str(path) for path in writer_result.output_paths),
        message=str(writer_result.message or result.message),
    )


# Worker 运行在 QThread 中，所有可能阻塞的硬件初始化和采集动作都从 GUI 线程移出。
class SimAcquisitionWorker(QObject):
    """后台采集 worker，在 QThread 中执行硬件准备、RO 选择和正式采集。

    线程模型：
        - ``__init__`` 在 GUI 线程构造，``moveToThread(QThread)`` 之后所有 slot
          都在工作线程执行。
        - 通过 ``signal_start_worker`` 接收 payload；处理过程同步阻塞。

    状态信号：
        - ``signal_status_changed(status_name, payload_dict)``：阶段性进度。
        - ``signal_acquisition_ready(batch)``：正式采集成功。
        - ``signal_acquisition_summary_ready(payload)``：正式采集成功后的 GUI 轻量摘要。
        - ``signal_acquisition_failed(task_id, traceback)``：硬件/逻辑失败。
        - ``signal_acquisition_cancelled(task_id, message)``：用户/stop_event 取消。
        - ``signal_prepare_ready(task_id, payload)``：prepare_only 路径完成。
    """
    signal_status_changed = pyqtSignal(str, dict)
    signal_acquisition_ready = pyqtSignal(object)
    signal_acquisition_summary_ready = pyqtSignal(dict)
    signal_acquisition_failed = pyqtSignal(str, str)
    signal_acquisition_cancelled = pyqtSignal(str, str)
    signal_prepare_ready = pyqtSignal(str, dict)
    signal_z_scan_progress = pyqtSignal(int, int, float, float)
    signal_z_scan_complete = pyqtSignal(float, object)
    signal_z_stack_progress = pyqtSignal(dict)
    signal_z_stack_result_ready = pyqtSignal(object)
    signal_widefield_result_ready = pyqtSignal(dict)
    # 关闭握手信号：只在后台清理真正完成后发出；GUI 不需要同步 join 原生调用。
    signal_shutdown_finished = pyqtSignal()
    signal_shutdown_timeout = pyqtSignal()

    @pyqtSlot(object)
    def slot_start(self, payload: dict[str, Any]) -> None:
        """Qt 信号入口：在工作线程执行一整套 SIM 采集流程。

        payload 字典字段（``_start_worker_task`` 中组装）：
            - task / task_id / daq_config / pattern_result：核心数据。
            - waveform_builder / daq_adapter / camera_adapter / slm_adapter：注入对象。
            - stop_event：可选取消标志。
            - initialize_hardware / apply_daq_config / apply_camera_config /
              prepare_running_order / prepare_only：开关，控制本次跑哪些阶段。
        """
        mode = payload.get("acquisition_mode")
        if mode in {"widefield", "widefield_cleanup"}:
            self._run_widefield(payload, cleanup_only=mode == "widefield_cleanup")
            return
        # 1) 拆解 payload，命中类型注解便于 IDE 检查（运行时不强校验）。
        task: SimTaskConfig = payload["task"]
        task_id: str = payload["task_id"]
        daq_config: DaqLineConfig = payload["daq_config"]
        pattern_result: PatternPreparationResult = payload["pattern_result"]
        waveform_builder: NIDaqWaveformBuilder = payload["waveform_builder"]
        daq = payload["daq_adapter"]
        camera = payload["camera_adapter"]
        slm = payload["slm_adapter"]
        stage = payload.get("stage_adapter")
        z_scan_config: ZScanConfig | None = payload.get("z_scan_config")
        z_scan_enabled = bool(payload.get("z_scan_enabled")) and z_scan_config is not None
        z_scan_pattern_result: PatternPreparationResult | None = None
        z_scan_plan: ZScanPlan | None = None
        stop_event = payload.get("stop_event")
        acquisition_mode = str(payload.get("acquisition_mode", "single"))
        is_z_stack = acquisition_mode == "z_stack"
        series_writer = payload.get("series_writer")
        z_stack_writer_started = False
        z_stack_requested_positions: tuple[float, ...] = ()
        z_stack_anchor_z_um: float | None = None
        z_stack_terminal_emitted = False
        focus_writer_started = False
        focus_writer_terminal = False
        focus_diagnostics_enabled = False
        focus_diagnostics_failed = False
        focus_records: list[FocusFrameRecord] = []
        position_writer: ZPositionAsyncWriter | None = None
        position_report: dict[str, Any] | None = None
        formal_restore_pending = False
        formal_ro_index: int | None = None
        formal_ro_name = ""
        slm_preflight_passed = False

        def emit_status(status: str, data: dict[str, Any]) -> None:
            self.signal_status_changed.emit(status, data)
            if status == "z_scan_progress":
                self.signal_z_scan_progress.emit(
                    int(data.get("step_index", 0)),
                    int(data.get("total_steps", 0)),
                    float(data.get("z_um", 0.0)),
                    float(data.get("focus_score", 0.0)),
                )
            elif status == "z_scan_complete":
                self.signal_z_scan_complete.emit(
                    float(data.get("best_z_um", 0.0)),
                    data.get("focus_curve", []),
                )
            elif status == "z_stack_layer_accepted":
                self.signal_z_stack_progress.emit(dict(data))

        def finalize_position_records(outcome: str, message: str = "", **details: Any) -> dict[str, Any] | None:
            nonlocal position_report
            if position_writer is None:
                return None
            position_report = self._finish_position_report(
                position_writer, {"status": outcome, "error": message, **details},
                task_id=task_id, report=position_report,
            )
            if position_report["save_status"] != "saved":
                raise ZPositionSaveError("; ".join(position_report.get("errors", [])) or "Position report incomplete")
            return position_report

        def preserve_completed_batch(error: Exception) -> str:
            nonlocal position_report
            batch = getattr(error, "completed_batch", None)
            if batch is None or position_writer is None:
                return ""
            try:
                position_writer.save_completed_batch(batch, payload.get("raw_output_path"))
                if position_report is not None:
                    position_report = position_writer.report()
            except Exception as save_error:
                return f"Completed SIM9 preservation failed: {save_error}"
            return ""

        def finish_position_error(error: Exception, outcome: str) -> str:
            message = str(error)
            preservation_error = preserve_completed_batch(error)
            if preservation_error:
                message += "\n" + preservation_error
            try:
                report = finalize_position_records(outcome, message)
            except Exception as save_error:
                message += f"\nPosition report failure: {save_error}"
                report = position_report
            if report is not None and report.get("saved_image_paths"):
                emit_status("z_position_completed_batch_preserved", {
                    "task_id": task_id, "output_paths": report["saved_image_paths"],
                    "message": "Completed SIM9 preserved; acquisition terminated without reconstruction.",
                })
            return message

        def restore_formal_running_order(status: str = "running_order_restored") -> None:
            """Fulfil the worker-owned restore obligation exactly once."""
            nonlocal formal_restore_pending
            if not formal_restore_pending:
                return
            # Clear before the hardware call so a failed restore is reported once,
            # rather than retried and obscured by an outer exception handler.
            formal_restore_pending = False
            if formal_ro_index is None:
                raise HardwareError(
                    "Cannot restore formal SIM running order after z-scan: "
                    "missing running_order_index."
                )
            try:
                result = slm.select_running_order(int(formal_ro_index))
                verify_running_order_selection(result, formal_ro_index, formal_ro_name)
            except Exception as exc:
                message = (
                    "Failed to restore formal SIM running order "
                    f"{formal_ro_name!r} (index {int(formal_ro_index)}): {exc}"
                )
                emit_status("slm_repertoire_invalid", {"message": message})
                emit_status(
                    "running_order_restore_warning",
                    {"task_id": task_id, "message": message},
                )
                raise HardwareError(message) from exc
            emit_status(
                status,
                {
                    "task_id": task_id,
                    "running_order_index": int(formal_ro_index),
                    "running_order_name": formal_ro_name,
                },
            )

        def emit_focus_warning(message: str) -> None:
            emit_status(
                "focus_diagnostics_warning",
                {"task_id": task_id, "message": str(message)},
            )

        def on_focus_frame(record: FocusFrameRecord) -> None:
            nonlocal focus_diagnostics_enabled, focus_diagnostics_failed
            if not focus_diagnostics_enabled or series_writer is None:
                return
            try:
                check_health = getattr(series_writer, "check_health", None)
                if callable(check_health):
                    check_health()
                series_writer.submit_focus_layer(
                    plane_index=int(record.plane_index),
                    frame=record.frame,
                    requested_z_um=float(record.requested_z_um),
                    measured_z_um=float(record.measured_z_um),
                    sml_score=float(record.score),
                    timestamp=str(record.timestamp),
                    stop_event=stop_event,
                )
                focus_records.append(record)
            except Exception as diagnostic_error:
                focus_diagnostics_enabled = False
                focus_diagnostics_failed = True
                emit_focus_warning(f"Focus diagnostics disabled after submit/health failure: {diagnostic_error}")

        def finalize_focus_diagnostics(outcome: str, message: str = "") -> SeriesWriteResult | None:
            nonlocal focus_writer_terminal, focus_diagnostics_enabled, focus_diagnostics_failed
            if not focus_writer_started or focus_writer_terminal or series_writer is None:
                return None
            focus_writer_terminal = True
            effective_outcome = "failed" if focus_diagnostics_failed and outcome == "complete" else outcome
            best_plane_index: int | None = None
            if effective_outcome == "complete" and focus_records:
                best_record = max(focus_records, key=lambda record: record.score)
                best_plane_index = int(best_record.plane_index)
            try:
                writer_result = _finalize_series_writer(
                    series_writer,
                    effective_outcome,
                    best_plane_index=best_plane_index,
                    message=message,
                )
            except Exception as diagnostic_error:
                focus_diagnostics_enabled = False
                focus_diagnostics_failed = True
                emit_focus_warning(f"Focus diagnostics finalization failed: {diagnostic_error}")
                return None
            focus_diagnostics_enabled = False
            if position_writer is not None:
                position_writer.update_run_metadata({
                    "focus_image_outputs": [str(path) for path in writer_result.output_paths],
                    "focus_images_status": writer_result.outcome,
                })
            if (
                effective_outcome == "complete"
                and writer_result.outcome == "complete"
                and int(writer_result.completed_layers) == int(writer_result.total_layers)
                and len(writer_result.output_paths) == 2
            ):
                emit_status(
                    "focus_diagnostics_saved",
                    {
                        "task_id": task_id,
                        "output_paths": [str(path) for path in writer_result.output_paths],
                        "completed_layers": int(writer_result.completed_layers),
                    },
                )
            else:
                focus_diagnostics_failed = True
                retained_outputs = ", ".join(str(path) for path in writer_result.output_paths) or "none"
                retained_spool = str(writer_result.spool_path) if writer_result.spool_path is not None else "none"
                retained_staging = ", ".join(str(path) for path in writer_result.staging_paths) or "none"
                detail = str(writer_result.message or "no writer detail")
                emit_focus_warning(
                    "Focus diagnostics writer returned a non-complete terminal result: "
                    f"requested_outcome={effective_outcome}, "
                    f"outcome={writer_result.outcome}, "
                    f"completed={writer_result.completed_layers}/{writer_result.total_layers}; "
                    f"retained outputs={retained_outputs}; "
                    f"retained spool={retained_spool}; "
                    f"retained staging={retained_staging}; detail={detail}."
                )
            return writer_result

        def make_empty_z_stack_result(status: str, message: str) -> ZStackAcquisitionResult:
            return ZStackAcquisitionResult(
                task_id=task_id,
                requested_z_um=z_stack_requested_positions,
                measured_z_um=(),
                completed_layers=0,
                total_layers=len(z_stack_requested_positions),
                layer_shape=None,
                status=status,
                message=str(message),
                return_outcome=ZReturnOutcome(
                    requested=bool(
                        z_scan_config is not None
                        and getattr(z_scan_config, "return_to_initial_z", False)
                    ),
                    attempted=False,
                    succeeded=False,
                    target_z_um=z_stack_anchor_z_um,
                    final_z_um=z_stack_anchor_z_um,
                ),
            )

        def finalize_z_stack_result(
            result: ZStackAcquisitionResult,
            outcome: str,
            message: str = "",
        ) -> tuple[ZStackAcquisitionResult, Exception | None]:
            nonlocal z_stack_terminal_emitted
            terminal_error: Exception | None = None
            merged = replace(result, status=outcome, message=str(message or result.message))
            if z_stack_writer_started and series_writer is not None:
                try:
                    writer_result = _finalize_series_writer(
                        series_writer,
                        outcome,
                        message=str(message or result.message),
                    )
                    merged = _merge_z_stack_write_result(merged, writer_result)
                    if (
                        outcome == "complete"
                        and (
                            merged.status != "complete"
                            or merged.completed_layers != merged.total_layers
                        )
                    ):
                        failure_message = merged.message or (
                            "Series writer did not commit every requested Z-stack layer."
                        )
                        merged = replace(merged, status="failed", message=failure_message)
                except Exception as writer_error:
                    terminal_error = writer_error
                    failure_message = str(message or result.message)
                    if failure_message:
                        failure_message += "\n"
                    failure_message += f"Series writer finalization failed: {writer_error}"
                    merged = replace(merged, status="failed", message=failure_message)
            try:
                finalize_position_records(
                    merged.status, merged.message, return_outcome=merged.return_outcome.as_dict(),
                    actual_image_outputs=list(merged.output_paths),
                )
            except Exception as record_error:
                terminal_error = record_error
                merged = replace(merged, status="failed", message=f"{merged.message}\n{record_error}".strip())
            self.signal_z_stack_result_ready.emit(merged)
            z_stack_terminal_emitted = True
            return merged, terminal_error

        try:
            expected_profile = payload.get("slm_repertoire_profile")
            wrap_qualification = None
            if task.continuous_group_count > 1:
                if (is_z_stack or z_scan_enabled or payload.get("prepare_only")
                        or not payload.get("prepare_running_order")):
                    raise HardwareError("Continuous SIM9 requires a formal, non-Z-Scan Running Order.")
                sim_wrap = payload.get("simulation_mode") is True
                if sim_wrap:
                    physical_daq = getattr(daq, "_daq", daq)
                    if not (isinstance(camera, SimulatedCameraAdapter)
                            and isinstance(slm, SimulatedSlmAdapter)
                            and isinstance(physical_daq, SimulatedDaqAdapter)):
                        raise HardwareError("Simulation wrap timing cannot be used with real adapters.")
            try:
                validate_slm_repertoire(slm, expected_profile)
                if task.mask_radius_mm != expected_profile.mask_radius_mm:
                    raise HardwareError("Task radius differs from identified SLM patterns. Click Refresh.")
            except Exception as exc:
                emit_status("slm_repertoire_invalid", {"message": str(exc)})
                raise
            slm_preflight_passed = True
            if z_scan_enabled and not payload.get("prepare_only"):
                base = payload.get("position_output_directory")
                if base is None:
                    image_path = payload.get("raw_output_path") or payload.get("z_stack_output_path") or payload.get("focus_output_path")
                    base = Path(image_path).parent if image_path else Path(__file__).resolve().parents[1] / "data"
                report_dir = _position_report_directory(base, task_id)
                factory = payload.get("position_writer_factory") or ZPositionAsyncWriter
                position_writer = factory(report_dir, {
                    "task_id": task_id, "acquisition_mode": acquisition_mode,
                    "z_scan_config": asdict(z_scan_config),
                    "raw_output_path": str(payload.get("raw_output_path") or ""),
                    "z_stack_output_path": str(payload.get("z_stack_output_path") or ""),
                    "focus_output_path": str(payload.get("focus_output_path") or ""),
                    "focus_diagnostics_enabled": False,
                })
                position_writer.start()
                emit_status("z_position_report_ready", {"task_id": task_id, "output_directory": str(report_dir)})
            _raise_if_cancelled(stop_event)
            # 2) 可选阶段 1：硬件初始化。仅当 controller 显式请求时执行；多次启动可跳过。
            if payload.get("initialize_hardware") or z_scan_enabled:
                emit_status("hardware_initializing", {})
                camera.initialize()
                _raise_if_cancelled(stop_event)
                slm.initialize()
                emit_status("hardware_initialized", {})
            # 3) 可选阶段 2：DAQ 配置校验（不直接打开 NI 任务，只确认线位合法）。
            if payload.get("apply_daq_config") or z_scan_enabled:
                validate_daq_line_config(daq_config)
                emit_status("daq_config_applied", {"device_name": daq_config.device_name})
            # 4) 可选阶段 3：把相机配置下发到 DCAM，并把相机回报反写到 task 与时序。
            if payload.get("apply_camera_config") or z_scan_enabled:
                if task.camera.trigger_mode != "external_level":
                    raise HardwareError("Only external_level trigger mode is supported.")
                result = camera.apply_config(task.camera) or {}
                _apply_camera_result_to_config(task.camera, result)
                # 4a) 采用本次 ROI/曝光对应的相机推荐值；仅缺失/非法时回退 50 ms。
                task.timing.inter_frame_gap_us = effective_inter_frame_gap_us(
                    result.get("recommended_inter_frame_gap_us")
                )
                # 4b) 把整段相机配置 + 相机回报合并广播给 GUI，便于显示实际生效参数。
                payload_data = {"camera_config": dict(task.camera.__dict__), **dict(result)}
                emit_status("camera_config_applied", payload_data)
                if bool(result.get("timing_fallback_used")):
                    emit_status(
                        "camera_timing_fallback_warning",
                        {
                            "task_id": task_id,
                            "message": str(
                                result.get("timing_fallback_reason")
                                or "Camera timing properties are unavailable; using 50 ms fallback."
                            ),
                            **payload_data,
                        },
                    )
            if z_scan_enabled:
                # Formal SIM9 feasibility is part of the all-before-motion preflight.
                waveform_builder.build(
                    daq_config=daq_config,
                    timing=task.timing,
                    laser_wavelength_nm=int(task.laser_wavelength_nm),
                    exposure_us=int(task.camera.exposure_us),
                    frame_count=9,
                    include_role_matrix=False,
                )
            # 5) 可选阶段 4：自动选择匹配波长 + 曝光的 Running Order。
            if payload.get("prepare_running_order") or z_scan_enabled:
                running_orders = list(expected_profile.running_orders)
                ro_index, ro_name, warnings = find_best_running_order(
                    running_orders,
                    wavelength_nm=int(task.laser_wavelength_nm),
                    exposure_us=int(task.camera.exposure_us),
                    # 排除找样品 immediate RO（索引集合随 payload 从 controller 带入），
                    # 否则正式 9 帧采集可能误选 ACT_IMMEDIATE RO。
                    exclude_indices=set(payload.get("immediate_ro_indices") or ()),
                    mask_radius_mm=task.mask_radius_mm,
                )
                if ro_index is None:
                    # 没匹配到 RO → 抛错让 GUI 提示用户检查 SLM 烧录内容。
                    raise HardwareError("; ".join(warnings) or "No matching SLM running order found.")
                if task.continuous_group_count > 1:
                    if sim_wrap:
                        # This is a purely synthetic pulse floor, not a measured R11 parameter.
                        wrap_qualification = {"guard_us": 1, "source": "simulation_only"}
                    else:
                        wrap_qualification = resolve_physical_slm_wrap(
                            slm, daq_config, expected_profile, ro_index, ro_name,
                            task.camera.exposure_us, sample_rate_hz=task.timing.sample_rate_hz,
                            edge_pulse_us=task.timing.edge_pulse_us,
                            slm_enable_guard_us=task.timing.slm_enable_guard_us,
                        )
                # 5a) 规整成统一 PatternPreparationResult，下游 acquisition_core 才能消费。
                try:
                    result = slm.select_running_order(ro_index)
                    pattern_result = _coerce_running_order_pattern_result(result, ro_index, ro_name)
                    if wrap_qualification is not None and (
                        result.get("activation_type") != 0x04
                        or result.get("running_order_index") != ro_index
                        or result.get("running_order_name") != ro_name
                    ):
                        raise HardwareError("Continuous SIM9 requires explicit ACT_HARDWARE and matching SLM RO readback.")
                except Exception as exc:
                    emit_status("slm_repertoire_invalid", {"message": str(exc)})
                    raise
                task.running_order_name = ro_name
                task.pattern_files = list(pattern_result.pattern_files)
                emit_status(
                    "running_order_selected",
                    _running_order_payload(result, pattern_result, ro_index, ro_name, warnings),
                )
            selected_ro_index = pattern_result.metadata.get("running_order_index")
            selected_ro_name = str(pattern_result.metadata.get("running_order_name") or "")
            # Resolve from the validated board inventory and this exact RO, not
            # a path, a mask radius alone, or an old expected camera bucket.
            lit_pair = None
            if type(selected_ro_index) is int and selected_ro_name:
                lit_pair = resolve_slm_lit_pair_timing(
                    expected_profile, selected_ro_index, selected_ro_name,
                    **({"required_f180_sha256": wrap_qualification["archive_sha256"]}
                       if wrap_qualification is not None and not sim_wrap else {}),
                )
            if wrap_qualification is not None and not sim_wrap and lit_pair is None:
                raise HardwareError("Continuous SIM9 requires the matching supported nine-step HWA h program.")
            pattern_result = replace(pattern_result, slm_lit_pair_timing=lit_pair)
            if is_z_stack:
                if z_scan_config is None or not z_scan_enabled:
                    raise ValueError("Z-stack acquisition requires an enabled z_scan_config.")
                if bool(z_scan_config.select_focus_plane):
                    raise ValueError("Z-stack acquisition requires select_focus_plane=False.")
                if series_writer is None:
                    raise RuntimeError("Z-stack acquisition requires a series writer.")
                if stage is None:
                    raise HardwareError("Z-stack acquisition requires a Z stage adapter.")
                if not getattr(stage, "is_connected", False):
                    info = stage.connect()
                    emit_status("z_stage_connected", dict(info or {}))
                _raise_if_cancelled(stop_event)
                stack_config = replace(z_scan_config, start_um=None)
                z_stack_anchor_z_um = float(stage.get_position_um())
                z_stack_requested_positions = tuple(
                    scan_positions(
                        stack_config,
                        stage_position_um=z_stack_anchor_z_um,
                    )
                )
                z_scan_plan = preflight_z_scan_plan(
                    stage,
                    stack_config,
                    stage_position_um=z_stack_anchor_z_um,
                )
                output_path = payload.get("z_stack_output_path")
                if output_path is None or not str(output_path).strip():
                    raise ValueError("Z-stack output_path must not be empty.")
                writer_spec = SeriesWriteJob(
                    job_id=task_id,
                    kind="zstack",
                    output_path=Path(output_path),
                    total_layers=len(z_stack_requested_positions),
                    sim9_optics=payload.get("sim9_optics"),
                    z_step_um=float(stack_config.step_um),
                    frame_shape=(int(task.camera.roi_height), int(task.camera.roi_width)),
                    wavelength_nm=int(task.laser_wavelength_nm),
                    exposure_us=int(task.camera.exposure_us),
                    running_order=str(
                        task.running_order_name
                        or pattern_result.metadata.get("running_order_name", "")
                    ),
                )
                series_writer.begin_job(writer_spec)
                z_stack_writer_started = True
                emit_status(
                    "z_stack_writer_ready",
                    {
                        "task_id": task_id,
                        "output_path": str(writer_spec.output_path),
                        "total_layers": writer_spec.total_layers,
                        "frame_shape": list(writer_spec.frame_shape),
                    },
                )
                _raise_if_cancelled(stop_event)
                try:
                    with record_scope(payload):
                        stack_result = run_z_stack_acquisition(
                            task=task,
                            daq_config=daq_config,
                            pattern_result=pattern_result,
                            camera=camera,
                            slm=slm,
                            daq=daq,
                            stage_adapter=stage,
                            z_scan_config=stack_config,
                            z_scan_plan=z_scan_plan,
                            layer_sink=series_writer,
                            position_record_sink=position_writer,
                            waveform_builder=waveform_builder,
                            task_id=task_id,
                            on_status=emit_status,
                            stop_event=stop_event,
                        )
                except ZStackAcquisitionCancelled as stack_cancelled:
                    merged, writer_error = finalize_z_stack_result(
                        stack_cancelled.partial_result,
                        "cancelled",
                        str(stack_cancelled),
                    )
                    if writer_error is not None or merged.status == "failed":
                        self.signal_acquisition_failed.emit(task_id, merged.message)
                    else:
                        emit_status(
                            "acquisition_cancelled",
                            {"task_id": task_id, "message": merged.message},
                        )
                        self.signal_acquisition_cancelled.emit(task_id, merged.message)
                    return
                except ZStackAcquisitionFailed as stack_failed:
                    stack_traceback = traceback.format_exc()
                    merged, _writer_error = finalize_z_stack_result(
                        stack_failed.partial_result,
                        "failed",
                        str(stack_failed),
                    )
                    self.signal_acquisition_failed.emit(
                        task_id,
                        f"{merged.message}\n{stack_traceback}",
                    )
                    return

                merged, writer_error = finalize_z_stack_result(stack_result, "complete")
                if (
                    writer_error is not None
                    or merged.status != "complete"
                    or merged.completed_layers != merged.total_layers
                ):
                    failure_message = merged.message or (
                        "Series writer did not commit every requested Z-stack layer."
                    )
                    if merged.status == "complete":
                        merged = replace(merged, status="failed", message=failure_message)
                    self.signal_acquisition_failed.emit(task_id, failure_message)
                return

            if z_scan_enabled:
                if stage is None:
                    raise HardwareError("Z-scan is enabled but no Z stage adapter is available.")
                if not getattr(stage, "is_connected", False):
                    info = stage.connect()
                    emit_status("z_stage_connected", dict(info or {}))
                z_scan_plan = preflight_z_scan_plan(stage, z_scan_config)
                running_orders = list(expected_profile.running_orders)
                z_ro_index, z_ro_name, z_warnings = find_z_scan_running_order(
                    running_orders,
                    wavelength_nm=int(task.laser_wavelength_nm),
                    exposure_preset_ms=int(z_scan_config.exposure_preset_ms),
                    mask_radius_mm=task.mask_radius_mm,
                )
                if z_ro_index is None:
                    raise HardwareError("; ".join(z_warnings) or "No matching z-scan running order found.")
                formal_index_value = pattern_result.metadata.get("running_order_index")
                if formal_index_value is None:
                    raise HardwareError(
                        "Z-scan is enabled but the formal SIM running order has no "
                        "running_order_index."
                    )
                formal_ro_index = int(formal_index_value)
                formal_ro_name = str(pattern_result.metadata.get("running_order_name", ""))
                # The select call may fail after partially changing hardware state,
                # so establish the restore obligation before invoking the adapter.
                formal_restore_pending = True
                try:
                    z_result = slm.select_running_order(z_ro_index)
                    z_scan_pattern_result = _coerce_running_order_pattern_result(z_result, z_ro_index, z_ro_name)
                except Exception as exc:
                    emit_status("slm_repertoire_invalid", {"message": str(exc)})
                    raise
                emit_status(
                    "z_scan_running_order_selected",
                    _running_order_payload(z_result, z_scan_pattern_result, z_ro_index, z_ro_name, z_warnings),
                )
                focus_output_path = payload.get("focus_output_path")
                if focus_output_path is not None:
                    if series_writer is None:
                        emit_focus_warning("Focus diagnostics requested without a series writer.")
                    else:
                        focus_spec = SeriesWriteJob(
                            job_id=f"{task_id}:focus",
                            kind="focus",
                            output_path=Path(focus_output_path),
                            csv_path=(
                                Path(payload["focus_csv_path"])
                                if payload.get("focus_csv_path") is not None
                                else None
                            ),
                            total_layers=int(z_scan_config.num_steps) + 1,
                            frame_shape=(int(task.camera.roi_height), int(task.camera.roi_width)),
                            wavelength_nm=int(task.laser_wavelength_nm),
                            exposure_us=int(z_scan_config.actual_exposure_us),
                            running_order=str(
                                z_scan_pattern_result.metadata.get("running_order_name", "")
                                if z_scan_pattern_result is not None
                                else ""
                            ),
                        )
                        try:
                            series_writer.begin_job(focus_spec)
                        except Exception as diagnostic_error:
                            focus_diagnostics_failed = True
                            emit_focus_warning(f"Focus diagnostics begin failed: {diagnostic_error}")
                        else:
                            focus_writer_started = True
                            focus_diagnostics_enabled = True
                            if position_writer is not None:
                                position_writer.update_run_metadata({"focus_diagnostics_enabled": True})
                            emit_status(
                                "focus_diagnostics_ready",
                                {
                                    "task_id": task_id,
                                    "output_path": str(focus_spec.output_path),
                                    "total_layers": focus_spec.total_layers,
                                },
                            )
            _raise_if_cancelled(stop_event)
            # 6) prepare-only 路径：到这里就算完成；返回前广播"patterns_prepared"事件。
            if payload.get("prepare_only"):
                restore_formal_running_order()
                prepared_payload = {
                    "task_id": task_id,
                    "running_order_name": task.running_order_name,
                    "pattern_files": list(task.pattern_files),
                    "handles": list(pattern_result.handles),
                    "metadata": dict(pattern_result.metadata),
                }
                emit_status("patterns_prepared", prepared_payload)
                self.signal_prepare_ready.emit(task_id, prepared_payload)
                return
            # 7) 正式采集路径：调 ``run_single_acquisition``，由它负责 9 帧硬件流程。
            with record_scope(payload):
                batch = run_single_acquisition(
                    task=task,
                    daq_config=daq_config,
                    pattern_result=pattern_result,
                    camera=camera,
                    slm=slm,
                    daq=daq,
                    waveform_builder=waveform_builder,
                    task_id=task_id,
                    on_status=emit_status,
                    stop_event=stop_event,
                    stage_adapter=stage,
                    z_scan_config=z_scan_config if z_scan_enabled else None,
                    z_scan_pattern_result=z_scan_pattern_result,
                    formal_running_order_restore=restore_formal_running_order,
                    on_focus_frame=on_focus_frame if focus_writer_started else None,
                    position_record_sink=position_writer,
                    z_scan_plan=z_scan_plan,
                    **({'slm_wrap_qualification': wrap_qualification} if wrap_qualification else {}),
                )
            objective_id = payload.get("objective_id")
            if objective_id is not None:
                batch.metadata["objective_id"] = objective_id
            restore_formal_running_order()
            finalize_focus_diagnostics("complete")
            try:
                report = finalize_position_records("complete")
            except Exception as record_error:
                # A report finalization failure must not discard a completed SIM9.
                setattr(record_error, "completed_batch", batch)
                raise
            if report is not None:
                batch.metadata["z_position_report"] = report
            self.signal_acquisition_ready.emit(batch)
            self.signal_acquisition_summary_ready.emit(_acquisition_summary_payload(batch))
        except AcquisitionCancelled as exc:
            # 8a) 取消路径：广播 ``acquisition_cancelled``，不发 failed 信号，
            #     便于 GUI 区分"用户主动停"和"硬件出错"。
            finalize_focus_diagnostics("cancelled", str(exc))
            terminal_message = finish_position_error(exc, "cancelled")
            if is_z_stack and not z_stack_terminal_emitted:
                base = make_empty_z_stack_result("cancelled", str(exc))
                merged, writer_error = finalize_z_stack_result(base, "cancelled", str(exc))
                if writer_error is not None or merged.status == "failed":
                    self.signal_acquisition_failed.emit(task_id, merged.message)
                    return
            try:
                restore_formal_running_order("running_order_restored_after_cancel")
            except Exception as restore_exc:
                message = f"{exc}\n{restore_exc}"
                self.signal_acquisition_failed.emit(task_id, message)
                return
            if position_report is not None and position_report["save_status"] == "failed":
                self.signal_acquisition_failed.emit(task_id, terminal_message)
                return
            message = terminal_message or "Acquisition cancelled."
            emit_status("acquisition_cancelled", {"task_id": task_id, "message": message})
            self.signal_acquisition_cancelled.emit(task_id, message)
        except Exception as exc:
            # 8b) 失败路径：附上完整 traceback，让 GUI 弹错误对话框时可让用户复制。
            original_traceback = traceback.format_exc()
            finalize_focus_diagnostics("failed", str(exc))
            terminal_message = finish_position_error(exc, "failed")
            if is_z_stack and not z_stack_terminal_emitted:
                base = make_empty_z_stack_result("failed", str(exc))
                merged, _writer_error = finalize_z_stack_result(base, "failed", str(exc))
                self.signal_acquisition_failed.emit(
                    task_id,
                    f"{merged.message}\n{original_traceback}",
                )
                return
            try:
                restore_formal_running_order("running_order_restored_after_failure")
            except Exception as restore_exc:
                self.signal_acquisition_failed.emit(
                    task_id,
                    f"{exc}\n{restore_exc}\n{original_traceback}",
                )
                return
            self.signal_acquisition_failed.emit(task_id, f"{terminal_message}\n{original_traceback}")
        finally:
            if position_writer is not None and position_report is None:
                try:
                    finalize_position_records("failed", "Acquisition ended before normal report finalization")
                except Exception:
                    logger.warning("Position report finalization failed.", exc_info=True)
            if is_z_stack and slm_preflight_passed and payload.get("record_percent") is None:
                try:
                    camera.disarm()
                except Exception:
                    logger.warning("Failed to disarm camera during Z-stack worker cleanup.", exc_info=True)
                low_confirmed = False
                try:
                    daq.set_all_low(daq_config.device_name)
                except Exception:
                    logger.warning("Failed to set DAQ low during Z-stack worker cleanup.", exc_info=True)
                else:
                    low_confirmed = True
                emit_status("sim9_z_stack_daq_cleanup", {
                    "task_id": task_id, "daq_device": daq_config.device_name, "low_confirmed": low_confirmed,
                })


    def _finish_position_report(
        self,
        writer: ZPositionAsyncWriter,
        result: dict[str, Any],
        *,
        task_id: str,
        report: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if report is None:
            report = writer.finalize(result)
        if not report.get("writer_finished", False):
            self.signal_status_changed.emit("z_position_report_finalizing", {
                "task_id": task_id, "message": "Waiting for the position report writer to finish.",
            })
            # Keep the acquisition worker active until the report writer exits.
            while not writer.wait_for_terminal(timeout_s=0.25):
                pass
            report = writer.report()
        self.signal_status_changed.emit(
            "z_position_report_saved" if report["save_status"] == "saved" else "z_position_report_failed",
            {"task_id": task_id, **report},
        )
        return report

    def _run_widefield(self, payload: dict[str, Any], *, cleanup_only: bool) -> None:
        task_id = payload["task_id"]
        cleanup: WidefieldCleanup = payload["cleanup"]
        if cleanup_only:
            message = ""
            try:
                cleanup.retry()
            except Exception as exc:
                message = str(exc)
            self.signal_widefield_result_ready.emit({
                "task_id": task_id, "cleanup_only": True, "message": message,
            })
            return

        task: SimTaskConfig = payload["task"]
        camera = payload["camera_adapter"]
        slm = payload["slm_adapter"]
        daq_config = payload["daq_config"]
        stage = payload["stage_adapter"]
        z_config = payload["z_scan_config"]
        stop_event = payload["stop_event"]
        output_path = Path(payload["output_path"])
        writer = payload["series_writer"]
        writer_started = False
        position_writer: ZPositionAsyncWriter | None = None
        total_layers = z_config.num_steps + 1 if z_config.enabled else 1
        result = ZStackAcquisitionResult(
            task_id=task_id, requested_z_um=(), measured_z_um=(), completed_layers=0,
            total_layers=total_layers, layer_shape=None, status="failed",
        )
        try:
            _raise_if_cancelled(stop_event)
            if not camera.is_connected() or not slm.is_connected():
                raise HardwareError("宽场采集需要连接 SIM 相机和 SLM。")
            z_plan = None
            if z_config.enabled:
                if stage is None:
                    raise HardwareError("宽场层扫需要 ZDrive。")
                report_dir = _position_report_directory(output_path.parent, task_id)
                position_writer = ZPositionAsyncWriter(report_dir, {
                    "task_id": task_id,
                    "acquisition_mode": "widefield",
                    "z_scan_config": asdict(z_config),
                    "z_stack_output_path": str(output_path),
                })
                position_writer.start()
                self.signal_status_changed.emit(
                    "z_position_report_ready", {"task_id": task_id, "output_directory": str(report_dir)},
                )
                _raise_if_cancelled(stop_event)
                if not stage.is_connected:
                    self.signal_status_changed.emit("z_stage_connected", dict(stage.connect() or {}))
                _raise_if_cancelled(stop_event)
                z_plan = preflight_z_scan_plan(stage, z_config)
            _raise_if_cancelled(stop_event)
            cleanup.prepare_camera()
            applied = camera.apply_config(task.camera) or {}
            _apply_camera_result_to_config(task.camera, applied)
            self.signal_status_changed.emit("camera_config_applied", {
                **applied, "camera_config": dict(task.camera.__dict__),
            })
            _raise_if_cancelled(stop_event)
            writer.begin_job(SeriesWriteJob(
                job_id=task_id, kind="widefield", output_path=output_path,
                total_layers=total_layers,
                frame_shape=(task.camera.roi_height, task.camera.roi_width),
                wavelength_nm=task.laser_wavelength_nm, exposure_us=task.camera.exposure_us,
                running_order="Test Pattern",
            ))
            writer_started = True
            with record_scope(payload):
                result = run_widefield_acquisition(
                    task=task, daq_config=daq_config, camera=camera, slm=slm,
                    daq=payload["daq_adapter"], cleanup=cleanup, layer_sink=writer,
                    waveform_builder=payload["waveform_builder"], task_id=task_id,
                    stop_event=stop_event, stage_adapter=stage, z_scan_config=z_config,
                    z_scan_plan=z_plan, position_record_sink=position_writer, on_status=self.signal_status_changed.emit,
                )
        except (ZStackAcquisitionCancelled, ZStackAcquisitionFailed) as exc:
            result = exc.partial_result
        except AcquisitionCancelled as exc:
            result = replace(result, status="cancelled", message=str(exc))
        except Exception as exc:
            logger.warning("Widefield acquisition failed for %s", task_id, exc_info=True)
            result = replace(result, status="failed", message=str(exc))

        if writer_started:
            try:
                saved = _finalize_series_writer(writer, result.status, message=result.message)
                committed = saved.completed_layers
                status = saved.outcome
                message = saved.message or result.message
                if saved.spool_path is not None and status == "failed":
                    message = f"{message}\n已保留的临时图像目录：{saved.spool_path}".strip()
                if result.status == "complete" and (status != "complete" or committed != total_layers):
                    status = "failed"
                    message = message or "宽场 TIFF 未保存所有采集层。"
                result = replace(
                    result, status=status, message=message, completed_layers=committed,
                    measured_z_um=result.measured_z_um[:committed],
                    output_paths=tuple(str(path) for path in saved.output_paths),
                )
            except Exception as exc:
                logger.warning("Widefield TIFF finalization failed for %s", task_id, exc_info=True)
                result = replace(result, status="failed", message=(
                    f"{result.message}\n宽场 TIFF 保存失败：{exc}".strip()
                ))
        if position_writer is not None:
            try:
                report = self._finish_position_report(
                    position_writer, {
                        "status": result.status,
                        "error": result.message,
                        "return_outcome": result.return_outcome.as_dict(),
                        "actual_image_outputs": list(result.output_paths),
                    },
                    task_id=task_id,
                )
                if report["save_status"] != "saved":
                    raise ZPositionSaveError("; ".join(report["errors"]) or "Position report incomplete")
            except Exception as exc:
                logger.warning("Widefield position report finalization failed for %s", task_id, exc_info=True)
                result = replace(result, status="failed", message=(
                    f"{result.message}\nZ 位置报告保存失败：{exc}".strip()
                ))
        self.signal_widefield_result_ready.emit({"task_id": task_id, "result": result})


def _raise_if_cancelled(stop_event: Any | None) -> None:
    """worker 内部"快速取消"助手；与 ``acquisition_core._raise_if_cancelled`` 语义相同。"""
    if stop_event is not None and stop_event.is_set():
        raise AcquisitionCancelled("Acquisition cancelled.")


def _apply_camera_result_to_config(config: CameraConfig, result: dict[str, Any]) -> None:
    """把相机实际接受的位深和 ROI 回写到任务配置。

    用途：
        DCAM 可能根据传感器边界把 ROI 调整到对齐位置；如果不回写 task.camera，
        后续摘要/UI 显示的会是用户原始请求，与硬件实际生效不一致。
    """
    # 1) bit_depth：DCAM 可能 fallback 到接近的合法值（如 12 → 16）。
    if result.get("applied_bit_depth") is not None:
        config.bit_depth = int(result["applied_bit_depth"])
    # 2) applied_roi：相机回报实际接受的 (x, y, width, height)；逐字段回写。
    applied_roi = result.get("applied_roi")
    if isinstance(applied_roi, dict):
        config.roi_x = int(applied_roi.get("x", config.roi_x))
        config.roi_y = int(applied_roi.get("y", config.roi_y))
        config.roi_width = int(applied_roi.get("width", config.roi_width))
        config.roi_height = int(applied_roi.get("height", config.roi_height))


def _matching_camera_timing_recommendation(
    runtime_timing: dict[str, Any] | None,
    camera_config: CameraConfig,
) -> Any | None:
    """只返回与当前相机配置完整签名一致的运行时 recommendation。"""
    if not isinstance(runtime_timing, dict) or not isinstance(
        runtime_timing.get("camera_config"), dict
    ):
        return None
    try:
        if camera_config_signature(runtime_timing) != camera_config_signature(camera_config):
            return None
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
        return None
    return runtime_timing.get("recommended_inter_frame_gap_us")


def _coerce_running_order_pattern_result(
    result: dict[str, Any],
    ro_index: int,
    ro_name: str,
) -> PatternPreparationResult:
    """把 SLM RO 选择结果规整成统一的 ``PatternPreparationResult``。

    用途：
        ``select_running_order`` 不同 adapter 实现可能直接返回
        ``PatternPreparationResult``，也可能只返回元数据字典；本函数把后者补全
        为标准 PatternPreparationResult，下游 acquisition_core 才能直接消费。
    """
    verify_running_order_selection(result, ro_index, ro_name)
    # 1) 如果 adapter 已直接返回 PatternPreparationResult，直接转交。
    pattern_result = result.get("pattern_result")
    if isinstance(pattern_result, PatternPreparationResult):
        return pattern_result
    # 2) 否则用 (ro_index, ro_name) 自行构造一个：handles=[-1] 表示 RO 模式无显式句柄。
    return PatternPreparationResult(
        pattern_files=[ro_name] * 9,
        handles=[-1],
        prepared_at=0.0,
        metadata={
            "mode": "running_order",
            "running_order_index": ro_index,
            "running_order_name": ro_name,
        },
    )


def _running_order_payload(
    result: dict[str, Any],
    pattern_result: PatternPreparationResult,
    ro_index: int,
    ro_name: str,
    warnings: list[str],
) -> dict[str, Any]:
    """把 Running Order 选择结果整理成 GUI 状态信号可直接显示的 payload 字典。"""
    return {
        **dict(result),
        "running_order_index": ro_index,
        "running_order_name": ro_name,
        "warnings": list(warnings),
        "handles": list(pattern_result.handles),
        "prepared_at": pattern_result.prepared_at,
    }


# Controller 是 GUI 与 worker 的桥：负责组装 payload、管理 stop_event 和转发结果信号。
class SimAcquisitionController(QObject):
    """采集控制门面，向 GUI 提供 prepare、run、stop 等异步操作。

    职责：
        - 创建并管理一对 ``QThread`` + ``SimAcquisitionWorker``。
        - 持有相机/SLM/DAQ/位移台四个 adapter，让集成主界面的 SLM 连接、live 预览和
          DAQ 诊断测试（``daq_testing.DaqTestRunner``）共享同一份硬件连接。
        - 维护 ``stop_event`` 字典，把 ``stop()`` 转发到所有活跃 task。
        - 把 worker 的状态/结果/失败/取消信号转发到 GUI。
        - 提供 prepare-only 与正式采集两套入口。

    协作：
        - 由 GUI 顶层 SimControlWindow 或 ``control_wangbo/main.py`` 单例持有。
        - 通过 ``backend.simulation_mode`` 决定 ``_create_adapters`` 走真实
          还是仿真路径。
    """
    signal_status_changed = pyqtSignal(str, dict)
    signal_acquisition_ready = pyqtSignal(object)
    signal_acquisition_summary_ready = pyqtSignal(dict)
    signal_acquisition_failed = pyqtSignal(str, str)
    signal_acquisition_cancelled = pyqtSignal(str, str)
    signal_z_scan_progress = pyqtSignal(int, int, float, float)
    signal_z_scan_complete = pyqtSignal(float, object)
    signal_z_stack_progress = pyqtSignal(dict)
    signal_z_stack_result_ready = pyqtSignal(object)
    signal_widefield_result_ready = pyqtSignal(dict)
    # 关闭握手在 controller 的后台 reaper 完成 adapter / writer 收尾后发出。
    signal_shutdown_finished = pyqtSignal()
    signal_shutdown_timeout = pyqtSignal()
    # 跨线程信号：把 payload 投递给 worker 的 ``slot_start``。
    signal_start_worker = pyqtSignal(object)

    def __init__(
        self,
        backend: BackendConfig | None = None,
        parent: QObject | None = None,
        *,
        red_laser_nm: int = DEFAULT_RED_LASER_NM,
        z_stack_writer: Any | None = None,
        z_stack_writer_factory: Callable[[], Any] | None = None,
        position_writer_factory: Callable[..., Any] | None = None,
        app_config: AppConfig | None = None,
    ):
        # 1) 调父类构造；让 controller 挂在 parent 上便于自动清理。
        super().__init__(parent)
        # 2) backend 缺省 → 用默认配置（非仿真模式 + 空 SDK 路径）。
        self.backend = backend or (app_config.backend if app_config is not None else BackendConfig())
        self._aotf_session: AotfLiveSession | None = None
        self._aotf_config = None
        self._aotf_wiring = None
        if app_config is not None:
            validate_aotf_installation(app_config)
            if app_config.aotf is not None:
                if self.backend != app_config.backend or red_laser_nm != app_config.red_laser_nm:
                    raise HardwareError("AOTF controller backend or red wavelength does not match this machine.")
                self._aotf_config = app_config.aotf
                self._aotf_wiring = copy.deepcopy(app_config.daq)
        # 机器红光身份必须来自 AppConfig，不能由 task 波长反推；启动任务时
        # 原样写入 validation AppConfig，让统一配置校验负责拒绝 638/647 机器身份冲突。
        self.red_laser_nm = int(red_laser_nm)
        self.repertoire_profile: SlmRepertoireProfile | None = None
        # 3) 单实例波形 builder，避免每次采集都重建。
        self.waveform_builder = NIDaqWaveformBuilder()
        # 4) 创建相机/SLM/DAQ/位移台 4 个 adapter（真实 or 仿真，由 backend.simulation_mode 决定）。
        (
            self.camera_adapter,
            self.slm_adapter,
            self.daq_adapter,
            self.stage_adapter,
        ) = self._create_adapters(self.backend)
        # 5) 默认 DAQ/相机/图案配置；后续 GUI 会通过 ``apply_*`` 覆盖。
        self.daq_config = DaqLineConfig()
        if self._aotf_config is not None:
            # Keep the commissioned device, mapping and calibration separate
            # from mutable GUI settings; only task presets are sampled later.
            self.daq_config = copy.deepcopy(self._aotf_wiring)
            self.daq_adapter = wrap_aotf_daq(self.daq_adapter, copy.deepcopy(app_config))
            self._aotf_session = AotfLiveSession(self.daq_adapter)
        self.camera_config = CameraConfig()
        self.z_scan_config = ZScanConfig()
        self.reconstruction_config = ReconstructionConfig()
        self.pattern_result = PatternPreparationResult()
        # 6) 记录相机最近一次回报的 timing 信息（含 recommended_inter_frame_gap_us）。
        self._latest_camera_timing: dict[str, Any] = {}
        # 7) shutdown 与 stop_event 簿记：``_active_stop_events`` 按 task_id 索引，
        #    ``_current_stop_event`` 是最近一次启动的 event 引用。
        self._shutdown_requested = False
        self._shutdown_started = False
        self._shutdown_lock = threading.Lock()
        self._shutdown_finished = threading.Event()
        self.shutdown_trace = None
        self._shutdown_reaper: threading.Thread | None = None
        self._active_stop_events: dict[str, threading.Event] = {}
        self._current_stop_event: threading.Event | None = None
        self._widefield_cleanup: WidefieldCleanup | None = None
        self._series_writer = z_stack_writer
        self._series_writer_factory = z_stack_writer_factory or ZStackAsyncWriter
        self._position_writer_factory = position_writer_factory or ZPositionAsyncWriter
        # 7a) immediate-live（找样品）运行态——仅 controller 私有，不落盘（见决策）。
        #     `_immediate_ro_scan` 缓存连接时一次性扫描的全部 RO+激活类型；
        #     `_immediate_ro_indices` 是其中 ACT_IMMEDIATE 的索引集合，供正式选择排除；
        #     `_immediate_live_ro_indices` 进一步收口到 `*_imm_f1..f9/3dir` 命名，供找样品点灯。
        #     `_immediate_live_active` / `_immediate_live_line` 跟踪激光线状态：
        #     先记 line（arming）再 set_line 高，任何失败都能据此 best-effort 拉低。
        self._immediate_ro_scan: list[dict[str, Any]] = []
        self._immediate_ro_indices: set[int] = set()
        self._immediate_live_ro_indices: set[int] = set()
        self._immediate_live_active = False
        self._immediate_live_line: tuple[str, int] | None = None
        self._white_test_pattern_needs_disable = False

        # 8) 创建独立 QThread + worker，绑定一组信号路由，再启动线程。
        self._thread = QThread(self)
        self._worker = SimAcquisitionWorker()
        self._worker.moveToThread(self._thread)
        # 先在 controller 主线程更新签名绑定的 timing 缓存，再向 GUI 转发同一状态。
        self._worker.signal_status_changed.connect(self._handle_worker_status)
        self._worker.signal_acquisition_ready.connect(self.signal_acquisition_ready)
        self._worker.signal_acquisition_summary_ready.connect(self.signal_acquisition_summary_ready)
        self._worker.signal_acquisition_failed.connect(self.signal_acquisition_failed)
        self._worker.signal_acquisition_cancelled.connect(self.signal_acquisition_cancelled)
        self._worker.signal_z_scan_progress.connect(self.signal_z_scan_progress)
        self._worker.signal_z_scan_complete.connect(self.signal_z_scan_complete)
        self._worker.signal_z_stack_progress.connect(self.signal_z_stack_progress)
        self._worker.signal_z_stack_result_ready.connect(self.signal_z_stack_result_ready)
        # 8a) 三个清理钩子：prepare_ready/ready/failed/cancelled 都要从字典里移除 stop_event。
        self._worker.signal_prepare_ready.connect(self._clear_stop_event_for_task)
        self._worker.signal_acquisition_summary_ready.connect(self._clear_stop_event_for_summary)
        self._worker.signal_acquisition_failed.connect(self._clear_stop_event_for_task)
        self._worker.signal_acquisition_cancelled.connect(self._clear_stop_event_for_task)
        self._worker.signal_z_stack_result_ready.connect(self._clear_stop_event_for_z_stack_result)
        self._worker.signal_widefield_result_ready.connect(self._handle_widefield_result)
        # 8b) ``signal_start_worker`` 触发 worker.slot_start；跨线程投递。
        self.signal_start_worker.connect(self._worker.slot_start)
        self._thread.start()

    @pyqtSlot(str, dict)
    def _handle_worker_status(self, status: str, payload: dict[str, Any]) -> None:
        """在转发 worker 状态前同步本次实际相机 timing 缓存。"""
        payload_copy = dict(payload or {})
        if status == "camera_config_applied":
            camera_config = payload_copy.get("camera_config")
            if isinstance(camera_config, dict):
                self._latest_camera_timing = payload_copy
        elif status == "slm_repertoire_invalid":
            self._clear_slm_repertoire()
        self.signal_status_changed.emit(str(status), payload_copy)

    @pyqtSlot(dict)
    def _handle_widefield_result(self, payload: dict[str, Any]) -> None:
        if not self.widefield_cleanup_pending:
            self._widefield_cleanup = None
        self._clear_stop_event_for_task(payload["task_id"])
        self.signal_widefield_result_ready.emit(payload)

    @staticmethod
    def _create_adapters(backend: BackendConfig):
        """根据 ``backend.simulation_mode`` 创建真实或仿真 adapter 四件套。

        返回：
            ``(camera_adapter, slm_adapter, daq_adapter, stage_adapter)`` 元组。
        """
        bundle = create_adapter_bundle(backend)
        return bundle.camera, bundle.slm, bundle.daq, bundle.stage

    def _get_series_writer(self) -> Any:
        """Create the shared asynchronous series writer only when diagnostics need it."""
        if self._series_writer is None:
            self._series_writer = self._series_writer_factory()
        return self._series_writer

    def shutdown(self, *, wait: bool = True, timeout_ms: int = 2000) -> bool:
        """异步停止采集并在后台按生命周期顺序断开硬件。

        ``wait`` 只供旧的同步调用方/测试使用，并且有明确上限；GUI 应传
        ``wait=False``。原生 SDK 调用可能永不返回时，后台 reaper 会保留所有
        adapter/thread 引用，绝不会从另一个线程强行断开正在使用的句柄。
        """
        if self.widefield_cleanup_pending and not self.is_busy and not self._shutdown_requested:
            return False
        self._shutdown_requested = True
        try:
            self.stop()
        except Exception:
            logger.warning("Failed to request stop during controller shutdown.", exc_info=True)
        with self._shutdown_lock:
            if not self._shutdown_started:
                self._shutdown_started = True
                self._thread.quit()
                self._shutdown_reaper = threading.Thread(
                    target=self._finish_shutdown,
                    name="sim-controller-shutdown",
                    daemon=True,
                )
                self._shutdown_reaper.start()
        if wait:
            completed = self._shutdown_finished.wait(max(0.0, float(timeout_ms) / 1000.0))
            if not completed:
                self.signal_status_changed.emit("shutdown_timeout", {})
                self.signal_shutdown_timeout.emit()
            return completed
        return self._shutdown_finished.is_set()

    def _finish_shutdown(self) -> None:
        """后台清理器：等待采集线程结束，再关闭 writer 和硬件 adapter。"""
        trace = self.shutdown_trace
        try:
            with command_trace_scope(trace):
                self._release_hardware()
        finally:
            if trace is not None:
                trace.finish()

    def _release_hardware(self) -> None:
        cleanup_failed = False
        try:
            # 无 timeout 的 wait 发生在 daemon reaper，不会冻结 GUI；若 SDK 永不返回，
            # 此线程及其引用会一直保留，避免并发释放硬件资源。
            with command_stage("等待采集线程退出"):
                self._thread.wait()
            cleanup = self._widefield_cleanup
            if cleanup is not None and cleanup.pending:
                try:
                    cleanup.retry()
                except Exception:
                    cleanup_failed = True
                    logger.error("Keeping SIM hardware connected after widefield cleanup failed.", exc_info=True)
                    return
            if self._series_writer is not None:
                try:
                    self._series_writer.shutdown(timeout=2.0)
                except SeriesWriteTimeout as timeout_error:
                    try:
                        self._series_writer.wait_for_terminal(timeout=2.0)
                    except Exception:
                        logger.warning(
                            "Series writer shutdown timed out and terminal recovery failed: %s",
                            timeout_error,
                            exc_info=True,
                        )
                except RuntimeError:
                    try:
                        self._series_writer.wait_for_terminal(timeout=2.0)
                        self._series_writer.shutdown(timeout=2.0)
                    except Exception:
                        logger.warning("Failed to close series writer during shutdown.", exc_info=True)
                except Exception:
                    logger.warning("Failed to close series writer during shutdown.", exc_info=True)
            try:
                self.stop_immediate_live()
            except Exception:
                cleanup_failed = True
                logger.warning("Keeping SLM connected after illumination cleanup failed.", exc_info=True)
                return
            for name, adapter in (
                ("camera", self.camera_adapter),
                ("SLM", self.slm_adapter),
                ("stage", self.stage_adapter),
            ):
                try:
                    with command_stage(f"断开 {name}"):
                        adapter.disconnect()
                except Exception:
                    logger.warning("Failed to disconnect %s during controller shutdown.", name, exc_info=True)
        finally:
            if cleanup_failed:
                with self._shutdown_lock:
                    self._shutdown_started = False
                self.signal_shutdown_timeout.emit()
            else:
                self._shutdown_finished.set()
                self.signal_shutdown_finished.emit()

    def initialize_hardware(self) -> None:
        """同步初始化相机和 SLM，并广播状态。注：真实硬件可能阻塞数秒。"""
        self._require_widefield_released()
        self.signal_status_changed.emit("hardware_initializing", {})
        self.camera_adapter.initialize()
        self.slm_adapter.initialize()
        self.signal_status_changed.emit("hardware_initialized", {})

    def initialize_camera(self) -> None:
        """仅初始化相机（用于 GUI 中"重连相机"按钮的轻量入口）。"""
        self.camera_adapter.initialize()
        self.signal_status_changed.emit("camera_initialized", {})

    def refresh_available_camera_devices(self) -> list[dict[str, Any]]:
        """刷新 GUI 相机下拉框：返回当前可见的相机列表（不更改连接状态）。"""
        return self.camera_adapter.list_devices()

    def connect_camera(self, device_index: int | None = None, device_label: str = "") -> dict[str, Any]:
        """连接相机并在成功后广播 ``camera_connected`` 状态。"""
        self._require_widefield_released()
        self._latest_camera_timing = {}
        info = self.camera_adapter.connect(device_index=device_index, device_label=device_label)
        self.signal_status_changed.emit("camera_connected", info)
        return info

    def disconnect_camera(self) -> None:
        """断开相机并广播 ``camera_disconnected`` 状态，GUI 据此切换按钮可用性。"""
        self._require_widefield_released()
        if self._aotf_session is not None:
            self.set_aotf_preview_ready(False)
            self.stop_immediate_live()
        try:
            self.camera_adapter.disconnect()
        finally:
            # 即使 SDK 断连报错，也不能再复用与旧连接绑定的 timing。
            self._latest_camera_timing = {}
        self.signal_status_changed.emit("camera_disconnected", {})

    def camera_connection_info(self) -> dict[str, Any]:
        return self.camera_adapter.connection_info()

    def arm_camera(self, frame_count: int = 9) -> None:
        """把相机切到 ``armed`` 状态；正式 SIM9 采集前必须为 9 帧。"""
        self.camera_adapter.arm(frame_count=frame_count)
        self.signal_status_changed.emit("camera_armed", {"frame_count": frame_count})

    def disarm_camera(self) -> None:
        """从 ``armed`` 状态退出；GUI 调试或采集结束后调用。"""
        self.camera_adapter.disarm()
        self.signal_status_changed.emit("camera_disarmed", {})

    def refresh_available_daq_devices(self) -> list[str]:
        """刷新 DAQ 设备下拉：返回 NI MAX 中识别到的设备名列表。"""
        return self.daq_adapter.list_devices(default_device=self.daq_config.device_name)

    def refresh_available_lines(self, device_name: str | None = None) -> list[str]:
        """刷新某 DAQ 设备 port0 的 16 条 line 名，GUI 用于线位下拉的候选项。"""
        selected_device = device_name or self.daq_config.device_name
        return self.daq_adapter.list_port0_lines(device_name=selected_device, default_device=self.daq_config.device_name)

    def apply_daq_config(self, config: DaqLineConfig) -> None:
        """校验并保存 DAQ 线位配置，广播 ``daq_config_applied``。

        副作用：
            ``validate_daq_line_config`` 失败时直接抛 ValueError，GUI 应当捕获并提示用户。
        """
        self._require_widefield_released()
        validate_daq_line_config(config)
        if self._aotf_wiring is not None and config != self._aotf_wiring:
            raise HardwareError("AOTF 接线固定为本机配置，不能在运行时修改。")
        self.daq_config = copy.deepcopy(config) if self._aotf_wiring is not None else config
        self.signal_status_changed.emit("daq_config_applied", {"device_name": config.device_name})

    def apply_camera_config(self, config: CameraConfig) -> dict[str, Any]:
        """把当前 UI 相机参数下发到 adapter，并回传"实际生效"的配置 dict。

        副作用：
            - 调 ``camera.apply_config`` 触发 DCAM 写属性，可能阻塞数十 ms。
            - 把 adapter 回报的 timing 缓存到 ``_latest_camera_timing``，供下次启动 worker 计算有效帧间隔。
        """
        self._require_widefield_released()
        # 1) 触发模式限制：项目目前只支持 external_level。
        if config.trigger_mode != "external_level":
            raise HardwareError("Only external_level trigger mode is supported.")
        # 2) 缓存配置 → 下发 → 回写 → 广播。
        self.camera_config = config
        result = self.camera_adapter.apply_config(config) or {}
        _apply_camera_result_to_config(config, result)
        payload = {"camera_config": dict(config.__dict__), **dict(result)}
        self._latest_camera_timing = dict(payload)
        self.signal_status_changed.emit("camera_config_applied", payload)
        if bool(result.get("timing_fallback_used")):
            self.signal_status_changed.emit(
                "camera_timing_fallback_warning",
                {
                    "message": str(
                        result.get("timing_fallback_reason")
                        or "Camera timing properties are unavailable; using 50 ms fallback."
                    ),
                    **dict(payload),
                },
            )
        return dict(result)

    def refresh_available_slm_devices(self) -> list[dict[str, str]]:
        """刷新 SLM 设备下拉：返回 WinUSB 总线上可见的 R11 设备列表。"""
        return self.slm_adapter.list_devices()

    def connect_slm(
        self, device_path: str | None = None, *, identify_patterns: bool = True,
    ) -> dict[str, Any]:
        """连接 SLM。未确认 DAQ 低电平时可先连接，等 Refresh 再识别图案。"""
        self._require_widefield_released()
        if self.is_busy or (self.is_immediate_live_engaged and not self.aotf_panel_live_allows_slm_scan):
            raise HardwareError("Stop acquisition and immediate live before connecting SLM.")
        self._clear_slm_repertoire()
        info = self.slm_adapter.connect(device_path=device_path)
        self.signal_status_changed.emit("slm_connected", info)
        if not identify_patterns:
            return info
        profile = self.refresh_slm_repertoire()
        info = {**info, "repertoire_name": profile.repertoire_name,
                "mask_radius_mm": profile.mask_radius_mm, "radius_source": profile.source}
        return info

    def disconnect_slm(self) -> None:
        """断开 SLM；GUI 据此切按钮颜色 + 阻止后续 RO 选择。"""
        self._require_widefield_released()
        self.stop_immediate_live()
        self._clear_slm_repertoire()
        with command_stage("断开 SLM"):
            self.slm_adapter.disconnect()
        self.signal_status_changed.emit("slm_disconnected", {})

    def slm_connection_info(self) -> dict[str, Any]:
        return self.slm_adapter.connection_info()

    def connect_stage(self) -> dict[str, Any]:
        """Connect the Nikon Ti2 ZDrive adapter and broadcast the current position."""
        self._require_widefield_released()
        info = self.stage_adapter.connect()
        self.signal_status_changed.emit("z_stage_connected", dict(info or {}))
        return info

    def disconnect_stage(self) -> None:
        self._require_widefield_released()
        self.stage_adapter.disconnect()
        self.signal_status_changed.emit("z_stage_disconnected", {})

    def get_stage_position_um(self) -> float:
        return float(self.stage_adapter.get_position_um())

    def move_stage_to_um(self, target_um: float) -> None:
        self._require_widefield_released()
        self.stage_adapter.move_z_um(float(target_um))
        self.signal_status_changed.emit("z_stage_moved", {"z_um": float(target_um)})

    def prepare_patterns(self, pattern_files: list[str], device_path: str | None = None) -> PatternPreparationResult:
        """把文件型 9 帧 pattern 编程到 SLM；正式采集应优先用 Running Order 路径。"""
        # 1) 调 adapter.program_patterns，得到包含 handles 的 PatternPreparationResult。
        self.pattern_result = self.slm_adapter.program_patterns(pattern_files, device_path=device_path)
        # 2) 广播状态，便于 GUI 显示 handle 数与准备时间。
        self.signal_status_changed.emit(
            "patterns_prepared",
            {
                "handles": list(self.pattern_result.handles),
                "prepared_at": self.pattern_result.prepared_at,
            },
        )
        return self.pattern_result

    @property
    def mask_radius_mm(self) -> float | None:
        profile = self.repertoire_profile
        return profile.mask_radius_mm if profile is not None else None

    def _clear_slm_repertoire(self) -> None:
        self.repertoire_profile = None
        self.pattern_result = PatternPreparationResult()
        self._immediate_ro_scan = []
        self._immediate_ro_indices = set()
        self._immediate_live_ro_indices = set()

    def invalidate_slm_repertoire(self, message: str = "") -> None:
        if self.is_immediate_live_engaged:
            try:
                self.stop_immediate_live()
            except Exception:
                logger.warning("Failed to stop immediate illumination after SLM patterns became invalid.", exc_info=True)
        self._clear_slm_repertoire()
        self.signal_status_changed.emit("slm_repertoire_invalid", {"message": message})

    def refresh_slm_repertoire(self) -> SlmRepertoireProfile:
        """Identify current board patterns while idle, clearing stale selections first."""
        if self.is_busy or (self.is_immediate_live_engaged and not self.aotf_panel_live_allows_slm_scan):
            raise HardwareError("Stop acquisition and immediate live before refreshing SLM patterns.")
        self._clear_slm_repertoire()
        try:
            profile = read_slm_repertoire(self.slm_adapter)
        except Exception as exc:
            self.invalidate_slm_repertoire(str(exc))
            raise HardwareError(f"SLM patterns could not be identified. Click Refresh. {exc}") from exc
        self.repertoire_profile = profile
        self.signal_status_changed.emit("slm_repertoire_ready", {
            "repertoire_name": profile.repertoire_name,
            "mask_radius_mm": profile.mask_radius_mm, "source": profile.source,
        })
        return profile

    def require_slm_repertoire(self) -> SlmRepertoireProfile:
        """Return the identified runtime snapshot without issuing SDK commands."""
        if not self.slm_adapter.is_connected() or self.repertoire_profile is None:
            raise HardwareError("SLM patterns have not been identified. Connect SLM or click Refresh.")
        return self.repertoire_profile

    def validate_slm_repertoire(self) -> SlmRepertoireProfile:
        try:
            return validate_slm_repertoire(self.slm_adapter, self.require_slm_repertoire())
        except Exception as exc:
            self.invalidate_slm_repertoire(str(exc))
            raise HardwareError(f"SLM patterns require Refresh. {exc}") from exc

    def select_running_order_for_task(self, wavelength_nm: int, exposure_us: int) -> dict[str, Any]:
        """按任务波长 + 曝光自动选择预烧录 Running Order 并写入 controller。

        抛出：
            ``HardwareError``：没匹配到 RO 或 SLM 未连接时；GUI 据此弹错误对话框。
        """
        # 1) 枚举 SLM 上烧录的 RO 列表 → 调命名解析器找出最佳匹配；显式排除找样品 immediate RO。
        if self.is_busy or self.is_immediate_live_engaged:
            raise HardwareError("Stop acquisition and immediate live before selecting a formal Running Order.")
        profile = self.validate_slm_repertoire()
        self.pattern_result = PatternPreparationResult()
        running_orders = list(profile.running_orders)
        ro_index, ro_name, warnings = find_best_running_order(
            running_orders,
            wavelength_nm=int(wavelength_nm),
            exposure_us=int(exposure_us),
            exclude_indices=set(self._immediate_ro_indices),
            mask_radius_mm=self.mask_radius_mm,
        )
        if ro_index is None:
            raise NoMatchingFormalRunningOrder("; ".join(warnings) or "No matching SLM running order found.")
        # 2) 把选中的 RO 写到 SLM；返回值可能包含 PatternPreparationResult 或仅元数据。
        # 3) 规整成统一 PatternPreparationResult；下游 acquisition_core 才能消费。
        try:
            result = self.slm_adapter.select_running_order(ro_index)
            pattern_result = _coerce_running_order_pattern_result(result, ro_index, ro_name)
        except Exception as exc:
            self.invalidate_slm_repertoire(str(exc))
            raise
        self.pattern_result = pattern_result
        # 4) 打包 GUI 显示用 payload 并广播。
        payload = _running_order_payload(result, self.pattern_result, ro_index, ro_name, warnings)
        self.signal_status_changed.emit("running_order_selected", payload)
        return payload

    # ---- immediate-live（找样品）支持 -------------------------------------
    # 注意：以下 4 个方法只驱动「找样品」用的 immediate RO + 激光线，绝不能与正式
    # 采集/诊断波形并存——``NIDaqAdapter.set_line`` 是整 port 写入（拉高一路会把其余
    # SIM TTL 写 0）。调用方（主 GUI）负责在采集/诊断入口先 ``stop_immediate_live``。

    def refresh_immediate_running_orders(self) -> list[dict[str, Any]]:
        """连接后扫描全部 RO+激活类型并缓存；返回可用于找样品的 ``ACT_IMMEDIATE`` 列表。

        只在后台连接 worker 里调用（逐个 select 读 activation type，有 USB 往返）。
        缓存供 GUI 线程纯读（``list_immediate_running_orders``）与正式选择排除使用。
        """
        if self.is_busy or (self.is_immediate_live_engaged and not self.aotf_panel_live_allows_slm_scan):
            raise HardwareError("Stop acquisition and immediate live before scanning SLM patterns.")
        self.validate_slm_repertoire()
        try:
            scan = list(self.slm_adapter.list_running_orders_with_activation())
            profile = self.validate_slm_repertoire()
            if tuple((int(item["index"]), str(item["name"])) for item in scan) != profile.running_orders:
                raise HardwareError("SLM patterns changed during activation scan. Click Refresh.")
        except Exception as exc:
            self.invalidate_slm_repertoire(str(exc))
            raise
        self._immediate_ro_scan = scan
        self._immediate_ro_indices = {
            int(item["index"]) for item in scan if item.get("is_immediate")
        }
        self._immediate_live_ro_indices = {
            int(item["index"])
            for item in scan
            if item.get("is_immediate")
            and self._preview_ro_item_from_scan(item) is not None
        }
        return self._immediate_running_orders_from_cache()

    def _preview_ro_item_from_scan(self, item: dict[str, Any]) -> dict[str, Any] | None:
        name = str(item.get("name", ""))
        parsed = _parse_immediate_live_ro_name(name)
        if parsed is None or mask_radius_from_running_order_name(name) != self.mask_radius_mm:
            return None
        enriched = dict(item)
        enriched["parsed_wavelength_nm"] = int(parsed["wavelength_nm"])
        enriched["preview_slot"] = str(parsed["slot"])
        enriched["selectable"] = bool(item.get("is_immediate"))
        if not item.get("is_immediate"):
            enriched["diagnostic"] = (
                f"{name}: activation_type={_activation_type_label(item.get('activation_type'))}, "
                "not ACT_IMMEDIATE; set this Running Order to immediate in MetroCon, "
                "then compile and Send to board."
            )
        return enriched

    def _immediate_running_orders_from_cache(self, *, include_inactive_preview: bool = False) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        for item in self._immediate_ro_scan:
            enriched = self._preview_ro_item_from_scan(item)
            if enriched is None:
                continue
            if not include_inactive_preview and not item.get("is_immediate"):
                continue
            items.append(enriched)
        return items

    def list_immediate_running_orders(self, wavelength_nm: int | None = None) -> list[dict[str, Any]]:
        """纯读缓存返回可用于找样品的 immediate RO 列表；不在此重新访问 SLM。

        每项附 ``parsed_wavelength_nm``（前导波长，解析不出为 None）。传 ``wavelength_nm``
        时附 ``selectable``（当前波长匹配才为 True；638 可接受旧 647 RO），由 GUI 决定 enable/disable；
        解析不出波长的项 ``selectable=False``（不可激活，避免错配激光线）。
        """
        items = self._immediate_running_orders_from_cache()
        if wavelength_nm is None:
            return items
        target = int(wavelength_nm)
        for item in items:
            parsed = item.get("parsed_wavelength_nm")
            item["selectable"] = bool(item.get("is_immediate")) and immediate_live_wavelength_matches(
                parsed,
                target,
            )
        return items

    def list_immediate_dropdown_running_orders(self) -> list[dict[str, Any]]:
        """返回找样品下拉的展示项，包含命名正确但未烧成 immediate 的诊断项。"""
        return self._immediate_running_orders_from_cache(include_inactive_preview=True)

    def immediate_running_order_warnings(self, wavelength_nm: int | None = None) -> list[str]:
        """列出命名正确但当前不可用于找样品的 RO，供 GUI 连接成功后提示。"""
        warnings: list[str] = []
        target = int(wavelength_nm) if wavelength_nm is not None else None
        for item in self.list_immediate_dropdown_running_orders():
            parsed = item.get("parsed_wavelength_nm")
            if target is not None and not immediate_live_wavelength_matches(parsed, target):
                continue
            diagnostic = item.get("diagnostic")
            if diagnostic:
                warnings.append(str(diagnostic))
        return warnings

    @property
    def live_laser_enabled(self) -> bool:
        return bool(self._aotf_session is not None and self._aotf_session.enabled)

    @property
    def confirmed_live_laser_wavelength_nm(self) -> int | None:
        if not self.live_laser_enabled or self._shutdown_requested:
            return None
        return self.daq_adapter.confirmed_live_output_nm

    @property
    def aotf_pattern_wavelength_nm(self) -> int | None:
        return None if self._aotf_session is None else self._aotf_session.pattern_nm

    @property
    def aotf_standalone_wavelength_nm(self) -> int | None:
        return None if self._aotf_session is None else self._aotf_session.standalone_nm

    @property
    def aotf_panel_live_allows_slm_scan(self) -> bool:
        session = self._aotf_session
        return bool(
            session is not None and session.panel_manual and session.enabled
            and session.pattern_nm is None and self.daq_config == self._aotf_wiring
            and not self._immediate_live_active and not self._white_test_pattern_needs_disable
            and not self.aotf_shutdown_pending and not self._shutdown_requested
        )

    @property
    def aotf_shutdown_pending(self) -> bool:
        return bool(self._aotf_session is not None and self.daq_adapter.shutdown_pending)

    def set_aotf_preview_ready(self, ready: bool) -> None:
        """First-frame interlock. The preview owner separately queues off on stop."""
        if self._aotf_session is not None:
            event = self._aotf_session.preview_ready
            if ready:
                event.set()
                if self.aotf_standalone_wavelength_nm is not None and not self._aotf_session.panel_manual:
                    try:
                        self.abort_aotf_live()
                    except Exception:
                        logger.exception("Unable to confirm standalone AOTF shutdown when preview became ready")
            else:
                event.clear()

    def check_aotf_live_health(self) -> None:
        """Called from the GUI heartbeat. Only the DAQ owns emergency I/O."""
        if self._aotf_session is not None:
            self.daq_adapter.check_live_health()

    def fail_aotf_live_command(self) -> None:
        if self.live_laser_enabled:
            self.daq_adapter.latch_live_failure()
        elif self.aotf_standalone_wavelength_nm is not None:
            self.daq_adapter.latch_live_failure(pending_arm=True)

    def abort_aotf_live(self) -> None:
        if self._aotf_session is not None:
            self._aotf_session.off()

    def set_live_laser(
        self, wavelength_nm: int, enabled: bool, percent: float, *,
        cancel_event: threading.Event | None = None,
    ) -> bool:
        """Manual arm, separate from displayed pattern. Off never clears an SLM pattern."""
        session = self._aotf_session
        if session is None:
            raise HardwareError("Live Laser requires an AOTF configuration.")
        if not enabled:
            session.off()
            return False
        if session.standalone_nm is not None:
            raise HardwareError("先关闭独立激光，再启用预览激光。")
        self._require_widefield_released()
        if self.is_busy or self._shutdown_requested:
            raise HardwareError("Live Laser unavailable during acquisition or shutdown.")
        try:
            if not self.slm_adapter.is_connected() or self.daq_config != self._aotf_wiring:
                raise HardwareError("Check the SLM connection and local AOTF wiring.")
        except Exception:
            if not self.aotf_shutdown_pending:
                session.off()
            raise
        return session.set_power(wavelength_nm, percent, cancel_event)

    def set_manual_live_laser(
        self, wavelength_nm: int, enabled: bool, percent: float, *,
        cancel_event: threading.Event | None = None,
    ) -> bool:
        """Settings owns output; a camera frame or SLM pattern is not required."""
        return self.set_standalone_laser(
            wavelength_nm, enabled, percent, cancel_event=cancel_event, panel_manual=True,
        )

    def set_standalone_laser(
        self, wavelength_nm: int, enabled: bool, percent: float, *,
        cancel_event: threading.Event | None = None, panel_manual: bool = False,
    ) -> bool:
        """Manual AOTF output; caller must be the command lane."""
        session = self._aotf_session
        if session is None:
            raise HardwareError("Standalone laser requires an AOTF configuration.")
        if not enabled:
            if panel_manual or session.standalone_nm is not None or (self.aotf_shutdown_pending and session.pattern_nm is None):
                session.off()
            return False
        self._require_widefield_released()
        if self.is_busy or self._shutdown_requested:
            raise HardwareError("采集或关机期间不能启用独立激光。")
        if panel_manual and session.pattern_nm not in (None, wavelength_nm):
            session.off()
            raise HardwareError("The SLM pattern does not match the selected wavelength.")
        if self._immediate_live_line is not None or (not panel_manual and (
            self._immediate_live_active or self._white_test_pattern_needs_disable
        )):
            raise HardwareError("先退出 SLM 图案，再启用独立激光。")
        if self.daq_config != self._aotf_wiring:
            if session.standalone_nm is not None and not self.aotf_shutdown_pending:
                session.off()
            raise HardwareError("检查本机 AOTF 接线配置。")
        return session.set_standalone_power(wavelength_nm, percent, cancel_event, panel_manual=panel_manual)

    def _aotf_record_percent(self, task: SimTaskConfig) -> int | None:
        if self._aotf_config is None:
            return None
        if self.aotf_shutdown_pending or self.daq_config != self._aotf_wiring:
            raise HardwareError("AOTF 关光未确认或接线已改变。")
        nm = task.laser_wavelength_nm
        percent = task.record_percent
        if percent is None:
            percent = self._aotf_config.record_percent.get(nm, 0)
        self._aotf_config.voltage_for(nm, percent, simulation=self.backend.simulation_mode)
        return percent

    def clear_aotf_live_pattern(
        self, wavelength_nm: int, *, cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        self._require_widefield_released()
        if self._aotf_session is None or self.is_busy or self._shutdown_requested:
            raise HardwareError("SLM pattern change is unavailable.")
        return self._switch_aotf_pattern(wavelength_nm, None, cancel_event, clear=True)

    def _switch_aotf_pattern(
        self, wavelength_nm: int, ro_index: int | None, cancel_event: threading.Event | None,
        *, clear: bool = False,
    ) -> dict[str, Any]:
        session = self._aotf_session
        if session.standalone_nm is not None and not session.panel_manual:
            raise HardwareError("先关闭独立激光，再切换 SLM 图案。")

        def select() -> dict[str, Any]:
            if not self.slm_adapter.is_connected():
                raise HardwareError("Connect an SLM before selecting a pattern.")
            if clear:
                self._clear_white_pattern()
                return {"pattern_cleared": True, "wavelength_nm": wavelength_nm}
            if ro_index is None:
                self._white_test_pattern_needs_disable = True
                with command_stage("启用并回读测试图案"):
                    try:
                        self.slm_adapter.set_white_test_pattern(True)
                    except SlmTestPatternUnsupported:
                        self._white_test_pattern_needs_disable = False
                        raise
                return {"running_order_name": "Test Pattern", "wavelength_nm": wavelength_nm}
            self._clear_white_pattern()
            return self._activate_verified_immediate_ro(ro_index, wavelength_nm, None, cancel_event)

        try:
            if type(wavelength_nm) is not int or (ro_index is not None and type(ro_index) is not int):
                session.off()
                raise HardwareError("Invalid AOTF wavelength or running order.")
            result = session.switch(wavelength_nm, cancel_event, select)
        except Exception as exc:
            self._immediate_live_active = False
            session.pattern_nm = None
            if not self.aotf_shutdown_pending:
                self._cleanup_failed_immediate_activation(exc)
            raise
        if not result:
            self.stop_immediate_live()
            return {}
        self._immediate_live_active = not clear  # pattern ownership, not the power switch
        if clear:
            session.pattern_nm = None
        self.signal_status_changed.emit("immediate_live_activated", result)
        return result

    def _clear_white_pattern(self) -> None:
        if self._white_test_pattern_needs_disable:
            with command_stage("关闭并回读测试图案"):
                self.slm_adapter.set_white_test_pattern(False)
            self._white_test_pattern_needs_disable = False

    @property
    def is_immediate_live_active(self) -> bool:
        return bool(self._immediate_live_active)

    @property
    def is_immediate_live_engaged(self) -> bool:
        """Whether illumination or an SLM override still owns the hardware."""
        return bool(
            self._immediate_live_active
            or self._immediate_live_line is not None
            or self._white_test_pattern_needs_disable
            or self.live_laser_enabled
            or self.aotf_standalone_wavelength_nm is not None
            or self.aotf_shutdown_pending
        )

    def _immediate_laser_line(self, wavelength_nm: int) -> tuple[str, int]:
        role = LASER_ROLE_MAP.get(wavelength_nm)
        if role is None:
            raise HardwareError(f"Unsupported laser wavelength: {wavelength_nm} nm.")
        device, _port, line_index = parse_line_name(getattr(self.daq_config, role))
        return device, int(line_index)

    def _write_immediate_low(self, device: str, *, cancel_event: threading.Event | None = None) -> bool:
        if isinstance(self.daq_adapter, NIDaqAdapter):
            return self.daq_adapter.write_immediate_port(device, cancel_event=cancel_event)
        if cancel_event is not None and cancel_event.is_set():
            return False
        self.daq_adapter.set_all_low(device)
        return True

    def _write_immediate_high(self, device: str, line_index: int, cancel_event: threading.Event | None) -> bool:
        def arm() -> bool:
            # 写高指令发出前登记清理责任。迟到回复或写入异常都不能解除它。
            if cancel_event is not None and cancel_event.is_set():
                return False
            self._immediate_live_line = (device, line_index)
            return True

        with command_stage("DAQ 控制激光"):
            if isinstance(self.daq_adapter, NIDaqAdapter):
                return self.daq_adapter.write_immediate_port(
                    device, line_index=line_index, before_high=arm, cancel_event=cancel_event,
                )
            if not arm():
                return False
            self.daq_adapter.set_line(device, line_index, high=True)
            return True

    def _release_immediate_daq(self) -> None:
        if isinstance(self.daq_adapter, NIDaqAdapter):
            try:
                self.daq_adapter.close_immediate_port()
            except HardwareError:
                # 到此已确认光源安全。仍在回收的子进程持有 DAQ 互锁。
                logger.warning("SLM illumination stopped, but the NI task could not be released.", exc_info=True)

    @contextmanager
    def _switch_immediate_illumination(self) -> Iterator[str | None]:
        """在切图间保留已写低的任务，取消或失败时释放空闲任务。"""
        try:
            with command_stage("关闭旧照明"):
                lowered_device = self._stop_immediate_illumination()
            yield lowered_device
        finally:
            if not self.is_immediate_live_engaged:
                self._release_immediate_daq()

    def _preflight_immediate_daq(
        self, device: str, lowered_device: str | None, cancel_event: threading.Event | None,
    ) -> bool:
        """关旧光已经确认同一端口为低时，直接沿用这次确认。"""
        if lowered_device == device:
            return True
        if lowered_device is not None:
            self._release_immediate_daq()
        try:
            with command_stage("DAQ 写低预检"):
                return self._write_immediate_low(device, cancel_event=cancel_event)
        except Exception as exc:
            raise HardwareError(
                f"DAQ {device}/port0 输出预检失败，未切换图案或开启激光。"
                f"请检查 DAQ 连接、设备名及端口占用。\n{exc}"
            ) from exc

    def _cleanup_failed_immediate_activation(self, error: Exception) -> None:
        try:
            self.stop_immediate_live()
        except Exception as cleanup_error:
            # GUI 根据 engaged 保持互锁，并应同时显示激活错误及关光失败原因。
            raise HardwareError(f"{error}\n关光失败：{cleanup_error}") from cleanup_error

    def _illuminate_immediate_pattern(
        self, device: str, line_index: int, cancel_event: threading.Event | None, result: dict[str, Any],
    ) -> dict[str, Any]:
        try:
            written = self._write_immediate_high(device, line_index, cancel_event)
        except Exception as exc:
            self._cleanup_failed_immediate_activation(exc)
            raise
        if not written or (cancel_event is not None and cancel_event.is_set()):
            self.stop_immediate_live()
            return {}
        self._immediate_live_active = True
        self.signal_status_changed.emit("immediate_live_activated", result)
        return result

    def activate_white_test_pattern(
        self, wavelength_nm: int, *, cancel_event: threading.Event | None = None
    ) -> dict[str, Any]:
        """Set white; only the legacy direct-DIO mode also turns on a laser."""
        self._require_widefield_released()
        if self.is_busy or self._shutdown_requested:
            raise HardwareError("Stop acquisition before activating the SLM test pattern.")
        if self._aotf_session is not None:
            return self._switch_aotf_pattern(wavelength_nm, None, cancel_event)
        if not self.slm_adapter.is_connected():
            raise HardwareError("Connect an SLM before activating the test pattern.")
        wavelength_nm = int(wavelength_nm)
        device, line_index = self._immediate_laser_line(wavelength_nm)
        if cancel_event is not None and cancel_event.is_set():
            return {}

        with self._switch_immediate_illumination() as lowered_device:
            if not self._preflight_immediate_daq(device, lowered_device, cancel_event):
                return {}
            if cancel_event is not None and cancel_event.is_set():
                return {}

            # 全白的 USB 写入也可能先成功再报错，先登记清除覆盖的责任。
            self._white_test_pattern_needs_disable = True
            try:
                with command_stage("启用并回读测试图案"):
                    self.slm_adapter.set_white_test_pattern(True)
            except SlmTestPatternUnsupported:
                self._white_test_pattern_needs_disable = False
                raise
            except Exception as exc:
                self._cleanup_failed_immediate_activation(exc)
                raise
            result = {"running_order_name": "Test Pattern", "wavelength_nm": wavelength_nm}
            return self._illuminate_immediate_pattern(device, line_index, cancel_event, result)

    def activate_immediate_running_order(
        self, ro_index: int, wavelength_nm: int, *, cancel_event: threading.Event | None = None,
        require_dark_aotf: bool = False,
    ) -> dict[str, Any]:
        """选中并激活 immediate RO；AOTF 模式只换图，不自动出光。

        以下点灯和预检 DAQ 的步骤仅针对旧版直连模式。

        controller 级校验（不依赖 GUI 过滤）：``ro_index`` 必须在命名正确且缓存确认为
        immediate-live 的索引内，且其前导波长必须与 ``wavelength_nm`` 兼容（638 可用旧 647 RO）。选中 RO 后会
        再读取本次 ``activation_type``，确认仍为 ``ACT_IMMEDIATE`` 才点灯。
        切图前预检 DAQ 写低。写高前登记 line，写高失败后仍须确认端口已拉低。
        """
        self._require_widefield_released()
        if self.is_busy or self._shutdown_requested:
            raise HardwareError("Stop acquisition before activating immediate live.")
        if require_dark_aotf and (self._aotf_session is None or self.is_immediate_live_engaged):
            # Automatic post-acquisition patterns must never enter the legacy light-on path.
            raise HardwareError("Automatic SLM pattern selection requires an idle, dark AOTF session.")
        if self._aotf_session is not None:
            if ro_index is None:
                if self.aotf_standalone_wavelength_nm is None:
                    self._aotf_session.off()
                raise HardwareError("Missing AOTF running order.")
            return self._switch_aotf_pattern(wavelength_nm, ro_index, cancel_event)
        ro_index = int(ro_index)
        wavelength_nm = int(wavelength_nm)
        if cancel_event is not None and cancel_event.is_set():
            return {}
        with self._switch_immediate_illumination() as lowered_device:
            return self._activate_verified_immediate_ro(ro_index, wavelength_nm, lowered_device, cancel_event)

    def activate_dark_flm_preview_running_order(
        self, ro_index: int, wavelength_nm: int, *, expected_profile: SlmRepertoireProfile,
        expected_daq: DaqLineConfig, cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        """Load an FLM preview pattern after this SIM9 run confirmed its existing all-low write.

        The GUI owns that task-bound acknowledgement and the serial hardware lane.
        This endpoint rechecks the runtime and cannot write NI or acquire a live-laser lease.
        """
        self._require_widefield_released()
        if (self.red_laser_nm != 647 or self._aotf_session is not None or self._shutdown_requested
                or self.is_busy or self.is_immediate_live_engaged):
            raise HardwareError("Automatic dark 3dir requires idle, unilluminated SIM-FLM.")
        if self.repertoire_profile is not expected_profile or self.daq_config != expected_daq:
            raise HardwareError("SIM-FLM repertoire or DAQ configuration changed after the acquisition.")
        return self._activate_verified_immediate_ro(ro_index, wavelength_nm, None, cancel_event, slm_only=True)

    def _activate_verified_immediate_ro(
        self, ro_index: int, wavelength_nm: int, lowered_device: str | None,
        cancel_event: threading.Event | None, *, slm_only: bool = False,
    ) -> dict[str, Any]:
        if cancel_event is not None and cancel_event.is_set():
            return {}
        with command_stage("复核板载图案"):
            self.validate_slm_repertoire()
        if ro_index not in self._immediate_live_ro_indices:
            raise HardwareError(f"RO index {ro_index} is not an immediate running order.")
        entry = next(
            (item for item in self._immediate_ro_scan if int(item.get("index", -1)) == ro_index),
            None,
        )
        ro_name = str((entry or {}).get("name", ""))
        parsed = _parse_immediate_live_ro_name(ro_name)
        if mask_radius_from_running_order_name(ro_name) != self.mask_radius_mm:
            raise HardwareError(f"Immediate RO '{ro_name}' does not match the selected mask radius.")
        parsed_wavelength = None if parsed is None else int(parsed["wavelength_nm"])
        if not immediate_live_wavelength_matches(parsed_wavelength, wavelength_nm):
            raise HardwareError(
                f"Immediate RO '{ro_name}' wavelength ({parsed_wavelength}) does not match "
                f"selected {wavelength_nm} nm; refusing to drive laser."
            )
        if slm_only:
            if parsed is None or parsed["slot"] != "3dir":
                raise HardwareError("Automatic dark selection requires a 3dir Running Order.")
        else:
            device, line_index = self._immediate_laser_line(wavelength_nm)
            if self._aotf_session is None and not self._preflight_immediate_daq(device, lowered_device, cancel_event):
                return {}
        if cancel_event is not None and cancel_event.is_set():
            return {}
        try:
            with command_stage("选择并回读 Running Order"):
                result = self.slm_adapter.select_running_order(ro_index)
            if cancel_event is not None and cancel_event.is_set():
                return {}
            if isinstance(self.slm_adapter, KopinSlmAdapter):
                with command_stage("R11 回读选中索引"):
                    self.slm_adapter.verify_selected_running_order(ro_index)
        except Exception as exc:
            self.invalidate_slm_repertoire(str(exc))
            raise
        selected_name = str(result.get("running_order_name", ro_name))
        if selected_name != ro_name:
            self.invalidate_slm_repertoire("Selected immediate Running Order changed. Click Refresh.")
            raise HardwareError(
                f"Immediate RO index {ro_index} changed from '{ro_name}' to '{selected_name}'; "
                "refresh SLM Running Orders before driving laser."
            )
        activation_type = result.get("activation_type")
        try:
            activation_type_value = int(activation_type) if activation_type is not None else None
        except (TypeError, ValueError):
            activation_type_value = None
        if not is_immediate_activation_type(activation_type_value):
            self._immediate_ro_indices.discard(ro_index)
            self._immediate_live_ro_indices.discard(ro_index)
            if entry is not None:
                entry["activation_type"] = activation_type_value
                entry["is_immediate"] = False
            raise HardwareError(
                f"Immediate RO '{ro_name}' is no longer ACT_IMMEDIATE "
                f"(activation_type={_activation_type_label(activation_type_value)}); "
                "set it to immediate in MetroCon, compile, Send to board, then reconnect SLM."
            )
        if cancel_event is not None and cancel_event.is_set():
            return {}
        with command_stage("激活 SLM 图案"):
            self.slm_adapter.activate_prepared_patterns()
        selected = {"running_order_index": ro_index, "running_order_name": ro_name, "wavelength_nm": wavelength_nm}
        if slm_only or self._aotf_session is not None:
            return selected
        return self._illuminate_immediate_pattern(device, line_index, cancel_event, selected)

    def stop_immediate_live(self) -> None:
        """Pull the laser port low, clear any native test pattern and release the task.

        no-op 很关键：正式采集/诊断入口会无条件调本方法，若此时并无 immediate-live，
        绝不能写 port（否则会干扰即将/正在播放的波形）。
        """
        if not self.is_immediate_live_engaged:
            return
        if self._aotf_session is not None:
            self._aotf_session.off()
            self._aotf_session.pattern_nm = None
            self._immediate_live_active = False
            self._clear_white_pattern()
            self.signal_status_changed.emit("immediate_live_stopped", {})
            return
        self._stop_immediate_illumination()
        self._release_immediate_daq()

    def _stop_immediate_illumination(self) -> str | None:
        if not self.is_immediate_live_engaged:
            return None
        lowered_device = None
        if self._immediate_live_active or self._immediate_live_line is not None:
            device = self._immediate_live_line[0] if self._immediate_live_line else self.daq_config.device_name
            try:
                with command_stage("关闭激光"):
                    if not self._write_immediate_low(device):
                        raise HardwareError("NI did not confirm the low output.")
            except Exception as reset_error:
                raise HardwareError(
                    f"Failed to pull laser line low while stopping immediate live: {reset_error}"
                ) from reset_error
            self._immediate_live_active = False
            self._immediate_live_line = None
            lowered_device = device
        self._clear_white_pattern()
        self.signal_status_changed.emit("immediate_live_stopped", {})
        return lowered_device

    def reset_all_daq_low(self) -> None:
        """把 DAQ 全 port 拉低（冷启动安全复位）；调用方负责 best-effort 包裹与空闲判定。"""
        self._require_widefield_released()
        if self.is_immediate_live_engaged:
            raise HardwareError("Stop immediate live before resetting the idle DAQ port.")
        try:
            if not self._write_immediate_low(self.daq_config.device_name):
                raise HardwareError("NI did not confirm the cold-start low output.")
        finally:
            self._release_immediate_daq()

    @property
    def widefield_cleanup_pending(self) -> bool:
        cleanup = self._widefield_cleanup
        return bool(cleanup is not None and cleanup.pending)

    def _require_widefield_released(self) -> None:
        if self.widefield_cleanup_pending:
            raise HardwareError("宽场采集的设备尚未安全释放，请先重试关光和清理。")
        if self._widefield_cleanup is not None:
            raise HardwareError("宽场采集正在占用设备。")

    def start_widefield_acquisition(
        self, task: SimTaskConfig, *, output_path: str | Path, z_scan_config: ZScanConfig,
    ) -> str:
        """Queue a manual white-pattern exposure or one exposure per enabled Z layer."""
        self._require_widefield_released()
        if self.is_busy or self.is_immediate_live_engaged or self._shutdown_requested:
            raise HardwareError("SIM 硬件正忙，无法启动宽场采集。")
        if not str(output_path).strip():
            raise ValueError("宽场 TIFF 路径不能为空。")
        daq_config = copy.copy(self.daq_config)
        task_snapshot = replace(task, camera=copy.copy(task.camera), timing=copy.copy(task.timing))
        if task_snapshot.camera.trigger_mode != "external_level":
            raise ValueError("Widefield acquisition requires external level camera triggering.")
        z_config = replace(z_scan_config, start_um=None)
        validation_errors = validate_app_config(AppConfig(
            daq=daq_config, camera=task_snapshot.camera, timing=task_snapshot.timing,
            backend=self.backend, z_scan=z_config, reconstruction=ReconstructionConfig(enabled=False),
            selected_laser_nm=task_snapshot.laser_wavelength_nm, red_laser_nm=self.red_laser_nm,
        ))
        if validation_errors:
            raise ValueError("Invalid widefield acquisition config: " + "; ".join(validation_errors))
        record_percent = self._aotf_record_percent(task_snapshot)
        writer = self._get_series_writer()
        cleanup = WidefieldCleanup(self.daq_adapter, self.camera_adapter, self.slm_adapter, daq_config.device_name)
        self._widefield_cleanup = cleanup
        return self._queue_widefield_task({
            "acquisition_mode": "widefield", "cleanup": cleanup, "task": task_snapshot,
            "record_percent": record_percent,
            "output_path": Path(output_path), "series_writer": writer, "z_scan_config": z_config,
            "daq_config": daq_config, "waveform_builder": self.waveform_builder,
            "camera_adapter": self.camera_adapter, "slm_adapter": self.slm_adapter,
            "daq_adapter": self.daq_adapter, "stage_adapter": self.stage_adapter,
        })

    def retry_widefield_cleanup(self) -> str:
        cleanup = self._widefield_cleanup
        if self.is_busy or self._shutdown_requested or cleanup is None or not cleanup.pending:
            raise HardwareError("当前无法重试宽场采集清理。")
        return self._queue_widefield_task({"acquisition_mode": "widefield_cleanup", "cleanup": cleanup})

    def _queue_widefield_task(self, payload: dict[str, Any]) -> str:
        task_id = new_task_id()
        stop_event = threading.Event()
        self._active_stop_events[task_id] = stop_event
        self._current_stop_event = stop_event
        self.signal_start_worker.emit({**payload, "task_id": task_id, "stop_event": stop_event})
        return task_id

    def start_single_acquisition(
        self,
        task: SimTaskConfig,
        *,
        prepare_running_order: bool = False,
        initialize_hardware: bool = False,
        apply_daq_config: bool = False,
        apply_camera_config: bool = True,
        z_scan_config: ZScanConfig | None = None,
        z_scan_enabled: bool | None = None,
        reconstruction_config: ReconstructionConfig | None = None,
        focus_output_path: str | Path | None = None,
        focus_csv_path: str | Path | None = None,
        position_output_directory: str | Path | None = None,
        raw_output_path: str | Path | None = None,
    ) -> str:
        """启动单次 SIM9 正式采集；返回新分配的 ``task_id``。"""
        selected_z_scan_config = z_scan_config or self.z_scan_config
        selected_z_scan_enabled = (
            bool(selected_z_scan_config.enabled)
            if z_scan_enabled is None
            else bool(z_scan_enabled)
        )
        if selected_z_scan_enabled and (
            z_scan_config is not None
            or z_scan_enabled is not None
            or focus_output_path is not None
        ):
            # Autofocus is safety-sensitive: every hardware/config/RO preflight is
            # mandatory regardless of legacy caller flags.
            prepare_running_order = True
            initialize_hardware = True
            apply_daq_config = True
            apply_camera_config = True
        if not apply_camera_config:
            raise ValueError(
                "Formal SIM9 acquisition requires apply_camera_config=True "
                "so current camera timing is read before waveform construction."
            )
        return self._start_worker_task(
            task,
            prepare_running_order=prepare_running_order,
            initialize_hardware=initialize_hardware,
            apply_daq_config=apply_daq_config,
            apply_camera_config=apply_camera_config,
            prepare_only=False,
            z_scan_config=z_scan_config,
            z_scan_enabled=z_scan_enabled,
            reconstruction_config=reconstruction_config,
            focus_output_path=focus_output_path,
            focus_csv_path=focus_csv_path,
            position_output_directory=position_output_directory,
            raw_output_path=raw_output_path,
        )

    def start_z_stack_acquisition(
        self,
        task: SimTaskConfig,
        *,
        output_path: str | Path,
        z_scan_config: ZScanConfig,
        position_output_directory: str | Path | None = None,
        raw_output_path: str | Path | None = None,
        prepare_running_order: bool = True,
        initialize_hardware: bool = True,
        apply_daq_config: bool = True,
        apply_camera_config: bool = True,
        sim9_optics: dict | None = None,
    ) -> str:
        """Start raw-only formal SIM9 acquisition at every configured Z position."""
        if not bool(z_scan_config.enabled):
            raise ValueError("Z-stack acquisition requires z_scan_config.enabled=True.")
        if bool(z_scan_config.select_focus_plane):
            raise ValueError("Z-stack acquisition requires select_focus_plane=False.")
        if not str(output_path).strip():
            raise ValueError("Z-stack output_path must not be empty.")
        if not all(
            (
                prepare_running_order,
                initialize_hardware,
                apply_daq_config,
                apply_camera_config,
            )
        ):
            raise ValueError("Z-stack acquisition requires every hardware preflight flag to be True.")
        return self._start_worker_task(
            task,
            prepare_running_order=bool(prepare_running_order),
            initialize_hardware=bool(initialize_hardware),
            apply_daq_config=bool(apply_daq_config),
            apply_camera_config=bool(apply_camera_config),
            prepare_only=False,
            z_scan_config=z_scan_config,
            z_scan_enabled=True,
            reconstruction_config=ReconstructionConfig(enabled=False),
            acquisition_mode="z_stack",
            z_stack_output_path=output_path,
            sim9_optics=sim9_optics,
            position_output_directory=position_output_directory,
            raw_output_path=raw_output_path,
        )

    def start_prepare_experiment(
        self,
        task: SimTaskConfig,
        *,
        prepare_running_order: bool = True,
        initialize_hardware: bool = True,
        apply_daq_config: bool = True,
        apply_camera_config: bool = True,
    ) -> str:
        """启动"准备实验"路径：默认开启全部预备阶段，不真正触发 9 帧采集。"""
        return self._start_worker_task(
            task,
            prepare_running_order=prepare_running_order,
            initialize_hardware=initialize_hardware,
            apply_daq_config=apply_daq_config,
            apply_camera_config=apply_camera_config,
            prepare_only=True,
        )

    def _start_worker_task(
        self,
        task: SimTaskConfig,
        *,
        prepare_running_order: bool,
        initialize_hardware: bool,
        apply_daq_config: bool,
        apply_camera_config: bool,
        prepare_only: bool,
        z_scan_config: ZScanConfig | None = None,
        z_scan_enabled: bool | None = None,
        reconstruction_config: ReconstructionConfig | None = None,
        acquisition_mode: str = "single",
        z_stack_output_path: str | Path | None = None,
        sim9_optics: dict | None = None,
        focus_output_path: str | Path | None = None,
        focus_csv_path: str | Path | None = None,
        position_output_directory: str | Path | None = None,
        raw_output_path: str | Path | None = None,
    ) -> str:
        """``start_*`` 系列的统一实现：组装 payload、做配置校验、生成 task_id、投递信号。"""
        self._require_widefield_released()
        if self.is_busy or self.is_immediate_live_engaged or self._shutdown_requested:
            raise HardwareError("Stop acquisition and immediate live before starting another task.")
        profile = self.require_slm_repertoire()
        task.mask_radius_mm = profile.mask_radius_mm
        # 1) 只有完整配置签名匹配时才复用缓存；preview 的固定 1 ms timing、旧 ROI
        #    或断线前结果都不能影响本次正式 task。worker 若重新 apply，会在 build 前
        #    用本次硬件回报再次覆盖。
        task.timing.inter_frame_gap_us = effective_inter_frame_gap_us(
            _matching_camera_timing_recommendation(self._latest_camera_timing, task.camera)
        )
        selected_z_scan_config = z_scan_config or self.z_scan_config
        selected_z_scan_enabled = (
            bool(selected_z_scan_config.enabled) if z_scan_enabled is None else bool(z_scan_enabled)
        )
        if prepare_only:
            selected_z_scan_enabled = False
        elif selected_z_scan_enabled:
            # Formal Z-scan modes always begin at the stage position sampled at
            # task execution time.  Keep ``start_um`` only as a legacy schema
            # field; never dispatch a persisted machine coordinate to hardware.
            selected_z_scan_config = replace(selected_z_scan_config, start_um=None)
        groups = task.continuous_group_count
        if type(groups) is not int or not 1 <= groups <= MAX_SIM9_GROUPS:
            raise ValueError("Unsupported continuous SIM9 group count.")
        if groups > 1:
            if int(self.red_laser_nm) != 638:
                raise HardwareError('Continuous SIM9 is available only for SIM microfluidics.')
            if acquisition_mode != "single" or selected_z_scan_enabled or prepare_only or not prepare_running_order:
                raise HardwareError("Continuous SIM9 is available only as formal, non-Z-Scan raw acquisition.")
            if bool((reconstruction_config or self.reconstruction_config).enabled):
                raise HardwareError("Continuous SIM9 is raw-only; reconstruct individual 9-frame groups separately.")
        if acquisition_mode not in {"single", "z_stack"}:
            raise ValueError(f"Unsupported acquisition mode: {acquisition_mode!r}")
        if (
            acquisition_mode == "single"
            and not prepare_only
            and selected_z_scan_enabled
            and not bool(selected_z_scan_config.select_focus_plane)
        ):
            raise ValueError(
                "Z-scan with select_focus_plane=False must use start_z_stack_acquisition()."
            )
        if acquisition_mode == "z_stack":
            if not selected_z_scan_enabled or not bool(selected_z_scan_config.enabled):
                raise ValueError("Z-stack acquisition requires an enabled z_scan_config.")
            if bool(selected_z_scan_config.select_focus_plane):
                raise ValueError("Z-stack acquisition requires select_focus_plane=False.")
            if z_stack_output_path is None or not str(z_stack_output_path).strip():
                raise ValueError("Z-stack output_path must not be empty.")
        if focus_csv_path is not None and focus_output_path is None:
            raise ValueError("focus_csv_path requires focus_output_path.")
        if focus_output_path is not None:
            if not str(focus_output_path).strip():
                raise ValueError("focus_output_path must not be empty.")
            if (
                acquisition_mode != "single"
                or not selected_z_scan_enabled
                or not bool(selected_z_scan_config.select_focus_plane)
            ):
                raise ValueError("Focus diagnostics require enabled autofocus Z-scan mode.")
        # 2) 防御：模式语义明确后，非 RO 路径才要求既有 pattern handles。
        if not prepare_running_order and not self.pattern_result.handles:
            raise HardwareError("Patterns must be prepared before acquisition.")
        selected_reconstruction_config = effective_reconstruction_config(
            reconstruction_config or self.reconstruction_config, task.mask_radius_mm
        )
        # 3) 选定的 pattern_result：RO 路径稍后由 worker 重新生成；非 RO 路径用 controller 持有的。
        pattern_result = self.pattern_result if not prepare_running_order else PatternPreparationResult()
        pattern_files = list(task.pattern_files)
        selected_running_order = task.running_order_name
        # 3a) 如果 controller 现持有的就是 RO 模式 pattern_result，则把它的 RO 名/pattern 同步到 task。
        if pattern_result.metadata.get("mode") == "running_order":
            selected_running_order = selected_running_order or str(
                pattern_result.metadata.get("running_order_name", "")
            )
            pattern_files = list(pattern_result.pattern_files)
            task.running_order_name = selected_running_order
        if not prepare_running_order and selected_running_order:
            if mask_radius_from_running_order_name(selected_running_order) != task.mask_radius_mm:
                raise HardwareError("Prepared Running Order does not match the task mask radius.")
        # 4) 把所有相关字段拼成 AppConfig，并跑通用配置校验；任何失败立即拒绝启动。
        validation_config = AppConfig(
            daq=self.daq_config,
            camera=task.camera,
            timing=task.timing,
            backend=self.backend,
            z_scan=selected_z_scan_config,
            reconstruction=selected_reconstruction_config,
            pattern_files=pattern_files,
            selected_running_order=selected_running_order,
            selected_laser_nm=task.laser_wavelength_nm,
            red_laser_nm=int(self.red_laser_nm),
        )
        validation_errors = validate_app_config(validation_config)
        if validation_errors:
            raise ValueError("Invalid SIM acquisition config: " + "; ".join(validation_errors))
        record_percent = None if prepare_only else self._aotf_record_percent(task)
        series_writer = None
        if acquisition_mode == "z_stack" or focus_output_path is not None:
            series_writer = self._get_series_writer()
        # 5) 生成 task_id 与 stop_event，把 stop_event 写入两个簿记字段。
        task_id = new_task_id()
        stop_event = threading.Event()
        self._active_stop_events[task_id] = stop_event
        self._current_stop_event = stop_event
        # 6) 快照 task / daq_config / z_scan_config：防止 GUI 线程在 worker 运行期间
        #    修改同一个可变对象（竞态）。adapter 引用是共享句柄，不拷贝（设计约束）。
        task_snap = copy.copy(task)
        task_snap.timing = copy.copy(task.timing)
        task_snap.camera = copy.copy(task.camera)
        daq_snap = copy.copy(self.daq_config)
        z_scan_snap = copy.copy(selected_z_scan_config)
        # 7) 组装 payload；adapter 引用从 controller 自身取，保证 SLM/相机共享同一连接。
        payload = {
            "task_id": task_id,
            "task": task_snap,
            "simulation_mode": bool(self.backend.simulation_mode),
            "record_percent": record_percent,
            "daq_config": daq_snap,
            "pattern_result": pattern_result,
            "waveform_builder": self.waveform_builder,
            "daq_adapter": self.daq_adapter,
            "camera_adapter": self.camera_adapter,
            "slm_adapter": self.slm_adapter,
            "stage_adapter": self.stage_adapter,
            "z_scan_config": z_scan_snap,
            "z_scan_enabled": selected_z_scan_enabled,
            "stop_event": stop_event,
            "prepare_running_order": bool(prepare_running_order),
            "initialize_hardware": bool(initialize_hardware),
            "apply_daq_config": bool(apply_daq_config),
            "apply_camera_config": bool(apply_camera_config),
            "prepare_only": bool(prepare_only),
            "acquisition_mode": acquisition_mode,
            "objective_id": selected_reconstruction_config.objective_id,
            **({"sim9_optics": dict(sim9_optics)} if sim9_optics is not None else {}),
            "z_stack_output_path": (
                Path(z_stack_output_path) if z_stack_output_path is not None else None
            ),
            "focus_output_path": (
                Path(focus_output_path) if focus_output_path is not None else None
            ),
            "focus_csv_path": Path(focus_csv_path) if focus_csv_path is not None else None,
            "series_writer": series_writer,
            "position_output_directory": Path(position_output_directory) if position_output_directory is not None else None,
            "raw_output_path": Path(raw_output_path) if raw_output_path is not None else None,
            "position_writer_factory": self._position_writer_factory,
            # immediate（找样品）RO 索引快照：worker 正式选 FINISH RO 时据此排除。
            "immediate_ro_indices": set(self._immediate_ro_indices),
            "slm_repertoire_profile": profile,
        }
        # 7) 通过跨线程信号投递给 worker；本函数立即返回，GUI 不会被阻塞。
        self.signal_start_worker.emit(payload)
        return task_id

    @property
    def is_busy(self) -> bool:
        """True when at least one acquisition task is active (started but not yet cleared)."""
        return bool(self._active_stop_events)

    def stop(self) -> None:
        """取消当前 / 所有活跃 worker；置位 stop_event 让采集核心尽快退出。"""
        # 1) 当前 task 优先：先置位最近一次的 stop_event，提示 acquisition_core 立即取消。
        if self._current_stop_event is not None:
            self._current_stop_event.set()
        # 2) 兜底：遍历所有活跃 stop_event 全部置位（防御多 task 排队的情况）。
        for stop_event in list(self._active_stop_events.values()):
            stop_event.set()
        self.signal_status_changed.emit("stop_requested", {})

    def stop_task(self, task_id: str) -> bool:
        """Request cancellation only for the matching outstanding task."""
        stop_event = self._active_stop_events.get(str(task_id))
        if stop_event is None:
            return False
        stop_event.set()
        self.signal_status_changed.emit("stop_requested", {"task_id": str(task_id)})
        return True

    def _clear_stop_event_for_summary(self, payload: dict[str, Any]) -> None:
        """signal_acquisition_summary_ready 的清理回调；避免 controller 接收 raw stack。"""
        task_id = str((payload or {}).get("task_id", ""))
        self._clear_stop_event_for_task(task_id, "")

    def _clear_stop_event_for_z_stack_result(self, result: Any) -> None:
        """Clear a parent task after its lightweight Z-stack terminal result arrives."""
        self._clear_stop_event_for_task(str(getattr(result, "task_id", "")), "")

    def _clear_stop_event_for_task(self, task_id: str, _message: str = "") -> None:
        """从 ``_active_stop_events`` 字典里移除已完成的 task；并在字典空时清 _current。"""
        # 1) 已知 task_id 直接 pop；缺失也安全。
        if task_id:
            self._active_stop_events.pop(str(task_id), None)
        # 2) 字典空 → 没有 active task；清 ``_current_stop_event`` 防止误用。
        if not self._active_stop_events:
            self._current_stop_event = None
