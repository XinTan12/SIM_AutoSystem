"""SIM 主界面：Z 轴：平台位置轮询、Z-Scan 页（参数、位置测试）和 Z-Scan 计时历史。

由 ``sim_control.main_window.window.SimMainWindow`` 组合；两套系统（微流控、FLM）共用。
"""

from __future__ import annotations

import copy
from PyQt5.QtCore import QThread, Qt, QTimer
import PyQt5.QtWidgets as qw
import math
from dataclasses import asdict
from datetime import datetime
import time
from threading import Event

from sim_control.daq_testing import TEST_CAPTURE_ROOT
from sim_control.models import (
    Z_SCAN_CENTER_DIRECTIONS,
    Z_SCAN_DIRECTIONS,
    Z_SCAN_EXPOSURE_PRESETS_MS,
    new_task_id,
)
from sim_control.z_scan_stability_test import run_z_scan_stability_test
from sim_control.z_stability import test_z_position_check_settings
from sim_control.z_stability_test_io import ZStabilityTestWriter
from sim_control.z_scan_timing_history import (
    DEFAULT_Z_SCAN_TIMING_HISTORY_PATH,
    load_z_scan_timing_records,
)
from sim_control.main_window.helpers import (
    logger,
    _zscan_return_outcome_payload,
    _zscan_return_message,
    _ConnectWorker,
)


# 方法体里用 ``SimMainWindow.xxx(self, ...)`` 显式调用同一窗口的方法（搬家前写作
# ``MainWindow.xxx(self, ...)``）。类在 window.py 里定义好以后回填这个名字。
SimMainWindow = None


class ZScanMixin:
    """Z 轴：平台位置轮询、Z-Scan 页（参数、位置测试）和 Z-Scan 计时历史。

    方法体从微流控主窗口原样搬来；``SimMainWindow`` 把各个混入类组合成完整的主界面。
    """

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
        SimMainWindow.poll_sim_stage_position(self, force=True)

    def _sim_stage_position_busy(self):
        controller = getattr(self, "sim_acquisition_controller", None)
        stage = getattr(controller, "stage_adapter", None)
        return (
            getattr(self, "sim_acquisition_in_progress", False)
            or getattr(self, "_zscan_move_in_progress", False)
            or bool(getattr(controller, "is_busy", False))
            or SimMainWindow._widefield_cleanup_pending(self)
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
        if SimMainWindow._sim_stage_position_busy(self):
            SimMainWindow._update_sim_cached_stage_position(
                self, getattr(stage, "latest_position_um", None)
            )
            return
        if controller is None:
            SimMainWindow._set_sim_stage_position_display(self, "-- um")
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
            if SimMainWindow._sim_stage_position_busy(self):
                position = getattr(stage, "latest_position_um", None)
            SimMainWindow._update_sim_cached_stage_position(self, position)

        def _error(message):
            if not _current():
                return
            if SimMainWindow._sim_stage_position_busy(self):
                SimMainWindow._update_sim_cached_stage_position(self, getattr(stage, "latest_position_um", None))
                return
            self._sim_stage_position_retry_at = time.monotonic() + 5.0
            SimMainWindow._set_sim_stage_position_display(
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
            SimMainWindow._set_sim_stage_position_display(self, "-- um", "正在连接并读取物镜 Z 位置…")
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
        SimMainWindow._set_sim_stage_position_display(self, f"{position_um:.2f} um")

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
            # 算出来的值先夹到刚设好的控件范围再 setValue：QSpinBox.setValue 只收 32 位有符号整数，
            # num_steps 在 32 位范围内时 num_steps + 1 也可能超出（PyQt 在 Qt 夹范围之前就抛 OverflowError）。
            layers_spinbox = self.ui.spb_main_zscan_num_steps
            if direction in Z_SCAN_CENTER_DIRECTIONS:
                layers_spinbox.setRange(1, 500)
                layers = max(1, int(cfg.num_steps) // 2)
            else:
                layers_spinbox.setRange(2, 1001)
                layers = int(cfg.num_steps) + 1
            layers_spinbox.setValue(max(layers_spinbox.minimum(), min(layers_spinbox.maximum(), layers)))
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
            SimMainWindow._submit_sim_config_snapshot(self)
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
        enabled = bool(enabled and getattr(self, "_sim9_batch", None) is None)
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
            "btn_SLM_refresh", "cmb_SLM_device", "cmb_SLM_immediateRO", "cmb_SLM_laser",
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
        # 关窗开始后不再开始新的位置测试（取消分支是停止类，上面照常）。
        if getattr(self, "_sim_stage_position_closing", False):
            return
        if SimMainWindow._block_during_sim_alignment(self):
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
        if not SimMainWindow._sim_runtime_ready(self, lambda: SimMainWindow.on_main_zscan_run_clicked(self)):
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
        SimMainWindow._set_zscan_test_interlocks(self, True)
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
        SimMainWindow._update_sim_cached_stage_position(self, payload.get("position_um"))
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
        SimMainWindow._set_zscan_test_interlocks(self, False)
        self.poll_sim_stage_position(force=True)
        if getattr(self, "_zscan_close_pending", False):
            self._zscan_close_pending = False
            QTimer.singleShot(0, self.close)
