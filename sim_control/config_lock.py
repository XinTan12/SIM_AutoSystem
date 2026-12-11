"""同一份配置只允许一个程序写：按配置文件路径拿 Windows 命名互斥量。

作用：
    主界面（启动器在启动检查之前拿）、独立 SIM 采集 GUI、带 ``--write`` 的迁移命令，以及 Save 导出写目标
    文件期间，都先用 ``acquire_config_lock`` 拿这份配置的锁，拿不到就不写配置。这也防止同一系统被双击启动
    两次。同一个进程里对同一份配置再拿一次同样被拒绝。

    锁是 Windows 命名互斥量（``CreateMutexW``），不创建任何文件：
        - 名字是 ``Global\\SIM_AutoSystem_config_`` 加配置文件规范化绝对路径（``realpath`` + ``normcase``）
          的 SHA-256。同一个文件的不同写法（大小写、``..``、斜杠方向、相对/绝对）算出同一个名字；文件还不存在
          （首次启动）也能算，建出文件后名字不变。用 ``Global\\`` 是为了让同一台电脑上不同的登录会话
          （本机控制台和远程桌面）也互斥；
        - 拿到句柄但 ``GetLastError()`` 是 ``ERROR_ALREADY_EXISTS``：已经有程序在用，立即关掉这个句柄并拒绝
          （``in_use``）；
        - 没拿到句柄、错误是 ``ERROR_ACCESS_DENIED``：可能是另一个用户或登录会话建的锁，也可能没有权限
          （``access_denied``）；
        - 没拿到句柄、其他错误：带原始错误码拒绝（``os_error``）。
    拒绝时不留下句柄。拿到的锁在 ``release()`` 时关句柄；进程退出或崩溃时由操作系统关掉，不需要额外处理。
    句柄不可继承（安全属性传 NULL），程序启动的子进程不会把锁带走。

    只在 Windows 上互斥（相机、SLM、DAQ 的 SDK 都只有 Windows 版）。其他平台返回不加锁的占位锁，第一次时在
    日志里说明。

协作关系：
    上游（按第二步方案接入）：主界面启动器、``sim_control/sim_acquisition_app.py``、迁移命令、主界面的
    Save 导出，以及测试。
    下游：``kernel32`` 的 ``CreateMutexW``、``CloseHandle``（经 ``ctypes``）。

维护要点：
    - kernel32 的调用集中在 ``_Kernel32Api``。测试用有同样两个方法（``create_mutex``、``close_handle``）的
      替身：直接测本模块时经 ``acquire_config_lock`` 的私有参数 ``_api`` 传入；测调用方（它们不传 ``_api``）
      时替换模块级的 ``_kernel32_api``。不要 monkeypatch ``ctypes`` 本身。
    - 不在 ``__del__`` 里关句柄：锁对象被丢掉时，宁可一直持有到进程退出，也不悄悄放锁。
    - 名字的算法一改，新旧两版程序就互相看不见对方的锁，不要随意改。
"""

from __future__ import annotations

import hashlib
import logging
import os
import sys
import threading
from pathlib import Path
from types import TracebackType
from typing import Protocol

logger = logging.getLogger(__name__)

CONFIG_LOCK_PREFIX = "Global\\SIM_AutoSystem_config_"

ERROR_ACCESS_DENIED = 5
ERROR_ALREADY_EXISTS = 183


class _MutexApi(Protocol):
    """``acquire_config_lock`` 用到的系统接口；真实实现是 ``_Kernel32Api``，测试换成替身。"""

    def create_mutex(self, name: str) -> tuple[int | None, int]: ...

    def close_handle(self, handle: int) -> None: ...


class _Kernel32Api:
    """``kernel32`` 的 ``CreateMutexW`` 和 ``CloseHandle``。只在 Windows 上构造。"""

    def __init__(self) -> None:
        import ctypes
        from ctypes import wintypes

        # 单独载入一份 kernel32（不用 ctypes.windll 那份共用的），在这里声明签名不影响别处。
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._create_mutex = kernel32.CreateMutexW
        self._create_mutex.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
        self._create_mutex.restype = wintypes.HANDLE
        self._close_handle = kernel32.CloseHandle
        self._close_handle.argtypes = [wintypes.HANDLE]
        self._close_handle.restype = wintypes.BOOL
        self._get_last_error = ctypes.get_last_error
        self._set_last_error = ctypes.set_last_error

    def create_mutex(self, name: str) -> tuple[int | None, int]:
        """``CreateMutexW(NULL, FALSE, name)``，返回（句柄，没拿到时为 ``None``；``GetLastError()``）。"""
        # 先清零，免得成功时读到之前留下的错误码。
        self._set_last_error(0)
        handle = self._create_mutex(None, False, name)
        return handle, self._get_last_error()

    def close_handle(self, handle: int) -> None:
        if not self._close_handle(handle):
            logger.warning("关闭配置锁的句柄失败（Windows 错误码 %s）", self._get_last_error())


_kernel32: _Kernel32Api | None = None
_non_windows_notice_logged = False


def _kernel32_api() -> _MutexApi | None:
    """返回真实的 kernel32 接口；不是 Windows 时返回 ``None``，``acquire_config_lock`` 就不加锁。"""
    global _kernel32
    if os.name != "nt":
        return None
    if _kernel32 is None:
        _kernel32 = _Kernel32Api()
    return _kernel32


class ConfigLockError(RuntimeError):
    """拿不到配置锁。

    ``reason`` 是 ``"in_use"``、``"access_denied"`` 或 ``"os_error"``；``error_code`` 是 ``GetLastError()``
    的值（``in_use`` 时为 183）；``message`` 是给用户看的中文提示，``str(异常)`` 与它相同。
    """

    def __init__(self, reason: str, error_code: int, message: str) -> None:
        super().__init__(message)
        self.reason = reason
        self.error_code = error_code
        self.message = message


class ConfigLock:
    """一把已经拿到的配置锁；不是 Windows 时是不加锁的占位（没有句柄）。

    ``path`` 是规范化后的配置路径，``name`` 是互斥量名字，``held`` 在 ``release()`` 之前为 True。
    ``release()`` 关句柄，可以重复调用，第二次起什么都不做；也可以用 ``with``。
    """

    def __init__(self, path: Path, name: str, *, handle: int | None = None, api: _MutexApi | None = None) -> None:
        self.path = path
        self.name = name
        self._handle = handle
        self._api = api
        self._held = True
        self._release_lock = threading.Lock()

    @property
    def held(self) -> bool:
        return self._held

    def release(self) -> None:
        # 先在锁里取走句柄，两个线程同时释放也只关一次（句柄值关掉后可能被系统分给别的对象）。
        with self._release_lock:
            if not self._held:
                return
            self._held = False
            handle, self._handle = self._handle, None
        if handle is not None and self._api is not None:
            self._api.close_handle(handle)

    def __enter__(self) -> ConfigLock:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.release()


def _name_for_real_path(real_path: str) -> str:
    digest = hashlib.sha256(os.path.normcase(real_path).encode("utf-8")).hexdigest()
    return CONFIG_LOCK_PREFIX + digest


def config_lock_name(config_path: str | os.PathLike[str]) -> str:
    """配置文件对应的互斥量名字：前缀加规范化绝对路径的 SHA-256。路径不存在也能算。"""
    return _name_for_real_path(os.path.realpath(config_path))


def acquire_config_lock(config_path: str | os.PathLike[str], *, _api: _MutexApi | None = None) -> ConfigLock:
    """拿 ``config_path`` 这份配置的锁；拿不到抛 ``ConfigLockError``，不留下句柄。

    ``_api`` 只给测试用，传入替身代替 kernel32；不传时用 ``_kernel32_api()``，不是 Windows 就返回占位锁。
    """
    real_path = os.path.realpath(config_path)
    path = Path(real_path)
    name = _name_for_real_path(real_path)
    api = _api if _api is not None else _kernel32_api()
    if api is None:
        _log_non_windows_notice()
        return ConfigLock(path, name)

    handle, error_code = api.create_mutex(name)
    if handle:
        if error_code != ERROR_ALREADY_EXISTS:
            return ConfigLock(path, name, handle=handle, api=api)
        api.close_handle(handle)
        raise ConfigLockError(
            "in_use",
            error_code,
            f"已有主界面、独立 SIM 采集 GUI 或迁移命令在用这份配置（{path}），关掉它以后再试。",
        )
    if error_code == ERROR_ACCESS_DENIED:
        raise ConfigLockError(
            "access_denied",
            error_code,
            f"拿不到这份配置的锁（{path}）：可能有另一个用户或登录会话在用这份配置，"
            f"也可能是没有权限访问这把锁（Windows 错误码 {error_code}）。",
        )
    raise ConfigLockError(
        "os_error",
        error_code,
        f"拿不到这份配置的锁（{path}）：创建 Windows 命名互斥量失败（Windows 错误码 {error_code}）。",
    )


def _log_non_windows_notice() -> None:
    global _non_windows_notice_logged
    if _non_windows_notice_logged:
        return
    _non_windows_notice_logged = True
    logger.info("只在 Windows 上做多开检查：当前平台（%s）不给配置加锁。", sys.platform)


__all__ = [
    "CONFIG_LOCK_PREFIX",
    "ConfigLock",
    "ConfigLockError",
    "acquire_config_lock",
    "config_lock_name",
]
