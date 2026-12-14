"""Exercise the real IPC and process lifecycle with a NI-DAQmx stand-in."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import textwrap
import threading
import time
from queue import SimpleQueue
from uuid import uuid4

import pytest

from sim_control import ni_static_port
from sim_control.errors import HardwareError
from sim_control.ni_static_port import NIDriverBusy, NIStaticPort, ni_driver_access


_FAKE_DRIVER = textwrap.dedent("""
    import json
    from pathlib import Path
    import sys
    import time
    from types import ModuleType, SimpleNamespace
    from sim_control import ni_static_port

    ni_static_port._NI_DRIVER_MUTEX, filename, hang = sys.argv[1:]
    logfile = Path(filename)

    def record(*fields):
        with logfile.open('a', encoding='utf-8') as stream:
            print(json.dumps(fields), file=stream)
        if fields[0] == hang:
            time.sleep(600)

    class Task:
        def __init__(self):
            record('create')
            self.do_channels = SimpleNamespace(add_do_chan=self.configure)

        def configure(self, port, *, line_grouping):
            record('configure', port, line_grouping)

        def write(self, mask, *, auto_start, timeout):
            record('high' if mask else 'low', mask, auto_start, timeout)
            return 1

        def close(self):
            record('close')

    driver = ModuleType('nidaqmx')
    driver.Task = Task
    sys.modules['nidaqmx'] = driver
    sys.modules['nidaqmx.constants'] = SimpleNamespace(LineGrouping=SimpleNamespace(CHAN_FOR_ALL_LINES=1))
    ni_static_port._serve(sys.stdin.buffer, sys.stdout.buffer)
""")


@pytest.fixture
def driver(tmp_path, monkeypatch):
    # A test process can never use the same mutex as a running SIM GUI.
    mutex = f"Global\\SIM_AutoSystem_TEST_NI_DAQmx_{uuid4().hex}"
    monkeypatch.setattr(ni_static_port, "_NI_DRIVER_MUTEX", mutex)
    history = tmp_path / "driver.jsonl"
    ports = []

    def make_port(hang=""):
        port = NIStaticPort(_command=(sys.executable, "-u", "-c", _FAKE_DRIVER, mutex, str(history), hang))
        ports.append(port)
        return port

    def calls():
        if not history.is_file():
            return []
        return [json.loads(line) for line in history.read_text(encoding="utf-8").splitlines(keepends=True)
                if line.endswith("\n")]

    yield make_port, calls

    for port in ports:
        if port._session is not None:
            port._retire()


def test_reuses_one_task_for_fifty_transitions_and_releases_it(driver):
    make_port, calls = driver
    port = make_port()
    assert port.device_name is None
    assert port.open("Dev1")
    assert port.device_name == "Dev1"
    for index in range(50):
        assert port.open("Dev1")
        assert port.write(0)
        assert port.write(1 << (9 + index % 4), before_write=lambda: True)
    assert port.write(0)
    port.close()
    port.close()
    operations = calls()
    assert operations[:2] == [["create"], ["configure", "Dev1/port0", 1]]
    assert [entry[0] for entry in operations[2:]] == ["low", "high"] * 50 + ["low", "close"]
    assert all(entry[-2:] == [True, 2.0] for entry in operations[2:-1])
    assert port.device_name is None


def test_empty_task_probe_does_not_configure_or_write_outputs(driver, monkeypatch):
    make_port, calls = driver
    port = make_port()
    monkeypatch.setattr(ni_static_port, "NIStaticPort", lambda: port)
    ni_static_port._probe_empty_task()
    assert calls() == [["create"], ["close"]]
    assert port._session is None


@pytest.mark.parametrize(("hang", "stage"), [("create", "创建 DAQ 任务"), ("configure", "配置 DAQ 端口")])
def test_open_deadline_terminates_blocked_driver_process(driver, monkeypatch, hang, stage):
    make_port, calls = driver
    monkeypatch.setattr(ni_static_port, "_OPEN_TIMEOUT", 1.5)
    hung = make_port(hang)
    with pytest.raises(HardwareError, match=rf"{stage}超时"):
        hung.open("Dev1")
    assert calls()[-1][0] == hang
    assert hung.device_name is None
    assert hung._session is None
    healthy = make_port()
    assert healthy.open("Dev1")
    assert healthy.write(0)
    healthy.close()


@pytest.mark.parametrize("hang", ["create", "low"])
def test_cancel_during_unconfirmed_preflight_stops_the_worker(driver, hang):
    make_port, calls = driver
    port = make_port(hang)
    cancel = threading.Event()
    if hang == "low":
        assert port.open("Dev1")
    results = []

    def start():
        result = port.open("Dev1", cancel_event=cancel) if hang == "create" else port.write(0, cancel_event=cancel)
        results.append(result)

    worker = threading.Thread(target=start, daemon=True)
    worker.start()
    try:
        deadline = time.monotonic() + 2.5
        while hang not in [entry[0] for entry in calls()] and time.monotonic() < deadline:
            time.sleep(0.01)
        assert hang in [entry[0] for entry in calls()]
    finally:
        cancel.set()
        worker.join(timeout=2)

    assert results == [False]
    assert port.device_name is None
    assert port._session is None
    assert "high" not in [entry[0] for entry in calls()]


def test_cancel_in_last_authorization_check_never_writes_high(driver):
    make_port, calls = driver
    port = make_port()
    assert port.open("Dev1")
    assert port.write(0)
    cancel = threading.Event()

    def arm():
        cancel.set()
        return True

    assert not port.write(1 << 9, cancel_event=cancel, before_write=arm)
    port.close()
    assert [entry[0] for entry in calls()] == ["create", "configure", "low", "close"]


def test_worker_rejects_high_before_confirmed_low(driver):
    make_port, calls = driver
    port = make_port()
    assert port.open("Dev1")
    with pytest.raises(HardwareError, match="写高前必须确认"):
        port.write(1 << 9, before_write=lambda: True)
    assert "high" not in [entry[0] for entry in calls()]


def test_high_timeout_leaves_cleanup_to_the_caller(driver, monkeypatch):
    make_port, calls = driver
    monkeypatch.setattr(ni_static_port, "_WRITE_TIMEOUT", 0.25)
    port = make_port("high")
    armed = threading.Event()

    def arm():
        armed.set()
        return True

    assert port.open("Dev1")
    assert port.write(0)
    with pytest.raises(HardwareError, match="DAQ 写高超时"):
        port.write(1 << 9, before_write=arm)
    assert armed.is_set()
    assert calls()[-1] == ["high", 1 << 9, True, 2.0]
    assert port.device_name is None


def test_worker_attempts_laser_off_if_the_parent_pipe_is_lost(driver):
    make_port, calls = driver
    port = make_port()
    assert port.open("Dev1")
    assert port.write(0)
    assert port.write(1 << 9, before_write=lambda: True)
    process = port._session.process
    process.stdin.close()
    assert process.wait(timeout=2) == 0
    assert [entry[0] for entry in calls()] == ["create", "configure", "low", "high", "low", "close"]
    port.close()


def test_release_deadline_retires_an_unresponsive_clear(driver, monkeypatch):
    make_port, calls = driver
    monkeypatch.setattr(ni_static_port, "_RELEASE_TIMEOUT", 0.25)
    port = make_port("close")
    assert port.open("Dev1")
    assert port.write(0)
    with pytest.raises(HardwareError, match="释放 DAQ 任务超时"):
        port.close()
    assert calls()[-2:] == [["low", 0, True, 2.0], ["close"]]
    assert port.device_name is None


def test_termination_requests_do_not_admit_a_new_process_until_actual_exit(driver, monkeypatch):
    class PendingProcess:
        def __init__(self):
            self.stdin = io.BytesIO()
            self.returncode = None
            self.kill_requested = False

        def kill(self):
            self.kill_requested = True

        def poll(self):
            return self.returncode

        def wait(self, timeout):
            raise subprocess.TimeoutExpired("test worker", timeout)

    make_port, calls = driver
    port = make_port()
    process = PendingProcess()
    retired_replies = SimpleQueue()
    original_launch = port._launch

    def launch_fake():
        port._session = ni_static_port._Session(process, retired_replies)

    monkeypatch.setattr(port, "_launch", launch_fake)
    with monkeypatch.context() as timing:
        timing.setattr(ni_static_port, "_OPEN_TIMEOUT", 0.05)
        with pytest.raises(HardwareError, match="创建 DAQ 任务超时"):
            port.open("Dev1")
    assert process.kill_requested and process.stdin.closed
    retired_replies.put(b'{"id": 1, "ok": true}\n')
    monkeypatch.setattr(port, "_launch", original_launch)
    with pytest.raises(HardwareError, match="尚未退出"):
        port.open("Dev1")
    assert port.device_name is None
    assert not calls()
    process.returncode = -1
    assert port.open("Dev1")
    assert [entry[0] for entry in calls()] == ["create", "configure"]
    port.close()


@pytest.mark.skipif(os.name != "nt", reason="Windows named mutex")
def test_windows_driver_access_excludes_child_and_is_reentrant_in_parent(driver):
    make_port, _ = driver
    port = make_port()
    with ni_driver_access(), ni_driver_access():
        with pytest.raises(HardwareError, match="另一项操作使用"):
            port.open("Dev1")
    assert port.open("Dev1")
    with pytest.raises(NIDriverBusy, match="另一项操作使用"):
        with ni_driver_access():
            pytest.fail("An in-process operation got past the child lock")
    assert port.write(0)
    port.close()
    with ni_driver_access():
        pass
