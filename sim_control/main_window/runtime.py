"""SIM 主界面：运行环境：后台设备刷新与硬件命令线程、SIM 运行环境（controller、预览）的创建和忙闲互锁、本机波长选项、运行状态灯和设置摘要。

由 ``sim_control.main_window.window.SimMainWindow`` 组合；两套系统（微流控、FLM）共用。
"""

from __future__ import annotations

import copy
import threading

from PyQt5 import sip
from PyQt5.QtCore import QObject, QThread, Qt, pyqtSlot, QTimer
import PyQt5.QtWidgets as qw
from pathlib import Path
from sim_control.config_store import app_config_from_dict, app_config_to_dict
from sim_control.controller import SimAcquisitionController
from sim_control.gui import create_camera_adapter_for_backend, create_daq_adapter_for_backend
from sim_control.models import supported_lasers_for
from sim_control.preview import SimPreviewController
from sim_control.runtime_diagnostics import command_trace_scope
from sim_control.summary import build_sim_settings_summary
from sim_control.main_window.helpers import (
    apply_real_hardware_preference,
    _ConnectWorker,
    _GuiCallbackBridge,
)


# 硬件命令线程“标为运行却一直没开始执行”的等待时间（毫秒）；到时仍没开始就作废。测试里可以改小。
_SIM_HARDWARE_COMMAND_START_TIMEOUT_MS = 2000
# GUI 通知遗漏时，从派发记录补取结果。不能以等待时长推断硬件已经返回。
_SIM_HARDWARE_COMMAND_RESULT_POLL_MS = 100
# 合成的出错信息前缀：线程没能启动，命令没有执行（硬件没有被碰过）。
SIM_HARDWARE_COMMAND_NOT_STARTED_MESSAGE = "SIM 硬件命令线程没有启动，命令未执行"


def _create_sim_hardware_command_thread(parent):
    """建硬件命令线程；单独成函数，测试用它换成“不启动”的线程替身。"""
    return QThread(parent)


class _SimHardwareDispatch:
    """一次硬件命令派发的记录：worker 有没有开始执行，以及结果有没有被认领。

    状态四种：待定（线程已建，worker 还没开始）、运行（worker 已开始，操作将要或正在执行）、
    已返回（成功或异常）、作废（没能启动）。状态由一把锁保护：worker 线程开始时把待定改成运行，
    界面线程发现线程没起来时把待定改成作废，两者只有一个成立——作废之后 worker 不会再碰硬件，
    已经开始执行的也不会被作废。worker 在发送信号前把操作的真实结果写入记录；
    ``claimed`` 只在界面线程里读写，防止信号、定时补取或模态框嵌套事件循环重复处理结果。
    """

    PENDING = "pending"
    RUNNING = "running"
    RETURNED = "returned"
    VOID = "void"

    def __init__(self, thread, on_error=None, title=""):
        self.thread = thread
        self.on_error = on_error
        self.title = title
        self.trace = None
        self.claimed = False
        self.gui_done = False
        self.succeeded = False
        self.after_dark = None
        self.after_pattern = None
        self.pattern_loaded = False
        self.panel_off_requested = False
        self._result = None
        self._lock = threading.Lock()
        self._state = self.PENDING

    def begin(self) -> bool:
        """worker 线程开始执行时调用：待定 → 运行；已作废则返回 ``False``，不得执行操作。"""
        with self._lock:
            if self._state != self.PENDING:
                return False
            self._state = self.RUNNING
            return True

    def publish_result(self, success, payload):
        with self._lock:
            self._state = self.RETURNED
            self._result = (success, payload)

    def claim_result(self):
        with self._lock:
            if self.claimed or self._result is None:
                return None
            self.claimed = True
            result, self._result = self._result, None
            return result

    def void_if_pending(self) -> bool:
        """界面线程发现线程没起来时调用：待定 → 作废；已经开始执行则返回 ``False``。"""
        with self._lock:
            if self._state == self.PENDING:
                self._state = self.VOID
                return True
            return False

    @property
    def is_pending(self) -> bool:
        with self._lock:
            return self._state == self.PENDING

    @property
    def is_running(self) -> bool:
        with self._lock:
            return self._state == self.RUNNING

    @property
    def is_void(self) -> bool:
        with self._lock:
            return self._state == self.VOID


# 方法体里用 ``SimMainWindow.xxx(self, ...)`` 显式调用同一窗口的方法（搬家前写作
# ``MainWindow.xxx(self, ...)``）。类在 window.py 里定义好以后回填这个名字。
SimMainWindow = None


class RuntimeMixin:
    """运行环境：后台设备刷新与硬件命令线程、SIM 运行环境（controller、预览）的创建和忙闲互锁、本机波长选项、运行状态灯和设置摘要。

    方法体从微流控主窗口原样搬来；``SimMainWindow`` 把各个混入类组合成完整的主界面。
    """

    def refresh_sim_settings_summary(self):
        # 严格读取只查格式和控件收得下的范围，不查业务范围：业务上不合法的值（不在预设表里的 Z-Scan 曝光预设、
        # 负的采样率等）可能让摘要生成抛错。这里不外抛，不能让建窗或 Load 回填因此中断；
        # 摘要框里写明原因，正式采集前 worker 仍会用 ``validate_app_config`` 拒绝这些设置。
        try:
            sim_config = app_config_from_dict(app_config_to_dict(self.sim_app_config))
            runtime_timing = dict(getattr(self, "sim_runtime_timing_snapshot", {}) or {})
            text = build_sim_settings_summary(
                sim_config,
                runtime_timing=runtime_timing,
                z_scan_timing_records=SimMainWindow.get_sim_zscan_timing_records(self),
            )
        except Exception as exc:
            print(f"SIM settings summary failed: {type(exc).__name__}: {exc}")
            text = f"SIM 设置摘要生成失败：{type(exc).__name__}: {exc}。正式采集前会再检查这些设置。"
        self.ui.pte_simSummary.setPlainText(text)

    def _refresh_initial_sim_devices(self):
        self.refresh_sim_camera_devices()
        if getattr(self, "_sim_device_refresh_kind", None) == "camera":
            self._sim_startup_slm_refresh_pending = True
        else:
            self.refresh_sim_slm_devices()

    def _start_sim_device_refresh(self, kind, operation, show_dialog_on_error=False):
        """在共享 controller 上串行执行一次真实设备枚举。"""
        # 关窗开始后不再启动枚举 worker。
        if getattr(self, "_sim_stage_position_closing", False):
            return False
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
                SimMainWindow._apply_sim_camera_device_list(self, devices)
            else:
                SimMainWindow._apply_sim_slm_device_list(self, devices)

        def _error(message):
            print(f"SIM {kind} enumeration failed: {message}")
            if bool(show_dialog_on_error):
                qw.QMessageBox.warning(self, f"SIM {kind.title()}", str(message))
            if kind == "camera":
                SimMainWindow._apply_sim_camera_device_list(self, [])
            else:
                SimMainWindow._apply_sim_slm_device_list(self, [])

        def _on_finished():
            # ``QThread.finished`` 可能在 worker 线程尚未完全退出时触发 Python
            # wrapper 回收；由 GUI 事件循环轮询确认 stopped 后再释放引用。
            thread.quit()
            QTimer.singleShot(
                0,
                lambda thread=thread: SimMainWindow._poll_sim_device_refresh_thread_finished(self, thread),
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
                lambda thread=thread: SimMainWindow._poll_sim_device_refresh_thread_finished(self, thread),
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
        """串行提交一次真实 SIM 硬件命令，GUI 处理完结果后释放槽位，线程单独回收。

        只在命令槽位被占时返回 ``False``，之后不会有任何回调；其余情况都返回 ``True``，并保证之后
        恰好一次完成回调（``on_success(result)`` 或 ``on_error(message)``）和恰好一次线程结束处理。
        线程没能启动（登记引用之后、``thread.start()`` 之前抛错；``start()`` 返回后线程不在运行；
        标为运行却一直没开始执行）时不抛异常，当作“命令立即出错”：引用照旧登记，随后先投递出错回调、
        再投递线程结束处理，调用方沿用各自的出错处理。
        """
        if getattr(self, "_sim_hardware_command_thread", None) is not None:
            return False
        # Reserve a unique slot even when QThread allocation itself fails.
        # The normal failure path then disarms any active Live illumination
        # and delivers exactly one error before another command can run.
        try:
            thread = _create_sim_hardware_command_thread(self)
        except Exception as exc:
            token = object()
            record = _SimHardwareDispatch(token, on_error=on_error, title=title)
            self._sim_hardware_command_thread = token
            self._sim_hardware_command_dispatch = record
            SimMainWindow._fail_sim_hardware_command_launch(self, record, f"创建线程时出错：{exc}")
            return True
        record = _SimHardwareDispatch(thread, on_error=on_error, title=title)

        def _guarded_operation():
            # worker 线程一开始执行就在锁内把待定改成运行；已经作废就不执行操作。
            if not record.begin():
                raise RuntimeError(
                    f"{SIM_HARDWARE_COMMAND_NOT_STARTED_MESSAGE}：线程迟到启动，命令已作废"
                )
            try:
                with command_trace_scope(record.trace):
                    result = operation()
            except Exception as exc:
                record.publish_result(False, str(exc))
                raise
            record.publish_result(True, result)
            return result

        self._sim_hardware_command_thread = thread
        self._sim_hardware_command_dispatch = record
        try:
            worker = _ConnectWorker(_guarded_operation)
            self._sim_hardware_command_worker = worker
            worker.moveToThread(thread)
            SimMainWindow._begin_command_trace(self, record)
            self.update_sim_slm_controls()

            def _consume_result(_payload=None):
                # 所有信号都只负责唤醒 GUI。只认当前派发的真实返回值，线程状态不代表操作结果。
                if getattr(self, "_sim_hardware_command_dispatch", None) is not record:
                    return
                outcome = record.claim_result()
                if outcome is None:
                    return
                success, payload = outcome
                if record.trace is not None:
                    record.trace.update("gui_received", success=success, message=None if success else payload)
                # 即使 worker 的 finished 通知遗漏，也让线程事件循环退出。这里不等它退完。
                thread.quit()
                try:
                    if success:
                        on_success(payload)
                        record.succeeded = True
                        if title == "immediate-live activation":
                            record.pattern_loaded = bool(payload)
                    elif record.on_error is not None:
                        record.on_error(payload)
                except Exception as exc:
                    print(f"SIM {title} completion handling failed: {exc}")
                finally:
                    record.gui_done = True
                    self._on_sim_hardware_command_thread_finished(thread)

            def _check_result():
                if record.claimed or (isinstance(self, QObject) and sip.isdeleted(self)):
                    return
                # A worker that exited without an ACK cannot release illumination.
                # Check native exit first so an ACK that raced the poll still wins.
                needs_ack = title == "immediate-live stop" or (
                    title.startswith("immediate-live ") and SimMainWindow._aotf_config(self) is not None
                )
                if (needs_ack and SimMainWindow._sim_hardware_command_thread_exited(thread)
                        and record.is_running):
                    record.publish_result(False, "照明命令线程未返回结果，须确认关光。")
                _consume_result()
                if not record.claimed and getattr(self, "_sim_hardware_command_dispatch", None) is record:
                    QTimer.singleShot(_SIM_HARDWARE_COMMAND_RESULT_POLL_MS, _check_result)

            bridge_parent = self if isinstance(self, QObject) else None
            bridge = _GuiCallbackBridge(
                on_success=_consume_result,
                on_error=_consume_result,
                on_finished=_consume_result,
                parent=bridge_parent,
            )
            self._sim_hardware_command_bridge = bridge
            worker.signal_success.connect(bridge.slot_success)
            worker.signal_error.connect(bridge.slot_error)
            worker.signal_finished.connect(bridge.slot_finished)
            worker.signal_finished.connect(thread.quit, Qt.DirectConnection)
            thread.finished.connect(worker.deleteLater)
            thread.started.connect(worker.run)
            QTimer.singleShot(_SIM_HARDWARE_COMMAND_RESULT_POLL_MS, _check_result)
            thread.start()
        except Exception as exc:
            SimMainWindow._fail_sim_hardware_command_launch(self, record, f"启动线程时出错：{exc}")
            return True
        if not thread.isRunning():
            # Qt 5 的 Windows 实现建线程失败时只记告警、把线程标成已结束就返回，之后不会有 finished。
            # 已经开始执行或已返回的命令都不会被作废。
            SimMainWindow._fail_sim_hardware_command_launch(self, record, "start() 返回后线程不在运行")
        elif record.is_pending:
            # ResumeThread() 失败时 isRunning() 仍为真，线程一直挂起；2 秒兜底，误判（线程只是调度得慢）
            # 也安全：硬件操作不执行，按命令出错处理。
            QTimer.singleShot(
                int(_SIM_HARDWARE_COMMAND_START_TIMEOUT_MS),
                lambda: SimMainWindow._check_sim_hardware_command_started(self, record),
            )
        return True

    def _check_sim_hardware_command_started(self, record):
        """超时兜底：线程标为运行，到时 worker 仍没开始执行，就作废这次命令。"""
        SimMainWindow._fail_sim_hardware_command_launch(
            self,
            record,
            f"线程已标为运行，但 {_SIM_HARDWARE_COMMAND_START_TIMEOUT_MS / 1000:g} 秒内 worker 没有开始执行",
        )

    def _fail_sim_hardware_command_launch(self, record, reason):
        """作废一次没能启动的派发，并投递“命令立即出错”：先出错回调，再线程结束处理。

        作废的这一刻就认领结果，不等合成回调真正投递：之后线程万一真的跑起来，真实回调到达时被丢弃。
        已经开始执行的（状态不是待定）不处理，返回 ``False``。
        """
        if not record.void_if_pending():
            return False
        record.claimed = True
        # Nothing in a void command can turn off an old Live output. Request
        # independent recovery before waiting for a GUI error callback.
        controller = getattr(self, "sim_acquisition_controller", None)
        if (record.title.startswith("immediate-live ") and SimMainWindow._aotf_config(self) is not None
                and getattr(controller, "live_laser_enabled", False) is True):
            SimMainWindow._invalidate_aotf_power_update(self)
            self._sim_preview_pattern_stop_failed = True
            controller.fail_aotf_live_command()
        message = f"{SIM_HARDWARE_COMMAND_NOT_STARTED_MESSAGE}：{reason}"
        thread = record.thread

        def _window_gone():
            return isinstance(self, QObject) and sip.isdeleted(self)

        def _deliver_finished():
            if _window_gone():
                return
            SimMainWindow._on_sim_hardware_command_thread_finished(self, thread)

        def _deliver_error():
            if _window_gone():
                return
            if record.trace is not None:
                record.trace.update("gui_received", success=False, message=message)
            try:
                if record.on_error is not None:
                    record.on_error(message)
            except Exception as exc:
                print(f"SIM {record.title} launch failure handling failed: {exc}")
            finally:
                record.gui_done = True
                QTimer.singleShot(0, _deliver_finished)

        QTimer.singleShot(0, _deliver_error)
        return True

    def _poll_retained_sim_hardware_command_thread(self, thread):
        """只回收线程对象，不推进命令和界面状态。保留的线程已完成操作或已作废。"""
        retained = getattr(self, "_sim_hardware_command_retained", None)
        if not retained:
            return
        entry = next((item for item in retained if item[0] is thread), None)
        if entry is None:
            return
        if sip.isdeleted(thread):
            retained.remove(entry)
            return
        if not SimMainWindow._sim_hardware_command_thread_exited(thread):
            QTimer.singleShot(
                100,
                lambda thread=thread: SimMainWindow._poll_retained_sim_hardware_command_thread(self, thread),
            )
            return
        retained.remove(entry)
        thread.deleteLater()
        SimMainWindow._delete_sim_hardware_command_bridge(entry[2])

    @staticmethod
    def _sim_hardware_command_thread_exited(thread):
        """原生线程确实没在跑了（从没启动，或已完全退出）：``isRunning()`` 为假，且不阻塞的 ``wait(0)`` 返回真。

        Qt 5.15 在 ``QThread`` 的收尾阶段（``isInFinish``）就让 ``isRunning()`` 返回假，而此时析构线程对象
        会无期限 ``wait()``；收尾中的线程可能还要拿 GIL，界面线程持着 GIL 同步析构就会互等卡死。
        ``wait(0)`` 在收尾阶段返回假，所以析构前一律用它确认。
        """
        return (not thread.isRunning()) and bool(thread.wait(0))

    @staticmethod
    def _delete_sim_hardware_command_bridge(bridge):
        if isinstance(bridge, QObject) and not sip.isdeleted(bridge):
            bridge.deleteLater()

    def _release_sim_hardware_command_thread(self, thread, worker, bridge, record):
        """命令槽位清空后处理线程对象：正常销毁，或者（线程其实还挂着）移进保留列表。

        操作结果可能先于线程退出到达。和作废后才启动的线程一样，未完全退出就移进保留列表。
        前两种没能启动的线程没有运行（``isRunning()`` 为假且 ``wait(0)`` 返回真），同步删除线程对象，并把已移到它名下的 worker 拉回当前线程后删除
        （worker 的 ``deleteLater`` 在没有事件循环的线程里不会执行）。第三种线程标为运行，析构它会让 Qt 中止进程
        （“QThread: Destroyed while thread is still running”）：去掉父对象、交给 C++，窗口销毁和进程
        退出时都不析构；它日后真的跑起来，worker 看到作废就不执行操作，线程结束后再销毁。
        作废后才跑起来的线程退出时，Qt 在收尾阶段就让 ``isRunning()`` 为假、析构却会无期限等它退完：这种
        （``wait(0)`` 拿不到“已退出”）同样走保留列表，由轮询用 ``wait(0)`` 确认退出后再 ``deleteLater``；
        已经移到真跑起来的线程里的 worker 不能从界面线程拉回，交给 C++，随线程收尾自行删除。
        """
        if record is not None and record.is_void and not isinstance(thread, QObject):
            return  # allocation failed: the slot token is not a QThread
        if (
            record is not None and not sip.isdeleted(thread)
            and not SimMainWindow._sim_hardware_command_thread_exited(thread)
        ):
            retained = getattr(self, "_sim_hardware_command_retained", None)
            if retained is None:
                retained = []
                self._sim_hardware_command_retained = retained
            thread.setParent(None)
            sip.transferto(thread, None)
            if isinstance(worker, QObject) and not sip.isdeleted(worker):
                sip.transferto(worker, None)
            retained.append((thread, worker, bridge, record))
            QTimer.singleShot(
                10,
                lambda: SimMainWindow._poll_retained_sim_hardware_command_thread(self, thread),
            )
            return
        if record is not None and record.is_void:
            # 线程从没运行（或作废后才跑完）。worker 已移到这个线程：线程没有事件循环，worker 的
            # deleteLater 不会执行，Python 回收时 PyQt 对“不在当前线程”的对象也只会再排一个 deleteLater，
            # C++ 对象会一直留着。线程没运行，没有任何人再碰它们：先同步删线程（对象就没有线程归属了），
            # 再把 worker 拉回当前线程，直接删。
            if not sip.isdeleted(thread):
                sip.delete(thread)
            if isinstance(worker, QObject) and not sip.isdeleted(worker):
                worker.moveToThread(QThread.currentThread())
                sip.delete(worker)
        else:
            thread.deleteLater()
        SimMainWindow._delete_sim_hardware_command_bridge(bridge)

    def _defer_aotf_record(self, resume):
        if SimMainWindow._aotf_config(self) is None:
            return False
        return SimMainWindow._defer_until_illumination_off(self, resume)

    def _defer_until_illumination_off(self, resume, on_failure=None):
        """A single continuation belongs to the exact stop ACK, in either laser mode."""
        command = getattr(self, "_sim_hardware_command_dispatch", None)
        if (command is None or command.title != "immediate-live stop"
                or command.after_dark is not None or command.gui_done):
            return False
        owner = self.sim_acquisition_controller
        generation = getattr(self, "_sim_preview_request_generation", 0)
        wavelength = self.sim_app_config.selected_laser_nm

        def still_requested():
            return (
                owner is self.sim_acquisition_controller
                and not getattr(self, "_sim_stage_position_closing", False)
                and not getattr(self, "_sim_camera_disconnecting", False)
                and not getattr(self, "_sim_aotf_camera_disconnect_pending", False)
                and not getattr(self, "_sim_alignment_disconnect_pending", False)
                and generation == getattr(self, "_sim_preview_request_generation", 0)
                and wavelength == self.sim_app_config.selected_laser_nm
            )

        def confirmed():
            if (still_requested() and not self._immediate_live_active_or_pending()
                    and not SimMainWindow._slm_stop_failed(self)):
                resume()

        if on_failure is not None:
            original_error = command.on_error

            def failed(message):
                if original_error is not None:
                    original_error(message)
                if still_requested():
                    on_failure(message)

            command.on_error = failed
        command.after_dark = confirmed
        return True

    def _defer_aotf_sim9_until_pattern_loaded(self, command, resume):
        """Keep one SIM9 request on the exact in-flight AOTF pattern command."""
        if (command is None or getattr(self, "_sim_hardware_command_dispatch", None) is not command
                or command.title != "immediate-live activation"
                or command.thread is not getattr(self, "_sim_hardware_command_thread", None)
                or command.gui_done or SimMainWindow._aotf_config(self) is None):
            return False
        if command.after_pattern is not None:
            return True  # Duplicate clicks do not replace the first power or request.
        owner = self.sim_acquisition_controller
        generation = getattr(self, "_sim_preview_request_generation", 0)
        wavelength = self.sim_app_config.selected_laser_nm

        def pattern_loaded():
            if (owner is self.sim_acquisition_controller
                    and not getattr(self, "_sim_stage_position_closing", False)
                    and not getattr(self, "_sim_camera_disconnecting", False)
                    and not getattr(self, "_sim_aotf_camera_disconnect_pending", False)
                    and not getattr(self, "_sim_alignment_disconnect_pending", False)
                    and not getattr(self, "_sim_live_stop_pending", False)
                    and generation == getattr(self, "_sim_preview_request_generation", 0)
                    and wavelength == self.sim_app_config.selected_laser_nm
                    and not SimMainWindow._slm_stop_failed(self)):
                # Pattern completion alone says nothing about laser-off. Resume
                # the regular stop/ACK pipeline, never the confirmed-dark path.
                resume()

        command.after_pattern = pattern_loaded
        return True

    def _on_sim_hardware_command_thread_finished(self, thread):
        if getattr(self, "_sim_hardware_command_thread", None) is not thread:
            return
        worker = getattr(self, "_sim_hardware_command_worker", None)
        bridge = getattr(self, "_sim_hardware_command_bridge", None)
        record = getattr(self, "_sim_hardware_command_dispatch", None)
        if record is not None:
            if record.thread is not thread or not record.gui_done:
                return
            SimMainWindow._end_command_trace(self, record)
        self._sim_hardware_command_thread = None
        self._sim_hardware_command_worker = None
        self._sim_hardware_command_bridge = None
        self._sim_hardware_command_dispatch = None
        preview_cancel = getattr(self, "_sim_preview_activation_cancel", None)
        self._sim_preview_activation_cancel = None
        after_pattern = getattr(record, "after_pattern", None)
        if after_pattern is not None:
            record.after_pattern = None
        SimMainWindow._release_sim_hardware_command_thread(self, thread, worker, bridge, record)
        try:
            deferred_live_stop = getattr(self, "_sim_live_stop_pending", False)
            if deferred_live_stop and not SimMainWindow._slm_stop_failed(self):
                self.stop_immediate_live_mode()
                if self._sim_hardware_command_thread is not None:
                    return
            self.update_sim_camera_action_buttons()
            self.update_sim_slm_controls()
            # 关光失败保留断开意图，但必须由操作者明确重试，不能自动循环发命令。
            if (SimMainWindow._slm_stop_failed(self)
                    and getattr(self, "_widefield_preparing", None) != "illumination"):
                return
            if getattr(self, "_sim_stage_position_closing", False):
                # 即使等待超时，迟到的激活完成也必须触发关光。
                if SimMainWindow._sim_alignment_engaged(self) and not getattr(self, "_sim_alignment_fault", False):
                    SimMainWindow._request_sim_alignment(self, None)
                    return
                SimMainWindow._resume_close_after_hardware(self)
            elif getattr(self, "_sim_alignment_disconnect_pending", False):
                SimMainWindow.toggle_sim_slm_connection(self)
            elif getattr(self, "_sim_pending_laser_nm", None) is not None:
                SimMainWindow._finish_pending_laser_change(self)
            elif getattr(self, "_widefield_preparing", None) == "illumination":
                SimMainWindow._continue_widefield_after_illumination(self)
            elif getattr(record, "succeeded", False) and record.after_dark is not None:
                resume, record.after_dark = record.after_dark, None
                resume()
            elif not deferred_live_stop and preview_cancel is not None and preview_cancel.is_set():
                if not (getattr(record, "panel_off_requested", False)
                        and SimMainWindow._dismiss_aotf_panel_output(self)):
                    self.stop_immediate_live_mode()
            elif (after_pattern is not None and getattr(record, "pattern_loaded", False)
                    and (preview_cancel is None or not preview_cancel.is_set())):
                after_pattern()
        finally:
            # 做完上面这些后续动作（关光重试、待断开的 SLM、宽场续步等）之后，推进补同步（命令槽位已清空）；
            # 同一处也推动进行中的 Load 收尾（C5）。上面任何一个分支提前返回都要走到这里。
            SimMainWindow._advance_pending_daq_resync(self)
            SimMainWindow._sim9_batch_command_released(self, record)

    def btn_sCMOS_refresh_function(self):
        if getattr(self, "_sim_stage_position_closing", False):
            return
        self.refresh_sim_camera_devices(show_dialog_on_error=True)

    def _sim_runtime_busy(self, *, stopping_illumination=False, owning_sim9_batch=False):
        """SIM 硬件 worker 是否正忙——忙时拒绝 Load 配置，避免 UI/config/硬件状态分裂。

        仅重试关光允许相机单帧任务已经结束但相机仍需重连。实际在途的任务始终互斥。
        """
        return bool(
            (not owning_sim9_batch and getattr(self, "_sim9_batch", None) is not None)
            or getattr(self, "sim_acquisition_in_progress", False)
            or SimMainWindow._single_capture_camera_busy(self)
            or (not stopping_illumination and getattr(self, "_single_capture_camera_fault", False))
            or (not stopping_illumination and getattr(self, "_sim_aotf_camera_disconnect_pending", False))
            or SimMainWindow._widefield_cleanup_pending(self)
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
        """Refresh wavelength-dependent controls from the validated machine configuration."""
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
            SimMainWindow._sync_slm_laser(self)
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
        red_label = getattr(self.ui, "lbl_main_daq_laser_red", None)
        if red_label is not None:
            red_label.setText(f"Laser {red}")

    @pyqtSlot()
    def _on_sim_controller_shutdown_finished(self):
        self._sim_controller_close_pending = False
        if getattr(self, "_sim_stage_position_closing", False):
            SimMainWindow._resume_close_after_hardware(self)
        elif getattr(self, "_sim_runtime_rebuild_pending", False):
            QTimer.singleShot(0, self.ensure_sim_runtime)

    @pyqtSlot()
    def _on_sim_preview_shutdown_finished(self):
        if getattr(self, "_sim_stage_position_closing", False):
            SimMainWindow._resume_close_after_hardware(self)
        elif getattr(self, "_sim_runtime_rebuild_pending", False):
            QTimer.singleShot(0, self.ensure_sim_runtime)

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
        return SimMainWindow._shutdown_complete(owner)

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
        if SimMainWindow._sim_alignment_engaged(self):
            return False
        # Cancel motion before draining: the position worker may itself be
        # waiting for the active acquisition session's lifecycle lock.
        if (
            getattr(self, "_sim_stage_position_thread", None) is not None
            or SimMainWindow._single_capture_camera_busy(self)
            or getattr(self, "_cam_connect_thread", None) is not None
            or getattr(self, "_slm_connect_thread", None) is not None
            or getattr(self, "_sim_device_refresh_thread", None) is not None
            or getattr(self, "_sim_camera_apply_thread", None) is not None
            or getattr(self, "_sim_hardware_command_thread", None) is not None
            or getattr(self, "_main_daq_refresh_thread", None) is not None
            or getattr(self, "_daq_test_thread", None) is not None
            or getattr(self, "_zscan_move_thread", None) is not None
            or SimMainWindow._sim_stage_position_busy(self)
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
            SimMainWindow._schedule_sim_runtime_rebuild(self)
            return False
        self._sim_runtime_rebuild_pending = False
        self._sim_stage_position_generation = getattr(self, "_sim_stage_position_generation", 0) + 1
        self._sim_cached_z_um = None
        self._sim_stage_position_retry_at = 0.0
        SimMainWindow._set_sim_stage_position_display(self, "-- um")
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
            SimMainWindow._cancel_sim_live_request(self)
            SimMainWindow._hide_sim_live_view(self)
            if not SimMainWindow._request_owner_shutdown(self.sim_preview_controller):
                self._sim_runtime_rebuild_pending = True
                timer = getattr(self, "sim_stage_position_timer", None)
                if timer is not None:
                    timer.stop()
                QTimer.singleShot(50, self.ensure_sim_runtime)
                return False
            self.sim_preview_controller = None
        if self.sim_acquisition_controller is not None:
            if not SimMainWindow._request_owner_shutdown(self.sim_acquisition_controller):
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
            **({"app_config": self.sim_app_config} if SimMainWindow._aotf_config(self) is not None else {}),
        )
        self.sim_acquisition_controller.z_scan_config = self.sim_app_config.z_scan
        self.sim_acquisition_controller.reconstruction_config = self.sim_app_config.reconstruction
        # 新建（或重建）的 controller 一开始就用配置里的 DAQ 线位，不再停在默认线位上等改下拉框或 Load。
        SimMainWindow._apply_configured_daq_to_new_controller(self, self.sim_acquisition_controller)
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
        if getattr(self, "_main_daq_inventory", None) is not None:
            # Device lists belong to the previous adapter, not merely its device alias.
            self._main_daq_inventory = None
            SimMainWindow._refill_main_daq_controls_from_config(self, mark_unsynced=True)
        if hasattr(self, "sim_stage_position_timer") and not self.sim_stage_position_timer.isActive():
            self.sim_stage_position_timer.start()

    def _apply_configured_daq_to_new_controller(self, controller):
        """把配置 DAQ 段的深拷贝交给刚建好的 controller。

        ``apply_daq_config`` 只做校验、赋值和发一个状态信号，不碰硬件；此时状态信号还没接线。
        校验失败（正式配置已经过严格读取，只会出现在手工构造的配置里）时 controller 停在默认线位：打印一行日志，
        并进入“controller 未同步”（与 Load 收尾补同步失败用同一个标志），会按 controller 线位出光的入口被拦住，
        点 DAQ 的 Refresh 重试。成功则 controller 与配置一致，清掉可能残留的“controller 未同步”。
        """
        try:
            controller.apply_daq_config(copy.deepcopy(self.sim_app_config.daq))
        except Exception as exc:
            print(f"SIM controller DAQ line config rejected, keeping default lines: {exc}")
            SimMainWindow._on_daq_resync_result(self, False, str(exc))
        else:
            self._daq_controller_desynced = False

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
            if SimMainWindow._sim_runtime_ready(self):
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
                SimMainWindow._submit_sim_config_snapshot(self)
        else:
            self.sim_app_config = updated_config
        return camera_devices, slm_devices, daq_devices

    def ensure_sim_preview_controller(self):
        return self.ensure_sim_runtime()

    def set_sim_camera_controls_enabled(self, enabled):
        enabled = bool(enabled and getattr(self, "_sim9_batch", None) is None)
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
