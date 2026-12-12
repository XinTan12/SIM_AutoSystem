"""同一份配置只允许一个程序写（``sim_control/config_lock.py``）的回归测试。

作用：
    - 名字：同一个文件的不同写法（大小写、``..``、斜杠方向、相对/绝对）算出同一个互斥量名字；
      文件还不存在（首次启动）也能算，建出文件后名字不变；不同文件名字不同；以前缀开头、长度固定。
    - 替身：用记录调用的 kernel32 替身模拟 ``CreateMutexW`` 的结果，核对三种拒绝（``in_use``、
      ``access_denied``、``os_error``）的原因、错误码和提示，以及句柄有没有关、关了几次。
    - 非 Windows：返回不加锁的占位锁，只在第一次记一条日志。
    - 真实（只在 Windows 上跑）：同一进程里第二次拿锁被拒绝、释放后能再拿；子进程持有时本进程被拒绝，
      子进程退出或被杀之后能拿到；全程不在临时目录里留下文件。

协作关系：
    上游：``pytest``（``tmp_path``、``monkeypatch``、``caplog``）、``subprocess``。
    下游：``sim_control.config_lock``。

维护要点：
    - 不 monkeypatch ``ctypes``：替身经 ``acquire_config_lock`` 的私有参数 ``_api`` 传入，
      或替换模块级的 ``_kernel32_api``。
    - 真实测试用的就是 ``Global\\`` 名字：普通账户下被拒绝时，失败信息里带 Windows 错误码。
"""

from __future__ import annotations

import hashlib
import logging
import os
import subprocess
import sys
import textwrap
import threading
from pathlib import Path

import pytest

from sim_control import config_lock
from sim_control.config_lock import (
    CONFIG_LOCK_PREFIX,
    ConfigLock,
    ConfigLockError,
    acquire_config_lock,
    config_lock_name,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
ERROR_ACCESS_DENIED = 5
ERROR_ALREADY_EXISTS = 183
CONFIG_NAME = "sim_control_config.json"

windows_only = pytest.mark.skipif(os.name != "nt", reason="命名互斥量只在 Windows 上有")


class FakeKernel32:
    """kernel32 替身：``create_mutex`` 按预设返回（句柄，``GetLastError()``），并记下所有调用。"""

    def __init__(self, handle: int | None, error_code: int) -> None:
        self.result = (handle, error_code)
        self.created: list[str] = []
        self.closed: list[int] = []

    def create_mutex(self, name: str) -> tuple[int | None, int]:
        self.created.append(name)
        return self.result

    def close_handle(self, handle: int) -> None:
        self.closed.append(handle)


def files_under(root: Path) -> list[Path]:
    return sorted(path.relative_to(root) for path in root.rglob("*"))


# ---------------------------------------------------------------- 名字


def test_prefix_is_in_global_namespace():
    assert CONFIG_LOCK_PREFIX == "Global\\SIM_AutoSystem_config_"


def test_name_is_prefix_plus_sha256_of_normalized_real_path(tmp_path):
    path = tmp_path / CONFIG_NAME
    digest = hashlib.sha256(os.path.normcase(os.path.realpath(path)).encode("utf-8")).hexdigest()

    assert config_lock_name(path) == CONFIG_LOCK_PREFIX + digest


def test_name_has_fixed_length_whatever_the_path_length(tmp_path):
    short = config_lock_name(tmp_path / "a.json")
    long = config_lock_name(tmp_path / ("很长的目录名" * 10) / CONFIG_NAME)

    for name in (short, long):
        assert name.startswith(CONFIG_LOCK_PREFIX)
        suffix = name[len(CONFIG_LOCK_PREFIX):]
        assert len(suffix) == 64
        assert set(suffix) <= set("0123456789abcdef")
    assert len(short) == len(long)


def test_dot_dot_and_relative_spellings_give_the_same_name(tmp_path, monkeypatch):
    (tmp_path / "config").mkdir()
    canonical = config_lock_name(tmp_path / "config" / CONFIG_NAME)
    monkeypatch.chdir(tmp_path)

    assert config_lock_name(os.path.join("config", CONFIG_NAME)) == canonical
    assert config_lock_name(Path("config") / CONFIG_NAME) == canonical
    assert config_lock_name(os.path.join(".", "missing", "..", "config", CONFIG_NAME)) == canonical
    assert config_lock_name(tmp_path / "config" / "sub" / ".." / CONFIG_NAME) == canonical


@windows_only
def test_case_and_slash_direction_do_not_change_the_name(tmp_path):
    (tmp_path / "config").mkdir()
    canonical = config_lock_name(tmp_path / "config" / CONFIG_NAME)
    spelled = str(tmp_path / "Config" / "SIM_Control_Config.JSON")

    assert config_lock_name(spelled.upper()) == canonical
    assert config_lock_name(spelled.lower()) == canonical
    assert config_lock_name(spelled.replace("\\", "/")) == canonical


@pytest.mark.parametrize("folder_exists", [True, False], ids=["folder-exists", "folder-missing"])
def test_name_does_not_change_once_the_config_file_is_created(tmp_path, folder_exists):
    # 首次启动先拿锁、后建配置：建出文件以后，别的程序按同一个路径算出的名字必须还是这一个。
    folder = tmp_path / "config"
    if folder_exists:
        folder.mkdir()
    path = folder / CONFIG_NAME
    before = config_lock_name(path)

    folder.mkdir(exist_ok=True)
    path.write_text("{}", encoding="utf-8")

    assert config_lock_name(path) == before


def test_different_files_get_different_names(tmp_path):
    names = {
        config_lock_name(tmp_path / "microfluidics" / "config" / CONFIG_NAME),
        config_lock_name(tmp_path / "flm" / "config" / CONFIG_NAME),
        config_lock_name(tmp_path / "flm" / "config" / "sim_control_config.default.json"),
    }

    assert len(names) == 3


# ---------------------------------------------------------------- 替身


def test_existing_mutex_handle_is_closed_and_refused_as_in_use(tmp_path):
    api = FakeKernel32(handle=0x1234, error_code=ERROR_ALREADY_EXISTS)
    path = tmp_path / CONFIG_NAME

    with pytest.raises(ConfigLockError) as excinfo:
        acquire_config_lock(path, _api=api)

    error = excinfo.value
    assert api.created == [config_lock_name(path)]
    assert api.closed == [0x1234]
    assert (error.reason, error.error_code) == ("in_use", ERROR_ALREADY_EXISTS)
    assert "已有主界面、独立 SIM 采集 GUI 或迁移命令在用这份配置" in error.message
    assert os.path.realpath(path) in error.message
    assert str(error) == error.message
    assert isinstance(error, RuntimeError)
    assert files_under(tmp_path) == []


@pytest.mark.parametrize("null_handle", [None, 0])
def test_access_denied_without_handle_is_refused_with_its_own_hint(tmp_path, null_handle):
    api = FakeKernel32(handle=null_handle, error_code=ERROR_ACCESS_DENIED)
    path = tmp_path / CONFIG_NAME

    with pytest.raises(ConfigLockError) as excinfo:
        acquire_config_lock(path, _api=api)

    error = excinfo.value
    assert (error.reason, error.error_code) == ("access_denied", ERROR_ACCESS_DENIED)
    assert "可能有另一个用户或登录会话在用这份配置，也可能是没有权限访问这把锁" in error.message
    assert "已有主界面" not in error.message
    assert os.path.realpath(path) in error.message
    assert str(error) == error.message
    assert api.closed == []


@pytest.mark.parametrize("error_code", [6, 1450])
def test_other_create_failures_are_refused_with_the_raw_error_code(tmp_path, error_code):
    api = FakeKernel32(handle=None, error_code=error_code)

    with pytest.raises(ConfigLockError) as excinfo:
        acquire_config_lock(tmp_path / CONFIG_NAME, _api=api)

    error = excinfo.value
    assert (error.reason, error.error_code) == ("os_error", error_code)
    assert f"错误码 {error_code}" in error.message
    assert "已有主界面" not in error.message
    assert "登录会话" not in error.message
    assert api.closed == []


def test_acquired_lock_closes_its_handle_exactly_once(tmp_path):
    api = FakeKernel32(handle=0x4321, error_code=0)
    path = tmp_path / CONFIG_NAME

    lock = acquire_config_lock(path, _api=api)

    assert isinstance(lock, ConfigLock)
    assert lock.held is True
    assert lock.path == Path(os.path.realpath(path))
    assert lock.name == config_lock_name(path)
    assert api.created == [lock.name]
    assert api.closed == []

    lock.release()
    assert lock.held is False
    assert api.closed == [0x4321]

    lock.release()
    assert lock.held is False
    assert api.closed == [0x4321]
    assert files_under(tmp_path) == []


def test_with_block_releases_the_lock_even_when_the_body_raises(tmp_path):
    api = FakeKernel32(handle=7, error_code=0)

    with pytest.raises(ValueError, match="写盘出错"):
        with acquire_config_lock(tmp_path / CONFIG_NAME, _api=api) as lock:
            assert lock.held is True
            raise ValueError("写盘出错")

    assert lock.held is False
    assert api.closed == [7]


def test_module_level_api_hook_is_used_when_no_api_is_passed(tmp_path, monkeypatch):
    # 之后接入的启动器、独立 GUI、迁移命令都不传 _api；它们的测试替换这个模块级入口。
    api = FakeKernel32(handle=11, error_code=0)
    monkeypatch.setattr(config_lock, "_kernel32_api", lambda: api)

    lock = acquire_config_lock(tmp_path / CONFIG_NAME)
    lock.release()

    assert api.created == [lock.name]
    assert api.closed == [11]


def test_without_windows_api_returns_unlocked_placeholder_and_logs_once(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(config_lock, "_kernel32_api", lambda: None)
    monkeypatch.setattr(config_lock, "_non_windows_notice_logged", False)
    path = tmp_path / CONFIG_NAME

    with caplog.at_level(logging.INFO, logger="sim_control.config_lock"):
        first = acquire_config_lock(path)
        second = acquire_config_lock(path)

    notices = [record for record in caplog.records if "只在 Windows 上做多开检查" in record.getMessage()]
    assert len(notices) == 1
    assert notices[0].levelno == logging.INFO
    assert first.held is True and second.held is True
    assert first.path == Path(os.path.realpath(path))
    assert first.name == config_lock_name(path)

    # 占位锁没有句柄可关，release() 只把 held 置 False，与真锁一致。
    first.release()
    first.release()
    second.release()
    assert first.held is False and second.held is False
    assert files_under(tmp_path) == []


# ---------------------------------------------------------------- 真实（Windows）


@windows_only
def test_real_second_acquire_is_refused_until_the_first_lock_is_released(tmp_path):
    folder = tmp_path / "config"
    folder.mkdir()
    path = folder / CONFIG_NAME

    first = acquire_config_lock(path)
    try:
        assert first.held is True
        for spelling in (path, str(path).upper()):
            with pytest.raises(ConfigLockError) as excinfo:
                acquire_config_lock(spelling)
            assert (excinfo.value.reason, excinfo.value.error_code) == ("in_use", ERROR_ALREADY_EXISTS)
        # 锁按文件分：同一目录里的另一份配置不受影响。
        other = acquire_config_lock(folder / "other_config.json")
        other.release()
        assert files_under(tmp_path) == [Path("config")]
    finally:
        first.release()

    # 被拒绝的两次都没有留下句柄：第一把一释放，互斥量就没了，能重新拿到。
    again = acquire_config_lock(path)
    again.release()
    assert files_under(tmp_path) == [Path("config")]


CHILD_HOLDS_LOCK = textwrap.dedent(
    """
    import sys

    from sim_control.config_lock import ConfigLockError, acquire_config_lock

    try:
        lock = acquire_config_lock(sys.argv[1])
    except ConfigLockError as exc:
        print(f"refused {exc.reason} {exc.error_code}", flush=True)
        raise SystemExit(1)
    print("locked", flush=True)
    sys.stdin.readline()
    """
)


@windows_only
@pytest.mark.parametrize("ending", ["exit", "kill"])
def test_real_lock_held_by_child_process_refuses_us_until_the_child_ends(tmp_path, ending):
    # 子进程拿到锁后一直等标准输入；"exit" 关掉输入让它正常退出（不显式释放），"kill" 模拟崩溃。
    # 两种情况都靠操作系统关句柄，本进程之后能拿到。
    folder = tmp_path / "config"
    folder.mkdir()
    path = folder / CONFIG_NAME
    child = subprocess.Popen(
        [sys.executable, "-c", CHILD_HOLDS_LOCK, str(path)],
        cwd=str(PROJECT_ROOT),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    watchdog = threading.Timer(60, child.kill)
    watchdog.start()
    try:
        status = child.stdout.readline().strip()
        assert status == "locked", f"子进程没拿到锁：{status or child.stderr.read()}"

        with pytest.raises(ConfigLockError) as excinfo:
            acquire_config_lock(path)
        assert (excinfo.value.reason, excinfo.value.error_code) == ("in_use", ERROR_ALREADY_EXISTS)
        assert files_under(tmp_path) == [Path("config")]

        if ending == "kill":
            child.kill()
        child.communicate(timeout=30)
    finally:
        watchdog.cancel()
        if child.poll() is None:
            child.kill()
            child.communicate()

    lock = acquire_config_lock(path)
    lock.release()
    assert files_under(tmp_path) == [Path("config")]
