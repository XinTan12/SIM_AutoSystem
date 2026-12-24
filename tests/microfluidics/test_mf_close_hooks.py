"""微流控主窗口的关窗钩子和关窗后的入口拒绝（第二步 C2）。

作用：
    关窗第一次进入时，``SimMainWindow.closeEvent`` 按顺序调用 ``_close_system_requested()`` →
    置位关闭标志 ``_sim_stage_position_closing`` → ``_close_system_quiesce()``（调用点由 C4 接）。
    微流控 ``MainWindow`` 覆盖这两个钩子，并在新操作入口开头查关闭标志。这里直接调用钩子和入口，
    用真实的 ``MainWindow``、真实的 Qt 信号和线程（单片机 worker 在自己的线程里，高速相机的图像处理
    对象在界面线程），硬件换成 ``test_main_window_hooks_integration`` 里的替身：

    1. ``_close_system_requested``：调单片机 worker 的 ``close_admission()``，别的什么都不做
       （不停单片机、不碰高速相机）；没连单片机也不抛错。
    2. ``_close_system_quiesce``：断开识别结果→单片机线程的 ``signal_finishROIProcessing``、
       ``signal_isTarget`` 和单片机线程→图像处理的 ``signal_setImageProcessingWay_MCUThread``；
       筛选开着就关掉；最后经 ``signal_setImageProcessingWay_UIThread`` 发一次 -1，它是图像处理收到的
       最后一个模式。没接过的连接跳过。
    3. 入口拒绝：关闭标志置位后，单片机连接、高速相机连接、串口和高速相机刷新没有新 worker 启动；
       Capture、Release、Release/Sort、手动 Function、冲洗各按钮和进入冲洗模式、连续/单次筛选启动、
       自动筛选的 Function 回调，单片机线程没收到新指令；停止类分支（再点一次关掉冲洗、再点一次关掉
       筛选、断开单片机）照常执行。

    4. 录像、截图、保存类入口（``VIDEO_ENTRY_TABLE``）：背景提取、进入录像保存模式、漏检事件录像、
       高速相机截图、触发保存视频（含单片机线程经 ``signal_sendTriggerforVideoSaving`` 触发的那一路）、
       保存实验信息、导出 ROI 数据、开启保存 ROI 图片，以及已停用的 sCMOS 三个入口：关窗后不再动手
       （不改状态、不写文件、不碰高速相机缓冲、不弹框）；退出录像模式、关掉漏检事件录像和 ROI 图片保存、
       录像保存完成后的收尾（``slot_handle_save_video_finished``）这些停止分支照常。晚到的 ROI 图像结果
       是关窗前已拍到的数据，关窗收尾之前照常经 ``save_ROI_image`` 写盘；写盘线程池在
       ``_close_system_final`` 关掉之后再到的，只记一行日志丢弃，不抛错。

    入口清单（新动作分支 / 停止分支 / 关窗后的处理）在 ``ENTRY_TABLE`` 和 ``VIDEO_ENTRY_TABLE`` 里，测试按它们逐个调用。

协作关系：
    上游：pytest、PyQt5；环境类和替身从 ``test_main_window_hooks_integration`` 导入。
    下游：``control_wangbo.main.MainWindow``。完整关窗流程（等 LED、等写盘时各入口都不启动新任务、
          排队中的识别结果等）由 C4 在 ``closeEvent`` 接好钩子后另测。
"""

from __future__ import annotations

import pytest
from PyQt5 import QtTest
from PyQt5.QtCore import Q_ARG, QMetaObject, Qt

from tests.sim_main_window_support import wait_for_qt_condition

from .test_main_window_hooks_integration import (  # noqa: F401  (fixtures: app, harness, legacy_main)
    app,
    harness,
    legacy_main,
    make_roi_record,
)


def settle(ms=150):
    """给跨线程的排队调用一点时间（单片机 worker 在自己的线程里）。"""
    QtTest.QTest.qWait(ms)


def mark_closing(window):
    """关窗第一次进入时的顺序：先关准入，再置位关闭标志，最后静默。这里只置位标志。"""
    window._sim_stage_position_closing = True


def connect(harness, window):
    mcu, camera = harness.connect_mcu_and_camera(window)
    return mcu.worker, camera.image_processor


# 入口清单：(入口函数, 新动作分支, 停止分支, 关窗后的处理)。第一列同时是测试的参数。
ENTRY_TABLE = [
    ("btn_triggerCapture_function", "总是发 Capture（按钮点一次发一次）", "无", "直接返回，不发"),
    ("btn_autoSort_function", "Start image-guided Auto Sort", "-", "Reject when closing"),
    ("btn_triggerRelease_function", "总是发 Release", "无", "直接返回，不发、不禁用按钮"),
    ("slot_btn_triggerFunction_function", "手动 Function：界面定时等待（不向单片机发指令）", "无", "直接返回，不禁用按钮、不开定时"),
    ("slot_btn_triggerFunction_finish", "自动筛选的 Function 回调：把判定结果送回单片机线程", "无", "放开按钮后返回，不送结果"),
    ("btn_rinseChannelCapture_function", "状态为关：开 Capture 通道", "状态为开：发 OFF", "新动作分支直接返回，停止分支照常"),
    ("btn_rinseChannelSort_function", "状态为关：开 Sort 通道", "状态为开：发 OFF", "同上"),
    ("btn_rinseChannelRelease_function", "状态为关：开 Release 通道", "状态为开：发 OFF", "同上"),
    ("btn_enterRinseChannelModel_function", "状态为关：进入冲洗模式", "状态为开：退出并关掉开着的通道", "新动作分支直接返回，停止分支照常"),
    ("btn_runScreenCell_continue_function", "状态为关：启动连续筛选（发 0）", "状态为开：关闭（发 -1）", "新动作分支直接返回，停止分支照常"),
    ("slot_btn_runScreenCell_single_function", "状态为关：启动单次筛选（发 0）", "状态为开：关闭（发 -1）", "新动作分支直接返回，停止分支照常"),
    ("btn_enterImageProcessingModel_function", "状态为关：进入识别筛选模式（高速相机把帧交给识别）", "状态为开：退出（连带关掉开着的筛选）", "新动作分支直接返回，停止分支照常"),
]
NEW_ACTION_ENTRIES = [row[0] for row in ENTRY_TABLE]


def received_by_mcu(worker):
    """单片机 worker 收到的全部指令和识别结果（同一个线程里依次追加，读时先等排队调用跑完）。"""
    settle()
    return list(worker.commands), list(worker.finish_calls)


# ---- 1. _close_system_requested ----

def test_requested_closes_the_admission_and_nothing_else(harness):
    window = harness.build_window()
    worker, processor = connect(harness, window)
    ways_before = list(processor.ways)

    window._close_system_requested()

    assert worker.admission_closed and worker.close_admission_calls == 1
    settle()
    assert harness.mcu_stop_calls == 0 and not worker.shutdown_requested.is_set()
    assert harness.camera_events == ["start"]  # 没有停高速相机
    assert window.MCUTriggerThread is not None and window.FastCameraThread is not None
    assert processor.ways == ways_before
    assert worker.commands == []


def test_requested_without_mcu_does_nothing(harness):
    window = harness.build_window()
    assert window.MCUTriggerThread is None

    window._close_system_requested()  # 不抛错

    assert harness.mcu_threads == []


# ---- 2. _close_system_quiesce ----

def test_quiesce_disconnects_tagged_connections_and_sends_minus_one_last(harness):
    window = harness.build_window()
    worker, processor = connect(harness, window)
    # 对照：断开之前三条路都通。
    window.btn_runScreenCell_continue_function()
    session = window._mf_auto_run_id
    assert wait_for_qt_condition(lambda: processor.auto_ways == [(session, 0)], 3)
    processor.signal_finishROIProcessing.emit(0, 1)
    window.signal_isTarget.emit(7, 1)
    processor.signal_finish_auto_ROI_processing.emit(session, 0, 1)
    assert wait_for_qt_condition(
        lambda: worker.finish_calls == [(session, 0, 1)] and processor.ways == [0], 3
    ), "断开之前三条连接应该都通"
    worker.finish_calls.clear()
    processor.ways.clear()

    window._close_system_requested()
    mark_closing(window)
    window._close_system_quiesce()

    # 之后三条路都断了：识别结果、手动判定送不到单片机线程，单片机线程的模式切换到不了图像处理。
    processor.signal_finishROIProcessing.emit(0, 1)
    window.signal_isTarget.emit(7, -1)
    processor.signal_finish_auto_ROI_processing.emit(session, 0, 1)
    QMetaObject.invokeMethod(worker, "emit_mode_switch", Qt.QueuedConnection, Q_ARG(int, session), Q_ARG(int, 0))
    settle(300)
    assert worker.finish_calls == []
    assert worker.commands == []
    assert processor.ways and set(processor.ways) == {-1}  # 筛选没开：只有最后那一个 -1，之后再没有 0


def test_quiesce_stops_continuous_screening_and_minus_one_is_the_last_mode(harness):
    window = harness.build_window()
    worker, processor = connect(harness, window)
    window.btn_runScreenCell_continue_function()
    assert window.btn_runScreenCell_continue_state
    session = window._mf_auto_run_id
    assert wait_for_qt_condition(lambda: processor.auto_ways == [(session, 0)], 3)

    window._close_system_requested()
    mark_closing(window)
    window._close_system_quiesce()
    QMetaObject.invokeMethod(worker, "emit_mode_switch", Qt.QueuedConnection, Q_ARG(int, session), Q_ARG(int, 0))
    settle(300)

    assert window.btn_runScreenCell_continue_state is False
    assert "4EEE94" not in window.ui.btn_runScreenCell_continue.styleSheet()
    assert processor.ways[0] == 0
    assert processor.ways[-1] == -1
    assert 0 not in processor.ways[1:]  # 关窗后单片机线程迟到的 0 没有到达图像处理


def test_quiesce_stops_single_screening(harness):
    window = harness.build_window()
    worker, processor = connect(harness, window)
    window.slot_btn_runScreenCell_single_function()
    assert window.btn_runScreenCell_single_state and processor.singleRun

    mark_closing(window)
    window._close_system_quiesce()

    assert window.btn_runScreenCell_single_state is False
    assert processor.singleRun is False
    assert processor.ways[-1] == -1


def test_quiesce_with_nothing_connected_still_sends_minus_one(harness):
    window = harness.build_window()
    assert window.MCUTriggerThread is None and window.FastCameraThread is None
    sent = []
    window.signal_setImageProcessingWay_UIThread.connect(sent.append)

    mark_closing(window)
    window._close_system_quiesce()  # 没接过的连接跳过，不抛错

    assert sent == [-1]


def test_quiesce_with_mcu_but_camera_gone_does_not_raise(harness):
    window = harness.build_window()
    worker, processor = connect(harness, window)
    window.disconnection_camera_function()
    assert wait_for_qt_condition(lambda: window.FastCameraThread is None, 5)
    sent = []
    window.signal_setImageProcessingWay_UIThread.connect(sent.append)

    mark_closing(window)
    window._close_system_quiesce()

    assert sent == [-1]


# ---- 3. 关窗后拒绝新操作 ----

def test_entry_table_covers_every_entry_tested_below():
    assert len(set(NEW_ACTION_ENTRIES)) == len(NEW_ACTION_ENTRIES) == 12
    assert all(len(row) == 4 for row in ENTRY_TABLE)


def run_entry(window, name):
    getattr(window, name)()


def test_new_action_entries_do_start_new_actions_before_closing(harness):
    """对照组：关窗之前这些入口都真的发了指令（否则“关窗后没发”什么都证明不了）。"""
    window = harness.build_window()
    worker, processor = connect(harness, window)

    window.btn_triggerCapture_function()
    window.btn_triggerRelease_function()
    assert wait_for_qt_condition(lambda: window._mf_manual_release_pending is None, 3)
    window.btn_rinseChannelCapture_function()  # 开
    window.btn_rinseChannelCapture_function()  # 关（OFF）
    window.btn_rinseChannelSort_function()
    window.btn_rinseChannelSort_function()
    window.btn_rinseChannelRelease_function()
    window.btn_rinseChannelRelease_function()
    commands, _finished = received_by_mcu(worker)
    assert commands == [
        "capture", "release",
        "rinse_capture", "rinse_off", "rinse_sort", "rinse_off", "rinse_release", "rinse_off",
    ]

    window.btn_enterRinseChannelModel_function()
    assert window.btn_enterRinseChannelModel_state is True
    window.btn_enterRinseChannelModel_function()
    assert window.btn_enterRinseChannelModel_state is False

    window.slot_btn_triggerFunction_function()
    assert not window.ui.btn_triggerFunction.isEnabled()  # 手动 Function：界面定时等待中
    QtTest.QTest.qWait(50)
    window.slot_btn_triggerFunction_finish()  # 自动筛选的 Function 回调：把判定送回单片机线程
    _commands, finished = received_by_mcu(worker)
    assert finished == []  # An untagged classifier result cannot move hardware.

    window.btn_runScreenCell_continue_function()
    assert window.btn_runScreenCell_continue_state
    assert wait_for_qt_condition(lambda: processor.auto_ways[-1:] == [(window._mf_auto_run_id, 0)], 3)
    window.btn_runScreenCell_continue_function()
    window.slot_btn_runScreenCell_single_function()
    assert window.btn_runScreenCell_single_state
    assert wait_for_qt_condition(lambda: processor.auto_ways[-1:] == [(window._mf_auto_run_id, 0)], 3)
    window.slot_btn_runScreenCell_single_function()
    assert processor.ways[-1] == -1

    window.btn_enterImageProcessingModel_function()
    assert window.btn_enterImageProcessingModel_state is True
    assert window.FastCameraThread.camera_worker.enterImageProcessor_state is True
    window.btn_enterImageProcessingModel_function()
    assert window.btn_enterImageProcessingModel_state is False


@pytest.mark.parametrize("name", NEW_ACTION_ENTRIES)
def test_new_action_entry_is_rejected_after_close_began(harness, name):
    window = harness.build_window()
    worker, processor = connect(harness, window)
    states_before = {
        attr: getattr(window, attr) for attr in (
            "btn_rinseChannelCapture_state", "btn_rinseChannelSort_state", "btn_rinseChannelRelease_state",
            "btn_enterRinseChannelModel_state", "btn_runScreenCell_continue_state", "btn_runScreenCell_single_state",
            "btn_enterImageProcessingModel_state",
        )
    }
    camera_worker = window.FastCameraThread.camera_worker
    image_processing_before = getattr(camera_worker, "enterImageProcessor_state", None)
    buttons = ("btn_triggerCapture", "btn_autoSort", "btn_triggerRelease", "btn_triggerFunction")
    enabled_before = {button: getattr(window.ui, button).isEnabled() for button in buttons}
    ways_before = list(processor.ways)

    window._close_system_requested()
    mark_closing(window)
    run_entry(window, name)

    commands, finished = received_by_mcu(worker)
    assert commands == [] and finished == [] and worker.auto_sessions == []
    assert processor.ways == ways_before
    for attr, value in states_before.items():
        assert getattr(window, attr) == value, attr
    assert getattr(camera_worker, "enterImageProcessor_state", None) == image_processing_before
    # 被拒绝的入口不留下“按钮禁用”之类的半截状态。
    assert {button: getattr(window.ui, button).isEnabled() for button in buttons} == enabled_before


def test_held_auto_sort_is_inhibited_when_close_begins(harness):
    window = harness.build_window()
    worker, processor = connect(harness, window)
    window.btn_enterImageProcessingModel_function()
    window._mf_capture_held = True
    window._mf_capture_pulse_pending = False
    window._mf_update_auto_sort_button()
    assert window._mf_auto_sort_can_start()
    assert window.ui.btn_autoSort.isEnabled()

    window._close_system_requested()
    mark_closing(window)
    window._mf_update_auto_sort_button()
    assert not window._mf_auto_sort_can_start()
    assert not window.ui.btn_autoSort.isEnabled()
    # Also reject a direct programmatic call, not merely a disabled button click.
    window.btn_autoSort_function()
    commands, finished = received_by_mcu(worker)
    assert commands == [] and finished == [] and worker.auto_sessions == []


def test_stop_branches_still_run_after_close_began(harness):
    window = harness.build_window()
    worker, processor = connect(harness, window)
    # 关窗之前：开着冲洗 Capture 通道、进入冲洗模式、连续筛选。
    window.btn_enterRinseChannelModel_function()
    window.btn_rinseChannelCapture_function()
    window.btn_runScreenCell_continue_function()
    assert window.btn_rinseChannelCapture_state and window.btn_runScreenCell_continue_state
    received_by_mcu(worker)  # 等排队的启动指令跑完再清
    worker.commands.clear()

    window._close_system_requested()
    mark_closing(window)
    window.btn_rinseChannelCapture_function()  # 停止分支：发 OFF
    window.btn_enterRinseChannelModel_function()  # 停止分支：退出冲洗模式
    window.btn_runScreenCell_continue_function()  # 停止分支：关闭筛选

    commands, _finished = received_by_mcu(worker)
    assert commands == ["rinse_off"]
    assert window.btn_rinseChannelCapture_state is False
    assert window.btn_enterRinseChannelModel_state is False
    assert window.btn_runScreenCell_continue_state is False
    assert processor.ways[-1] == -1


def test_leaving_image_processing_mode_still_runs_after_close_began(harness):
    """进入识别筛选模式是新动作（关窗后拒绝），退出是停止类：关窗后照常退出。"""
    window = harness.build_window()
    connect(harness, window)
    window.btn_enterImageProcessingModel_function()
    assert window.btn_enterImageProcessingModel_state is True

    window._close_system_requested()
    mark_closing(window)
    window.btn_enterImageProcessingModel_function()

    assert window.btn_enterImageProcessingModel_state is False
    assert window.FastCameraThread.camera_worker.enterImageProcessor_state is False


@pytest.mark.parametrize("name", ["btn_rinseChannelSort_function", "btn_rinseChannelRelease_function"])
def test_rinse_stop_branches_send_off_after_close_began(harness, name):
    window = harness.build_window()
    worker, _processor = connect(harness, window)
    state = "btn_rinseChannelSort_state" if "Sort" in name else "btn_rinseChannelRelease_state"
    getattr(window, name)()
    assert getattr(window, state)
    received_by_mcu(worker)  # 等排队的启动指令跑完再清
    worker.commands.clear()

    mark_closing(window)
    getattr(window, name)()

    commands, _finished = received_by_mcu(worker)
    assert commands == ["rinse_off"] and getattr(window, state) is False


def test_single_screening_stop_branch_still_runs_after_close_began(harness):
    window = harness.build_window()
    worker, processor = connect(harness, window)
    window.slot_btn_runScreenCell_single_function()
    assert window.btn_runScreenCell_single_state
    session = window._mf_auto_run_id

    mark_closing(window)
    window.slot_btn_runScreenCell_single_function()
    # Force a late start from the old session after the direct stop.
    QMetaObject.invokeMethod(worker, "emit_mode_switch", Qt.BlockingQueuedConnection,
                             Q_ARG(int, session), Q_ARG(int, 0))

    assert window.btn_runScreenCell_single_state is False
    assert processor.auto_ways[-1] == (window._mf_auto_run_id, -1)
    assert processor.ways[-1] == -1 and processor.singleRun is False


def test_disconnect_button_is_a_stop_action_and_still_works_after_close_began(harness):
    window = harness.build_window()
    mcu, _camera = harness.connect_mcu_and_camera(window)

    mark_closing(window)
    window.disconnection_MCU_camera_function()

    assert harness.mcu_stop_calls == 1
    assert wait_for_qt_condition(lambda: window.MCUTriggerThread is None, 5)


def test_connect_entries_start_no_new_worker_after_close_began(harness):
    window = harness.build_window()
    mcu, camera = harness.connect_mcu_and_camera(window)
    # 单片机和高速相机都收尾、引用清空之后再点连接：旧版会重新打开串口，连上后还自动连高速相机。
    window.disconnection_MCU_camera_function()
    assert wait_for_qt_condition(
        lambda: window.MCUTriggerThread is None and window.FastCameraThread is None, 5
    ), "断开后引用没有清空"
    threads_before, cameras_before = len(harness.mcu_threads), len(harness.cameras)
    camera_events_before = list(harness.camera_events)
    port_parameters_before = len(harness.mcu_port_parameters)

    mark_closing(window)
    window.ui.btn_portConnect.click()  # 点按钮
    window.slot_toggle_MCU_Camera_connection()  # 按钮连的槽
    window.connection_MCU_camera_function()  # 直接调用连接函数
    window.connection_camera_function()
    window.slot_toggle_camera_connection()
    window.slot_btn_portConnect_MCU_state(1)  # 迟到的“串口已打开”：不自动连高速相机
    settle(300)

    assert len(harness.mcu_threads) == threads_before
    assert len(harness.mcu_port_parameters) == port_parameters_before
    assert len(harness.cameras) == cameras_before and harness.camera_events == camera_events_before
    assert window.MCUTriggerThread is None and window.FastCameraThread is None
    # 迟到的“已连接”也不放开触发按钮。
    assert not window.ui.btn_triggerCapture.isEnabled()


def test_refresh_entries_start_no_enumeration_after_close_began(harness):
    window = harness.build_window()
    ports = [window.ui.cmb_singleChip.itemText(i) for i in range(window.ui.cmb_singleChip.count())]
    cameras = [window.ui.cmb_fastCamera.itemText(i) for i in range(window.ui.cmb_fastCamera.count())]
    assert ports and cameras
    enumerations_before = len(harness.enumeration_threads)

    mark_closing(window)
    window.ui.btn_refresh.click()
    window.btn_refresh_camera_function()
    settle(300)

    assert window._legacy_camera_refresh_thread is None
    assert len(harness.enumeration_threads) == enumerations_before
    # 没有“先清空下拉框再枚举”的半截状态。
    assert [window.ui.cmb_singleChip.itemText(i) for i in range(window.ui.cmb_singleChip.count())] == ports
    assert [window.ui.cmb_fastCamera.itemText(i) for i in range(window.ui.cmb_fastCamera.count())] == cameras
    assert window.ui.btn_refresh.isEnabled()


# ---- 4. 录像、截图、保存类入口 ----

# 入口清单：(入口函数, 新动作分支, 停止分支, 关窗后的处理)。第一列同时是测试的参数。
VIDEO_ENTRY_TABLE = [
    ("btn_backgroundExtract_function", "总是：置“提取背景”标志，并把图像处理参数发给识别线程", "无", "直接返回"),
    ("btn_enterSaveModel_function", "状态为关：进入录像保存模式（高速相机缓冲开始记录触发前帧）", "状态为开：退出（连带关掉漏检事件录像）", "新动作分支直接返回，停止分支照常"),
    ("btn_missEventVideoSaveModel_function", "状态为关：开启漏检事件录像（并退出手动录像模式）", "状态为开：关闭", "新动作分支直接返回，停止分支照常"),
    ("btn_snap_function", "总是：让高速相机存一张单帧图", "无", "直接返回"),
    ("btn_triggerSaveVideo_function", "录像模式开着：触发一次保存视频（单片机每次 Capture 也经信号走这里）", "无", "直接返回，不触发保存、不改按钮"),
    ("btn_saveExperimentInfo_function", "总是：把实验信息写成文本文件", "无", "直接返回，不建目录、不写文件"),
    ("btn_exportROIData_function", "队列有记录：交给写盘线程导出 CSV", "无", "直接返回，不提交写盘、不弹框"),
    ("btn_saveROIImage_function", "状态为关：开启保存 ROI 图片", "状态为开：关闭", "新动作分支直接返回，停止分支照常"),
    ("btn_sCMOS_enterSaveModel_function", "已停用：弹提示框", "无", "直接返回，不弹框"),
    ("btn_sCMOS_snap_function", "已停用：弹提示框", "无", "直接返回，不弹框"),
    ("btn_sCMOS_videoSave_function", "已停用：弹提示框", "无", "直接返回，不弹框"),
]
VIDEO_ENTRIES = [row[0] for row in VIDEO_ENTRY_TABLE]


def video_state(harness, window):
    """录像、截图、保存类入口会改动的全部可观察状态（不含弹框计数）。"""
    camera_worker = window.FastCameraThread.camera_worker
    processor = window.FastCameraThread.image_processor
    return {
        "enterVideoSaveModel": window.btn_enterVideoSaveModel_state,
        "missEventVideoSaveModel": window.btn_missEventVideoSaveModel_state,
        "saveROIImage": window.btn_saveROIImage_state,
        "backgroundExtract": window.btn_backgroundExtract_state,
        "buffer_saving_model": camera_worker.trigger_buffer.btn_videoSavingModel_state,
        "buffer_trigger_events": camera_worker.trigger_buffer.trigger_event_calls,
        "snap_requested": camera_worker.cameraSnap_state,
        "snap_enabled": window.ui.btn_snap.isEnabled(),
        "triggerSaveVideo_enabled": window.ui.btn_triggerSaveVideo.isEnabled(),
        "triggerSaveVideo_style": window.ui.btn_triggerSaveVideo.styleSheet(),
        "enterSaveModel_style": window.ui.btn_enterSaveModel.styleSheet(),
        "missEvent_style": window.ui.btn_missEventVideoSaveModel.styleSheet(),
        "saveROIImage_style": window.ui.btn_saveROIImage.styleSheet(),
        "processing_parameters": len(processor.parameters),
        "roi_export_future": window._roi_export_future,
        "roi_queue": len(window.roi_data_queue),
        "information_dialogs": harness.dialogs["information"].call_count,
    }


def prepare_video_window(harness, window, monkeypatch, tmp_path):
    """连上单片机和高速相机；工作目录指到临时目录（保存实验信息按当前目录写文件）；ROI 队列里放一条记录。"""
    monkeypatch.chdir(tmp_path)
    connect(harness, window)
    with window.lock:
        window.roi_data_queue.append(make_roi_record(1))
    # 构造和连接时的弹框、参数下发都不算：这里只看后面入口的动作。
    harness.dialogs["information"].reset_mock()


def files_written(tmp_path):
    return sorted(str(path.relative_to(tmp_path)) for path in tmp_path.rglob("*") if path.is_file())


def test_video_entry_table_lists_every_entry_tested_below():
    assert len(set(VIDEO_ENTRIES)) == len(VIDEO_ENTRIES) == 11
    assert all(len(row) == 4 for row in VIDEO_ENTRY_TABLE)
    assert not set(VIDEO_ENTRIES) & set(NEW_ACTION_ENTRIES)


def test_video_entries_do_act_before_closing(harness, monkeypatch, tmp_path):
    """对照组：关窗之前这些入口都真的动了手（否则“关窗后没动”什么都证明不了）。"""
    window = harness.build_window()
    prepare_video_window(harness, window, monkeypatch, tmp_path)
    camera_worker = window.FastCameraThread.camera_worker
    information = harness.dialogs["information"]

    before = video_state(harness, window)
    window.btn_backgroundExtract_function()
    assert window.btn_backgroundExtract_state is True
    assert len(window.FastCameraThread.image_processor.parameters) == before["processing_parameters"] + 1
    window.btn_backgroundExtract_state = False

    window.btn_enterSaveModel_function()  # 进入录像模式
    assert window.btn_enterVideoSaveModel_state is True
    assert camera_worker.trigger_buffer.btn_videoSavingModel_state is True
    assert window.ui.btn_snap.isEnabled() and window.ui.btn_triggerSaveVideo.isEnabled()

    window.btn_snap_function()
    assert camera_worker.cameraSnap_state is True

    window.btn_triggerSaveVideo_function()
    assert camera_worker.trigger_buffer.trigger_event_calls == 1
    assert not window.ui.btn_triggerSaveVideo.isEnabled()
    window.ui.btn_triggerSaveVideo.setEnabled(True)
    # 单片机线程每次 Capture 发的触发信号走同一个入口。
    harness.mcu_threads[0].worker.signal_sendTriggerforVideoSaving.emit()
    assert camera_worker.trigger_buffer.trigger_event_calls == 2

    window.btn_missEventVideoSaveModel_function()  # 开启漏检事件录像，同时退出手动录像模式
    assert window.btn_missEventVideoSaveModel_state is True
    assert window.btn_enterVideoSaveModel_state is False

    window.btn_saveROIImage_function()
    assert window.btn_saveROIImage_state is True

    assert files_written(tmp_path) == []
    window.btn_saveExperimentInfo_function()
    assert len(files_written(tmp_path)) == 1 and files_written(tmp_path)[0].endswith(".txt")

    window.btn_exportROIData_function()
    assert wait_for_qt_condition(lambda: information.call_count >= 1, 5), "导出完成后没有提示"
    assert any(name.endswith(".csv") for name in files_written(tmp_path))

    information.reset_mock()
    window.btn_sCMOS_enterSaveModel_function()
    window.btn_sCMOS_snap_function()
    window.btn_sCMOS_videoSave_function()
    assert information.call_count == 3


@pytest.mark.parametrize("name", VIDEO_ENTRIES)
def test_video_entry_is_rejected_after_close_began(harness, monkeypatch, tmp_path, name):
    window = harness.build_window()
    prepare_video_window(harness, window, monkeypatch, tmp_path)
    if name == "btn_triggerSaveVideo_function":
        # 对照组里它只在录像模式开着时才触发保存：先进入录像模式，再关窗。
        window.btn_enterSaveModel_function()
    before = video_state(harness, window)
    files_before = files_written(tmp_path)

    window._close_system_requested()
    mark_closing(window)
    getattr(window, name)()
    QtTest.QTest.qWait(100)

    assert video_state(harness, window) == before
    assert files_written(tmp_path) == files_before
    assert window._roi_export_future is None


def test_trigger_signal_from_mcu_thread_does_not_save_video_after_close_began(harness, monkeypatch, tmp_path):
    """关窗前已接单的一轮 Capture 还会经单片机线程的触发信号走到 btn_triggerSaveVideo_function。"""
    window = harness.build_window()
    prepare_video_window(harness, window, monkeypatch, tmp_path)
    window.btn_enterSaveModel_function()
    camera_worker = window.FastCameraThread.camera_worker
    worker = harness.mcu_threads[0].worker

    window._close_system_requested()
    mark_closing(window)
    worker.signal_sendTriggerforVideoSaving.emit()

    assert camera_worker.trigger_buffer.trigger_event_calls == 0
    assert window.ui.btn_triggerSaveVideo.isEnabled()
    assert "4EEE94" not in window.ui.btn_triggerSaveVideo.styleSheet()


def test_video_stop_branches_still_run_after_close_began(harness, monkeypatch, tmp_path):
    window = harness.build_window()
    prepare_video_window(harness, window, monkeypatch, tmp_path)
    camera_worker = window.FastCameraThread.camera_worker
    # 关窗之前：开着录像保存模式、保存 ROI 图片；另一组里开着漏检事件录像。
    window.btn_enterSaveModel_function()
    window.btn_saveROIImage_function()
    assert window.btn_enterVideoSaveModel_state and window.btn_saveROIImage_state

    window._close_system_requested()
    mark_closing(window)
    window.btn_enterSaveModel_function()  # 停止分支：退出录像保存模式
    window.btn_saveROIImage_function()  # 停止分支：关闭保存 ROI 图片

    assert window.btn_enterVideoSaveModel_state is False
    assert camera_worker.trigger_buffer.btn_videoSavingModel_state is False
    assert not window.ui.btn_snap.isEnabled() and not window.ui.btn_triggerSaveVideo.isEnabled()
    assert window.btn_saveROIImage_state is False
    assert "4EEE94" not in window.ui.btn_saveROIImage.styleSheet()


def test_miss_event_video_stop_branch_still_runs_after_close_began(harness, monkeypatch, tmp_path):
    window = harness.build_window()
    prepare_video_window(harness, window, monkeypatch, tmp_path)
    window.btn_missEventVideoSaveModel_function()
    assert window.btn_missEventVideoSaveModel_state is True

    window._close_system_requested()
    mark_closing(window)
    window.btn_missEventVideoSaveModel_function()  # 停止分支：关闭漏检事件录像（图像处理线程关它时也走这里）

    assert window.btn_missEventVideoSaveModel_state is False
    assert "4EEE94" not in window.ui.btn_missEventVideoSaveModel.styleSheet()


def test_video_save_finished_slot_still_leaves_save_mode_after_close_began(harness, monkeypatch, tmp_path):
    """一轮录像存完后的收尾（退出录像模式）是停止类：关窗后照常执行，并且把按钮恢复成可用。"""
    window = harness.build_window()
    prepare_video_window(harness, window, monkeypatch, tmp_path)
    window.btn_enterSaveModel_function()
    window.btn_triggerSaveVideo_function()
    assert not window.ui.btn_triggerSaveVideo.isEnabled()
    window.slot_closeVideoSavingModel()

    window._close_system_requested()
    mark_closing(window)
    window.slot_handle_save_video_finished(1)

    assert window.btn_enterVideoSaveModel_state is False
    assert window.FastCameraThread.camera_worker.trigger_buffer.btn_videoSavingModel_state is False
    assert window.ui.btn_triggerSaveVideo.styleSheet() == "background-color: #E1E1E1"


def test_late_roi_image_result_is_still_written_while_close_is_in_progress(harness, monkeypatch, tmp_path):
    """晚到的 ROI 图像结果是关窗前已拍到的数据：关窗开始后、写盘线程池关掉之前照常提交写盘。"""
    import numpy as np
    from unittest import mock

    window = harness.build_window()
    prepare_video_window(harness, window, monkeypatch, tmp_path)
    frame = np.zeros((4, 4), dtype=np.uint8)
    with mock.patch.object(window._roi_image_executor, "submit") as submit:
        window.save_ROI_image(frame, "capture", "Original")  # 对照：关窗之前提交
        assert submit.call_count == 1

        window._close_system_requested()
        mark_closing(window)
        window.save_ROI_image(frame, "capture", "Original")
        assert submit.call_count == 2


def test_late_roi_image_result_after_writer_shutdown_is_dropped_without_error(harness, monkeypatch, tmp_path, capsys):
    """写盘线程池在关窗收尾（``_close_system_final``）关掉之后再到的 ROI 图像：不抛错（槽里抛错会让进程退出），
    不写文件，只记一行日志。"""
    import numpy as np

    window = harness.build_window()
    prepare_video_window(harness, window, monkeypatch, tmp_path)
    monkeypatch.chdir(tmp_path)
    frame = np.zeros((4, 4), dtype=np.uint8)
    window._close_system_requested()
    mark_closing(window)
    window._close_system_final()

    window.save_ROI_image(frame, "capture", "Original")

    assert list(tmp_path.glob("*_image")) == []
    assert "丢弃" in capsys.readouterr().out

