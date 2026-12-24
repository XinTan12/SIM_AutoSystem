"""GUI 进程里能不能用 PyTorch 的回归测试，对应 2026-12-24 查明的两个问题。

作用：
    1. 运行库：PyQt5 自带的旧版 ``msvcp140.dll`` 先加载后，PyTorch 报 WinError 1114。两个会导入 PyQt5 的入口模块
       都要先加载系统的那份（``sim_control/cpp_runtime.py``）。
    2. 卡死或崩溃：重建后端如果由 QThread 的槽函数直接导入，下一个槽函数再用 PyTorch，整个界面就会卡死或崩溃。
       ``sim_reconstruction._load_backend`` 因此在临时线程里导入。

协作关系：
    上游：pytest。
    下游：``sim_control.cpp_runtime``、``sim_control.sim_reconstruction``、``systems.launcher``、
    ``sim_control.sim_acquisition_app``。

维护要点：
    - 入口要在干净的子进程里查：本进程的 ``conftest.py`` 已经加载过系统运行库，看不出入口自己有没有做。
    - 微流控、FLM 入口在 ``systems.launcher`` 之前不导入 PyQt5，分别由 ``tests/microfluidics/test_app_entrypoints.py``
      和 ``tests/flm/test_flm_entry.py`` 检查。
"""

from __future__ import annotations

import ctypes
import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest

from sim_control import cpp_runtime

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SYSTEM_DLL = Path(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "msvcp140.dll")

# 不用被测函数的返回值判断，否则它坏了时下面的测试只会一起跳过。14.42 是 PyTorch 2.12 需要的版本。
needs_system_runtime = pytest.mark.skipif(
    os.name != "nt" or cpp_runtime._file_version(SYSTEM_DLL) < (14, 42),
    reason="系统没有 PyTorch 需要的 C++ 运行库（见 README）",
)

LOADED_RUNTIME_SCRIPT = r"""
import ctypes, importlib, sys
from ctypes import wintypes

importlib.import_module(sys.argv[1])
assert "PyQt5.QtCore" in sys.modules
kernel32 = ctypes.WinDLL("kernel32")
kernel32.GetModuleHandleW.restype = wintypes.HMODULE
kernel32.GetModuleFileNameW.argtypes = [wintypes.HMODULE, wintypes.LPWSTR, wintypes.DWORD]
path = ctypes.create_unicode_buffer(1024)
kernel32.GetModuleFileNameW(kernel32.GetModuleHandleW("msvcp140.dll"), path, 1024)
print(path.value)
"""

# 和在线重建一样：后端在重建线程的一个槽函数里加载，在后面的槽函数里使用。
TWO_SLOTS_SCRIPT = r"""
import systems.launcher  # 与真实界面相同，从这里开始导入 PyQt5
import numpy as np
from PyQt5.QtCore import QCoreApplication, QObject, Qt, QThread, pyqtSignal, pyqtSlot
from sim_control.sim_reconstruction import _load_backend


class Worker(QObject):
    loaded = pyqtSignal()
    used = pyqtSignal()

    @pyqtSlot()
    def load(self):
        _load_backend()
        self.loaded.emit()

    @pyqtSlot()
    def use(self):
        # 用完就释放 numpy 内存，PyTorch 这时会去拿 GIL；有问题时在这里卡死或崩溃。
        print(float(_load_backend().torch.as_tensor(np.ones(8, dtype=np.float32)).sum()), flush=True)
        self.used.emit()


app, thread, worker = QCoreApplication([]), QThread(), Worker()
worker.moveToThread(thread)
thread.started.connect(worker.load)
worker.loaded.connect(worker.use, Qt.QueuedConnection)  # 排队执行，等上一个槽函数返回
worker.used.connect(app.quit)
thread.start()
app.exec_()
thread.quit()
thread.wait()
"""


def run_in_clean_process(script: str, *args: str, timeout: int) -> str:
    completed = subprocess.run(
        [sys.executable, "-c", script, *args],
        cwd=PROJECT_ROOT, env=dict(os.environ, QT_QPA_PLATFORM="offscreen", PYTHONIOENCODING="utf-8"),
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout,
    )
    assert completed.returncode == 0, completed.stderr[-3000:]
    return completed.stdout.strip()


@needs_system_runtime
@pytest.mark.parametrize("entry", ["systems.launcher", "sim_control.sim_acquisition_app"])
def test_gui_entry_loads_the_system_cpp_runtime_before_pyqt5(entry):
    assert Path(run_in_clean_process(LOADED_RUNTIME_SCRIPT, entry, timeout=60)) == SYSTEM_DLL


@needs_system_runtime
@pytest.mark.skipif(importlib.util.find_spec("torch") is None, reason="没装 PyTorch")
def test_backend_loaded_in_one_qthread_slot_still_works_in_the_next():
    assert run_in_clean_process(TWO_SLOTS_SCRIPT, timeout=120) == "8.0"


def replace_runtime_loading(monkeypatch, action) -> None:
    """加载 ``msvcp140.dll`` 时改为执行 ``action``，其他 DLL 照常。"""
    real = ctypes.WinDLL
    monkeypatch.setattr(
        ctypes, "WinDLL", lambda name, **kwargs: action() if name == "msvcp140.dll" else real(name, **kwargs)
    )


@pytest.mark.parametrize(("system", "bundled"), [((14, 16), (14, 26)), ((), (14, 26)), ((), ())])
def test_system_runtime_that_is_older_or_unreadable_is_not_loaded(monkeypatch, system, bundled):
    monkeypatch.setattr(cpp_runtime, "_file_version", lambda path: bundled if "Qt5" in path.parts else system)
    replace_runtime_loading(monkeypatch, lambda: pytest.fail("不该加载"))

    assert cpp_runtime.preload_system_msvcp140() is False


@needs_system_runtime
def test_system_directory_comes_from_windows_not_from_the_environment(monkeypatch, tmp_path):
    monkeypatch.setenv("SystemRoot", str(tmp_path))

    assert cpp_runtime.preload_system_msvcp140() is True


@needs_system_runtime
def test_preload_after_pyqt5_reports_that_the_old_runtime_is_still_in_use():
    script = (
        "import PyQt5.QtCore\n"
        "from sim_control.cpp_runtime import preload_system_msvcp140\n"
        "print(preload_system_msvcp140())\n"
    )

    assert run_in_clean_process(script, timeout=60) == "False"


@pytest.mark.parametrize("failing_step", ["version", "load"])
def test_dll_errors_do_not_stop_the_gui(monkeypatch, failing_step):
    def fail(*args):
        raise FileNotFoundError("DLL")

    monkeypatch.setattr(cpp_runtime, "_file_version", fail if failing_step == "version" else lambda path: (14, 44))
    replace_runtime_loading(monkeypatch, fail)

    assert cpp_runtime.preload_system_msvcp140() is False


@pytest.mark.skipif(os.name != "nt", reason="只在 Windows 上有意义")
def test_file_version_reads_real_dlls_and_treats_missing_files_as_oldest(tmp_path):
    kernel32 = SYSTEM_DLL.with_name("kernel32.dll")

    assert cpp_runtime._file_version(kernel32) > (6,)
    assert cpp_runtime._file_version(tmp_path / "msvcp140.dll") == ()
