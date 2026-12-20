"""Exercise formal AOTF RPC with a real process that has no NI imports."""

from __future__ import annotations

import json
import sys
import threading
import time
from types import SimpleNamespace

import numpy as np
import pytest

from sim_control.errors import HardwareError
from sim_control import ni_formal_aotf as transport


_CHILD = r"""
import hashlib
import json
import os
from pathlib import Path
from queue import Empty, Queue
import sys
from threading import Thread
import time
import numpy as np

folder, output, mode = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
request = json.loads((folder / 'request.json').read_text(encoding='utf8'))
samples = (folder / 'samples.npy').read_bytes()
assert hashlib.sha256(np.load(folder / 'samples.npy', allow_pickle=False).tobytes()).hexdigest() == request['sha256']
(output / 'request-copy.json').write_text(json.dumps(request), encoding='utf8')
(output / 'samples-copy.npy').write_bytes(samples)
if mode == "no_ready":
    time.sleep(30)
    os._exit(99)
if mode == "crash":
    os._exit(22)
if mode == "malformed":
    print("not-json", flush=True)
    raise SystemExit(0)

received = Queue()
def read_cmd():
    received.put(os.read(sys.stdin.fileno(), 1).decode("ascii"))
reader = Thread(target=read_cmd, daemon=True)
reader.start()
if mode == "order":
    # Before an explicit readiness ACK a hardware worker must not be allowed to play.
    try:
        command = received.get(timeout=0.15)
    except Empty:
        pass
    else:
        print(json.dumps({'phase': 'done', 'ok': False, 'error': 'received command before ready'}), flush=True)
        raise SystemExit(0)

print(json.dumps({'phase': 'ready'}), flush=True)
command = received.get(timeout=8)
(output / 'first-command').write_text(command, encoding='utf8')
if mode in {"cancel", "hang_after_start"}:
    received_again = Queue()
    Thread(target=lambda: received_again.put(os.read(sys.stdin.fileno(), 1).decode("ascii")), daemon=True).start()
    cancel = received_again.get(timeout=8)
    (output / 'cancel-command').write_text(cancel, encoding='utf8')
    if mode == "hang_after_start":
        # Never acknowledge cleanup. Out-of-band process teardown must be bounded.
        time.sleep(30)
        os._exit(99)
    trailing = Queue()
    Thread(target=lambda: trailing.put(os.read(sys.stdin.fileno(), 1).decode("ascii")), daemon=True).start()
    try:
        repeat = trailing.get(timeout=0.18)
    except Empty:
        pass
    else:
        assert repeat == "", f"duplicate or malformed cancel: {repeat!r}"
    (output / 'clear-confirmed').write_text("yes", encoding='utf8')
if mode == "native_failure":
    print(json.dumps({'phase': 'done', 'ok': False, 'error': 'fake native CreateTask null pointer'}), flush=True)
    raise SystemExit(0)
if mode == "missing_ack":
    raise SystemExit(0)
if mode == "bad_ack":
    print(json.dumps({'phase': 'done', 'ok': 'true'}), flush=True)
    raise SystemExit(0)
print(json.dumps({'phase': 'done', 'ok': True}), flush=True)
if mode == "abnormal_after_ack":
    os._exit(23)
"""


@pytest.fixture
def fake_transport(tmp_path, monkeypatch):
    def configure(mode):
        def command(folder):
            return sys.executable, "-u", "-c", _CHILD, str(folder), str(tmp_path), mode
        monkeypatch.setattr(transport, "_command", command)
        return tmp_path
    return configure


@pytest.fixture
def plan():
    samples = np.array([512, 513, 0, 256, 768, 512], dtype=np.uint32)
    return SimpleNamespace(
        sample_count=samples.size,
        sample_rate_hz=250_000,
        packed_port_values=samples,
        duration_s=samples.size / 250_000,
    )


def run(plan, stop_event=None):
    return transport.run_formal_aotf(
        "Dev2", plan, off_mask=1 << 9, off_voltage=0.125, voltage=3.25,
        stop_event=stop_event,
    )


def test_real_child_receives_exact_waveform_only_after_ready(fake_transport, plan):
    out = fake_transport("order")
    run(plan)
    assert (out / "first-command").read_text(encoding="utf8") == "S"
    request = json.loads((out / "request-copy.json").read_text(encoding="utf8"))
    assert request["device"] == "Dev2"
    assert request["sample_count"] == plan.sample_count
    assert request["sample_rate_hz"] == plan.sample_rate_hz
    assert request["off_mask"] == 1 << 9
    assert request["off_voltage"] == 0.125
    assert request["voltage"] == 3.25
    samples = np.load(out / "samples-copy.npy", allow_pickle=False)
    assert samples.dtype == np.uint32 and samples.shape == plan.packed_port_values.shape
    assert samples.tobytes() == plan.packed_port_values.tobytes()


@pytest.mark.parametrize("mode", ["crash", "malformed", "missing_ack", "bad_ack", "abnormal_after_ack"])
def test_unconfirmed_child_result_fails_closed(fake_transport, plan, mode):
    fake_transport(mode)
    with pytest.raises(HardwareError):
        run(plan)


def test_native_error_is_returned_to_parent(fake_transport, plan):
    fake_transport("native_failure")
    with pytest.raises(HardwareError, match="fake native CreateTask null pointer"):
        run(plan)


def trigger_after_start(out, stop):
    def wait():
        deadline = time.monotonic() + 8
        while not (out / "first-command").exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        stop.set()
    watcher = threading.Thread(target=wait, daemon=True)
    watcher.start()
    return watcher


def test_cooperative_cancel_waits_for_clear_ack(fake_transport, plan):
    out = fake_transport("cancel")
    stop = threading.Event()
    watcher = trigger_after_start(out, stop)
    run(plan, stop)
    watcher.join(timeout=1)
    assert (out / "first-command").read_text(encoding="utf8") == "S"
    assert (out / "cancel-command").read_text(encoding="utf8") == "C"
    assert (out / "clear-confirmed").read_text(encoding="utf8") == "yes"

@pytest.fixture
def launched_children(monkeypatch):
    original_popen = transport.subprocess.Popen
    children = []

    def capture_child(*args, **kwargs):
        process = original_popen(*args, **kwargs)
        children.append(process)
        return process

    monkeypatch.setattr(transport.subprocess, "Popen", capture_child)
    return children


def test_no_ready_times_out_without_play(fake_transport, plan, monkeypatch, launched_children):
    out = fake_transport("no_ready")
    monkeypatch.setattr(transport, "_START_TIMEOUT_S", 0.65)
    with pytest.raises(HardwareError):
        run(plan)
    assert not (out / "first-command").exists()
    assert len(launched_children) == 1 and launched_children[0].poll() is not None


def test_unacknowledged_cancel_times_out_and_reaps_child(fake_transport, plan, monkeypatch, launched_children):
    out = fake_transport("hang_after_start")
    monkeypatch.setattr(transport, "_CANCEL_GRACE_S", 0.35)
    stop = threading.Event()
    watcher = trigger_after_start(out, stop)
    started = time.monotonic()
    with pytest.raises(HardwareError):
        run(plan, stop)
    watcher.join(timeout=1)
    assert time.monotonic() - started < 8
    assert (out / "first-command").read_text(encoding="utf8") == "S"
    assert (out / "cancel-command").read_text(encoding="utf8") == "C"
    assert len(launched_children) == 1 and launched_children[0].poll() is not None


_REAL_WORKER_CHILD = r"""
from pathlib import Path
import sys
from types import ModuleType

folder, output, mode = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
class FakeAdapter:
    def _play_aotf_waveform_in_driver(self, dev, plan, *, off_mask, off_voltage, voltage, stop_event):
        assert dev == "Dev2"
        assert plan.sample_count == 6 and plan.sample_rate_hz == 250_000
        assert plan.packed_port_values.tolist() == [512, 513, 0, 256, 768, 512]
        assert off_mask == 1 << 9 and off_voltage == 0.125 and voltage == 3.25
        assert not stop_event.is_set()
        (output / "first-command").write_text("S", encoding="utf8")
        if mode == "cancel":
            assert stop_event.wait(6), "actual worker failed to dispatch cancellation to adapter"
        (output / "fake-adapter-returned").write_text("yes", encoding="utf8")

adapters = ModuleType("sim_control.adapters")
adapters.NIDaqAdapter = FakeAdapter
sys.modules[adapters.__name__] = adapters

from sim_control.ni_formal_aotf_worker import main
main(folder)
"""


@pytest.mark.parametrize("mode", ["normal", "cancel"])
def test_real_worker_executes_only_fake_adapter_and_exits(
    tmp_path, monkeypatch, launched_children, plan, mode,
):
    monkeypatch.setattr(
        transport, "_command",
        lambda folder: (sys.executable, "-u", "-c", _REAL_WORKER_CHILD, str(folder), str(tmp_path), mode),
    )
    stop = threading.Event()
    watcher = trigger_after_start(tmp_path, stop) if mode == "cancel" else None
    run(plan, stop)
    if watcher is not None:
        watcher.join(timeout=1)
    assert (tmp_path / "fake-adapter-returned").read_text(encoding="utf8") == "yes"
    assert len(launched_children) == 1 and launched_children[0].poll() == 0


def test_unreaped_formal_worker_prevents_rearm_and_static_off_retry(monkeypatch):
    from sim_control import adapters, ni_formal_aotf as transport

    if adapters.os.name != "nt":
        pytest.skip("Windows NI isolation")
    from types import SimpleNamespace

    class ExitingWorker:
        exit_code = None

        def poll(self):
            return self.exit_code

    worker = ExitingWorker()
    monkeypatch.setattr(transport, "_unreaped_workers", {worker})
    monkeypatch.setattr(adapters, "nidaqmx", object())
    received = []
    ni = adapters.NIDaqAdapter()
    ni._immediate_port = SimpleNamespace(
        write_aotf=lambda *args, **options: received.append((args, options)) or True,
    )
    with pytest.raises(adapters.HardwareError, match="上一正式子进程仍未退出"):
        ni.write_aotf_static("Fake1", off_mask=0, mask=0, off_voltage=0, voltage=0)
    assert not received
    worker.exit_code = 0
    assert ni.write_aotf_static("Fake1", off_mask=0, mask=0, off_voltage=0, voltage=0)
    assert len(received) == 1
    assert not transport._unreaped_workers
