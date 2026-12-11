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

    入口清单（新动作分支 / 停止分支 / 关窗后的处理）在 ``ENTRY_TABLE`` 里，测试按它逐个调用。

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

from .test_main_window_hooks_integration import app, harness, legacy_main  # noqa: F401  (fixtures)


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
    ("btn_triggerReleaseSort_function", "总是发 Release/Sort", "无", "直接返回，不发、不禁用按钮"),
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

def test_quiesce_disconnects_the_three_connections_and_sends_minus_one_last(harness):
    window = harness.build_window()
    worker, processor = connect(harness, window)
    # 对照：断开之前三条路都通。
    processor.signal_finishROIProcessing.emit(0, 1)
    window.signal_isTarget.emit(7, 1)
    QMetaObject.invokeMethod(worker, "emit_mode_switch", Qt.QueuedConnection, Q_ARG(int, 0))
    assert wait_for_qt_condition(
        lambda: worker.finish_calls == [(0, 1), (7, 1)] and processor.ways == [0], 3
    ), "断开之前三条连接应该都通"
    worker.finish_calls.clear()
    processor.ways.clear()

    window._close_system_requested()
    mark_closing(window)
    window._close_system_quiesce()

    # 之后三条路都断了：识别结果、手动判定送不到单片机线程，单片机线程的模式切换到不了图像处理。
    processor.signal_finishROIProcessing.emit(0, 1)
    window.signal_isTarget.emit(7, -1)
    QMetaObject.invokeMethod(worker, "emit_mode_switch", Qt.QueuedConnection, Q_ARG(int, 0))
    settle(300)
    assert worker.finish_calls == []
    assert worker.commands == []
    assert processor.ways == [-1]  # 筛选没开：只有最后那一个 -1，之后再没有 0


def test_quiesce_stops_continuous_screening_and_minus_one_is_the_last_mode(harness):
    window = harness.build_window()
    worker, processor = connect(harness, window)
    window.btn_runScreenCell_continue_function()
    assert window.btn_runScreenCell_continue_state and processor.ways == [0]

    window._close_system_requested()
    mark_closing(window)
    window._close_system_quiesce()
    QMetaObject.invokeMethod(worker, "emit_mode_switch", Qt.QueuedConnection, Q_ARG(int, 0))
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
    window.btn_triggerReleaseSort_function()
    window.btn_triggerRelease_function()
    window.btn_rinseChannelCapture_function()  # 开
    window.btn_rinseChannelCapture_function()  # 关（OFF）
    window.btn_rinseChannelSort_function()
    window.btn_rinseChannelSort_function()
    window.btn_rinseChannelRelease_function()
    window.btn_rinseChannelRelease_function()
    commands, _finished = received_by_mcu(worker)
    assert commands == [
        "capture", "release_sort", "release",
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
    assert finished == [(7, -1)]

    window.btn_runScreenCell_continue_function()
    assert processor.ways[-1] == 0 and window.btn_runScreenCell_continue_state
    window.btn_runScreenCell_continue_function()
    window.slot_btn_runScreenCell_single_function()
    assert processor.ways[-1] == 0 and window.btn_runScreenCell_single_state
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
    buttons = ("btn_triggerCapture", "btn_triggerReleaseSort", "btn_triggerRelease", "btn_triggerFunction")
    enabled_before = {button: getattr(window.ui, button).isEnabled() for button in buttons}
    ways_before = list(processor.ways)

    window._close_system_requested()
    mark_closing(window)
    run_entry(window, name)

    commands, finished = received_by_mcu(worker)
    assert commands == [] and finished == []
    assert processor.ways == ways_before
    for attr, value in states_before.items():
        assert getattr(window, attr) == value, attr
    assert getattr(camera_worker, "enterImageProcessor_state", None) == image_processing_before
    # 被拒绝的入口不留下“按钮禁用”之类的半截状态。
    assert {button: getattr(window.ui, button).isEnabled() for button in buttons} == enabled_before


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
    _worker, processor = connect(harness, window)
    window.slot_btn_runScreenCell_single_function()
    assert window.btn_runScreenCell_single_state

    mark_closing(window)
    window.slot_btn_runScreenCell_single_function()

    assert window.btn_runScreenCell_single_state is False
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
