import sys
import time
from PyQt5.QtCore import QObject, pyqtSignal, QThread,Qt,QMetaObject,pyqtSlot,QTimer
import threading
from PyQt5.QtSerialPort import QSerialPort
from threading import Lock

MCU_CMD_CAPTURE = 0xFE
MCU_CMD_FUNCTION = 0xFD  # 固件支持该通道；当前程序中 Function 只作为等待时间，不发送该指令。
MCU_CMD_RELEASE = 0xFB
MCU_CMD_SORT = 0xF7
MCU_CMD_RELEASE_SORT = 0xF3
MCU_CMD_OFF = 0xFF
MCU_MAX_TIMED_MS = 254
MCU_TIME_CONTINUOUS = 0xFF

############################
############################
#先在上位机上延迟，后续再改到单片机上延迟
class MCUTriggerWorker(QObject):

    """self.IO_duration_byte  = 0x00
        self.byte_data_capture = bytes([self.IO_capture_byte, self.IO_duration_byte])
        self.byte_data_release = bytes([self.IO_release_byte, self.IO_duration_byte])
        self.byte_data_sort    = bytes([self.IO_sort_byte, self.IO_duration_byte])"""

    #初始化串口的信号
    signal_MCUSerialPort            = pyqtSignal()
    #打开串口的信号
    signal_btn_portConnect          = pyqtSignal(object)
    #创建串口信号的状态标记
    signal_btn_portConnect_MCU_state = pyqtSignal(object)
    signal_sendTriggerforVideoSaving = pyqtSignal()  # 连接到手动的FastCamera视频保存按钮
    signal_sendTriggerforVideoSaving_sCMOS = pyqtSignal()  # 连接到手动的FastCamera视频保存按钮
    signal_close_btn_runScreenCell_single_function = pyqtSignal()  # 关闭单次筛选的按钮
    '''创建Trigger按钮的信号'''
    
    signal_btn_triggerCapture_finish = pyqtSignal()
    signal_capture_pulse_started = pyqtSignal()
    signal_btn_triggerSort_finish    = pyqtSignal()
    signal_btn_triggerRelease_finish = pyqtSignal()
    signal_btn_triggerFunction_finish    = pyqtSignal()
    signal_closeVideoSavingModel     = pyqtSignal()
    signal_sCMOS_enterImageProcessor = pyqtSignal() #发送信号后分析的是当前索引的前一张图像

    """++++++++++++没有实际的槽函数+++++++++++++"""# SIM筛选信号 
    signal_SIM_worker = pyqtSignal()
    # 控制ROI图像分析模式
    signal_set_auto_processing_way = pyqtSignal(int, int) # session, ROI mode
    signal_auto_capture_held = pyqtSignal(int, bool, bool) # session, optically confirmed, eligible for sorting
    signal_auto_run_finished = pyqtSignal(int)
    signal_auto_sort_finished = pyqtSignal(int, bool, bool, str)  # session, held, eligible for sorting, result
    signal_manual_pressure_failed = pyqtSignal(str)
    signal_setImageProcessingWay_MCUThread = pyqtSignal(int) #-1代表关闭
    #当信号发生时，将当前帧的前第5帧的ROI图像（深拷贝）作为背景图，每次促发capture信号都更新
    signal_sCMOS_BgUpdata_captureTrigger = pyqtSignal()
    # 促发sCMOS的ROI背景更新，
    signal_shutdown_finished = pyqtSignal()
    def __init__(self, parent = None):
        super().__init__(parent)
        print("MCU线程初始化",threading.current_thread().ident)
        # QSerialPort 必须在 worker 真正执行的线程内创建；测试可在此处注入 fake port。
        self.MCUSerialPort = None
        #MCUSerialPort定义串口状态 0：未打开， 1已打开， 2串口关闭
        self.MCUPort_state = 0
        self.lock = Lock()  # 创建一个线程锁
        self.isReleaseSaveVedio = False
        self._stopping = False
        self._generation = 0
        # 关窗准入：界面线程经 close_admission() 直接关掉；这把短锁里只查、改这个标志，不碰串口
        self._admission_lock = Lock()
        self._accepting_new_rounds = True
        self._auto_session_id = None
        self._min_auto_session_id = None
        self._last_frame_error = ""
        self._auto_mode = 0
        self._auto_state = "idle"
        self._auto_sort_session = None
        self._auto_sort_cancel_id = None
        self._auto_sort_pulse_pending = False
        self._auto_sort_pending_pulses = set()
        self._auto_sort_terminal_message = None
        self._cell_held = False
        self._cell_confirmed = False
        self._cell_pressure_uncertain = False
        self._capture_pulse_pending = False
        self._manual_command_generation = 0
        self._manual_release_pending = False

    @staticmethod
    def _mcu_frame(command, duration_ms):
        duration_ms = int(duration_ms)
        if duration_ms > MCU_MAX_TIMED_MS:
            duration_byte = MCU_TIME_CONTINUOUS
        else:
            duration_byte = max(0, duration_ms)
        return bytes([command, duration_byte])

    def _write_mcu_frame(self, frame):
        """Confirm Qt accepted the full command, not a firmware/valve ACK."""
        with self.lock:
            self._last_frame_error = ""
            port = self.MCUSerialPort
            if self._stopping or port is None:
                self._last_frame_error = "MCU serial not available"
                return False
            try:
                is_open = getattr(port, "isOpen", None)
                if callable(is_open) and not is_open():
                    self._last_frame_error = "MCU serial not open"
                    return False
                # QSerialPort may retain a previous error even following a
                # successful write; reset the old diagnostic before this one.
                if isinstance(port, QSerialPort):
                    port.clearError()
                if port.clear() is False:
                    raise IOError("serial clear failed")
                written = port.write(frame)
                if written != len(frame):
                    raise IOError(f"serial write accepted {written!r}/{len(frame)} bytes")
                port.flush()
                if isinstance(port, QSerialPort) and port.error() != QSerialPort.NoError:
                    raise IOError(self._serial_error_text(port.error(), port.errorString()))
                return True
            except Exception as exc:
                self._last_frame_error = str(exc)
                print(f"MCU frame {frame.hex(' ')} failed: {exc}")
                return False

    def _write_timed_frame(self, frame=None, session_id=None, stage=None):
        """Drain accepted host bytes, optionally submitting a new timed sorting frame.

        Preserve frame boundaries by draining, never clearing pending bytes.
        None indicates that the operator cancelled before this frame was written.
        """
        with self.lock:
            self._last_frame_error = ""
            port = self.MCUSerialPort
            if self._stopping or port is None or not port.isOpen():
                self._last_frame_error = "MCU serial not available"
                return False

            errors = []

            def record_error(error):
                if not errors and error not in (QSerialPort.NoError, QSerialPort.TimeoutError):
                    errors.append(self._serial_error_text(error, port.errorString()))

            def drain(deadline):
                port.flush()
                while not errors and port.bytesToWrite() > 0:
                    remaining_ms = int((deadline - time.perf_counter()) * 1000)
                    if remaining_ms <= 0:
                        break
                    port.waitForBytesWritten(remaining_ms)
                if errors:
                    raise IOError(errors[0])
                if port.bytesToWrite() != 0:
                    raise IOError("等待串口发送队列排空超时")
                error = port.error()
                if error not in (QSerialPort.NoError, QSerialPort.TimeoutError):
                    raise IOError(self._serial_error_text(error, port.errorString()))

            try:
                if port.error() != QSerialPort.NoError:
                    port.clearError()
                port.errorOccurred.connect(record_error, type=Qt.DirectConnection)
                try:
                    deadline = time.perf_counter() + self._OFF_DRAIN_TIMEOUT_MS / 1000.0
                    drain(deadline)
                    if frame is None:
                        return True
                    if not self._auto_sort_stage_is_current(session_id, stage):
                        return None
                    written = port.write(frame)
                    if written != len(frame):
                        raise IOError(f"serial write accepted {written!r}/{len(frame)} bytes")
                    drain(deadline)
                    return True
                finally:
                    port.errorOccurred.disconnect(record_error)
            except Exception as exc:
                self._last_frame_error = str(exc)
                description = "Capture drain" if frame is None else f"Auto Sort frame {frame.hex(' ')}"
                print(f"MCU {description} failed: {exc}")
                return False

    def advance_auto_admission(self, session_id):
        """Thread-safe immediate stop barrier. No Qt calls or I/O under this lock."""
        with self._admission_lock:
            if self._min_auto_session_id is None or session_id > self._min_auto_session_id:
                self._min_auto_session_id = int(session_id)

    def _auto_session_is_current_for_admission(self, session_id):
        # Caller owns the short admission lock.
        return self._min_auto_session_id is None or session_id >= self._min_auto_session_id

    def _schedule(self, delay_ms, callback):
        """安排带生命周期代际保护的 worker 定时回调。"""
        generation = self._generation

        def guarded_callback():
            if self._stopping or generation != self._generation:
                return
            callback()

        QTimer.singleShot(int(delay_ms), Qt.PreciseTimer, guarded_callback)

    def _close_serial_port(self):
        port = self.MCUSerialPort
        if port is None:
            return False
        try:
            is_open = bool(port.isOpen())
        except AttributeError:
            is_open = True
        if is_open:
            port.close()
        return is_open

    def close_admission(self) -> None:
        """关掉“接受新一轮”：之后 slot_btn_triggerCapture 什么都不发，返回 False。

        关窗第一次进入时由界面线程直接调用（不经信号）。短锁里只改标志，不碰 Qt 对象、不碰串口，
        单片机线程卡在串口写入时界面线程也不用等它。
        """
        with self._admission_lock:
            self._accepting_new_rounds = False

    @staticmethod
    def _serial_error_text(error, detail=""):
        """串口错误码写成“名字(数值)”，有错误说明时附在后面，日志用。"""
        code = int(error)
        meta = QSerialPort.staticMetaObject
        name = meta.enumerator(meta.indexOfEnumerator("SerialPortError")).valueToKey(code)
        text = f"{name or '未知错误'}({code})"
        if detail:
            text += f"：{detail}"
        return text

    # 停止或手动断开前发的 OFF：从 write() 开始算，最多等这么久让它（连同前面还没发完的帧）写完
    _OFF_DRAIN_TIMEOUT_MS = 200

    def _send_off_before_close(self, action):
        """停止或手动断开前，在单片机线程里直接写一条 OFF（FF FF），等主机把它写完。

        调用方先递增代次（作废还没到点的定时步骤），之后才置 _stopping、关串口、发信号。不走
        _write_mcu_frame（见到 _stopping 直接返回），也不调用 clear()：Windows 上 clear() 会清掉发送
        缓冲、截断还没发完的前一帧，残帧和 OFF 会拼成错帧；不清缓冲，OFF 按串口顺序排在它后面。
        串口没打开时一个字节都不写。失败（抛异常、write() 返回 -1 或短写、串口报错、等待超时）只记
        日志、写明是哪一种，调用方照常关串口、发信号。
        """
        try:
            with self.lock:
                port = self.MCUSerialPort
                try:
                    is_open = port is not None and bool(port.isOpen())
                except AttributeError:
                    is_open = True
                if not is_open:
                    print(f"单片机{action}：串口没有打开，不发送 OFF")
                    return
                # error() 留着最近一次错误，之后写成功也不清；不复位的话旧错误会让 OFF 被判为失败。
                # clearError() 只清错误状态，不动发送缓冲。
                old_error = port.error()
                if old_error != QSerialPort.NoError:
                    print(f"单片机{action}：发送 OFF 前串口留有旧错误 "
                          f"{self._serial_error_text(old_error, port.errorString())}，已 clearError() 复位")
                    port.clearError()
                new_errors = []

                def record_new_error(error):
                    # 只记第一个新错误。Windows 上等待到期会把错误状态改写成 TimeoutError，这一种不算，
                    # 是否超时看截止时还剩几个字节；只看最后的 error() 会丢掉先前的设备错误。
                    if new_errors or error in (QSerialPort.NoError, QSerialPort.TimeoutError):
                        return
                    try:
                        detail = port.errorString()
                    except Exception:
                        detail = ""
                    new_errors.append(self._serial_error_text(error, detail))

                # 串口在单片机线程里，直接连接：错误一发生就在这里记下
                port.errorOccurred.connect(record_new_error, type=Qt.DirectConnection)
                try:
                    # perf_counter：Windows 上 monotonic 只有约 15.6 ms 的分辨率，截止时间会差出一截
                    deadline = time.perf_counter() + self._OFF_DRAIN_TIMEOUT_MS / 1000.0
                    written = port.write(bytes([MCU_CMD_OFF, MCU_TIME_CONTINUOUS]))
                    if written != 2:
                        if written < 0:
                            kind = "write() 返回 -1，串口没有接受这一帧"
                        else:
                            kind = f"短写：write() 只接受了 {written}/2 个字节"
                        if new_errors:
                            kind += f"；串口报错：{new_errors[0]}"
                        print(f"单片机{action}：OFF 发送失败（{kind}），照常关串口")
                        return
                    # flush() 只是不阻塞地开始写出；要等到发送队列排空，前面没发完的帧也算在这 200 ms 里
                    port.flush()
                    while not new_errors and port.bytesToWrite() > 0:
                        remaining_ms = int((deadline - time.perf_counter()) * 1000)
                        if remaining_ms <= 0:
                            break
                        port.waitForBytesWritten(remaining_ms)
                    pending = port.bytesToWrite()
                    if new_errors:
                        kind = f"串口报错：{new_errors[0]}"
                        if pending > 0:
                            kind += f"；还有 {pending} 个字节没发出，关串口可能截断它们"
                        print(f"单片机{action}：OFF 发送失败（{kind}），照常关串口")
                    elif pending > 0:
                        print(f"单片机{action}：OFF 发送失败（等待写完超时：{self._OFF_DRAIN_TIMEOUT_MS} ms 内"
                              f"还有 {pending} 个字节没发出），照常关串口，关串口可能截断这些字节")
                    else:
                        print(f"单片机{action}：OFF（FF FF）已写完，主机发送队列已排空")
                finally:
                    port.errorOccurred.disconnect(record_new_error)
        except Exception as e:
            print(f"单片机{action}：OFF 发送失败（抛出异常：{type(e).__name__}: {e}），照常关串口")

    #连接单片机串口
    def slot_btn_portConnect(self,parameter):
        if self._stopping:
            return
        if self.MCUPort_state == 0:
            if self.MCUSerialPort is None:
                self.MCUSerialPort = QSerialPort(self)
            self.MCUSerialPort.setPortName(parameter["comPort"])
            self.MCUSerialPort.setBaudRate(int(parameter['baud']))
            self.MCUSerialPort.setDataBits(int(parameter['data']))
            self.MCUSerialPort.setStopBits(int(parameter['stop']))
            self.MCUSerialPort.setParity(int(parameter['check']))
            #检测是否串口打开成功
            print("MCU线程",threading.current_thread().ident)
            if self.MCUSerialPort.open(QSerialPort.ReadWrite) == True:
                print("单片机串口打开成功")
                self.MCUPort_state = 1
                self.signal_btn_portConnect_MCU_state.emit(1)
            else:
                print("单片机串口打开失败")
                self.signal_btn_portConnect_MCU_state.emit(0)
        else:
            print("单片机串口关闭")
            self._generation += 1
            self._auto_mode = 0
            self._auto_state = "idle"
            self._auto_sort_session = None
            self._auto_sort_cancel_id = None
            self._reset_auto_sort_pulse_guards()
            self._capture_pulse_pending = False
            self._manual_release_pending = False
            # 先作废还没到点的定时步骤，再发 OFF，然后照原来的顺序关闭
            self._send_off_before_close("手动断开")
            self.MCUPort_state = 0
            self._close_serial_port()
            self.signal_btn_portConnect_MCU_state.emit(2)

    @pyqtSlot()
    def slot_shutdown(self):
        """在 MCU worker 线程内关闭串口并终止所有迟到定时器。"""
        self._generation += 1
        self._auto_mode = 0
        self._auto_state = "idle"
        self._auto_sort_session = None
        self._auto_sort_cancel_id = None
        self._reset_auto_sort_pulse_guards()
        self._capture_pulse_pending = False
        self._manual_release_pending = False
        # 先作废还没到点的定时步骤，再发 OFF（必须在置 _stopping 之前），然后照原来的顺序关闭
        self._send_off_before_close("停止")
        self._stopping = True
        was_open = self.MCUPort_state == 1
        self.MCUPort_state = 0
        self._close_serial_port()
        if was_open:
            self.signal_btn_portConnect_MCU_state.emit(2)
        self.signal_shutdown_finished.emit()
    # Automated capture only locates and confirms a cell. Any issued Capture
    # means the trap may be occupied even when optical recognition misses it.
    # Each Capture session ends holding the cell without automatically
    # releasing or starting another session. An explicit operator Run may
    # start again from a known valve state. Session IDs protect against
    # queued ROI results arriving after stop or restart.
    def _pause_auto_capture(self, confirmed=False):
        self._auto_mode = 0
        self._auto_state = "held"
        self._cell_held = True
        self._cell_confirmed = bool(confirmed)
        session_id = self._auto_session_id
        self.signal_set_auto_processing_way.emit(session_id, -1)
        self.signal_auto_capture_held.emit(session_id, self._cell_confirmed, not self._cell_pressure_uncertain)

    @pyqtSlot(int, int)
    def slot_set_auto_session(self, session_id, mode):
        if self._stopping:
            return
        session_id = int(session_id)
        with self._admission_lock:
            if not self._auto_session_is_current_for_admission(session_id):
                return
            accepted = self._accepting_new_rounds
        if self._auto_session_id is not None and session_id <= self._auto_session_id:
            return
        self._auto_session_id = session_id
        if self._auto_sort_session is not None:
            # A finite pulse already issued may finish, but no further pulse
            # or ROI stage can start for the cancelled session.
            self._auto_mode = 0
            self._auto_sort_cancel_id = session_id
            self.signal_set_auto_processing_way.emit(session_id, -1)
            if not self._auto_sort_pulse_pending:
                self._finish_auto_sort(session_id, "自动分选已停止")
            return
        self._auto_mode = 0
        if int(mode) == 3:
            if self._capture_pulse_pending:
                self._finish_auto_sort(session_id, "捕获脉冲尚未结束")
                return
            if not accepted or not self._cell_held or self._manual_release_pending or self._cell_pressure_uncertain:
                self._finish_auto_sort(session_id, "当前没有可分选的保持细胞，或 MCU 尚未就绪")
                return
            self._manual_command_generation += 1  # cancel a prior capture's delayed buffer clear
            self._auto_mode = 3
            self._auto_sort_session = session_id
            self._auto_state = "await_release_roi"
            self.signal_set_auto_processing_way.emit(session_id, 2)
            return
        # Held/unknown optical confirmation is not a fault. For a fresh
        # explicitly admitted Run, keep the held state until a new Capture
        # is actually issued; a Stop before any hit can still return to it.
        can_run = (int(mode) in (1, 2) and accepted and not self._manual_release_pending
                   and not self._capture_pulse_pending and not self._cell_pressure_uncertain)
        if not can_run:
            if self._cell_held:
                self._pause_auto_capture(self._cell_confirmed)
                return
            self._auto_state = "idle"
            self.signal_set_auto_processing_way.emit(session_id, -1)
            self.signal_auto_run_finished.emit(session_id)
            return
        self._auto_mode = int(mode)
        self._auto_state = "await_capture"
        self.signal_set_auto_processing_way.emit(session_id, 0)

    @pyqtSlot(int, int, int)
    def slot_finish_auto_ROI_processing(self, session_id, imageProcessing_way, finish_state):
        with self._admission_lock:
            if not self._auto_session_is_current_for_admission(session_id):
                return
        if (self._stopping or self._auto_session_id != session_id
                or self._auto_mode not in (1, 2, 3)):
            return
        if self._auto_mode == 3:
            self._handle_auto_sort_result(session_id, imageProcessing_way, finish_state)
            return
        if imageProcessing_way == 0 and self._auto_state == "await_capture":
            # Advance before capture so duplicate results cannot fire twice.
            self._auto_state = "await_trap"
            if not self._trigger_capture(session_id=session_id):
                if self._cell_held:
                    self._pause_auto_capture(False)
                    return
                self._auto_state = "idle"
                self._auto_mode = 0
                self.signal_set_auto_processing_way.emit(session_id, -1)
                self.signal_auto_run_finished.emit(session_id)
                return
            self._cell_held = True
            self._cell_confirmed = False
            self.signal_set_auto_processing_way.emit(session_id, 1)
        elif imageProcessing_way == 1 and self._auto_state == "await_trap":
            # No trapBalance / Function / automatic release or sorting timer.
            self._pause_auto_capture(finish_state == 1)
        # Capture sessions never act on Function or sorting ROI results.

    def _auto_sort_stage_is_current(self, session_id, stage):
        with self._admission_lock:
            admitted = self._accepting_new_rounds and self._auto_session_is_current_for_admission(session_id)
        return (admitted and not self._stopping and self._auto_mode == 3
                and self._auto_session_id == session_id
                and self._auto_sort_session == session_id and self._auto_state == stage)

    def _finish_auto_sort(self, session_id, message):
        self._auto_mode = 0
        self._auto_state = "held" if self._cell_held else "idle"
        self._auto_sort_session = None
        self._auto_sort_cancel_id = None
        self._reset_auto_sort_pulse_guards()
        self.signal_set_auto_processing_way.emit(session_id, -1)
        self.signal_auto_sort_finished.emit(
            session_id, self._cell_held, self._cell_held and not self._cell_pressure_uncertain, message)

    def _reset_auto_sort_pulse_guards(self):
        self._auto_sort_pending_pulses.clear()
        self._auto_sort_pulse_pending = False
        self._auto_sort_terminal_message = None

    def _finish_after_auto_sort_pulses(self, session_id, message):
        """Stop recognition now, but keep controls locked through sent pulses.

        These host deadlines are not a firmware ACK or proof of independent
        valve timers. A following mask command may replace its predecessor.
        """
        self._auto_state = "sort_finishing"
        self._auto_sort_terminal_message = message
        if self._auto_sort_pulse_pending:
            self.signal_set_auto_processing_way.emit(session_id, -1)
        else:
            self._finish_auto_sort(session_id, message)

    def _handle_auto_sort_result(self, session_id, way, state):
        if way == 2 and state == 0 and self._auto_sort_stage_is_current(session_id, "await_release_roi"):
            self._start_auto_sort_pulse(session_id, MCU_CMD_RELEASE, self.releaseTime)
        elif way == 3 and self._auto_sort_stage_is_current(session_id, "await_sort_roi"):
            if state == 1:
                self._start_auto_sort_pulse(session_id, MCU_CMD_SORT, self.sortTime)
            else:
                self._finish_after_auto_sort_pulses(session_id, "Sort ROI 未检出目标细胞，已结束分选")
        elif way == 4 and self._auto_sort_stage_is_current(session_id, "await_collected_roi"):
            message = "分选完成，Collected ROI 已检出" if state == 1 else "Sort 脉冲完成，Collected ROI 未检出"
            self._finish_after_auto_sort_pulses(session_id, message)

    def _start_auto_sort_pulse(self, session_id, command, duration_ms):
        is_release = command == MCU_CMD_RELEASE
        expected_stage = "await_release_roi" if is_release else "await_sort_roi"
        if not self._auto_sort_stage_is_current(session_id, expected_stage):
            return
        stage = "release_pulse" if is_release else "sort_pulse"
        operation = "Release" if is_release else "Sort"
        self._auto_state = stage  # consume this result before submitting a command
        duration_ms = int(duration_ms)
        if not 1 <= duration_ms <= MCU_MAX_TIMED_MS:
            self._finish_after_auto_sort_pulses(session_id, f"{operation} 时长超出定时脉冲范围")
            return
        frame = self._mcu_frame(command, duration_ms)
        sent = self._write_timed_frame(frame, session_id, stage)
        if sent is None:
            return
        if not sent:
            # Partial/failed writes do not establish a known valve or cell state.
            self._cell_held = True
            self._cell_confirmed = False
            self._cell_pressure_uncertain = True
            self._finish_after_auto_sort_pulses(session_id, f"{operation} 指令未确认：{self._last_frame_error}")
            return
        self._auto_sort_pending_pulses.add(stage)
        self._auto_sort_pulse_pending = True

        def finish_pulse():
            self._auto_sort_pending_pulses.discard(stage)
            self._auto_sort_pulse_pending = bool(self._auto_sort_pending_pulses)
            if is_release:
                # A failed later Sort may leave valve state uncertain. A prior
                # Release timer must not overwrite that fault.
                if not self._cell_pressure_uncertain:
                    self._cell_held = False
                    self._cell_confirmed = False
                self.signal_closeVideoSavingModel.emit()
            elif self._auto_sort_stage_is_current(session_id, stage):
                self._auto_state = "await_collected_roi"
                self.signal_set_auto_processing_way.emit(session_id, 4)

            # Short Sort can finish before Release's nominal deadline. No
            # earlier timer may clear the later one or unlock the GUI.
            if not self._auto_sort_pulse_pending:
                if self._auto_sort_cancel_id is not None:
                    message = self._auto_sort_terminal_message or "自动分选已停止"
                    self._finish_auto_sort(self._auto_sort_cancel_id, message)
                elif (self._auto_sort_terminal_message is not None
                      and self._auto_sort_stage_is_current(session_id, "sort_finishing")):
                    self._finish_auto_sort(session_id, self._auto_sort_terminal_message)

        self._schedule(duration_ms, finish_pulse)
        if is_release:
            # No unnecessary Release-width blind window: after the full FB
            # frame has drained on the host, arm Sort ROI immediately. The
            # camera's epoch changes here, rejecting earlier ROI snapshots.
            # F7 may replace FB physically; we do not infer concurrent
            # firmware timers from host-side serial writes.
            if self._auto_sort_stage_is_current(session_id, stage):
                self._auto_state = "await_sort_roi"
                self.signal_set_auto_processing_way.emit(session_id, 3)
            self.signal_sendTriggerforVideoSaving.emit()

    @pyqtSlot(int, int)
    def slot_finish_ROI_processing(self, imageProcessing_way, finish_state):
        # An untagged ROI result cannot authorize any valve command.
        # Use the session-qualified slot_finish_auto_ROI_processing instead.
        return

    @pyqtSlot(dict)
    def slot_MCU_updata_receive_parameter(self, para):
        self.runModel           = int(para["runModel"]) # 0:停止; 1:单次捕获; 2:连续捕获; 3:保持细胞自动分选
        print(f" self.runModel={self.runModel}")
        # 当trigger Control模块发生变化时接收其数据 (此时全是 1ms 单位)
        self.captureTime        = int(para["spb_triggerCapture_time"])
        self.releaseTime        = int(para["spb_triggerRelease_time"])
        self.sortTime           = int(para.get("spb_triggerSort_time", 1))
        self.functionTime = int(para["spb_triggerFunction_time"])

        self.send_data_capture  = self._mcu_frame(MCU_CMD_CAPTURE, self.captureTime)
        self.send_data_release  = self._mcu_frame(MCU_CMD_RELEASE, self.releaseTime)

        self.trapFrames = para["trapFrames"]
        self.trapBalance_Time = para["trapBalance_Time"]
        self.isTarget = para.get("isTarget", False)
 
    def _begin_manual_pressure_action(self):
        self._manual_command_generation += 1
        self._capture_pulse_pending = False
        self._auto_mode = 0
        self._auto_state = "held" if self._cell_held else "idle"
        return self._manual_command_generation

    def _schedule_manual(self, delay_ms, generation, callback):
        def guarded():
            if self._manual_command_generation == generation:
                callback()
        self._schedule(delay_ms, guarded)

    @pyqtSlot()
    def slot_btn_triggerCapture(self):
        if self._manual_release_pending or self._auto_sort_session is not None or self._cell_pressure_uncertain:
            return False
        if self._trigger_capture(manual=True):
            self._cell_held = True
            self._cell_confirmed = False
            self._auto_state = "held"
            return True
        return False

    def _trigger_capture(self, manual=False, session_id=None):
        # 关窗准入：短锁里只查标志，接受就放开短锁、照原来的代码执行；不接受就什么都不发
        with self._admission_lock:
            accepted = self._accepting_new_rounds and (
                manual or (
                    session_id is not None and
                    self._auto_session_is_current_for_admission(session_id)
                )
            )
        if not accepted:
            print("关窗已开始，不再接受新一轮 Capture：不发背景更新、不写串口、不发录像触发")
            return False
        if manual:
            self._begin_manual_pressure_action()
        try:
            self.signal_sCMOS_BgUpdata_captureTrigger.emit()
            print("发送了sCMOSbgtrigger")
        except Exception as e:
            print(f"sCMOS背景提取错误: {str(e)}")    
            
        if not self._write_mcu_frame(self.send_data_capture):
            # A failed or partial write does not establish an empty trap.
            self._cell_held = True
            self._cell_confirmed = False
            self._cell_pressure_uncertain = True
            self._auto_mode = 0
            self._auto_state = "held"
            if manual:
                self._manual_pressure_failed("Capture")
            return False
        self.signal_sendTriggerforVideoSaving.emit()
        self._cell_pressure_uncertain = False
        self._capture_pulse_pending = True
        self.signal_capture_pulse_started.emit()

        # 延时: 1ms单位，直接作为毫秒使用
        delay_ms = int(self.captureTime)
        generation = self._manual_command_generation
        pending_count = getattr(self.MCUSerialPort, "bytesToWrite", None)
        wait_full_duration_after_drain = callable(pending_count) and pending_count() > 0

        # 回调函数：延时结束后执行
        def finish_capture():
            nonlocal wait_full_duration_after_drain
            port = self.MCUSerialPort
            pending = getattr(port, "bytesToWrite", None)
            if wait_full_duration_after_drain or (callable(pending) and pending() > 0):
                # Capture may have been queued late. Never truncate its bytes;
                # wait the full pulse duration after the delayed host drain.
                if self._write_timed_frame():
                    wait_full_duration_after_drain = False
                    self._schedule_manual(delay_ms, generation, finish_capture)
                else:
                    self._capture_pulse_pending = False
                    self._manual_pressure_failed("Capture")
                    if not manual and self._auto_session_id == session_id:
                        self._pause_auto_capture(False)
                return
            self._capture_pulse_pending = False
            self.signal_btn_triggerCapture_finish.emit()

        # 🚀 使用高精度非阻塞定时器
        self._schedule_manual(delay_ms, generation, finish_capture)
        return True

    def _manual_pressure_failed(self, operation):
        self._manual_release_pending = False
        self._capture_pulse_pending = False
        self._cell_held = True
        self._cell_confirmed = False
        self._cell_pressure_uncertain = True
        self._auto_mode = 0
        self._auto_state = "held"
        self.isReleaseSaveVedio = False
        self.signal_manual_pressure_failed.emit(
            f"{operation}: {self._last_frame_error or 'serial command failed'}"
        )

    @pyqtSlot()
    def slot_btn_triggerRelease(self):
        if self._manual_release_pending or self._auto_sort_session is not None:
            return
        generation = self._begin_manual_pressure_action()
        self._manual_release_pending = True
        #专为手动保存使用
        if not self._write_mcu_frame(self.send_data_release):
            self._manual_pressure_failed("Release")
            return
        self.signal_sendTriggerforVideoSaving.emit()

        delay_ms = int(self.releaseTime)

        def finish_manual_release():
            self._manual_release_pending = False
            self._cell_held = False
            self._cell_confirmed = False
            self._cell_pressure_uncertain = False
            self._auto_state = "idle"
            self.signal_btn_triggerRelease_finish.emit()
            self.isReleaseSaveVedio = False

        self._schedule_manual(delay_ms, generation, finish_manual_release)
           

    # Function阶段只等待functionTime, 不发送任何单片机串口指令。
    @pyqtSlot()
    def slot_btn_triggerFunction(self):
        # 仅等待functionTime，不做硬件trigger
        self._schedule(self.functionTime, self._finish_function_trigger)

    def _finish_function_trigger(self):
        """function等待结束后发送回主线程手动判定是否为目标细胞，勾选框决定的"""
        self.signal_btn_triggerFunction_finish.emit()


    #手动长时间清洗管道
    @pyqtSlot()
    def slot_btn_rinseChannelCapture(self):
        """长时间的给压力"""
        if self._auto_sort_session is not None:
            return
        self._write_mcu_frame(self._mcu_frame(MCU_CMD_CAPTURE, MCU_TIME_CONTINUOUS))
        self._schedule_manual(100, self._manual_command_generation, self._clear_serial)
    @pyqtSlot()
    def slot_btn_rinseChannelRelease(self):
        """长时间的给压力"""
        if self._auto_sort_session is not None:
            return
        self._write_mcu_frame(self._mcu_frame(MCU_CMD_RELEASE, MCU_TIME_CONTINUOUS))
        self._schedule_manual(100, self._manual_command_generation, self._clear_serial)
    @pyqtSlot()
    def slot_btn_rinseChannelSort(self):
        """长时间的给压力"""
        if self._auto_sort_session is not None:
            return
        self._write_mcu_frame(self._mcu_frame(MCU_CMD_SORT, MCU_TIME_CONTINUOUS))
        self._schedule_manual(100, self._manual_command_generation, self._clear_serial)

    @pyqtSlot()
    def slot_btn_rinseChannelReleaseSort(self):
        """长时间的给压力"""
        if self._auto_sort_session is not None:
            return
        self._write_mcu_frame(self._mcu_frame(MCU_CMD_RELEASE_SORT, MCU_TIME_CONTINUOUS))
        self._schedule_manual(100, self._manual_command_generation, self._clear_serial)

    @pyqtSlot()
    def slot_btn_rinseChannel_OFF(self):
        if self._auto_sort_session is not None:
            session_id = self._auto_session_id
            self._generation += 1
            self._cell_held = True
            self._cell_confirmed = False
            self._cell_pressure_uncertain = True
            self._finish_auto_sort(session_id, "自动分选已停止，已请求 OFF")
        self._write_mcu_frame(self._mcu_frame(MCU_CMD_OFF, MCU_TIME_CONTINUOUS))
        self._schedule_manual(100, self._manual_command_generation, self._clear_serial)

    def _clear_serial(self):
        if self.MCUSerialPort is not None and not self._stopping:
            self.MCUSerialPort.clear()

class MCUTriggerThread(QThread):
    def __init__(self):
        super().__init__()  # 正确初始化父类QThread
        self.worker = MCUTriggerWorker()
        self.worker.moveToThread(self)
        # worker 在自己的线程完成串口关闭后直接请求 QThread 退出，避免 queued
        # quit 在关闭阶段因事件循环已被占用而迟迟不执行。
        self.worker.signal_shutdown_finished.connect(self.quit, Qt.DirectConnection)
        self._stop_requested = False
    
    def start(self):
        if self.isRunning():
            return
        self._stop_requested = False
        super().start()
    
    def stop(self, wait=False, timeout_ms=2000):
        """在线程内部关闭串口；默认异步，避免 GUI 直接访问 QSerialPort。"""
        if not self.isRunning():
            return True
        if not self._stop_requested:
            self._stop_requested = True
            self.worker.close_admission()
            QMetaObject.invokeMethod(self.worker, "slot_shutdown", Qt.QueuedConnection)
        if wait:
            return bool(self.wait(max(0, int(timeout_ms))))
        return True
