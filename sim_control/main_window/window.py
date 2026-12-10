"""两套系统共用的 SIM 主界面 ``SimMainWindow``。

从微流控主窗口 ``control_wangbo/main.py`` 抽出：SIM 的方法原样搬到同目录的混入类里，
窗口生命周期（构造、接线、关闭、心跳）在这里，系统专用的部分走钩子。微流控主窗口
``MainWindow(SimMainWindow)`` 覆盖钩子加上微流控那一列。FLM 到第二步才改为直接用这个类，
第一步仍借用微流控主窗口；第一步里单独构造的 ``SimMainWindow`` 只给测试用（参数文件的几个方法是空实现）。
"""

from __future__ import annotations

import re
from PyQt5.QtCore import QEvent, QMetaObject, QSize, Qt, pyqtSlot, pyqtSignal, QTimer
import PyQt5.QtWidgets as qw
import time
from pathlib import Path
from PyQt5.QtWidgets import QScrollArea
from sim_control.config_store import load_app_config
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
from sim_control.main_window.save_path import SavePathMixin
from sim_control.main_window.settings import SettingsMixin
from sim_control.main_window import runtime as _runtime
from sim_control.main_window import camera_preview as _camera_preview
from sim_control.main_window import slm_find_sample as _slm_find_sample
from sim_control.main_window import zscan as _zscan
from sim_control.main_window import daq as _daq
from sim_control.main_window import recon as _recon
from sim_control.main_window import acquisition as _acquisition
from sim_control.main_window import save_path as _save_path
from sim_control.main_window import settings as _settings


WINDOW_STYLE_PATH = Path(__file__).with_name("window_style.qss")
WINDOW_STYLE_ROOT_PLACEHOLDER = "__ROOT__"
SIM_WINDOW_OBJECT_NAME = "SimMainWindow"
SIM_WINDOW_TITLE = "SIM Control"
# Designer 自动起名的布局容器（layoutWidget、layoutWidget1……），代码里不用，挂到 self.ui 时跳过。
_DESIGNER_LAYOUT_WIDGET = re.compile(r"layoutWidget\d*")


def load_window_style(root_object_name: str) -> str:
    """读窗口样式表，把根选择器换成窗口自己的对象名。

    微流控主窗口仍用 ``CellSorting_ui.ui`` 里那份；有测试核对两份除根名字以外完全相同。
    """
    text = WINDOW_STYLE_PATH.read_text(encoding="utf-8")
    return text.replace(WINDOW_STYLE_ROOT_PLACEHOLDER, root_object_name)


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
    SavePathMixin,
    SettingsMixin,
    qw.QWidget,
):
    """两套系统共用的 SIM 主界面：SIM 配置、预览、硬件状态和正式采集入口。

    构造顺序与搬家前的微流控主窗口相同；系统专用的部分放在钩子里（默认什么都不做），
    由子类覆盖：``_build_content``、``_init_system_display``、``_connect_system_controls``、
    ``_init_system_state``、``_load_startup_settings``、``_close_system_begin``、
    ``_system_busy_threads``、``_close_system_workers``、``_close_system_final``、
    ``_system_heartbeat_operation``、``_system_heartbeat_queues``。
    """

    # Z-Scan 后台 worker 的进度事件经此信号转回 GUI 主线程（禁止 worker 线程直接动控件）。
    signal_zscan_status = pyqtSignal(str, dict)
    # B6：GUI 线程跨线程向常驻 recon worker 下发配置快照（queued slot），不裸 setter。
    signal_reconstruction_config_changed = pyqtSignal(object)
    signal_request_raw_save = pyqtSignal(object, str)
    signal_request_single_frame_save = pyqtSignal(str, object, str, dict)

    def __init__(self):
        super().__init__()
        # 初始化UI
        self._build_content()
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
        # 系统自己的启动设置（微流控：lastConfiguration.json）
        self._load_startup_settings()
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
        if getattr(self, "_close_retry_timeout_reported", False):
            self._close_retry_timeout_reported = False
            self._close_retry_started_at = None
        if not getattr(self, "_sim_stage_position_closing", False):
            self._sim_stage_position_closing = True
            SimMainWindow._cancel_sim_live_request(self)
            SimMainWindow._hide_sim_live_view(self)
        self._widefield_preparing = None
        if SimMainWindow._single_capture_camera_busy(self):
            self.sim_preview_requested = False
            self.sim_preview_restart_requested = False
            self.sim_preview_controller.stop(wait=False)
        alignment_cancel = getattr(self, "_sim_alignment_cancel", None)
        if alignment_cancel is not None:
            alignment_cancel.set()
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
        controller_done = preview_done and SimMainWindow._request_owner_shutdown(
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
        # 系统自己的最后清理（微流控：两个 ROI 写盘线程池）
        self._close_system_final()
        event.accept()

    def UI_Init(self):
        """Config. 配置保存膜块"""
        #配置保存按钮链接
        self.ui.btn_saveConfigureSettingsMain.clicked.connect(self.btn_saveConfigureSettings_function)
        self.ui.btn_loadConfigureSettingsMain.clicked.connect(self.btn_loadConfigureSettings_function)
        self.ui.pte_simSummary.setReadOnly(True)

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
        self._build_sim_immediate_and_acquire_controls()
        self.set_sim_camera_controls_enabled(False)
        self.update_sim_camera_action_buttons()
        self.update_sim_slm_controls()

        # 系统自己的控件接线（微流控那一列）排在 SIM 之后；两边接的是不同控件的信号，先后不影响结果。
        self._connect_system_controls()
        self.refresh_sim_settings_summary()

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

    def eventFilter(self, watched, event):
        if watched is getattr(self.ui, "lbl_main_savePath_preview", None) and event.type() in (
            QEvent.Resize, QEvent.FontChange, QEvent.ApplicationFontChange,
        ):
            self._refresh_sim_save_path_preview()
        return super().eventFilter(watched, event)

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

    def _setup_sim_panel(self, panel):
        """把共用 SIM 面板装进已有的 ``panel`` 容器，控件挂到 ``self.ui`` 上。

        给微流控主窗口用：它的表单里已有空的 ``panel_sim`` 容器。名字已存在就报错，不覆盖；
        Designer 自动起名的 ``layoutWidget*`` 跳过。方法体里的 ``self.ui.xxx`` 因此一律不用改。
        """
        sim_ui = Ui_panel_sim()
        sim_ui.setupUi(panel)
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
        """启动时读系统自己的设置。"""
        return None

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

    # ---- 参数文件（第一步占位） ----
    # 参数文件的格式由微流控主窗口定义（lastConfiguration.json），第一步原样留在它那里；
    # 单独构造 SimMainWindow 时这些入口什么都不做。第二步换成本系统配置的实现。
    def btn_saveConfigureSettings_function(self):
        return None

    def btn_loadConfigureSettings_function(self):
        return None

    def collect_current_settings(self):
        return {}

    def save_current_settings_to_default(self):
        return None

    def load_configure_settings(self, file_path, *, apply_legacy_sim_camera_settings=True):
        return None


# 混入类模块里的 ``SimMainWindow`` 是回填的名字，见各模块开头。
for _module in (_runtime, _camera_preview, _slm_find_sample, _zscan, _daq, _recon, _acquisition, _save_path, _settings,):
    _module.SimMainWindow = SimMainWindow
del _module
