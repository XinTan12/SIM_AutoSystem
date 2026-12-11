"""配置写盘线程 ``ConfigWriter`` 的行为测试（方案第二步第 4 项“配置写盘”）。

覆盖：慢盘时界面线程不阻塞、只写最新的一份（较早的被合并）、写失败不自动重试、``retry``、
暂停/恢复、封口、丢弃排着的快照、停线程，以及默认 ``save_func`` 真写文件和提交时的深拷贝。

写盘替身 ``FakeSave`` 用一个 ``threading.Event`` 当闸门模拟慢盘，按快照标记
（``selected_running_order``）记录写了哪一份，也可以让指定标记的写入失败。
信号从后台线程发出，排队回到界面线程；测试用 ``processEvents`` 等它们送达。
"""

from __future__ import annotations

import logging
import os
import threading
import time
from pathlib import Path

import pytest
from PyQt5 import sip
from PyQt5.QtWidgets import QApplication

from sim_control import config_store, config_writer
from sim_control.config_store import load_app_config
from sim_control.config_writer import ConfigWriter
from sim_control.models import AppConfig


GATE_TIMEOUT_S = 5.0


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def until(app, predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while not predicate():
        app.processEvents()
        if time.monotonic() >= deadline:
            raise AssertionError("Timed out waiting for config writer")
        time.sleep(0.002)
    app.processEvents()


def settle(app, seconds=0.25):
    """让后台线程有时间做（不该做的）事，同时把已发出的信号送达。"""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.005)
    app.processEvents()


def snap(mark: str) -> AppConfig:
    return AppConfig(selected_running_order=mark)


class FakeSave:
    """写盘替身：按快照标记记录写入；闸门关着时卡住（慢盘），可让指定标记失败若干次。"""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.snapshots: list[AppConfig] = []
        self.paths: list[Path] = []
        self.thread_ids: list[int] = []
        self.gate = threading.Event()
        self.gate.set()
        self.fail_marks: dict[str, int] = {}
        self._lock = threading.Lock()

    def __call__(self, snapshot: AppConfig, path: Path) -> Path:
        mark = snapshot.selected_running_order
        with self._lock:
            self.calls.append(mark)
            self.snapshots.append(snapshot)
            self.paths.append(path)
            self.thread_ids.append(threading.get_ident())
        if not self.gate.wait(GATE_TIMEOUT_S):
            raise TimeoutError("测试替身的写盘闸门没有放开")
        with self._lock:
            remaining = self.fail_marks.get(mark, 0)
            if remaining:
                self.fail_marks[mark] = remaining - 1
                raise OSError(28, "No space left on device")
        return path


class Recorder:
    """按到达顺序记录写盘线程的三个信号，以及处理信号时所在的线程。"""

    def __init__(self, writer: ConfigWriter) -> None:
        self.events: list[tuple] = []
        self.thread_ids: list[int] = []
        writer.written.connect(self._on_written)
        writer.failed.connect(self._on_failed)
        writer.stopped.connect(self._on_stopped)

    def _on_written(self, version: int) -> None:
        self.thread_ids.append(threading.get_ident())
        self.events.append(("written", version))

    def _on_failed(self, version: int, reason: str) -> None:
        self.thread_ids.append(threading.get_ident())
        self.events.append(("failed", version, reason))

    def _on_stopped(self) -> None:
        self.thread_ids.append(threading.get_ident())
        self.events.append(("stopped",))

    @property
    def written(self) -> list[int]:
        return [event[1] for event in self.events if event[0] == "written"]

    @property
    def failed(self) -> list[int]:
        return [event[1] for event in self.events if event[0] == "failed"]

    @property
    def stopped_count(self) -> int:
        return sum(1 for event in self.events if event[0] == "stopped")


def outcome(events: list[tuple], version: int) -> str | None:
    """照方案第 4 项给等结果的请求判结局：第一个版本 ≥ w 的 written/failed 决定。"""
    for event in events:
        if event[0] not in ("written", "failed") or event[1] < version:
            continue
        if event[0] == "failed":
            return "failed"
        return "written" if event[1] == version else "merged"
    return None


@pytest.fixture
def make_writer(app, tmp_path):
    writers: list[ConfigWriter] = []
    fakes: list[FakeSave] = []

    def factory(save_func=None, path=None) -> ConfigWriter:
        if isinstance(save_func, FakeSave):
            fakes.append(save_func)
        writer = ConfigWriter(path if path is not None else tmp_path / "sim_control_config.json", save_func=save_func)
        writers.append(writer)
        return writer

    yield factory
    for fake in fakes:
        fake.gate.set()
    for writer in writers:
        writer.stop(2.0)
    app.processEvents()


def test_initial_state(make_writer):
    writer = make_writer(FakeSave())
    assert writer.latest_version == 0
    assert writer.written_version == 0
    assert writer.busy is False
    assert writer.has_pending is False
    assert writer.paused is False
    assert writer.sealed is False
    assert writer.is_stopped is False


def test_target_path_is_kept_as_given_and_realpath_is_never_called(app, make_writer, tmp_path, monkeypatch):
    # 新契约：调用方交来的就是拿锁时固定的路径，写盘线程不再解析链接（免得持 A 的锁写 B），整个生命周期
    # 写的都是这同一个路径。用一调用就抛 AssertionError 的 realpath 替身钉住。
    pinned = tmp_path / "real_dir" / "real.json"

    def realpath_must_not_be_called(path, *args, **kwargs):
        raise AssertionError(f"写盘线程不应再解析链接：os.path.realpath({path!r})")

    monkeypatch.setattr(config_writer.os.path, "realpath", realpath_must_not_be_called)
    fake = FakeSave()
    writer = make_writer(fake, path=pinned)

    assert writer.submit(snap("s1")) == 1
    until(app, lambda: fake.calls == ["s1"])
    assert writer.submit(snap("s2")) == 2
    until(app, lambda: fake.calls == ["s1", "s2"])
    assert fake.paths == [pinned, pinned]


def test_relative_path_is_made_absolute_literally(app, make_writer, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    fake = FakeSave()
    writer = make_writer(fake, path="rel_dir/rel.json")

    assert writer.submit(snap("s1")) == 1
    until(app, lambda: fake.calls == ["s1"])
    assert fake.paths == [Path(os.path.abspath(tmp_path / "rel_dir" / "rel.json"))]


def test_target_turned_into_a_link_fails_without_writing_through_it(app, make_writer, tmp_path, monkeypatch):
    # codex 第 3 轮的场景：窗口运行期间把锁定的配置 A 移到 B，并在 A 处留一个指向 B 的链接。
    # 本机建不了符号链接，用 islink / realpath 替身：islink(A) 为真、realpath(A) 指向 B。
    # 下一次保存必须报“符号链接”的 failed，B 的字节不变，A 处没有新文件，没有残留临时文件。
    real_dir = tmp_path / "real_dir"
    real_dir.mkdir()
    b_path = real_dir / "b.json"
    b_path.write_bytes(b'{"old": true}')
    a_dir = tmp_path / "a_dir"
    a_dir.mkdir()
    a_path = a_dir / "a.json"
    real_islink = os.path.islink
    real_realpath = os.path.realpath

    def fake_islink(path):
        if os.path.normcase(os.fspath(path)) == os.path.normcase(os.fspath(a_path)):
            return True
        return real_islink(path)

    def fake_realpath(path, *args, **kwargs):
        if os.path.normcase(os.fspath(path)) == os.path.normcase(os.fspath(a_path)):
            return os.fspath(b_path)
        return real_realpath(path, *args, **kwargs)

    monkeypatch.setattr(config_store.os.path, "islink", fake_islink)
    monkeypatch.setattr(config_store.os.path, "realpath", fake_realpath)
    writer = make_writer(path=a_path)  # 默认 save_func 就是真的 save_app_config
    recorder = Recorder(writer)

    assert writer.submit(snap("s1")) == 1
    until(app, lambda: recorder.failed == [1])
    settle(app, 0.1)

    failed_event = [event for event in recorder.events if event[0] == "failed"][0]
    assert "符号链接" in failed_event[2]
    assert "不跟随" in failed_event[2]
    assert str(a_path) in failed_event[2]
    assert recorder.written == []
    assert b_path.read_bytes() == b'{"old": true}'
    assert not os.path.lexists(a_path), "链接路径处出现了新文件"
    assert sorted(p.name for p in real_dir.iterdir()) == ["b.json"]
    assert sorted(p.name for p in a_dir.iterdir()) == []
    assert writer.written_version == 0
    assert writer.has_pending is True  # 失败的快照留着等 submit 或 retry


def test_slow_disk_does_not_block_submit_and_only_latest_is_written(app, make_writer, tmp_path):
    fake = FakeSave()
    fake.gate.clear()
    writer = make_writer(fake)
    recorder = Recorder(writer)

    assert writer.submit(snap("s1")) == 1
    until(app, lambda: fake.calls == ["s1"])

    # 写 1 卡在慢盘上：界面线程的提交和属性读取都要立即返回。
    started = time.monotonic()
    versions = [writer.submit(snap(mark)) for mark in ("s2", "s3", "s4")]
    state = (writer.busy, writer.has_pending, writer.latest_version, writer.written_version)
    elapsed = time.monotonic() - started
    assert elapsed < 0.5
    assert versions == [2, 3, 4]
    assert state == (True, True, 4, 0)

    fake.gate.set()
    until(app, lambda: recorder.written == [1, 4])
    settle(app)
    # 2、3 被合并进 4，只再写一次。
    assert fake.calls == ["s1", "s4"]
    assert recorder.written == [1, 4]
    assert recorder.failed == []
    assert writer.written_version == 4
    assert writer.busy is False
    assert writer.has_pending is False
    assert fake.paths == [tmp_path / "sim_control_config.json"] * 2
    # 写盘在后台线程，信号回到界面线程处理。
    main_thread = threading.get_ident()
    assert all(thread_id != main_thread for thread_id in fake.thread_ids)
    assert recorder.thread_ids and all(thread_id == main_thread for thread_id in recorder.thread_ids)


def submit_10_then_11_while_writing_1(app, writer: ConfigWriter, fake: FakeSave) -> None:
    """写 1 卡住期间提交到 11：10 之后又提交了 11，10 还没开始写就被合并。"""
    fake.gate.clear()
    assert writer.submit(snap("s1")) == 1
    until(app, lambda: fake.calls == ["s1"])
    versions = [writer.submit(snap(f"s{index}")) for index in range(2, 12)]
    assert versions == list(range(2, 12))


def test_merged_version_is_settled_by_newer_write(app, make_writer):
    fake = FakeSave()
    writer = make_writer(fake)
    recorder = Recorder(writer)
    submit_10_then_11_while_writing_1(app, writer, fake)

    fake.gate.set()
    until(app, lambda: recorder.written == [1, 11])
    settle(app)
    assert fake.calls == ["s1", "s11"]
    assert writer.written_version == 11
    # 写盘线程不为被合并的 10 单独发信号；调用方按 written(v)、v ≥ w 判定。
    assert recorder.events == [("written", 1), ("written", 11)]
    assert outcome(recorder.events, 10) == "merged"
    assert outcome(recorder.events, 11) == "written"


def test_failed_write_waits_for_retry(app, make_writer):
    fake = FakeSave()
    fake.fail_marks["s11"] = 1
    writer = make_writer(fake)
    recorder = Recorder(writer)
    submit_10_then_11_while_writing_1(app, writer, fake)

    fake.gate.set()
    until(app, lambda: recorder.failed == [11])
    settle(app)
    assert recorder.written == [1]
    version, reason = recorder.events[-1][1:]
    assert version == 11
    assert "配置" in reason and "No space left on device" in reason
    # 写 11 失败：10 和 11 都报失败。
    assert outcome(recorder.events, 10) == "failed"
    assert outcome(recorder.events, 11) == "failed"
    # 不自动重试；快照留着，等 retry。
    assert fake.calls == ["s1", "s11"]
    assert writer.written_version == 1
    assert writer.has_pending is True
    assert writer.busy is False

    writer.retry()
    until(app, lambda: recorder.written == [1, 11])
    settle(app)
    assert fake.calls == ["s1", "s11", "s11"]
    assert writer.written_version == 11
    assert writer.has_pending is False

    # 没有失败留下的快照时，retry 什么都不做。
    writer.retry()
    settle(app)
    assert fake.calls == ["s1", "s11", "s11"]


def test_submit_after_failure_writes_new_snapshot_not_old(app, make_writer):
    fake = FakeSave()
    fake.fail_marks["s1"] = 1
    writer = make_writer(fake)
    recorder = Recorder(writer)

    assert writer.submit(snap("s1")) == 1
    until(app, lambda: recorder.failed == [1])
    settle(app)
    assert fake.calls == ["s1"]

    assert writer.submit(snap("s2")) == 2
    until(app, lambda: recorder.written == [2])
    settle(app)
    assert fake.calls == ["s1", "s2"]
    assert writer.written_version == 2
    assert writer.has_pending is False


def test_snapshot_submitted_during_failing_write_is_still_written(app, make_writer):
    # 失败只扣住失败的那一份；写的过程中新提交的版本还没写过，失败后照常写它，
    # 否则等它结局的请求（例如关窗的最终快照）会一直等不到信号。
    fake = FakeSave()
    fake.gate.clear()
    fake.fail_marks["s1"] = 1
    writer = make_writer(fake)
    recorder = Recorder(writer)

    assert writer.submit(snap("s1")) == 1
    until(app, lambda: fake.calls == ["s1"])
    assert writer.submit(snap("s2")) == 2
    fake.gate.set()

    until(app, lambda: recorder.written == [2])
    settle(app)
    assert [event[:2] for event in recorder.events] == [("failed", 1), ("written", 2)]
    assert fake.calls == ["s1", "s2"]
    assert writer.has_pending is False
    assert outcome(recorder.events, 2) == "written"


def test_pause_defers_writes_and_resume_writes_latest_only(app, make_writer):
    fake = FakeSave()
    writer = make_writer(fake)
    recorder = Recorder(writer)

    writer.pause()
    assert writer.paused is True
    assert [writer.submit(snap(mark)) for mark in ("s1", "s2", "s3")] == [1, 2, 3]
    settle(app)
    assert fake.calls == []
    assert writer.has_pending is True
    assert writer.busy is False

    writer.resume()
    assert writer.paused is False
    until(app, lambda: recorder.written == [3])
    settle(app)
    assert fake.calls == ["s3"]
    assert writer.written_version == 3


def test_pause_lets_in_progress_write_finish(app, make_writer):
    fake = FakeSave()
    fake.gate.clear()
    writer = make_writer(fake)
    recorder = Recorder(writer)

    assert writer.submit(snap("s1")) == 1
    until(app, lambda: fake.calls == ["s1"])
    writer.pause()
    assert writer.submit(snap("s2")) == 2
    fake.gate.set()

    until(app, lambda: recorder.written == [1])
    settle(app)
    assert fake.calls == ["s1"]
    assert writer.has_pending is True

    writer.resume()
    until(app, lambda: recorder.written == [1, 2])
    assert fake.calls == ["s1", "s2"]


def test_seal_ignores_later_submits_but_writes_accepted_ones(app, make_writer, caplog):
    fake = FakeSave()
    fake.gate.clear()
    writer = make_writer(fake)
    recorder = Recorder(writer)

    assert writer.submit(snap("s1")) == 1
    until(app, lambda: fake.calls == ["s1"])
    assert writer.submit(snap("s2")) == 2
    writer.seal()
    assert writer.sealed is True

    with caplog.at_level(logging.INFO, logger="sim_control.config_writer"):
        assert writer.submit(snap("s3")) is None
    assert any(
        record.name == "sim_control.config_writer" and record.levelno == logging.INFO for record in caplog.records
    )
    assert writer.latest_version == 2

    fake.gate.set()
    until(app, lambda: recorder.written == [1, 2])
    settle(app)
    assert fake.calls == ["s1", "s2"]
    assert writer.written_version == 2


def test_retry_still_works_after_seal(app, make_writer):
    fake = FakeSave()
    fake.fail_marks["final"] = 1
    writer = make_writer(fake)
    recorder = Recorder(writer)

    assert writer.submit(snap("final")) == 1
    writer.seal()
    until(app, lambda: recorder.failed == [1])
    settle(app)
    assert fake.calls == ["final"]

    writer.retry()
    until(app, lambda: recorder.written == [1])
    assert fake.calls == ["final", "final"]
    assert writer.written_version == 1


def test_discard_pending_drops_unstarted_snapshot_only(app, make_writer):
    fake = FakeSave()
    fake.gate.clear()
    writer = make_writer(fake)
    recorder = Recorder(writer)

    assert writer.submit(snap("s1")) == 1
    until(app, lambda: fake.calls == ["s1"])
    assert writer.submit(snap("s2")) == 2
    assert writer.discard_pending() is True
    assert writer.has_pending is False
    assert writer.discard_pending() is False
    assert writer.busy is True

    fake.gate.set()
    until(app, lambda: recorder.written == [1])
    settle(app)
    assert fake.calls == ["s1"]
    assert writer.written_version == 1
    assert writer.latest_version == 2
    assert writer.has_pending is False


def test_discarded_failing_write_is_not_kept_for_retry(app, make_writer):
    fake = FakeSave()
    fake.gate.clear()
    fake.fail_marks["s1"] = 1
    writer = make_writer(fake)
    recorder = Recorder(writer)

    assert writer.submit(snap("s1")) == 1
    until(app, lambda: fake.calls == ["s1"])
    assert writer.discard_pending() is False
    fake.gate.set()

    until(app, lambda: recorder.failed == [1])
    settle(app)
    assert writer.has_pending is False
    writer.retry()
    settle(app)
    assert fake.calls == ["s1"]


def test_stop_when_idle_returns_true_and_emits_stopped(app, make_writer):
    fake = FakeSave()
    writer = make_writer(fake)
    recorder = Recorder(writer)

    assert writer.stop(1.0) is True
    assert writer.is_stopped is True
    until(app, lambda: recorder.stopped_count == 1)
    # 线程退出后不再收快照；stop 可以反复调用。
    assert writer.submit(snap("late")) is None
    assert writer.stop(0) is True
    settle(app)
    assert fake.calls == []
    assert recorder.stopped_count == 1


def test_stop_during_write_finishes_it_and_skips_pending(app, make_writer):
    fake = FakeSave()
    fake.gate.clear()
    writer = make_writer(fake)
    recorder = Recorder(writer)

    assert writer.submit(snap("s1")) == 1
    until(app, lambda: fake.calls == ["s1"])
    assert writer.submit(snap("s2")) == 2
    assert writer.stop(0) is False
    assert writer.is_stopped is False

    fake.gate.set()
    until(app, lambda: recorder.stopped_count == 1)
    settle(app)
    assert writer.is_stopped is True
    assert recorder.events == [("written", 1), ("stopped",)]
    assert fake.calls == ["s1"]
    assert writer.has_pending is True
    assert writer.stop(0) is True


def test_thread_exits_quietly_after_qt_object_deleted(make_writer, monkeypatch):
    # 父窗口先析构时，后台线程发信号会碰到已销毁的 Qt 对象：照常退出，不把异常抛到线程外。
    errors: list[BaseException] = []
    monkeypatch.setattr(threading, "excepthook", lambda args: errors.append(args.exc_value))
    fake = FakeSave()
    writer = make_writer(fake)
    sip.delete(writer)

    assert writer.stop(1.0) is True
    # stop 在写盘循环结束时就返回；等线程真正跑完（发完 stopped）再看有没有异常漏出来。
    writer._thread.join(2.0)
    assert not writer._thread.is_alive()
    assert errors == []


def test_default_save_func_writes_loadable_config(app, make_writer, tmp_path):
    path = tmp_path / "nested" / "sim_control_config.json"
    writer = make_writer(path=path)
    recorder = Recorder(writer)
    config = AppConfig(selected_running_order="RO-writer-test", selected_laser_nm=561)
    config.camera.exposure_us = 23_456

    assert writer.submit(config) == 1
    until(app, lambda: recorder.events != [])
    assert recorder.events == [("written", 1)]
    loaded = load_app_config(path)
    assert loaded.selected_running_order == "RO-writer-test"
    assert loaded.selected_laser_nm == 561
    assert loaded.camera.exposure_us == 23_456
    # save_app_config 改的是写盘线程自己的副本，调用方的对象不动。
    assert config.config_path == ""


def test_submit_stores_deep_copy(app, make_writer, tmp_path):
    path = tmp_path / "sim_control_config.json"
    writer = make_writer(path=path)
    recorder = Recorder(writer)
    config = AppConfig(selected_running_order="before")
    config.camera.exposure_us = 11_111
    original_patterns = list(config.pattern_files)

    writer.pause()
    assert writer.submit(config) == 1
    config.selected_running_order = "after"
    config.camera.exposure_us = 22_222
    config.pattern_files[0] = "changed.png"
    writer.resume()

    until(app, lambda: recorder.events != [])
    assert recorder.events == [("written", 1)]
    loaded = load_app_config(path)
    assert loaded.selected_running_order == "before"
    assert loaded.camera.exposure_us == 11_111
    assert loaded.pattern_files == original_patterns
