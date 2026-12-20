"""SIM 主界面：SIM 相机与 Live 预览：相机控件和配置同步、相机连接与配置下发、预览启停与最新帧显示。

由 ``sim_control.main_window.window.SimMainWindow`` 组合；两套系统（微流控、FLM）共用。
"""

from __future__ import annotations

from sim_control.main_window import post_sim9_pattern

import copy
from PyQt5.QtCore import QObject, QThread, Qt, QTimer
import PyQt5.QtWidgets as qw

from sim_control.button_style import set_confirmed_button_style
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
from sim_control.main_window.helpers import (
    SIM_PREVIEW_EXPOSURE_US,
    SIM_BIT_DEPTH_DEFAULT,
    USER_FACING_BIT_DEPTHS,
    sim_exposure_us_to_ms,
    sim_exposure_ms_to_us,
    sim_bit_depth_to_label,
    sim_bit_depth_from_label,
    _ConnectWorker,
    _GuiCallbackBridge,
)


# 方法体里用 ``SimMainWindow.xxx(self, ...)`` 显式调用同一窗口的方法（搬家前写作
# ``MainWindow.xxx(self, ...)``）。类在 window.py 里定义好以后回填这个名字。
SimMainWindow = None


class CameraPreviewMixin:
    """SIM 相机与 Live 预览：相机控件和配置同步、相机连接与配置下发、预览启停与最新帧显示。

    方法体从微流控主窗口原样搬来；``SimMainWindow`` 把各个混入类组合成完整的主界面。
    """

    def current_sim_camera_size_presets(self):
        return tuple(getattr(self, "sim_camera_size_presets", SIM_CAMERA_SIZE_PRESETS) or SIM_CAMERA_SIZE_PRESETS)

    def current_sim_camera_sensor_size(self):
        return tuple(getattr(self, "sim_camera_sensor_size", DEFAULT_SIM_CAMERA_SIZE) or DEFAULT_SIM_CAMERA_SIZE)

    def current_sim_camera_roi_step_px(self):
        return max(1, int(getattr(self, "sim_camera_roi_step_px", SIM_CAMERA_ROI_STEP_PX) or SIM_CAMERA_ROI_STEP_PX))

    def refresh_sim_camera_size_choices(self, selected_size=None):
        combo = self.ui.cmb_sCMOS_imageSize
        presets = SimMainWindow.current_sim_camera_size_presets(self)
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
        step_px = SimMainWindow.current_sim_camera_roi_step_px(self)
        self.ui.spb_sCMOS_ROI_X.setSingleStep(step_px)
        self.ui.spb_sCMOS_ROI_Y.setSingleStep(step_px)

    def sync_sim_camera_roi_position_controls(self, controls_enabled=None):
        camera = self.sim_app_config.camera
        presets = SimMainWindow.current_sim_camera_size_presets(self)
        sensor_size = SimMainWindow.current_sim_camera_sensor_size(self)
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
        presets = SimMainWindow.current_sim_camera_size_presets(self)
        sensor_size = SimMainWindow.current_sim_camera_sensor_size(self)
        step_px = SimMainWindow.current_sim_camera_roi_step_px(self)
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
            SimMainWindow.refresh_sim_camera_size_choices(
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
        SimMainWindow._sync_slm_laser(self)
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
        SimMainWindow.commit_sim_camera_pending_widget_edits(self)
        camera = self.sim_app_config.camera
        bit_depth_combo = getattr(self.ui, "cmb_sCMOS_bitDepth", None)
        presets = SimMainWindow.current_sim_camera_size_presets(self)
        sensor_size = SimMainWindow.current_sim_camera_sensor_size(self)
        step_px = SimMainWindow.current_sim_camera_roi_step_px(self)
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
        self.sync_sim_camera_roi_position_controls()
        if hasattr(self.ui, "cmb_sCMOS_camera") and self.ui.cmb_sCMOS_camera.currentIndex() >= 0:
            selected_index = self.ui.cmb_sCMOS_camera.currentIndex()
            if selected_index < len(self.sim_available_cameras):
                selected_camera = self.sim_available_cameras[selected_index]
                camera.device_index = int(selected_camera.get("index", camera.device_index))
                camera.device_label = str(selected_camera.get("display", camera.device_label))
        if save_to_disk:
            SimMainWindow._submit_sim_config_snapshot(self)
        self.refresh_sim_settings_summary()

    def persist_sim_app_config_from_ui(self):
        self.sync_sim_camera_config_from_ui(save_to_disk=False)
        # 保存前把 Recon/Z-Scan 模块控件的最新状态写回 sim_app_config（改值槽已即时写回，这里再同步一次作防御）。
        # DAQ 段不从下拉框回读：DAQ 改值槽已即时写回配置；Load 没应用成功时下拉框里可能残留候选线位，
        # 回读会把它写进快照（第二步第 6 项：所有快照的 DAQ 段一律取配置）。
        self._persist_main_recon_config_from_ui()
        self._persist_main_zscan_config_from_ui()
        SimMainWindow._submit_sim_config_snapshot(self)

    def update_sim_camera_action_buttons(self):
        has_devices = bool(self.sim_available_cameras)
        single_capture = SimMainWindow._single_capture_camera_busy(self)
        camera_fault = getattr(self, "_single_capture_camera_fault", False)
        busy = (getattr(self, "_sim9_batch", None) is not None or self.sim_acquisition_in_progress
                or single_capture or getattr(self, "_zscan_move_in_progress", False)
                or SimMainWindow._widefield_cleanup_pending(self))
        connecting = getattr(self, "_cam_connect_thread", None) is not None
        disconnecting = (
            getattr(self, "_sim_camera_disconnecting", False)
            or getattr(self, "_sim_aotf_camera_disconnect_pending", False)
        )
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
        set_confirmed_button_style(self.ui.btn_sCMOS_connection, self.sim_camera_connected)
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
            laser_combo.setEnabled(not (camera_transition or SimMainWindow._manual_capture_owns_hardware(self)))
        can_choose_camera = not (self.sim_camera_connected or busy or connecting or closing)
        self.ui.btn_sCMOS_refresh.setEnabled(can_choose_camera)
        self.ui.cmb_sCMOS_camera.setEnabled(
            can_choose_camera and has_devices
        )
        update_slm = getattr(self, "update_sim_slm_controls", None)
        if callable(update_slm):
            update_slm()

    def refresh_sim_camera_devices(self, show_dialog_on_error=False):
        # 关窗开始后不再枚举设备（会启动后台 worker）；先于任何硬件和界面状态的改动。
        if getattr(self, "_sim_stage_position_closing", False):
            return False
        if SimMainWindow._manual_capture_owns_hardware(self) or SimMainWindow._block_during_sim_alignment(self):
            return False
        # 真实 DCAM 枚举可能等待 USB/SDK 响应。通过共享 controller 的 adapter
        # 在独立 worker 中执行；仿真模式与旧测试 stub 保留原有同步契约。
        backend = getattr(self.sim_app_config, "backend", None)
        if (
            SimMainWindow._async_sim_hardware_available(self)
            and backend is not None
            and not bool(getattr(backend, "simulation_mode", True))
        ):
            if not SimMainWindow._sim_runtime_ready(
                self,
                lambda: SimMainWindow.refresh_sim_camera_devices(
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
            return SimMainWindow._start_sim_device_refresh(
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
            if not SimMainWindow._sim_runtime_ready(
                self, lambda: SimMainWindow.refresh_sim_camera_devices(self, show_dialog_on_error=show_dialog_on_error)
            ):
                return
            try:
                devices = self.sim_acquisition_controller.refresh_available_camera_devices()
            except Exception as e:
                devices = []
                print(f"SIM camera enumeration failed: {str(e)}")
                if show_dialog_on_error:
                    qw.QMessageBox.warning(self, "SIM Camera", str(e))
        SimMainWindow._apply_sim_camera_device_list(self, devices)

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
        SimMainWindow.refresh_sim_camera_bit_depth_choices(self, supported_bit_depths)
        self.update_sim_camera_action_buttons()

    def on_sim_camera_setting_changed(self):
        blocked = (getattr(self, "_loading_configure_settings", False)
                or getattr(self, "_cam_connect_thread", None) is not None
                or getattr(self, "_sim_camera_disconnecting", False)
                or getattr(self, "_sim_stage_position_closing", False)
                or SimMainWindow._manual_capture_owns_hardware(self))
        # 必须在 sync 之前先记旧波长：sync 后只能读到新值，无法区分"仅改 ROI/曝光"与"换波长"。
        cfg = getattr(self, "sim_app_config", None)
        old_wavelength = int(getattr(cfg, "selected_laser_nm", 488)) if cfg is not None else 488
        if SimMainWindow._defer_illuminated_wavelength_change(self, old_wavelength, blocked=blocked) or blocked:
            return
        self.sync_sim_camera_config_from_ui(save_to_disk=False)
        SimMainWindow._sync_slm_laser(self)
        SimMainWindow._sync_aotf_live_controls(self)
        refresh_save_preview = getattr(self, "_refresh_sim_save_path_preview", None)
        if callable(refresh_save_preview):
            refresh_save_preview()
        new_wavelength = int(getattr(cfg, "selected_laser_nm", old_wavelength)) if cfg is not None else old_wavelength
        wavelength_changed = new_wavelength != old_wavelength

        if wavelength_changed:
            post_sim9_pattern.cancel(self)
            # 旧光源已关闭，按新波长过滤图案。选择正式 RO 不会点灯。
            refresh_dropdown = getattr(self, "refresh_immediate_ro_dropdown", None)
            if callable(refresh_dropdown):
                refresh_dropdown()
            # DAQ Test 下拉跟随采集波长（仅切波长时强制；须在 sim_camera_connected 早退前执行）。
            self._select_daq_test_target_for_wavelength()

        # immediate-live 期间仅改 ROI/曝光：保住 immediate RO，绝不重选正式 RO（否则画面又黑）。
        immediate_live = bool(getattr(self, "sim_immediate_live_active", False)) and not wavelength_changed

        if getattr(self, "sim_slm_connected", False) and not immediate_live:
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
            if SimMainWindow._aotf_config(self) is not None:
                # Never carry manual arming across preview generations.
                self.restart_sim_preview_with_current_settings()
                return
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
            SimMainWindow.apply_connected_sim_camera_config(self)
        except Exception as e:
            print(f"SIM camera config refresh failed: {str(e)}")
            qw.QMessageBox.warning(self, "SIM Camera", str(e))

    def on_sim_camera_size_activated(self, *_):
        presets = SimMainWindow.current_sim_camera_size_presets(self)
        sensor_size = SimMainWindow.current_sim_camera_sensor_size(self)
        step_px = SimMainWindow.current_sim_camera_roi_step_px(self)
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
        SimMainWindow._clear_sim_preview_display(self)
        window = getattr(self, "sim_preview_window", None)
        if window is not None:
            window.hide()

    def _set_aotf_preview_ready(self, ready):
        if SimMainWindow._aotf_config(self) is None:
            return
        controller = getattr(self, "sim_acquisition_controller", None)
        notify = getattr(controller, "set_aotf_preview_ready", None)
        if callable(notify):
            notify(bool(ready))

    def _cancel_sim_live_request(self):
        SimMainWindow._set_aotf_preview_ready(self, False)
        self._sim_preview_request_generation = getattr(self, "_sim_preview_request_generation", 0) + 1
        self.sim_preview_requested = False
        self.sim_preview_restart_requested = False
        self.sim_resume_preview_after_acquisition = False
        self._daq_test_resume_preview = False
        timer = getattr(self, "sim_preview_restart_timer", None)
        if timer is not None:
            timer.stop()

    def _on_sim_live_view_closed(self):
        if SimMainWindow._aotf_panel_owns_laser(self) and not self.sim_camera_connected:
            if not SimMainWindow._dismiss_aotf_panel_output(self):
                SimMainWindow._stop_panel_laser(self)
            return
        # Disconnected v25 Settings has no illumination owner.
        if self.sim_camera_connected and getattr(self, "_cam_connect_thread", None) is None:
            self._abort_sim_live_view(closing_panel=True)

    def _abort_sim_live_view(self, *, closing_panel=False):
        if not closing_panel:
            post_sim9_pattern.cancel(self)  # Explicit Abort takes precedence over a late TIFF ACK.
        batch = getattr(self, "_sim9_batch", None)
        if batch is not None:
            batch.resume_preview = False
        SimMainWindow._cancel_sim_live_request(self)
        if (getattr(self, "sim_acquisition_in_progress", False)
                or getattr(self, "_sim_camera_disconnecting", False)
                or getattr(self, "_zscan_move_in_progress", False)
                or getattr(self, "_daq_test_thread", None) is not None
                or SimMainWindow._widefield_owns_hardware(self)):
            # The active task owns the hardware. Only withdraw its Live resume request.
            SimMainWindow._clear_sim_preview_display(self)
            self.update_sim_camera_action_buttons()
            return
        if closing_panel and SimMainWindow._dismiss_aotf_panel_output(self):
            # _cancel_sim_live_request already advanced the generation. Mark
            # only this intentional stop, never a later preview failure.
            self._aotf_panel_stop_generation = self._sim_preview_request_generation
            self.stop_sim_preview(wait=False, clear_restart=True, clear_display=True,
                                  stop_immediate_live=False, invalidate_request=False)
            return
        active_or_pending = getattr(self, "_immediate_live_active_or_pending", None)
        if not SimMainWindow._sim_alignment_engaged(self) and callable(active_or_pending):
            # A serial hardware command can finish after the preview has stopped.
            # Keep the off request until that command frees the DAQ path.
            self._sim_live_stop_pending = not SimMainWindow._slm_stop_failed(self) and active_or_pending()
        self.stop_sim_preview(wait=False, clear_restart=True, clear_display=True)

    def start_sim_preview(self):
        """启动/调度 live 预览；返回 True 表示已发起或已调度，False 表示未发起（如静默失败）。

        immediate-live 两阶段据此判断"是否真正发起"（不要用 sim_preview_active——它早于
        真正 preview_started 即被置位）；激光只在收到 preview_started 后才点亮。
        """
        if getattr(self, "_sim9_batch", None) is not None:
            return False
        if (not getattr(self, "sim_preview_active", False)
                and SimMainWindow._aotf_panel_owns_laser(self)
                and not SimMainWindow._stop_panel_laser(self)):
            return False
        if (
            self.sim_acquisition_in_progress
            or getattr(self, "_sim_stage_position_closing", False)
            or getattr(self, "_sim_camera_disconnecting", False)
            or getattr(self, "_sim_live_stop_pending", False)
            or getattr(self, "_sim_preview_pattern_stop_failed", False)
            or getattr(self, "_cam_connect_thread", None) is not None
            or SimMainWindow._single_capture_camera_unavailable(self)
            or getattr(self, "_zscan_move_in_progress", False)
            or getattr(self, "_daq_test_thread", None) is not None
            or getattr(self, "_sim_formal_close_pending", False)
            or SimMainWindow._widefield_owns_hardware(self)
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
        SimMainWindow._set_sim_live_status(self, "Waiting for first frame…")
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
        SimMainWindow._set_aotf_preview_ready(self, False)
        self.sim_preview_started_confirmed = False
        self.sync_sim_camera_config_from_ui(save_to_disk=False)
        if not SimMainWindow._sim_runtime_ready(self, _retry_start):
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
            SimMainWindow._set_sim_live_status(self, "Preview could not start")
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
            SimMainWindow._async_sim_hardware_available(self)
            and backend is not None
            and not bool(getattr(backend, "simulation_mode", True))
        ):
            if not self._start_sim_camera_config_apply(
                preview_camera_config,
                _start_preview_after_config,
                _preview_config_error,
            ):
                self.sim_preview_requested = False
                SimMainWindow._set_sim_live_status(self, "Camera is busy")
                return False
            self.update_sim_camera_action_buttons()
            return True
        try:
            SimMainWindow.apply_connected_sim_camera_config(self, camera_config=preview_camera_config)
        except Exception as e:
            _preview_config_error(str(e))
            return False
        _start_preview_after_config(preview_camera_config)
        return self.sim_preview_active

    def stop_sim_preview(
        self, wait=True, clear_restart=True, clear_display=False, stop_immediate_live=True,
        *, invalidate_request=True,
    ):
        SimMainWindow._set_aotf_preview_ready(self, False)
        if invalidate_request:
            self._sim_preview_request_generation = getattr(self, "_sim_preview_request_generation", 0) + 1
        # AOTF clears the manual arm even on an ROI/exposure restart. v25 keeps
        # its existing planned-restart carve-out.
        if stop_immediate_live and not SimMainWindow._slm_stop_failed(self):
            active_or_pending = getattr(self, "_immediate_live_active_or_pending", None)
            stop_immediate = getattr(self, "stop_immediate_live_mode", None)
            if callable(active_or_pending) and callable(stop_immediate) and active_or_pending():
                if SimMainWindow._aotf_config(self) is not None:
                    self._sim_live_stop_pending = True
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
        SimMainWindow._set_sim_live_status(self, "Preview stopped" if clear_display else "Preview paused")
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
        live_requested = bool(getattr(self, "sim_preview_requested", False))
        if getattr(self, "_sim_stage_position_closing", False) and not (
            live_requested or self.sim_preview_active or self.sim_preview_stop_in_progress
        ):
            # 关窗开始后不再开始 Live，也不再把已隐藏的 Live 窗口弹出来；停止 Live 照常。
            return
        if not self.sim_camera_connected:
            if self.ui.btn_sCMOS_live.isEnabled():
                SimMainWindow._set_sim_live_status(self, "Camera disconnected")
                self._show_sim_live_view()
                window = self.sim_preview_window
                if window.isMinimized():
                    window.showNormal()
                window.raise_()
                window.activateWindow()
            return
        if live_requested or self.sim_preview_active or self.sim_preview_stop_in_progress:
            SimMainWindow._abort_sim_live_view(self)
        else:
            self.start_sim_preview()

    def restart_sim_preview_with_current_settings(self):
        if not self.sim_camera_connected or self.sim_acquisition_in_progress or SimMainWindow._single_capture_camera_unavailable(self):
            return
        live_requested = bool(getattr(self, "sim_preview_requested", False) or self.sim_preview_active)
        if not live_requested:
            return
        if not self.sim_preview_active and not self.sim_preview_stop_in_progress:
            return
        self.sim_preview_restart_requested = True
        if self.sim_preview_stop_in_progress:
            return
        if SimMainWindow._aotf_config(self) is not None:
            stopped = self.stop_sim_preview(wait=False, clear_restart=False)
            if stopped:
                self.sim_preview_restart_requested = False
                SimMainWindow._restart_aotf_preview_after_dark(
                    self, self._sim_preview_request_generation
                )
            return
        self.sim_preview_stop_in_progress = True
        self.sim_preview_active = False
        preview_poll_timer = getattr(self, "sim_preview_poll_timer", None)
        if preview_poll_timer is not None:
            preview_poll_timer.stop()
        self.sim_last_preview_sequence = -1
        SimMainWindow._set_sim_live_status(self, "Restarting preview…")
        self.update_sim_camera_action_buttons()
        if self.sim_preview_controller is not None:
            self.sim_preview_controller.stop(wait=False)

    def _restart_aotf_preview_after_dark(self, generation):
        if (
            generation != getattr(self, "_sim_preview_request_generation", None)
            or not getattr(self, "sim_preview_requested", False)
            or not getattr(self, "sim_camera_connected", False)
            or getattr(self, "_sim_camera_disconnecting", False)
            or getattr(self, "_sim_stage_position_closing", False)
            or getattr(self, "sim_acquisition_in_progress", False)
            or SimMainWindow._slm_stop_failed(self)
        ):
            return
        if (getattr(self, "_sim_live_stop_pending", False)
                or getattr(self, "_sim_hardware_command_thread", None) is not None):
            QTimer.singleShot(50, lambda: SimMainWindow._restart_aotf_preview_after_dark(self, generation))
            return
        self.start_sim_preview()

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
            SimMainWindow._set_aotf_preview_ready(
                self, not getattr(self, "_sim_camera_disconnecting", False)
            )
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
            SimMainWindow._set_sim_live_status(self, "Live")
            self.update_sim_camera_action_buttons()
            SimMainWindow._complete_immediate_preview_pending(self)
            SimMainWindow._update_single_capture_button(self)
            return
        if status == "preview_stopped":
            panel_stop = getattr(self, "_aotf_panel_stop_generation", None)
            self._aotf_panel_stop_generation = None
            SimMainWindow._set_aotf_preview_ready(self, False)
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
                SimMainWindow._set_sim_live_status(self, "Preview paused")
            self.update_sim_camera_action_buttons()
            if getattr(self, "_widefield_preparing", None) == "preview":
                SimMainWindow._launch_widefield_worker(self)
                return
            # error 与 stopped 可能先后送达。若前一条关光命令已经失败，等操作者重试。
            if SimMainWindow._slm_stop_failed(self):
                return
            planned = bool(getattr(self, "sim_preview_planned_restart", False))
            stop_immediate = getattr(self, "stop_immediate_live_mode", None)
            active_or_pending = getattr(self, "_immediate_live_active_or_pending", None)
            if pending_restart and self.sim_camera_connected and not self.sim_acquisition_in_progress:
                if SimMainWindow._aotf_config(self) is not None:
                    SimMainWindow._restart_aotf_preview_after_dark(self, self._sim_preview_request_generation)
                    return
                restarted = self.start_sim_preview()
                # planned restart 但 restart 没真正发起（静默失败）→ 立即关激光（[P1] 看门狗即时分支）。
                if planned and not restarted and callable(stop_immediate):
                    stop_immediate()
                return
            if (not live_requested and panel_stop is not None
                    and panel_stop == self._sim_preview_request_generation
                    and SimMainWindow._dismiss_aotf_panel_output(self)):
                return
            # 非预期停止（无重启）：若处于 immediate-live 且非 planned restart，关激光复位下拉。
            if (
                not planned
                and callable(active_or_pending)
                and callable(stop_immediate)
                and active_or_pending()
            ):
                if SimMainWindow._aotf_config(self) is not None:
                    self._sim_live_stop_pending = True
                stop_immediate()

    def slot_handle_sim_preview_error(self, message):
        if getattr(self, "_widefield_preparing", None) is not None:
            self.sim_resume_preview_after_acquisition = False
            SimMainWindow._finish_widefield_ui(self)
        self.sim_preview_requested = False
        self.sim_preview_restart_requested = False
        self.stop_sim_preview(wait=False)
        print(f"SIM preview error: {message}")
        SimMainWindow._set_sim_live_status(self, "Preview error")
        if not getattr(self, "_sim_stage_position_closing", False):
            qw.QMessageBox.warning(self, "SIM Preview Error", message.splitlines()[0])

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
            sensor_size = SimMainWindow.current_sim_camera_sensor_size(self)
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
                sensor_size=SimMainWindow.current_sim_camera_sensor_size(self),
                step_px=SimMainWindow.current_sim_camera_roi_step_px(self),
                presets=SimMainWindow.current_sim_camera_size_presets(self),
            )

        ui = getattr(self, "ui", None)
        if ui is not None and hasattr(ui, "cmb_sCMOS_imageSize"):
            SimMainWindow.refresh_sim_camera_size_choices(
                self,
                selected_size=(camera.roi_width, camera.roi_height),
            )
        sync_roi_controls = getattr(self, "sync_sim_camera_roi_position_controls", None)
        if callable(sync_roi_controls):
            sync_roi_controls()
        elif ui is not None and hasattr(ui, "spb_sCMOS_ROI_X") and hasattr(ui, "spb_sCMOS_ROI_Y"):
            SimMainWindow.sync_sim_camera_roi_position_controls(self)

        if save_to_disk:
            SimMainWindow._submit_sim_config_snapshot(self)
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
            SimMainWindow.apply_sim_camera_runtime_capabilities(self, payload, save_to_disk=False)
        supported_bit_depths = payload.get("supported_bit_depths")
        if supported_bit_depths:
            SimMainWindow.refresh_sim_camera_bit_depth_choices(self, supported_bit_depths)
        else:
            self.refresh_sim_settings_summary()

    def apply_connected_sim_camera_config(self, camera_config=None):
        if (getattr(self, "_sim_stage_position_closing", False)
                or SimMainWindow._manual_capture_owns_hardware(self)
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
            SimMainWindow._async_sim_hardware_available(self)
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
        SimMainWindow.update_sim_runtime_timing_from_payload(self, payload)
        return dict(result)

    def _start_sim_camera_config_apply(self, camera_config, on_finished=None, on_error=None):
        if (getattr(self, "_sim_stage_position_closing", False)
                or SimMainWindow._manual_capture_owns_hardware(self)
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
        SimMainWindow._update_widefield_button(self)

        def _success(payload):
            SimMainWindow.update_sim_runtime_timing_from_payload(self, payload)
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
                lambda thread=thread: SimMainWindow._poll_sim_camera_apply_thread_finished(self, thread),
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
                lambda thread=thread: SimMainWindow._poll_sim_camera_apply_thread_finished(self, thread),
            )
            return
        SimMainWindow._on_sim_camera_apply_finished(self, thread)

    def _on_sim_camera_apply_finished(self, thread):
        if getattr(self, "_sim_camera_apply_thread", None) is not thread:
            return
        self._sim_camera_apply_thread = None
        self._sim_camera_apply_worker = None
        self._sim_camera_apply_bridge = None
        thread.deleteLater()
        self.update_sim_camera_action_buttons()
        SimMainWindow._update_widefield_button(self)
        SimMainWindow._complete_immediate_preview_pending(self)
        SimMainWindow._update_single_capture_button(self)

    def _continue_aotf_camera_disconnect_after_dark(self):
        if not getattr(self, "_sim_aotf_camera_disconnect_pending", False):
            return
        if (getattr(self, "_sim_stage_position_closing", False)
                or not self.sim_camera_connected or SimMainWindow._slm_stop_failed(self)):
            self._sim_aotf_camera_disconnect_pending = False
            self.update_sim_camera_action_buttons()
            return
        if (self.sim_preview_stop_in_progress
                or getattr(self, "_sim_hardware_command_thread", None) is not None):
            QTimer.singleShot(50, lambda: SimMainWindow._continue_aotf_camera_disconnect_after_dark(self))
            return
        if self._immediate_live_active_or_pending():
            self.stop_immediate_live_mode()
            if getattr(self, "_sim_hardware_command_thread", None) is not None:
                QTimer.singleShot(50, lambda: SimMainWindow._continue_aotf_camera_disconnect_after_dark(self))
                return
            if self._immediate_live_active_or_pending():
                self._sim_aotf_camera_disconnect_pending = False
                self.update_sim_camera_action_buttons()
                return
        self._sim_aotf_camera_disconnect_pending = False
        SimMainWindow.btn_sCMOS_connection_function(self)

    def btn_sCMOS_connection_function(self):
        if (getattr(self, "_sim_stage_position_closing", False) or SimMainWindow._widefield_owns_hardware(self)
                or getattr(self, "_sim_aotf_camera_disconnect_pending", False)
                or getattr(self, "_sim_camera_disconnecting", False)
                or SimMainWindow._single_capture_camera_busy(self)
                or SimMainWindow._block_during_sim_alignment(self)):
            return
        if (getattr(self, "_zscan_move_in_progress", False)
                or getattr(self, "_cam_connect_thread", None) is not None
                or getattr(self, "_sim_camera_apply_thread", None) is not None):
            return
        if not SimMainWindow._sim_runtime_ready(self, lambda: SimMainWindow.btn_sCMOS_connection_function(self)):
            return
        if self.sim_camera_connected:
            post_sim9_pattern.cancel(self)
            SimMainWindow._cancel_sim_live_request(self)
            active_or_pending = getattr(self, "_immediate_live_active_or_pending", None)
            if (SimMainWindow._aotf_config(self) is not None
                    and not SimMainWindow._slm_stop_failed(self)
                    and (self.sim_preview_active or self.sim_preview_stop_in_progress
                         or (callable(active_or_pending) and active_or_pending()))):
                self._sim_aotf_camera_disconnect_pending = True
                self.stop_sim_preview(wait=False, clear_display=True)
                SimMainWindow._continue_aotf_camera_disconnect_after_dark(self)
                return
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
                SimMainWindow._async_sim_hardware_available(self)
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

                submitted = SimMainWindow._start_sim_hardware_command(
                    self,
                    controller.disconnect_camera,
                    lambda _result: SimMainWindow._finish_sim_camera_disconnection(self),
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
            SimMainWindow._finish_sim_camera_disconnection(self)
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
        SimMainWindow._set_sim_live_status(self, "Connecting…")

        def _on_cam_success(runtime_payload):
            self.sim_camera_connected = True
            if getattr(self, "_sim_stage_position_closing", False):
                return
            SimMainWindow.update_sim_runtime_timing_from_payload(self, runtime_payload)
            if {
                "applied_roi",
                "sensor_width",
                "sensor_height",
                "roi_step_px",
                "roi_size_presets",
            }.intersection(runtime_payload):
                SimMainWindow._submit_sim_config_snapshot(self)
            SimMainWindow.refresh_immediate_ro_dropdown(self)
            SimMainWindow.start_sim_stage_position_polling(self)

        def _on_cam_error(msg):
            print(f"SIM camera connection failed: {msg}")
            self.sim_camera_connected = False
            self.sim_preview_requested = False
            self.set_sim_camera_controls_enabled(False)
            SimMainWindow._set_sim_live_status(self, "Camera connection failed")
            if not getattr(self, "_sim_stage_position_closing", False):
                qw.QMessageBox.warning(self, "SIM Camera", msg)

        def _on_cam_finished():
            _cam_thread.quit()
            QTimer.singleShot(
                0,
                lambda thread=_cam_thread: SimMainWindow._poll_cam_connect_thread_finished(self, thread),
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
        SimMainWindow._hide_sim_live_view(self)
        SimMainWindow._clear_single_capture_camera_fault(self)
        SimMainWindow.refresh_immediate_ro_dropdown(self)
        SimMainWindow.refresh_sim_camera_bit_depth_choices(self, [SIM_BIT_DEPTH_DEFAULT])
        self.set_sim_camera_controls_enabled(False)
        self.update_sim_camera_action_buttons()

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
