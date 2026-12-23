"""两套系统共用的 SIM 主界面 ``SimMainWindow``。

从微流控主窗口 ``control_wangbo/main.py`` 抽出：SIM 的方法原样搬到同目录的混入类里，
窗口生命周期（构造、接线、关闭、心跳）在这里，系统专用的部分走钩子。微流控主窗口
``MainWindow(SimMainWindow)`` 覆盖钩子加上微流控那一列。FLM 到第二步才改为直接用这个类，
第一步仍借用微流控主窗口；第一步里单独构造的 ``SimMainWindow`` 只给测试用（参数文件的几个方法是空实现）。
"""

from __future__ import annotations

import copy
import re
from collections.abc import Mapping
from dataclasses import dataclass
from PyQt5.QtCore import QEvent, QMetaObject, QSize, Qt, pyqtSlot, pyqtSignal, QTimer
import PyQt5.QtWidgets as qw
import time
from pathlib import Path
from typing import Callable
from PyQt5.QtWidgets import QScrollArea
from sim_control.config_lock import ConfigLock
from sim_control.config_store import default_config_path, load_app_config, save_app_config
from sim_control.config_writer import ConfigWriter
from sim_control.legacy_settings import clone_sim_app_config
from sim_control.models import AppConfig
from sim_control.live_view import SimLiveViewWindow
from sim_control.runtime_diagnostics import RuntimeDiagnostics
from sim_control.sim_camera_presets import (
    DEFAULT_SIM_CAMERA_SIZE,
    SIM_CAMERA_SIZE_PRESETS,
    SIM_CAMERA_ROI_STEP_PX,
)
from sim_control.main_window.helpers import logger
from sim_control.ui_sim_main_panel import Ui_panel_sim
from sim_control.main_window.runtime import RuntimeMixin
from sim_control.main_window.camera_preview import CameraPreviewMixin
from sim_control.main_window.slm_find_sample import SlmFindSampleMixin
from sim_control.main_window.led import LedMixin
from sim_control.main_window.zscan import ZScanMixin
from sim_control.main_window.daq import DaqMixin
from sim_control.main_window.recon import ReconMixin
from sim_control.main_window.acquisition import AcquisitionMixin
from sim_control.main_window.save_path import SaveLocationState, SavePathMixin
from sim_control.main_window.sim9_batch import Sim9BatchMixin
from sim_control.main_window.settings import SettingsMixin
from sim_control.main_window import runtime as _runtime
from sim_control.main_window import camera_preview as _camera_preview
from sim_control.main_window import slm_find_sample as _slm_find_sample
from sim_control.main_window import zscan as _zscan
from sim_control.main_window import daq as _daq
from sim_control.main_window import recon as _recon
from sim_control.main_window import acquisition as _acquisition
from sim_control.main_window import save_path as _save_path
from sim_control.main_window import sim9_batch as _sim9_batch_module
from sim_control.main_window import settings as _settings


WINDOW_STYLE_PATH = Path(__file__).with_name("window_style.qss")
WINDOW_STYLE_ROOT_PLACEHOLDER = "__ROOT__"
SIM_WINDOW_OBJECT_NAME = "SimMainWindow"
SIM_WINDOW_TITLE = "SIM Control"
# Designer 自动起名的布局容器（layoutWidget、layoutWidget1……），代码里不用，挂到 self.ui 时跳过。
_DESIGNER_LAYOUT_WIDGET = re.compile(r"layoutWidget\d*")


def _write_config_snapshot(config: AppConfig, path: Path) -> None:
    """给 ``ConfigWriter`` 的写盘函数：调用时才取模块全局的 ``save_app_config``，测试替换它才拦得住后台写盘。"""
    save_app_config(config, path)


def load_window_style(root_object_name: str) -> str:
    """读窗口样式表，把根选择器换成窗口自己的对象名。

    微流控主窗口仍用 ``CellSorting_ui.ui`` 里那份；有测试核对两份除根名字以外完全相同。
    """
    text = WINDOW_STYLE_PATH.read_text(encoding="utf-8")
    return text.replace(WINDOW_STYLE_ROOT_PLACEHOLDER, root_object_name)


@dataclass
class _CloseFinalSave:
    """关窗最终保存阶段的状态：最终快照的版本、结局和写失败弹窗的状态。

    ``version`` 为 None 表示最终快照没有交给写盘线程（生成快照出错、提交出错，或写盘线程已封口、已停止）。
    ``outcome`` 是 None（还在等）、``"written"``（写成了）或 ``"failed"``（写失败，``reason`` 是原因）。
    ``discarding`` 为真表示用户选了“不保存，直接关闭”，只等写盘线程退出。
    """

    version: int | None = None
    outcome: str | None = None
    reason: str = ""
    dialog_open: bool = False
    discarding: bool = False


# SimMainWindow 是两套系统共用的 SIM 主界面。各功能的方法分在同目录的混入类里；
# 微流控主窗口继承它，再通过下面的系统钩子加上微流控那一列。
class SimMainWindow(
    RuntimeMixin,
    CameraPreviewMixin,
    SlmFindSampleMixin,
    LedMixin,
    ZScanMixin,
    DaqMixin,
    ReconMixin,
    AcquisitionMixin,
    Sim9BatchMixin,
    SavePathMixin,
    SettingsMixin,
    qw.QWidget,
):
    """两套系统共用的 SIM 主界面：SIM 配置、预览、硬件状态和正式采集入口。

    构造顺序与搬家前的微流控主窗口相同；系统专用的部分放在钩子里（默认什么都不做），
    由子类覆盖：``_build_content``、``_init_system_display``、``_connect_system_controls``、
    ``_init_system_state``、``_load_startup_settings``、``_close_system_begin``、
    ``_system_busy_threads``、``_close_system_workers``、``_close_system_final``、
    ``_system_heartbeat_operation``、``_system_heartbeat_queues``、``_close_system_requested``、
    ``_close_system_quiesce``、``_content_widget``。
    """

    # Z-Scan 后台 worker 的进度事件经此信号转回 GUI 主线程（禁止 worker 线程直接动控件）。
    signal_zscan_status = pyqtSignal(str, dict)
    # B6：GUI 线程跨线程向常驻 recon worker 下发配置快照（queued slot），不裸 setter。
    signal_reconstruction_config_changed = pyqtSignal(object)
    signal_request_raw_save = pyqtSignal(object, str)
    signal_request_single_frame_save = pyqtSignal(str, object, str, dict)
    # 保存文件夹的编号扫描在后台线程做，结果（请求号、文件夹、编号代次、ScanResult）经此信号回界面线程。
    signal_sim_save_scan_finished = pyqtSignal(object)

    def __init__(
        self,
        *,
        config: AppConfig | None = None,
        config_lock: ConfigLock | None = None,
        foreign_config_paths: Mapping[str, str] | None = None,
        expected_red_laser_nm: int | None = None,
    ):
        """``config`` 是启动流程已读好的本系统配置，不给就自己 ``load_app_config()``（测试用）；
        ``config_lock`` 是启动流程拿到的配置锁，由关窗流程释放，不给为 None；
        ``foreign_config_paths`` 是另一套系统的本机配置路径（系统名 -> 路径），由各系统入口的窗口工厂按系统
        登记表传入（``sim_control`` 不能 import ``systems``），Save 按路径拒绝覆盖它们。"""
        super().__init__()
        self._initial_height_fitted = False
        self._foreign_config_paths = dict(foreign_config_paths or {})
        self._expected_red_laser_nm = expected_red_laser_nm
        self.sim_app_config = config if config is not None else load_app_config()
        if expected_red_laser_nm is not None and self.sim_app_config.red_laser_nm != expected_red_laser_nm:
            raise ValueError(
                f"Expected red laser {expected_red_laser_nm} nm, got {self.sim_app_config.red_laser_nm} nm"
            )
        self._build_content()
        self._config_lock = config_lock
        SimMainWindow._init_config_writer(self)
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
        self._sim9_batch = None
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
        self._sim_pending_laser_nm = None
        self._sim_slm_stop_error = ""
        self._sim_pattern_error = ""
        self._sim_slm_needs_daq_reset = False
        self._sim_alignment_disconnect_pending = False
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
        # 保存位置状态（文件夹、编号代次、核对状态、请求号、本次已预留的最大号），见 save_path.py。
        self._sim_save_state = SaveLocationState()
        self.signal_sim_save_scan_finished.connect(self._on_sim_save_scan_finished)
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
        # 系统自己的显示定时器（微流控：高速相机显示）
        self._init_system_display()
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
        # 关闭重试的通用状态（搬家前和微流控状态写在一起，顺序不变）
        self._legacy_close_retry_scheduled = False
        # 关闭请求只在 GUI 线程内短暂重试；原生 SDK 不返回时不继续制造
        # 无限 close() 事件，保留后台线程引用并把状态交给用户/后续完成信号。
        self._close_retry_started_at = None
        self._close_retry_timeout_reported = False
        self._close_retry_timeout_s = 5.0
        self._close_legacy_cleanup_pending = False
        # 系统自己的状态和后台对象（微流控：计数、线程句柄、高速相机和串口枚举、ROI 记录）
        self._init_system_state()
        # 恢复标志位
        self.is_auto_loading = False
        self._loading_configure_settings = False
        # 启动设置：保存路径用配置里的 save 段，系统参数用 system_settings 段
        try:
            self._load_startup_settings()
        except BaseException:
            # 构造失败：别让写盘线程和扫描结果留在半成品窗口上。
            SimMainWindow._cancel_sim_save_folder_scans(self)
            self._config_writer.stop(0.0)
            raise
        self.sync_sim_camera_controls_from_config()
        self.refresh_sim_settings_summary()
        self._refresh_initial_sim_devices()
        self.setup_led_power_control()

    @pyqtSlot()
    def _check_aotf_live_health(self):
        controller = getattr(self, "sim_acquisition_controller", None)
        if SimMainWindow._aotf_config(self) is None or controller is None:
            return
        try:
            controller.check_aotf_live_health()
        except Exception as exc:
            # Never auto-acknowledge a lost static NI subprocess. The DAQ is
            # latched and already attempts both safe writes in the background.
            self._sim_preview_pattern_stop_failed = True
            self._sim_slm_stop_error = str(exc)
            SimMainWindow._invalidate_aotf_power_update(self)
            logger.error("AOTF Live: output state unknown: %s", exc)
            SimMainWindow._set_sim_live_status(self, "Live Laser: " + str(exc))
            self.update_sim_slm_controls()
            self.update_sim_camera_action_buttons()

    def _runtime_heartbeat(self):
        SimMainWindow._check_aotf_live_health(self)
        # An SLM watchdog can disarm Live while its native command is blocked.
        # Refresh just the color; do not interrupt slider edits or wait on NI.
        if SimMainWindow._aotf_config(self) is not None:
            SimMainWindow._sync_live_laser_indicator(self)
        SimMainWindow._show_slm_command_progress(self)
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
        elif (system_operation := self._system_heartbeat_operation()) is not None:
            operation = system_operation
        elif getattr(self, "_daq_test_thread", None) is not None:
            operation = "daq_test"
        elif bool(getattr(controller, "is_busy", False)):
            operation = "acquisition"
        else:
            operation = "idle"
        queues = {
            "daq_test": int(getattr(self, "_daq_test_thread", None) is not None),
            "sim_device_refresh": int(getattr(self, "_sim_device_refresh_thread", None) is not None),
            "sim_hardware_command": int(getattr(self, "_sim_hardware_command_thread", None) is not None),
            "daq_refresh": int(getattr(self, "_main_daq_refresh_thread", None) is not None),
        }
        # 系统自己的队列计数（微流控：高速相机、单片机、枚举线程、识别丢帧）排在最后。
        queues.update(self._system_heartbeat_queues())
        self.runtime_diagnostics.beat(operation=operation, queues=queues)

    # 关闭界面
    def closeEvent(self, event):
        """
        重写关闭事件，清理资源
        """
        # A close retry is deliberately bounded.  A vendor call that never
        # returns must not turn the GUI event loop into an endless stream of
        # synthetic close events; the live worker references remain owned by
        # this window until their finished signal arrives.
        if getattr(self, "_close_accepted", False):
            # 已经接受过关闭：迟到的信号（例如写盘线程的 stopped）再触发关闭时，不重复做收尾。
            event.accept()
            return
        if getattr(self, "_close_retry_timeout_reported", False):
            self._close_retry_timeout_reported = False
            self._close_retry_started_at = None
        if not getattr(self, "_sim_stage_position_closing", False):
            # 第一次进入：先让系统关掉“接受新一轮”的开关，再置位关闭标志，再让系统停自动流程，
            # 最后做 SIM 自己的清理；两个钩子出错只记日志，不能让窗口关不掉。
            SimMainWindow._call_close_hook(self, "_close_system_requested")
            self._sim_stage_position_closing = True
            cancel_offline = getattr(self, "_cancel_offline_wiener", None)
            if callable(cancel_offline):
                cancel_offline()
            SimMainWindow._sim9_batch_cancel(self, closing=True)
            config_menu = getattr(self, "_config_menu_button", None)
            if config_menu is not None:
                config_menu.setEnabled(False)
            self._sim_pending_laser_nm = None
            for attr in ("_sim_alignment_cancel", "_sim_preview_activation_cancel"):
                cancel = getattr(self, attr, None)
                if cancel is not None:
                    cancel.set()
            if getattr(self, "_sim_hardware_command_dispatch", None) is not None:
                self.update_sim_slm_controls()
            logger.info("Window close requested, stopping SLM illumination before device release")
            SimMainWindow._call_close_hook(self, "_close_system_quiesce")
            SimMainWindow._cancel_sim_live_request(self)
            SimMainWindow._hide_sim_live_view(self)
            SimMainWindow._cancel_sim_save_folder_scans(self)
            SimMainWindow._drop_config_write_watchers(self)
        self._widefield_preparing = None
        if SimMainWindow._single_capture_camera_busy(self):
            self.sim_preview_requested = False
            self.sim_preview_restart_requested = False
            self.sim_preview_controller.stop(wait=False)
        # 系统自己的显示定时器（微流控：高速相机显示）
        self._close_system_begin()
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
            SimMainWindow._schedule_close_retry(self, delay_ms=50)
            event.ignore()
            return
        self._sim_formal_close_pending = False
        if SimMainWindow._widefield_cleanup_pending(self):
            if not getattr(self, "_widefield_close_retry_attempted", False):
                self._widefield_close_retry_attempted = True
                SimMainWindow._retry_widefield_cleanup(self)
            event.ignore()
            return
        if SimMainWindow._sim_alignment_engaged(self):
            SimMainWindow._request_sim_alignment(self, None)
            if SimMainWindow._sim_alignment_engaged(self):
                SimMainWindow._schedule_close_retry(self, delay_ms=100)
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
            SimMainWindow._schedule_close_retry(self, delay_ms=100)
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
            or any([thread is not None for thread in self._system_busy_threads()])
            or getattr(self, "_daq_test_thread", None) is not None
        ):
            SimMainWindow._schedule_close_retry(self, delay_ms=50)
            event.ignore()
            return
        if led is not None and not led.is_shutdown:
            event.ignore()
            return
        # 系统自己的后台 worker（微流控：单片机和高速相机）也必须走 worker 内部收尾；GUI 不得 wait() 原生线程。
        if self._close_system_workers():
            self._close_legacy_cleanup_pending = True
            event.ignore()
            self._schedule_legacy_close_retry()
            return
        self._close_legacy_cleanup_pending = False
        if getattr(self, "_single_capture_job", None) is not None:
            # Let the camera and any already submitted TIFF finish before teardown.
            SimMainWindow._schedule_close_retry(self, delay_ms=50)
            event.ignore()
            return
        # SIM 预览/采集 controller 和写盘线程也必须等各自的 finished 握手；
        # 这里仅提交关闭请求，绝不在 GUI 线程 wait 原生 SDK。
        preview_done = SimMainWindow._request_owner_shutdown(getattr(self, "sim_preview_controller", None))
        if (preview_done and getattr(self, "sim_slm_connected", False)
                and SimMainWindow._async_sim_hardware_available(self)
                and getattr(controller, "shutdown_trace", False) is None
                and not getattr(controller, "_shutdown_requested", False)):
            controller.shutdown_trace = SimMainWindow._new_command_trace(self, "SLM shutdown")
            self.update_sim_slm_controls()
        controller_done = preview_done and SimMainWindow._request_owner_shutdown(
            getattr(self, "sim_acquisition_controller", None)
        )
        self.shutdown_sim_raw_stack_save_worker()
        self.shutdown_sim_reconstruction_worker()
        pipeline_done = (
            getattr(self, "sim_raw_stack_save_thread", None) is None
            and getattr(self, "sim_recon_thread", None) is None
            and getattr(self, "_offline_wiener_thread", None) is None
        )
        if not (preview_done and controller_done and pipeline_done):
            self._sim_controller_close_pending = True
            event.ignore()
            self._schedule_legacy_close_retry()
            return
        # 保存最终配置：生成最终快照、交给写盘线程、等结局；还没结局时窗口保持打开（见 _finish_config_on_close）。
        if not SimMainWindow._finish_config_on_close(self, event):
            return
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
        # 系统自己的最后清理（微流控：两个 ROI 写盘线程池）
        self._close_system_final()
        self._close_accepted = True
        logger.info("Window cleanup complete")
        event.accept()

    def _install_config_menu(self):
        """Keep configuration actions beside the SIM tabs, without a menu row."""
        tabs = self.ui.tabWidget_simConfiguration
        button = qw.QPushButton("配置", tabs)
        button.setObjectName("btnSimConfigMenu")
        button.setToolTip("导入或导出当前系统的配置")
        button.setSizePolicy(qw.QSizePolicy.Minimum, qw.QSizePolicy.Fixed)
        menu = qw.QMenu(button.text(), button)
        menu.setObjectName("menuSimConfig")
        import_action = menu.addAction("导入配置", self.btn_loadConfigureSettings_function)
        import_action.setObjectName("actionImportConfig")
        export_action = menu.addAction("导出配置", self.btn_saveConfigureSettings_function)
        export_action.setObjectName("actionExportConfig")
        button.setMenu(menu)
        tabs.setCornerWidget(button, Qt.TopRightCorner)
        self._config_menu_button = button
        SimMainWindow._fit_daq_page_height(self.ui)

    def UI_Init(self):
        self._install_config_menu()
        self.ui.pte_simSummary.setReadOnly(True)

        """sCMOS 相机模块"""
        
        self.ui.btn_sCMOS_connection.clicked.connect(self.btn_sCMOS_connection_function) # Connect按钮连接单片机和相机的连接函数
        self.ui.btn_sCMOS_refresh.clicked.connect(self.btn_sCMOS_refresh_function)
        self.ui.btn_sCMOS_live.clicked.connect(self.btn_sCMOS_live_function)
        if hasattr(self.ui, "btn_SLM_refresh"):
            self.ui.btn_SLM_refresh.clicked.connect(self._refresh_or_retry_slm)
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
        self._build_sim_immediate_and_acquire_controls()
        self.set_sim_camera_controls_enabled(False)
        self.update_sim_camera_action_buttons()
        self.update_sim_slm_controls()

        # 系统自己的控件接线（微流控那一列）排在 SIM 之后；两边接的是不同控件的信号，先后不影响结果。
        self._connect_system_controls()
        self.refresh_sim_settings_summary()

    def _resume_close_after_hardware(self):
        """硬件实际完成后为下一步清理重新计时，覆盖恰好跨过重试期限的回调。"""
        if getattr(self, "_close_accepted", False) or SimMainWindow._slm_stop_failed(self):
            return
        self._close_retry_started_at = None
        self._close_retry_timeout_reported = False
        SimMainWindow._schedule_close_retry(self, delay_ms=50)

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
            if SimMainWindow._slm_stop_failed(self):
                return
            self.close()

        QTimer.singleShot(max(1, int(delay_ms)), retry_close)
        return True

    def eventFilter(self, watched, event):
        if watched is getattr(self.ui, "lbl_main_savePath_preview", None) and event.type() in (
            QEvent.Resize, QEvent.FontChange, QEvent.ApplicationFontChange,
        ):
            self._refresh_sim_save_path_preview()
        return super().eventFilter(watched, event)

    def showEvent(self, event):
        super().showEvent(event)
        if not self._initial_height_fitted and not self.isMinimized():
            self._initial_height_fitted = True
            if not (self.isMaximized() or self.isFullScreen()):
                self._fit_initial_window_height()

    def _fit_initial_window_height(self, available_height=None):
        # At first show the final visible controls have
        # sizes, and the microfluidics scroll area has chosen its column layout.
        content = self._content_widget()
        scroll = getattr(self, "sim_scroll_area", None)
        if scroll is None:
            scroll = getattr(self, "cellsorting_scroll_area", None)
        if content is None or scroll is None:
            return
        self.layout().activate()
        content_layout = content.layout()
        content_layout.activate()
        minimum = content.minimumSizeHint().expandedTo(content.minimumSize())
        viewport_width = max(scroll.maximumViewportSize().width(), minimum.width())
        required = minimum.height()
        if content_layout.hasHeightForWidth():
            required = max(required, content_layout.totalHeightForWidth(viewport_width))
        root_chrome = max(0, self.height() - scroll.height())
        required += root_chrome + 2 * scroll.frameWidth()
        if minimum.width() > scroll.maximumViewportSize().width():
            required += scroll.horizontalScrollBar().sizeHint().height()

        if available_height is None:
            screen = self.screen()
            if screen is not None:
                decorations = max(0, self.frameGeometry().height() - self.height())
                available_height = max(1, screen.availableGeometry().height() - decorations)
        self.resize(self.width(), min(required, available_height) if available_height else required)

    # ---- 窗口内容 ----
    def _build_content(self):
        """建窗口内容：SIM 面板放进可滚动区域，窗口小的时候可以滚动。微流控主窗口覆盖它。"""
        # 先套样式表再建面板，与微流控表单 setupUi 的顺序相同；反过来的话，没显示过的
        # Recon、Z-Scan 页会留着套样式之前算的最小尺寸，面板最小宽度多出约 49 px。
        self.setObjectName(SIM_WINDOW_OBJECT_NAME)
        self.setStyleSheet(load_window_style(SIM_WINDOW_OBJECT_NAME))
        panel = qw.QWidget()
        self.ui = Ui_panel_sim()
        self.ui.setupUi(panel)
        self.ui.panel_sim = panel
        content = qw.QWidget()
        content.setObjectName("sim_content_widget")
        content_layout = qw.QVBoxLayout(content)
        content_layout.setContentsMargins(9, 9, 9, 9)
        content_layout.addWidget(panel)
        scroll_area = QScrollArea(self)
        scroll_area.setObjectName("simScrollArea")
        scroll_area.setFrameShape(qw.QFrame.NoFrame)
        scroll_area.setWidgetResizable(True)
        scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        scroll_area.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        scroll_area.setWidget(content)
        layout = qw.QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(scroll_area)
        SimMainWindow._fit_daq_page_height(self.ui)
        self.setWindowTitle(SIM_WINDOW_TITLE)
        size = content.sizeHint() + QSize(scroll_area.verticalScrollBar().sizeHint().width(), 0)
        screen = self.screen()
        if screen is not None:
            available = screen.availableGeometry().size() - QSize(24, 48)
            size = size.boundedTo(available.expandedTo(QSize(1, 1)))
        self.resize(size)
        QMetaObject.connectSlotsByName(self)
        self.sim_content_widget = content
        self.sim_scroll_area = scroll_area

    @staticmethod
    def _fit_daq_page_height(ui):
        # QScrollArea hides its content's minimum from the tab widget. Include
        # the controls and tab chrome, but allow longer diagnostics to scroll.
        ui.grp_daq.ensurePolished()
        tabs, page = ui.tabWidget_simConfiguration, ui.tab_sim_daq
        tabs.ensurePolished()
        options = qw.QStyleOptionTabWidgetFrame()
        tabs.initStyleOption(options)
        content_height = ui.grp_daq.minimumSizeHint().height() + 2 * page.frameWidth()
        tab_height = tabs.tabBar().sizeHint().height()
        corner = tabs.cornerWidget(Qt.TopRightCorner)
        if corner is not None:
            corner.ensurePolished()
            tab_height = max(tab_height, corner.sizeHint().height())
        required = tabs.style().sizeFromContents(
            qw.QStyle.CT_TabWidget, options, QSize(0, content_height + tab_height), tabs
        ).height()
        tabs.setMinimumHeight(required)

    def _setup_sim_panel(self, panel):
        """把共用 SIM 面板装进已有的 ``panel`` 容器，控件挂到 ``self.ui`` 上。

        给微流控主窗口用：它的表单里已有空的 ``panel_sim`` 容器。名字已存在就报错，不覆盖；
        Designer 自动起名的 ``layoutWidget*`` 跳过。方法体里的 ``self.ui.xxx`` 因此一律不用改。
        """
        sim_ui = Ui_panel_sim()
        sim_ui.setupUi(panel)
        SimMainWindow._fit_daq_page_height(sim_ui)
        for name, value in vars(sim_ui).items():
            if _DESIGNER_LAYOUT_WIDGET.fullmatch(name):
                continue
            if hasattr(self.ui, name):
                raise RuntimeError(f"SIM 面板的控件名与主界面重复：{name}")
            setattr(self.ui, name, value)
        return sim_ui

    # ---- 系统钩子：默认什么都不做，由系统主窗口覆盖 ----
    def _init_system_display(self):
        """建系统自己的显示定时器。"""
        return None

    def _connect_system_controls(self):
        """接系统自己那部分控件的信号；在 SIM 接线之后调用。"""
        return None

    def _init_system_state(self):
        """建系统自己的状态和后台对象；在 SIM 各模块建好之后调用。"""
        return None

    def _load_startup_settings(self):
        """启动时用本系统配置里的设置：``save`` 段填保存路径（并发起一次编号扫描），
        ``system_settings`` 段交给 ``_apply_system_settings``。

        系统参数检查不通过就抛 ``RuntimeError``：正式启动时启动检查已用同一套检查拦过，这里出错
        说明程序有缺陷，不能悄悄用默认值覆盖用户的设置。
        """
        config = self.sim_app_config
        SimMainWindow._apply_sim_save_settings(self, config.save, reason="startup")
        parsed, errors = self._validate_system_settings(config.system_settings)
        if errors:
            raise RuntimeError("配置里的系统参数没有通过检查：" + "；".join(str(error) for error in errors))
        self._apply_system_settings(parsed)

    def _close_system_begin(self):
        """关窗一开始要做的事（在取消对准之后、停平台定时器之前）。"""
        return None

    def _system_busy_threads(self):
        """关窗时还要等的系统线程引用；引用清空才算结束（不看 isRunning）。"""
        return ()

    def _close_system_workers(self):
        """请求系统自己的 worker 停止；返回是否还有没结束的（还有就稍后重试关闭）。"""
        return False

    def _close_system_final(self):
        """接受关闭之前的最后清理。"""
        return None

    def _system_heartbeat_operation(self):
        """卡顿日志里系统自己正在做的操作；没有就返回 None。"""
        return None

    def _system_heartbeat_queues(self):
        """卡顿日志里系统自己的队列计数，并到 SIM 的计数后面。"""
        return {}

    def _close_system_requested(self):
        """关窗第一次进入时最先调用，在置位关闭标志 ``_sim_stage_position_closing`` 之前。

        只关系统自己“接受新一轮操作”的开关：不碰 Qt 对象、不等串口或其他硬件。
        """
        return None

    def _close_system_quiesce(self):
        """关窗第一次进入、置位关闭标志之后调用：停掉系统自己的自动流程，断开会带来迟到操作的连接。"""
        return None

    # ---- 系统参数：配置里的 system_settings 段（sim_control 只原样读写、不解释内容） ----
    def _system_param_keys(self):
        """系统参数在旧参数文件里出现的全部键名（含旧键名），给旧格式识别用；没有就返回空元组。"""
        return ()

    def _system_settings_checker(self):
        """不依赖窗口的系统参数检查函数 ``raw -> 错误列表``；没有就返回 None（只查是 JSON 对象）。"""
        return None

    def _validate_system_settings(self, raw):
        """检查并解析系统参数，返回 ``(解析结果, 错误列表)``；有错误就整份拒绝、不应用。

        系统窗口覆盖它：不依赖窗口的检查加上只有窗口能做的检查（例如设备枚举下拉框的回退）。
        """
        if not isinstance(raw, dict):
            return None, ["system_settings 必须是 JSON 对象"]
        return copy.deepcopy(raw), []

    def _apply_system_settings(self, parsed):
        """把 ``_validate_system_settings`` 的解析结果应用到界面：只做设值和属性赋值。

        默认原样保留，生成配置快照时由 ``_collect_system_settings`` 带回。
        """
        self._system_settings_passthrough = copy.deepcopy(parsed)

    def _collect_system_settings(self):
        """生成配置快照时调用：返回当前的系统参数（JSON 对象）。"""
        passthrough = getattr(self, "_system_settings_passthrough", None)
        if passthrough is None:
            passthrough = getattr(self.sim_app_config, "system_settings", None) or {}
        return copy.deepcopy(passthrough)

    # ---- 本系统配置的写盘 ----
    def _init_config_writer(self):
        """建本系统配置的后台写盘线程；``sim_app_config`` 设好之后调用。"""
        path = self.sim_app_config.config_path or default_config_path()
        self._config_write_path = Path(path)
        self._config_writer = ConfigWriter(path, save_func=_write_config_snapshot, parent=self)
        # 等写盘结局的请求：[(版本, 回调)]；``_epoch`` 在清空时加一，作废排在事件循环里的迟到回调。
        self._config_write_watchers = []
        self._config_watch_epoch = 0
        self._config_writer.written.connect(self._on_config_written)
        self._config_writer.failed.connect(self._on_config_failed)
        self._config_writer.stopped.connect(self._on_config_writer_stopped)
        # 关窗最终保存阶段的状态；不是 None 就说明最终快照已经交出去了，之后只核对它的结局。
        self._close_final_save = None

    def _build_sim_config_snapshot(self) -> AppConfig:
        """在内存里生成一份完整配置快照：运行中配置的深拷贝，补上 ``save`` 和 ``system_settings`` 段。

        DAQ 段一律取配置（不从下拉框回读）；快照与运行中的配置不共用任何可变对象。
        """
        snapshot = clone_sim_app_config(self.sim_app_config)
        snapshot.save = SimMainWindow._current_sim_save_settings(self)
        snapshot.system_settings = self._collect_system_settings()
        snapshot.config_path = self.sim_app_config.config_path
        return snapshot

    def _submit_sim_config_snapshot(self) -> int | None:
        """把当前配置写盘：所有写本系统配置的地方都调这一个函数。

        在内存里生成快照交给后台写盘线程，立即返回写盘版本号，界面线程不做磁盘 I/O。写盘线程已封口
        或已停止时忽略这次提交，打印一行日志并返回 None。没有 ``_config_writer`` 属性的对象只会是
        测试里当 ``self`` 用的假对象，照旧同步写整份配置、返回 None。
        """
        writer = getattr(self, "_config_writer", None)
        if writer is None:
            save_app_config(self.sim_app_config, self.sim_app_config.config_path)
            return None
        version = writer.submit(SimMainWindow._build_sim_config_snapshot(self))
        if version is None:
            print("配置写盘线程已封口或已停止，忽略这次配置提交。")
        return version

    def _report_sim_status(self, text: str) -> None:
        """在界面的状态标签上显示一行提示（没有这个标签就什么都不做）。"""
        label = getattr(getattr(self, "ui", None), "lbl_main_zscan_status", None)
        if label is not None and hasattr(label, "setText"):
            label.setText(text)

    def _watch_config_write(self, version: int, callback: Callable[[str, str], None]) -> None:
        """登记一个等写盘结局的请求：``callback(outcome, detail)`` 在界面线程恰好调用一次。

        ``outcome`` 有三种：``"written"`` 是版本 ``version`` 写成了；``"merged"`` 是这份被合并进更新
        的一份、更新的那份写成了（文件里是这份的内容加上之后的改动）；``"failed"`` 是先收到版本不小于
        ``version`` 的写盘失败，``detail`` 为原因。登记时 ``written_version`` 已经不小于 ``version``
        的，在下一轮事件循环里按同样规则回调。窗口开始关闭后不再回调（关窗流程调
        ``_drop_config_write_watchers`` 清掉）。
        """
        writer = self._config_writer
        written = writer.written_version
        if written >= version:
            epoch = self._config_watch_epoch
            outcome = "written" if written == version else "merged"

            def deferred() -> None:
                if epoch == self._config_watch_epoch:
                    SimMainWindow._call_config_watcher(self, callback, outcome, "")

            QTimer.singleShot(0, deferred)
            return
        self._config_write_watchers.append((int(version), callback))

    def _drop_config_write_watchers(self) -> None:
        """清掉所有还没回调的等结局请求（包括已排进事件循环的）；关窗开始时调用。"""
        self._config_write_watchers = []
        self._config_watch_epoch = getattr(self, "_config_watch_epoch", 0) + 1

    def _call_config_watcher(self, callback, outcome: str, detail: str) -> None:
        try:
            callback(outcome, detail)
        except Exception:
            logger.exception("配置写盘结局的回调出错：%s", outcome)

    @pyqtSlot(int)
    def _on_config_written(self, version: int) -> None:
        state = getattr(self, "_close_final_save", None)
        if state is not None and state.version is not None and version >= state.version and not state.discarding:
            # 关窗等的最终快照（或把它合并进去的更新那份）写成了：再走一遍关闭流程。
            if state.outcome != "written":
                state.outcome = "written"
                state.reason = ""
            QTimer.singleShot(0, self.close)
            return
        ready = [item for item in self._config_write_watchers if item[0] <= version]
        if not ready:
            return
        self._config_write_watchers = [item for item in self._config_write_watchers if item[0] > version]
        for watched, callback in ready:
            SimMainWindow._call_config_watcher(
                self, callback, "written" if watched == version else "merged", "",
            )

    @pyqtSlot(int, str)
    def _on_config_failed(self, version: int, reason: str) -> None:
        state = getattr(self, "_close_final_save", None)
        if state is not None and state.version is not None and version >= state.version:
            # 关窗等的最终快照写失败：弹窗由再次进入的关闭流程显示（选“不保存”之后的迟到失败不再处理）。
            if not state.discarding and state.outcome != "written":
                state.outcome = "failed"
                state.reason = str(reason)
                QTimer.singleShot(0, self.close)
            return
        ready = [item for item in self._config_write_watchers if item[0] <= version]
        if ready:
            self._config_write_watchers = [item for item in self._config_write_watchers if item[0] > version]
            for _watched, callback in ready:
                SimMainWindow._call_config_watcher(self, callback, "failed", reason)
            return
        # 没人等这次写盘的结果：不弹窗，只在状态标签和日志里提示。
        message = f"配置写盘失败：{reason}；之后的改动会再写一次"
        logger.warning(message)
        if not getattr(self, "_sim_stage_position_closing", False):
            SimMainWindow._report_sim_status(self, message)

    @pyqtSlot()
    def _on_config_writer_stopped(self) -> None:
        """写盘线程退出了：关窗最终保存阶段在等它退出时，再走一遍关闭流程。"""
        if getattr(self, "_close_final_save", None) is not None and not getattr(self, "_close_accepted", False):
            QTimer.singleShot(0, self.close)

    # ---- 关窗：钩子调用和最终保存 ----
    def _call_close_hook(self, name: str) -> None:
        """调用一个关窗钩子；没有这个钩子（测试里的假对象）或钩子抛异常都只记日志，窗口照常往下关。"""
        hook = getattr(self, name, None)
        if not callable(hook):
            return
        try:
            hook()
        except Exception:
            logger.exception("关窗钩子 %s 出错，忽略并继续关窗", name)

    def _content_widget(self):
        """窗口内容容器：关窗进入最终保存阶段时整体禁用。微流控主窗口覆盖它。"""
        return getattr(self, "sim_content_widget", None)

    def _finish_config_on_close(self, event) -> bool:
        """关窗里保存最终配置的那一步，返回 True 才可以继续收尾并接受关闭。

        - 没有写盘线程的假对象（测试）：照旧 ``persist_sim_app_config_from_ui()``，直接返回 True；
        - 第一次到达：生成最终快照，只提交一次、封口、禁用窗口内容（``_begin_final_config_save``）；
        - 之后每次进入（迟到的信号、用户再点关闭、重试定时器）只核对这份最终快照的结局
          （``_advance_final_config_save``），不再生成新快照。
        结局还没到时调用 ``event.ignore()`` 并返回 False。
        """
        writer = getattr(self, "_config_writer", None)
        if writer is None:
            self.persist_sim_app_config_from_ui()
            return True
        if getattr(self, "_close_final_save", None) is None:
            SimMainWindow._begin_final_config_save(self)
        return SimMainWindow._advance_final_config_save(self, event)

    def _begin_final_config_save(self) -> None:
        state = _CloseFinalSave()
        self._close_final_save = state
        # 有一次 Load 没收尾（写盘线程还暂停着）时，先按已确认的线位校正配置的 DAQ 段。
        try:
            SimMainWindow._settle_load_for_close(self)
        except Exception:
            logger.exception("关窗前收尾 Load 出错，继续保存最终配置")
        # 把控件里的最新状态写回配置；DAQ 段一律取配置，不从下拉框回读。
        try:
            self.sync_sim_camera_config_from_ui(save_to_disk=False)
            self._persist_main_recon_config_from_ui()
            self._persist_main_zscan_config_from_ui()
        except Exception as exc:
            print(f"关窗前回写控件设置失败：{exc}")
        SimMainWindow._submit_final_config_snapshot(self, state)
        # 内容整体禁用：硬件已经收尾完，之后的操作都不会被保存。标题栏和写失败弹窗不受影响。
        getter = getattr(self, "_content_widget", None)
        widget = getter() if callable(getter) else None
        if widget is not None:
            try:
                widget.setEnabled(False)
            except RuntimeError:
                logger.debug("窗口内容容器已销毁，没有禁用", exc_info=True)

    def _submit_final_config_snapshot(self, state: _CloseFinalSave) -> None:
        """生成并提交最终快照；成功后封口。顺序是先提交、后恢复写盘线程：暂停期间排着的旧快照被取代。"""
        writer = self._config_writer
        sealed_now = True
        version = None
        failure = ""
        try:
            snapshot = SimMainWindow._build_sim_config_snapshot(self)
            # ``submit`` 先深拷贝快照，它抛错与生成失败同样处理：不能让异常穿出关窗回调、留下一份没人核对的“未提交”状态。
            version = writer.submit(snapshot)
        except Exception as exc:
            logger.exception("关窗时生成或提交配置快照失败")
            failure = f"生成或提交最终配置快照失败：{exc}"
            # 没有新快照：暂停期间排着的旧快照可能带着没确认的线位，不能让它落盘。
            writer.discard_pending()
            sealed_now = False
        else:
            if version is None:
                failure = "配置写盘线程已封口或已停止，最终配置没有交给它。"
                # 与生成失败一样：暂停期间排着的旧快照可能带着没确认的线位，恢复写盘前先丢掉。
                writer.discard_pending()
        if failure:
            state.version = None
            state.outcome = "failed"
            state.reason = failure
        else:
            state.version = version
            state.outcome = None
            state.reason = ""
        if writer.paused:
            writer.resume()
        if sealed_now:
            writer.seal()

    def _advance_final_config_save(self, event) -> bool:
        """核对最终快照的结局，返回是否可以继续收尾。各种结局的处理见方案第二步第 4 项“关窗”。"""
        state = self._close_final_save
        writer = self._config_writer
        if state.dialog_open:
            event.ignore()
            return False
        if state.discarding:
            # 用户选了“不保存”：等进行中的写入结束、线程退出；线程退出之前不释放互斥量。
            writer.stop(0.0)
            if not writer.is_stopped:
                SimMainWindow._wait_for_final_save(self, event)
                return False
            SimMainWindow._release_config_lock(self)
            return True
        if state.version is not None and state.outcome != "failed" and writer.written_version >= state.version:
            state.outcome = "written"
        if state.outcome == "written":
            # 不传大于 0 的超时：界面线程不等写盘线程，退出由 stopped 信号或重试来确认。
            writer.stop(0.0)
            if not writer.is_stopped:
                SimMainWindow._wait_for_final_save(self, event)
                return False
            SimMainWindow._release_config_lock(self)
            return True
        if state.outcome == "failed":
            state.dialog_open = True
            event.ignore()
            self._show_final_config_write_failed(state.reason)
            return False
        SimMainWindow._wait_for_final_save(self, event)
        return False

    def _wait_for_final_save(self, event) -> None:
        """最终保存阶段还要等：窗口保持打开，有界重试；到上限后在状态栏说明，迟到的信号会再触发关闭。"""
        event.ignore()
        if not SimMainWindow._schedule_close_retry(self, delay_ms=50):
            SimMainWindow._report_sim_status(self, "正在保存配置，之后的设置改动不会保存。")

    def _release_config_lock(self) -> None:
        lock = getattr(self, "_config_lock", None)
        if lock is not None:
            lock.release()

    def _show_final_config_write_failed(self, reason: str) -> None:
        """显示最终配置写失败的弹窗：只有“重试”和“不保存，直接关闭”，没有“取消关闭”（硬件已经收尾）。

        用非模态的 ``show()``，不开嵌套事件循环；按钮结果交给 ``_on_final_config_write_choice``。
        """
        box = qw.QMessageBox(self)
        box.setIcon(qw.QMessageBox.Warning)
        box.setWindowTitle("配置保存失败")
        box.setText(f"最终配置没有写入磁盘：\n{reason}")
        box.setInformativeText("选“重试”再写一次；选“不保存，直接关闭”会放弃本次的设置改动。")
        retry_button = box.addButton("重试", qw.QMessageBox.AcceptRole)
        discard_button = box.addButton("不保存，直接关闭", qw.QMessageBox.DestructiveRole)
        box.setAttribute(Qt.WA_DeleteOnClose, True)

        def clicked(button) -> None:
            if button is retry_button:
                SimMainWindow._on_final_config_write_choice(self, "retry")
            elif button is discard_button:
                SimMainWindow._on_final_config_write_choice(self, "discard")

        def finished(_result=0) -> None:
            state = getattr(self, "_close_final_save", None)
            if state is not None and state.dialog_open:
                # 没点按钮就被关掉了：再走一遍关闭流程，重新弹出。
                state.dialog_open = False
                QTimer.singleShot(0, self.close)

        box.buttonClicked.connect(clicked)
        box.finished.connect(finished)
        self._close_final_save_dialog = box
        # 非模态、不开嵌套事件循环：按钮结果走上面的回调；窗口内容已被禁用，主窗口只剩标题栏的关闭按钮可用。
        box.setWindowModality(Qt.NonModal)
        box.show()

    def _on_final_config_write_choice(self, choice: str) -> None:
        """写失败弹窗的结果：``"retry"`` 重写最终快照并重新开始 5 秒等待，``"discard"`` 放弃没写的快照、停线程后关闭。"""
        state = getattr(self, "_close_final_save", None)
        writer = getattr(self, "_config_writer", None)
        if state is None or writer is None:
            return
        state.dialog_open = False
        if choice == "retry":
            state.outcome = None
            state.reason = ""
            if state.version is None:
                SimMainWindow._submit_final_config_snapshot(self, state)
            else:
                writer.retry()
        elif choice == "discard":
            state.discarding = True
            writer.discard_pending()
            writer.stop(0.0)
        else:
            raise ValueError(f"未知的写失败弹窗选择：{choice!r}")
        self._close_retry_started_at = None
        self._close_retry_timeout_reported = False
        QTimer.singleShot(0, self.close)

    # Save/Load 两个按钮（SIM Summary 和微流控隐藏区各一对）的实现在 settings.py 的 ``SettingsMixin``。


# 混入类模块里的 ``SimMainWindow`` 是回填的名字，见各模块开头。
for _module in (_runtime, _camera_preview, _slm_find_sample, _zscan, _daq, _recon, _acquisition, _save_path, _settings, _sim9_batch_module,):
    _module.SimMainWindow = SimMainWindow
del _module
