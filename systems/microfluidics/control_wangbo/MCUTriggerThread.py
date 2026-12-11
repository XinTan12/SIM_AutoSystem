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
    signal_forDelaySort =   pyqtSignal() #专门用于延迟筛选防止单片机报错使用的。
    '''创建Trigger按钮的信号'''
    
    signal_btn_triggerCapture_finish = pyqtSignal()
    signal_btn_triggerSort_finish    = pyqtSignal()
    signal_btn_triggerRelease_finish = pyqtSignal()
    signal_btn_triggerFunction_finish    = pyqtSignal()
    signal_btn_triggerReleaseSort_finish             = pyqtSignal()
    signal_closeVideoSavingModel     = pyqtSignal()
    signal_sCMOS_enterImageProcessor = pyqtSignal() #发送信号后分析的是当前索引的前一张图像

    """++++++++++++没有实际的槽函数+++++++++++++"""# SIM筛选信号 
    signal_SIM_worker = pyqtSignal()
    # 控制ROI图像分析模式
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

    @staticmethod
    def _mcu_frame(command, duration_ms):
        duration_ms = int(duration_ms)
        if duration_ms > MCU_MAX_TIMED_MS:
            duration_byte = MCU_TIME_CONTINUOUS
        else:
            duration_byte = max(0, duration_ms)
        return bytes([command, duration_byte])

    def _write_mcu_frame(self, frame):
        with self.lock:
            if self._stopping or self.MCUSerialPort is None:
                return
            self.MCUSerialPort.clear()
            self.MCUSerialPort.write(frame)
            self.MCUSerialPort.flush()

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
            # 先作废还没到点的定时步骤，再发 OFF，然后照原来的顺序关闭
            self._send_off_before_close("手动断开")
            self.MCUPort_state = 0
            self._close_serial_port()
            self.signal_btn_portConnect_MCU_state.emit(2)

    @pyqtSlot()
    def slot_shutdown(self):
        """在 MCU worker 线程内关闭串口并终止所有迟到定时器。"""
        self._generation += 1
        # 先作废还没到点的定时步骤，再发 OFF（必须在置 _stopping 之前），然后照原来的顺序关闭
        self._send_off_before_close("停止")
        self._stopping = True
        was_open = self.MCUPort_state == 1
        self.MCUPort_state = 0
        self._close_serial_port()
        if was_open:
            self.signal_btn_portConnect_MCU_state.emit(2)
        self.signal_shutdown_finished.emit()
    """+++++++++++++++++++++++++++++++++++++++++++
                细胞筛选的主要逻辑
    0. 分析Cell flow through ROI中Capture ROI 返回为目标细胞的结果时(只有一个目标形状的细胞在cell flow through ROI 中的 capture ROI) 》开启capture trigger,并发送sCMOS背景更新信号》等待目标捕获间隔时间后启动trapped ROI分析
    1. trapped ROI 检测：
        无细胞:
            单次筛选:关闭筛选,状态设为-1
            连续筛选:捕获失败,直接开启release trigger,并重回步骤0, 进行下一轮的细胞捕获
        有细胞:成功捕获,启动Function等待；Function只作为等待时间,不向单片机发送指令。
    7. 可以通过控制判断条件实现类似手动的全细胞筛选或者放弃
        目标细胞:状态设为2,进行Release ROI分析
        非目标细胞:
            单次筛选:关闭筛选,状态设置为-1
            连续筛选:直接开启release trigger,并重回步骤0, 进行下一轮的细胞捕获
    2.  Release ROI检测,实际检测是的cell flow trough
        无细胞时复用手动Rel+Sort按钮时序：先长时Release, 再在releaseTime后切到Release+Sort,
        Release+Sort真正发出后将状态设为4 (跳过Sort ROI,直接到Collected ROI)
    4. collected ROI 分析,检测目标帧数内是否出现细胞
        单次筛选:
            状态设置为-1
        连续筛选:
            重回状态0,进行下一轮细胞捕获。
    +++++++++++++++++++++++++++++++++++++++++++"""
    @pyqtSlot(int,int)
    def slot_finish_ROI_processing(self,imageProcessing_way,finish_state):
        if imageProcessing_way == 0: # 得到Capture ROI的结果
            if not self.slot_btn_triggerCapture():
                # 关窗已开始、这一轮没有接单：不启动 trapped ROI 识别
                return
            # 立即启动trapped ROI检测，在spb_trapFrames设定的帧数内识别细胞
            self.signal_setImageProcessingWay_MCUThread.emit(1)
        elif imageProcessing_way == 1:# 得到trapped ROI的结果
            if finish_state == 1: #捕获成功，有细胞出现
                # 延迟trapBalance_Time后再进入function等待
                self._schedule(self.trapBalance_Time, self.slot_btn_triggerFunction)
                print(f"trap成功，延迟{self.trapBalance_Time}ms后启动Function等待")
            else: #没有出现细胞
                if self.runModel == 2: #连续筛选
                    self.triggerRelease_autoVersion() # 释放trap
                    self._schedule(20, lambda:self.signal_setImageProcessingWay_MCUThread.emit(0) ) # 间隔20ms后再重新回到capture ROI的图像处理
                    print(f"连续筛选未发现trapped 细胞 返回 capture 细胞识别了")
                else: #单次筛选
                    # 单次模式下 trapped ROI 未识别到细胞时，直接停止，不发送 release。
                    self.signal_setImageProcessingWay_MCUThread.emit(-1) #关闭ROI筛选
                    self.signal_close_btn_runScreenCell_single_function.emit() #关闭单次筛选
        elif imageProcessing_way == 7: #返回的是function处理后的结果
            # -1:非目标细胞; 0:非目标细胞,miss了; 1:目标细胞
            if finish_state == 1: # 目标细胞
                #进行目标细胞释放前,Release ROI区域分析工作
                self.signal_setImageProcessingWay_MCUThread.emit(2)
            elif finish_state == -1: # 非目标细胞
                if self.runModel == 2: #连续筛选
                    self.isReleaseSaveVedio = True #空释放的时候不需要录像
                    self.triggerRelease_autoVersion() # 释放trapped
                    self._schedule(20, lambda:self.signal_setImageProcessingWay_MCUThread.emit(0) ) # 间隔20ms后再重新回到capture ROI的图像处理
                else: #单次筛选
                    self.isReleaseSaveVedio = True
                    self.triggerRelease_autoVersion() # 释放trapped细胞
                    self.signal_setImageProcessingWay_MCUThread.emit(-1) #关闭ROI筛选
                    self.signal_close_btn_runScreenCell_single_function.emit() #关闭单次筛选
            elif finish_state == 0: #miss了,未检测到细胞
                if self.runModel == 2: #连续筛选
                    self.isReleaseSaveVedio = True
                    self.triggerRelease_autoVersion() # 释放trapped
                    self._schedule(20, lambda:self.signal_setImageProcessingWay_MCUThread.emit(0) ) # 间隔20ms后再重新回到capture ROI的图像处理
                else: #单次筛选
                    self.isReleaseSaveVedio = True
                    self.triggerRelease_autoVersion() # 释放trapped细胞
                    self.signal_setImageProcessingWay_MCUThread.emit(-1) #关闭ROI筛选
                    self.signal_close_btn_runScreenCell_single_function.emit() #关闭单次筛选        
        elif imageProcessing_way == 2: # Release ROI判断,只有无细胞时才会促发这个判断
            #目标细胞: 复用手动Rel.+Sort按钮的时序
            #先长时Release, 再在releaseTime后切到Release+Sort
            self.isReleaseSaveVedio = True
            self.slot_btn_triggerReleaseSort()
            self._schedule(
                int(self.releaseTime) + 1,
                lambda: self.signal_setImageProcessingWay_MCUThread.emit(4),
            ) # Release+Sort真正发出后再开启Collected ROI筛选
        elif imageProcessing_way == 4: # Collected ROI分析完成
            if self.runModel == 2: #连续筛选的情况
                self.signal_setImageProcessingWay_MCUThread.emit(0) # 回到Trapped ROI的筛选
            else: #单次筛选
                self.signal_close_btn_runScreenCell_single_function.emit() #关闭单次筛选
        else:
            print(f"完成ROI分析的显示错误: {str(imageProcessing_way)}")


    @pyqtSlot(dict)
    def slot_MCU_updata_receive_parameter(self, para):
        self.runModel           = int(para["runModel"]) # 0:非筛选模式; 1:单次筛选; 2:连续筛选
        print(f" self.runModel={self.runModel}")
        # 当trigger Control模块发生变化时接收其数据 (此时全是 1ms 单位)
        self.captureTime        = int(para["spb_triggerCapture_time"])
        self.releaseTime        = int(para["spb_triggerRelease_time"])
        self.releaseSortTime    = int(para["spb_triggerReleaseSort_time"])
        self.functionTime = int(para["spb_triggerFunction_time"])

        self.send_data_capture  = self._mcu_frame(MCU_CMD_CAPTURE, self.captureTime)
        self.send_data_release  = self._mcu_frame(MCU_CMD_RELEASE, self.releaseTime)
        self.send_data_releaseSort = self._mcu_frame(MCU_CMD_RELEASE_SORT, self.releaseSortTime)

        self.trapFrames = para["trapFrames"]
        self.trapBalance_Time = para["trapBalance_Time"]
        self.isTarget = para.get("isTarget", False)
 
    @pyqtSlot()
    def slot_btn_triggerCapture(self):
        # 关窗准入：短锁里只查标志，接受就放开短锁、照原来的代码执行；不接受就什么都不发
        with self._admission_lock:
            accepted = self._accepting_new_rounds
        if not accepted:
            print("关窗已开始，不再接受新一轮 Capture：不发背景更新、不写串口、不发录像触发")
            return False
        try:
            self.signal_sCMOS_BgUpdata_captureTrigger.emit()
            print("发送了sCMOSbgtrigger")
        except Exception as e:
            print(f"sCMOS背景提取错误: {str(e)}")    
            
        self._write_mcu_frame(self.send_data_capture)
        self.signal_sendTriggerforVideoSaving.emit()

        # 延时: 1ms单位，直接作为毫秒使用
        delay_ms = int(self.captureTime)

        # 回调函数：延时结束后执行
        def finish_capture():
            self.MCUSerialPort.clear()
            self.signal_btn_triggerCapture_finish.emit()

        # 🚀 使用高精度非阻塞定时器
        self._schedule(delay_ms, finish_capture)
        return True

    @pyqtSlot()
    def triggerRelease_autoVersion(self): 
        # 专为自动保存使用
        self._write_mcu_frame(self.send_data_release)

        delay_ms = int(self.releaseTime)

        def finish_release():
            self.signal_btn_triggerRelease_finish.emit()
            self.signal_closeVideoSavingModel.emit()
            self.isReleaseSaveVedio = False

        if self.isReleaseSaveVedio:
            self.signal_sendTriggerforVideoSaving.emit()
            
        self._schedule(delay_ms, finish_release)


    @pyqtSlot()
    def slot_btn_triggerRelease(self): 
        #专为手动保存使用
        self._write_mcu_frame(self.send_data_release)
        self.signal_sendTriggerforVideoSaving.emit()

        delay_ms = int(self.releaseTime)

        def finish_manual_release():
            self.signal_btn_triggerRelease_finish.emit()
            self.isReleaseSaveVedio = False

        self._schedule(delay_ms, finish_manual_release)
           

    @pyqtSlot()
    def triggerReleaseSort_autoVersion(self):
        self._write_mcu_frame(self.send_data_releaseSort)

        delay_ms = int(self.releaseSortTime)

        def finish_releaseSort():
            self.signal_btn_triggerReleaseSort_finish.emit()
            self.signal_closeVideoSavingModel.emit()
            self.isReleaseSaveVedio = False

        if self.isReleaseSaveVedio:
            self.signal_sendTriggerforVideoSaving.emit()

        self._schedule(delay_ms, finish_releaseSort)

    @pyqtSlot()
    def slot_btn_triggerReleaseSort(self):
        """R&S触发：先发送长时Release（时长=release+releaseSort），确保释放阀在整段过程中保持打开。
        releaseTime后发送ReleaseSort，MCU中断上一条Release指令，转为Release+Sort模式。"""
        combined_release_time = self.releaseTime + self.releaseSortTime
        combined_release_bytes = self._mcu_frame(MCU_CMD_RELEASE, combined_release_time)
        self._write_mcu_frame(combined_release_bytes)

        self.signal_sendTriggerforVideoSaving.emit()

        def finish_release():
            self.signal_btn_triggerRelease_finish.emit()
            self.signal_closeVideoSavingModel.emit()

            self._write_mcu_frame(self.send_data_releaseSort)

            def finish_releaseSort():
                self.signal_btn_triggerReleaseSort_finish.emit()
                self.isReleaseSaveVedio = False

            self._schedule(int(self.releaseSortTime), finish_releaseSort)

        self._schedule(int(self.releaseTime), finish_release)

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
        self._write_mcu_frame(self._mcu_frame(MCU_CMD_CAPTURE, MCU_TIME_CONTINUOUS))
        self._schedule(100, self._clear_serial)
    @pyqtSlot()
    def slot_btn_rinseChannelRelease(self):
        """长时间的给压力"""
        self._write_mcu_frame(self._mcu_frame(MCU_CMD_RELEASE, MCU_TIME_CONTINUOUS))
        self._schedule(100, self._clear_serial)
    @pyqtSlot()
    def slot_btn_rinseChannelSort(self):
        """长时间的给压力"""
        self._write_mcu_frame(self._mcu_frame(MCU_CMD_SORT, MCU_TIME_CONTINUOUS))
        self._schedule(100, self._clear_serial)

    @pyqtSlot()
    def slot_btn_rinseChannelReleaseSort(self):
        """长时间的给压力"""
        self._write_mcu_frame(self._mcu_frame(MCU_CMD_RELEASE_SORT, MCU_TIME_CONTINUOUS))
        self._schedule(100, self._clear_serial)

    @pyqtSlot()
    def slot_btn_rinseChannel_OFF(self):
        self._write_mcu_frame(self._mcu_frame(MCU_CMD_OFF, MCU_TIME_CONTINUOUS))
        self._schedule(100, self._clear_serial)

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
            QMetaObject.invokeMethod(self.worker, "slot_shutdown", Qt.QueuedConnection)
        if wait:
            return bool(self.wait(max(0, int(timeout_ms))))
        return True
