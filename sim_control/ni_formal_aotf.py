"""Run a complete formal AOTF waveform outside the Windows GUI's NI process."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from queue import Empty, SimpleQueue

import numpy as np

from .errors import HardwareError
from .ni_formal_aotf_worker import MAX_RATE, MAX_SAMPLES
from .ni_static_port import AOTF_GATE_BITS, _check_device_name, check_aotf_voltage
from .runtime_diagnostics import command_stage


logger = logging.getLogger(__name__)
_START_TIMEOUT_S = 8.0
_CANCEL_GRACE_S = 7.0
_EXIT_TIMEOUT_S = 2.0
_REAP_TIMEOUT_S = 2.0
_POLL_S = 0.025
_MAX_REPLY = 16_384
_unreaped_lock = threading.Lock()
_unreaped_workers = set()


def ensure_formal_worker_released():
    """Do not release a software latch while a permitted child can still run."""
    with _unreaped_lock:
        _unreaped_workers.difference_update({p for p in _unreaped_workers if p.poll() is not None})
        if _unreaped_workers:
            raise HardwareError("AOTF NI · 上一正式子进程仍未退出；不能确认关光或开始新采集。")


def _command(folder):
    return (sys.executable, "-u", "-m", "sim_control.ni_formal_aotf_worker", str(folder))


def _read_replies(stream, replies):
    try:
        while line := stream.readline(_MAX_REPLY + 1):
            replies.put(line)
            if len(line) > _MAX_REPLY or not line.endswith(b"\n"):
                break  # receiver treats this as a protocol failure
    except OSError:
        pass
    finally:
        replies.put(b"")
        stream.close()


def _reply(raw):
    if not raw:
        raise HardwareError("AOTF NI · 正式子进程在确认结束前退出，关光状态未知。")
    try:
        if len(raw) > _MAX_REPLY or not raw.endswith(b"\n"):
            raise ValueError("invalid reply length")
        value = json.loads(raw)
        if isinstance(value, dict) and value == {"phase": "ready"}:
            return value
        if (isinstance(value, dict) and value.get("phase") == "done"
                and type(value.get("ok")) is bool
                and (set(value) == {"phase", "ok"} if value["ok"]
                     else set(value) == {"phase", "ok", "error"} and isinstance(value["error"], str))):
            return value
    except (ValueError, UnicodeDecodeError):
        pass
    raise HardwareError("AOTF NI · 正式子进程回复无效，关光状态未知。")


def _send(process, token):
    try:
        if process.stdin.write(token) != len(token):
            raise OSError("incomplete command")
    except (OSError, ValueError) as exc:
        raise HardwareError(f"AOTF NI · 无法发送正式子进程命令：{exc}") from exc


def _request_cancel(process):
    try:
        _send(process, b"C")
    except HardwareError as exc:
        # A child may finish and close stdin while Cancel races its terminal
        # reply. Only an actual terminal reply plus exit can settle that race.
        if process.poll() is None and not isinstance(exc.__cause__, BrokenPipeError):
            raise


def _discard(folder):
    try:
        for filename in ("request.json", "samples.npy"):
            (folder / filename).unlink(missing_ok=True)
        folder.rmdir()
    except OSError:
        logger.warning("Unable to remove private AOTF waveform handoff files", exc_info=True)


def _reap_later(process, folder):
    process.wait()
    with _unreaped_lock:
        _unreaped_workers.discard(process)
    _discard(folder)


def _release_process(process, folder):
    if process is None:
        _discard(folder)
        return
    # EOF asks the worker not to start, or to stop an active waveform. It is
    # never a hardware-off acknowledgment; only its validated reply is one.
    try:
        process.stdin.close()
    except (OSError, ValueError):
        pass
    if process.poll() is None:
        try:
            process.kill()
            process.wait(timeout=_REAP_TIMEOUT_S)
        except (OSError, subprocess.TimeoutExpired):
            # The worker still owns the system NI mutex until it actually
            # exits. Keep its input alive and never treat this as safe-off.
            logger.warning("Formal AOTF NI worker is still exiting", exc_info=True)
            with _unreaped_lock:
                _unreaped_workers.add(process)
            try:
                threading.Thread(target=_reap_later, args=(process, folder), daemon=True,
                                 name="ni-formal-reap").start()
            except RuntimeError:
                # Quarantine is still checked from poll() on any later request.
                logger.warning("Unable to start formal NI process reaper", exc_info=True)
            return
    _discard(folder)


def run_formal_aotf(device, plan, *, off_mask, off_voltage, voltage, stop_event=None):
    """Transfer verified port words and await an explicit dark/cleanup result."""
    if stop_event is not None and stop_event.is_set():
        return
    ensure_formal_worker_released()
    _check_device_name(device)
    if type(off_mask) is not int or off_mask & ~AOTF_GATE_BITS:
        raise HardwareError("Invalid AOTF all-off mask.")
    check_aotf_voltage(off_voltage)
    check_aotf_voltage(voltage)
    rate, count = plan.sample_rate_hz, plan.sample_count
    source = np.asarray(plan.packed_port_values)
    if (type(rate) is not int or not 1 <= rate <= MAX_RATE or type(count) is not int
            or not 2 <= count <= MAX_SAMPLES or source.dtype != np.uint32 or source.shape != (count,)):
        raise HardwareError("Invalid packed AOTF waveform handoff.")
    packed = np.ascontiguousarray(source)
    process = None
    try:
        folder = Path(tempfile.mkdtemp(prefix="sim-formal-aotf-"))
    except OSError as exc:
        raise HardwareError(f"AOTF NI · 无法创建正式波形交接目录：{exc}") from exc
    try:
        with command_stage("正式 AOTF · 准备子进程波形"):
            np.save(folder / "samples.npy", packed, allow_pickle=False)
            request = dict(device=device, sample_rate_hz=rate, sample_count=count, off_mask=off_mask,
                           off_voltage=off_voltage, voltage=voltage,
                           sha256=hashlib.sha256(memoryview(packed)).hexdigest())
            (folder / "request.json").write_text(json.dumps(request), encoding="utf-8")
        if stop_event is not None and stop_event.is_set():
            return
        with command_stage("正式 AOTF · 启动隔离 NI 子进程"):
            process = subprocess.Popen(_command(folder), cwd=Path(__file__).resolve().parent.parent,
                                       stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                       bufsize=0, creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
            replies = SimpleQueue()
            threading.Thread(target=_read_replies, args=(process.stdout, replies), daemon=True,
                             name="ni-formal-replies").start()
        with command_stage("正式 AOTF · 等待子进程验证波形"):
            try:
                opened = _reply(replies.get(timeout=_START_TIMEOUT_S))
            except Empty as exc:
                # No Start token ever went out, so a late worker cannot
                # begin a waveform after this request has timed out.
                raise HardwareError("AOTF NI · 正式子进程启动超时，未许可曝光。") from exc
        if opened["phase"] != "ready":
            if not opened["ok"]:
                raise HardwareError(opened["error"])
            raise HardwareError("AOTF NI · 正式子进程未先确认波形，不接受完成回复。")
        cancelling = stop_event is not None and stop_event.is_set()
        if cancelling:
            _request_cancel(process)
        else:
            _send(process, b"S")
        deadline = time.monotonic() + (_CANCEL_GRACE_S if cancelling else max(5.0, count / rate + 2.0) + 10.0)
        timed_out = False
        with command_stage("正式 AOTF · 等待曝光与双路关光回执"):
            while True:
                now = time.monotonic()
                if now >= deadline:
                    if cancelling:
                        raise HardwareError("AOTF NI · 正式子进程停止后无关光回执。")
                    timed_out = cancelling = True
                    _request_cancel(process)
                    deadline = now + _CANCEL_GRACE_S
                elif not cancelling and stop_event is not None and stop_event.is_set():
                    cancelling = True
                    _request_cancel(process)
                    deadline = min(deadline, now + _CANCEL_GRACE_S)
                try:
                    done = _reply(replies.get(timeout=max(0, min(_POLL_S, deadline - time.monotonic()))))
                    break
                except Empty:
                    continue
        if done["phase"] != "done":
            raise HardwareError("AOTF NI · 正式子进程重复握手，关光状态未知。")
        if not done["ok"]:
            # Let a worker that reported an error exit normally and release
            # its mutex; force termination in finally only if still alive.
            try:
                process.wait(timeout=_EXIT_TIMEOUT_S)
            except subprocess.TimeoutExpired:
                logger.warning("Formal AOTF NI worker reported failure but did not exit")
            raise HardwareError(done["error"])
        try:
            code = process.wait(timeout=_EXIT_TIMEOUT_S)
        except subprocess.TimeoutExpired as exc:
            raise HardwareError("AOTF NI · 无法确认正式子进程已退出并释放 NI 访问。") from exc
        if code != 0:
            raise HardwareError(f"AOTF NI · 正式子进程异常退出（{code}），不接受关光回执。")
        if timed_out:
            raise HardwareError("AOTF NI · 正式波形超时，随后取得关光回执，采集失败并保留锁定。")
    except (OSError, RuntimeError, ValueError) as exc:
        if isinstance(exc, HardwareError):
            raise
        raise HardwareError(f"AOTF NI · 正式子进程交接失败：{exc}") from exc
    finally:
        _release_process(process, folder)
