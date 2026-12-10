"""SIM 主界面：DAQ 页：设备和线位下拉、配置同步、诊断测试。

由 ``sim_control.main_window.window.SimMainWindow`` 组合；两套系统（微流控、FLM）共用。
"""

from __future__ import annotations

import copy
from PyQt5.QtCore import QObject, QThread, Qt, pyqtSlot, QTimer
import PyQt5.QtWidgets as qw
import time
from threading import Event
from sim_control.config_store import app_config_from_dict, app_config_to_dict, save_app_config
from sim_control.daq_testing import DaqTestRunner, _PulseTestWorker, build_daq_test_target_items
from sim_control.gui import populate_daq_line_combos, read_daq_config_from_line_combos
from sim_control.models import LASER_ROLE_MAP
from sim_control.main_window.helpers import _ConnectWorker, _GuiCallbackBridge


# 方法体里用 ``SimMainWindow.xxx(self, ...)`` 显式调用同一窗口的方法（搬家前写作
# ``MainWindow.xxx(self, ...)``）。类在 window.py 里定义好以后回填这个名字。
SimMainWindow = None


class DaqMixin:
    """DAQ 页：设备和线位下拉、配置同步、诊断测试。

    方法体从微流控主窗口原样搬来；``SimMainWindow`` 把各个混入类组合成完整的主界面。
    """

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
        if not SimMainWindow._sim_runtime_ready(self):
            return None
        controller = getattr(self, "sim_acquisition_controller", None)
        return getattr(controller, "daq_adapter", None) if controller is not None else None

    def _refresh_main_daq_devices(self):
        """枚举 DAQ 设备并刷新设备下拉，随后刷新线位（点击 Refresh 时调用）。"""
        if SimMainWindow._manual_capture_owns_hardware(self) or SimMainWindow._block_during_sim_alignment(self):
            return
        adapter = self._shared_main_daq_adapter()
        if adapter is None:
            return
        current = self.ui.cmb_main_daq_device.currentText().strip() or str(self.sim_app_config.daq.device_name)
        backend = getattr(self.sim_app_config, "backend", None)
        if (
            SimMainWindow._async_sim_hardware_available(self)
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
        if SimMainWindow._manual_capture_owns_hardware(self):
            return
        if SimMainWindow._sim_alignment_engaged(self):
            self._init_daq_module_from_config()
            SimMainWindow._block_during_sim_alignment(self)
            return
        adapter = self._shared_main_daq_adapter()
        if adapter is None:
            return
        selected_device = self.ui.cmb_main_daq_device.currentText().strip() or str(self.sim_app_config.daq.device_name)
        backend = getattr(self.sim_app_config, "backend", None)
        if (
            SimMainWindow._async_sim_hardware_available(self)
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
        SimMainWindow._update_widefield_button(self)

        def _on_error(message):
            self.ui.lbl_main_daq_status.setText(f"DAQ query failed: {message}")

        def _on_finished():
            thread.quit()
            QTimer.singleShot(
                0,
                lambda thread=thread: SimMainWindow._poll_main_daq_refresh_thread_finished(self, thread),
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
                lambda thread=thread: SimMainWindow._poll_main_daq_refresh_thread_finished(self, thread),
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
        SimMainWindow._update_widefield_button(self)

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
        if getattr(self, "_loading_configure_settings", False) or SimMainWindow._manual_capture_owns_hardware(self):
            return
        if not getattr(self, "_daq_module_wired", False):
            return
        if SimMainWindow._sim_alignment_engaged(self):
            self._init_daq_module_from_config()
            SimMainWindow._block_during_sim_alignment(self)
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
                SimMainWindow._async_sim_hardware_available(self)
                and backend is not None
                and not bool(getattr(backend, "simulation_mode", True))
            ):
                config_snapshot = copy.copy(self.sim_app_config.daq)

                def _daq_applied(_result):
                    self.ui.lbl_main_daq_status.setText("DAQ configuration applied.")

                def _daq_apply_error(message):
                    print(f"SIM apply_daq_config failed: {message}")
                    self.ui.lbl_main_daq_status.setText(f"DAQ configuration failed: {message}")

                SimMainWindow._start_sim_hardware_command(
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
        if SimMainWindow._block_during_sim_alignment(self):
            return
        if SimMainWindow._sim_runtime_busy(self):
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
        if not SimMainWindow._sim_runtime_ready(self, lambda: SimMainWindow.on_main_daq_test_clicked(self)):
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
                SimMainWindow._on_main_daq_test_thread_finished(self, thread)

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
