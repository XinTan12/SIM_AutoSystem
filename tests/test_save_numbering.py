"""存图编号与 SIM9 原图独占发布的测试。

- ``sim_control/save_numbering.py``：按保存文件夹里的实际文件找最大编号、算扫描后的“下一个号”；
- ``sim_control/pipeline.py`` 的 ``RawStackSaveWorker``：SIM9 原图先写同目录临时文件，再独占地改名成
  目标名，撞名依次改存 ``_2``、``_3``……，不覆盖已有文件；Windows 上碰上临时占用时在写图线程里
  退避重试，最终没发布成功时保留已写完整的临时文件。
"""

from __future__ import annotations

import errno
import os
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
import tifffile
from PyQt5.QtCore import Qt

from sim_control import pipeline
from sim_control.models import AcquisitionBatch
from sim_control.pipeline import RawStackSaveWorker
from sim_control.save_numbering import (
    NUMBERED_OUTPUT_PATTERN,
    ScanResult,
    leading_number,
    next_number_after_scan,
    scan_folder_max_number,
)


def _touch(path: Path, data: bytes = b"x") -> Path:
    path.write_bytes(data)
    return path


# ---------------------------------------------------------------- 文件名识别


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("37_561_2D-SIM_0.94_10ms_2048_100X-NA1.49-Oil.tif", 37),
        ("37_x.TIF", 37),
        ("37_x.Tif", 37),
        ("0037_x.tif", 37),
        ("5_488_WF_10ms_2048_100X-NA1.49-Oil.tif", 5),
        ("12_488_2D-SIM_0.94_zstack(200nm)_10ms_2048_100X.partial-z3of10.tif", 12),
        ("abc_1.tif", None),
        ("37.tif", None),
        ("37_x.tiff", None),
        ("37_x.tif.tmp", None),
        ("37_x.sml.csv", None),
        (".sim-raw-abc.tmp", None),
        ("x37_a.tif", None),
        ("_37_a.tif", None),
        ("３７_x.tif", None),  # 全角数字不算
    ],
)
def test_leading_number_recognizes_numbered_tif_names(name, expected):
    assert leading_number(name) == expected
    # 不管用 match、search 还是 fullmatch，结论都一样（模式自带首尾锚定）。
    for method in (NUMBERED_OUTPUT_PATTERN.match, NUMBERED_OUTPUT_PATTERN.search, NUMBERED_OUTPUT_PATTERN.fullmatch):
        assert (method(name) is not None) == (expected is not None)


# ---------------------------------------------------------------- 扫描文件夹


def test_scan_returns_largest_number_of_numbered_tif_files_in_this_level_only(tmp_path):
    for name in (
        "3_488_WF_10ms_2048_100X-NA1.49-Oil.tif",
        "37_561_2D-SIM_0.94_10ms_2048_100X-NA1.49-Oil.tif",
        "12_x.TIF",
        "abc_1.tif",
        "37.tif",
        "99_x.tiff",
        "88_x.sml.csv",
        ".sim-raw-x.tmp",
    ):
        _touch(tmp_path / name)
    (tmp_path / "40_x").mkdir()  # 目录不算
    (tmp_path / "41_x.tif").mkdir()  # 名字像也不算，只认文件
    nested = tmp_path / "20261210"
    nested.mkdir()
    _touch(nested / "500_x.tif")  # 只看这一层

    assert scan_folder_max_number(tmp_path) == ScanResult("ok", 37)
    assert scan_folder_max_number(str(tmp_path)) == ScanResult("ok", 37)


def test_preserved_partial_z_stack_does_not_advance_scan(tmp_path):
    (tmp_path / "5_SIM9.tif").touch()
    (tmp_path / "6_SIM9.partial-z2of4.tif").touch()
    assert scan_folder_max_number(tmp_path).max_number == 5


def test_scan_empty_folder_is_ok_without_number(tmp_path):
    assert scan_folder_max_number(tmp_path) == ScanResult("ok", None)


def test_scan_folder_without_numbered_files_is_ok_without_number(tmp_path):
    _touch(tmp_path / "notes.txt")
    _touch(tmp_path / "abc_1.tif")
    (tmp_path / "40_x").mkdir()

    assert scan_folder_max_number(tmp_path) == ScanResult("ok", None)


def test_scan_missing_folder_with_listable_parent_is_ok_without_number(tmp_path):
    _touch(tmp_path / "50_x.tif")  # 上级目录里的编号不算

    assert scan_folder_max_number(tmp_path / "new") == ScanResult("ok", None)
    assert scan_folder_max_number(tmp_path / "new" / "deeper") == ScanResult("ok", None)


def test_scan_path_that_is_a_file_is_unreadable(tmp_path):
    result = scan_folder_max_number(_touch(tmp_path / "7_x.tif"))

    assert result.status == "unreadable"
    assert result.max_number is None
    assert result.reason.strip()


def test_scan_missing_folder_under_a_file_is_unreadable(tmp_path):
    result = scan_folder_max_number(_touch(tmp_path / "blocker") / "sub")

    assert result.status == "unreadable"
    assert result.max_number is None
    assert result.reason.strip()


def test_scan_empty_path_is_unreadable_instead_of_listing_the_working_directory():
    result = scan_folder_max_number("")

    assert result.status == "unreadable"
    assert result.max_number is None
    assert result.reason.strip()


@pytest.mark.parametrize(
    "error",
    [PermissionError(13, "拒绝访问。"), PermissionError()],
    ids=["with-message", "bare"],
)
def test_scan_permission_error_is_unreadable_with_reason(tmp_path, monkeypatch, error):
    _touch(tmp_path / "37_x.tif")
    real_scandir = os.scandir

    def deny_folder(path="."):
        if Path(path) == tmp_path:
            raise error
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", deny_folder)
    result = scan_folder_max_number(tmp_path)

    assert result.status == "unreadable"
    assert result.max_number is None
    assert result.reason.strip()


def test_scan_error_while_listing_is_unreadable(tmp_path, monkeypatch):
    _touch(tmp_path / "37_x.tif")
    real_scandir = os.scandir
    with real_scandir(tmp_path) as listing:
        entries = list(listing)

    class _ListingThatDrops:
        """先给出已有条目，再像网络断开那样在列目录中途抛错。"""

        def __enter__(self):
            return self

        def __exit__(self, *exc_info):
            return False

        def __iter__(self):
            yield from entries
            raise OSError(64, "指定的网络名不再可用。")

    def dropping_scandir(path="."):
        if Path(path) == tmp_path:
            return _ListingThatDrops()
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", dropping_scandir)
    result = scan_folder_max_number(tmp_path)

    assert result.status == "unreadable"
    assert result.max_number is None
    assert result.reason.strip()


def test_scan_missing_folder_with_unlistable_parent_is_unreadable(tmp_path, monkeypatch):
    real_scandir = os.scandir

    def deny_parent(path="."):
        if Path(path) == tmp_path:
            raise PermissionError(13, "拒绝访问。")
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", deny_parent)
    result = scan_folder_max_number(tmp_path / "new")

    assert result.status == "unreadable"
    assert result.max_number is None
    assert result.reason.strip()


def test_scan_folder_whose_ancestors_are_all_missing_is_unreadable(tmp_path, monkeypatch):
    """盘符或网络共享不在：一路往上都不存在，查到根为止，标成读不了。"""
    listed = []

    def nothing_exists(path="."):
        listed.append(Path(path))
        raise FileNotFoundError(2, "系统找不到指定的路径。")

    monkeypatch.setattr(os, "scandir", nothing_exists)
    folder = tmp_path / "a" / "b"
    result = scan_folder_max_number(folder)

    assert result.status == "unreadable"
    assert result.max_number is None
    assert result.reason.strip()
    assert listed[0] == folder
    assert listed[-1] == Path(folder.anchor)


# ---------------------------------------------------------------- 扫描后的下一个号


@pytest.mark.parametrize(
    ("current_next", "max_in_files", "reserved_max", "expected"),
    [
        (5, None, None, 5),
        (5, 9, None, 10),
        (5, None, 12, 13),
        (5, 9, 12, 13),
        (5, 12, 9, 13),
        (20, 9, 12, 20),
        (5, 3, 4, 5),  # 只往后调，不往回调
        (5, 4, None, 5),
        (1, 0, None, 1),
    ],
)
def test_next_number_after_scan(current_next, max_in_files, reserved_max, expected):
    assert next_number_after_scan(current_next, max_in_files, reserved_max) == expected


# ---------------------------------------------------------------- SIM9 原图独占发布

_STACK_SHAPE = (9, 4, 5)


def _raw_batch(task_id: str, fill: int) -> AcquisitionBatch:
    return AcquisitionBatch(
        task_id=task_id,
        stack=np.full(_STACK_SHAPE, fill, dtype=np.uint16),
        timestamps=[float(index) for index in range(9)],
        laser_wavelength_nm=488,
        exposure_us=10_000,
        pattern_files=["488_1.75_2d_10ms"] * 9,
        metadata={"running_order_name": "488_1.75_2d_10ms"},
    )


def _observed_raw_writer(output_dir: Path):
    worker = RawStackSaveWorker(output_dir=output_dir)
    saved, failed = [], []
    # 直连：测试里有从普通线程直接调槽的情况，回调要在发信号的线程里立刻执行。
    worker.signal_stack_saved.connect(lambda *args: saved.append(args), Qt.DirectConnection)
    worker.signal_stack_save_failed.connect(lambda *args: failed.append(args), Qt.DirectConnection)
    return worker, saved, failed


def _assert_stack(path: Path, fill: int) -> None:
    np.testing.assert_array_equal(tifffile.imread(path), np.full(_STACK_SHAPE, fill, dtype=np.uint16))


def _names(folder: Path) -> list[str]:
    return sorted(child.name for child in folder.iterdir())


@pytest.fixture
def fixed_save_time(monkeypatch):
    """把 ``slot_save`` 用的保存时刻钉在同一秒，文件名就是确定的。"""
    when = pipeline.datetime(2026, 12, 10, 9, 30, 5)
    monkeypatch.setattr(pipeline, "datetime", SimpleNamespace(now=lambda: when))
    return when


@pytest.fixture(params=["rename", "link"])
def publish_mode(request, monkeypatch):
    """两种独占发布都测：Windows 用 rename，POSIX 用 os.link（Windows 的 NTFS 也支持硬链接）。"""
    if request.param == "rename" and os.name != "nt":
        pytest.skip("只有 Windows 的 rename 遇到已有目标会失败；POSIX 用 os.link")
    monkeypatch.setattr(pipeline, "_PUBLISH_BY_RENAME", request.param == "rename")
    return request.param


@pytest.mark.usefixtures("publish_mode")
def test_save_to_path_publishes_as_suffix_2_when_target_exists(tmp_path):
    worker, saved, failed = _observed_raw_writer(tmp_path / "auto")
    target = tmp_path / "chosen" / "37_488_2D-SIM_0.94_10ms_5x4_100X-NA1.49-Oil.tif"
    target.parent.mkdir()
    _touch(target, b"existing measurement")

    worker.slot_save_to_path(_raw_batch("task-1", 7), str(target))

    published = target.with_name("37_488_2D-SIM_0.94_10ms_5x4_100X-NA1.49-Oil_2.tif")
    assert failed == []
    assert saved == [("task-1", str(published))]
    assert target.read_bytes() == b"existing measurement"
    _assert_stack(published, 7)
    assert _names(target.parent) == sorted([target.name, published.name])


@pytest.mark.usefixtures("publish_mode")
def test_save_to_path_skips_every_taken_suffix(tmp_path):
    worker, saved, failed = _observed_raw_writer(tmp_path / "auto")
    target = tmp_path / "chosen" / "37_x.tif"
    target.parent.mkdir()
    _touch(target, b"first")
    _touch(target.with_name("37_x_2.tif"), b"second")

    worker.slot_save_to_path(_raw_batch("task-1", 3), str(target))

    published = target.with_name("37_x_3.tif")
    assert failed == []
    assert saved == [("task-1", str(published))]
    assert target.read_bytes() == b"first"
    assert target.with_name("37_x_2.tif").read_bytes() == b"second"
    _assert_stack(published, 3)
    assert _names(target.parent) == ["37_x.tif", "37_x_2.tif", "37_x_3.tif"]


@pytest.mark.usefixtures("publish_mode")
def test_save_to_path_keeps_a_file_that_appears_while_the_stack_is_written(tmp_path, monkeypatch):
    """别人在写临时文件期间占了目标名（先查再写挡不住）：原图改存 _2，别人的文件不变。"""
    worker, saved, failed = _observed_raw_writer(tmp_path / "auto")
    target = tmp_path / "chosen" / "37_x.tif"
    original_write = tifffile.imwrite

    def write_with_competing_destination(*args, **kwargs):
        original_write(*args, **kwargs)
        _touch(target, b"competing measurement")

    monkeypatch.setattr(tifffile, "imwrite", write_with_competing_destination)
    worker.slot_save_to_path(_raw_batch("task-1", 4), str(target))
    monkeypatch.setattr(tifffile, "imwrite", original_write)

    published = target.with_name("37_x_2.tif")
    assert failed == []
    assert saved == [("task-1", str(published))]
    assert target.read_bytes() == b"competing measurement"
    _assert_stack(published, 4)
    assert _names(target.parent) == ["37_x.tif", "37_x_2.tif"]


@pytest.mark.usefixtures("publish_mode")
def test_save_publishes_as_suffix_2_when_auto_named_target_exists(tmp_path, fixed_save_time):
    output_dir = tmp_path / "sim_9frames"
    date_dir = output_dir / "20261210"
    date_dir.mkdir(parents=True)
    target = _touch(date_dir / "488_1.75_10ms_5x4_20261210093005.tif", b"existing measurement")
    worker, saved, failed = _observed_raw_writer(output_dir)

    worker.slot_save(_raw_batch("auto", 6))

    published = date_dir / "488_1.75_10ms_5x4_20261210093005_2.tif"
    assert failed == []
    assert saved == [("auto", str(published))]
    assert target.read_bytes() == b"existing measurement"
    _assert_stack(published, 6)
    assert _names(date_dir) == sorted([target.name, published.name])


@pytest.mark.usefixtures("publish_mode")
def test_save_keeps_a_file_that_appears_while_the_stack_is_written(tmp_path, monkeypatch, fixed_save_time):
    output_dir = tmp_path / "sim_9frames"
    target = output_dir / "20261210" / "488_1.75_10ms_5x4_20261210093005.tif"
    worker, saved, failed = _observed_raw_writer(output_dir)
    original_write = tifffile.imwrite

    def write_with_competing_destination(*args, **kwargs):
        original_write(*args, **kwargs)
        _touch(target, b"competing measurement")

    monkeypatch.setattr(tifffile, "imwrite", write_with_competing_destination)
    worker.slot_save(_raw_batch("auto", 8))
    monkeypatch.setattr(tifffile, "imwrite", original_write)

    published = target.with_name("488_1.75_10ms_5x4_20261210093005_2.tif")
    assert failed == []
    assert saved == [("auto", str(published))]
    assert target.read_bytes() == b"competing measurement"
    _assert_stack(published, 8)
    assert _names(target.parent) == sorted([target.name, published.name])


@pytest.mark.usefixtures("publish_mode")
def test_two_writers_racing_for_one_name_both_keep_their_stacks(tmp_path, monkeypatch):
    """两个写入者在两个线程里同时提交同名 SIM9：两份都完整保留、名字不同、各自报出实际路径。"""
    target = tmp_path / "shared" / "37_488_2D-SIM_0.94_10ms_5x4_100X-NA1.49-Oil.tif"
    barrier = threading.Barrier(2, timeout=10)
    original_write = tifffile.imwrite

    def write_then_wait_for_the_other(*args, **kwargs):
        original_write(*args, **kwargs)
        barrier.wait()  # 两边都写完以后才一起去占同一个名字

    monkeypatch.setattr(tifffile, "imwrite", write_then_wait_for_the_other)
    writers = [_observed_raw_writer(tmp_path / "auto") for _ in range(2)]
    jobs = [("task-a", 1), ("task-b", 2)]
    errors = []

    def run(worker, task_id, fill):
        try:
            worker.slot_save_to_path(_raw_batch(task_id, fill), str(target))
        except BaseException as exc:  # pragma: no cover - 只在实现出错时走到
            errors.append(exc)

    threads = [
        threading.Thread(target=run, args=(writer[0], task_id, fill))
        for writer, (task_id, fill) in zip(writers, jobs)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    monkeypatch.setattr(tifffile, "imwrite", original_write)

    assert not any(thread.is_alive() for thread in threads)
    assert errors == []
    reported = {}
    for _worker, saved, failed in writers:
        assert failed == []
        assert len(saved) == 1
        task_id, path = saved[0]
        reported[task_id] = Path(path)
    assert set(reported) == {"task-a", "task-b"}
    assert {path.name for path in reported.values()} == {
        target.name,
        "37_488_2D-SIM_0.94_10ms_5x4_100X-NA1.49-Oil_2.tif",
    }
    _assert_stack(reported["task-a"], 1)
    _assert_stack(reported["task-b"], 2)
    assert _names(target.parent) == sorted(path.name for path in reported.values())


@pytest.mark.usefixtures("publish_mode")
@pytest.mark.parametrize("entry", ["save_to_path", "save"])
def test_write_failure_leaves_no_staging_file_and_reports_failure(tmp_path, monkeypatch, fixed_save_time, entry):
    """``imwrite`` 本身出错时临时文件里的数据不完整，删掉它。"""
    output_dir = tmp_path / "sim_9frames"
    target = tmp_path / "chosen" / "37_x.tif"
    folder = target.parent if entry == "save_to_path" else output_dir / "20261210"
    worker, saved, failed = _observed_raw_writer(output_dir)
    visible_at_failure = []
    worker.signal_stack_save_failed.connect(
        lambda *_: visible_at_failure.extend(folder.iterdir()), Qt.DirectConnection,
    )
    original_write = tifffile.imwrite

    def write_then_fail(*args, **kwargs):
        original_write(*args, **kwargs)
        raise OSError("simulated write failure")

    monkeypatch.setattr(tifffile, "imwrite", write_then_fail)
    if entry == "save_to_path":
        worker.slot_save_to_path(_raw_batch("task-1", 5), str(target))
    else:
        worker.slot_save(_raw_batch("task-1", 5))

    assert saved == []
    assert failed == [("task-1", "simulated write failure")]
    assert visible_at_failure == []  # 发失败信号之前临时文件已删掉
    assert list(folder.iterdir()) == []


# ---------------------------------------------------------------- Windows 上的临时占用


def _lock_error(source, destination, winerror: int) -> PermissionError:
    """构造 Windows 上改名或建链接碰上文件被短暂占用时那种异常：带 winerror 和两个文件名。"""
    error = PermissionError(errno.EACCES, "拒绝访问。", os.fspath(source), winerror, os.fspath(destination))
    # 非 Windows 平台的构造函数不设 winerror，补上后各平台的测试含义一致
    error.winerror = winerror
    return error


def _patch_publish_step(monkeypatch, publish_mode: str, step) -> None:
    """把独占发布那一步（rename 或 os.link）换成 ``step(source, destination, do_real)``。

    ``do_real()`` 执行真正的 rename 或 os.link；只对 ``.sim-raw-`` 临时文件动手脚，别的调用照常执行。
    """
    if publish_mode == "rename":
        real_rename = Path.rename

        def fake_rename(self, destination):
            do_real = lambda: real_rename(self, destination)  # noqa: E731
            return step(self, destination, do_real) if self.name.startswith(".sim-raw-") else do_real()

        monkeypatch.setattr(Path, "rename", fake_rename)
    else:
        real_link = os.link

        def fake_link(source, destination, *args, **kwargs):
            do_real = lambda: real_link(source, destination, *args, **kwargs)  # noqa: E731
            return step(source, destination, do_real) if Path(source).name.startswith(".sim-raw-") else do_real()

        monkeypatch.setattr(os, "link", fake_link)


@pytest.fixture
def recorded_sleeps(monkeypatch):
    """记下重试时每次要等的时长，不真等。"""
    sleeps = []
    monkeypatch.setattr(pipeline, "time", SimpleNamespace(sleep=sleeps.append))
    return sleeps


@pytest.mark.parametrize("winerror", [5, 32])
def test_transient_lock_is_retried_on_the_same_name_and_stack_is_published(
    tmp_path, monkeypatch, publish_mode, recorded_sleeps, winerror,
):
    injected = []
    pending = 2  # 先注入两次占用

    def briefly_locked(source, destination, do_real):
        nonlocal pending
        if pending:
            pending -= 1
            injected.append(Path(destination).name)
            raise _lock_error(source, destination, winerror)
        # 真的碰上占用时照常抛出、由被测代码接着重试；只数注入的次数，真实占用多出来的尝试不影响断言。
        return do_real()

    _patch_publish_step(monkeypatch, publish_mode, briefly_locked)
    worker, saved, failed = _observed_raw_writer(tmp_path / "auto")
    target = tmp_path / "chosen" / "37_x.tif"

    worker.slot_save_to_path(_raw_batch("task-1", 4), str(target))

    assert failed == []
    assert saved == [("task-1", str(target))]  # 重试的是同一个名字，没有改存 _2
    assert injected == ["37_x.tif", "37_x.tif"]
    assert recorded_sleeps[:2] == list(pipeline._RAW_STACK_PUBLISH_RETRY_DELAYS_S[:2])
    _assert_stack(target, 4)
    assert _names(target.parent) == ["37_x.tif"]


def test_taken_names_do_not_use_up_lock_retries(tmp_path, monkeypatch, publish_mode, recorded_sleeps):
    """撞名换下一个序号、不算重试次数：前两个名字被占用后，第三个名字仍有完整的重试次数。"""
    delays = pipeline._RAW_STACK_PUBLISH_RETRY_DELAYS_S
    worker, saved, failed = _observed_raw_writer(tmp_path / "auto")
    target = tmp_path / "chosen" / "37_x.tif"
    target.parent.mkdir()
    _touch(target, b"first")
    _touch(target.with_name("37_x_2.tif"), b"second")
    injected = []
    pending = len(delays)  # 第三个名字上注入的占用正好用完全部重试次数

    def locked_on_third_name(source, destination, do_real):
        nonlocal pending
        if Path(destination).name == "37_x_3.tif" and pending:
            pending -= 1
            injected.append(Path(destination).name)
            raise _lock_error(source, destination, 32)
        return do_real()

    _patch_publish_step(monkeypatch, publish_mode, locked_on_third_name)
    worker.slot_save_to_path(_raw_batch("task-1", 3), str(target))

    published = target.with_name("37_x_3.tif")
    assert failed == []
    assert saved == [("task-1", str(published))]
    assert injected == ["37_x_3.tif"] * len(delays)
    assert recorded_sleeps[: len(delays)] == list(delays)
    _assert_stack(published, 3)
    assert target.read_bytes() == b"first"
    assert _names(target.parent) == ["37_x.tif", "37_x_2.tif", "37_x_3.tif"]


def _staging_files(folder: Path) -> list[Path]:
    return sorted(child for child in folder.iterdir() if child.name.startswith(".sim-raw-"))


def _assert_kept_staging_named_in(message: str, folder: Path, fill: int) -> Path:
    """失败后临时文件保留着、是完整的原图，失败原因里有它的完整路径和找回提示，而且只有一行。"""
    staging = _staging_files(folder)
    assert len(staging) == 1 and staging[0].suffix == ".tmp"
    _assert_stack(staging[0], fill)
    assert str(staging[0]) in message
    assert "原图已完整写入这个临时文件，可手动改名找回" in message
    assert "\n" not in message  # 界面弹窗只显示原因的第一行
    return staging[0]


@pytest.mark.parametrize(
    ("winerror", "cause"),
    [(32, "另一个程序还开着这个文件"), (5, "也可能是文件只读或文件夹不可写")],
    ids=["winerror-32", "winerror-5"],
)
def test_persistent_lock_keeps_the_complete_staging_file_and_names_it(
    tmp_path, monkeypatch, publish_mode, recorded_sleeps, winerror, cause,
):
    delays = pipeline._RAW_STACK_PUBLISH_RETRY_DELAYS_S
    attempts = []

    def always_locked(source, destination, do_real):
        attempts.append(Path(destination).name)
        raise _lock_error(source, destination, winerror)

    _patch_publish_step(monkeypatch, publish_mode, always_locked)
    worker, saved, failed = _observed_raw_writer(tmp_path / "auto")
    target = tmp_path / "chosen" / "37_x.tif"

    worker.slot_save_to_path(_raw_batch("task-1", 6), str(target))

    assert saved == []
    assert len(failed) == 1 and failed[0][0] == "task-1"
    message = failed[0][1]
    assert attempts == ["37_x.tif"] * (len(delays) + 1)
    assert recorded_sleeps == list(delays)
    _assert_kept_staging_named_in(message, target.parent, 6)
    assert f"已重试 {len(delays)} 次" in message
    assert f"等了约 {sum(delays):.1f} s" in message
    assert cause in message
    assert not target.exists()


@pytest.mark.parametrize(
    "make_error",
    [
        lambda source, destination: PermissionError(errno.EACCES, "权限不足"),  # 没有 winerror（非 Windows 平台）
        lambda source, destination: _lock_error(source, destination, 1314),  # 不是临时占用的 Windows 错误
        lambda source, destination: OSError(errno.EPERM, "文件系统不支持硬链接"),
    ],
    ids=["permission-without-winerror", "other-winerror", "no-hard-links"],
)
def test_other_publish_error_fails_at_once_and_keeps_the_staging_file(
    tmp_path, monkeypatch, publish_mode, recorded_sleeps, make_error,
):
    attempts = []

    def refuse(source, destination, do_real):
        attempts.append(Path(destination).name)
        raise make_error(source, destination)

    _patch_publish_step(monkeypatch, publish_mode, refuse)
    worker, saved, failed = _observed_raw_writer(tmp_path / "auto")
    target = tmp_path / "chosen" / "37_x.tif"

    worker.slot_save_to_path(_raw_batch("task-1", 5), str(target))

    assert saved == []
    assert len(failed) == 1 and failed[0][0] == "task-1"
    message = failed[0][1]
    assert attempts == ["37_x.tif"]  # 不重试，也不再试下一个名字
    assert recorded_sleeps == []
    _assert_kept_staging_named_in(message, target.parent, 5)
    assert "已重试" not in message


@pytest.mark.usefixtures("publish_mode")
def test_publish_gives_up_after_the_suffix_limit_and_keeps_the_staging_file(tmp_path, monkeypatch):
    monkeypatch.setattr(pipeline, "_RAW_STACK_PUBLISH_MAX_SUFFIX", 3)
    worker, saved, failed = _observed_raw_writer(tmp_path / "auto")
    target = tmp_path / "chosen" / "37_x.tif"
    target.parent.mkdir()
    taken = [target, target.with_name("37_x_2.tif"), target.with_name("37_x_3.tif")]
    for path in taken:
        _touch(path, b"taken")

    worker.slot_save_to_path(_raw_batch("task-1", 9), str(target))

    assert saved == []
    assert len(failed) == 1 and failed[0][0] == "task-1"
    staging = _assert_kept_staging_named_in(failed[0][1], target.parent, 9)
    assert _names(target.parent) == sorted([*(path.name for path in taken), staging.name])
    assert all(path.read_bytes() == b"taken" for path in taken)


def test_publish_retries_and_waits_only_on_the_writer_thread(tmp_path, monkeypatch, publish_mode):
    """改名或建链接、碰上占用后的等待，都只发生在写图线程里，不占界面线程。"""
    from PyQt5 import QtWidgets
    from PyQt5.QtCore import QObject, QThread, pyqtSignal

    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    publish_threads, sleep_threads = [], []
    monkeypatch.setattr(pipeline, "time", SimpleNamespace(sleep=lambda _delay: sleep_threads.append(threading.get_ident())))
    pending = 2

    def briefly_locked(source, destination, do_real):
        nonlocal pending
        publish_threads.append(threading.get_ident())
        if pending:
            pending -= 1
            raise _lock_error(source, destination, 32)
        return do_real()

    _patch_publish_step(monkeypatch, publish_mode, briefly_locked)

    class _Requester(QObject):
        request = pyqtSignal(object, str)

    worker, saved, failed = _observed_raw_writer(tmp_path / "auto")
    writer_thread = QThread()
    writer_idents = []
    writer_thread.started.connect(lambda: writer_idents.append(threading.get_ident()), Qt.DirectConnection)
    worker.moveToThread(writer_thread)
    requester = _Requester()
    requester.request.connect(worker.slot_save_to_path)  # 跨线程：排队到写图线程执行，和主界面一样
    target = tmp_path / "chosen" / "37_x.tif"
    writer_thread.start()
    try:
        requester.request.emit(_raw_batch("task-1", 2), str(target))
        deadline = time.monotonic() + 10
        while not (saved or failed) and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(0.005)
    finally:
        worker.deleteLater()  # 在写图线程里删
        writer_thread.quit()
        assert writer_thread.wait(5000)

    assert failed == []
    assert saved == [("task-1", str(target))]
    assert len(writer_idents) == 1
    assert writer_idents[0] != threading.get_ident()
    assert len(publish_threads) >= 3 and set(publish_threads) == set(writer_idents)
    assert len(sleep_threads) >= 2 and set(sleep_threads) == set(writer_idents)
    _assert_stack(target, 2)
