"""脱离 Qt 的单次 SIM 9 帧采集核心。

作用：
    本文件提供 ``run_single_acquisition()``：一段**不依赖 PyQt**的纯 Python 流程，
    把 SIM9 采集拆成"校验取消 → 应用相机配置 → arm → 激活 SLM 图案 → 播放 DAQ
    波形 → 读取 9 帧 stack → 校验 stack/timestamps"七个阶段，并在 ``finally``
    中**保证**相机 disarm 与 DAQ 全低（不论是否异常）。控制器（GUI 侧）和测试
    都直接复用本函数，因此硬件动作必须通过 adapter 协议注入。

协作关系：
    上游：``controller.SimAcquisitionWorker`` 在 QThread 中调用本函数。
    下游：依赖 ``protocols.CameraAdapter`` / ``SlmAdapter`` / ``DaqAdapter`` 三个
          Protocol；具体实现可以是真实 adapter（``adapters.py``）或仿真
          adapter（``sim_adapters.py``）。
    相关：``waveform.NIDaqWaveformBuilder`` 构建一次采集所需的 ``WaveformPlan``。

关键概念：
    - ``AcquisitionCancelled``：表示采集被用户/stop_event 主动取消，与
      ``HardwareError`` 严格区分；GUI 应根据异常类型决定是否提示"硬件故障"。
    - ``stop_event``：``threading.Event`` 风格的可选取消信号；本模块每一步都
      会检查它，以最大限度地缩短 stop 响应时间。
    - ``StatusCallback`` / ``FrameCallback``：纯函数风格状态回调，让本模块对
      Qt 完全无知，便于在测试中收集事件。

维护要点：
    - **必须**保留 ``finally`` 中的 disarm + ``set_all_low``，否则硬件会停在
      触发高电平或激光高电平状态。
    - 修改 9 帧约束前，请同步 ``waveform.NIDaqWaveformBuilder.build()`` 的
      ``frame_count=9`` 默认与所有调用方约定。
    - 不要在本文件做磁盘 IO、GUI 调用、相机预览启停；这些属于上层职责。
"""

from __future__ import annotations

import logging
import time
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Any, Callable, Literal, Protocol

import numpy as np

from .adapters import HardwareError
from .illumination_na import mask_radius_from_running_order_name
from .slm_repertoire import verify_running_order_selection
from .models import (
    AcquisitionBatch,
    CameraConfig,
    DaqLineConfig,
    PatternPreparationResult,
    SimTaskConfig,
    ZScanConfig,
    effective_inter_frame_gap_us,
    new_task_id,
    normalize_mask_radius_mm,
)
from .protocols import CameraAdapter, DaqAdapter, SlmAdapter
from .sim9_group_tiff import MAX_SIM9_GROUPS, MAX_SIM9_GROUP_BYTES
from .tiff_timing import SIM9_TIMING_KEY, build_sim9_timing, dcam_raw_timing_snapshot
from .z_acquisition_monitor import ZAcquisitionMonitor
from .waveform import NIDaqWaveformBuilder, build_formal_sim9_waveform, validate_daq_line_config
from .z_scan_core import (
    FocusFrameCallback,
    ZReturnOutcome,
    ZScanCancelled,
    ZScanPlan,
    ZScanResult,
    attach_z_return_outcome,
    move_z_and_wait,
    finish_position_record,
    perform_z_return,
    preflight_z_scan_plan,
    run_z_scan,
    z_return_requested,
)

# 状态回调签名：``(status_name, payload_dict) -> None``。
# 用 ``Callable`` 而不是直接绑定 Qt signal，保持本模块 Qt 无感。
StatusCallback = Callable[[str, dict[str, Any]], None]
# 帧捕获回调签名：``(frame_index, timestamp) -> None``；通常由 worker 转发到 GUI。
FrameCallback = Callable[[int, float], None]

logger = logging.getLogger(__name__)


class AcquisitionCancelled(RuntimeError):
    """采集流程被用户/stop_event 主动取消的领域异常。

    与 ``HardwareError`` 严格区分：GUI 据此可以静默处理（不弹"硬件错误"），
    而真正的硬件失败应当让用户看到原因。
    """
    pass


@dataclass(frozen=True)
class ZStackAcquisitionResult:
    """Lightweight terminal state for one multi-plane formal SIM9 series."""

    task_id: str
    requested_z_um: tuple[float, ...]
    measured_z_um: tuple[float, ...]
    completed_layers: int
    total_layers: int
    layer_shape: tuple[int, int, int] | None
    status: Literal["complete", "cancelled", "failed"]
    output_paths: tuple[str, ...] = ()
    message: str = ""
    return_outcome: ZReturnOutcome = ZReturnOutcome()


class ZStackAcquisitionCancelled(AcquisitionCancelled):
    """Z-stack cancellation carrying safely accepted partial progress."""

    def __init__(self, message: str, partial_result: ZStackAcquisitionResult) -> None:
        super().__init__(message)
        self.partial_result = partial_result


class ZStackAcquisitionFailed(RuntimeError):
    """Z-stack failure carrying safely accepted partial progress."""

    def __init__(self, message: str, partial_result: ZStackAcquisitionResult) -> None:
        super().__init__(message)
        self.partial_result = partial_result


class ZStackLayerSink(Protocol):
    """Backpressure boundary compatible with ``ZStackAsyncWriter.submit_z_layer``."""

    def submit_z_layer(
        self,
        *,
        plane_index: int,
        frames: np.ndarray,
        requested_z_um: float,
        measured_z_um: float,
        batch_id: str,
        stop_event: Any | None = None,
        diagnostics: dict[str, Any] | None = None,
    ) -> None: ...


def _noop_status(status: str, payload: dict[str, Any]) -> None:
    """默认状态回调占位：在没有 GUI 时让采集核心仍可运行。"""
    pass


def _stop_requested(stop_event: Any | None) -> bool:
    """统一检查 stop 信号，兼容 ``threading.Event`` 与测试里的轻量替身。"""
    # ``stop_event`` 可能是 None（未传）；先判断引用再调 ``is_set``，避免 NoneType.is_set AttributeError。
    return bool(stop_event is not None and stop_event.is_set())


def _raise_if_cancelled(stop_event: Any | None) -> None:
    """如果 stop_event 已置位，立即抛出 ``AcquisitionCancelled``。

    用途：
        在每个长阶段之间调用一次，让取消请求尽快被传播到 ``finally`` 收尾路径。
    """
    if _stop_requested(stop_event):
        raise AcquisitionCancelled("Acquisition cancelled.")


def _validate_acquisition_result(stack: Any, timestamps: list[float], expected_frames: int) -> np.ndarray:
    """校验相机返回的 stack/timestamps 是否符合 SIM9 输出协议。

    协议：
        - stack 必须是 ``np.ndarray``、3 维、形状 ``(frame_count, H, W)``、dtype ``uint16``。
        - timestamps 长度必须等于 ``expected_frames``。

    抛出：
        ``HardwareError``：任一校验失败都包装成硬件错误，由 worker 上抛到 GUI。
    """
    # 1) 类型检查：必须是 NumPy 数组，否则后续 pipeline 接口都不成立。
    if not isinstance(stack, np.ndarray):
        raise HardwareError("Camera returned a non-NumPy acquisition stack.")
    # 2) 维度检查：必须是 (frame_count, H, W) 三维。
    if stack.ndim != 3:
        raise HardwareError(f"Camera returned stack with ndim={stack.ndim}; expected 3.")
    # 3) 帧数检查：必须等于 expected_frames（SIM9 路径为 9）。
    if stack.shape[0] != expected_frames:
        raise HardwareError(f"Camera returned {stack.shape[0]} frames; expected {expected_frames}.")
    # 4) 尺寸检查：H、W 必须 ≥1，避免 0×0 帧造成下游崩溃。
    if stack.shape[1] <= 0 or stack.shape[2] <= 0:
        raise HardwareError(f"Camera returned invalid frame shape {stack.shape[1:]}.")
    # 5) dtype 检查：必须 uint16，与项目协议链路一致。
    if stack.dtype != np.uint16:
        raise HardwareError(f"Camera returned stack dtype {stack.dtype}; expected uint16.")
    # 6) timestamps 长度检查：与 frame 数一致，避免错位。
    if len(timestamps) != expected_frames:
        raise HardwareError(f"Camera returned {len(timestamps)} timestamps; expected {expected_frames}.")
    return stack


# 核心采集流程保持脱离 Qt，便于 GUI worker、测试和未来自动化入口复用同一套硬件顺序。
def run_single_acquisition(
    task: SimTaskConfig,
    daq_config: DaqLineConfig,
    pattern_result: PatternPreparationResult,
    camera: CameraAdapter,
    slm: SlmAdapter,
    daq: DaqAdapter,
    waveform_builder: NIDaqWaveformBuilder | None = None,
    task_id: str | None = None,
    on_status: StatusCallback = _noop_status,
    stop_event: Any | None = None,
    stage_adapter: Any | None = None,
    z_scan_config: ZScanConfig | None = None,
    z_scan_pattern_result: PatternPreparationResult | None = None,
    formal_running_order_restore: Callable[[str], None] | None = None,
    on_focus_frame: FocusFrameCallback | None = None,
    z_scan_plan: ZScanPlan | None = None,
    position_record_sink: Any | None = None,
    position_monitor: Any | None = None,
    slm_wrap_qualification: dict[str, Any] | None = None,
) -> AcquisitionBatch:
    """Capture SIM9, owning a position session when autofocus is enabled."""
    if task.continuous_group_count != 1 and z_scan_config is not None and z_scan_config.enabled:
        raise HardwareError("Continuous SIM9 is unavailable with Z-Scan.")
    radius = normalize_mask_radius_mm(task.mask_radius_mm)
    prepared_name = str(pattern_result.metadata.get("running_order_name") or "")
    names = [str(task.running_order_name or ""), prepared_name]
    if z_scan_config is not None and z_scan_config.enabled and z_scan_pattern_result is not None:
        names.append(str(z_scan_pattern_result.metadata.get("running_order_name") or ""))
    for name in filter(None, names):
        if mask_radius_from_running_order_name(name) != radius:
            raise HardwareError("Prepared Running Order does not match the task mask radius.")
    if task.running_order_name and prepared_name and task.running_order_name != prepared_name:
        raise HardwareError("Prepared Running Order identity differs from the selected task.")
    kwargs = dict(
        task=task, daq_config=daq_config, pattern_result=pattern_result,
        camera=camera, slm=slm, daq=daq, waveform_builder=waveform_builder,
        task_id=task_id, on_status=on_status, stop_event=stop_event,
        stage_adapter=stage_adapter, z_scan_config=z_scan_config,
        z_scan_pattern_result=z_scan_pattern_result,
        formal_running_order_restore=formal_running_order_restore,
        on_focus_frame=on_focus_frame, z_scan_plan=z_scan_plan,
        position_record_sink=position_record_sink, position_monitor=position_monitor,
        slm_wrap_qualification=slm_wrap_qualification,
    )
    if position_monitor is None and z_scan_config is not None and z_scan_config.enabled:
        if stage_adapter is None:
            raise HardwareError("Z-scan is enabled but no Z stage adapter is available.")
        plan = z_scan_plan or preflight_z_scan_plan(stage_adapter, z_scan_config)
        identifier = str(task_id or new_task_id())
        monitor = ZAcquisitionMonitor(
            stage_adapter, z_scan_config.acquisition_position_check,
            task_id=identifier, targets_um=[*plan.positions, plan.anchor_z_um],
            stop_event=stop_event, record_sink=position_record_sink, on_status=on_status,
        )
        batch = None
        try:
            with monitor:
                kwargs.update(stage_adapter=monitor.session, task_id=identifier,
                              z_scan_plan=plan, position_monitor=monitor)
                batch = _run_single_acquisition_impl(**kwargs)
            return batch
        except Exception as error:
            if batch is not None:
                error.completed_batch = batch
            raise
        finally:
            monitor.handoff_report_state()
    return _run_single_acquisition_impl(**kwargs)


def _run_single_acquisition_impl(
    task: SimTaskConfig,
    daq_config: DaqLineConfig,
    pattern_result: PatternPreparationResult,
    camera: CameraAdapter,
    slm: SlmAdapter,
    daq: DaqAdapter,
    waveform_builder: NIDaqWaveformBuilder | None = None,
    task_id: str | None = None,
    on_status: StatusCallback = _noop_status,
    stop_event: Any | None = None,
    stage_adapter: Any | None = None,
    z_scan_config: ZScanConfig | None = None,
    z_scan_pattern_result: PatternPreparationResult | None = None,
    formal_running_order_restore: Callable[[str], None] | None = None,
    on_focus_frame: FocusFrameCallback | None = None,
    z_scan_plan: ZScanPlan | None = None,
    position_record_sink: Any | None = None,
    position_monitor: Any | None = None,
    slm_wrap_qualification: dict[str, Any] | None = None,
) -> AcquisitionBatch:
    """同步运行一次 9 帧 SIM 采集；不依赖 Qt。

    失败时抛出领域异常（``AcquisitionCancelled`` 或来自 adapter 的
    ``HardwareError``），并在 ``finally`` 中始终 disarm 相机、把 DAQ 置低。

    参数：
        task: SIM 任务配置（波长、9 帧 pattern、相机/时序）。
        daq_config: DAQ 线位配置（已经过 GUI 校验）。
        pattern_result: SLM 图案/Running Order 准备结果（必须先经
            ``SlmAdapter.program_patterns()`` 或 ``select_running_order()``）。
        camera/slm/daq: 注入的 adapter，决定真实/仿真行为。
        waveform_builder: 可选，缺省时本函数自建一个。
        task_id: 可选；缺省自动生成。
        on_status: 状态回调（status, payload）。
        stop_event: 可选取消信号。

    返回：
        ``AcquisitionBatch``：包含 ``stack``（``(9, H, W)`` uint16）、时间戳列表、
        相关元数据。
    """
    # 1) 兜底实参：调用方未传时本函数负责创建波形 builder 与 task id。
    if waveform_builder is None:
        waveform_builder = NIDaqWaveformBuilder()
    if task_id is None:
        task_id = new_task_id()

    group_count = task.continuous_group_count
    if type(group_count) is not int or not 1 <= group_count <= MAX_SIM9_GROUPS:
        raise ValueError('Expected an integral SIM9 group count within the supported range.')
    expected_frames = 9 * group_count
    wrap_source = (slm_wrap_qualification or {}).get("source")
    physical_wrap = group_count > 1 and wrap_source in {"local_operator_attested_measurement", "unverified_wrap"}
    if group_count > 1 and not (physical_wrap or wrap_source == "simulation_only"):
        raise HardwareError("Continuous SIM9 requires explicit physical or simulation wrap timing provenance.")
    if group_count > 1 and int(task.camera.roi_width) * int(task.camera.roi_height) * expected_frames * 2 > MAX_SIM9_GROUP_BYTES:
        raise HardwareError('Continuous SIM9 exceeds the 512 MiB raw image cap.')

    # 2) 广播"采集开始"事件，便于 GUI 切换状态显示。
    on_status("acquisition_starting", {"task_id": task_id, "laser_wavelength_nm": task.laser_wavelength_nm})

    formal_ro_name = getattr(task, "running_order_name", "") or str(pattern_result.metadata.get("running_order_name", ""))

    def build_plan(timing):
        return build_formal_sim9_waveform(
            waveform_builder, daq_config=daq_config, timing=timing,
            laser_wavelength_nm=task.laser_wavelength_nm, exposure_us=task.camera.exposure_us,
            lit_pair=pattern_result.slm_lit_pair_timing, running_order_name=formal_ro_name,
            running_order_index=pattern_result.metadata.get("running_order_index"),
            repertoire_name=str(pattern_result.metadata.get("repertoire_name") or ""),
            **({"group_count": group_count, "slm_wrap_guard_us": slm_wrap_qualification["guard_us"]}
               if group_count > 1 else {}),
        )

    # Preflight the waveform before any autofocus motion. Announce only the
    # final plan after the capture-specific camera configuration is in effect.
    planned_gap_us = int(task.timing.inter_frame_gap_us)
    planned_exposure_us = int(task.camera.exposure_us)
    plan = build_plan(task.timing)

    # 5) 记录"已上报的帧索引"集合，避免 finally 路径补发已发过的 frame_captured 事件。
    emitted_frames: set[int] = set()
    z_scan_result: ZScanResult | None = None
    z_scan_initial_z_um: float | None = None
    z_scan_motion_started = False
    z_return_outcome = ZReturnOutcome()

    def emit_frame_captured(frame_index: int, timestamp: float) -> None:
        emitted_frames.add(int(frame_index))
        on_status("frame_captured", {"task_id": task_id, "frame_index": int(frame_index), "timestamp": float(timestamp)})

    def restore_formal_running_order_after_z_scan(status: str = "running_order_restored") -> None:
        if formal_running_order_restore is not None:
            formal_running_order_restore(status)
            return
        formal_ro_index = pattern_result.metadata.get("running_order_index")
        if formal_ro_index is not None:
            result = slm.select_running_order(int(formal_ro_index))
            formal_ro_name = task.running_order_name or str(
                pattern_result.metadata.get("running_order_name") or ""
            )
            verify_running_order_selection(result, int(formal_ro_index), formal_ro_name)
            on_status(
                status,
                {
                    "task_id": task_id,
                    "running_order_index": int(formal_ro_index),
                    "running_order_name": pattern_result.metadata.get("running_order_name", ""),
                },
            )
        elif pattern_result.metadata.get("mode") == "running_order":
            raise HardwareError("Cannot restore formal SIM running order after z-scan: missing running_order_index.")

    def report_restore_warning(event: str, payload: dict[str, Any]) -> None:
        try:
            on_status(event, payload)
        except Exception:
            logger.warning(
                "Failed to report Z-scan restore warning %s without masking the acquisition error.",
                event,
                exc_info=True,
            )

    daq_port_low_confirmed = False

    def make_capture_hardware_safe_for_return() -> None:
        """Best-effort camera/DAQ cleanup which must precede any Return move."""
        nonlocal daq_port_low_confirmed
        # Autofocus also cleans up before its final SIM9 capture.
        daq_port_low_confirmed = False

        try:
            camera.disarm()
        except Exception:
            logger.warning("Failed to disarm camera before Z-scan Return.", exc_info=True)
        try:
            daq.set_all_low(daq_config.device_name)
        except Exception:
            logger.warning("Failed to set DAQ outputs low before Z-scan Return.", exc_info=True)
        else:
            daq_port_low_confirmed = True

    formal_dcam_timing = None
    formal_gap_us = None

    def apply_formal_camera_config() -> None:
        """Capture this camera's readback, never the UI's earlier timing cache."""
        nonlocal formal_dcam_timing, formal_gap_us
        config = task.camera
        response = camera.apply_config(config)
        readback = response if isinstance(response, Mapping) else {}
        if (
            "recommended_inter_frame_gap_us" in readback
            or readback.get("timing_fallback_used") is True
            or readback.get("dcam_raw_timing_source") == "dcam_property_readback"
        ):
            formal_gap_us = effective_inter_frame_gap_us(readback.get("recommended_inter_frame_gap_us"))
        roi = readback.get("applied_roi")
        roi = roi if isinstance(roi, Mapping) else {}
        roi_keys = {"x", "y", "width", "height"}
        roi_source = (
            "adapter_configured_roi" if roi_keys <= roi.keys() else
            "adapter_configured_roi_with_requested_fallback" if roi_keys & roi.keys() else
            "requested_camera_config"
        )
        formal_dcam_timing = dcam_raw_timing_snapshot(
            readback,
            camera_context={
                "readback_stage": "formal_camera_config_before_arm",
                "camera_index": readback.get("dcam_camera_index", config.device_index),
                "camera_index_source": (
                    "connected_dcam_camera" if "dcam_camera_index" in readback else "requested_camera_config"
                ),
                "camera_model": readback.get("camera_model"),
                "camera_id": readback.get("camera_id"),
                "roi_x_px": roi.get("x", config.roi_x),
                "roi_y_px": roi.get("y", config.roi_y),
                "roi_width_px": roi.get("width", config.roi_width),
                "roi_height_px": roi.get("height", config.roi_height),
                "roi_source": roi_source,
                "bit_depth": readback.get("applied_bit_depth", config.bit_depth),
                "bit_depth_source": (
                    "adapter_configured_bit_depth" if "applied_bit_depth" in readback else "requested_camera_config"
                ),
                "trigger_mode": readback.get("dcam_verified_trigger_mode", config.trigger_mode),
                "trigger_mode_source": (
                    "dcam_verified_global_reset_level" if "dcam_verified_trigger_mode" in readback
                    else "requested_camera_config"
                ),
                "requested_exposure_us": config.exposure_us,
                "dcam_exposure_setting_s": readback.get("dcam_exposure_setting_s"),
            },
        )

    def restore_formal_state_after_z_scan(
        *,
        running_order_status: str,
        restore_camera_config: bool,
    ) -> list[tuple[str, Exception]]:
        restore_errors: list[tuple[str, Exception]] = []
        try:
            restore_formal_running_order_after_z_scan(running_order_status)
        except Exception as restore_exc:
            warning = (
                "Z-scan failed and formal SIM running order could not be restored; "
                f"SLM may still be on z-scan RO: {restore_exc}"
            )
            report_restore_warning(
                "running_order_restore_warning",
                {
                    "task_id": task_id,
                    "message": warning,
                },
            )
            restore_errors.append((warning, restore_exc))
        if restore_camera_config:
            try:
                apply_formal_camera_config()
            except Exception as restore_exc:
                warning = (
                    "Z-scan ended and formal camera configuration could not be restored; "
                    f"camera may still use the Z-scan exposure: {restore_exc}"
                )
                report_restore_warning(
                    "camera_config_restore_warning",
                    {
                        "task_id": task_id,
                        "message": warning,
                    },
                )
                restore_errors.append((warning, restore_exc))
        return restore_errors

    formal_camera_config_applied = False
    if z_scan_config is not None and z_scan_config.enabled:
        if stage_adapter is None:
            raise HardwareError("Z-scan is enabled but no Z stage adapter is available.")
        if z_scan_pattern_result is None:
            raise HardwareError("Z-scan is enabled but no z-scan running order is selected.")
        on_status(
            "z_scan_starting",
            {
                "task_id": task_id,
                "exposure_preset_ms": int(z_scan_config.exposure_preset_ms),
                "z_scan_running_order_name": z_scan_pattern_result.metadata.get("running_order_name", ""),
            },
        )
        z_scan_invoked = False
        try:
            autofocus_plan = z_scan_plan or preflight_z_scan_plan(stage_adapter, z_scan_config)
            z_scan_initial_z_um = float(autofocus_plan.anchor_z_um)
            z_scan_invoked = True
            z_scan_motion_started = True
            z_scan_result = run_z_scan(
                stage_adapter=stage_adapter,
                camera_adapter=camera,
                slm_adapter=slm,
                daq_adapter=daq,
                daq_config=daq_config,
                camera_config=task.camera,
                timing=task.timing,
                z_scan_config=z_scan_config,
                laser_wavelength_nm=int(task.laser_wavelength_nm),
                waveform_builder=waveform_builder,
                stop_event=stop_event,
                on_status=on_status,
                task_id=task_id,
                on_focus_frame=on_focus_frame,
                z_scan_plan=autofocus_plan,
                position_monitor=position_monitor,
                defer_best_position=position_monitor is not None,
            )
        except ZScanCancelled as exc:
            make_capture_hardware_safe_for_return()
            restore_errors = restore_formal_state_after_z_scan(
                running_order_status="running_order_restored_after_z_scan_failure",
                restore_camera_config=z_scan_invoked,
            )
            if z_scan_initial_z_um is not None:
                z_return_outcome = perform_z_return(
                    stage_adapter=stage_adapter,
                    target_z_um=z_scan_initial_z_um,
                    requested=z_return_requested(z_scan_config),
                    motion_started=z_scan_motion_started,
                    on_status=on_status,
                    task_id=task_id,
                    z_scan_config=z_scan_config,
                    position_monitor=position_monitor,
                )
            if restore_errors:
                messages = "\n".join(message for message, _error in restore_errors)
                combined = HardwareError(f"Acquisition cancelled.\n{messages}")
                attach_z_return_outcome(combined, z_return_outcome)
                raise combined from exc
            cancelled = AcquisitionCancelled("Acquisition cancelled.")
            attach_z_return_outcome(cancelled, z_return_outcome)
            raise cancelled from exc
        except Exception as exc:
            make_capture_hardware_safe_for_return()
            restore_errors = restore_formal_state_after_z_scan(
                running_order_status="running_order_restored_after_z_scan_failure",
                restore_camera_config=z_scan_invoked,
            )
            if z_scan_initial_z_um is not None:
                z_return_outcome = perform_z_return(
                    stage_adapter=stage_adapter,
                    target_z_um=z_scan_initial_z_um,
                    requested=z_return_requested(z_scan_config),
                    motion_started=z_scan_motion_started,
                    on_status=on_status,
                    task_id=task_id,
                    z_scan_config=z_scan_config,
                    position_monitor=position_monitor,
                )
            attach_z_return_outcome(exc, z_return_outcome)
            if restore_errors:
                messages = "\n".join(message for message, _error in restore_errors)
                combined = HardwareError(f"{exc}\n{messages}")
                attach_z_return_outcome(combined, z_return_outcome)
                raise combined from exc
            raise

        make_capture_hardware_safe_for_return()
        restore_errors = restore_formal_state_after_z_scan(
            running_order_status="running_order_restored",
            restore_camera_config=True,
        )
        if restore_errors:
            if z_scan_initial_z_um is not None:
                z_return_outcome = perform_z_return(
                    stage_adapter=stage_adapter,
                    target_z_um=z_scan_initial_z_um,
                    requested=z_return_requested(z_scan_config),
                    motion_started=z_scan_motion_started,
                    on_status=on_status,
                    task_id=task_id,
                    z_scan_config=z_scan_config,
                    position_monitor=position_monitor,
                )
            messages = "\n".join(message for message, _error in restore_errors)
            combined = HardwareError(messages)
            attach_z_return_outcome(combined, z_return_outcome)
            raise combined from restore_errors[0][1]
        formal_camera_config_applied = True

    # 6) 主流程：arm → 激活 → 播波形 → 读帧。任何阶段抛错或取消都要走 finally 收尾。
    formal_acquisition_error: Exception | None = None
    daq_call_started_s: float | None = None
    daq_call_finished_s: float | None = None
    acquisition_started_utc: datetime | None = None
    validated_stack: np.ndarray | None = None
    position_diagnostics: dict[str, Any] | None = None
    capture_stop_event = (position_monitor.combined_stop_event
                          if position_monitor is not None else stop_event)
    def make_completed_batch() -> AcquisitionBatch:
        metadata = {
            "pattern_handles": list(pattern_result.handles),
            "pattern_mode": pattern_result.metadata.get("mode", ""),
            "mask_radius_mm": task.mask_radius_mm,
            "running_order_name": task.running_order_name
            or str(pattern_result.metadata.get("running_order_name", "")),
            "waveform": plan.metadata,
            "daq_device": daq_config.device_name,
            "waveform_duration_s": float(plan.duration_s),
            "daq_call_started_monotonic_s": daq_call_started_s,
            "daq_call_finished_monotonic_s": daq_call_finished_s,
            "daq_call_time_basis": "time.perf_counter",
        }
        if task.record_percent is None:
            metadata["daq_port_low_confirmed"] = daq_port_low_confirmed
        if position_diagnostics is not None:
            metadata["z_position"] = dict(position_diagnostics)
        hardware_timestamp_reader = getattr(camera, "get_last_hardware_timestamps", None)
        if callable(hardware_timestamp_reader):
            try:
                values = hardware_timestamp_reader()
                if values is not None and len(values) == expected_frames and all(np.isfinite(float(v)) for v in values):
                    metadata["frame_hardware_timestamps_s"] = [float(v) for v in values]
            except Exception:
                logger.warning("Could not obtain optional DCAM hardware timestamps.", exc_info=True)
        if acquisition_started_utc is not None:
            metadata[SIM9_TIMING_KEY] = build_sim9_timing(
                acquisition_started_utc, metadata.get("frame_hardware_timestamps_s"), timestamps,
                plan, daq_config.camera_trigger_line, dcam_timing_raw=formal_dcam_timing,
                slm_wrap_qualification=slm_wrap_qualification,
            )
        if z_scan_result is not None:
            metadata["z_scan"] = {
                "best_z_um": z_scan_result.best_z_um,
                "focus_curve": [(point.z_um, point.focus_score) for point in z_scan_result.focus_curve],
                "exposure_actual_us": z_scan_result.exposure_actual_us,
                "exposure_preset_ms": int(z_scan_config.exposure_preset_ms) if z_scan_config else None,
                "return_outcome": z_scan_result.return_outcome.as_dict(),
            }

        return AcquisitionBatch(
            task_id=task_id,
            stack=validated_stack,
            timestamps=timestamps,
            laser_wavelength_nm=task.laser_wavelength_nm,
            exposure_us=task.camera.exposure_us,
            pattern_files=list(pattern_result.pattern_files),
            metadata=metadata,
        )

    try:
        _raise_if_cancelled(stop_event)
        if position_monitor is not None:
            if z_scan_result is not None:
                position_monitor.move_and_check(z_scan_result.best_z_um, capture_kind="best_focus_sim9")
                on_status("z_scan_best_focus_positioned", {
                    "task_id": task_id, "z_um": z_scan_result.best_z_um,
                    "position_um": position_monitor.latest_position_um,
                })
            position_monitor.check_health()
        # 6a) 把 task.camera 参数下发给相机（曝光、ROI、bit depth、超时）。
        if not formal_camera_config_applied:
            apply_formal_camera_config()
        _raise_if_cancelled(stop_event)

        # The preflight recommendation can be stale after the final ROI/exposure
        # application or after restoring the camera following autofocus. Increase
        # the gap when required by this capture's readback, never shorten a safe plan.
        final_gap_us = max(planned_gap_us, formal_gap_us) if formal_gap_us is not None else planned_gap_us
        if final_gap_us != planned_gap_us or planned_exposure_us != int(task.camera.exposure_us):
            # Drop the initial packed waveform before allocating a replacement.
            del plan
            plan = build_plan(replace(task.timing, inter_frame_gap_us=final_gap_us))
        if group_count > 1:
            context = (formal_dcam_timing or {}).get("camera_context", {})
            width = int(context.get("roi_width_px") or task.camera.roi_width)
            height = int(context.get("roi_height_px") or task.camera.roi_height)
            if expected_frames * width * height * 2 > MAX_SIM9_GROUP_BYTES:
                raise HardwareError('Applied camera ROI exceeds the continuous SIM9 image cap.')
            if physical_wrap and (task.camera.exposure_us != slm_wrap_qualification.get("exposure_us")
                                  or task.timing.sample_rate_hz != slm_wrap_qualification.get("sample_rate_hz")):
                raise HardwareError('The final waveform no longer matches the SLM wrap parameters.')
        gap_model = plan.metadata.get("slm_lit_pair_timing")
        actual_gap_samples = plan.metadata.get("inter_frame_gap_samples")
        on_status("waveform_ready", {
            "task_id": task_id, "sample_count": plan.sample_count, "duration_s": plan.duration_s,
            "inter_frame_gap_us": (actual_gap_samples * 1_000_000 / plan.sample_rate_hz
                                   if actual_gap_samples is not None else final_gap_us),
            "slm_lit_pair_timing": gap_model,
        })
        for warning in getattr(plan, "warnings", []):
            on_status("waveform_warning", {"task_id": task_id, "message": warning})
        _raise_if_cancelled(stop_event)
        # A source-based floor is only useful for the selected board RO.
        selected_index = pattern_result.metadata.get("running_order_index")
        verify_selected = getattr(slm, "verify_selected_running_order", None)
        if physical_wrap and (type(selected_index) is not int or not callable(verify_selected)):
            raise HardwareError('The selected R11 Running Order cannot be verified before continuous SIM9.')
        if physical_wrap and (not gap_model or gap_model.get("source") == "unavailable"):
            raise HardwareError("Continuous SIM9 requires a matched local F180 timing model.")
        if gap_model and gap_model["source"] != "unavailable" and type(selected_index) is int and callable(verify_selected):
            verify_selected(selected_index)
        # 6b) 一次 arm 定长缓存，随后播放与请求帧数完全一致的一个有限波形。
        if position_monitor is not None:
            position_monitor.start_capture()
        camera.arm(frame_count=expected_frames)
        _raise_if_cancelled(stop_event)
        # 6c) 激活 SLM 图案或 Running Order。
        slm.activate_prepared_patterns()
        # 6c-1) best-effort 上报 SLM 激活状态：[HWA h] RO 在 DAQ 拉高 slm_enable
        #       （EXT_RUN）前预期为 0x54 MHW，真正的 ACT 发生在波形播放期间。
        #       查询失败只记 warning，不影响采集；旧 fake/adapter 无此方法则跳过。
        activation_state_reader = getattr(slm, "get_running_order_activation_state", None)
        activation_state = None
        if callable(activation_state_reader):
            try:
                activation_state = activation_state_reader()
            except Exception:
                logger.warning("Failed to query SLM activation state after activation.", exc_info=True)
            else:
                on_status(
                    "slm_activation_state",
                    {
                        "task_id": task_id,
                        "code": activation_state.get("code"),
                        "name": activation_state.get("name", ""),
                    },
                )
        if physical_wrap and (not isinstance(activation_state, Mapping) or activation_state.get("code") != 0x54):
            raise HardwareError("SLM 尚未确认处于 0x54 MHW 待触发状态，未启动连续波形。")
        _raise_if_cancelled(stop_event)
        # 6d) 播放 DAQ 波形：USB-6423 输出同步 TTL；播放期间相机/SLM 协同工作。
        try:
            daq_call_started_s = time.perf_counter()
            if position_monitor is not None:
                position_monitor.mark_event("daq_call_started", daq_call_started_s)
            acquisition_started_utc = datetime.now(timezone.utc)
            daq.play_waveform(daq_config.device_name, plan, stop_event=capture_stop_event)
            daq_call_finished_s = time.perf_counter()
            if position_monitor is not None:
                position_monitor.mark_event("daq_call_finished", daq_call_finished_s)
        except Exception as exc:
            # stop_event 已置位时，把任意异常都视为取消（DAQ 抛 TaskAbort 等情况）。
            if _stop_requested(stop_event):
                raise AcquisitionCancelled("Acquisition cancelled.") from exc
            raise
        _raise_if_cancelled(stop_event)
        # 6e) 从同一次相机 arm 读取全部帧及其时间戳；取消语义同上。
        try:
            stack, timestamps = camera.read_frame_sequence(
                frame_count=expected_frames,
                pattern_files=pattern_result.pattern_files,
                laser_wavelength_nm=task.laser_wavelength_nm,
                frame_callback=emit_frame_captured,
                stop_event=capture_stop_event,
            )
            if position_monitor is not None:
                position_monitor.mark_event("frames_returned")
            validated_stack = _validate_acquisition_result(stack, timestamps, expected_frames=expected_frames)
        except Exception as exc:
            if _stop_requested(stop_event):
                raise AcquisitionCancelled("Acquisition cancelled.") from exc
            if isinstance(exc, HardwareError) and "captured " in str(exc):
                timing = plan.metadata
                starts = timing["frame_start_samples"]
                ends = timing["frame_end_samples"]
                us_per_sample = 1_000_000 / plan.sample_rate_hz
                context = {
                    "prepared_trigger_mode": task.camera.trigger_mode,
                    "camera_terminal": daq_config.camera_trigger_line,
                    "planned_exposure_us": timing["exposure_us"],
                    "planned_gate_us": (ends[0] - starts[0]) * us_per_sample,
                    "planned_trigger_period_us": (starts[1] - starts[0]) * us_per_sample,
                    "planned_camera_low_us": (starts[1] - ends[0]) * us_per_sample,
                    "roi_px": f"{task.camera.roi_width}x{task.camera.roi_height}",
                    "planned_inter_frame_gap_us": timing["inter_frame_gap_samples"] * us_per_sample,
                    "planned_ni_samples": plan.sample_count,
                    "verified_ni_samples": None,  # play_waveform does not report a generated sample count.
                }
                logger.error("Formal SIM9 camera read failed: %s; %s", exc, context)
                detail = (
                    f"Prepared trigger={context['prepared_trigger_mode']}, "
                    f"camera terminal={context['camera_terminal']}; ROI={context['roi_px']}; "
                    f"planned exposure={context['planned_exposure_us']} us, "
                    f"gate={context['planned_gate_us']:g} us, "
                    f"trigger period={context['planned_trigger_period_us']:g} us, "
                    f"camera LOW interval={context['planned_camera_low_us']:g} us, "
                    f"inter-frame gap={context['planned_inter_frame_gap_us']:g} us, "
                    f"NI samples={context['planned_ni_samples']} (generated count unavailable)."
                )
                raise HardwareError(f"{exc}\nSIM9: {detail}") from exc
            raise
        if position_monitor is not None:
            position_monitor.complete_capture(expected_frames)
            position_diagnostics = finish_position_record(position_monitor)
        _raise_if_cancelled(stop_event)
    except Exception as exc:
        formal_acquisition_error = exc
    finally:
        # Camera/DAQ cleanup cannot wait behind an uninterruptible Z read.
        make_capture_hardware_safe_for_return()
        if position_monitor is not None:
            position_monitor.pause()
            try:
                position_monitor.check_health()
            except ZScanCancelled as cancellation:
                if formal_acquisition_error is None or isinstance(formal_acquisition_error, ZScanCancelled):
                    formal_acquisition_error = AcquisitionCancelled(str(cancellation))
            except Exception as monitor_error:
                formal_acquisition_error = monitor_error
            if isinstance(formal_acquisition_error, ZScanCancelled):
                formal_acquisition_error = AcquisitionCancelled(str(formal_acquisition_error))
            if position_monitor.active_record:
                try:
                    position_diagnostics = finish_position_record(position_monitor, formal_acquisition_error)
                except Exception as record_error:
                    formal_acquisition_error = record_error
                    position_diagnostics = position_monitor.record_summary()
        if z_scan_initial_z_um is not None and z_scan_config is not None:
            z_return_outcome = perform_z_return(
                stage_adapter=stage_adapter,
                target_z_um=z_scan_initial_z_um,
                requested=z_return_requested(z_scan_config),
                motion_started=z_scan_motion_started,
                on_status=on_status,
                task_id=task_id,
                z_scan_config=z_scan_config,
                position_monitor=position_monitor,
            )
            if z_scan_result is not None:
                z_scan_result = replace(z_scan_result, return_outcome=z_return_outcome)
            if formal_acquisition_error is not None:
                attach_z_return_outcome(formal_acquisition_error, z_return_outcome)

    if formal_acquisition_error is not None:
        if validated_stack is not None:
            formal_acquisition_error.completed_batch = make_completed_batch()
        raise formal_acquisition_error

    # 8) stack/timestamps 必须满足项目协议；任意不符立即抛 HardwareError。
    try:
        validated_stack = _validate_acquisition_result(stack, timestamps, expected_frames=expected_frames)
    except Exception as exc:
        if z_scan_initial_z_um is not None:
            attach_z_return_outcome(exc, z_return_outcome)
        raise

    # 9) 部分相机 SDK 不会逐帧回调 frame_callback，这里"补发"缺漏的事件，
    #    保证 GUI 永远收到 9 个 frame_captured 信号。
    for index, timestamp in enumerate(timestamps, start=1):
        if index not in emitted_frames:
            emit_frame_captured(index, timestamp)

    # 10) 广播"采集完成"事件，并返回打包好的 AcquisitionBatch。
    on_status("acquisition_complete", {"task_id": task_id, "stack_shape": list(stack.shape)})

    return make_completed_batch()


def run_z_stack_acquisition(
    *,
    task: SimTaskConfig,
    daq_config: DaqLineConfig,
    pattern_result: PatternPreparationResult,
    camera: CameraAdapter,
    slm: SlmAdapter,
    daq: DaqAdapter,
    stage_adapter: Any,
    z_scan_config: ZScanConfig,
    layer_sink: ZStackLayerSink,
    waveform_builder: NIDaqWaveformBuilder | None = None,
    task_id: str | None = None,
    on_status: StatusCallback = _noop_status,
    stop_event: Any | None = None,
    z_scan_plan: ZScanPlan | None = None,
    position_record_sink: Any | None = None,
) -> ZStackAcquisitionResult:
    """Own one exclusive position session for the complete formal Z-stack."""
    config = replace(z_scan_config, start_um=None)
    plan = z_scan_plan or preflight_z_scan_plan(stage_adapter, config)
    identifier = str(task_id or new_task_id())
    monitor = ZAcquisitionMonitor(
        stage_adapter, config.acquisition_position_check,
        task_id=identifier, targets_um=[*plan.positions, plan.anchor_z_um],
        stop_event=stop_event, record_sink=position_record_sink, on_status=on_status,
    )
    try:
        with monitor:
            return _run_z_stack_acquisition_impl(
                task=task, daq_config=daq_config, pattern_result=pattern_result,
                camera=camera, slm=slm, daq=daq, stage_adapter=monitor.session,
                z_scan_config=config, layer_sink=layer_sink, waveform_builder=waveform_builder,
                task_id=identifier, on_status=on_status, stop_event=stop_event,
                z_scan_plan=plan, position_record_sink=position_record_sink,
                position_monitor=monitor,
            )
    finally:
        monitor.handoff_report_state()


def _run_z_stack_acquisition_impl(
    *,
    task: SimTaskConfig,
    daq_config: DaqLineConfig,
    pattern_result: PatternPreparationResult,
    camera: CameraAdapter,
    slm: SlmAdapter,
    daq: DaqAdapter,
    stage_adapter: Any,
    z_scan_config: ZScanConfig,
    layer_sink: ZStackLayerSink,
    waveform_builder: NIDaqWaveformBuilder | None = None,
    task_id: str | None = None,
    on_status: StatusCallback = _noop_status,
    stop_event: Any | None = None,
    z_scan_plan: ZScanPlan | None = None,
    position_record_sink: Any | None = None,
    position_monitor: Any,
) -> ZStackAcquisitionResult:
    """Capture one complete formal SIM9 batch at each preflighted Z position.

    Up/Down begin at the current stage position. Center (Up/Down) starts at the
    lower/higher endpoint of a plan symmetric around that task-initial position;
    layer and frame order is always the acquisition order, including descent.
    Each accepted layer is handed synchronously to ``layer_sink`` so its bounded
    queue provides natural backpressure without adding disk I/O here.
    """
    parent_task_id = str(task_id or new_task_id())
    stack_config = replace(z_scan_config, start_um=None)
    stack_plan = z_scan_plan or preflight_z_scan_plan(stage_adapter, stack_config)
    requested_positions = tuple(stack_plan.positions)
    initial_z_um = float(stack_plan.anchor_z_um)
    total_layers = len(requested_positions)
    measured_positions: list[float] = []
    completed_layers = 0
    layer_shape: tuple[int, int, int] | None = None
    return_outcome = ZReturnOutcome(
        requested=z_return_requested(stack_config),
        target_z_um=initial_z_um,
        final_z_um=initial_z_um,
    )

    def terminal_result(
        status: Literal["complete", "cancelled", "failed"],
        message: str = "",
    ) -> ZStackAcquisitionResult:
        return ZStackAcquisitionResult(
            task_id=parent_task_id,
            requested_z_um=requested_positions,
            measured_z_um=tuple(measured_positions),
            completed_layers=completed_layers,
            total_layers=total_layers,
            layer_shape=layer_shape,
            status=status,
            message=message,
            return_outcome=return_outcome,
        )

    def emit_child_status(event: str, payload: dict[str, Any]) -> None:
        enriched = dict(payload)
        enriched.setdefault("parent_task_id", parent_task_id)
        on_status(event, enriched)

    on_status(
        "z_stack_starting",
        {
            "parent_task_id": parent_task_id,
            "total_layers": total_layers,
            "requested_z_um": list(requested_positions),
        },
    )

    operation_error: Exception | None = None
    terminal_status: Literal["complete", "cancelled", "failed"] = "complete"
    terminal_message = ""
    motion_started = False
    try:
        for plane_index, requested_z_um in enumerate(requested_positions):
            _raise_if_cancelled(stop_event)
            check_sink_health = getattr(layer_sink, "check_health", None)
            if callable(check_sink_health):
                check_sink_health()
            motion_started = True
            try:
                diagnostics = position_monitor.move_and_check(
                    float(requested_z_um), capture_kind="z_stack_sim9", plane_index=plane_index,
                )
            except ZScanCancelled as exc:
                raise AcquisitionCancelled(str(exc)) from exc
            measured_z_um = float(diagnostics["measured_z_um"])
            _raise_if_cancelled(stop_event)

            child_task_id = f"{parent_task_id}:z{plane_index:04d}"
            layer_error: Exception | None = None
            try:
                batch = run_single_acquisition(
                    task=task,
                    daq_config=daq_config,
                    pattern_result=pattern_result,
                    camera=camera,
                    slm=slm,
                    daq=daq,
                    waveform_builder=waveform_builder,
                    task_id=child_task_id,
                    on_status=emit_child_status,
                    stop_event=stop_event,
                    z_scan_config=None,
                    position_monitor=position_monitor,
                )
            except Exception as exc:
                layer_error = exc
                batch = getattr(exc, "completed_batch", None)
                if batch is None:
                    raise
            frames = _validate_acquisition_result(batch.stack, batch.timestamps, expected_frames=9)
            current_shape = tuple(int(value) for value in frames.shape)
            if layer_shape is None:
                layer_shape = current_shape
            elif current_shape != layer_shape:
                raise HardwareError(
                    f"Z-stack layer shape changed from {layer_shape!r} to {current_shape!r}."
                )
            if position_monitor.active_record:
                # An injected capture implementation still closes its position record.
                diagnostics.update(finish_position_record(position_monitor, layer_error))
            diagnostics.update(batch.metadata.get("z_position", {}))

            diagnostics.update({
                "anchor_z_um": initial_z_um,
                "direction": str(stack_config.direction),
                "step_um": float(stack_config.step_um),
                "frame_software_timestamps_s": [float(v) for v in batch.timestamps],
                "frame_hardware_timestamps_s": batch.metadata.get("frame_hardware_timestamps_s"),
                "waveform": batch.metadata.get("waveform"),
                "waveform_duration_s": batch.metadata.get("waveform_duration_s"),
                "daq_call_started_monotonic_s": batch.metadata.get("daq_call_started_monotonic_s"),
                "daq_call_finished_monotonic_s": batch.metadata.get("daq_call_finished_monotonic_s"),
                "daq_call_time_basis": batch.metadata.get("daq_call_time_basis"),
            })
            sim9_timing = batch.metadata.get(SIM9_TIMING_KEY)
            if isinstance(sim9_timing, dict):
                diagnostics[SIM9_TIMING_KEY] = sim9_timing
            layer_sink.submit_z_layer(
                plane_index=int(plane_index),
                frames=frames,
                requested_z_um=float(requested_z_um),
                measured_z_um=measured_z_um,
                batch_id=child_task_id,
                stop_event=None,  # Preserve a complete layer even after a late cancellation.
                diagnostics=diagnostics,
            )
            measured_positions.append(measured_z_um)
            completed_layers += 1
            if layer_error is not None:
                raise layer_error
            _raise_if_cancelled(stop_event)
            on_status(
                "z_stack_layer_accepted",
                {
                    "parent_task_id": parent_task_id,
                    "batch_id": child_task_id,
                    "plane_index": int(plane_index),
                    "total_layers": total_layers,
                    "requested_z_um": float(requested_z_um),
                    "measured_z_um": measured_z_um,
                    "layer_shape": list(current_shape),
                },
            )

    except AcquisitionCancelled as exc:
        operation_error = exc
        terminal_status = "cancelled"
        terminal_message = str(exc)
    except Exception as exc:
        operation_error = exc
        terminal_message = str(exc)
        terminal_status = "failed"
    finally:
        try:
            camera.disarm()
        except Exception:
            logger.warning("Failed to disarm camera during Z-stack cleanup.", exc_info=True)
        try:
            daq.set_all_low(daq_config.device_name)
        except Exception:
            logger.warning("Failed to set DAQ outputs low during Z-stack cleanup.", exc_info=True)
        try:
            finish_position_record(position_monitor, operation_error)
        except Exception as record_error:
            operation_error = record_error
            terminal_status = "failed"
            terminal_message = str(record_error)

        return_outcome = perform_z_return(
            stage_adapter=stage_adapter,
            target_z_um=initial_z_um,
            requested=z_return_requested(stack_config),
            motion_started=motion_started,
            on_status=on_status,
            task_id=parent_task_id,
            z_scan_config=stack_config,
            position_monitor=position_monitor,
        )
        if operation_error is not None:
            attach_z_return_outcome(operation_error, return_outcome)

    if operation_error is not None:
        partial = terminal_result(terminal_status, terminal_message)
        if terminal_status == "cancelled":
            terminal_error = ZStackAcquisitionCancelled(terminal_message, partial)
        else:
            terminal_error = ZStackAcquisitionFailed(terminal_message, partial)
        attach_z_return_outcome(terminal_error, return_outcome)
        raise terminal_error from operation_error

    result = terminal_result("complete")
    on_status(
        "z_stack_complete",
        {
            "parent_task_id": parent_task_id,
            "completed_layers": result.completed_layers,
            "total_layers": result.total_layers,
            "layer_shape": list(result.layer_shape) if result.layer_shape is not None else None,
            "return_outcome": result.return_outcome.as_dict(),
        },
    )
    return result
