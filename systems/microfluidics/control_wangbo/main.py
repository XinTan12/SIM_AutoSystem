"""微流控集成主界面：在两套系统共用的 SIM 主界面上加微流控那一列。

SIM 的配置、预览、SLM Running Order 和正式 SIM9 采集在 ``sim_control.main_window.SimMainWindow``。这个文件承载旧版 CellSorting GUI 的微流控业务槽函数，通过 PyQt5 信号槽连接高速相机线程、MCU 触发线程和 ROI 显示，并覆盖 SimMainWindow 的系统钩子接进构造、关闭和心跳流程。
"""

if __name__ == "__main__":
    # 直接运行本文件时转到微流控统一入口（含启动前检查）。放在所有 import 之前：
    # 不先加载相机 DLL 等模块，也避免本文件以 __main__ 和 control_wangbo.main 两个名字各加载一次。
    import sys as _sys
    from pathlib import Path as _Path

    _REPO_ROOT = str(_Path(__file__).resolve().parents[3])
    if _REPO_ROOT not in _sys.path:
        _sys.path.insert(0, _REPO_ROOT)
    from systems.microfluidics.app import main as _microfluidics_main

    raise SystemExit(_microfluidics_main())

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import sys
from PyQt5.QtCore import (
    QEvent,
    QMetaObject,
    QSettings,
    QSignalBlocker,
    QObject,
    QSize,
    QThread,
    Qt,
    pyqtSlot,
    pyqtSignal,
    QTimer,
)
from PyQt5.QtGui import QImage, QPixmap, QResizeEvent
import PyQt5.QtWidgets as qw
from PyQt5.QtSerialPort import QSerialPortInfo
import MCUTriggerThread
import mvsdk
import FastCameraThread
import cv2
import math
from datetime import datetime
import os
import time
from collections import deque
import pandas as pd
from pathlib import Path
from threading import Lock
import numpy as np
from PyQt5.QtWidgets import QScrollArea
#import torch 

# 仓库根：本文件在 systems/microfluidics/control_wangbo/ 下，向上三级。
PROJECT_ROOT = Path(__file__).resolve().parents[3]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.append(str(PROJECT_ROOT))

import CellSorting_ui
from sim_control.main_window import SimMainWindow
from sim_control.sim9_group_tiff import MAX_SIM9_GROUPS
from sim_control.main_window.helpers import (
    _ConnectWorker,
    _GuiCallbackBridge,
)
# 只用全名导入：用短名字会把同一个文件加载两份（见 AGENTS.md）。
from systems.microfluidics.settings_schema import MICROFLUIDICS_SETTINGS, parse_microfluidics_settings


def _collect_system_param_keys() -> tuple[str, ...]:
    """51 项参数在旧参数文件里的全部键名：现名在前、旧键名紧随其后，按参数表的顺序，不重复。"""
    keys: list[str] = []
    for spec in MICROFLUIDICS_SETTINGS:
        for key in (spec.key, *spec.fallback_keys):
            if key not in keys:
                keys.append(key)
    return tuple(keys)


_SYSTEM_PARAM_KEYS = _collect_system_param_keys()
_DEFAULT_SMC_PORT = "COM10"
_SMC_PORT_SETTING = "hardware/smc_port"


def _finer_preferences() -> QSettings:
    return QSettings("SIM_AutoSystem", "SIM-Microfluidics")


def _smc_port_preferences() -> QSettings:
    # Physical serial names are local to this Windows profile; experiment
    # import/export must not change which device the Connect button targets.
    return QSettings("SIM_AutoSystem", "SIM-Microfluidics")


def _microfluidics_settings_errors(raw) -> list[str]:
    """不依赖窗口的参数检查：``raw -> 错误列表``。"""
    return parse_microfluidics_settings(raw)[1]


def _window_closing(window) -> bool:
    """关窗是否已经开始（``_sim_stage_position_closing`` 已置位）；之后不再接受新的硬件操作。

    写成函数而不是方法，是为了测试里用假对象当 ``self`` 调单个入口时也能用。
    """
    return bool(getattr(window, "_sim_stage_position_closing", False))


def _disconnect_signal_slot(owner, signal_name: str, slot) -> None:
    """断开 ``owner.<signal_name>`` 到 ``slot`` 的全部连接；owner 或信号不存在、没连过都不抛错。

    同一个槽可能被连了不止一次（每次重连相机都会再连一遍），所以断到没有为止。
    """
    signal = getattr(owner, signal_name, None)
    if signal is None or slot is None:
        return
    for _ in range(16):
        try:
            signal.disconnect(slot)
        except (TypeError, RuntimeError, AttributeError):
            return


class _CellSortingScrollArea(QScrollArea):
    """在同一组静态控件上切换双栏和单栏，通过滚动访问下方模块。"""

    def __init__(self, columns: qw.QBoxLayout, parent: qw.QWidget) -> None:
        super().__init__(parent)
        self._columns = columns

    def resizeEvent(self, event: QResizeEvent) -> None:
        self._update_column_direction()
        super().resizeEvent(event)

    def eventFilter(self, source: QObject, event: QEvent) -> bool:
        if source is self.widget() and event.type() == QEvent.LayoutRequest:
            self._update_column_direction()
        return super().eventFilter(source, event)

    def _update_column_direction(self) -> None:
        content = self.widget()
        if content is None:
            return

        columns = self._columns
        outer_margins = content.layout().contentsMargins()
        column_margins = columns.contentsMargins()
        panel_width = sum(columns.itemAt(index).minimumSize().width() for index in range(2))
        required_width = (
            panel_width + columns.spacing()
            + outer_margins.left() + outer_margins.right()
            + column_margins.left() + column_margins.right()
        )
        # 始终预留纵向滚动条宽度，防止切换布局后滚动条显隐导致反复换栏。
        available_width = self.maximumViewportSize().width() - self.verticalScrollBar().sizeHint().width()
        wide = available_width >= max(1120, required_width)
        direction = qw.QBoxLayout.LeftToRight if wide else qw.QBoxLayout.TopToBottom
        if columns.direction() != direction:
            columns.setDirection(direction)
            columns.setStretch(0, 3 if wide else 0)
            columns.setStretch(1, 2 if wide else 0)


def setup_scrollable_cellsorting_ui(window, ui, after_setup=None):
    """按工作区尺寸打开主界面，并提供随视口调整的滚动布局。

    ``after_setup`` 在微流控表单装好之后、包进滚动区域和按名字自动接线之前调用，
    主窗口用它把共用 SIM 面板装进表单里的 ``panel_sim`` 容器。
    """
    content_widget = qw.QWidget()
    ui.setupUi(content_widget)
    if after_setup is not None:
        after_setup()
    content_size = content_widget.size()

    scroll_area = _CellSortingScrollArea(ui.layout_main_columns, window)
    scroll_area.setObjectName("cellsortingScrollArea")
    scroll_area.setFrameShape(qw.QFrame.NoFrame)
    scroll_area.setWidgetResizable(True)
    scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
    scroll_area.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
    scroll_area.setWidget(content_widget)

    layout = qw.QVBoxLayout(window)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(0)
    layout.addWidget(scroll_area)

    window.setObjectName(content_widget.objectName())
    window.setWindowTitle(content_widget.windowTitle())
    window.setCursor(content_widget.cursor())
    window.setMouseTracking(content_widget.hasMouseTracking())
    screen = window.screen()
    if screen is not None:
        available = screen.availableGeometry().size() - QSize(24, 48)
        content_size = content_size.boundedTo(available.expandedTo(QSize(1, 1)))
    window.resize(content_size)
    QMetaObject.connectSlotsByName(window)

    window.cellsorting_content_widget = content_widget
    window.cellsorting_scroll_area = scroll_area
    return scroll_area, content_widget


# MainWindow 是微流控主窗口：共用的 SIM 主界面（SimMainWindow）加上微流控那一列。
class MainWindow(SimMainWindow):
    
    # 创建发送mindvision相机设置参数的信号
    """历史微流控主窗口：SIM 部分由 SimMainWindow 提供，这里是微流控的信号、槽函数和系统钩子。"""
    def setup_sim_save_path_module(self):
        super().setup_sim_save_path_module()
        grid = getattr(self.ui, "gridLayout_savePath", None)
        if grid is None or hasattr(self, "_finer_emission_spin"):
            return
        label = qw.QLabel("FINER Em (nm)", self.ui.grp_savePath)
        spin = qw.QSpinBox(self.ui.grp_savePath)
        spin.setObjectName("spb_main_finer_emission_nm")
        spin.setRange(0, 2000)
        spin.setSpecialValueText("Not set")
        spin.setKeyboardTracking(False)
        spin.setToolTip("Emission wavelength for the selected excitation. Editable for each dye/filter.")
        label.setBuddy(spin)
        row = grid.rowCount()
        grid.addWidget(label, row, 0)
        grid.addWidget(spin, row, 1)
        self._finer_emission_spin = spin
        self._finer_emission_excitation = None
        spin.valueChanged.connect(self._save_finer_emission_preference)

        pitch_label = qw.QLabel("FINER nm/px", self.ui.grp_savePath)
        pitch = qw.QDoubleSpinBox(self.ui.grp_savePath)
        pitch.setObjectName("spb_main_finer_specimen_pixel_nm")
        pitch.setDecimals(3)
        pitch.setRange(0.0, 10000.0)
        pitch.setSpecialValueText("Not set")
        pitch.setKeyboardTracking(False)
        pitch.setSingleStep(1.0)
        pitch_label.setBuddy(pitch)
        grid.addWidget(pitch_label, row + 1, 0)
        grid.addWidget(pitch, row + 1, 1)
        self._finer_specimen_pitch_spin = pitch
        self._finer_specimen_pitch_objective = None
        pitch.valueChanged.connect(self._save_finer_specimen_pitch)

        copy_box = qw.QCheckBox("FINER 兼容 TIFF", self.ui.grp_savePath)
        copy_box.setObjectName("ckb_main_finer_export")
        copy_box.setChecked(self._finer_export_preference())
        copy_box.toggled.connect(self._save_finer_export_preference)
        grid.addWidget(copy_box, row + 2, 0, 1, 3)
        self._finer_export_box = copy_box
        state_label = qw.QLabel(self.ui.grp_savePath)
        state_label.setObjectName("lbl_main_finer_export_status")
        state_label.setWordWrap(True)
        grid.addWidget(state_label, row + 3, 0, 1, 3)
        self._finer_export_status_label = state_label

        self._refresh_finer_emission_control()
        self._refresh_finer_specimen_pitch()
        self._refresh_finer_export_note()

    @staticmethod
    def _finer_export_preference():
        value = _finer_preferences().value("finer/export_copy_enabled", True)
        return str(value).strip().lower() in {"true", "1"}

    def _save_finer_export_preference(self, checked):
        settings = _finer_preferences()
        settings.setValue("finer/export_copy_enabled", bool(checked))
        settings.sync()
        self._refresh_finer_export_note()

    def _refresh_finer_export_note(self):
        copy_box = getattr(self, "_finer_export_box", None)
        if copy_box is None:
            return
        note = (
            "已实测 561/609 nm、60× NA1.2；确认像素尺寸后，单组 SIM9 和完整规则 Z 栈优先保存单个兼容 TIFF。"
            "其他已填写的光学组合保留普通原图并另存候选副本，重建兼容性待验证。"
            "连续多组保留时间顺序原图，另存各组副本。"
            "无参数、非标准图案或兼容保存失败时，保留普通 TIFF；不影响采集与编号。"
        )
        missing = []
        if self._finer_emission_spin.value() == 0:
            missing.append("FINER Em (nm)")
        if self._finer_specimen_pitch_spin.value() == 0:
            missing.append("FINER nm/px")
        if missing:
            note += "\n请先填写：" + "、".join(missing)
        status = getattr(self, "_finer_export_status_label", None)
        if status is not None:
            if not copy_box.isChecked():
                status.setText("已关闭：普通 TIFF")
            elif missing:
                names = ["Em" if item == "FINER Em (nm)" else "nm/px" for item in missing]
                status.setText("待填写 " + "、".join(names) + "；保留普通 TIFF")
            else:
                from sim_control.models import SIM_OBJECTIVES
                from sim_control.finer_export_queue import PRIMARY_FINER_VALIDATED

                config = getattr(self, "sim_app_config", None)
                recon = getattr(config, "reconstruction", None)
                objective = SIM_OBJECTIVES.get(getattr(recon, "objective_id", None))
                profile = (
                    getattr(config, "selected_laser_nm", None),
                    self._finer_emission_spin.value(),
                    getattr(objective, "magnification", None),
                    getattr(objective, "numerical_aperture", None),
                )
                if PRIMARY_FINER_VALIDATED and profile == (561, 609, 60, 1.2):
                    status.setText("已验证光学组合：优先兼容保存")
                else:
                    status.setText("光学组合待验证：原图＋候选副本")
        copy_box.setToolTip(note)
        copy_box.setAccessibleDescription(note)

    @staticmethod
    def _finer_emission_preference(excitation_nm):
        settings = _finer_preferences()
        default = 609 if excitation_nm == 561 else 0
        try:
            value = int(settings.value(f"finer/emission_nm/{excitation_nm}", default))
        except (TypeError, ValueError, OverflowError):
            return 0
        return value if 0 <= value <= 2000 else 0

    def _save_finer_emission_preference(self, value):
        excitation = self._finer_emission_excitation
        if excitation is not None:
            settings = _finer_preferences()
            settings.setValue(f"finer/emission_nm/{excitation}", int(value))
            settings.sync()
        self._refresh_finer_export_note()

    def _refresh_finer_emission_control(self):
        spin = getattr(self, "_finer_emission_spin", None)
        config = getattr(self, "sim_app_config", None)
        excitation = getattr(config, "selected_laser_nm", None)
        if spin is None or excitation is None or excitation == self._finer_emission_excitation:
            return
        self._finer_emission_excitation = excitation
        blocker = QSignalBlocker(spin)
        spin.setValue(self._finer_emission_preference(excitation))
        del blocker

    @staticmethod
    def _finer_specimen_pitch_preference(objective_id):
        settings = _finer_preferences()
        key = f"finer/specimen_nm_per_pixel/{objective_id}"
        try:
            value = float(settings.value(key, 0.0))
        except (TypeError, ValueError, OverflowError):
            return None, None
        if not math.isfinite(value) or not 0.001 <= value <= 10000.0:
            return None, None
        confirmed_utc = settings.value(f"{key}_confirmed_utc")
        return (value, str(confirmed_utc)) if confirmed_utc else (None, None)

    def _save_finer_specimen_pitch(self, value):
        from datetime import timezone

        objective_id = self._finer_specimen_pitch_objective
        if objective_id is not None:
            settings = _finer_preferences()
            key = f"finer/specimen_nm_per_pixel/{objective_id}"
            settings.setValue(key, float(value))
            settings.setValue(f"{key}_confirmed_utc", datetime.now(timezone.utc).isoformat() if value else "")
            settings.sync()
        self._refresh_finer_export_note()

    def _refresh_finer_specimen_pitch(self):
        pitch = getattr(self, "_finer_specimen_pitch_spin", None)
        if pitch is None:
            return
        recon = getattr(getattr(self, "sim_app_config", None), "reconstruction", None)
        objective_id = getattr(recon, "objective_id", None)
        if objective_id is None or objective_id == self._finer_specimen_pitch_objective:
            return
        self._finer_specimen_pitch_objective = objective_id
        value, _ = self._finer_specimen_pitch_preference(objective_id)
        blocker = QSignalBlocker(pitch)
        pitch.setValue(value or 0.0)
        del blocker
        note = "Enter confirmed specimen-plane calibration (nm per pixel) for the current camera and optics. Clear it if relay optics or sampling change."
        if objective_id == "wi_60x":
            note += " Previous 60x WI reference: 108.333 nm/px (nominal, 6.5 um / 60x); verify your setup before entering."
        pitch.setToolTip(note)

    def _refresh_sim_save_path_preview(self, *args):
        self._refresh_finer_emission_control()
        self._refresh_finer_specimen_pitch()
        self._refresh_finer_export_note()
        return super()._refresh_sim_save_path_preview(*args)

    def _snapshot_sim9_optics(self, config, task):
        import re

        from sim_control.finer_tiff import finer_imaging_mode
        from sim_control.illumination_na import illumination_na_from_radius
        from sim_control.models import SIM_OBJECTIVES

        excitation = int(task.laser_wavelength_nm)
        objective_id = config.reconstruction.objective_id
        objective = SIM_OBJECTIVES.get(objective_id)
        if objective is None:
            return None
        running_order = str(task.running_order_name or "")
        supported_order = re.fullmatch(
            rf"{excitation}_[0-9]+(?:[.][0-9]+)?_2d_[0-9]+(?:[.][0-9]+)?(?:us|ms)",
            running_order,
            re.IGNORECASE,
        )
        # 用任务里的板载半径，与文件名里的 NA、控制器实际选用的图案一致。
        illumination_na = illumination_na_from_radius(task.mask_radius_mm, objective_id)
        mode, mode_tested = finer_imaging_mode(
            illumination_na, excitation_nm=excitation, magnification=objective.magnification,
            numerical_aperture=objective.numerical_aperture,
        ) if supported_order else (None, False)
        specimen_pitch, pitch_confirmed_utc = self._finer_specimen_pitch_preference(objective_id)
        return {
            "excitation_nm": excitation,
            "emission_nm": self._finer_emission_preference(excitation) or None,
            "finer_export_enabled": self._finer_export_preference(),
            "objective_id": objective_id,
            "magnification": objective.magnification,
            "numerical_aperture": objective.numerical_aperture,
            "immersion": objective.immersion,
            "lateral_pixel_size_um": specimen_pitch / 1000.0 if specimen_pitch is not None else None,
            "lateral_pixel_size_source": "operator_confirmed_specimen_pitch" if specimen_pitch is not None else None,
            "lateral_pixel_size_confirmed_utc": pitch_confirmed_utc,
            "mode": mode,
            "illumination_na": illumination_na,
            "finer_mode_tested": mode_tested,
        }

    signal_sendImageProcessingPara = pyqtSignal(dict)  #以字典的形式发送图像处理相关参数
    # 创建发送sCMOS相机参数的信号
    signal_sendImageProcessingPara_sCMOS = pyqtSignal(dict)  #以字典的形式发送sCMOS图像处理相关参数
    #发送单片机线程的参数
    signal_updataMCURecevieParameter      = pyqtSignal(dict)  #以字典的形式发送单片机信号相关参数
    # 创建发送图像保存微流控参数的信号
    signal_sendExperimentImfo      = pyqtSignal(dict)
    # 手动控制rinse微流控管道信号
    signal_btn_rinseChannelCapture = pyqtSignal()      
    signal_btn_rinseChannelSort    = pyqtSignal() 
    signal_btn_rinseChannelRelease = pyqtSignal() 
    signal_btn_rinseChannel_OFF    = pyqtSignal()
    # 发送背景图片 背景图片变量的创建应该在打开相机那里
    signal_sendBackgroundFrame = pyqtSignal(object)
    # 手动控制Trigger的信号
    signal_btn_triggerCapture        = pyqtSignal()
    signal_btn_triggerRelease        = pyqtSignal() 
    signal_updataFastCamera_maxGray  = pyqtSignal(int) 
    signal_setImageProcessingWay_UIThread = pyqtSignal(int) #改变ROI的识别模式
    signal_mf_auto_stop_roi = pyqtSignal(int, int)
    signal_mf_auto_session = pyqtSignal(int, int)  # session ID, 0=stop / 1=single / 2=continuous / 3=sort held cell
    #手动捕获细胞是否为目标细胞
    signal_isTarget = pyqtSignal(int,int)  #第一位只能是7；第二位： -1:非目标细胞; 0:非目标细胞,miss了; 1:目标细胞
    signal_roi_export_finished = pyqtSignal(bool, str, object)

    # ---- SimMainWindow 的系统钩子（按调用顺序） ----
    def _build_content(self):
        """先装微流控表单，再把共用 SIM 面板装进其中的 panel_sim 容器，最后包进滚动区域。"""
        self.ui = CellSorting_ui.Ui_Single_Cell_Sorting()
        setup_scrollable_cellsorting_ui(
            self, self.ui, after_setup=lambda: self._setup_sim_panel(self.ui.panel_sim)
        )
        self._install_sim9_group_count()

    def _install_config_menu(self):
        super()._install_config_menu()
        menu = self._config_menu_button.menu()
        menu.addSeparator()
        action = menu.addAction("导出 SIM9 回卷验收信息…", self._export_sim9_wrap_context)
        action.setObjectName("actionExportSlmWrapContext")

    def _export_sim9_wrap_context(self):
        from sim_control.slm_wrap_context import export_wrap_context, read_wrap_context

        title = "SIM9 回卷验收：只读导出"
        controller = self.sim_acquisition_controller
        if controller is None or controller.backend.simulation_mode or not self.sim_slm_connected:
            qw.QMessageBox.information(self, title, "请先连接实机 SLM；不需要连接相机或开启激光。")
            return
        if (self._sim_runtime_busy() or self._immediate_live_active_or_pending()
                or self._slm_stop_failed()):
            qw.QMessageBox.information(self, title, "请待当前任务结束并确认 Live Laser 关光，再导出。")
            return
        try:
            profile = controller.require_slm_repertoire()
        except Exception as error:
            qw.QMessageBox.warning(self, title, str(error))
            return
        directory = qw.QFileDialog.getExistingDirectory(self, "选择验收导出目录")
        if not directory:
            return
        if (self.sim_acquisition_controller is not controller or self._sim_runtime_busy()
                or self._immediate_live_active_or_pending() or self._slm_stop_failed()):
            qw.QMessageBox.warning(self, title, "设备状态已改变，请重新导出。")
            return
        config = deepcopy(self.sim_app_config)
        if config.daq != controller.daq_config:
            qw.QMessageBox.warning(self, title, "DAQ 线位尚未同步，暂不导出。")
            return
        # The diagnostic and reference read the same saved camera/timing snapshot.
        # The reference remains non-qualifying; it is not an optical or TTL measurement.
        immediate = set(controller._immediate_ro_indices)

        def export():
            payload = read_wrap_context(
                controller.slm_adapter, profile, config.daq, config.timing,
                wavelength_nm=int(config.selected_laser_nm), exposure_us=int(config.camera.exposure_us),
                immediate_indices=immediate,
            )
            return str(export_wrap_context(directory, payload))

        def success(folder):
            if not getattr(self, '_sim_stage_position_closing', False):
                qw.QMessageBox.information(
                    self, title, f"已保存只读信息和 18/45 触发参考：\n{folder}\n"
                    "参考不是实测。请在 DAQ 页运行无激光回卷验收，并另行记录实际光学相位。",
                )

        def error(detail):
            if not getattr(self, '_sim_stage_position_closing', False):
                qw.QMessageBox.warning(self, title, str(detail))

        if not self._start_sim_hardware_command(export, success, error, "SLM wrap read-only export"):
            qw.QMessageBox.information(self, title, "硬件命令仍在执行，请稍后再导出。")

    def _install_sim9_group_count(self):
        """Add the manual burst control only to the microfluidics panel."""
        ui = self.ui
        grid = ui.layout_sim_acquisition_actions
        button = ui.btn_sim9_acquire
        self._sim9_idle_button_text = button.text()
        row, column, row_span, column_span = grid.getItemPosition(grid.indexOf(button))
        grid.removeWidget(button)
        action_row = qw.QHBoxLayout()
        action_row.setContentsMargins(0, 0, 0, 0)
        action_row.addWidget(button, 1)
        ui.lbl_sim9_group_count = qw.QLabel("Groups", button.parentWidget())
        ui.lbl_sim9_group_count.setObjectName("lbl_sim9_group_count")
        ui.spin_sim9_group_count = qw.QSpinBox(button.parentWidget())
        ui.spin_sim9_group_count.setObjectName("spin_sim9_group_count")
        ui.spin_sim9_group_count.setRange(1, MAX_SIM9_GROUPS)
        ui.spin_sim9_group_count.setValue(1)
        ui.spin_sim9_group_count.setKeyboardTracking(False)
        ui.lbl_sim9_group_count.setBuddy(ui.spin_sim9_group_count)
        ui.spin_sim9_group_count.valueChanged.connect(self._sync_sim9_group_count_enabled)
        action_row.addWidget(ui.lbl_sim9_group_count)
        action_row.addWidget(ui.spin_sim9_group_count)
        grid.addLayout(action_row, row, column, row_span, column_span)

    def _sync_sim9_group_count_enabled(self, _value=None):
        count = getattr(self.ui, "spin_sim9_group_count", None)
        if count is None:
            return
        z_scan = getattr(self.sim_app_config, "z_scan", None)
        z_enabled = bool(getattr(z_scan, "enabled", False))
        batch = getattr(self, "_sim9_batch", None)
        busy = (
            getattr(self, "sim_acquisition_in_progress", False)
            or batch is not None
            or getattr(self, "_sim_stage_position_closing", False)
        )
        count.setEnabled(not (z_enabled or busy))
        backend = getattr(self.sim_app_config, "backend", None)
        real_multi = count.value() > 1 and getattr(backend, "simulation_mode", True) is False
        label = self.ui.lbl_sim9_group_count
        if real_multi:
            from sim_control.slm_wrap_qualification import SLM_WRAP_CERTIFICATE
            label.setText("Groups · 实验" if not SLM_WRAP_CERTIFICATE.is_file() else "Groups")
        else:
            label.setText("Groups")
        label.setToolTip("无实测验收时按实验模式保存，SLM 换组相位未经验证。" if real_multi else "")
        count.setToolTip(
            "Z-Scan supports one SIM9 group per click. Disable Z-Scan to edit the group count."
            if z_enabled else (
                "Use one NI waveform and save one TIFF (5 groups = 45 pages). "
                "Without measured qualification the wrap phase is unverified and tagged in the TIFF. "
                "Image size can limit the group count."
            )
        )
        button = self.ui.btn_sim9_acquire
        if batch is not None:
            writing = batch.phase == "writing"
            button.setText(
                "正在保存…" if writing else
                f"停止连拍（{batch.total * 9} 帧）"
            )
            button.setEnabled(not (
                writing or batch.cancelled or getattr(self, "_sim_stage_position_closing", False)
            ))
            self._sim9_batch_button_override = True
        elif getattr(self, "_sim9_batch_button_override", False):
            button.setText(self._sim9_idle_button_text)
            button.setEnabled(not getattr(self, "_sim_stage_position_closing", False))
            self._sim9_batch_button_override = False

    def update_sim_camera_action_buttons(self):
        super().update_sim_camera_action_buttons()
        self._sync_sim9_group_count_enabled()

    def on_main_zscan_setting_changed(self, *args):
        super().on_main_zscan_setting_changed(*args)
        self._sync_sim9_group_count_enabled()

    def _init_system_display(self):
        """高速相机显示定时器（原 __init__ 里的这一段）。"""
        # 旧版相机显示采用有界 latest-frame-wins：采集线程只提交快照，
        # GUI 定时器按固定频率消费，避免高帧率下槽函数和 QImage 转换积压。
        self._legacy_latest_fast_snapshot = None
        self.legacy_display_timer = QTimer(self)
        self.legacy_display_timer.setInterval(33)
        self.legacy_display_timer.timeout.connect(self._poll_latest_fast_camera_snapshot)
        self.legacy_display_timer.start()

    def _connect_system_controls(self):
        """微流控那一列的接线（原 UI_Init 里的微流控部分，顺序不变）。"""
        #配置保存按钮链接（隐藏区里的旧按钮）
        self.ui.btn_saveConfigureSettings.clicked.connect(self.btn_saveConfigureSettings_function)
        self.ui.btn_loadConfigureSettings.clicked.connect(self.btn_loadConfigureSettings_function)
        self.ui.grp_configuration.setVisible(False)

        """Hardvare Connection 模块"""
        self.ui.btn_portConnect.clicked.connect(self.slot_toggle_MCU_Camera_connection) # Connect按钮连接单片机和相机的连接函数
        self.ui.btn_refresh.clicked.connect(self.btn_refresh_camera_function)           # 刷新单片机和相机接口的按钮连接    
        self.ui.spb_pixelWidth.valueChanged.connect(self.spb_ROI_value_changed_function)#相机ROI设置宽必须为8的倍数，高必须为2的倍数
        self.ui.spb_pixelHeight.valueChanged.connect(self.spb_ROI_value_changed_function)
        self.ui.cmb_singleChip.setPlaceholderText("选择串口")
        self.ui.cmb_singleChip.activated[str].connect(self._remember_smc_port_selection)
        self.ui.grp_videoSave_2.setVisible(False)

        """fastCamare保存视频模块"""
        self.btn_missEventVideoSaveModel_state = False
        self.ui.btn_snap.setEnabled(False)
        self.ui.btn_triggerSaveVideo.setEnabled(False)
        self.ui.btn_enterSaveModel.setEnabled(False)
        self.ui.btn_missEventVideoSaveModel.setEnabled(False)
        self.btn_enterVideoSaveModel_state = False  # 图像保存模式状态
        self.ui.btn_enterSaveModel.clicked.connect(self.btn_enterSaveModel_function)
        self.ui.btn_missEventVideoSaveModel.clicked.connect(self.btn_missEventVideoSaveModel_function)
        self.ui.btn_triggerSaveVideo.clicked.connect(self.btn_triggerSaveVideo_function)# 开始视频保存
        self.ui.btn_snap.clicked.connect(self.btn_snap_function)# 捕获单张图像
        self.ui.btn_saveExperimentInfo.clicked.connect(self.btn_saveExperimentInfo_function) # 实验参数保存 
        "sCMOS 视频 图片保存模块"
        self.ui.btn_sCMOS_snap.setEnabled(False)
        self.ui.btn_sCMOS_videoSave.setEnabled(False)
        self.ui.btn_sCMOS_enterSaveModel.setEnabled(False)
        self.btn_sCMOS_videoSave_state = False
        self.btn_sCMOS_enterSaveModel_state = False  # 图像保存模式状态
        self.ui.btn_sCMOS_enterSaveModel.clicked.connect(self.btn_sCMOS_enterSaveModel_function)
        self.ui.btn_sCMOS_videoSave.clicked.connect(self.btn_sCMOS_videoSave_function)# 开始视频保存
        self.ui.btn_sCMOS_snap.clicked.connect(self.btn_sCMOS_snap_function)# 捕获单张图像

        # 下面为保存视频文件时命名的实验信息
        # 定义压力信息确认状态，只有确认状态下才会用其数值作为图像保存的名字
        self.ui.spb_triggerCapture_time.valueChanged.connect(self.update_image_processing_para)
        self.ui.spb_triggerRelease_time.valueChanged.connect(self.update_image_processing_para)
        self.ui.spb_triggerSort_time.valueChanged.connect(self.update_image_processing_para)
        self.ui.spb_triggerFunction_time.valueChanged.connect(self.update_image_processing_para)

        self.ui.btn_missEventVideoSaveModel.clicked.connect(self.update_image_processing_para)
        self.ui.spb_missEventSavePreFrames.valueChanged.connect(self.update_image_processing_para)

        """背景图片相关"""
        self.ui.btn_backgroundExtract.clicked.connect(self.btn_backgroundExtract_function)
        """Capture  ROI 模块"""
        self.btn_captureROI_view_state = False
        self.ui.btn_captureROI_view.clicked.connect(self.btn_captureROI_view_function)
        self.ui.spb_captureROI_X.valueChanged.connect(self.update_image_processing_para)
        self.ui.spb_captureROI_Y.setEnabled(False)
        self.ui.spb_captureROI_width.valueChanged.connect(self.update_image_processing_para)
        self.ui.spb_captureROI_height.setEnabled(False)
        
        """Cell Flow Through ROI 模块"""
        self.btn_cellFlowThroughROI_view_state = False
        self.ui.btn_cellFlowThroughROI_view.clicked.connect(self.btn_cellFlowThroughROI_view_function)
        self.ui.spb_cellFlowThroughROI_X.valueChanged.connect(self.update_image_processing_para)
        self.ui.spb_cellFlowThroughROI_Y.valueChanged.connect(self.update_image_processing_para)
        self.ui.spb_cellFlowThroughROI_width.valueChanged.connect(self.update_image_processing_para)
        self.ui.spb_cellFlowThroughROI_height.valueChanged.connect(self.update_image_processing_para)
        """Trapped ROI 模块"""
        self.btn_trappedROI_view_state = False
        self.ui.btn_trappedROI_view.clicked.connect(self.btn_trappedROI_view_function)
        self.ui.spb_trappedROI_X.valueChanged.connect(self.update_image_processing_para)
        self.ui.spb_trappedROI_Y.valueChanged.connect(self.update_image_processing_para)
        self.ui.spb_trappedROI_width.valueChanged.connect(self.update_image_processing_para)
        self.ui.spb_trappedROI_height.valueChanged.connect(self.update_image_processing_para)
        """Sort ROI 模块"""
        self.btn_sortROI_view_state = False
        self._mf_sort_view_has_result = False
        self._mf_sort_keyframe_labels("等待分选", "启动 Auto Sort 后，在 Sort ROI 有判定结果时更新。")
        self.ui.btn_sortROI_view.clicked.connect(self.btn_sortROI_view_function)
        self.ui.spb_sortROI_X.valueChanged.connect(self.update_image_processing_para)
        self.ui.spb_sortROI_Y.valueChanged.connect(self.update_image_processing_para)
        self.ui.spb_sortROI_width.valueChanged.connect(self.update_image_processing_para)
        self.ui.spb_sortROI_height.valueChanged.connect(self.update_image_processing_para)
        """sCMOS Function Measurement ROI 模块"""
        """Collected ROI 模块"""
        self.btn_collectedROI_view_state = False
        self.ui.btn_collectedROI_view.clicked.connect(self.btn_collectedROI_view_function)
        self.ui.spb_collectedROI_X.valueChanged.connect(self.update_image_processing_para)
        self.ui.spb_collectedROI_Y.valueChanged.connect(self.update_image_processing_para)
        self.ui.spb_collectedROI_width.valueChanged.connect(self.update_image_processing_para)
        self.ui.spb_collectedROI_height.valueChanged.connect(self.update_image_processing_para)

        """Binary ROI 模块"""
        self.ui.spb_threshold_Bi.valueChanged.connect(self.update_image_processing_para)

        """Trigger Control 模块"""

        self.ui.btn_triggerCapture.setEnabled(False)
        self.ui.btn_autoSort.setEnabled(False)
        self.ui.btn_triggerRelease.setEnabled(False)
        self.ui.btn_triggerFunction.setEnabled(False)
        self.ui.btn_triggerCapture.clicked.connect(self.btn_triggerCapture_function)    # Trigger单片机发送信号的按钮连接
        self.ui.btn_autoSort.clicked.connect(self.btn_autoSort_function)
        self.ui.btn_triggerRelease.clicked.connect(self.btn_triggerRelease_function)
        self.ui.btn_triggerFunction.clicked.connect(self.slot_btn_triggerFunction_function)
                
        #单片机信号发生变化时更新子线程的参数
        self.ui.spb_triggerCapture_time.valueChanged.connect(self.updata_MCU_tirgger_para)
        self.ui.spb_triggerSort_time.valueChanged.connect(self.updata_MCU_tirgger_para)
        self.ui.spb_triggerRelease_time.valueChanged.connect(self.updata_MCU_tirgger_para)
        self.ui.spb_triggerFunction_time.valueChanged.connect(self.updata_MCU_tirgger_para)
           
        """Image Processing Settings 模块"""
        self.ui.spb_trapFrames.setEnabled(False)
        self.ui.spb_trapBalance_Time.setEnabled(False)
        self.ui.spb_sortFrames.setEnabled(False)
        self.ui.spb_collectFrames.setEnabled(False)
        self.ui.spb_maxArea.setEnabled(False)
        self.ui.spb_minArea.setEnabled(False)       
        self.ui.btn_runScreenCell_continue.setEnabled(False)
        self.ui.btn_runScreenCell_single.setEnabled(False)
        self.ui.chb_isTarget.setChecked(False)

        self.ui.spb_fastCamera_displayGray_max.valueChanged.connect(self.update_image_processing_para)
        #self.ui.spb_fastCamera_displayGray_max.valueChanged.connect(self.spb_fastCamera_displayGray_max_function)
        self.ui.spb_fastCamera_displayGray_max.valueChanged.connect(self.update_image_processing_para)
        self.ui.btn_enterImageProcessingModel.setEnabled(False)
        self.ui.btn_enterImageProcessingModel.clicked.connect(self.btn_enterImageProcessingModel_function)
        self.ui.spb_minArea.valueChanged.connect(self.update_image_processing_para)
        self.ui.spb_maxArea.valueChanged.connect(self.update_image_processing_para)
        self.ui.spb_sortFrames.valueChanged.connect(self.update_image_processing_para)
        self.ui.spb_collectFrames.valueChanged.connect(self.update_image_processing_para)
        self.ui.spb_trapFrames.valueChanged.connect(self.update_image_processing_para)
        self.ui.spb_trapFrames.valueChanged.connect(self.updata_MCU_tirgger_para)
        self.ui.spb_trapBalance_Time.valueChanged.connect(self.updata_MCU_tirgger_para)
        self.ui.chb_isTarget.toggled.connect(self.updata_MCU_tirgger_para)
        
        # 发送参数
        # 将Image trigger的按钮和函数连接
        self.ui.btn_recountCell_number.clicked.connect(self.btn_recountCell_number_function)
        self.ui.btn_saveROIImage.clicked.connect(self.btn_saveROIImage_function)
        self.ui.btn_runScreenCell_continue.clicked.connect(self.btn_runScreenCell_continue_function)
        self.ui.btn_runScreenCell_single.clicked.connect(self.slot_btn_runScreenCell_single_function)

        # 导出roi的处理参数
        self.ui.btn_exportROIData.clicked.connect(self.btn_exportROIData_function)
        self.ui.spb_roiDataNumber.setStyleSheet("QSpinBox::up-button { width: 0px; } ""QSpinBox::down-button { width: 0px; }") # 取消增减按钮
        self.ui.spb_roiDataNumber.setEnabled(False)
        """Rinse Channel 模块"""
        self.btn_rinseChannelCapture_state    = False
        self.btn_rinseChannelSort_state       = False
        self.btn_rinseChannelRelease_state    = False
        self.btn_enterRinseChannelModel_state = False
        self.ui.btn_enterRinseChannelModel.setEnabled(False)
        self.ui.btn_rinseChannelSort.setEnabled(False)
        self.ui.btn_rinseChannelCapture.setEnabled(False)
        self.ui.btn_rinseChannelRelease.setEnabled(False)
        self.ui.btn_rinseChannelSort.clicked.connect(self.btn_rinseChannelSort_function)
        self.ui.btn_rinseChannelCapture.clicked.connect(self.btn_rinseChannelCapture_function)
        self.ui.btn_rinseChannelRelease.clicked.connect(self.btn_rinseChannelRelease_function)
        self.ui.btn_enterRinseChannelModel.clicked.connect(self.btn_enterRinseChannelModel_function)

        self.ui.lb_none.setVisible(False)

    def _init_system_state(self):
        """微流控的计数、线程句柄、高速相机和串口枚举、ROI 记录（原 __init__ 里的这一段）。"""
        # 初始化统计细胞ID和个数
        self.cell_ID = 0                   # 用来记录是哪次细胞的
        self.totalNumb_capture = 0
        self.totalNumb_trapped = 0
        self.trappedCell_miss  = 0
        self.totalNumb_relese = 0
        self.totalNumb_sort = 0
        self.sortCell_miss = 0
        self.totalNumb_functionMeasurement_start = 0
        self.totalNumb_functionMeasurement_end = 0
        self.functionMeasurement_start_miss = 0
        self.functionMeasurement_end_miss = 0
        self.totalNumb_collected = 0       
        self.collectedCell_miss  = 0
        # 初始化串口和相机的变量
        self.portName = []
        self.cameraList = []
        #初始化相机和单片机线程
        self.FastCameraThread = None
        self.MCUTriggerThread = None
        self.sCMOSCameraThread = None
        # 旧版设备关闭必须等实际 worker finished 后才释放引用；否则 Qt 会在
        # 原生 SDK 仍占用句柄时销毁 QThread，下一次连接可能与旧调用并发。
        self._legacy_camera_stop_pending = None
        self._legacy_camera_stop_bridge = None
        self._legacy_camera_refresh_thread = None
        self._legacy_camera_refresh_worker = None
        self._legacy_camera_refresh_bridge = None
        self._mcu_stop_pending = None
        self._mcu_connected_thread = None
        self._mcu_stop_bridge = None
        #sCMOS 连接按钮初始化
        "sCMOS图像处理的相关参数预设"
        self.sCMOS_gaussianKernel = 7
        self.sCMOS_gaussBlurSigma = 0.8
        self.sCMOS_morphologyKernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (15,15)) #椭圆形核
        self.sCMOS_openTimes = 1
        self.sCMOS_closeTimes = 1
        self.sCMOS_minArea = 3000
        self.sCMOS_Bi_threshold = 150
        self.function_min_delta_lenth = 1
        self.function_max_delta_lenth = 1000
        self.functionROI_X = 0
        self.functionROI_Y = 0
        self.functionROI_width = 70
        self.functionROI_height = 70
        #设置基于图像分析的Trigger模块的状态
        self.btn_enterImageProcessingModel_state   = False
        self.btn_runScreenCell_continue_state      = False
        self.btn_runScreenCell_single_state        = False
        self._legacy_trigger_release_sort_time = 1  # archived value only, never submitted to MCU
        self._mf_auto_run_id = 0
        self._mf_capture_held = False
        self._mf_capture_pulse_pending = False
        self._mf_held_has_roi_id = False
        self._mf_manual_release_pending = None
        self._mf_sort_state = "idle"
        self._mf_auto_sort_blocked = False
        self.btn_saveROIImage_state                = False
        self.clouseVideoSivingModel     = False
        # 提取背景图片按钮状态
        self.btn_backgroundExtract_state = False
        self.index_number = 0  #初始化显示图像的索引，根据索引每次显示对应的ROI的背景差值图

        self.index_sCMOS_number = 0 #用于间隔保存显示sCMOS的二值化图像
        self.sCMOS_ROI_Bg = None #用于储存sCMOS的ROI的背景图像，由capture trigger信号触发，当信号发生时，将当前帧的前第5帧的ROI图像（深拷贝）作为背景图，每次促发capture信号都更新

        # 立即执行一次扫描
        self.btn_refresh_camera_function()
        
        #统计ROI图像处理的参数
        #初始化统一数据的队列
        self.roi_data_queue = deque(maxlen = 50000) #限制最大的队列数量3W个
        #初始化文件保存目录
        "这个应该放在保存数据的数组中"
        #保存的文件夹名字
        self.output_dir = Path(os.path.dirname(__file__)) / (str(time.strftime("%Y%m%d")) + "ROI_recordData")
        self.output_dir.mkdir(exist_ok=True)
        self.btn_exportROIData_state = False
        self.lock = Lock()  # 创建一个线程锁
        self._roi_export_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="roi-csv-writer")
        self._roi_export_future = None
        self._roi_image_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="roi-image-writer")
        self.signal_roi_export_finished.connect(self._on_roi_export_finished)

    def _content_widget(self):
        """窗口内容容器：关窗进入最终保存阶段时整体禁用（``_build_content`` 建的那一层）。"""
        return self.cellsorting_content_widget

    def _close_system_requested(self):
        """关窗第一次进入时最先调用：在短锁里关掉单片机线程“接受新一轮”的开关。

        不碰 Qt 对象、不等串口，所以关闭标志一置位，准入就已经关了（方案第二步第 4 项）。
        没连单片机（或线程已收尾）时什么都不做。
        """
        worker = getattr(getattr(self, "MCUTriggerThread", None), "worker", None)
        close_admission = getattr(worker, "close_admission", None)
        if close_admission is not None:
            close_admission()

    def _close_system_quiesce(self):
        """置位关闭标志之后调用：断开会带来迟到操作的三条连接、关掉筛选、让图像处理收到最后的 -1。

        1. 断开识别结果到单片机线程的 ``signal_finishROIProcessing``、``signal_isTarget``，以及单片机线程到
           图像处理的 ``signal_setImageProcessingWay_MCUThread``。Qt 5.15 投递排队调用时在接收方的信号槽锁里
           先查连接还在不在，``disconnect()`` 也要拿这把锁：断开返回之后单片机线程再也投递不了新的模式切换，
           之前已投递的都排在下面这个 -1 前面，-1 一定是图像处理收到的最后一个模式；
        2. 筛选开着就照两个筛选按钮的“停止”分支关掉；
        3. 不论筛选开没开，最后都经 ``signal_setImageProcessingWay_UIThread`` 发一次 -1。
        没接过的连接跳过，不抛错。
        """
        mcu_worker = getattr(getattr(self, "MCUTriggerThread", None), "worker", None)
        processor = getattr(getattr(self, "FastCameraThread", None), "image_processor", None)
        result_slot = getattr(mcu_worker, "slot_finish_auto_ROI_processing", None)
        if result_slot is not None:
            _disconnect_signal_slot(processor, "signal_finish_auto_ROI_processing", result_slot)
        mode_slot = getattr(processor, "slot_set_auto_processing_way", None)
        if mode_slot is not None:
            _disconnect_signal_slot(mcu_worker, "signal_set_auto_processing_way", mode_slot)
        result_slot = getattr(mcu_worker, "slot_finish_ROI_processing", None)
        if result_slot is not None:
            _disconnect_signal_slot(self, "signal_isTarget", result_slot)
            _disconnect_signal_slot(processor, "signal_finishROIProcessing", result_slot)
        mode_slot = getattr(processor, "slot_set_image_processing_way", None)
        if mode_slot is not None:
            _disconnect_signal_slot(mcu_worker, "signal_setImageProcessingWay_MCUThread", mode_slot)
        # 关掉连续/单次筛选（各自的停止分支）。一个出错不能挡住后面的 -1。
        for state_name, stop in (
            ("btn_runScreenCell_continue_state", MainWindow.btn_runScreenCell_continue_function),
            ("btn_runScreenCell_single_state", MainWindow.slot_btn_runScreenCell_single_function),
        ):
            if getattr(self, state_name, False):
                try:
                    stop(self)
                except Exception as exc:
                    print(f"关窗时关闭筛选失败（{state_name}）: {exc}")
        if self._mf_sort_state == "running":
            self._mf_change_run(0)
        # The legacy camera slot intentionally ignores untagged events once a tagged session exists.
        self._mf_auto_run_id += 1
        self.signal_mf_auto_stop_roi.emit(self._mf_auto_run_id, -1)
        self.signal_setImageProcessingWay_UIThread.emit(-1)

    def _close_system_begin(self):
        """关窗一开始停高速相机显示定时器（原 closeEvent 里的这一段）。"""
        legacy_display_timer = getattr(self, "legacy_display_timer", None)
        if legacy_display_timer is not None:
            legacy_display_timer.stop()

    def _system_busy_threads(self):
        """关窗时还要等的高速相机枚举线程：看引用是否已清空，引用在完成回调里才清空。"""
        return (getattr(self, "_legacy_camera_refresh_thread", None),)

    def _close_system_workers(self):
        """请求单片机和高速相机 worker 停止，返回是否还有没结束的（原 closeEvent 里的这一段）。"""
        # 旧版相机/MCU 也必须走 worker 内部收尾；GUI 不得 wait() 原生线程。
        legacy_pending = False
        if self.MCUTriggerThread is not None:
            if self.MCUTriggerThread.isRunning():
                self._request_mcu_stop()
                legacy_pending = True
            elif self._mcu_stop_pending is None:
                # A thread can finish between two GUI turns. Release the
                # facade only after Qt has reported that it is finished.
                self._on_mcu_finished(self.MCUTriggerThread)
        if self.FastCameraThread is not None and self.FastCameraThread.isRunning():
            self._request_legacy_camera_stop()
            legacy_pending = True
        if (
            getattr(self, "_mcu_stop_pending", None) is not None
            or getattr(self, "_legacy_camera_stop_pending", None) is not None
        ):
            legacy_pending = True
        return legacy_pending

    def _close_system_final(self):
        """接受关闭前关掉两个 ROI 写盘线程池（原 closeEvent 里的这一段）。"""
        for executor in (
            getattr(self, "_roi_export_executor", None),
            getattr(self, "_roi_image_executor", None),
        ):
            if executor is not None:
                try:
                    executor.shutdown(wait=False, cancel_futures=True)
                except TypeError:
                    executor.shutdown(wait=False)

    def _system_heartbeat_operation(self):
        """卡顿日志：高速相机枚举进行中（原 _runtime_heartbeat 里 daq_refresh 和 daq_test 之间的判断）。"""
        if getattr(self, "_legacy_camera_refresh_thread", None) is not None:
            return "legacy_camera_refresh"
        return None

    def _system_heartbeat_queues(self):
        """卡顿日志里微流控的队列计数（原 _runtime_heartbeat 里的这 4 项）。"""
        return {
            "legacy_camera": int(getattr(self, "FastCameraThread", None) is not None),
            "mcu": int(getattr(self, "MCUTriggerThread", None) is not None),
            "legacy_camera_refresh": int(
                getattr(self, "_legacy_camera_refresh_thread", None) is not None
            ),
            "recognition_dropped": int(
                getattr(getattr(getattr(self, "FastCameraThread", None), "image_processor", None),
                        "dropped_frame_count", 0)
            ),
        }

    """def spb_fastCamera_displayGray_max_function(self):
        #更新灰度值，用于保存fastCamera的图像
        self.signal_updataFastCamera_maxGray.emit(self.ui.spb_fastCamera_displayGray_max.value())
        print("11111111")"""

    # ---- 系统参数：配置 system_settings 段里的 51 项微流控参数（SimMainWindow 的钩子） ----
    # 参数文件（lastConfiguration.json）和 Save/Load 按钮的实现已拿掉：启动设置由基类从本机配置读，
    # Save/Load 按钮由基类实现；这里只负责“解析、应用、收集”三件事，不碰文件、不弹窗。
    def _system_param_keys(self):
        """51 项参数在旧参数文件里的全部键名（含旧键名），按参数表的顺序，给旧格式识别用。"""
        return _SYSTEM_PARAM_KEYS

    def _system_settings_checker(self):
        """不依赖窗口的检查函数：``raw -> 错误列表``（启动检查和迁移命令也用同一张参数表）。"""
        return _microfluidics_settings_errors

    def _validate_system_settings(self, raw):
        """检查并解析 51 项参数，返回 ``(解析结果, 错误列表)``；有错误就整份拒绝（解析结果为 None）。

        只解析：不碰控件、不发信号。选项来自设备枚举的下拉框（高速相机、单片机串口）的序号，保存的值
        不在当前枚举结果里时，沿用现有读取代码的做法——应用时 ``setCurrentIndex`` 越界会落到 -1（不选），
        不算错误，所以这里不再另行检查。
        """
        parsed, errors = parse_microfluidics_settings(raw)
        if errors:
            return None, errors
        return parsed, []

    def _apply_system_settings(self, parsed):
        """把 ``_validate_system_settings`` 的解析结果设到控件和属性上；只做 setValue、setCurrentIndex 和赋值。

        顺序和防回环标志照原来的 ``load_configure_settings``。每改一个值控件照旧发一次参数（现状，不屏蔽信号），
        最后再主动发一次。解析已保证类型和范围，这里不会因为数值抛错。
        """
        ui = self.ui
        previous_loading_state = bool(getattr(self, "_loading_configure_settings", False))
        self._loading_configure_settings = True
        try:
            # Hardware Connection 模块
            ui.cmb_fastCamera.setCurrentIndex(parsed['cmb_fastCamera'])
            # Legacy config stores only an unstable row index. The SMC Port
            # is restored by name in the serial discovery callback instead.
            ui.spb_ringBufferCapacity.setValue(parsed['spb_ringBufferCapacity'])
            # Camera Settings 模块 Fast Camera
            ui.spb_pixelWidth.setValue(parsed['spb_pixelWidth'])
            ui.spb_pixelHeight.setValue(parsed['spb_pixelHeight'])
            ui.spb_exposureTime.setValue(parsed['spb_exposureTime'])
            ui.spb_cameraGain.setValue(parsed['spb_cameraGain'])
            ui.spb_frameRate.setValue(parsed['spb_frameRate'])
            ui.spb_preTriggerBuffer.setValue(parsed['spb_preTriggerBuffer'])
            ui.spb_postTriggerBuffer.setValue(parsed['spb_postTriggerBuffer'])
            ui.spb_missEventSavePreFrames.setValue(parsed['spb_missEventSavePreFrames'])
            ui.spb_fastCamera_displayGray_max.setValue(parsed['spb_fastCamera_displayGray_max'])
            # Camera Settings 模块 sCMOS（只有两项缓冲帧数属于微流控）
            ui.spb_sCMOS_preTriggerBuffer.setValue(parsed['spb_sCMOS_preTriggerBuffer'])
            ui.spb_sCMOS_postTriggerBuffer.setValue(parsed['spb_sCMOS_postTriggerBuffer'])
            # Capture ROI 模块
            ui.spb_captureROI_X.setValue(parsed['spb_captureROI_X'])
            ui.spb_captureROI_Y.setValue(parsed['spb_captureROI_Y'])
            ui.spb_captureROI_width.setValue(parsed['spb_captureROI_width'])
            ui.spb_captureROI_height.setValue(parsed['spb_captureROI_height'])
            # Trapped ROI 模块
            ui.spb_trappedROI_X.setValue(parsed['spb_trappedROI_X'])
            ui.spb_trappedROI_Y.setValue(parsed['spb_trappedROI_Y'])
            ui.spb_trappedROI_width.setValue(parsed['spb_trappedROI_width'])
            ui.spb_trappedROI_height.setValue(parsed['spb_trappedROI_height'])
            # Sort ROI 模块
            ui.spb_sortROI_X.setValue(parsed['spb_sortROI_X'])
            ui.spb_sortROI_Y.setValue(parsed['spb_sortROI_Y'])
            ui.spb_sortROI_width.setValue(parsed['spb_sortROI_width'])
            ui.spb_sortROI_height.setValue(parsed['spb_sortROI_height'])
            # Function Measurement ROI 模块（没有控件，赋给属性；旧键名的回退已在解析时做完）
            self.functionROI_X = parsed['spb_sCMOS_functionROI_X']
            self.functionROI_Y = parsed['spb_sCMOS_functionROI_Y']
            self.functionROI_width = parsed['spb_sCMOS_functionROI_width']
            self.functionROI_height = parsed['spb_sCMOS_functionROI_height']
            # Cell Flow Through（Release）ROI 模块
            ui.spb_cellFlowThroughROI_X.setValue(parsed['spb_releaseROI_X'])
            ui.spb_cellFlowThroughROI_Y.setValue(parsed['spb_releaseROI_Y'])
            ui.spb_cellFlowThroughROI_width.setValue(parsed['spb_releaseROI_width'])
            ui.spb_cellFlowThroughROI_height.setValue(parsed['spb_releaseROI_height'])
            # Collected Cells ROI 模块
            ui.spb_collectedROI_X.setValue(parsed['spb_collectedCellsROI_X'])
            ui.spb_collectedROI_Y.setValue(parsed['spb_collectedCellsROI_Y'])
            ui.spb_collectedROI_width.setValue(parsed['spb_collectedCellsROI_width'])
            ui.spb_collectedROI_height.setValue(parsed['spb_collectedCellsROI_height'])
            # Trigger Control 模块
            ui.spb_triggerCapture_time.setValue(parsed['spb_triggerCapture_time'])
            self._legacy_trigger_release_sort_time = parsed['spb_triggerReleaseSort_time']
            ui.spb_triggerSort_time.setValue(parsed['spb_triggerSort_time'])
            ui.spb_triggerRelease_time.setValue(parsed['spb_triggerRelease_time'])
            ui.spb_triggerFunction_time.setValue(parsed['spb_triggerFunction_time'])
            # Image Processing Settings 模块
            ui.spb_minArea.setValue(parsed['spb_minArea'])
            ui.spb_maxArea.setValue(parsed['spb_maxArea'])
            self.function_min_delta_lenth = parsed['spb_minLenth']
            self.function_max_delta_lenth = parsed['spb_maxLenth']
            morphology_size = parsed['spb_sCMOS_morphologyKernel_size']
            self.sCMOS_Bi_threshold = parsed['spb_threshold_Bi_sCMOS']
            self.sCMOS_openTimes = parsed['spb_sCMOS_openTimes']
            self.sCMOS_closeTimes = parsed['spb_sCMOS_closeTimes']
            self.sCMOS_morphologyKernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (morphology_size, morphology_size))
            self.sCMOS_minArea = parsed['spb_sCMOS_minArea']
            ui.spb_trapFrames.setValue(parsed['spb_trapFrames'])
            ui.spb_trapBalance_Time.setValue(parsed['spb_trapBalance_Time'])
            ui.spb_sortFrames.setValue(parsed['spb_sortFrames'])
            ui.spb_collectFrames.setValue(parsed['spb_collectFrames'])
            # Binary ROI 模块
            ui.spb_threshold_Bi.setValue(parsed['spb_threshold_Bi'])
            self.update_image_processing_para()
        finally:
            self._loading_configure_settings = previous_loading_state

    def _collect_system_settings(self):
        """生成配置快照时的当前 57 项参数：键名用参数表里的现名，顺序同参数表。

        不写旧键名、SIM 相机界面值、保存路径和 ``sim_control``（它们属于配置的别的段）。
        结果能通过 ``parse_microfluidics_settings`` 并解析回同样的值。
        """
        ui = self.ui
        return {
            # Hardware Connection 模块
            'spb_ringBufferCapacity': ui.spb_ringBufferCapacity.value(),
            'cmb_fastCamera': ui.cmb_fastCamera.currentIndex(),
            'cmb_singleChip': ui.cmb_singleChip.currentIndex(),
            # Camera Settings 模块 Fast Camera
            'spb_pixelWidth': ui.spb_pixelWidth.value(),
            'spb_pixelHeight': ui.spb_pixelHeight.value(),
            'spb_exposureTime': ui.spb_exposureTime.value(),
            'spb_cameraGain': ui.spb_cameraGain.value(),
            'spb_frameRate': ui.spb_frameRate.value(),
            'spb_preTriggerBuffer': ui.spb_preTriggerBuffer.value(),
            'spb_postTriggerBuffer': ui.spb_postTriggerBuffer.value(),
            'spb_missEventSavePreFrames': ui.spb_missEventSavePreFrames.value(),
            'spb_fastCamera_displayGray_max': ui.spb_fastCamera_displayGray_max.value(),
            # Camera Settings 模块 sCMOS（只有两项缓冲帧数属于微流控）
            'spb_sCMOS_preTriggerBuffer': ui.spb_sCMOS_preTriggerBuffer.value(),
            'spb_sCMOS_postTriggerBuffer': ui.spb_sCMOS_postTriggerBuffer.value(),
            # Capture ROI 模块
            'spb_captureROI_X': ui.spb_captureROI_X.value(),
            'spb_captureROI_Y': ui.spb_captureROI_Y.value(),
            'spb_captureROI_width': ui.spb_captureROI_width.value(),
            'spb_captureROI_height': ui.spb_captureROI_height.value(),
            # Trapped ROI 模块
            'spb_trappedROI_X': ui.spb_trappedROI_X.value(),
            'spb_trappedROI_Y': ui.spb_trappedROI_Y.value(),
            'spb_trappedROI_width': ui.spb_trappedROI_width.value(),
            'spb_trappedROI_height': ui.spb_trappedROI_height.value(),
            # Sort ROI 模块
            'spb_sortROI_X': ui.spb_sortROI_X.value(),
            'spb_sortROI_Y': ui.spb_sortROI_Y.value(),
            'spb_sortROI_width': ui.spb_sortROI_width.value(),
            'spb_sortROI_height': ui.spb_sortROI_height.value(),
            # Function Measurement ROI 模块
            'spb_sCMOS_functionROI_X': self.functionROI_X,
            'spb_sCMOS_functionROI_Y': self.functionROI_Y,
            'spb_sCMOS_functionROI_width': self.functionROI_width,
            'spb_sCMOS_functionROI_height': self.functionROI_height,
            # Release ROI 模块
            'spb_releaseROI_X': ui.spb_cellFlowThroughROI_X.value(),
            'spb_releaseROI_Y': ui.spb_cellFlowThroughROI_Y.value(),
            'spb_releaseROI_width': ui.spb_cellFlowThroughROI_width.value(),
            'spb_releaseROI_height': ui.spb_cellFlowThroughROI_height.value(),
            # Collected Cells ROI 模块
            'spb_collectedCellsROI_X': ui.spb_collectedROI_X.value(),
            'spb_collectedCellsROI_Y': ui.spb_collectedROI_Y.value(),
            'spb_collectedCellsROI_width': ui.spb_collectedROI_width.value(),
            'spb_collectedCellsROI_height': ui.spb_collectedROI_height.value(),
            # Trigger Control 模块
            'spb_triggerCapture_time': ui.spb_triggerCapture_time.value(),
            'spb_triggerReleaseSort_time': self._legacy_trigger_release_sort_time,
            'spb_triggerSort_time': ui.spb_triggerSort_time.value(),
            'spb_triggerRelease_time': ui.spb_triggerRelease_time.value(),
            'spb_triggerFunction_time': ui.spb_triggerFunction_time.value(),
            # Image Processing Settings 模块
            'spb_trapFrames': ui.spb_trapFrames.value(),
            'spb_trapBalance_Time': ui.spb_trapBalance_Time.value(),
            'spb_sortFrames': ui.spb_sortFrames.value(),
            'spb_collectFrames': ui.spb_collectFrames.value(),
            'spb_minArea': ui.spb_minArea.value(),
            'spb_maxArea': ui.spb_maxArea.value(),
            'spb_minLenth': self.function_min_delta_lenth,
            'spb_maxLenth': self.function_max_delta_lenth,
            'spb_threshold_Bi_sCMOS': self.sCMOS_Bi_threshold,
            'spb_sCMOS_morphologyKernel_size': self.sCMOS_morphologyKernel.shape[0],
            'spb_sCMOS_openTimes': self.sCMOS_openTimes,
            'spb_sCMOS_closeTimes': self.sCMOS_closeTimes,
            'spb_sCMOS_minArea': self.sCMOS_minArea,
            # Binary ROI 模块
            'spb_threshold_Bi': ui.spb_threshold_Bi.value(),
        }

    #保存实验参数TXT
    def btn_saveExperimentInfo_function(self):
        # 关窗开始后不再写新文件。
        if _window_closing(self):
            return
        # 获取文本内容
        text = self.ui.pte_experiment_infomation.toPlainText()

        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-4]  # 去掉最后三位微秒，保留到毫秒
        folder_name = str(time.strftime("%Y%m%d"))+"_video"
        # 创建日期文件夹
        try:
            # 创建日期文件夹（如果不存在）
            os.makedirs(folder_name, exist_ok=True)
            
            # 构建完整文件路径
            filename = f"experiment_info_{timestamp}.txt"
            file_path = os.path.join(folder_name, filename)
            
            # 写入文件（使用UTF-8编码）
            with open(file_path, 'w', encoding='utf-8') as f:
                f.write(text)
                
            print(f"实验信息已成功保存到: {file_path}")
            
            # 如果需要，可以在这里添加成功提示框
            # QMessageBox.information(self, "保存成功", f"实验信息已保存到:\n{file_path}")
            
        except Exception as e:
            print(f"保存实验信息时出错: {str(e)}")

            # 如果需要，可以在这里添加错误提示框
            # QMessageBox.critical(self, "保存失败", f"保存文件时出错:\n{str(e)}")
    # 图像处理区域的模块 
    
    # ROI细胞筛选
    def btn_enterImageProcessingModel_function(self):
        """管理图像处理模块"""
        if self.btn_enterImageProcessingModel_state:
           self.FastCameraThread.camera_worker.enterImageProcessor_state = False  #退出图像识别的筛选模式
           self.btn_enterImageProcessingModel_state = False
           self.ui.btn_enterImageProcessingModel.setStyleSheet("background-color: #E1E1E1")
           self.ui.spb_maxArea.setEnabled(False)
           self.ui.spb_minArea.setEnabled(False)

           self.ui.spb_trapFrames.setEnabled(False)
           self.ui.spb_trapBalance_Time.setEnabled(False)
           self.ui.spb_sortFrames.setEnabled(False)
           self.ui.spb_collectFrames.setEnabled(False)
           self.ui.btn_runScreenCell_single.setEnabled(False)
           self.ui.btn_runScreenCell_continue.setEnabled(False)  
                  
           if self.btn_runScreenCell_continue_state:
               self.btn_runScreenCell_continue_function()
           if self.btn_runScreenCell_single_state:
               self.slot_btn_runScreenCell_single_function()
           if self._mf_sort_state == "running":
               self._mf_change_run(0)
           self._mf_update_auto_sort_button()
        else:
            # 关窗开始后不再进入识别筛选模式；已在模式里的照常退出（上一支是停止类）。
            if _window_closing(self):
                return
            self.FastCameraThread.camera_worker.enterImageProcessor_state = True  #进入图像识别的筛选模式
            self.btn_enterImageProcessingModel_state = True
            self.ui.btn_enterImageProcessingModel.setStyleSheet("background-color: #4EEE94")
            self._mf_render_run(0)
            self.ui.spb_maxArea.setEnabled(True)
            self.ui.spb_minArea.setEnabled(True)
            self.ui.spb_trapFrames.setEnabled(True)
            self.ui.spb_trapBalance_Time.setEnabled(True)
            self.ui.spb_sortFrames.setEnabled(True)
            self.ui.spb_collectFrames.setEnabled(True)

    def _mf_auto_sort_can_start(self):
        return (
            self._mf_sort_state == "idle" and self._mf_capture_held
            and not self._mf_auto_sort_blocked
            and not self._mf_capture_pulse_pending
            and self.btn_enterImageProcessingModel_state
            and self.FastCameraThread is not None
            and self.FastCameraThread.isRunning()
            and self._legacy_camera_stop_pending is None
            and self._mf_manual_release_pending is None
            and not self.btn_enterRinseChannelModel_state
            and not self.btn_runScreenCell_single_state and not self.btn_runScreenCell_continue_state
            and MainWindow._mcu_manual_ready(self)
            and not _window_closing(self)
        )

    def _mf_update_auto_sort_button(self):
        running = self._mf_sort_state == "running"
        stopping = self._mf_sort_state == "stopping"
        button = self.ui.btn_autoSort
        button.setText("Stop Sort" if running else "Stopping…" if stopping else "Auto Sort")
        button.setStyleSheet("background-color: #4EEE94" if running else "background-color: #E1E1E1")
        button.setEnabled(not _window_closing(self) and (running or self._mf_auto_sort_can_start()))
        button.setToolTip("分选当前保持的细胞，命中 Sort ROI 后才触发 Sort")

    def _mf_render_run(self, mode):
        self.btn_runScreenCell_single_state = mode == 1
        self.btn_runScreenCell_continue_state = mode == 2
        # A completed Capture remains available for optional Auto Sort, but
        # must not prevent the operator from explicitly starting another Run.
        # Valve/serial uncertainty, finite-pulse and sorting guards still apply.
        allow_run = (self.btn_enterImageProcessingModel_state and not _window_closing(self)
                     and not self._mf_auto_sort_blocked and self._mf_manual_release_pending is None
                     and self._mf_sort_state == "idle")
        for button, active in ((self.ui.btn_runScreenCell_single, mode == 1),
                               (self.ui.btn_runScreenCell_continue, mode == 2)):
            button.setStyleSheet("background-color: #4EEE94" if active else "background-color: #E1E1E1")
            button.setEnabled(allow_run and (active or (mode == 0 and not self._mf_capture_pulse_pending)))
            if self._mf_auto_sort_blocked:
                tip = "阀状态未确认，请核实并人工放行"
            elif self._mf_capture_pulse_pending and not active:
                tip = "等待当前捕获脉冲结束"
            elif active:
                tip = "点击停止当前筛选"
            elif self._mf_capture_held:
                tip = "本轮已结束，可手动再次启动、Release 或 Auto Sort"
            else:
                tip = "检测到捕获后结束本轮，不会自动释放或开启下一轮"
            button.setToolTip(tip)
        processor = getattr(getattr(self, "FastCameraThread", None), "image_processor", None)
        if processor is not None:
            processor.singleRun = mode == 1
        self._mf_update_auto_sort_button()
        if self._mf_sort_state != "idle":
            for button in (self.ui.btn_triggerCapture, self.ui.btn_triggerRelease,
                           self.ui.btn_enterRinseChannelModel):
                button.setEnabled(False)

    def _mf_change_run(self, mode):
        """Only the current session may turn ROI results into valve commands."""
        if mode == 3:
            if not self._mf_auto_sort_can_start():
                return
        elif mode and (_window_closing(self) or self._mf_auto_sort_blocked
                       or self._mf_capture_pulse_pending or self._mf_manual_release_pending
                       or self._mf_sort_state != "idle" or self.btn_runScreenCell_single_state
                       or self.btn_runScreenCell_continue_state):
            return
        if mode and getattr(self, "_offline_wiener_thread", None) is not None:
            print("自动筛选启动已阻止：正在离线 Wiener 重建。")
            return
        self._mf_auto_run_id += 1
        worker = getattr(getattr(self, "MCUTriggerThread", None), "worker", None)
        if worker is not None:
            # A thread-safe admission check only: revoke queued results before yielding to Qt.
            worker.advance_auto_admission(self._mf_auto_run_id)
        if mode == 3:
            self._mf_sort_state = "running"
            self._mf_sort_view_has_result = False
            self._mf_sort_keyframe_labels("待判定", "等待本轮 Sort ROI 判定，不显示上轮关键帧。")
            self.ui.lb_sortROI_state.setText("待判定")
            self.ui.lb_sortROI_state.setToolTip("等待本轮 Sort ROI 判定")
            if not self._mf_held_has_roi_id:
                # Manual Capture has no Capture ROI record; allocate once for its sorting records.
                self.cell_ID += 1
                self._mf_held_has_roi_id = True
            self.ui.lb_autoSortStatus.setText("自动分选中")
        elif mode in (1, 2):
            # Retain an earlier held cell/ID until an actual new Capture ROI hit.
            # Stopping a new Run before a hit must not discard the held cell.
            if not self._mf_capture_held:
                self._mf_held_has_roi_id = False
            self.ui.lb_autoSortStatus.setText("等待 Capture ROI")
            self.ui.lb_trappedROI_state.setText("新一轮检测中")
        elif mode == 0 and self._mf_sort_state == "running":
            self._mf_sort_state = "stopping"
            self.ui.lb_autoSortStatus.setText("正在停止")
        self._mf_render_run(mode)
        # The MCU starts ROI detection only after accepting the tagged session.
        if mode:
            self.update_image_processing_para()
        else:
            # Stop the camera's old ROI session immediately, even if the MCU is shutting down.
            self.signal_mf_auto_stop_roi.emit(self._mf_auto_run_id, -1)
            self.signal_setImageProcessingWay_UIThread.emit(-1)
        self.updata_MCU_tirgger_para()
        self.signal_mf_auto_session.emit(self._mf_auto_run_id, mode)

    def btn_runScreenCell_continue_function(self):
        self._mf_change_run(0 if self.btn_runScreenCell_continue_state else 2)

    @pyqtSlot()
    def slot_btn_runScreenCell_single_function(self):
        self._mf_change_run(0 if self.btn_runScreenCell_single_state else 1)

    def btn_autoSort_function(self):
        if self._mf_sort_state == "running":
            self._mf_change_run(0)
        elif self._mf_sort_state == "idle":
            self._mf_change_run(3)

    @pyqtSlot(int, bool, bool)
    def _mf_auto_capture_held(self, session_id, confirmed, eligible):
        if (_window_closing(self) or session_id != self._mf_auto_run_id or
                self._mf_manual_release_pending or not MainWindow._mcu_signal_is_current(self)):
            return
        self._mf_capture_held = True
        self._mf_auto_sort_blocked = not eligible
        if not eligible:
            self._mf_capture_pulse_pending = False
        if self._mf_sort_state == "stopping":
            self._mf_finish_auto_sort_ui(True, "分选已停止，等待人工释放")
            return
        self._mf_render_run(0)
        status = "已捕获" if confirmed else "捕获结果未确认"
        self.ui.lb_trappedROI_state.setText(
            status + "，本轮结束" if eligible else "阀指令未确认，请检查串口")
        if self._mf_capture_pulse_pending:
            self.ui.lb_autoSortStatus.setText("捕获脉冲进行中")
        else:
            self.ui.lb_autoSortStatus.setText("保持细胞，可再次启动或 Auto Sort" if eligible else "阀状态未确认")
        if not eligible:
            self.ui.btn_triggerCapture.setEnabled(False)
        if eligible:
            print(f"{status}；本轮结束，可再次手动启动、Release 或 Auto Sort；不会自动释放。")
        else:
            print("阀状态未确认；请核实并人工 Release。")

    @pyqtSlot(int)
    def _mf_auto_run_finished(self, session_id):
        if (not _window_closing(self) and session_id == self._mf_auto_run_id
                and MainWindow._mcu_signal_is_current(self)):
            if self._mf_sort_state == "stopping":
                self._mf_finish_auto_sort_ui(False, "自动分选已停止")
            else:
                self._mf_render_run(0)

    @pyqtSlot(int, bool, bool, str)
    def _mf_auto_sort_finished(self, session_id, held, eligible, message):
        if (_window_closing(self) or session_id != self._mf_auto_run_id
                or not MainWindow._mcu_signal_is_current(self)):
            return
        self._mf_auto_sort_blocked = held and not eligible
        self._mf_finish_auto_sort_ui(held, message)

    def _mf_finish_auto_sort_ui(self, held, message):
        self._mf_sort_state = "idle"
        self._mf_capture_held = held
        if not held:
            self._mf_auto_sort_blocked = False
            self._mf_held_has_roi_id = False
        self._mf_render_run(0)
        self.ui.lb_trappedROI_state.setText("等待人工处理" if held else "已释放")
        self.ui.lb_autoSortStatus.setText(message.split("：", 1)[0])
        detail = message
        if self._mf_auto_sort_blocked:
            detail += "。若命令部分写入或阀状态不明，请先核实并重新连接，再人工放行。"
        self.ui.lb_autoSortStatus.setToolTip(detail)
        if not self._mf_sort_view_has_result:
            self._mf_sort_keyframe_labels("无关键帧", f"本轮未取得 Sort ROI 判定帧：{message}")
            self.ui.lb_sortROI_state.setText("无关键帧")
            self.ui.lb_sortROI_state.setToolTip(message)
        self.updata_MCU_tirgger_para()
        ready = MainWindow._mcu_manual_ready(self) and self._mf_manual_release_pending is None
        self.ui.btn_triggerCapture.setEnabled(ready and not self._mf_auto_sort_blocked)
        for button in (self.ui.btn_triggerRelease, self.ui.btn_enterRinseChannelModel):
            button.setEnabled(ready)
        print(message)

    def _mf_take_manual_control(self):
        if self.btn_runScreenCell_single_state or self.btn_runScreenCell_continue_state:
            self._mf_change_run(0)

    def btn_recountCell_number_function(self):
        "将统计的细胞数值归0"
        self.cell_ID = 0                   # 用来记录是哪次细胞的
        self._mf_held_has_roi_id = False
        self.totalNumb_capture = 0
        self.totalNumb_trapped = 0
        self.totalNumb_relese = 0
        self.totalNumb_sort = 0
        self.sortCell_miss = 0
        self.totalNumb_collected = 0
        self.totalNumb_functionMeasurement_start = 0
        self.totalNumb_functionMeasurement_end = 0
        self.trappedCell_miss  = 0
        self.collectedCell_miss  = 0
        self.functionMeasurement_start_miss = 0
        self.functionMeasurement_end_miss = 0
        self.roi_data_queue.clear()
        self.ui.spb_roiDataNumber.setValue(0)
        for roi_key in self.roi_display_lb:
            for label in self.roi_display_lb[roi_key]:
                # 跳过占位符控件 lb_none
                if label is self.ui.lb_none:
                    continue
                # 将 QLabel 的文本设置为空
                label.setText("")  # 或者设置为 "NULL" 字符串 label.setText("NULL")

    def btn_exportROIData_function(self):
        """异步导出 ROI CSV；快照完成后才从队列删除已写成功的记录。"""
        # 关窗开始后不再导出：写盘线程池在关窗收尾时会关掉，再提交会抛错，导出完成还会弹框。
        if _window_closing(self):
            return
        with self.lock:
            if not self.roi_data_queue:
                qw.QMessageBox.information(self, "提示", "队列为空，无数据可处理")
                return
            if self._roi_export_future is not None and not self._roi_export_future.done():
                return
            records = list(self.roi_data_queue)
        timestamp = time.strftime("%H%M%S")
        filepath = self.output_dir / f"ROI_recordData_{timestamp}.csv"
        self.output_dir.mkdir(parents=True, exist_ok=True)

        def _write():
            pd.DataFrame(records).to_csv(filepath, index=False, encoding="utf-8-sig")
            return str(filepath)

        future = self._roi_export_executor.submit(_write)
        self._roi_export_future = future

        def _finished(done):
            try:
                path = done.result()
                self.signal_roi_export_finished.emit(True, path, records)
            except Exception as exc:
                self.signal_roi_export_finished.emit(False, str(exc), records)

        future.add_done_callback(_finished)

    @pyqtSlot(bool, str, object)
    def _on_roi_export_finished(self, succeeded: bool, message: str, records) -> None:
        if succeeded:
            with self.lock:
                for record in records:
                    try:
                        self.roi_data_queue.remove(record)
                    except ValueError:
                        pass
                self.ui.spb_roiDataNumber.setValue(len(self.roi_data_queue))
            qw.QMessageBox.information(self, "导出成功", f"数据已保存至:\n{message}")
        else:
            qw.QMessageBox.warning(self, "导出失败", f"保存失败:\n{message}")

    def btn_saveROIImage_function(self):
        "自动化运行整个筛选细胞的流程"
        "开始的话自动点击capture按钮,关闭的话，结束ROI筛选"
        if self.btn_saveROIImage_state:
            self.btn_saveROIImage_state = False
            self.ui.btn_saveROIImage.setStyleSheet("background-color: #E1E1E1")            
        else:
            # 关窗开始后不再开启保存 ROI 图片；已开着的照常关（上一支是停止类）。
            if _window_closing(self):
                return
            self.btn_saveROIImage_state = True
            self.ui.btn_saveROIImage.setStyleSheet("background-color: #4EEE94")

    def update_image_processing_para(self):
        "将capture ROI的Y和高与cell flow through绑定"
        self.ui.spb_captureROI_Y.setValue(self.ui.spb_cellFlowThroughROI_Y.value())
        self.ui.spb_captureROI_height.setValue(self.ui.spb_cellFlowThroughROI_height.value())
        # Function Measurement ROI 由 SIM 主链路/当前内部参数提供，当前 UI 不新增独立排版控件。
        """将图像处理的参数发给fastCamera图像处理线程"""
        para = {}
        # image processing settings
        para["threshold_Bi"]            = self.ui.spb_threshold_Bi.value()
        para["minArea"]                 = self.ui.spb_minArea.value()
        para["maxArea"]                 = self.ui.spb_maxArea.value()
        para["sortFrames"]              = self.ui.spb_sortFrames.value()
        para["collectFrames"]           = self.ui.spb_collectFrames.value()
        para["trapFrames"]              = self.ui.spb_trapFrames.value()
        para["displayGray_max"]         = self.ui.spb_fastCamera_displayGray_max.value()
        
        # capture ROI
        para["captureROI_X"]            = self.ui.spb_captureROI_X.value()
        para["captureROI_width"]        = self.ui.spb_captureROI_width.value()

        # trapped ROI
        para["trappedROI_X"]            = self.ui.spb_trappedROI_X.value()
        para["trappedROI_Y"]            = self.ui.spb_trappedROI_Y.value()
        para["trappedROI_width"]        = self.ui.spb_trappedROI_width.value()
        para["trappedROI_height"]       = self.ui.spb_trappedROI_height.value()
        para["displayGray_max"]         = self.ui.spb_fastCamera_displayGray_max.value()
        
        # cell Flow Through ROI
        para["cellFlowThroughROI_X"]            = self.ui.spb_cellFlowThroughROI_X.value()
        para["cellFlowThroughROI_Y"]            = self.ui.spb_cellFlowThroughROI_Y.value()
        para["cellFlowThroughROI_width"]        = self.ui.spb_cellFlowThroughROI_width.value()
        para["cellFlowThroughROI_height"]       = self.ui.spb_cellFlowThroughROI_height.value()
        # Sort ROI
        para["sortROI_X"]               = self.ui.spb_sortROI_X.value()
        para["sortROI_Y"]               = self.ui.spb_sortROI_Y.value()
        para["sortROI_width"]           = self.ui.spb_sortROI_width.value()
        para["sortROI_height"]          = self.ui.spb_sortROI_height.value()

        # collected Cells ROI
        para["collectedROI_X"]               = self.ui.spb_collectedROI_X.value()
        para["collectedROI_Y"]               = self.ui.spb_collectedROI_Y.value()
        para["collectedROI_width"]           = self.ui.spb_collectedROI_width.value()
        para["collectedROI_height"]          = self.ui.spb_collectedROI_height.value()

        #图像保存模块（主要是missEventVideoSave）
        para["missEventSavePreFrames"]      = self.ui.spb_missEventSavePreFrames.value() # miss event 保存的帧数，当前帧往前数 
        para["missEventVideoSaveModel"]     = self.btn_missEventVideoSaveModel_state


        #每当有参数接收就重新发送信号给图像处理线程，改变其参数
        self.signal_sendImageProcessingPara.emit(para)

        "将图像处理的参数发给sCMOS图像处理线程"

        sCMOS_para = {}
        sCMOS_para["minDeltaLenth"]           = self.function_min_delta_lenth
        sCMOS_para["maxDeltaLenth"]           = self.function_max_delta_lenth
        sCMOS_para["sCMOS_gaussianKernel"]    = self.sCMOS_gaussianKernel 
        sCMOS_para["sCMOS_gaussBlurSigma"]    = self.sCMOS_gaussBlurSigma 

        sCMOS_para["threshold_Bi_sCMOS"]      = self.sCMOS_Bi_threshold
        sCMOS_para["morphologyKernel"]        = self.sCMOS_morphologyKernel
        sCMOS_para["openTimes"]               = self.sCMOS_openTimes
        sCMOS_para["closeTimes"]              = self.sCMOS_closeTimes
        sCMOS_para["sCMOS_minArea"]           = self.sCMOS_minArea
        
        # Function Measurement ROI
        sCMOS_para["functionROI_X"]         = self.functionROI_X
        sCMOS_para["functionROI_Y"]         = self.functionROI_Y
        sCMOS_para["functionROI_width"]     = self.functionROI_width
        sCMOS_para["functionROI_height"]    = self.functionROI_height

        self.signal_sendImageProcessingPara_sCMOS.emit(sCMOS_para)
        #图像保存的名称信息
        experiment_imfo = {}
        # 只有btn_ensurePresureInfo为真时，才能保存压力参数作为文件名
        experiment_imfo["spb_triggerCapture_time"] = str(self.ui.spb_triggerCapture_time.value())
        experiment_imfo["spb_triggerFunction_time"] = str(self.ui.spb_triggerFunction_time.value())
        experiment_imfo["spb_triggerRelease_time"] = str(self.ui.spb_triggerRelease_time.value())
        experiment_imfo["spb_triggerSort_time"] = str(self.ui.spb_triggerSort_time.value())
        experiment_imfo["spb_preTriggerBuffer"] = str(self.ui.spb_preTriggerBuffer.value())
        experiment_imfo["spb_sCMOS_preTriggerBuffer"] = str(self.ui.spb_sCMOS_preTriggerBuffer.value())
        experiment_imfo["fastCameraMaxGrayscale"] =  self.ui.spb_fastCamera_displayGray_max.value()        
        #发送实验参数给视频保存模块
        #图像命名规则："time"_"fps"_"triggerTime_(c_r_s)"_"presure_(b1_c_b2_t_v)"
        self.signal_sendExperimentImfo.emit(experiment_imfo)

        #...................................
        #参数为：1.保存图像的名称；2.显示原始ROI图像的lb控件；3.显示形态学处理过的二值化ROI图像的lb控件；4显示勾勒目标外轮廓的lb控件
        self.roi_display_widgets = {
            0: ("Capture_ROI",self.ui.lb_cellFlowThroughROIView_original,self.ui.lb_cellFlowThroughROIView_processed,self.ui.lb_cellFlowThroughROIView_target),
            1: ("Trapped_ROI",self.ui.lb_trappedROIView_original,self.ui.lb_trappedROIView_processed,self.ui.lb_trappedROIView_target),
            2: ("Release_ROI",self.ui.lb_cellFlowThroughROIView_original,self.ui.lb_cellFlowThroughROIView_processed,self.ui.lb_cellFlowThroughROIView_target),
            3: ("Sort_ROI",self.ui.lb_sortROIView_original,self.ui.lb_sortROIView_processed,self.ui.lb_sortROIView_target),
            4: ("Collected_ROI",self.ui.lb_collectedROIView_original,self.ui.lb_collectedROIView_processed,self.ui.lb_collectedROIView_target),
        }
        #参数为0时-capture:1.ID; 2.area; 3.X; 4.Y; 5.total; 6.算法时间; 7. 间隔时间;
        #参数为1时-capture:1.ID; 2.area; 3.total; 4.miss;  5.ROI_result-state;
        #参数为2时-capture:1.ID;  2.total; 3.算法时间; 4. 间隔时间; 
        #参数为3或4时:1.ID; 2.area; 3.X; 4.Y; 5.total; 6.miss;  7.算法时间; 8. 间隔时间; 9.ROI_result-state;
        #7代表Function Measurement ROI分析的参数。1.ID; 2.total; 3.miss; 4.state; 5.Lenth(pixel)就是轮廓最低点的y位置;
        self.roi_display_lb = {
            0: (self.ui.lb_captureCell_id,self.ui.lb_captureCellArea, self.ui.lb_captureCell_X,self.ui.lb_captureCell_Y,self.ui.lb_captureCell_total,self.ui.lb_captureCell_algorithmTime,self.ui.lb_captureCell_intervalTime),
            1: (self.ui.lb_trappedCell_id,self.ui.lb_trappedCellArea,self.ui.lb_trappedCell_total,self.ui.lb_trappedCell_miss,self.ui.lb_trappedROI_state),
            2: (self.ui.lb_releaseCell_id,self.ui.lb_releaseCell_total,self.ui.lb_releaseCell_algorithmTime,self.ui.lb_releaseCell_intervalTime),
            3: (self.ui.lb_sortCell_id,self.ui.lb_sortCellArea,self.ui.lb_sortCell_X,self.ui.lb_sortCell_Y,self.ui.lb_sortCell_total,self.ui.lb_sortCell_miss,self.ui.lb_sortCell_algorithmTime,self.ui.lb_sortCell_intervalTime,self.ui.lb_sortROI_state),
            4: (self.ui.lb_collectedCell_id,self.ui.lb_collectedCellArea, self.ui.lb_collectedCell_X,self.ui.lb_collectedCell_Y,self.ui.lb_collectedCell_total,self.ui.lb_collectedCell_miss,self.ui.lb_collectiveCell_algorithmTime,self.ui.lb_collectedCell_intervalTime,self.ui.lb_collectedROI_state),
        }
        # 二值化阈值
        self.threshold_Bi = self.ui.spb_threshold_Bi.value()
        self.kernel = np.ones((3,3), np.uint8) #形态学处理的卷积核
        "Capture 和 release 公用cellFlowThrough ROI作为判断依据"
        "Capture时需要只有一个细胞在Capture Area中才行"
        "release时需要cellFlowThrough中无细胞中"
         # cell Flow Through ROI
        self.cellFlowThroughROI_X       = self.ui.spb_cellFlowThroughROI_X.value()
        self.cellFlowThroughROI_Y       = self.ui.spb_cellFlowThroughROI_Y.value()
        self.cellFlowThroughROI_width   = self.ui.spb_cellFlowThroughROI_width.value()
        self.cellFlowThroughROI_height  = self.ui.spb_cellFlowThroughROI_height.value()      
        # capture ROI
        self.captureROI_X       = self.ui.spb_captureROI_X.value()
        self.captureROI_width   = self.ui.spb_captureROI_width.value()
        # trapped ROI
        self.trappedROI_X       = self.ui.spb_trappedROI_X.value()
        self.trappedROI_Y       = self.ui.spb_trappedROI_Y.value()
        self.trappedROI_width   = self.ui.spb_trappedROI_width.value()
        self.trappedROI_height  = self.ui.spb_trappedROI_height.value()
        # Sort ROI
        self.sortROI_X = self.ui.spb_sortROI_X.value()
        self.sortROI_Y = self.ui.spb_sortROI_Y.value()
        self.sortROI_width = self.ui.spb_sortROI_width.value()
        self.sortROI_height = self.ui.spb_sortROI_height.value()
        # collected ROI
        self.collectedROI_X = self.ui.spb_collectedROI_X.value()
        self.collectedROI_Y = self.ui.spb_collectedROI_Y.value()
        self.collectedROI_width = self.ui.spb_collectedROI_width.value()
        self.collectedROI_height = self.ui.spb_collectedROI_height.value()

        self.roi_way = {
            0: (self.captureROI_X+self.cellFlowThroughROI_X, self.cellFlowThroughROI_Y, self.captureROI_width, self.cellFlowThroughROI_height),
            1: (self.trappedROI_X, self.trappedROI_Y, self.trappedROI_width, self.trappedROI_height),
            2: (self.cellFlowThroughROI_X, self.cellFlowThroughROI_Y, self.cellFlowThroughROI_width, self.cellFlowThroughROI_height),
            3: (self.sortROI_X, self.sortROI_Y, self.sortROI_width, self.sortROI_height),
            4: (self.collectedROI_X, self.collectedROI_Y, self.collectedROI_width, self.collectedROI_height),
        }
        self.roi_diff_disply_lb = {
            1:(self.ui.lb_trappedROIView_BgDiff_Bi),
            2:(self.ui.lb_cellFlowThroughROIView_BgDiff_Bi),
            3:(self.ui.lb_sortROIView_BgDiff_Bi),
            4:(self.ui.lb_collectedROIView_BgDiff_Bi),
        } 

    # 提取背景图片
    def btn_backgroundExtract_function(self):
        """背景提取功能按钮:
           把显示的图像抓出来,复制给给创建的背景图像变量,具体操作在slot_updata_displayFastCameraFrameIndex_FPS()函数中;
           并将背景图片发送给图像处理线程"""
        # 关窗开始后不再提取背景、不再给识别线程发参数。
        if _window_closing(self):
            return
        self.btn_backgroundExtract_state = True
        self.update_image_processing_para()

    # 可视化ROI按钮
    def btn_cellFlowThroughROI_view_function(self):
        """cellFlowThrough ROI启动按钮功能"""
        if self.btn_cellFlowThroughROI_view_state:
            self.btn_cellFlowThroughROI_view_state = False
            self.ui.btn_cellFlowThroughROI_view.setStyleSheet("background-color: #E1E1E1")
        else:
            self.btn_cellFlowThroughROI_view_state = True
            self.ui.btn_cellFlowThroughROI_view.setStyleSheet("background-color: #FFDC96")

    def btn_captureROI_view_function(self):
        """capture ROI启动按钮功能"""
        if self.btn_captureROI_view_state:
            self.btn_captureROI_view_state = False
            self.ui.btn_captureROI_view.setStyleSheet("background-color: #E1E1E1")
        else:
            self.btn_captureROI_view_state = True
            self.ui.btn_captureROI_view.setStyleSheet("background-color: #90EE90")  

    def btn_trappedROI_view_function(self):
        """trapped ROI启动按钮功能"""
        if self.btn_trappedROI_view_state:
            self.btn_trappedROI_view_state = False
            self.ui.btn_trappedROI_view.setStyleSheet("background-color: #E1E1E1")
        else:
            self.btn_trappedROI_view_state = True
            self.ui.btn_trappedROI_view.setStyleSheet("background-color: #FFCCCC")

    def btn_sortROI_view_function(self):
        self.btn_sortROI_view_state = not self.btn_sortROI_view_state
        color = "#87CEEB" if self.btn_sortROI_view_state else "#E1E1E1"
        self.ui.btn_sortROI_view.setStyleSheet(f"background-color: {color}")

    def btn_collectedROI_view_function(self):
        """collected cells ROI启动按钮功能"""
        if self.btn_collectedROI_view_state:
            self.btn_collectedROI_view_state = False
            self.ui.btn_collectedROI_view.setStyleSheet("background-color: #E1E1E1")
        else:
            self.btn_collectedROI_view_state = True
            self.ui.btn_collectedROI_view.setStyleSheet("background-color: #E7DDFF")   

    # Hardvare Connection 模块
    def _remember_smc_port_selection(self, port_name):
        """Only an explicit selection replaces the remembered serial name."""
        if _window_closing(self) or not port_name or port_name not in self.portName:
            return
        settings = _smc_port_preferences()
        settings.setValue(_SMC_PORT_SETTING, port_name)
        settings.sync()
        if settings.status() != QSettings.NoError:
            print("未能保存 SMC Port 选择。")

    def _apply_smc_port_choices(self, port_names):
        # An already opening/connected serial session keeps its UI choice.
        if _window_closing(self) or self.MCUTriggerThread is not None:
            return
        names = list(dict.fromkeys(port_names))
        self.portName = names
        combo = self.ui.cmb_singleChip
        previous = _smc_port_preferences().value(_SMC_PORT_SETTING, "", type=str).strip()
        available = {name.upper(): index for index, name in enumerate(names)}
        index = available.get(previous.upper(), available.get(_DEFAULT_SMC_PORT, -1))
        # A provisional default/blank selection must not overwrite a missing
        # remembered device. A user can explicitly select a new port at any time.
        with QSignalBlocker(combo):
            combo.clear()
            combo.addItems(names)
            combo.setCurrentIndex(index)
        combo.setToolTip(
            f"上次选择的 {previous} 当前不可用。" if previous and previous.upper() not in available
            else "仅选择串口，不会自动连接。"
        )

    def btn_refresh_camera_function(self):
        """扫描并更新串口列表及旧版 MindVision 相机列表。

        ``CameraEnumerateDevice`` may enter the vendor SDK/USB stack and can
        take an unbounded amount of time when a device is unplugged during a
        scan.  Both serial-port and camera SDK enumeration therefore run in a
        one-shot worker so the integrated GUI event loop remains responsive.
        """
        # 关窗开始后不再枚举（串口和高速相机刷新共用这个入口）。
        if _window_closing(self):
            return
        # 防止连续点击 Refresh 叠加多个 SDK 枚举；本轮完成前保持按钮禁用。
        if getattr(self, "_legacy_camera_refresh_thread", None) is not None:
            return

        # 先清理再扫描，保持原有控件行为。SDK 调用本身放到 worker。
        self.ui.cmb_fastCamera.clear()
        refresh_button = getattr(self.ui, "btn_refresh", None)
        if refresh_button is not None:
            refresh_button.setEnabled(False)

        def _enumerate_devices():
            # 串口信息查询也放到同一 worker，避免 USB 热插拔期间 Qt
            # 的设备枚举把主线程拖住；结果只在 GUI 回调中写控件。
            available_ports = QSerialPortInfo.availablePorts()
            port_names = [port.portName() for port in available_ports]
            try:
                cameras = list(mvsdk.CameraEnumerateDevice())
            except Exception as exc:
                # The independent SMC serial choices remain usable without
                # a responding optional legacy Fast Camera.
                return {"ports": port_names, "cameras": [], "camera_error": str(exc)}
            return {"ports": port_names, "cameras": cameras}

        thread = QThread()
        worker = _ConnectWorker(_enumerate_devices)
        worker.moveToThread(thread)
        self._legacy_camera_refresh_thread = thread
        self._legacy_camera_refresh_worker = worker

        def _success(payload):
            payload = dict(payload or {})
            MainWindow._apply_smc_port_choices(self, payload.get("ports", ()))

            self.cameraList = list(payload.get("cameras", []))
            if not self.cameraList:
                message = payload.get("camera_error")
                print(f"高速相机枚举失败: {message}" if message else "No camera was found!")
                return
            for camera_info in self.cameraList:
                try:
                    name = str(camera_info.GetProductName())
                except Exception:
                    name = str(camera_info)
                self.ui.cmb_fastCamera.addItem(name)
            print(f"找到 {len(self.cameraList)} 个相机")

        def _error(message):
            self.cameraList = []
            print(f"设备枚举失败: {message}")

        def _finished():
            # signal_finished 先以 DirectConnection 让线程退出，再在 GUI
            # 事件循环确认 finished 后释放 Python/Qt 引用。
            thread.quit()
            QTimer.singleShot(
                0,
                lambda thread=thread: MainWindow._poll_legacy_camera_refresh_thread_finished(
                    self, thread
                ),
            )

        bridge_parent = self if isinstance(self, QObject) else None
        bridge = _GuiCallbackBridge(
            on_success=_success,
            on_error=_error,
            on_finished=_finished,
            parent=bridge_parent,
        )
        self._legacy_camera_refresh_bridge = bridge
        worker.signal_success.connect(bridge.slot_success)
        worker.signal_error.connect(bridge.slot_error)
        worker.signal_finished.connect(bridge.slot_finished)
        worker.signal_finished.connect(thread.quit, Qt.DirectConnection)
        thread.finished.connect(worker.deleteLater)
        thread.started.connect(worker.run)
        thread.start()

    def _poll_legacy_camera_refresh_thread_finished(self, thread):
        if getattr(self, "_legacy_camera_refresh_thread", None) is not thread:
            return
        if thread.isRunning():
            QTimer.singleShot(
                0,
                lambda thread=thread: MainWindow._poll_legacy_camera_refresh_thread_finished(
                    self, thread
                ),
            )
            return
        MainWindow._on_legacy_camera_refresh_thread_finished(self, thread)

    def _on_legacy_camera_refresh_thread_finished(self, thread):
        if getattr(self, "_legacy_camera_refresh_thread", None) is not thread:
            return
        self._legacy_camera_refresh_thread = None
        self._legacy_camera_refresh_worker = None
        self._legacy_camera_refresh_bridge = None
        thread.deleteLater()
        refresh_button = getattr(getattr(self, "ui", None), "btn_refresh", None)
        if refresh_button is not None:
            refresh_button.setEnabled(True)
        # If the user requested close while enumeration was in flight, allow
        # the normal cleanup state machine to make one fresh close attempt.
        # Reset the bounded retry window because the blocking native call has
        # now returned; other pending workers will receive a new boundary.
        if getattr(self, "_close_retry_started_at", None) is not None:
            self._close_retry_started_at = None
            self._close_retry_timeout_reported = False
            MainWindow._schedule_close_retry(self, delay_ms=0)

    def spb_ROI_value_changed_function(self):
        """强行将ROI设置在合法范围"""
        self.ui.spb_pixelWidth.setValue(8*(math.floor(self.ui.spb_pixelWidth.value()/8)))         
        self.ui.spb_pixelHeight.setValue(2*(math.floor(self.ui.spb_pixelHeight.value()/2)))

    def connection_camera_function(self):
        """连接选中的相机"""
        if _window_closing(self):
            return
        if self._legacy_camera_stop_pending is not None:
            print("旧版相机仍在收尾，暂不重新连接")
            return
        if self.FastCameraThread is not None:
            return
        #选择相机
        index = self.ui.cmb_fastCamera.currentIndex()
        if not 0 <= index < len(self.cameraList):
            print("未找到可用高速相机；MCU 串口连接不受影响。")
            return
        camera_info = self.cameraList[index]
        #读取相机参数
        camera_para = {} 
        camera_para["camera_info"] = camera_info                                        # 读取相机信息
        camera_para["exposure_time"] = self.ui.spb_exposureTime.value()                 # 曝光时间ms
        camera_para["ring_buffer_capacity"] = self.ui.spb_ringBufferCapacity.value()    # 设置的环形缓冲的帧数
        camera_para["pre_trigger"] = self.ui.spb_preTriggerBuffer.value()               # trigger前帧数
        camera_para["post_trigger"] = self.ui.spb_postTriggerBuffer.value()             # trigger后帧数       
        camera_para["pixel_height"] = self.ui.spb_pixelHeight.value()                   # ROI的高度
        camera_para["pixel_width"] = self.ui.spb_pixelWidth.value()                     # ROI的宽度
        camera_para["frameRate"] = self.ui.spb_frameRate.value()                        # 帧率
        camera_para["cameraGain"] = self.ui.spb_cameraGain.value()                      # 增益
        # 创建一个默认255亮度的灰度图像,后续被替换用于存放细胞轮廓提取的背景图片
        self.background_frame = None
        try:
            # 创建并启动工作线程
            #将相机相关信息发送给子线程
            self.FastCameraThread = FastCameraThread.FastCameraThread(camera_para)
            # 连接显示相机图像的信号：新 facade 发送已复制的快照，旧实现才回退到 ring index。
            if hasattr(self.FastCameraThread.camera_worker, "signal_sendFastCameraFrameSnapshot"):
                self.FastCameraThread.camera_worker.signal_sendFastCameraFrameSnapshot.connect(
                    self.slot_queue_fast_camera_snapshot
                )
            else:
                self.FastCameraThread.camera_worker.signal_send_FastCameraFrameIndex_FPS.connect(
                    self.slot_updata_display_fastCameraFrameIndex_FPS
                )
            #保连接保存完成的信号  开始保存发送 0 ，保存结束发送 1 FastCamera
            self.FastCameraThread.video_saver.signal_finished_triggerSaveVideo.connect(self.slot_handle_save_video_finished)
            #保连接保存完成的信号  开始保存发送 0 ，保存结束发送 1 sCMOS
            #self.sCMOSCameraThread.sCMOS_video_saver.signal_finished_triggerSaveVideo.connect(self.slot_handle_sCMOS_save_video_finis
            #将图像处理的参数发送和图像处理线程的接收函数连接
            self.signal_sendImageProcessingPara.connect(
                self.FastCameraThread.image_processor.slot_image_processing_parameters, Qt.DirectConnection
            )
            #先发送一次参数
            #连接图像处理完和显示的信号
            self.FastCameraThread.image_processor.signal_processedROIImage_for_view.connect(self.slot_display_processed_ROI_image)
            # The image processor only reports observations for the session that saw the frame.
            processor = self.FastCameraThread.image_processor
            worker = self.MCUTriggerThread.worker
            processor.signal_finish_auto_ROI_processing.connect(worker.slot_finish_auto_ROI_processing)
            worker.signal_sendTriggerforVideoSaving.connect(self.btn_triggerSaveVideo_function)
            worker.signal_sendTriggerforVideoSaving_sCMOS.connect(self.btn_sCMOS_videoSave_function)
            self.signal_sendExperimentImfo.connect(self.FastCameraThread.video_saver.slot_receive_expeimentData_forVideoNamed)
            # These direct slots take a short state lock only. Recognition runs off the acquisition thread.
            worker.signal_set_auto_processing_way.connect(processor.slot_set_auto_processing_way, Qt.DirectConnection)
            self.signal_mf_auto_stop_roi.connect(processor.slot_set_auto_processing_way, Qt.DirectConnection)
            self.signal_setImageProcessingWay_UIThread.connect(processor.slot_set_image_processing_way)
            # 背景图片发送给图像处理线程
            self.signal_sendBackgroundFrame.connect(
                self.FastCameraThread.image_processor.slot_updateBackgroundFrame, Qt.DirectConnection
            )
            # 关闭missEvent视频保存按钮
            self.FastCameraThread.image_processor.signal_closeMissEventVideoSave.connect(self.btn_missEventVideoSaveModel_function)

            self.signal_updataFastCamera_maxGray.connect(self.FastCameraThread.camera_worker.slot_updataFastCamera_maxGray)
            # 先发送一遍参数
            self.update_image_processing_para()
            self.updata_MCU_tirgger_para()
            # 最后在启动图像采集程序，这样就不会报错了
            self.FastCameraThread.start()

        except Exception as e:
            print(f"fast相机连接问题:{str(e)}")
            if self.FastCameraThread:
                self._request_legacy_camera_stop()

    @pyqtSlot()
    def slot_sCMOS_Updata_functionTrigger(self):
        try:
            self.trigger_sim_formal_acquisition("mcu_function_trigger")
        except Exception as e:
            print(f"sCMOS的Function索引发送转真: {str(e)}")

    @pyqtSlot()
    def slot_sCMOS_BgUpdata_captureTrigger(self):
        try:
            print("SIM background update trigger received; no separate SIM background frame path is configured.")
        except Exception as e:
            print(f"sCMOS的Bg索引发送转真: {str(e)}")   

    def _request_legacy_camera_stop(self):
        """请求旧版相机异步收尾，直到 facade 明确 finished 才释放引用。"""
        camera = self.FastCameraThread
        if camera is None:
            return
        if self._legacy_camera_stop_pending is camera:
            return
        self._legacy_camera_stop_pending = camera
        bridge_parent = self if isinstance(self, QObject) else None
        bridge = _GuiCallbackBridge(
            on_finished=lambda cam=camera: MainWindow._on_legacy_camera_finished(self, cam),
            parent=bridge_parent,
        )
        self._legacy_camera_stop_bridge = bridge
        camera.signal_finished.connect(bridge.slot_finished)
        camera.stop()

    def _on_legacy_camera_finished(self, camera):
        if self._legacy_camera_stop_pending is camera:
            self._legacy_camera_stop_pending = None
        if getattr(self, "_legacy_camera_stop_bridge", None) is not None:
            self._legacy_camera_stop_bridge = None
        if self.FastCameraThread is camera:
            self.FastCameraThread = None
        try:
            camera.deleteLater()
        except (AttributeError, RuntimeError):
            pass
        if getattr(self, "_close_legacy_cleanup_pending", False):
            self._schedule_legacy_close_retry()

    def _request_mcu_stop(self):
        """请求 MCU worker 在线程内部关闭串口，不在 GUI 访问 QSerialPort。"""
        thread = self.MCUTriggerThread
        if thread is None:
            return
        if self._mcu_stop_pending is thread:
            return
        self._mcu_stop_pending = thread
        self._mcu_connected_thread = None
        bridge_parent = self if isinstance(self, QObject) else None
        bridge = _GuiCallbackBridge(
            on_finished=lambda t=thread: MainWindow._on_mcu_finished(self, t),
            parent=bridge_parent,
        )
        self._mcu_stop_bridge = bridge
        thread.finished.connect(bridge.slot_finished)
        if not thread.isRunning():
            self._on_mcu_finished(thread)
            return
        thread.stop()

    def _on_mcu_finished(self, thread):
        if self._mcu_stop_pending is thread:
            self._mcu_stop_pending = None
        if getattr(self, "_mcu_stop_bridge", None) is not None:
            self._mcu_stop_bridge = None
        if self.MCUTriggerThread is thread:
            self.MCUTriggerThread = None
            self._mf_auto_run_id = getattr(self, "_mf_auto_run_id", 0) + 1
            self._mf_capture_held = False
            self._mf_capture_pulse_pending = False
            self._mf_held_has_roi_id = False
            self._mf_manual_release_pending = None
            self._mf_sort_state = "idle"
            self._mf_auto_sort_blocked = False
            if hasattr(self, "ui"):
                self.ui.btn_autoSort.setText("Auto Sort")
                self.ui.btn_autoSort.setEnabled(False)
        try:
            thread.deleteLater()
        except (AttributeError, RuntimeError):
            pass
        if getattr(self, "_close_legacy_cleanup_pending", False):
            self._schedule_legacy_close_retry()

    @pyqtSlot()
    def slot_toggle_camera_connection(self):
        """切换相机的连接状态"""
        if self._legacy_camera_stop_pending is not None:
            return
        if self.FastCameraThread and self.FastCameraThread.isRunning():
            self.disconnection_camera_function()
        else:
            self.connection_camera_function()  

    def disconnection_camera_function(self):
        """断开连接的相机"""
        if self.FastCameraThread:
            if (self.btn_runScreenCell_single_state or self.btn_runScreenCell_continue_state
                    or self._mf_sort_state == "running"):
                self._mf_change_run(0)
            self.ui.btn_autoSort.setEnabled(False)
            self._request_legacy_camera_stop()

    @pyqtSlot()
    def slot_toggle_MCU_Camera_connection(self):
        """切换单片机的连接状态"""
        if self.MCUTriggerThread and self.MCUTriggerThread.isRunning():
            print("进入相机断开连接函数")
            self.disconnection_MCU_camera_function()
        else:
            print("进入相机连接函数")
            self.connection_MCU_camera_function()

    def connection_MCU_camera_function(self):
        """"连接选中的单片机"""
        # 关窗开始后不再连：单片机线程收尾、引用清空以后再点会重新打开串口，连上还会自动连高速相机。
        if _window_closing(self):
            return
        if self._mcu_stop_pending is not None:
            print("MCU 仍在收尾，暂不重新连接")
            return
        if self.MCUTriggerThread is not None:
            return
        port_name = self.ui.cmb_singleChip.currentText().strip()
        if not port_name:
            qw.QMessageBox.warning(self, "SMC Port", "请先选择可用的 SMC 串口。")
            return
        #单片机串口的参数设置
        self.MCU_parameter = {}
        self.MCU_parameter['comPort'] = port_name
        self.MCU_parameter['baud']  = "115200"
        self.MCU_parameter['data']  = "8"  
        self.MCU_parameter['stop']  = "1"
        self.MCU_parameter['check'] = "0"
        #创建单片机控制子线程的类
        self._mcu_connected_thread = None
        self.MCUTriggerThread = MCUTriggerThread.MCUTriggerThread()
        #连接打开串口的信号和槽函数
        self.MCUTriggerThread.worker.signal_btn_portConnect.connect(self.MCUTriggerThread.worker.slot_btn_portConnect)
        #连接单片机串口打开状态的信号和槽函数
        self.MCUTriggerThread.worker.signal_btn_portConnect_MCU_state.connect(self.slot_btn_portConnect_MCU_state)
        #信号和槽函数的连接----trigger信号的连接
        #Capture信号的连接
        self.signal_btn_triggerCapture.connect(self.MCUTriggerThread.worker.slot_btn_triggerCapture)
        self.MCUTriggerThread.worker.signal_capture_pulse_started.connect(self._mf_capture_pulse_started)
        self.MCUTriggerThread.worker.signal_btn_triggerCapture_finish.connect(self.slot_btn_triggerCapture_finish)
        #Release信号连接
        self.signal_btn_triggerRelease.connect(self.MCUTriggerThread.worker.slot_btn_triggerRelease)
        self.MCUTriggerThread.worker.signal_btn_triggerRelease_finish.connect(self.slot_btn_triggerRelease_finish)
        #Function只作为等待时间: 自动筛选路径由MCU状态机等待, 手动按钮在UI线程本地等待。
        self.signal_mf_auto_session.connect(self.MCUTriggerThread.worker.slot_set_auto_session)
        self.MCUTriggerThread.worker.signal_auto_capture_held.connect(self._mf_auto_capture_held)
        self.MCUTriggerThread.worker.signal_manual_pressure_failed.connect(self._mf_pressure_failed)
        self.MCUTriggerThread.worker.signal_auto_run_finished.connect(self._mf_auto_run_finished)
        self.MCUTriggerThread.worker.signal_auto_sort_finished.connect(self._mf_auto_sort_finished)
        # 把目前界面上的毫秒参数排在打开串口之前；这一步不需要高速相机，
        # 并且 MCU 就绪通知不会早于这份参数。
        self.signal_updataMCURecevieParameter.connect(self.MCUTriggerThread.worker.slot_MCU_updata_receive_parameter)
        self.MCUTriggerThread.start()
        self.updata_MCU_tirgger_para()
        self.MCUTriggerThread.worker.signal_btn_portConnect.emit(self.MCU_parameter)
        self.update_image_processing_para()
        #连接关闭视频保存模式的函数
        self.MCUTriggerThread.worker.signal_closeVideoSavingModel.connect(self.slot_closeVideoSavingModel)
        #连接手动rinse微流控管道的按钮
        self.signal_btn_rinseChannelCapture.connect(self.MCUTriggerThread.worker.slot_btn_rinseChannelCapture)
        self.signal_btn_rinseChannelSort.connect(self.MCUTriggerThread.worker.slot_btn_rinseChannelSort)
        self.signal_btn_rinseChannelRelease.connect(self.MCUTriggerThread.worker.slot_btn_rinseChannelRelease)
        self.signal_btn_rinseChannel_OFF.connect(self.MCUTriggerThread.worker.slot_btn_rinseChannel_OFF) 
        self.MCUTriggerThread.worker.signal_sCMOS_BgUpdata_captureTrigger.connect(self.slot_sCMOS_BgUpdata_captureTrigger)
        self.MCUTriggerThread.worker.signal_sCMOS_enterImageProcessor.connect(self.slot_sCMOS_Updata_functionTrigger)
        print("打开连接了MCU线程")

    def updata_MCU_tirgger_para(self):
        para = {}
        # 筛选模式
        if self._mf_sort_state == "running":
            para["runModel"] = 3
        elif self.btn_runScreenCell_continue_state:
            para["runModel"] = 2 #连续筛选模式
        elif self.btn_runScreenCell_single_state:
            para["runModel"] = 1 #单次筛选模式
        else:
            para["runModel"] = 0 #非筛选模式

        # Trigger的参数。王波最新版 MCU 线程按 1 ms 单位接收。
        para["spb_triggerCapture_time"]                 = self.ui.spb_triggerCapture_time.value()
        para["spb_triggerFunction_time"]                = self.ui.spb_triggerFunction_time.value()
        para["spb_triggerRelease_time"]                 = self.ui.spb_triggerRelease_time.value()
        para["spb_triggerSort_time"]                    = self.ui.spb_triggerSort_time.value()
        para["trapFrames"]                              = self.ui.spb_trapFrames.value()
        para["trapBalance_Time"]                        = self.ui.spb_trapBalance_Time.value()
        para["isTarget"]                                = self.ui.chb_isTarget.isChecked()
        self.signal_updataMCURecevieParameter.emit(para)

    def disconnection_MCU_camera_function(self):
        """断开单片机连接"""
        #推出视频保存和相机设置修改模式
        if self.btn_enterVideoSaveModel_state:
            self.btn_enterSaveModel_function()
            self.ui.btn_enterSaveModel.setEnabled(False)
        else:
            self.ui.btn_enterSaveModel.setEnabled(False)    
        if self.btn_missEventVideoSaveModel_state:
            self.btn_missEventVideoSaveModel_function()
            self.ui.btn_missEventVideoSaveModel.setEnabled(False)
        else:
            self.ui.btn_missEventVideoSaveModel.setEnabled(False) 

        if self.MCUTriggerThread:
            self._request_mcu_stop()
        # ROI模块状态关闭
        if self.btn_captureROI_view_state:
            self.btn_captureROI_view_function()
        if self.btn_cellFlowThroughROI_view_state:
            self.btn_cellFlowThroughROI_view_function()
        if self.btn_trappedROI_view_state:
            self.btn_trappedROI_view_function()
        if self.btn_sortROI_view_state:
            self.btn_sortROI_view_function()
        if self.btn_collectedROI_view_state:
            self.btn_collectedROI_view_function()            
        # 图像处理模块
        if self.btn_enterImageProcessingModel_state:
            self.btn_enterImageProcessingModel_function()
        self.ui.btn_enterImageProcessingModel.setEnabled(False)

        # Maunal Rinse Channel 模块
        if self.btn_enterRinseChannelModel_state:
            self.btn_enterRinseChannelModel_function()
        self.ui.btn_enterRinseChannelModel.setEnabled(False)

        #禁用单片机通信触发模块
        self.ui.btn_triggerCapture.setEnabled(False)
        self.ui.btn_triggerFunction.setEnabled(False)
        self.ui.btn_autoSort.setEnabled(False)
        self.ui.btn_triggerRelease.setEnabled(False)



        #断开相机的连接
        self.disconnection_camera_function()
        self.ui.btn_portConnect.setStyleSheet("background-color: #E1E1E1")
        #设置控件状态
        self.ui.cmb_fastCamera.setEnabled(True)
        self.ui.cmb_singleChip.setEnabled(True)
        self.ui.btn_refresh.setEnabled(True)

        # 相机参数设置
        self.ui.spb_ringBufferCapacity.setEnabled(True)
        self.ui.spb_pixelHeight.setEnabled(True)
        self.ui.spb_pixelWidth.setEnabled(True)
        self.ui.spb_exposureTime.setEnabled(True)     
        self.ui.spb_cameraGain.setEnabled(True)
        self.ui.spb_preTriggerBuffer.setEnabled(True)
        self.ui.spb_postTriggerBuffer.setEnabled(True)
        self.ui.spb_missEventSavePreFrames.setEnabled(True)
        
        self.ui.spb_frameRate.setEnabled(True)

    #按钮状态
    @staticmethod
    def _mcu_manual_ready(window):
        thread = getattr(window, "MCUTriggerThread", None)
        return bool(
            thread is not None and thread is getattr(window, "_mcu_connected_thread", None)
            and thread is not getattr(window, "_mcu_stop_pending", None)
            and thread.isRunning() and not _window_closing(window)
        )

    @staticmethod
    def _mcu_signal_is_current(window):
        thread = getattr(window, "MCUTriggerThread", None)
        if thread is None or thread is getattr(window, "_mcu_stop_pending", None):
            return False
        sender = getattr(window, "sender", None)
        return not callable(sender) or sender() is getattr(thread, "worker", None)

    @pyqtSlot(object)
    def slot_btn_portConnect_MCU_state(self, state):
        """单片机串口状态槽函数"""
        """单片机连接正确自动启动相机连接功能"""
        print("单片机串口打开状态", state)
        if _window_closing(self) or not MainWindow._mcu_signal_is_current(self):
            return
        if state in (0, 2):
            self._mcu_connected_thread = None
            self.ui.btn_autoSort.setEnabled(False)
            for button in (self.ui.btn_triggerCapture, self.ui.btn_triggerRelease):
                button.setEnabled(False)
            if state == 0:
                qw.QMessageBox.warning(self, "错误信息", "MCU 串口打开失败，请检查所选串口及占用。")
        elif state == 1:
            self._mcu_connected_thread = self.MCUTriggerThread
            # 高速相机可选。连接失败不能截断已就绪的 MCU 界面。
            try:
                self.connection_camera_function()
            except Exception as exc:
                print(f"高速相机连接失败，MCU 保持就绪：{exc}")
            self.ui.btn_portConnect.setStyleSheet("background-color: #4EEE94")
            self.ui.cmb_fastCamera.setEnabled(False)
            self.ui.cmb_singleChip.setEnabled(False)
            self.ui.btn_refresh.setEnabled(False)
            self.ui.spb_ringBufferCapacity.setEnabled(False)
            self.ui.spb_pixelHeight.setEnabled(False)
            self.ui.spb_pixelWidth.setEnabled(False)
            self.ui.spb_exposureTime.setEnabled(False)     
            self.ui.spb_cameraGain.setEnabled(False)
            self.ui.spb_preTriggerBuffer.setEnabled(False)
            self.ui.spb_postTriggerBuffer.setEnabled(False)
            self.ui.spb_missEventSavePreFrames.setEnabled(False)
            
            self.ui.spb_frameRate.setEnabled(False)

            #将保存视频和相机参数修改的控件释放
            self.ui.btn_enterSaveModel.setEnabled(True)
            self.ui.btn_missEventVideoSaveModel.setEnabled(True)
            #启用单片机trigger通信模块
            self.ui.btn_triggerCapture.setEnabled(True)
            self.ui.btn_triggerFunction.setEnabled(True)
            self.ui.btn_triggerRelease.setEnabled(True)

            #图像处理模块
            self.ui.btn_enterImageProcessingModel.setEnabled(True)
            # 手动润洗管道模块
            self.ui.btn_enterRinseChannelModel.setEnabled(True)

    def convert_16bit_to_8bit_fastCamera(self,frame_16bit):
        # FastCamera的图像大小为12bit 4095，用16bit储存
        # 从0-4095，线性拉伸到0-255
        scale = 255.0 / 65535
        frame_8bit = np.clip(frame_16bit* scale, 0, 255).astype(np.uint8)
        return frame_8bit

    def sCMOS_dynamic_16bit_to_8bit(self, frame_16bit, gray_max):
        return np.clip(frame_16bit * (255.0 / gray_max), 0, 255).astype(np.uint8)

    # 视频显示模块
    @pyqtSlot(object, int)
    def slot_queue_fast_camera_snapshot(self, frame, fps):
        """采集线程只覆盖一个待显示快照；图像转换在 GUI 定时器中限速执行。"""
        self._legacy_latest_fast_snapshot = (np.array(frame, copy=True), int(fps))

    @pyqtSlot(int, int)
    def slot_updata_display_fastCameraFrameIndex_FPS(self, index, fps):
        """兼容旧 worker 的 ring index 信号，转换在 latest-frame 定时器中执行。"""
        self._legacy_latest_fast_snapshot = (int(index), int(fps))

    @pyqtSlot()
    def _poll_latest_fast_camera_snapshot(self):
        snapshot = self._legacy_latest_fast_snapshot
        self._legacy_latest_fast_snapshot = None
        if snapshot is None or self.FastCameraThread is None:
            return
        frame_or_index, fps = snapshot
        if isinstance(frame_or_index, (int, np.integer)):
            self._render_fast_camera_frame_index_fps(int(frame_or_index), int(fps))
        else:
            self._render_fast_camera_frame_index_fps(-1, int(fps), frame_16bit=frame_or_index)

    def _render_fast_camera_frame_index_fps(self, index, fps, frame_16bit=None):
        """在 GUI 定时器中渲染一帧；``frame_16bit`` 为新 worker 的复制快照。"""
        self.ui.lb_FPSshow.setText("FPS:"+ str(fps))
        try:
            if frame_16bit is None:
                frame_16bit = self.FastCameraThread.ring_buffer.get_frame(index)
            if frame_16bit is None:
                return
            frame_8bit = self.sCMOS_dynamic_16bit_to_8bit(frame_16bit, self.ui.spb_fastCamera_displayGray_max.value())
            # 获取原始图像的宽度和高度
            original_height, original_width = frame_8bit.shape[:2]
            
            #判断ROI的宽和高谁大决定设为固定值
            if int(self.ui.spb_pixelHeight.value()*2) < int(self.ui.spb_pixelWidth.value()):
                # 固定显示宽度为，计算等比例的高度
                display_width = 600
                aspect_ratio = original_height / original_width
                display_height = int(display_width * aspect_ratio)
            else:
                # 固定显示高度，计算等比例的宽度
                display_height = 300
                aspect_ratio = original_width / original_height 
                display_width = int(display_height * aspect_ratio)
            # 调整图像大小为 
            display_frame = cv2.resize(cv2.cvtColor(frame_8bit, cv2.COLOR_GRAY2BGR), (display_width, display_height))
            # 计算缩放后的ROI
            self.Ratio_x = display_width/original_width
            self.Ratio_y = display_width/original_width
            # ROI 显示      
            if self.btn_cellFlowThroughROI_view_state:
                # release ROI 显示淡黄色显示
                self.ROI_live_view(display_frame,self.cellFlowThroughROI_X,self.cellFlowThroughROI_Y,self.cellFlowThroughROI_width,self.cellFlowThroughROI_height,150,220,255) # BGR #FFDC96
            if self.btn_captureROI_view_state:
                # 获取UI上的ROI坐标 cell capture
                self.ROI_live_view(display_frame,self.cellFlowThroughROI_X+self.captureROI_X,self.cellFlowThroughROI_Y,self.captureROI_width,self.cellFlowThroughROI_height,144,238,144) # BGR #90EE90         
            if self.btn_trappedROI_view_state:
                # trapped ROI 显示 粉红色显示
                self.ROI_live_view(display_frame,self.trappedROI_X,self.trappedROI_Y,self.trappedROI_width,self.trappedROI_height,204,204,255)  # BGR #FFCCCC
            if self.btn_sortROI_view_state:
                self.ROI_live_view(display_frame,self.sortROI_X,self.sortROI_Y,self.sortROI_width,self.sortROI_height,235,206,135)  # BGR #87CEEB
             
            if self.btn_collectedROI_view_state:
                # 搜集的细胞ROI鲜红色
                self.ROI_live_view(display_frame,self.collectedROI_X,self.collectedROI_Y,self.collectedROI_width,self.collectedROI_height,255,221,231) # BGR #E7DDFF
            
            # 将 numpy 格式的图像转换为 QImage
            h, w, ch = display_frame.shape
            bytes_per_line = ch * w
            q_img = QImage(display_frame.data, w, h, bytes_per_line, QImage.Format_BGR888)
            # 将 QImage 转换为 QPixmap
            pixmap = QPixmap.fromImage(q_img)
            # 设置 QLabel 显示图像
            self.ui.lb_cameraView.setPixmap(pixmap)
            # 确保图像在 QLabel 中居中显示
            self.ui.lb_cameraView.setAlignment(Qt.AlignCenter)
            cv2.rectangle
            self.index_number += 1
            "每显示2帧,刷新一次二值化图像,相当于20FPS刷新次数"
            if self.index_number % 2 == 0:
                #高斯模糊
                blur_frame = cv2.GaussianBlur(frame_16bit, (3,3),sigmaX=0.8)
                # 如果开启图像提取的话，将当前帧复制给背景图片变量
                if self.btn_backgroundExtract_state:
                    self.background_frame = blur_frame.copy()
                    # 发送背景图片给图像处理线程，用于做背景
                    self.signal_sendBackgroundFrame.emit(self.background_frame)
                    self.btn_backgroundExtract_state = False
                "用来显示差值ROI图像"
                if self.background_frame is None:
                    #print("bg=none")
                    return      
                # 严格校验尺寸和通道数
                if blur_frame.shape != self.background_frame.shape:
                    print("警告:背景与当前ROI尺寸/类型不匹配，已自动清除背景")
                    self.background_frame = None
                    return  # 提前返回避免后续错误
                """# 计算差值，只保留变暗区域（细胞）
                diff_frame = cv2.subtract(self.background_frame, blur_frame)  # 背景 - 当前帧"""

                # 关键修改1：计算绝对差值（同时捕获亮区和暗区变化）
                diff_frame = cv2.absdiff(self.background_frame, blur_frame)  # 替换原来的subtract 
                # 阈值处理需调整范围（0-65535）[1,5](@ref)
                _, binary = cv2.threshold(diff_frame, 
                                        self.ui.spb_threshold_Bi.value(),  # 需确保阈值参数是16位范围
                                        65535,                 # 16位最大值
                                        cv2.THRESH_BINARY)
                # 将16位二值图像转换为8位
                binary_8bit = cv2.convertScaleAbs(binary, alpha=255.0/65535.0)

                # 形态学处理
                closed = cv2.morphologyEx(binary_8bit, cv2.MORPH_CLOSE, self.kernel, iterations=1)
                opened = cv2.morphologyEx(closed, cv2.MORPH_OPEN, self.kernel, iterations=1)
                for i in (1,2,3,4):
                    roi_x, roi_y, roi_w, roi_h = self.roi_way[i]
                    if i in (1, 3, 4):
                        diff_roi_frame = self._roi_background_diff(frame_16bit, roi_x, roi_y, roi_w, roi_h)
                    else:
                        diff_roi_frame = opened[roi_y:roi_y+roi_h, roi_x:roi_x+roi_w]
                    diff_display_view = self.roi_diff_disply_lb[i]
                    self.display_ROI_image(diff_roi_frame,diff_display_view)
                self.display_ROI_image(opened,self.ui.lb_cameraView_BgDiff_Bi)
        except Exception as e:
            print(f"显示错误: {str(e)}")

    def _mf_sort_keyframe_labels(self, placeholder, note):
        """Three representations of one Sort ROI decision; never three camera time points."""
        for label, title in (
            (self.ui.lb_sortROIView_original, "原图"),
            (self.ui.lb_sortROIView_processed, "二值图"),
            (self.ui.lb_sortROIView_target, "目标轮廓"),
        ):
            label.setToolTip(f"{title}：{note}")
            if placeholder is not None:
                label.setText(f"{title}\n{placeholder}")

    @pyqtSlot(object) #处理后的ROI显示

    def slot_display_processed_ROI_image(self,ROI_para):
        """把数据记录的所有都初始化为None"""
        ID   = "None" 
        roi_x= "None"
        roi_y= "None"
        roi_w= "None"
        roi_h= "None"
        total_number= "None"
        miss_number= "None"
        algorithm_time= "None"
        interval_time= "None"
        cell_area= "None"
        cell_cX= "None"
        cell_cY= "None"
        bottom= "None"
        """显示ROI图像"""
        """耗时400-800us"""
        imageProcessing_way = ROI_para["imageProcessing_way"] #非控件
        if imageProcessing_way == 3:
            # GUI delivery can lag MCU completion or cancellation. A legitimate
            # result for the current (even completed) round is still displayable.
            session = ROI_para.get("session_id")
            if session is not None and (session != self._mf_auto_run_id or _window_closing(self)):
                return
        #ID_add              = ROI_para["ID_add"] 这是固定的，只有0会+1
        algorithm_time      = math.ceil(ROI_para["algorithm_time"])
        interval_time       = ROI_para["interval_time"]
        total_add           = ROI_para["total_add"]
        miss_add            = ROI_para["miss_add"]
        cell_area           = ROI_para["cell_area"]          
        cell_cX             = ROI_para["cell_cX"]            
        cell_cY             = ROI_para["cell_cY"]           
        roi_frame           = ROI_para["roi_frame"]          
        processed_frame     = ROI_para["processed_frame"]    
        target_frame        = ROI_para["target_frame"]  
        processing_state    = ROI_para["processing_state"] #非控件 1:√; 0:X
        
        if imageProcessing_way not in self.roi_display_widgets:
            return "wrong image processor state"
        roi_x, roi_y, roi_w, roi_h = self.roi_way[imageProcessing_way]
        imgROIName,original_view, processed_view, target_view= self.roi_display_widgets[imageProcessing_way]
        #参数: 1.ID; 2.area; 3.X; 4.Y; 5.total; 6.miss;  7.算法时间; 8. 间隔时间; 9.筛选状态


        if imageProcessing_way == 0: # cell flow through _roi
            ID_lb ,area_lb, x_lb, y_lb,total_lb,algorithm_time_lb,interval_time_lb = self.roi_display_lb[imageProcessing_way]
            self.cell_ID += 1
            self._mf_held_has_roi_id = True
            self.totalNumb_capture = self.totalNumb_capture + total_add
            ID = self.cell_ID
            total_number = self.totalNumb_capture
            miss_number  = "NULL"
            "单独把Capture ROI提出来"
            capture_roi_x = self.captureROI_X
            capture_roi_width = self.captureROI_width
            capture_roi_frame = roi_frame[:, capture_roi_x:capture_roi_x+capture_roi_width]
            capture_processed_frame = processed_frame[:, capture_roi_x:capture_roi_x+capture_roi_width]
            capture_target_frame = target_frame[:, capture_roi_x:capture_roi_x+capture_roi_width]
            #显示原始图像
            self.display_ROI_image(capture_roi_frame,self.ui.lb_captureROIView_original)
            #显示形态学运算后的二值化图像
            self.display_ROI_image(capture_processed_frame,self.ui.lb_captureROIView_processed)
            #显示把目标颗粒轮廓勾勒出来的原始图像
            self.display_ROI_image(capture_target_frame,self.ui.lb_captureROIView_target)

            ID_lb.setText(str(self.cell_ID))
            area_lb.setText(str(cell_area))
            x_lb.setText(str(cell_cX))
            y_lb.setText(str(cell_cY))
            total_lb.setText(str(self.totalNumb_capture))
            algorithm_time_lb.setText(str(algorithm_time))
            interval_time_lb.setText(str(interval_time))

        elif imageProcessing_way == 1: # trapped_roi
            ID_lb ,area_lb,total_lb,miss_lb,roi_state_lb = self.roi_display_lb[imageProcessing_way]
            self.totalNumb_trapped = self.totalNumb_trapped + total_add
            self.trappedCell_miss  = self.trappedCell_miss + miss_add
            total_number = self.totalNumb_trapped
            miss_number  = self.trappedCell_miss
            ID =self.cell_ID
            ID_lb.setText(str(self.cell_ID))
            area_lb.setText(str(cell_area))
            total_lb.setText(str(self.totalNumb_trapped))
            miss_lb.setText(str(self.trappedCell_miss))
            if not self._mf_capture_held:
                roi_state_lb.setText(str(processing_state))

        elif imageProcessing_way == 2: # relese_roi
            ID_lb,total_lb,algorithm_time_lb,interval_time_lb = self.roi_display_lb[imageProcessing_way]
            self.totalNumb_relese = self.totalNumb_relese + total_add
            ID =self.cell_ID
            ID_lb.setText(str(self.cell_ID))
            total_lb.setText(str(self.totalNumb_relese))
            algorithm_time_lb.setText(str(algorithm_time))
            interval_time_lb.setText(str(interval_time))

        elif imageProcessing_way == 3: # sort_roi
            ID_lb, area_lb, x_lb, y_lb, total_lb, miss_lb, algorithm_time_lb, interval_time_lb, roi_state_lb = self.roi_display_lb[imageProcessing_way]
            self.totalNumb_sort += total_add
            self._mf_sort_view_has_result = True
            note = ROI_para.get("keyframe_note", "同一帧的 Sort ROI 判定结果")
            self._mf_sort_keyframe_labels("无有效帧" if roi_frame is None else None, note)
            roi_state_lb.setToolTip(note)
            self.sortCell_miss += miss_add
            ID = self.cell_ID
            total_number = self.totalNumb_sort
            miss_number = self.sortCell_miss
            ID_lb.setText(str(ID))
            area_lb.setText(str(cell_area))
            x_lb.setText(str(cell_cX))
            y_lb.setText(str(cell_cY))
            total_lb.setText(str(total_number))
            miss_lb.setText(str(miss_number))
            algorithm_time_lb.setText(str(algorithm_time))
            interval_time_lb.setText(str(interval_time))
            roi_state_lb.setText(str(processing_state))

        elif imageProcessing_way == 4: # collected_roi
            ID_lb ,area_lb, x_lb, y_lb,total_lb,miss_lb,algorithm_time_lb,interval_time_lb,roi_state_lb = self.roi_display_lb[imageProcessing_way]
            self.totalNumb_collected = self.totalNumb_collected + total_add
            self.collectedCell_miss  = self.collectedCell_miss + miss_add
            ID = self.cell_ID
            ID_lb.setText(str(self.cell_ID))
            area_lb.setText(str(cell_area))
            x_lb.setText(str(cell_cX))
            y_lb.setText(str(cell_cY))
            total_lb.setText(str(self.totalNumb_collected))
            miss_lb.setText(str(self.collectedCell_miss))
            algorithm_time_lb.setText(str(algorithm_time))
            interval_time_lb.setText(str(interval_time))
            roi_state_lb.setText(str(processing_state))

        elif imageProcessing_way == 7: # function_measurement_roi
            ID_lb ,total_lb,miss_lb,roi_state_lb,bottom_lb = self.roi_display_lb[imageProcessing_way]
            ID = self.cell_ID
            self.totalNumb_functionMeasurement_end = self.totalNumb_functionMeasurement_end + total_add
            self.functionMeasurement_end_miss  = self.functionMeasurement_end_miss + miss_add
            ID_lb.setText(str(self.cell_ID))
            total_lb.setText(str(self.totalNumb_functionMeasurement_end))
            miss_lb.setText(str(self.functionMeasurement_end_miss))
            roi_state_lb.setText(str(processing_state))
            bottom = ROI_para["max_bottom_y"]
            bottom_lb.setText(str(bottom))
 
        #创建带有时间戳的数据记录
        record = {
            'ID':ID,
            'roi_x': roi_x,
            'roi_y': roi_y,
            'roi_w': roi_w,
            'roi_h': roi_h,
            'total_number':total_number,
            'miss_number':miss_number,
            'algorithm_time_μs' : algorithm_time,
            'interval_time_μs' : interval_time,
            'cell_area' : cell_area,
            'cell_cX' : cell_cX,
            'cell_cY' : cell_cY,
            'timestamp': datetime.now().strftime("%H:%M:%S:%f")[:-3],#保留到毫秒
            'processing_way': ROI_para["imageProcessing_way"],  # 保留处理类型标识
            'Lenth(bottom)':bottom,
        }
        # 加入统一队列
        self.roi_data_queue.append(record)
        #显示队列的元素个数
        self.ui.spb_roiDataNumber.setValue(len(self.roi_data_queue))
        
        # Invalid ROI/background can be a recorded miss without any real image.
        # Do not pass missing pixels to Qt/OpenCV or publish substitute bitmaps.
        if imageProcessing_way == 3 and roi_frame is None:
            return
        #显示原始图像
        self.display_ROI_image(roi_frame,original_view)
        #显示形态学运算后的二值化图像
        self.display_ROI_image(processed_frame,processed_view)
        #显示把目标颗粒轮廓勾勒出来的原始图像
        self.display_ROI_image(target_frame,target_view)

        if self.btn_saveROIImage_state:
            self.save_ROI_image(roi_frame,imgROIName,"Original")
            self.save_ROI_image(processed_frame,imgROIName,"Binary")
            self.save_ROI_image(target_frame,imgROIName,"processed")

    def display_ROI_image(self, frame, ui_lb_View):
        try:
            # All ROI image widgets are AspectFitImageLabel. Keep the whole crop
            # at native resolution; the widget scales it once, even after a resize.
            pixels = np.ascontiguousarray(frame, dtype=np.uint8)
            h, w = pixels.shape
            if not h or not w:
                return
            image = QImage(pixels.data, w, h, pixels.strides[0], QImage.Format_Grayscale8)
            ui_lb_View.setPixmap(QPixmap.fromImage(image.copy()))
            ui_lb_View.setAlignment(Qt.AlignCenter)
        except Exception as e:
            print(f"显示错误: {str(e)}")

    def _roi_background_diff(self, frame_16bit, roi_x, roi_y, roi_w, roi_h):
        roi_frame = frame_16bit[roi_y:roi_y+roi_h, roi_x:roi_x+roi_w]
        roi_background_frame = self.background_frame[roi_y:roi_y+roi_h, roi_x:roi_x+roi_w]
        if roi_frame.shape != (roi_h, roi_w) or roi_background_frame.shape != (roi_h, roi_w):
            return np.zeros((max(roi_h, 1), max(roi_w, 1)), dtype=np.uint8)
        blur_roi_frame = cv2.GaussianBlur(roi_frame.astype(np.float32), (3,3), sigmaX=0.8).astype(np.uint16)
        diff_roi_frame = cv2.absdiff(roi_background_frame, blur_roi_frame)
        _, binary = cv2.threshold(
            diff_roi_frame,
            self.ui.spb_threshold_Bi.value(),
            65535,
            cv2.THRESH_BINARY,
        )
        binary_8bit = cv2.convertScaleAbs(binary, alpha=255.0/65535.0)
        kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3,3))
        closed = cv2.morphologyEx(binary_8bit, cv2.MORPH_CLOSE, kernel, iterations=1)
        return cv2.morphologyEx(closed, cv2.MORPH_OPEN, kernel, iterations=1)

    def ROI_live_view(self,display_frame,roi_x,roi_y,width,height,B,G,R):
        """显示框选ROI的区域"""
        x_scaled = int(roi_x * self.Ratio_x)
        y_scaled = int(roi_y * self.Ratio_y)
        width_scaled = int(width * self.Ratio_x)
        height_scaled = int(height * self.Ratio_y)
        cv2.rectangle(display_frame,(x_scaled , y_scaled),(x_scaled + width_scaled, y_scaled + height_scaled),(B,G,R),1)

    def save_ROI_image(self,frame,imgROIName,imgClassName):
        """把 ROI 图像快照交给后台写盘线程，保持旧目录/命名格式。"""
        frame = np.array(frame, copy=True)
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-4]  # 去掉最后三位微秒，保留到毫秒
        folder_name = Path(str(time.strftime("%Y%m%d")) + "_image")
        filename = folder_name / f"{timestamp}_{imgROIName}_{imgClassName}.jpg"

        def _write():
            folder_name.mkdir(parents=True, exist_ok=True)
            if not cv2.imwrite(str(filename), frame):
                raise OSError(f"OpenCV failed to write {filename}")
            return str(filename)

        # 晚到的结果是关窗前已拍到的数据，关窗过程中照常写；写盘线程池在关窗收尾
        # （_close_system_final）关掉之后再到的只能丢弃：submit 会抛 RuntimeError，槽里抛错会让进程退出。
        try:
            self._roi_image_executor.submit(_write)
        except RuntimeError as exc:
            print(f"ROI 图像写盘线程池已关闭，丢弃 {filename}：{exc}")

    # Fast Camera Video Save 模块 
    def btn_enterSaveModel_function(self):
        if self.btn_enterVideoSaveModel_state:
            self.ui.btn_enterSaveModel.setStyleSheet("background-color: #E1E1E1")
            self.btn_enterVideoSaveModel_state = False
            self.FastCameraThread.camera_worker.trigger_buffer.btn_videoSavingModel_state = False #是否进入图像保存模式，即开始记录pre_trigger的数据
            self.ui.btn_snap.setEnabled(False)
            self.ui.btn_triggerSaveVideo.setEnabled(False)
        else:
            # 关窗开始后不再进入录像保存模式；已在模式里的照常退出（上一支是停止类）。
            if _window_closing(self):
                return
            # 初始化关闭标识
            self.clouseVideoSivingModel = False
            self.ui.btn_enterSaveModel.setStyleSheet("background-color: #4EEE94")
            self.btn_enterVideoSaveModel_state = True
            self.FastCameraThread.camera_worker.trigger_buffer.btn_videoSavingModel_state = True
            self.ui.btn_snap.setEnabled(True)
            self.ui.btn_triggerSaveVideo.setEnabled(True)            
            if self.btn_missEventVideoSaveModel_state:
                self.btn_missEventVideoSaveModel_function()

    # sCMOS Video Save 模块 
    def btn_sCMOS_enterSaveModel_function(self):
        if self.btn_sCMOS_enterSaveModel_state:
            self.ui.btn_sCMOS_enterSaveModel.setStyleSheet("background-color: #E1E1E1")
            self.btn_sCMOS_enterSaveModel_state = False
            self.sCMOSCameraThread.sCMOS_camera_worker.sCMOS_trigger_buffer.btn_videoSavingModel_state = False #是否进入图像保存模式，即开始记录pre_trigger的数据
            self.ui.btn_sCMOS_snap.setEnabled(False)
            self.ui.btn_sCMOS_videoSave.setEnabled(False)
        else:
            # 初始化关闭标识
            self.clouse_sCMOSVideoSivingModel = False 
            self.btn_sCMOS_enterSaveModel_state = False
            self.ui.btn_sCMOS_enterSaveModel.setStyleSheet("background-color: #4EEE94")
            self.btn_sCMOS_enterSaveModel_state = True
            self.sCMOSCameraThread.sCMOS_camera_worker.sCMOS_trigger_buffer.btn_videoSavingModel_state = True
            self.ui.btn_sCMOS_snap.setEnabled(True)
            self.ui.btn_sCMOS_videoSave.setEnabled(True)  

    def btn_missEventVideoSaveModel_function(self):
        if self.btn_missEventVideoSaveModel_state:
            self.btn_missEventVideoSaveModel_state = False
            self.ui.btn_missEventVideoSaveModel.setStyleSheet("background-color: #E1E1E1")
        else:
            # 关窗开始后不再开启漏检事件录像；已开着的照常关。
            if _window_closing(self):
                return
            self.btn_missEventVideoSaveModel_state = True
            self.ui.btn_missEventVideoSaveModel.setStyleSheet("background-color: #4EEE94")
            if self.btn_enterVideoSaveModel_state:
                self.btn_enterSaveModel_function()   
        self.update_image_processing_para()     

    def btn_sCMOS_snap_function(self):
        """sCMOS保存单张图片"""
        self.ui.btn_sCMOS_snap.setEnabled(False)
        self.sCMOSCameraThread.sCMOS_camera_worker.cameraSnap_state = True
        self.ui.btn_sCMOS_snap.setEnabled(True)

    def btn_sCMOS_videoSave_function(self):
        """触发保存视频"""
        if self.btn_sCMOS_enterSaveModel_state:
            try:
                # 触发保存事件
                self.sCMOSCameraThread.sCMOS_camera_worker.sCMOS_trigger_buffer.trigger_event()
                # 更新按钮状态为保存中
                self.ui.btn_sCMOS_videoSave.setStyleSheet("background-color: #4EEE94")
                self.ui.btn_sCMOS_videoSave.setEnabled(False)  # 防止重复点击
            except Exception as e:
                print(f"触发保存失败: {e}")

    @pyqtSlot(int)
    def slot_handle_sCMOS_save_video_finished(self, state):
         """处理保存完成信号,隔离信号,不然会一直触发trigger"""
         if state == 1:
            # 恢复按钮状态
            self.ui.btn_sCMOS_videoSave.setEnabled(True)
            self.ui.btn_sCMOS_videoSave.setStyleSheet("background-color: #E1E1E1")
            self.btn_sCMOS_enterSaveModel_function()

    def btn_snap_function(self):
        """fastCamera保存单张图片"""
        # 关窗开始后不再截图。
        if _window_closing(self):
            return
        self.ui.btn_snap.setEnabled(False)
        self.FastCameraThread.camera_worker.cameraSnap_state = True
        self.ui.btn_snap.setEnabled(True)

    def btn_triggerSaveVideo_function(self):
        """触发保存视频"""
        # 关窗开始后不再触发保存；关窗前已接单的一轮 Capture 经信号走到这里也一样拒绝。
        if _window_closing(self):
            return
        if self.btn_enterVideoSaveModel_state:
            try:
                # 触发保存事件
                self.FastCameraThread.camera_worker.trigger_buffer.trigger_event()
                # 更新按钮状态为保存中
                self.ui.btn_triggerSaveVideo.setStyleSheet("background-color: #4EEE94")
                self.ui.btn_triggerSaveVideo.setEnabled(False)  # 防止重复点击
            except Exception as e:
                print(f"触发保存失败: {e}")

    @pyqtSlot(int)
    def slot_handle_save_video_finished(self, state):
         """处理保存完成信号,隔离信号,不然会一直触发trigger"""
         if state == 1:
            # 恢复按钮状态
            self.ui.btn_triggerSaveVideo.setEnabled(True)
            self.ui.btn_triggerSaveVideo.setStyleSheet("background-color: #E1E1E1")
            if self.clouseVideoSivingModel:
                self.btn_enterSaveModel_function()

    @pyqtSlot()
    def slot_closeVideoSavingModel(self):
        self.clouseVideoSivingModel = True

    # Trigger Control 模块
    def btn_triggerCapture_function(self):
        if (not MainWindow._mcu_manual_ready(self) or self._mf_manual_release_pending
                or self._mf_sort_state != "idle" or self._mf_auto_sort_blocked):
            return
        self._mf_take_manual_control()
        if not self._mf_capture_held:
            self._mf_held_has_roi_id = False
        self._mf_capture_held = True
        self._mf_auto_sort_blocked = False
        self._mf_capture_pulse_pending = True
        self._mf_render_run(0)
        self.ui.lb_trappedROI_state.setText("已发送捕获")
        self.ui.lb_autoSortStatus.setText("捕获脉冲进行中")
        self.ui.btn_triggerCapture.setEnabled(False)
        self.signal_btn_triggerCapture.emit()

    @pyqtSlot()
    def _mf_capture_pulse_started(self):
        if MainWindow._mcu_signal_is_current(self) and not _window_closing(self):
            self._mf_capture_pulse_pending = True
            self.ui.lb_autoSortStatus.setText("捕获脉冲进行中")
            mode = 1 if self.btn_runScreenCell_single_state else 2 if self.btn_runScreenCell_continue_state else 0
            self._mf_render_run(mode)

    @pyqtSlot()
    def slot_btn_triggerCapture_finish(self):
        if MainWindow._mcu_signal_is_current(self):
            self._mf_capture_pulse_pending = False
            mode = 1 if self.btn_runScreenCell_single_state else 2 if self.btn_runScreenCell_continue_state else 0
            self._mf_render_run(mode)
            if mode:
                self.ui.lb_autoSortStatus.setText("等待 Trapped ROI")
            elif self._mf_capture_held and not self._mf_auto_sort_blocked and self._mf_sort_state == "idle":
                self.ui.lb_autoSortStatus.setText("保持细胞，可再次启动或 Auto Sort")
            if (not self._mf_manual_release_pending and self._mf_sort_state == "idle"
                    and not self._mf_auto_sort_blocked):
                self.ui.btn_triggerCapture.setEnabled(MainWindow._mcu_manual_ready(self))

    def _mf_begin_manual_release(self):
        if (not MainWindow._mcu_manual_ready(self) or self._mf_manual_release_pending
                or self._mf_sort_state != "idle"):
            return
        if any(getattr(self, "btn_rinseChannel" + channel + "_state", False)
               for channel in ("Capture", "Release", "Sort")):
            print("请先关闭 Rinse Channel，再发送人工释放指令。")
            return
        self._mf_take_manual_control()
        self._mf_manual_release_pending = "release"
        self._mf_render_run(0)
        # Do not interleave a second valve command with the timed manual Release.
        for b in (self.ui.btn_triggerCapture, self.ui.btn_triggerRelease):
            b.setEnabled(False)
        self.signal_btn_triggerRelease.emit()

    @pyqtSlot(str)
    def _mf_pressure_failed(self, reason):
        if _window_closing(self) or not MainWindow._mcu_signal_is_current(self):
            return
        self._mf_manual_release_pending = None
        self._mf_capture_held = True
        self._mf_capture_pulse_pending = False
        self._mf_auto_sort_blocked = True
        self._mf_render_run(0)
        self.ui.lb_autoSortStatus.setText("阀状态未确认")
        self.ui.lb_trappedROI_state.setText("阀指令未确认，请检查串口")
        self.ui.lb_trappedROI_state.setToolTip(f"{reason}。若命令部分写入或阀状态不明，请先核实并重新连接，再人工放行。")
        self.ui.btn_triggerCapture.setEnabled(False)
        self.ui.btn_triggerRelease.setEnabled(MainWindow._mcu_manual_ready(self))
        print(f"阀指令发送失败；不会自动放行或重新筛选：{reason}")

    def _mf_finish_manual_release(self):
        if not MainWindow._mcu_signal_is_current(self) or self._mf_manual_release_pending != "release":
            return
        self._mf_manual_release_pending = None
        self._mf_capture_held = False
        self._mf_capture_pulse_pending = False
        self._mf_held_has_roi_id = False
        self._mf_auto_sort_blocked = False
        self._mf_render_run(0)
        self.ui.lb_autoSortStatus.setText("等待捕获")
        self.ui.lb_trappedROI_state.setText("人工释放指令已完成")
        self.ui.lb_trappedROI_state.setToolTip("")
        for b in (self.ui.btn_triggerCapture, self.ui.btn_triggerRelease):
            b.setEnabled(MainWindow._mcu_manual_ready(self))

    def btn_triggerRelease_function(self):
        self._mf_begin_manual_release()

    @pyqtSlot()
    def slot_btn_triggerRelease_finish(self):
        self._mf_finish_manual_release()

    @pyqtSlot()
    def slot_btn_triggerFunction_function(self):
        """"Function只等待设定时间,不向单片机发送指令"""
        if _window_closing(self):
            return
        self.ui.btn_triggerFunction.setEnabled(False)
        QTimer.singleShot(
            int(self.ui.spb_triggerFunction_time.value()),
            Qt.PreciseTimer,
            self._finish_manual_function_wait,
        )

    @pyqtSlot()
    def _finish_manual_function_wait(self):
        """手动Function按钮只负责等待,不进入自动分选判定。"""
        self.ui.btn_triggerFunction.setEnabled(True)

    @pyqtSlot()
    def slot_btn_triggerFunction_finish(self):
        # A late Function completion from an old session is not authorization to release.
        self.ui.btn_triggerFunction.setEnabled(True)

    # 手动rinse 管道 模块
    def btn_rinseChannelCapture_function(self):
        """手动控制润洗筛选通道"""
        # 关窗开始后不再开启新的通道动作；已开着的照常关（OFF 是停止类）。
        if (_window_closing(self) or self._mf_manual_release_pending or self._mf_sort_state != "idle") and not self.btn_rinseChannelCapture_state:
            return
        if self.btn_rinseChannelCapture_state:
            self.ui.btn_rinseChannelCapture.setStyleSheet("background-color: #E1E1E1")
            self.btn_rinseChannelCapture_state = False
            self.ui.btn_rinseChannelSort.setEnabled(True)
            self.ui.btn_rinseChannelRelease.setEnabled(True)
            self.ui.btn_enterRinseChannelModel.setEnabled(True)
            self.signal_btn_rinseChannel_OFF.emit()
        else:
            self.ui.btn_rinseChannelCapture.setStyleSheet("background-color: #4EEE94")
            self.btn_rinseChannelCapture_state = True
            self.ui.btn_rinseChannelSort.setEnabled(False)
            self.ui.btn_rinseChannelRelease.setEnabled(False)
            self.ui.btn_enterRinseChannelModel.setEnabled(False)
            self.signal_btn_rinseChannelCapture.emit()

    def btn_rinseChannelSort_function(self):
        """手动控制润洗筛选通道"""
        # 关窗开始后不再开启新的通道动作；已开着的照常关（OFF 是停止类）。
        if (_window_closing(self) or self._mf_manual_release_pending or self._mf_sort_state != "idle") and not self.btn_rinseChannelSort_state:
            return
        if self.btn_rinseChannelSort_state:
            self.ui.btn_rinseChannelSort.setStyleSheet("background-color: #E1E1E1")
            self.btn_rinseChannelSort_state = False
            self.ui.btn_rinseChannelCapture.setEnabled(True)
            self.ui.btn_rinseChannelRelease.setEnabled(True)
            self.ui.btn_enterRinseChannelModel.setEnabled(True)
            self.signal_btn_rinseChannel_OFF.emit()
        else:
            self.ui.btn_rinseChannelSort.setStyleSheet("background-color: #4EEE94")
            self.btn_rinseChannelSort_state = True
            self.ui.btn_rinseChannelCapture.setEnabled(False)
            self.ui.btn_rinseChannelRelease.setEnabled(False)
            self.ui.btn_enterRinseChannelModel.setEnabled(False)
            self.signal_btn_rinseChannelSort.emit()

    def btn_rinseChannelRelease_function(self):
        """手动控制润洗筛选通道"""
        # 关窗开始后不再开启新的通道动作；已开着的照常关（OFF 是停止类）。
        if (_window_closing(self) or self._mf_manual_release_pending or self._mf_sort_state != "idle") and not self.btn_rinseChannelRelease_state:
            return
        if self.btn_rinseChannelRelease_state:
            self.ui.btn_rinseChannelRelease.setStyleSheet("background-color: #E1E1E1")
            self.btn_rinseChannelRelease_state = False
            self.ui.btn_rinseChannelSort.setEnabled(True)
            self.ui.btn_rinseChannelCapture.setEnabled(True)
            self.ui.btn_enterRinseChannelModel.setEnabled(True)
            self.signal_btn_rinseChannel_OFF.emit()
        else:
            self.ui.btn_rinseChannelRelease.setStyleSheet("background-color: #4EEE94")
            self.btn_rinseChannelRelease_state = True
            self.ui.btn_rinseChannelSort.setEnabled(False)
            self.ui.btn_rinseChannelCapture.setEnabled(False)
            self.ui.btn_enterRinseChannelModel.setEnabled(False)
            self.signal_btn_rinseChannelRelease.emit()

            #发送信号开启。。。
    def btn_enterRinseChannelModel_function(self):
        # 关窗开始后不再进入冲洗模式；已在冲洗模式时退出（含关掉正开着的通道）照常。
        if (_window_closing(self) or self._mf_sort_state != "idle") and not self.btn_enterRinseChannelModel_state:
            return
        if self.btn_enterRinseChannelModel_state:
            self.ui.btn_enterRinseChannelModel.setStyleSheet("background-color: #E1E1E1")
            self.btn_enterRinseChannelModel_state = False
            # 判断是否有工作的模块
            if self.btn_rinseChannelCapture_state:
                self.btn_rinseChannelCapture_function()
            elif self.btn_rinseChannelRelease_state:
                self.btn_rinseChannelRelease_function()
            elif self.btn_rinseChannelSort_state:
                self.btn_rinseChannelSort_function()
            self.ui.btn_rinseChannelSort.setEnabled(False)
            self.ui.btn_rinseChannelCapture.setEnabled(False)
            self.ui.btn_rinseChannelRelease.setEnabled(False)
            #发送信号关闭。。。
        else:
            self.ui.btn_enterRinseChannelModel.setStyleSheet("background-color: #4EEE94")
            self.btn_enterRinseChannelModel_state = True
            self.ui.btn_rinseChannelSort.setEnabled(True)
            self.ui.btn_rinseChannelCapture.setEnabled(True)
            self.ui.btn_rinseChannelRelease.setEnabled(True)
        self._mf_update_auto_sort_button()

    def btn_sCMOS_enterSaveModel_function(self):
        # 关窗开始后不再弹提示框（这三个入口已停用，不碰硬件）。
        if _window_closing(self):
            return
        qw.QMessageBox.information(self, "SIM Preview", "SIM preview mode does not use the old sCMOS save module.")

    def btn_sCMOS_snap_function(self):
        if _window_closing(self):
            return
        qw.QMessageBox.information(self, "SIM Preview", "Snapshot saving for the legacy sCMOS module has been disabled.")

    def btn_sCMOS_videoSave_function(self):
        if _window_closing(self):
            return
        qw.QMessageBox.information(self, "SIM Preview", "Video saving for the legacy sCMOS module has been disabled.")

    @pyqtSlot(int)
    def slot_handle_sCMOS_save_video_finished(self, state):
        self.ui.btn_sCMOS_videoSave.setEnabled(False)
        self.ui.btn_sCMOS_videoSave.setStyleSheet("background-color: #E1E1E1")
