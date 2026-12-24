"""在导入 PyQt5 之前，先加载系统的 C++ 运行库 ``msvcp140.dll``。

作用：
    PyQt5 的安装包自带一份 14.26 版的 ``msvcp140.dll``。一个进程里同名的 DLL 只认先加载的那份，所以 GUI 导入
    PyQt5 之后，别的 DLL 也只能用这份旧的。较新的编译器换了互斥锁的写法，用这份旧库加锁会访问地址 0 而崩溃：
    PyTorch 因此加载失败（WinError 1114），在线重建用不了；NI-DAQmx 也有几个 DLL 用了这种锁。先加载系统装的那份
    就都正常：运行库向后兼容，PyQt5 可以用新的。

协作关系：
    上游：``systems/launcher.py``（两套集成主界面）、``sim_control/sim_acquisition_app.py``（独立采集 GUI）、
    ``tests/conftest.py``。
    下游：无，只用标准库。

维护要点：
    - 必须在进程第一次导入 PyQt5 之前调用，晚了不起作用。新增图形入口照此办理。
    - 系统没有这份文件，或者它比 PyQt5 自带的还旧，就维持原样。它比 PyQt5 自带的新、但比 PyTorch 要求的旧时，
      会加载它，PyTorch 仍然加载失败。这几种情况界面都照常启动；要用在线重建，得安装较新的 Microsoft Visual C++
      v14 运行库（x64，见 README）。
"""

from __future__ import annotations

import ctypes
import importlib.util
import os
from ctypes import wintypes
from pathlib import Path

_DLL_NAME = "msvcp140.dll"
_LOAD_LIBRARY_SEARCH_SYSTEM32 = 0x0800


def _file_version(path: Path) -> tuple[int, ...]:
    """DLL 的文件版本号；文件不存在或读不出来时返回空元组，比任何版本都旧。"""
    api = ctypes.WinDLL("version.dll")
    size = api.GetFileVersionInfoSizeW(str(path), None)
    data = ctypes.create_string_buffer(size)
    info, length = ctypes.c_void_p(), wintypes.UINT()
    if not (
        size
        and api.GetFileVersionInfoW(str(path), 0, size, data)
        and api.VerQueryValueW(data, "\\", ctypes.byref(info), ctypes.byref(length))
    ):
        return ()
    # VS_FIXEDFILEINFO：前两个 DWORD 是签名和结构版本，后两个是文件版本，每个 DWORD 低位在前。
    words = (wintypes.WORD * 8).from_address(info.value)
    return words[5], words[4], words[7], words[6]


def preload_system_msvcp140() -> bool:
    """先加载系统的 ``msvcp140.dll``，必须赶在导入 PyQt5 之前调用。返回本进程用的是不是系统那份。

    换不成时（系统没有、比 PyQt5 自带的旧，或 PyQt5 已经先加载了自带的）返回 ``False``，不抛异常，界面照常启动。
    """
    qt = importlib.util.find_spec("PyQt5") if os.name == "nt" else None
    if qt is None or not qt.origin:
        return False
    bundled = Path(qt.origin).parent / "Qt5" / "bin" / _DLL_NAME
    try:
        kernel32, buffer = ctypes.WinDLL("kernel32"), ctypes.create_unicode_buffer(1024)
        if not kernel32.GetSystemDirectoryW(buffer, len(buffer)):  # 与下面加载时查找的是同一个目录
            return False
        system = Path(buffer.value, _DLL_NAME)
        version = _file_version(system)
        if not version or version < _file_version(bundled):
            return False
        # 已经有同名的 DLL 时，拿到的是先加载的那份，所以要核对实际路径。
        module = ctypes.WinDLL(_DLL_NAME, winmode=_LOAD_LIBRARY_SEARCH_SYSTEM32)
        kernel32.GetModuleFileNameW(wintypes.HMODULE(module._handle), buffer, len(buffer))
        return os.path.samefile(buffer.value, system)
    except OSError:
        return False
