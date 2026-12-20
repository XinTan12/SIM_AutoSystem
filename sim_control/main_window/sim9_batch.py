"""Continuous SIM9 one-waveform acquisition transaction for microfluidics."""

from __future__ import annotations

from sim_control.main_window import post_sim9_pattern

import time
from dataclasses import dataclass, field
from typing import Any

from PyQt5.QtCore import QTimer
import PyQt5.QtWidgets as qw

from sim_control.models import new_task_id
from sim_control.sim9_group_tiff import GroupedSim9Tiff, MAX_SIM9_GROUPS, MAX_SIM9_GROUP_BYTES


SimMainWindow = None
_SAVE_FIELDS = ("btn_main_savePath_browse", "edit_main_savePath_prefix", "spb_main_savePath_startNumber")


@dataclass
class _Sim9Batch:
    total: int
    controller: Any
    wavelength_nm: int
    record_percent: float | None
    save_location: tuple | None
    suffix: str
    objective: str
    acquisition: Any = field(default=None, repr=False)
    publication_id: str = field(default_factory=new_task_id)
    save_spec: Any = None
    output_path: str = ""
    image_received: bool = False
    task_id: str = ""
    capture_terminal: str = ""
    phase: str = "starting"
    wait_command: Any = None
    cancelled: bool = False
    error: str = ""
    resume_preview: bool = False
    config_snapshot: Any = None
    repertoire_profile: Any = None
    save_widgets: list = field(default_factory=list, repr=False)

    @property
    def captured_count(self):
        return self.total if self.acquisition is not None else 0


class Sim9BatchMixin:
    def _sim9_batch_controls_changed(self):
        self.update_sim_camera_action_buttons()
        self.set_sim_camera_controls_enabled(self.sim_camera_connected)
        self._set_zscan_formal_controls_enabled(True)
        sync = getattr(self, "_sync_sim9_group_count_enabled", None)
        if callable(sync):
            sync()

    def _sim9_batch_begin(self, count):
        if not 2 <= int(count) <= MAX_SIM9_GROUPS:
            return False
        if (getattr(self, "_sim9_batch", None) is not None
                or getattr(self, "_sim_stage_position_closing", False)):
            return False
        if bool(getattr(self.sim_app_config.z_scan, "enabled", False)):
            qw.QMessageBox.information(self, "SIM9 连续采集", "连拍仅用于普通 SIM9。请关闭 Z-Scan，或将组数设为 1。")
            return False
        if getattr(self, "_sim_raw_pending_save_specs", {}):
            qw.QMessageBox.information(self, "SIM9 连续采集", "上一组 TIFF 还未写完，请稍后再开始连拍。")
            return False
        controller = self.sim_acquisition_controller
        if controller is None or getattr(controller, "is_busy", False):
            return False
        suffix = getattr(self.ui, "edit_main_savePath_prefix", None)
        batch = _Sim9Batch(
            int(count), controller, int(self.sim_app_config.selected_laser_nm),
            SimMainWindow._snapshot_record_percent(self), SimMainWindow._sim_save_location_token(self),
            suffix.text() if suffix is not None else "", SimMainWindow._current_sim_objective_id(self),
        )
        self._sim9_batch = batch
        for name in _SAVE_FIELDS:
            widget = getattr(self.ui, name, None)
            if widget is not None:
                batch.save_widgets.append((widget, widget.isEnabled()))
                widget.setEnabled(False)
        SimMainWindow._sim9_batch_controls_changed(self)
        return SimMainWindow._sim9_batch_dispatch(self, batch)

    def _sim9_batch_valid(self, batch):
        suffix = getattr(self.ui, "edit_main_savePath_prefix", None)
        return (
            getattr(self, "_sim9_batch", None) is batch and not batch.cancelled
            and not getattr(self, "_sim_stage_position_closing", False)
            and batch.controller is self.sim_acquisition_controller
            and batch.wavelength_nm == self.sim_app_config.selected_laser_nm
            and batch.save_location == SimMainWindow._sim_save_location_token(self)
            and not bool(getattr(self.sim_app_config.z_scan, "enabled", False))
            and SimMainWindow._current_sim_objective_id(self) == batch.objective
            and (suffix.text() if suffix is not None else "") == batch.suffix
        )

    def _sim9_batch_dispatch(self, batch, *, illumination_confirmed=False):
        if getattr(self, "_sim9_batch", None) is not batch:
            return False
        try:
            accepted = SimMainWindow.trigger_sim_formal_acquisition(
                self, trigger_source="sim9_button", raw_only=True,
                _record_percent=batch.record_percent, _illumination_confirmed=illumination_confirmed,
                _sim9_batch_request=batch,
            )
        except Exception as exc:
            batch.error = str(exc)
            accepted = False
        if not accepted and not batch.task_id and getattr(self, "_sim9_batch", None) is batch:
            if not batch.error and not batch.cancelled:
                batch.error = "采集条件未就绪，未能启动连续采集。"
            SimMainWindow._sim9_batch_finish(self, batch)
        return bool(accepted)

    def _sim9_batch_wait_preview(self, batch, deadline):
        if self.__dict__.get("_sim9_batch") is not batch or batch.phase != "preview":
            return
        if not self.sim_preview_stop_in_progress and not self.sim_preview_active:
            batch.phase = "starting"
            if batch.cancelled:
                SimMainWindow._sim9_batch_finish(self, batch)
            else:
                # A fresh dispatch must still check that illumination is off.
                SimMainWindow._sim9_batch_dispatch(self, batch)
        elif time.monotonic() < deadline:
            QTimer.singleShot(25, lambda: SimMainWindow._sim9_batch_wait_preview(self, batch, deadline))
        else:
            batch.resume_preview = False
            if not batch.cancelled:
                batch.error = "实时预览尚未停止，未启动连拍。"
            SimMainWindow._sim9_batch_finish(self, batch)

    def _sim9_batch_command_released(self, record):
        batch = getattr(self, "_sim9_batch", None)
        if batch is not None and batch.wait_command is record and record is not None:
            # Callback either transferred its lease to a new command or
            # started a task. If neither happened this handshake cannot resume.
            batch.wait_command = None
            if not batch.cancelled and not batch.error:
                batch.error = "切图或关光未获确认，已停止连拍。"
            SimMainWindow._sim9_batch_finish(self, batch)

    def _sim9_batch_cancel(self, *, closing=False):
        batch = getattr(self, "_sim9_batch", None)
        if batch is None or batch.cancelled or batch.phase == "writing":
            return False
        batch.cancelled = True
        if closing:
            batch.resume_preview = False
        if batch.task_id:
            # Only affect this exact child, not a later task or the final writer.
            if not batch.capture_terminal and not batch.image_received and batch.controller is self.sim_acquisition_controller:
                batch.controller.stop_task(batch.task_id)
        elif batch.wait_command is None and batch.phase != "preview":
            SimMainWindow._sim9_batch_finish(self, batch)
        if getattr(self, "_sim9_batch", None) is batch:
            SimMainWindow._sim9_batch_controls_changed(self)
        return True

    def _sim9_batch_stale_signal(self, task_id, *, capture=False):
        task_id = str(task_id)
        batch = self.__dict__.get("_sim9_batch")
        if batch is not None and batch.task_id == task_id:
            return bool(capture and batch.capture_terminal)
        return task_id in self.__dict__.get("_sim9_last_batch_tasks", {})

    def _sim9_batch_collect(self, acquisition):
        """Accept exactly one complete continuous native stack, before publication."""
        batch = self.__dict__.get("_sim9_batch")
        task_id = str(getattr(acquisition, "task_id", "") or "")
        if batch is None or batch.task_id != task_id:
            return SimMainWindow._sim9_batch_stale_signal(self, task_id)
        if batch.image_received:
            return True
        batch.image_received = True
        if not batch.cancelled:
            stack = acquisition.stack
            if stack.ndim != 3 or stack.shape[0] != 9 * batch.total or stack.dtype.name != "uint16":
                batch.error = "连续采集未返回完整 9×N 帧，未生成 TIFF。"
            elif stack.nbytes > MAX_SIM9_GROUP_BYTES:
                batch.error = "实际 ROI 的图像超过连拍缓存上限，未生成 TIFF。请减少组数或缩小 ROI。"
            else:
                batch.acquisition = acquisition
        SimMainWindow._sim9_batch_maybe_advance(self, batch)
        return True

    def _sim9_batch_event(self, task_id, event, detail="", *, writer_inflight=False):
        """Join the single capture and its cleanup before the TIFF can publish."""
        batch = self.__dict__.get("_sim9_batch")
        task_id = str(task_id)
        if batch is not None and task_id == batch.publication_id:
            if batch.phase == "writing" and event in {"saved", "save_failed"}:
                if event == "saved":
                    batch.output_path = str(detail)
                else:
                    batch.error = str(detail) or "合并 TIFF 保存失败。"
                SimMainWindow._sim9_batch_finish(self, batch)
            return True
        if batch is None or batch.task_id != task_id:
            return SimMainWindow._sim9_batch_stale_signal(self, task_id)
        if event in {"ready", "failed", "cancelled"} and not batch.capture_terminal:
            batch.capture_terminal = event
            if event == "failed":
                batch.error = str(detail) or "SIM9 采集失败。"
            elif event == "cancelled":
                batch.cancelled = True
        SimMainWindow._sim9_batch_maybe_advance(self, batch)
        return True

    def _sim9_batch_maybe_advance(self, batch):
        SimMainWindow._sim9_batch_controls_changed(self)
        if (batch.capture_terminal and (batch.image_received or batch.capture_terminal != "ready")
                and batch.phase != "advancing"):
            batch.phase = "advancing"
            deadline = time.monotonic() + 3
            QTimer.singleShot(0, lambda: SimMainWindow._sim9_batch_advance(self, batch, deadline))

    def _sim9_batch_advance(self, batch, deadline):
        if getattr(self, "_sim9_batch", None) is not batch:
            return
        if (not batch.cancelled and not batch.error and
                getattr(batch.controller, "is_busy", False)):
            if time.monotonic() < deadline:
                QTimer.singleShot(20, lambda: SimMainWindow._sim9_batch_advance(self, batch, deadline))
                return
            batch.error = "连续采集的硬件任务尚未释放，未生成 TIFF。"
        if batch.cancelled or batch.error:
            SimMainWindow._sim9_batch_finish(self, batch)
        elif batch.acquisition is not None:
            if not SimMainWindow._sim9_batch_valid(self, batch):
                batch.error = "保存位置或设备状态已改变，未发布 TIFF。"
                SimMainWindow._sim9_batch_finish(self, batch)
                return
            try:
                combined = GroupedSim9Tiff.from_continuous(batch.publication_id, batch.acquisition, batch.total)
                batch.phase = "writing"
                SimMainWindow._sim9_batch_controls_changed(self)
                SimMainWindow._queue_sim_raw_stack_save(self, combined)
            except Exception as exc:
                batch.error = str(exc) or "无法提交合并 TIFF。"
                SimMainWindow._sim9_batch_finish(self, batch)
        else:
            batch.error = "连续采集结果未返回，未生成 TIFF。"
            SimMainWindow._sim9_batch_finish(self, batch)

    def _sim9_batch_finish(self, batch):
        if getattr(self, "_sim9_batch", None) is not batch:
            return
        self._sim9_batch = None
        if batch.output_path and batch.capture_terminal == "ready" and not (batch.error or batch.cancelled):
            post_sim9_pattern.event(self, batch.task_id, "ready")
            post_sim9_pattern.event(self, batch.publication_id, "saved")
        else:
            post_sim9_pattern.event(self, batch.task_id, "failed")
        # Failure or cancellation releases the single provisional number.
        # A success was already committed by the actual writer callback.
        self._clear_sim_raw_pending_save_path(batch.publication_id)
        recent_count = batch.captured_count
        batch.acquisition = None
        # Retain a bounded newest-first window across consecutive batches,
        # so late controller notifications cannot clear a later task's lease.
        recent = dict(self.__dict__.get("_sim9_last_batch_tasks", {}))
        recent.update(dict.fromkeys(filter(None, (batch.task_id, batch.publication_id))))
        self._sim9_last_batch_tasks = dict.fromkeys(list(recent)[-4096:])
        closing = bool(getattr(self, "_sim_stage_position_closing", False))
        self.sim_resume_preview_after_acquisition = False
        if not closing:
            for widget, enabled in batch.save_widgets:
                widget.setEnabled(enabled)
            SimMainWindow._sim9_batch_controls_changed(self)
        if (batch.resume_preview and not closing and self.sim_camera_connected
                and batch.controller is self.sim_acquisition_controller
                and not getattr(batch.controller, "is_busy", False)
                and batch.capture_terminal != "failed"
                and not SimMainWindow._slm_stop_failed(self)
                and not getattr(self, "sim_preview_active", False)
                and not getattr(self, "sim_preview_requested", False)):
            self.start_sim_preview()
        title = "SIM9 连续采集"
        outcome = "失败" if batch.error else "已取消" if batch.cancelled else "完成"
        if batch.output_path:
            message = f"连拍完成：{batch.total} 组，共 {batch.total * 9} 帧，保存为一份 TIFF。\n{batch.output_path}"
        else:
            message = f"连拍{outcome}：已取得 {recent_count}/{batch.total} 组，未发布合并 TIFF。"
        if batch.error:
            message += f"\n{batch.error}"
        print(message)
        if not closing:
            if batch.error:
                qw.QMessageBox.warning(self, title, message)
            else:
                qw.QMessageBox.information(self, title, message)
