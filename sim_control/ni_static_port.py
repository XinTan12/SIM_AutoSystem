"""Keep SLM static-output NI calls outside the GUI process."""

from __future__ import annotations

import json
import logging
import math
import os
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from queue import Empty, SimpleQueue
from typing import BinaryIO, Callable, Iterator

from .config_lock import ERROR_ALREADY_EXISTS, _kernel32_api
from .errors import HardwareError
from .runtime_diagnostics import command_stage

logger = logging.getLogger(__name__)

_NI_DRIVER_MUTEX = "Global\\SIM_AutoSystem_NI_DAQmx"
_driver_access = threading.local()
_non_windows_driver_lock = threading.Lock()
_OPEN_TIMEOUT = 5.0
_WRITE_TIMEOUT = 3.0
_RELEASE_TIMEOUT = 2.0
_REAP_TIMEOUT = 1.0
_POLL_INTERVAL = 0.025
_WRITE_TIMEOUT_IN_DRIVER = 2.0
_MAX_FRAME_BYTES = 4096


class NIDriverBusy(HardwareError):
    """The native DAQ driver is reserved or the reservation cannot be checked."""


def _acquire_driver_mutex() -> Callable[[], None]:
    api = _kernel32_api()
    if api is None:
        if not _non_windows_driver_lock.acquire(blocking=False):
            raise NIDriverBusy("NI DAQ 正由另一项操作使用。")
        return _non_windows_driver_lock.release

    handle, error = api.create_mutex(_NI_DRIVER_MUTEX)
    if handle is None:
        raise NIDriverBusy(f"无法取得 NI DAQ 访问权限（Windows 错误 {error}）。")
    if error == ERROR_ALREADY_EXISTS:
        api.close_handle(handle)
        raise NIDriverBusy("NI DAQ 正由另一项操作使用，或上一项驱动操作尚未退出。")
    return lambda: api.close_handle(handle)


@contextmanager
def ni_driver_access() -> Iterator[None]:
    """Serialize native DAQ operations with the static-output child on Windows."""
    if getattr(_driver_access, "active", False):
        yield
        return

    release = _acquire_driver_mutex()
    _driver_access.active = True
    try:
        yield
    finally:
        _driver_access.active = False
        release()


class _Cancelled(Exception):
    pass


def _check_cancelled(cancel_event: threading.Event | None) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise _Cancelled


def _check_device_name(device_name: str) -> None:
    if (not isinstance(device_name, str) or not 1 <= len(device_name) <= 128
            or not device_name.strip() or any(char in device_name for char in "/,\x00\r\n")):
        raise HardwareError("无效的 NI DAQ 设备名称。")


def _check_mask(mask: int) -> None:
    if type(mask) is not int or not 0 <= mask < 2**32 or mask & (mask - 1):
        raise HardwareError("NI 静态输出仅允许全低或单线置高。")


AOTF_GATE_BITS = sum(1 << bit for bit in (9, 10, 11, 12))


def check_aotf_voltage(voltage: float) -> None:
    if type(voltage) not in (int, float) or not math.isfinite(voltage) or not 0 <= voltage <= 5:
        raise HardwareError("AOTF BLK voltage must be finite and within 0–5 V.")


def _check_aotf_output(off_mask: int, mask: int, off_voltage: float, voltage: float) -> None:
    if (type(off_mask) is not int or type(mask) is not int
            or off_mask & ~AOTF_GATE_BITS or mask & ~AOTF_GATE_BITS):
        raise HardwareError("AOTF static outputs must be confined to DIO9–12.")
    changed = off_mask ^ mask
    if changed & (changed - 1):
        raise HardwareError("AOTF may enable only one wavelength at a time.")
    check_aotf_voltage(off_voltage)
    check_aotf_voltage(voltage)
    if mask == off_mask and voltage != off_voltage:
        raise HardwareError("AOTF all-off writes must also set AO0 to the measured off voltage.")


def _read_replies(stream: BinaryIO, replies: SimpleQueue[bytes]) -> None:
    try:
        while line := stream.readline(_MAX_FRAME_BYTES + 1):
            replies.put(line)
    except OSError:
        pass
    finally:
        replies.put(b"")
        stream.close()


@dataclass
class _Session:
    process: subprocess.Popen[bytes]
    replies: SimpleQueue[bytes]


class NIStaticPort:
    """One on-demand port task, owned and used serially by the controller."""

    def __init__(self, *, _command: tuple[str, ...] | None = None) -> None:
        self._command = _command or (sys.executable, "-u", "-m", "sim_control.ni_static_port")
        self._session: _Session | None = None
        self._device_name: str | None = None
        self._retired = False
        self._gates_only = False
        self._request_id = 0

    @property
    def device_name(self) -> str | None:
        session = self._session
        return self._device_name if session is not None and session.process.poll() is None else None

    def open(self, device_name: str, *, cancel_event: threading.Event | None = None,
             gates_only: bool = False) -> bool:
        _check_device_name(device_name)
        if cancel_event is not None and cancel_event.is_set():
            return False
        self._forget_exited()
        if self._session is not None:
            if self._retired:
                raise HardwareError("上一项 NI DAQ 操作尚未退出，请稍后重试。")
            if self._device_name != device_name:
                raise HardwareError("切换 NI DAQ 设备前必须先释放当前静态输出任务。")
            if self._gates_only != gates_only:
                raise HardwareError("Release the current NI static task before changing its output lines.")
            return True

        deadline = time.monotonic() + _OPEN_TIMEOUT
        try:
            self._create_task(deadline, cancel_event)
            self._request("configure", "配置 DAQ 端口", deadline, cancel_event=cancel_event,
                          device_name=device_name, gates_only=gates_only)
        except _Cancelled:
            self._retire()
            return False
        except HardwareError:
            self._retire()
            raise
        self._device_name = device_name
        self._gates_only = gates_only
        return True

    def write(self, mask: int, *, cancel_event: threading.Event | None = None,
              before_write: Callable[[], bool] | None = None) -> bool:
        _check_mask(mask)
        if cancel_event is not None and cancel_event.is_set():
            return False
        if self.device_name is None:
            raise HardwareError("NI DAQ 静态输出任务未就绪。")
        if self._gates_only:
            raise HardwareError("The Live AOTF task cannot write the full port.")
        if mask:
            if before_write is None:
                raise HardwareError("NI DAQ 写高缺少关光责任登记。")
            if not before_write() or (cancel_event is not None and cancel_event.is_set()):
                return False
        try:
            self._request("write", "DAQ 写高" if mask else "DAQ 写低", time.monotonic() + _WRITE_TIMEOUT,
                          cancel_event=None if mask else cancel_event, mask=mask)
        except _Cancelled:
            self._retire()
            return False
        except HardwareError:
            self._retire()
            raise
        return True

    def write_aotf(
        self, device_name: str, *, off_mask: int, mask: int, off_voltage: float, voltage: float,
        cancel_event: threading.Event | None = None, gates_only: bool = False,
    ) -> bool:
        """Command both outputs in one child; once dispatched, await acknowledgement."""
        _check_aotf_output(off_mask, mask, off_voltage, voltage)
        if mask != off_mask and self._session is not None:
            # A Live adjustment can arrive before the next heartbeat observes
            # a process exit. Never reopen a lost task to re-enable light.
            # Only an explicit all-off request may recover on a new child.
            if self.device_name != device_name or self._retired:
                raise HardwareError("AOTF 静态输出任务已失联，须先确认关光。")
            if self._gates_only != gates_only:
                raise HardwareError("Release the current NI static task before changing its output lines.")
        elif not self.open(device_name, cancel_event=cancel_event, gates_only=gates_only):
            return False
        if cancel_event is not None and cancel_event.is_set():
            return False
        try:
            self._request("aotf", "写入 AOTF AO0/门控", time.monotonic() + _OPEN_TIMEOUT + _WRITE_TIMEOUT,
                          off_mask=off_mask, mask=mask, off_voltage=off_voltage, voltage=voltage)
        except HardwareError:
            self._retire()
            raise
        return True


    def close(self) -> None:
        self._forget_exited()
        session = self._session
        if session is None:
            return
        if self._retired:
            raise HardwareError("上一项 NI DAQ 操作尚未退出，请稍后重试。")
        deadline = time.monotonic() + _RELEASE_TIMEOUT
        try:
            self._request("close", "释放 DAQ 任务", deadline)
            returncode = session.process.wait(timeout=max(0, deadline - time.monotonic()))
            if returncode != 0:
                raise HardwareError(f"DAQ 子进程在释放后异常退出（{returncode}）。")
        except subprocess.TimeoutExpired as exc:
            self._retire()
            raise HardwareError("等待 NI DAQ 子进程退出超时。") from exc
        except HardwareError:
            self._retire()
            raise
        self._forget_exited()

    def _create_task(self, deadline: float, cancel_event: threading.Event | None = None) -> None:
        with command_stage("启动 DAQ 子进程"):
            self._launch()
        self._request("create", "创建 DAQ 任务", deadline, cancel_event=cancel_event)

    def _launch(self) -> None:
        flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        try:
            process = subprocess.Popen(
                self._command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                bufsize=0, creationflags=flags, cwd=Path(__file__).resolve().parent.parent,
            )
        except OSError as exc:
            raise HardwareError(f"无法启动 NI DAQ 子进程：{exc}") from exc

        assert process.stdout is not None
        replies: SimpleQueue[bytes] = SimpleQueue()
        self._session = _Session(process, replies)
        try:
            threading.Thread(target=_read_replies, args=(process.stdout, replies),
                             daemon=True, name="ni-static-port-replies").start()
        except RuntimeError as exc:
            process.stdout.close()
            raise HardwareError(f"无法启动 NI DAQ 回复线程：{exc}") from exc

    def _request(self, operation: str, stage: str, deadline: float, *,
                 cancel_event: threading.Event | None = None, **parameters) -> None:
        session = self._session
        assert session is not None and session.process.stdin is not None
        with command_stage(stage):
            _check_cancelled(cancel_event)
            if time.monotonic() >= deadline:
                raise HardwareError(f"{stage}超时。")
            self._request_id += 1
            request = _encode_frame(dict(id=self._request_id, operation=operation, **parameters))
            try:
                # One request at a time, each small enough to fit an empty pipe.
                if session.process.stdin.write(request) != len(request):
                    raise OSError("incomplete command")
            except OSError as exc:
                raise HardwareError(f"{stage}失败，无法向 NI DAQ 子进程发送命令：{exc}") from exc

            while True:
                _check_cancelled(cancel_event)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise HardwareError(f"{stage}超时。")
                try:
                    raw = session.replies.get(timeout=min(remaining, _POLL_INTERVAL))
                except Empty:
                    continue
                _check_cancelled(cancel_event)
                if time.monotonic() >= deadline:
                    raise HardwareError(f"{stage}超时。")
                break

            if not raw:
                raise HardwareError(f"{stage}失败，NI DAQ 子进程在回复前退出。")
            try:
                reply = _decode_frame(raw)
                if reply.get("id") != self._request_id or type(reply.get("ok")) is not bool:
                    raise ValueError("invalid response")
            except ValueError as exc:
                raise HardwareError(f"{stage}失败，NI DAQ 子进程回复无效。") from exc
            if not reply["ok"]:
                raise HardwareError(f"{stage}失败：{reply.get('error', '')}")

    def _retire(self) -> None:
        self._device_name = None
        session = self._session
        if session is None:
            return
        self._retired = True
        process = session.process
        if process.poll() is None:
            try:
                process.kill()
                process.wait(timeout=_REAP_TIMEOUT)
            except (OSError, subprocess.TimeoutExpired):
                logger.warning("NI DAQ 子进程仍在退出，继续保留 DAQ 互锁。", exc_info=True)
        # Closing the command pipe fences off any later native response. The
        # child holds the named mutex until Windows actually drops its handle.
        if process.stdin is not None:
            process.stdin.close()
        self._forget_exited()

    def _forget_exited(self) -> None:
        session = self._session
        if session is not None and session.process.poll() is not None:
            if session.process.stdin is not None:
                session.process.stdin.close()
            self._session = None
            self._device_name = None
            self._retired = False


def _encode_frame(value: dict) -> bytes:
    return json.dumps(value, ensure_ascii=False).encode("utf-8") + b"\n"


def _decode_frame(line: bytes) -> dict:
    if len(line) > _MAX_FRAME_BYTES or not line.endswith(b"\n"):
        raise ValueError("invalid DAQ message length")
    message = json.loads(line)
    if not isinstance(message, dict):
        raise ValueError("invalid DAQ message")
    return message


def _write_sample(task, mask: int | list[bool]) -> None:
    if task.write(mask, auto_start=True, timeout=_WRITE_TIMEOUT_IN_DRIVER) != 1:
        raise HardwareError("NI did not confirm one static output sample.")


def _write_ao(task, voltage: float) -> None:
    check_aotf_voltage(voltage)
    if task.write(float(voltage), auto_start=True, timeout=_WRITE_TIMEOUT_IN_DRIVER) != 1:
        raise HardwareError("NI did not confirm one AO0 sample.")


def _serve(stdin: BinaryIO, stdout: BinaryIO) -> None:
    task = None
    configured = False
    low_confirmed = False
    maybe_high = False
    ao_task = None
    aotf_off = None
    aotf_mask = None
    aotf_voltage = None
    aotf_confirmed = False
    gates_only = False

    def write_gates(mask: int) -> None:
        # Keep the wire mask indexed by physical bit. DAQmx receives one
        # boolean sample per configured physical channel, in line order.
        _write_sample(task, [bool(mask & (1 << bit)) for bit in range(9, 13)] if gates_only else mask)

    def write_ao(voltage: float) -> None:
        nonlocal ao_task
        if ao_task is None:
            from nidaqmx import Task

            ao_task = Task()
            ao_task.ao_channels.add_ao_voltage_chan(f"{device_name}/ao0", min_val=0.0, max_val=5.0)
        _write_ao(ao_task, voltage)

    try:
        while raw := stdin.readline(_MAX_FRAME_BYTES + 1):
            request = _decode_frame(raw)
            reply = {"id": request["id"], "ok": True}
            operation = request["operation"]
            try:
                if operation == "create" and task is None:
                    # The child keeps the handle even on a native failure.
                    # Windows will release it when this process actually exits.
                    _acquire_driver_mutex()
                    from nidaqmx import Task

                    task = Task()
                elif operation == "configure" and task is not None and not configured:
                    from nidaqmx.constants import LineGrouping

                    device_name = request["device_name"]
                    _check_device_name(device_name)
                    gates_only = request.get("gates_only", False)
                    if type(gates_only) is not bool:
                        raise HardwareError("Invalid NI static output scope.")
                    if gates_only:
                        task.do_channels.add_do_chan(f"{device_name}/port0/line9:12",
                                                     line_grouping=LineGrouping.CHAN_PER_LINE)
                    else:
                        task.do_channels.add_do_chan(f"{device_name}/port0",
                                                     line_grouping=LineGrouping.CHAN_FOR_ALL_LINES)
                    configured = True
                elif operation == "write" and configured and not gates_only and aotf_off is None:
                    mask = request["mask"]
                    _check_mask(mask)
                    if mask and not low_confirmed:
                        raise HardwareError("写高前必须确认 NI DAQ 端口为低电平。")
                    maybe_high = maybe_high or bool(mask)
                    low_confirmed = False
                    _write_sample(task, mask)
                    low_confirmed = not mask
                    maybe_high = bool(mask)
                elif operation == "aotf" and configured and not maybe_high:
                    off_mask, mask = request["off_mask"], request["mask"]
                    off_voltage, voltage = request["off_voltage"], request["voltage"]
                    _check_aotf_output(off_mask, mask, off_voltage, voltage)
                    if aotf_off is not None and aotf_off != (off_mask, off_voltage):
                        raise HardwareError("AOTF off parameters may not change while a static session is open.")
                    if aotf_mask not in (None, mask, off_mask) and mask != off_mask:
                        raise HardwareError("Switching AOTF wavelengths requires an acknowledged all-off command.")
                    aotf_off = (off_mask, off_voltage)
                    aotf_confirmed = False
                    if mask == off_mask:
                        # An unsuccessful gate clear still requires an attempt
                        # to blank AO, before replying with the failed status.
                        try:
                            write_gates(off_mask)
                        finally:
                            write_ao(off_voltage)
                    elif aotf_mask != mask:
                        write_gates(off_mask)
                        write_ao(voltage)
                        write_gates(mask)
                    elif aotf_voltage != voltage:
                        write_ao(voltage)
                    aotf_mask, aotf_voltage = mask, voltage
                    aotf_confirmed = mask == off_mask
                elif operation == "close" and not maybe_high and (aotf_off is None or aotf_confirmed):
                    if ao_task is not None:
                        closing_ao, ao_task = ao_task, None
                        closing_ao.close()
                    if task is not None:
                        closing_task, task = task, None
                        closing_task.close()
                else:
                    raise HardwareError("当前 NI DAQ 任务状态不允许执行该命令。")
            except Exception as exc:
                reply.update(ok=False, error=f"{type(exc).__name__}: {exc}"[:750])

            stdout.write(_encode_frame(reply))
            stdout.flush()
            if not reply["ok"] or operation == "close":
                return
    finally:
        try:
            try:
                if task is not None:
                    if aotf_off is not None and not aotf_confirmed:
                        write_gates(aotf_off[0])
                    elif maybe_high:
                        _write_sample(task, 0)
            finally:
                if ao_task is not None and not aotf_confirmed:
                    _write_ao(ao_task, aotf_off[1])
        finally:
            try:
                if task is not None:
                    task.close()
            finally:
                if ao_task is not None:
                    ao_task.close()


def _probe_empty_task() -> None:
    """Check the native Task constructor without configuring or writing any channel."""
    port = NIStaticPort()
    try:
        port._create_task(time.monotonic() + _OPEN_TIMEOUT)
    except HardwareError:
        port._retire()
        raise
    port.close()


if __name__ == "__main__":
    if sys.argv[1:] == ["--probe"]:
        try:
            _probe_empty_task()
        except HardwareError as exc:
            sys.exit(f"NI DAQ 空任务探针失败：{exc}")
        print("NI DAQ 空任务创建和释放成功。")
    elif len(sys.argv) == 1:
        _serve(sys.stdin.buffer, sys.stdout.buffer)
    else:
        sys.exit("Usage: python -m sim_control.ni_static_port [--probe]")
