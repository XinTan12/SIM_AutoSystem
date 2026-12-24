"""SIM 主界面：采集：重建与原图写盘 worker、单帧、宽场、正式 SIM9 采集，以及采集结果的界面处理。

由 ``sim_control.main_window.window.SimMainWindow`` 组合；两套系统（微流控、FLM）共用。
"""

from __future__ import annotations

from sim_control.main_window import post_sim9_pattern

import copy
import html
from PyQt5.QtCore import QMetaObject, QThread, QTimer, Qt, pyqtSlot
from PyQt5.QtGui import QFont, QFontMetrics
import PyQt5.QtWidgets as qw
import time
from pathlib import Path
import numpy as np
from sim_control.config_store import app_config_from_dict, app_config_to_dict
from sim_control.controller import WHITE_TEST_PATTERN
from sim_control.models import DEFAULT_SIM_OBJECTIVE_ID, SimTaskConfig, ZScanConfig, new_task_id
from sim_control.pipeline import RawStackSaveWorker, ReconstructionWorker
from sim_control.preview import SingleCaptureResult
from sim_control.sim9_group_tiff import GroupedSim9Tiff, MAX_SIM9_GROUP_BYTES
from sim_control.main_window.helpers import (
    logger,
    SIM_PREVIEW_EXPOSURE_US,
    SIM_RAW_STACK_DEFAULT_FOLDER,
    classify_sim_z_scan_acquisition,
    _zscan_return_outcome_payload,
    _zscan_return_message,
)


# 方法体里用 ``SimMainWindow.xxx(self, ...)`` 显式调用同一窗口的方法（搬家前写作
# ``MainWindow.xxx(self, ...)``）。类在 window.py 里定义好以后回填这个名字。
SimMainWindow = None


class AcquisitionMixin:
    """采集：重建与原图写盘 worker、单帧、宽场、正式 SIM9 采集，以及采集结果的界面处理。

    方法体从微流控主窗口原样搬来；``SimMainWindow`` 把各个混入类组合成完整的主界面。
    """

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
        if SimMainWindow._sim9_batch_collect(self, batch):
            return
        SimMainWindow._queue_sim_raw_stack_save(self, batch)

    def _queue_sim_raw_stack_save(self, batch):
        task_id = str(getattr(batch, "task_id", "") or "")
        pending_specs = getattr(self, "_sim_raw_pending_save_specs", {})
        path = ""
        if task_id in getattr(self, "sim_raw_stack_save_finished_task_ids", ()):
            return
        save_spec = pending_specs.get(task_id) if hasattr(pending_specs, "get") and task_id else None
        if isinstance(batch, GroupedSim9Tiff) and not save_spec:
            raise RuntimeError("合并 TIFF 缺少已锁定的保存位置和编号。")
        if isinstance(save_spec, dict) and "_reservation" in save_spec:
            if save_spec.get("_writing"):
                return
            save_spec["_writing"] = True
        elif save_spec is not None:
            pending_specs.pop(task_id, None)
        if isinstance(save_spec, dict):
            stack_shape = getattr(getattr(batch, "stack", batch), "shape", ())
            roi_width = int(stack_shape[2]) if len(stack_shape) >= 3 else None
            roi_height = int(stack_shape[1]) if len(stack_shape) >= 3 else None
            metadata = getattr(batch, "metadata", None)
            optics = save_spec.get("sim9_optics")
            if isinstance(metadata, dict) and isinstance(optics, dict):
                metadata["sim9_optics"] = dict(optics)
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
            if isinstance(batch, GroupedSim9Tiff):
                name = Path(filename)
                filename = f"{name.stem}_{batch.shape[0] // 9}x9{name.suffix}"
            path = str(Path(folder) / filename)
        self.signal_request_raw_save.emit(batch, path)

    def shutdown_sim_raw_stack_save_worker(self):
        # A reservation may still belong to the capture worker or queued GUI handoff.
        # Keep the save route connected until a terminal result settles the number.
        specs = self.__dict__.get("_sim_raw_pending_save_specs", {})
        if any("_reservation" in spec for spec in specs.values()):
            return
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
            # 首次在线重建要先加载 PyTorch，可能比关窗重试的时限长；这里重新计时，加载完自动接着关窗。
            SimMainWindow._resume_close_after_hardware(self)

    def _single_capture_camera_busy(self):
        job = getattr(self, "_single_capture_job", None)
        return job is not None and job["phase"] == "capture"

    def _single_capture_camera_unavailable(self):
        return SimMainWindow._single_capture_camera_busy(self) or getattr(self, "_single_capture_camera_fault", False)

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
            and getattr(controller, "aotf_shutdown_pending", False) is not True
            and not SimMainWindow._sim_alignment_engaged(self)
            and not getattr(self, "_sim_live_stop_pending", False)
            and (pending is None or pending["mode"] == "reconfirm")
            and not getattr(controller, "is_busy", False)
            and getattr(self, "_single_capture_job", None) is None
            and not SimMainWindow._sim_runtime_busy(self)
        )

    def _update_single_capture_button(self):
        button = getattr(getattr(self, "ui", None), "btn_single_capture", None)
        if button is None:
            return
        job = getattr(self, "_single_capture_job", None)
        button.setText("采集中" if SimMainWindow._single_capture_camera_busy(self) else "保存中" if job else "采集")
        tooltip = "按 SIM Camera Settings 拍摄一张，并直接保存到 Save Path。"
        last_path = getattr(self, "_single_capture_last_path", "")
        if last_path:
            tooltip += f"\n上次保存：{last_path}"
        button.setToolTip(tooltip)
        button.setEnabled(SimMainWindow._can_start_single_capture(self))

    def _reject_when_daq_unsynced(self, *, manual: bool, what: str) -> bool:
        """会按 controller 当前线位出光或输出 TTL 的入口开头调用：DAQ 线位还没同步到 controller 时返回 True。

        已按“SIM 硬件忙”的方式提示：打印一行；手动操作另在状态标签上写原因。入口要放在第一次动硬件
        （关光、停预览）和界面状态之前，返回 True 就直接返回（方案第二步第 6 项“DAQ 未同步”）。
        """
        reason = SimMainWindow._daq_output_block_reason(self)
        if not reason and SimMainWindow._aotf_config(self) is not None:
            controller = getattr(self, "sim_acquisition_controller", None)
            if getattr(controller, "aotf_shutdown_pending", False) is True:
                reason = "AOTF 关光未确认，请先重试关光。"
        if not reason:
            return False
        print(f"{what}：{reason}")
        if manual:
            SimMainWindow._report_sim_status(self, reason)
        return True

    def trigger_single_capture(self):
        # 关窗开始后不再开始新任务；放在最前面，先于任何硬件和界面状态的改动。
        if getattr(self, "_sim_stage_position_closing", False):
            return False
        if not SimMainWindow._can_start_single_capture(self):
            return False
        if not SimMainWindow._sim_save_folder_gate(self, manual=True, what="单帧采集已拒绝"):
            return False
        post_sim9_pattern.cancel(self, flm_only=True)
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
            SimMainWindow._set_manual_capture_inputs_enabled(self, False)
            self.update_sim_camera_action_buttons()
            self.sim_preview_controller.request_single_capture(request_id, camera, resume_config=resume_config)
            if resume_config is not None:
                restart_timer.stop()
                self._cancel_immediate_pending()
                self.sim_preview_planned_restart = False
            return True
        except Exception as exc:
            SimMainWindow._release_single_capture_camera(self)
            SimMainWindow._finish_single_capture(self, error=str(exc))
            return False

    def _restore_capture_controls(self) -> bool:
        """按当前状态放开单帧采集和 Load 等硬件结果期间锁住的三组控件，返回这次是否放开。

        三组：相机控件、Z-Scan/正式采集控件、手动采集输入（含 DAQ 线位、设备和 Refresh）。关窗中或相机
        故障时保持禁用。单帧收尾和 Load 结束等待时共用（方案第二步第 6 项第 7 步）；不改单帧任务的状态。
        """
        closing = getattr(self, "_sim_stage_position_closing", False)
        enable = not closing and not getattr(self, "_single_capture_camera_fault", False)
        self.set_sim_camera_controls_enabled(self.sim_camera_connected and enable)
        self._set_zscan_formal_controls_enabled(enable)
        SimMainWindow._set_manual_capture_inputs_enabled(self, enable)
        self.update_sim_camera_action_buttons()
        return enable

    def _release_single_capture_camera(self):
        self._single_capture_job["phase"] = "save"
        SimMainWindow._restore_capture_controls(self)

    def _clear_single_capture_camera_fault(self):
        if getattr(self, "_single_capture_camera_fault", False):
            self._single_capture_camera_fault = False
            enabled = not getattr(self, "_sim_stage_position_closing", False)
            self._set_zscan_formal_controls_enabled(enabled)
            SimMainWindow._set_manual_capture_inputs_enabled(self, enabled)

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
            SimMainWindow._release_single_capture_camera(self)
            SimMainWindow._finish_single_capture(
                self, error=f"请断开并重新连接 SIM 相机。\n{result.error}",
            )
            return
        SimMainWindow._release_single_capture_camera(self)
        if result.cancelled or getattr(self, "_sim_stage_position_closing", False):
            SimMainWindow._finish_single_capture(self)
            return
        if result.frame is None:
            SimMainWindow._finish_single_capture(self, error=result.error or "相机未返回图像。")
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
            SimMainWindow._finish_single_capture(self, error=str(exc))

    @pyqtSlot(str, str)
    def _on_single_frame_saved(self, request_id, path):
        job = getattr(self, "_single_capture_job", None)
        if job is not None and job["id"] == request_id:
            self._single_capture_last_path = path
            SimMainWindow._finish_single_capture(self)

    @pyqtSlot(str, str)
    def _on_single_frame_save_failed(self, request_id, message):
        job = getattr(self, "_single_capture_job", None)
        if job is not None and job["id"] == request_id:
            SimMainWindow._finish_single_capture(self, error=message)

    def _finish_single_capture(self, *, error=None):
        self._single_capture_job = None
        SimMainWindow._update_single_capture_button(self)
        if getattr(self, "_sim_stage_position_closing", False):
            if error:
                logger.warning("Single capture failed during close: %s", error)
            self._close_retry_started_at = None
            self._close_retry_timeout_reported = False
            SimMainWindow._schedule_close_retry(self, delay_ms=0)
        elif error:
            qw.QMessageBox.warning(self, "采集", error)

    def _widefield_cleanup_pending(self):
        controller = getattr(self, "sim_acquisition_controller", None)
        return getattr(controller, "widefield_cleanup_pending", False) is True

    def _widefield_owns_hardware(self):
        return bool(getattr(self, "_widefield_preparing", None) or getattr(self, "_widefield_running", False)
                    or SimMainWindow._widefield_cleanup_pending(self))

    def _manual_capture_owns_hardware(self):
        return (getattr(self, "_sim9_batch", None) is not None
                or SimMainWindow._widefield_owns_hardware(self)
                or SimMainWindow._single_capture_camera_unavailable(self))

    def _set_manual_capture_inputs_enabled(self, enabled):
        for name in ("cmb_sCMOS_laser", "btn_main_daq_test", "btn_sim9_acquire"):
            widget = getattr(self.ui, name, None)
            if widget is not None:
                widget.setEnabled(enabled)
        if getattr(self, "_daq_module_wired", False):
            self._set_main_daq_inputs_enabled(enabled)

    def _update_widefield_button(self):
        SimMainWindow._update_single_capture_button(self)
        button = getattr(getattr(self, "ui", None), "btn_widefield_acquire", None)
        if button is None:
            return
        controller = getattr(self, "sim_acquisition_controller", None)
        cleanup_pending = SimMainWindow._widefield_cleanup_pending(self)
        active = bool(getattr(self, "_widefield_preparing", None) or getattr(self, "_widefield_running", False))
        if cleanup_pending and not active:
            button.setText("重试关光")
            button.setToolTip("重试宽场设备清理。清理确认前暂停预览和硬件任务。")
            button.setEnabled(not getattr(controller, "is_busy", False))
            return
        button.setText("宽场采集中" if active else "宽场采集")
        if getattr(self, "sim_slm_connected", False) and getattr(self, "_sim_slm_needs_daq_reset", False):
            button.setToolTip("请先在 SLM 页点击 Refresh 确认 DAQ 低电平。")
            button.setEnabled(False)
            return
        button.setToolTip("使用全白 Test Pattern 和 SIM Camera Settings 曝光。开启 Z-Scan 时每层拍摄并保存一张。")
        button.setEnabled(bool(
            getattr(self, "sim_camera_connected", False) and getattr(self, "sim_slm_connected", False)
            and not getattr(self, "_sim_stage_position_closing", False)
            and not SimMainWindow._sim_runtime_busy(self) and not getattr(controller, "is_busy", False)
        ))

    def trigger_widefield_acquisition(self):
        if SimMainWindow._widefield_cleanup_pending(self):
            return SimMainWindow._retry_widefield_cleanup(self)
        # 关窗开始后不再开始新任务；“重试关光”是停止类，上面照常可用。
        if getattr(self, "_sim_stage_position_closing", False):
            return False
        if getattr(self, "_sim_slm_needs_daq_reset", False):
            return False
        # DAQ 线位还没同步到 controller：宽场按 controller 的线位出光，拒绝，且不能先发关光请求。
        if SimMainWindow._reject_when_daq_unsynced(self, manual=True, what="宽场采集已拒绝"):
            return False
        if not SimMainWindow._sim_save_folder_gate(self, manual=True, what="宽场采集已拒绝"):
            return False
        if (SimMainWindow._sim_runtime_busy(self)
                or SimMainWindow._block_during_sim_alignment(self)):
            return False
        if not (self.sim_camera_connected and self.sim_slm_connected):
            qw.QMessageBox.information(self, "宽场采集", "请先连接 SIM 相机和 SLM。")
            return False
        self._widefield_preparing = "setup"
        try:
            self.sync_sim_camera_config_from_ui(save_to_disk=False)
            runtime_ready = SimMainWindow._sim_runtime_ready(self) and not SimMainWindow._sim_runtime_busy(self)
        finally:
            self._widefield_preparing = None
        if not runtime_ready or not (self.sim_camera_connected and self.sim_slm_connected):
            return False
        config = self.sim_app_config
        z_config = copy.copy(config.z_scan)
        objective_id = SimMainWindow._current_sim_objective_id(self)
        # 检查通过的这一刻就预留编号：后面等关光和停预览时会处理界面事件，文件夹和编号可能被改。
        # 编号、文件夹和后缀跟着快照走；准备阶段中止或启动失败时这个号空着不用。
        save_spec = self._reserve_next_sim_save_spec(z_scan_config=z_config, objective_id=objective_id)
        self._widefield_config_snapshot = (
            SimTaskConfig(laser_wavelength_nm=config.selected_laser_nm,
                          record_percent=SimMainWindow._snapshot_record_percent(self),
                          camera=copy.copy(config.camera), timing=copy.copy(config.timing)),
            z_config,
            objective_id,
            save_spec,
        )
        self._widefield_preparing = "illumination"
        self.sim_acquisition_in_progress = True
        self.set_sim_camera_controls_enabled(False)
        self._set_zscan_formal_controls_enabled(False)
        SimMainWindow._set_manual_capture_inputs_enabled(self, False)
        self.update_sim_camera_action_buttons()
        self.stop_immediate_live_mode(reset_dropdown=False)
        if getattr(self, "_sim_hardware_command_thread", None) is not None:
            return True
        return SimMainWindow._continue_widefield_after_illumination(self)

    def _continue_widefield_after_illumination(self):
        if self._immediate_live_active_or_pending():
            SimMainWindow._finish_widefield_ui(self)
            qw.QMessageBox.warning(self, "宽场采集", "未能确认找样品照明已关闭。请在 SLM 下拉框选择「无图案」。")
            return False
        post_sim9_pattern.cancel(self, flm_only=True)
        self._select_immediate_ro_none_without_clearing()
        self.sim_resume_preview_after_acquisition = bool(self.sim_preview_requested)
        self.sim_preview_requested = False
        self.sim_preview_restart_requested = False
        self.sim_preview_restart_timer.stop()
        self._widefield_preparing = "preview"
        if not self.stop_sim_preview(wait=False, stop_immediate_live=False):
            return True
        return SimMainWindow._launch_widefield_worker(self)

    def _launch_widefield_worker(self):
        task, z_config, objective_id, save_spec = self._widefield_config_snapshot
        self._widefield_preparing = "dispatch"
        try:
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
            SimMainWindow._finish_widefield_ui(self)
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
        SimMainWindow._update_widefield_button(self)
        return True

    def _finish_widefield_ui(self):
        self._widefield_preparing = None
        self._widefield_config_snapshot = None
        self._widefield_running = False
        self.sim_acquisition_in_progress = False
        pending = SimMainWindow._widefield_cleanup_pending(self)
        closing = getattr(self, "_sim_stage_position_closing", False)
        self.set_sim_camera_controls_enabled(self.sim_camera_connected and not pending and not closing)
        self._set_zscan_formal_controls_enabled(not pending and not closing)
        SimMainWindow._set_manual_capture_inputs_enabled(self, not pending and not closing)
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
        SimMainWindow._finish_widefield_ui(self)
        closing = getattr(self, "_sim_stage_position_closing", False)
        if closing and (not payload.get("cleanup_only") or not payload.get("message")):
            self._close_retry_started_at = None
            self._close_retry_timeout_reported = False
            SimMainWindow._schedule_close_retry(self, delay_ms=0)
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
        if trigger_source == "sim9_button":
            groups = getattr(getattr(self, "ui", None), "spin_sim9_group_count", None)
            if groups is not None:
                if getattr(self, "_sim9_batch", None) is not None:
                    return SimMainWindow._sim9_batch_cancel(self)
                if groups.value() > 1:
                    return SimMainWindow._sim9_batch_begin(self, groups.value())
        return SimMainWindow.trigger_sim_formal_acquisition(
            self,
            trigger_source=trigger_source,
            raw_only=True,
        )

    # 正式 SIM 采集会先停止 live preview，再把当前 UI/config 快照交给后台 controller。
    def _snapshot_record_percent(self):
        aotf = SimMainWindow._aotf_config(self)
        return None if aotf is None else aotf.record_percent.get(self.sim_app_config.selected_laser_nm, 0)

    def trigger_sim_formal_acquisition(
        self, trigger_source="manual", raw_only=False, *, _record_percent=None, _illumination_confirmed=False,
        _sim9_batch_request=None,
    ):
        if not raw_only and getattr(self, "_offline_wiener_thread", None) is not None:
            print("SIM online reconstruction blocked: offline Wiener reconstruction is running.")
            return False
        batch = _sim9_batch_request
        if batch is not None and not SimMainWindow._sim9_batch_valid(self, batch):
            return False
        if batch is None and self.__dict__.get("_sim9_batch") is not None:
            return False
        # 关窗开始后不再开始新任务（手动和单片机触发都一样）；放在最前面，先于任何硬件和界面状态的改动。
        if getattr(self, "_sim_stage_position_closing", False):
            return False
        if SimMainWindow._block_during_sim_alignment(self):
            return False
        pending_pattern = None
        busy = (SimMainWindow._sim_runtime_busy(self, owning_sim9_batch=True)
                if batch is not None else SimMainWindow._sim_runtime_busy(self))
        if busy:
            command = getattr(self, "_sim_hardware_command_dispatch", None)
            if (
                raw_only and not str(trigger_source).startswith("mcu") and not _illumination_confirmed
                and SimMainWindow._aotf_config(self) is not None
                and getattr(command, "title", None) == "immediate-live activation"
            ):
                pending_pattern = command
            else:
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
        # DAQ 线位还没同步到 controller：任务里的 DAQ 线位快照取自 controller 自己的线位，必须拒绝。
        # 与存图编号门槛相邻、都在先关光之前；单片机触发只打印一行，手动触发另在状态标签上写原因。
        if SimMainWindow._reject_when_daq_unsynced(
            self, manual=not str(trigger_source).startswith("mcu"),
            what=f"SIM acquisition blocked ({trigger_source})",
        ):
            return False
        # 保存文件夹还在核对或读不了时不开始存图：放在先关光之前，被拒时硬件和界面状态都不动。
        # 单片机触发也走这里，只打印一行；手动触发另在状态标签上写原因。
        if not SimMainWindow._sim_save_folder_gate(
            self, manual=not str(trigger_source).startswith("mcu"),
            what=f"SIM acquisition blocked ({trigger_source})",
        ):
            return False
        save_location = SimMainWindow._sim_save_location_token(self)
        if _record_percent is None and batch is None:
            _record_percent = SimMainWindow._snapshot_record_percent(self)
        record_nm = self.sim_app_config.selected_laser_nm if _record_percent is not None else None
        confirmed_owner = getattr(self, "sim_acquisition_controller", None)

        def resume_request(*, illumination_confirmed=False):
            if batch is not None:
                if getattr(self, "_sim9_batch", None) is not batch or batch.cancelled:
                    return False
                batch.wait_command = None
                return SimMainWindow._sim9_batch_dispatch(self, batch, illumination_confirmed=illumination_confirmed)
            if _illumination_confirmed and confirmed_owner is not getattr(self, "sim_acquisition_controller", None):
                return False
            # Never apply a percentage captured for one laser to a different
            # laser if rebuilding the backend temporarily parked this trigger.
            if ((record_nm is None or record_nm == self.sim_app_config.selected_laser_nm)
                    and save_location == SimMainWindow._sim_save_location_token(self)):
                return SimMainWindow.trigger_sim_formal_acquisition(
                    self, trigger_source=trigger_source, raw_only=raw_only, _record_percent=_record_percent,
                    _illumination_confirmed=illumination_confirmed,
                )

        def warn_not_dark(error=""):
            detail = str(error or getattr(self, "_sim_slm_stop_error", ""))
            message = "找样品照明尚未确认关闭，SIM9 未启动。请检查 DAQ，并在 SLM 页点击「重试关光」。"
            if detail:
                message += f"\n{detail}"
            if batch is not None:
                batch.error = message
            else:
                qw.QMessageBox.warning(self, "SIM SLM", message)

        # Formal TTL must not share the port with the static Live task. A pending
        # stop isn't a failure: submit only after its specific successful ACK.
        if SimMainWindow._slm_stop_failed(self):
            warn_not_dark()
            return False
        if pending_pattern is not None:
            deferred = SimMainWindow._defer_aotf_sim9_until_pattern_loaded(self, pending_pattern, resume_request)
            if deferred and batch is not None:
                batch.wait_command = pending_pattern
            return deferred
        stop_immediate = getattr(self, "stop_immediate_live_mode", None)
        post_sim9_pattern.cancel(self)  # A newer hardware task supersedes any unfinished GUI default.
        if not _illumination_confirmed and callable(stop_immediate):
            stop_immediate(reset_dropdown=False)
            if SimMainWindow._defer_until_illumination_off(
                self, lambda: resume_request(illumination_confirmed=True), warn_not_dark,
            ):
                if batch is not None:
                    batch.wait_command = getattr(self, "_sim_hardware_command_dispatch", None)
                return True
        active_or_pending = getattr(self, "_immediate_live_active_or_pending", None)
        if SimMainWindow._slm_stop_failed(self) or (callable(active_or_pending) and active_or_pending()):
            warn_not_dark()
            return False
        select_none = getattr(self, "_select_immediate_ro_none_without_clearing", None)
        if callable(select_none):
            select_none()
        if batch is None or batch.config_snapshot is None:
            self.sync_sim_camera_config_from_ui(save_to_disk=False)
        if record_nm is not None and record_nm != self.sim_app_config.selected_laser_nm:
            return False
        if not SimMainWindow._sim_runtime_ready(self, resume_request if batch is None else None):
            return False if batch is not None else None
        if batch is not None and not SimMainWindow._sim9_batch_valid(self, batch):
            return False
        if not getattr(self, "sim_slm_connected", False):
            if batch is not None:
                batch.error = "请先连接 SLM。"
                return False
            qw.QMessageBox.information(
                self,
                "SIM SLM",
                "Please connect the SLM before starting SIM acquisition.",
            )
            return
        try:
            repertoire_profile = self.sim_acquisition_controller.require_slm_repertoire()
        except Exception as exc:
            if batch is not None:
                batch.error = str(exc)
            else:
                qw.QMessageBox.warning(self, "SIM SLM", str(exc))
            return False
        if batch is not None:
            if batch.repertoire_profile is not None and batch.repertoire_profile != repertoire_profile:
                batch.error = "SLM 图案库已改变，已停止连拍。"
                return False
            batch.repertoire_profile = repertoire_profile
        self.sim_preview_restart_timer.stop()
        original_preview_requested = bool(getattr(self, "sim_preview_requested", False))
        original_restart_requested = bool(getattr(self, "sim_preview_restart_requested", False))
        preview_should_resume = bool(
            getattr(self, "sim_preview_requested", self.sim_preview_active or self.sim_preview_restart_requested)
        )
        if batch is not None:
            if batch.config_snapshot is None:
                batch.resume_preview = batch.resume_preview or preview_should_resume
            self.sim_resume_preview_after_acquisition = False
        else:
            self.sim_resume_preview_after_acquisition = preview_should_resume
        self.sim_preview_requested = False
        self.sim_preview_restart_requested = False
        if self.sim_preview_active or self.sim_preview_stop_in_progress:
            if batch is not None:
                if not self.stop_sim_preview(wait=False, stop_immediate_live=False):
                    batch.phase = "preview"
                    deadline = time.monotonic() + 5
                    QTimer.singleShot(25, lambda: SimMainWindow._sim9_batch_wait_preview(self, batch, deadline))
                    return True
            elif not self.stop_sim_preview(wait=True):
                self.sim_resume_preview_after_acquisition = False
                self.sim_preview_requested = original_preview_requested
                self.sim_preview_restart_requested = original_restart_requested
                if batch is not None:
                    batch.error = "实时预览尚未完成停止，请稍后重试。"
                    return False
                qw.QMessageBox.warning(
                    self,
                    "SIM Preview",
                    "SIM preview is still stopping. Please retry after it stops.",
                )
                return
        if batch is not None and not SimMainWindow._sim9_batch_valid(self, batch):
            return False
        self.sim_acquisition_in_progress = True
        self.update_sim_camera_action_buttons()
        self.set_sim_camera_controls_enabled(False)
        set_zscan_controls = getattr(self, "_set_zscan_formal_controls_enabled", None)
        if callable(set_zscan_controls):
            set_zscan_controls(False)
        self.sim_current_task_id = ""
        series_save_spec = None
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
            if batch is not None and batch.config_snapshot is not None:
                app_config_snapshot = copy.deepcopy(batch.config_snapshot)
            else:
                app_config_snapshot = app_config_from_dict(app_config_to_dict(self.sim_app_config))
                if batch is not None:
                    batch.config_snapshot = copy.deepcopy(app_config_snapshot)
            if batch is not None:
                pixels = int(app_config_snapshot.camera.roi_width) * int(app_config_snapshot.camera.roi_height)
                if pixels * 9 * 2 * batch.total > MAX_SIM9_GROUP_BYTES:
                    limit = max(1, MAX_SIM9_GROUP_BYTES // (pixels * 9 * 2))
                    raise ValueError(f"此 ROI 的连拍缓存上限为 {limit} 组（512 MiB）。请减少组数或缩小 ROI。")
            task = SimTaskConfig(
                laser_wavelength_nm=app_config_snapshot.selected_laser_nm,
                record_percent=_record_percent,
                continuous_group_count=batch.total if batch is not None else 1,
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
            series_paths = (None, None)
            reserve_series_spec = getattr(self, "_reserve_next_sim_save_spec", None)
            build_series_paths = getattr(self, "_sim_z_scan_series_output_paths", None)
            if z_scan_mode in {"z_stack", "autofocus"} and callable(reserve_series_spec) and callable(build_series_paths):
                series_save_spec = reserve_series_spec(
                    z_scan_config=app_config_snapshot.z_scan,
                    mask_radius_mm=task.mask_radius_mm,
                    expected_location=save_location,
                    commit_on_publish=bool(raw_only),
                )
                series_paths = build_series_paths(
                    series_save_spec,
                    kind="zstack" if z_scan_mode == "z_stack" else "zfocus",
                    app_config=app_config_snapshot,
                )
            elif raw_only and callable(reserve_series_spec):
                if batch is None or batch.save_spec is None:
                    series_save_spec = reserve_series_spec(
                        z_scan_config=app_config_snapshot.z_scan,
                        expected_location=save_location,
                        commit_on_publish=True,
                    )
                    if batch is not None:
                        batch.save_spec = series_save_spec
            if raw_only:
                optical_snapshot = getattr(self, "_snapshot_sim9_optics", None)
                if series_save_spec is not None and callable(optical_snapshot):
                    optics = optical_snapshot(app_config_snapshot, task)
                    if optics is not None:
                        series_save_spec["sim9_optics"] = optics
                if batch is not None and series_save_spec is not None and batch.save_spec is series_save_spec:
                    self._assign_sim_raw_save_spec_to_task(batch.publication_id, series_save_spec)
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
                optics = series_save_spec.get("sim9_optics") if isinstance(series_save_spec, dict) else None
                optics_kwargs = {"sim9_optics": optics} if isinstance(optics, dict) else {}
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
                    **optics_kwargs,
                )
                self._sim_z_stack_acquisition_pending = {
                    **acquisition_timing,
                    "task_id": self.sim_current_task_id,
                    "requested_output_path": str(series_paths[0]),
                    "finer_export_enabled": (optics or {}).get("finer_export_enabled") is True,
                    "layers": int(app_config_snapshot.z_scan.num_steps) + 1,
                }
            else:
                if z_scan_mode == "autofocus" and series_paths[0] is not None:
                    start_kwargs["focus_output_path"] = series_paths[0]
                    start_kwargs["focus_csv_path"] = series_paths[1]
                    start_kwargs["position_output_directory"] = Path(series_paths[0]).parent
                    start_kwargs["raw_output_path"] = SimMainWindow._sim_raw_output_path_for_spec(
                        self, series_save_spec, app_config_snapshot
                    )
                    if raw_only and series_save_spec is not None:
                        series_save_spec["_raw_recovery_path"] = str(start_kwargs["raw_output_path"])
                self.sim_current_task_id = self.sim_acquisition_controller.start_single_acquisition(
                    task,
                    **start_kwargs,
                )
                if not raw_only and self.sim_current_task_id:
                    self.__dict__.setdefault("_offline_online_tasks", set()).add(str(self.sim_current_task_id))
            if raw_only:
                assign_raw_spec = getattr(self, "_assign_sim_raw_save_spec_to_task", None)
                if batch is None and series_save_spec is not None and callable(assign_raw_spec):
                    assign_raw_spec(self.sim_current_task_id, series_save_spec)
            if batch is not None:
                batch.task_id = str(self.sim_current_task_id)
                batch.phase = "capturing"
            if raw_only and trigger_source == "sim9_button":
                post_sim9_pattern.arm(
                    self, self.sim_current_task_id, batch.publication_id if batch else self.sim_current_task_id,
                    task.laser_wavelength_nm, repertoire_profile,
                )
            print(f"SIM acquisition started from {trigger_source}: {self.sim_current_task_id}")
            return True if batch is not None else None
        except Exception as e:
            SimMainWindow._settle_sim_save_reservation(self, series_save_spec)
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
            if batch is not None:
                batch.error = str(e)
                return False
            qw.QMessageBox.warning(self, "SIM Acquisition Error", str(e))

    def slot_handle_sim_acquisition_status(self, status, payload):
        if status == "sim9_z_stack_daq_cleanup":
            post_sim9_pattern.observe_flm_daq_cleanup(
                self, payload.get("task_id"), payload.get("daq_device"), payload.get("low_confirmed"),
            )
            return
        if status in {"widefield_starting", "widefield_layer_accepted"}:
            SimMainWindow.slot_handle_sim_widefield_status(self, status, payload)
        update_runtime = getattr(self, "update_sim_runtime_status_widgets", None)
        if callable(update_runtime):
            update_runtime(status, payload)
        if status == "slm_repertoire_invalid":
            SimMainWindow._clear_sim_slm_repertoire_widgets(self)
            label = getattr(self.ui, "lbl_SLM_status", None)
            if label is not None:
                label.setToolTip(str(payload.get("message", "")))
            print(f"SIM acquisition status: {status} {payload}")
        elif status in {"slm_repertoire_ready", "slm_disconnected"}:
            SimMainWindow._refresh_sim_repertoire_widgets(self)
            print(f"SIM acquisition status: {status} {payload}")
        elif status == "acquisition_starting":
            self._zscan_last_return_failure_message = ""
            task_id = payload.get("task_id", "")
            if task_id:
                self.sim_current_task_id = task_id
            print(f"SIM acquisition status: {status} {payload}")
        elif status == "camera_config_applied":
            SimMainWindow.update_sim_runtime_timing_from_payload(self, payload)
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
            SimMainWindow._on_zscan_status(self, status, payload)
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
            if status == "z_position_completed_batch_preserved":
                task_id = str(payload.get("task_id", ""))
                spec = getattr(self, "_sim_raw_pending_save_specs", {}).get(task_id) or {}
                requested = spec.get("_raw_recovery_path")
                if requested and requested in {str(path) for path in payload.get("output_paths", ())}:
                    self._clear_sim_raw_pending_save_path(task_id, published=True)
            print(f"SIM acquisition status: {status} {payload}")
        elif status in {"waveform_ready", "waveform_warning"}:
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
        SimMainWindow._update_sim_cached_stage_position(self, best_z_um)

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
        published = (
            total_layers > 0 and completed_layers == total_layers
            and any(Path(path).suffix.lower() in {".tif", ".tiff"}
                    and ".partial-z" not in Path(path).name for path in output_paths)
        )
        SimMainWindow._clear_sim_raw_pending_save_path(self, task_id, published=published)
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

        if status != "complete" or not published:
            post_sim9_pattern.event(self, task_id, "failed")
        if status == "complete":
            if published:
                post_sim9_pattern.event(self, task_id, "stack_published")
            self.sim_acquisition_in_progress = False
            self.update_sim_camera_action_buttons()
            self.set_sim_camera_controls_enabled(self.sim_camera_connected)
            set_zscan_controls = getattr(self, "_set_zscan_formal_controls_enabled", None)
            if callable(set_zscan_controls):
                set_zscan_controls(True)
            pending = dict(getattr(self, "_sim_z_stack_acquisition_pending", {}) or {})
            self._sim_z_stack_acquisition_pending = {}
            if published and pending.get("finer_export_enabled") is True:
                SimMainWindow._submit_finer_import_copy(self, output_paths[0], z_stack=True)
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
            if self.__dict__.get("_sim_stage_position_closing", False):
                return
            qw.QMessageBox.information(
                self,
                "SIM Z-Stack",
                f"Z-stack acquisition completed: {completed_layers}/{total_layers} layers."
                f"{elapsed_text}\nSaved to: {saved_text}{return_line}",
            )
            if self.sim_resume_preview_after_acquisition and self.sim_camera_connected:
                self.sim_resume_preview_after_acquisition = False
                self.start_sim_preview()
        elif status == "cancelled" and output_paths and not self.__dict__.get("_sim_stage_position_closing", False):
            return_text = _zscan_return_message(result)
            return_line = f"\n{return_text}" if return_text else ""
            qw.QMessageBox.information(
                self,
                "SIM Z-Stack Cancelled",
                f"Cancelled after {completed_layers}/{total_layers} layers.\n"
                f"Completed layers were saved to: {output_paths[0]}{return_line}",
            )

    def slot_handle_sim_acquisition_ready(self, payload):
        if SimMainWindow._sim9_batch_stale_signal(self, (payload or {}).get("task_id", ""), capture=True):
            return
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
                batch = self.__dict__.get("_sim9_batch")
                if task_id not in finished_task_ids and (batch is None or batch.task_id != str(task_id)):
                    update_runtime("raw_stack_saving", {"task_id": task_id})
            else:
                update_runtime("reconstruction_starting", {"task_id": task_id})
        print(f"SIM acquisition ready: {task_id}")
        restore_routing = getattr(self, "_restore_sim_post_acquisition_routing_after_raw_only", None)
        if callable(restore_routing):
            restore_routing()
        if SimMainWindow._sim9_batch_event(self, task_id, "ready"):
            return
        cleanup = payload.get("metadata") or {}
        post_sim9_pattern.observe_flm_daq_cleanup(
            self, task_id, cleanup.get("daq_device"), cleanup.get("daq_port_low_confirmed"),
        )
        post_sim9_pattern.event(self, task_id, "ready")
        if self.sim_resume_preview_after_acquisition and self.sim_camera_connected:
            self.sim_resume_preview_after_acquisition = False
            self.start_sim_preview()

    def slot_handle_sim_reconstruction_ready(self, result):
        self.__dict__.get("_offline_online_tasks", set()).discard(str(getattr(result, "task_id", self.sim_current_task_id)))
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
        self.__dict__.get("_offline_online_tasks", set()).discard(str(task_id))
        self.sim_last_reconstruction_result = None
        update_runtime = getattr(self, "update_sim_runtime_status_widgets", None)
        if callable(update_runtime):
            update_runtime("reconstruction_failed", {"task_id": task_id})
        print(f"SIM reconstruction failed: {task_id} {message}")
        message_lines = str(message).splitlines()
        display_message = message_lines[0] if message_lines else "SIM reconstruction failed."
        qw.QMessageBox.warning(self, "SIM Reconstruction Error", display_message)

    def _submit_finer_import_copy(self, path, *, z_stack=False):
        try:
            queue = getattr(self, "_sim_finer_export_queue", None)
            if queue is None:
                from sim_control.finer_export_queue import FinerExportQueue

                queue = FinerExportQueue(self)
                queue.status.connect(self._finer_import_copy_status)
                self.destroyed.connect(queue.close)
                self._sim_finer_export_queue = queue
            queue.submit(path, z_stack=z_stack)
        except Exception as exc:
            SimMainWindow._finer_import_copy_status(self, f"FINER 副本未启动：{exc}；原图已保存。")

    @pyqtSlot(str)
    def _finer_import_copy_status(self, message):
        logger.info("%s", message)
        print(message)
        status_bar = getattr(self, "statusBar", None)
        if callable(status_bar):
            status_bar().showMessage(message, 20000)

    def slot_handle_sim_raw_stack_saved(self, task_id, path):
        task_id = str(task_id)
        path = str(path)
        pending = self.__dict__.get("_sim_raw_pending_save_specs", {}).get(task_id) or {}
        optics = pending.get("sim9_optics") or {}
        self._clear_sim_raw_pending_save_path(task_id, published=True)
        if path and optics.get("finer_export_enabled") is True:
            SimMainWindow._submit_finer_import_copy(self, path)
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
        if SimMainWindow._sim9_batch_event(self, task_id, "saved", path):
            return
        if path:
            post_sim9_pattern.event(self, task_id, "saved")
        if self.__dict__.get("_sim_stage_position_closing", False):
            return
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
                + SimMainWindow._sim_dialog_line_to_html(line, font_size_pt)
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
        post_sim9_pattern.event(self, task_id, "failed")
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
        if SimMainWindow._sim9_batch_event(self, task_id, "save_failed", message):
            return
        message_lines = message.splitlines()
        display_message = message_lines[0] if message_lines else "SIM raw stack save failed."
        if not self.__dict__.get("_sim_stage_position_closing", False):
            qw.QMessageBox.warning(self, "SIM9 Frames Save Error", display_message)

    def slot_handle_sim_acquisition_failed(self, task_id, message):
        self.__dict__.get("_offline_online_tasks", set()).discard(str(task_id))
        post_sim9_pattern.event(self, task_id, "failed")
        if SimMainWindow._sim9_batch_stale_signal(self, task_id, capture=True):
            return
        self.sim_acquisition_in_progress = False
        self._sim_z_stack_acquisition_pending = {}
        batch = self.__dict__.get("_sim9_batch")
        in_batch = batch is not None and batch.task_id == str(task_id)
        writer_inflight = bool(in_batch and self._sim_raw_pending_save_specs.get(str(task_id), {}).get("_writing"))
        if not writer_inflight:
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
        if SimMainWindow._sim9_batch_event(self, task_id, "failed", message, writer_inflight=writer_inflight):
            return
        if self.sim_resume_preview_after_acquisition and self.sim_camera_connected:
            self.sim_resume_preview_after_acquisition = False
            self.start_sim_preview()
        message_lines = str(message).splitlines()
        display_message = message_lines[0] if message_lines else "SIM acquisition failed."
        appended_warning_lines = set()
        for line in message_lines[1:]:
            if (
                line.startswith(("SIM9: ", "AOTF NI ·", "AOTF 关光未确认", "AOTF 故障仍锁定"))
                or line.lstrip().startswith(("Status Code:", "Device Specified:", "Task Name:"))
                or "SLM may still be on z-scan RO" in line
                or "formal SIM running order could not be restored" in line
            ):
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
        if not self.__dict__.get("_sim_stage_position_closing", False):
            qw.QMessageBox.warning(self, "SIM Acquisition Error", display_message)

    def slot_handle_sim_acquisition_cancelled(self, task_id, message):
        self.__dict__.get("_offline_online_tasks", set()).discard(str(task_id))
        post_sim9_pattern.event(self, task_id, "failed")
        if SimMainWindow._sim9_batch_stale_signal(self, task_id, capture=True):
            return
        self.sim_acquisition_in_progress = False
        self._sim_z_stack_acquisition_pending = {}
        batch = self.__dict__.get("_sim9_batch")
        in_batch = batch is not None and batch.task_id == str(task_id)
        writer_inflight = bool(in_batch and self._sim_raw_pending_save_specs.get(str(task_id), {}).get("_writing"))
        if not writer_inflight:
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
        if SimMainWindow._sim9_batch_event(self, task_id, "cancelled", message, writer_inflight=writer_inflight):
            return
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
