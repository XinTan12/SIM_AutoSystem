"""历史微流控主界面与当前 SIM 控制链路的集成入口。

这个文件承载旧版 CellSorting GUI 的大部分业务槽函数，同时把 sim_control 的配置、预览、SLM Running Order 和正式 SIM9 采集接入到同一个主窗口。它通过 PyQt5 信号槽连接相机线程、MCU 触发线程、ROI 显示和 SIM controller；本次只补结构注释，不改历史控制逻辑。
"""

if __name__ == "__main__":
    # 直接运行本文件时转到微流控统一入口（含启动前检查）。放在所有 import 之前：
    # 不先加载相机 DLL 等模块，也避免本文件以 __main__ 和 control_wangbo.main 两个名字各加载一次。
    import sys as _sys
    from pathlib import Path as _Path

    _REPO_ROOT = str(_Path(__file__).resolve().parents[3])
    if _REPO_ROOT not in _sys.path:
        _sys.path.insert(0, _REPO_ROOT)
    from systems.microfluidics.app import main as _microfluidics_main

    raise SystemExit(_microfluidics_main())

import copy
from concurrent.futures import ThreadPoolExecutor
import html
import sys
from PyQt5.QtCore import QEvent, QMetaObject, QObject, QRegExp, QSize, QThread, Qt, pyqtSlot,pyqtSignal,QTimer
from PyQt5.QtGui import QFont, QFontMetrics, QImage, QPixmap, QRegExpValidator, QResizeEvent, QTextLayout, QTextOption
import PyQt5.QtWidgets as qw
from PyQt5.QtSerialPort import QSerialPortInfo
import MCUTriggerThread
from PyQt5.QtWidgets import QApplication
import mvsdk
import FastCameraThread
import cv2
import math
import json
import logging
from dataclasses import asdict
from datetime import datetime
import os
import time
from collections import deque
import pandas as pd
from pathlib import Path
import tkinter as tk
from tkinter import messagebox
from threading import Event, Lock
import numpy as np
from PyQt5.QtWidgets import QScrollArea
#import torch 

# 仓库根：本文件在 systems/microfluidics/control_wangbo/ 下，向上三级。
PROJECT_ROOT = Path(__file__).resolve().parents[3]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.append(str(PROJECT_ROOT))

import CellSorting_ui
from sim_control.config_store import (
    DEFAULT_RECONSTRUCTION_OUTPUT_DIR,
    app_config_from_dict,
    app_config_to_dict,
    load_app_config,
    save_app_config,
)
from sim_control.controller import (
    WHITE_TEST_PATTERN,
    NoMatchingFormalRunningOrder,
    SimAcquisitionController,
    immediate_live_wavelength_matches,
)
from sim_control.illumination_na import (
    effective_reconstruction_config,
    illumination_na_from_radius,
    illumination_na_from_running_order_name,
)
from sim_control.led_power_controller import LedPowerController
from sim_control.live_view import SimLiveViewWindow
from sim_control.daq_testing import TEST_CAPTURE_ROOT, DaqTestRunner, _PulseTestWorker, build_daq_test_target_items
from sim_control.gui import (
    create_camera_adapter_for_backend,
    create_daq_adapter_for_backend,
    populate_daq_line_combos,
    read_daq_config_from_line_combos,
)
from sim_control.models import (
    DEFAULT_SIM_OBJECTIVE_ID,
    LASER_ROLE_MAP,
    RED_LASER_CHOICES,
    SIM_OBJECTIVES,
    SUPPORTED_LASERS,
    SimTaskConfig,
    Z_SCAN_CENTER_DIRECTIONS,
    Z_SCAN_DIRECTIONS,
    Z_SCAN_EXPOSURE_PRESETS_MS,
    ZScanConfig,
    new_task_id,
    supported_lasers_for,
)
from sim_control.pipeline import RawStackSaveWorker, ReconstructionWorker, _safe_filename_token
from sim_control.preview import SimPreviewController, SingleCaptureResult
from sim_control.runtime_diagnostics import RuntimeDiagnostics
from sim_control.summary import build_sim_settings_summary
from sim_control.z_scan_stability_test import run_z_scan_stability_test
from sim_control.z_stability import test_z_position_check_settings
from sim_control.z_stability_test_io import ZStabilityTestWriter
from sim_control.z_scan_timing_history import DEFAULT_Z_SCAN_TIMING_HISTORY_PATH, load_z_scan_timing_records
from sim_control.sim_camera_presets import (
    DEFAULT_SIM_CAMERA_SIZE,
    SIM_CAMERA_SIZE_PRESETS,
    SIM_CAMERA_ROI_STEP_PX,
    build_sim_camera_size_presets,
    centered_sim_camera_roi_origin,
    is_full_frame_sim_camera_size,
    labels_for_sim_camera_size_presets,
    normalize_sim_camera_roi,
    sim_camera_roi_origin_bounds,
    size_from_sim_camera_label,
)

logger = logging.getLogger(__name__)

# SIM 集成区使用毫秒级 UI 控件，进入 sim_control 前统一转换为微秒级配置。
SIM_EXPOSURE_MIN_MS = 1
SIM_EXPOSURE_MAX_MS = 10_000
SIM_EXPOSURE_DEFAULT_MS = 10
SIM_PREVIEW_EXPOSURE_US = 30_000
SIM_BIT_DEPTH_DEFAULT = 16
USER_FACING_BIT_DEPTHS = (8, 12, 16)
SIM_RUNTIME_LED_SIZE_PX = 16
SIM_RUNTIME_LED_RADIUS_PX = SIM_RUNTIME_LED_SIZE_PX // 2
SIM_RUNTIME_LED_GRAY_STYLE = (
    f"background-color: #8b949e; border-radius: {SIM_RUNTIME_LED_RADIUS_PX}px;"
)
SIM_RAW_STACK_DEFAULT_FOLDER = PROJECT_ROOT / "data" / "sim_9frames"
SIM_RAW_STACK_DEFAULT_SUFFIX = ""


def _two_line_save_preview_text(text, font, width, paint_device):
    """Wrap using the label's actual font metrics, eliding only the second line."""
    if width <= 0:
        return text
    layout = QTextLayout(text, font, paint_device)
    option = QTextOption()
    option.setWrapMode(QTextOption.WrapAtWordBoundaryOrAnywhere)
    layout.setTextOption(option)
    layout.beginLayout()
    lines = []
    try:
        for _ in range(3):
            line = layout.createLine()
            if not line.isValid():
                break
            line.setLineWidth(width)
            lines.append((line.textStart(), line.textLength()))
    finally:
        layout.endLayout()
    if len(lines) <= 2:
        return text
    first_start, first_length = lines[0]
    second_start = lines[1][0]
    metrics = QFontMetrics(font, paint_device)
    second = metrics.elidedText(text[second_start:], Qt.ElideMiddle, width)
    return text[first_start:first_start + first_length].rstrip() + "\n" + second


class _CellSortingScrollArea(QScrollArea):
    """在同一组静态控件上切换双栏和单栏，通过滚动访问下方模块。"""

    def __init__(self, columns: qw.QBoxLayout, parent: qw.QWidget) -> None:
        super().__init__(parent)
        self._columns = columns

    def resizeEvent(self, event: QResizeEvent) -> None:
        self._update_column_direction()
        super().resizeEvent(event)

    def eventFilter(self, source: QObject, event: QEvent) -> bool:
        if source is self.widget() and event.type() == QEvent.LayoutRequest:
            self._update_column_direction()
        return super().eventFilter(source, event)

    def _update_column_direction(self) -> None:
        content = self.widget()
        if content is None:
            return

        columns = self._columns
        outer_margins = content.layout().contentsMargins()
        column_margins = columns.contentsMargins()
        panel_width = sum(columns.itemAt(index).minimumSize().width() for index in range(2))
        required_width = (
            panel_width + columns.spacing()
            + outer_margins.left() + outer_margins.right()
            + column_margins.left() + column_margins.right()
        )
        # 始终预留纵向滚动条宽度，防止切换布局后滚动条显隐导致反复换栏。
        available_width = self.maximumViewportSize().width() - self.verticalScrollBar().sizeHint().width()
        wide = available_width >= max(1120, required_width)
        direction = qw.QBoxLayout.LeftToRight if wide else qw.QBoxLayout.TopToBottom
        if columns.direction() != direction:
            columns.setDirection(direction)
            columns.setStretch(0, 3 if wide else 0)
            columns.setStretch(1, 2 if wide else 0)


def setup_scrollable_cellsorting_ui(window, ui):
    """按工作区尺寸打开主界面，并提供随视口调整的滚动布局。"""
    content_widget = qw.QWidget()
    ui.setupUi(content_widget)
    content_size = content_widget.size()

    scroll_area = _CellSortingScrollArea(ui.layout_main_columns, window)
    scroll_area.setObjectName("cellsortingScrollArea")
    scroll_area.setFrameShape(qw.QFrame.NoFrame)
    scroll_area.setWidgetResizable(True)
    scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
    scroll_area.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
    scroll_area.setWidget(content_widget)

    layout = qw.QVBoxLayout(window)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(0)
    layout.addWidget(scroll_area)

    window.setObjectName(content_widget.objectName())
    window.setWindowTitle(content_widget.windowTitle())
    window.setCursor(content_widget.cursor())
    window.setMouseTracking(content_widget.hasMouseTracking())
    screen = window.screen()
    if screen is not None:
        available = screen.availableGeometry().size() - QSize(24, 48)
        content_size = content_size.boundedTo(available.expandedTo(QSize(1, 1)))
    window.resize(content_size)
    QMetaObject.connectSlotsByName(window)

    window.cellsorting_content_widget = content_widget
    window.cellsorting_scroll_area = scroll_area
    return scroll_area, content_widget


def clone_sim_app_config(config):
    """通过配置序列化往返生成深拷贝，避免直接修改调用方持有的 AppConfig。"""
    return app_config_from_dict(app_config_to_dict(config))


def classify_sim_z_scan_acquisition(z_scan_config, *, raw_only):
    """Return the formal-acquisition branch for the Z-Scan three-state UI.

    ``z_stack`` is intentionally available only to the manual raw SIM9 entry.
    The reconstruction/MCU entry has no multi-plane result contract, so that
    combination is rejected before any preview, stage, laser, or device action.
    """
    if not bool(getattr(z_scan_config, "enabled", False)):
        return "single"
    if bool(getattr(z_scan_config, "select_focus_plane", True)):
        return "autofocus"
    return "z_stack" if bool(raw_only) else "blocked_z_stack"


def _zscan_return_outcome_payload(source):
    """Normalize a return outcome from a result attribute or acquisition metadata."""
    if source is None:
        return {}
    if isinstance(source, dict):
        outcome = source.get("return_outcome")
        metadata = source.get("metadata", source)
    else:
        outcome = getattr(source, "return_outcome", None)
        metadata = getattr(source, "metadata", None)
    if outcome is None and isinstance(metadata, dict):
        z_scan_metadata = metadata.get("z_scan", {})
        if isinstance(z_scan_metadata, dict):
            outcome = z_scan_metadata.get("return_outcome")
        if outcome is None:
            outcome = metadata.get("return_outcome")
    if outcome is None:
        return {}

    def read(name, default=None):
        if isinstance(outcome, dict):
            return outcome.get(name, default)
        return getattr(outcome, name, default)

    return {
        "requested": bool(read("requested", False)),
        "attempted": bool(read("attempted", False)),
        "succeeded": bool(read("succeeded", False)),
        "target_z_um": read("target_z_um"),
        "final_z_um": read("final_z_um"),
        "error": str(read("error", "") or ""),
    }


def _zscan_return_message(source):
    """Build a concise user-facing return summary without changing scan status."""
    outcome = _zscan_return_outcome_payload(source)
    if not outcome or not outcome["requested"]:
        return ""
    if outcome["succeeded"]:
        final_z_um = outcome.get("final_z_um")
        try:
            return f"Returned to initial Z ({float(final_z_um):.2f} um)."
        except (TypeError, ValueError):
            return "Returned to initial Z."
    if outcome["attempted"]:
        error = outcome.get("error")
        return f"Return failed: {error}." if error else "Return failed."
    return "Return was requested but not attempted."


def merge_legacy_sim_control_payload(base_config, legacy_payload):
    """把旧配置文件中的 SIM 片段合并到当前默认配置，同时保留当前配置路径。"""
    merged = clone_sim_app_config(base_config)
    if not legacy_payload:
        return merged

    legacy_config = app_config_from_dict(legacy_payload)
    merged.daq = legacy_config.daq
    merged.camera = legacy_config.camera
    merged.timing = legacy_config.timing
    merged.z_scan = legacy_config.z_scan
    merged.reconstruction = legacy_config.reconstruction
    merged.pattern_files = list(legacy_config.pattern_files)
    merged.selected_running_order = legacy_config.selected_running_order
    merged.selected_laser_nm = legacy_config.selected_laser_nm
    # 机器红光身份必须随配置一起合并，否则加载 647 机器配置会回落默认 638。
    merged.red_laser_nm = legacy_config.red_laser_nm
    merged.selected_running_order = ""
    # LED 的本机连接参数和工作预设由当前机器管理，旧实验配置不覆盖它。
    merged.config_path = base_config.config_path
    return merged


def create_sim_runtime_led(parent, object_name=""):
    led = qw.QLabel(parent)
    if object_name:
        led.setObjectName(object_name)
    led.setFixedSize(SIM_RUNTIME_LED_SIZE_PX, SIM_RUNTIME_LED_SIZE_PX)
    led.setText("")
    led.setStyleSheet(SIM_RUNTIME_LED_GRAY_STYLE)
    return led


def apply_real_hardware_preference(config, camera_devices, slm_devices, daq_devices):
    """根据探测到的真实设备更新配置，让主界面优先选择已连接的相机、SLM 和 DAQ。"""
    updated = clone_sim_app_config(config)
    if camera_devices:
        current_label = (updated.camera.device_label or "").strip().lower()
        matching_camera = next(
            (device for device in camera_devices if int(device.get("index", -1)) == int(updated.camera.device_index)),
            None,
        )
        if matching_camera is None:
            matching_camera = camera_devices[0]
        elif current_label != str(matching_camera.get("display", "")).strip().lower():
            matching_camera = camera_devices[0]
        updated.camera.device_index = int(matching_camera.get("index", 0))
        updated.camera.device_label = str(matching_camera.get("display", ""))
    return updated


def sim_exposure_us_to_ms(exposure_us):
    """把 SIM 配置中的微秒曝光换算成旧主界面 spinbox 使用的毫秒整数。"""
    value_ms = int(round(float(exposure_us) / 1000.0))
    return max(SIM_EXPOSURE_MIN_MS, min(SIM_EXPOSURE_MAX_MS, value_ms))


def sim_exposure_ms_to_us(exposure_ms):
    """把主界面毫秒输入转换回 SIM 配置持久化使用的微秒值。"""
    value_ms = int(round(float(exposure_ms)))
    value_ms = max(SIM_EXPOSURE_MIN_MS, min(SIM_EXPOSURE_MAX_MS, value_ms))
    return value_ms * 1000


def normalize_legacy_sim_exposure_setting(exposure_value):
    """兼容旧配置里可能混用毫秒和微秒的曝光字段，并统一输出毫秒值。"""
    value = int(round(float(exposure_value)))
    if value > SIM_EXPOSURE_MAX_MS:
        return sim_exposure_us_to_ms(value)
    return max(SIM_EXPOSURE_MIN_MS, min(SIM_EXPOSURE_MAX_MS, value))


def sim_bit_depth_to_label(bit_depth):
    """把相机位深整数格式化成主界面下拉框的显示文本。"""
    value = int(round(float(bit_depth)))
    return f"{value}-bit"


def sim_bit_depth_from_label(label, default=SIM_BIT_DEPTH_DEFAULT):
    """从下拉框文本中解析相机位深；无数字时回退到默认位深。"""
    digits = "".join(ch for ch in str(label) if ch.isdigit())
    if not digits:
        return int(default)
    return int(digits)


class _ConnectWorker(QObject):
    """One-shot hardware-connect worker; runs ``fn()`` in a QThread and reports back.

    Signals are emitted in order: ``signal_success`` or ``signal_error``, then ``signal_finished``.
    The caller is responsible for calling ``thread.quit()`` and ``thread.wait()`` in the
    ``signal_finished`` slot.
    """

    signal_success = pyqtSignal(object)
    signal_error = pyqtSignal(str)
    signal_finished = pyqtSignal()

    def __init__(self, fn, parent=None, cleanup_fn=None):
        super().__init__(parent)
        self._fn = fn
        self._cleanup_fn = cleanup_fn

    @pyqtSlot()
    def run(self) -> None:
        try:
            result = self._fn()
            self.signal_success.emit(result)
        except Exception as exc:
            if self._cleanup_fn is not None:
                try:
                    self._cleanup_fn()
                except Exception:
                    pass
            self.signal_error.emit(str(exc))
        finally:
            self.signal_finished.emit()


class _GuiCallbackBridge(QObject):
    """把一次性 worker 的 Python 回调安全投递回 GUI 所在线程。"""

    def __init__(self, on_success=None, on_error=None, on_finished=None, parent=None):
        super().__init__(parent)
        self._on_success = on_success
        self._on_error = on_error
        self._on_finished = on_finished

    @pyqtSlot(object)
    def slot_success(self, payload):
        if self._on_success is not None:
            self._on_success(payload)

    @pyqtSlot(str)
    def slot_error(self, message):
        if self._on_error is not None:
            self._on_error(str(message))

    @pyqtSlot()
    def slot_finished(self):
        if self._on_finished is not None:
            self._on_finished()


# MainWindow 同时承载历史微流控界面和新增 SIM 控制状态，是两个子系统的集成边界。
class MainWindow(qw.QWidget):
    
    # 创建发送mindvision相机设置参数的信号
    """历史微流控主窗口，同时集成 SIM 配置、预览、硬件状态和正式采集入口。"""
    signal_sendImageProcessingPara = pyqtSignal(dict)  #以字典的形式发送图像处理相关参数
    # 创建发送sCMOS相机参数的信号
    signal_sendImageProcessingPara_sCMOS = pyqtSignal(dict)  #以字典的形式发送sCMOS图像处理相关参数
    #发送单片机线程的参数
    signal_updataMCURecevieParameter      = pyqtSignal(dict)  #以字典的形式发送单片机信号相关参数
    # 创建发送图像保存微流控参数的信号
    signal_sendExperimentImfo      = pyqtSignal(dict)
    # 手动控制rinse微流控管道信号
    signal_btn_rinseChannelCapture = pyqtSignal()      
    signal_btn_rinseChannelSort    = pyqtSignal() 
    signal_btn_rinseChannelRelease = pyqtSignal() 
    signal_btn_rinseChannel_OFF    = pyqtSignal()
    # 发送背景图片 背景图片变量的创建应该在打开相机那里
    signal_sendBackgroundFrame = pyqtSignal(object)
    # 手动控制Trigger的信号
    signal_btn_triggerCapture        = pyqtSignal()
    signal_btn_triggerReleaseSort    = pyqtSignal()
    signal_btn_triggerRelease        = pyqtSignal() 
    signal_updataFastCamera_maxGray  = pyqtSignal(int) 
    signal_setImageProcessingWay_UIThread = pyqtSignal(int) #改变ROI的识别模式
    #手动捕获细胞是否为目标细胞
    signal_isTarget = pyqtSignal(int,int)  #第一位只能是7；第二位： -1:非目标细胞; 0:非目标细胞,miss了; 1:目标细胞
    # Z-Scan 后台 worker 的进度事件经此信号转回 GUI 主线程（禁止 worker 线程直接动控件）。
    signal_zscan_status = pyqtSignal(str, dict)
    # B6：GUI 线程跨线程向常驻 recon worker 下发配置快照（queued slot），不裸 setter。
    signal_reconstruction_config_changed = pyqtSignal(object)
    signal_request_raw_save = pyqtSignal(object, str)
    signal_request_single_frame_save = pyqtSignal(str, object, str, dict)
    signal_roi_export_finished = pyqtSignal(bool, str, object)


    def __init__(self):
        super().__init__()
        # 初始化UI
        self.ui = CellSorting_ui.Ui_Single_Cell_Sorting()
        setup_scrollable_cellsorting_ui(self, self.ui)
        self.sim_app_config = load_app_config()
        self.sim_camera_adapter = None
        self.sim_acquisition_controller = None
        self.sim_preview_controller = None
        self.sim_preview_window = SimLiveViewWindow(self)
        self.sim_preview_window.close_requested.connect(self._on_sim_live_view_closed)
        live_ui = self.sim_preview_window.ui
        # Startup, Save/Load and acquisition also need these controls while Live is hidden.
        self.ui.spb_sCMOS_ROI_X = live_ui.spb_sCMOS_ROI_X
        self.ui.spb_sCMOS_ROI_Y = live_ui.spb_sCMOS_ROI_Y
        self.ui.spb_sCMOS_exposureTime = live_ui.spb_sCMOS_exposureTime
        self.ui.cmb_sCMOS_imageSize = live_ui.cmb_sCMOS_imageSize
        self.ui.cmb_sCMOS_bitDepth = live_ui.cmb_sCMOS_bitDepth
        self.ui.cmb_sCMOS_laser = live_ui.cmb_sCMOS_laser
        self._sim_preview_request_generation = 0
        self._sim_live_stop_pending = False
        self.sim_runtime_backend_signature = None
        self.sim_preview_backend_signature = None
        self.sim_runtime_timing_snapshot = {}
        self.sim_camera_connected = False
        self._sim_camera_disconnecting = False
        self.sim_available_cameras = []
        self.sim_slm_connected = False
        self.sim_available_slms = []
        self.sim_preview_active = False
        self.sim_preview_requested = False
        self.sim_preview_restart_requested = False
        self.sim_preview_stop_in_progress = False
        self.sim_acquisition_in_progress = False
        self._single_capture_job = None
        self._single_capture_last_path = ""
        self._single_capture_camera_fault = False
        self.sim_resume_preview_after_acquisition = False
        # --- immediate-live（找样品）GUI 运行态（不落盘）---
        # confirmed：是否已收到 preview_started（真正出帧），是激光点亮的唯一前置凭据；
        # sim_preview_active 早于它置位，不能当凭据。
        self.sim_preview_started_confirmed = False
        # 连接时后台 worker 扫描缓存的 immediate RO 列表（已带 activation/parsed wavelength）。
        self.sim_immediate_ro_items = []
        self.sim_immediate_live_active = False
        self._sim_preview_pattern_stop_failed = False
        self.sim_immediate_active_ro_index = None
        self.sim_immediate_active_wavelength = None
        # 两阶段 pending：preview 未确认时先等 preview_started 再点灯。
        self._immediate_pending = None  # dict | None: {token, mode, ro_index, wavelength}
        self._immediate_pending_token = 0
        # planned restart：immediate-live 期间因 ROI/曝光内部重启 preview，需保住激光不关。
        self.sim_preview_planned_restart = False
        # GUI 自维护的 start/restart 序号（对外 preview_started 无 generation）。
        self.sim_preview_start_seq = 0
        self.sim_last_reconstruction_result = None
        self.sim_last_z_stack_result = None
        self._sim_z_stack_acquisition_pending = {}
        self.sim_recon_thread = None
        self.sim_recon_worker = None
        self.sim_raw_stack_save_thread = None
        self.sim_raw_stack_save_worker = None
        self.sim_current_task_id = ""
        self.sim_current_acquisition_raw_only = False
        self.sim_raw_stack_save_finished_task_ids = set()
        self._sim_controller_close_pending = False
        self._sim_pipeline_close_pending = False
        self._sim_device_refresh_thread = None
        self._sim_device_refresh_worker = None
        self._sim_device_refresh_bridge = None
        self._sim_device_refresh_kind = None
        self._sim_startup_slm_refresh_pending = False
        self._sim_camera_apply_thread = None
        self._sim_camera_apply_worker = None
        self._sim_camera_apply_bridge = None
        self._sim_hardware_command_thread = None
        self._sim_hardware_command_worker = None
        self._sim_hardware_command_bridge = None
        self.sim_save_next_number = 1
        self._sim_raw_pending_save_specs = {}
        self.sim_last_preview_sequence = -1
        self.sim_zscan_timing_records_cache = None
        self.sim_zscan_timing_history_signature = None
        self.sim_camera_sensor_size = DEFAULT_SIM_CAMERA_SIZE
        self.sim_camera_size_presets = SIM_CAMERA_SIZE_PRESETS
        self.sim_camera_roi_step_px = SIM_CAMERA_ROI_STEP_PX
        self.sim_preview_restart_timer = QTimer(self)
        self.sim_preview_restart_timer.setSingleShot(True)
        self.sim_preview_restart_timer.timeout.connect(self.restart_sim_preview_with_current_settings)
        self.sim_preview_poll_timer = QTimer(self)
        self.sim_preview_poll_timer.timeout.connect(self.poll_latest_sim_preview_frame)
        # 旧版相机显示采用有界 latest-frame-wins：采集线程只提交快照，
        # GUI 定时器按固定频率消费，避免高帧率下槽函数和 QImage 转换积压。
        self._legacy_latest_fast_snapshot = None
        self.legacy_display_timer = QTimer(self)
        self.legacy_display_timer.setInterval(33)
        self.legacy_display_timer.timeout.connect(self._poll_latest_fast_camera_snapshot)
        self.legacy_display_timer.start()
        self.runtime_diagnostics = RuntimeDiagnostics("integrated_gui")
        self.runtime_diagnostics.start()
        self.runtime_heartbeat_timer = QTimer(self)
        self.runtime_heartbeat_timer.setInterval(250)
        self.runtime_heartbeat_timer.timeout.connect(self._runtime_heartbeat)
        self.runtime_heartbeat_timer.start()
        # 两阶段 / planned-restart 等 preview_started 的超时看门狗用 QTimer.singleShot + 捕获
        # token 实现（见 _begin_immediate_pending），陈旧超时按 token 失配被忽略、无竞态。
        self.sim_stage_position_timer = QTimer(self)
        self.sim_stage_position_timer.setInterval(500)
        self.sim_stage_position_timer.timeout.connect(self.poll_sim_stage_position)
        self.UI_Init()
        self.setup_sim_save_path_module()
        self.setup_sim_runtime_status_widgets()
        self.setup_sim_z_position_widgets()
        self.setup_sim_zscan_module()
        self.setup_sim_daq_module()
        self.setup_sim_recon_module()
        # 初始化统计细胞ID和个数
        self.cell_ID = 0                   # 用来记录是哪次细胞的
        self.totalNumb_capture = 0
        self.totalNumb_trapped = 0
        self.trappedCell_miss  = 0
        self.totalNumb_relese = 0
        self.totalNumb_functionMeasurement_start = 0
        self.totalNumb_functionMeasurement_end = 0
        self.functionMeasurement_start_miss = 0
        self.functionMeasurement_end_miss = 0
        self.totalNumb_collected = 0       
        self.collectedCell_miss  = 0
        # 初始化串口和相机的变量
        self.portName = []
        self.cameraList = []
        #初始化相机和单片机线程
        self.FastCameraThread = None
        self.MCUTriggerThread = None
        self.sCMOSCameraThread = None
        # 旧版设备关闭必须等实际 worker finished 后才释放引用；否则 Qt 会在
        # 原生 SDK 仍占用句柄时销毁 QThread，下一次连接可能与旧调用并发。
        self._legacy_camera_stop_pending = None
        self._legacy_camera_stop_bridge = None
        self._legacy_camera_refresh_thread = None
        self._legacy_camera_refresh_worker = None
        self._legacy_camera_refresh_bridge = None
        self._mcu_stop_pending = None
        self._mcu_stop_bridge = None
        self._legacy_close_retry_scheduled = False
        # 关闭请求只在 GUI 线程内短暂重试；原生 SDK 不返回时不继续制造
        # 无限 close() 事件，保留后台线程引用并把状态交给用户/后续完成信号。
        self._close_retry_started_at = None
        self._close_retry_timeout_reported = False
        self._close_retry_timeout_s = 5.0
        self._close_legacy_cleanup_pending = False
        #sCMOS 连接按钮初始化
        "sCMOS图像处理的相关参数预设"
        self.sCMOS_gaussianKernel = 7
        self.sCMOS_gaussBlurSigma = 0.8
        self.sCMOS_morphologyKernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (15,15)) #椭圆形核
        self.sCMOS_openTimes = 1
        self.sCMOS_closeTimes = 1
        self.sCMOS_minArea = 3000
        self.sCMOS_Bi_threshold = 150
        self.function_min_delta_lenth = 1
        self.function_max_delta_lenth = 1000
        self.functionROI_X = 0
        self.functionROI_Y = 0
        self.functionROI_width = 70
        self.functionROI_height = 70
        #设置基于图像分析的Trigger模块的状态
        self.btn_enterImageProcessingModel_state   = False
        self.btn_runScreenCell_continue_state      = False
        self.btn_runScreenCell_single_state        = False
        self.btn_saveROIImage_state                = False
        self.clouseVideoSivingModel     = False
        # 提取背景图片按钮状态
        self.btn_backgroundExtract_state = False
        self.index_number = 0  #初始化显示图像的索引，根据索引每次显示对应的ROI的背景差值图

        self.index_sCMOS_number = 0 #用于间隔保存显示sCMOS的二值化图像
        self.sCMOS_ROI_Bg = None #用于储存sCMOS的ROI的背景图像，由capture trigger信号触发，当信号发生时，将当前帧的前第5帧的ROI图像（深拷贝）作为背景图，每次促发capture信号都更新

        # 立即执行一次扫描
        self.btn_refresh_camera_function()
        
        #统计ROI图像处理的参数
        #初始化统一数据的队列
        self.roi_data_queue = deque(maxlen = 50000) #限制最大的队列数量3W个
        #初始化文件保存目录
        "这个应该放在保存数据的数组中"
        #保存的文件夹名字
        self.output_dir = Path(os.path.dirname(__file__)) / (str(time.strftime("%Y%m%d")) + "ROI_recordData")
        self.output_dir.mkdir(exist_ok=True)
        self.btn_exportROIData_state = False
        self.lock = Lock()  # 创建一个线程锁
        self._roi_export_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="roi-csv-writer")
        self._roi_export_future = None
        self._roi_image_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="roi-image-writer")
        self.signal_roi_export_finished.connect(self._on_roi_export_finished)
        "自动加载参数"
        # 程序启动时自动加载 default.json
        # 恢复标志位
        self.is_auto_loading = False
        self._loading_configure_settings = False
        default_path = Path(__file__).parent / "lastConfiguration.json"
        if default_path.exists():
            self.load_configure_settings(default_path, apply_legacy_sim_camera_settings=False)
        else:
            print("未找到默认配置文件 lastConfiguration.json")
        self.sync_sim_camera_controls_from_config()
        self.refresh_sim_settings_summary()
        self._refresh_initial_sim_devices()
        self.setup_led_power_control()

    @pyqtSlot()
    def _runtime_heartbeat(self):
        controller = getattr(self, "sim_acquisition_controller", None)
        if getattr(self, "_sim_stage_position_closing", False):
            operation = "closing"
        elif getattr(self, "_sim_hardware_command_thread", None) is not None:
            operation = "sim_hardware_command"
        elif getattr(self, "_sim_device_refresh_thread", None) is not None:
            operation = "sim_device_refresh"
        elif getattr(self, "_sim_camera_apply_thread", None) is not None:
            operation = "sim_camera_apply"
        elif getattr(self, "_main_daq_refresh_thread", None) is not None:
            operation = "daq_refresh"
        elif getattr(self, "_legacy_camera_refresh_thread", None) is not None:
            operation = "legacy_camera_refresh"
        elif getattr(self, "_daq_test_thread", None) is not None:
            operation = "daq_test"
        elif bool(getattr(controller, "is_busy", False)):
            operation = "acquisition"
        else:
            operation = "idle"
        self.runtime_diagnostics.beat(
            operation=operation,
            queues={
                "legacy_camera": int(getattr(self, "FastCameraThread", None) is not None),
                "mcu": int(getattr(self, "MCUTriggerThread", None) is not None),
                "daq_test": int(getattr(self, "_daq_test_thread", None) is not None),
                "sim_device_refresh": int(getattr(self, "_sim_device_refresh_thread", None) is not None),
                "sim_hardware_command": int(getattr(self, "_sim_hardware_command_thread", None) is not None),
                "daq_refresh": int(getattr(self, "_main_daq_refresh_thread", None) is not None),
                "legacy_camera_refresh": int(
                    getattr(self, "_legacy_camera_refresh_thread", None) is not None
                ),
                "recognition_dropped": int(
                    getattr(getattr(getattr(self, "FastCameraThread", None), "image_processor", None),
                            "dropped_frame_count", 0)
                ),
            },
        )

    def setup_led_power_control(self):
        """只接线静态按钮；串口创建、查询和关闭由独立 worker 完成。"""
        if getattr(self, "led_power_controller", None) is not None:
            return
        self._led_close_pending = False
        self._led_power_last_error = ""
        controller = LedPowerController(
            self.sim_app_config.led_power, self.sim_app_config.backend, self,
        )
        self.led_power_controller = controller
        self.ui.btn_led_connect.clicked.connect(self._on_led_connect_clicked)
        self.ui.btn_led_power.clicked.connect(lambda _checked=False: controller.toggle())
        controller.state_changed.connect(self._on_led_power_state_changed)
        controller.busy_changed.connect(self._on_led_power_busy_changed)
        controller.error.connect(self._on_led_power_error)
        controller.shutdown_finished.connect(self._on_led_power_shutdown_finished)
        self._refresh_led_power_controls()

    def _on_led_connect_clicked(self, _checked=False):
        controller = self.led_power_controller
        if controller.is_connected:
            controller.disconnect()
        else:
            controller.initialize()

    def _led_power_tooltip(self, message):
        config = self.sim_app_config.led_power
        def protection_label(value):
            return "开启" if value is True else ("关闭" if value is False else str(value))

        summary = (
            f"配置：{config.voltage_v} V / {config.current_a} A；"
            f"OVP {protection_label(config.ovp_enabled)}，"
            f"OCP {protection_label(config.ocp_enabled)}。"
        )
        previous_error = getattr(self, "_led_power_last_error", "")
        return "\n".join(filter(None, (message, summary, previous_error)))

    def _on_led_power_state_changed(self, enabled):
        self._led_power_last_error = self.led_power_controller.last_error
        self._refresh_led_power_controls()

    def _refresh_led_power_controls(self):
        controller = self.led_power_controller
        connected = controller.is_connected
        enabled = controller.output_on
        closing = (
            controller.is_closing or controller.is_shutdown
            or getattr(self, "_led_close_pending", False)
        )
        blocked = controller.busy or closing
        self.ui.btn_led_connect.setText("断开LED" if connected else "LED连接")
        self.ui.btn_led_connect.setEnabled(not blocked)
        self.ui.btn_led_power.setEnabled(not blocked and connected and enabled is not None)
        self.ui.btn_led_power.setText(
            "LED：未知" if enabled is None and self._led_power_last_error
            else ("LED：ON" if enabled else "LED：OFF")
        )
        if closing:
            message = "正在取消 LED 准备并完成必要的关灯和串口释放。"
        elif controller.busy:
            message = (
                "正在处理 LED 请求并回读确认输出状态，请稍候。" if connected
                else "正在连接 LED 电源，确认关闭、设置电压和电流并回读 OVP/OCP。"
            )
        elif enabled is None and self._led_power_last_error:
            message = "LED 电源状态未知；请点击上方 LED连接，重新连接并确认关闭。"
        elif not connected:
            message = (
                "已确认输出关闭并断开；请点击上方 LED连接。" if enabled is False
                else "尚未连接；默认不开灯，电源实际输出尚未回读。请先点击上方 LED连接。"
            )
        else:
            message = (
                "已确认输出开启；点击关闭 LED。" if enabled
                else "已确认输出关闭；点击开启前会重新设置并回读电压、电流和保护状态。"
            )
        self.ui.btn_led_power.setToolTip(self._led_power_tooltip(message))
        connection_message = (
            "点击断开：先关闭 LED 并回读确认，再释放串口。" if connected
            else "点击连接 LED 电源：确认关闭、应用并回读工作预设；连接成功保持关灯。"
        )
        self.ui.btn_led_connect.setToolTip(self._led_power_tooltip(
            message if blocked else connection_message
        ))

    def _on_led_power_busy_changed(self, busy):
        self._refresh_led_power_controls()

    def _on_led_power_error(self, message):
        logger.error("%s", message)
        self._led_power_last_error = message
        self._refresh_led_power_controls()
        controller = self.led_power_controller
        if not (
            controller.is_closing or controller.is_shutdown
            or getattr(self, "_led_close_pending", False)
        ):
            qw.QMessageBox.warning(self, "LED 电源", message)

    def _on_led_power_shutdown_finished(self):
        if getattr(self, "_led_close_pending", False):
            QTimer.singleShot(0, self.close)

    # 关闭界面
    def closeEvent(self, event):
        """
        重写关闭事件，清理资源
        """
        # A close retry is deliberately bounded.  A vendor call that never
        # returns must not turn the GUI event loop into an endless stream of
        # synthetic close events; the live worker references remain owned by
        # this window until their finished signal arrives.
        if getattr(self, "_close_retry_timeout_reported", False):
            self._close_retry_timeout_reported = False
            self._close_retry_started_at = None
        if not getattr(self, "_sim_stage_position_closing", False):
            self._sim_stage_position_closing = True
            MainWindow._cancel_sim_live_request(self)
            MainWindow._hide_sim_live_view(self)
        self._widefield_preparing = None
        if MainWindow._single_capture_camera_busy(self):
            self.sim_preview_requested = False
            self.sim_preview_restart_requested = False
            self.sim_preview_controller.stop(wait=False)
        alignment_cancel = getattr(self, "_sim_alignment_cancel", None)
        if alignment_cancel is not None:
            alignment_cancel.set()
        legacy_display_timer = getattr(self, "legacy_display_timer", None)
        if legacy_display_timer is not None:
            legacy_display_timer.stop()
        stage_timer = getattr(self, "sim_stage_position_timer", None)
        if stage_timer is not None:
            stage_timer.stop()
        # LED 关灯与采集取消并行开始；所有关闭重试共用一次 shutdown，不能排入新的 ON。
        led = getattr(self, "led_power_controller", None)
        if led is not None and not led.is_shutdown:
            self._led_close_pending = True
            self.ui.btn_led_connect.setEnabled(False)
            self.ui.btn_led_power.setEnabled(False)
            led.shutdown()
        # Let the position test finish cancellation, Return and report flushing
        # before controller shutdown can disconnect its shared stage adapter.
        if getattr(self, "_zscan_move_thread", None) is not None:
            self._zscan_close_pending = True
            stop_event = getattr(self, "_zscan_move_stop_event", None)
            if stop_event is not None:
                stop_event.set()
            self.ui.btn_main_zscan_run.setEnabled(False)
            self.ui.lbl_main_zscan_status.setText("Cancelling Z test and saving before closing...")
            event.ignore()
            return
        controller = getattr(self, "sim_acquisition_controller", None)
        stage = getattr(controller, "stage_adapter", None)
        if bool(getattr(controller, "is_busy", False)) or bool(
            getattr(stage, "position_session_active", False)
        ):
            # Do not join a live SDK call on the GUI thread. The worker's terminal
            # event follows reader shutdown, Return and position-report flushing.
            if not getattr(self, "_sim_formal_close_pending", False):
                self._sim_formal_close_pending = True
                self.sim_resume_preview_after_acquisition = False
                self.sim_preview_requested = False
                self.sim_preview_restart_requested = False
                restart_timer = getattr(self, "sim_preview_restart_timer", None)
                if restart_timer is not None:
                    restart_timer.stop()
                if controller is not None:
                    controller.stop()
            label = getattr(self.ui, "lbl_main_zscan_status", None)
            if label is not None:
                label.setText("Cancelling acquisition, Return and saving before closing...")
            MainWindow._schedule_close_retry(self, delay_ms=50)
            event.ignore()
            return
        self._sim_formal_close_pending = False
        if MainWindow._widefield_cleanup_pending(self):
            if not getattr(self, "_widefield_close_retry_attempted", False):
                self._widefield_close_retry_attempted = True
                MainWindow._retry_widefield_cleanup(self)
            event.ignore()
            return
        if MainWindow._sim_alignment_engaged(self):
            MainWindow._request_sim_alignment(self, None)
            if MainWindow._sim_alignment_engaged(self):
                MainWindow._schedule_close_retry(self, delay_ms=100)
                event.ignore()
                return
        # 关找样品激光要 best-effort 且尽量靠前：绝不能依赖后续保存配置成功，否则保存异常
        # 会让激光线停在高电平。stop_immediate_live_mode 在未激活时安全 no-op。
        try:
            # 关窗口时不复位下拉（控件可能正被 Qt 销毁），只关激光 + 清运行态。
            self.stop_immediate_live_mode(reset_dropdown=False)
        except Exception as e:
            print(f"stop_immediate_live_mode on close failed: {str(e)}")
        if getattr(controller, "is_immediate_live_engaged", False):
            MainWindow._schedule_close_retry(self, delay_ms=100)
            event.ignore()
            return
        daq_test_thread = getattr(self, "_daq_test_thread", None)
        if daq_test_thread is not None:
            stop_event = getattr(self, "_daq_test_stop_event", None)
            if stop_event is not None:
                stop_event.set()
            daq_test_thread.quit()
        # Cancel acquisition above before waiting: a position query may be
        # waiting for the acquisition session's SDK lock. Never join it here.
        if (
            getattr(self, "_sim_stage_position_thread", None) is not None
            or getattr(self, "_cam_connect_thread", None) is not None
            or getattr(self, "_slm_connect_thread", None) is not None
            or getattr(self, "_sim_device_refresh_thread", None) is not None
            or getattr(self, "_sim_camera_apply_thread", None) is not None
            or getattr(self, "_sim_hardware_command_thread", None) is not None
            or getattr(self, "_main_daq_refresh_thread", None) is not None
            or getattr(self, "_legacy_camera_refresh_thread", None) is not None
            or getattr(self, "_daq_test_thread", None) is not None
        ):
            MainWindow._schedule_close_retry(self, delay_ms=50)
            event.ignore()
            return
        if led is not None and not led.is_shutdown:
            event.ignore()
            return
        # 旧版相机/MCU 也必须走 worker 内部收尾；GUI 不得 wait() 原生线程。
        legacy_pending = False
        if self.MCUTriggerThread is not None:
            if self.MCUTriggerThread.isRunning():
                self._request_mcu_stop()
                legacy_pending = True
            elif self._mcu_stop_pending is None:
                # A thread can finish between two GUI turns. Release the
                # facade only after Qt has reported that it is finished.
                self._on_mcu_finished(self.MCUTriggerThread)
        if self.FastCameraThread is not None and self.FastCameraThread.isRunning():
            self._request_legacy_camera_stop()
            legacy_pending = True
        if (
            getattr(self, "_mcu_stop_pending", None) is not None
            or getattr(self, "_legacy_camera_stop_pending", None) is not None
        ):
            legacy_pending = True
        if legacy_pending:
            self._close_legacy_cleanup_pending = True
            event.ignore()
            self._schedule_legacy_close_retry()
            return
        self._close_legacy_cleanup_pending = False
        if getattr(self, "_single_capture_job", None) is not None:
            # Let the camera and any already submitted TIFF finish before teardown.
            MainWindow._schedule_close_retry(self, delay_ms=50)
            event.ignore()
            return
        # SIM 预览/采集 controller 和写盘线程也必须等各自的 finished 握手；
        # 这里仅提交关闭请求，绝不在 GUI 线程 wait 原生 SDK。
        preview_done = MainWindow._request_owner_shutdown(getattr(self, "sim_preview_controller", None))
        controller_done = preview_done and MainWindow._request_owner_shutdown(
            getattr(self, "sim_acquisition_controller", None)
        )
        self.shutdown_sim_raw_stack_save_worker()
        self.shutdown_sim_reconstruction_worker()
        pipeline_done = (
            getattr(self, "sim_raw_stack_save_thread", None) is None
            and getattr(self, "sim_recon_thread", None) is None
        )
        if not (preview_done and controller_done and pipeline_done):
            self._sim_controller_close_pending = True
            event.ignore()
            self._schedule_legacy_close_retry()
            return
        # 自动保存当前配置
        self.persist_sim_app_config_from_ui()
        self.save_current_settings_to_default()  # 新增
        print("关闭窗口，清理资源...")
        # 接受关闭事件
        if hasattr(self, "sim_stage_position_timer"):
            self.sim_stage_position_timer.stop()
        heartbeat_timer = getattr(self, "runtime_heartbeat_timer", None)
        if heartbeat_timer is not None:
            heartbeat_timer.stop()
        diagnostics = getattr(self, "runtime_diagnostics", None)
        if diagnostics is not None:
            diagnostics.stop()
        for executor in (
            getattr(self, "_roi_export_executor", None),
            getattr(self, "_roi_image_executor", None),
        ):
            if executor is not None:
                try:
                    executor.shutdown(wait=False, cancel_futures=True)
                except TypeError:
                    executor.shutdown(wait=False)
        event.accept()

    def ensure_sim_reconstruction_worker(self):
        if self.sim_recon_worker is not None:
            # B6：worker 已在常驻 recon 线程，跨线程更新配置必须走 queued slot（不裸 setter）。
            self.signal_reconstruction_config_changed.emit(self.sim_app_config.reconstruction.snapshot())
            return
        self.sim_recon_thread = QThread(self)
        self.sim_recon_worker = ReconstructionWorker(self.sim_app_config.reconstruction)
        self.sim_recon_worker.moveToThread(self.sim_recon_thread)
        self.sim_recon_worker.signal_reconstruction_ready.connect(self.slot_handle_sim_reconstruction_ready)
        self.sim_recon_worker.signal_reconstruction_failed.connect(self.slot_handle_sim_reconstruction_failed)
        recon_thread_quit = getattr(self.sim_recon_thread, "quit", None)
        if callable(recon_thread_quit):
            self.sim_recon_worker.signal_shutdown_finished.connect(
                recon_thread_quit, Qt.DirectConnection
            )
        recon_thread_finished = getattr(self.sim_recon_thread, "finished", None)
        if recon_thread_finished is not None and hasattr(recon_thread_finished, "connect"):
            recon_thread_finished.connect(self._on_sim_recon_thread_finished)
        # B6：后续配置更新经 queued 信号→worker slot（worker 在独立线程，跨线程安全）。
        self.signal_reconstruction_config_changed.connect(self.sim_recon_worker.slot_update_reconstruction_config)
        self.sim_recon_thread.start()

    def connect_sim_reconstruction_worker_to_controller(self):
        if self.sim_acquisition_controller is None:
            return
        self.ensure_sim_reconstruction_worker()
        try:
            self.sim_acquisition_controller.signal_acquisition_ready.disconnect(
                self.sim_recon_worker.slot_reconstruct
            )
        except (TypeError, RuntimeError):
            pass
        self.sim_acquisition_controller.signal_acquisition_ready.connect(
            self.sim_recon_worker.slot_reconstruct
        )

    def disconnect_sim_reconstruction_worker_from_controller(self):
        if self.sim_acquisition_controller is None or self.sim_recon_worker is None:
            return
        try:
            self.sim_acquisition_controller.signal_acquisition_ready.disconnect(
                self.sim_recon_worker.slot_reconstruct
            )
        except (TypeError, RuntimeError):
            pass

    def ensure_sim_raw_stack_save_worker(self):
        if self.sim_raw_stack_save_worker is not None:
            return
        self.sim_raw_stack_save_thread = QThread(self)
        self.sim_raw_stack_save_worker = RawStackSaveWorker(SIM_RAW_STACK_DEFAULT_FOLDER)
        self.sim_raw_stack_save_worker.moveToThread(self.sim_raw_stack_save_thread)
        self.sim_raw_stack_save_worker.signal_stack_saved.connect(self.slot_handle_sim_raw_stack_saved)
        self.sim_raw_stack_save_worker.signal_stack_save_failed.connect(self.slot_handle_sim_raw_stack_save_failed)
        self.sim_raw_stack_save_worker.signal_single_frame_saved.connect(self._on_single_frame_saved)
        self.sim_raw_stack_save_worker.signal_single_frame_save_failed.connect(self._on_single_frame_save_failed)
        self.signal_request_single_frame_save.connect(self.sim_raw_stack_save_worker.slot_save_single_frame)
        self.sim_raw_stack_save_thread.finished.connect(self._on_sim_raw_save_thread_finished)
        try:
            self.signal_request_raw_save.disconnect(self.sim_raw_stack_save_worker.slot_save_to_path)
        except (TypeError, RuntimeError):
            pass
        self.signal_request_raw_save.connect(self.sim_raw_stack_save_worker.slot_save_to_path)
        self.sim_raw_stack_save_thread.start()

    def connect_sim_raw_stack_save_worker_to_controller(self):
        if self.sim_acquisition_controller is None:
            return
        self.ensure_sim_raw_stack_save_worker()
        try:
            self.sim_acquisition_controller.signal_acquisition_ready.disconnect(
                self.sim_raw_stack_save_worker.slot_save
            )
        except (TypeError, RuntimeError):
            pass
        try:
            self.sim_acquisition_controller.signal_acquisition_ready.disconnect(
                self._route_raw_stack_save
            )
        except (TypeError, RuntimeError):
            pass
        self.sim_acquisition_controller.signal_acquisition_ready.connect(
            self._route_raw_stack_save
        )

    def disconnect_sim_raw_stack_save_worker_from_controller(self):
        if self.sim_acquisition_controller is None or self.sim_raw_stack_save_worker is None:
            return
        try:
            self.sim_acquisition_controller.signal_acquisition_ready.disconnect(
                self.sim_raw_stack_save_worker.slot_save
            )
        except (TypeError, RuntimeError):
            pass
        try:
            self.sim_acquisition_controller.signal_acquisition_ready.disconnect(
                self._route_raw_stack_save
            )
        except (TypeError, RuntimeError):
            pass

    @pyqtSlot(object)
    def _route_raw_stack_save(self, batch):
        task_id = str(getattr(batch, "task_id", "") or "")
        pending_specs = getattr(self, "_sim_raw_pending_save_specs", {})
        path = ""
        save_spec = pending_specs.pop(task_id, None) if hasattr(pending_specs, "pop") and task_id else None
        if isinstance(save_spec, dict):
            stack_shape = getattr(getattr(batch, "stack", None), "shape", ())
            roi_width = int(stack_shape[2]) if len(stack_shape) >= 3 else None
            roi_height = int(stack_shape[1]) if len(stack_shape) >= 3 else None
            metadata = getattr(batch, "metadata", None)
            running_order_name = (
                str(metadata.get("running_order_name", "") or "")
                if isinstance(metadata, dict)
                else ""
            )
            if not running_order_name:
                pattern_files = getattr(batch, "pattern_files", None) or []
                if pattern_files:
                    running_order_name = Path(str(pattern_files[0] or "")).name
            filename = self._sim_save_filename_for_number(
                save_spec.get("number", 1),
                suffix=save_spec.get("suffix", save_spec.get("prefix")),
                wavelength_nm=getattr(batch, "laser_wavelength_nm", None),
                running_order_name=(
                    running_order_name or (None if save_spec.get("mask_radius_mm") is not None else "")
                ),
                mask_radius_mm=save_spec.get("mask_radius_mm"),
                objective_id=save_spec.get("objective_id", DEFAULT_SIM_OBJECTIVE_ID),
                z_scan_enabled=save_spec.get("z_scan_enabled"),
                z_scan_step_nm=save_spec.get("z_scan_step_nm"),
                exposure_us=getattr(batch, "exposure_us", None),
                roi_width=roi_width,
                roi_height=roi_height,
            )
            folder = self._normal_sim_save_folder(save_spec.get("folder"))
            path = str(Path(folder) / filename)
        self.signal_request_raw_save.emit(batch, path)

    def shutdown_sim_raw_stack_save_worker(self):
        self.disconnect_sim_raw_stack_save_worker_from_controller()
        worker = getattr(self, "sim_raw_stack_save_worker", None)
        thread = getattr(self, "sim_raw_stack_save_thread", None)
        if worker is not None:
            try:
                worker.signal_stack_saved.disconnect(self.slot_handle_sim_raw_stack_saved)
                worker.signal_stack_save_failed.disconnect(self.slot_handle_sim_raw_stack_save_failed)
                self.signal_request_raw_save.disconnect(worker.slot_save_to_path)
                self.signal_request_single_frame_save.disconnect(worker.slot_save_single_frame)
            except (TypeError, RuntimeError):
                pass
        if thread is not None:
            thread.quit()
            if not thread.isRunning():
                self._on_sim_raw_save_thread_finished(thread)

    @pyqtSlot()
    def _on_sim_raw_save_thread_finished(self, thread=None):
        thread = thread or self.sender()
        if thread is not None and thread is not getattr(self, "sim_raw_stack_save_thread", None):
            return
        worker = getattr(self, "sim_raw_stack_save_worker", None)
        if worker is not None:
            try:
                worker.deleteLater()
            except (RuntimeError, AttributeError):
                pass
        self.sim_raw_stack_save_worker = None
        self.sim_raw_stack_save_thread = None
        if getattr(self, "_sim_stage_position_closing", False):
            self._schedule_legacy_close_retry()

    def _restore_sim_post_acquisition_routing_after_raw_only(self):
        try:
            raw_only = bool(getattr(self, "sim_current_acquisition_raw_only", False))
        except RuntimeError:
            return
        if not raw_only:
            return
        self.disconnect_sim_raw_stack_save_worker_from_controller()
        self.connect_sim_reconstruction_worker_to_controller()
        self.sim_current_acquisition_raw_only = False

    def shutdown_sim_reconstruction_worker(self):
        worker = getattr(self, "sim_recon_worker", None)
        thread = getattr(self, "sim_recon_thread", None)
        if worker is not None:
            try:
                worker.signal_reconstruction_ready.disconnect(self.slot_handle_sim_reconstruction_ready)
                worker.signal_reconstruction_failed.disconnect(self.slot_handle_sim_reconstruction_failed)
            except (TypeError, RuntimeError):
                pass
            try:
                QMetaObject.invokeMethod(worker, "slot_shutdown", Qt.QueuedConnection)
            except (TypeError, RuntimeError):
                thread.quit() if thread is not None else None
        if thread is not None:
            if not thread.isRunning():
                self._on_sim_recon_thread_finished(thread)

    @pyqtSlot()
    def _on_sim_recon_thread_finished(self, thread=None):
        thread = thread or self.sender()
        if thread is not None and thread is not getattr(self, "sim_recon_thread", None):
            return
        worker = getattr(self, "sim_recon_worker", None)
        if worker is not None:
            try:
                worker.deleteLater()
            except (RuntimeError, AttributeError):
                pass
        self.sim_recon_worker = None
        self.sim_recon_thread = None
        if getattr(self, "_sim_stage_position_closing", False):
            self._schedule_legacy_close_retry()

    def UI_Init(self):
        """Config. 配置保存膜块"""
        #配置保存按钮链接
        self.ui.btn_saveConfigureSettings.clicked.connect(self.btn_saveConfigureSettings_function)
        self.ui.btn_loadConfigureSettings.clicked.connect(self.btn_loadConfigureSettings_function)
        self.ui.btn_saveConfigureSettingsMain.clicked.connect(self.btn_saveConfigureSettings_function)
        self.ui.btn_loadConfigureSettingsMain.clicked.connect(self.btn_loadConfigureSettings_function)
        self.ui.grp_configuration.setVisible(False)
        self.ui.pte_simSummary.setReadOnly(True)

        """Hardvare Connection 模块"""
        self.ui.btn_portConnect.clicked.connect(self.slot_toggle_MCU_Camera_connection) # Connect按钮连接单片机和相机的连接函数
        self.ui.btn_refresh.clicked.connect(self.btn_refresh_camera_function)           # 刷新单片机和相机接口的按钮连接    
        self.ui.spb_pixelWidth.valueChanged.connect(self.spb_ROI_value_changed_function)#相机ROI设置宽必须为8的倍数，高必须为2的倍数
        self.ui.spb_pixelHeight.valueChanged.connect(self.spb_ROI_value_changed_function)

        """sCMOS 相机模块"""
        
        self.ui.btn_sCMOS_connection.clicked.connect(self.btn_sCMOS_connection_function) # Connect按钮连接单片机和相机的连接函数
        self.ui.btn_sCMOS_refresh.clicked.connect(self.btn_sCMOS_refresh_function)
        self.ui.btn_sCMOS_live.clicked.connect(self.btn_sCMOS_live_function)
        if hasattr(self.ui, "btn_SLM_refresh"):
            self.ui.btn_SLM_refresh.clicked.connect(self.refresh_sim_slm_devices)
        if hasattr(self.ui, "btn_SLM_connection"):
            self.ui.btn_SLM_connection.clicked.connect(self.toggle_sim_slm_connection)
        if hasattr(self.ui, "lbl_SLM_status"):
            self.ui.lbl_SLM_status.setVisible(False)

        self.configure_sim_camera_spinboxes()
        self.ui.spb_sCMOS_ROI_X.valueChanged.connect(self.on_sim_camera_setting_changed)
        self.ui.spb_sCMOS_ROI_Y.valueChanged.connect(self.on_sim_camera_setting_changed)
        self.ui.spb_sCMOS_exposureTime.valueChanged.connect(self.on_sim_camera_setting_changed)
        self.ui.cmb_sCMOS_bitDepth.currentTextChanged.connect(self.on_sim_camera_setting_changed)
        self.ui.cmb_sCMOS_imageSize.activated.connect(self.on_sim_camera_size_activated)
        self.ui.grp_videoSave_2.setVisible(False)
        self._build_sim_immediate_and_acquire_controls()
        self.set_sim_camera_controls_enabled(False)
        self.update_sim_camera_action_buttons()
        self.update_sim_slm_controls()

        """fastCamare保存视频模块"""
        self.btn_missEventVideoSaveModel_state = False
        self.ui.btn_snap.setEnabled(False)
        self.ui.btn_triggerSaveVideo.setEnabled(False)
        self.ui.btn_enterSaveModel.setEnabled(False)
        self.ui.btn_missEventVideoSaveModel.setEnabled(False)
        self.btn_enterVideoSaveModel_state = False  # 图像保存模式状态
        self.ui.btn_enterSaveModel.clicked.connect(self.btn_enterSaveModel_function)
        self.ui.btn_missEventVideoSaveModel.clicked.connect(self.btn_missEventVideoSaveModel_function)
        self.ui.btn_triggerSaveVideo.clicked.connect(self.btn_triggerSaveVideo_function)# 开始视频保存
        self.ui.btn_snap.clicked.connect(self.btn_snap_function)# 捕获单张图像
        self.ui.btn_saveExperimentInfo.clicked.connect(self.btn_saveExperimentInfo_function) # 实验参数保存 
        "sCMOS 视频 图片保存模块"
        self.ui.btn_sCMOS_snap.setEnabled(False)
        self.ui.btn_sCMOS_videoSave.setEnabled(False)
        self.ui.btn_sCMOS_enterSaveModel.setEnabled(False)
        self.btn_sCMOS_videoSave_state = False
        self.btn_sCMOS_enterSaveModel_state = False  # 图像保存模式状态
        self.ui.btn_sCMOS_enterSaveModel.clicked.connect(self.btn_sCMOS_enterSaveModel_function)
        self.ui.btn_sCMOS_videoSave.clicked.connect(self.btn_sCMOS_videoSave_function)# 开始视频保存
        self.ui.btn_sCMOS_snap.clicked.connect(self.btn_sCMOS_snap_function)# 捕获单张图像

        # 下面为保存视频文件时命名的实验信息
        # 定义压力信息确认状态，只有确认状态下才会用其数值作为图像保存的名字
        self.ui.spb_triggerCapture_time.valueChanged.connect(self.update_image_processing_para)
        self.ui.spb_triggerRelease_time.valueChanged.connect(self.update_image_processing_para)
        self.ui.spb_triggerReleaseSort_time.valueChanged.connect(self.update_image_processing_para)
        self.ui.spb_triggerFunction_time.valueChanged.connect(self.update_image_processing_para)

        self.ui.btn_missEventVideoSaveModel.clicked.connect(self.update_image_processing_para)
        self.ui.spb_missEventSavePreFrames.valueChanged.connect(self.update_image_processing_para)

        """背景图片相关"""
        self.ui.btn_backgroundExtract.clicked.connect(self.btn_backgroundExtract_function)
        """Capture  ROI 模块"""
        self.btn_captureROI_view_state = False
        self.ui.btn_captureROI_view.clicked.connect(self.btn_captureROI_view_function)
        self.ui.spb_captureROI_X.valueChanged.connect(self.update_image_processing_para)
        self.ui.spb_captureROI_Y.setEnabled(False)
        self.ui.spb_captureROI_width.valueChanged.connect(self.update_image_processing_para)
        self.ui.spb_captureROI_height.setEnabled(False)
        
        """Cell Flow Through ROI 模块"""
        self.btn_cellFlowThroughROI_view_state = False
        self.ui.btn_cellFlowThroughROI_view.clicked.connect(self.btn_cellFlowThroughROI_view_function)
        self.ui.spb_cellFlowThroughROI_X.valueChanged.connect(self.update_image_processing_para)
        self.ui.spb_cellFlowThroughROI_Y.valueChanged.connect(self.update_image_processing_para)
        self.ui.spb_cellFlowThroughROI_width.valueChanged.connect(self.update_image_processing_para)
        self.ui.spb_cellFlowThroughROI_height.valueChanged.connect(self.update_image_processing_para)
        """Trapped ROI 模块"""
        self.btn_trappedROI_view_state = False
        self.ui.btn_trappedROI_view.clicked.connect(self.btn_trappedROI_view_function)
        self.ui.spb_trappedROI_X.valueChanged.connect(self.update_image_processing_para)
        self.ui.spb_trappedROI_Y.valueChanged.connect(self.update_image_processing_para)
        self.ui.spb_trappedROI_width.valueChanged.connect(self.update_image_processing_para)
        self.ui.spb_trappedROI_height.valueChanged.connect(self.update_image_processing_para)
        """sCMOS Function Measurement ROI 模块"""
        """Collected ROI 模块"""
        self.btn_collectedROI_view_state = False
        self.ui.btn_collectedROI_view.clicked.connect(self.btn_collectedROI_view_function)
        self.ui.spb_collectedROI_X.valueChanged.connect(self.update_image_processing_para)
        self.ui.spb_collectedROI_Y.valueChanged.connect(self.update_image_processing_para)
        self.ui.spb_collectedROI_width.valueChanged.connect(self.update_image_processing_para)
        self.ui.spb_collectedROI_height.valueChanged.connect(self.update_image_processing_para)

        """Binary ROI 模块"""
        self.ui.spb_threshold_Bi.valueChanged.connect(self.update_image_processing_para)

        """Trigger Control 模块"""

        self.ui.btn_triggerCapture.setEnabled(False)
        self.ui.btn_triggerReleaseSort.setEnabled(False)
        self.ui.btn_triggerRelease.setEnabled(False)
        self.ui.btn_triggerFunction.setEnabled(False)
        self.ui.btn_triggerCapture.clicked.connect(self.btn_triggerCapture_function)    # Trigger单片机发送信号的按钮连接
        self.ui.btn_triggerReleaseSort.clicked.connect(self.btn_triggerReleaseSort_function)
        self.ui.btn_triggerRelease.clicked.connect(self.btn_triggerRelease_function)
        self.ui.btn_triggerFunction.clicked.connect(self.slot_btn_triggerFunction_function)
                
        #单片机信号发生变化时更新子线程的参数
        self.ui.spb_triggerCapture_time.valueChanged.connect(self.updata_MCU_tirgger_para)
        self.ui.spb_triggerReleaseSort_time.valueChanged.connect(self.updata_MCU_tirgger_para)
        self.ui.spb_triggerRelease_time.valueChanged.connect(self.updata_MCU_tirgger_para)
        self.ui.spb_triggerFunction_time.valueChanged.connect(self.updata_MCU_tirgger_para)
           
        """Image Processing Settings 模块"""
        self.ui.spb_trapFrames.setEnabled(False)
        self.ui.spb_trapBalance_Time.setEnabled(False)
        self.ui.spb_collectFrames.setEnabled(False)
        self.ui.spb_maxArea.setEnabled(False)
        self.ui.spb_minArea.setEnabled(False)       
        self.ui.btn_runScreenCell_continue.setEnabled(False)
        self.ui.btn_runScreenCell_single.setEnabled(False)
        self.ui.chb_isTarget.setChecked(False)

        self.ui.spb_fastCamera_displayGray_max.valueChanged.connect(self.update_image_processing_para)
        #self.ui.spb_fastCamera_displayGray_max.valueChanged.connect(self.spb_fastCamera_displayGray_max_function)
        self.ui.spb_fastCamera_displayGray_max.valueChanged.connect(self.update_image_processing_para)
        self.ui.btn_enterImageProcessingModel.setEnabled(False)
        self.ui.btn_enterImageProcessingModel.clicked.connect(self.btn_enterImageProcessingModel_function)
        self.ui.spb_minArea.valueChanged.connect(self.update_image_processing_para)
        self.ui.spb_maxArea.valueChanged.connect(self.update_image_processing_para)
        self.ui.spb_collectFrames.valueChanged.connect(self.update_image_processing_para)
        self.ui.spb_trapFrames.valueChanged.connect(self.update_image_processing_para)
        self.ui.spb_trapFrames.valueChanged.connect(self.updata_MCU_tirgger_para)
        self.ui.spb_trapBalance_Time.valueChanged.connect(self.updata_MCU_tirgger_para)
        self.ui.chb_isTarget.toggled.connect(self.updata_MCU_tirgger_para)
        self.ui.btn_runScreenCell_continue.clicked.connect(self.update_image_processing_para)
        self.ui.btn_runScreenCell_single.clicked.connect(self.update_image_processing_para)
        
        # 发送参数
        # 将Image trigger的按钮和函数连接
        self.ui.btn_recountCell_number.clicked.connect(self.btn_recountCell_number_function)
        self.ui.btn_saveROIImage.clicked.connect(self.btn_saveROIImage_function)
        self.ui.btn_runScreenCell_continue.clicked.connect(self.btn_runScreenCell_continue_function)
        self.ui.btn_runScreenCell_continue.clicked.connect(self.updata_MCU_tirgger_para)
        self.ui.btn_runScreenCell_single.clicked.connect(self.slot_btn_runScreenCell_single_function)
        self.ui.btn_runScreenCell_single.clicked.connect(self.updata_MCU_tirgger_para)

        # 导出roi的处理参数
        self.ui.btn_exportROIData.clicked.connect(self.btn_exportROIData_function)
        self.ui.spb_roiDataNumber.setStyleSheet("QSpinBox::up-button { width: 0px; } ""QSpinBox::down-button { width: 0px; }") # 取消增减按钮
        self.ui.spb_roiDataNumber.setEnabled(False)
        """Rinse Channel 模块"""
        self.btn_rinseChannelCapture_state    = False
        self.btn_rinseChannelSort_state       = False
        self.btn_rinseChannelRelease_state    = False
        self.btn_enterRinseChannelModel_state = False
        self.ui.btn_enterRinseChannelModel.setEnabled(False)
        self.ui.btn_rinseChannelSort.setEnabled(False)
        self.ui.btn_rinseChannelCapture.setEnabled(False)
        self.ui.btn_rinseChannelRelease.setEnabled(False)
        self.ui.btn_rinseChannelSort.clicked.connect(self.btn_rinseChannelSort_function)
        self.ui.btn_rinseChannelCapture.clicked.connect(self.btn_rinseChannelCapture_function)
        self.ui.btn_rinseChannelRelease.clicked.connect(self.btn_rinseChannelRelease_function)
        self.ui.btn_enterRinseChannelModel.clicked.connect(self.btn_enterRinseChannelModel_function)

        self.ui.lb_none.setVisible(False)
        self.refresh_sim_settings_summary()
    """def spb_fastCamera_displayGray_max_function(self):
        #更新灰度值，用于保存fastCamera的图像
        self.signal_updataFastCamera_maxGray.emit(self.ui.spb_fastCamera_displayGray_max.value())
        print("11111111")"""

    # Configure 参数保存模块
    def btn_saveConfigureSettings_function(self):
        """保存所有控件的参数到JSON文件"""
        # 弹出保存文件对话框
        file_path, _ = qw.QFileDialog.getSaveFileName(self, "保存参数", "", "JSON Files (*.json)")
        
        if file_path:
            try:
                self.persist_sim_app_config_from_ui()
                configure_settings = self.collect_current_settings()  # 复用参数收集
                with open(file_path, 'w') as f:
                    json.dump(configure_settings, f, indent=4)
                qw.QMessageBox.information(self, "成功", "参数保存成功！")
            except Exception as e:
                qw.QMessageBox.critical(self, "错误", f"保存失败：{str(e)}")

    def btn_loadConfigureSettings_function(self):
        """从JSON文件加载参数"""
        file_path, _ = qw.QFileDialog.getOpenFileName(
            self, "加载参数", "", "JSON Files (*.json)"
        )
        
        if not file_path:
            return
        
        try:
            self.load_configure_settings(file_path)
            
            qw.QMessageBox.information(self, "Succeed", "Loaded Successfully!")
            
        except Exception as e:
            qw.QMessageBox.critical(self, "Wrong", f"Wrong Loading：{str(e)}")
            #发送一次参数
        self.update_image_processing_para()

        self.update_image_processing_para()

    # ---- 新增 SIM 控件（波长下拉 / immediate-RO 找样品下拉 / SIM9 采集按钮）----
    def _build_sim_immediate_and_acquire_controls(self):
        """为静态定义的波长下拉、immediate-RO 下拉、SIM9 采集按钮做运行时接线。

        波长下拉由 Live 窗口提供。SLM 下拉和采集按钮由主窗口提供。
        """

        red_laser_nm = int(getattr(self.sim_app_config, "red_laser_nm", 638))
        combo = getattr(self.ui, "cmb_sCMOS_laser", None)
        if combo is not None:
            combo.blockSignals(True)
            combo.clear()
            # 采集波长第四档随本机红光（638/647）显示；前三档固定。
            for wavelength in supported_lasers_for(red_laser_nm):
                combo.addItem(str(wavelength), wavelength)
            combo.setCurrentText("488")
            combo.blockSignals(False)
            combo.currentIndexChanged.connect(self.on_sim_camera_setting_changed)

        # 1b) 红光机器切换下拉（638/647）：选择本机第四路红光波长身份；变更时联动刷新采集/recon
        #     波长选项并复用波长变更安全流程。项带 itemData，.ui 无法静态表达；blockSignals 防回环。
        red_combo = getattr(self.ui, "cmb_main_red_laser", None)
        if red_combo is not None:
            red_combo.blockSignals(True)
            red_combo.clear()
            for nm in RED_LASER_CHOICES:
                red_combo.addItem(str(nm), nm)
            red_index = red_combo.findData(red_laser_nm)
            red_combo.setCurrentIndex(red_index if red_index >= 0 else 0)
            red_combo.blockSignals(False)
            red_combo.currentIndexChanged.connect(self._on_main_red_laser_changed)

        # 2) SLM 的两行布局和列伸展由 .ui 定义，这里配置图案下拉的浮层和信号。
        slm_grid = getattr(self.ui, "gridLayout_SLMConnection", None)
        combo_ro = getattr(self.ui, "cmb_SLM_immediateRO", None)
        if slm_grid is not None and combo_ro is not None:
            # 浮层跟随下拉宽度，长项仍可通过 tooltip 读取全名。
            combo_ro.view().setMinimumWidth(190)
            combo_ro.view().setTextElideMode(Qt.ElideRight)
            combo_ro.setToolTip(
                "找样品：选 immediate RO 让 SLM 持续出图并自动开对应波长激光"
            )
            self._reset_immediate_ro_dropdown()
            combo_ro.activated.connect(self.on_immediate_ro_changed)
            combo_ro.currentTextChanged.connect(self._update_immediate_ro_dropdown_tooltip)

        # 3) SIM9 采集按钮：已由 CellSorting_ui 静态定义（父=滚动内容容器，缩小窗口随内容
        #    滚动、不再浮在主窗口上被裁剪）。此处仅运行时接线：字体沿用 SIM 设置按钮、连接采集触发。
        button = getattr(self.ui, "btn_sim9_acquire", None)
        if button is not None:
            # 字体已由 CellSorting_ui 静态给定（Times New Roman 12pt）；不再依赖已删除的
            # btn_openSimSettings 复制字体。
            button.clicked.connect(lambda: self.trigger_sim_raw_9frame_acquisition("sim9_button"))
        widefield = getattr(self.ui, "btn_widefield_acquire", None)
        if widefield is not None:
            widefield.clicked.connect(lambda: MainWindow.trigger_widefield_acquisition(self))
        single_capture = getattr(self.ui, "btn_single_capture", None)
        if single_capture is not None:
            single_capture.clicked.connect(lambda: MainWindow.trigger_single_capture(self))

    def _reset_immediate_ro_dropdown(self):
        """清空板载图案，保留全白测试图案并选回「无图案」。"""
        combo = getattr(self.ui, "cmb_SLM_immediateRO", None)
        if combo is None:
            return
        combo.blockSignals(True)
        try:
            combo.clear()
            label = MainWindow._immediate_none_label(self)
            combo.addItem(label, None)
            if hasattr(combo, "setItemData"):
                combo.setItemData(0, label, Qt.ToolTipRole)
            MainWindow._add_white_test_pattern_option(combo)
            combo.setCurrentIndex(0)
        finally:
            combo.blockSignals(False)
        update_tooltip = getattr(self, "_update_immediate_ro_dropdown_tooltip", None)
        if callable(update_tooltip):
            update_tooltip(combo.currentText())

    def _immediate_none_label(self):
        return "(none)" if getattr(self, "sim_camera_connected", True) else "无图案"

    @staticmethod
    def _add_white_test_pattern_option(combo):
        combo.addItem("Test Pattern", WHITE_TEST_PATTERN)
        if hasattr(combo, "setItemData"):
            combo.setItemData(combo.count() - 1, "Test Pattern（全白）", Qt.ToolTipRole)

    def _select_immediate_ro_none_without_clearing(self):
        """只把 immediate-RO 下拉选回「(none)」，保留已扫描出的 RO 条目。"""
        combo = getattr(self.ui, "cmb_SLM_immediateRO", None)
        if combo is None:
            return
        count = combo.count() if hasattr(combo, "count") else 0
        if count <= 0:
            return
        combo.blockSignals(True)
        try:
            combo.setCurrentIndex(0)
        finally:
            combo.blockSignals(False)
        update_tooltip = getattr(self, "_update_immediate_ro_dropdown_tooltip", None)
        if callable(update_tooltip):
            update_tooltip(combo.currentText())

    def _update_immediate_ro_dropdown_tooltip(self, text=None):
        combo = getattr(getattr(self, "ui", None), "cmb_SLM_immediateRO", None)
        if combo is None:
            return
        current_text = str(text if text is not None else combo.currentText())
        if not hasattr(combo, "setToolTip"):
            return
        if getattr(self, "_sim_preview_pattern_stop_failed", False):
            combo.setToolTip("图案关闭失败。请重新选择「无图案」重试。")
            return
        if current_text == "Test Pattern":
            current_text = "Test Pattern（全白）"
        if not getattr(self, "sim_camera_connected", False):
            hint = "无相机调光：选图即出光，选回「无图案」关光。"
            if getattr(self, "_sim_alignment_fault", False):
                hint = "出光状态未知。请选回「无图案」重试关光。"
            combo.setToolTip(hint if current_text in ("", "(none)", "无图案") else f"{hint}\n{current_text}")
            return
        if current_text and current_text != "(none)":
            combo.setToolTip(current_text)
        else:
            combo.setToolTip("找样品：选 immediate RO 让 SLM 持续出图并自动开对应波长激光")

    def get_sim_zscan_timing_records(self):
        # 摘要刷新调用点多且都在 GUI 线程；历史 JSONL 只在 mtime/size 变化（设置弹窗
        # 测试追加、外部进程写入）时重读，其余时候复用内存缓存，避免每次全量读盘。
        history_path = DEFAULT_Z_SCAN_TIMING_HISTORY_PATH
        try:
            stat_result = history_path.stat()
            signature = (stat_result.st_mtime_ns, stat_result.st_size)
        except OSError:
            signature = ("missing",)
        cached_records = getattr(self, "sim_zscan_timing_records_cache", None)
        if cached_records is None or signature != getattr(self, "sim_zscan_timing_history_signature", None):
            try:
                cached_records = load_z_scan_timing_records(history_path)
            except OSError:
                # 文件被锁定/权限异常时退回旧缓存，保证摘要刷新不因历史文件不可读而失败。
                logger.debug("Failed to read z-scan timing history.", exc_info=True)
                cached_records = [] if cached_records is None else cached_records
            self.sim_zscan_timing_records_cache = cached_records
            self.sim_zscan_timing_history_signature = signature
        return cached_records

    def refresh_sim_settings_summary(self):
        sim_config = app_config_from_dict(app_config_to_dict(self.sim_app_config))
        runtime_timing = dict(getattr(self, "sim_runtime_timing_snapshot", {}) or {})
        self.ui.pte_simSummary.setPlainText(
            build_sim_settings_summary(
                sim_config,
                runtime_timing=runtime_timing,
                z_scan_timing_records=MainWindow.get_sim_zscan_timing_records(self),
            )
        )

    def current_sim_camera_size_presets(self):
        return tuple(getattr(self, "sim_camera_size_presets", SIM_CAMERA_SIZE_PRESETS) or SIM_CAMERA_SIZE_PRESETS)

    def current_sim_camera_sensor_size(self):
        return tuple(getattr(self, "sim_camera_sensor_size", DEFAULT_SIM_CAMERA_SIZE) or DEFAULT_SIM_CAMERA_SIZE)

    def current_sim_camera_roi_step_px(self):
        return max(1, int(getattr(self, "sim_camera_roi_step_px", SIM_CAMERA_ROI_STEP_PX) or SIM_CAMERA_ROI_STEP_PX))

    def refresh_sim_camera_size_choices(self, selected_size=None):
        combo = self.ui.cmb_sCMOS_imageSize
        presets = MainWindow.current_sim_camera_size_presets(self)
        if selected_size is None:
            selected_size = (
                int(self.sim_app_config.camera.roi_width),
                int(self.sim_app_config.camera.roi_height),
            )
        selected_label = f"{int(selected_size[0])} x {int(selected_size[1])}"
        labels = labels_for_sim_camera_size_presets(presets)
        combo.blockSignals(True)
        try:
            combo.clear()
            for label in labels:
                combo.addItem(label)
            target_index = combo.findText(selected_label)
            if target_index < 0:
                target_index = 0
            combo.setCurrentIndex(target_index)
            combo.setCurrentText(combo.itemText(target_index))
        finally:
            combo.blockSignals(False)

    def configure_sim_camera_spinboxes(self):
        for spinbox in (
            self.ui.spb_sCMOS_ROI_X,
            self.ui.spb_sCMOS_ROI_Y,
            self.ui.spb_sCMOS_exposureTime,
        ):
            spinbox.setKeyboardTracking(False)
        step_px = MainWindow.current_sim_camera_roi_step_px(self)
        self.ui.spb_sCMOS_ROI_X.setSingleStep(step_px)
        self.ui.spb_sCMOS_ROI_Y.setSingleStep(step_px)

    def sync_sim_camera_roi_position_controls(self, controls_enabled=None):
        camera = self.sim_app_config.camera
        presets = MainWindow.current_sim_camera_size_presets(self)
        sensor_size = MainWindow.current_sim_camera_sensor_size(self)
        max_x, max_y = sim_camera_roi_origin_bounds(
            camera.roi_width,
            camera.roi_height,
            sensor_size=sensor_size,
            presets=presets,
        )
        blocked_widgets = (
            self.ui.spb_sCMOS_ROI_X,
            self.ui.spb_sCMOS_ROI_Y,
        )
        for widget in blocked_widgets:
            widget.blockSignals(True)
        try:
            self.ui.spb_sCMOS_ROI_X.setMaximum(max_x)
            self.ui.spb_sCMOS_ROI_Y.setMaximum(max_y)
            self.ui.spb_sCMOS_ROI_X.setValue(camera.roi_x)
            self.ui.spb_sCMOS_ROI_Y.setValue(camera.roi_y)
        finally:
            for widget in blocked_widgets:
                widget.blockSignals(False)

        if controls_enabled is None:
            controls_enabled = self.ui.cmb_sCMOS_imageSize.isEnabled()
        roi_position_enabled = bool(controls_enabled) and not is_full_frame_sim_camera_size(
            camera.roi_width,
            camera.roi_height,
            sensor_size=sensor_size,
            presets=presets,
        )
        self.ui.spb_sCMOS_ROI_X.setEnabled(roi_position_enabled)
        self.ui.spb_sCMOS_ROI_Y.setEnabled(roi_position_enabled)

    def sync_sim_camera_controls_from_config(self):
        camera = self.sim_app_config.camera
        bit_depth_combo = getattr(self.ui, "cmb_sCMOS_bitDepth", None)
        presets = MainWindow.current_sim_camera_size_presets(self)
        sensor_size = MainWindow.current_sim_camera_sensor_size(self)
        step_px = MainWindow.current_sim_camera_roi_step_px(self)
        roi_width, roi_height, roi_x, roi_y = normalize_sim_camera_roi(
            camera.roi_width,
            camera.roi_height,
            camera.roi_x,
            camera.roi_y,
            sensor_size=sensor_size,
            step_px=step_px,
            presets=presets,
        )
        camera.roi_width = roi_width
        camera.roi_height = roi_height
        camera.roi_x = roi_x
        camera.roi_y = roi_y
        laser_combo = getattr(self.ui, "cmb_sCMOS_laser", None)
        blocked_widgets = [
            self.ui.cmb_sCMOS_imageSize,
            self.ui.spb_sCMOS_exposureTime,
        ]
        if bit_depth_combo is not None:
            blocked_widgets.append(bit_depth_combo)
        if laser_combo is not None:
            blocked_widgets.append(laser_combo)
        for widget in blocked_widgets:
            widget.blockSignals(True)
        try:
            MainWindow.refresh_sim_camera_size_choices(
                self,
                selected_size=(camera.roi_width, camera.roi_height),
            )
            self.ui.spb_sCMOS_exposureTime.setValue(sim_exposure_us_to_ms(camera.exposure_us))
            if laser_combo is not None:
                # 波长是采集波长唯一主入口；按配置回显，未知波长回落 488。
                laser_index = laser_combo.findData(int(self.sim_app_config.selected_laser_nm))
                if laser_index < 0:
                    laser_index = laser_combo.findData(488)
                if laser_index >= 0:
                    laser_combo.setCurrentIndex(laser_index)
            if bit_depth_combo is not None:
                target_bit_depth_label = sim_bit_depth_to_label(getattr(camera, "bit_depth", SIM_BIT_DEPTH_DEFAULT))
                target_index = bit_depth_combo.findText(target_bit_depth_label)
                if target_index < 0:
                    bit_depth_combo.clear()
                    bit_depth_combo.addItem(target_bit_depth_label)
                    target_index = 0
                bit_depth_combo.setCurrentIndex(target_index)
                bit_depth_combo.setCurrentText(target_bit_depth_label)
        finally:
            for widget in blocked_widgets:
                widget.blockSignals(False)
        self.sync_sim_camera_roi_position_controls()

    def refresh_sim_camera_bit_depth_choices(self, supported_bit_depths=None):
        combo = getattr(self.ui, "cmb_sCMOS_bitDepth", None)
        if combo is None:
            return
        camera = self.sim_app_config.camera
        supported = sorted(
            set(USER_FACING_BIT_DEPTHS)
            | {int(value) for value in (supported_bit_depths or [SIM_BIT_DEPTH_DEFAULT])}
        )
        if not supported:
            supported = [SIM_BIT_DEPTH_DEFAULT]
        current_bit_depth = int(getattr(camera, "bit_depth", SIM_BIT_DEPTH_DEFAULT))
        if current_bit_depth in supported:
            selected_bit_depth = current_bit_depth
        elif SIM_BIT_DEPTH_DEFAULT in supported:
            selected_bit_depth = SIM_BIT_DEPTH_DEFAULT
        else:
            selected_bit_depth = max(supported)
        camera.bit_depth = int(selected_bit_depth)
        combo.blockSignals(True)
        try:
            combo.clear()
            for bit_depth in supported:
                combo.addItem(sim_bit_depth_to_label(bit_depth))
            combo.setCurrentText(sim_bit_depth_to_label(selected_bit_depth))
        finally:
            combo.blockSignals(False)
        self.refresh_sim_settings_summary()

    def commit_sim_camera_pending_widget_edits(self):
        for widget_name in (
            "spb_sCMOS_exposureTime",
            "spb_sCMOS_ROI_X",
            "spb_sCMOS_ROI_Y",
        ):
            widget = getattr(self.ui, widget_name, None)
            interpret_text = getattr(widget, "interpretText", None)
            if callable(interpret_text):
                interpret_text()

    def sync_sim_camera_config_from_ui(self, save_to_disk=True):
        MainWindow.commit_sim_camera_pending_widget_edits(self)
        camera = self.sim_app_config.camera
        bit_depth_combo = getattr(self.ui, "cmb_sCMOS_bitDepth", None)
        presets = MainWindow.current_sim_camera_size_presets(self)
        sensor_size = MainWindow.current_sim_camera_sensor_size(self)
        step_px = MainWindow.current_sim_camera_roi_step_px(self)
        roi_width, roi_height = size_from_sim_camera_label(
            self.ui.cmb_sCMOS_imageSize.currentText(),
            presets=presets,
        )
        roi_width, roi_height, roi_x, roi_y = normalize_sim_camera_roi(
            roi_width,
            roi_height,
            self.ui.spb_sCMOS_ROI_X.value(),
            self.ui.spb_sCMOS_ROI_Y.value(),
            sensor_size=sensor_size,
            step_px=step_px,
            presets=presets,
        )
        camera.roi_x = roi_x
        camera.roi_y = roi_y
        camera.roi_width = roi_width
        camera.roi_height = roi_height
        camera.exposure_us = sim_exposure_ms_to_us(self.ui.spb_sCMOS_exposureTime.value())
        camera.bit_depth = sim_bit_depth_from_label(
            bit_depth_combo.currentText() if bit_depth_combo is not None else getattr(camera, "bit_depth", SIM_BIT_DEPTH_DEFAULT)
        )
        camera.timeout_ms = max(camera.timeout_ms, 2000)
        # 波长：主 GUI 下拉是采集波长唯一主入口，写回 selected_laser_nm。
        laser_combo = getattr(self.ui, "cmb_sCMOS_laser", None)
        if laser_combo is not None:
            laser_data = laser_combo.currentData()
            if laser_data is not None:
                self.sim_app_config.selected_laser_nm = int(laser_data)
        # 机器红光身份：从红光切换下拉补读 red_laser_nm，防程序化回显绕过 handler 后 Save 写出旧值。
        red_combo = getattr(self.ui, "cmb_main_red_laser", None)
        if red_combo is not None:
            red_data = red_combo.currentData()
            if red_data is not None:
                self.sim_app_config.red_laser_nm = int(red_data)
        self.sync_sim_camera_roi_position_controls()
        if hasattr(self.ui, "cmb_sCMOS_camera") and self.ui.cmb_sCMOS_camera.currentIndex() >= 0:
            selected_index = self.ui.cmb_sCMOS_camera.currentIndex()
            if selected_index < len(self.sim_available_cameras):
                selected_camera = self.sim_available_cameras[selected_index]
                camera.device_index = int(selected_camera.get("index", camera.device_index))
                camera.device_label = str(selected_camera.get("display", camera.device_label))
        if save_to_disk:
            save_app_config(self.sim_app_config, self.sim_app_config.config_path)
        self.refresh_sim_settings_summary()

    def persist_sim_app_config_from_ui(self):
        self.sync_sim_camera_config_from_ui(save_to_disk=False)
        # B3：Save Config 时把主界面 DAQ/Recon/Z-Scan 模块控件最新状态写回 sim_app_config，
        # 与相机控件一致（即便改值槽已即时写回，这里再同步一次作保存前防御）。
        self._persist_main_daq_config_from_ui()
        self._persist_main_recon_config_from_ui()
        self._persist_main_zscan_config_from_ui()
        save_app_config(self.sim_app_config, self.sim_app_config.config_path)

    def update_sim_camera_action_buttons(self):
        has_devices = bool(self.sim_available_cameras)
        single_capture = MainWindow._single_capture_camera_busy(self)
        camera_fault = getattr(self, "_single_capture_camera_fault", False)
        busy = (self.sim_acquisition_in_progress or single_capture or getattr(self, "_zscan_move_in_progress", False)
                or MainWindow._widefield_cleanup_pending(self))
        connecting = getattr(self, "_cam_connect_thread", None) is not None
        disconnecting = getattr(self, "_sim_camera_disconnecting", False)
        configuring = getattr(self, "_sim_camera_apply_thread", None) is not None
        closing = getattr(self, "_sim_stage_position_closing", False)
        connect_enabled = (self.sim_camera_connected or has_devices) and not (
            busy or connecting or disconnecting or configuring or closing
        )
        live_button_active = bool(
            getattr(self, "sim_preview_requested", False)
            or self.sim_preview_active
            or self.sim_preview_stop_in_progress
        )
        light_stop_blocked = (
            getattr(self, "_sim_live_stop_pending", False)
            or getattr(self, "_sim_preview_pattern_stop_failed", False)
        )
        self.ui.btn_sCMOS_connection.setEnabled(connect_enabled)
        self.ui.btn_sCMOS_connection.setText(
            "Disconnect SIM Camera" if self.sim_camera_connected else "Connect SIM Camera"
        )
        self.ui.btn_sCMOS_connection.setStyleSheet(
            "background-color: #4EEE94" if self.sim_camera_connected else "background-color: #E1E1E1"
        )
        camera_transition = connecting or disconnecting or closing
        if self.sim_camera_connected:
            live_enabled = (
                not (camera_fault or camera_transition)
                and (not configuring or live_button_active)
                and (not light_stop_blocked or live_button_active)
                and (not busy or (single_capture and live_button_active))
            )
            live_label = "Abort" if live_button_active else "Live"
        else:
            live_enabled = not (busy or configuring or camera_transition)
            live_label = "Settings"
        self.ui.btn_sCMOS_live.setEnabled(live_enabled)
        self.ui.btn_sCMOS_live.setText(live_label)
        self.ui.btn_sCMOS_live.setStyleSheet(
            "background-color: #4EEE94" if live_label == "Abort" else "background-color: #E1E1E1"
        )
        laser_combo = getattr(self.ui, "cmb_sCMOS_laser", None)
        if laser_combo is not None:
            laser_combo.setEnabled(not (camera_transition or MainWindow._manual_capture_owns_hardware(self)))
        can_choose_camera = not (self.sim_camera_connected or busy or connecting or closing)
        self.ui.btn_sCMOS_refresh.setEnabled(can_choose_camera)
        self.ui.cmb_sCMOS_camera.setEnabled(
            can_choose_camera and has_devices
        )
        update_slm = getattr(self, "update_sim_slm_controls", None)
        if callable(update_slm):
            update_slm()

    def _refresh_initial_sim_devices(self):
        self.refresh_sim_camera_devices()
        if getattr(self, "_sim_device_refresh_kind", None) == "camera":
            self._sim_startup_slm_refresh_pending = True
        else:
            self.refresh_sim_slm_devices()

    def _start_sim_device_refresh(self, kind, operation, show_dialog_on_error=False):
        """在共享 controller 上串行执行一次真实设备枚举。"""
        if getattr(self, "_sim_device_refresh_thread", None) is not None:
            return False
        kind = str(kind)
        thread = QThread(self)
        worker = _ConnectWorker(operation)
        worker.moveToThread(thread)
        self._sim_device_refresh_thread = thread
        self._sim_device_refresh_worker = worker
        self._sim_device_refresh_kind = kind

        def _success(devices):
            if kind == "camera":
                MainWindow._apply_sim_camera_device_list(self, devices)
            else:
                MainWindow._apply_sim_slm_device_list(self, devices)

        def _error(message):
            print(f"SIM {kind} enumeration failed: {message}")
            if bool(show_dialog_on_error):
                qw.QMessageBox.warning(self, f"SIM {kind.title()}", str(message))
            if kind == "camera":
                MainWindow._apply_sim_camera_device_list(self, [])
            else:
                MainWindow._apply_sim_slm_device_list(self, [])

        def _on_finished():
            # ``QThread.finished`` 可能在 worker 线程尚未完全退出时触发 Python
            # wrapper 回收；由 GUI 事件循环轮询确认 stopped 后再释放引用。
            thread.quit()
            QTimer.singleShot(
                0,
                lambda thread=thread: MainWindow._poll_sim_device_refresh_thread_finished(self, thread),
            )

        bridge_parent = self if isinstance(self, QObject) else None
        bridge = _GuiCallbackBridge(
            on_success=_success,
            on_error=_error,
            on_finished=_on_finished,
            parent=bridge_parent,
        )
        self._sim_device_refresh_bridge = bridge
        worker.signal_success.connect(bridge.slot_success)
        worker.signal_error.connect(bridge.slot_error)
        worker.signal_finished.connect(bridge.slot_finished)
        worker.signal_finished.connect(thread.quit, Qt.DirectConnection)
        thread.finished.connect(worker.deleteLater)
        thread.started.connect(worker.run)
        if kind == "camera":
            self.update_sim_camera_action_buttons()
        else:
            self.update_sim_slm_controls()
        thread.start()
        return True

    def _poll_sim_device_refresh_thread_finished(self, thread):
        if getattr(self, "_sim_device_refresh_thread", None) is not thread:
            return
        if thread.isRunning():
            QTimer.singleShot(
                0,
                lambda thread=thread: MainWindow._poll_sim_device_refresh_thread_finished(self, thread),
            )
            return
        self._on_sim_device_refresh_thread_finished(thread)

    def _on_sim_device_refresh_thread_finished(self, thread):
        if getattr(self, "_sim_device_refresh_thread", None) is not thread:
            return
        kind = getattr(self, "_sim_device_refresh_kind", None)
        self._sim_device_refresh_thread = None
        self._sim_device_refresh_worker = None
        self._sim_device_refresh_kind = None
        self._sim_device_refresh_bridge = None
        thread.deleteLater()
        if kind == "camera":
            self.update_sim_camera_action_buttons()
            if getattr(self, "_sim_startup_slm_refresh_pending", False):
                self._sim_startup_slm_refresh_pending = False
                if not getattr(self, "_sim_stage_position_closing", False):
                    self.refresh_sim_slm_devices()
        elif kind == "slm":
            self.update_sim_slm_controls()

    def _start_sim_hardware_command(self, operation, on_success, on_error, title):
        """串行提交一次真实 SIM 硬件命令，GUI 只处理完成信号。"""
        if getattr(self, "_sim_hardware_command_thread", None) is not None:
            return False
        thread = QThread(self)
        worker = _ConnectWorker(operation)
        worker.moveToThread(thread)
        self._sim_hardware_command_thread = thread
        self._sim_hardware_command_worker = worker
        self.update_sim_slm_controls()

        def _success(result):
            try:
                on_success(result)
            except Exception as exc:
                print(f"SIM {title} completion handling failed: {exc}")

        def _error(message):
            on_error(str(message))

        def _on_finished():
            thread.quit()
            QTimer.singleShot(
                0,
                lambda thread=thread: MainWindow._poll_sim_hardware_command_thread_finished(self, thread),
            )

        bridge_parent = self if isinstance(self, QObject) else None
        bridge = _GuiCallbackBridge(
            on_success=_success,
            on_error=_error,
            on_finished=_on_finished,
            parent=bridge_parent,
        )
        self._sim_hardware_command_bridge = bridge
        worker.signal_success.connect(bridge.slot_success)
        worker.signal_error.connect(bridge.slot_error)
        worker.signal_finished.connect(bridge.slot_finished)
        worker.signal_finished.connect(thread.quit, Qt.DirectConnection)
        thread.finished.connect(worker.deleteLater)
        thread.started.connect(worker.run)
        thread.start()
        return True

    def _poll_sim_hardware_command_thread_finished(self, thread):
        if getattr(self, "_sim_hardware_command_thread", None) is not thread:
            return
        if thread.isRunning():
            QTimer.singleShot(
                0,
                lambda thread=thread: MainWindow._poll_sim_hardware_command_thread_finished(self, thread),
            )
            return
        self._on_sim_hardware_command_thread_finished(thread)

    def _on_sim_hardware_command_thread_finished(self, thread):
        if getattr(self, "_sim_hardware_command_thread", None) is not thread:
            return
        self._sim_hardware_command_thread = None
        self._sim_hardware_command_worker = None
        self._sim_hardware_command_bridge = None
        preview_cancel = getattr(self, "_sim_preview_activation_cancel", None)
        self._sim_preview_activation_cancel = None
        thread.deleteLater()
        deferred_live_stop = getattr(self, "_sim_live_stop_pending", False)
        if deferred_live_stop:
            self.stop_immediate_live_mode()
            if self._sim_hardware_command_thread is not None:
                return
        self.update_sim_camera_action_buttons()
        self.update_sim_slm_controls()
        if getattr(self, "_sim_stage_position_closing", False):
            # 即使等待超时，迟到的激活完成也必须触发关光。
            if MainWindow._sim_alignment_engaged(self) and not getattr(self, "_sim_alignment_fault", False):
                MainWindow._request_sim_alignment(self, None)
                return
            if not MainWindow._sim_alignment_engaged(self) and getattr(self, "_close_retry_timeout_reported", False):
                self._close_retry_started_at = None
                self._close_retry_timeout_reported = False
            MainWindow._schedule_close_retry(self, delay_ms=50)
        elif getattr(self, "_sim_alignment_disconnect_pending", False):
            MainWindow.toggle_sim_slm_connection(self)
        elif getattr(self, "_widefield_preparing", None) == "illumination":
            MainWindow._continue_widefield_after_illumination(self)
        elif not deferred_live_stop and preview_cancel is not None and preview_cancel.is_set():
            self.stop_immediate_live_mode()

    def refresh_sim_camera_devices(self, show_dialog_on_error=False):
        if MainWindow._manual_capture_owns_hardware(self) or MainWindow._block_during_sim_alignment(self):
            return False
        # 真实 DCAM 枚举可能等待 USB/SDK 响应。通过共享 controller 的 adapter
        # 在独立 worker 中执行；仿真模式与旧测试 stub 保留原有同步契约。
        backend = getattr(self.sim_app_config, "backend", None)
        if (
            MainWindow._async_sim_hardware_available(self)
            and backend is not None
            and not bool(getattr(backend, "simulation_mode", True))
        ):
            if not MainWindow._sim_runtime_ready(
                self,
                lambda: MainWindow.refresh_sim_camera_devices(
                    self, show_dialog_on_error=show_dialog_on_error
                ),
            ):
                return False
            controller = getattr(self, "sim_acquisition_controller", None)
            if controller is None:
                return False
            if getattr(self, "sim_camera_connected", False):
                operation = lambda: [dict(controller.camera_connection_info())]
            else:
                operation = controller.refresh_available_camera_devices
            return MainWindow._start_sim_device_refresh(
                self, "camera", operation, bool(show_dialog_on_error)
            )
        self.prefer_real_sim_hardware(
            save_to_disk=True,
            probe_camera=not self.sim_camera_connected,
        )
        devices = []
        if self.sim_camera_connected:
            try:
                devices = [dict(self.sim_acquisition_controller.camera_connection_info())]
            except Exception as e:
                print(f"SIM connected camera info refresh failed: {str(e)}")
                if show_dialog_on_error:
                    qw.QMessageBox.warning(self, "SIM Camera", str(e))
            if not devices or not devices[0]:
                fallback_index = int(self.sim_app_config.camera.device_index)
                fallback_label = str(
                    self.sim_app_config.camera.device_label or f"Camera {fallback_index}"
                )
                devices = [{"index": fallback_index, "display": fallback_label}]
            else:
                devices[0].setdefault("index", int(self.sim_app_config.camera.device_index))
                devices[0].setdefault(
                    "display",
                    str(
                        self.sim_app_config.camera.device_label
                        or f"Camera {int(devices[0]['index'])}"
                    ),
                )
        else:
            if not MainWindow._sim_runtime_ready(
                self, lambda: MainWindow.refresh_sim_camera_devices(self, show_dialog_on_error=show_dialog_on_error)
            ):
                return
            try:
                devices = self.sim_acquisition_controller.refresh_available_camera_devices()
            except Exception as e:
                devices = []
                print(f"SIM camera enumeration failed: {str(e)}")
                if show_dialog_on_error:
                    qw.QMessageBox.warning(self, "SIM Camera", str(e))
        MainWindow._apply_sim_camera_device_list(self, devices)

    def _apply_sim_camera_device_list(self, devices):
        """在 GUI 线程应用已由 worker 枚举完成的相机列表。"""
        devices = list(devices or [])
        if getattr(self, "sim_camera_connected", False):
            if not devices or not devices[0]:
                fallback_index = int(self.sim_app_config.camera.device_index)
                fallback_label = str(
                    self.sim_app_config.camera.device_label or f"Camera {fallback_index}"
                )
                devices = [{"index": fallback_index, "display": fallback_label}]
            else:
                devices[0].setdefault("index", int(self.sim_app_config.camera.device_index))
                devices[0].setdefault(
                    "display",
                    str(
                        self.sim_app_config.camera.device_label
                        or f"Camera {int(devices[0]['index'])}"
                    ),
                )
        self.sim_available_cameras = devices
        self.ui.cmb_sCMOS_camera.blockSignals(True)
        self.ui.cmb_sCMOS_camera.clear()
        selected_combo_index = -1
        for combo_index, device in enumerate(self.sim_available_cameras):
            display = str(device.get("display", f"Camera {combo_index}"))
            self.ui.cmb_sCMOS_camera.addItem(display)
            if int(device.get("index", -1)) == int(self.sim_app_config.camera.device_index):
                selected_combo_index = combo_index
        if self.sim_available_cameras:
            if selected_combo_index < 0:
                selected_combo_index = 0
            self.ui.cmb_sCMOS_camera.setCurrentIndex(selected_combo_index)
            selected_camera = self.sim_available_cameras[selected_combo_index]
            self.sim_app_config.camera.device_index = int(selected_camera.get("index", 0))
            self.sim_app_config.camera.device_label = str(selected_camera.get("display", ""))
        else:
            self.sim_app_config.camera.device_label = ""
        self.ui.cmb_sCMOS_camera.blockSignals(False)
        supported_bit_depths = [SIM_BIT_DEPTH_DEFAULT]
        if self.sim_available_cameras:
            selected_device = self.sim_available_cameras[max(self.ui.cmb_sCMOS_camera.currentIndex(), 0)]
            supported_bit_depths = selected_device.get("supported_bit_depths") or supported_bit_depths
        MainWindow.refresh_sim_camera_bit_depth_choices(self, supported_bit_depths)
        self.update_sim_camera_action_buttons()

    def refresh_sim_slm_devices(self, show_dialog_on_error=False):
        if not hasattr(self.ui, "cmb_SLM_device"):
            return
        if MainWindow._sim_runtime_busy(self):
            return False
        if getattr(self, "sim_slm_connected", False):
            active_or_pending = getattr(self, "_immediate_live_active_or_pending", None)
            if callable(active_or_pending) and active_or_pending():
                qw.QMessageBox.information(self, "SIM SLM", "请先停止找样品，再刷新 SLM 图案。")
                return False
            controller = self.sim_acquisition_controller
            wavelength = int(self.sim_app_config.selected_laser_nm)
            exposure_us = int(self.sim_app_config.camera.exposure_us)

            def _refresh_repertoire():
                controller.refresh_slm_repertoire()
                return MainWindow._read_sim_slm_running_orders(controller, wavelength, exposure_us)

            def _refreshed(result):
                MainWindow._apply_sim_slm_repertoire_result(self, result)
                if result.get("formal_ro_warning"):
                    qw.QMessageBox.warning(self, "SIM SLM", result["formal_ro_warning"])

            def _refresh_error(message):
                MainWindow._clear_sim_slm_repertoire_widgets(self)
                qw.QMessageBox.warning(self, "SIM SLM", str(message))

            if MainWindow._async_sim_hardware_available(self):
                return MainWindow._start_sim_hardware_command(
                    self, _refresh_repertoire, _refreshed, _refresh_error, "SLM patterns refresh"
                )
            try:
                _refreshed(_refresh_repertoire())
            except Exception as exc:
                _refresh_error(str(exc))
                return False
            return True
        backend = getattr(self.sim_app_config, "backend", None)
        if (
            MainWindow._async_sim_hardware_available(self)
            and backend is not None
            and not bool(getattr(backend, "simulation_mode", True))
        ):
            if not MainWindow._sim_runtime_ready(
                self,
                lambda: MainWindow.refresh_sim_slm_devices(
                    self, show_dialog_on_error=show_dialog_on_error
                ),
            ):
                return False
            controller = getattr(self, "sim_acquisition_controller", None)
            if controller is None:
                return False
            return MainWindow._start_sim_device_refresh(
                self, "slm", controller.refresh_available_slm_devices, bool(show_dialog_on_error)
            )
        if not MainWindow._sim_runtime_ready(
            self, lambda: MainWindow.refresh_sim_slm_devices(self, show_dialog_on_error=show_dialog_on_error)
        ):
            return
        devices = []
        try:
            devices = self.sim_acquisition_controller.refresh_available_slm_devices()
        except Exception as e:
            devices = []
            print(f"SIM SLM enumeration failed: {str(e)}")
            if show_dialog_on_error:
                qw.QMessageBox.warning(self, "SIM SLM", str(e))
        MainWindow._apply_sim_slm_device_list(self, devices)

    def _apply_sim_slm_device_list(self, devices):
        """在 GUI 线程应用已由 worker 枚举完成的 SLM 列表。"""
        devices = list(devices or [])
        if getattr(self, "sim_slm_connected", False) and (not devices or not devices[0]):
            devices = [{"display": "Connected SLM", "path": ""}]
        elif getattr(self, "sim_slm_connected", False) and devices:
            devices[0].setdefault(
                "display",
                str(
                    devices[0].get("device_serial_hint")
                    or devices[0].get("serial_number")
                    or devices[0].get("device_id")
                    or "Connected SLM"
                ),
            )
            devices[0].setdefault("path", str(devices[0].get("device_path", "")))
        self.sim_available_slms = devices
        self.ui.cmb_SLM_device.blockSignals(True)
        self.ui.cmb_SLM_device.clear()
        selected_index = 0
        for index, device in enumerate(self.sim_available_slms):
            display = str(device.get("display") or device.get("serial") or device.get("id") or f"SLM {index}")
            self.ui.cmb_SLM_device.addItem(display)
        if self.sim_available_slms:
            self.ui.cmb_SLM_device.setCurrentIndex(selected_index)
        self.ui.cmb_SLM_device.blockSignals(False)
        self.update_sim_slm_controls()

    def update_sim_slm_controls(self):
        MainWindow._update_widefield_button(self)
        if not hasattr(self.ui, "btn_SLM_connection"):
            return
        has_devices = bool(getattr(self, "sim_available_slms", []))
        busy = MainWindow._sim_runtime_busy(self)
        closing = bool(getattr(self, "_sim_stage_position_closing", False))
        connected_camera = bool(getattr(self, "sim_camera_connected", False))
        alignment_fault = bool(getattr(self, "_sim_alignment_fault", False))
        preview_pattern_fault = bool(getattr(self, "_sim_preview_pattern_stop_failed", False))
        alignment_command = getattr(self, "_sim_alignment_cancel", None) is not None
        group = getattr(self.ui, "grp_hardvareConnection_SLM", None)
        if group is not None:
            if alignment_fault:
                group.setTitle("SLM · 出光状态未知")
            elif preview_pattern_fault:
                group.setTitle("SLM · 图案关闭失败")
            elif not connected_camera and self.sim_slm_connected:
                group.setTitle("SLM · 无相机调光：选图即出光")
            else:
                group.setTitle("Hardvare Connection (SLM)")
        self.ui.cmb_SLM_device.setEnabled((not self.sim_slm_connected) and has_devices and not busy)
        active_or_pending = getattr(self, "_immediate_live_active_or_pending", None)
        immediate_engaged = bool(callable(active_or_pending) and active_or_pending())
        self.ui.btn_SLM_refresh.setEnabled(not closing and not busy and not immediate_engaged)
        self.ui.btn_SLM_connection.setEnabled(
            not closing and ((self.sim_slm_connected and alignment_command)
                             or ((self.sim_slm_connected or has_devices) and not busy))
        )
        self.ui.btn_SLM_connection.setText("Disconnect SLM" if self.sim_slm_connected else "Connect SLM")
        # 全白测试图案可在板载半径未知时使用。
        immediate_combo = getattr(self.ui, "cmb_SLM_immediateRO", None)
        if immediate_combo is not None:
            stopping = bool(getattr(self, "sim_preview_stop_in_progress", False))
            can_switch_off = MainWindow._single_capture_camera_unavailable(self) and immediate_engaged
            immediate_combo.setEnabled(
                self.sim_slm_connected and (not busy or can_switch_off) and (not stopping or preview_pattern_fault or can_switch_off)
                and (not closing or alignment_fault or preview_pattern_fault)
            )

    def _current_sim_mask_radius(self):
        controller = getattr(self, "sim_acquisition_controller", None)
        profile = getattr(controller, "repertoire_profile", None)
        return None if profile is None else float(profile.mask_radius_mm)

    def _refresh_sim_repertoire_widgets(self):
        for name in (
            "_init_recon_module_from_config",
            "refresh_sim_settings_summary",
            "_refresh_sim_save_path_preview",
            "update_sim_slm_controls",
        ):
            refresh = getattr(self, name, None)
            if callable(refresh):
                refresh()

    @staticmethod
    def _read_sim_slm_running_orders(controller, wavelength, exposure_us):
        controller.refresh_immediate_running_orders()
        try:
            result = dict(controller.select_running_order_for_task(wavelength, exposure_us) or {})
        except NoMatchingFormalRunningOrder as exc:
            result = {"formal_ro_warning": str(exc)}
        result["immediate_items"] = list(controller.list_immediate_dropdown_running_orders())
        return result

    def _apply_sim_slm_repertoire_result(self, result):
        result = dict(result or {})
        self.sim_app_config.selected_running_order = str(result.get("running_order_name", ""))
        self.sim_immediate_ro_items = list(result.get("immediate_items", []))
        self.refresh_immediate_ro_dropdown()
        MainWindow._refresh_sim_repertoire_widgets(self)

    def _clear_sim_slm_repertoire_widgets(self):
        self.sim_app_config.selected_running_order = ""
        self.sim_immediate_ro_items = []
        self._reset_immediate_ro_dropdown()
        MainWindow._refresh_sim_repertoire_widgets(self)

    def toggle_sim_slm_connection(self):
        if getattr(self, "_sim_stage_position_closing", False):
            return
        if self.sim_slm_connected and MainWindow._sim_alignment_engaged(self):
            self._sim_alignment_disconnect_pending = True
            cancel = getattr(self, "_sim_alignment_cancel", None)
            if cancel is not None:
                cancel.set()
                return
            MainWindow._request_sim_alignment(self, None)
            if MainWindow._sim_alignment_engaged(self):
                return
        self._sim_alignment_disconnect_pending = False
        if MainWindow._sim_runtime_busy(self):
            return
        if not MainWindow._sim_runtime_ready(self, lambda: MainWindow.toggle_sim_slm_connection(self)):
            return
        if self.sim_slm_connected:
            cancel_pending = getattr(self, "_cancel_immediate_pending", None)
            if callable(cancel_pending):
                cancel_pending()
            self.sim_preview_planned_restart = False
            controller = self.sim_acquisition_controller

            def _disconnected(_result=None):
                self.sim_slm_connected = False
                self.sim_immediate_live_active = False
                self._sim_preview_pattern_stop_failed = False
                self.sim_immediate_active_ro_index = None
                self.sim_immediate_active_wavelength = None
                self.sim_immediate_ro_items = []
                self._reset_immediate_ro_dropdown()
                self.sim_app_config.selected_running_order = ""
                save_app_config(self.sim_app_config, self.sim_app_config.config_path)
                self.refresh_sim_settings_summary()
                self.refresh_sim_slm_devices()

            def _disconnect_error(message):
                if controller.is_immediate_live_engaged:
                    message = f"出光状态未知。请重试关光。\n{message}"
                logger.error("SIM SLM disconnect failed: %s", message)
                qw.QMessageBox.warning(self, "SIM SLM", str(message))
                self.update_sim_slm_controls()

            backend = getattr(getattr(self, "sim_app_config", None), "backend", None)
            if (
                MainWindow._async_sim_hardware_available(self)
                and backend is not None
                and not bool(getattr(backend, "simulation_mode", True))
            ):
                return MainWindow._start_sim_hardware_command(
                    self,
                    controller.disconnect_slm,
                    _disconnected,
                    _disconnect_error,
                    "SLM disconnect",
                )
            try:
                controller.disconnect_slm()
            except Exception as e:
                _disconnect_error(str(e))
                return
            _disconnected()
            return

        if not self.sim_available_slms:
            self.refresh_sim_slm_devices(show_dialog_on_error=True)
        if not self.sim_available_slms:
            qw.QMessageBox.information(self, "SIM SLM", "No SLM was found. Please refresh the device list.")
            return

        selected_combo_index = self.ui.cmb_SLM_device.currentIndex()
        if selected_combo_index < 0 or selected_combo_index >= len(self.sim_available_slms):
            qw.QMessageBox.information(self, "SIM SLM", "Please select an SLM before connecting.")
            return

        selected_slm = self.sim_available_slms[selected_combo_index]
        device_path = str(selected_slm.get("path") or selected_slm.get("id") or "")
        wavelength = self.sim_app_config.selected_laser_nm
        exposure_us = self.sim_app_config.camera.exposure_us
        controller = self.sim_acquisition_controller

        def _slm_connect_fn():
            # 冷启动安全复位：上次进程若崩溃时激光线写高，NI 静态 DO 仍保持高，新进程
            # 无从得知。连接前做一次 best-effort set_all_low（仅在 controller 不忙时）。
            if not controller.is_busy:
                try:
                    controller.reset_all_daq_low()
                except Exception as reset_error:
                    print(f"SIM DAQ cold-start reset failed (verify DAQ state): {reset_error}")
            controller.connect_slm(device_path=device_path or None)
            # 在后台 worker 里扫描全部 RO+激活类型并缓存（逐个 select 有 USB 往返）。
            result = MainWindow._read_sim_slm_running_orders(controller, wavelength, exposure_us)
            result["immediate_warnings"] = controller.immediate_running_order_warnings(wavelength)
            return result

        if getattr(self, "_slm_connect_thread", None) is not None:
            return
        self.ui.btn_SLM_connection.setEnabled(False)
        _slm_thread = QThread()
        _slm_worker = _ConnectWorker(_slm_connect_fn)
        _slm_worker.moveToThread(_slm_thread)
        # Keep strong references so the GC cannot collect live QThread/QObject.
        self._slm_connect_thread = _slm_thread
        self._slm_connect_worker = _slm_worker
        self.update_sim_slm_controls()

        def _on_slm_success(result):
            self.sim_slm_connected = True
            MainWindow._apply_sim_slm_repertoire_result(self, result)
            save_app_config(self.sim_app_config, self.sim_app_config.config_path)
            messages = [result["formal_ro_warning"]] if result.get("formal_ro_warning") else []
            immediate_warnings = [str(item) for item in result.get("immediate_warnings", []) if item]
            if immediate_warnings:
                preview = "\n".join(immediate_warnings[:8])
                if len(immediate_warnings) > 8:
                    preview += f"\n... and {len(immediate_warnings) - 8} more"
                messages.append(
                    "The Pattern list hides these Running Orders because their activation type "
                    "prevents sample-finding illumination.\n\n"
                    f"{preview}"
                )
            if messages:
                qw.QMessageBox.warning(self, "SIM SLM", "\n\n".join(messages))

        def _on_slm_error(msg):
            self.sim_slm_connected = bool(controller.slm_adapter.is_connected())
            MainWindow._clear_sim_slm_repertoire_widgets(self)
            try:
                save_app_config(self.sim_app_config, self.sim_app_config.config_path)
            except Exception as save_error:
                print(f"SIM SLM failed to save cleared running order after failed connect: {str(save_error)}")
            self.refresh_sim_settings_summary()
            self._refresh_sim_save_path_preview()
            self.update_sim_slm_controls()
            print(f"SIM SLM connect failed: {msg}")
            qw.QMessageBox.warning(self, "SIM SLM", msg)

        def _on_slm_finished():
            _slm_thread.quit()
            QTimer.singleShot(
                0,
                lambda thread=_slm_thread: MainWindow._poll_slm_connect_thread_finished(self, thread),
            )
            self.update_sim_slm_controls()

        bridge_parent = self if isinstance(self, QObject) else None
        _slm_bridge = _GuiCallbackBridge(
            on_success=_on_slm_success,
            on_error=_on_slm_error,
            on_finished=_on_slm_finished,
            parent=bridge_parent,
        )
        self._slm_connect_bridge = _slm_bridge
        _slm_worker.signal_success.connect(_slm_bridge.slot_success)
        _slm_worker.signal_error.connect(_slm_bridge.slot_error)
        _slm_worker.signal_finished.connect(_slm_bridge.slot_finished)
        _slm_worker.signal_finished.connect(_slm_thread.quit, Qt.DirectConnection)
        _slm_thread.finished.connect(_slm_worker.deleteLater)
        _slm_thread.started.connect(_slm_worker.run)
        _slm_thread.start()

    def select_current_sim_running_order(self, save_to_disk=False):
        if not getattr(self, "sim_slm_connected", False):
            return None
        if MainWindow._sim_runtime_busy(self) or MainWindow._sim_alignment_engaged(self):
            return None
        if not MainWindow._sim_runtime_ready(self):
            return None
        backend = getattr(self.sim_app_config, "backend", None)
        if (
            MainWindow._async_sim_hardware_available(self)
            and backend is not None
            and not bool(getattr(backend, "simulation_mode", True))
        ):
            controller = self.sim_acquisition_controller
            wavelength = int(self.sim_app_config.selected_laser_nm)
            exposure_us = int(self.sim_app_config.camera.exposure_us)

            def _success(result):
                result = dict(result or {})
                self.sim_app_config.selected_running_order = str(
                    result.get("running_order_name", "")
                )
                if save_to_disk:
                    save_app_config(self.sim_app_config, self.sim_app_config.config_path)
                self.refresh_sim_settings_summary()
                self._refresh_sim_save_path_preview()
                self.update_sim_slm_controls()

            def _error(message):
                print(f"SIM SLM running order refresh failed: {message}")
                self.sim_app_config.selected_running_order = ""
                self.refresh_sim_settings_summary()
                self._refresh_sim_save_path_preview()

            MainWindow._start_sim_hardware_command(
                self,
                lambda: controller.select_running_order_for_task(wavelength, exposure_us),
                _success,
                _error,
                "running order selection",
            )
            return None
        result = self.sim_acquisition_controller.select_running_order_for_task(
            self.sim_app_config.selected_laser_nm,
            self.sim_app_config.camera.exposure_us,
        )
        self.sim_app_config.selected_running_order = str(result.get("running_order_name", ""))
        if save_to_disk:
            save_app_config(self.sim_app_config, self.sim_app_config.config_path)
        self.refresh_sim_settings_summary()
        self._refresh_sim_save_path_preview()
        self.update_sim_slm_controls()
        return result

    def _on_slm_connect_thread_finished(self, thread):
        if getattr(self, "_slm_connect_thread", None) is not thread:
            return
        self._slm_connect_thread = None
        self._slm_connect_worker = None
        self._slm_connect_bridge = None
        thread.deleteLater()
        self.update_sim_slm_controls()
        if not getattr(self, "sim_slm_connected", False):
            self.refresh_sim_slm_devices()

    def _poll_slm_connect_thread_finished(self, thread):
        if getattr(self, "_slm_connect_thread", None) is not thread:
            return
        if thread.isRunning():
            QTimer.singleShot(
                0,
                lambda thread=thread: MainWindow._poll_slm_connect_thread_finished(self, thread),
            )
            return
        MainWindow._on_slm_connect_thread_finished(self, thread)

    def _on_cam_connect_thread_finished(self, thread):
        if getattr(self, "_cam_connect_thread", None) is not thread:
            return
        self._cam_connect_thread = None
        self._cam_connect_worker = None
        self._cam_connect_bridge = None
        thread.deleteLater()
        self.update_sim_camera_action_buttons()
        if self.sim_camera_connected and not getattr(self, "_sim_stage_position_closing", False):
            self.set_sim_camera_controls_enabled(True)
            self.start_sim_preview()

    def _poll_cam_connect_thread_finished(self, thread):
        """在 GUI 事件循环中确认 QThread 已停止后再释放其引用。"""
        if getattr(self, "_cam_connect_thread", None) is not thread:
            return
        if thread.isRunning():
            QTimer.singleShot(
                0,
                lambda thread=thread: MainWindow._poll_cam_connect_thread_finished(self, thread),
            )
            return
        MainWindow._on_cam_connect_thread_finished(self, thread)

    # ---- immediate-live（找样品）下拉 + 激光联动 ----------------------------
    def refresh_immediate_ro_dropdown(self):
        """仅显示兼容当前波长的 immediate RO，并静默选回「无图案」。"""
        combo = getattr(self.ui, "cmb_SLM_immediateRO", None)
        if combo is None:
            return
        current_wl = int(self.sim_app_config.selected_laser_nm)
        combo.blockSignals(True)
        try:
            combo.clear()
            label = MainWindow._immediate_none_label(self)
            combo.addItem(label, None)
            if hasattr(combo, "setItemData"):
                combo.setItemData(0, label, Qt.ToolTipRole)
            MainWindow._add_white_test_pattern_option(combo)
            for item in self.sim_immediate_ro_items:
                if not item.get("is_immediate") or not immediate_live_wavelength_matches(
                    item.get("parsed_wavelength_nm"), current_wl
                ):
                    continue
                name = str(item.get("name", ""))
                ro_index = int(item.get("index", -1))
                combo.addItem(name, ro_index)
                if hasattr(combo, "setItemData"):
                    combo.setItemData(combo.count() - 1, name, Qt.ToolTipRole)
            combo.setCurrentIndex(0)
        finally:
            combo.blockSignals(False)
        update_tooltip = getattr(self, "_update_immediate_ro_dropdown_tooltip", None)
        if callable(update_tooltip):
            update_tooltip(combo.currentText())

    def on_immediate_ro_changed(self, _index=None):
        """immediate-RO 下拉变更：选 RO → 确保有效预览后开激光；选「(none)」→ 关激光。"""
        if getattr(self, "_zscan_move_in_progress", False):
            return
        combo = getattr(self.ui, "cmb_SLM_immediateRO", None)
        if combo is None:
            return
        ro_index = combo.currentData()
        if MainWindow._sim_alignment_engaged(self) or not self.sim_camera_connected:
            return MainWindow._request_sim_alignment(self, ro_index)
        if ro_index is None:
            # 选回「(none)」：关找样品激光，但不重置下拉（用户已在 (none)）。
            if MainWindow._single_capture_camera_busy(self):
                self.sim_preview_controller.cancel_single_capture()
            self.stop_immediate_live_mode(reset_dropdown=False, report_failure=True)
            return
        if MainWindow._single_capture_camera_unavailable(self):
            was_blocked = combo.blockSignals(True)
            combo.setCurrentIndex(max(0, combo.findData(self.sim_immediate_active_ro_index)))
            combo.blockSignals(was_blocked)
            self._update_immediate_ro_dropdown_tooltip()
            return
        if (getattr(self, "_sim_stage_position_closing", False)
                or getattr(self, "_sim_preview_pattern_stop_failed", False)):
            MainWindow._select_immediate_ro_none_without_clearing(self)
            return False
        if MainWindow._sim_runtime_busy(self):
            return False
        if ro_index != WHITE_TEST_PATTERN:
            try:
                self.sim_acquisition_controller.require_slm_repertoire()
            except Exception as exc:
                qw.QMessageBox.warning(self, "SIM SLM", str(exc))
                return False
        elif not getattr(self, "sim_slm_connected", False):
            MainWindow._select_immediate_ro_none_without_clearing(self)
            return False
        wavelength = int(self.sim_app_config.selected_laser_nm)
        # 切换到新的 immediate 选择前，先取消任何在途 pending（不动已开的激光由下方决定）。
        self._cancel_immediate_pending()
        if self.sim_preview_started_confirmed and self.sim_preview_active:
            # 已确认出帧 → 直接激活 RO + 开激光。
            self._activate_immediate_now(ro_index, wavelength)
            return
        if getattr(self.sim_acquisition_controller, "is_immediate_live_engaged", False):
            # 预览失去确认时，先关闭上一图案，再由用户重选并等待预览首帧。
            MainWindow._select_immediate_ro_none_without_clearing(self)
            self.stop_immediate_live_mode(reset_dropdown=False, report_failure=True)
            return False
        # 否则进入两阶段 pending：等 token 匹配的 preview_started 再点灯。
        self._begin_immediate_pending("activate", ro_index, wavelength)
        if not self.sim_preview_active and not self.sim_preview_stop_in_progress:
            started = self.start_sim_preview()
            if not started:
                # start 静默失败（如相机配置应用失败）→ 中止、绝不开激光、复位下拉。
                self._cancel_immediate_pending()
                self._reset_immediate_ro_dropdown()
                return
        elif self.sim_preview_stop_in_progress:
            # 预览正在停止 → 请求重启，等其 started 后由 pending 点灯。
            self.start_sim_preview()
        # preview 已发起但未确认：preview_started 到来时由 pending 点灯。

    def _sim_alignment_engaged(self):
        """无相机调光已请求、在出光，或仍需确认关光。"""
        return bool(getattr(self, "_sim_alignment_owned", False))

    def _block_during_sim_alignment(self):
        if MainWindow._widefield_cleanup_pending(self):
            qw.QMessageBox.warning(self, "宽场采集", "请先点击「重试关光」，确认宽场采集设备已释放。")
            return True
        if not MainWindow._sim_alignment_engaged(self):
            return False
        qw.QMessageBox.information(self, "SIM SLM", "请先在 SLM 下拉框选回「无图案」关光。")
        return True

    @staticmethod
    def _activate_selected_sim_pattern(controller, pattern, wavelength, *, cancel_event=None):
        if pattern == WHITE_TEST_PATTERN:
            return controller.activate_white_test_pattern(wavelength, cancel_event=cancel_event)
        return controller.activate_immediate_running_order(int(pattern), wavelength, cancel_event=cancel_event)

    def _request_sim_alignment(self, ro_index):
        """用同一串行硬件命令完成关光与切图，保留关光失败的端口占用。"""
        owned = MainWindow._sim_alignment_engaged(self)
        if ro_index is None and not owned:
            return True
        if MainWindow._sim_runtime_busy(self):
            return False
        controller = self.sim_acquisition_controller
        if ro_index is not None and (
            getattr(self, "_sim_stage_position_closing", False)
            or getattr(self, "_sim_alignment_fault", False)
            or getattr(self, "sim_camera_connected", False)
            or getattr(self, "sim_preview_active", False)
            or getattr(self, "sim_preview_stop_in_progress", False)
            or not getattr(self, "sim_slm_connected", False)
            or (not owned and controller.is_immediate_live_engaged)
        ):
            MainWindow._select_immediate_ro_none_without_clearing(self)
            return False

        wavelength = int(self.sim_app_config.selected_laser_nm)
        cancel = Event()
        self._sim_alignment_cancel = cancel
        self._sim_alignment_owned = True

        def _apply():
            controller.stop_immediate_live()
            if ro_index is not None and not cancel.is_set():
                MainWindow._activate_selected_sim_pattern(controller, ro_index, wavelength, cancel_event=cancel)
                if cancel.is_set():
                    controller.stop_immediate_live()

        def _finished(message=None):
            self._sim_alignment_cancel = None
            self._sim_alignment_owned = bool(controller.is_immediate_live_engaged)
            self._sim_alignment_fault = message is not None and self._sim_alignment_owned
            if message is not None:
                if self._sim_alignment_fault:
                    self._sim_alignment_disconnect_pending = False
                logger.error("SLM alignment command failed: %s", message)
            if not self._sim_alignment_owned or self._sim_alignment_fault:
                MainWindow._select_immediate_ro_none_without_clearing(self)
            test_pattern_active = ro_index == WHITE_TEST_PATTERN and self._sim_alignment_owned and not self._sim_alignment_fault
            if controller.repertoire_profile is None and not test_pattern_active:
                MainWindow._clear_sim_slm_repertoire_widgets(self)
            self.update_sim_slm_controls()
            MainWindow._update_immediate_ro_dropdown_tooltip(self)
            if message is not None and not getattr(self, "_sim_stage_position_closing", False):
                if self._sim_alignment_fault:
                    message = f"出光状态未知。请选回「无图案」重试关光。\n{message}"
                qw.QMessageBox.warning(self, "SIM SLM", str(message))

        backend = getattr(self.sim_app_config, "backend", None)
        if MainWindow._async_sim_hardware_available(self) and not getattr(backend, "simulation_mode", True):
            return MainWindow._start_sim_hardware_command(
                self, _apply, lambda _result: _finished(), _finished, "SLM alignment"
            )
        try:
            _apply()
        except Exception as exc:
            _finished(str(exc))
            return False
        _finished()
        return True

    def _activate_immediate_now(self, ro_index, wavelength):
        """已确认预览后激活所选图案并开激光，失败时关光。"""
        if MainWindow._sim_runtime_busy(self) or getattr(self, "_sim_preview_pattern_stop_failed", False):
            return False
        controller = self.sim_acquisition_controller

        def _activation_error(message):
            logger.error("Failed to activate SLM illumination: %s", message)
            if controller.is_immediate_live_engaged:
                self._sim_preview_pattern_stop_failed = True
                message = f"请重新选择「无图案」重试关闭图案。\n{message}"
            else:
                self.sim_immediate_live_active = False
                self.sim_immediate_active_ro_index = None
                self.sim_immediate_active_wavelength = None
            MainWindow._select_immediate_ro_none_without_clearing(self)
            if not getattr(self, "_sim_stage_position_closing", False):
                qw.QMessageBox.warning(self, "SIM SLM", str(message))

        backend = getattr(self.sim_app_config, "backend", None)
        if (
            MainWindow._async_sim_hardware_available(self)
            and backend is not None
            and not bool(getattr(backend, "simulation_mode", True))
        ):
            if getattr(self, "_sim_hardware_command_thread", None) is not None:
                return False
            cancel = Event()
            self._sim_preview_activation_cancel = cancel

            def _activate():
                if cancel.is_set():
                    return None
                result = MainWindow._activate_selected_sim_pattern(
                    controller, ro_index, int(wavelength), cancel_event=cancel
                )
                if cancel.is_set():
                    controller.stop_immediate_live()
                return result

            def _activated(result):
                if not result or cancel.is_set():
                    return
                self.sim_immediate_live_active = True
                self.sim_immediate_active_ro_index = ro_index
                self.sim_immediate_active_wavelength = int(wavelength)

            MainWindow._start_sim_hardware_command(
                self,
                _activate,
                _activated,
                _activation_error,
                "immediate-live activation",
            )
            return None
        try:
            MainWindow._activate_selected_sim_pattern(controller, ro_index, int(wavelength))
        except Exception as exc:
            _activation_error(str(exc))
            return False
        self.sim_immediate_live_active = True
        self.sim_immediate_active_ro_index = ro_index
        self.sim_immediate_active_wavelength = int(wavelength)
        return True

    def _begin_immediate_pending(self, mode, ro_index, wavelength):
        """开启两阶段 pending（等 preview_started）；带 token + 超时看门狗。

        看门狗用 ``QTimer.singleShot`` 捕获本轮 token：取消/兑现/替换都会 bump token，
        因此任何在途的旧 singleShot 触发时会因 token 失配而被忽略（无竞态）。
        """
        self._immediate_pending_token += 1
        token = self._immediate_pending_token
        self._immediate_pending = {
            "token": token,
            "mode": str(mode),
            "ro_index": ro_index,
            "wavelength": int(wavelength),
        }
        QTimer.singleShot(8000, lambda t=token: self._on_immediate_pending_timeout(t))

    def _cancel_immediate_pending(self):
        # bump token 使任何在途 singleShot 失配而被忽略。
        self._immediate_pending_token += 1
        self._immediate_pending = None

    def _complete_immediate_preview_pending(self):
        pending = getattr(self, "_immediate_pending", None)
        if pending is None or not self.sim_preview_started_confirmed or not self.sim_preview_active:
            return
        if pending["mode"] == "reconfirm":
            self._cancel_immediate_pending()
            self.sim_preview_planned_restart = False
            return
        # 相机配置 worker 的完成信号可能晚于预览首帧。保留请求，等 worker 释放后再开光。
        if MainWindow._sim_runtime_busy(self):
            return
        self._cancel_immediate_pending()
        pattern = pending["ro_index"]
        wavelength = pending["wavelength"]
        combo = getattr(self.ui, "cmb_SLM_immediateRO", None)
        if (
            getattr(self, "sim_camera_connected", False)
            and getattr(self, "sim_preview_requested", True)
            and not getattr(self, "_sim_stage_position_closing", False)
            and combo is not None
            and combo.currentData() == pattern
            and self.sim_app_config.selected_laser_nm == wavelength
        ):
            self._activate_immediate_now(pattern, wavelength)
        else:
            MainWindow._select_immediate_ro_none_without_clearing(self)

    def _on_immediate_pending_timeout(self, token):
        pending = self._immediate_pending
        if pending is None or pending.get("token") != token:
            return  # 已被取消/兑现/替换：忽略陈旧超时。
        mode = pending.get("mode")
        self._immediate_pending = None
        print("Immediate-live preview confirmation timed out.")
        if mode == "reconfirm":
            # planned restart 始终未拿到新 preview_started → 激光仍开，必须关。
            self.stop_immediate_live_mode()
        else:
            # activate pending：激光从未开，仅复位下拉与 planned 标志。
            self.sim_preview_planned_restart = False
            self.sim_immediate_live_active = False
            self._reset_immediate_ro_dropdown()

    def stop_immediate_live_mode(self, reset_dropdown=True, *, report_failure=False):
        """关找样品激光并清全部 immediate-live 运行态；best-effort，未激活时也安全。

        所有"强制关"入口（停 Live / SIM9 / 断 SLM / 换波长 / 开设置 / 关窗口 / 异常）统一调它。
        controller.stop_immediate_live() 在未 active 时严格 no-op，不会误写 DAQ 整 port。

        关键安全：若 controller 关光失败（DAQ 拉低异常、激光可能仍高），**保留** GUI
        immediate-live 状态与下拉、不清空——否则后续入口（preview_stopped/error、下次 stop、
        采集前互锁）会误以为已关、不再重试关光。两阶段 pending（激光未开）总是先取消。
        """
        # 预览的迟到回调不能改变无相机调光的端口状态。
        if MainWindow._sim_alignment_engaged(self):
            return False
        cancel_activation = getattr(self, "_sim_preview_activation_cancel", None)
        if cancel_activation is not None:
            cancel_activation.set()
        # 两阶段 pending 不涉及"已开的激光"，先无条件取消；planned restart 标志同理。
        self._cancel_immediate_pending()
        self.sim_preview_planned_restart = False
        if cancel_activation is not None:
            return False
        controller = getattr(self, "sim_acquisition_controller", None)
        if controller is not None:
            def _stop_error(message):
                self._sim_live_stop_pending = False
                logger.error("Failed to stop SLM illumination; keeping state for retry: %s", message)
                if getattr(controller, "is_immediate_live_engaged", getattr(self, "sim_immediate_live_active", False)):
                    self._sim_preview_pattern_stop_failed = True
                    MainWindow._update_immediate_ro_dropdown_tooltip(self)
                if report_failure and not getattr(self, "_sim_stage_position_closing", False):
                    qw.QMessageBox.warning(self, "SIM SLM", f"请重新选择「无图案」重试关闭图案。\n{message}")

            backend = getattr(getattr(self, "sim_app_config", None), "backend", None)
            if (
                MainWindow._async_sim_hardware_available(self)
                and backend is not None
                and not bool(getattr(backend, "simulation_mode", True))
            ):
                engaged = bool(
                    getattr(controller, "is_immediate_live_engaged", False)
                    or getattr(self, "sim_immediate_live_active", False)
                )
                if engaged:
                    if getattr(self, "_sim_hardware_command_thread", None) is not None:
                        return False

                    def _laser_off(_result):
                        self._sim_live_stop_pending = False
                        self._sim_preview_pattern_stop_failed = False
                        self.sim_immediate_live_active = False
                        self.sim_immediate_active_ro_index = None
                        self.sim_immediate_active_wavelength = None
                        if reset_dropdown:
                            self._reset_immediate_ro_dropdown()
                        else:
                            MainWindow._update_immediate_ro_dropdown_tooltip(self)
                        # A user abort/formal acquisition clears the request
                        # before asking for laser-off.  Complete that pending
                        # preview stop only after the DAQ command has returned.
                        if (
                            not getattr(self, "sim_preview_requested", False)
                            and (self.sim_preview_active or self.sim_preview_stop_in_progress)
                        ):
                            self.stop_sim_preview(wait=False, stop_immediate_live=False)
                        if getattr(self, "_sim_stage_position_closing", False):
                            self._schedule_legacy_close_retry()

                    MainWindow._start_sim_hardware_command(
                        self,
                        controller.stop_immediate_live,
                        _laser_off,
                        _stop_error,
                        "immediate-live stop",
                    )
                    return False
            try:
                controller.stop_immediate_live()
            except Exception as e:
                # 关光失败：保留 active/RO/wavelength 与下拉，留待后续入口重试，绝不误清。
                _stop_error(str(e))
                return
        self._sim_live_stop_pending = False
        was_faulted = getattr(self, "_sim_preview_pattern_stop_failed", False)
        self._sim_preview_pattern_stop_failed = False
        self.sim_immediate_live_active = False
        self.sim_immediate_active_ro_index = None
        self.sim_immediate_active_wavelength = None
        if reset_dropdown:
            self._reset_immediate_ro_dropdown()
        elif was_faulted:
            MainWindow._update_immediate_ro_dropdown_tooltip(self)

    def _immediate_live_active_or_pending(self):
        if (MainWindow._sim_alignment_engaged(self)
                or getattr(self, "_sim_preview_activation_cancel", None) is not None):
            return True
        if self.sim_immediate_live_active or self._immediate_pending is not None:
            return True
        # fail-safe：还须参考 controller 权威态。激活失败 + 清理拉低也失败时，controller 会保留
        # arming line（激光可能仍高）而 GUI active 仍为 False；此时正式采集互锁必须据此拦住，
        # 否则可能在激光线未拉低的情况下放行 SIM9 波形（set_line 整 port 与波形并存危险）。
        controller = getattr(self, "sim_acquisition_controller", None)
        return bool(controller is not None and getattr(controller, "is_immediate_live_engaged", False))

    def btn_sCMOS_refresh_function(self):
        self.refresh_sim_camera_devices(show_dialog_on_error=True)

    def _sim_runtime_busy(self):
        """SIM 硬件 worker 是否正忙——忙时拒绝红光切换 / Load 配置，避免 UI/config/硬件状态分裂。

        覆盖：正式 SIM9 采集、Z-Scan 后台移动、DAQ 测试 worker、SLM/相机连接 worker。
        """
        return bool(
            getattr(self, "sim_acquisition_in_progress", False)
            or MainWindow._single_capture_camera_unavailable(self)
            or MainWindow._widefield_cleanup_pending(self)
            or getattr(self, "_zscan_move_in_progress", False)
            or getattr(self, "_daq_test_thread", None) is not None
            or getattr(self, "_slm_connect_thread", None) is not None
            or getattr(self, "_cam_connect_thread", None) is not None
            or getattr(self, "_sim_device_refresh_thread", None) is not None
            or getattr(self, "_sim_camera_apply_thread", None) is not None
            or getattr(self, "_sim_hardware_command_thread", None) is not None
            or getattr(self, "_main_daq_refresh_thread", None) is not None
        )

    @staticmethod
    def _async_sim_hardware_available(owner) -> bool:
        """只对真实集成 controller 启用异步 SDK 路径。

        测试替身和历史兼容 adapter 仍保留原同步内存契约；生产窗口始终持有
        ``SimAcquisitionController``，因此真实相机/SLM/DAQ 调用不会落回 GUI 线程。
        """
        return bool(
            isinstance(owner, QObject)
            and isinstance(getattr(owner, "sim_acquisition_controller", None), SimAcquisitionController)
        )

    def _apply_sim_red_laser_options(self, red_laser_nm):
        """按机器红光波长重建所有"按红光"的 UI 选项（纯 UI，全程 blockSignals，绝不写 selected/不触发安全序列）。

        统一供 启动初始化 / Load / 运行时红光切换 三条路径复用，防各写一套导致顺序漂移：
          1) 采集波长下拉 ``cmb_sCMOS_laser``：重建项为 ``supported_lasers_for(red)``，保持当前选中
             槽位 index（原选红光槽位则 currentData 自然变为新红光，供 ``on_sim_camera_setting_changed``
             经 sync 检测 old≠new）；
          2) recon 波长下拉 ``cmb_main_recon_wavelength``：重建项，保持选中槽位；
          3) 红光切换下拉 ``cmb_main_red_laser`` 当前值（防程序化路径与控件分裂）。
        """
        red = int(red_laser_nm)
        wavelengths = supported_lasers_for(red)
        combo = getattr(self.ui, "cmb_sCMOS_laser", None)
        if combo is not None:
            prev_index = combo.currentIndex()
            combo.blockSignals(True)
            combo.clear()
            for wl in wavelengths:
                combo.addItem(str(int(wl)), int(wl))
            if 0 <= prev_index < combo.count():
                combo.setCurrentIndex(prev_index)
            combo.blockSignals(False)
        recon_combo = getattr(self.ui, "cmb_main_recon_wavelength", None)
        if recon_combo is not None:
            prev_index = recon_combo.currentIndex()
            recon_combo.blockSignals(True)
            recon_combo.clear()
            for wl in wavelengths:
                recon_combo.addItem(f"{int(wl)} nm", int(wl))
            if 0 <= prev_index < recon_combo.count():
                recon_combo.setCurrentIndex(prev_index)
            recon_combo.blockSignals(False)
        red_combo = getattr(self.ui, "cmb_main_red_laser", None)
        if red_combo is not None:
            idx = red_combo.findData(red)
            if idx >= 0 and idx != red_combo.currentIndex():
                red_combo.blockSignals(True)
                red_combo.setCurrentIndex(idx)
                red_combo.blockSignals(False)

    @pyqtSlot()
    def _on_sim_controller_shutdown_finished(self):
        self._sim_controller_close_pending = False
        if getattr(self, "_sim_runtime_rebuild_pending", False):
            QTimer.singleShot(0, self.ensure_sim_runtime)
        elif getattr(self, "_sim_stage_position_closing", False):
            self._schedule_legacy_close_retry()

    @pyqtSlot()
    def _on_sim_preview_shutdown_finished(self):
        if getattr(self, "_sim_runtime_rebuild_pending", False):
            QTimer.singleShot(0, self.ensure_sim_runtime)
        elif getattr(self, "_sim_stage_position_closing", False):
            self._schedule_legacy_close_retry()

    @staticmethod
    def _shutdown_complete(owner):
        if owner is None:
            return True
        marker = getattr(owner, "_shutdown_finished", None)
        # 旧测试 stub/兼容 controller 没有异步 marker；其 shutdown() 已经是
        # 同步契约，调用返回即可继续重建。
        if marker is None:
            return True
        return bool(marker.is_set())

    @staticmethod
    def _request_owner_shutdown(owner) -> bool:
        if owner is None:
            return True
        try:
            owner.shutdown(wait=False)
        except TypeError:
            owner.shutdown()
            return True
        return MainWindow._shutdown_complete(owner)

    def _on_main_red_laser_changed(self, *_):
        """红光机器切换（638↔647）：复用波长变更安全流程，绝不在调 on_sim_camera_setting_changed 前写 selected。

        关键（codex blocking 修复）：
          - 忙碌互锁（E3d）：任一 SIM worker 活动则拒绝并把控件恢复原值，不做部分写入。
          - **不提前写 ``config.selected_laser_nm``**（B-1 新形式）：只写 ``red_laser_nm`` + 重建选项，
            随后调 ``on_sim_camera_setting_changed``——它在入口读旧 selected、经 sync 从 combo 读新
            selected、比较 old≠new 触发 stop+刷新+重选 RO 安全序列（含 stop 失败硬互锁）。
        """
        if getattr(self, "_loading_configure_settings", False):
            return
        red_combo = getattr(self.ui, "cmb_main_red_laser", None)
        if red_combo is None:
            return
        new_red = red_combo.currentData()
        if new_red is None:
            return
        new_red = int(new_red)
        old_red = int(getattr(self.sim_app_config, "red_laser_nm", 638))
        if new_red == old_red:
            return
        alignment_blocked = MainWindow._block_during_sim_alignment(self)
        if alignment_blocked or self._sim_runtime_busy():
            if not alignment_blocked:
                qw.QMessageBox.information(
                    self,
                    "Red laser",
                    "SIM 采集 / Z-Scan / DAQ 测试 / 设备连接进行中，暂不能切换红光波长。请稍后再试。",
                )
            red_combo.blockSignals(True)
            idx = red_combo.findData(old_red)
            if idx >= 0:
                red_combo.setCurrentIndex(idx)
            red_combo.blockSignals(False)
            return
        self.sim_app_config.red_laser_nm = new_red
        self._apply_sim_red_laser_options(new_red)
        self.on_sim_camera_setting_changed()

    def on_sim_camera_setting_changed(self):
        if (getattr(self, "_loading_configure_settings", False)
                or getattr(self, "_cam_connect_thread", None) is not None
                or getattr(self, "_sim_camera_disconnecting", False)
                or getattr(self, "_sim_stage_position_closing", False)
                or MainWindow._manual_capture_owns_hardware(self)):
            return
        # 必须在 sync 之前先记旧波长：sync 后只能读到新值，无法区分"仅改 ROI/曝光"与"换波长"。
        cfg = getattr(self, "sim_app_config", None)
        old_wavelength = int(getattr(cfg, "selected_laser_nm", 488)) if cfg is not None else 488
        if MainWindow._sim_alignment_engaged(self):
            combo = getattr(self.ui, "cmb_sCMOS_laser", None)
            if combo is not None and combo.currentData() != old_wavelength:
                was_blocked = combo.blockSignals(True)
                combo.setCurrentIndex(combo.findData(old_wavelength))
                combo.blockSignals(was_blocked)
                MainWindow._block_during_sim_alignment(self)
                return
        self.sync_sim_camera_config_from_ui(save_to_disk=False)
        refresh_save_preview = getattr(self, "_refresh_sim_save_path_preview", None)
        if callable(refresh_save_preview):
            refresh_save_preview()
        new_wavelength = int(getattr(cfg, "selected_laser_nm", old_wavelength)) if cfg is not None else old_wavelength
        wavelength_changed = new_wavelength != old_wavelength

        stop_failed = False
        if wavelength_changed:
            # 换波长 = 换激光线，必须先关找样品激光；再按新波长重过滤 immediate 下拉。
            stop_immediate = getattr(self, "stop_immediate_live_mode", None)
            if callable(stop_immediate):
                stop_immediate()
            # stop 失败硬互锁：关光失败（DAQ 拉低失败、状态仍 active/pending）时绝不切 SLM RO——
            # 否则可能在激光线未拉低的情况下切换 RO（set_line 整 port 与未拉低激光线冲突）。
            active_or_pending = getattr(self, "_immediate_live_active_or_pending", None)
            if callable(active_or_pending) and active_or_pending():
                stop_failed = True
                print("找样品激光未能关闭（DAQ 拉低失败），跳过 SLM RO 切换并保留当前 RO，请检查 DAQ。")
            refresh_dropdown = getattr(self, "refresh_immediate_ro_dropdown", None)
            if callable(refresh_dropdown):
                refresh_dropdown()
            # DAQ Test 下拉跟随采集波长（仅切波长时强制；须在 sim_camera_connected 早退前执行）。
            self._select_daq_test_target_for_wavelength()

        # immediate-live 期间仅改 ROI/曝光：保住 immediate RO，绝不重选正式 RO（否则画面又黑）。
        immediate_live = bool(getattr(self, "sim_immediate_live_active", False)) and not wavelength_changed

        if getattr(self, "sim_slm_connected", False) and not immediate_live and not stop_failed:
            try:
                self.select_current_sim_running_order(save_to_disk=False)
            except Exception as e:
                print(f"SIM SLM running order refresh failed: {str(e)}")
                self.sim_app_config.selected_running_order = ""
                self.refresh_sim_settings_summary()
        if not self.sim_camera_connected:
            return
        live_requested = bool(getattr(self, "sim_preview_requested", False) or self.sim_preview_active)
        if live_requested:
            if immediate_live:
                # planned restart：保住激光，restart 不当作异常停止；等新 preview_started 重新
                # confirm（reconfirm pending + 看门狗，迟迟不回则关激光）。
                self.sim_preview_planned_restart = True
                begin_pending = getattr(self, "_begin_immediate_pending", None)
                if callable(begin_pending):
                    active_index = getattr(self, "sim_immediate_active_ro_index", None)
                    begin_pending("reconfirm", active_index if active_index is not None else -1, new_wavelength)
            self.sim_preview_restart_timer.start(150)
            return
        try:
            MainWindow.apply_connected_sim_camera_config(self)
        except Exception as e:
            print(f"SIM camera config refresh failed: {str(e)}")
            qw.QMessageBox.warning(self, "SIM Camera", str(e))

    def on_sim_camera_size_activated(self, *_):
        presets = MainWindow.current_sim_camera_size_presets(self)
        sensor_size = MainWindow.current_sim_camera_sensor_size(self)
        step_px = MainWindow.current_sim_camera_roi_step_px(self)
        roi_width, roi_height = size_from_sim_camera_label(
            self.ui.cmb_sCMOS_imageSize.currentText(),
            presets=presets,
        )
        roi_x, roi_y = centered_sim_camera_roi_origin(
            roi_width,
            roi_height,
            sensor_size=sensor_size,
            step_px=step_px,
            presets=presets,
        )
        roi_width, roi_height, roi_x, roi_y = normalize_sim_camera_roi(
            roi_width,
            roi_height,
            roi_x,
            roi_y,
            sensor_size=sensor_size,
            step_px=step_px,
            presets=presets,
        )
        camera = self.sim_app_config.camera
        if (
            roi_width == int(camera.roi_width)
            and roi_height == int(camera.roi_height)
            and roi_x == int(camera.roi_x)
            and roi_y == int(camera.roi_y)
        ):
            return
        camera.roi_width = roi_width
        camera.roi_height = roi_height
        camera.roi_x = roi_x
        camera.roi_y = roi_y
        self.sync_sim_camera_roi_position_controls()
        self.on_sim_camera_setting_changed()

    def ensure_sim_runtime(self):
        if getattr(self, "_sim_stage_position_closing", False):
            return False
        backend = self.sim_app_config.backend
        signature = (
            backend.fusion_bt_sdk_path,
            backend.slm_sdk_path,
            backend.simulation_mode,
        )
        if self.sim_acquisition_controller is not None and signature == self.sim_runtime_backend_signature:
            self.sim_acquisition_controller.red_laser_nm = int(
                getattr(self.sim_app_config, "red_laser_nm", 638)
            )
            self.sim_acquisition_controller.z_scan_config = self.sim_app_config.z_scan
            self.sim_acquisition_controller.reconstruction_config = self.sim_app_config.reconstruction
            self.connect_sim_reconstruction_worker_to_controller()
            if getattr(self, "_sim_runtime_rebuild_pending", False):
                self._sim_runtime_rebuild_pending = False
                timer = getattr(self, "sim_stage_position_timer", None)
                if timer is not None:
                    timer.start()
            return
        if MainWindow._sim_alignment_engaged(self):
            return False
        # Cancel motion before draining: the position worker may itself be
        # waiting for the active acquisition session's lifecycle lock.
        if (
            getattr(self, "_sim_stage_position_thread", None) is not None
            or MainWindow._single_capture_camera_busy(self)
            or getattr(self, "_cam_connect_thread", None) is not None
            or getattr(self, "_slm_connect_thread", None) is not None
            or getattr(self, "_sim_device_refresh_thread", None) is not None
            or getattr(self, "_sim_camera_apply_thread", None) is not None
            or getattr(self, "_sim_hardware_command_thread", None) is not None
            or getattr(self, "_main_daq_refresh_thread", None) is not None
            or getattr(self, "_daq_test_thread", None) is not None
            or getattr(self, "_zscan_move_thread", None) is not None
            or MainWindow._sim_stage_position_busy(self)
        ):
            if not getattr(self, "_sim_runtime_rebuild_pending", False):
                stop_event = getattr(self, "_zscan_move_stop_event", None)
                if stop_event is not None:
                    stop_event.set()
                controller = getattr(self, "sim_acquisition_controller", None)
                if controller is not None and bool(getattr(controller, "is_busy", False)):
                    controller.stop()
            self._sim_runtime_rebuild_pending = True
            timer = getattr(self, "sim_stage_position_timer", None)
            if timer is not None:
                timer.stop()
            MainWindow._schedule_sim_runtime_rebuild(self)
            return False
        self._sim_runtime_rebuild_pending = False
        self._sim_stage_position_generation = getattr(self, "_sim_stage_position_generation", 0) + 1
        self._sim_cached_z_um = None
        self._sim_stage_position_retry_at = 0.0
        MainWindow._set_sim_stage_position_display(self, "-- um")
        # 重建 controller 前先关旧 controller 的找样品激光，并清陈旧 immediate 缓存/确认态
        # （新 controller 的 daq/slm/scan 缓存都是空的）。
        stop_immediate = getattr(self, "stop_immediate_live_mode", None)
        if callable(stop_immediate):
            stop_immediate()
        self.sim_preview_started_confirmed = False
        self.sim_immediate_ro_items = []
        reset_dropdown = getattr(self, "_reset_immediate_ro_dropdown", None)
        if callable(reset_dropdown):
            reset_dropdown()
        preview_poll_timer = getattr(self, "sim_preview_poll_timer", None)
        if preview_poll_timer is not None:
            preview_poll_timer.stop()
        self.sim_last_preview_sequence = -1
        if self.sim_preview_controller is not None:
            MainWindow._cancel_sim_live_request(self)
            MainWindow._hide_sim_live_view(self)
            if not MainWindow._request_owner_shutdown(self.sim_preview_controller):
                self._sim_runtime_rebuild_pending = True
                timer = getattr(self, "sim_stage_position_timer", None)
                if timer is not None:
                    timer.stop()
                QTimer.singleShot(50, self.ensure_sim_runtime)
                return False
            self.sim_preview_controller = None
        if self.sim_acquisition_controller is not None:
            if not MainWindow._request_owner_shutdown(self.sim_acquisition_controller):
                self._sim_runtime_rebuild_pending = True
                timer = getattr(self, "sim_stage_position_timer", None)
                if timer is not None:
                    timer.stop()
                QTimer.singleShot(50, self.ensure_sim_runtime)
                return False
            self.sim_acquisition_controller = None
        self.sim_slm_connected = False
        self.sim_available_slms = []
        self.sim_app_config.selected_running_order = ""
        self.sim_acquisition_controller = SimAcquisitionController(
            backend=backend,
            parent=self,
            red_laser_nm=int(getattr(self.sim_app_config, "red_laser_nm", 638)),
        )
        self.sim_acquisition_controller.z_scan_config = self.sim_app_config.z_scan
        self.sim_acquisition_controller.reconstruction_config = self.sim_app_config.reconstruction
        self.sim_acquisition_controller.signal_status_changed.connect(self.slot_handle_sim_acquisition_status)
        shutdown_signal = getattr(self.sim_acquisition_controller, "signal_shutdown_finished", None)
        if shutdown_signal is not None and hasattr(shutdown_signal, "connect"):
            shutdown_signal.connect(self._on_sim_controller_shutdown_finished)
        self.sim_acquisition_controller.signal_z_scan_progress.connect(self.slot_handle_sim_z_scan_progress)
        self.sim_acquisition_controller.signal_z_scan_complete.connect(self.slot_handle_sim_z_scan_complete)
        if hasattr(self.sim_acquisition_controller, "signal_z_stack_progress"):
            self.sim_acquisition_controller.signal_z_stack_progress.connect(
                self.slot_handle_sim_z_stack_progress
            )
        if hasattr(self.sim_acquisition_controller, "signal_z_stack_result_ready"):
            self.sim_acquisition_controller.signal_z_stack_result_ready.connect(
                self.slot_handle_sim_z_stack_result
            )
        if hasattr(self.sim_acquisition_controller, "signal_widefield_result_ready"):
            self.sim_acquisition_controller.signal_widefield_result_ready.connect(
                self.slot_handle_widefield_result
            )
        self.sim_acquisition_controller.signal_acquisition_summary_ready.connect(self.slot_handle_sim_acquisition_ready)
        self.connect_sim_reconstruction_worker_to_controller()
        self.sim_acquisition_controller.signal_acquisition_failed.connect(self.slot_handle_sim_acquisition_failed)
        self.sim_acquisition_controller.signal_acquisition_cancelled.connect(self.slot_handle_sim_acquisition_cancelled)
        self.sim_camera_adapter = self.sim_acquisition_controller.camera_adapter
        self.sim_preview_controller = SimPreviewController(self.sim_camera_adapter, self)
        self.sim_preview_controller.signal_error.connect(self.slot_handle_sim_preview_error)
        self.sim_preview_controller.signal_status_changed.connect(self.slot_handle_sim_preview_status)
        single_capture_signal = getattr(self.sim_preview_controller, "signal_single_capture_finished", None)
        if single_capture_signal is not None:
            single_capture_signal.connect(self._on_single_capture_finished)
        shutdown_signal = getattr(self.sim_preview_controller, "signal_shutdown_finished", None)
        if shutdown_signal is not None and hasattr(shutdown_signal, "connect"):
            shutdown_signal.connect(self._on_sim_preview_shutdown_finished)
        self.sim_runtime_backend_signature = signature
        self.sim_preview_backend_signature = signature
        if hasattr(self, "sim_stage_position_timer") and not self.sim_stage_position_timer.isActive():
            self.sim_stage_position_timer.start()

    def detect_real_sim_hardware(self, probe_camera=True):
        backend = self.sim_app_config.backend
        camera_devices = []
        slm_devices = []
        daq_devices = []

        if probe_camera:
            try:
                camera_devices = create_camera_adapter_for_backend(backend).list_devices()
            except Exception as e:
                print(f"SIM real camera probe failed: {str(e)}")

        try:
            if MainWindow._sim_runtime_ready(self):
                if getattr(self, "sim_slm_connected", False):
                    slm_devices = [dict(self.sim_acquisition_controller.slm_connection_info())]
                else:
                    slm_devices = self.sim_acquisition_controller.refresh_available_slm_devices()
        except Exception as e:
            print(f"SIM real SLM probe failed: {str(e)}")

        try:
            daq_devices = create_daq_adapter_for_backend(backend).list_devices(default_device=self.sim_app_config.daq.device_name)
        except Exception as e:
            print(f"SIM real DAQ probe failed: {str(e)}")

        return camera_devices, slm_devices, daq_devices

    def prefer_real_sim_hardware(self, save_to_disk=True, probe_camera=True):
        camera_devices, slm_devices, daq_devices = self.detect_real_sim_hardware(
            probe_camera=probe_camera,
        )
        updated_config = apply_real_hardware_preference(
            self.sim_app_config,
            camera_devices=camera_devices,
            slm_devices=slm_devices,
            daq_devices=daq_devices,
        )
        if app_config_to_dict(updated_config) != app_config_to_dict(self.sim_app_config):
            self.sim_app_config = updated_config
            if save_to_disk:
                save_app_config(self.sim_app_config, self.sim_app_config.config_path)
        else:
            self.sim_app_config = updated_config
        return camera_devices, slm_devices, daq_devices

    def ensure_sim_preview_controller(self):
        return self.ensure_sim_runtime()

    def set_sim_camera_controls_enabled(self, enabled):
        self.ui.spb_sCMOS_exposureTime.setEnabled(enabled)
        if hasattr(self.ui, "cmb_sCMOS_bitDepth"):
            self.ui.cmb_sCMOS_bitDepth.setEnabled(enabled)
        self.ui.cmb_sCMOS_imageSize.setEnabled(enabled)
        self.sync_sim_camera_roi_position_controls(controls_enabled=enabled)

    def setup_sim_runtime_status_widgets(self):
        runtime_devices = ("camera", "slm", "daq", "reconstruction")
        # Runtime status widgets are optional; Save Path replaces the old runtime panel.
        existing_leds = {
            "camera": getattr(self.ui, "led_simRuntimeCamera", None),
            "slm": getattr(self.ui, "led_simRuntimeSlm", None),
            "daq": getattr(self.ui, "led_simRuntimeDaq", None),
            "reconstruction": getattr(self.ui, "led_simRuntimeReconstruction", None),
        }
        existing_labels = {
            "camera": getattr(self.ui, "lbl_simRuntimeCameraStatus", None),
            "slm": getattr(self.ui, "lbl_simRuntimeSlmStatus", None),
            "daq": getattr(self.ui, "lbl_simRuntimeDaqStatus", None),
            "reconstruction": getattr(self.ui, "lbl_simRuntimeReconstructionStatus", None),
        }
        self.sim_runtime_leds = {k: v for k, v in existing_leds.items() if v is not None}
        self.sim_runtime_status_labels = {k: v for k, v in existing_labels.items() if v is not None}
        for device in runtime_devices:
            if existing_leds.get(device) is not None:
                self.set_sim_runtime_led_state(existing_leds[device], "gray")
            if existing_labels.get(device) is not None:
                existing_labels[device].setText("Not initialized")

    def setup_sim_save_path_module(self):
        group = getattr(self.ui, "grp_savePath", None)
        if group is None or getattr(self, "_sim_save_path_module_wired", False):
            return
        grid = getattr(self.ui, "gridLayout_savePath", None)
        if grid is not None:
            grid.setColumnStretch(0, 0)
            grid.setColumnStretch(1, 1)
            grid.setColumnStretch(2, 0)
        suffix_edit = getattr(self.ui, "edit_main_savePath_prefix", None)
        if suffix_edit is not None:
            suffix_edit.setValidator(QRegExpValidator(QRegExp("[A-Za-z0-9_.-]*"), suffix_edit))
        preview_label = getattr(self.ui, "lbl_main_savePath_preview", None)
        if preview_label is not None:
            preview_label.installEventFilter(self)
        objective_combo = self.ui.cmb_main_savePath_objective
        for objective_id, objective in SIM_OBJECTIVES.items():
            objective_combo.addItem(objective.label, objective_id)
        objective_combo.setCurrentIndex(objective_combo.findData(MainWindow._current_sim_objective_id(self)))
        objective_combo.currentIndexChanged.connect(self._on_sim_objective_changed)
        self._set_sim_save_path_controls(
            folder=str(SIM_RAW_STACK_DEFAULT_FOLDER),
            suffix=SIM_RAW_STACK_DEFAULT_SUFFIX,
            start_number=1,
            next_number=getattr(self, "sim_save_next_number", 1),
        )
        browse = getattr(self.ui, "btn_main_savePath_browse", None)
        if browse is not None:
            browse.clicked.connect(self._browse_main_save_path_folder)
        if suffix_edit is not None:
            suffix_edit.textChanged.connect(self._refresh_sim_save_path_preview)
            suffix_edit.editingFinished.connect(self._normalize_main_save_path_suffix)
        start_spin = getattr(self.ui, "spb_main_savePath_startNumber", None)
        if start_spin is not None:
            start_spin.valueChanged.connect(self._on_main_save_path_start_number_changed)
        self._sim_save_path_module_wired = True

    def _current_sim_objective_id(self):
        recon = getattr(getattr(self, "sim_app_config", None), "reconstruction", None)
        return getattr(recon, "objective_id", DEFAULT_SIM_OBJECTIVE_ID)

    def _on_sim_objective_changed(self, index):
        objective_id = self.ui.cmb_main_savePath_objective.itemData(index)
        if objective_id in SIM_OBJECTIVES:
            self.sim_app_config.reconstruction.objective_id = objective_id
            MainWindow._refresh_sim_illumination_na(self)
            self._refresh_sim_save_path_preview()

    def _coerce_sim_save_start_number(self, value):
        try:
            number = int(value)
        except (TypeError, ValueError):
            number = 1
        return max(1, min(99999, number))

    def _coerce_sim_save_next_number(self, value, default=1):
        try:
            number = int(value)
        except (TypeError, ValueError):
            number = int(default)
        return max(1, number)

    def _normal_sim_save_folder(self, folder_text):
        text = str(folder_text or "").strip()
        folder = Path(text) if text else SIM_RAW_STACK_DEFAULT_FOLDER
        if not folder.is_absolute():
            folder = PROJECT_ROOT / folder
        return str(folder)

    def _sanitize_sim_save_suffix(self, suffix_text):
        raw = str(suffix_text or "").strip()
        if not raw:
            return ""
        token = _safe_filename_token(raw)
        while ".." in token:
            token = token.replace("..", ".")
        return token.strip("._-")

    def _sim_save_filename_for_number(
        self,
        number,
        suffix=None,
        wavelength_nm=None,
        illumination_na=None,
        running_order_name=None,
        z_scan_enabled=None,
        z_scan_step_nm=None,
        exposure_us=None,
        roi_width=None,
        roi_height=None,
        capture_mode="sim9",
        prefix=None,
        mask_radius_mm=None,
        objective_id=None,
    ):
        # ``prefix`` remains an internal call-site alias for older settings/tests;
        # its value is now appended as the user suffix.
        if suffix is None:
            suffix = prefix
        suffix_edit = getattr(self.ui, "edit_main_savePath_prefix", None)
        current_suffix = suffix if suffix is not None else (suffix_edit.text() if suffix_edit is not None else "")
        safe_suffix = self._sanitize_sim_save_suffix(current_suffix)

        config = getattr(self, "sim_app_config", None)
        if objective_id is None:
            objective_id = MainWindow._current_sim_objective_id(self)
        objective = SIM_OBJECTIVES[objective_id]
        camera = getattr(config, "camera", None)
        z_scan_config = getattr(config, "z_scan", None)
        if wavelength_nm is None:
            wavelength_nm = getattr(config, "selected_laser_nm", None)
        if capture_mode in {"sim9", "zfocus"} and illumination_na is None:
            if running_order_name is not None:
                illumination_na = illumination_na_from_running_order_name(running_order_name, objective_id)
            else:
                if mask_radius_mm is None:
                    mask_radius_mm = MainWindow._current_sim_mask_radius(self)
                if mask_radius_mm is not None:
                    illumination_na = illumination_na_from_radius(mask_radius_mm, objective_id)
        if exposure_us is None:
            exposure_us = getattr(camera, "exposure_us", None)
        if roi_width is None:
            roi_width = getattr(camera, "roi_width", None)
        if roi_height is None:
            roi_height = getattr(camera, "roi_height", None)

        try:
            wavelength_value = int(wavelength_nm)
        except (TypeError, ValueError):
            wavelength_value = 0
        wavelength_token = str(wavelength_value) if wavelength_value > 0 else "NA"

        try:
            illumination_na_value = float(illumination_na)
        except (TypeError, ValueError):
            illumination_na_value = 0.0
        illumination_na_token = (
            f"{illumination_na_value:.2f}"
            if math.isfinite(illumination_na_value) and illumination_na_value > 0
            else "NA"
        )

        if capture_mode == "single":
            z_scan_enabled = False
        elif z_scan_enabled is None:
            z_scan_enabled = bool(getattr(z_scan_config, "enabled", False))
        if z_scan_enabled and z_scan_step_nm is None:
            try:
                z_scan_step_nm = int(round(float(z_scan_config.step_um) * 1000.0))
            except (AttributeError, TypeError, ValueError, OverflowError):
                z_scan_step_nm = None

        try:
            exposure_value_us = int(exposure_us)
        except (TypeError, ValueError):
            exposure_value_us = 0
        exposure_token = f"{exposure_value_us / 1000:g}ms" if exposure_value_us > 0 else "NAms"

        try:
            width_value = int(roi_width)
            height_value = int(roi_height)
        except (TypeError, ValueError):
            width_value = height_value = 0
        if width_value > 0 and height_value > 0:
            roi_token = str(width_value) if width_value == height_value else f"{width_value}x{height_value}"
        else:
            roi_token = "NA"

        sequence_token = self._coerce_sim_save_next_number(number)
        filename_tokens = [str(sequence_token), wavelength_token]
        if capture_mode == "sim9":
            filename_tokens.extend(("2D-SIM", illumination_na_token))
        elif capture_mode == "widefield":
            filename_tokens.append("WF")
        elif capture_mode == "zfocus":
            # The autofocus TIFF and its CSV share a separate diagnostic stem.
            filename_tokens.extend((illumination_na_token, objective.filename_token))
        if z_scan_enabled:
            try:
                step_nm = int(round(float(z_scan_step_nm)))
            except (TypeError, ValueError, OverflowError):
                step_nm = 0
            step_token = f"({step_nm}nm)" if step_nm > 0 else "(NA)"
            filename_tokens.append(step_token if capture_mode == "zfocus" else f"zstack{step_token}")
        filename_tokens.extend((exposure_token, roi_token))
        filename_tokens.append("zfocus" if capture_mode == "zfocus" else objective.filename_token)
        if safe_suffix:
            filename_tokens.append(safe_suffix)
        return "_".join(filename_tokens) + ".tif"

    def _sim_z_scan_series_output_paths(self, save_spec, *, kind, app_config=None):
        """Build deterministic Z-stack/focus artifact paths from one reserved number."""
        if kind not in {"zstack", "zfocus"}:
            raise ValueError(f"Unsupported Z-Scan series kind: {kind!r}")
        config = app_config if app_config is not None else self.sim_app_config
        z_scan = config.z_scan
        z_scan_enabled = bool(save_spec.get("z_scan_enabled", getattr(z_scan, "enabled", False)))
        step_nm = save_spec.get("z_scan_step_nm")
        if z_scan_enabled and step_nm is None:
            step_nm = int(round(float(z_scan.step_um) * 1000.0))
        exposure_us = (
            int(z_scan.actual_exposure_us)
            if kind == "zfocus"
            else int(config.camera.exposure_us)
        )
        running_order_name = str(getattr(config, "selected_running_order", "") or "")
        radius = save_spec.get("mask_radius_mm")
        filename = self._sim_save_filename_for_number(
            save_spec.get("number", 1),
            suffix=save_spec.get("suffix", save_spec.get("prefix")),
            wavelength_nm=int(config.selected_laser_nm),
            running_order_name=running_order_name if radius is None else None,
            mask_radius_mm=radius,
            objective_id=save_spec.get("objective_id", config.reconstruction.objective_id),
            z_scan_enabled=z_scan_enabled,
            z_scan_step_nm=step_nm,
            exposure_us=exposure_us,
            roi_width=int(config.camera.roi_width),
            roi_height=int(config.camera.roi_height),
            capture_mode="zfocus" if kind == "zfocus" else "sim9",
        )
        folder = Path(self._normal_sim_save_folder(save_spec.get("folder")))
        tiff_path = folder / filename
        if kind == "zstack":
            return tiff_path, None
        csv_path = tiff_path.with_name(f"{tiff_path.stem}.sml.csv")
        return tiff_path, csv_path

    def _current_sim_raw_save_path(self):
        folder_edit = getattr(self.ui, "edit_main_savePath_folder", None)
        folder = self._normal_sim_save_folder(folder_edit.text() if folder_edit is not None else "")
        filename = self._sim_save_filename_for_number(getattr(self, "sim_save_next_number", 1))
        if Path(filename).name != filename:
            raise ValueError(f"Invalid SIM raw stack filename: {filename}")
        return Path(folder) / filename

    def _sim_raw_output_path_for_spec(self, save_spec, app_config):
        """Reserve the final SIM9 filename before any Z-enabled hardware work."""
        running_order_name = str(getattr(app_config, "selected_running_order", "") or "")
        radius = save_spec.get("mask_radius_mm")
        filename = self._sim_save_filename_for_number(
            save_spec.get("number", 1),
            suffix=save_spec.get("suffix", save_spec.get("prefix")),
            wavelength_nm=int(app_config.selected_laser_nm),
            running_order_name=running_order_name if radius is None else None,
            mask_radius_mm=radius,
            objective_id=save_spec.get("objective_id", app_config.reconstruction.objective_id),
            z_scan_enabled=bool(save_spec.get("z_scan_enabled", getattr(app_config.z_scan, "enabled", False))),
            z_scan_step_nm=save_spec.get("z_scan_step_nm"),
            exposure_us=int(app_config.camera.exposure_us),
            roi_width=int(app_config.camera.roi_width),
            roi_height=int(app_config.camera.roi_height),
        )
        return Path(self._normal_sim_save_folder(save_spec.get("folder"))) / filename

    def _set_sim_save_path_controls(
        self, folder=None, suffix=None, start_number=None, next_number=None, prefix=None,
    ):
        if suffix is None:
            suffix = prefix
        folder_edit = getattr(self.ui, "edit_main_savePath_folder", None)
        suffix_edit = getattr(self.ui, "edit_main_savePath_prefix", None)
        start_spin = getattr(self.ui, "spb_main_savePath_startNumber", None)
        start_value = self._coerce_sim_save_start_number(start_number if start_number is not None else 1)
        next_value = self._coerce_sim_save_next_number(next_number, default=start_value)
        if folder_edit is not None:
            folder_edit.blockSignals(True)
            folder_edit.setText(self._normal_sim_save_folder(folder))
            folder_edit.blockSignals(False)
        if suffix_edit is not None:
            suffix_edit.blockSignals(True)
            suffix_edit.setText(self._sanitize_sim_save_suffix(suffix))
            suffix_edit.blockSignals(False)
        if start_spin is not None:
            start_spin.blockSignals(True)
            start_spin.setValue(start_value)
            start_spin.blockSignals(False)
        self.sim_save_next_number = next_value
        self._refresh_sim_save_path_preview()

    def _apply_loaded_sim_save_path_settings(self, configure_settings):
        start_value = configure_settings.get("sim_save_start_number", 1)
        next_value = configure_settings.get("sim_save_next_number", start_value)
        self._set_sim_save_path_controls(
            folder=configure_settings.get("sim_save_folder", str(SIM_RAW_STACK_DEFAULT_FOLDER)),
            suffix=configure_settings.get(
                "sim_save_suffix",
                configure_settings.get("sim_save_prefix", SIM_RAW_STACK_DEFAULT_SUFFIX),
            ),
            start_number=start_value,
            next_number=next_value,
        )

    def _refresh_sim_save_path_preview(self, *_args):
        label = getattr(self.ui, "lbl_main_savePath_preview", None)
        if label is None or getattr(self, "_sim_save_preview_refreshing", False):
            return
        # Changing the two-line height may synchronously trigger another Resize.
        self._sim_save_preview_refreshing = True
        try:
            metrics = label.fontMetrics()
            height = 2 * max(metrics.height(), metrics.lineSpacing()) + 2 * label.margin()
            if label.minimumHeight() != height or label.maximumHeight() != height:
                label.setFixedHeight(height)
            filename = self._sim_save_filename_for_number(getattr(self, "sim_save_next_number", 1))
            text = _two_line_save_preview_text(
                f"Next: {filename}", label.font(),
                label.contentsRect().width() - 2 * label.margin(), label,
            )
            if label.text() != text:
                label.setText(text)
            try:
                label.setToolTip(str(self._current_sim_raw_save_path()))
            except Exception:
                label.setToolTip("")
        finally:
            self._sim_save_preview_refreshing = False

    def _normalize_main_save_path_suffix(self):
        edit = getattr(self.ui, "edit_main_savePath_prefix", None)
        if edit is None:
            return
        normalized = self._sanitize_sim_save_suffix(edit.text())
        if edit.text() != normalized:
            edit.setText(normalized)
        self._refresh_sim_save_path_preview()

    def _on_main_save_path_start_number_changed(self, value):
        if getattr(self, "_loading_configure_settings", False):
            return
        self.sim_save_next_number = self._coerce_sim_save_start_number(value)
        self._refresh_sim_save_path_preview()

    def _browse_main_save_path_folder(self):
        edit = getattr(self.ui, "edit_main_savePath_folder", None)
        current = edit.text().strip() if edit is not None else ""
        start_dir = current if current else str(SIM_RAW_STACK_DEFAULT_FOLDER)
        path = qw.QFileDialog.getExistingDirectory(self, "Select SIM9 Stack Save Folder", start_dir)
        if path and edit is not None:
            edit.setText(self._normal_sim_save_folder(path))
            self._refresh_sim_save_path_preview()

    def _reserve_next_sim_save_spec(self, z_scan_config=None, mask_radius_mm=None, objective_id=None):
        """Atomically consume one GUI save number for raw or Z-Scan artifacts."""
        folder_edit = getattr(self.ui, "edit_main_savePath_folder", None)
        suffix_edit = getattr(self.ui, "edit_main_savePath_prefix", None)
        number = self._coerce_sim_save_next_number(getattr(self, "sim_save_next_number", 1))
        if z_scan_config is None:
            z_scan_config = getattr(getattr(self, "sim_app_config", None), "z_scan", None)
        z_scan_enabled = bool(getattr(z_scan_config, "enabled", False))
        try:
            z_scan_step_nm = (
                int(round(float(z_scan_config.step_um) * 1000.0))
                if z_scan_enabled
                else None
            )
        except (AttributeError, TypeError, ValueError, OverflowError):
            z_scan_step_nm = None
        save_spec = {
            "folder": self._normal_sim_save_folder(folder_edit.text() if folder_edit is not None else ""),
            "suffix": self._sanitize_sim_save_suffix(suffix_edit.text() if suffix_edit is not None else ""),
            "number": number,
            "objective_id": (
                objective_id if objective_id is not None else MainWindow._current_sim_objective_id(self)
            ),
            "z_scan_enabled": z_scan_enabled,
            "z_scan_step_nm": z_scan_step_nm,
            "mask_radius_mm": (
                mask_radius_mm if mask_radius_mm is not None else MainWindow._current_sim_mask_radius(self)
            ),
        }
        self.sim_save_next_number = number + 1
        self._refresh_sim_save_path_preview()
        try:
            self.save_current_settings_to_default()
        except Exception as exc:
            print(f"SIM raw save numbering persistence failed: {exc}")
        return save_spec

    def _assign_sim_raw_save_spec_to_task(self, task_id, save_spec):
        task_id = str(task_id or "")
        if not task_id:
            return
        pending_specs = getattr(self, "_sim_raw_pending_save_specs", None)
        if pending_specs is None:
            pending_specs = {}
            self._sim_raw_pending_save_specs = pending_specs
        pending_specs[task_id] = dict(save_spec)

    def _reserve_sim_raw_save_path_for_task(self, task_id, z_scan_config=None):
        task_id = str(task_id or "")
        if not task_id:
            return None
        save_spec = self._reserve_next_sim_save_spec(z_scan_config=z_scan_config)
        self._assign_sim_raw_save_spec_to_task(task_id, save_spec)
        return save_spec

    def _clear_sim_raw_pending_save_path(self, task_id):
        try:
            pending_specs = getattr(self, "_sim_raw_pending_save_specs", None)
        except RuntimeError:
            return
        if hasattr(pending_specs, "pop"):
            pending_specs.pop(str(task_id or ""), None)

    def setup_sim_z_position_widgets(self):
        """Z-Scan 页的静态位置标签由 poll_sim_stage_position 更新。"""
        return

    def start_sim_stage_position_polling(self):
        """Enable read-only stage monitoring after a successful camera connection."""
        if getattr(self, "_sim_stage_position_closing", False):
            return
        self._sim_stage_position_enabled = True
        self._sim_stage_position_retry_at = 0.0
        timer = getattr(self, "sim_stage_position_timer", None)
        if timer is not None:
            timer.start()
        MainWindow.poll_sim_stage_position(self, force=True)

    def _sim_stage_position_busy(self):
        controller = getattr(self, "sim_acquisition_controller", None)
        stage = getattr(controller, "stage_adapter", None)
        return (
            getattr(self, "sim_acquisition_in_progress", False)
            or getattr(self, "_zscan_move_in_progress", False)
            or bool(getattr(controller, "is_busy", False))
            or MainWindow._widefield_cleanup_pending(self)
            or bool(getattr(stage, "position_session_active", False))
        )

    def poll_sim_stage_position(self, force=False):
        label = getattr(self.ui, "lbl_z_position_value", None)
        if label is None or getattr(self, "_sim_stage_position_closing", False):
            return
        if getattr(self, "_sim_runtime_rebuild_pending", False):
            return
        controller = getattr(self, "sim_acquisition_controller", None)
        stage = getattr(controller, "stage_adapter", None)
        # A forced refresh must also yield to the active position reader. In
        # particular, focus completion precedes the final best-plane SIM9.
        if MainWindow._sim_stage_position_busy(self):
            MainWindow._update_sim_cached_stage_position(
                self, getattr(stage, "latest_position_um", None)
            )
            return
        if controller is None:
            MainWindow._set_sim_stage_position_display(self, "-- um")
            return
        # An existing Z-Scan connection may also supply the display before the
        # camera is connected. Startup alone must not open an idle real stage.
        if not (
            getattr(self, "_sim_stage_position_enabled", False)
            or bool(getattr(stage, "is_connected", False))
        ):
            return
        if getattr(self, "_sim_stage_position_thread", None) is not None:
            return
        if time.monotonic() < getattr(self, "_sim_stage_position_retry_at", 0.0):
            return
        generation = getattr(self, "_sim_stage_position_generation", 0)

        def _read_position():
            if not bool(getattr(stage, "is_connected", False)):
                info = controller.connect_stage() or {}
                position = info.get("position_um")
                if position is None:
                    position = controller.get_stage_position_um()
            else:
                position = controller.get_stage_position_um()
            position = float(position)
            if not math.isfinite(position):
                raise ValueError("Z stage returned a non-finite position.")
            return position

        def _current():
            return (
                not getattr(self, "_sim_stage_position_closing", False)
                and not getattr(self, "_sim_runtime_rebuild_pending", False)
                and getattr(self, "sim_acquisition_controller", None) is controller
                and getattr(self, "_sim_stage_position_generation", 0) == generation
            )

        def _success(position):
            if not _current():
                return
            self._sim_stage_position_retry_at = 0.0
            if MainWindow._sim_stage_position_busy(self):
                position = getattr(stage, "latest_position_um", None)
            MainWindow._update_sim_cached_stage_position(self, position)

        def _error(message):
            if not _current():
                return
            if MainWindow._sim_stage_position_busy(self):
                MainWindow._update_sim_cached_stage_position(self, getattr(stage, "latest_position_um", None))
                return
            self._sim_stage_position_retry_at = time.monotonic() + 5.0
            MainWindow._set_sim_stage_position_display(
                self, "-- um", f"物镜 Z 位置读取失败：{message}\n将在 5 秒后自动重试。"
            )
            logger.warning("SIM stage position read failed; retrying in 5 seconds: %s", message)

        thread = QThread()
        worker = _ConnectWorker(_read_position)
        worker.moveToThread(thread)
        self._sim_stage_position_thread = thread
        self._sim_stage_position_worker = worker

        def _finished():
            # thread.finished is delivered only after the SDK call and run()
            # have returned. Keep both strong references until this point.
            # On Windows, dropping the last Python wrapper immediately from a
            # ``finished`` callback can race Qt's native QThread teardown. Keep
            # completed polling threads alive for the lifetime of the window;
            # these are short-lived and never own a hardware resource after
            # ``run`` returns.
            retired = getattr(self, "_sim_stage_position_retired_threads", None)
            if retired is None:
                retired = []
                self._sim_stage_position_retired_threads = retired
            retired_item = (thread, worker)
            if not any(item[0] is thread for item in retired):
                retired.append(retired_item)
            # Polling can create many short-lived QThreads. Keep a small
            # safety window for native wrapper teardown, then release older
            # completed pairs so the diagnostic fix itself cannot grow without
            # bound during a long-running session.
            def _prune_retired_threads():
                current = getattr(self, "_sim_stage_position_retired_threads", [])
                if len(current) <= 8:
                    return
                keep = current[-8:]
                for old_thread, _old_worker in current[:-8]:
                    try:
                        if old_thread.isRunning():
                            keep.insert(0, (old_thread, _old_worker))
                    except RuntimeError:
                        pass
                self._sim_stage_position_retired_threads = keep

            QTimer.singleShot(1000, _prune_retired_threads)
            self._sim_stage_position_thread = None
            self._sim_stage_position_worker = None

        worker.signal_success.connect(_success)
        worker.signal_error.connect(_error)
        worker.signal_finished.connect(thread.quit, Qt.DirectConnection)
        # Keep the Python references until QThread has emitted ``finished``;
        # the worker and thread are owned by the window for the remainder of
        # this short polling operation, avoiding a Windows wrapper teardown
        # race while the runtime is being rebuilt.
        thread.finished.connect(_finished)
        thread.started.connect(worker.run)
        if getattr(self, "_sim_cached_z_um", None) is None:
            MainWindow._set_sim_stage_position_display(self, "-- um", "正在连接并读取物镜 Z 位置…")
        thread.start()

    def _schedule_sim_runtime_rebuild(self):
        if getattr(self, "_sim_runtime_rebuild_retry_scheduled", False):
            return
        self._sim_runtime_rebuild_retry_scheduled = True

        def _resume():
            self._sim_runtime_rebuild_retry_scheduled = False
            if getattr(self, "_sim_stage_position_closing", False):
                self._sim_runtime_pending_actions = []
                return
            if self.ensure_sim_runtime() is False:
                return
            callbacks = getattr(self, "_sim_runtime_pending_actions", [])
            self._sim_runtime_pending_actions = []
            for callback in callbacks:
                QTimer.singleShot(0, callback)

        QTimer.singleShot(50, _resume)

    def _sim_runtime_ready(self, retry=None):
        """Defer a GUI action while a Z read drains before backend replacement."""
        if self.ensure_sim_runtime() is not False:
            return True
        if retry is not None and not getattr(self, "_sim_stage_position_closing", False):
            callbacks = getattr(self, "_sim_runtime_pending_actions", [])
            if retry not in callbacks:
                callbacks.append(retry)
            self._sim_runtime_pending_actions = callbacks
        return False

    def _update_sim_cached_stage_position(self, position_um):
        """Display a worker/adapter snapshot without starting a hardware query."""
        if position_um is None:
            position_um = getattr(self, "_sim_cached_z_um", None)
        try:
            position_um = float(position_um)
        except (TypeError, ValueError):
            return
        if not math.isfinite(position_um):
            return
        self._sim_cached_z_um = position_um
        MainWindow._set_sim_stage_position_display(self, f"{position_um:.2f} um")

    def _set_sim_stage_position_display(self, text, tooltip=""):
        label = getattr(getattr(self, "ui", None), "lbl_z_position_value", None)
        if label is not None:
            label.setText(text)
            label.setToolTip(tooltip)
        window = getattr(self, "sim_preview_window", None)
        if window is not None:
            window.set_stage_position(text, tooltip)

    # ---- Z-Scan 页 ----
    def setup_sim_zscan_module(self):
        """为静态定义的主 GUI Z-Scan 模块填充下拉项并接线。

        CellSorting_ui 在 Z-Scan 页静态定义方向下拉、步进(nm)、Layers、曝光预设下拉、
        是否开启 Z-Scan 开关、返程开关、
        选择焦面开关、测试按钮、状态标签。本方法仅运行时填充带 itemData 的下拉项、
        从配置初始化并接信号。测试按钮始终逐层检查 SDK Z 位置回读，到位即继续，不拍图。
        Enable / Select Focus Plane 仅决定正式采集的三态分派，不改变测试按钮行为。
        """
        group = getattr(self.ui, "grp_zscan", None)
        if group is None:
            return
        if getattr(self, "_zscan_module_wired", False):
            return

        # Z-Scan 后台运行状态（一次性 worker；保留强引用防 GC）。
        self._zscan_move_thread = None
        self._zscan_move_worker = None
        self._zscan_move_stop_event = None
        self._zscan_move_in_progress = False

        # 填充下拉项（带 itemData，无法在 .ui 静态表达）；blockSignals+clear 防重复填充。
        self.ui.cmb_main_zscan_direction.blockSignals(True)
        self.ui.cmb_main_zscan_direction.clear()
        self.ui.cmb_main_zscan_direction.addItem("Up", "positive_z")
        self.ui.cmb_main_zscan_direction.addItem("Down", "negative_z")
        self.ui.cmb_main_zscan_direction.addItem("Center(Up)", "center")
        self.ui.cmb_main_zscan_direction.addItem("Center(Down)", "center_down")
        self.ui.cmb_main_zscan_direction.blockSignals(False)
        self.ui.cmb_main_zscan_exposure.blockSignals(True)
        self.ui.cmb_main_zscan_exposure.clear()
        for preset_ms in Z_SCAN_EXPOSURE_PRESETS_MS:
            self.ui.cmb_main_zscan_exposure.addItem(str(int(preset_ms)), int(preset_ms))
        self.ui.cmb_main_zscan_exposure.blockSignals(False)

        self._init_zscan_module_from_config()
        self.ui.cmb_main_zscan_direction.currentIndexChanged.connect(self.on_main_zscan_direction_changed)
        self.ui.spb_main_zscan_step_nm.valueChanged.connect(self.on_main_zscan_setting_changed)
        self.ui.spb_main_zscan_num_steps.valueChanged.connect(self.on_main_zscan_setting_changed)
        self.ui.cmb_main_zscan_exposure.currentIndexChanged.connect(self.on_main_zscan_setting_changed)
        self.ui.chk_main_zscan_enabled.toggled.connect(self.on_main_zscan_setting_changed)
        self.ui.chk_main_zscan_return.toggled.connect(self.on_main_zscan_setting_changed)
        self.ui.chk_main_zscan_capture.toggled.connect(self.on_main_zscan_setting_changed)
        self.ui.btn_main_zscan_run.clicked.connect(lambda _checked=False: self.on_main_zscan_run_clicked())
        self.signal_zscan_status.connect(self._on_zscan_status)
        # 接线全部完成后才置位，防首次中途失败留半接线态。
        self._zscan_module_wired = True

    def _init_zscan_module_from_config(self):
        """从 ``self.sim_app_config.z_scan`` 填充 Z-Scan 模块控件（blockSignals 防回环）。

        start_um / focus_metric 主 GUI 不暴露；start_um=None 表示以运行时当前 Z 为起点。
        Up/Down 的 UI 显示总层数（``num_steps + 1``）；两种 Center 的 UI 显示焦面
        单侧层数 N（内部 ``num_steps == 2N``，实际采集 ``2N + 1`` 层）。
        """
        if not hasattr(self.ui, "chk_main_zscan_enabled"):
            return
        cfg = self.sim_app_config.z_scan
        widgets = (
            self.ui.cmb_main_zscan_direction,
            self.ui.spb_main_zscan_step_nm,
            self.ui.spb_main_zscan_num_steps,
            self.ui.cmb_main_zscan_exposure,
            self.ui.chk_main_zscan_enabled,
            self.ui.chk_main_zscan_return,
            self.ui.chk_main_zscan_capture,
        )
        previous_signal_states = tuple(widget.blockSignals(True) for widget in widgets)
        try:
            dir_index = self.ui.cmb_main_zscan_direction.findData(str(cfg.direction))
            self.ui.cmb_main_zscan_direction.setCurrentIndex(dir_index if dir_index >= 0 else 0)
            self.ui.spb_main_zscan_step_nm.setValue(float(cfg.step_um) * 1000.0)
            direction = self.ui.cmb_main_zscan_direction.currentData()
            if direction in Z_SCAN_CENTER_DIRECTIONS:
                self.ui.spb_main_zscan_num_steps.setRange(1, 500)
                self.ui.spb_main_zscan_num_steps.setValue(max(1, int(cfg.num_steps) // 2))
            else:
                self.ui.spb_main_zscan_num_steps.setRange(2, 1001)
                self.ui.spb_main_zscan_num_steps.setValue(int(cfg.num_steps) + 1)
            exp_index = self.ui.cmb_main_zscan_exposure.findData(int(cfg.exposure_preset_ms))
            self.ui.cmb_main_zscan_exposure.setCurrentIndex(exp_index if exp_index >= 0 else 0)
            self.ui.chk_main_zscan_enabled.setChecked(bool(cfg.enabled))
            self.ui.chk_main_zscan_return.setChecked(bool(cfg.return_to_initial_z))
            self.ui.chk_main_zscan_capture.setChecked(bool(cfg.select_focus_plane))
        finally:
            for widget, was_blocked in zip(widgets, previous_signal_states):
                widget.blockSignals(was_blocked)

    def _persist_main_zscan_config_from_ui(self):
        """把 Z-Scan 控件统一写回配置，并换算各方向的 Layers 语义。"""
        if not hasattr(self.ui, "chk_main_zscan_enabled"):
            return
        cfg = self.sim_app_config.z_scan
        direction = self.ui.cmb_main_zscan_direction.currentData()
        cfg.direction = str(direction) if direction in Z_SCAN_DIRECTIONS else "positive_z"
        cfg.step_um = float(self.ui.spb_main_zscan_step_nm.value()) / 1000.0
        layers = int(self.ui.spb_main_zscan_num_steps.value())
        cfg.num_steps = 2 * layers if cfg.direction in Z_SCAN_CENTER_DIRECTIONS else layers - 1
        cfg.start_um = None
        exposure = self.ui.cmb_main_zscan_exposure.currentData()
        if exposure is not None:
            cfg.exposure_preset_ms = int(exposure)
        cfg.enabled = bool(self.ui.chk_main_zscan_enabled.isChecked())
        cfg.return_to_initial_z = bool(self.ui.chk_main_zscan_return.isChecked())
        cfg.select_focus_plane = bool(self.ui.chk_main_zscan_capture.isChecked())

    def on_main_zscan_direction_changed(self, *_):
        """切换方向时先更新 Layers 的范围，再按新方向持久化当前有效值。"""
        layers = self.ui.spb_main_zscan_num_steps
        direction = self.ui.cmb_main_zscan_direction.currentData()
        was_blocked = layers.blockSignals(True)
        try:
            if direction in Z_SCAN_CENTER_DIRECTIONS:
                layers.setRange(1, 500)
            else:
                layers.setRange(2, 1001)
        finally:
            layers.blockSignals(was_blocked)
        self.on_main_zscan_setting_changed()

    def on_main_zscan_setting_changed(self, *_):
        """Z-Scan 模块控件改值 → 写回 z_scan 配置 + 落盘 + 同步 controller + 刷新摘要。"""
        if getattr(self, "_loading_configure_settings", False):
            return
        self._persist_main_zscan_config_from_ui()
        try:
            save_app_config(self.sim_app_config, self.sim_app_config.config_path)
        except Exception as exc:
            print(f"SIM z-scan config save failed: {exc}")
        controller = getattr(self, "sim_acquisition_controller", None)
        if controller is not None:
            controller.z_scan_config = self.sim_app_config.z_scan
        refresh_summary = getattr(self, "refresh_sim_settings_summary", None)
        if callable(refresh_summary):
            refresh_summary()
        refresh_save_preview = getattr(self, "_refresh_sim_save_path_preview", None)
        if callable(refresh_save_preview):
            refresh_save_preview()

    def _set_zscan_inputs_enabled(self, enabled):
        """启用/禁用 Z-Scan 输入控件（运行按钮不在内，运行期作取消按钮保持可点）。"""
        for name in (
            "cmb_main_zscan_direction",
            "spb_main_zscan_step_nm",
            "spb_main_zscan_num_steps",
            "cmb_main_zscan_exposure",
            "chk_main_zscan_enabled",
            "chk_main_zscan_return",
            "chk_main_zscan_capture",
        ):
            widget = getattr(self.ui, name, None)
            if widget is not None:
                widget.setEnabled(bool(enabled))

    def _set_zscan_formal_controls_enabled(self, enabled):
        """Interlock every Z-Scan control while a formal acquisition is active."""
        self._set_zscan_inputs_enabled(enabled)
        run_button = getattr(self.ui, "btn_main_zscan_run", None)
        if run_button is not None:
            run_button.setEnabled(bool(enabled))

    def _run_zscan_blocking(
        self, stage_adapter, z_scan_config, stop_event, on_status,
        *, output_dir, task_id, simulation_mode,
    ):
        """Run the stage test and its writer without reading GUI state in a worker."""
        requested_stability = asdict(z_scan_config.stability)
        z_scan_config = copy.deepcopy(z_scan_config)
        effective_position_check = asdict(test_z_position_check_settings())
        writer = ZStabilityTestWriter(
            output_dir,
            {
                "task_id": task_id,
                "z_scan": asdict(z_scan_config),
                "requested_stability": requested_stability,
                "effective_position_check": effective_position_check,
                "simulation_mode": bool(simulation_mode),
                "measurement_source": "simulated Z readback" if simulation_mode else "SDK Z position readback",
                "created_at": datetime.now().astimezone().isoformat(),
            },
        )
        # Failure to create a fresh report directory must block all motion.
        writer.start()
        try:
            result = run_z_scan_stability_test(
                stage_adapter=stage_adapter,
                z_scan_config=z_scan_config,
                stop_event=stop_event,
                on_status=on_status,
                on_record=writer.submit_record,
                check_health=writer.check_health,
                task_id=task_id,
            )
            payload = result.as_dict()
            # Keep formal acquisition settings separate from the fixed test gate.
            payload["requested_stability"] = requested_stability
            payload["effective_position_check"] = effective_position_check
        except Exception as exc:
            # Preflight/validation errors still receive a terminal report.
            payload = {"task_id": task_id, "status": "failed", "error": str(exc)}
        try:
            payload["report"] = writer.finish(payload)
        except Exception as exc:
            payload["report"] = {
                "output_dir": str(output_dir), "save_status": "failed", "error": str(exc),
            }
        return payload

    def _set_zscan_test_interlocks(self, running):
        """Keep other hardware controls idle while the stage test owns Z."""
        names = (
            "btn_main_daq_test", "btn_main_daq_refresh", "cmb_main_daq_test_target",
            "cmb_main_daq_device", "btn_sCMOS_connection", "btn_sCMOS_live",
            "btn_sCMOS_refresh", "cmb_sCMOS_camera", "btn_SLM_connection",
            "btn_SLM_refresh", "cmb_SLM_device", "cmb_SLM_immediateRO",
        )
        if running:
            self._zscan_previous_control_states = {}
            for name in names:
                widget = getattr(self.ui, name, None)
                if widget is not None:
                    self._zscan_previous_control_states[name] = widget.isEnabled()
                    widget.setEnabled(False)
        else:
            for name, enabled in getattr(self, "_zscan_previous_control_states", {}).items():
                widget = getattr(self.ui, name, None)
                if widget is not None:
                    widget.setEnabled(enabled)
            self._zscan_previous_control_states = {}
        update_buttons = getattr(self, "update_sim_camera_action_buttons", None)
        if callable(update_buttons):
            update_buttons()

    def on_main_zscan_run_clicked(self):
        """Test SDK Z readback at every configured plane; a second click cancels."""
        # 1) 取消分支：已有 worker 在跑 → 置位 stop_event 请求取消（已发出的单次移动不可中断）。
        if getattr(self, "_zscan_move_thread", None) is not None:
            stop_event = getattr(self, "_zscan_move_stop_event", None)
            if stop_event is not None:
                stop_event.set()
            self.ui.btn_main_zscan_run.setEnabled(False)
            self.ui.lbl_main_zscan_status.setText("Cancelling Z-Scan...")
            return
        if MainWindow._block_during_sim_alignment(self):
            return
        # Reject before changing any hardware state owned by another worker.
        if any((
            getattr(self, "sim_acquisition_in_progress", False),
            getattr(self, "_zscan_move_in_progress", False),
            getattr(self, "_daq_test_thread", None) is not None,
            getattr(self, "_slm_connect_thread", None) is not None,
            getattr(self, "_cam_connect_thread", None) is not None,
        )):
            qw.QMessageBox.information(self, "Z-Scan", "Another hardware task is running. Please test Z-Scan later.")
            return
        # 3) 关找样品激光（仅移动也不需要激光；与采集前清光一致）。
        stop_immediate = getattr(self, "stop_immediate_live_mode", None)
        if callable(stop_immediate):
            stop_immediate(reset_dropdown=False)
        active_or_pending = getattr(self, "_immediate_live_active_or_pending", None)
        if callable(active_or_pending) and active_or_pending():
            qw.QMessageBox.warning(self, "Z-Scan", "找样品照明未能关闭，已阻止位置测试。请检查 DAQ。")
            return
        self.sim_preview_requested = False
        self.sim_preview_restart_requested = False
        if self.sim_preview_active or self.sim_preview_stop_in_progress:
            if not self.stop_sim_preview(wait=True):
                qw.QMessageBox.warning(self, "Z-Scan", "SIM preview is still stopping. Please try again later.")
                return
        # 4) 就绪 controller / stage。
        if not MainWindow._sim_runtime_ready(self, lambda: MainWindow.on_main_zscan_run_clicked(self)):
            return
        controller = getattr(self, "sim_acquisition_controller", None)
        stage_adapter = getattr(controller, "stage_adapter", None) if controller is not None else None
        if controller is None or stage_adapter is None:
            qw.QMessageBox.warning(self, "Z-Scan", "Z stage is unavailable. Cannot test Z-Scan.")
            return
        # Snapshot only on the GUI thread. Stage connection and range checks
        # belong to the worker; camera, SLM and DAQ are not started by this test.
        self._persist_main_zscan_config_from_ui()
        cfg = copy.deepcopy(self.sim_app_config.z_scan)
        cfg.start_um = None
        task_id = new_task_id()
        output_dir = TEST_CAPTURE_ROOT / "z_stability_tests" / f"{datetime.now():%Y%m%d_%H%M%S_%f}_{task_id}"
        simulation_mode = bool(self.sim_app_config.backend.simulation_mode)
        stop_event = Event()

        def _emit_status(event, payload):
            self.signal_zscan_status.emit(str(event), dict(payload or {}))

        def _fn():
            # 核心阻塞调用抽到 _run_zscan_blocking（无 Qt 依赖，便于单测直接验证分派与入参）。
            return self._run_zscan_blocking(
                stage_adapter, cfg, stop_event, _emit_status,
                output_dir=output_dir, task_id=task_id, simulation_mode=simulation_mode,
            )

        # 8) 进入运行态：按钮变取消、禁用输入、状态提示。
        self._zscan_last_return_failure_message = ""
        self._zscan_move_in_progress = True
        self.ui.btn_main_zscan_run.setText("Cancel")
        self._set_zscan_inputs_enabled(False)
        MainWindow._set_zscan_test_interlocks(self, True)
        self.ui.lbl_main_zscan_status.setText("Z position test starting...")
        self.ui.lbl_main_zscan_status.setToolTip(str(output_dir))

        # 9) 起后台线程（仿 SLM 连接范式；强引用防 GC）。
        thread = QThread()
        worker = _ConnectWorker(_fn)
        worker.moveToThread(thread)
        self._zscan_move_thread = thread
        self._zscan_move_worker = worker
        self._zscan_move_stop_event = stop_event
        worker.signal_success.connect(self._on_zscan_move_success)
        worker.signal_error.connect(self._on_zscan_move_error)
        worker.signal_finished.connect(self._on_zscan_move_finished)
        try:
            worker.signal_finished.connect(thread.quit, Qt.DirectConnection)
        except TypeError:
            # Lightweight test doubles expose the old one-argument connect API.
            worker.signal_finished.connect(thread.quit)
        delete_worker = getattr(worker, "deleteLater", None)
        if callable(delete_worker):
            worker.signal_finished.connect(delete_worker)
        thread.started.connect(worker.run)
        thread.start()

    def _on_zscan_status(self, event, payload):
        """worker 进度事件（已在主线程）：更新 Z-Scan 状态标签。"""
        ui = getattr(self, "ui", None)
        label = getattr(ui, "lbl_main_zscan_status", None)
        if label is None:
            return
        payload = payload or {}
        MainWindow._update_sim_cached_stage_position(self, payload.get("position_um"))
        acquisition_phases = {
            "pre_capture_check": "拍摄前到位检查", "pre_check": "拍摄前到位检查",
            "capture_monitor": "拍摄中位置回读", "capture": "拍摄中位置回读",
            "post_capture_check": "拍摄后到位检查", "post_check": "拍摄后到位检查",
            "position_check_passed": "到位通过", "position_passed": "到位通过",
        }
        if event in acquisition_phases:
            error_nm = payload.get("error_nm")
            error_text = "--" if error_nm is None else f"{float(error_nm):+.1f}"
            plane = payload.get("plane_index")
            position = "Return" if payload.get("capture_kind") == "return" else (
                "" if plane is None else f" {int(plane) + 1}"
            )
            label.setText(f"{acquisition_phases[event]}{position}: {error_text} nm")
        elif event == "z_stability_test_progress":
            phase = {
                "pre_move": "Baseline", "moving": "Move", "command_pending": "Move",
                "delay_before_check": "等待首次检查", "position_check": "到位检查",
                "position_passed": "到位通过", "waiting_for_sdk": "Wait SDK",
            }.get(
                str(payload.get("phase")), "Checking"
            )
            position = "Return" if payload.get("record_kind") == "return" else (
                f"{int(payload.get('step_index', 0))}/{int(payload.get('total_steps', 0))}"
            )
            error_nm = payload.get("error_nm")
            error_text = "--" if error_nm is None else f"{float(error_nm):+.1f}"
            label.setText(
                f"{phase} {position} {error_text} nm; F{int(payload.get('failed_steps', 0))}"
            )
        elif event == "z_scan_stage_positioned":
            try:
                label.setText(
                    f"Moving {int(payload['step_index'])}/{int(payload['total_steps'])}"
                    f"  z={float(payload['z_um']):.2f} um"
                )
            except (KeyError, TypeError, ValueError):
                label.setText("Z-Scan moving...")
        elif event == "z_scan_progress":
            try:
                label.setText(f"Focus capture {int(payload['step_index'])}/{int(payload['total_steps'])}...")
            except (KeyError, TypeError, ValueError):
                label.setText("Z-Scan focusing...")
        elif event == "z_scan_return_starting":
            self._zscan_last_return_failure_message = ""
            label.setText("Returning to initial Z...")
        elif event == "z_scan_returned":
            self._zscan_last_return_failure_message = ""
            try:
                label.setText(f"Returned to initial Z: z={float(payload['final_z_um']):.2f} um")
            except (KeyError, TypeError, ValueError):
                label.setText("Returned to initial Z.")
        elif event == "z_scan_return_failed":
            error = str(payload.get("error", "") or payload.get("message", "")).strip()
            warning = f"Return failed: {error}" if error else "Return failed."
            self._zscan_last_return_failure_message = warning
            label.setText(warning)

    def _on_zscan_move_success(self, result):
        label = getattr(self.ui, "lbl_main_zscan_status", None)
        if label is None:
            return
        if isinstance(result, dict) and "status" in result:
            self._zscan_last_test_result = result
            status = str(result["status"])
            message = (
                f"Z position check {status}: {int(result.get('completed_steps', 0))} layers; "
                f"failed {int(result.get('failed_steps', 0))}."
            )
            if result.get("error"):
                message += f" {result['error']}"
            return_message = _zscan_return_message(result)
            if return_message:
                message += f" {return_message}"
            report = result.get("report", {})
            if report.get("save_status") == "saved":
                message += " Report saved."
            else:
                message += f" Report save failed: {report.get('error', 'not confirmed')}."
            short_status = "saved" if report.get("save_status") == "saved" else "save failed"
            return_outcome = _zscan_return_outcome_payload(result)
            outcome_status = status
            if return_outcome.get("requested") and not return_outcome.get("succeeded"):
                outcome_status = "Return failed" if return_outcome.get("attempted") else "Return not attempted"
            label.setText(
                f"{outcome_status}; {int(result.get('completed_steps', 0))} L, "
                f"{int(result.get('failed_steps', 0))} failed; {short_status}"
            )
            label.setToolTip(f"{message}\n{report.get('output_dir', '')}")
            return
        best_z = getattr(result, "best_z_um", None)
        if best_z is not None:
            message = f"Z-Scan complete: best focus z={float(best_z):.2f} um"
        else:
            positions = getattr(result, "positions_visited", None)
            count = len(positions) if positions is not None else 0
            message = f"Z-Scan complete: moved {count} positions."
        return_message = _zscan_return_message(result)
        if return_message:
            return_message = return_message[:1].lower() + return_message[1:]
            message = f"{message} {return_message}"
        label.setText(message)

    def _on_zscan_move_error(self, message):
        label = getattr(self.ui, "lbl_main_zscan_status", None)
        if label is not None:
            warning = str(getattr(self, "_zscan_last_return_failure_message", "") or "")
            suffix = f" {warning}" if warning and warning not in str(message) else ""
            label.setText(f"Z-Scan ended: {message}{suffix}")

    def _on_zscan_move_finished(self):
        thread = getattr(self, "_zscan_move_thread", None)
        if thread is not None:
            thread.quit()
            is_running = getattr(thread, "isRunning", None)
            if callable(is_running) and is_running():
                QTimer.singleShot(50, self._on_zscan_move_finished)
                return
            delete_thread = getattr(thread, "deleteLater", None)
            if callable(delete_thread):
                delete_thread()
        self._zscan_move_thread = None
        self._zscan_move_worker = None
        self._zscan_move_stop_event = None
        self._zscan_move_in_progress = False
        if hasattr(self.ui, "btn_main_zscan_run"):
            self.ui.btn_main_zscan_run.setText("Test Z-Scan")
            self.ui.btn_main_zscan_run.setEnabled(True)
        self._set_zscan_inputs_enabled(True)
        MainWindow._set_zscan_test_interlocks(self, False)
        self.poll_sim_stage_position(force=True)
        if getattr(self, "_zscan_close_pending", False):
            self._zscan_close_pending = False
            QTimer.singleShot(0, self.close)

    # ===================== DAQ 模块（主 GUI 一级 DAQ 接线 + 诊断测试） =====================
    def setup_sim_daq_module(self):
        """为静态定义的主 GUI DAQ 模块建角色映射、补列伸缩、从配置初始化并接线。

        控件（``*_main_daq_*`` 前缀）已由 CellSorting_ui 在 Z-Scan 组与 Recon 组之间静态定义：
        设备下拉 + Refresh、8 路 TTL 线位下拉（2 列）、测试目标下拉 + Test 按钮、状态标签。
        设备/线位的真实枚举走 Refresh（按需 ensure_sim_runtime 用 controller 共享 daq_adapter）；
        诊断测试在后台 ``_PulseTestWorker`` 执行、可取消，启动前做 immediate-live/preview 安全互锁。
        """
        group = getattr(self.ui, "grp_daq", None)
        if group is None:
            return
        if getattr(self, "_daq_module_wired", False):
            return
        # DAQ 测试后台运行状态（一次性 worker；保留强引用防 GC）。
        self._daq_test_thread = None
        self._daq_test_worker = None
        self._daq_test_stop_event = None
        self._daq_test_resume_preview = False
        self._daq_test_btn_text = "Test"
        self._main_daq_refresh_thread = None
        self._main_daq_refresh_worker = None
        self._main_daq_refresh_bridge = None
        # 角色 -> 线位下拉 映射（供 read_daq_config_from_line_combos / populate_daq_line_combos 复用）。
        self.main_daq_line_combos = {
            "slm_enable_line": self.ui.cmb_main_daq_slm_enable,
            "slm_trigger_line": self.ui.cmb_main_daq_slm_trigger,
            "slm_finish_line": self.ui.cmb_main_daq_slm_finish,
            "camera_trigger_line": self.ui.cmb_main_daq_camera_trigger,
            "laser_405_line": self.ui.cmb_main_daq_laser_405,
            "laser_488_line": self.ui.cmb_main_daq_laser_488,
            "laser_561_line": self.ui.cmb_main_daq_laser_561,
            "laser_red_line": self.ui.cmb_main_daq_laser_red,
        }
        # 列伸缩：label-on-top 2 列布局——两列（左 SLM/Cam-Trig 通道、右 Laser 通道）等分余量、
        # 宽度一致；Device/Test 行用跨 2 列的嵌套 HBox（其内 combo 设 Expanding 吃余量）。
        # .ui columnStretch 不被 pyuic5 生成，运行时补。
        grid = getattr(self.ui, "gridLayout_daq", None)
        if grid is not None:
            grid.setColumnStretch(0, 1)
            grid.setColumnStretch(1, 1)
        self._init_daq_module_from_config()
        self.ui.btn_main_daq_refresh.clicked.connect(lambda _checked=False: self._refresh_main_daq_devices())
        self.ui.cmb_main_daq_device.currentTextChanged.connect(lambda _text=None: self._refresh_main_daq_lines())
        for combo in self.main_daq_line_combos.values():
            combo.currentTextChanged.connect(self.on_main_daq_setting_changed)
        self.ui.btn_main_daq_test.clicked.connect(lambda _checked=False: self.on_main_daq_test_clicked())
        self._daq_module_wired = True

    def _init_daq_module_from_config(self):
        """从 ``self.sim_app_config.daq`` 填充 DAQ 控件（blockSignals 防回环）。

        启动不查硬件：每个线位下拉只放配置当前线名（单项占位）、设备下拉放配置设备名，
        测试目标下拉按当前配置构建；用户点 Refresh 才枚举真实设备/线位。
        """
        if not hasattr(self.ui, "cmb_main_daq_device"):
            return
        daq = self.sim_app_config.daq
        device = self.ui.cmb_main_daq_device
        device.blockSignals(True)
        try:
            device.clear()
            if str(daq.device_name):
                device.addItem(str(daq.device_name))
                device.setCurrentText(str(daq.device_name))
        finally:
            device.blockSignals(False)
        for role, combo in self.main_daq_line_combos.items():
            line_name = str(getattr(daq, role, "") or "")
            combo.blockSignals(True)
            try:
                combo.clear()
                if line_name:
                    combo.addItem(line_name)
                    combo.setCurrentText(line_name)
            finally:
                combo.blockSignals(False)
        self._refresh_main_daq_test_targets()

    def _refresh_main_daq_test_targets(self):
        """按当前 DAQ 配置重建测试目标下拉（保留当前选中项，按 itemData 比较）。"""
        combo = getattr(self.ui, "cmb_main_daq_test_target", None)
        if combo is None:
            return
        selected = combo.currentData()
        combo.blockSignals(True)
        try:
            combo.clear()
            for target_id, label in build_daq_test_target_items(self.sim_app_config.daq):
                combo.addItem(label, target_id)
            index = combo.findData(selected)
            if index < 0:
                # 无前次选中（首次/换项）→ 默认当前采集波长对应的激光测试项。
                index = combo.findData(
                    self._daq_test_role_for_wavelength(self.sim_app_config.selected_laser_nm)
                )
            if index < 0 and combo.count():
                index = 0
            if index >= 0:
                combo.setCurrentIndex(index)
        finally:
            combo.blockSignals(False)
        if hasattr(self.ui, "btn_main_daq_test"):
            self.ui.btn_main_daq_test.setEnabled(
                combo.count() > 0 and getattr(self, "_daq_test_thread", None) is None
            )

    def _daq_test_role_for_wavelength(self, wavelength_nm):
        """采集波长(nm) → DAQ Test 激光角色键；复用 ``LASER_ROLE_MAP``（638/647 都→
        ``laser_red_line``），未知波长回退 488 对应角色。"""
        try:
            nm = int(wavelength_nm)
        except (TypeError, ValueError):
            nm = 488
        return LASER_ROLE_MAP.get(nm, LASER_ROLE_MAP[488])

    def _select_daq_test_target_for_wavelength(self):
        """把 DAQ Test 下拉选中项设为当前采集波长对应的激光测试项（切波长时强制跟随）。"""
        combo = getattr(self.ui, "cmb_main_daq_test_target", None)
        if combo is None:
            return
        index = combo.findData(
            self._daq_test_role_for_wavelength(self.sim_app_config.selected_laser_nm)
        )
        if index < 0:
            return
        combo.blockSignals(True)
        try:
            combo.setCurrentIndex(index)
        finally:
            combo.blockSignals(False)

    def _shared_main_daq_adapter(self):
        """返回与 controller 共享的 daq_adapter（先 ensure_sim_runtime）；不可用返回 None。"""
        if not MainWindow._sim_runtime_ready(self):
            return None
        controller = getattr(self, "sim_acquisition_controller", None)
        return getattr(controller, "daq_adapter", None) if controller is not None else None

    def _refresh_main_daq_devices(self):
        """枚举 DAQ 设备并刷新设备下拉，随后刷新线位（点击 Refresh 时调用）。"""
        if MainWindow._manual_capture_owns_hardware(self) or MainWindow._block_during_sim_alignment(self):
            return
        adapter = self._shared_main_daq_adapter()
        if adapter is None:
            return
        current = self.ui.cmb_main_daq_device.currentText().strip() or str(self.sim_app_config.daq.device_name)
        backend = getattr(self.sim_app_config, "backend", None)
        if (
            MainWindow._async_sim_hardware_available(self)
            and backend is not None
            and not bool(getattr(backend, "simulation_mode", True))
        ):
            if getattr(self, "_main_daq_refresh_thread", None) is not None:
                return

            def _fn():
                devices = list(adapter.list_devices(default_device=current or "Dev1"))
                selected = current if current in devices else (devices[0] if devices else "")
                lines = (
                    list(adapter.list_port0_lines(device_name=selected, default_device=selected))
                    if selected
                    else []
                )
                return {"devices": devices, "selected": selected, "lines": lines}

            def _success(payload):
                devices = list(payload.get("devices", []))
                selected = str(payload.get("selected", ""))
                self._apply_main_daq_devices(devices, selected)
                if devices and selected and payload.get("lines"):
                    self._apply_main_daq_lines(payload["lines"], selected)

            return self._start_main_daq_refresh(_fn, _success)
        try:
            devices = adapter.list_devices(default_device=current or "Dev1")
        except Exception as exc:
            self.ui.lbl_main_daq_status.setText(f"DAQ device query failed: {exc}")
            return
        selected = current if current in devices else (devices[0] if devices else "")
        self._apply_main_daq_devices(devices, selected)
        if not devices:
            self.ui.lbl_main_daq_status.setText("No NI DAQ devices detected.")
            return
        self._refresh_main_daq_lines()

    def _refresh_main_daq_lines(self):
        """按当前设备枚举 port0 线位灌入 8 个角色下拉（复用 populate_daq_line_combos）。"""
        if MainWindow._manual_capture_owns_hardware(self):
            return
        if MainWindow._sim_alignment_engaged(self):
            self._init_daq_module_from_config()
            MainWindow._block_during_sim_alignment(self)
            return
        adapter = self._shared_main_daq_adapter()
        if adapter is None:
            return
        selected_device = self.ui.cmb_main_daq_device.currentText().strip() or str(self.sim_app_config.daq.device_name)
        backend = getattr(self.sim_app_config, "backend", None)
        if (
            MainWindow._async_sim_hardware_available(self)
            and backend is not None
            and not bool(getattr(backend, "simulation_mode", True))
        ):
            if getattr(self, "_main_daq_refresh_thread", None) is not None:
                return

            def _fn():
                return list(
                    adapter.list_port0_lines(
                        device_name=selected_device,
                        default_device=selected_device,
                    )
                )

            return self._start_main_daq_refresh(
                _fn,
                lambda lines: self._apply_main_daq_lines(lines, selected_device),
            )
        try:
            lines = adapter.list_port0_lines(device_name=selected_device, default_device=selected_device)
        except Exception as exc:
            self.ui.lbl_main_daq_status.setText(f"DAQ line query failed: {exc}")
            return
        if not selected_device or not lines:
            if selected_device:
                self.ui.lbl_main_daq_status.setText(f"No DAQ lines available for {selected_device}.")
            return
        self._apply_main_daq_lines(lines, selected_device)

    def _start_main_daq_refresh(self, operation, on_success):
        thread = QThread(self)
        worker = _ConnectWorker(operation)
        worker.moveToThread(thread)
        self._main_daq_refresh_thread = thread
        self._main_daq_refresh_worker = worker
        MainWindow._update_widefield_button(self)

        def _on_error(message):
            self.ui.lbl_main_daq_status.setText(f"DAQ query failed: {message}")

        def _on_finished():
            thread.quit()
            QTimer.singleShot(
                0,
                lambda thread=thread: MainWindow._poll_main_daq_refresh_thread_finished(self, thread),
            )

        bridge_parent = self if isinstance(self, QObject) else None
        bridge = _GuiCallbackBridge(
            on_success=on_success,
            on_error=_on_error,
            on_finished=_on_finished,
            parent=bridge_parent,
        )
        self._main_daq_refresh_bridge = bridge
        worker.signal_success.connect(bridge.slot_success)
        worker.signal_error.connect(bridge.slot_error)
        worker.signal_finished.connect(bridge.slot_finished)
        worker.signal_finished.connect(thread.quit, Qt.DirectConnection)
        thread.finished.connect(worker.deleteLater)
        thread.started.connect(worker.run)
        thread.start()
        return True

    def _poll_main_daq_refresh_thread_finished(self, thread):
        if getattr(self, "_main_daq_refresh_thread", None) is not thread:
            return
        if thread.isRunning():
            QTimer.singleShot(
                0,
                lambda thread=thread: MainWindow._poll_main_daq_refresh_thread_finished(self, thread),
            )
            return
        self._on_main_daq_refresh_finished(thread)

    def _on_main_daq_refresh_finished(self, thread):
        if getattr(self, "_main_daq_refresh_thread", None) is not thread:
            return
        self._main_daq_refresh_thread = None
        self._main_daq_refresh_worker = None
        self._main_daq_refresh_bridge = None
        thread.deleteLater()
        MainWindow._update_widefield_button(self)

    def _apply_main_daq_devices(self, devices, selected):
        devices = list(devices or [])
        self.ui.cmb_main_daq_device.blockSignals(True)
        try:
            self.ui.cmb_main_daq_device.clear()
            self.ui.cmb_main_daq_device.addItems(devices)
            if selected:
                self.ui.cmb_main_daq_device.setCurrentText(str(selected))
        finally:
            self.ui.cmb_main_daq_device.blockSignals(False)

    def _apply_main_daq_lines(self, lines, selected_device):
        lines = list(lines or [])
        if not selected_device or not lines:
            if selected_device:
                self.ui.lbl_main_daq_status.setText(
                    f"No DAQ lines available for {selected_device}."
                )
            return
        current_values = {role: combo.currentText() for role, combo in self.main_daq_line_combos.items()}
        populate_daq_line_combos(
            self.main_daq_line_combos,
            lines,
            current_values,
            self.sim_app_config.daq,
            selected_device,
        )
        self.on_main_daq_setting_changed()

    def _persist_main_daq_config_from_ui(self):
        """把 DAQ 模块 8 个线位下拉读回 ``sim_app_config.daq``；任一项缺失则保持原配置。"""
        if not getattr(self, "_daq_module_wired", False):
            return
        try:
            self.sim_app_config.daq = read_daq_config_from_line_combos(
                self.main_daq_line_combos,
                device_name=self.ui.cmb_main_daq_device.currentText(),
            )
        except ValueError:
            # 控件尚未枚举（仅占位单项）或为空时不覆盖既有配置。
            return

    def on_main_daq_setting_changed(self, *_):
        """DAQ 线位/设备改值 → 写回 daq 配置 + 落盘 + 同步 controller + 重建测试项 + 刷新摘要。"""
        if getattr(self, "_loading_configure_settings", False) or MainWindow._manual_capture_owns_hardware(self):
            return
        if not getattr(self, "_daq_module_wired", False):
            return
        if MainWindow._sim_alignment_engaged(self):
            self._init_daq_module_from_config()
            MainWindow._block_during_sim_alignment(self)
            return
        try:
            daq_config = read_daq_config_from_line_combos(
                self.main_daq_line_combos,
                device_name=self.ui.cmb_main_daq_device.currentText(),
            )
        except ValueError:
            self._refresh_main_daq_test_targets()
            return
        self.sim_app_config.daq = daq_config
        try:
            save_app_config(self.sim_app_config, self.sim_app_config.config_path)
        except Exception as exc:
            print(f"SIM daq config save failed: {exc}")
        controller = getattr(self, "sim_acquisition_controller", None)
        if controller is not None:
            backend = getattr(self.sim_app_config, "backend", None)
            if (
                MainWindow._async_sim_hardware_available(self)
                and backend is not None
                and not bool(getattr(backend, "simulation_mode", True))
            ):
                config_snapshot = copy.copy(self.sim_app_config.daq)

                def _daq_applied(_result):
                    self.ui.lbl_main_daq_status.setText("DAQ configuration applied.")

                def _daq_apply_error(message):
                    print(f"SIM apply_daq_config failed: {message}")
                    self.ui.lbl_main_daq_status.setText(f"DAQ configuration failed: {message}")

                MainWindow._start_sim_hardware_command(
                    self,
                    lambda: controller.apply_daq_config(config_snapshot),
                    _daq_applied,
                    _daq_apply_error,
                    "DAQ configuration",
                )
            else:
                try:
                    controller.apply_daq_config(self.sim_app_config.daq)
                except Exception as exc:
                    print(f"SIM apply_daq_config failed: {exc}")
        self._refresh_main_daq_test_targets()
        refresh_summary = getattr(self, "refresh_sim_settings_summary", None)
        if callable(refresh_summary):
            refresh_summary()

    def _set_main_daq_inputs_enabled(self, enabled):
        """启用/禁用 DAQ 模块输入控件（测试按钮除外，运行期作取消按钮保持可点）。"""
        for combo in self.main_daq_line_combos.values():
            combo.setEnabled(bool(enabled))
        for name in ("cmb_main_daq_device", "btn_main_daq_refresh", "cmb_main_daq_test_target"):
            widget = getattr(self.ui, name, None)
            if widget is not None:
                widget.setEnabled(bool(enabled))

    def on_main_daq_test_clicked(self):
        """运行 DAQ 测试：运行中再点为取消；否则按 B1 安全互锁后台执行选中测试。"""
        # 1) 取消分支：worker 在跑 → cancel（置位 stop_event）。
        if getattr(self, "_daq_test_thread", None) is not None:
            worker = getattr(self, "_daq_test_worker", None)
            if worker is not None:
                worker.cancel()
            self.ui.btn_main_daq_test.setEnabled(False)
            self.ui.lbl_main_daq_status.setText("Cancelling DAQ test...")
            return
        if MainWindow._block_during_sim_alignment(self):
            return
        if MainWindow._sim_runtime_busy(self):
            qw.QMessageBox.information(self, "DAQ Test", "SIM hardware is busy. Please retry after it finishes.")
            return
        if getattr(self, "_zscan_move_in_progress", False):
            qw.QMessageBox.information(self, "DAQ Test", "Z position test is running. Please wait for it to finish.")
            return
        # 2) 与 SIM9 采集互斥。
        if getattr(self, "sim_acquisition_in_progress", False):
            qw.QMessageBox.information(self, "DAQ Test", "SIM9 acquisition is running. Please test DAQ later.")
            return
        target_id = self.ui.cmb_main_daq_test_target.currentData()
        if not target_id:
            self.ui.lbl_main_daq_status.setText("Please select a test target.")
            return
        # 3) 校验 DAQ 配置（任一线位缺失即拒绝，不启动 worker）。
        try:
            daq_config = read_daq_config_from_line_combos(
                self.main_daq_line_combos,
                device_name=self.ui.cmb_main_daq_device.currentText(),
            )
        except ValueError as exc:
            qw.QMessageBox.critical(self, "DAQ Test", str(exc))
            return
        # 4) B1 安全互锁：先关找样品激光（set_line 整 port 写与诊断波形互斥，遵 2026-06-24）。
        stop_immediate = getattr(self, "stop_immediate_live_mode", None)
        if callable(stop_immediate):
            stop_immediate(reset_dropdown=False)
        active_or_pending = getattr(self, "_immediate_live_active_or_pending", None)
        if callable(active_or_pending) and active_or_pending():
            qw.QMessageBox.warning(
                self,
                "DAQ Test",
                "找样品激光仍在收尾，已阻止 DAQ 测试。请等待关光完成后重试。",
            )
            return
        # 5) 就绪 controller + 共享 adapter。
        if not MainWindow._sim_runtime_ready(self, lambda: MainWindow.on_main_daq_test_clicked(self)):
            return
        controller = getattr(self, "sim_acquisition_controller", None)
        if controller is None:
            qw.QMessageBox.warning(self, "DAQ Test", "SIM runtime unavailable. Cannot run DAQ test.")
            return
        profile = None
        if str(target_id) in {"sim_acquisition", "slm_activation_timing"}:
            try:
                profile = controller.require_slm_repertoire()
            except Exception as exc:
                qw.QMessageBox.warning(self, "DAQ Test", str(exc))
                return
        # 6) B1：暂停 live preview 让出相机/DAQ；记 resume 标志，测试结束后安全恢复。
        resume_preview = bool(
            self.sim_camera_connected
            and not self.sim_acquisition_in_progress
            and (getattr(self, "sim_preview_requested", False) or self.sim_preview_active)
        )
        if resume_preview or self.sim_preview_active or self.sim_preview_stop_in_progress:
            self.sim_preview_requested = False
            if not self.stop_sim_preview(wait=True):
                qw.QMessageBox.warning(self, "DAQ Test", "SIM preview is still stopping. Please try again later.")
                return
        self._daq_test_resume_preview = resume_preview
        # 7) GUI 线程快照波长 + immediate RO 索引 + 配置（worker 内不读 Qt；排除 immediate RO）。
        selected_laser_nm = int(self.sim_app_config.selected_laser_nm)
        immediate_indices = set(getattr(controller, "_immediate_ro_indices", None) or ())
        config_snapshot = app_config_from_dict(app_config_to_dict(self.sim_app_config))
        runner = DaqTestRunner(
            camera_adapter=controller.camera_adapter,
            slm_adapter=controller.slm_adapter,
            daq_adapter=controller.daq_adapter,
            config=config_snapshot,
            immediate_ro_indices=immediate_indices,
            camera_externally_owned=True,
            selected_laser_nm=selected_laser_nm,
            slm_repertoire_profile=profile,
            on_slm_repertoire_invalid=controller.invalidate_slm_repertoire,
        )
        acquisition_started_at_s = time.perf_counter()
        daq_config_snap = copy.copy(daq_config)

        def _fn(stop_event):
            return runner.run_test(
                str(target_id),
                daq_config_snap,
                selected_laser_nm=selected_laser_nm,
                stop_event=stop_event,
                acquisition_started_at_s=acquisition_started_at_s,
            )

        # 8) 进入运行态：按钮变 Cancel、禁用输入、状态提示。
        stop_event = Event()
        self._daq_test_btn_text = self.ui.btn_main_daq_test.text()
        self.ui.btn_main_daq_test.setText("Cancel")
        self._set_main_daq_inputs_enabled(False)
        self.ui.lbl_main_daq_status.setText("DAQ test running...")
        # 9) 后台线程（_PulseTestWorker；强引用防 GC）。
        thread = QThread()
        worker = _PulseTestWorker(_fn, stop_event)
        worker.moveToThread(thread)
        self._daq_test_thread = thread
        self._daq_test_worker = worker
        self._daq_test_stop_event = stop_event
        self.update_sim_slm_controls()
        worker.signal_success.connect(self._on_main_daq_test_success)
        worker.signal_error.connect(self._on_main_daq_test_error)
        worker.signal_finished.connect(self._on_main_daq_test_finished)
        try:
            worker.signal_finished.connect(thread.quit, Qt.DirectConnection)
        except TypeError:  # compatibility thread/signal doubles
            worker.signal_finished.connect(thread.quit)
        # Production uses QThread, while a few compatibility tests provide a
        # minimal thread double.  Keep the real-thread cleanup connections but
        # do not call missing Qt APIs on the double (which otherwise raises from
        # the slot and can abort the process during test teardown).
        finished_signal = getattr(thread, "finished", None)
        if finished_signal is not None:
            delete_worker = getattr(worker, "deleteLater", None)
            if callable(delete_worker):
                finished_signal.connect(delete_worker)
            finished_signal.connect(self._on_main_daq_test_thread_finished)
        thread.started.connect(worker.run)
        thread.start()

    @pyqtSlot(object)
    def _on_main_daq_test_success(self, message):
        self.ui.lbl_main_daq_status.setText("DAQ test done.")
        qw.QMessageBox.information(self, "DAQ Test", message)

    @pyqtSlot(str)
    def _on_main_daq_test_error(self, message):
        self.ui.lbl_main_daq_status.setText(f"DAQ test failed: {message}")
        qw.QMessageBox.critical(self, "DAQ Test", message)

    @pyqtSlot()
    def _on_main_daq_test_finished(self):
        """测试结束（成功/失败/取消）：停线程、恢复按钮/输入、按需恢复 preview。"""
        thread = getattr(self, "_daq_test_thread", None)
        if thread is not None:
            thread.quit()
            # Compatibility thread doubles do not expose QThread.finished.
            # Their worker signal is the only completion notification, so
            # perform the same cleanup synchronously after the worker returned.
            if getattr(thread, "finished", None) is None:
                MainWindow._on_main_daq_test_thread_finished(self, thread)
        # 线程引用和 worker 所有权留给 finished 回调；SDK/DAQ 仍在当前
        # worker slot 中返回时不能由 GUI 提前销毁它们。

    def _on_main_daq_test_thread_finished(self, thread=None):
        thread = thread or self.sender()
        if thread is not getattr(self, "_daq_test_thread", None):
            return
        self._daq_test_thread = None
        self._daq_test_worker = None
        self._daq_test_stop_event = None
        self.update_sim_slm_controls()
        if hasattr(self.ui, "btn_main_daq_test"):
            self.ui.btn_main_daq_test.setText(getattr(self, "_daq_test_btn_text", "Test"))
            self.ui.btn_main_daq_test.setEnabled(True)
        self._set_main_daq_inputs_enabled(True)
        # B1：测试前若暂停了 live preview，结束后安全恢复。
        if getattr(self, "_daq_test_resume_preview", False):
            self._daq_test_resume_preview = False
            if self.sim_camera_connected and not self.sim_acquisition_in_progress:
                self.start_sim_preview()
        delete_later = getattr(thread, "deleteLater", None)
        if callable(delete_later):
            delete_later()

    # ===================== Recon 模块（主 GUI 一级重建参数接线） =====================
    def setup_sim_recon_module(self):
        """为静态定义的主 GUI Recon 模块填充波长下拉、补列伸缩、从配置初始化并接线。

        控件（``*_main_recon_*`` 前缀）已由 CellSorting_ui 在 DAQ 组与 SIM Runtime 组之间静态定义：
        Wiener / Illumination NA / Pixel(nm) / Ex 波长下拉、OTF / Background / Output 路径 + Browse。
        波长下拉只切换"查看/编辑哪个波长的 OTF"，绝不改采集波长（唯一入口为 cmb_sCMOS_laser）。
        """
        group = getattr(self.ui, "grp_recon", None)
        if group is None:
            return
        if getattr(self, "_recon_module_wired", False):
            return
        # 列伸缩：col1=1 让 OTF/Background/Output 的 edit_* 跨 col1-2 拉伸吸收余量；
        # col3=0——na/wavelength 已限宽 90，不再被列拉伸（避免参数 spinbox 过宽）。
        # .ui columnStretch 不被 pyuic5 生成，运行时补。
        grid = getattr(self.ui, "gridLayout_recon", None)
        if grid is not None:
            grid.setColumnStretch(0, 0)
            grid.setColumnStretch(1, 1)
            grid.setColumnStretch(2, 0)
            grid.setColumnStretch(3, 0)
        # 波长下拉项（带 itemData，.ui 无法静态表达）。
        self.ui.cmb_main_recon_wavelength.blockSignals(True)
        self.ui.cmb_main_recon_wavelength.clear()
        for wl in supported_lasers_for(int(self.sim_app_config.red_laser_nm)):
            self.ui.cmb_main_recon_wavelength.addItem(f"{int(wl)} nm", int(wl))
        self.ui.cmb_main_recon_wavelength.blockSignals(False)
        self._main_recon_current_wavelength_nm = int(self.sim_app_config.selected_laser_nm)
        self._init_recon_module_from_config()
        self.ui.spb_main_recon_wiener.valueChanged.connect(self.on_main_recon_setting_changed)
        self.ui.spb_main_recon_na.valueChanged.connect(self.on_main_recon_setting_changed)
        self.ui.spb_main_recon_pixel_nm.valueChanged.connect(self.on_main_recon_setting_changed)
        self.ui.cmb_main_recon_wavelength.currentIndexChanged.connect(self._on_main_recon_wavelength_changed)
        self.ui.edit_main_recon_otf.editingFinished.connect(self.on_main_recon_setting_changed)
        self.ui.edit_main_recon_background.editingFinished.connect(self.on_main_recon_setting_changed)
        self.ui.edit_main_recon_output.editingFinished.connect(self.on_main_recon_setting_changed)
        self.ui.btn_main_recon_browse_otf.clicked.connect(lambda _c=False: self._browse_main_recon_otf())
        self.ui.btn_main_recon_browse_background.clicked.connect(lambda _c=False: self._browse_main_recon_background())
        self.ui.btn_main_recon_browse_output.clicked.connect(lambda _c=False: self._browse_main_recon_output())
        self._recon_module_wired = True

    def _init_recon_module_from_config(self):
        """从 ``self.sim_app_config.reconstruction`` 填充 Recon 控件（blockSignals 防回环）。"""
        if not hasattr(self.ui, "spb_main_recon_wiener"):
            return
        recon = self.sim_app_config.reconstruction
        objective_combo = getattr(self.ui, "cmb_main_savePath_objective", None)
        if objective_combo is not None:
            index = objective_combo.findData(recon.objective_id)
            if index >= 0:
                signals_blocked = objective_combo.blockSignals(True)
                objective_combo.setCurrentIndex(index)
                objective_combo.blockSignals(signals_blocked)
        wavelength_nm = int(self.sim_app_config.selected_laser_nm)
        self._main_recon_current_wavelength_nm = wavelength_nm
        widgets = (
            self.ui.spb_main_recon_wiener,
            self.ui.spb_main_recon_pixel_nm,
            self.ui.cmb_main_recon_wavelength,
            self.ui.edit_main_recon_otf,
            self.ui.edit_main_recon_background,
            self.ui.edit_main_recon_output,
        )
        for w in widgets:
            w.blockSignals(True)
        try:
            self.ui.spb_main_recon_wiener.setValue(float(recon.wiener))
            MainWindow._refresh_sim_illumination_na(self)
            self.ui.spb_main_recon_pixel_nm.setValue(float(recon.pixel_size_nm))
            wl_index = self.ui.cmb_main_recon_wavelength.findData(wavelength_nm)
            self.ui.cmb_main_recon_wavelength.setCurrentIndex(wl_index if wl_index >= 0 else 0)
            self.ui.edit_main_recon_otf.setText(recon.otf_path_for_wavelength(wavelength_nm))
            self.ui.edit_main_recon_background.setText(str(recon.background_path))
            self.ui.edit_main_recon_output.setText(str(recon.output_path))
        finally:
            for w in widgets:
                w.blockSignals(False)

    def _refresh_sim_illumination_na(self):
        spin = getattr(self.ui, "spb_main_recon_na", None)
        if spin is None:
            return
        recon = self.sim_app_config.reconstruction
        radius = MainWindow._current_sim_mask_radius(self)
        na = recon.excitation_na if radius is None else effective_reconstruction_config(recon, radius).excitation_na
        if radius is None:
            tooltip = "连接或刷新 SLM 后按板载图案确定照明 NA。"
        else:
            objective = SIM_OBJECTIVES[recon.objective_id]
            tooltip = f"半径 {radius:g} mm，{objective.label}，怀柔一楼照明 NA {na:.6g}。重建使用实时参数估计。"
            if na > objective.numerical_aperture:
                tooltip += " 计算值超过物镜标称 NA，请核对板载图案与物镜的组合。"
        signals_blocked = spin.blockSignals(True)
        try:
            spin.setValue(float(f"{na:.2f}"))
            spin.setEnabled(False)
            spin.setToolTip(tooltip)
        finally:
            spin.blockSignals(signals_blocked)

    def _store_main_recon_otf_path(self):
        """把 OTF 输入框存到当前波长对应的 config 字段（``otf_<wl>_path``）。"""
        wavelength_nm = int(getattr(self, "_main_recon_current_wavelength_nm", self.sim_app_config.selected_laser_nm))
        setattr(
            self.sim_app_config.reconstruction,
            f"otf_{wavelength_nm}_path",
            self.ui.edit_main_recon_otf.text().strip(),
        )

    def _on_main_recon_wavelength_changed(self, *_):
        """Recon 波长下拉变化：先存当前波长 OTF，再加载新波长 OTF（不改采集波长、不落盘）。"""
        if getattr(self, "_loading_configure_settings", False):
            return
        self._store_main_recon_otf_path()
        data = self.ui.cmb_main_recon_wavelength.currentData()
        wavelength_nm = int(data) if data is not None else int(self.sim_app_config.selected_laser_nm)
        self._main_recon_current_wavelength_nm = wavelength_nm
        self.ui.edit_main_recon_otf.blockSignals(True)
        self.ui.edit_main_recon_otf.setText(
            self.sim_app_config.reconstruction.otf_path_for_wavelength(wavelength_nm)
        )
        self.ui.edit_main_recon_otf.blockSignals(False)

    def _persist_main_recon_config_from_ui(self):
        """把 Recon 控件读回 ``sim_app_config.reconstruction``（含按波长保存当前 OTF）。"""
        if not getattr(self, "_recon_module_wired", False):
            return
        self._store_main_recon_otf_path()
        recon = self.sim_app_config.reconstruction
        recon.wiener = float(self.ui.spb_main_recon_wiener.value())
        recon.pixel_size_nm = float(self.ui.spb_main_recon_pixel_nm.value())
        recon.background_path = self.ui.edit_main_recon_background.text().strip()
        recon.output_path = self.ui.edit_main_recon_output.text().strip() or DEFAULT_RECONSTRUCTION_OUTPUT_DIR

    def on_main_recon_setting_changed(self, *_):
        """Recon 控件改值 → 写回 reconstruction 配置 + 落盘 + B6 下发 worker + 刷新摘要。"""
        if getattr(self, "_loading_configure_settings", False):
            return
        if not getattr(self, "_recon_module_wired", False):
            return
        self._persist_main_recon_config_from_ui()
        try:
            save_app_config(self.sim_app_config, self.sim_app_config.config_path)
        except Exception as exc:
            print(f"SIM recon config save failed: {exc}")
        # B6：经常驻 recon worker 的 queued slot 下发配置快照（ensure_* 内部 emit；不裸 setter）。
        ensure_worker = getattr(self, "ensure_sim_reconstruction_worker", None)
        if callable(ensure_worker):
            ensure_worker()
        refresh_summary = getattr(self, "refresh_sim_settings_summary", None)
        if callable(refresh_summary):
            refresh_summary()

    def _browse_main_recon_file(self, edit, title):
        """Recon 路径文件选择器：选中后写回输入框并触发一次保存。"""
        current = edit.text().strip()
        start_dir = str(Path(current).parent if current else Path.cwd())
        path, _ = qw.QFileDialog.getOpenFileName(
            self, title, start_dir, "TIFF Files (*.tif *.tiff);;All Files (*.*)"
        )
        if path:
            edit.setText(path)
            self.on_main_recon_setting_changed()

    def _browse_main_recon_otf(self):
        self._browse_main_recon_file(self.ui.edit_main_recon_otf, "Select OTF File")

    def _browse_main_recon_background(self):
        self._browse_main_recon_file(self.ui.edit_main_recon_background, "Select Background File")

    def _browse_main_recon_output(self):
        current = self.ui.edit_main_recon_output.text().strip()
        start_dir = current if current else str(Path.cwd())
        path = qw.QFileDialog.getExistingDirectory(self, "Select Reconstruction Output Folder", start_dir)
        if path:
            self.ui.edit_main_recon_output.setText(path)
            self.on_main_recon_setting_changed()

    def set_sim_runtime_led_state(self, led, state):
        if hasattr(led, "set_state"):
            led.set_state(state)
            return
        colors = {
            "gray": "#8b949e",
            "yellow": "#f2b705",
            "green": "#2da44e",
            "red": "#cf222e",
        }
        led.setStyleSheet(f"background-color: {colors.get(state, colors['gray'])}; border-radius: 8px;")

    def update_sim_runtime_status_widgets(self, status, payload=None):
        payload = payload or {}
        leds = getattr(self, "sim_runtime_leds", {})
        labels = getattr(self, "sim_runtime_status_labels", {})

        def set_device(device, state, text):
            led = leds.get(device)
            label = labels.get(device)
            if led is not None:
                self.set_sim_runtime_led_state(led, state)
            if label is not None:
                label.setText(text)

        if status == "hardware_initializing":
            for device in ("camera", "slm", "daq"):
                set_device(device, "yellow", "Initializing")
        elif status in {"hardware_initialized", "camera_initialized", "camera_config_applied", "camera_connected"}:
            set_device("camera", "green", "Ready")
        elif status == "camera_disconnected":
            set_device("camera", "red", "Disconnected")
        elif status == "slm_connected":
            set_device("slm", "yellow", "Reading patterns")
        elif status == "slm_repertoire_invalid":
            set_device("slm", "red", "Refresh patterns")
        elif status in {"slm_repertoire_ready", "patterns_prepared", "running_order_selected"}:
            set_device("slm", "green", "Ready")
        elif status == "slm_disconnected":
            set_device("slm", "red", "Disconnected")
        elif status == "daq_config_applied":
            set_device("daq", "green", "Ready")
        elif status == "reconstruction_starting":
            set_device("reconstruction", "yellow", "Running")
        elif status == "reconstruction_complete":
            shape = payload.get("preview_shape", "")
            suffix = f" {shape}" if shape else ""
            set_device("reconstruction", "green", f"Ready{suffix}")
        elif status == "reconstruction_failed":
            set_device("reconstruction", "red", "Failed")
        elif status == "raw_stack_saving":
            set_device("reconstruction", "yellow", "Saving raw stack")
        elif status == "raw_stack_saved":
            path = str(payload.get("path", ""))
            suffix = f" {Path(path).name}" if path else ""
            set_device("reconstruction", "green", f"Saved{suffix}")
        elif status == "raw_stack_save_failed":
            set_device("reconstruction", "red", "Save failed")
        elif status == "z_stack_progress":
            plane = int(payload.get("plane_index", 0)) + 1
            total = int(payload.get("total_layers", 0))
            set_device("reconstruction", "yellow", f"Z-stack {plane}/{total}")
        elif status == "z_stack_complete":
            completed = int(payload.get("completed_layers", 0))
            total = int(payload.get("total_layers", 0))
            set_device("reconstruction", "green", f"Z-stack saved {completed}/{total}")
        elif status == "z_stack_cancelled":
            completed = int(payload.get("completed_layers", 0))
            total = int(payload.get("total_layers", 0))
            set_device("reconstruction", "yellow", f"Z-stack partial {completed}/{total}")
        elif status == "z_stack_mcu_blocked":
            set_device("reconstruction", "yellow", "Z-stack blocked")
        elif status in {
            "z_scan_return_starting",
            "z_scan_returned",
            "z_scan_return_failed",
            "pre_capture_check", "capture_monitor", "post_capture_check", "position_check_passed",
            "pre_check", "capture", "post_check", "position_passed",
            "z_position_report_ready", "z_position_report_saved", "z_position_report_failed",
            "z_position_report_finalizing", "z_position_completed_batch_preserved",
        }:
            # Return reports Z-stage state.  There is no stage LED in this panel,
            # so do not mislabel camera/SLM/DAQ as failed when only the return move fails.
            return
        elif status in {"acquisition_failed", "hardware_error"} or str(status).endswith("failed"):
            for device in ("camera", "slm", "daq"):
                set_device(device, "red", "Error")

    def _show_sim_live_view(self):
        window = self.sim_preview_window
        if not window.isVisible():
            position = self.ui.lbl_z_position_value
            window.set_stage_position(position.text(), position.toolTip())
            window.show()

    def _set_sim_live_status(self, text):
        window = getattr(self, "sim_preview_window", None)
        if window is not None:
            window.set_status(text)

    def _hide_sim_live_view(self):
        MainWindow._clear_sim_preview_display(self)
        window = getattr(self, "sim_preview_window", None)
        if window is not None:
            window.hide()

    def _cancel_sim_live_request(self):
        self._sim_preview_request_generation = getattr(self, "_sim_preview_request_generation", 0) + 1
        self.sim_preview_requested = False
        self.sim_preview_restart_requested = False
        self.sim_resume_preview_after_acquisition = False
        self._daq_test_resume_preview = False
        timer = getattr(self, "sim_preview_restart_timer", None)
        if timer is not None:
            timer.stop()

    def _on_sim_live_view_closed(self):
        # While disconnected or connecting, the window only displays settings.
        if self.sim_camera_connected and getattr(self, "_cam_connect_thread", None) is None:
            self._abort_sim_live_view()

    def _abort_sim_live_view(self):
        MainWindow._cancel_sim_live_request(self)
        if (getattr(self, "sim_acquisition_in_progress", False)
                or getattr(self, "_sim_camera_disconnecting", False)
                or getattr(self, "_zscan_move_in_progress", False)
                or getattr(self, "_daq_test_thread", None) is not None
                or MainWindow._widefield_owns_hardware(self)):
            # The active task owns the hardware. Only withdraw its Live resume request.
            MainWindow._clear_sim_preview_display(self)
            self.update_sim_camera_action_buttons()
            return
        active_or_pending = getattr(self, "_immediate_live_active_or_pending", None)
        if not MainWindow._sim_alignment_engaged(self) and callable(active_or_pending):
            # A serial hardware command can finish after the preview has stopped.
            # Keep the off request until that command frees the DAQ path.
            self._sim_live_stop_pending = active_or_pending()
        self.stop_sim_preview(wait=False, clear_restart=True, clear_display=True)

    def start_sim_preview(self):
        """启动/调度 live 预览；返回 True 表示已发起或已调度，False 表示未发起（如静默失败）。

        immediate-live 两阶段据此判断"是否真正发起"（不要用 sim_preview_active——它早于
        真正 preview_started 即被置位）；激光只在收到 preview_started 后才点亮。
        """
        if (
            self.sim_acquisition_in_progress
            or getattr(self, "_sim_stage_position_closing", False)
            or getattr(self, "_sim_camera_disconnecting", False)
            or getattr(self, "_sim_live_stop_pending", False)
            or getattr(self, "_sim_preview_pattern_stop_failed", False)
            or getattr(self, "_cam_connect_thread", None) is not None
            or MainWindow._single_capture_camera_unavailable(self)
            or getattr(self, "_zscan_move_in_progress", False)
            or getattr(self, "_daq_test_thread", None) is not None
            or getattr(self, "_sim_formal_close_pending", False)
            or MainWindow._widefield_owns_hardware(self)
        ):
            print("SIM preview start skipped while hardware is busy or closing.")
            return False
        if not self.sim_camera_connected:
            qw.QMessageBox.information(self, "SIM Camera", "Please connect the SIM camera before starting Live.")
            return False
        if getattr(self, "sim_preview_active", False):
            return True
        if getattr(self, "_sim_camera_apply_thread", None) is not None:
            return bool(getattr(self, "sim_preview_requested", False))
        self.sim_preview_requested = True
        self._show_sim_live_view()
        MainWindow._set_sim_live_status(self, "Waiting for first frame…")
        if self.sim_preview_stop_in_progress:
            self.sim_preview_restart_requested = True
            self.update_sim_camera_action_buttons()
            return True
        request_generation = getattr(self, "_sim_preview_request_generation", 0) + 1
        self._sim_preview_request_generation = request_generation

        def _request_is_current():
            return (
                self._sim_preview_request_generation == request_generation
                and self.sim_preview_requested and self.sim_camera_connected
                and not getattr(self, "_sim_camera_disconnecting", False)
                and not getattr(self, "_sim_stage_position_closing", False)
            )

        def _retry_start():
            if _request_is_current():
                self.start_sim_preview()

        # 每次真正发起前清 confirmed：它只由后续 preview_started 重新置。
        self.sim_preview_started_confirmed = False
        self.sync_sim_camera_config_from_ui(save_to_disk=False)
        if not MainWindow._sim_runtime_ready(self, _retry_start):
            return False
        preview_camera_config = copy.copy(self.sim_app_config.camera)
        preview_camera_config.exposure_us = SIM_PREVIEW_EXPOSURE_US
        preview_controller = self.sim_preview_controller

        def _preview_config_error(message):
            if not _request_is_current():
                return
            self.sim_preview_requested = False
            self.sim_preview_restart_requested = False
            self.sim_preview_stop_in_progress = False
            MainWindow._set_sim_live_status(self, "Preview could not start")
            print(f"SIM camera config apply before preview failed: {message}")
            qw.QMessageBox.warning(self, "SIM Camera", str(message))
            self.update_sim_camera_action_buttons()

        def _start_preview_after_config(_config, _payload=None):
            if not _request_is_current() or self.sim_preview_controller is not preview_controller:
                return
            try:
                preview_controller.start(_config, timeout_ms=200)
            except RuntimeError as exc:
                _preview_config_error(str(exc))
                return
            self.sim_preview_start_seq = int(getattr(self, "sim_preview_start_seq", 0)) + 1
            self.sim_preview_restart_requested = False
            self.sim_preview_stop_in_progress = False
            self.sim_preview_active = True
            self.update_sim_camera_action_buttons()

        backend = getattr(self.sim_app_config, "backend", None)
        if (
            MainWindow._async_sim_hardware_available(self)
            and backend is not None
            and not bool(getattr(backend, "simulation_mode", True))
        ):
            if not self._start_sim_camera_config_apply(
                preview_camera_config,
                _start_preview_after_config,
                _preview_config_error,
            ):
                self.sim_preview_requested = False
                MainWindow._set_sim_live_status(self, "Camera is busy")
                return False
            self.update_sim_camera_action_buttons()
            return True
        try:
            MainWindow.apply_connected_sim_camera_config(self, camera_config=preview_camera_config)
        except Exception as e:
            _preview_config_error(str(e))
            return False
        _start_preview_after_config(preview_camera_config)
        return self.sim_preview_active

    def stop_sim_preview(self, wait=True, clear_restart=True, clear_display=False, stop_immediate_live=True):
        self._sim_preview_request_generation = getattr(self, "_sim_preview_request_generation", 0) + 1
        # 真正停止预览 = 关找样品激光（默认 True）。注意：内部 ROI/曝光 restart 走
        # restart_sim_preview_with_current_settings（直接 controller.stop），不经本函数，
        # 故 immediate-live 在那条路径不会被关掉（可用性 carve-out 自动满足）。
        if stop_immediate_live:
            active_or_pending = getattr(self, "_immediate_live_active_or_pending", None)
            stop_immediate = getattr(self, "stop_immediate_live_mode", None)
            if callable(active_or_pending) and callable(stop_immediate) and active_or_pending():
                stop_immediate()
        self.sim_preview_started_confirmed = False
        self.sim_preview_restart_timer.stop()
        preview_poll_timer = getattr(self, "sim_preview_poll_timer", None)
        if preview_poll_timer is not None:
            preview_poll_timer.stop()
        if clear_restart:
            self.sim_preview_restart_requested = False
        controller_busy = False
        if self.sim_preview_controller is not None:
            controller_busy = (
                getattr(self.sim_preview_controller, "active", False)
                or getattr(self.sim_preview_controller, "stopping", False)
                or self.sim_preview_stop_in_progress
            )
        self.sim_preview_active = False
        self.sim_preview_stop_in_progress = bool(controller_busy)
        self.sim_last_preview_sequence = -1
        MainWindow._set_sim_live_status(self, "Preview stopped" if clear_display else "Preview paused")
        if clear_display:
            self._clear_sim_preview_display()
        self.update_sim_camera_action_buttons()
        if self.sim_preview_controller is None or not controller_busy:
            return True
        self.sim_preview_controller.stop(wait=wait)
        if wait:
            still_busy = bool(
                getattr(self.sim_preview_controller, "active", False)
                or getattr(self.sim_preview_controller, "stopping", False)
            )
            self.sim_preview_stop_in_progress = still_busy
            self.update_sim_camera_action_buttons()
            return not still_busy
        return False

    def btn_sCMOS_live_function(self):
        if not self.sim_camera_connected:
            if self.ui.btn_sCMOS_live.isEnabled():
                MainWindow._set_sim_live_status(self, "Camera disconnected")
                self._show_sim_live_view()
                window = self.sim_preview_window
                if window.isMinimized():
                    window.showNormal()
                window.raise_()
                window.activateWindow()
            return
        live_requested = bool(getattr(self, "sim_preview_requested", False))
        if live_requested or self.sim_preview_active or self.sim_preview_stop_in_progress:
            MainWindow._abort_sim_live_view(self)
        else:
            self.start_sim_preview()

    def restart_sim_preview_with_current_settings(self):
        if not self.sim_camera_connected or self.sim_acquisition_in_progress or MainWindow._single_capture_camera_unavailable(self):
            return
        live_requested = bool(getattr(self, "sim_preview_requested", False) or self.sim_preview_active)
        if not live_requested:
            return
        if not self.sim_preview_active and not self.sim_preview_stop_in_progress:
            return
        self.sim_preview_restart_requested = True
        if self.sim_preview_stop_in_progress:
            return
        self.sim_preview_stop_in_progress = True
        self.sim_preview_active = False
        preview_poll_timer = getattr(self, "sim_preview_poll_timer", None)
        if preview_poll_timer is not None:
            preview_poll_timer.stop()
        self.sim_last_preview_sequence = -1
        MainWindow._set_sim_live_status(self, "Restarting preview…")
        self.update_sim_camera_action_buttons()
        if self.sim_preview_controller is not None:
            self.sim_preview_controller.stop(wait=False)

    def slot_handle_sim_preview_status(self, status, payload):
        if status == "preview_started":
            if (
                not getattr(self, "sim_preview_requested", False)
                or self.sim_preview_stop_in_progress
                or getattr(self, "_sim_stage_position_closing", False)
            ):
                return
            self.sim_preview_active = True
            # 真正出帧后才置 confirmed：它是点亮找样品激光的唯一前置凭据。
            self.sim_preview_started_confirmed = True
            self.sim_preview_restart_requested = False
            self.sim_preview_stop_in_progress = False
            self.sim_last_preview_sequence = -1
            poll_interval_ms = int(
                getattr(
                    self.sim_preview_controller,
                    "frame_poll_interval_ms",
                    33,
                )
            )
            preview_poll_timer = getattr(self, "sim_preview_poll_timer", None)
            if preview_poll_timer is not None:
                preview_poll_timer.start(max(1, poll_interval_ms))
            MainWindow._set_sim_live_status(self, "Live")
            self.update_sim_camera_action_buttons()
            MainWindow._complete_immediate_preview_pending(self)
            MainWindow._update_single_capture_button(self)
            return
        if status == "preview_stopped":
            # 信号源头清 confirmed：覆盖异常停止 / worker 自退出 / error 后 finally 发 stopped。
            self.sim_preview_started_confirmed = False
            live_requested = bool(getattr(self, "sim_preview_requested", self.sim_preview_restart_requested))
            pending_restart = self.sim_preview_restart_requested and live_requested
            self.sim_preview_restart_requested = False
            self.sim_preview_active = False
            self.sim_preview_stop_in_progress = False
            preview_poll_timer = getattr(self, "sim_preview_poll_timer", None)
            if preview_poll_timer is not None:
                preview_poll_timer.stop()
            self.sim_last_preview_sequence = -1
            if live_requested:
                MainWindow._set_sim_live_status(self, "Preview paused")
            self.update_sim_camera_action_buttons()
            if getattr(self, "_widefield_preparing", None) == "preview":
                MainWindow._launch_widefield_worker(self)
                return
            planned = bool(getattr(self, "sim_preview_planned_restart", False))
            stop_immediate = getattr(self, "stop_immediate_live_mode", None)
            active_or_pending = getattr(self, "_immediate_live_active_or_pending", None)
            if pending_restart and self.sim_camera_connected and not self.sim_acquisition_in_progress:
                restarted = self.start_sim_preview()
                # planned restart 但 restart 没真正发起（静默失败）→ 立即关激光（[P1] 看门狗即时分支）。
                if planned and not restarted and callable(stop_immediate):
                    stop_immediate()
                return
            # 非预期停止（无重启）：若处于 immediate-live 且非 planned restart，关激光复位下拉。
            if (
                not planned
                and callable(active_or_pending)
                and callable(stop_immediate)
                and active_or_pending()
            ):
                stop_immediate()

    def slot_handle_sim_preview_error(self, message):
        if getattr(self, "_widefield_preparing", None) is not None:
            self.sim_resume_preview_after_acquisition = False
            MainWindow._finish_widefield_ui(self)
        self.sim_preview_requested = False
        self.sim_preview_restart_requested = False
        self.stop_sim_preview(wait=False)
        print(f"SIM preview error: {message}")
        MainWindow._set_sim_live_status(self, "Preview error")
        if not getattr(self, "_sim_stage_position_closing", False):
            qw.QMessageBox.warning(self, "SIM Preview Error", message.splitlines()[0])

    def _single_capture_camera_busy(self):
        job = getattr(self, "_single_capture_job", None)
        return job is not None and job["phase"] == "capture"

    def _single_capture_camera_unavailable(self):
        return MainWindow._single_capture_camera_busy(self) or getattr(self, "_single_capture_camera_fault", False)

    def _can_start_single_capture(self):
        preview = getattr(self, "sim_preview_controller", None)
        controller = getattr(self, "sim_acquisition_controller", None)
        pending = getattr(self, "_immediate_pending", None)
        return bool(
            getattr(self, "sim_camera_connected", False)
            and preview is not None and not getattr(preview, "stopping", False)
            and (not getattr(preview, "active", False) or getattr(self, "sim_preview_started_confirmed", False))
            and not getattr(self, "sim_preview_stop_in_progress", False)
            and not getattr(self, "_sim_stage_position_closing", False)
            and not getattr(self, "_sim_runtime_rebuild_pending", False)
            and not getattr(self, "_sim_preview_pattern_stop_failed", False)
            and not MainWindow._sim_alignment_engaged(self)
            and (pending is None or pending["mode"] == "reconfirm")
            and not getattr(controller, "is_busy", False)
            and getattr(self, "_single_capture_job", None) is None
            and not MainWindow._sim_runtime_busy(self)
        )

    def _update_single_capture_button(self):
        button = getattr(getattr(self, "ui", None), "btn_single_capture", None)
        if button is None:
            return
        job = getattr(self, "_single_capture_job", None)
        button.setText("采集中" if MainWindow._single_capture_camera_busy(self) else "保存中" if job else "采集")
        tooltip = "按 SIM Camera Settings 拍摄一张，并直接保存到 Save Path。"
        last_path = getattr(self, "_single_capture_last_path", "")
        if last_path:
            tooltip += f"\n上次保存：{last_path}"
        button.setToolTip(tooltip)
        button.setEnabled(MainWindow._can_start_single_capture(self))

    def trigger_single_capture(self):
        if not MainWindow._can_start_single_capture(self):
            return False
        request_id = new_task_id("single")
        job = {"id": request_id, "phase": "capture"}
        self._single_capture_job = job
        try:
            self.sync_sim_camera_config_from_ui(save_to_disk=False)
            config = self.sim_app_config
            camera = copy.copy(config.camera)
            controller = self.sim_acquisition_controller
            pattern = None
            wavelength = None
            if controller.is_immediate_live_active:
                index = self.sim_immediate_active_ro_index
                pattern = "Test Pattern" if index == WHITE_TEST_PATTERN else next(
                    (item["name"] for item in self.sim_immediate_ro_items if item["index"] == index), None,
                )
                wavelength = self.sim_immediate_active_wavelength
            save_spec = self._reserve_next_sim_save_spec(z_scan_config=ZScanConfig(enabled=False))
            job.update(
                camera=camera, pattern=pattern, wavelength=wavelength,
                selected_wavelength=config.selected_laser_nm, save_spec=save_spec,
            )
            self.ensure_sim_raw_stack_save_worker()
            # If a settings edit queued a Live restart, apply it during this handoff.
            restart_timer = self.sim_preview_restart_timer
            resume_config = None
            if restart_timer.isActive() and self.sim_preview_controller.active:
                resume_config = copy.copy(camera)
                resume_config.exposure_us = SIM_PREVIEW_EXPOSURE_US
            self.set_sim_camera_controls_enabled(False)
            self._set_zscan_formal_controls_enabled(False)
            MainWindow._set_manual_capture_inputs_enabled(self, False)
            self.update_sim_camera_action_buttons()
            self.sim_preview_controller.request_single_capture(request_id, camera, resume_config=resume_config)
            if resume_config is not None:
                restart_timer.stop()
                self._cancel_immediate_pending()
                self.sim_preview_planned_restart = False
            return True
        except Exception as exc:
            MainWindow._release_single_capture_camera(self)
            MainWindow._finish_single_capture(self, error=str(exc))
            return False

    def _release_single_capture_camera(self):
        self._single_capture_job["phase"] = "save"
        closing = getattr(self, "_sim_stage_position_closing", False)
        enable = not closing and not getattr(self, "_single_capture_camera_fault", False)
        self.set_sim_camera_controls_enabled(self.sim_camera_connected and enable)
        self._set_zscan_formal_controls_enabled(enable)
        MainWindow._set_manual_capture_inputs_enabled(self, enable)
        self.update_sim_camera_action_buttons()

    def _clear_single_capture_camera_fault(self):
        if getattr(self, "_single_capture_camera_fault", False):
            self._single_capture_camera_fault = False
            enabled = not getattr(self, "_sim_stage_position_closing", False)
            self._set_zscan_formal_controls_enabled(enabled)
            MainWindow._set_manual_capture_inputs_enabled(self, enabled)

    @pyqtSlot(object)
    def _on_single_capture_finished(self, result: SingleCaptureResult):
        job = getattr(self, "_single_capture_job", None)
        if job is None or job["id"] != result.request_id or job["phase"] != "capture":
            return
        if result.cleanup_failed:
            self._single_capture_camera_fault = True
            self.sim_preview_requested = False
            self.sim_preview_restart_requested = False
            self.sim_preview_planned_restart = False
            self.sim_preview_restart_timer.stop()
            MainWindow._release_single_capture_camera(self)
            MainWindow._finish_single_capture(
                self, error=f"请断开并重新连接 SIM 相机。\n{result.error}",
            )
            return
        MainWindow._release_single_capture_camera(self)
        if result.cancelled or getattr(self, "_sim_stage_position_closing", False):
            MainWindow._finish_single_capture(self)
            return
        if result.frame is None:
            MainWindow._finish_single_capture(self, error=result.error or "相机未返回图像。")
            return
        try:
            spec = job["save_spec"]
            height, width = result.frame.shape
            filename = self._sim_save_filename_for_number(
                spec["number"], suffix=spec["suffix"],
                wavelength_nm=job["wavelength"] or job["selected_wavelength"], exposure_us=result.exposure_us,
                roi_width=width, roi_height=height, objective_id=spec["objective_id"],
                capture_mode="single",
            )
            metadata = {
                "capture_mode": "single",
                "task_id": result.request_id,
                "requested_exposure_us": job["camera"].exposure_us,
                "exposure_us": result.exposure_us,
                "running_order": job["pattern"],
                "wavelength_nm": job["wavelength"],
                "selected_wavelength_nm": job["selected_wavelength"],
            }
            self.signal_request_single_frame_save.emit(
                result.request_id, result.frame, str(Path(spec["folder"]) / filename), metadata,
            )
        except Exception as exc:
            MainWindow._finish_single_capture(self, error=str(exc))

    @pyqtSlot(str, str)
    def _on_single_frame_saved(self, request_id, path):
        job = getattr(self, "_single_capture_job", None)
        if job is not None and job["id"] == request_id:
            self._single_capture_last_path = path
            MainWindow._finish_single_capture(self)

    @pyqtSlot(str, str)
    def _on_single_frame_save_failed(self, request_id, message):
        job = getattr(self, "_single_capture_job", None)
        if job is not None and job["id"] == request_id:
            MainWindow._finish_single_capture(self, error=message)

    def _finish_single_capture(self, *, error=None):
        self._single_capture_job = None
        MainWindow._update_single_capture_button(self)
        if getattr(self, "_sim_stage_position_closing", False):
            if error:
                logger.warning("Single capture failed during close: %s", error)
            self._close_retry_started_at = None
            self._close_retry_timeout_reported = False
            MainWindow._schedule_close_retry(self, delay_ms=0)
        elif error:
            qw.QMessageBox.warning(self, "采集", error)

    def _widefield_cleanup_pending(self):
        controller = getattr(self, "sim_acquisition_controller", None)
        return getattr(controller, "widefield_cleanup_pending", False) is True

    def _widefield_owns_hardware(self):
        return bool(getattr(self, "_widefield_preparing", None) or getattr(self, "_widefield_running", False)
                    or MainWindow._widefield_cleanup_pending(self))

    def _manual_capture_owns_hardware(self):
        return MainWindow._widefield_owns_hardware(self) or MainWindow._single_capture_camera_unavailable(self)

    def _set_manual_capture_inputs_enabled(self, enabled):
        for name in ("cmb_sCMOS_laser", "cmb_main_red_laser", "btn_main_daq_test", "btn_sim9_acquire"):
            widget = getattr(self.ui, name, None)
            if widget is not None:
                widget.setEnabled(enabled)
        if getattr(self, "_daq_module_wired", False):
            self._set_main_daq_inputs_enabled(enabled)

    def _update_widefield_button(self):
        MainWindow._update_single_capture_button(self)
        button = getattr(getattr(self, "ui", None), "btn_widefield_acquire", None)
        if button is None:
            return
        controller = getattr(self, "sim_acquisition_controller", None)
        cleanup_pending = MainWindow._widefield_cleanup_pending(self)
        active = bool(getattr(self, "_widefield_preparing", None) or getattr(self, "_widefield_running", False))
        if cleanup_pending and not active:
            button.setText("重试关光")
            button.setToolTip("重试宽场设备清理。清理确认前暂停预览和硬件任务。")
            button.setEnabled(not getattr(controller, "is_busy", False))
            return
        button.setText("宽场采集中" if active else "宽场采集")
        button.setToolTip("使用全白 Test Pattern 和 SIM Camera Settings 曝光。开启 Z-Scan 时每层拍摄并保存一张。")
        button.setEnabled(bool(
            getattr(self, "sim_camera_connected", False) and getattr(self, "sim_slm_connected", False)
            and not getattr(self, "_sim_stage_position_closing", False)
            and not MainWindow._sim_runtime_busy(self) and not getattr(controller, "is_busy", False)
        ))

    def trigger_widefield_acquisition(self):
        if MainWindow._widefield_cleanup_pending(self):
            return MainWindow._retry_widefield_cleanup(self)
        if (getattr(self, "_sim_stage_position_closing", False) or MainWindow._sim_runtime_busy(self)
                or MainWindow._block_during_sim_alignment(self)):
            return False
        if not (self.sim_camera_connected and self.sim_slm_connected):
            qw.QMessageBox.information(self, "宽场采集", "请先连接 SIM 相机和 SLM。")
            return False
        self._widefield_preparing = "setup"
        try:
            self.sync_sim_camera_config_from_ui(save_to_disk=False)
            runtime_ready = MainWindow._sim_runtime_ready(self) and not MainWindow._sim_runtime_busy(self)
        finally:
            self._widefield_preparing = None
        if not runtime_ready or not (self.sim_camera_connected and self.sim_slm_connected):
            return False
        config = self.sim_app_config
        self._widefield_config_snapshot = (
            SimTaskConfig(laser_wavelength_nm=config.selected_laser_nm,
                          camera=copy.copy(config.camera), timing=copy.copy(config.timing)),
            copy.copy(config.z_scan),
            MainWindow._current_sim_objective_id(self),
        )
        self._widefield_preparing = "illumination"
        self.sim_acquisition_in_progress = True
        self.set_sim_camera_controls_enabled(False)
        self._set_zscan_formal_controls_enabled(False)
        MainWindow._set_manual_capture_inputs_enabled(self, False)
        self.update_sim_camera_action_buttons()
        self.stop_immediate_live_mode(reset_dropdown=False)
        if getattr(self, "_sim_hardware_command_thread", None) is not None:
            return True
        return MainWindow._continue_widefield_after_illumination(self)

    def _continue_widefield_after_illumination(self):
        if self._immediate_live_active_or_pending():
            MainWindow._finish_widefield_ui(self)
            qw.QMessageBox.warning(self, "宽场采集", "未能确认找样品照明已关闭。请在 SLM 下拉框选择「无图案」。")
            return False
        self._select_immediate_ro_none_without_clearing()
        self.sim_resume_preview_after_acquisition = bool(self.sim_preview_requested)
        self.sim_preview_requested = False
        self.sim_preview_restart_requested = False
        self.sim_preview_restart_timer.stop()
        self._widefield_preparing = "preview"
        if not self.stop_sim_preview(wait=False, stop_immediate_live=False):
            return True
        return MainWindow._launch_widefield_worker(self)

    def _launch_widefield_worker(self):
        task, z_config, objective_id = self._widefield_config_snapshot
        self._widefield_preparing = "dispatch"
        try:
            save_spec = self._reserve_next_sim_save_spec(z_scan_config=z_config, objective_id=objective_id)
            filename = self._sim_save_filename_for_number(
                save_spec["number"], suffix=save_spec["suffix"],
                wavelength_nm=task.laser_wavelength_nm, exposure_us=task.camera.exposure_us,
                roi_width=task.camera.roi_width, roi_height=task.camera.roi_height,
                objective_id=objective_id,
                z_scan_enabled=z_config.enabled, z_scan_step_nm=save_spec["z_scan_step_nm"],
                capture_mode="widefield",
            )
            self.sim_current_task_id = self.sim_acquisition_controller.start_widefield_acquisition(
                task, output_path=Path(save_spec["folder"]) / filename, z_scan_config=z_config,
            )
            self._widefield_running = True
            self._widefield_preparing = None
            self.update_sim_camera_action_buttons()
            return True
        except Exception as exc:
            MainWindow._finish_widefield_ui(self)
            qw.QMessageBox.warning(self, "宽场采集", str(exc))
            return False

    def _retry_widefield_cleanup(self):
        controller = self.sim_acquisition_controller
        if controller.is_busy:
            return False
        try:
            controller.retry_widefield_cleanup()
        except Exception as exc:
            qw.QMessageBox.warning(self, "宽场采集", str(exc))
            return False
        MainWindow._update_widefield_button(self)
        return True

    def _finish_widefield_ui(self):
        self._widefield_preparing = None
        self._widefield_config_snapshot = None
        self._widefield_running = False
        self.sim_acquisition_in_progress = False
        pending = MainWindow._widefield_cleanup_pending(self)
        closing = getattr(self, "_sim_stage_position_closing", False)
        self.set_sim_camera_controls_enabled(self.sim_camera_connected and not pending and not closing)
        self._set_zscan_formal_controls_enabled(not pending and not closing)
        MainWindow._set_manual_capture_inputs_enabled(self, not pending and not closing)
        self.update_sim_camera_action_buttons()
        resume = self.sim_resume_preview_after_acquisition
        self.sim_resume_preview_after_acquisition = False
        if resume and self.sim_camera_connected and not pending and not closing:
            self.start_sim_preview()

    def slot_handle_sim_widefield_status(self, status, payload):
        label = getattr(self.ui, "lbl_main_zscan_status", None)
        if label is not None:
            completed = int(payload.get("completed_layers", 0))
            total = int(payload.get("total_layers", 0))
            label.setText(f"宽场采集 {completed}/{total}")

    def slot_handle_widefield_result(self, payload):
        MainWindow._finish_widefield_ui(self)
        closing = getattr(self, "_sim_stage_position_closing", False)
        if closing and (not payload.get("cleanup_only") or not payload.get("message")):
            self._close_retry_started_at = None
            self._close_retry_timeout_reported = False
            MainWindow._schedule_close_retry(self, delay_ms=0)
        if payload.get("cleanup_only"):
            if payload.get("message"):
                qw.QMessageBox.warning(self, "宽场采集", f"清理失败，请重试关光。\n{payload['message']}")
            return
        result = payload["result"]
        self.sim_last_widefield_result = result
        title = {"complete": "宽场采集完成", "cancelled": "宽场采集已取消"}.get(result.status, "宽场采集失败")
        text = f"{title}（{result.completed_layers}/{result.total_layers}）"
        label = getattr(self.ui, "lbl_main_zscan_status", None)
        if label is not None:
            label.setText(text)
        message = "\n".join(part for part in (
            text, *result.output_paths, result.message, _zscan_return_message(result),
        ) if part)
        if not closing:
            dialog = qw.QMessageBox.warning if result.status == "failed" else qw.QMessageBox.information
            dialog(self, "宽场采集", message)
        else:
            print(message)

    def trigger_sim_raw_9frame_acquisition(self, trigger_source="manual"):
        return MainWindow.trigger_sim_formal_acquisition(
            self,
            trigger_source=trigger_source,
            raw_only=True,
        )

    # 正式 SIM 采集会先停止 live preview，再把当前 UI/config 快照交给后台 controller。
    def trigger_sim_formal_acquisition(self, trigger_source="manual", raw_only=False):
        if MainWindow._block_during_sim_alignment(self):
            return False
        if MainWindow._sim_runtime_busy(self):
            print(f"SIM acquisition blocked ({trigger_source}): SIM hardware is busy.")
            return False
        if self.sim_acquisition_in_progress:
            print("SIM acquisition skipped because another acquisition is still running.")
            return
        # 手动 Z-Scan 移动/对焦正在后台运行时，禁止启动 SIM9 采集（共用 stage/相机/SLM/DAQ）。
        if getattr(self, "_zscan_move_in_progress", False):
            qw.QMessageBox.information(
                self,
                "Z-Scan",
                "Z-Scan is running. Please wait for it to finish before starting SIM9 acquisition.",
            )
            return
        z_scan_mode = classify_sim_z_scan_acquisition(
            self.sim_app_config.z_scan,
            raw_only=bool(raw_only),
        )
        if z_scan_mode == "blocked_z_stack":
            message = (
                "Enable Z-Scan is on while Select Focus Plane is off. "
                "This Z-stack mode is available only from the manual SIM9 frames button; "
                "the MCU/reconstruction task was blocked before any hardware action."
            )
            update_runtime = getattr(self, "update_sim_runtime_status_widgets", None)
            if callable(update_runtime):
                update_runtime(
                    "z_stack_mcu_blocked",
                    {"trigger_source": str(trigger_source), "message": message},
                )
            print(f"SIM acquisition blocked ({trigger_source}): {message}")
            qw.QMessageBox.information(self, "Z-Scan", message)
            return
        # 正式采集前必须先关找样品激光：SIM9 波形自己驱动激光线，且 set_line 整 port 写
        # 绝不能与波形并存。此处只关光不清空 immediate RO 列表，采集后仍可继续找样品。
        stop_immediate = getattr(self, "stop_immediate_live_mode", None)
        if callable(stop_immediate):
            stop_immediate(reset_dropdown=False)
        # 硬互锁：若找样品激光未能关闭（DAQ 拉低失败、状态仍 active/pending），绝不能启动
        # SIM9 波形（set_line 整 port 与波形并存会破坏 TTL/时序）。中止采集并提示检查 DAQ。
        active_or_pending = getattr(self, "_immediate_live_active_or_pending", None)
        if callable(active_or_pending) and active_or_pending():
            qw.QMessageBox.warning(
                self,
                "SIM SLM",
                "找样品激光未能关闭（DAQ 拉低失败），已中止 SIM9 采集以避免与采集波形冲突。请检查 DAQ 连接后重试。",
            )
            return
        select_none = getattr(self, "_select_immediate_ro_none_without_clearing", None)
        if callable(select_none):
            select_none()
        self.sync_sim_camera_config_from_ui(save_to_disk=False)
        if not MainWindow._sim_runtime_ready(
            self, lambda: MainWindow.trigger_sim_formal_acquisition(self, trigger_source=trigger_source, raw_only=raw_only)
        ):
            return
        if not getattr(self, "sim_slm_connected", False):
            qw.QMessageBox.information(
                self,
                "SIM SLM",
                "Please connect the SLM before starting SIM acquisition.",
            )
            return
        try:
            repertoire_profile = self.sim_acquisition_controller.require_slm_repertoire()
        except Exception as exc:
            qw.QMessageBox.warning(self, "SIM SLM", str(exc))
            return False
        self.sim_preview_restart_timer.stop()
        original_preview_requested = bool(getattr(self, "sim_preview_requested", False))
        original_restart_requested = bool(getattr(self, "sim_preview_restart_requested", False))
        preview_should_resume = bool(
            getattr(self, "sim_preview_requested", self.sim_preview_active or self.sim_preview_restart_requested)
        )
        self.sim_resume_preview_after_acquisition = (
            preview_should_resume
        )
        self.sim_preview_requested = False
        self.sim_preview_restart_requested = False
        if self.sim_preview_active or self.sim_preview_stop_in_progress:
            if not self.stop_sim_preview(wait=True):
                self.sim_resume_preview_after_acquisition = False
                self.sim_preview_requested = original_preview_requested
                self.sim_preview_restart_requested = original_restart_requested
                qw.QMessageBox.warning(
                    self,
                    "SIM Preview",
                    "SIM preview is still stopping. Please retry after it stops.",
                )
                return
        self.sim_acquisition_in_progress = True
        self.update_sim_camera_action_buttons()
        self.set_sim_camera_controls_enabled(False)
        set_zscan_controls = getattr(self, "_set_zscan_formal_controls_enabled", None)
        if callable(set_zscan_controls):
            set_zscan_controls(False)
        self.sim_current_task_id = ""
        try:
            if raw_only and z_scan_mode != "z_stack":
                ensure_raw_save = getattr(self, "ensure_sim_raw_stack_save_worker", None)
                disconnect_reconstruction = getattr(self, "disconnect_sim_reconstruction_worker_from_controller", None)
                connect_raw_save = getattr(self, "connect_sim_raw_stack_save_worker_to_controller", None)
                if callable(ensure_raw_save):
                    ensure_raw_save()
                if callable(disconnect_reconstruction):
                    disconnect_reconstruction()
                if callable(connect_raw_save):
                    connect_raw_save()
            elif raw_only:
                disconnect_reconstruction = getattr(self, "disconnect_sim_reconstruction_worker_from_controller", None)
                disconnect_raw_save = getattr(self, "disconnect_sim_raw_stack_save_worker_from_controller", None)
                if callable(disconnect_reconstruction):
                    disconnect_reconstruction()
                if callable(disconnect_raw_save):
                    disconnect_raw_save()
            else:
                disconnect_raw_save = getattr(self, "disconnect_sim_raw_stack_save_worker_from_controller", None)
                connect_reconstruction = getattr(self, "connect_sim_reconstruction_worker_to_controller", None)
                if callable(disconnect_raw_save):
                    disconnect_raw_save()
                if callable(connect_reconstruction):
                    connect_reconstruction()
            self.sim_current_acquisition_raw_only = bool(raw_only)
            app_config_snapshot = app_config_from_dict(app_config_to_dict(self.sim_app_config))
            task = SimTaskConfig(
                laser_wavelength_nm=app_config_snapshot.selected_laser_nm,
                mask_radius_mm=float(repertoire_profile.mask_radius_mm),
                pattern_files=list(app_config_snapshot.pattern_files),
                running_order_name=self.sim_app_config.selected_running_order,
                camera=app_config_snapshot.camera,
                timing=app_config_snapshot.timing,
            )
            start_kwargs = {
                "prepare_running_order": True,
                "initialize_hardware": True,
                "apply_daq_config": True,
                "apply_camera_config": True,
                "z_scan_config": app_config_snapshot.z_scan,
                "z_scan_enabled": z_scan_mode == "autofocus",
                "reconstruction_config": app_config_snapshot.reconstruction,
            }
            series_save_spec = None
            series_paths = (None, None)
            reserve_series_spec = getattr(self, "_reserve_next_sim_save_spec", None)
            build_series_paths = getattr(self, "_sim_z_scan_series_output_paths", None)
            if z_scan_mode in {"z_stack", "autofocus"} and callable(reserve_series_spec) and callable(build_series_paths):
                series_save_spec = reserve_series_spec(
                    z_scan_config=app_config_snapshot.z_scan,
                    mask_radius_mm=task.mask_radius_mm,
                )
                series_paths = build_series_paths(
                    series_save_spec,
                    kind="zstack" if z_scan_mode == "z_stack" else "zfocus",
                    app_config=app_config_snapshot,
                )
            if raw_only:
                raw_reconstruction_config = copy.copy(app_config_snapshot.reconstruction)
                raw_reconstruction_config.enabled = False
                start_kwargs["reconstruction_config"] = raw_reconstruction_config
            acquisition_timing = {
                "start_perf": time.perf_counter(),
                "laser_wavelength_nm": int(app_config_snapshot.selected_laser_nm),
                "exposure_us": int(app_config_snapshot.camera.exposure_us),
            }
            if raw_only and z_scan_mode != "z_stack":
                self._sim_raw_acquisition_pending = dict(acquisition_timing)

            if z_scan_mode == "z_stack":
                if series_paths[0] is None:
                    raise RuntimeError("Unable to reserve a Z-stack output path before acquisition.")
                self.sim_current_task_id = self.sim_acquisition_controller.start_z_stack_acquisition(
                    task,
                    output_path=series_paths[0],
                    position_output_directory=Path(series_paths[0]).parent,
                    raw_output_path=series_paths[0],
                    z_scan_config=app_config_snapshot.z_scan,
                    prepare_running_order=True,
                    initialize_hardware=True,
                    apply_daq_config=True,
                    apply_camera_config=True,
                )
                self._sim_z_stack_acquisition_pending = {
                    **acquisition_timing,
                    "task_id": self.sim_current_task_id,
                    "requested_output_path": str(series_paths[0]),
                    "layers": int(app_config_snapshot.z_scan.num_steps) + 1,
                }
            else:
                if z_scan_mode == "autofocus" and series_paths[0] is not None:
                    start_kwargs["focus_output_path"] = series_paths[0]
                    start_kwargs["focus_csv_path"] = series_paths[1]
                    start_kwargs["position_output_directory"] = Path(series_paths[0]).parent
                    start_kwargs["raw_output_path"] = MainWindow._sim_raw_output_path_for_spec(
                        self, series_save_spec, app_config_snapshot
                    )
                self.sim_current_task_id = self.sim_acquisition_controller.start_single_acquisition(
                    task,
                    **start_kwargs,
                )
            if raw_only and z_scan_mode != "z_stack":
                assign_raw_spec = getattr(self, "_assign_sim_raw_save_spec_to_task", None)
                if series_save_spec is not None and callable(assign_raw_spec):
                    assign_raw_spec(self.sim_current_task_id, series_save_spec)
                else:
                    reserve_raw_path = getattr(self, "_reserve_sim_raw_save_path_for_task", None)
                    if callable(reserve_raw_path):
                        reserve_raw_path(
                            self.sim_current_task_id,
                            z_scan_config=app_config_snapshot.z_scan,
                        )
            print(f"SIM acquisition started from {trigger_source}: {self.sim_current_task_id}")
        except Exception as e:
            self.sim_acquisition_in_progress = False
            clear_raw_path = getattr(self, "_clear_sim_raw_pending_save_path", None)
            if callable(clear_raw_path):
                clear_raw_path(getattr(self, "sim_current_task_id", ""))
            restore_routing = getattr(self, "_restore_sim_post_acquisition_routing_after_raw_only", None)
            if callable(restore_routing):
                restore_routing()
            self.update_sim_camera_action_buttons()
            self.set_sim_camera_controls_enabled(self.sim_camera_connected)
            if callable(set_zscan_controls):
                set_zscan_controls(True)
            print(f"SIM acquisition start failed ({trigger_source}): {str(e)}")
            if self.sim_resume_preview_after_acquisition and self.sim_camera_connected:
                self.sim_resume_preview_after_acquisition = False
                self.start_sim_preview()
            qw.QMessageBox.warning(self, "SIM Acquisition Error", str(e))

    def apply_sim_camera_runtime_capabilities(self, payload, save_to_disk=False):
        payload = dict(payload or {})
        if not hasattr(self, "sim_app_config"):
            return
        camera = self.sim_app_config.camera

        sensor_width = payload.get("sensor_width")
        sensor_height = payload.get("sensor_height")
        if sensor_width is not None and sensor_height is not None:
            try:
                self.sim_camera_sensor_size = (
                    max(1, int(sensor_width)),
                    max(1, int(sensor_height)),
                )
            except (TypeError, ValueError):
                pass

        roi_step_px = payload.get("roi_step_px")
        if roi_step_px is not None:
            try:
                self.sim_camera_roi_step_px = max(1, int(roi_step_px))
            except (TypeError, ValueError):
                pass

        roi_size_presets = payload.get("roi_size_presets")
        normalized_presets = []
        for preset in roi_size_presets or []:
            try:
                width, height = preset
                normalized_presets.append((max(1, int(width)), max(1, int(height))))
            except (TypeError, ValueError):
                continue
        if normalized_presets:
            self.sim_camera_size_presets = tuple(normalized_presets)
        elif sensor_width is not None and sensor_height is not None:
            sensor_size = MainWindow.current_sim_camera_sensor_size(self)
            self.sim_camera_size_presets = build_sim_camera_size_presets(
                sensor_size[0],
                sensor_size[1],
            )

        applied_roi = payload.get("applied_roi")
        if isinstance(applied_roi, dict):
            camera.roi_x = int(applied_roi.get("x", camera.roi_x))
            camera.roi_y = int(applied_roi.get("y", camera.roi_y))
            camera.roi_width = int(applied_roi.get("width", camera.roi_width))
            camera.roi_height = int(applied_roi.get("height", camera.roi_height))
        else:
            camera.roi_width, camera.roi_height, camera.roi_x, camera.roi_y = normalize_sim_camera_roi(
                camera.roi_width,
                camera.roi_height,
                camera.roi_x,
                camera.roi_y,
                sensor_size=MainWindow.current_sim_camera_sensor_size(self),
                step_px=MainWindow.current_sim_camera_roi_step_px(self),
                presets=MainWindow.current_sim_camera_size_presets(self),
            )

        ui = getattr(self, "ui", None)
        if ui is not None and hasattr(ui, "cmb_sCMOS_imageSize"):
            MainWindow.refresh_sim_camera_size_choices(
                self,
                selected_size=(camera.roi_width, camera.roi_height),
            )
        sync_roi_controls = getattr(self, "sync_sim_camera_roi_position_controls", None)
        if callable(sync_roi_controls):
            sync_roi_controls()
        elif ui is not None and hasattr(ui, "spb_sCMOS_ROI_X") and hasattr(ui, "spb_sCMOS_ROI_Y"):
            MainWindow.sync_sim_camera_roi_position_controls(self)

        if save_to_disk:
            save_app_config(self.sim_app_config, self.sim_app_config.config_path)
        refresh_summary = getattr(self, "refresh_sim_settings_summary", None)
        if callable(refresh_summary):
            refresh_summary()

    def update_sim_runtime_timing_from_payload(self, payload):
        payload = dict(payload or {})
        self.sim_runtime_timing_snapshot = payload
        if payload.get("applied_bit_depth") is not None and hasattr(self, "sim_app_config"):
            self.sim_app_config.camera.bit_depth = int(payload["applied_bit_depth"])
        roi_capability_keys = {
            "applied_roi",
            "sensor_width",
            "sensor_height",
            "roi_step_px",
            "roi_size_presets",
        }
        if roi_capability_keys.intersection(payload):
            MainWindow.apply_sim_camera_runtime_capabilities(self, payload, save_to_disk=False)
        supported_bit_depths = payload.get("supported_bit_depths")
        if supported_bit_depths:
            MainWindow.refresh_sim_camera_bit_depth_choices(self, supported_bit_depths)
        else:
            self.refresh_sim_settings_summary()

    def apply_connected_sim_camera_config(self, camera_config=None):
        if (MainWindow._manual_capture_owns_hardware(self)
                or not getattr(self, "sim_camera_connected", False)
                or getattr(self, "_sim_camera_disconnecting", False)):
            return {}
        controller = getattr(self, "sim_acquisition_controller", None)
        if controller is None:
            return {}
        camera_config = camera_config if camera_config is not None else self.sim_app_config.camera
        backend = getattr(self.sim_app_config, "backend", None)
        # 仿真与旧测试 adapter 是纯内存调用，保留原同步返回契约；真实 SDK
        # 走 ``apply_connected_sim_camera_config_async``，不在 GUI 线程调用。
        if (
            MainWindow._async_sim_hardware_available(self)
            and backend is not None
            and not bool(getattr(backend, "simulation_mode", True))
        ):
            self._start_sim_camera_config_apply(camera_config)
            return {}
        result = controller.apply_camera_config(camera_config) or {}
        payload = {
            "camera_config": dict(getattr(camera_config, "__dict__", {})),
            **dict(result),
        }
        MainWindow.update_sim_runtime_timing_from_payload(self, payload)
        return dict(result)

    def _start_sim_camera_config_apply(self, camera_config, on_finished=None, on_error=None):
        if (MainWindow._manual_capture_owns_hardware(self)
                or getattr(self, "_sim_camera_disconnecting", False)
                or getattr(self, "_sim_camera_apply_thread", None) is not None):
            return False
        config_snapshot = copy.copy(camera_config)
        controller = self.sim_acquisition_controller

        def _fn():
            result = controller.apply_camera_config(config_snapshot) or {}
            return {"camera_config": dict(getattr(config_snapshot, "__dict__", {})), **dict(result)}

        thread = QThread(self)
        worker = _ConnectWorker(_fn)
        worker.moveToThread(thread)
        self._sim_camera_apply_thread = thread
        self._sim_camera_apply_worker = worker
        MainWindow._update_widefield_button(self)

        def _success(payload):
            MainWindow.update_sim_runtime_timing_from_payload(self, payload)
            if callable(on_finished):
                on_finished(config_snapshot, payload)

        def _error(message):
            print(f"SIM camera config apply failed: {message}")
            if callable(on_error):
                on_error(str(message))

        def _finished():
            thread.quit()
            QTimer.singleShot(
                0,
                lambda thread=thread: MainWindow._poll_sim_camera_apply_thread_finished(self, thread),
            )

        bridge_parent = self if isinstance(self, QObject) else None
        bridge = _GuiCallbackBridge(
            on_success=_success,
            on_error=_error,
            on_finished=_finished,
            parent=bridge_parent,
        )
        self._sim_camera_apply_bridge = bridge
        worker.signal_success.connect(bridge.slot_success)
        worker.signal_error.connect(bridge.slot_error)
        worker.signal_finished.connect(bridge.slot_finished)
        worker.signal_finished.connect(thread.quit, Qt.DirectConnection)
        thread.finished.connect(worker.deleteLater)
        thread.started.connect(worker.run)
        thread.start()
        return True

    def _poll_sim_camera_apply_thread_finished(self, thread):
        if getattr(self, "_sim_camera_apply_thread", None) is not thread:
            return
        if thread.isRunning():
            QTimer.singleShot(
                0,
                lambda thread=thread: MainWindow._poll_sim_camera_apply_thread_finished(self, thread),
            )
            return
        MainWindow._on_sim_camera_apply_finished(self, thread)

    def _on_sim_camera_apply_finished(self, thread):
        if getattr(self, "_sim_camera_apply_thread", None) is not thread:
            return
        self._sim_camera_apply_thread = None
        self._sim_camera_apply_worker = None
        self._sim_camera_apply_bridge = None
        thread.deleteLater()
        self.update_sim_camera_action_buttons()
        MainWindow._update_widefield_button(self)
        MainWindow._complete_immediate_preview_pending(self)
        MainWindow._update_single_capture_button(self)

    def slot_handle_sim_acquisition_status(self, status, payload):
        if status in {"widefield_starting", "widefield_layer_accepted"}:
            MainWindow.slot_handle_sim_widefield_status(self, status, payload)
        update_runtime = getattr(self, "update_sim_runtime_status_widgets", None)
        if callable(update_runtime):
            update_runtime(status, payload)
        if status == "slm_repertoire_invalid":
            MainWindow._clear_sim_slm_repertoire_widgets(self)
            label = getattr(self.ui, "lbl_SLM_status", None)
            if label is not None:
                label.setToolTip(str(payload.get("message", "")))
            print(f"SIM acquisition status: {status} {payload}")
        elif status in {"slm_repertoire_ready", "slm_disconnected"}:
            MainWindow._refresh_sim_repertoire_widgets(self)
            print(f"SIM acquisition status: {status} {payload}")
        elif status == "acquisition_starting":
            self._zscan_last_return_failure_message = ""
            task_id = payload.get("task_id", "")
            if task_id:
                self.sim_current_task_id = task_id
            print(f"SIM acquisition status: {status} {payload}")
        elif status == "camera_config_applied":
            MainWindow.update_sim_runtime_timing_from_payload(self, payload)
            print(f"SIM acquisition status: {status} {payload}")
        elif status == "running_order_selected":
            running_order_name = str(payload.get("running_order_name", ""))
            if running_order_name:
                self.sim_app_config.selected_running_order = running_order_name
                refresh_summary = getattr(self, "refresh_sim_settings_summary", None)
                if callable(refresh_summary):
                    refresh_summary()
            print(f"SIM acquisition status: {status} {payload}")
        elif status in {"acquisition_complete", "acquisition_cancelled", "patterns_prepared", "camera_connected", "frame_captured", "slm_connected", "slm_disconnected", "daq_config_applied"}:
            print(f"SIM acquisition status: {status} {payload}")
        elif status == "running_order_restore_warning":
            print(f"SIM acquisition status: {status} {payload}")
        elif status in {
            "z_scan_return_starting",
            "z_scan_returned",
            "z_scan_return_failed",
            "pre_capture_check", "capture_monitor", "post_capture_check", "position_check_passed",
            "pre_check", "capture", "post_check", "position_passed",
        }:
            MainWindow._on_zscan_status(self, status, payload)
        elif status in {
            "z_position_report_ready", "z_position_report_saved", "z_position_report_failed",
            "z_position_report_finalizing", "z_position_completed_batch_preserved",
        }:
            label = getattr(self.ui, "lbl_main_zscan_status", None)
            if label is not None:
                details = [str(payload[key]) for key in ("message", "error", "output_directory") if payload.get(key)]
                for key in ("errors", "output_paths", "saved_image_paths"):
                    details.extend(str(value) for value in payload.get(key, []) if value)
                label.setText({
                    "z_position_report_ready": "Z 位置报告已准备",
                    "z_position_report_saved": "Z 位置报告已保存",
                    "z_position_report_failed": "Z 位置报告保存失败",
                    "z_position_report_finalizing": "正在保存 Z 位置报告…",
                    "z_position_completed_batch_preserved": "完整 SIM9 已保留；采集已终止",
                }[status])
                label.setToolTip("\n".join(dict.fromkeys(details)))
            print(f"SIM acquisition status: {status} {payload}")
        elif status == "camera_timing_fallback_warning":
            # 非阻塞告警：camera_config_applied payload 已让 Summary 显示具体回退原因；
            # 此处只写运行日志，避免正式采集 worker 被模态弹窗打断。
            print(f"SIM acquisition status: {status} {payload}")
        elif status == "focus_diagnostics_warning":
            message = str(payload.get("message", "Autofocus diagnostics could not be saved."))
            print(f"SIM acquisition status: {status} {payload}")
            qw.QMessageBox.warning(self, "Z-Scan Diagnostics", message.splitlines()[0])
        elif status == "focus_diagnostics_saved":
            print(f"SIM acquisition status: {status} {payload}")

    def slot_handle_sim_z_scan_progress(self, step_index, total_steps, z_um, focus_score):
        print(
            "SIM z-scan progress: "
            f"{int(step_index)}/{int(total_steps)} z={float(z_um):.3f} um score={float(focus_score):.3f}"
        )

    def slot_handle_sim_z_scan_complete(self, best_z_um, focus_curve):
        print(f"SIM z-scan complete: best_z={float(best_z_um):.3f} um, points={len(focus_curve or [])}")
        MainWindow._update_sim_cached_stage_position(self, best_z_um)

    def slot_handle_sim_z_stack_progress(self, payload):
        payload = dict(payload or {})
        update_runtime = getattr(self, "update_sim_runtime_status_widgets", None)
        if callable(update_runtime):
            update_runtime("z_stack_progress", payload)
        print(f"SIM Z-stack progress: {payload}")

    def slot_handle_sim_z_stack_result(self, result):
        """Handle the lightweight multi-plane result without entering reconstruction."""
        self.sim_last_z_stack_result = result
        task_id = str(getattr(result, "task_id", self.sim_current_task_id) or "")
        status = str(getattr(result, "status", "failed"))
        completed_layers = int(getattr(result, "completed_layers", 0))
        total_layers = int(getattr(result, "total_layers", 0))
        output_paths = tuple(str(path) for path in (getattr(result, "output_paths", ()) or ()))
        return_outcome = _zscan_return_outcome_payload(result)
        self.sim_current_task_id = task_id
        update_runtime = getattr(self, "update_sim_runtime_status_widgets", None)
        if callable(update_runtime):
            update_runtime(
                f"z_stack_{status}",
                {
                    "task_id": task_id,
                    "completed_layers": completed_layers,
                    "total_layers": total_layers,
                    "output_paths": list(output_paths),
                    "message": str(getattr(result, "message", "")),
                    "return_outcome": return_outcome,
                },
            )
        self.poll_sim_stage_position(force=True)

        if status == "complete":
            self.sim_acquisition_in_progress = False
            self.update_sim_camera_action_buttons()
            self.set_sim_camera_controls_enabled(self.sim_camera_connected)
            set_zscan_controls = getattr(self, "_set_zscan_formal_controls_enabled", None)
            if callable(set_zscan_controls):
                set_zscan_controls(True)
            pending = dict(getattr(self, "_sim_z_stack_acquisition_pending", {}) or {})
            self._sim_z_stack_acquisition_pending = {}
            restore_routing = getattr(self, "_restore_sim_post_acquisition_routing_after_raw_only", None)
            if callable(restore_routing):
                restore_routing()
            elapsed_text = ""
            if pending.get("start_perf") is not None:
                elapsed_s = max(0.0, time.perf_counter() - float(pending["start_perf"]))
                elapsed_text = f"\nTotal time: {elapsed_s:.2f} s"
            saved_text = output_paths[0] if output_paths else "(no output path reported)"
            return_text = _zscan_return_message(result)
            return_line = f"\n{return_text}" if return_text else ""
            qw.QMessageBox.information(
                self,
                "SIM Z-Stack",
                f"Z-stack acquisition completed: {completed_layers}/{total_layers} layers."
                f"{elapsed_text}\nSaved to: {saved_text}{return_line}",
            )
            if self.sim_resume_preview_after_acquisition and self.sim_camera_connected:
                self.sim_resume_preview_after_acquisition = False
                self.start_sim_preview()
        elif status == "cancelled" and output_paths:
            return_text = _zscan_return_message(result)
            return_line = f"\n{return_text}" if return_text else ""
            qw.QMessageBox.information(
                self,
                "SIM Z-Stack Cancelled",
                f"Cancelled after {completed_layers}/{total_layers} layers.\n"
                f"Completed layers were saved to: {output_paths[0]}{return_line}",
            )

    def slot_handle_sim_acquisition_ready(self, payload):
        self.sim_acquisition_in_progress = False
        self.update_sim_camera_action_buttons()
        self.set_sim_camera_controls_enabled(self.sim_camera_connected)
        set_zscan_controls = getattr(self, "_set_zscan_formal_controls_enabled", None)
        if callable(set_zscan_controls):
            set_zscan_controls(True)
        payload = dict(payload or {})
        task_id = payload.get("task_id", self.sim_current_task_id)
        self.sim_current_task_id = task_id
        return_text = _zscan_return_message(payload)
        if return_text:
            ui = getattr(self, "ui", None)
            status_label = getattr(ui, "lbl_main_zscan_status", None)
            if status_label is not None:
                status_label.setText(f"Z-Scan complete. {return_text}")
        update_runtime = getattr(self, "update_sim_runtime_status_widgets", None)
        raw_only = bool(getattr(self, "sim_current_acquisition_raw_only", False))
        if raw_only:
            pending = getattr(self, "_sim_raw_acquisition_pending", {}) or {}
            self.sim_last_raw_acquisition_summary = {
                "task_id": task_id,
                "stack_shape": payload.get("stack_shape", []),
                "stack_dtype": payload.get("stack_dtype", ""),
                "laser_wavelength_nm": pending.get("laser_wavelength_nm"),
                "exposure_us": pending.get("exposure_us"),
                "start_perf": pending.get("start_perf"),
            }
        if callable(update_runtime):
            update_runtime(
                "acquisition_complete",
                {
                    "task_id": task_id,
                    "stack_shape": payload.get("stack_shape", []),
                    "stack_dtype": payload.get("stack_dtype", ""),
                    "metadata": dict(payload.get("metadata", {}) or {}),
                },
            )
            if raw_only:
                finished_task_ids = getattr(self, "sim_raw_stack_save_finished_task_ids", set())
                if task_id not in finished_task_ids:
                    update_runtime("raw_stack_saving", {"task_id": task_id})
            else:
                update_runtime("reconstruction_starting", {"task_id": task_id})
        print(f"SIM acquisition ready: {task_id}")
        restore_routing = getattr(self, "_restore_sim_post_acquisition_routing_after_raw_only", None)
        if callable(restore_routing):
            restore_routing()
        if self.sim_resume_preview_after_acquisition and self.sim_camera_connected:
            self.sim_resume_preview_after_acquisition = False
            self.start_sim_preview()

    def slot_handle_sim_reconstruction_ready(self, result):
        self.sim_last_reconstruction_result = result
        task_id = getattr(result, "task_id", self.sim_current_task_id)
        self.sim_current_task_id = task_id
        preview = getattr(result, "preview_image", None)
        shape = list(getattr(preview, "shape", [])) if preview is not None else []
        update_runtime = getattr(self, "update_sim_runtime_status_widgets", None)
        if callable(update_runtime):
            update_runtime("reconstruction_complete", {"task_id": task_id, "preview_shape": shape})
        print(f"SIM reconstruction ready: {task_id} shape={shape}")

    def slot_handle_sim_reconstruction_failed(self, task_id, message):
        self.sim_last_reconstruction_result = None
        update_runtime = getattr(self, "update_sim_runtime_status_widgets", None)
        if callable(update_runtime):
            update_runtime("reconstruction_failed", {"task_id": task_id})
        print(f"SIM reconstruction failed: {task_id} {message}")
        message_lines = str(message).splitlines()
        display_message = message_lines[0] if message_lines else "SIM reconstruction failed."
        qw.QMessageBox.warning(self, "SIM Reconstruction Error", display_message)

    def slot_handle_sim_raw_stack_saved(self, task_id, path):
        task_id = str(task_id)
        path = str(path)
        self._clear_sim_raw_pending_save_path(task_id)
        finished_task_ids = getattr(self, "sim_raw_stack_save_finished_task_ids", None)
        if finished_task_ids is None:
            finished_task_ids = set()
            self.sim_raw_stack_save_finished_task_ids = finished_task_ids
        finished_task_ids.add(task_id)
        update_runtime = getattr(self, "update_sim_runtime_status_widgets", None)
        if callable(update_runtime):
            update_runtime("raw_stack_saved", {"task_id": task_id, "path": path})
        labels = getattr(self, "sim_runtime_status_labels", {})
        status_label = labels.get("reconstruction") if hasattr(labels, "get") else None
        if status_label is not None:
            status_label.setToolTip(path)
        print(f"SIM raw stack saved: {path}")
        summary = getattr(self, "sim_last_raw_acquisition_summary", None) or {}
        matched = summary.get("task_id") == task_id
        shape = summary.get("stack_shape") if matched else None
        # 第一行：完成提示 + 总耗时
        first_line = "SIM9 帧采集已完成。"
        start_perf = summary.get("start_perf") if matched else None
        if start_perf is not None:
            elapsed_s = max(0.0, time.perf_counter() - float(start_perf))
            first_line += f"  总耗时: {elapsed_s:.2f} s"
        message_lines = [first_line]
        # 第二行：图像格式 + 曝光 + 波长
        detail_parts = []
        if shape and len(shape) >= 3:
            size_text = f"{int(shape[2])}X{int(shape[1])}"
            dtype_str = str(summary.get("stack_dtype") or "")
            bits = None
            if dtype_str:
                try:
                    bits = int(np.dtype(dtype_str).itemsize) * 8
                except (TypeError, ValueError):
                    bits = None
            if bits:
                size_text += f"（{bits}位）"
            detail_parts.append(f"图像格式: {size_text}")
        if matched and summary.get("exposure_us"):
            detail_parts.append(f"曝光时间: {float(summary['exposure_us']) / 1000.0:g} ms")
        if matched and summary.get("laser_wavelength_nm"):
            detail_parts.append(f"激光波长: {int(summary['laser_wavelength_nm'])} nm")
        if detail_parts:
            message_lines.append(", ".join(detail_parts))
        # 末行：保存路径
        message_lines.append(f"保存路径: {path}")

        self._show_sim_raw_stack_saved_dialog(message_lines)

    def _show_sim_raw_stack_saved_dialog(self, message_lines):
        try:
            dialog = qw.QDialog(self)
        except RuntimeError:
            dialog = qw.QDialog()
        dialog.setWindowTitle("SIM9 帧采集")
        font_size_pt = 13
        chinese_font = QFont("Microsoft YaHei", font_size_pt)
        ascii_font = QFont("Arial", font_size_pt)
        dialog.setFont(chinese_font)

        main_layout = qw.QVBoxLayout(dialog)
        content_layout = qw.QHBoxLayout()
        icon_label = qw.QLabel(dialog)
        icon_label.setFont(chinese_font)
        icon_size = dialog.style().pixelMetric(qw.QStyle.PM_MessageBoxIconSize, None, dialog)
        icon_pixmap = dialog.style().standardIcon(qw.QStyle.SP_MessageBoxInformation).pixmap(
            icon_size, icon_size
        )
        icon_label.setPixmap(icon_pixmap)
        icon_label.setAlignment(Qt.AlignTop)

        plain_text = "\n".join(message_lines)
        text_label = qw.QLabel(dialog)
        text_label.setObjectName("sim_raw_stack_saved_message_label")
        text_label.setFont(chinese_font)
        text_label.setTextFormat(Qt.RichText)
        text_label.setText(self._sim_dialog_message_to_html(message_lines, font_size_pt))
        text_label.setProperty("sim_plain_text", plain_text)
        text_label.setWordWrap(False)
        text_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        longest_px = max(
            (
                self._measure_sim_dialog_line_width(line, chinese_font, ascii_font)
                for line in message_lines
            ),
            default=0,
        )
        right_padding_px = 96
        if longest_px > 0:
            text_label.setMinimumWidth(longest_px + right_padding_px)
            dialog.setMinimumWidth(longest_px + icon_size + right_padding_px + 80)

        content_layout.addWidget(icon_label)
        content_layout.addWidget(text_label)
        main_layout.addLayout(content_layout)

        button_box = qw.QDialogButtonBox(qw.QDialogButtonBox.Ok, dialog)
        button_box.setFont(ascii_font)
        for button in button_box.buttons():
            button.setFont(ascii_font)
        button_box.accepted.connect(dialog.accept)
        main_layout.addWidget(button_box)
        dialog.exec_()

    @staticmethod
    def _sim_dialog_message_to_html(message_lines, font_size_pt):
        html_lines = []
        for line in message_lines:
            html_lines.append(
                '<div style="white-space: nowrap;">'
                + MainWindow._sim_dialog_line_to_html(line, font_size_pt)
                + "</div>"
            )
        return '<html><body style="margin:0;">' + "".join(html_lines) + "</body></html>"

    @staticmethod
    def _sim_dialog_line_to_html(line, font_size_pt):
        if not line:
            return ""
        segments = []
        current_is_ascii = ord(line[0]) < 128
        current_chars = []
        for char in line:
            char_is_ascii = ord(char) < 128
            if char_is_ascii != current_is_ascii:
                segments.append((current_is_ascii, "".join(current_chars)))
                current_chars = []
                current_is_ascii = char_is_ascii
            current_chars.append(char)
        segments.append((current_is_ascii, "".join(current_chars)))

        html_segments = []
        for is_ascii, segment in segments:
            family = "Arial" if is_ascii else "Microsoft YaHei"
            escaped = html.escape(segment, quote=False)
            html_segments.append(
                f'<span style="font-family:\'{family}\'; font-size:{font_size_pt}pt;">'
                f"{escaped}</span>"
            )
        return "".join(html_segments)

    @staticmethod
    def _measure_sim_dialog_line_width(line, chinese_font, ascii_font):
        chinese_metrics = QFontMetrics(chinese_font)
        ascii_metrics = QFontMetrics(ascii_font)
        width = 0
        for char in line:
            metrics = ascii_metrics if ord(char) < 128 else chinese_metrics
            width += metrics.horizontalAdvance(char)
        return width

    def slot_handle_sim_raw_stack_save_failed(self, task_id, message):
        task_id = str(task_id)
        message = str(message)
        self._clear_sim_raw_pending_save_path(task_id)
        finished_task_ids = getattr(self, "sim_raw_stack_save_finished_task_ids", None)
        if finished_task_ids is None:
            finished_task_ids = set()
            self.sim_raw_stack_save_finished_task_ids = finished_task_ids
        finished_task_ids.add(task_id)
        update_runtime = getattr(self, "update_sim_runtime_status_widgets", None)
        if callable(update_runtime):
            update_runtime("raw_stack_save_failed", {"task_id": task_id, "message": message})
        print(f"SIM raw stack save failed: {task_id} {message}")
        message_lines = message.splitlines()
        display_message = message_lines[0] if message_lines else "SIM raw stack save failed."
        qw.QMessageBox.warning(self, "SIM9 Frames Save Error", display_message)

    def slot_handle_sim_acquisition_failed(self, task_id, message):
        self.sim_acquisition_in_progress = False
        self._sim_z_stack_acquisition_pending = {}
        self._clear_sim_raw_pending_save_path(task_id)
        restore_routing = getattr(self, "_restore_sim_post_acquisition_routing_after_raw_only", None)
        if callable(restore_routing):
            restore_routing()
        self.update_sim_camera_action_buttons()
        self.set_sim_camera_controls_enabled(self.sim_camera_connected)
        set_zscan_controls = getattr(self, "_set_zscan_formal_controls_enabled", None)
        if callable(set_zscan_controls):
            set_zscan_controls(True)
        self.sim_current_task_id = task_id
        update_runtime = getattr(self, "update_sim_runtime_status_widgets", None)
        if callable(update_runtime):
            update_runtime("acquisition_failed", {"task_id": task_id})
        print(f"SIM acquisition failed: {task_id} {message}")
        if self.sim_resume_preview_after_acquisition and self.sim_camera_connected:
            self.sim_resume_preview_after_acquisition = False
            self.start_sim_preview()
        message_lines = str(message).splitlines()
        display_message = message_lines[0] if message_lines else "SIM acquisition failed."
        appended_warning_lines = set()
        for line in message_lines[1:]:
            if "SLM may still be on z-scan RO" in line or "formal SIM running order could not be restored" in line:
                if line in appended_warning_lines:
                    continue
                appended_warning_lines.add(line)
                display_message = f"{display_message}\n{line}"
        stack_result = getattr(self, "sim_last_z_stack_result", None)
        return_warning = str(
            getattr(self, "_zscan_last_return_failure_message", "") or ""
        )
        if (
            stack_result is not None
            and str(getattr(stack_result, "task_id", "")) == str(task_id)
            and str(getattr(stack_result, "status", "")) != "complete"
        ):
            stack_return_text = _zscan_return_message(stack_result)
            if "Return failed" in stack_return_text:
                return_warning = stack_return_text
            retained_paths = tuple(
                str(path) for path in (getattr(stack_result, "output_paths", ()) or ())
            )
            if retained_paths:
                retained_text = ", ".join(retained_paths)
                if retained_text not in display_message:
                    display_message += f"\nPartial Z-stack saved to: {retained_text}"
        if return_warning and return_warning not in display_message:
            display_message += f"\n{return_warning}"
        qw.QMessageBox.warning(self, "SIM Acquisition Error", display_message)

    def slot_handle_sim_acquisition_cancelled(self, task_id, message):
        self.sim_acquisition_in_progress = False
        self._sim_z_stack_acquisition_pending = {}
        self._clear_sim_raw_pending_save_path(task_id)
        restore_routing = getattr(self, "_restore_sim_post_acquisition_routing_after_raw_only", None)
        if callable(restore_routing):
            restore_routing()
        self.update_sim_camera_action_buttons()
        self.set_sim_camera_controls_enabled(self.sim_camera_connected)
        set_zscan_controls = getattr(self, "_set_zscan_formal_controls_enabled", None)
        if callable(set_zscan_controls):
            set_zscan_controls(True)
        self.sim_current_task_id = task_id
        update_runtime = getattr(self, "update_sim_runtime_status_widgets", None)
        if callable(update_runtime):
            update_runtime("acquisition_cancelled", {"task_id": task_id})
        print(f"SIM acquisition cancelled: {task_id} {message}")
        return_warning = str(
            getattr(self, "_zscan_last_return_failure_message", "") or ""
        )
        if return_warning:
            ui = getattr(self, "ui", None)
            status_label = getattr(ui, "lbl_main_zscan_status", None)
            if status_label is not None:
                status_label.setText(f"Z-Scan cancelled. {return_warning}")
        if self.sim_resume_preview_after_acquisition and self.sim_camera_connected:
            self.sim_resume_preview_after_acquisition = False
            self.start_sim_preview()

    def collect_current_settings(self):
        """收集当前所有控件的参数值，返回字典"""
        MainWindow.commit_sim_camera_pending_widget_edits(self)
        configure_settings = {}
         # 收集所有需要保存的控件数据
        #Hardvare Connection模块

        configure_settings['spb_ringBufferCapacity'] = self.ui.spb_ringBufferCapacity.value()
        configure_settings['cmb_fastCamera'] = self.ui.cmb_fastCamera.currentIndex()
        configure_settings['cmb_singleChip'] = self.ui.cmb_singleChip.currentIndex()
        #Camera Settings模块 Fast Camera
        configure_settings['spb_pixelWidth'] = self.ui.spb_pixelWidth.value()
        configure_settings['spb_pixelHeight'] = self.ui.spb_pixelHeight.value()
        configure_settings['spb_exposureTime'] = self.ui.spb_exposureTime.value()
        configure_settings['spb_cameraGain'] = self.ui.spb_cameraGain.value()
        configure_settings['spb_frameRate'] = self.ui.spb_frameRate.value()
        configure_settings['spb_preTriggerBuffer'] = self.ui.spb_preTriggerBuffer.value()
        configure_settings['spb_postTriggerBuffer'] = self.ui.spb_postTriggerBuffer.value()
        configure_settings['spb_missEventSavePreFrames'] = self.ui.spb_missEventSavePreFrames.value()
        configure_settings['spb_fastCamera_displayGray_max']         = self.ui.spb_fastCamera_displayGray_max.value()
        configure_settings['spb_fastCamera_displayGray_max']         = self.ui.spb_fastCamera_displayGray_max.value()
        #Camera Settings模块 sCMOS
        sim_roi_width, sim_roi_height = size_from_sim_camera_label(
            self.ui.cmb_sCMOS_imageSize.currentText(),
            presets=MainWindow.current_sim_camera_size_presets(self),
        )
        configure_settings['spb_sCMOS_pixelWidth']              = sim_roi_width
        configure_settings['spb_sCMOS_pixelHeight']             = sim_roi_height
        configure_settings['spb_sCMOS_exposureTime']            = normalize_legacy_sim_exposure_setting(
            self.ui.spb_sCMOS_exposureTime.value()
        )
        #configure_settings['spb_sCMOS_frameRate']               = self.ui.spb_sCMOS_frameRate.value()
        configure_settings['spb_sCMOS_ROI_X']                   = self.ui.spb_sCMOS_ROI_X.value()
        configure_settings['spb_sCMOS_ROI_Y']                   = self.ui.spb_sCMOS_ROI_Y.value()
        configure_settings['spb_sCMOS_preTriggerBuffer']        = self.ui.spb_sCMOS_preTriggerBuffer.value()
        configure_settings['spb_sCMOS_postTriggerBuffer']       = self.ui.spb_sCMOS_postTriggerBuffer.value()

        #Capture ROI 模块
        configure_settings['spb_captureROI_X']      = self.ui.spb_captureROI_X.value()
        configure_settings['spb_captureROI_Y']      = self.ui.spb_captureROI_Y.value()
        configure_settings['spb_captureROI_width']  = self.ui.spb_captureROI_width.value()
        configure_settings['spb_captureROI_height'] = self.ui.spb_captureROI_height.value()
        #Trapped ROI 模块
        configure_settings['spb_trappedROI_X']      = self.ui.spb_trappedROI_X.value()
        configure_settings['spb_trappedROI_Y']      = self.ui.spb_trappedROI_Y.value()
        configure_settings['spb_trappedROI_width']  = self.ui.spb_trappedROI_width.value()
        configure_settings['spb_trappedROI_height'] = self.ui.spb_trappedROI_height.value()
        #Function Measurement ROI 模块
        configure_settings['spb_sCMOS_functionROI_X']      = self.functionROI_X
        configure_settings['spb_sCMOS_functionROI_Y']      = self.functionROI_Y
        configure_settings['spb_sCMOS_functionROI_width']  = self.functionROI_width
        configure_settings['spb_sCMOS_functionROI_height'] = self.functionROI_height
        #Release ROI 模块
        configure_settings['spb_releaseROI_X']      = self.ui.spb_cellFlowThroughROI_X.value()
        configure_settings['spb_releaseROI_Y']      = self.ui.spb_cellFlowThroughROI_Y.value()
        configure_settings['spb_releaseROI_width']  = self.ui.spb_cellFlowThroughROI_width.value()
        configure_settings['spb_releaseROI_height'] = self.ui.spb_cellFlowThroughROI_height.value()
        # Collected Cells ROI 模块
        configure_settings['spb_collectedCellsROI_X']         = self.ui.spb_collectedROI_X.value()
        configure_settings['spb_collectedCellsROI_Y']         = self.ui.spb_collectedROI_Y.value()
        configure_settings['spb_collectedCellsROI_width']     = self.ui.spb_collectedROI_width.value()
        configure_settings['spb_collectedCellsROI_height']    = self.ui.spb_collectedROI_height.value()

        #Trigger Control 模块
        configure_settings['spb_triggerCapture_time']       = self.ui.spb_triggerCapture_time.value()
        configure_settings['spb_triggerReleaseSort_time']   = self.ui.spb_triggerReleaseSort_time.value()
        configure_settings['spb_triggerRelease_time']       = self.ui.spb_triggerRelease_time.value()
        configure_settings['spb_triggerFunction_time']      = self.ui.spb_triggerFunction_time.value()
        #Image Processing Settings 模块
        configure_settings['spb_trapFrames']            = self.ui.spb_trapFrames.value()
        configure_settings['spb_trapBalance_Time']      = self.ui.spb_trapBalance_Time.value()
        configure_settings['spb_collectFrames']         = self.ui.spb_collectFrames.value()
        configure_settings['spb_minArea']               = self.ui.spb_minArea.value()
        configure_settings['spb_maxArea']               = self.ui.spb_maxArea.value()
        configure_settings['spb_minLenth']              = self.function_min_delta_lenth
        configure_settings['spb_maxLenth']              = self.function_max_delta_lenth
        configure_settings['spb_threshold_Bi_sCMOS']     = self.sCMOS_Bi_threshold
        configure_settings['spb_sCMOS_morphologyKernel_size'] = self.sCMOS_morphologyKernel.shape[0]
        configure_settings['spb_sCMOS_openTimes']        = self.sCMOS_openTimes
        configure_settings['spb_sCMOS_closeTimes']       = self.sCMOS_closeTimes
        configure_settings['spb_sCMOS_minArea']          = self.sCMOS_minArea
        #Binary ROI 模块
        configure_settings['spb_threshold_Bi'] = self.ui.spb_threshold_Bi.value()
        configure_settings['sim_save_folder'] = self.ui.edit_main_savePath_folder.text().strip()
        configure_settings['sim_save_suffix'] = self._sanitize_sim_save_suffix(
            self.ui.edit_main_savePath_prefix.text()
        )
        configure_settings['sim_save_start_number'] = self.ui.spb_main_savePath_startNumber.value()
        configure_settings['sim_save_next_number'] = self._coerce_sim_save_next_number(
            getattr(self, "sim_save_next_number", self.ui.spb_main_savePath_startNumber.value())
        )
        configure_settings['sim_control'] = app_config_to_dict(self.sim_app_config)

        # 添加其他需要保存的控件...
        return configure_settings

    def save_current_settings_to_default(self):
        """自动保存当前配置到 lastConfiguration.json"""
        configure_settings = self.collect_current_settings()  # 复用参数收集
        
        default_path = Path(__file__).parent / "lastConfiguration.json"
        print("保存了pppppppppp")
        try:
            with open(default_path, 'w') as f:
                json.dump(configure_settings, f, indent=4)
            print("配置已自动保存到 lastConfiguration.json")
        except Exception as e:
            print(f"自动保存失败: {str(e)}")

    def apply_loaded_sim_settings_payload(self, configure_settings, *, apply_legacy_sim_camera_settings=True):
        if MainWindow._block_during_sim_alignment(self):
            return
        sim_control_payload = configure_settings.get('sim_control')
        if sim_control_payload:
            # E3a stop-first 安全序列：Load = 重置采集。先关找样品激光并硬互锁——关光失败
            # （DAQ 拉低失败、状态仍 active/pending）则中止：不 merge、不改任何 config/UI，
            # 避免"config 已变硬件未停"中间态（load_configure_settings 期 on_sim_camera_setting_changed
            # 因 _loading 守卫 early-return，故安全序列必须在此显式补）。
            stop_immediate = getattr(self, "stop_immediate_live_mode", None)
            if callable(stop_immediate):
                stop_immediate(reset_dropdown=False)
            active_or_pending = getattr(self, "_immediate_live_active_or_pending", None)
            if callable(active_or_pending) and active_or_pending():
                qw.QMessageBox.warning(
                    self,
                    "SIM SLM",
                    "找样品激光未能关闭（DAQ 拉低失败），已中止加载 SIM 配置以避免硬件状态冲突。请检查 DAQ 后重试。",
                )
                return
            self.sim_app_config = merge_legacy_sim_control_payload(self.sim_app_config, sim_control_payload)
            save_app_config(self.sim_app_config, self.sim_app_config.config_path)
            # 先按新机器红光重建"按红光"的 UI 选项（采集/recon 波长项 + 红光下拉），
            # **必须先于下方 sync_sim_camera_controls_from_config 的 findData 回显**：否则 647 机器
            # 配置选 647 时下拉项还只有 638，findData(647) 失败回落 488（B-1 关键顺序）。
            self._apply_sim_red_laser_options(int(getattr(self.sim_app_config, "red_laser_nm", 638)))
            # B3：Load 替换了 sim_app_config（含 DAQ/Recon/Z-Scan）；把主界面三个 SIM 模块控件
            # 回填到最新配置（各 _init_* 内 blockSignals 防回环），并同步 controller DAQ / z-scan /
            # 常驻 recon worker，避免配置与控件/后端状态分裂（下次 Save 才不会用旧控件值覆盖）。
            for init_name in (
                "_init_daq_module_from_config",
                "_init_recon_module_from_config",
                "_init_zscan_module_from_config",
            ):
                init_fn = getattr(self, init_name, None)
                if callable(init_fn):
                    init_fn()
            controller = getattr(self, "sim_acquisition_controller", None)
            real_backend = bool(
                MainWindow._async_sim_hardware_available(self)
                and getattr(self.sim_app_config, "backend", None) is not None
                and not bool(getattr(self.sim_app_config.backend, "simulation_mode", True))
            )
            if controller is not None:
                if real_backend:
                    daq_snapshot = copy.copy(self.sim_app_config.daq)
                    wavelength = int(self.sim_app_config.selected_laser_nm)
                    exposure_us = int(self.sim_app_config.camera.exposure_us)

                    def _loaded_hardware_config():
                        controller.apply_daq_config(daq_snapshot)
                        controller.z_scan_config = self.sim_app_config.z_scan
                        if getattr(self, "sim_slm_connected", False):
                            return controller.select_running_order_for_task(wavelength, exposure_us)
                        return None

                    def _loaded_hardware_success(result):
                        list_immediate = getattr(controller, "list_immediate_dropdown_running_orders", None)
                        self.sim_immediate_ro_items = list(list_immediate()) if callable(list_immediate) else []
                        if result:
                            self.sim_app_config.selected_running_order = str(
                                dict(result).get("running_order_name", "")
                            )
                        self.refresh_sim_settings_summary()
                        refresh_dropdown = getattr(self, "refresh_immediate_ro_dropdown", None)
                        if callable(refresh_dropdown):
                            refresh_dropdown()

                    def _loaded_hardware_error(message):
                        print(f"SIM apply DAQ/z-scan config on load failed: {message}")

                    MainWindow._start_sim_hardware_command(
                        self,
                        _loaded_hardware_config,
                        _loaded_hardware_success,
                        _loaded_hardware_error,
                        "load hardware configuration",
                    )
                else:
                    try:
                        controller.apply_daq_config(self.sim_app_config.daq)
                        controller.z_scan_config = self.sim_app_config.z_scan
                        list_immediate = getattr(controller, "list_immediate_dropdown_running_orders", None)
                        self.sim_immediate_ro_items = list(list_immediate()) if callable(list_immediate) else []
                    except Exception as exc:
                        print(f"SIM apply DAQ/z-scan config on load failed: {exc}")
            ensure_worker = getattr(self, "ensure_sim_reconstruction_worker", None)
            if callable(ensure_worker):
                ensure_worker()  # B6：经 queued signal 下发 reconstruction 快照到常驻 worker
        elif apply_legacy_sim_camera_settings:
            self.sync_sim_camera_config_from_ui(save_to_disk=False)
        self.sync_sim_camera_controls_from_config()
        refresh_save_preview = getattr(self, "_refresh_sim_save_path_preview", None)
        if callable(refresh_save_preview):
            refresh_save_preview()
        self.refresh_sim_settings_summary()
        # E3a：加载新红光/波长后，若 SLM 已连接则按新采集波长重选正式 RO 并刷新 immediate 下拉，
        # 使 UI / config / SLM RO 三者一致（stop 已在上方完成且互锁通过）。
        if sim_control_payload and getattr(self, "sim_slm_connected", False) and not real_backend:
            try:
                self.select_current_sim_running_order(save_to_disk=False)
            except Exception as e:
                print(f"SIM SLM running order refresh on load failed: {str(e)}")
                self.sim_app_config.selected_running_order = ""
            refresh_dropdown = getattr(self, "refresh_immediate_ro_dropdown", None)
            if callable(refresh_dropdown):
                refresh_dropdown()

    def load_configure_settings(self, file_path, *, apply_legacy_sim_camera_settings=True):
        """通用配置加载逻辑"""
        if MainWindow._block_during_sim_alignment(self):
            return
        # 忙碌互锁：SIM 采集 / Z-Scan / DAQ 测试 / 设备连接进行中时拒绝加载配置，避免在硬件活动期
        # 替换 controller/SIM 配置导致 UI/config/硬件状态分裂（不做任何部分写入）。
        if self._sim_runtime_busy():
            qw.QMessageBox.information(
                self,
                "Load Config",
                "SIM 采集 / Z-Scan / DAQ 测试 / 设备连接进行中，暂不能加载配置。请稍后再试。",
            )
            return
        previous_loading_state = bool(getattr(self, "_loading_configure_settings", False))
        self._loading_configure_settings = True
        try:
            with open(file_path, 'r') as f:
                configure_settings = json.load(f)
            # 设置Hardvare Connection模块
            self.ui.cmb_fastCamera.setCurrentIndex(configure_settings.get('cmb_fastCamera', 0))
            self.ui.cmb_singleChip.setCurrentIndex(configure_settings.get('cmb_singleChip', 0))

            self.ui.spb_ringBufferCapacity.setValue(configure_settings.get('spb_ringBufferCapacity', 5000))
            # 设置Camera Settings模块 Fast Camera
            self.ui.spb_pixelWidth.setValue(configure_settings.get('spb_pixelWidth', 816))
            self.ui.spb_pixelHeight.setValue(configure_settings.get('spb_pixelHeight', 624))
            self.ui.spb_exposureTime.setValue(configure_settings.get('spb_exposureTime', 0.4))
            self.ui.spb_cameraGain.setValue(configure_settings.get('spb_cameraGain', 12))
            self.ui.spb_frameRate.setValue(configure_settings.get('spb_frameRate', 1500))
            self.ui.spb_preTriggerBuffer.setValue(configure_settings.get('spb_preTriggerBuffer', 10))
            self.ui.spb_postTriggerBuffer.setValue(configure_settings.get('spb_postTriggerBuffer', 300))
            self.ui.spb_missEventSavePreFrames.setValue(configure_settings.get('spb_missEventSavePreFrames', 300))
            self.ui.spb_fastCamera_displayGray_max.setValue(configure_settings.get('spb_fastCamera_displayGray_max', 5000))

            # 设置Camera Settings模块 sCMOS
            sim_width = configure_settings.get('spb_sCMOS_pixelWidth', DEFAULT_SIM_CAMERA_SIZE[0])
            sim_height = configure_settings.get('spb_sCMOS_pixelHeight', DEFAULT_SIM_CAMERA_SIZE[1])
            MainWindow.refresh_sim_camera_size_choices(
                self,
                selected_size=(sim_width, sim_height),
            )
            self.ui.spb_sCMOS_exposureTime.setValue(
                normalize_legacy_sim_exposure_setting(
                    configure_settings.get('spb_sCMOS_exposureTime', SIM_EXPOSURE_DEFAULT_MS)
                )
            )
            #self.ui.spb_sCMOS_frameRate.setValue(configure_settings.get('spb_sCMOS_frameRate', 1500))
            self.ui.spb_sCMOS_ROI_X.setValue(
                configure_settings.get('spb_sCMOS_ROI_X', configure_settings.get('spb_sCMOS_ringBufferCapacity', 0))
            )
            self.ui.spb_sCMOS_ROI_Y.setValue(
                configure_settings.get('spb_sCMOS_ROI_Y', configure_settings.get('spb_sCMOS_delayTime', 0))
            )
            self.ui.spb_sCMOS_preTriggerBuffer.setValue(configure_settings.get('spb_sCMOS_preTriggerBuffer', 10))
            self.ui.spb_sCMOS_postTriggerBuffer.setValue(configure_settings.get('spb_sCMOS_postTriggerBuffer', 200))

            # 设置Capture ROI 模块
            self.ui.spb_captureROI_X.setValue(configure_settings.get('spb_captureROI_X', 0))
            self.ui.spb_captureROI_Y.setValue(configure_settings.get('spb_captureROI_Y', 0))
            self.ui.spb_captureROI_width.setValue(configure_settings.get('spb_captureROI_width', 0))
            self.ui.spb_captureROI_height.setValue(configure_settings.get('spb_captureROI_height', 0))
            # 设置Trapped ROI 模块
            self.ui.spb_trappedROI_X.setValue(configure_settings.get('spb_trappedROI_X', 0))
            self.ui.spb_trappedROI_Y.setValue(configure_settings.get('spb_trappedROI_Y', 0))
            self.ui.spb_trappedROI_width.setValue(configure_settings.get('spb_trappedROI_width', 0))
            self.ui.spb_trappedROI_height.setValue(configure_settings.get('spb_trappedROI_height', 0))
            # 设置 Function Measurement ROI 模块。旧 elasticity 配置键继续兼容读取。
            self.functionROI_X = configure_settings.get(
                'spb_sCMOS_functionROI_X',
                configure_settings.get('spb_sCMOS_elasticityMeasurementROI_X', 0),
            )
            self.functionROI_Y = configure_settings.get(
                'spb_sCMOS_functionROI_Y',
                configure_settings.get('spb_sCMOS_elasticityMeasurementROI_Y', 0),
            )
            self.functionROI_width = configure_settings.get(
                'spb_sCMOS_functionROI_width',
                configure_settings.get('spb_sCMOS_elasticityMeasurementROI_width', 70),
            )
            self.functionROI_height = configure_settings.get(
                'spb_sCMOS_functionROI_height',
                configure_settings.get('spb_sCMOS_elasticityMeasurementROI_height', 70),
            )
            # 设置 cell flow through ROI 模块
            self.ui.spb_cellFlowThroughROI_X.setValue(configure_settings.get('spb_releaseROI_X', 0))
            self.ui.spb_cellFlowThroughROI_Y.setValue(configure_settings.get('spb_releaseROI_Y', 0))
            self.ui.spb_cellFlowThroughROI_width.setValue(configure_settings.get('spb_releaseROI_width', 320))
            self.ui.spb_cellFlowThroughROI_height.setValue(configure_settings.get('spb_releaseROI_height', 40))
            # 设置Collected Cells ROI
            self.ui.spb_collectedROI_X.setValue(configure_settings.get('spb_collectedCellsROI_X', 0))
            self.ui.spb_collectedROI_Y.setValue(configure_settings.get('spb_collectedCellsROI_Y', 0))
            self.ui.spb_collectedROI_width.setValue(configure_settings.get('spb_collectedCellsROI_width', 0))
            self.ui.spb_collectedROI_height.setValue(configure_settings.get('spb_collectedCellsROI_height', 0))
            # 设置 Trigger Control 模块
            self.ui.spb_triggerCapture_time.setValue(configure_settings.get('spb_triggerCapture_time', 1))
            self.ui.spb_triggerReleaseSort_time.setValue(
                configure_settings.get('spb_triggerReleaseSort_time', configure_settings.get('spb_triggerSort_time', 1))
            )
            self.ui.spb_triggerRelease_time.setValue(configure_settings.get('spb_triggerRelease_time', 1))
            self.ui.spb_triggerFunction_time.setValue(
                configure_settings.get(
                    'spb_triggerFunction_time',
                    configure_settings.get('spb_triggerElasticityMeasurement_time', 1),
                )
            )
            
            # 设置 Image Processing Settings 模块
            self.ui.spb_minArea.setValue(configure_settings.get('spb_minArea', 120))
            self.ui.spb_maxArea.setValue(configure_settings.get('spb_maxArea', 300))
            self.function_min_delta_lenth = configure_settings.get('spb_minLenth', self.function_min_delta_lenth)
            self.function_max_delta_lenth = configure_settings.get('spb_maxLenth', self.function_max_delta_lenth)
            morphology_size = configure_settings.get('spb_sCMOS_morphologyKernel_size', 13)
            self.sCMOS_Bi_threshold = configure_settings.get('spb_threshold_Bi_sCMOS', 150)
            self.sCMOS_openTimes = configure_settings.get('spb_sCMOS_openTimes', 1)
            self.sCMOS_closeTimes = configure_settings.get('spb_sCMOS_closeTimes', 1)
            self.sCMOS_morphologyKernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (morphology_size, morphology_size))
            self.sCMOS_minArea = configure_settings.get('spb_sCMOS_minArea', self.sCMOS_minArea)

            self.ui.spb_trapFrames.setValue(
                configure_settings.get('spb_trapFrames', configure_settings.get('spb_trappedIntervalTime', 30))
            )
            self.ui.spb_trapBalance_Time.setValue(configure_settings.get('spb_trapBalance_Time', 300))
            self.ui.spb_collectFrames.setValue(
                configure_settings.get('spb_collectFrames', configure_settings.get('spb_sortFrames', 50))
            )

            # 设置 Binary ROI 模块
            self.ui.spb_threshold_Bi.setValue(configure_settings.get('spb_threshold_Bi', 120))
            self._apply_loaded_sim_save_path_settings(configure_settings)
            MainWindow.apply_loaded_sim_settings_payload(
                self,
                configure_settings,
                apply_legacy_sim_camera_settings=apply_legacy_sim_camera_settings,
            )

            
            # 加载其他参数...
            # 仅在手动加载时弹出提示
            if self.is_auto_loading:  # 需要定义一个标志位区分自动/手动加载
                self.is_auto_loading = True
                qw.QMessageBox.information(self, "Succeed", "Loaded Successfully!")
                
            self.update_image_processing_para()
            
        except Exception as e:
            error_msg = f"加载配置失败：{str(e)}"
            qw.QMessageBox.critical(self, "错误", error_msg)
        finally:
            self._loading_configure_settings = previous_loading_state
    #保存实验参数TXT
    def btn_saveExperimentInfo_function(self):
        # 获取文本内容
        text = self.ui.pte_experiment_infomation.toPlainText()

        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-4]  # 去掉最后三位微秒，保留到毫秒
        folder_name = str(time.strftime("%Y%m%d"))+"_video"
        # 创建日期文件夹
        try:
            # 创建日期文件夹（如果不存在）
            os.makedirs(folder_name, exist_ok=True)
            
            # 构建完整文件路径
            filename = f"experiment_info_{timestamp}.txt"
            file_path = os.path.join(folder_name, filename)
            
            # 写入文件（使用UTF-8编码）
            with open(file_path, 'w', encoding='utf-8') as f:
                f.write(text)
                
            print(f"实验信息已成功保存到: {file_path}")
            
            # 如果需要，可以在这里添加成功提示框
            # QMessageBox.information(self, "保存成功", f"实验信息已保存到:\n{file_path}")
            
        except Exception as e:
            print(f"保存实验信息时出错: {str(e)}")
            # 如果需要，可以在这里添加错误提示框
            # QMessageBox.critical(self, "保存失败", f"保存文件时出错:\n{str(e)}")
    # 图像处理区域的模块 
    
    # ROI细胞筛选
    def btn_enterImageProcessingModel_function(self):
        """管理图像处理模块"""
        if self.btn_enterImageProcessingModel_state:
           self.FastCameraThread.camera_worker.enterImageProcessor_state = False  #退出图像识别的筛选模式
           self.btn_enterImageProcessingModel_state = False
           self.ui.btn_enterImageProcessingModel.setStyleSheet("background-color: #E1E1E1")
           self.ui.spb_maxArea.setEnabled(False)
           self.ui.spb_minArea.setEnabled(False)

           self.ui.spb_trapFrames.setEnabled(False)
           self.ui.spb_trapBalance_Time.setEnabled(False)
           self.ui.spb_collectFrames.setEnabled(False)
           self.ui.btn_runScreenCell_single.setEnabled(False)
           self.ui.btn_runScreenCell_continue.setEnabled(False)  
                  
           if self.btn_runScreenCell_continue_state:
               self.btn_runScreenCell_continue_function()
           if self.btn_runScreenCell_single_state:
               self.slot_btn_runScreenCell_single_function()
        else:
            self.FastCameraThread.camera_worker.enterImageProcessor_state = True  #进入图像识别的筛选模式
            self.btn_enterImageProcessingModel_state = True
            self.ui.btn_enterImageProcessingModel.setStyleSheet("background-color: #4EEE94")
            self.ui.btn_runScreenCell_continue.setEnabled(True)
            self.ui.btn_runScreenCell_single.setEnabled(True)
            self.ui.spb_maxArea.setEnabled(True)
            self.ui.spb_minArea.setEnabled(True)
            self.ui.spb_trapFrames.setEnabled(True)
            self.ui.spb_trapBalance_Time.setEnabled(True)
            self.ui.spb_collectFrames.setEnabled(True)

    def btn_runScreenCell_continue_function(self):
        "自动化连续运行整个筛选细胞的流程"
        # single和continue筛选只能存在一个
        if self.btn_runScreenCell_single_state:
            self.slot_btn_runScreenCell_single_function()

        if self.btn_runScreenCell_continue_state:
            self.btn_runScreenCell_continue_state = False
            self.ui.btn_runScreenCell_continue.setStyleSheet("background-color: #E1E1E1")
            self.signal_setImageProcessingWay_UIThread.emit(-1)  #关闭ROI图像处理          
        else:
            self.btn_runScreenCell_continue_state = True
            self.ui.btn_runScreenCell_continue.setStyleSheet("background-color: #4EEE94")
            self.signal_setImageProcessingWay_UIThread.emit(0) #开始进入capture ROI的筛选

    @pyqtSlot()
    def slot_btn_runScreenCell_single_function(self):
        """单次筛选只进行一次细胞捕获"""
        """非目标细胞则releaseTrigger后结束"""
        """目标细胞则往后执行到collectedROI分析,然后结束"""
        # single和continue筛选只能存在一个
        if self.btn_runScreenCell_continue_state:
            self.btn_runScreenCell_continue_function()
        if self.btn_runScreenCell_single_state:
            self.btn_runScreenCell_single_state = False
            self.ui.btn_runScreenCell_single.setStyleSheet("background-color: #E1E1E1")
            self.FastCameraThread.image_processor.singleRun = False
            self.signal_setImageProcessingWay_UIThread.emit(-1)  #关闭ROI图像处理  
        else:
            self.btn_runScreenCell_single_state = True
            self.ui.btn_runScreenCell_single.setStyleSheet("background-color: #4EEE94")
            self.FastCameraThread.image_processor.singleRun = True
            self.signal_setImageProcessingWay_UIThread.emit(0) #开始进入capture ROI的筛选

    def btn_recountCell_number_function(self):
        "将统计的细胞数值归0"
        self.cell_ID = 0                   # 用来记录是哪次细胞的
        self.totalNumb_capture = 0
        self.totalNumb_trapped = 0
        self.totalNumb_relese = 0
        self.totalNumb_collected = 0
        self.totalNumb_functionMeasurement_start = 0
        self.totalNumb_functionMeasurement_end = 0
        self.trappedCell_miss  = 0
        self.collectedCell_miss  = 0
        self.functionMeasurement_start_miss = 0
        self.functionMeasurement_end_miss = 0
        self.roi_data_queue.clear()
        self.ui.spb_roiDataNumber.setValue(0)
        for roi_key in self.roi_display_lb:
            for label in self.roi_display_lb[roi_key]:
                # 跳过占位符控件 lb_none
                if label is self.ui.lb_none:
                    continue
                # 将 QLabel 的文本设置为空
                label.setText("")  # 或者设置为 "NULL" 字符串 label.setText("NULL")

    def btn_exportROIData_function(self):
        """异步导出 ROI CSV；快照完成后才从队列删除已写成功的记录。"""
        with self.lock:
            if not self.roi_data_queue:
                qw.QMessageBox.information(self, "提示", "队列为空，无数据可处理")
                return
            if self._roi_export_future is not None and not self._roi_export_future.done():
                return
            records = list(self.roi_data_queue)
        timestamp = time.strftime("%H%M%S")
        filepath = self.output_dir / f"ROI_recordData_{timestamp}.csv"
        self.output_dir.mkdir(parents=True, exist_ok=True)

        def _write():
            pd.DataFrame(records).to_csv(filepath, index=False, encoding="utf-8-sig")
            return str(filepath)

        future = self._roi_export_executor.submit(_write)
        self._roi_export_future = future

        def _finished(done):
            try:
                path = done.result()
                self.signal_roi_export_finished.emit(True, path, records)
            except Exception as exc:
                self.signal_roi_export_finished.emit(False, str(exc), records)

        future.add_done_callback(_finished)

    @pyqtSlot(bool, str, object)
    def _on_roi_export_finished(self, succeeded: bool, message: str, records) -> None:
        if succeeded:
            with self.lock:
                for record in records:
                    try:
                        self.roi_data_queue.remove(record)
                    except ValueError:
                        pass
                self.ui.spb_roiDataNumber.setValue(len(self.roi_data_queue))
            qw.QMessageBox.information(self, "导出成功", f"数据已保存至:\n{message}")
        else:
            qw.QMessageBox.warning(self, "导出失败", f"保存失败:\n{message}")

    def btn_saveROIImage_function(self):
        "自动化运行整个筛选细胞的流程"
        "开始的话自动点击capture按钮,关闭的话，结束ROI筛选"
        if self.btn_saveROIImage_state:
            self.btn_saveROIImage_state = False
            self.ui.btn_saveROIImage.setStyleSheet("background-color: #E1E1E1")            
        else:
            self.btn_saveROIImage_state = True
            self.ui.btn_saveROIImage.setStyleSheet("background-color: #4EEE94")
    "更新UI所有控制参数"
    def update_image_processing_para(self):
        "将capture ROI的Y和高与cell flow through绑定"
        self.ui.spb_captureROI_Y.setValue(self.ui.spb_cellFlowThroughROI_Y.value())
        self.ui.spb_captureROI_height.setValue(self.ui.spb_cellFlowThroughROI_height.value())
        # Function Measurement ROI 由 SIM 主链路/当前内部参数提供，当前 UI 不新增独立排版控件。
        """将图像处理的参数发给fastCamera图像处理线程"""
        para = {}
        # image processing settings
        para["threshold_Bi"]            = self.ui.spb_threshold_Bi.value()
        para["minArea"]                 = self.ui.spb_minArea.value()
        para["maxArea"]                 = self.ui.spb_maxArea.value()
        para["collectFrames"]           = self.ui.spb_collectFrames.value()
        para["trapFrames"]              = self.ui.spb_trapFrames.value()
        para["displayGray_max"]         = self.ui.spb_fastCamera_displayGray_max.value()
        
        # capture ROI
        para["captureROI_X"]            = self.ui.spb_captureROI_X.value()
        para["captureROI_width"]        = self.ui.spb_captureROI_width.value()

        # trapped ROI
        para["trappedROI_X"]            = self.ui.spb_trappedROI_X.value()
        para["trappedROI_Y"]            = self.ui.spb_trappedROI_Y.value()
        para["trappedROI_width"]        = self.ui.spb_trappedROI_width.value()
        para["trappedROI_height"]       = self.ui.spb_trappedROI_height.value()
        para["displayGray_max"]         = self.ui.spb_fastCamera_displayGray_max.value()
        
        # cell Flow Through ROI
        para["cellFlowThroughROI_X"]            = self.ui.spb_cellFlowThroughROI_X.value()
        para["cellFlowThroughROI_Y"]            = self.ui.spb_cellFlowThroughROI_Y.value()
        para["cellFlowThroughROI_width"]        = self.ui.spb_cellFlowThroughROI_width.value()
        para["cellFlowThroughROI_height"]       = self.ui.spb_cellFlowThroughROI_height.value()
        # Hidden compatibility values for legacy FastCameraThread way 3; no UI controls feed these fields.
        para["sortROI_X"]               = 0
        para["sortROI_Y"]               = 0
        para["sortROI_width"]           = 1
        para["sortROI_height"]          = 1

        # collected Cells ROI
        para["collectedROI_X"]               = self.ui.spb_collectedROI_X.value()
        para["collectedROI_Y"]               = self.ui.spb_collectedROI_Y.value()
        para["collectedROI_width"]           = self.ui.spb_collectedROI_width.value()
        para["collectedROI_height"]          = self.ui.spb_collectedROI_height.value()

        #图像保存模块（主要是missEventVideoSave）
        para["missEventSavePreFrames"]      = self.ui.spb_missEventSavePreFrames.value() # miss event 保存的帧数，当前帧往前数 
        para["missEventVideoSaveModel"]     = self.btn_missEventVideoSaveModel_state


        #每当有参数接收就重新发送信号给图像处理线程，改变其参数
        self.signal_sendImageProcessingPara.emit(para)

        "将图像处理的参数发给sCMOS图像处理线程"

        sCMOS_para = {}
        sCMOS_para["minDeltaLenth"]           = self.function_min_delta_lenth
        sCMOS_para["maxDeltaLenth"]           = self.function_max_delta_lenth
        sCMOS_para["sCMOS_gaussianKernel"]    = self.sCMOS_gaussianKernel 
        sCMOS_para["sCMOS_gaussBlurSigma"]    = self.sCMOS_gaussBlurSigma 

        sCMOS_para["threshold_Bi_sCMOS"]      = self.sCMOS_Bi_threshold
        sCMOS_para["morphologyKernel"]        = self.sCMOS_morphologyKernel
        sCMOS_para["openTimes"]               = self.sCMOS_openTimes
        sCMOS_para["closeTimes"]              = self.sCMOS_closeTimes
        sCMOS_para["sCMOS_minArea"]           = self.sCMOS_minArea
        
        # Function Measurement ROI
        sCMOS_para["functionROI_X"]         = self.functionROI_X
        sCMOS_para["functionROI_Y"]         = self.functionROI_Y
        sCMOS_para["functionROI_width"]     = self.functionROI_width
        sCMOS_para["functionROI_height"]    = self.functionROI_height

        self.signal_sendImageProcessingPara_sCMOS.emit(sCMOS_para)
        #图像保存的名称信息
        experiment_imfo = {}
        # 只有btn_ensurePresureInfo为真时，才能保存压力参数作为文件名
        experiment_imfo["spb_triggerCapture_time"] = str(self.ui.spb_triggerCapture_time.value())
        experiment_imfo["spb_triggerFunction_time"] = str(self.ui.spb_triggerFunction_time.value())
        experiment_imfo["spb_triggerRelease_time"] = str(self.ui.spb_triggerRelease_time.value())
        experiment_imfo["spb_triggerReleaseSort_time"] = str(self.ui.spb_triggerReleaseSort_time.value())
        experiment_imfo["spb_preTriggerBuffer"] = str(self.ui.spb_preTriggerBuffer.value())
        experiment_imfo["spb_sCMOS_preTriggerBuffer"] = str(self.ui.spb_sCMOS_preTriggerBuffer.value())
        experiment_imfo["fastCameraMaxGrayscale"] =  self.ui.spb_fastCamera_displayGray_max.value()        
        #发送实验参数给视频保存模块
        #图像命名规则："time"_"fps"_"triggerTime_(c_r_s)"_"presure_(b1_c_b2_t_v)"
        self.signal_sendExperimentImfo.emit(experiment_imfo)

        #...................................
        #参数为：1.保存图像的名称；2.显示原始ROI图像的lb控件；3.显示形态学处理过的二值化ROI图像的lb控件；4显示勾勒目标外轮廓的lb控件
        self.roi_display_widgets = {
            0: ("Capture_ROI",self.ui.lb_cellFlowThroughROIView_original,self.ui.lb_cellFlowThroughROIView_processed,self.ui.lb_cellFlowThroughROIView_target),
            1: ("Trapped_ROI",self.ui.lb_trappedROIView_original,self.ui.lb_trappedROIView_processed,self.ui.lb_trappedROIView_target),
            2: ("Release_ROI",self.ui.lb_cellFlowThroughROIView_original,self.ui.lb_cellFlowThroughROIView_processed,self.ui.lb_cellFlowThroughROIView_target),
            4: ("Collected_ROI",self.ui.lb_collectedROIView_original,self.ui.lb_collectedROIView_processed,self.ui.lb_collectedROIView_target),
        }
        #参数为0时-capture:1.ID; 2.area; 3.X; 4.Y; 5.total; 6.算法时间; 7. 间隔时间;
        #参数为1时-capture:1.ID; 2.area; 3.total; 4.miss;  5.ROI_result-state;
        #参数为2时-capture:1.ID;  2.total; 3.算法时间; 4. 间隔时间; 
        #参数为4时-capture:1.ID; 2.area; 3.X; 4.Y; 5.total; 6.miss;  7.算法时间; 8. 间隔时间; 9.ROI_result-state;
        #7代表Function Measurement ROI分析的参数。1.ID; 2.total; 3.miss; 4.state; 5.Lenth(pixel)就是轮廓最低点的y位置;
        self.roi_display_lb = {
            0: (self.ui.lb_captureCell_id,self.ui.lb_captureCellArea, self.ui.lb_captureCell_X,self.ui.lb_captureCell_Y,self.ui.lb_captureCell_total,self.ui.lb_captureCell_algorithmTime,self.ui.lb_captureCell_intervalTime),
            1: (self.ui.lb_trappedCell_id,self.ui.lb_trappedCellArea,self.ui.lb_trappedCell_total,self.ui.lb_trappedCell_miss,self.ui.lb_trappedROI_state),
            2: (self.ui.lb_releaseCell_id,self.ui.lb_releaseCell_total,self.ui.lb_releaseCell_algorithmTime,self.ui.lb_releaseCell_intervalTime),
            4: (self.ui.lb_collectedCell_id,self.ui.lb_collectedCellArea, self.ui.lb_collectedCell_X,self.ui.lb_collectedCell_Y,self.ui.lb_collectedCell_total,self.ui.lb_collectedCell_miss,self.ui.lb_collectiveCell_algorithmTime,self.ui.lb_collectedCell_intervalTime,self.ui.lb_collectedROI_state),
        }
        # 二值化阈值
        self.threshold_Bi = self.ui.spb_threshold_Bi.value()
        self.kernel = np.ones((3,3), np.uint8) #形态学处理的卷积核
        "Capture 和 release 公用cellFlowThrough ROI作为判断依据"
        "Capture时需要只有一个细胞在Capture Area中才行"
        "release时需要cellFlowThrough中无细胞中"
         # cell Flow Through ROI
        self.cellFlowThroughROI_X       = self.ui.spb_cellFlowThroughROI_X.value()
        self.cellFlowThroughROI_Y       = self.ui.spb_cellFlowThroughROI_Y.value()
        self.cellFlowThroughROI_width   = self.ui.spb_cellFlowThroughROI_width.value()
        self.cellFlowThroughROI_height  = self.ui.spb_cellFlowThroughROI_height.value()      
        # capture ROI
        self.captureROI_X       = self.ui.spb_captureROI_X.value()
        self.captureROI_width   = self.ui.spb_captureROI_width.value()
        # trapped ROI
        self.trappedROI_X       = self.ui.spb_trappedROI_X.value()
        self.trappedROI_Y       = self.ui.spb_trappedROI_Y.value()
        self.trappedROI_width   = self.ui.spb_trappedROI_width.value()
        self.trappedROI_height  = self.ui.spb_trappedROI_height.value()
        # collected ROI
        self.collectedROI_X = self.ui.spb_collectedROI_X.value()
        self.collectedROI_Y = self.ui.spb_collectedROI_Y.value()
        self.collectedROI_width = self.ui.spb_collectedROI_width.value()
        self.collectedROI_height = self.ui.spb_collectedROI_height.value()

        self.roi_way = {
            0: (self.captureROI_X+self.cellFlowThroughROI_X, self.cellFlowThroughROI_Y, self.captureROI_width, self.cellFlowThroughROI_height),
            1: (self.trappedROI_X, self.trappedROI_Y, self.trappedROI_width, self.trappedROI_height),
            2: (self.cellFlowThroughROI_X, self.cellFlowThroughROI_Y, self.cellFlowThroughROI_width, self.cellFlowThroughROI_height),
            4: (self.collectedROI_X, self.collectedROI_Y, self.collectedROI_width, self.collectedROI_height),
        }
        self.roi_diff_disply_lb = {
            1:(self.ui.lb_trappedROIView_BgDiff_Bi),
            2:(self.ui.lb_cellFlowThroughROIView_BgDiff_Bi),
            4:(self.ui.lb_collectedROIView_BgDiff_Bi),
        } 
   
  
    # 提取背景图片
    def btn_backgroundExtract_function(self):
        """背景提取功能按钮:
           把显示的图像抓出来,复制给给创建的背景图像变量,具体操作在slot_updata_displayFastCameraFrameIndex_FPS()函数中;
           并将背景图片发送给图像处理线程"""
        self.btn_backgroundExtract_state = True
        self.update_image_processing_para()
    # 可视化ROI按钮
    def btn_cellFlowThroughROI_view_function(self):
        """cellFlowThrough ROI启动按钮功能"""
        if self.btn_cellFlowThroughROI_view_state:
            self.btn_cellFlowThroughROI_view_state = False
            self.ui.btn_cellFlowThroughROI_view.setStyleSheet("background-color: #E1E1E1")
        else:
            self.btn_cellFlowThroughROI_view_state = True
            self.ui.btn_cellFlowThroughROI_view.setStyleSheet("background-color: #FFDC96")
    def btn_captureROI_view_function(self):
        """capture ROI启动按钮功能"""
        if self.btn_captureROI_view_state:
            self.btn_captureROI_view_state = False
            self.ui.btn_captureROI_view.setStyleSheet("background-color: #E1E1E1")
        else:
            self.btn_captureROI_view_state = True
            self.ui.btn_captureROI_view.setStyleSheet("background-color: #90EE90")  
    def btn_trappedROI_view_function(self):
        """trapped ROI启动按钮功能"""
        if self.btn_trappedROI_view_state:
            self.btn_trappedROI_view_state = False
            self.ui.btn_trappedROI_view.setStyleSheet("background-color: #E1E1E1")
        else:
            self.btn_trappedROI_view_state = True
            self.ui.btn_trappedROI_view.setStyleSheet("background-color: #FFCCCC")

    def btn_collectedROI_view_function(self):
        """collected cells ROI启动按钮功能"""
        if self.btn_collectedROI_view_state:
            self.btn_collectedROI_view_state = False
            self.ui.btn_collectedROI_view.setStyleSheet("background-color: #E1E1E1")
        else:
            self.btn_collectedROI_view_state = True
            self.ui.btn_collectedROI_view.setStyleSheet("background-color: #E7DDFF")   

    # Hardvare Connection 模块
    def btn_refresh_camera_function(self):
        """扫描并更新串口列表及旧版 MindVision 相机列表。

        ``CameraEnumerateDevice`` may enter the vendor SDK/USB stack and can
        take an unbounded amount of time when a device is unplugged during a
        scan.  Both serial-port and camera SDK enumeration therefore run in a
        one-shot worker so the integrated GUI event loop remains responsive.
        """
        # 防止连续点击 Refresh 叠加多个 SDK 枚举；本轮完成前保持按钮禁用。
        if getattr(self, "_legacy_camera_refresh_thread", None) is not None:
            return

        # 先清理再扫描，保持原有控件行为。SDK 调用本身放到 worker。
        self.ui.cmb_fastCamera.clear()
        refresh_button = getattr(self.ui, "btn_refresh", None)
        if refresh_button is not None:
            refresh_button.setEnabled(False)

        def _enumerate_devices():
            # 串口信息查询也放到同一 worker，避免 USB 热插拔期间 Qt
            # 的设备枚举把主线程拖住；结果只在 GUI 回调中写控件。
            available_ports = QSerialPortInfo.availablePorts()
            port_names = [port.portName() for port in available_ports]
            return {
                "ports": port_names,
                "cameras": list(mvsdk.CameraEnumerateDevice()),
            }

        thread = QThread()
        worker = _ConnectWorker(_enumerate_devices)
        worker.moveToThread(thread)
        self._legacy_camera_refresh_thread = thread
        self._legacy_camera_refresh_worker = worker

        def _success(payload):
            payload = dict(payload or {})
            new_ports = list(payload.get("ports", []))
            if len(self.portName) != len(new_ports) or set(self.portName) != set(new_ports):
                self.portName = new_ports
                self.ui.cmb_singleChip.clear()
                self.ui.cmb_singleChip.addItems(self.portName)

            self.cameraList = list(payload.get("cameras", []))
            if not self.cameraList:
                print("No camera was found!")
                return
            for camera_info in self.cameraList:
                try:
                    name = str(camera_info.GetProductName())
                except Exception:
                    name = str(camera_info)
                self.ui.cmb_fastCamera.addItem(name)
            print(f"找到 {len(self.cameraList)} 个相机")

        def _error(message):
            self.cameraList = []
            print(f"设备枚举失败: {message}")

        def _finished():
            # signal_finished 先以 DirectConnection 让线程退出，再在 GUI
            # 事件循环确认 finished 后释放 Python/Qt 引用。
            thread.quit()
            QTimer.singleShot(
                0,
                lambda thread=thread: MainWindow._poll_legacy_camera_refresh_thread_finished(
                    self, thread
                ),
            )

        bridge_parent = self if isinstance(self, QObject) else None
        bridge = _GuiCallbackBridge(
            on_success=_success,
            on_error=_error,
            on_finished=_finished,
            parent=bridge_parent,
        )
        self._legacy_camera_refresh_bridge = bridge
        worker.signal_success.connect(bridge.slot_success)
        worker.signal_error.connect(bridge.slot_error)
        worker.signal_finished.connect(bridge.slot_finished)
        worker.signal_finished.connect(thread.quit, Qt.DirectConnection)
        thread.finished.connect(worker.deleteLater)
        thread.started.connect(worker.run)
        thread.start()

    def _poll_legacy_camera_refresh_thread_finished(self, thread):
        if getattr(self, "_legacy_camera_refresh_thread", None) is not thread:
            return
        if thread.isRunning():
            QTimer.singleShot(
                0,
                lambda thread=thread: MainWindow._poll_legacy_camera_refresh_thread_finished(
                    self, thread
                ),
            )
            return
        MainWindow._on_legacy_camera_refresh_thread_finished(self, thread)

    def _on_legacy_camera_refresh_thread_finished(self, thread):
        if getattr(self, "_legacy_camera_refresh_thread", None) is not thread:
            return
        self._legacy_camera_refresh_thread = None
        self._legacy_camera_refresh_worker = None
        self._legacy_camera_refresh_bridge = None
        thread.deleteLater()
        refresh_button = getattr(getattr(self, "ui", None), "btn_refresh", None)
        if refresh_button is not None:
            refresh_button.setEnabled(True)
        # If the user requested close while enumeration was in flight, allow
        # the normal cleanup state machine to make one fresh close attempt.
        # Reset the bounded retry window because the blocking native call has
        # now returned; other pending workers will receive a new boundary.
        if getattr(self, "_close_retry_started_at", None) is not None:
            self._close_retry_started_at = None
            self._close_retry_timeout_reported = False
            MainWindow._schedule_close_retry(self, delay_ms=0)
    def spb_ROI_value_changed_function(self):
        """强行将ROI设置在合法范围"""
        self.ui.spb_pixelWidth.setValue(8*(math.floor(self.ui.spb_pixelWidth.value()/8)))         
        self.ui.spb_pixelHeight.setValue(2*(math.floor(self.ui.spb_pixelHeight.value()/2)))

    def btn_sCMOS_connection_function(self):
        if (getattr(self, "_sim_stage_position_closing", False) or MainWindow._widefield_owns_hardware(self)
                or getattr(self, "_sim_camera_disconnecting", False)
                or MainWindow._single_capture_camera_busy(self)
                or MainWindow._block_during_sim_alignment(self)):
            return
        if (getattr(self, "_zscan_move_in_progress", False)
                or getattr(self, "_cam_connect_thread", None) is not None
                or getattr(self, "_sim_camera_apply_thread", None) is not None):
            return
        if not MainWindow._sim_runtime_ready(self, lambda: MainWindow.btn_sCMOS_connection_function(self)):
            return
        if self.sim_camera_connected:
            MainWindow._cancel_sim_live_request(self)
            if self.sim_preview_active or self.sim_preview_stop_in_progress:
                if not self.stop_sim_preview(wait=True):
                    qw.QMessageBox.warning(
                        self,
                        "SIM Camera",
                        "SIM preview is still stopping. Please try again after it stops.",
                    )
                    return
            active_or_pending = getattr(self, "_immediate_live_active_or_pending", None)
            if callable(active_or_pending) and active_or_pending():
                self.stop_immediate_live_mode()
                if active_or_pending():
                    return
            backend = getattr(getattr(self, "sim_app_config", None), "backend", None)
            if (
                MainWindow._async_sim_hardware_available(self)
                and backend is not None
                and not bool(getattr(backend, "simulation_mode", True))
            ):
                controller = self.sim_acquisition_controller
                self._sim_camera_disconnecting = True
                self.set_sim_camera_controls_enabled(False)
                self.update_sim_camera_action_buttons()

                def _disconnect_error(message):
                    self._sim_camera_disconnecting = False
                    print(f"SIM camera disconnect failed: {message}")
                    if not getattr(self, "_sim_stage_position_closing", False):
                        self.set_sim_camera_controls_enabled(True)
                        qw.QMessageBox.warning(self, "SIM Camera", message)
                    self.update_sim_camera_action_buttons()

                submitted = MainWindow._start_sim_hardware_command(
                    self,
                    controller.disconnect_camera,
                    lambda _result: MainWindow._finish_sim_camera_disconnection(self),
                    _disconnect_error,
                    "camera disconnect",
                )
                if not submitted:
                    self._sim_camera_disconnecting = False
                    self.set_sim_camera_controls_enabled(True)
                    self.update_sim_camera_action_buttons()
                return submitted
            try:
                self.sim_acquisition_controller.disconnect_camera()
            except Exception as e:
                print(f"SIM camera disconnect failed: {str(e)}")
                qw.QMessageBox.warning(self, "SIM Camera", str(e))
                return
            MainWindow._finish_sim_camera_disconnection(self)
            return

        if not self.sim_available_cameras:
            self.refresh_sim_camera_devices(show_dialog_on_error=True)
        if not self.sim_available_cameras:
            qw.QMessageBox.information(self, "SIM Camera", "No SIM camera was found. Please refresh the device list.")
            return

        selected_combo_index = self.ui.cmb_sCMOS_camera.currentIndex()
        if selected_combo_index < 0 or selected_combo_index >= len(self.sim_available_cameras):
            qw.QMessageBox.information(self, "SIM Camera", "Please select a SIM camera before connecting.")
            return

        selected_camera = self.sim_available_cameras[selected_combo_index]
        self.sim_app_config.camera.device_index = int(selected_camera.get("index", 0))
        self.sim_app_config.camera.device_label = str(selected_camera.get("display", ""))
        self.sync_sim_camera_config_from_ui(save_to_disk=False)
        device_index = self.sim_app_config.camera.device_index
        device_label = self.sim_app_config.camera.device_label
        camera_config_snap = copy.copy(self.sim_app_config.camera)
        controller = self.sim_acquisition_controller
        config_path = self.sim_app_config.config_path

        def _cam_connect_fn():
            connection_info = controller.connect_camera(
                device_index=device_index,
                device_label=device_label,
            )
            camera_result = controller.apply_camera_config(camera_config_snap) or {}
            if not isinstance(camera_result, dict):
                camera_result = {}
            supported_bit_depths = camera_result.get("supported_bit_depths")
            if not supported_bit_depths and isinstance(connection_info, dict):
                supported_bit_depths = connection_info.get("supported_bit_depths")
            runtime_payload = {
                "camera_config": dict(getattr(camera_config_snap, "__dict__", {})),
                **dict(camera_result),
            }
            if supported_bit_depths and "supported_bit_depths" not in runtime_payload:
                runtime_payload["supported_bit_depths"] = supported_bit_depths
            return runtime_payload

        _cam_thread = QThread()
        _cam_worker = _ConnectWorker(_cam_connect_fn, cleanup_fn=controller.disconnect_camera)
        _cam_worker.moveToThread(_cam_thread)
        # Keep strong references so the GC cannot collect live QThread/QObject.
        self._cam_connect_thread = _cam_thread
        self._cam_connect_worker = _cam_worker
        self.update_sim_camera_action_buttons()
        MainWindow._set_sim_live_status(self, "Connecting…")

        def _on_cam_success(runtime_payload):
            self.sim_camera_connected = True
            if getattr(self, "_sim_stage_position_closing", False):
                return
            MainWindow.update_sim_runtime_timing_from_payload(self, runtime_payload)
            if {
                "applied_roi",
                "sensor_width",
                "sensor_height",
                "roi_step_px",
                "roi_size_presets",
            }.intersection(runtime_payload):
                save_app_config(self.sim_app_config, config_path)
            MainWindow.refresh_immediate_ro_dropdown(self)
            MainWindow.start_sim_stage_position_polling(self)

        def _on_cam_error(msg):
            print(f"SIM camera connection failed: {msg}")
            self.sim_camera_connected = False
            self.sim_preview_requested = False
            self.set_sim_camera_controls_enabled(False)
            MainWindow._set_sim_live_status(self, "Camera connection failed")
            if not getattr(self, "_sim_stage_position_closing", False):
                qw.QMessageBox.warning(self, "SIM Camera", msg)

        def _on_cam_finished():
            _cam_thread.quit()
            QTimer.singleShot(
                0,
                lambda thread=_cam_thread: MainWindow._poll_cam_connect_thread_finished(self, thread),
            )

        bridge_parent = self if isinstance(self, QObject) else None
        _cam_bridge = _GuiCallbackBridge(
            on_success=_on_cam_success,
            on_error=_on_cam_error,
            on_finished=_on_cam_finished,
            parent=bridge_parent,
        )
        self._cam_connect_bridge = _cam_bridge
        _cam_worker.signal_success.connect(_cam_bridge.slot_success)
        _cam_worker.signal_error.connect(_cam_bridge.slot_error)
        _cam_worker.signal_finished.connect(_cam_bridge.slot_finished)
        _cam_worker.signal_finished.connect(_cam_thread.quit, Qt.DirectConnection)
        _cam_thread.finished.connect(_cam_worker.deleteLater)
        _cam_thread.started.connect(_cam_worker.run)
        _cam_thread.start()

    def _finish_sim_camera_disconnection(self):
        self._sim_camera_disconnecting = False
        self.sim_runtime_timing_snapshot = {}
        self.sim_camera_connected = False
        MainWindow._hide_sim_live_view(self)
        MainWindow._clear_single_capture_camera_fault(self)
        MainWindow.refresh_immediate_ro_dropdown(self)
        MainWindow.refresh_sim_camera_bit_depth_choices(self, [SIM_BIT_DEPTH_DEFAULT])
        self.set_sim_camera_controls_enabled(False)
        self.update_sim_camera_action_buttons()

    def connection_camera_function(self):
        """连接选中的相机"""
        if self._legacy_camera_stop_pending is not None:
            print("旧版相机仍在收尾，暂不重新连接")
            return
        if self.FastCameraThread is not None:
            return
        #选择相机
        index = self.ui.cmb_fastCamera.currentIndex()
        camera_info = self.cameraList[index]
        #读取相机参数
        camera_para = {} 
        camera_para["camera_info"] = camera_info                                        # 读取相机信息
        camera_para["exposure_time"] = self.ui.spb_exposureTime.value()                 # 曝光时间ms
        camera_para["ring_buffer_capacity"] = self.ui.spb_ringBufferCapacity.value()    # 设置的环形缓冲的帧数
        camera_para["pre_trigger"] = self.ui.spb_preTriggerBuffer.value()               # trigger前帧数
        camera_para["post_trigger"] = self.ui.spb_postTriggerBuffer.value()             # trigger后帧数       
        camera_para["pixel_height"] = self.ui.spb_pixelHeight.value()                   # ROI的高度
        camera_para["pixel_width"] = self.ui.spb_pixelWidth.value()                     # ROI的宽度
        camera_para["frameRate"] = self.ui.spb_frameRate.value()                        # 帧率
        camera_para["cameraGain"] = self.ui.spb_cameraGain.value()                      # 增益
        # 创建一个默认255亮度的灰度图像,后续被替换用于存放细胞轮廓提取的背景图片
        self.background_frame = None
        try:
            # 创建并启动工作线程
            #将相机相关信息发送给子线程
            self.FastCameraThread = FastCameraThread.FastCameraThread(camera_para)
            # 连接显示相机图像的信号：新 facade 发送已复制的快照，旧实现才回退到 ring index。
            if hasattr(self.FastCameraThread.camera_worker, "signal_sendFastCameraFrameSnapshot"):
                self.FastCameraThread.camera_worker.signal_sendFastCameraFrameSnapshot.connect(
                    self.slot_queue_fast_camera_snapshot
                )
            else:
                self.FastCameraThread.camera_worker.signal_send_FastCameraFrameIndex_FPS.connect(
                    self.slot_updata_display_fastCameraFrameIndex_FPS
                )
            #保连接保存完成的信号  开始保存发送 0 ，保存结束发送 1 FastCamera
            self.FastCameraThread.video_saver.signal_finished_triggerSaveVideo.connect(self.slot_handle_save_video_finished)
            #保连接保存完成的信号  开始保存发送 0 ，保存结束发送 1 sCMOS
            #self.sCMOSCameraThread.sCMOS_video_saver.signal_finished_triggerSaveVideo.connect(self.slot_handle_sCMOS_save_video_finis
            #将图像处理的参数发送和图像处理线程的接收函数连接
            self.signal_sendImageProcessingPara.connect(self.FastCameraThread.image_processor.slot_image_processing_parameters)
            #先发送一次参数
            #连接图像处理完和显示的信号
            self.FastCameraThread.image_processor.signal_processedROIImage_for_view.connect(self.slot_display_processed_ROI_image)
            #这是手动选择是否为目标细胞
            self.signal_isTarget.connect(self.MCUTriggerThread.worker.slot_finish_ROI_processing)

            #连接连续筛选的信号
            self.FastCameraThread.image_processor.signal_finishROIProcessing.connect(self.MCUTriggerThread.worker.slot_finish_ROI_processing)
            #将单片机的trigger信号和视频保存联系在一起
            self.MCUTriggerThread.worker.signal_sendTriggerforVideoSaving.connect(self.btn_triggerSaveVideo_function)
            self.MCUTriggerThread.worker.signal_sendTriggerforVideoSaving_sCMOS.connect(self.btn_sCMOS_videoSave_function)
            #连接图像保存的实验参数信号
            self.signal_sendExperimentImfo.connect(self.FastCameraThread.video_saver.slot_receive_expeimentData_forVideoNamed)
            # 把singleRun和其关闭信号连接
            self.MCUTriggerThread.worker.signal_close_btn_runScreenCell_single_function.connect(self.slot_btn_runScreenCell_single_function)
            # 把singleRun和其关闭信号连接
            #连接MCU信号和图像处理状态
            self.MCUTriggerThread.worker.signal_setImageProcessingWay_MCUThread.connect(self.FastCameraThread.image_processor.slot_set_image_processing_way)

            self.signal_setImageProcessingWay_UIThread.connect(self.FastCameraThread.image_processor.slot_set_image_processing_way)
            #专门为了Delay Sort Trigger Model 使用，防止连续发送release和sort 信号导致单片机报错，所以通过信号转折一下

            self.MCUTriggerThread.worker.signal_forDelaySort.connect(self.FastCameraThread.image_processor.slot_forDelaySort)
            # 背景图片发送给图像处理线程
            self.signal_sendBackgroundFrame.connect(self.FastCameraThread.image_processor.slot_updateBackgroundFrame)
            # 关闭missEvent视频保存按钮
            self.FastCameraThread.image_processor.signal_closeMissEventVideoSave.connect(self.btn_missEventVideoSaveModel_function)

            self.signal_updataFastCamera_maxGray.connect(self.FastCameraThread.camera_worker.slot_updataFastCamera_maxGray)
            # 先发送一遍参数
            self.update_image_processing_para()
            self.updata_MCU_tirgger_para()
            # 最后在启动图像采集程序，这样就不会报错了
            self.FastCameraThread.start()

        except Exception as e:
            print(f"fast相机连接问题:{str(e)}")
            if self.FastCameraThread:
                self._request_legacy_camera_stop()
    
    "更新sCMOS Function Measurement的图"
    @pyqtSlot()
    def slot_sCMOS_Updata_functionTrigger(self):
        try:
            self.trigger_sim_formal_acquisition("mcu_function_trigger")
        except Exception as e:
            print(f"sCMOS的Function索引发送转真: {str(e)}")

    "更新sCMOS Bg 图的"
    @pyqtSlot()
    def slot_sCMOS_BgUpdata_captureTrigger(self):
        try:
            print("SIM background update trigger received; no separate SIM background frame path is configured.")
        except Exception as e:
            print(f"sCMOS的Bg索引发送转真: {str(e)}")   

    def _request_legacy_camera_stop(self):
        """请求旧版相机异步收尾，直到 facade 明确 finished 才释放引用。"""
        camera = self.FastCameraThread
        if camera is None:
            return
        if self._legacy_camera_stop_pending is camera:
            return
        self._legacy_camera_stop_pending = camera
        bridge_parent = self if isinstance(self, QObject) else None
        bridge = _GuiCallbackBridge(
            on_finished=lambda cam=camera: MainWindow._on_legacy_camera_finished(self, cam),
            parent=bridge_parent,
        )
        self._legacy_camera_stop_bridge = bridge
        camera.signal_finished.connect(bridge.slot_finished)
        camera.stop()

    def _on_legacy_camera_finished(self, camera):
        if self._legacy_camera_stop_pending is camera:
            self._legacy_camera_stop_pending = None
        if getattr(self, "_legacy_camera_stop_bridge", None) is not None:
            self._legacy_camera_stop_bridge = None
        if self.FastCameraThread is camera:
            self.FastCameraThread = None
        try:
            camera.deleteLater()
        except (AttributeError, RuntimeError):
            pass
        if getattr(self, "_close_legacy_cleanup_pending", False):
            self._schedule_legacy_close_retry()

    def _request_mcu_stop(self):
        """请求 MCU worker 在线程内部关闭串口，不在 GUI 访问 QSerialPort。"""
        thread = self.MCUTriggerThread
        if thread is None:
            return
        if self._mcu_stop_pending is thread:
            return
        self._mcu_stop_pending = thread
        bridge_parent = self if isinstance(self, QObject) else None
        bridge = _GuiCallbackBridge(
            on_finished=lambda t=thread: MainWindow._on_mcu_finished(self, t),
            parent=bridge_parent,
        )
        self._mcu_stop_bridge = bridge
        thread.finished.connect(bridge.slot_finished)
        if not thread.isRunning():
            self._on_mcu_finished(thread)
            return
        thread.stop()

    def _on_mcu_finished(self, thread):
        if self._mcu_stop_pending is thread:
            self._mcu_stop_pending = None
        if getattr(self, "_mcu_stop_bridge", None) is not None:
            self._mcu_stop_bridge = None
        if self.MCUTriggerThread is thread:
            self.MCUTriggerThread = None
        try:
            thread.deleteLater()
        except (AttributeError, RuntimeError):
            pass
        if getattr(self, "_close_legacy_cleanup_pending", False):
            self._schedule_legacy_close_retry()

    def _schedule_legacy_close_retry(self):
        if not (self._close_legacy_cleanup_pending or self._sim_controller_close_pending):
            return
        self._schedule_close_retry(delay_ms=100)

    def _schedule_close_retry(self, *, delay_ms=100):
        """Retry a pending close for a bounded interval without GUI waits.

        The retry only drives the Qt state machine.  It never calls
        ``QThread.wait`` and never releases a worker whose native call is
        still running.  Once the boundary is reached, the GUI stays usable,
        keeps the worker references, and waits for either a late finished
        signal or a new user close request.
        """
        started_at = getattr(self, "_close_retry_started_at", None)
        if started_at is None:
            started_at = time.monotonic()
            self._close_retry_started_at = started_at
        timeout_s = float(getattr(self, "_close_retry_timeout_s", 5.0) or 5.0)
        if time.monotonic() - started_at >= timeout_s:
            if not getattr(self, "_close_retry_timeout_reported", False):
                self._close_retry_timeout_reported = True
                logger.warning(
                    "close deferred after %.1fs; background hardware operation "
                    "is still running and its native call will not be interrupted",
                    timeout_s,
                )
                label = getattr(getattr(self, "ui", None), "lbl_main_zscan_status", None)
                if label is not None and hasattr(label, "setText"):
                    label.setText(
                        "后台硬件操作仍在收尾，界面保持响应；原生调用返回后可再次关闭。"
                    )
            return False
        if getattr(self, "_legacy_close_retry_scheduled", False):
            return True
        self._legacy_close_retry_scheduled = True

        def retry_close():
            self._legacy_close_retry_scheduled = False
            self.close()

        QTimer.singleShot(max(1, int(delay_ms)), retry_close)
        return True
    
    @pyqtSlot()
    def slot_toggle_camera_connection(self):
        """切换相机的连接状态"""
        if self._legacy_camera_stop_pending is not None:
            return
        if self.FastCameraThread and self.FastCameraThread.isRunning():
            self.disconnection_camera_function()
        else:
            self.connection_camera_function()  
    def disconnection_camera_function(self):
        """断开连接的相机"""
        if self.FastCameraThread:
            self._request_legacy_camera_stop()
    @pyqtSlot()
    def slot_toggle_MCU_Camera_connection(self):
        """切换单片机的连接状态"""
        if self.MCUTriggerThread and self.MCUTriggerThread.isRunning():
            print("进入相机断开连接函数")
            self.disconnection_MCU_camera_function()
        else:
            print("进入相机连接函数")
            self.connection_MCU_camera_function()
    def connection_MCU_camera_function(self):
        """"连接选中的单片机"""
        if self._mcu_stop_pending is not None:
            print("MCU 仍在收尾，暂不重新连接")
            return
        if self.MCUTriggerThread is not None:
            return
        #单片机串口的参数设置
        self.MCU_parameter = {}
        self.MCU_parameter['comPort'] = self.ui.cmb_singleChip.currentText()
        self.MCU_parameter['baud']  = "115200"
        self.MCU_parameter['data']  = "8"  
        self.MCU_parameter['stop']  = "1"
        self.MCU_parameter['check'] = "0"
        #创建单片机控制子线程的类
        self.MCUTriggerThread = MCUTriggerThread.MCUTriggerThread()
        #连接打开串口的信号和槽函数
        self.MCUTriggerThread.worker.signal_btn_portConnect.connect(self.MCUTriggerThread.worker.slot_btn_portConnect)
        #连接单片机串口打开状态的信号和槽函数
        self.MCUTriggerThread.worker.signal_btn_portConnect_MCU_state.connect(self.slot_btn_portConnect_MCU_state)
        #信号和槽函数的连接----trigger信号的连接
        #Capture信号的连接
        self.signal_btn_triggerCapture.connect(self.MCUTriggerThread.worker.slot_btn_triggerCapture)
        self.MCUTriggerThread.worker.signal_btn_triggerCapture_finish.connect(self.slot_btn_triggerCapture_finish)
        #Release信号连接
        self.signal_btn_triggerRelease.connect(self.MCUTriggerThread.worker.slot_btn_triggerRelease)
        self.MCUTriggerThread.worker.signal_btn_triggerRelease_finish.connect(self.slot_btn_triggerRelease_finish)
        #Function只作为等待时间: 自动筛选路径由MCU状态机等待, 手动按钮在UI线程本地等待。
        self.MCUTriggerThread.worker.signal_btn_triggerFunction_finish.connect(self.slot_btn_triggerFunction_finish)
        #Release+Sort信号连接
        self.signal_btn_triggerReleaseSort.connect(self.MCUTriggerThread.worker.slot_btn_triggerReleaseSort)
        self.MCUTriggerThread.worker.signal_btn_triggerReleaseSort_finish.connect(self.slot_btn_triggerReleaseSort_finish)
        #启动单片机子线程
        self.MCUTriggerThread.start()
        self.MCUTriggerThread.worker.signal_btn_portConnect.emit(self.MCU_parameter)
        self.update_image_processing_para()#调用一次参数
        #连接单片机trigger参数发送的信号
        self.signal_updataMCURecevieParameter.connect(self.MCUTriggerThread.worker.slot_MCU_updata_receive_parameter)
        #连接关闭视频保存模式的函数
        self.MCUTriggerThread.worker.signal_closeVideoSavingModel.connect(self.slot_closeVideoSavingModel)
        #连接手动rinse微流控管道的按钮
        self.signal_btn_rinseChannelCapture.connect(self.MCUTriggerThread.worker.slot_btn_rinseChannelCapture)
        self.signal_btn_rinseChannelSort.connect(self.MCUTriggerThread.worker.slot_btn_rinseChannelSort)
        self.signal_btn_rinseChannelRelease.connect(self.MCUTriggerThread.worker.slot_btn_rinseChannelRelease)
        self.signal_btn_rinseChannel_OFF.connect(self.MCUTriggerThread.worker.slot_btn_rinseChannel_OFF) 
        self.MCUTriggerThread.worker.signal_sCMOS_BgUpdata_captureTrigger.connect(self.slot_sCMOS_BgUpdata_captureTrigger)
        self.MCUTriggerThread.worker.signal_sCMOS_enterImageProcessor.connect(self.slot_sCMOS_Updata_functionTrigger)
        print("打开连接了MCU线程")
    def updata_MCU_tirgger_para(self):
        para = {}
        # 筛选模式
        if self.btn_runScreenCell_continue_state:
            para["runModel"] = 2 #连续筛选模式
        elif self.btn_runScreenCell_single_state:
            para["runModel"] = 1 #单次筛选模式
        else:
            para["runModel"] = 0 #非筛选模式

        # Trigger的参数。王波最新版 MCU 线程按 1 ms 单位接收。
        para["spb_triggerCapture_time"]                 = self.ui.spb_triggerCapture_time.value()
        para["spb_triggerFunction_time"]                = self.ui.spb_triggerFunction_time.value()
        para["spb_triggerRelease_time"]                 = self.ui.spb_triggerRelease_time.value()
        para["spb_triggerReleaseSort_time"]             = self.ui.spb_triggerReleaseSort_time.value()
        para["trapFrames"]                              = self.ui.spb_trapFrames.value()
        para["trapBalance_Time"]                        = self.ui.spb_trapBalance_Time.value()
        para["isTarget"]                                = self.ui.chb_isTarget.isChecked()
        self.signal_updataMCURecevieParameter.emit(para)
    def disconnection_MCU_camera_function(self):
        """断开单片机连接"""
        #推出视频保存和相机设置修改模式
        if self.btn_enterVideoSaveModel_state:
            self.btn_enterSaveModel_function()
            self.ui.btn_enterSaveModel.setEnabled(False)
        else:
            self.ui.btn_enterSaveModel.setEnabled(False)    
        if self.btn_missEventVideoSaveModel_state:
            self.btn_missEventVideoSaveModel_function()
            self.ui.btn_missEventVideoSaveModel.setEnabled(False)
        else:
            self.ui.btn_missEventVideoSaveModel.setEnabled(False) 

        if self.MCUTriggerThread:
            self._request_mcu_stop()
        # ROI模块状态关闭
        if self.btn_captureROI_view_state:
            self.btn_captureROI_view_function()
        if self.btn_cellFlowThroughROI_view_state:
            self.btn_cellFlowThroughROI_view_function()
        if self.btn_trappedROI_view_state:
            self.btn_trappedROI_view_function()
        if self.btn_collectedROI_view_state:
            self.btn_collectedROI_view_function()            
        # 图像处理模块
        if self.btn_enterImageProcessingModel_state:
            self.btn_enterImageProcessingModel_function()
        self.ui.btn_enterImageProcessingModel.setEnabled(False)

        # Maunal Rinse Channel 模块
        if self.btn_enterRinseChannelModel_state:
            self.btn_enterRinseChannelModel_function()
        self.ui.btn_enterRinseChannelModel.setEnabled(False)

        #禁用单片机通信触发模块
        self.ui.btn_triggerCapture.setEnabled(False)
        self.ui.btn_triggerFunction.setEnabled(False)
        self.ui.btn_triggerReleaseSort.setEnabled(False)
        self.ui.btn_triggerRelease.setEnabled(False)



        #断开相机的连接
        self.disconnection_camera_function()
        self.ui.btn_portConnect.setStyleSheet("background-color: #E1E1E1")
        #设置控件状态
        self.ui.cmb_fastCamera.setEnabled(True)
        self.ui.cmb_singleChip.setEnabled(True)
        self.ui.btn_refresh.setEnabled(True)

        # 相机参数设置
        self.ui.spb_ringBufferCapacity.setEnabled(True)
        self.ui.spb_pixelHeight.setEnabled(True)
        self.ui.spb_pixelWidth.setEnabled(True)
        self.ui.spb_exposureTime.setEnabled(True)     
        self.ui.spb_cameraGain.setEnabled(True)
        self.ui.spb_preTriggerBuffer.setEnabled(True)
        self.ui.spb_postTriggerBuffer.setEnabled(True)
        self.ui.spb_missEventSavePreFrames.setEnabled(True)
        
        self.ui.spb_frameRate.setEnabled(True)

    #按钮状态
    @pyqtSlot(object)
    def slot_btn_portConnect_MCU_state(self, state):
        """单片机串口状态槽函数"""
        """单片机连接正确自动启动相机连接功能"""
        print("单片机串口打开状态",state)
        
        if state == 0: #提示错误
            qw.QMessageBox.warning(self,'错误信息','串口已被占用，打开失败')
        elif state == 1:
            #COM口连接没问题启动相机连接程序
            self.connection_camera_function()            
            self.ui.btn_portConnect.setStyleSheet("background-color: #4EEE94")
            self.ui.cmb_fastCamera.setEnabled(False)
            self.ui.cmb_singleChip.setEnabled(False)
            self.ui.btn_refresh.setEnabled(False)
            self.ui.spb_ringBufferCapacity.setEnabled(False)
            self.ui.spb_pixelHeight.setEnabled(False)
            self.ui.spb_pixelWidth.setEnabled(False)
            self.ui.spb_exposureTime.setEnabled(False)     
            self.ui.spb_cameraGain.setEnabled(False)
            self.ui.spb_preTriggerBuffer.setEnabled(False)
            self.ui.spb_postTriggerBuffer.setEnabled(False)
            self.ui.spb_missEventSavePreFrames.setEnabled(False)
            
            self.ui.spb_frameRate.setEnabled(False)

            #将保存视频和相机参数修改的控件释放
            self.ui.btn_enterSaveModel.setEnabled(True)
            self.ui.btn_missEventVideoSaveModel.setEnabled(True)
            #启用单片机trigger通信模块
            self.ui.btn_triggerCapture.setEnabled(True)
            self.ui.btn_triggerFunction.setEnabled(True)
            self.ui.btn_triggerReleaseSort.setEnabled(True)
            self.ui.btn_triggerRelease.setEnabled(True)

            #图像处理模块
            self.ui.btn_enterImageProcessingModel.setEnabled(True)
            # 手动润洗管道模块
            self.ui.btn_enterRinseChannelModel.setEnabled(True)
    
    def convert_16bit_to_8bit_fastCamera(self,frame_16bit):
        # FastCamera的图像大小为12bit 4095，用16bit储存
        # 从0-4095，线性拉伸到0-255
        scale = 255.0 / 65535
        frame_8bit = np.clip(frame_16bit* scale, 0, 255).astype(np.uint8)
        return frame_8bit

    def sCMOS_dynamic_16bit_to_8bit(self, frame_16bit, gray_max):
        return np.clip(frame_16bit * (255.0 / gray_max), 0, 255).astype(np.uint8)

    # 视频显示模块
    @pyqtSlot(object, int)
    def slot_queue_fast_camera_snapshot(self, frame, fps):
        """采集线程只覆盖一个待显示快照；图像转换在 GUI 定时器中限速执行。"""
        self._legacy_latest_fast_snapshot = (np.array(frame, copy=True), int(fps))

    @pyqtSlot(int, int)
    def slot_updata_display_fastCameraFrameIndex_FPS(self, index, fps):
        """兼容旧 worker 的 ring index 信号，转换在 latest-frame 定时器中执行。"""
        self._legacy_latest_fast_snapshot = (int(index), int(fps))

    @pyqtSlot()
    def _poll_latest_fast_camera_snapshot(self):
        snapshot = self._legacy_latest_fast_snapshot
        self._legacy_latest_fast_snapshot = None
        if snapshot is None or self.FastCameraThread is None:
            return
        frame_or_index, fps = snapshot
        if isinstance(frame_or_index, (int, np.integer)):
            self._render_fast_camera_frame_index_fps(int(frame_or_index), int(fps))
        else:
            self._render_fast_camera_frame_index_fps(-1, int(fps), frame_16bit=frame_or_index)

    def _render_fast_camera_frame_index_fps(self, index, fps, frame_16bit=None):
        """在 GUI 定时器中渲染一帧；``frame_16bit`` 为新 worker 的复制快照。"""
        self.ui.lb_FPSshow.setText("FPS:"+ str(fps))
        try:
            if frame_16bit is None:
                frame_16bit = self.FastCameraThread.ring_buffer.get_frame(index)
            if frame_16bit is None:
                return
            frame_8bit = self.sCMOS_dynamic_16bit_to_8bit(frame_16bit, self.ui.spb_fastCamera_displayGray_max.value())
            # 获取原始图像的宽度和高度
            original_height, original_width = frame_8bit.shape[:2]
            
            #判断ROI的宽和高谁大决定设为固定值
            if int(self.ui.spb_pixelHeight.value()*2) < int(self.ui.spb_pixelWidth.value()):
                # 固定显示宽度为，计算等比例的高度
                display_width = 600
                aspect_ratio = original_height / original_width
                display_height = int(display_width * aspect_ratio)
            else:
                # 固定显示高度，计算等比例的宽度
                display_height = 300
                aspect_ratio = original_width / original_height 
                display_width = int(display_height * aspect_ratio)
            # 调整图像大小为 
            display_frame = cv2.resize(cv2.cvtColor(frame_8bit, cv2.COLOR_GRAY2BGR), (display_width, display_height))
            # 计算缩放后的ROI
            self.Ratio_x = display_width/original_width
            self.Ratio_y = display_width/original_width
            # ROI 显示      
            if self.btn_cellFlowThroughROI_view_state:
                # release ROI 显示淡黄色显示
                self.ROI_live_view(display_frame,self.cellFlowThroughROI_X,self.cellFlowThroughROI_Y,self.cellFlowThroughROI_width,self.cellFlowThroughROI_height,150,220,255) # BGR #FFDC96
            if self.btn_captureROI_view_state:
                # 获取UI上的ROI坐标 cell capture
                self.ROI_live_view(display_frame,self.cellFlowThroughROI_X+self.captureROI_X,self.cellFlowThroughROI_Y,self.captureROI_width,self.cellFlowThroughROI_height,144,238,144) # BGR #90EE90         
            if self.btn_trappedROI_view_state:
                # trapped ROI 显示 粉红色显示
                self.ROI_live_view(display_frame,self.trappedROI_X,self.trappedROI_Y,self.trappedROI_width,self.trappedROI_height,204,204,255)  # BGR #FFCCCC
             
            if self.btn_collectedROI_view_state:
                # 搜集的细胞ROI鲜红色
                self.ROI_live_view(display_frame,self.collectedROI_X,self.collectedROI_Y,self.collectedROI_width,self.collectedROI_height,255,221,231) # BGR #E7DDFF
            
            # 将 numpy 格式的图像转换为 QImage
            h, w, ch = display_frame.shape
            bytes_per_line = ch * w
            q_img = QImage(display_frame.data, w, h, bytes_per_line, QImage.Format_BGR888)
            # 将 QImage 转换为 QPixmap
            pixmap = QPixmap.fromImage(q_img)
            # 设置 QLabel 显示图像
            self.ui.lb_cameraView.setPixmap(pixmap)
            # 确保图像在 QLabel 中居中显示
            self.ui.lb_cameraView.setAlignment(Qt.AlignCenter)
            cv2.rectangle
            self.index_number += 1
            "每显示2帧,刷新一次二值化图像,相当于20FPS刷新次数"
            if self.index_number % 2 == 0:
                #高斯模糊
                blur_frame = cv2.GaussianBlur(frame_16bit, (3,3),sigmaX=0.8)
                # 如果开启图像提取的话，将当前帧复制给背景图片变量
                if self.btn_backgroundExtract_state:
                    self.background_frame = blur_frame.copy()
                    # 发送背景图片给图像处理线程，用于做背景
                    self.signal_sendBackgroundFrame.emit(self.background_frame)
                    self.btn_backgroundExtract_state = False
                "用来显示差值ROI图像"
                if self.background_frame is None:
                    #print("bg=none")
                    return      
                # 严格校验尺寸和通道数
                if blur_frame.shape != self.background_frame.shape:
                    print("警告:背景与当前ROI尺寸/类型不匹配，已自动清除背景")
                    self.background_frame = None
                    return  # 提前返回避免后续错误
                """# 计算差值，只保留变暗区域（细胞）
                diff_frame = cv2.subtract(self.background_frame, blur_frame)  # 背景 - 当前帧"""

                # 关键修改1：计算绝对差值（同时捕获亮区和暗区变化）
                diff_frame = cv2.absdiff(self.background_frame, blur_frame)  # 替换原来的subtract 
                # 阈值处理需调整范围（0-65535）[1,5](@ref)
                _, binary = cv2.threshold(diff_frame, 
                                        self.ui.spb_threshold_Bi.value(),  # 需确保阈值参数是16位范围
                                        65535,                 # 16位最大值
                                        cv2.THRESH_BINARY)
                # 将16位二值图像转换为8位
                binary_8bit = cv2.convertScaleAbs(binary, alpha=255.0/65535.0)

                # 形态学处理
                closed = cv2.morphologyEx(binary_8bit, cv2.MORPH_CLOSE, self.kernel, iterations=1)
                opened = cv2.morphologyEx(closed, cv2.MORPH_OPEN, self.kernel, iterations=1)
                for i in (1,2,4):
                    roi_x, roi_y, roi_w, roi_h = self.roi_way[i]
                    if i == 4:
                        diff_roi_frame = self._collected_background_diff_roi(frame_16bit, roi_x, roi_y, roi_w, roi_h)
                    else:
                        diff_roi_frame = opened[roi_y:roi_y+roi_h, roi_x:roi_x+roi_w]
                    diff_display_view = self.roi_diff_disply_lb[i]
                    self.display_ROI_image(diff_roi_frame,diff_display_view)
                self.display_ROI_image(opened,self.ui.lb_cameraView_BgDiff_Bi)
        except Exception as e:
            print(f"显示错误: {str(e)}")
    @pyqtSlot(object) #处理后的ROI显示

    def slot_display_processed_ROI_image(self,ROI_para):
        """把数据记录的所有都初始化为None"""
        ID   = "None" 
        roi_x= "None"
        roi_y= "None"
        roi_w= "None"
        roi_h= "None"
        total_number= "None"
        miss_number= "None"
        algorithm_time= "None"
        interval_time= "None"
        cell_area= "None"
        cell_cX= "None"
        cell_cY= "None"
        bottom= "None"
        """显示ROI图像"""
        """耗时400-800us"""
        imageProcessing_way = ROI_para["imageProcessing_way"] #非控件
        #ID_add              = ROI_para["ID_add"] 这是固定的，只有0会+1
        algorithm_time      = math.ceil(ROI_para["algorithm_time"])
        interval_time       = ROI_para["interval_time"]
        total_add           = ROI_para["total_add"]
        miss_add            = ROI_para["miss_add"]
        cell_area           = ROI_para["cell_area"]          
        cell_cX             = ROI_para["cell_cX"]            
        cell_cY             = ROI_para["cell_cY"]           
        roi_frame           = ROI_para["roi_frame"]          
        processed_frame     = ROI_para["processed_frame"]    
        target_frame        = ROI_para["target_frame"]  
        processing_state    = ROI_para["processing_state"] #非控件 1:√; 0:X
        
        if imageProcessing_way not in self.roi_display_widgets:
            return "wrong image processor state"
        roi_x, roi_y, roi_w, roi_h = self.roi_way[imageProcessing_way]
        imgROIName,original_view, processed_view, target_view= self.roi_display_widgets[imageProcessing_way]
        #参数: 1.ID; 2.area; 3.X; 4.Y; 5.total; 6.miss;  7.算法时间; 8. 间隔时间; 9.筛选状态


        if imageProcessing_way == 0: # cell flow through _roi
            ID_lb ,area_lb, x_lb, y_lb,total_lb,algorithm_time_lb,interval_time_lb = self.roi_display_lb[imageProcessing_way]
            self.cell_ID += 1
            self.totalNumb_capture = self.totalNumb_capture + total_add
            ID = self.cell_ID
            total_number = self.totalNumb_capture
            miss_number  = "NULL"
            "单独把Capture ROI提出来"
            capture_roi_x = self.captureROI_X
            capture_roi_width = self.captureROI_width
            capture_roi_frame = roi_frame[:, capture_roi_x:capture_roi_x+capture_roi_width]
            capture_processed_frame = processed_frame[:, capture_roi_x:capture_roi_x+capture_roi_width]
            capture_target_frame = target_frame[:, capture_roi_x:capture_roi_x+capture_roi_width]
            #显示原始图像
            self.display_ROI_image(capture_roi_frame,self.ui.lb_captureROIView_original)
            #显示形态学运算后的二值化图像
            self.display_ROI_image(capture_processed_frame,self.ui.lb_captureROIView_processed)
            #显示把目标颗粒轮廓勾勒出来的原始图像
            self.display_ROI_image(capture_target_frame,self.ui.lb_captureROIView_target)

            ID_lb.setText(str(self.cell_ID))
            area_lb.setText(str(cell_area))
            x_lb.setText(str(cell_cX))
            y_lb.setText(str(cell_cY))
            total_lb.setText(str(self.totalNumb_capture))
            algorithm_time_lb.setText(str(algorithm_time))
            interval_time_lb.setText(str(interval_time))

        elif imageProcessing_way == 1: # trapped_roi
            ID_lb ,area_lb,total_lb,miss_lb,roi_state_lb = self.roi_display_lb[imageProcessing_way]
            self.totalNumb_trapped = self.totalNumb_trapped + total_add
            self.trappedCell_miss  = self.trappedCell_miss + miss_add
            total_number = self.totalNumb_trapped
            miss_number  = self.trappedCell_miss
            ID =self.cell_ID
            ID_lb.setText(str(self.cell_ID))
            area_lb.setText(str(cell_area))
            total_lb.setText(str(self.totalNumb_trapped))
            miss_lb.setText(str(self.trappedCell_miss))
            roi_state_lb.setText(str(processing_state))

        elif imageProcessing_way == 2: # relese_roi
            ID_lb,total_lb,algorithm_time_lb,interval_time_lb = self.roi_display_lb[imageProcessing_way]
            self.totalNumb_relese = self.totalNumb_relese + total_add
            ID =self.cell_ID
            ID_lb.setText(str(self.cell_ID))
            total_lb.setText(str(self.totalNumb_relese))
            algorithm_time_lb.setText(str(algorithm_time))
            interval_time_lb.setText(str(interval_time))

        elif imageProcessing_way == 4: # collected_roi
            ID_lb ,area_lb, x_lb, y_lb,total_lb,miss_lb,algorithm_time_lb,interval_time_lb,roi_state_lb = self.roi_display_lb[imageProcessing_way]
            self.totalNumb_collected = self.totalNumb_collected + total_add
            self.collectedCell_miss  = self.collectedCell_miss + miss_add
            ID = self.cell_ID
            ID_lb.setText(str(self.cell_ID))
            area_lb.setText(str(cell_area))
            x_lb.setText(str(cell_cX))
            y_lb.setText(str(cell_cY))
            total_lb.setText(str(self.totalNumb_collected))
            miss_lb.setText(str(self.collectedCell_miss))
            algorithm_time_lb.setText(str(algorithm_time))
            interval_time_lb.setText(str(interval_time))
            roi_state_lb.setText(str(processing_state))

        elif imageProcessing_way == 7: # function_measurement_roi
            ID_lb ,total_lb,miss_lb,roi_state_lb,bottom_lb = self.roi_display_lb[imageProcessing_way]
            ID = self.cell_ID
            self.totalNumb_functionMeasurement_end = self.totalNumb_functionMeasurement_end + total_add
            self.functionMeasurement_end_miss  = self.functionMeasurement_end_miss + miss_add
            ID_lb.setText(str(self.cell_ID))
            total_lb.setText(str(self.totalNumb_functionMeasurement_end))
            miss_lb.setText(str(self.functionMeasurement_end_miss))
            roi_state_lb.setText(str(processing_state))
            bottom = ROI_para["max_bottom_y"]
            bottom_lb.setText(str(bottom))
 
        #创建带有时间戳的数据记录
        record = {
            'ID':ID,
            'roi_x': roi_x,
            'roi_y': roi_y,
            'roi_w': roi_w,
            'roi_h': roi_h,
            'total_number':total_number,
            'miss_number':miss_number,
            'algorithm_time_μs' : algorithm_time,
            'interval_time_μs' : interval_time,
            'cell_area' : cell_area,
            'cell_cX' : cell_cX,
            'cell_cY' : cell_cY,
            'timestamp': datetime.now().strftime("%H:%M:%S:%f")[:-3],#保留到毫秒
            'processing_way': ROI_para["imageProcessing_way"],  # 保留处理类型标识
            'Lenth(bottom)':bottom,
        }
        # 加入统一队列
        self.roi_data_queue.append(record)
        #显示队列的元素个数
        self.ui.spb_roiDataNumber.setValue(len(self.roi_data_queue))
        
        #显示原始图像
        self.display_ROI_image(roi_frame,original_view)
        #显示形态学运算后的二值化图像
        self.display_ROI_image(processed_frame,processed_view)
        #显示把目标颗粒轮廓勾勒出来的原始图像
        self.display_ROI_image(target_frame,target_view)

        if self.btn_saveROIImage_state:
            self.save_ROI_image(roi_frame,imgROIName,"Original")
            self.save_ROI_image(processed_frame,imgROIName,"Binary")
            self.save_ROI_image(target_frame,imgROIName,"processed")
    def display_ROI_image(self, frame, ui_lb_View):
        try:
            # 获取原始图像的尺寸
            original_height, original_width = frame.shape[:2]
            # 获取 QLabel 的尺寸
            label_width = ui_lb_View.width()
            label_height = ui_lb_View.height()
            
            # 计算缩放比例（完全覆盖 QLabel）
            scale_width = label_width / original_width
            scale_height = label_height / original_height
            scale = min(scale_width, scale_height)  # 选择较大的比例
            
            # 计算缩放后的尺寸
            display_width = int(original_width * scale)
            display_height = int(original_height * scale)
            
            # 调整图像大小
            display_frame = cv2.resize(cv2.cvtColor(frame, cv2.COLOR_GRAY2BGR), (display_width, display_height))
            
            # 转换为 QImage
            h, w, ch = display_frame.shape
            bytes_per_line = ch * w
            q_img = QImage(display_frame.data, w, h, bytes_per_line, QImage.Format_BGR888)
            
            # 转换为 QPixmap
            pixmap = QPixmap.fromImage(q_img)
            
            # 计算裁剪区域（居中裁剪）
            x_offset = (display_width - label_width) // 2
            y_offset = (display_height - label_height) // 2
            cropped_pixmap = pixmap.copy(x_offset, y_offset, label_width, label_height)
            
            # 设置 QLabel 显示图像
            ui_lb_View.setPixmap(cropped_pixmap)
            ui_lb_View.setAlignment(Qt.AlignCenter)
        except Exception as e:
            print(f"显示错误: {str(e)}")

    def _collected_background_diff_roi(self, frame_16bit, roi_x, roi_y, roi_w, roi_h):
        roi_frame = frame_16bit[roi_y:roi_y+roi_h, roi_x:roi_x+roi_w]
        blur_roi_frame = cv2.GaussianBlur(roi_frame.astype(np.float32), (3,3), sigmaX=0.8).astype(np.uint16)
        roi_background_frame = self.background_frame[roi_y:roi_y+roi_h, roi_x:roi_x+roi_w]
        diff_roi_frame = cv2.absdiff(roi_background_frame, blur_roi_frame)
        _, binary = cv2.threshold(
            diff_roi_frame,
            self.ui.spb_threshold_Bi.value(),
            65535,
            cv2.THRESH_BINARY,
        )
        binary_8bit = cv2.convertScaleAbs(binary, alpha=255.0/65535.0)
        collected_kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3,3))
        closed = cv2.morphologyEx(binary_8bit, cv2.MORPH_CLOSE, collected_kernel, iterations=1)
        return cv2.morphologyEx(closed, cv2.MORPH_OPEN, collected_kernel, iterations=1)

    def ROI_live_view(self,display_frame,roi_x,roi_y,width,height,B,G,R):
        """显示框选ROI的区域"""
        x_scaled = int(roi_x * self.Ratio_x)
        y_scaled = int(roi_y * self.Ratio_y)
        width_scaled = int(width * self.Ratio_x)
        height_scaled = int(height * self.Ratio_y)
        cv2.rectangle(display_frame,(x_scaled , y_scaled),(x_scaled + width_scaled, y_scaled + height_scaled),(B,G,R),1)

    def save_ROI_image(self,frame,imgROIName,imgClassName):
        """把 ROI 图像快照交给后台写盘线程，保持旧目录/命名格式。"""
        frame = np.array(frame, copy=True)
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-4]  # 去掉最后三位微秒，保留到毫秒
        folder_name = Path(str(time.strftime("%Y%m%d")) + "_image")
        filename = folder_name / f"{timestamp}_{imgROIName}_{imgClassName}.jpg"

        def _write():
            folder_name.mkdir(parents=True, exist_ok=True)
            if not cv2.imwrite(str(filename), frame):
                raise OSError(f"OpenCV failed to write {filename}")
            return str(filename)

        self._roi_image_executor.submit(_write)
    
    # Fast Camera Video Save 模块 
    def btn_enterSaveModel_function(self):
        if self.btn_enterVideoSaveModel_state:
            self.ui.btn_enterSaveModel.setStyleSheet("background-color: #E1E1E1")
            self.btn_enterVideoSaveModel_state = False
            self.FastCameraThread.camera_worker.trigger_buffer.btn_videoSavingModel_state = False #是否进入图像保存模式，即开始记录pre_trigger的数据
            self.ui.btn_snap.setEnabled(False)
            self.ui.btn_triggerSaveVideo.setEnabled(False)
        else:
            # 初始化关闭标识
            self.clouseVideoSivingModel = False
            self.ui.btn_enterSaveModel.setStyleSheet("background-color: #4EEE94")
            self.btn_enterVideoSaveModel_state = True
            self.FastCameraThread.camera_worker.trigger_buffer.btn_videoSavingModel_state = True
            self.ui.btn_snap.setEnabled(True)
            self.ui.btn_triggerSaveVideo.setEnabled(True)            
            if self.btn_missEventVideoSaveModel_state:
                self.btn_missEventVideoSaveModel_function()

    # sCMOS Video Save 模块 
    def btn_sCMOS_enterSaveModel_function(self):
        if self.btn_sCMOS_enterSaveModel_state:
            self.ui.btn_sCMOS_enterSaveModel.setStyleSheet("background-color: #E1E1E1")
            self.btn_sCMOS_enterSaveModel_state = False
            self.sCMOSCameraThread.sCMOS_camera_worker.sCMOS_trigger_buffer.btn_videoSavingModel_state = False #是否进入图像保存模式，即开始记录pre_trigger的数据
            self.ui.btn_sCMOS_snap.setEnabled(False)
            self.ui.btn_sCMOS_videoSave.setEnabled(False)
        else:
            # 初始化关闭标识
            self.clouse_sCMOSVideoSivingModel = False 
            self.btn_sCMOS_enterSaveModel_state = False
            self.ui.btn_sCMOS_enterSaveModel.setStyleSheet("background-color: #4EEE94")
            self.btn_sCMOS_enterSaveModel_state = True
            self.sCMOSCameraThread.sCMOS_camera_worker.sCMOS_trigger_buffer.btn_videoSavingModel_state = True
            self.ui.btn_sCMOS_snap.setEnabled(True)
            self.ui.btn_sCMOS_videoSave.setEnabled(True)  

    def btn_missEventVideoSaveModel_function(self):
        if self.btn_missEventVideoSaveModel_state:
            self.btn_missEventVideoSaveModel_state = False
            self.ui.btn_missEventVideoSaveModel.setStyleSheet("background-color: #E1E1E1")
        else:
            self.btn_missEventVideoSaveModel_state = True
            self.ui.btn_missEventVideoSaveModel.setStyleSheet("background-color: #4EEE94")
            if self.btn_enterVideoSaveModel_state:
                self.btn_enterSaveModel_function()   
        self.update_image_processing_para()     

    def btn_sCMOS_snap_function(self):
        """sCMOS保存单张图片"""
        self.ui.btn_sCMOS_snap.setEnabled(False)
        self.sCMOSCameraThread.sCMOS_camera_worker.cameraSnap_state = True
        self.ui.btn_sCMOS_snap.setEnabled(True)
    def btn_sCMOS_videoSave_function(self):
        """触发保存视频"""
        if self.btn_sCMOS_enterSaveModel_state:
            try:
                # 触发保存事件
                self.sCMOSCameraThread.sCMOS_camera_worker.sCMOS_trigger_buffer.trigger_event()
                # 更新按钮状态为保存中
                self.ui.btn_sCMOS_videoSave.setStyleSheet("background-color: #4EEE94")
                self.ui.btn_sCMOS_videoSave.setEnabled(False)  # 防止重复点击
            except Exception as e:
                print(f"触发保存失败: {e}")

    @pyqtSlot(int)
    def slot_handle_sCMOS_save_video_finished(self, state):
         """处理保存完成信号,隔离信号,不然会一直触发trigger"""
         if state == 1:
            # 恢复按钮状态
            self.ui.btn_sCMOS_videoSave.setEnabled(True)
            self.ui.btn_sCMOS_videoSave.setStyleSheet("background-color: #E1E1E1")
            self.btn_sCMOS_enterSaveModel_function()

    def btn_snap_function(self):
        """fastCamera保存单张图片"""
        self.ui.btn_snap.setEnabled(False)
        self.FastCameraThread.camera_worker.cameraSnap_state = True
        self.ui.btn_snap.setEnabled(True)
    def btn_triggerSaveVideo_function(self):
        """触发保存视频"""
        if self.btn_enterVideoSaveModel_state:
            try:
                # 触发保存事件
                self.FastCameraThread.camera_worker.trigger_buffer.trigger_event()
                # 更新按钮状态为保存中
                self.ui.btn_triggerSaveVideo.setStyleSheet("background-color: #4EEE94")
                self.ui.btn_triggerSaveVideo.setEnabled(False)  # 防止重复点击
            except Exception as e:
                print(f"触发保存失败: {e}")
    @pyqtSlot(int)
    def slot_handle_save_video_finished(self, state):
         """处理保存完成信号,隔离信号,不然会一直触发trigger"""
         if state == 1:
            # 恢复按钮状态
            self.ui.btn_triggerSaveVideo.setEnabled(True)
            self.ui.btn_triggerSaveVideo.setStyleSheet("background-color: #E1E1E1")
            if self.clouseVideoSivingModel:
                self.btn_enterSaveModel_function()

    @pyqtSlot()
    def slot_closeVideoSavingModel(self):
        self.clouseVideoSivingModel = True

    # Trigger Control 模块
    def btn_triggerCapture_function(self):
        """"Trigger信号相关函数"""
        #self.ui.btn_triggerCapture.setEnabled(False)
        self.signal_btn_triggerCapture.emit()
    @pyqtSlot()
    def slot_btn_triggerCapture_finish(self):   
        self.ui.btn_triggerCapture.setEnabled(True)
    def btn_triggerReleaseSort_function(self):
        """"Trigger信号相关函数"""
        # 禁用按钮，防止重复点击
        self.ui.btn_triggerReleaseSort.setEnabled(False)
        self.signal_btn_triggerReleaseSort.emit()
    @pyqtSlot()
    def slot_btn_triggerReleaseSort_finish(self):
        self.ui.btn_triggerReleaseSort.setEnabled(True)
    def btn_triggerRelease_function(self):# 默认值为0，表示仅仅进行release Trigger
        """"Release信号相关函数"""
        # 禁用按钮，防止重复点击
        self.ui.btn_triggerRelease.setEnabled(False)
        self.signal_btn_triggerRelease.emit()
    @pyqtSlot()
    def slot_btn_triggerRelease_finish(self):
        self.ui.btn_triggerRelease.setEnabled(True)
    @pyqtSlot()
    def slot_btn_triggerFunction_function(self):
        """"Function只等待设定时间,不向单片机发送指令"""
        self.ui.btn_triggerFunction.setEnabled(False)
        QTimer.singleShot(
            int(self.ui.spb_triggerFunction_time.value()),
            Qt.PreciseTimer,
            self._finish_manual_function_wait,
        )
    @pyqtSlot()
    def _finish_manual_function_wait(self):
        """手动Function按钮只负责等待,不进入自动分选判定。"""
        self.ui.btn_triggerFunction.setEnabled(True)

    #自动筛选路径的Function等待结束后,根据checkbox判断是否为目标细胞
    @pyqtSlot()
    def slot_btn_triggerFunction_finish(self):
        self.ui.btn_triggerFunction.setEnabled(True)
        #第一位只能是7；第二位： -1:非目标细胞; 0:非目标细胞,miss了; 1:目标细胞
        if self.ui.chb_isTarget.isChecked():
            self.signal_isTarget.emit(7,1)
            print("假装是目标细胞")
        else:
            self.signal_isTarget.emit(7,-1)
            print("假装非目标细胞")


    # 手动rinse 管道 模块
    def btn_rinseChannelCapture_function(self):
        """手动控制润洗筛选通道"""
        if self.btn_rinseChannelCapture_state:
            self.ui.btn_rinseChannelCapture.setStyleSheet("background-color: #E1E1E1")
            self.btn_rinseChannelCapture_state = False
            self.ui.btn_rinseChannelSort.setEnabled(True)
            self.ui.btn_rinseChannelRelease.setEnabled(True)
            self.ui.btn_enterRinseChannelModel.setEnabled(True)
            self.signal_btn_rinseChannel_OFF.emit()
        else:
            self.ui.btn_rinseChannelCapture.setStyleSheet("background-color: #4EEE94")
            self.btn_rinseChannelCapture_state = True
            self.ui.btn_rinseChannelSort.setEnabled(False)
            self.ui.btn_rinseChannelRelease.setEnabled(False)
            self.ui.btn_enterRinseChannelModel.setEnabled(False)
            self.signal_btn_rinseChannelCapture.emit()
    def btn_rinseChannelSort_function(self):
        """手动控制润洗筛选通道"""
        if self.btn_rinseChannelSort_state:
            self.ui.btn_rinseChannelSort.setStyleSheet("background-color: #E1E1E1")
            self.btn_rinseChannelSort_state = False
            self.ui.btn_rinseChannelCapture.setEnabled(True)
            self.ui.btn_rinseChannelRelease.setEnabled(True)
            self.ui.btn_enterRinseChannelModel.setEnabled(True)
            self.signal_btn_rinseChannel_OFF.emit()
        else:
            self.ui.btn_rinseChannelSort.setStyleSheet("background-color: #4EEE94")
            self.btn_rinseChannelSort_state = True
            self.ui.btn_rinseChannelCapture.setEnabled(False)
            self.ui.btn_rinseChannelRelease.setEnabled(False)
            self.ui.btn_enterRinseChannelModel.setEnabled(False)
            self.signal_btn_rinseChannelSort.emit()
    def btn_rinseChannelRelease_function(self):
        """手动控制润洗筛选通道"""
        if self.btn_rinseChannelRelease_state:
            self.ui.btn_rinseChannelRelease.setStyleSheet("background-color: #E1E1E1")
            self.btn_rinseChannelRelease_state = False
            self.ui.btn_rinseChannelSort.setEnabled(True)
            self.ui.btn_rinseChannelCapture.setEnabled(True)
            self.ui.btn_enterRinseChannelModel.setEnabled(True)
            self.signal_btn_rinseChannel_OFF.emit()
        else:
            self.ui.btn_rinseChannelRelease.setStyleSheet("background-color: #4EEE94")
            self.btn_rinseChannelRelease_state = True
            self.ui.btn_rinseChannelSort.setEnabled(False)
            self.ui.btn_rinseChannelCapture.setEnabled(False)
            self.ui.btn_enterRinseChannelModel.setEnabled(False)
            self.signal_btn_rinseChannelRelease.emit()
            #发送信号开启。。。

    def btn_enterRinseChannelModel_function(self):
        if self.btn_enterRinseChannelModel_state:
            self.ui.btn_enterRinseChannelModel.setStyleSheet("background-color: #E1E1E1")
            self.btn_enterRinseChannelModel_state = False
            # 判断是否有工作的模块
            if self.btn_rinseChannelCapture_state:
                self.btn_rinseChannelCapture_function()
            elif self.btn_rinseChannelRelease_state:
                self.btn_rinseChannelRelease_function()
            elif self.btn_rinseChannelSort_state:
                self.btn_rinseChannelSort_function()
            self.ui.btn_rinseChannelSort.setEnabled(False)
            self.ui.btn_rinseChannelCapture.setEnabled(False)
            self.ui.btn_rinseChannelRelease.setEnabled(False)
            #发送信号关闭。。。
        else:
            self.ui.btn_enterRinseChannelModel.setStyleSheet("background-color: #4EEE94")
            self.btn_enterRinseChannelModel_state = True
            self.ui.btn_rinseChannelSort.setEnabled(True)
            self.ui.btn_rinseChannelCapture.setEnabled(True)
            self.ui.btn_rinseChannelRelease.setEnabled(True)

    def _clear_sim_preview_display(self):
        self.sim_last_preview_sequence = -1
        window = getattr(self, "sim_preview_window", None)
        if window is not None:
            window.clear_frame()

    def poll_latest_sim_preview_frame(self):
        """Deliver one latest-frame-wins snapshot to the visible Live window."""
        window = getattr(self, "sim_preview_window", None)
        controller = self.sim_preview_controller
        if controller is None or window is None or not window.isVisible() or window.isMinimized():
            return
        snapshot = controller.take_latest_frame()
        if snapshot is None or snapshot.sequence <= self.sim_last_preview_sequence:
            return
        try:
            window.set_frame(snapshot.frame, snapshot.fps)
        except Exception as exc:
            print(f"SIM preview display error: {exc}")
            return
        self.sim_last_preview_sequence = snapshot.sequence

    def eventFilter(self, watched, event):
        if watched is getattr(self.ui, "lbl_main_savePath_preview", None) and event.type() in (
            QEvent.Resize, QEvent.FontChange, QEvent.ApplicationFontChange,
        ):
            self._refresh_sim_save_path_preview()
        return super().eventFilter(watched, event)

    def btn_sCMOS_enterSaveModel_function(self):
        qw.QMessageBox.information(self, "SIM Preview", "SIM preview mode does not use the old sCMOS save module.")

    def btn_sCMOS_snap_function(self):
        qw.QMessageBox.information(self, "SIM Preview", "Snapshot saving for the legacy sCMOS module has been disabled.")

    def btn_sCMOS_videoSave_function(self):
        qw.QMessageBox.information(self, "SIM Preview", "Video saving for the legacy sCMOS module has been disabled.")

    @pyqtSlot(int)
    def slot_handle_sCMOS_save_video_finished(self, state):
        self.ui.btn_sCMOS_videoSave.setEnabled(False)
        self.ui.btn_sCMOS_videoSave.setStyleSheet("background-color: #E1E1E1")
