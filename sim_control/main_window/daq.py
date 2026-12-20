"""SIM 主界面：DAQ 页：设备和线位下拉、配置同步、诊断测试。

由 ``sim_control.main_window.window.SimMainWindow`` 组合；两套系统（微流控、FLM）共用。
"""

from __future__ import annotations

from sim_control.main_window import post_sim9_pattern

import copy
import logging
from PyQt5.QtCore import QObject, QThread, Qt, pyqtSlot, QTimer
import PyQt5.QtWidgets as qw
import time
from threading import Event
from sim_control.adapters import find_best_running_order
from sim_control.config_store import app_config_from_dict, app_config_to_dict
from sim_control.daq_testing import (
    DaqTestRunner, SLM_WRAP_QUALIFICATION_TEST_ID, _PulseTestWorker, build_daq_test_target_items,
)
from sim_control.gui import read_daq_config_from_line_combos
from sim_control.models import LASER_ROLE_MAP
from sim_control.main_window.helpers import _ConnectWorker, _GuiCallbackBridge
from sim_control.main_window.settings import _LoadSession
from sim_control.waveform import parse_line_name, validate_daq_line_config


logger = logging.getLogger(__name__)


DAQ_UNSYNCED_REASON = "DAQ 线位还没有同步到硬件控制，请点 Refresh 重试"
DAQ_CONTROLS_UNSYNCED_TEXT = "DAQ 控件没有同步成功，请点 Refresh 重试"
DAQ_RESYNC_IN_PROGRESS_TEXT = "DAQ 线位正在同步，请稍候。"


# 方法体里用 ``SimMainWindow.xxx(self, ...)`` 显式调用同一窗口的方法（搬家前写作
# ``MainWindow.xxx(self, ...)``）。类在 window.py 里定义好以后回填这个名字。
SimMainWindow = None


class DaqMixin:
    """DAQ 页：设备和线位下拉、配置同步、诊断测试。

    方法体从微流控主窗口原样搬来；``SimMainWindow`` 把各个混入类组合成完整的主界面。
    """

    # ===================== DAQ 同步状态（第二步 C5，方案第 6 项第 6、7 步） =====================
    # 三种状态，由 Load 的收尾和 Refresh 维护：
    #   - “等硬件结果”：Load 的硬件命令还没处理完，DAQ 控件锁住，改值只从配置重填；
    #   - “DAQ 控件未同步”（``_daq_controls_unsynced``）：收尾刷新控件出错，下拉框里可能还留着候选线位；
    #   - “controller 未同步”：补同步（``_daq_resync_pending``）排队中或在途（``_daq_resync_inflight``），或失败
    #     （``_daq_controller_desynced``）；会按 controller 当前线位出光或输出 TTL 的入口都拒绝。新建 controller 时
    #     赋配置线位失败（``runtime.py``）也进入这个状态。
    #     补同步没做完（含命令线程引用还没清空）期间，DAQ 线位和设备下拉框也锁住：补同步冻结的是登记时的配置，
    #     这时改配置，补同步成功后会让 controller 与配置不一致；成功回调还要核对当前配置才解除（见
    #     ``_on_daq_resync_result``）。
    # 退出：Refresh 重试成功；或之后某次 Load 收尾时线位已经一致（见 ``settings.py``）。
    # 状态属性都用 ``getattr`` 取默认值：测试里当 ``self`` 用的假对象没有这些属性。

    def _daq_output_block_reason(self) -> str | None:
        """“DAQ 未同步”时返回拒绝原因，否则返回 None。

        会按 controller 当前线位出光或输出 TTL 的入口（找样品、宽场、正式采集等）开头调用它，
        返回原因就拒绝（方案第二步第 6 项第 7 步“DAQ 未同步”）。状态由 Load 收尾和 Refresh 维护。
        Load 的硬件命令还没处理完时 controller 的线位正在变，也拒绝。
        """
        if SimMainWindow._daq_waiting_for_load(self):
            return "正在加载设置，DAQ 线位还没有确定，请等加载完成"
        if SimMainWindow._daq_controller_unsynced(self):
            return DAQ_UNSYNCED_REASON
        return None

    def _daq_sync_uses_async_command(self) -> bool:
        """DAQ 线位要不要走后台硬件命令（真实后端 + 真实 controller）；否则同步执行。"""
        backend = getattr(getattr(self, "sim_app_config", None), "backend", None)
        return bool(
            SimMainWindow._async_sim_hardware_available(self)
            and backend is not None
            and not bool(getattr(backend, "simulation_mode", True))
        )

    def _daq_waiting_for_load(self) -> bool:
        """Load 处于“等硬件结果”状态。"""
        session = getattr(self, "_load_session", None)
        return bool(isinstance(session, _LoadSession) and session.waiting)

    def _daq_controls_locked(self) -> bool:
        """DAQ 控件现在不接受用户改动：等硬件结果、控件没同步成功，或补同步还没做完。"""
        return bool(
            SimMainWindow._daq_waiting_for_load(self)
            or getattr(self, "_daq_controls_unsynced", False) is True
            or SimMainWindow._daq_resync_in_progress(self)
        )

    def _daq_controller_unsynced(self) -> bool:
        """controller 的线位没有确认和配置一致：补同步排队、在途，或已失败。"""
        return bool(
            isinstance(getattr(self, "_daq_resync_pending", None), dict)
            or getattr(self, "_daq_resync_inflight", False) is True
            or getattr(self, "_daq_controller_desynced", False) is True
        )

    def _daq_resync_in_progress(self) -> bool:
        """补同步还没做完：待办还在、命令在途，或它的命令线程引用还没清空。"""
        if isinstance(getattr(self, "_daq_resync_pending", None), dict):
            return True
        if getattr(self, "_daq_resync_inflight", False) is True:
            return True
        thread = getattr(self, "_daq_resync_thread", None)
        return thread is not None and getattr(self, "_sim_hardware_command_thread", None) is thread

    def _refill_main_daq_controls_from_config(self, *, mark_unsynced: bool) -> bool:
        """在防回环守卫下用配置重填 DAQ 控件；出错返回 False（``mark_unsynced`` 时进“DAQ 控件未同步”）。"""
        if SimMainWindow._daq_resync_in_progress(self):
            # 重填会按“已锁住”把测试按钮禁用；补同步做完时要再放开（``_advance_pending_daq_resync``）。
            self._daq_resync_refilled = True
        previous_loading = bool(getattr(self, "_loading_configure_settings", False))
        self._loading_configure_settings = True
        try:
            self._init_daq_module_from_config()
            return True
        except Exception:
            logger.exception("用配置刷新 DAQ 控件出错")
            if mark_unsynced:
                SimMainWindow._mark_daq_controls_unsynced(self)
            return False
        finally:
            self._loading_configure_settings = previous_loading

    def _mark_daq_controls_unsynced(self) -> None:
        """进入“DAQ 控件未同步”：线位、设备下拉框和 DAQ 测试按钮保持禁用，Refresh 作为重试入口。"""
        self._daq_controls_unsynced = True
        SimMainWindow._apply_daq_unsynced_widget_state(self)

    def _apply_daq_unsynced_widget_state(self) -> None:
        """“DAQ 控件未同步”时把线位、设备下拉框和测试按钮禁用，Refresh 保持可用（等硬件结果时仍锁住）。"""
        if getattr(self, "_daq_controls_unsynced", False) is not True:
            return
        ui = getattr(self, "ui", None)
        if ui is None or not hasattr(ui, "cmb_main_daq_device"):
            return
        for combo in getattr(self, "main_daq_line_combos", {}).values():
            combo.setEnabled(False)
        for name in ("cmb_main_daq_device", "cmb_main_daq_test_target", "btn_main_daq_test"):
            widget = getattr(ui, name, None)
            if widget is not None:
                widget.setEnabled(False)
        refresh = getattr(ui, "btn_main_daq_refresh", None)
        if refresh is not None:
            refresh.setEnabled(not getattr(self, "_sim_stage_position_closing", False)
                               and not SimMainWindow._daq_waiting_for_load(self))
        label = getattr(ui, "lbl_main_daq_status", None)
        if label is not None:
            label.setText(DAQ_CONTROLS_UNSYNCED_TEXT)

    def _say_daq_synced_after_load(self) -> None:
        """Load 收尾清掉了旧的未同步状态：两种状态都没有了，状态标签回到正常说法。"""
        if getattr(self, "_daq_controls_unsynced", False) is True or SimMainWindow._daq_controller_unsynced(self):
            return
        label = getattr(getattr(self, "ui", None), "lbl_main_daq_status", None)
        if label is not None:
            label.setText("DAQ configuration applied.")

    def _register_daq_resync(self, daq) -> None:
        """登记一次补同步（把 ``daq`` 同步给 controller）并推进。"""
        self._daq_resync_pending = {"daq": copy.deepcopy(daq)}
        SimMainWindow._advance_pending_daq_resync(self)

    def _drop_pending_daq_resync(self) -> None:
        """丢掉还没派发的补同步（关窗时）；在途的命令不管。"""
        self._daq_resync_pending = None

    def _advance_pending_daq_resync(self):
        """推进补同步，再看 Load 能不能收尾。

        两处调用：登记待办之后；``runtime.py`` 的线程结束处理做完它现有的后续动作之后。依次判断：没有待办就
        什么都不做；已开始关窗就丢掉待办（已确认的线位已在配置里）；命令槽位空着就派发（仿真后端当场执行）；
        槽位被占着就等下一次线程结束。不抛异常：出错只记日志。
        """
        try:
            SimMainWindow._dispatch_pending_daq_resync(self)
        except Exception:
            logger.exception("补同步 DAQ 线位出错")
        try:
            SimMainWindow._load_try_finish(self)
        except Exception:
            logger.exception("Load 收尾出错")
        if getattr(self, "_daq_resync_refilled", False) is True and not SimMainWindow._daq_resync_in_progress(self):
            # 补同步期间有过被还原的改动（重填时测试按钮因锁住被禁用）：补同步做完，按当前状态重算测试项和按钮。
            self._daq_resync_refilled = False
            if not getattr(self, "_sim_stage_position_closing", False):
                try:
                    self._refresh_main_daq_test_targets()
                except Exception:
                    logger.exception("补同步后刷新 DAQ 测试项出错")
        # Refresh 重试：补同步做完（命令线程引用也清空了）才退出“DAQ 未同步”状态。
        if getattr(self, "_daq_resync_exit_when_done", False) is True and not SimMainWindow._daq_resync_in_progress(self):
            self._daq_resync_exit_when_done = False
            SimMainWindow._exit_daq_unsynced(self)

    def _dispatch_pending_daq_resync(self) -> None:
        thread = getattr(self, "_daq_resync_thread", None)
        if thread is not None and getattr(self, "_sim_hardware_command_thread", None) is not thread:
            self._daq_resync_thread = None
        pending = getattr(self, "_daq_resync_pending", None)
        if not isinstance(pending, dict):
            return
        if getattr(self, "_sim_stage_position_closing", False):
            self._daq_resync_pending = None
            return
        if getattr(self, "_sim_hardware_command_thread", None) is not None:
            return    # 槽位被占：等下一次线程结束
        controller = getattr(self, "sim_acquisition_controller", None)
        daq = copy.deepcopy(pending["daq"])
        self._daq_resync_pending = None
        if controller is None:
            # controller 已不在：新建的 controller 会拿配置里的线位，没有什么要同步。
            SimMainWindow._on_daq_resync_result(self, True, "")
            return
        if not SimMainWindow._daq_sync_uses_async_command(self):
            try:
                controller.apply_daq_config(daq)
            except Exception as exc:
                SimMainWindow._on_daq_resync_result(self, False, str(exc))
                return
            SimMainWindow._on_daq_resync_result(self, True, "", applied=daq, applied_controller=controller)
            return
        self._daq_resync_inflight = True

        def operation():
            controller.apply_daq_config(daq)

        def on_success(_result):
            self._daq_resync_inflight = False
            SimMainWindow._on_daq_resync_result(self, True, "", applied=daq, applied_controller=controller)

        def on_error(message):
            self._daq_resync_inflight = False
            SimMainWindow._on_daq_resync_result(self, False, str(message))

        try:
            started = SimMainWindow._start_sim_hardware_command(self, operation, on_success, on_error, "DAQ resync")
        except Exception as exc:
            self._daq_resync_inflight = False
            SimMainWindow._on_daq_resync_result(self, False, f"派发同步命令时出错：{exc}")
            return
        if started is not True:
            # 派发返回 False 只说明槽位刚被占：待办保留，等下一次线程结束。
            self._daq_resync_inflight = False
            self._daq_resync_pending = pending
            return
        if getattr(self, "_daq_resync_inflight", False) is True:
            self._daq_resync_thread = getattr(self, "_sim_hardware_command_thread", None)

    def _daq_resync_matches_config(self, applied, applied_controller) -> bool:
        """补同步成功之后：当前 controller 的线位是否等于当前配置的 DAQ 段。

        没有 controller 时算一致（新建的会拿配置里的线位）。补同步冻结的是登记时的线位：这期间配置被别处改过、
        或 controller 被换掉，两边就可能不一致。``applied`` 就是刚应用成功的那份、``applied_controller`` 是应用到
        的 controller：两者都还是当前的，就不必再读 controller 自己的线位。
        """
        current = getattr(self, "sim_acquisition_controller", None)
        if current is None:
            return True
        config_daq = self.sim_app_config.daq
        if applied is not None and current is applied_controller and applied == config_daq:
            return True
        return getattr(current, "daq_config", None) == config_daq

    def _on_daq_resync_result(self, ok: bool, message: str, *, applied=None, applied_controller=None) -> None:
        """补同步的结局：成功且当前 controller 与当前配置一致才清掉“controller 未同步”，不一致就用当前配置
        再登记一次补同步；失败进入（或留在）“DAQ 未同步”。"""
        self._daq_controller_desynced = not ok
        if not ok:
            self._daq_resync_exit_when_done = False
        if getattr(self, "_sim_stage_position_closing", False):
            return
        if ok and not SimMainWindow._daq_resync_matches_config(self, applied, applied_controller):
            self._daq_controller_desynced = True
            SimMainWindow._register_daq_resync(self, self.sim_app_config.daq)
            return
        if not ok:
            logger.warning("DAQ 线位同步给 controller 失败：%s", message)
            label = getattr(getattr(self, "ui", None), "lbl_main_daq_status", None)
            if label is not None:
                label.setText(f"DAQ 线位同步失败：{message}。{DAQ_UNSYNCED_REASON}")

    def _retry_daq_sync(self) -> None:
        """Refresh 在“DAQ 未同步”状态下的重试入口：先从配置重填控件（不枚举设备），再把配置线位同步给
        controller；两边都成功才退出状态，再按共用的启用条件放开。"""
        if getattr(self, "_sim_stage_position_closing", False):
            return
        label = getattr(getattr(self, "ui", None), "lbl_main_daq_status", None)

        def say(text):
            if label is not None:
                label.setText(text)

        if SimMainWindow._daq_resync_in_progress(self):
            say(DAQ_RESYNC_IN_PROGRESS_TEXT)
            return
        if SimMainWindow._sim_runtime_busy(self):
            say("SIM 硬件正忙，请稍后再点 Refresh。")
            return
        if getattr(self, "_daq_controls_unsynced", False) is True:
            if not SimMainWindow._refill_main_daq_controls_from_config(self, mark_unsynced=False):
                say(DAQ_CONTROLS_UNSYNCED_TEXT)
                return
            self._daq_controls_unsynced = False
        if getattr(self, "_daq_controller_desynced", False) is True:
            self._daq_resync_exit_when_done = True
            SimMainWindow._register_daq_resync(self, self.sim_app_config.daq)
            return
        SimMainWindow._exit_daq_unsynced(self)

    def _exit_daq_unsynced(self) -> None:
        """两边都同步成功：按共用的启用条件放开控件。"""
        if getattr(self, "_daq_controls_unsynced", False) is True or SimMainWindow._daq_controller_unsynced(self):
            return
        SimMainWindow._restore_capture_controls(self)
        if SimMainWindow._current_daq_inventory(self) is None:
            SimMainWindow._queue_visible_daq_inventory(self)
        label = getattr(getattr(self, "ui", None), "lbl_main_daq_status", None)
        if label is not None:
            label.setText("DAQ configuration applied.")

    # ===================== DAQ 模块（主 GUI 一级 DAQ 接线 + 诊断测试） =====================
    def setup_sim_daq_module(self):
        """为静态定义的主 GUI DAQ 模块建角色映射、补列伸缩、从配置初始化并接线。

        控件（``*_main_daq_*`` 前缀）已由 CellSorting_ui 在 Z-Scan 组与 Recon 组之间静态定义：
        设备下拉 + Refresh、8 路 TTL 线位下拉（2 列）、测试目标下拉 + Test 按钮、状态标签。
        打开 DAQ 页或点击 Refresh 时枚举真实设备/线位，使用 controller 共享的 daq_adapter；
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
        self._main_daq_inventory = None
        self._daq_inventory_timer = QTimer(self)
        self._daq_inventory_timer.setSingleShot(True)
        self._daq_inventory_timer.timeout.connect(lambda: SimMainWindow._discover_visible_daq(self))
        # 角色 -> 线位下拉映射。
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
        tabs = getattr(self.ui, "tabWidget_simConfiguration", None)
        if tabs is not None:
            tabs.currentChanged.connect(lambda _index: SimMainWindow._queue_visible_daq_inventory(self))

    def _init_daq_module_from_config(self):
        """回填已应用映射，保留已发现的候选项，不选用替代线位。"""
        if not hasattr(self.ui, "cmb_main_daq_device"):
            return
        daq = self.sim_app_config.daq
        inventory = SimMainWindow._current_daq_inventory(self)
        locked = SimMainWindow._aotf_config(self) is not None
        device = self.ui.cmb_main_daq_device
        devices = tuple(inventory) if inventory is not None and not locked else ()
        lines = inventory.get(daq.device_name, ()) if inventory is not None and not locked else ()
        SimMainWindow._fill_daq_choices(device, daq.device_name, devices)
        for role, combo in self.main_daq_line_combos.items():
            SimMainWindow._fill_daq_choices(combo, getattr(daq, role), lines)
        if inventory is None and getattr(self, "_daq_module_wired", False):
            SimMainWindow._queue_visible_daq_inventory(self)
        if SimMainWindow._aotf_config(self) is not None:
            # A calibrated machine is not a general-purpose pulse generator.
            # A DAQ refresh must never move its AO and gate map to another device.
            device.setEnabled(False)
            for combo in self.main_daq_line_combos.values():
                combo.setEnabled(False)
        self._refresh_main_daq_test_targets()

    @staticmethod
    def _fill_daq_choices(combo, current, choices):
        """Keep an unavailable configured value visible, not as a selectable alternative."""
        previous = combo.blockSignals(True)
        try:
            combo.clear()
            combo.addItems(list(choices))
            if current:
                if current not in choices:
                    index = combo.count()
                    combo.addItem(current)
                    item = combo.model().item(index)
                    item.setEnabled(False)
                combo.setCurrentText(current)
        finally:
            combo.blockSignals(previous)

    def _current_daq_inventory(self):
        cache = getattr(self, "_main_daq_inventory", None)
        adapter = getattr(getattr(self, "sim_acquisition_controller", None), "daq_adapter", None)
        if cache is not None and cache[0] is adapter:
            return cache[1]
        return None

    def _queue_visible_daq_inventory(self):
        tabs = getattr(self.ui, "tabWidget_simConfiguration", None)
        page = getattr(self.ui, "tab_sim_daq", None)
        if (tabs is None or page is None or tabs.currentWidget() is not page
                or getattr(self, "_sim_stage_position_closing", False)):
            return
        if not self._daq_inventory_timer.isActive():
            self._daq_inventory_timer.start(0)

    def _discover_visible_daq(self):
        if getattr(self, "_sim_stage_position_closing", False):
            return
        tabs = self.ui.tabWidget_simConfiguration
        if tabs.currentWidget() is not self.ui.tab_sim_daq:
            return
        if getattr(self, "_main_daq_refresh_thread", None) is not None:
            return
        if SimMainWindow._sim_runtime_busy(self) or SimMainWindow._sim_alignment_engaged(self):
            self._daq_inventory_timer.start(250)
            return
        if not (SimMainWindow._daq_controls_locked(self) or SimMainWindow._daq_controller_unsynced(self)):
            SimMainWindow._enumerate_main_daq_inventory(self)

    def _main_daq_inventory_block_reason(self):
        inventory = SimMainWindow._current_daq_inventory(self)
        if inventory is None:
            return None
        daq = self.sim_app_config.daq
        if not set(daq.line_map().values()).issubset(inventory.get(daq.device_name, ())):
            return "Configured DAQ output lines are unavailable. Check the device and wiring, then click Refresh."
        return None

    def _refresh_main_daq_test_targets(self):
        """按当前 DAQ 配置重建测试目标下拉（保留当前选中项，按 itemData 比较）。"""
        combo = getattr(self.ui, "cmb_main_daq_test_target", None)
        if combo is None:
            return
        selected = combo.currentData()
        combo.blockSignals(True)
        try:
            combo.clear()
            for target_id, label in build_daq_test_target_items(
                self.sim_app_config.daq, aotf_enabled=SimMainWindow._aotf_config(self) is not None,
                include_slm_wrap_qualification=SimMainWindow._main_daq_wrap_test_available(self),
            ):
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
                combo.count() > 0
                and getattr(self, "_daq_test_thread", None) is None
                and not SimMainWindow._daq_controls_locked(self)
                and not SimMainWindow._main_daq_inventory_block_reason(self)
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
        """枚举 DAQ 设备并刷新设备下拉，随后刷新线位（点击 Refresh 时调用）。

        关窗后直接返回；等 Load 的硬件结果时不动；“DAQ 未同步”时 Refresh 是重试入口（``_retry_daq_sync``）。
        """
        if getattr(self, "_sim_stage_position_closing", False):
            return
        if SimMainWindow._manual_capture_owns_hardware(self) or SimMainWindow._block_during_sim_alignment(self):
            return
        if SimMainWindow._daq_waiting_for_load(self):
            return
        if SimMainWindow._daq_resync_in_progress(self):
            label = getattr(getattr(self, "ui", None), "lbl_main_daq_status", None)
            if label is not None:
                label.setText(DAQ_RESYNC_IN_PROGRESS_TEXT)
            return
        if getattr(self, "_daq_controls_unsynced", False) is True or SimMainWindow._daq_controller_unsynced(self):
            SimMainWindow._retry_daq_sync(self)
            return
        return SimMainWindow._enumerate_main_daq_inventory(self)

    def _enumerate_main_daq_inventory(self):
        """Query actual routable DO lines; results are presentation only."""
        if getattr(self, "_main_daq_refresh_thread", None) is not None or SimMainWindow._sim_runtime_busy(self):
            return
        adapter = SimMainWindow._shared_main_daq_adapter(self)
        if adapter is None:
            return
        daq = self.sim_app_config.daq
        current = daq.device_name
        pinned = SimMainWindow._aotf_config(self) is not None

        def _query():
            devices = adapter.list_devices(default_device=current)
            return {
                device: tuple(adapter.list_port0_lines(device_name=device, default_device=device))
                for device in devices if not pinned or device == current
            }

        def _success(inventory):
            if (getattr(self, "_sim_stage_position_closing", False)
                    or SimMainWindow._daq_controls_locked(self)
                    or getattr(self.sim_acquisition_controller, "daq_adapter", None) is not adapter):
                return
            self._main_daq_inventory = (adapter, inventory)
            self._init_daq_module_from_config()
            daq_now = self.sim_app_config.daq
            device = daq_now.device_name
            lines = inventory.get(device, ())
            missing = set(daq_now.line_map().values()).difference(lines)
            if pinned:
                status = ("AOTF: configured lines found. Wiring locked." if not missing
                          else "AOTF: verify configured DAQ and lines. Wiring unchanged.")
            elif device not in inventory:
                detected = ", ".join(inventory) or "-"
                status = f"Configured DAQ {device} not found. Detected: {detected}. Wiring unchanged."
            elif missing:
                status = f"{device}: configured lines unavailable: {', '.join(sorted(missing))}."
            else:
                status = f"{device}: {len(lines)} available port0 output lines."
            self.ui.lbl_main_daq_status.setText(status)

        if SimMainWindow._daq_sync_uses_async_command(self):
            return self._start_main_daq_refresh(_query, _success)
        try:
            _success(_query())
        except Exception as exc:
            self.ui.lbl_main_daq_status.setText(f"DAQ query failed: {exc}")

    def _refresh_main_daq_lines(self):
        """Explicit device selection; discovery never switches the configured card."""
        if SimMainWindow._main_daq_edit_blocked(self):
            SimMainWindow._refill_main_daq_controls_from_config(self, mark_unsynced=False)
            return
        device = self.ui.cmb_main_daq_device.currentText().strip()
        daq = self.sim_app_config.daq
        if device == daq.device_name:
            return
        inventory = SimMainWindow._current_daq_inventory(self) or {}
        try:
            replacements = {}
            for role, line in daq.line_map().items():
                _, port, index = parse_line_name(line)
                replacements[role] = f"{device}/port{port}/line{index}"
            if not set(replacements.values()).issubset(inventory.get(device, ())):
                raise ValueError(f"{device}: current channel numbers do not fit the available output lines.")
            candidate = type(daq)(device_name=device, **replacements)
        except ValueError as exc:
            SimMainWindow._reject_main_daq_edit(self, str(exc))
            return
        SimMainWindow._apply_main_daq_edit(self, candidate)

    def _start_main_daq_refresh(self, operation, on_success):
        if getattr(self, "_sim_stage_position_closing", False) or SimMainWindow._daq_controls_locked(self):
            return False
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
        SimMainWindow.update_sim_slm_controls(self)

    def _main_daq_edit_blocked(self):
        return (
            getattr(self, "_loading_configure_settings", False)
            or getattr(self, "_sim_stage_position_closing", False)
            or not getattr(self, "_daq_module_wired", False)
            or SimMainWindow._aotf_config(self) is not None
            or SimMainWindow._daq_controls_locked(self)
            or SimMainWindow._daq_controller_unsynced(self)
            or SimMainWindow._manual_capture_owns_hardware(self)
            or SimMainWindow._sim_runtime_busy(self)
            or SimMainWindow._block_during_sim_alignment(self)
        )

    def _reject_main_daq_edit(self, message):
        self._init_daq_module_from_config()
        self.ui.lbl_main_daq_status.setText(f"DAQ configuration unchanged: {message}")

    def on_main_daq_setting_changed(self, *_):
        """Commit a user edit only after validation and controller acceptance."""
        if getattr(self, "_loading_configure_settings", False) or not getattr(self, "_daq_module_wired", False):
            return
        if SimMainWindow._main_daq_edit_blocked(self):
            SimMainWindow._refill_main_daq_controls_from_config(self, mark_unsynced=False)
            return
        try:
            config = read_daq_config_from_line_combos(
                self.main_daq_line_combos,
                device_name=self.sim_app_config.daq.device_name,
            )
            inventory = SimMainWindow._current_daq_inventory(self)
            if inventory is not None:
                old_lines = self.sim_app_config.daq.line_map()
                available = inventory.get(config.device_name, ())
                for role, line in config.line_map().items():
                    if line != old_lines[role] and line not in available:
                        raise ValueError(f"DAQ output line unavailable: {line}")
        except ValueError as exc:
            SimMainWindow._reject_main_daq_edit(self, str(exc))
            return
        SimMainWindow._apply_main_daq_edit(self, config)

    def _apply_main_daq_edit(self, candidate):
        post_sim9_pattern.cancel(self, flm_only=True)
        if candidate == self.sim_app_config.daq:
            return
        try:
            validate_daq_line_config(candidate)
        except ValueError as exc:
            SimMainWindow._reject_main_daq_edit(self, str(exc))
            return
        controller = getattr(self, "sim_acquisition_controller", None)

        def _applied(_result=None):
            self.sim_app_config.daq = candidate
            self._init_daq_module_from_config()
            self.ui.lbl_main_daq_status.setText("DAQ configuration applied.")
            try:
                SimMainWindow._submit_sim_config_snapshot(self)
            except Exception as exc:
                self.ui.lbl_main_daq_status.setText(f"DAQ configuration applied, but save failed: {exc}")
            if getattr(self, "_sim_slm_needs_daq_reset", False):
                self.update_sim_slm_controls()
            refresh_summary = getattr(self, "refresh_sim_settings_summary", None)
            if callable(refresh_summary):
                refresh_summary()

        def _failed(message):
            SimMainWindow._reject_main_daq_edit(self, str(message))

        if controller is None:
            _applied()
        elif SimMainWindow._daq_sync_uses_async_command(self):
            started = SimMainWindow._start_sim_hardware_command(
                self, lambda: controller.apply_daq_config(candidate), _applied, _failed, "DAQ configuration"
            )
            if not started:
                _failed("SIM hardware is busy.")
        else:
            try:
                controller.apply_daq_config(candidate)
            except Exception as exc:
                _failed(exc)
            else:
                _applied()

    def _set_main_daq_inputs_enabled(self, enabled):
        """启用/禁用 DAQ 模块输入控件（测试按钮除外，运行期作取消按钮保持可点）。

        “DAQ 控件未同步”时，启用只放开 Refresh（重试入口）：线位、设备下拉框、测试目标和测试按钮保持禁用。
        """
        enabled = bool(enabled)
        controls_ok = enabled and getattr(self, "_daq_controls_unsynced", False) is not True
        wiring_editable = controls_ok and SimMainWindow._aotf_config(self) is None
        for combo in self.main_daq_line_combos.values():
            combo.setEnabled(wiring_editable)
        for name, value in (
            ("cmb_main_daq_device", wiring_editable),
            ("btn_main_daq_refresh", enabled),
            ("cmb_main_daq_test_target", controls_ok),
        ):
            widget = getattr(self.ui, name, None)
            if widget is not None:
                widget.setEnabled(value)
        if enabled and not controls_ok:
            test_button = getattr(self.ui, "btn_main_daq_test", None)
            if test_button is not None:
                test_button.setEnabled(False)

    def _main_daq_wrap_test_available(self):
        return (
            getattr(self.ui, "spin_sim9_group_count", None) is not None
            and SimMainWindow._aotf_config(self) is not None
        )

    def _main_daq_wrap_idle_reason(self):
        """A dark approval never authorizes stopping or waiting for other operations."""
        owner = getattr(self, "sim_acquisition_controller", None)
        active_or_pending = getattr(self, "_immediate_live_active_or_pending", None)
        if (
            getattr(owner, "live_laser_enabled", False) is True
            or getattr(self, "_sim_live_stop_pending", False)
            or SimMainWindow._slm_stop_failed(self)
            or (callable(active_or_pending) and active_or_pending())
        ):
            return "Turn off Live Laser and finish any active SLM pattern operation, then click Test again."
        if any(getattr(self, name, False) for name in (
            "sim_preview_requested", "sim_preview_active", "sim_preview_stop_in_progress",
            "sim_preview_restart_requested", "sim_preview_planned_restart",
        )):
            return "Stop SIM Camera Live/preview first, then click Test again."
        return ""

    def _main_daq_wrap_test_signature(self, daq_config):
        """Bind a dark-test approval to one runtime and one exact formal RO."""
        cfg = self.sim_app_config
        owner = self.sim_acquisition_controller
        profile = owner.require_slm_repertoire()
        excluded = set(getattr(owner, "_immediate_ro_indices", None) or ())
        index, name, warnings = find_best_running_order(
            list(profile.running_orders),
            wavelength_nm=int(cfg.selected_laser_nm),
            exposure_us=int(cfg.camera.exposure_us),
            exclude_indices=excluded,
            mask_radius_mm=profile.mask_radius_mm,
        )
        if index is None:
            raise ValueError("; ".join(warnings) or "No matching formal Running Order.")
        return owner, profile, index, name, copy.deepcopy((
            daq_config, cfg.camera, cfg.timing, cfg.aotf, cfg.backend, cfg.selected_laser_nm, excluded,
        ))

    def _confirm_main_daq_wrap_test(self, ro_name):
        dialog = qw.QDialog(self)
        dialog.setWindowTitle("SLM Wrap Qualification (dark)")
        layout = qw.QVBoxLayout(dialog)
        explanation = qw.QLabel(
            f"Running Order: {ro_name}\n"
            "Use 18 triggers first, then 45. This diagnostic sends SLM control pulses only; "
            "it does not expose the camera, enable a laser, or create a qualification certificate. "
            "Record independent evidence that each new group starts at phase 1."
        )
        explanation.setWordWrap(True)
        explanation.setMaximumWidth(510)
        layout.addWidget(explanation)
        form = qw.QFormLayout()
        group_count = qw.QComboBox()
        group_count.addItem("18 SLM triggers (2 groups, first trial)", 2)
        group_count.addItem("45 SLM triggers (5 groups, verification)", 5)
        trial_gap = qw.QDoubleSpinBox()
        trial_gap.setRange(1.0, 1000.0)
        trial_gap.setDecimals(3)
        trial_gap.setValue(10.0)
        trial_gap.setSuffix(" ms")
        form.addRow("Trial length:", group_count)
        form.addRow("Trial FINISH-to-next-TRIGGER gap:", trial_gap)
        layout.addLayout(form)
        disclaimer = qw.QLabel("The trial gap is a test setting, not a verified safe minimum.")
        disclaimer.setWordWrap(True)
        layout.addWidget(disclaimer)
        setup = qw.QLabel(
            "At the instrument, close the physical shutter, check the interlock, verify the "
            "sample path is dark, and set up independent pattern/optical monitoring."
        )
        setup.setWordWrap(True)
        setup.setMaximumWidth(510)
        layout.addWidget(setup)
        dark = qw.QCheckBox("I verified the dark setup and monitoring at the instrument.")
        layout.addWidget(dark)
        buttons = qw.QDialogButtonBox(qw.QDialogButtonBox.Ok | qw.QDialogButtonBox.Cancel)
        run = buttons.button(qw.QDialogButtonBox.Ok)
        cancel = buttons.button(qw.QDialogButtonBox.Cancel)
        run.setText("Run dark trial")
        run.setAutoDefault(False)
        run.setEnabled(False)
        cancel.setDefault(True)
        cancel.setFocus()
        dark.toggled.connect(run.setEnabled)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        if dialog.exec_() != qw.QDialog.Accepted or not dark.isChecked():
            return None
        return int(group_count.currentData()), int(round(trial_gap.value() * 1_000))

    def on_main_daq_test_clicked(self, *, _record_percent=None):
        """运行 DAQ 测试：运行中再点为取消；否则按 B1 安全互锁后台执行选中测试。"""
        # 1) 取消分支：worker 在跑 → cancel（置位 stop_event）。
        if getattr(self, "_daq_test_thread", None) is not None:
            worker = getattr(self, "_daq_test_worker", None)
            if worker is not None:
                worker.cancel()
            self.ui.btn_main_daq_test.setEnabled(False)
            self.ui.lbl_main_daq_status.setText("Cancelling DAQ test...")
            return
        # 新测试：关窗后不再启动；等 Load 的硬件结果或控件没同步成功时直接拒绝（它从下拉框读线位）。
        if getattr(self, "_sim_stage_position_closing", False):
            return
        if SimMainWindow._daq_controls_locked(self):
            if SimMainWindow._daq_waiting_for_load(self):
                text = "DAQ 线位正在加载，请稍后再测试。"
            elif getattr(self, "_daq_controls_unsynced", False) is True:
                text = DAQ_CONTROLS_UNSYNCED_TEXT
            else:
                text = DAQ_RESYNC_IN_PROGRESS_TEXT
            self.ui.lbl_main_daq_status.setText(text)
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
        inventory_block = SimMainWindow._main_daq_inventory_block_reason(self)
        if inventory_block:
            self.ui.lbl_main_daq_status.setText(inventory_block)
            return
        target_id = self.ui.cmb_main_daq_test_target.currentData()
        if not target_id:
            self.ui.lbl_main_daq_status.setText("Please select a test target.")
            return
        wrap = target_id == SLM_WRAP_QUALIFICATION_TEST_ID
        if wrap and not SimMainWindow._main_daq_wrap_test_available(self):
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
        if SimMainWindow._aotf_config(self) is not None:
            if (target_id not in {"sim_acquisition", "slm_activation_timing", SLM_WRAP_QUALIFICATION_TEST_ID}
                    or daq_config != self.sim_app_config.daq
                    or SimMainWindow._slm_stop_failed(self)):
                self.ui.lbl_main_daq_status.setText("AOTF: verify wiring, diagnostic target and shutdown.")
                return
            if not wrap and _record_percent is None:
                _record_percent = SimMainWindow._snapshot_record_percent(self)

        def wrap_current():
            try:
                current = read_daq_config_from_line_combos(
                    self.main_daq_line_combos,
                    device_name=self.ui.cmb_main_daq_device.currentText(),
                )
                return (
                    SimMainWindow._main_daq_wrap_test_available(self)
                    and current == daq_config == self.sim_app_config.daq
                    and self.ui.cmb_main_daq_test_target.currentData() == target_id
                    and not getattr(self, "_sim_stage_position_closing", False)
                    and not SimMainWindow._daq_controls_locked(self)
                    and not SimMainWindow._sim_runtime_busy(self)
                    and not SimMainWindow._main_daq_wrap_idle_reason(self)
                    and signature[0] is self.sim_acquisition_controller
                    and signature == SimMainWindow._main_daq_wrap_test_signature(self, current)
                )
            except Exception:
                return False

        wrap_options = {}
        if wrap:
            reason = SimMainWindow._main_daq_wrap_idle_reason(self)
            if reason:
                self.ui.lbl_main_daq_status.setText(reason)
                return
            if not SimMainWindow._sim_runtime_ready(self, None):
                self.ui.lbl_main_daq_status.setText("Wait until the runtime is ready, then click Test again.")
                return
            try:
                signature = SimMainWindow._main_daq_wrap_test_signature(self, daq_config)
            except Exception as exc:
                qw.QMessageBox.warning(self, "SLM Wrap Qualification", str(exc))
                return
            if not wrap_current():
                self.ui.lbl_main_daq_status.setText("Wrap settings changed. Review and confirm again.")
                return
            options = SimMainWindow._confirm_main_daq_wrap_test(self, signature[3])
            if options is None:
                return
            if (not wrap_current() or not SimMainWindow._sim_runtime_ready(self, None)
                    or not wrap_current()):
                self.ui.lbl_main_daq_status.setText("Wrap settings changed. Review and confirm again.")
                return
            groups, trial_guard_us = options
            wrap_options = dict(wrap_groups=groups, wrap_trial_guard_us=trial_guard_us, wrap_dark_authorized=True)
        else:
            # 4) B1 安全互锁：先关找样品激光（set_line 整 port 写与诊断波形互斥，遵 2026-06-24）。
            stop_immediate = getattr(self, "stop_immediate_live_mode", None)
            if callable(stop_immediate):
                stop_immediate(reset_dropdown=False)
            record_nm = self.sim_app_config.selected_laser_nm if _record_percent is not None else None

            def resume_test():
                if (self.ui.cmb_main_daq_test_target.currentData() == target_id
                        and (record_nm is None or self.sim_app_config.selected_laser_nm == record_nm)):
                    SimMainWindow.on_main_daq_test_clicked(self, _record_percent=_record_percent)

            if SimMainWindow._defer_aotf_record(self, resume_test):
                return
            active_or_pending = getattr(self, "_immediate_live_active_or_pending", None)
            if callable(active_or_pending) and active_or_pending():
                qw.QMessageBox.warning(
                    self,
                    "DAQ Test",
                    "找样品激光仍在收尾，已阻止 DAQ 测试。请等待关光完成后重试。",
                )
                return
            # 5) 就绪 controller + 共享 adapter。
            if not SimMainWindow._sim_runtime_ready(self, resume_test):
                return
        controller = getattr(self, "sim_acquisition_controller", None)
        if controller is None:
            qw.QMessageBox.warning(self, "DAQ Test", "SIM runtime unavailable. Cannot run DAQ test.")
            return
        profile = None
        if str(target_id) in {"sim_acquisition", "slm_activation_timing", SLM_WRAP_QUALIFICATION_TEST_ID}:
            try:
                profile = controller.require_slm_repertoire()
            except Exception as exc:
                qw.QMessageBox.warning(self, "DAQ Test", str(exc))
                return
        # 6) B1：暂停 live preview 让出相机/DAQ；记 resume 标志，测试结束后安全恢复。
        resume_preview = bool(
            not wrap and self.sim_camera_connected
            and not self.sim_acquisition_in_progress
            and (getattr(self, "sim_preview_requested", False) or self.sim_preview_active)
        )
        if not wrap and (resume_preview or self.sim_preview_active or self.sim_preview_stop_in_progress):
            self.sim_preview_requested = False
            if not self.stop_sim_preview(wait=True):
                qw.QMessageBox.warning(self, "DAQ Test", "SIM preview is still stopping. Please try again later.")
                return
        if wrap and not wrap_current():
            self.ui.lbl_main_daq_status.setText("Wrap settings changed. Review and confirm again.")
            return
        self._daq_test_resume_preview = resume_preview
        # 7) GUI 线程快照波长 + immediate RO 索引 + 配置（worker 内不读 Qt；排除 immediate RO）。
        selected_laser_nm = int(self.sim_app_config.selected_laser_nm)
        immediate_indices = set(getattr(controller, "_immediate_ro_indices", None) or ())
        config_snapshot = app_config_from_dict(app_config_to_dict(self.sim_app_config))
        if config_snapshot.aotf is not None and _record_percent is not None:
            config_snapshot.aotf.record_percent[selected_laser_nm] = _record_percent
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
                **wrap_options,
            )

        post_sim9_pattern.cancel(self, flm_only=True)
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
            self.ui.btn_main_daq_test.setEnabled(not SimMainWindow._daq_controls_locked(self))
        self._set_main_daq_inputs_enabled(True)
        # B1：测试前若暂停了 live preview，结束后安全恢复（已开始关窗就不再启动预览）。
        if getattr(self, "_daq_test_resume_preview", False):
            self._daq_test_resume_preview = False
            if (
                self.sim_camera_connected
                and not self.sim_acquisition_in_progress
                and not SimMainWindow._slm_stop_failed(self)
                and not getattr(self, "_sim_stage_position_closing", False)
            ):
                self.start_sim_preview()
        delete_later = getattr(thread, "deleteLater", None)
        if callable(delete_later):
            delete_later()
