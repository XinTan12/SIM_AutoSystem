"""SIM 主界面：SLM 与找样品：SLM 设备刷新和连接、Running Order 选择、找样品（板载图案 / 全白测试）出光与关光，以及采集按钮行。

由 ``sim_control.main_window.window.SimMainWindow`` 组合；两套系统（微流控、FLM）共用。
"""

from __future__ import annotations

from sim_control.main_window import post_sim9_pattern

from PyQt5.QtCore import QObject, QThread, Qt, QTimer
import PyQt5.QtWidgets as qw
from threading import Event

from sim_control.button_style import set_confirmed_button_style
from sim_control.controller import (
    WHITE_TEST_PATTERN,
    NoMatchingFormalRunningOrder,
    immediate_live_wavelength_matches,
)
from sim_control.errors import HardwareError
from sim_control.models import DaqLineConfig, supported_lasers_for
from sim_control.runtime_diagnostics import HardwareCommandTrace, command_stage
from sim_control.main_window.helpers import logger, _ConnectWorker, _GuiCallbackBridge


# 方法体里用 ``SimMainWindow.xxx(self, ...)`` 显式调用同一窗口的方法（搬家前写作
# ``MainWindow.xxx(self, ...)``）。类在 window.py 里定义好以后回填这个名字。
SimMainWindow = None
_WAIT_FOR_DISCONNECT = ("SLM patterns refresh", "running order selection", "immediate-live stop")
_AOTF_POWER_ADJUSTMENT = "immediate-live power adjustment"
_AOTF_LASER_SWITCH = "immediate-live laser switch"


def _slm_reset_block_reason(window):
    """A failed DAQ edit must not let a retry target the previous card."""
    reason = SimMainWindow._daq_output_block_reason(window)
    if reason:
        return reason
    requested = getattr(window.sim_app_config, "daq", None)
    applied = getattr(window.sim_acquisition_controller, "daq_config", None)
    if isinstance(requested, DaqLineConfig) and isinstance(applied, DaqLineConfig) and requested != applied:
        return "DAQ 设备或线位未应用。请在 DAQ 页核对设备和线位，排除重复通道，再点击 Refresh。"
    return None


def _slm_reset_feedback(window):
    device = getattr(getattr(window.sim_app_config, "daq", None), "device_name", "")
    blocked = _slm_reset_block_reason(window)
    error = getattr(window, "_sim_pattern_error", "")
    if blocked:
        return "SLM · DAQ 配置未同步，请检查 DAQ 页", blocked
    if device != getattr(window, "_sim_slm_failed_daq_device", device):
        # Previous NI error belongs to a different device; the new one still needs a low ACK.
        error = ""
    if "-201003" in error:
        return (
            f"SLM · {device} 不可用，请检查 DAQ 页",
            "请先在 DAQ 页点击 Refresh，核对 NI 设备名和各通道接线，"
            "再回到 SLM 页点击 Refresh，确认低电平后读取图案。\n" + error,
        )
    return (
        f"SLM · DAQ {device} 低电平待确认，请点击 Refresh",
        f"点击 Refresh 重试 DAQ {device} 低电平复位，成功后读取图案。\n{error}".strip(),
    )


class SlmFindSampleMixin:
    """SLM 与找样品：SLM 设备刷新和连接、Running Order 选择、找样品（板载图案 / 全白测试）出光与关光，以及采集按钮行。

    方法体从微流控主窗口原样搬来；``SimMainWindow`` 把各个混入类组合成完整的主界面。
    """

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
        laser = getattr(self.ui, "cmb_SLM_laser", None)
        if laser is not None and combo is not None:
            SimMainWindow._sync_slm_laser(self)
            laser.currentIndexChanged.connect(
                lambda: SimMainWindow._on_slm_laser_changed(self)
            )

        live_window = getattr(self, "sim_preview_window", None)
        if live_window is not None:
            live_window.laser_panel_visible.connect(
                lambda visible: SimMainWindow._on_laser_panel_visible(self, visible)
            )
            live_window.live_laser_requested.connect(
                lambda enabled: SimMainWindow._on_aotf_laser_requested(self, enabled)
            )
            live_window.live_power_changed.connect(
                lambda percent: SimMainWindow._on_aotf_power_preset(self, "live", percent)
            )
            live_window.record_power_changed.connect(
                lambda percent: SimMainWindow._on_aotf_power_preset(self, "record", percent)
            )

        red_label = getattr(self.ui, "lbl_main_daq_laser_red", None)
        if red_label is not None:
            red_label.setText(f"Laser {red_laser_nm}")

        # 2) SLM 的两行布局和列伸展由 .ui 定义，这里配置图案下拉的浮层和信号。
        slm_grid = getattr(self.ui, "gridLayout_SLMConnection", None)
        combo_ro = getattr(self.ui, "cmb_SLM_immediateRO", None)
        if slm_grid is not None and combo_ro is not None:
            # 浮层跟随下拉宽度，长项仍可通过 tooltip 读取全名。
            combo_ro.view().setMinimumWidth(190)
            combo_ro.view().setTextElideMode(Qt.ElideRight)
            combo_ro.setToolTip(
                "Select an SLM pattern without changing Live Laser output."
                if SimMainWindow._aotf_config(self) is not None else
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
            widefield.clicked.connect(lambda: SimMainWindow.trigger_widefield_acquisition(self))
        single_capture = getattr(self.ui, "btn_single_capture", None)
        if single_capture is not None:
            single_capture.clicked.connect(lambda: SimMainWindow.trigger_single_capture(self))

    def _aotf_config(self):
        return getattr(getattr(self, "sim_app_config", None), "aotf", None)

    def _aotf_output_ready(self, controller):
        return (
            controller is not None
            and not getattr(self, "sim_preview_stop_in_progress", False)
            and not getattr(self, "sim_preview_restart_requested", False)
            and not getattr(self, "_sim_live_stop_pending", False)
            and not getattr(self, "_sim_slm_needs_daq_reset", False)
            and not getattr(self, "_sim_stage_position_closing", False)
            and not getattr(self, "_sim_camera_disconnecting", False)
            and not getattr(self, "_sim_aotf_camera_disconnect_pending", False)
            and not getattr(self, "_sim_alignment_disconnect_pending", False)
            and not SimMainWindow._slm_stop_failed(self)
            and not SimMainWindow._daq_output_block_reason(self)
        )

    def _aotf_panel_owns_laser(self):
        controller = getattr(self, "sim_acquisition_controller", None)
        command = getattr(getattr(self, "_sim_hardware_command_dispatch", None), "title", None)
        return SimMainWindow._aotf_config(self) is not None and (
            getattr(controller, "live_laser_enabled", False) is True
            or getattr(controller, "aotf_standalone_wavelength_nm", None) is not None
            or command in (_AOTF_POWER_ADJUSTMENT, _AOTF_LASER_SWITCH)
        )

    def _on_laser_panel_visible(self, visible):
        if visible:
            SimMainWindow._sync_aotf_live_controls(self)
        elif (SimMainWindow._aotf_panel_owns_laser(self)
              and not SimMainWindow._dismiss_aotf_panel_output(self)):
            SimMainWindow._stop_panel_laser(self)

    def _dismiss_aotf_panel_output(self):
        """Dismiss Settings without dropping a confirmed independent SLM selection.

        Only a stable AOTF pattern can outlive the panel. An actual handoff,
        disconnect, failed stop or unfinished pattern still needs full cleanup.
        """
        controller = getattr(self, "sim_acquisition_controller", None)
        if (SimMainWindow._aotf_config(self) is None
                or not getattr(self, "sim_slm_connected", False)
                or not getattr(self, "sim_immediate_live_active", False)
                or getattr(self, "sim_immediate_active_ro_index", None) is None
                or getattr(controller, "is_immediate_live_active", False) is not True
                or getattr(controller, "aotf_pattern_wavelength_nm", None) != self.sim_app_config.selected_laser_nm
                or getattr(self, "_sim_live_stop_pending", False)
                or getattr(self, "_sim_pending_laser_nm", None) is not None
                or getattr(self, "_sim_alignment_disconnect_pending", False)
                or getattr(self, "_sim_aotf_camera_disconnect_pending", False)
                or getattr(self, "_sim_camera_disconnecting", False)
                or getattr(self, "_sim_stage_position_closing", False)
                or SimMainWindow._slm_stop_failed(self)):
            return False
        record = getattr(self, "_sim_hardware_command_dispatch", None)
        if record is not None:
            cancel = getattr(self, "_sim_preview_activation_cancel", None)
            if record.title not in (_AOTF_LASER_SWITCH, _AOTF_POWER_ADJUSTMENT) or cancel is None:
                return False
            # Cancel an arm/adjustment promptly. If the worker already returned,
            # the GUI must still check for an outstanding light after its ACK.
            record.panel_off_requested = True
            cancel.set()
        elif getattr(self, "_sim_hardware_command_thread", None) is not None:
            return False
        SimMainWindow._invalidate_aotf_power_update(self)
        if record is None and SimMainWindow._aotf_panel_owns_laser(self):
            SimMainWindow._dispatch_aotf_laser(self, self.sim_app_config.selected_laser_nm, False, 0)
        return True

    def _stop_panel_laser(self):
        """Cancel even the first arm before ACK; never hand off before dark."""
        if not SimMainWindow._slm_stop_failed(self) and self._immediate_live_active_or_pending():
            self._sim_live_stop_pending = True
            self.stop_immediate_live_mode(report_failure=True)
        return not (SimMainWindow._slm_stop_failed(self)
                    or getattr(self, "_sim_live_stop_pending", False)
                    or self._immediate_live_active_or_pending())

    def _aotf_laser_ready(self, controller, wavelength):
        config = SimMainWindow._aotf_config(self)
        backend = getattr(self.sim_app_config, "backend", None)
        panel = getattr(self, "sim_preview_window", None)
        return (
            config is not None and SimMainWindow._aotf_output_ready(self, controller)
            and panel is not None and panel.isVisible() and not panel.isMinimized()
            and config.available(wavelength, simulation=bool(getattr(backend, "simulation_mode", False)))
            and not getattr(self, "_sim_runtime_rebuild_pending", False)
            and not getattr(self, "sim_acquisition_in_progress", False)
            and not getattr(controller, "is_busy", False)
            and not SimMainWindow._manual_capture_owns_hardware(self)
            and not SimMainWindow._sim_alignment_engaged(self)
            and getattr(controller, "aotf_standalone_wavelength_nm", None) in (None, wavelength)
            and getattr(controller, "aotf_pattern_wavelength_nm", None) in (None, wavelength)
        )

    def _sync_aotf_live_controls(self):
        live_window = getattr(self, "sim_preview_window", None)
        show_controls = getattr(live_window, "set_aotf_controls", None)
        if not callable(show_controls):
            return
        config = SimMainWindow._aotf_config(self)
        if config is None:
            show_controls(visible=False)
            return
        wavelength = int(self.sim_app_config.selected_laser_nm)
        controller = getattr(self, "sim_acquisition_controller", None)
        backend = getattr(self.sim_app_config, "backend", None)
        armed = getattr(controller, "live_laser_enabled", False) is True
        fault = SimMainWindow._slm_stop_failed(self)
        busy = SimMainWindow._sim_runtime_busy(self, stopping_illumination=fault)
        closing = bool(getattr(self, "_sim_stage_position_closing", False))
        ready = SimMainWindow._aotf_laser_ready(self, controller, wavelength)
        if fault:
            reason = "Laser-off not confirmed. Retry before enabling any laser."
        elif not config.available(wavelength, simulation=bool(getattr(backend, "simulation_mode", False))):
            reason = f"{wavelength} nm is locked: verify wiring and load a valid calibration."
        elif SimMainWindow._daq_output_block_reason(self):
            reason = SimMainWindow._daq_output_block_reason(self)
        elif not ready:
            reason = "Live Laser unavailable while hardware is busy, stopping or the Settings window is hidden."
        else:
            reason = f"{wavelength} nm · AOTF first-order light"
        command = getattr(getattr(self, "_sim_hardware_command_dispatch", None), "title", "")
        queued = getattr(self, "_aotf_queued_power_seq", None) is not None
        editable = SimMainWindow._aotf_power_is_editable(self, armed=armed)
        show_controls(
            visible=True, live=config.live_percent.get(wavelength, 0),
            record=config.record_percent.get(wavelength, 0), armed=armed,
            toggle_enabled=not (closing or busy) and (fault or armed or ready),
            editable=editable, fault=fault,
            pending=queued or command in (_AOTF_POWER_ADJUSTMENT, _AOTF_LASER_SWITCH),
            reason=reason,
        )
        SimMainWindow._sync_live_laser_indicator(self)

    def _sync_live_laser_indicator(self):
        panel = getattr(self, "sim_preview_window", None)
        if not callable(getattr(panel, "set_live_laser_output_confirmed", None)):
            return
        controller = getattr(self, "sim_acquisition_controller", None)
        command = getattr(getattr(self, "_sim_hardware_command_dispatch", None), "title", None)
        cancelled = getattr(self, "_sim_preview_activation_cancel", None)
        # SLM-only pattern changes leave an already-acknowledged output green.
        # Power/stop transitions and a lost watchdog acknowledgment do not.
        active = (
            SimMainWindow._aotf_config(self) is not None
            and panel.isVisible() and not panel.isMinimized()
            and SimMainWindow._aotf_output_ready(self, controller)
            and getattr(self, "_aotf_queued_power_seq", None) is None
            and command not in (
                _AOTF_POWER_ADJUSTMENT, _AOTF_LASER_SWITCH, "immediate-live stop", "SLM disconnect",
            )
            and not (cancelled is not None and cancelled.is_set())
            and getattr(controller, "confirmed_live_laser_wavelength_nm", None)
                == self.sim_app_config.selected_laser_nm
        )
        panel.set_live_laser_output_confirmed(active)

    def _aotf_power_is_editable(self, *, armed):
        if getattr(self, "_sim_stage_position_closing", False) or SimMainWindow._slm_stop_failed(self):
            return False
        command = getattr(getattr(self, "_sim_hardware_command_dispatch", None), "title", None)
        if command == _AOTF_LASER_SWITCH:
            # Worker may already have updated live_laser_enabled; the GUI
            # command lane still owns the first arm/off until it consumes ACK.
            return False
        if command == _AOTF_POWER_ADJUSTMENT:
            return armed
        return not SimMainWindow._sim_runtime_busy(self)

    def _invalidate_aotf_power_update(self):
        self._aotf_power_seq = getattr(self, "_aotf_power_seq", 0) + 1
        self._aotf_queued_power_seq = None

    def _on_aotf_power_preset(self, which, percent):
        config = SimMainWindow._aotf_config(self)
        if config is None:
            return
        controller = getattr(self, "sim_acquisition_controller", None)
        armed = getattr(controller, "live_laser_enabled", False) is True
        if not SimMainWindow._aotf_power_is_editable(self, armed=armed):
            # Reject stale queued edits as well as disabling the widgets.
            SimMainWindow._sync_aotf_live_controls(self)
            return
        wavelength = int(self.sim_app_config.selected_laser_nm)
        presets = config.live_percent if which == "live" else config.record_percent
        if presets.get(wavelength, 0) == percent:
            return
        presets[wavelength] = int(percent)
        SimMainWindow._submit_sim_config_snapshot(self)
        if which != "live" or not armed:
            return
        # Each drag supersedes its predecessor. Retain this marker until the
        # new value claims the hardware lane so another pattern cannot start
        # in the gap between the previous ACK and the coalescing timer.
        seq = getattr(self, "_aotf_power_seq", 0) + 1
        self._aotf_power_seq = self._aotf_queued_power_seq = seq
        SimMainWindow._apply_latest_aotf_live_power(self, seq, wavelength)

    def _apply_latest_aotf_live_power(self, seq, wavelength):
        if seq != getattr(self, "_aotf_power_seq", None):
            return
        config = SimMainWindow._aotf_config(self)
        controller = getattr(self, "sim_acquisition_controller", None)
        if (config is None or self.sim_app_config.selected_laser_nm != wavelength
                or getattr(controller, "live_laser_enabled", False) is not True
                or not SimMainWindow._aotf_laser_ready(self, controller, wavelength)):
            self._aotf_queued_power_seq = None
            SimMainWindow.update_sim_slm_controls(self)
            return
        if SimMainWindow._sim_runtime_busy(self):
            QTimer.singleShot(30, lambda: SimMainWindow._apply_latest_aotf_live_power(self, seq, wavelength))
            return
        self._aotf_queued_power_seq = None
        SimMainWindow._dispatch_aotf_laser(
            self, wavelength, True, config.live_percent.get(wavelength, 0), adjust=True
        )

    def _on_aotf_laser_requested(self, checked):
        post_sim9_pattern.cancel(self)
        config = SimMainWindow._aotf_config(self)
        if config is None:
            return
        if SimMainWindow._slm_stop_failed(self):
            SimMainWindow._invalidate_aotf_power_update(self)
            SimMainWindow._refresh_or_retry_slm(self)
            return
        wavelength = int(self.sim_app_config.selected_laser_nm)
        controller = getattr(self, "sim_acquisition_controller", None)
        if controller is None or SimMainWindow._sim_runtime_busy(self):
            SimMainWindow._sync_aotf_live_controls(self)
            return
        if checked and (
            not SimMainWindow._aotf_laser_ready(self, controller, wavelength)
            or SimMainWindow._reject_when_daq_unsynced(self, manual=True, what="Live Laser")
        ):
            SimMainWindow._sync_aotf_live_controls(self)
            return
        SimMainWindow._invalidate_aotf_power_update(self)
        SimMainWindow._dispatch_aotf_laser(self, wavelength, bool(checked), config.live_percent.get(wavelength, 0))

    def _dispatch_aotf_laser(self, wavelength, enabled, percent, *, adjust=False):
        controller = self.sim_acquisition_controller
        set_laser = getattr(controller, "set_manual_live_laser", controller.set_live_laser)
        cancel = Event()

        def operation():
            if not enabled or not cancel.is_set():
                with command_stage("更新 Live Laser 功率" if enabled else "关闭 Live Laser"):
                    set_laser(wavelength, enabled, percent, cancel_event=cancel)
            if enabled and cancel.is_set():
                # This lane owns light, not the selected RO. The GUI dispatch
                # still performs full cleanup for a genuine teardown request.
                controller.abort_aotf_live()

        def failed(message):
            logger.error("Live Laser failed: %s", message)
            self._sim_slm_stop_error = str(message)
            if (getattr(controller, "live_laser_enabled", False) is True
                    or getattr(controller, "aotf_standalone_wavelength_nm", None) is not None):
                self._sim_preview_pattern_stop_failed = True
                SimMainWindow._invalidate_aotf_power_update(self)
                controller.fail_aotf_live_command()
            elif getattr(controller, "aotf_shutdown_pending", False):
                self._sim_preview_pattern_stop_failed = True
            SimMainWindow._set_sim_live_status(self, "Live Laser: " + str(message))
            SimMainWindow.update_sim_slm_controls(self)

        if (SimMainWindow._async_sim_hardware_available(self)
                and not self.sim_app_config.backend.simulation_mode):
            self._sim_preview_activation_cancel = cancel
            if not SimMainWindow._start_sim_hardware_command(
                self, operation, lambda _result: SimMainWindow.update_sim_slm_controls(self),
                failed, _AOTF_POWER_ADJUSTMENT if adjust else _AOTF_LASER_SWITCH,
            ):
                self._sim_preview_activation_cancel = None
                SimMainWindow._sync_aotf_live_controls(self)
            return
        try:
            operation()
        except Exception as exc:
            failed(str(exc))
        else:
            SimMainWindow.update_sim_slm_controls(self)

    def _sync_slm_laser(self):
        """SLM 和 Settings 共用一个波长，程序回显不触发换图。"""
        ui = getattr(self, "ui", None)
        laser = getattr(ui, "cmb_SLM_laser", None)
        source = getattr(ui, "cmb_sCMOS_laser", None)
        if laser is None or source is None:
            return
        blocked = laser.blockSignals(True)
        try:
            values = [source.itemData(i) for i in range(source.count())]
            if values != [laser.itemData(i) for i in range(laser.count())]:
                laser.clear()
                for nm in values:
                    laser.addItem(f"{nm} nm", nm)
            laser.setCurrentIndex(source.currentIndex())
        finally:
            laser.blockSignals(blocked)

    def _on_slm_laser_changed(self):
        # 由 Settings 的同一条信号处理，包含关光确认和拒绝后的回显。
        source = self.ui.cmb_sCMOS_laser
        index = source.findData(self.ui.cmb_SLM_laser.currentData())
        if index >= 0 and source.isEnabled():
            source.setCurrentIndex(index)
        SimMainWindow._sync_slm_laser(self)

    def _defer_illuminated_wavelength_change(self, old_nm, *, blocked):
        """先还原两个下拉，直到旧光源关闭且硬件命令处理完成，才提交新波长。"""
        combo = getattr(getattr(self, "ui", None), "cmb_sCMOS_laser", None)
        target = combo.currentData() if combo is not None else None
        if target is None or target == old_nm:
            return False
        blocked = (blocked or SimMainWindow._sim_runtime_busy(self)
                   or SimMainWindow._slm_stop_failed(self)
                   or getattr(self, "_sim_alignment_disconnect_pending", False))
        if not blocked and not self._immediate_live_active_or_pending():
            return False
        was_blocked = combo.blockSignals(True)
        combo.setCurrentIndex(combo.findData(old_nm))
        combo.blockSignals(was_blocked)
        SimMainWindow._sync_slm_laser(self)
        if blocked:
            return True
        self._sim_pending_laser_nm = int(target)
        if SimMainWindow._sim_alignment_engaged(self):
            SimMainWindow._request_sim_alignment(self, None)
        else:
            self.stop_immediate_live_mode(report_failure=True)
        if getattr(self, "_sim_hardware_command_thread", None) is None:
            SimMainWindow._finish_pending_laser_change(self)
        return True

    def _finish_pending_laser_change(self):
        target = getattr(self, "_sim_pending_laser_nm", None)
        self._sim_pending_laser_nm = None
        if (target is None or SimMainWindow._slm_stop_failed(self)
                or getattr(self, "_sim_stage_position_closing", False)
                or getattr(self, "_sim_alignment_disconnect_pending", False)
                or self._immediate_live_active_or_pending()):
            return
        combo = self.ui.cmb_sCMOS_laser
        index = combo.findData(target)
        if index >= 0:
            combo.setCurrentIndex(index)

    def _reset_immediate_ro_dropdown(self):
        """正常停止保留有效板载图案。断开、缓存失效时调用方先清空列表。"""
        self._sim_dark_post_sim9_ro_index = None
        if getattr(self, "sim_immediate_ro_items", None):
            SimMainWindow.refresh_immediate_ro_dropdown(self)
            return
        combo = getattr(self.ui, "cmb_SLM_immediateRO", None)
        if combo is None:
            return
        combo.blockSignals(True)
        try:
            combo.clear()
            label = SimMainWindow._immediate_none_label(self)
            combo.addItem(label, None)
            if hasattr(combo, "setItemData"):
                combo.setItemData(0, label, Qt.ToolTipRole)
            SimMainWindow._add_white_test_pattern_option(combo)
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

    def _revert_immediate_ro_selection(self):
        """出光请求被拒绝后把下拉框放回实际状态：已在出光就回到出光的那一项，否则选回「无图案」。"""
        controller = getattr(self, "sim_acquisition_controller", None)
        combo = getattr(self.ui, "cmb_SLM_immediateRO", None)
        engaged = bool(getattr(controller, "is_immediate_live_engaged", False))
        active_index = getattr(self, "sim_immediate_active_ro_index", None)
        if combo is not None and engaged and active_index is not None and combo.findData(active_index) >= 0:
            was_blocked = combo.blockSignals(True)
            combo.setCurrentIndex(combo.findData(active_index))
            combo.blockSignals(was_blocked)
            SimMainWindow._update_immediate_ro_dropdown_tooltip(self)
            return
        SimMainWindow._select_immediate_ro_none_without_clearing(self)

    def _select_immediate_ro_none_without_clearing(self):
        """只把 immediate-RO 下拉选回「(none)」，保留已扫描出的 RO 条目。"""
        combo = getattr(self.ui, "cmb_SLM_immediateRO", None)
        if combo is None:
            return
        count = combo.count() if hasattr(combo, "count") else 0
        if count <= 0:
            return
        self._sim_dark_post_sim9_ro_index = None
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
        if SimMainWindow._slm_stop_failed(self):
            combo.setToolTip("出光状态未知。请点击「重试关光」。\n" + getattr(self, "_sim_slm_stop_error", ""))
            return
        if SimMainWindow._aotf_config(self) is not None:
            hint = "Pattern changes do not change Live Laser state. Use SIM Camera Settings to control the laser."
            combo.setToolTip(f"{hint}\n{current_text}" if current_text else hint)
            return
        dark_index = getattr(self, "_sim_dark_post_sim9_ro_index", None)
        if dark_index is not None and combo.currentData() == dark_index:
            combo.setToolTip(f"{current_text}\n采集后已载入，未自动开启激光。再次手动选择可按原流程出光。")
            return
        if current_text == "Test Pattern":
            current_text = "Test Pattern（全白）"
        if not getattr(self, "sim_camera_connected", False):
            hint = "无相机调光：选图即出光，选回「无图案」关光。"
            combo.setToolTip(hint if current_text in ("", "(none)", "无图案") else f"{hint}\n{current_text}")
            return
        if current_text and current_text != "(none)":
            combo.setToolTip(current_text)
        else:
            combo.setToolTip("找样品：选 immediate RO 让 SLM 持续出图并自动开对应波长激光")

    def refresh_sim_slm_devices(self, show_dialog_on_error=False):
        if not hasattr(self.ui, "cmb_SLM_device"):
            return
        # 关窗开始后不再刷新 SLM 设备和图案（会派发硬件命令或启动 worker）。
        if getattr(self, "_sim_stage_position_closing", False):
            return False
        if SimMainWindow._sim_runtime_busy(self):
            return False
        if getattr(self, "sim_slm_connected", False):
            active_or_pending = getattr(self, "_immediate_live_active_or_pending", None)
            if callable(active_or_pending) and active_or_pending():
                qw.QMessageBox.information(self, "SIM SLM", "请先停止找样品，再刷新 SLM 图案。")
                return False
            controller = self.sim_acquisition_controller
            wavelength = int(self.sim_app_config.selected_laser_nm)
            exposure_us = int(self.sim_app_config.camera.exposure_us)
            needs_daq_reset = getattr(self, "_sim_slm_needs_daq_reset", False)

            if needs_daq_reset and _slm_reset_block_reason(self):
                self.update_sim_slm_controls()
                return False
            reset_device = getattr(getattr(controller, "daq_config", None), "device_name", "")

            def _refresh_repertoire():
                if needs_daq_reset:
                    controller.reset_all_daq_low()
                with command_stage("刷新板载图案"):
                    controller.refresh_slm_repertoire()
                    return SimMainWindow._read_sim_slm_running_orders(controller, wavelength, exposure_us)

            def _refreshed(result):
                self._sim_slm_needs_daq_reset = False
                SimMainWindow._apply_sim_slm_repertoire_result(self, result)
                if (result.get("formal_ro_warning")
                        and not getattr(self, "_sim_stage_position_closing", False)
                        and not getattr(self, "_sim_alignment_disconnect_pending", False)):
                    qw.QMessageBox.warning(self, "SIM SLM", result["formal_ro_warning"])

            def _refresh_error(message):
                if needs_daq_reset:
                    self._sim_slm_failed_daq_device = reset_device
                    self._sim_pattern_error = str(message)
                    logger.error("SLM refresh after an unconfirmed DAQ reset failed: %s", message)
                SimMainWindow._clear_sim_slm_repertoire_widgets(self)
                if (not needs_daq_reset and not getattr(self, "_sim_stage_position_closing", False)
                        and not getattr(self, "_sim_alignment_disconnect_pending", False)):
                    qw.QMessageBox.warning(self, "SIM SLM", str(message))

            if SimMainWindow._async_sim_hardware_available(self):
                return SimMainWindow._start_sim_hardware_command(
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
            SimMainWindow._async_sim_hardware_available(self)
            and backend is not None
            and not bool(getattr(backend, "simulation_mode", True))
        ):
            if not SimMainWindow._sim_runtime_ready(
                self,
                lambda: SimMainWindow.refresh_sim_slm_devices(
                    self, show_dialog_on_error=show_dialog_on_error
                ),
            ):
                return False
            controller = getattr(self, "sim_acquisition_controller", None)
            if controller is None:
                return False
            return SimMainWindow._start_sim_device_refresh(
                self, "slm", controller.refresh_available_slm_devices, bool(show_dialog_on_error)
            )
        if not SimMainWindow._sim_runtime_ready(
            self, lambda: SimMainWindow.refresh_sim_slm_devices(self, show_dialog_on_error=show_dialog_on_error)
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
        SimMainWindow._apply_sim_slm_device_list(self, devices)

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

    def _slm_stop_failed(self):
        controller = getattr(self, "sim_acquisition_controller", None)
        aotf_fault = (
            SimMainWindow._aotf_config(self) is not None
            and getattr(controller, "aotf_shutdown_pending", False) is True
        )
        return bool(aotf_fault or getattr(self, "_sim_alignment_fault", False)
                    or getattr(self, "_sim_preview_pattern_stop_failed", False))

    def _refresh_or_retry_slm(self):
        if not SimMainWindow._slm_stop_failed(self):
            return self.refresh_sim_slm_devices()
        if SimMainWindow._sim_runtime_busy(self, stopping_illumination=True):
            return
        logger.info("Retrying SLM illumination shutdown")
        if getattr(self, "_sim_stage_position_closing", False):
            self.close()
        elif getattr(self, "_sim_alignment_disconnect_pending", False):
            self.toggle_sim_slm_connection()
        elif SimMainWindow._sim_alignment_engaged(self):
            SimMainWindow._request_sim_alignment(self, None)
        else:
            self.stop_immediate_live_mode(report_failure=True)

    def _begin_command_trace(self, record):
        record.trace = SimMainWindow._new_command_trace(self, record.title)

    def _new_command_trace(self, title):
        combo = getattr(getattr(self, "ui", None), "cmb_SLM_immediateRO", None)
        if not isinstance(combo, qw.QComboBox):
            return
        trace = HardwareCommandTrace(
            title, combo.currentText(), self.sim_app_config.selected_laser_nm
        )
        track = getattr(getattr(self, "runtime_diagnostics", None), "track_command", None)
        if callable(track):
            track(trace)
        return trace

    def _end_command_trace(self, record):
        trace = getattr(record, "trace", None)
        if trace is not None:
            trace.finish(thread_running=record.thread.isRunning(), launch_failed=record.is_void)

    def _show_slm_command_progress(self):
        """在 GUI 线程显示在途操作。后台仅接收标量快照。"""
        record = getattr(self, "_sim_hardware_command_dispatch", None)
        trace = getattr(record, "trace", None)
        if record is None and getattr(self, "_sim_stage_position_closing", False):
            trace = getattr(getattr(self, "sim_acquisition_controller", None), "shutdown_trace", None)
        if not isinstance(trace, HardwareCommandTrace):
            return
        closing = bool(getattr(self, "_sim_stage_position_closing", False))
        disconnect = bool(getattr(self, "_sim_alignment_disconnect_pending", False))
        cancel = getattr(self, "_sim_alignment_cancel", None) or getattr(self, "_sim_preview_activation_cancel", None)
        reason = "等待退出" if closing else "等待断开" if disconnect else record.title
        trace.update("controls", disabled_reason=reason,
                     pattern_enabled=self.ui.cmb_SLM_immediateRO.isEnabled(),
                     disconnect_enabled=self.ui.btn_SLM_connection.isEnabled(),
                     cancel_requested=bool(cancel and cancel.is_set()),
                     thread_running=record.thread.isRunning() if record is not None else None)
        if record is not None and not record.title.startswith(("SLM ", "immediate-live ", "running order selection")):
            return
        stage, elapsed = trace.status()
        if SimMainWindow._slm_stop_failed(self) and (record is None or record.claimed):
            return
        if closing or disconnect:
            title = f"正在取消，{reason}" if cancel is not None else reason
        elif elapsed >= 2:
            title = "正在等待"
        else:
            return
        if elapsed >= 2:
            title += f" · {stage} ({int(elapsed)} s)"
        group = self.ui.grp_hardvareConnection_SLM
        group.setTitle(f"SLM · {title}")
        group.setToolTip(f"{title}\n等待设备返回，详情请查看 logs/runtime/integrated_gui_commands.log")

    def update_sim_slm_controls(self):
        SimMainWindow._update_widefield_button(self)
        SimMainWindow._sync_aotf_live_controls(self)
        if not hasattr(getattr(self, "ui", None), "btn_SLM_connection"):
            return
        has_devices = bool(getattr(self, "sim_available_slms", []))
        busy = SimMainWindow._sim_runtime_busy(self)
        closing = bool(getattr(self, "_sim_stage_position_closing", False))
        connected_camera = bool(getattr(self, "sim_camera_connected", False))
        alignment_fault = bool(getattr(self, "_sim_alignment_fault", False))
        preview_pattern_fault = bool(getattr(self, "_sim_preview_pattern_stop_failed", False))
        alignment_command = getattr(self, "_sim_alignment_cancel", None) is not None
        preview_command = getattr(self, "_sim_preview_activation_cancel", None) is not None
        needs_daq_reset = getattr(self, "_sim_slm_needs_daq_reset", False)
        fault = SimMainWindow._slm_stop_failed(self)
        controller = getattr(self, "sim_acquisition_controller", None)
        reset_tip = ""
        group = getattr(self.ui, "grp_hardvareConnection_SLM", None)
        if group is not None:
            if fault:
                group.setTitle("SLM · 关光未确认，请重试关光")
            elif alignment_command or preview_command:
                group.setTitle("SLM · 正在切换图案或关光")
            elif SimMainWindow._aotf_config(self) is not None and self.sim_slm_connected and not needs_daq_reset:
                armed = getattr(controller, "live_laser_enabled", False) is True
                zero = self.sim_app_config.aotf.live_percent.get(self.sim_app_config.selected_laser_nm, 0) == 0
                group.setTitle(
                    "SLM · Live Laser On (0%)" if armed and zero else
                    "SLM · Live Laser On" if armed else "SLM · Live Laser Off"
                )
            elif getattr(controller, "is_immediate_live_active", False) is True:
                group.setTitle(f"SLM · {self.sim_app_config.selected_laser_nm} nm 出光中")
            elif needs_daq_reset and self.sim_slm_connected:
                title, reset_tip = _slm_reset_feedback(self)
                group.setTitle(title)
            elif getattr(self, "_sim_pattern_error", "") and self.sim_slm_connected:
                group.setTitle("SLM · 图案未启动，请检查设备")
            elif not connected_camera and self.sim_slm_connected:
                group.setTitle("SLM · 无相机调光：选图即出光")
            else:
                group.setTitle("Hardvare Connection (SLM)")
            group.setToolTip(
                getattr(self, "_sim_slm_stop_error", "") if fault
                else reset_tip or getattr(self, "_sim_pattern_error", "")
            )
        self.ui.cmb_SLM_device.setEnabled((not self.sim_slm_connected) and has_devices and not busy)
        active_or_pending = getattr(self, "_immediate_live_active_or_pending", None)
        immediate_engaged = bool(callable(active_or_pending) and active_or_pending())
        refresh = self.ui.btn_SLM_refresh
        refresh.setText("重试关光" if fault else "Refresh")
        refresh.setToolTip(
            getattr(self, "_sim_slm_stop_error", "") if fault else reset_tip or "刷新 SLM 设备或板载图案"
        )
        if fault:
            refresh.setEnabled(not SimMainWindow._sim_runtime_busy(self, stopping_illumination=True))
        else:
            refresh.setEnabled(not busy and not closing and not immediate_engaged)
        can_change_laser = not (busy or closing or fault or getattr(self, "_sim_camera_disconnecting", False)
                                or getattr(self, "_sim_alignment_disconnect_pending", False))
        for name in ("cmb_SLM_laser", "cmb_sCMOS_laser"):
            laser = getattr(self.ui, name, None)
            if laser is not None:
                laser.setEnabled(can_change_laser)
        pending = getattr(self, "_sim_alignment_disconnect_pending", False)
        command = getattr(getattr(self, "_sim_hardware_command_dispatch", None), "title", None)
        self.ui.btn_SLM_connection.setEnabled(
            not closing and not pending and (
                (self.sim_slm_connected and (alignment_command or preview_command or command in _WAIT_FOR_DISCONNECT))
                or ((self.sim_slm_connected or has_devices) and not busy)
            )
        )
        self.ui.btn_SLM_connection.setText("Disconnect SLM" if self.sim_slm_connected else "Connect SLM")
        set_confirmed_button_style(
            self.ui.btn_SLM_connection, self.sim_slm_connected
            and not (closing or pending or command == "SLM disconnect")
            and getattr(self, "_slm_connect_thread", None) is None
            and not getattr(self, "_sim_slm_connection_unconfirmed", False),
        )
        # 全白测试图案可在板载半径未知时使用。
        immediate_combo = getattr(self.ui, "cmb_SLM_immediateRO", None)
        if immediate_combo is not None:
            queued_power = getattr(self, "_aotf_queued_power_seq", None) is not None
            stopping = bool(getattr(self, "sim_preview_stop_in_progress", False))
            can_switch_off = SimMainWindow._single_capture_camera_unavailable(self) and immediate_engaged
            immediate_combo.setEnabled(
                self.sim_slm_connected and not needs_daq_reset and not queued_power
                and (not busy or can_switch_off) and (not stopping or preview_pattern_fault or can_switch_off)
                and (not closing or alignment_fault or preview_pattern_fault)
            )
        SimMainWindow._show_slm_command_progress(self)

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
        self._sim_pattern_error = ""
        self.sim_app_config.selected_running_order = str(result.get("running_order_name", ""))
        self.sim_immediate_ro_items = list(result.get("immediate_items", []))
        self.refresh_immediate_ro_dropdown()
        SimMainWindow._refresh_sim_repertoire_widgets(self)

    def _clear_sim_slm_repertoire_widgets(self):
        self.sim_app_config.selected_running_order = ""
        self.sim_immediate_ro_items = []
        self._reset_immediate_ro_dropdown()
        SimMainWindow._refresh_sim_repertoire_widgets(self)

    def toggle_sim_slm_connection(self):
        if getattr(self, "_sim_stage_position_closing", False):
            return
        if self.sim_slm_connected:
            self._sim_pending_laser_nm = None
            command = getattr(getattr(self, "_sim_hardware_command_dispatch", None), "title", None)
            if command in _WAIT_FOR_DISCONNECT:
                self._sim_alignment_disconnect_pending = True
                self.update_sim_slm_controls()
                return
            preview_cancel = getattr(self, "_sim_preview_activation_cancel", None)
            if preview_cancel is not None:
                self._sim_alignment_disconnect_pending = True
                preview_cancel.set()
                self.update_sim_slm_controls()
                return
        if self.sim_slm_connected and SimMainWindow._sim_alignment_engaged(self):
            self._sim_alignment_disconnect_pending = True
            cancel = getattr(self, "_sim_alignment_cancel", None)
            if cancel is not None:
                cancel.set()
                self.update_sim_slm_controls()
                return
            SimMainWindow._request_sim_alignment(self, None)
            if SimMainWindow._sim_alignment_engaged(self):
                return
        self._sim_alignment_disconnect_pending = False
        if SimMainWindow._sim_runtime_busy(self):
            return
        if not SimMainWindow._sim_runtime_ready(self, lambda: SimMainWindow.toggle_sim_slm_connection(self)):
            return
        if self.sim_slm_connected:
            cancel_pending = getattr(self, "_cancel_immediate_pending", None)
            if callable(cancel_pending):
                cancel_pending()
            self.sim_preview_planned_restart = False
            controller = self.sim_acquisition_controller

            def _disconnected(_result=None):
                logger.info("SLM disconnected after illumination shutdown")
                self._sim_pattern_error = ""
                self._sim_slm_needs_daq_reset = False
                self.sim_slm_connected = False
                self._sim_slm_connection_unconfirmed = False
                self.sim_immediate_live_active = False
                self._sim_preview_pattern_stop_failed = False
                self.sim_immediate_active_ro_index = None
                self.sim_immediate_active_wavelength = None
                self.sim_immediate_ro_items = []
                self._reset_immediate_ro_dropdown()
                self.sim_app_config.selected_running_order = ""
                SimMainWindow._submit_sim_config_snapshot(self)
                self.refresh_sim_settings_summary()
                self.refresh_sim_slm_devices()

            def _disconnect_error(message):
                self._sim_slm_connection_unconfirmed = True
                if controller.is_immediate_live_engaged:
                    self._sim_alignment_disconnect_pending = True
                    self._sim_preview_pattern_stop_failed = True
                    self._sim_slm_stop_error = str(message)
                    message = f"出光状态未知。请重试关光。\n{message}"
                logger.error("SIM SLM disconnect failed: %s", message)
                if not getattr(self, "_sim_stage_position_closing", False):
                    qw.QMessageBox.warning(self, "SIM SLM", str(message))
                self.update_sim_slm_controls()

            backend = getattr(getattr(self, "sim_app_config", None), "backend", None)
            if (
                SimMainWindow._async_sim_hardware_available(self)
                and backend is not None
                and not bool(getattr(backend, "simulation_mode", True))
            ):
                return SimMainWindow._start_sim_hardware_command(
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

        preserve_live = getattr(controller, "aotf_panel_live_allows_slm_scan", False) is True
        formal_ro = self.sim_app_config.selected_running_order
        reset_blocked = _slm_reset_block_reason(self)
        reset_device = getattr(getattr(controller, "daq_config", None), "device_name", "")

        def _slm_connect_fn():
            if preserve_live:
                try:
                    controller.connect_slm(device_path=device_path or None)
                    controller.refresh_immediate_running_orders()
                    return {
                        "running_order_name": formal_ro,
                        "immediate_items": list(controller.list_immediate_dropdown_running_orders()),
                        "immediate_warnings": controller.immediate_running_order_warnings(wavelength),
                    }
                except Exception:
                    controller.abort_aotf_live()
                    raise
            # 上次进程可能留下高电平。低电平尚未确认时只打开 R11，不扫描或选择图案。
            try:
                if reset_blocked:
                    raise HardwareError(reset_blocked)
                if controller.is_busy:
                    raise HardwareError("DAQ 正忙，尚未确认低电平。")
                controller.reset_all_daq_low()
            except Exception as reset_error:
                logger.warning("SIM DAQ cold-start reset failed: %s", reset_error)
                controller.connect_slm(device_path=device_path or None, identify_patterns=False)
                return {"daq_reset_error": str(reset_error)}
            controller.connect_slm(device_path=device_path or None)
            # 在后台 worker 里扫描全部 RO+激活类型并缓存（逐个 select 有 USB 往返）。
            result = SimMainWindow._read_sim_slm_running_orders(controller, wavelength, exposure_us)
            result["immediate_warnings"] = controller.immediate_running_order_warnings(wavelength)
            return result

        if getattr(self, "_slm_connect_thread", None) is not None:
            return
        # 即使 R11 打开成功、之后读设备信息失败，也须由一次成功的复位解除限制。
        self._sim_slm_needs_daq_reset = not preserve_live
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
            self._sim_slm_connection_unconfirmed = False
            self._sim_slm_needs_daq_reset = "daq_reset_error" in result
            if self._sim_slm_needs_daq_reset:
                self._sim_slm_failed_daq_device = reset_device
                self._sim_pattern_error = result["daq_reset_error"]
                SimMainWindow._clear_sim_slm_repertoire_widgets(self)
            else:
                SimMainWindow._apply_sim_slm_repertoire_result(self, result)
            SimMainWindow._submit_sim_config_snapshot(self)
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
            if messages and not getattr(self, "_sim_stage_position_closing", False):
                qw.QMessageBox.warning(self, "SIM SLM", "\n\n".join(messages))

        def _on_slm_error(msg):
            self.sim_slm_connected = bool(controller.slm_adapter.is_connected())
            self._sim_slm_connection_unconfirmed = False
            self._sim_slm_needs_daq_reset = self.sim_slm_connected
            if self.sim_slm_connected:
                self._sim_slm_failed_daq_device = reset_device
                self._sim_pattern_error = str(msg)
            SimMainWindow._clear_sim_slm_repertoire_widgets(self)
            try:
                SimMainWindow._submit_sim_config_snapshot(self)
            except Exception as save_error:
                print(f"SIM SLM failed to save cleared running order after failed connect: {str(save_error)}")
            self.refresh_sim_settings_summary()
            self._refresh_sim_save_path_preview()
            self.update_sim_slm_controls()
            print(f"SIM SLM connect failed: {msg}")
            if not self.sim_slm_connected and not getattr(self, "_sim_stage_position_closing", False):
                qw.QMessageBox.warning(self, "SIM SLM", msg)

        def _on_slm_finished():
            _slm_thread.quit()
            QTimer.singleShot(
                0,
                lambda thread=_slm_thread: SimMainWindow._poll_slm_connect_thread_finished(self, thread),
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
        if not getattr(self, "sim_slm_connected", False) or getattr(self, "_sim_slm_needs_daq_reset", False):
            return None
        # 关窗开始后不再选 Running Order（会派发硬件命令）。
        if getattr(self, "_sim_stage_position_closing", False):
            return None
        if SimMainWindow._sim_runtime_busy(self) or SimMainWindow._sim_alignment_engaged(self):
            return None
        if not SimMainWindow._sim_runtime_ready(self):
            return None
        post_sim9_pattern.cancel(self, flm_only=True)
        if getattr(self, "_sim_dark_post_sim9_ro_index", None) is not None:
            self._select_immediate_ro_none_without_clearing()
        backend = getattr(self.sim_app_config, "backend", None)
        if (
            SimMainWindow._async_sim_hardware_available(self)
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
                    SimMainWindow._submit_sim_config_snapshot(self)
                self.refresh_sim_settings_summary()
                self._refresh_sim_save_path_preview()
                self.update_sim_slm_controls()

            def _error(message):
                print(f"SIM SLM running order refresh failed: {message}")
                self.sim_app_config.selected_running_order = ""
                self.refresh_sim_settings_summary()
                self._refresh_sim_save_path_preview()

            def _select():
                with command_stage("选择正式图案"):
                    return controller.select_running_order_for_task(wavelength, exposure_us)

            SimMainWindow._start_sim_hardware_command(
                self,
                _select,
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
            SimMainWindow._submit_sim_config_snapshot(self)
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
        if getattr(self, "_sim_stage_position_closing", False):
            SimMainWindow._resume_close_after_hardware(self)
        elif not getattr(self, "sim_slm_connected", False):
            self.refresh_sim_slm_devices()

    def _poll_slm_connect_thread_finished(self, thread):
        if getattr(self, "_slm_connect_thread", None) is not thread:
            return
        if thread.isRunning():
            QTimer.singleShot(
                0,
                lambda thread=thread: SimMainWindow._poll_slm_connect_thread_finished(self, thread),
            )
            return
        SimMainWindow._on_slm_connect_thread_finished(self, thread)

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
                lambda thread=thread: SimMainWindow._poll_cam_connect_thread_finished(self, thread),
            )
            return
        SimMainWindow._on_cam_connect_thread_finished(self, thread)

    # ---- immediate-live（找样品）下拉 + 激光联动 ----------------------------
    def refresh_immediate_ro_dropdown(self):
        """仅显示兼容当前波长的 immediate RO，并静默选回「无图案」。"""
        self._sim_dark_post_sim9_ro_index = None
        combo = getattr(self.ui, "cmb_SLM_immediateRO", None)
        if combo is None:
            return
        current_wl = int(self.sim_app_config.selected_laser_nm)
        combo.blockSignals(True)
        try:
            combo.clear()
            label = SimMainWindow._immediate_none_label(self)
            combo.addItem(label, None)
            if hasattr(combo, "setItemData"):
                combo.setItemData(0, label, Qt.ToolTipRole)
            SimMainWindow._add_white_test_pattern_option(combo)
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
        """Select an immediate SLM pattern; only legacy DIO couples it to light."""
        post_sim9_pattern.cancel(self)  # Explicit pattern choice wins over a late TIFF callback.
        if getattr(self, "_zscan_move_in_progress", False):
            return
        combo = getattr(self.ui, "cmb_SLM_immediateRO", None)
        if combo is None:
            return
        ro_index = combo.currentData()
        if ro_index is None and SimMainWindow._slm_stop_failed(self):
            # 「无图案」和「重试关光」共用收尾路径，仿真同步完成时也要续办断开或关窗。
            return SimMainWindow._refresh_or_retry_slm(self)
        if ro_index is not None:
            if getattr(self, "_aotf_queued_power_seq", None) is not None:
                SimMainWindow._revert_immediate_ro_selection(self)
                return False
            # 选了一个图案（含全白 Test Pattern）就是开始出光，是新动作；选回「无图案」是关光，属于停止类，不拦。
            # 关窗开始后拒绝；DAQ 线位还没同步到 controller 时也拒绝（出光按 controller 的线位）。
            # 拒绝时下拉框回到当前实际状态：已在出光就保持原选择，否则选回「无图案」。
            closing = getattr(self, "_sim_stage_position_closing", False)
            if (closing or getattr(self, "_sim_slm_needs_daq_reset", False)
                    or SimMainWindow._reject_when_daq_unsynced(self, manual=True, what="找样品出光已拒绝")):
                SimMainWindow._revert_immediate_ro_selection(self)
                return False
        aotf_mode = SimMainWindow._aotf_config(self) is not None
        if not aotf_mode and (SimMainWindow._sim_alignment_engaged(self) or not self.sim_camera_connected):
            return SimMainWindow._request_sim_alignment(self, ro_index)
        if ro_index is None and aotf_mode:
            if (getattr(self, "_sim_stage_position_closing", False)
                    or SimMainWindow._sim_runtime_busy(self)
                    or getattr(self, "_aotf_queued_power_seq", None) is not None):
                SimMainWindow._revert_immediate_ro_selection(self)
                return False
            return self._activate_immediate_now(None, int(self.sim_app_config.selected_laser_nm))
        if ro_index is None:
            # 选回「(none)」：关找样品激光，但不重置下拉（用户已在 (none)）。
            if SimMainWindow._single_capture_camera_busy(self):
                self.sim_preview_controller.cancel_single_capture()
            self.stop_immediate_live_mode(reset_dropdown=False, report_failure=True)
            return
        if SimMainWindow._single_capture_camera_unavailable(self):
            was_blocked = combo.blockSignals(True)
            combo.setCurrentIndex(max(0, combo.findData(self.sim_immediate_active_ro_index)))
            combo.blockSignals(was_blocked)
            self._update_immediate_ro_dropdown_tooltip()
            return
        if (getattr(self, "_sim_stage_position_closing", False)
                or getattr(self, "_sim_preview_pattern_stop_failed", False)):
            SimMainWindow._select_immediate_ro_none_without_clearing(self)
            return False
        if SimMainWindow._sim_runtime_busy(self):
            return False
        if ro_index != WHITE_TEST_PATTERN:
            try:
                self.sim_acquisition_controller.require_slm_repertoire()
            except Exception as exc:
                if aotf_mode:
                    self.stop_immediate_live_mode(report_failure=True)
                qw.QMessageBox.warning(self, "SIM SLM", str(exc))
                return False
        elif not getattr(self, "sim_slm_connected", False):
            SimMainWindow._select_immediate_ro_none_without_clearing(self)
            return False
        wavelength = int(self.sim_app_config.selected_laser_nm)
        # 切换到新的 immediate 选择前，先取消任何在途 pending（不动已开的激光由下方决定）。
        self._cancel_immediate_pending()
        if aotf_mode or (self.sim_preview_started_confirmed and self.sim_preview_active):
            # AOTF pattern selection only controls the SLM.
            self._activate_immediate_now(ro_index, wavelength)
            return
        if getattr(self.sim_acquisition_controller, "is_immediate_live_engaged", False):
            # 预览失去确认时，先关闭上一图案，再由用户重选并等待预览首帧。
            SimMainWindow._select_immediate_ro_none_without_clearing(self)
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
        if SimMainWindow._widefield_cleanup_pending(self):
            qw.QMessageBox.warning(self, "宽场采集", "请先点击「重试关光」，确认宽场采集设备已释放。")
            return True
        if not SimMainWindow._sim_alignment_engaged(self):
            return False
        qw.QMessageBox.information(self, "SIM SLM", "请先在 SLM 下拉框选回「无图案」关光。")
        return True

    @staticmethod
    def _activate_selected_sim_pattern(controller, pattern, wavelength, *, cancel_event=None):
        logger.info("Selecting SLM pattern=%s wavelength=%s nm", pattern, wavelength)
        if pattern is None:
            return controller.clear_aotf_live_pattern(wavelength, cancel_event=cancel_event)
        if pattern == WHITE_TEST_PATTERN:
            return controller.activate_white_test_pattern(wavelength, cancel_event=cancel_event)
        return controller.activate_immediate_running_order(int(pattern), wavelength, cancel_event=cancel_event)

    def _request_sim_alignment(self, ro_index):
        """用同一串行硬件命令完成关光与切图，保留关光失败的端口占用。"""
        owned = SimMainWindow._sim_alignment_engaged(self)
        if ro_index is None and not owned:
            return True
        if SimMainWindow._sim_runtime_busy(self):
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
            SimMainWindow._select_immediate_ro_none_without_clearing(self)
            return False

        wavelength = int(self.sim_app_config.selected_laser_nm)
        cancel = Event()
        self._sim_alignment_cancel = cancel
        self._sim_alignment_owned = True

        def _apply():
            if ro_index is not None and not cancel.is_set():
                SimMainWindow._activate_selected_sim_pattern(controller, ro_index, wavelength, cancel_event=cancel)
                if not cancel.is_set():
                    return
            with command_stage("关闭旧照明" if ro_index is None else "取消后关光"):
                controller.stop_immediate_live()

        def _finished(message=None):
            self._sim_alignment_cancel = None
            self._sim_alignment_owned = bool(controller.is_immediate_live_engaged)
            self._sim_alignment_fault = message is not None and self._sim_alignment_owned
            self._sim_pattern_error = str(message) if message and not self._sim_alignment_owned else ""
            if message is not None:
                self._sim_slm_stop_error = str(message)
                self._sim_pending_laser_nm = None
                logger.error("SLM alignment command failed: %s", message)
            else:
                logger.info("SLM alignment finished: pattern=%s engaged=%s", ro_index, self._sim_alignment_owned)
            self.sim_immediate_active_ro_index = ro_index if self._sim_alignment_owned and not self._sim_alignment_fault else None
            self.sim_immediate_active_wavelength = wavelength if self.sim_immediate_active_ro_index is not None else None
            if not self._sim_alignment_owned or self._sim_alignment_fault:
                SimMainWindow._select_immediate_ro_none_without_clearing(self)
            test_pattern_active = ro_index == WHITE_TEST_PATTERN and self._sim_alignment_owned and not self._sim_alignment_fault
            if controller.repertoire_profile is None and not test_pattern_active:
                SimMainWindow._clear_sim_slm_repertoire_widgets(self)
            self.update_sim_slm_controls()
            SimMainWindow._update_immediate_ro_dropdown_tooltip(self)
            if (self._sim_alignment_fault
                    and not getattr(self, "_sim_stage_position_closing", False)
                    and not getattr(self, "_sim_alignment_disconnect_pending", False)):
                qw.QMessageBox.warning(self, "SIM SLM", f"出光状态未知。请点击「重试关光」。\n{message}")

        backend = getattr(self.sim_app_config, "backend", None)
        if SimMainWindow._async_sim_hardware_available(self) and not getattr(backend, "simulation_mode", True):
            started = SimMainWindow._start_sim_hardware_command(
                self, _apply, lambda _result: _finished(), _finished, "SLM alignment"
            )
            if not started:
                self._sim_alignment_cancel = None
                self._sim_alignment_owned = owned
                self.update_sim_slm_controls()
            return started
        try:
            _apply()
        except Exception as exc:
            _finished(str(exc))
            return False
        _finished()
        return True

    def _activate_immediate_now(self, ro_index, wavelength, *, dark_default=False, dark_flm=None):
        """激活所选图案；v25 自动开光，AOTF 模式只切换 SLM。"""
        if (getattr(self, "_aotf_queued_power_seq", None) is not None
                or SimMainWindow._sim_runtime_busy(self) or SimMainWindow._slm_stop_failed(self)):
            return False
        controller = self.sim_acquisition_controller

        def apply_pattern(cancel=None):
            if dark_flm is not None:
                profile, daq_config = dark_flm
                return controller.activate_dark_flm_preview_running_order(
                    ro_index, int(wavelength), expected_profile=profile, expected_daq=daq_config, cancel_event=cancel,
                )
            if dark_default:
                return controller.activate_immediate_running_order(
                    ro_index, int(wavelength), cancel_event=cancel, require_dark_aotf=True
                )
            return SimMainWindow._activate_selected_sim_pattern(
                controller, ro_index, int(wavelength), cancel_event=cancel
            )

        def record_active():
            is_live = dark_flm is None and ro_index is not None
            self.sim_immediate_live_active = is_live
            self.sim_immediate_active_ro_index = ro_index if is_live else None
            self.sim_immediate_active_wavelength = int(wavelength) if is_live else None
            self._sim_dark_post_sim9_ro_index = ro_index if dark_flm is not None else None
            if dark_default:
                combo = self.ui.cmb_SLM_immediateRO
                row = combo.findData(ro_index)
                if row >= 0:
                    blocked = combo.blockSignals(True)
                    try:
                        combo.setCurrentIndex(row)
                    finally:
                        combo.blockSignals(blocked)
                    self._update_immediate_ro_dropdown_tooltip()

        def _activation_error(message):
            logger.error("Failed to activate SLM illumination: %s", message)
            if SimMainWindow._aotf_config(self) is not None and (
                getattr(controller, "live_laser_enabled", False) is True
                or getattr(controller, "aotf_standalone_wavelength_nm", None) is not None
            ):
                # A missing worker response must not leave an old gate on.
                controller.fail_aotf_live_command()
            self._sim_pattern_error = "" if controller.is_immediate_live_engaged else str(message)
            if controller.is_immediate_live_engaged:
                self._sim_preview_pattern_stop_failed = True
                self._sim_slm_stop_error = str(message)
            else:
                self.sim_immediate_live_active = False
                self.sim_immediate_active_ro_index = None
                self.sim_immediate_active_wavelength = None
            SimMainWindow._select_immediate_ro_none_without_clearing(self)
            SimMainWindow.update_sim_slm_controls(self)
            if (controller.is_immediate_live_engaged
                    and not getattr(self, "_sim_stage_position_closing", False)
                    and not getattr(self, "_sim_alignment_disconnect_pending", False)):
                qw.QMessageBox.warning(self, "SIM SLM", f"请点击「重试关光」。\n{message}")

        self._sim_pattern_error = ""
        backend = getattr(self.sim_app_config, "backend", None)
        if (
            SimMainWindow._async_sim_hardware_available(self)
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
                result = apply_pattern(cancel)
                if cancel.is_set() and dark_flm is None:
                    controller.stop_immediate_live()
                return result

            def _activated(result):
                if not result or cancel.is_set() or (dark_flm is not None and (
                    getattr(self, "_sim_stage_position_closing", False) or controller is not self.sim_acquisition_controller
                )):
                    return
                record_active()

            SimMainWindow._start_sim_hardware_command(
                self,
                _activate,
                _activated,
                _activation_error,
                "immediate-live activation",
            )
            return None
        try:
            result = apply_pattern()
        except Exception as exc:
            _activation_error(str(exc))
            return False
        if dark_default and not result:
            return False
        record_active()
        SimMainWindow.update_sim_slm_controls(self)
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
        if SimMainWindow._sim_runtime_busy(self):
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
            SimMainWindow._select_immediate_ro_none_without_clearing(self)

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
        panel_owned = SimMainWindow._aotf_panel_owns_laser(self)
        # 让停止前排队的滑块更新失效，不得在一个新预览上迟到执行。
        SimMainWindow._invalidate_aotf_power_update(self)
        # 预览的迟到回调不能改变无相机调光的端口状态。
        if SimMainWindow._sim_alignment_engaged(self):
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
                self._sim_pending_laser_nm = None
                self._sim_slm_stop_error = str(message)
                logger.error("Failed to stop SLM illumination; keeping state for retry: %s", message)
                if getattr(controller, "is_immediate_live_engaged", getattr(self, "sim_immediate_live_active", False)):
                    self._sim_preview_pattern_stop_failed = True
                    # A worker can disappear before it reaches stop(). Even if
                    # the NI child still responds, the old gate may remain high.
                    # Recovery is idempotent and does not acknowledge the fault.
                    if (SimMainWindow._aotf_config(self) is not None
                            and (getattr(controller, "live_laser_enabled", False) is True
                                 or getattr(controller, "aotf_standalone_wavelength_nm", None) is not None)):
                        controller.fail_aotf_live_command()
                    SimMainWindow._update_immediate_ro_dropdown_tooltip(self)
                    SimMainWindow.update_sim_slm_controls(self)
                if report_failure and not getattr(self, "_sim_stage_position_closing", False):
                    qw.QMessageBox.warning(self, "SIM SLM", f"请点击「重试关光」。\n{message}")

            backend = getattr(getattr(self, "sim_app_config", None), "backend", None)
            if (
                SimMainWindow._async_sim_hardware_available(self)
                and backend is not None
                and not bool(getattr(backend, "simulation_mode", True))
            ):
                engaged = bool(
                    getattr(controller, "is_immediate_live_engaged", False)
                    or getattr(self, "sim_immediate_live_active", False)
                    or (SimMainWindow._aotf_config(self) is not None
                        and getattr(controller, "aotf_shutdown_pending", False) is True)
                )
                if engaged:
                    if getattr(self, "_sim_hardware_command_thread", None) is not None:
                        return False

                    def _laser_off(_result):
                        logger.info("SLM preview illumination stopped")
                        self._sim_live_stop_pending = False
                        self._sim_preview_pattern_stop_failed = False
                        self.sim_immediate_live_active = False
                        self.sim_immediate_active_ro_index = None
                        self.sim_immediate_active_wavelength = None
                        if reset_dropdown:
                            self._reset_immediate_ro_dropdown()
                        else:
                            SimMainWindow._update_immediate_ro_dropdown_tooltip(self)
                        # Complete an already requested preview stop. This is
                        # internal cleanup, not a new cancellation of a SIM9 handoff.
                        if (
                            not getattr(self, "sim_preview_requested", False)
                            and (self.sim_preview_active or self.sim_preview_stop_in_progress)
                        ):
                            self.stop_sim_preview(
                                wait=False, stop_immediate_live=False, invalidate_request=False,
                            )
                        if getattr(self, "_sim_stage_position_closing", False):
                            self._schedule_legacy_close_retry()

                    SimMainWindow._start_sim_hardware_command(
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
            SimMainWindow._update_immediate_ro_dropdown_tooltip(self)
        if panel_owned or was_faulted or getattr(self, "sim_slm_connected", False):
            SimMainWindow.update_sim_slm_controls(self)

    def _immediate_live_active_or_pending(self):
        if (SimMainWindow._sim_alignment_engaged(self)
                or getattr(self, "_sim_preview_activation_cancel", None) is not None):
            return True
        if self.sim_immediate_live_active or self._immediate_pending is not None:
            return True
        # fail-safe：还须参考 controller 权威态。激活失败 + 清理拉低也失败时，controller 会保留
        # arming line（激光可能仍高）而 GUI active 仍为 False；此时正式采集互锁必须据此拦住，
        # 否则可能在激光线未拉低的情况下放行 SIM9 波形（set_line 整 port 与波形并存危险）。
        controller = getattr(self, "sim_acquisition_controller", None)
        return bool(controller is not None and (
            getattr(controller, "is_immediate_live_engaged", False)
            or (SimMainWindow._aotf_config(self) is not None
                and getattr(controller, "aotf_shutdown_pending", False) is True)
        ))
