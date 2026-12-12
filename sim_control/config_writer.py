"""配置写盘线程：每个配置文件一个后台 daemon 线程，界面线程只交内存快照。

作用：
    主界面对本系统配置的写入都交给 ``ConfigWriter``：界面线程调用 ``submit(快照)``，立即拿到递增的
    版本号；后台线程把当时最新的一份写盘，结果经 Qt 信号排队回到界面线程。这样预留存图编号这类
    在采集路径上的写入也不做同步磁盘 I/O。做法沿用 ``pipeline.py`` 重建结果异步落盘：单个 daemon
    线程，结果经信号回到界面线程。

版本与合并：
    - 每份快照都是整份配置的深拷贝。后台每次只取当时最新的一份写，较早而还没开始写的被合并掉：
      写成了版本 11，就等于版本 10 的内容也落盘了，或者已被之后的改动取代。写盘线程不为被合并的
      版本单独发信号。
    - 等结果的调用方记下自己的版本 w，按第一个版本 ≥ w 的信号判定：``written(w)`` 是写成了；
      ``written(v)``、v > w 是被合并进更新的一份、那一份写成了；``failed`` 是失败。
    - 写成：先更新 ``written_version``，再发 ``written(v)``。
    - 写失败：发 ``failed(v, 原因)``，这份快照留着，不自动重试，等下一次 ``submit`` 或 ``retry()``。
      写的过程中又提交了更新的版本时留更新的那份：它还没写过，失败之后照常写，不算重试；否则等它
      结局的请求（例如关窗的最终快照）会一直等不到信号。
    - ``pause()`` 期间照常收、照常合并，只是不开始新的写入；``resume()`` 后写当时最新的一份。
    - ``seal()`` 之后 ``submit`` 一律忽略；``stop()`` 之后不再开始新的写入，线程退出时发 ``stopped``。

线程与锁：
    - 所有共享状态都在一个 ``threading.Condition`` 的锁里读写；``save_func`` 在锁外调用，慢盘时
      ``submit`` 和属性读取不会被卡住。信号也在锁外发。
    - 信号从后台 Python 线程发出，靠 Qt 的自动连接排队到界面线程的接收者。
    - 原子写（临时文件 + ``os.replace``）由 ``config_store.save_app_config`` 负责，这里只管什么时候写、
      写哪一份。写的路径是调用方交来的拿锁时固定路径，不解析链接；它变成符号链接时发 ``failed``。
"""

from __future__ import annotations

import copy
import logging
import os
import threading
from pathlib import Path
from typing import Callable

from PyQt5.QtCore import QObject, pyqtSignal

from . import config_store
from .models import AppConfig


logger = logging.getLogger(__name__)


def _describe_exception(exc: BaseException) -> str:
    detail = str(exc).strip()
    name = type(exc).__name__
    return f"{name}: {detail}" if detail else name


class ConfigWriter(QObject):
    """一个配置文件的后台写盘线程：只写最新的一份，结果经信号回到界面线程。

    信号（从后台线程发出，排队送到界面线程）：
        ``written(v)``：版本 v 已写成；``failed(v, 原因)``：写版本 v 时失败，附中文原因；
        ``stopped()``：后台线程已退出。
    """

    written = pyqtSignal(int)
    failed = pyqtSignal(int, str)
    stopped = pyqtSignal()

    def __init__(
        self,
        path: str | os.PathLike[str],
        *,
        save_func: Callable[[AppConfig, Path], object] | None = None,
        parent: QObject | None = None,
    ) -> None:
        """目标路径就是调用方交来的、拿锁时固定下来的真实路径（``ConfigLock.path``），这里只做
        ``os.path.abspath`` 的字面规范化，不再解析链接：互斥量按 ``realpath`` 命名，若构造时或每次写时再解析，
        运行期间被移走并换成链接的路径会让写盘线程持 A 的锁写到 B。固定路径变成符号链接时底层写入抛
        ``ConfigTargetLinkError``，照写失败的路子发 ``failed(版本, 原因)``，原因里说明链接情况。

        ``save_func`` 默认 ``config_store.save_app_config``，调用方式 ``save_func(快照, 路径)``。构造时就启动
        后台线程。"""
        super().__init__(parent)
        self._path = Path(os.path.abspath(os.fspath(path)))
        self._save_func = save_func if save_func is not None else config_store.save_app_config
        self._cond = threading.Condition()
        # 以下状态都在 self._cond 的锁里读写。
        self._latest_version = 0
        self._written_version = 0
        # 还没写成的最新一份（版本, 快照）；写的过程中不在这里。
        self._pending: tuple[int, AppConfig] | None = None
        # 排着的是写失败留下的那份：不自动重试，等 submit 或 retry。
        self._held = False
        # 每次 discard_pending 加一；进行中的写入失败时据此判断它是否已被丢弃、还要不要留着。
        self._discard_epoch = 0
        self._busy = False
        self._paused = False
        self._sealed = False
        self._stop_requested = False
        self._exited = False
        self._thread = threading.Thread(
            target=self._run,
            name=f"config-writer:{self._path.name}",
            daemon=True,
        )
        self._thread.start()

    # ----- 界面线程调用（任何线程都安全） -----

    def submit(self, snapshot: AppConfig) -> int | None:
        """收下快照的深拷贝，返回递增的版本号（从 1 开始）。

        已封口或已经要求停止时忽略这次提交，记日志并返回 ``None``：停止之后不会再写，
        分出去的版本号永远等不到结局。
        """
        copied = copy.deepcopy(snapshot)
        with self._cond:
            if self._sealed or self._stop_requested:
                state = "已封口" if self._sealed else "已停止"
                version = None
            else:
                self._latest_version += 1
                version = self._latest_version
                self._pending = (version, copied)
                self._held = False
                self._cond.notify_all()
        if version is None:
            logger.info("配置写盘线程%s，忽略这次提交：%s", state, self._path)
        return version

    def retry(self) -> None:
        """写失败之后重新写当时最新的一份。没有写失败留下的快照时什么都不做；暂停期间等恢复后再写。"""
        with self._cond:
            if self._held:
                self._held = False
                self._cond.notify_all()

    def pause(self) -> None:
        """照常收、照常合并，只是不开始新的写入；进行中的写入照常完成。"""
        with self._cond:
            self._paused = True

    def resume(self) -> None:
        """恢复写入，写当时最新的一份。写失败留下的那份仍等 ``submit`` 或 ``retry()``。"""
        with self._cond:
            self._paused = False
            self._cond.notify_all()

    def seal(self) -> None:
        """封口：之后 ``submit`` 一律忽略；已收下的快照照常写，``retry()`` 照常可用。"""
        with self._cond:
            self._sealed = True

    def discard_pending(self) -> bool:
        """丢掉还没开始写的快照，返回是否丢了东西。

        进行中的写入照常完成、照常发信号；它若失败，也不再留着等重试。
        """
        with self._cond:
            dropped = self._pending is not None
            self._pending = None
            self._held = False
            self._discard_epoch += 1
            return dropped

    def stop(self, timeout_s: float = 0.0) -> bool:
        """请求后台线程退出：进行中的写入写完就退出，不再写排着的快照。

        最多等 ``timeout_s`` 秒（0 表示不等），返回线程是否已经退出。可以反复调用。
        """
        with self._cond:
            self._stop_requested = True
            self._cond.notify_all()
            if timeout_s > 0 and threading.current_thread() is not self._thread:
                self._cond.wait_for(lambda: self._exited, timeout=timeout_s)
            return self._exited

    # ----- 只读属性（线程安全） -----

    @property
    def latest_version(self) -> int:
        """最近一次 ``submit`` 分到的版本号，没有为 0。"""
        with self._cond:
            return self._latest_version

    @property
    def written_version(self) -> int:
        """最近一次写成的版本号，没有为 0。"""
        with self._cond:
            return self._written_version

    @property
    def busy(self) -> bool:
        """有写入正在进行。"""
        with self._cond:
            return self._busy

    @property
    def has_pending(self) -> bool:
        """有还没写的快照（包括写失败留下、等重试的那份）。"""
        with self._cond:
            return self._pending is not None

    @property
    def paused(self) -> bool:
        with self._cond:
            return self._paused

    @property
    def sealed(self) -> bool:
        with self._cond:
            return self._sealed

    @property
    def is_stopped(self) -> bool:
        """后台线程已退出：写盘循环已结束，不会再调用 ``save_func``（``stopped`` 随后发出）。"""
        with self._cond:
            return self._exited

    # ----- 后台线程 -----

    def _can_start_write(self) -> bool:
        """调用方持锁。"""
        return self._pending is not None and not self._held and not self._paused

    def _run(self) -> None:
        try:
            while True:
                with self._cond:
                    while not self._stop_requested and not self._can_start_write():
                        self._cond.wait()
                    if self._stop_requested:
                        return
                    version, snapshot = self._pending
                    self._pending = None
                    self._busy = True
                    epoch = self._discard_epoch
                error = self._save(version, snapshot)
                with self._cond:
                    self._busy = False
                    if error is None:
                        self._written_version = version
                    elif self._pending is None and epoch == self._discard_epoch:
                        # 写的过程中没有更新的提交，也没被丢弃：留着这份，等 submit 或 retry。
                        self._pending = (version, snapshot)
                        self._held = True
                    self._cond.notify_all()
                if error is None:
                    self._emit("written", version)
                else:
                    self._emit("failed", version, error)
        finally:
            with self._cond:
                self._busy = False
                self._exited = True
                self._cond.notify_all()
            self._emit("stopped")

    def _save(self, version: int, snapshot: AppConfig) -> str | None:
        """在锁外调用 ``save_func``；写成返回 ``None``，失败返回中文原因。"""
        try:
            self._save_func(snapshot, self._path)
        except Exception as exc:
            logger.warning("配置第 %d 版写盘失败：%s", version, self._path, exc_info=True)
            return f"无法写入配置文件 {self._path}：{_describe_exception(exc)}"
        return None

    def _emit(self, name: str, *args: object) -> None:
        try:
            getattr(self, name).emit(*args)
        except RuntimeError:
            # 底层 Qt 对象已销毁（例如父窗口先析构了）：没有接收者了，记一笔就够。
            logger.debug("配置写盘线程的 %s 信号没有发出：Qt 对象已销毁。", name, exc_info=True)
