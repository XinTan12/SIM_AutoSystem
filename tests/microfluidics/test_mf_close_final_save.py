"""微流控主窗口关窗时的最终配置保存（第二步 C4 的组合测试）：真实 ``MainWindow`` + Qt 事件循环。

作用：
    单片机和高速相机连着时关窗：
        1. 两个 worker 还没收尾时窗口停在“等硬件收尾”，内容容器（``cellsorting_content_widget``）仍可用，
           还没有最终快照、没有写盘；
        2. 两个 worker 都结束后才生成最终快照，经后台写盘线程写成一次，快照里带着微流控系统参数
           （``system_settings``）；之后内容容器被禁用；
        3. 写盘线程退出之后才释放配置互斥量，然后窗口关闭。

环境：沿用 ``test_main_window_hooks_integration.py`` 的替身和 ``harness``（单片机线程、高速相机、
串口枚举都是替身，SIM 用仿真后端，``save_app_config`` 换成记录调用的替身）。
"""

from __future__ import annotations

import threading
from pathlib import Path

from tests.main_window_close_support import FakeLock
from tests.sim_main_window_support import wait_for_qt_condition

# 复用 hooks 集成测试的 fixture（app、legacy_main、harness）和参数读写工具。
from .test_main_window_hooks_integration import (  # noqa: F401
    app,
    harness,
    legacy_main,
    read_parameter_values,
    set_parameter_values,
)

PARAMETERS = {
    "spb_triggerCapture_time": 21.0,
    "spb_threshold_Bi": 432,
    "spb_releaseROI_X": 64,
    "spb_minArea": 99,
}


def test_close_with_mcu_and_fast_camera_writes_final_config_once_and_releases_lock_after_writer_exit(harness):
    window = harness.build_window()
    mcu, camera = harness.connect_mcu_and_camera(window)
    writer = window._config_writer
    assert wait_for_qt_condition(lambda: not writer.busy and not writer.has_pending, 5)
    set_parameter_values(window, PARAMETERS)
    assert read_parameter_values(window) == PARAMETERS
    content = window.cellsorting_content_widget
    assert window._content_widget() is content

    # 写盘线程里每次写盘时，记下当时两个 worker 是否已经收尾，以及配置路径、系统参数。
    writes = []
    lock = FakeLock(window)
    window._config_lock = lock

    def recording_save(config, path=None):
        writes.append({
            "mcu_released": window.MCUTriggerThread is None,
            "camera_released": window.FastCameraThread is None,
            "system_settings": dict(config.system_settings),
            "path": Path(path),
            "thread": threading.get_ident(),
            "lock_releases": lock.releases,
        })

    harness.save_app_config.reset_mock()
    harness.save_app_config.side_effect = recording_save

    mcu.worker.finish_shutdown_automatically = False
    camera.auto_finish_on_stop = False
    assert window.close() is False
    assert wait_for_qt_condition(lambda: window._close_legacy_cleanup_pending, 5)
    # 1. 等硬件收尾：内容仍可用，没有最终快照，没有写盘。
    assert content.isEnabled()
    assert window._close_final_save is None
    assert writes == []
    assert lock.releases == 0

    # 单片机先收尾、高速相机后收尾：两个都结束之后才进入最终保存阶段。
    mcu.worker.finish_shutdown()
    assert wait_for_qt_condition(lambda: window.MCUTriggerThread is None, 5)
    wait_for_qt_condition(lambda: False, 0.3)
    assert window._close_final_save is None
    assert writes == []
    camera.finish()
    assert wait_for_qt_condition(lambda: not window.isVisible(), 8), "两个 worker 结束后窗口没有关"

    # 2. 最终快照经写盘线程只写了一次，带着微流控系统参数。
    assert len(writes) == 1
    final = writes[0]
    assert final["mcu_released"] and final["camera_released"]
    assert final["path"] == Path(harness.base_config.config_path)
    assert final["thread"] != threading.main_thread().ident
    for key, value in PARAMETERS.items():
        assert final["system_settings"][key] == value, key
    assert final["lock_releases"] == 0
    assert not content.isEnabled()
    # 3. 写盘线程退出之后才释放互斥量。
    assert writer.is_stopped and writer.sealed
    assert lock.releases == 1 and lock.writer_stopped_at_release == [True]
    assert window._close_accepted
