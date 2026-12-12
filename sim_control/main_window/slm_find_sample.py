"""SIM 主界面：SLM 与找样品：SLM 设备刷新和连接、Running Order 选择、找样品（板载图案 / 全白测试）出光与关光，以及采集按钮行。

由 ``sim_control.main_window.window.SimMainWindow`` 组合；两套系统（微流控、FLM）共用。
"""

from __future__ import annotations

from PyQt5.QtCore import QObject, QThread, Qt, QTimer
import PyQt5.QtWidgets as qw
from threading import Event

from sim_control.controller import (
    WHITE_TEST_PATTERN,
    NoMatchingFormalRunningOrder,
    immediate_live_wavelength_matches,
)
from sim_control.models import RED_LASER_CHOICES, supported_lasers_for
from sim_control.main_window.helpers import logger, _ConnectWorker, _GuiCallbackBridge


# 方法体里用 ``SimMainWindow.xxx(self, ...)`` 显式调用同一窗口的方法（搬家前写作
# ``MainWindow.xxx(self, ...)``）。类在 window.py 里定义好以后回填这个名字。
SimMainWindow = None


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
            widefield.clicked.connect(lambda: SimMainWindow.trigger_widefield_acquisition(self))
        single_capture = getattr(self.ui, "btn_single_capture", None)
        if single_capture is not None:
            single_capture.clicked.connect(lambda: SimMainWindow.trigger_single_capture(self))

    def _reset_immediate_ro_dropdown(self):
        """清空板载图案，保留全白测试图案并选回「无图案」。"""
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

            def _refresh_repertoire():
                controller.refresh_slm_repertoire()
                return SimMainWindow._read_sim_slm_running_orders(controller, wavelength, exposure_us)

            def _refreshed(result):
                SimMainWindow._apply_sim_slm_repertoire_result(self, result)
                if result.get("formal_ro_warning"):
                    qw.QMessageBox.warning(self, "SIM SLM", result["formal_ro_warning"])

            def _refresh_error(message):
                SimMainWindow._clear_sim_slm_repertoire_widgets(self)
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

    def update_sim_slm_controls(self):
        SimMainWindow._update_widefield_button(self)
        if not hasattr(self.ui, "btn_SLM_connection"):
            return
        has_devices = bool(getattr(self, "sim_available_slms", []))
        busy = SimMainWindow._sim_runtime_busy(self)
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
            can_switch_off = SimMainWindow._single_capture_camera_unavailable(self) and immediate_engaged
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
        SimMainWindow._refresh_sim_repertoire_widgets(self)

    def _clear_sim_slm_repertoire_widgets(self):
        self.sim_app_config.selected_running_order = ""
        self.sim_immediate_ro_items = []
        self._reset_immediate_ro_dropdown()
        SimMainWindow._refresh_sim_repertoire_widgets(self)

    def toggle_sim_slm_connection(self):
        if getattr(self, "_sim_stage_position_closing", False):
            return
        if self.sim_slm_connected and SimMainWindow._sim_alignment_engaged(self):
            self._sim_alignment_disconnect_pending = True
            cancel = getattr(self, "_sim_alignment_cancel", None)
            if cancel is not None:
                cancel.set()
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
                self.sim_slm_connected = False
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
                if controller.is_immediate_live_engaged:
                    message = f"出光状态未知。请重试关光。\n{message}"
                logger.error("SIM SLM disconnect failed: %s", message)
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
            result = SimMainWindow._read_sim_slm_running_orders(controller, wavelength, exposure_us)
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
            if messages:
                qw.QMessageBox.warning(self, "SIM SLM", "\n\n".join(messages))

        def _on_slm_error(msg):
            self.sim_slm_connected = bool(controller.slm_adapter.is_connected())
            SimMainWindow._clear_sim_slm_repertoire_widgets(self)
            try:
                SimMainWindow._submit_sim_config_snapshot(self)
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
        if not getattr(self, "sim_slm_connected", False):
            return None
        # 关窗开始后不再选 Running Order（会派发硬件命令）。
        if getattr(self, "_sim_stage_position_closing", False):
            return None
        if SimMainWindow._sim_runtime_busy(self) or SimMainWindow._sim_alignment_engaged(self):
            return None
        if not SimMainWindow._sim_runtime_ready(self):
            return None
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

            SimMainWindow._start_sim_hardware_command(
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
        if not getattr(self, "sim_slm_connected", False):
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
        """immediate-RO 下拉变更：选 RO → 确保有效预览后开激光；选「(none)」→ 关激光。"""
        if getattr(self, "_zscan_move_in_progress", False):
            return
        combo = getattr(self.ui, "cmb_SLM_immediateRO", None)
        if combo is None:
            return
        ro_index = combo.currentData()
        if ro_index is not None:
            # 选了一个图案（含全白 Test Pattern）就是开始出光，是新动作；选回「无图案」是关光，属于停止类，不拦。
            # 关窗开始后拒绝；DAQ 线位还没同步到 controller 时也拒绝（出光按 controller 的线位）。
            # 拒绝时下拉框回到当前实际状态：已在出光就保持原选择，否则选回「无图案」。
            closing = getattr(self, "_sim_stage_position_closing", False)
            if closing or SimMainWindow._reject_when_daq_unsynced(self, manual=True, what="找样品出光已拒绝"):
                SimMainWindow._revert_immediate_ro_selection(self)
                return False
        if SimMainWindow._sim_alignment_engaged(self) or not self.sim_camera_connected:
            return SimMainWindow._request_sim_alignment(self, ro_index)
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
                qw.QMessageBox.warning(self, "SIM SLM", str(exc))
                return False
        elif not getattr(self, "sim_slm_connected", False):
            SimMainWindow._select_immediate_ro_none_without_clearing(self)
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
            controller.stop_immediate_live()
            if ro_index is not None and not cancel.is_set():
                SimMainWindow._activate_selected_sim_pattern(controller, ro_index, wavelength, cancel_event=cancel)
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
                SimMainWindow._select_immediate_ro_none_without_clearing(self)
            test_pattern_active = ro_index == WHITE_TEST_PATTERN and self._sim_alignment_owned and not self._sim_alignment_fault
            if controller.repertoire_profile is None and not test_pattern_active:
                SimMainWindow._clear_sim_slm_repertoire_widgets(self)
            self.update_sim_slm_controls()
            SimMainWindow._update_immediate_ro_dropdown_tooltip(self)
            if message is not None and not getattr(self, "_sim_stage_position_closing", False):
                if self._sim_alignment_fault:
                    message = f"出光状态未知。请选回「无图案」重试关光。\n{message}"
                qw.QMessageBox.warning(self, "SIM SLM", str(message))

        backend = getattr(self.sim_app_config, "backend", None)
        if SimMainWindow._async_sim_hardware_available(self) and not getattr(backend, "simulation_mode", True):
            return SimMainWindow._start_sim_hardware_command(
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
        if SimMainWindow._sim_runtime_busy(self) or getattr(self, "_sim_preview_pattern_stop_failed", False):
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
            SimMainWindow._select_immediate_ro_none_without_clearing(self)
            if not getattr(self, "_sim_stage_position_closing", False):
                qw.QMessageBox.warning(self, "SIM SLM", str(message))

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
                result = SimMainWindow._activate_selected_sim_pattern(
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

            SimMainWindow._start_sim_hardware_command(
                self,
                _activate,
                _activated,
                _activation_error,
                "immediate-live activation",
            )
            return None
        try:
            SimMainWindow._activate_selected_sim_pattern(controller, ro_index, int(wavelength))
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
                logger.error("Failed to stop SLM illumination; keeping state for retry: %s", message)
                if getattr(controller, "is_immediate_live_engaged", getattr(self, "sim_immediate_live_active", False)):
                    self._sim_preview_pattern_stop_failed = True
                    SimMainWindow._update_immediate_ro_dropdown_tooltip(self)
                if report_failure and not getattr(self, "_sim_stage_position_closing", False):
                    qw.QMessageBox.warning(self, "SIM SLM", f"请重新选择「无图案」重试关闭图案。\n{message}")

            backend = getattr(getattr(self, "sim_app_config", None), "backend", None)
            if (
                SimMainWindow._async_sim_hardware_available(self)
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
                            SimMainWindow._update_immediate_ro_dropdown_tooltip(self)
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
        return bool(controller is not None and getattr(controller, "is_immediate_live_engaged", False))
