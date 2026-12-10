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
import sys
from PyQt5.QtCore import (
    QEvent,
    QMetaObject,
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
import json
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
from sim_control.config_store import app_config_to_dict
from sim_control.sim_camera_presets import DEFAULT_SIM_CAMERA_SIZE, size_from_sim_camera_label
from sim_control.main_window import SimMainWindow
from sim_control.main_window.helpers import (
    SIM_EXPOSURE_DEFAULT_MS,
    _ConnectWorker,
    _GuiCallbackBridge,
    normalize_legacy_sim_exposure_setting,
)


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
    signal_btn_triggerReleaseSort    = pyqtSignal()
    signal_btn_triggerRelease        = pyqtSignal() 
    signal_updataFastCamera_maxGray  = pyqtSignal(int) 
    signal_setImageProcessingWay_UIThread = pyqtSignal(int) #改变ROI的识别模式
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
        self.ui.spb_triggerReleaseSort_time.valueChanged.connect(self.update_image_processing_para)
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
        self.ui.btn_triggerReleaseSort.setEnabled(False)
        self.ui.btn_triggerRelease.setEnabled(False)
        self.ui.btn_triggerFunction.setEnabled(False)
        self.ui.btn_triggerCapture.clicked.connect(self.btn_triggerCapture_function)    # Trigger单片机发送信号的按钮连接
        self.ui.btn_triggerReleaseSort.clicked.connect(self.btn_triggerReleaseSort_function)
        self.ui.btn_triggerRelease.clicked.connect(self.btn_triggerRelease_function)
        self.ui.btn_triggerFunction.clicked.connect(self.slot_btn_triggerFunction_function)
                
        #单片机信号发生变化时更新子线程的参数
        self.ui.spb_triggerCapture_time.valueChanged.connect(self.updata_MCU_tirgger_para)
        self.ui.spb_triggerReleaseSort_time.valueChanged.connect(self.updata_MCU_tirgger_para)
        self.ui.spb_triggerRelease_time.valueChanged.connect(self.updata_MCU_tirgger_para)
        self.ui.spb_triggerFunction_time.valueChanged.connect(self.updata_MCU_tirgger_para)
           
        """Image Processing Settings 模块"""
        self.ui.spb_trapFrames.setEnabled(False)
        self.ui.spb_trapBalance_Time.setEnabled(False)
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
        self.ui.spb_collectFrames.valueChanged.connect(self.update_image_processing_para)
        self.ui.spb_trapFrames.valueChanged.connect(self.update_image_processing_para)
        self.ui.spb_trapFrames.valueChanged.connect(self.updata_MCU_tirgger_para)
        self.ui.spb_trapBalance_Time.valueChanged.connect(self.updata_MCU_tirgger_para)
        self.ui.chb_isTarget.toggled.connect(self.updata_MCU_tirgger_para)
        self.ui.btn_runScreenCell_continue.clicked.connect(self.update_image_processing_para)
        self.ui.btn_runScreenCell_single.clicked.connect(self.update_image_processing_para)
        
        # 发送参数
        # 将Image trigger的按钮和函数连接
        self.ui.btn_recountCell_number.clicked.connect(self.btn_recountCell_number_function)
        self.ui.btn_saveROIImage.clicked.connect(self.btn_saveROIImage_function)
        self.ui.btn_runScreenCell_continue.clicked.connect(self.btn_runScreenCell_continue_function)
        self.ui.btn_runScreenCell_continue.clicked.connect(self.updata_MCU_tirgger_para)
        self.ui.btn_runScreenCell_single.clicked.connect(self.slot_btn_runScreenCell_single_function)
        self.ui.btn_runScreenCell_single.clicked.connect(self.updata_MCU_tirgger_para)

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

    def _load_startup_settings(self):
        """启动时读 lastConfiguration.json（原 __init__ 里的这一段）。"""
        "自动加载参数"
        # 程序启动时自动加载 default.json
        default_path = Path(__file__).parent / "lastConfiguration.json"
        if default_path.exists():
            self.load_configure_settings(default_path, apply_legacy_sim_camera_settings=False)
        else:
            print("未找到默认配置文件 lastConfiguration.json")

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

    # Configure 参数保存模块
    def btn_saveConfigureSettings_function(self):
        """保存所有控件的参数到JSON文件"""
        # 弹出保存文件对话框
        file_path, _ = qw.QFileDialog.getSaveFileName(self, "保存参数", "", "JSON Files (*.json)")
        
        if file_path:
            try:
                self.persist_sim_app_config_from_ui()
                configure_settings = self.collect_current_settings()  # 复用参数收集
                with open(file_path, 'w') as f:
                    json.dump(configure_settings, f, indent=4)
                qw.QMessageBox.information(self, "成功", "参数保存成功！")
            except Exception as e:
                qw.QMessageBox.critical(self, "错误", f"保存失败：{str(e)}")

    def btn_loadConfigureSettings_function(self):
        """从JSON文件加载参数"""
        file_path, _ = qw.QFileDialog.getOpenFileName(
            self, "加载参数", "", "JSON Files (*.json)"
        )
        
        if not file_path:
            return
        
        try:
            self.load_configure_settings(file_path)
            
            qw.QMessageBox.information(self, "Succeed", "Loaded Successfully!")
            
        except Exception as e:
            qw.QMessageBox.critical(self, "Wrong", f"Wrong Loading：{str(e)}")
            #发送一次参数
        self.update_image_processing_para()

        self.update_image_processing_para()

    def collect_current_settings(self):
        """收集当前所有控件的参数值，返回字典"""
        MainWindow.commit_sim_camera_pending_widget_edits(self)
        configure_settings = {}
         # 收集所有需要保存的控件数据
        #Hardvare Connection模块

        configure_settings['spb_ringBufferCapacity'] = self.ui.spb_ringBufferCapacity.value()
        configure_settings['cmb_fastCamera'] = self.ui.cmb_fastCamera.currentIndex()
        configure_settings['cmb_singleChip'] = self.ui.cmb_singleChip.currentIndex()
        #Camera Settings模块 Fast Camera
        configure_settings['spb_pixelWidth'] = self.ui.spb_pixelWidth.value()
        configure_settings['spb_pixelHeight'] = self.ui.spb_pixelHeight.value()
        configure_settings['spb_exposureTime'] = self.ui.spb_exposureTime.value()
        configure_settings['spb_cameraGain'] = self.ui.spb_cameraGain.value()
        configure_settings['spb_frameRate'] = self.ui.spb_frameRate.value()
        configure_settings['spb_preTriggerBuffer'] = self.ui.spb_preTriggerBuffer.value()
        configure_settings['spb_postTriggerBuffer'] = self.ui.spb_postTriggerBuffer.value()
        configure_settings['spb_missEventSavePreFrames'] = self.ui.spb_missEventSavePreFrames.value()
        configure_settings['spb_fastCamera_displayGray_max']         = self.ui.spb_fastCamera_displayGray_max.value()
        configure_settings['spb_fastCamera_displayGray_max']         = self.ui.spb_fastCamera_displayGray_max.value()
        #Camera Settings模块 sCMOS
        sim_roi_width, sim_roi_height = size_from_sim_camera_label(
            self.ui.cmb_sCMOS_imageSize.currentText(),
            presets=MainWindow.current_sim_camera_size_presets(self),
        )
        configure_settings['spb_sCMOS_pixelWidth']              = sim_roi_width
        configure_settings['spb_sCMOS_pixelHeight']             = sim_roi_height
        configure_settings['spb_sCMOS_exposureTime']            = normalize_legacy_sim_exposure_setting(
            self.ui.spb_sCMOS_exposureTime.value()
        )
        #configure_settings['spb_sCMOS_frameRate']               = self.ui.spb_sCMOS_frameRate.value()
        configure_settings['spb_sCMOS_ROI_X']                   = self.ui.spb_sCMOS_ROI_X.value()
        configure_settings['spb_sCMOS_ROI_Y']                   = self.ui.spb_sCMOS_ROI_Y.value()
        configure_settings['spb_sCMOS_preTriggerBuffer']        = self.ui.spb_sCMOS_preTriggerBuffer.value()
        configure_settings['spb_sCMOS_postTriggerBuffer']       = self.ui.spb_sCMOS_postTriggerBuffer.value()

        #Capture ROI 模块
        configure_settings['spb_captureROI_X']      = self.ui.spb_captureROI_X.value()
        configure_settings['spb_captureROI_Y']      = self.ui.spb_captureROI_Y.value()
        configure_settings['spb_captureROI_width']  = self.ui.spb_captureROI_width.value()
        configure_settings['spb_captureROI_height'] = self.ui.spb_captureROI_height.value()
        #Trapped ROI 模块
        configure_settings['spb_trappedROI_X']      = self.ui.spb_trappedROI_X.value()
        configure_settings['spb_trappedROI_Y']      = self.ui.spb_trappedROI_Y.value()
        configure_settings['spb_trappedROI_width']  = self.ui.spb_trappedROI_width.value()
        configure_settings['spb_trappedROI_height'] = self.ui.spb_trappedROI_height.value()
        #Function Measurement ROI 模块
        configure_settings['spb_sCMOS_functionROI_X']      = self.functionROI_X
        configure_settings['spb_sCMOS_functionROI_Y']      = self.functionROI_Y
        configure_settings['spb_sCMOS_functionROI_width']  = self.functionROI_width
        configure_settings['spb_sCMOS_functionROI_height'] = self.functionROI_height
        #Release ROI 模块
        configure_settings['spb_releaseROI_X']      = self.ui.spb_cellFlowThroughROI_X.value()
        configure_settings['spb_releaseROI_Y']      = self.ui.spb_cellFlowThroughROI_Y.value()
        configure_settings['spb_releaseROI_width']  = self.ui.spb_cellFlowThroughROI_width.value()
        configure_settings['spb_releaseROI_height'] = self.ui.spb_cellFlowThroughROI_height.value()
        # Collected Cells ROI 模块
        configure_settings['spb_collectedCellsROI_X']         = self.ui.spb_collectedROI_X.value()
        configure_settings['spb_collectedCellsROI_Y']         = self.ui.spb_collectedROI_Y.value()
        configure_settings['spb_collectedCellsROI_width']     = self.ui.spb_collectedROI_width.value()
        configure_settings['spb_collectedCellsROI_height']    = self.ui.spb_collectedROI_height.value()

        #Trigger Control 模块
        configure_settings['spb_triggerCapture_time']       = self.ui.spb_triggerCapture_time.value()
        configure_settings['spb_triggerReleaseSort_time']   = self.ui.spb_triggerReleaseSort_time.value()
        configure_settings['spb_triggerRelease_time']       = self.ui.spb_triggerRelease_time.value()
        configure_settings['spb_triggerFunction_time']      = self.ui.spb_triggerFunction_time.value()
        #Image Processing Settings 模块
        configure_settings['spb_trapFrames']            = self.ui.spb_trapFrames.value()
        configure_settings['spb_trapBalance_Time']      = self.ui.spb_trapBalance_Time.value()
        configure_settings['spb_collectFrames']         = self.ui.spb_collectFrames.value()
        configure_settings['spb_minArea']               = self.ui.spb_minArea.value()
        configure_settings['spb_maxArea']               = self.ui.spb_maxArea.value()
        configure_settings['spb_minLenth']              = self.function_min_delta_lenth
        configure_settings['spb_maxLenth']              = self.function_max_delta_lenth
        configure_settings['spb_threshold_Bi_sCMOS']     = self.sCMOS_Bi_threshold
        configure_settings['spb_sCMOS_morphologyKernel_size'] = self.sCMOS_morphologyKernel.shape[0]
        configure_settings['spb_sCMOS_openTimes']        = self.sCMOS_openTimes
        configure_settings['spb_sCMOS_closeTimes']       = self.sCMOS_closeTimes
        configure_settings['spb_sCMOS_minArea']          = self.sCMOS_minArea
        #Binary ROI 模块
        configure_settings['spb_threshold_Bi'] = self.ui.spb_threshold_Bi.value()
        configure_settings['sim_save_folder'] = self.ui.edit_main_savePath_folder.text().strip()
        configure_settings['sim_save_suffix'] = self._sanitize_sim_save_suffix(
            self.ui.edit_main_savePath_prefix.text()
        )
        configure_settings['sim_save_start_number'] = self.ui.spb_main_savePath_startNumber.value()
        configure_settings['sim_save_next_number'] = self._coerce_sim_save_next_number(
            getattr(self, "sim_save_next_number", self.ui.spb_main_savePath_startNumber.value())
        )
        configure_settings['sim_control'] = app_config_to_dict(self.sim_app_config)

        # 添加其他需要保存的控件...
        return configure_settings

    def save_current_settings_to_default(self):
        """自动保存当前配置到 lastConfiguration.json"""
        configure_settings = self.collect_current_settings()  # 复用参数收集
        
        default_path = Path(__file__).parent / "lastConfiguration.json"
        print("保存了pppppppppp")
        try:
            with open(default_path, 'w') as f:
                json.dump(configure_settings, f, indent=4)
            print("配置已自动保存到 lastConfiguration.json")
        except Exception as e:
            print(f"自动保存失败: {str(e)}")

    def load_configure_settings(self, file_path, *, apply_legacy_sim_camera_settings=True):
        """通用配置加载逻辑"""
        if MainWindow._block_during_sim_alignment(self):
            return
        # 忙碌互锁：SIM 采集 / Z-Scan / DAQ 测试 / 设备连接进行中时拒绝加载配置，避免在硬件活动期
        # 替换 controller/SIM 配置导致 UI/config/硬件状态分裂（不做任何部分写入）。
        if self._sim_runtime_busy():
            qw.QMessageBox.information(
                self,
                "Load Config",
                "SIM 采集 / Z-Scan / DAQ 测试 / 设备连接进行中，暂不能加载配置。请稍后再试。",
            )
            return
        previous_loading_state = bool(getattr(self, "_loading_configure_settings", False))
        self._loading_configure_settings = True
        try:
            with open(file_path, 'r') as f:
                configure_settings = json.load(f)
            # 设置Hardvare Connection模块
            self.ui.cmb_fastCamera.setCurrentIndex(configure_settings.get('cmb_fastCamera', 0))
            self.ui.cmb_singleChip.setCurrentIndex(configure_settings.get('cmb_singleChip', 0))

            self.ui.spb_ringBufferCapacity.setValue(configure_settings.get('spb_ringBufferCapacity', 5000))
            # 设置Camera Settings模块 Fast Camera
            self.ui.spb_pixelWidth.setValue(configure_settings.get('spb_pixelWidth', 816))
            self.ui.spb_pixelHeight.setValue(configure_settings.get('spb_pixelHeight', 624))
            self.ui.spb_exposureTime.setValue(configure_settings.get('spb_exposureTime', 0.4))
            self.ui.spb_cameraGain.setValue(configure_settings.get('spb_cameraGain', 12))
            self.ui.spb_frameRate.setValue(configure_settings.get('spb_frameRate', 1500))
            self.ui.spb_preTriggerBuffer.setValue(configure_settings.get('spb_preTriggerBuffer', 10))
            self.ui.spb_postTriggerBuffer.setValue(configure_settings.get('spb_postTriggerBuffer', 300))
            self.ui.spb_missEventSavePreFrames.setValue(configure_settings.get('spb_missEventSavePreFrames', 300))
            self.ui.spb_fastCamera_displayGray_max.setValue(configure_settings.get('spb_fastCamera_displayGray_max', 5000))

            # 设置Camera Settings模块 sCMOS
            sim_width = configure_settings.get('spb_sCMOS_pixelWidth', DEFAULT_SIM_CAMERA_SIZE[0])
            sim_height = configure_settings.get('spb_sCMOS_pixelHeight', DEFAULT_SIM_CAMERA_SIZE[1])
            MainWindow.refresh_sim_camera_size_choices(
                self,
                selected_size=(sim_width, sim_height),
            )
            self.ui.spb_sCMOS_exposureTime.setValue(
                normalize_legacy_sim_exposure_setting(
                    configure_settings.get('spb_sCMOS_exposureTime', SIM_EXPOSURE_DEFAULT_MS)
                )
            )
            #self.ui.spb_sCMOS_frameRate.setValue(configure_settings.get('spb_sCMOS_frameRate', 1500))
            self.ui.spb_sCMOS_ROI_X.setValue(
                configure_settings.get('spb_sCMOS_ROI_X', configure_settings.get('spb_sCMOS_ringBufferCapacity', 0))
            )
            self.ui.spb_sCMOS_ROI_Y.setValue(
                configure_settings.get('spb_sCMOS_ROI_Y', configure_settings.get('spb_sCMOS_delayTime', 0))
            )
            self.ui.spb_sCMOS_preTriggerBuffer.setValue(configure_settings.get('spb_sCMOS_preTriggerBuffer', 10))
            self.ui.spb_sCMOS_postTriggerBuffer.setValue(configure_settings.get('spb_sCMOS_postTriggerBuffer', 200))

            # 设置Capture ROI 模块
            self.ui.spb_captureROI_X.setValue(configure_settings.get('spb_captureROI_X', 0))
            self.ui.spb_captureROI_Y.setValue(configure_settings.get('spb_captureROI_Y', 0))
            self.ui.spb_captureROI_width.setValue(configure_settings.get('spb_captureROI_width', 0))
            self.ui.spb_captureROI_height.setValue(configure_settings.get('spb_captureROI_height', 0))
            # 设置Trapped ROI 模块
            self.ui.spb_trappedROI_X.setValue(configure_settings.get('spb_trappedROI_X', 0))
            self.ui.spb_trappedROI_Y.setValue(configure_settings.get('spb_trappedROI_Y', 0))
            self.ui.spb_trappedROI_width.setValue(configure_settings.get('spb_trappedROI_width', 0))
            self.ui.spb_trappedROI_height.setValue(configure_settings.get('spb_trappedROI_height', 0))
            # 设置 Function Measurement ROI 模块。旧 elasticity 配置键继续兼容读取。
            self.functionROI_X = configure_settings.get(
                'spb_sCMOS_functionROI_X',
                configure_settings.get('spb_sCMOS_elasticityMeasurementROI_X', 0),
            )
            self.functionROI_Y = configure_settings.get(
                'spb_sCMOS_functionROI_Y',
                configure_settings.get('spb_sCMOS_elasticityMeasurementROI_Y', 0),
            )
            self.functionROI_width = configure_settings.get(
                'spb_sCMOS_functionROI_width',
                configure_settings.get('spb_sCMOS_elasticityMeasurementROI_width', 70),
            )
            self.functionROI_height = configure_settings.get(
                'spb_sCMOS_functionROI_height',
                configure_settings.get('spb_sCMOS_elasticityMeasurementROI_height', 70),
            )
            # 设置 cell flow through ROI 模块
            self.ui.spb_cellFlowThroughROI_X.setValue(configure_settings.get('spb_releaseROI_X', 0))
            self.ui.spb_cellFlowThroughROI_Y.setValue(configure_settings.get('spb_releaseROI_Y', 0))
            self.ui.spb_cellFlowThroughROI_width.setValue(configure_settings.get('spb_releaseROI_width', 320))
            self.ui.spb_cellFlowThroughROI_height.setValue(configure_settings.get('spb_releaseROI_height', 40))
            # 设置Collected Cells ROI
            self.ui.spb_collectedROI_X.setValue(configure_settings.get('spb_collectedCellsROI_X', 0))
            self.ui.spb_collectedROI_Y.setValue(configure_settings.get('spb_collectedCellsROI_Y', 0))
            self.ui.spb_collectedROI_width.setValue(configure_settings.get('spb_collectedCellsROI_width', 0))
            self.ui.spb_collectedROI_height.setValue(configure_settings.get('spb_collectedCellsROI_height', 0))
            # 设置 Trigger Control 模块
            self.ui.spb_triggerCapture_time.setValue(configure_settings.get('spb_triggerCapture_time', 1))
            self.ui.spb_triggerReleaseSort_time.setValue(
                configure_settings.get('spb_triggerReleaseSort_time', configure_settings.get('spb_triggerSort_time', 1))
            )
            self.ui.spb_triggerRelease_time.setValue(configure_settings.get('spb_triggerRelease_time', 1))
            self.ui.spb_triggerFunction_time.setValue(
                configure_settings.get(
                    'spb_triggerFunction_time',
                    configure_settings.get('spb_triggerElasticityMeasurement_time', 1),
                )
            )
            
            # 设置 Image Processing Settings 模块
            self.ui.spb_minArea.setValue(configure_settings.get('spb_minArea', 120))
            self.ui.spb_maxArea.setValue(configure_settings.get('spb_maxArea', 300))
            self.function_min_delta_lenth = configure_settings.get('spb_minLenth', self.function_min_delta_lenth)
            self.function_max_delta_lenth = configure_settings.get('spb_maxLenth', self.function_max_delta_lenth)
            morphology_size = configure_settings.get('spb_sCMOS_morphologyKernel_size', 13)
            self.sCMOS_Bi_threshold = configure_settings.get('spb_threshold_Bi_sCMOS', 150)
            self.sCMOS_openTimes = configure_settings.get('spb_sCMOS_openTimes', 1)
            self.sCMOS_closeTimes = configure_settings.get('spb_sCMOS_closeTimes', 1)
            self.sCMOS_morphologyKernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (morphology_size, morphology_size))
            self.sCMOS_minArea = configure_settings.get('spb_sCMOS_minArea', self.sCMOS_minArea)

            self.ui.spb_trapFrames.setValue(
                configure_settings.get('spb_trapFrames', configure_settings.get('spb_trappedIntervalTime', 30))
            )
            self.ui.spb_trapBalance_Time.setValue(configure_settings.get('spb_trapBalance_Time', 300))
            self.ui.spb_collectFrames.setValue(
                configure_settings.get('spb_collectFrames', configure_settings.get('spb_sortFrames', 50))
            )

            # 设置 Binary ROI 模块
            self.ui.spb_threshold_Bi.setValue(configure_settings.get('spb_threshold_Bi', 120))
            self._apply_loaded_sim_save_path_settings(configure_settings)
            MainWindow.apply_loaded_sim_settings_payload(
                self,
                configure_settings,
                apply_legacy_sim_camera_settings=apply_legacy_sim_camera_settings,
            )

            
            # 加载其他参数...
            # 仅在手动加载时弹出提示
            if self.is_auto_loading:  # 需要定义一个标志位区分自动/手动加载
                self.is_auto_loading = True
                qw.QMessageBox.information(self, "Succeed", "Loaded Successfully!")
                
            self.update_image_processing_para()
            
        except Exception as e:
            error_msg = f"加载配置失败：{str(e)}"
            qw.QMessageBox.critical(self, "错误", error_msg)
        finally:
            self._loading_configure_settings = previous_loading_state

    #保存实验参数TXT
    def btn_saveExperimentInfo_function(self):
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
           self.ui.spb_collectFrames.setEnabled(False)
           self.ui.btn_runScreenCell_single.setEnabled(False)
           self.ui.btn_runScreenCell_continue.setEnabled(False)  
                  
           if self.btn_runScreenCell_continue_state:
               self.btn_runScreenCell_continue_function()
           if self.btn_runScreenCell_single_state:
               self.slot_btn_runScreenCell_single_function()
        else:
            self.FastCameraThread.camera_worker.enterImageProcessor_state = True  #进入图像识别的筛选模式
            self.btn_enterImageProcessingModel_state = True
            self.ui.btn_enterImageProcessingModel.setStyleSheet("background-color: #4EEE94")
            self.ui.btn_runScreenCell_continue.setEnabled(True)
            self.ui.btn_runScreenCell_single.setEnabled(True)
            self.ui.spb_maxArea.setEnabled(True)
            self.ui.spb_minArea.setEnabled(True)
            self.ui.spb_trapFrames.setEnabled(True)
            self.ui.spb_trapBalance_Time.setEnabled(True)
            self.ui.spb_collectFrames.setEnabled(True)

    def btn_runScreenCell_continue_function(self):
        "自动化连续运行整个筛选细胞的流程"
        # single和continue筛选只能存在一个
        if self.btn_runScreenCell_single_state:
            self.slot_btn_runScreenCell_single_function()

        if self.btn_runScreenCell_continue_state:
            self.btn_runScreenCell_continue_state = False
            self.ui.btn_runScreenCell_continue.setStyleSheet("background-color: #E1E1E1")
            self.signal_setImageProcessingWay_UIThread.emit(-1)  #关闭ROI图像处理          
        else:
            self.btn_runScreenCell_continue_state = True
            self.ui.btn_runScreenCell_continue.setStyleSheet("background-color: #4EEE94")
            self.signal_setImageProcessingWay_UIThread.emit(0) #开始进入capture ROI的筛选

    @pyqtSlot()
    def slot_btn_runScreenCell_single_function(self):
        """单次筛选只进行一次细胞捕获"""
        """非目标细胞则releaseTrigger后结束"""
        """目标细胞则往后执行到collectedROI分析,然后结束"""
        # single和continue筛选只能存在一个
        if self.btn_runScreenCell_continue_state:
            self.btn_runScreenCell_continue_function()
        if self.btn_runScreenCell_single_state:
            self.btn_runScreenCell_single_state = False
            self.ui.btn_runScreenCell_single.setStyleSheet("background-color: #E1E1E1")
            self.FastCameraThread.image_processor.singleRun = False
            self.signal_setImageProcessingWay_UIThread.emit(-1)  #关闭ROI图像处理  
        else:
            self.btn_runScreenCell_single_state = True
            self.ui.btn_runScreenCell_single.setStyleSheet("background-color: #4EEE94")
            self.FastCameraThread.image_processor.singleRun = True
            self.signal_setImageProcessingWay_UIThread.emit(0) #开始进入capture ROI的筛选

    def btn_recountCell_number_function(self):
        "将统计的细胞数值归0"
        self.cell_ID = 0                   # 用来记录是哪次细胞的
        self.totalNumb_capture = 0
        self.totalNumb_trapped = 0
        self.totalNumb_relese = 0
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
        # Hidden compatibility values for legacy FastCameraThread way 3; no UI controls feed these fields.
        para["sortROI_X"]               = 0
        para["sortROI_Y"]               = 0
        para["sortROI_width"]           = 1
        para["sortROI_height"]          = 1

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
        experiment_imfo["spb_triggerReleaseSort_time"] = str(self.ui.spb_triggerReleaseSort_time.value())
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
            4: ("Collected_ROI",self.ui.lb_collectedROIView_original,self.ui.lb_collectedROIView_processed,self.ui.lb_collectedROIView_target),
        }
        #参数为0时-capture:1.ID; 2.area; 3.X; 4.Y; 5.total; 6.算法时间; 7. 间隔时间;
        #参数为1时-capture:1.ID; 2.area; 3.total; 4.miss;  5.ROI_result-state;
        #参数为2时-capture:1.ID;  2.total; 3.算法时间; 4. 间隔时间; 
        #参数为4时-capture:1.ID; 2.area; 3.X; 4.Y; 5.total; 6.miss;  7.算法时间; 8. 间隔时间; 9.ROI_result-state;
        #7代表Function Measurement ROI分析的参数。1.ID; 2.total; 3.miss; 4.state; 5.Lenth(pixel)就是轮廓最低点的y位置;
        self.roi_display_lb = {
            0: (self.ui.lb_captureCell_id,self.ui.lb_captureCellArea, self.ui.lb_captureCell_X,self.ui.lb_captureCell_Y,self.ui.lb_captureCell_total,self.ui.lb_captureCell_algorithmTime,self.ui.lb_captureCell_intervalTime),
            1: (self.ui.lb_trappedCell_id,self.ui.lb_trappedCellArea,self.ui.lb_trappedCell_total,self.ui.lb_trappedCell_miss,self.ui.lb_trappedROI_state),
            2: (self.ui.lb_releaseCell_id,self.ui.lb_releaseCell_total,self.ui.lb_releaseCell_algorithmTime,self.ui.lb_releaseCell_intervalTime),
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
        # collected ROI
        self.collectedROI_X = self.ui.spb_collectedROI_X.value()
        self.collectedROI_Y = self.ui.spb_collectedROI_Y.value()
        self.collectedROI_width = self.ui.spb_collectedROI_width.value()
        self.collectedROI_height = self.ui.spb_collectedROI_height.value()

        self.roi_way = {
            0: (self.captureROI_X+self.cellFlowThroughROI_X, self.cellFlowThroughROI_Y, self.captureROI_width, self.cellFlowThroughROI_height),
            1: (self.trappedROI_X, self.trappedROI_Y, self.trappedROI_width, self.trappedROI_height),
            2: (self.cellFlowThroughROI_X, self.cellFlowThroughROI_Y, self.cellFlowThroughROI_width, self.cellFlowThroughROI_height),
            4: (self.collectedROI_X, self.collectedROI_Y, self.collectedROI_width, self.collectedROI_height),
        }
        self.roi_diff_disply_lb = {
            1:(self.ui.lb_trappedROIView_BgDiff_Bi),
            2:(self.ui.lb_cellFlowThroughROIView_BgDiff_Bi),
            4:(self.ui.lb_collectedROIView_BgDiff_Bi),
        } 

    # 提取背景图片
    def btn_backgroundExtract_function(self):
        """背景提取功能按钮:
           把显示的图像抓出来,复制给给创建的背景图像变量,具体操作在slot_updata_displayFastCameraFrameIndex_FPS()函数中;
           并将背景图片发送给图像处理线程"""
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

    def btn_collectedROI_view_function(self):
        """collected cells ROI启动按钮功能"""
        if self.btn_collectedROI_view_state:
            self.btn_collectedROI_view_state = False
            self.ui.btn_collectedROI_view.setStyleSheet("background-color: #E1E1E1")
        else:
            self.btn_collectedROI_view_state = True
            self.ui.btn_collectedROI_view.setStyleSheet("background-color: #E7DDFF")   

    # Hardvare Connection 模块
    def btn_refresh_camera_function(self):
        """扫描并更新串口列表及旧版 MindVision 相机列表。

        ``CameraEnumerateDevice`` may enter the vendor SDK/USB stack and can
        take an unbounded amount of time when a device is unplugged during a
        scan.  Both serial-port and camera SDK enumeration therefore run in a
        one-shot worker so the integrated GUI event loop remains responsive.
        """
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
            return {
                "ports": port_names,
                "cameras": list(mvsdk.CameraEnumerateDevice()),
            }

        thread = QThread()
        worker = _ConnectWorker(_enumerate_devices)
        worker.moveToThread(thread)
        self._legacy_camera_refresh_thread = thread
        self._legacy_camera_refresh_worker = worker

        def _success(payload):
            payload = dict(payload or {})
            new_ports = list(payload.get("ports", []))
            if len(self.portName) != len(new_ports) or set(self.portName) != set(new_ports):
                self.portName = new_ports
                self.ui.cmb_singleChip.clear()
                self.ui.cmb_singleChip.addItems(self.portName)

            self.cameraList = list(payload.get("cameras", []))
            if not self.cameraList:
                print("No camera was found!")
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
        if self._legacy_camera_stop_pending is not None:
            print("旧版相机仍在收尾，暂不重新连接")
            return
        if self.FastCameraThread is not None:
            return
        #选择相机
        index = self.ui.cmb_fastCamera.currentIndex()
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
            self.signal_sendImageProcessingPara.connect(self.FastCameraThread.image_processor.slot_image_processing_parameters)
            #先发送一次参数
            #连接图像处理完和显示的信号
            self.FastCameraThread.image_processor.signal_processedROIImage_for_view.connect(self.slot_display_processed_ROI_image)
            #这是手动选择是否为目标细胞
            self.signal_isTarget.connect(self.MCUTriggerThread.worker.slot_finish_ROI_processing)

            #连接连续筛选的信号
            self.FastCameraThread.image_processor.signal_finishROIProcessing.connect(self.MCUTriggerThread.worker.slot_finish_ROI_processing)
            #将单片机的trigger信号和视频保存联系在一起
            self.MCUTriggerThread.worker.signal_sendTriggerforVideoSaving.connect(self.btn_triggerSaveVideo_function)
            self.MCUTriggerThread.worker.signal_sendTriggerforVideoSaving_sCMOS.connect(self.btn_sCMOS_videoSave_function)
            #连接图像保存的实验参数信号
            self.signal_sendExperimentImfo.connect(self.FastCameraThread.video_saver.slot_receive_expeimentData_forVideoNamed)
            # 把singleRun和其关闭信号连接
            self.MCUTriggerThread.worker.signal_close_btn_runScreenCell_single_function.connect(self.slot_btn_runScreenCell_single_function)
            # 把singleRun和其关闭信号连接
            #连接MCU信号和图像处理状态
            self.MCUTriggerThread.worker.signal_setImageProcessingWay_MCUThread.connect(self.FastCameraThread.image_processor.slot_set_image_processing_way)

            self.signal_setImageProcessingWay_UIThread.connect(self.FastCameraThread.image_processor.slot_set_image_processing_way)
            #专门为了Delay Sort Trigger Model 使用，防止连续发送release和sort 信号导致单片机报错，所以通过信号转折一下

            self.MCUTriggerThread.worker.signal_forDelaySort.connect(self.FastCameraThread.image_processor.slot_forDelaySort)
            # 背景图片发送给图像处理线程
            self.signal_sendBackgroundFrame.connect(self.FastCameraThread.image_processor.slot_updateBackgroundFrame)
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
        if self._mcu_stop_pending is not None:
            print("MCU 仍在收尾，暂不重新连接")
            return
        if self.MCUTriggerThread is not None:
            return
        #单片机串口的参数设置
        self.MCU_parameter = {}
        self.MCU_parameter['comPort'] = self.ui.cmb_singleChip.currentText()
        self.MCU_parameter['baud']  = "115200"
        self.MCU_parameter['data']  = "8"  
        self.MCU_parameter['stop']  = "1"
        self.MCU_parameter['check'] = "0"
        #创建单片机控制子线程的类
        self.MCUTriggerThread = MCUTriggerThread.MCUTriggerThread()
        #连接打开串口的信号和槽函数
        self.MCUTriggerThread.worker.signal_btn_portConnect.connect(self.MCUTriggerThread.worker.slot_btn_portConnect)
        #连接单片机串口打开状态的信号和槽函数
        self.MCUTriggerThread.worker.signal_btn_portConnect_MCU_state.connect(self.slot_btn_portConnect_MCU_state)
        #信号和槽函数的连接----trigger信号的连接
        #Capture信号的连接
        self.signal_btn_triggerCapture.connect(self.MCUTriggerThread.worker.slot_btn_triggerCapture)
        self.MCUTriggerThread.worker.signal_btn_triggerCapture_finish.connect(self.slot_btn_triggerCapture_finish)
        #Release信号连接
        self.signal_btn_triggerRelease.connect(self.MCUTriggerThread.worker.slot_btn_triggerRelease)
        self.MCUTriggerThread.worker.signal_btn_triggerRelease_finish.connect(self.slot_btn_triggerRelease_finish)
        #Function只作为等待时间: 自动筛选路径由MCU状态机等待, 手动按钮在UI线程本地等待。
        self.MCUTriggerThread.worker.signal_btn_triggerFunction_finish.connect(self.slot_btn_triggerFunction_finish)
        #Release+Sort信号连接
        self.signal_btn_triggerReleaseSort.connect(self.MCUTriggerThread.worker.slot_btn_triggerReleaseSort)
        self.MCUTriggerThread.worker.signal_btn_triggerReleaseSort_finish.connect(self.slot_btn_triggerReleaseSort_finish)
        #启动单片机子线程
        self.MCUTriggerThread.start()
        self.MCUTriggerThread.worker.signal_btn_portConnect.emit(self.MCU_parameter)
        self.update_image_processing_para()#调用一次参数
        #连接单片机trigger参数发送的信号
        self.signal_updataMCURecevieParameter.connect(self.MCUTriggerThread.worker.slot_MCU_updata_receive_parameter)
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
        if self.btn_runScreenCell_continue_state:
            para["runModel"] = 2 #连续筛选模式
        elif self.btn_runScreenCell_single_state:
            para["runModel"] = 1 #单次筛选模式
        else:
            para["runModel"] = 0 #非筛选模式

        # Trigger的参数。王波最新版 MCU 线程按 1 ms 单位接收。
        para["spb_triggerCapture_time"]                 = self.ui.spb_triggerCapture_time.value()
        para["spb_triggerFunction_time"]                = self.ui.spb_triggerFunction_time.value()
        para["spb_triggerRelease_time"]                 = self.ui.spb_triggerRelease_time.value()
        para["spb_triggerReleaseSort_time"]             = self.ui.spb_triggerReleaseSort_time.value()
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
        self.ui.btn_triggerReleaseSort.setEnabled(False)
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
    @pyqtSlot(object)
    def slot_btn_portConnect_MCU_state(self, state):
        """单片机串口状态槽函数"""
        """单片机连接正确自动启动相机连接功能"""
        print("单片机串口打开状态",state)
        
        if state == 0: #提示错误
            qw.QMessageBox.warning(self,'错误信息','串口已被占用，打开失败')
        elif state == 1:
            #COM口连接没问题启动相机连接程序
            self.connection_camera_function()            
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
            self.ui.btn_triggerReleaseSort.setEnabled(True)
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
                for i in (1,2,4):
                    roi_x, roi_y, roi_w, roi_h = self.roi_way[i]
                    if i == 4:
                        diff_roi_frame = self._collected_background_diff_roi(frame_16bit, roi_x, roi_y, roi_w, roi_h)
                    else:
                        diff_roi_frame = opened[roi_y:roi_y+roi_h, roi_x:roi_x+roi_w]
                    diff_display_view = self.roi_diff_disply_lb[i]
                    self.display_ROI_image(diff_roi_frame,diff_display_view)
                self.display_ROI_image(opened,self.ui.lb_cameraView_BgDiff_Bi)
        except Exception as e:
            print(f"显示错误: {str(e)}")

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
            roi_state_lb.setText(str(processing_state))

        elif imageProcessing_way == 2: # relese_roi
            ID_lb,total_lb,algorithm_time_lb,interval_time_lb = self.roi_display_lb[imageProcessing_way]
            self.totalNumb_relese = self.totalNumb_relese + total_add
            ID =self.cell_ID
            ID_lb.setText(str(self.cell_ID))
            total_lb.setText(str(self.totalNumb_relese))
            algorithm_time_lb.setText(str(algorithm_time))
            interval_time_lb.setText(str(interval_time))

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
            # 获取原始图像的尺寸
            original_height, original_width = frame.shape[:2]
            # 获取 QLabel 的尺寸
            label_width = ui_lb_View.width()
            label_height = ui_lb_View.height()
            
            # 计算缩放比例（完全覆盖 QLabel）
            scale_width = label_width / original_width
            scale_height = label_height / original_height
            scale = min(scale_width, scale_height)  # 选择较大的比例
            
            # 计算缩放后的尺寸
            display_width = int(original_width * scale)
            display_height = int(original_height * scale)
            
            # 调整图像大小
            display_frame = cv2.resize(cv2.cvtColor(frame, cv2.COLOR_GRAY2BGR), (display_width, display_height))
            
            # 转换为 QImage
            h, w, ch = display_frame.shape
            bytes_per_line = ch * w
            q_img = QImage(display_frame.data, w, h, bytes_per_line, QImage.Format_BGR888)
            
            # 转换为 QPixmap
            pixmap = QPixmap.fromImage(q_img)
            
            # 计算裁剪区域（居中裁剪）
            x_offset = (display_width - label_width) // 2
            y_offset = (display_height - label_height) // 2
            cropped_pixmap = pixmap.copy(x_offset, y_offset, label_width, label_height)
            
            # 设置 QLabel 显示图像
            ui_lb_View.setPixmap(cropped_pixmap)
            ui_lb_View.setAlignment(Qt.AlignCenter)
        except Exception as e:
            print(f"显示错误: {str(e)}")

    def _collected_background_diff_roi(self, frame_16bit, roi_x, roi_y, roi_w, roi_h):
        roi_frame = frame_16bit[roi_y:roi_y+roi_h, roi_x:roi_x+roi_w]
        blur_roi_frame = cv2.GaussianBlur(roi_frame.astype(np.float32), (3,3), sigmaX=0.8).astype(np.uint16)
        roi_background_frame = self.background_frame[roi_y:roi_y+roi_h, roi_x:roi_x+roi_w]
        diff_roi_frame = cv2.absdiff(roi_background_frame, blur_roi_frame)
        _, binary = cv2.threshold(
            diff_roi_frame,
            self.ui.spb_threshold_Bi.value(),
            65535,
            cv2.THRESH_BINARY,
        )
        binary_8bit = cv2.convertScaleAbs(binary, alpha=255.0/65535.0)
        collected_kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3,3))
        closed = cv2.morphologyEx(binary_8bit, cv2.MORPH_CLOSE, collected_kernel, iterations=1)
        return cv2.morphologyEx(closed, cv2.MORPH_OPEN, collected_kernel, iterations=1)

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

        self._roi_image_executor.submit(_write)

    # Fast Camera Video Save 模块 
    def btn_enterSaveModel_function(self):
        if self.btn_enterVideoSaveModel_state:
            self.ui.btn_enterSaveModel.setStyleSheet("background-color: #E1E1E1")
            self.btn_enterVideoSaveModel_state = False
            self.FastCameraThread.camera_worker.trigger_buffer.btn_videoSavingModel_state = False #是否进入图像保存模式，即开始记录pre_trigger的数据
            self.ui.btn_snap.setEnabled(False)
            self.ui.btn_triggerSaveVideo.setEnabled(False)
        else:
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
        self.ui.btn_snap.setEnabled(False)
        self.FastCameraThread.camera_worker.cameraSnap_state = True
        self.ui.btn_snap.setEnabled(True)

    def btn_triggerSaveVideo_function(self):
        """触发保存视频"""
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
        """"Trigger信号相关函数"""
        #self.ui.btn_triggerCapture.setEnabled(False)
        self.signal_btn_triggerCapture.emit()

    @pyqtSlot()
    def slot_btn_triggerCapture_finish(self):   
        self.ui.btn_triggerCapture.setEnabled(True)

    def btn_triggerReleaseSort_function(self):
        """"Trigger信号相关函数"""
        # 禁用按钮，防止重复点击
        self.ui.btn_triggerReleaseSort.setEnabled(False)
        self.signal_btn_triggerReleaseSort.emit()

    @pyqtSlot()
    def slot_btn_triggerReleaseSort_finish(self):
        self.ui.btn_triggerReleaseSort.setEnabled(True)

    def btn_triggerRelease_function(self):# 默认值为0，表示仅仅进行release Trigger
        """"Release信号相关函数"""
        # 禁用按钮，防止重复点击
        self.ui.btn_triggerRelease.setEnabled(False)
        self.signal_btn_triggerRelease.emit()

    @pyqtSlot()
    def slot_btn_triggerRelease_finish(self):
        self.ui.btn_triggerRelease.setEnabled(True)

    @pyqtSlot()
    def slot_btn_triggerFunction_function(self):
        """"Function只等待设定时间,不向单片机发送指令"""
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

    #自动筛选路径的Function等待结束后,根据checkbox判断是否为目标细胞
    @pyqtSlot()
    def slot_btn_triggerFunction_finish(self):
        self.ui.btn_triggerFunction.setEnabled(True)
        #第一位只能是7；第二位： -1:非目标细胞; 0:非目标细胞,miss了; 1:目标细胞
        if self.ui.chb_isTarget.isChecked():
            self.signal_isTarget.emit(7,1)
            print("假装是目标细胞")
        else:
            self.signal_isTarget.emit(7,-1)
            print("假装非目标细胞")

    # 手动rinse 管道 模块
    def btn_rinseChannelCapture_function(self):
        """手动控制润洗筛选通道"""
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

    def btn_sCMOS_enterSaveModel_function(self):
        qw.QMessageBox.information(self, "SIM Preview", "SIM preview mode does not use the old sCMOS save module.")

    def btn_sCMOS_snap_function(self):
        qw.QMessageBox.information(self, "SIM Preview", "Snapshot saving for the legacy sCMOS module has been disabled.")

    def btn_sCMOS_videoSave_function(self):
        qw.QMessageBox.information(self, "SIM Preview", "Video saving for the legacy sCMOS module has been disabled.")

    @pyqtSlot(int)
    def slot_handle_sCMOS_save_video_finished(self, state):
        self.ui.btn_sCMOS_videoSave.setEnabled(False)
        self.ui.btn_sCMOS_videoSave.setStyleSheet("background-color: #E1E1E1")
