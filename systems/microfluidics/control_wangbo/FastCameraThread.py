import time
from PyQt5.QtCore import QObject, pyqtSignal, QThread, pyqtSlot, Qt
from datetime import datetime
import mvsdk
import cv2
import numpy as np
import math
import os
import platform
import queue
import threading
from concurrent.futures import ThreadPoolExecutor
from threading import Lock
from PublicClassCamera import RingBuffer,TriggerBuffer,VideoSaver

class FastCameraWorker(QObject):
    #信号（signal）定义在发送类中，而槽函数定义在接收类（signal）中，然后在适当的地方进行信号和槽的连接。
    signal_send_FastCameraFrameIndex_FPS = pyqtSignal(int,int)    # 发送显示图像的索引，及帧率  
    signal_fastCmameraScan_QThread      = pyqtSignal(object)     # 定义接受相机参数的信号（名称、曝光时间、帧率、ROI(待定)）
    signal_triggerReady                 = pyqtSignal(list,int,str)  # 需要保存图像的索引,当前帧率,最大灰度值,保存类型
    signal_sendImageProcessorIndex      = pyqtSignal(int, int)   # 用于图像处理分析ROI区域细胞的时候，发给图像处理线程 和
    signal_sendImageProcessorFrame      = pyqtSignal(int, object, int, object)  # 索引、帧快照、时间戳、处理代次
    signal_cameraSnapshot               = pyqtSignal(object, int)   # 在保存线程中异步保存单帧图像
    signal_sendFastCameraFrameSnapshot  = pyqtSignal(object, int)   # GUI latest-frame-wins 显示快照
    signal_finished                    = pyqtSignal()
    def __init__(self, camera_para,ring_buffer, processing_token_reader=None):
        super().__init__()
        self.camera_info    = camera_para["camera_info"]           # 相机设备信息
        self.exposure_time  = camera_para["exposure_time"] * 1000  # 曝光时间(ms)
        self.ROI_Hight      = camera_para["pixel_height"]          # 相机的ROI高
        self.ROI_Width      = camera_para["pixel_width"]           # 相机的ROI宽
        self.frameRate      = camera_para["frameRate"]             # 相机帧率
        self.cameraGain     = camera_para["cameraGain"]            # 相机增益
        self.maxGray        = 40000 #这个在main文件中直接设置   
        self.ring_buffer    = ring_buffer            # 环形缓冲区实例
        self.trigger_buffer = TriggerBuffer(camera_para["pre_trigger"], camera_para["post_trigger"])    # 触发缓冲区
        self.hCamera        = None                   # 相机句柄
        self.running        = False                  # 运行标志
        self._stop_event    = threading.Event()
        self._cleanup_lock  = threading.Lock()
        self._cleanup_done  = False
        self._camera_playing = False
        self.frame_buffer   = None
        self.frame_count    = 0                      # 帧计数器
        self.cameraSnap_state = False                # 相机保存单张图片，直接在程序中运行，会影响帧率
        self.enterImageProcessor_state = False       # 开启图像处理的线程
        self._processing_token_reader = processing_token_reader

    @pyqtSlot(int)
    def slot_updataFastCamera_maxGray(self,maxGray):
        self.maxGray = maxGray
        print(f"maxGray = {maxGray}")

    def camera_snap(self,index,average_fps):
        """把单帧保存请求交给保存线程，避免阻塞采集循环。"""
        frame = self.ring_buffer.get_frame(int(index))
        if frame is not None:
            self.signal_cameraSnapshot.emit(np.array(frame, copy=True), int(average_fps))
        self.cameraSnap_state = False

    def prepare_for_start(self):
        """清理一次性启动状态；停止请求不会在 ``run`` 中被覆盖。"""
        self._stop_event.clear()
        self.running = False
        self._cleanup_done = False

    def stop(self):
        self._stop_event.set()
        self.running = False

    def run(self):
        """主采集循环"""
        try:
            if self._stop_event.is_set():
                return
            # 初始化相机
            self.hCamera = mvsdk.CameraInit(self.camera_info, -1, -1)
            if self._stop_event.is_set():
                return
            # 获取相机参数
            cap = mvsdk.CameraGetCapability(self.hCamera)
            #设置相机
            camera_max_width = cap.sResolutionRange.iWidthMax
            offSet_width     = int((camera_max_width - self.ROI_Width)/2)
            camera_max_height = cap.sResolutionRange.iHeightMax
            offSet_height     = int((camera_max_height - self.ROI_Hight)/2)
            # 关键改变,设置输出格式从mono8变成了mono12
            #mvsdk.CameraSetIspOutFormat(self.hCamera, mvsdk.CAMERA_MEDIA_TYPE_MONO12)

            # 关键改变,设置输出格式从mono8变成了mono12
            ret_format = mvsdk.CameraSetIspOutFormat(self.hCamera, mvsdk.CAMERA_MEDIA_TYPE_MONO16)
            if ret_format != mvsdk.CAMERA_STATUS_SUCCESS:
                print(f"设置输出格式失败: 错误码={ret_format}")
                return

            # 配置相机参数
            mvsdk.CameraSetTriggerMode(self.hCamera, 0)  # 连续采集模式
            mvsdk.CameraSetAeState(self.hCamera, 0)      # 手动曝光
            mvsdk.CameraSetExposureTime(self.hCamera, self.exposure_time) # 曝光时间ms
            mvsdk.CameraSetAnalogGain(self.hCamera,self.cameraGain)       # 设置增益
            # 设置自定义分辨率
            custom_res = mvsdk.tSdkImageResolution()
            custom_res.iIndex = 0xFF  # 0xFF表示自定义分辨率
            custom_res.iVOffsetFOV = offSet_height  # 采集视场相对于Sensor最大视场左上角的水平偏移
            custom_res.iHOffsetFOV = offSet_width  # 采集视场相对于Sensor最大视场左上角的垂直偏移 
            custom_res.iWidthFOV = self.ROI_Width  # 采集视场的宽度 
            custom_res.iHeightFOV = self.ROI_Hight  # 采集视场的高度
            custom_res.iWidth = self.ROI_Width  # 相机最终输出的图像的宽度
            custom_res.iHeight = self.ROI_Hight  # 相机最终输出的图像的高度
            # 2. 设置分辨率
            ret = mvsdk.CameraSetImageResolution(self.hCamera, custom_res)
            if ret != mvsdk.CAMERA_STATUS_SUCCESS:
                print(f"设置失败！错误码：{ret}")
            # 3. 验证设置
            current_res = mvsdk.CameraGetImageResolution(self.hCamera)
            print(f"当前分辨率：{current_res.iWidth}x{current_res.iHeight}") 
            #帧率设置必须放在ROI后面才行
            mvsdk.CameraSetFrameRate(self.hCamera,self.frameRate)    # 设置FPS
            # 设置大传输包提升帧率（网络相机有效）
            mvsdk.CameraSetTransPackLen(self.hCamera, 1)  # 使用大包模式
            # 启用硬件加速
            mvsdk.CameraSetIspProcessor(self.hCamera, 1)  # 使用硬件ISP
            # 分配缓冲区，这里直接按照相机的最大分辨率来分配
            frame_buffer_size = self.ROI_Hight * self.ROI_Width * 2  #12bit必须用两个字节即16bit数据进行储存
            # 用来存放ISP输出的图像 # 备注：从相机传输到PC端的是RAW数据，在PC端通过软件ISP转为RGB数据（如果是黑白相机就不需要转换格式，但是ISP还有其它处理，所以也需要分配这个buffer）
            # 分配16位对齐的内存空间
            self.frame_buffer = mvsdk.CameraAlignMalloc(frame_buffer_size, 16)
            # 开始连续采集
            mvsdk.CameraPlay(self.hCamera)
            self._camera_playing = True
            if self._stop_event.is_set():
                return
            self.running = True
            last_FrameHead_TimeStamp = None  #帧头的时间戳 单位0.1ms
            frame_count = 0                  # 帧计数器
            sum_fps = 0                      # 累积帧率
            average_fps = 0                  # 平均帧率
            fps = 0.0                        # 首帧/坏时间戳时也保持可用
            while self.running and not self._stop_event.is_set():
                pRawData = None
                try:
                    if self._stop_event.is_set():
                        break
                    # 在等待 SDK 图像之前记录阶段，避免正在取图/处理的旧帧
                    # 在新 ROI 阶段开始后被误认为是该阶段的采集结果。
                    recognize_frame = self.enterImageProcessor_state
                    processing_token = (self._processing_token_reader()
                                        if recognize_frame and self._processing_token_reader is not None else None)
                    # 获取图像帧 FrameHead: 图像帧的元信息（例如宽度、高度、像素格式等）
                    pRawData, FrameHead = mvsdk.CameraGetImageBuffer(self.hCamera, 200)  
                    if self._stop_event.is_set():
                        break

                    # 处理图像数据（原始为MONO12格式）       

                    mvsdk.CameraImageProcess(self.hCamera, pRawData, self.frame_buffer, FrameHead)
                    #通知相机 SDK 释放与 pRawData 关联的内存资源。
                    #避免内存泄漏，确保程序运行稳定。

                    # linux下直接输出正的，不需要上下翻转
                    if platform.system() == "Windows":
                        mvsdk.CameraFlipFrameBuffer(self.frame_buffer, FrameHead, 1)
                    # 转换为16位无符号整型NumPy数组
                    # 注意：MONO12格式实际存储为16位，低12位有效
                    # 转换为numpy数组并# 将一维数组重塑为二维灰度图像

                    frame = np.frombuffer(
                        (mvsdk.c_ubyte * FrameHead.uBytes).from_address(self.frame_buffer),
                        dtype=np.uint16
                    ).reshape((FrameHead.iHeight, FrameHead.iWidth))

                    # 将数据放入环形缓冲区（保持原始16位格式）
                    current_pos    = self.ring_buffer.write_pos
                    self.ring_buffer.put(frame)

                    #获取当帧时间戳
                    current_FrameHead_TimeStamp = FrameHead.uiTimeStamp 

                    #如果开启基于图像识别的细胞筛选就发送当前帧索引给图像处理线程
                    if recognize_frame and self.enterImageProcessor_state and not self._stop_event.is_set():
                        self.signal_sendImageProcessorIndex.emit(current_pos,int(current_FrameHead_TimeStamp))
                        self.signal_sendImageProcessorFrame.emit(
                            int(current_pos), np.array(frame, copy=True), int(current_FrameHead_TimeStamp),
                            processing_token,
                        )
                    #通过进入视频保存按钮开始保存pre_trigger的index
                    if self.trigger_buffer.btn_videoSavingModel_state:
                        self.trigger_buffer.add_pre(current_pos)
                        #当trigger发生后（或点击saveVideo后）开始保存posttrigger的index
                        if self.trigger_buffer.triggered_state == True:
                            self.trigger_buffer.add_post(current_pos)
                            #如果get_trigger_data()的返回值不为空，即post_trigger保存完毕后，将其返回值赋值给indices，并执行下面的代码,将索引的列表发送出去（海象运算符）
                            if indices := self.trigger_buffer.get_trigger_data():
                                self.signal_triggerReady.emit(indices,average_fps, "avi")   
                                self.trigger_buffer.triggered_state = False #只有完成后才会变成False，所以重复调用slot_trigger_event没用
                        if self.cameraSnap_state:
                            self.camera_snap(current_pos,average_fps)
                    """添加图像处理算法"""
                    """"""
                    # 如果是第一帧，初始化时间戳
                    if last_FrameHead_TimeStamp is None:
                        last_FrameHead_TimeStamp = FrameHead.uiTimeStamp
                        continue  # 跳过第一帧，因为没有前一帧的时间差                    
                                               # 计算帧率              
                    delta_time = (current_FrameHead_TimeStamp - last_FrameHead_TimeStamp) / 10000  # 时间差（秒）
                    if delta_time > 0:
                        fps = 1 / delta_time  # 实际帧率
                        sum_fps = sum_fps + fps
                    last_FrameHead_TimeStamp = current_FrameHead_TimeStamp  # 更新上一次时间
                    frame_count += 1          # 增加帧计数
                    #print("开始运行了")
                    #发送ring_buffer的指针位置，用于ui界面显示图像,还发送相机的平均帧率，以40FPS的帧率显示
                    display_stride = max(1, math.ceil(max(float(fps), 1.0) / 40.0))
                    if frame_count % display_stride == 0:
                        average_fps = math.floor(sum_fps/frame_count)
                        self.signal_send_FastCameraFrameIndex_FPS.emit(current_pos,average_fps)
                        self.signal_sendFastCameraFrameSnapshot.emit(
                            np.array(frame, copy=True), int(average_fps)
                        )
                        sum_fps = 0
                        frame_count = 0
    
                except mvsdk.CameraException as e:
                    if e.error_code != mvsdk.CAMERA_STATUS_TIME_OUT:
                        print(f"采集错误: {e.message}")
                        break
                finally:
                    if pRawData is not None and self.hCamera is not None:
                        try:
                            mvsdk.CameraReleaseImageBuffer(self.hCamera, pRawData)
                        except Exception:
                            print("释放相机帧缓冲失败")
        finally: 
            self.fastCameraCleanup()
            self.signal_finished.emit()

    def fastCameraCleanup(self):
        with self._cleanup_lock:
            if self._cleanup_done:
                return
            self._cleanup_done = True
            frame_buffer = self.frame_buffer
            h_camera = self.hCamera
            camera_playing = self._camera_playing
            self.frame_buffer = None
            self.hCamera = None
            self._camera_playing = False
            self.running = False
        if camera_playing and h_camera:
            try:
                mvsdk.CameraStop(h_camera)
            except Exception as exc:
                print(f"停止相机采集失败: {exc}")
        if frame_buffer:
            try:
                mvsdk.CameraAlignFree(frame_buffer)
            except Exception as exc:
                print(f"释放相机图像缓冲失败: {exc}")
        if h_camera:
            try:
                mvsdk.CameraUnInit(h_camera)
            except Exception as exc:
                print(f"关闭相机失败: {exc}")
        
class ImageProcessor(QObject):
    """图像处理线程，用于分析细胞的数量"""
    signal_captureROICellNumber = pyqtSignal(int)  #发送捕获区的细胞数量
    """还没创建对应的槽函数,ui界面和SCM线程都要"""
    #第一个int:0->capture; 2->release; 3->sort 发送给单片机线程，单片机线程根据ROI区域做出相关trigger,只有这量个是直接发送给Trigger信号让其做判断的，目的是为了尽可能的快
    #第二个int专为Release ROIsort而生。0:无细胞;1:非目标细胞; 2:目标细胞
    #signal_startMCUTriggerFunction = pyqtSignal(int,int)
    signal_processedROIImage_for_view = pyqtSignal(object) # 一堆参数
    signal_finish_auto_ROI_processing = pyqtSignal(int, int, int)  # session, way, state
    signal_finishROIProcessing = pyqtSignal(int,int)  #发送是哪块ROI，及完成状态再结束ROI图像分析进程
    signal_saveMissEventVideo = pyqtSignal(int,int) #发送当前帧的索引（参数1）,需要保存的帧数（参数2）;只有trapped ROI分析和Collected ROI 分析需要判断是否保存missEvent视频
    signal_closeMissEventVideoSave = pyqtSignal() #关闭missEvent视频保存按钮

    def __init__(self,ring_buffer):
        super().__init__()
        self.ring_buffer = ring_buffer     # 需要传入实例化的环形缓冲
        self.imageProcessing_way = -1    # 0,1,2分别代表的时候处理Capture、Release和Sort 的ROI图像，-1代表停止
        # 创建背景图片
        self.Bg_frame = None

        self.currentIndex = 0 #用来显示当前帧的数字
        #图像处理调用的ROI
        self.cellArea = 0
        self.close_times = 2
        self.elapsed_times = []
        # 识别状态机包含计数器和 MCU 触发状态，单飞执行可以保持决策顺序；
        # 新帧只在算法忙时替换尚未执行的旧帧。
        self.executor = ThreadPoolExecutor(max_workers=1)
        # 采集线程可能远快于 ROI 算法。队列只保留一个尚未提交的最新索引，
        # 避免旧版本 SimpleQueue/ThreadPoolExecutor 的无界积压。
        self._frame_queue = queue.Queue(maxsize=1)
        self._dispatch_stop = threading.Event()
        self._dispatch_thread = None
        self._executor_shutdown = False
        self._queue_lock = Lock()
        self.dropped_frame_count = 0
        self._session_id = -1
        self._tagged_mode = False
        self._processing_closed = False
        self._processing_epoch = 0
        self._processing_parameters = None
        self._frame_context = threading.local()
        self._last_frame_epoch = None
        self._last_valid_sort_frame = None  # Owned ROI crops, never recycled across scan epochs.
        self.lock = Lock()  # 创建一个线程锁
        #把ROI图像处理的圆度（0-1）、长宽比误差（0-1）、
        self.ID = 0 # 用于标记不同筛选框是不是同一个细胞，只有Capture的时候+1
        self.totalNumb_capture = 0
        self.totalNumb_trapped = 0
        self.totalNumb_relese = 0
        self.totalNumb_sort = 0
        self.totalNumb_collected = 0
        self.functionMeasurement_bottom = 0 #初始化底部
        # 定义是否为singleRun模式：
        """
        delay sort 筛选模式
        1. capture Trigger ——>trap ROI 没捕获住细胞 ——> release Trigger ——> 停止run
        2. capture Trigger ——>trap ROI 捕获住细胞——> 非目标细胞 ——> release Trigger ——>停止run
        3. capture Trigger ——>trap ROI 捕获住细胞——> 目标细胞   ——>release Trigger  ——>检测collected ROI ——> 停止run
        """
        """
        ROI sort 筛选模式
        1. capture Trigger ——> trap ROI 没捕获住细胞 ——> release Trigger ——> 停止run
        2. capture Trigger ——> trap ROI 捕获住细胞——> 非目标细胞 ——> release Trigger ——>停止run
        3. capture Trigger ——> trap ROI 捕获住细胞——> 目标细胞   ——> release Trigger ——> sort ROI ——> 无目标细胞 ——> 停止run
        4. capture Trigger ——> trap ROI 捕获住细胞——> 目标细胞   ——> release Trigger ——> sort ROI ——> 目标细胞 sort Trigger ——>检测collected ROI ——> 停止run
        """
        """连续筛选的话就将《停止run》改成capture Trigger"""
        self.singleRun = False  # 通过UI界面的按钮来控制
        self.captureScan_number = 0

        self.trappedCell_miss  = 0 # 使用了capture，但是没有检测到合适细胞的个数
        self.trappedScan_number = 0
        self.max_trappedScan_number = 40 #设置最大的trapped扫描帧数 #后面重新定义

        self.max_collectedScan_number = 50 #设置最大的collected扫描帧数 #后面重新定义
        self.collectedScan_number = 0
        self.collectedCell_miss  = 0 # 使用了capture，但是没有检测到合适细胞的个数

        self.max_sortScan_number = 30 #设置最大的trapped扫描帧数 #后面重新定义
        self.sortScan_number = 0
        self.sortCell_miss  = 0 # 使用了capture，但是没有检测到合适细胞的个数


        self.releaseScan_number   = 0  # 用来记录release扫描了多少次才出现没有细胞的情况，能够顺利筛选

        self.first_TimeStamp = None      # 用来记录第一帧的时间  精确到0.1ms

        self.judgeTargetCell = False  #用于检测到非目标大小细胞后跳出循环后的判断条件

        "等会儿删除"
        """self.set_image_processing_way(None)
        self.get_image_processing_way()"""
        # 通过UI界面，图像处理按钮来设置其值

    def convert_16bit_to_8bit(self,frame_16bit,maxGray):
        # 根据显示的最大灰度值，从0线性拉伸到0-255
        scale = 255.0 / maxGray
        frame_8bit = np.clip(frame_16bit* scale, 0, 255).astype(np.uint8)
        return frame_8bit


    # 更新背景帧
    @pyqtSlot(object)
    def slot_updateBackgroundFrame(self,Bg_frame):
        background = None if Bg_frame is None else Bg_frame.copy()
        with self.lock:
            self.Bg_frame = background
            self._processing_epoch += 1

    @pyqtSlot(int)
    def slot_set_image_processing_way(self, value):
        # Legacy mode is retained for old callers; once tagged production
        # operation begins a legacy callback cannot overwrite its mode.
        with self.lock:
            if self._tagged_mode or self._processing_closed:
                return
            self.imageProcessing_way = int(value)
            self._processing_epoch += 1

    @pyqtSlot(int, int)
    def slot_set_auto_processing_way(self, session_id, way):
        # This slot is safe to connect directly across threads. Never wait
        # for image recognition here: stop/restart must invalidate it now.
        with self.lock:
            if self._processing_closed or session_id < self._session_id:
                return
            if (self._tagged_mode and self._session_id == session_id
                    and self.imageProcessing_way == way):
                return
            self._tagged_mode = True
            self._session_id = int(session_id)
            self.imageProcessing_way = int(way)
            self._processing_epoch += 1

    def _invalidate_processing(self):
        with self.lock:
            self._processing_closed = True
            self.imageProcessing_way = -1
            self._processing_epoch += 1

    def _processing_token_locked(self):
        return (self._session_id if self._tagged_mode else None,
                self.imageProcessing_way, self._processing_epoch)

    def _processing_token(self):
        with self.lock:
            return self._processing_token_locked()

    def get_image_processing_way(self):
        token = getattr(self._frame_context, "token", None)
        with self.lock:
            if token is not None and token != self._processing_token_locked():
                return -1
            return self.imageProcessing_way

    def _finish_roi_processing(self, way, state):
        # Compare-and-set: an old frame can never clear a new processing
        # mode, even when that new mode happens to have the same number.
        token = getattr(self._frame_context, "token", None)
        with self.lock:
            current = self._processing_token_locked()
            if token is None:
                # Only legacy direct recognition calls are permitted
                # without a frame context.
                if self._tagged_mode:
                    return False
                token = current
            if token != current or token[1] != way:
                return False
            self.imageProcessing_way = -1
            self._processing_epoch += 1
        # The GUI also checks this ID against its current session; a
        # result already committed but delivered later is harmless.
        if token[0] is not None:
            self.signal_finish_auto_ROI_processing.emit(token[0], way, state)
        else:
            self.signal_finishROIProcessing.emit(way, state)
        return True

    def _prepare_frame_context(self, token):
        with self.lock:
            if token != self._processing_token_locked() or token[1] == -1:
                return False
        # Only the serial recognition dispatcher mutates these counters.
        # Reset lazily so a prior running frame cannot corrupt new scans.
        if token[2] != self._last_frame_epoch:
            self.captureScan_number = 0
            self.trappedScan_number = 0
            self.releaseScan_number = 0
            self.sortScan_number = 0
            self.collectedScan_number = 0
            self.first_TimeStamp = None
            self._last_valid_sort_frame = None
            self._last_frame_epoch = token[2]
        return True

    @pyqtSlot(dict)
    def slot_image_processing_parameters(self,para):   
        """Invalidate in-flight recognition when its ROI or thresholds are edited."""
        parameters = dict(para)
        with self.lock:
            if parameters == self._processing_parameters:
                return
            self._processing_epoch += 1
            self._apply_image_processing_parameters(parameters)
            self._processing_parameters = parameters

    def _apply_image_processing_parameters(self, para):
        # Image processing settings
        self.threshold_Bi         = int(para["threshold_Bi"])   # 二值化的阈值
        self.minArea              = int(para["minArea"])       # 细胞的最小像素面积
        self.maxArea              = int(para["maxArea"])      # 细胞的最大像素面积
        self.maxGray              = int(para["displayGray_max"]) #用于显示的最大灰度值

        self.sortFrames              = int(para.get("sortFrames", 50))
        self.collectFrames           = int(para["collectFrames"])
        self.trapFrames              = int(para.get("trapFrames", 60))
        self.missEventVideoSaveModel = para["missEventVideoSaveModel"]  #是否保存missTriggerEvent视频
        self.missEventSavePreFrames =  para["missEventSavePreFrames"] #需要保存的missTrigger前的帧数，从trapped和collectedROI失误开始算

        self.max_collectedScan_number = self.collectFrames
        self.max_sortScan_number = self.sortFrames
        self.max_trappedScan_number = self.trapFrames  
        # cellFlowThrough ROI
        self.cellFlowThroughROI_X         = int(para["cellFlowThroughROI_X"])
        self.cellFlowThroughROI_Y         = int(para["cellFlowThroughROI_Y"])
        self.cellFlowThroughROI_width     = int(para["cellFlowThroughROI_width"])
        self.cellFlowThroughROI_height    = int(para["cellFlowThroughROI_height"])
        # capture ROI
        self.captureROI_X         = int(para["captureROI_X"])
        self.captureROI_width     = int(para["captureROI_width"])

        # trapped ROI
        self.trappedROI_X         = int(para["trappedROI_X"])
        self.trappedROI_Y         = int(para["trappedROI_Y"])
        self.trappedROI_width     = int(para["trappedROI_width"])
        self.trappedROI_height    = int(para["trappedROI_height"])
        self.trappedROI_noneImage = np.full((self.trappedROI_height, self.trappedROI_width),125, dtype=np.uint8)

        # Sort ROI
        self.sortROI_X = int(para.get("sortROI_X", 0))
        self.sortROI_Y = int(para.get("sortROI_Y", 0))
        self.sortROI_width = int(para.get("sortROI_width", 40))
        self.sortROI_height = int(para.get("sortROI_height", 40))
        # collected ROI
        self.collectedROI_X       = int(para["collectedROI_X"])
        self.collectedROI_Y       = int(para["collectedROI_Y"])
        self.collectedROI_width   = int(para["collectedROI_width"])
        self.collectedROI_height  = int(para["collectedROI_height"])
        self.collectedROI_noneImage = np.full((self.collectedROI_height, self.collectedROI_width),125, dtype=np.uint8)

        # 根据self.imageProcessing_way确定处理哪个区域的ROI
        self.roi_params = {
            0: (self.cellFlowThroughROI_X, self.cellFlowThroughROI_Y, self.cellFlowThroughROI_width, self.cellFlowThroughROI_height),
            1: (self.trappedROI_X, self.trappedROI_Y, self.trappedROI_width, self.trappedROI_height),
            2: (self.cellFlowThroughROI_X, self.cellFlowThroughROI_Y, self.cellFlowThroughROI_width, self.cellFlowThroughROI_height),
            3: (self.sortROI_X, self.sortROI_Y, self.sortROI_width, self.sortROI_height),
            4: (self.collectedROI_X, self.collectedROI_Y, self.collectedROI_width, self.collectedROI_height),
        }
        #图像算法用到运算核
        self.kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3,3)) #生成一个3*3的圆型结构运算核
    
    def _enqueue_frame(self, index, timestamp, frame_snapshot=None, *, token=None):
        current_token = self._processing_token()
        if token is None:
            token = current_token
        elif token != current_token:
            return
        with self._queue_lock:
            if self._executor_shutdown:
                return
            if self._dispatch_thread is None:
                self._dispatch_thread = threading.Thread(
                    target=self._dispatch_loop,
                    name="fast-camera-image-dispatch",
                    daemon=True,
                )
                self._dispatch_thread.start()
            # Keep the originating capture token, not the mode when delayed recognition starts.
            item = (int(index), int(timestamp), frame_snapshot, token)
            try:
                self._frame_queue.put_nowait(item)
            except queue.Full:
                # 只替换尚未开始处理的旧帧；正在运行的识别任务不会被强行中断。
                try:
                    self._frame_queue.get_nowait()
                except queue.Empty:
                    pass
                try:
                    self._frame_queue.put_nowait(item)
                    self.dropped_frame_count += 1
                except queue.Full:
                    # 另一个线程刚刚取走/填入时，保持有界并记录丢弃。
                    self.dropped_frame_count += 1

    @pyqtSlot(int,int)
    def slot_basic_image_processor(self,index,TimeStamp):
        """兼容旧调用点；新采集路径使用带快照的槽。"""
        self._enqueue_frame(index, TimeStamp)

    @pyqtSlot(int, object, int)
    def slot_basic_image_processor_frame(self, index, frame, TimeStamp):
        """接收采集线程复制的帧快照，避免环形缓冲回绕覆盖。"""
        self._enqueue_frame(index, TimeStamp, np.array(frame, copy=True))

    @pyqtSlot(int, object, int, object)
    def _accept_camera_snapshot(self, index, frame, TimeStamp, token=None):
        # FastCameraWorker already made an owned snapshot. Direct delivery
        # does metadata/queue work only, never recognition or another copy.
        self._enqueue_frame(index, TimeStamp, frame, token=token)

    def _dispatch_loop(self):
        while not self._dispatch_stop.is_set():
            try:
                index, timestamp, frame_snapshot, token = self._frame_queue.get(timeout=0.1)
            except queue.Empty:
                continue
            try:
                # 直接在唯一 dispatcher 线程执行识别，避免把有界队列再次
                # 转移到 ThreadPoolExecutor 的无界内部 work queue。
                # 算法运行期间新帧只会替换 ``_frame_queue`` 中的一个待处理项。
                if not self._prepare_frame_context(token):
                    continue
                self._frame_context.token = token
                try:
                    self.actual_basic_image_processing(index, timestamp, frame_snapshot)
                finally:
                    del self._frame_context.token
            except Exception as exc:
                print(f"图像识别线程异常: {exc}")

        #执行逻辑应该在这里进行
    def actual_basic_image_processing(self,index,TimeStamp,frame_snapshot=None):
        # Direct calls (e.g. tests) receive the same immutable work token.
        if getattr(self._frame_context, "token", None) is not None:
            return self._process_frame(index, TimeStamp, frame_snapshot)
        token = self._processing_token()
        if not self._prepare_frame_context(token):
            return
        self._frame_context.token = token
        try:
            return self._process_frame(index, TimeStamp, frame_snapshot)
        finally:
            del self._frame_context.token

    def _process_frame(self,index,TimeStamp,frame_snapshot=None):
        self.start_time = time.perf_counter()  # 记录开始时间
        """细胞检测的核心算法,简单的基本图像处理"""
        # 1.根据self.imageProcessor_state确定处理哪个区域的ROI，# -1->不处理, 0->capture, 1->trapped, 2->release, 3->sort
        # 2.提取ROI图像
        # 3.形态学操作，对ROI图像手动二值化对二值化图像尽心一次开运算(消除小颗粒)和2次闭运算（内部填充）
        # 4.查找外轮廓
        # 5.根据外轮廓的面积和圆度过滤掉不要的颗粒，当颗粒个数大于1时，且为capture或sort模式时；或个数=0为release模式时将颗粒个数发送给SMC线程和，颗粒个数和index给ui线程尽心显示
        # 首先确定在不在所选ROI
        self.currentIndex = index
        # 判断分析哪个ROI
        roi_choice = self.get_image_processing_way()
        if roi_choice == -1:
            return None
        try:
            #print("3")
            # 根据索引提取目标帧
            frame = frame_snapshot if frame_snapshot is not None else self.ring_buffer.get_frame(index)
            if frame is None:
                return
            # 提取 ROI坐标
            roi_x, roi_y, roi_w, roi_h = self.roi_params[roi_choice]
            # 对当前图像与最新背景使用同一组坐标。截短的 ROI 不得被识别为触底。
            background = self.Bg_frame
            valid_roi = (
                background is not None and frame.ndim == 2
                and background.shape == frame.shape
                and background.dtype == np.uint16
                and roi_x >= 0 and roi_y >= 0 and roi_w > 0 and roi_h > 0
                and roi_x + roi_w <= frame.shape[1]
                and roi_y + roi_h <= frame.shape[0]
            )
            if not valid_roi:
                # 对具有扫描上限的 Trapped/Sort ROI，当前实际帧计作未命中，
                # 防止无效坐标或背景让分选一直停在该阶段。
                if roi_choice == 1:
                    empty = np.zeros_like(self.trappedROI_noneImage)
                    self.particle_detection_for_trapped(empty, empty, (), roi_h, TimeStamp)
                elif roi_choice == 3:
                    if (background is None or background.shape != frame.shape
                            or background.dtype != np.uint16):
                        why = "背景缺失或与当前帧不匹配"
                    else:
                        why = "Sort ROI 尺寸无效或超出图像范围"
                    self.particle_detection_for_sort(None, None, (), TimeStamp, invalid_reason=why)
                elif roi_choice == 4:
                    empty = np.zeros_like(self.collectedROI_noneImage)
                    self.particle_detection_for_collected(empty, empty, (), TimeStamp)
                return
            roi_Bg_frame = background[roi_y:roi_y+roi_h, roi_x:roi_x+roi_w]
            # 提取分析帧的ROI图像
            roi_frame = frame[roi_y:roi_y+roi_h, roi_x:roi_x+roi_w]
            #参数需和UI线程的显示控件中的保持一样
            # 高斯模糊需处理16位溢出 [3,9](@ref)
            blur_roi_frame = cv2.GaussianBlur(roi_frame.astype(np.float32), 
                                        (3,3), sigmaX=0.8).astype(np.uint16)
            #得到背景相减差值，只选择focus在微流控通道底部的图像，这样整个细胞是变得更黑的。 
            """# 计算差值，只保留变暗区域（细胞）
            diff_roi_frame = cv2.subtract(roi_Bg_frame, blur_roi_frame)  # 背景 - 当前帧"""
            # 关键修改1：计算绝对差值（同时捕获亮区和暗区变化）
            diff_roi_frame = cv2.absdiff(roi_Bg_frame, blur_roi_frame)  # 替换原来的subtract
            # 阈值处理需调整范围（0-65535）[1,5](@ref)
            _, binary = cv2.threshold(diff_roi_frame, 
                                    self.threshold_Bi,  # 需确保阈值参数是16位范围
                                    65535,                 # 16位最大值
                                    cv2.THRESH_BINARY)   
            # 将16位二值图像转换为8位
            binary_8bit = cv2.convertScaleAbs(binary, alpha=255.0/65535.0)     
            # 形态学处理
            closed_frame = cv2.morphologyEx(binary_8bit, cv2.MORPH_CLOSE, self.kernel, iterations=1)
            opened_frame = cv2.morphologyEx(closed_frame, cv2.MORPH_OPEN, self.kernel, iterations=1)
            # 只检测外轮廓
            contours, _ = cv2.findContours(opened_frame, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)[:2] 

            if roi_choice == 0:   # capture
                self.particle_detection_for_capture(roi_frame,opened_frame,contours,roi_w,TimeStamp)
            elif roi_choice == 1: # trapped
                self.particle_detection_for_trapped(roi_frame,opened_frame,contours,roi_h,TimeStamp)
            elif roi_choice == 2: # releas
                self.particle_detection_for_release(roi_frame,opened_frame,contours,TimeStamp)
            elif roi_choice == 3: # sort
                    self.particle_detection_for_sort(roi_frame,opened_frame,contours,TimeStamp)
            elif roi_choice == 4: # collected
                    self.particle_detection_for_collected(roi_frame,opened_frame,contours,TimeStamp)

        except Exception as e:
            print(f"图像处理总线ROI分析错误: {str(e)}")

    def particle_detection_for_capture(self,roi_frame,opened_frame,contours,roi_w,TimeStamp):
        # capture、sort和collected ROI的细胞应该为悬浮状态
        # 其中capture需要保证ROI中只能有一个细胞，且细胞的X位置必须大于0.6*roi_x，假设ROI为100*50，X坐标必须大于60，这样吸的时候就不会多吸细胞
        # capture的筛选条件是最严格的
        # 未靠近边框
        # 圆度大于0.5
        # 长宽比范围0.5-2
        cX_0 = 0
        self.cellArea = 0
        if self.captureScan_number == 0:
            self.first_TimeStamp = TimeStamp
            self.captureScan_number += 1
        else:
            self.captureScan_number += 1
        try:
            filtered_contours = []
            self.judgeTargetCell = True #每次都提前假设是目标大小的细胞   
            for cnt in contours:
                #用于计算颗粒是否贴边了
                x_side, y_side, w_side, h_side = cv2.boundingRect(cnt)
                # 检查轮廓是否接触到图像边框
                if x_side == 0 or y_side == 0 or x_side + w_side == roi_w :
                    self.judgeTargetCell = False # 接触到边框，不要，下边框除外
                    break
                # 计算面积
                area = cv2.contourArea(cnt)
                if area < self.minArea/4 : #特别小的可能是背景杂质，所以忽略掉 
                    continue #
                if area < self.minArea or area > self.maxArea:  # 根据实际情况调整阈值
                    self.judgeTargetCell = False #大小不对的细胞直接终止循环
                    break
                # 计算圆度
                if area >= self.cellArea:
                    self.cellArea = area
                perimeter = cv2.arcLength(cnt, True)
                if perimeter == 0: #轮廓为0跳过
                    continue
                circularity = 4 * np.pi * area / (perimeter ** 2)
                if circularity < 0.5:  # 过滤非圆形物体
                    self.judgeTargetCell = False #大小不对的细胞直接终止循环
                    break
                # 长宽比过滤
                x, y, w, h = cv2.boundingRect(cnt)
                aspect_ratio = float(w)/h
                if aspect_ratio < 0.5 or aspect_ratio > 2:  # 接近正方形
                    self.judgeTargetCell = False #大小不对的细胞直接终止循环
                    break
                filtered_contours.append(cnt)
                # 计算第一个轮廓的中心点
                centre_0 = cv2.moments(filtered_contours[0])
                cX_0 = int(centre_0["m10"] / centre_0["m00"])
                cY_0 = int(centre_0["m01"] / centre_0["m00"])
            #一个细胞时且该细胞位于capture ROI区域内时，触发trigger信号
            conditions = [
                self.judgeTargetCell,
                len(filtered_contours) == 1,
                self.captureROI_X < cX_0 < self.captureROI_X + self.captureROI_width,
                self.get_image_processing_way() == 0
                #x_side >= self.captureROI_X, #细胞的必须在capture ROI的框内
                #x_side + w_side <= self.captureROI_X + self.captureROI_width #细胞的必须在capture ROI的框内
             ]
            # 执行代码
            if all(conditions):
                # 首先发送trigger信号，其次发送图片和图像处理结果的相关信息
                if not self._finish_roi_processing(0,0):
                    return
                end_time = time.perf_counter()  # 记录结束时间
                algorithm_time = (end_time - self.start_time) * 1e6  # 转换为微秒
                #发送给UI界面显示ROI的消息
                ROI_para = {}
                ROI_para["imageProcessing_way"] = 0 # 代表Capture ROI
                ROI_para["ID_add"]              = 1 # 只有在capture的时候ID才增加1

                ROI_para["algorithm_time"]      = algorithm_time  # 转换为微秒  这个算法的耗时
                ROI_para["interval_time"]       = (TimeStamp - self.first_TimeStamp)/10  #单位ms 

                ROI_para["total_add"]           = 1 # capture 的总数+1
                ROI_para["miss_add"]            = 0 # 不存在miss

                ROI_para["cell_area"]           = self.cellArea      # 因为只有一个 颗粒所以直接用area
                ROI_para["cell_cX"]             = cX_0   
                ROI_para["cell_cY"]             = cY_0
                roi_frame_8bit = self.convert_16bit_to_8bit(roi_frame,self.maxGray)
                ROI_para["roi_frame"]           = roi_frame_8bit
                ROI_para["processed_frame"]     = opened_frame
                ROI_para["target_frame"]        = cv2.drawContours(roi_frame_8bit.copy(), filtered_contours, -1, (255,255,255), 1)
                ROI_para["processing_state"]    = 1 # 0:miss; 1:ok
                self.signal_processedROIImage_for_view.emit(ROI_para)
                self.captureScan_number = 0 #归0 
        except Exception as e:
            print(f"图像分析错误capture_ROI: {str(e)}")

    def particle_detection_for_trapped(self,roi_frame,opened_frame,contours,roi_h,TimeStamp):
        # 仅当唯一面积合格的二值细胞轮廓接触 ROI 下边界时确认捕获。
        try:
            filtered_contours = []
            minimum_area = self.minArea / 2
            for cnt in contours:
                # 计算面积
                area = cv2.contourArea(cnt)
                if area < minimum_area:
                    continue
                filtered_contours.append(cnt)
            trapped = False
            if len(filtered_contours) == 1 and opened_frame.shape[0] == roi_h:
                _, y, _, h = cv2.boundingRect(filtered_contours[0])
                trapped = y + h == roi_h
            if self.get_image_processing_way() == 1:
                if self.trappedScan_number == 0:
                    self.trappedScan_number += 1
                    self.first_TimeStamp = TimeStamp
                else:
                    self.trappedScan_number += 1

                if not trapped: #当前帧尚未确认捕获
                    if self.trappedScan_number >= self.max_trappedScan_number:
                        self.trappedScan_number = 0 #扫描次数归零
                        finish_state = 0         # 0 代表超过最大帧还没发现目标细胞
                        if not self._finish_roi_processing(1, finish_state):
                            return
                        ROI_para = {}
                        ROI_para["imageProcessing_way"] = 1 # 代表的是 trapped
                        ROI_para["ID_add"]              = 0
                        ROI_para["algorithm_time"]      = 0 #其实不需要
                        ROI_para["interval_time"]       = (TimeStamp - self.first_TimeStamp)*10  #单位ms
                        ROI_para["total_add"]           = 1
                        ROI_para["miss_add"]            = 1 #没发现细胞 +1
                        ROI_para["cell_area"]           = 0 # 其实不需要
                        ROI_para["cell_cX"]             = 0 # 其实不需要
                        ROI_para["cell_cY"]             = 0 # 其实不需要
                        roi_frame_8bit = self.convert_16bit_to_8bit(roi_frame,self.maxGray)
                        ROI_para["roi_frame"]           = roi_frame_8bit
                        ROI_para["processed_frame"]     = opened_frame
                        ROI_para["target_frame"]        = self.trappedROI_noneImage #没有图像
                        ROI_para["processing_state"]    = 0 # 0:miss; 1:ok
                        if self.missEventVideoSaveModel: #如果开启保存missEvent视频模式
                            self.signal_saveMissEventVideo.emit(self.currentIndex,self.missEventSavePreFrames)
                            #发送指令关闭missEvent视频保存
                            self.signal_closeMissEventVideoSave.emit()
                        self.signal_processedROIImage_for_view.emit(ROI_para)
                    # 未超过最大帧数，继续等待下一帧
                else: #获取到了目标细胞
                    self.trappedScan_number = 0 #扫描次数归零
                    finish_state   = 1  # capture状态的意思，0-> 未发现目标细胞;1->正好目标细胞
                    if not self._finish_roi_processing(1, finish_state):
                        return
                    end_time = time.perf_counter()  # 记录结束时间
                    algorithm_time = (end_time - self.start_time) * 1e6  # 转换为微秒
                    #发送给UI界面显示ROI的消息
                    ROI_para = {}
                    ROI_para["imageProcessing_way"] = 1             # 代表的是 trapped
                    ROI_para["ID_add"]              = 0
                    ROI_para["algorithm_time"]      = algorithm_time
                    ROI_para["interval_time"]       = (TimeStamp - self.first_TimeStamp)*10  #单位ms
                    ROI_para["total_add"]           = 1
                    ROI_para["miss_add"]            = 0
                    ROI_para["cell_area"]           = cv2.contourArea(filtered_contours[0])
                    ROI_para["cell_cX"]             = 0 # 其实不需要
                    ROI_para["cell_cY"]             = 0 # 其实不需要
                    roi_frame_8bit = self.convert_16bit_to_8bit(roi_frame,self.maxGray)
                    ROI_para["roi_frame"]           = roi_frame_8bit
                    ROI_para["processed_frame"]     = opened_frame
                    ROI_para["target_frame"]        = cv2.drawContours(roi_frame_8bit.copy(), filtered_contours, -1, (255,255,255), 1)
                    ROI_para["processing_state"]    = 1 # 0:miss; 1:ok
                    self.signal_processedROIImage_for_view.emit(ROI_para)
        except Exception as e:
            print(f"图像分析错误trapped_ROI: {str(e)}")

    def particle_detection_for_release(self,roi_frame,opened_frame,contours,TimeStamp):
        "只有目标细胞才需要执行这个函数"
        # 面积为 最小阈值的1/2
        # trapped的筛选条件是最松的,只检测面积大小
        # 1次开运算
        #print("执行4")
        if self.releaseScan_number == 0:
             self.releaseScan_number += 1
             self.first_TimeStamp = TimeStamp
        else:
            self.releaseScan_number += 1
        try:
            filtered_contours = []   
            minimum_area = self.minArea / 3
            for cnt in contours:
                # 计算面积
                area = cv2.contourArea(cnt)
                if area < minimum_area:
                    continue #跳过当前循环进行下一个循环
                filtered_contours.append(cnt)

            if len(filtered_contours) == 0 and self.get_image_processing_way() == 2:
                # 首先发送trigger信号，其次发送图片和图像处理结果的相关信息
                # 手动确定是否为目标细胞是在ui线程中控制
                self.releaseScan_number = 0 # 清零计数
                #发送信号给单片机释放目标细胞
                if not self._finish_roi_processing(2,0):
                    return
                end_time = time.perf_counter()  # 记录结束时间
                algorithm_time = (end_time - self.start_time) * 1e6  # 转换为微秒
                #发送给UI界面显示ROI的消息
                ROI_para = {}
                ROI_para["imageProcessing_way"] = 2 # 代表release
                ROI_para["ID_add"]              = 0    
                
                ROI_para["algorithm_time"]      = algorithm_time  # 转换为微秒这个算法的耗时

                ROI_para["interval_time"]       = (TimeStamp - self.first_TimeStamp)/10  #单位ms

                ROI_para["total_add"]           = 1
                ROI_para["miss_add"]            = 0

                ROI_para["cell_area"]           = 0 #其实不需要
                ROI_para["cell_cX"]             = 0 #其实不需要
                ROI_para["cell_cY"]             = 0 #其实不需要
                
                roi_frame_8bit = self.convert_16bit_to_8bit(roi_frame,self.maxGray)
                ROI_para["roi_frame"]           = roi_frame_8bit
                ROI_para["processed_frame"]     = opened_frame
                ROI_para["target_frame"]        = opened_frame # 就不该有描边的
                ROI_para["processing_state"]    = 1 # 0:miss; 1:ok
                self.signal_processedROIImage_for_view.emit(ROI_para)                   
        except Exception as e:
            print(f"图像分析错误release_ROI: {str(e)}")

    def particle_detection_for_sort(self,roi_frame,opened_frame,contours,TimeStamp, *, invalid_reason=None):
        """在设定帧数内检测唯一满足面积、圆度和宽高比的细胞。"""
        if self.sortScan_number == 0:
            self.first_TimeStamp = TimeStamp
        try:
            filtered_contours = []   
            minimum_area = self.minArea * 0.7
            maximum_area = self.maxArea
            for cnt in contours:
                # 计算面积 适当放宽
                area = cv2.contourArea(cnt)
                if area < minimum_area or area > maximum_area:
                    continue #跳过当前循环进行下一个循环
                # 计算圆度
                perimeter = cv2.arcLength(cnt, True)
                if perimeter == 0: #轮廓为0跳过
                    continue
                circularity = 4 * np.pi * area / (perimeter ** 2)
                if circularity < 0.70:  # 过滤非圆形物体
                    continue
                # 长宽比过滤
                x, y, w, h = cv2.boundingRect(cnt)
                aspect_ratio = float(w)/h
                if aspect_ratio < 0.7 or aspect_ratio > 1.4:  # 接近正方形
                    continue
                filtered_contours.append(cnt)

            if self.get_image_processing_way() != 3:
                return
            token = getattr(self._frame_context, "token", None)
            session_id = token[0] if token is not None else None
            count = len(filtered_contours)
            hit = count == 1
            if not hit:
                self.sortScan_number += 1
                if self.sortScan_number < self.max_sortScan_number:
                    if invalid_reason is None:
                        # Only a small ROI is retained, not the full camera buffer.
                        self._last_valid_sort_frame = (roi_frame.copy(), opened_frame.copy(), count)
                    return

            # Submit the unchanged decision BEFORE converting pixels for the UI.
            if not self._finish_roi_processing(3, int(hit)):
                return
            self.sortScan_number = 0
            interval = (TimeStamp - self.first_TimeStamp) / 10
            self.first_TimeStamp = None
            last_valid, self._last_valid_sort_frame = self._last_valid_sort_frame, None
            area = cx = cy = 0
            note = "命中：唯一合格轮廓"
            if hit:
                self.totalNumb_sort += 1
                contour = filtered_contours[0]
                moments = cv2.moments(contour)
                area = cv2.contourArea(contour)
                cx, cy = int(moments["m10"]/moments["m00"]), int(moments["m01"]/moments["m00"])
            elif invalid_reason is not None and last_valid is not None:
                roi_frame, opened_frame, count = last_valid
                note = f"未命中：末帧{invalid_reason}；显示本轮最后有效帧（{count} 个合格轮廓）"
            elif invalid_reason is not None:
                note = f"无有效关键帧：{invalid_reason}"
            else:
                note = f"未命中：最后判定帧有 {count} 个合格轮廓"
            elapsed_us = (time.perf_counter() - self.start_time) * 1e6
            original = target = None
            if roi_frame is not None:
                original = self.convert_16bit_to_8bit(roi_frame, self.maxGray)
                # A miss has no accepted contour. Never draw rejected candidates as a target.
                target = (cv2.drawContours(original.copy(), filtered_contours, -1, 255, 1)
                          if hit else original)
            self.signal_processedROIImage_for_view.emit({
                "imageProcessing_way": 3, "session_id": session_id, "keyframe_note": note,
                "ID_add": 0, "algorithm_time": elapsed_us, "interval_time": interval,
                "total_add": 1, "miss_add": int(not hit), "processing_state": int(hit),
                "cell_area": area, "cell_cX": cx, "cell_cY": cy,
                "roi_frame": original, "processed_frame": opened_frame, "target_frame": target,
            })
        except Exception as e:
            print(f"图像分析错误sort_ROI: {str(e)}")

    def particle_detection_for_collected(self,roi_frame,opened_frame,contours,TimeStamp):
        # capture、sort和collected ROI的细胞应该为悬浮状态
        # 未靠近边框
        # 圆度大于0.75
        # 长宽比误差为0.3
        if self.collectedScan_number == 0:
            self.collectedScan_number += 1 
            self.first_TimeStamp = TimeStamp    # 记录首帧的时间
        else:
            self.collectedScan_number += 1      # 记录扫描次数
        try:
            filtered_contours = []   
            for cnt in contours:
                
                # 计算面积 适当放宽
                area = cv2.contourArea(cnt)
                if area < (self.minArea * 0.6) or area > self.maxArea*2:  
                    continue #跳过当前循环进行下一个循环
                # 计算圆度
                perimeter = cv2.arcLength(cnt, True)
                if perimeter == 0: #轮廓为0跳过
                    continue
                circularity = 4 * np.pi * area / (perimeter ** 2)
                if circularity < 0.5:  # 过滤非圆形物体
                    continue
                # 长宽比过滤
                x, y, w, h = cv2.boundingRect(cnt)
                aspect_ratio = float(w)/h
                if aspect_ratio < 0.5 or aspect_ratio > 2:  # 接近正方形
                    continue
                filtered_contours.append(cnt)

                # 计算第一个轮廓的中心点
                centre_0 = cv2.moments(filtered_contours[0])
                cX_0 = int(centre_0["m10"] / centre_0["m00"])
                cY_0 = int(centre_0["m01"] / centre_0["m00"])

            if self.get_image_processing_way() == 4:
                if len(filtered_contours) == 0:
                    if self.collectedScan_number >= self.max_collectedScan_number:
                        self.collectedScan_number = 0 #扫描次数归零
                        finish_state = 0 #超过扫描次数后还没捕获到目标细胞
                        if not self._finish_roi_processing(4,finish_state):
                            return

                        ROI_para = {}
                        ROI_para["imageProcessing_way"] = 4 # 4: collected
                        ROI_para["ID_add"]              = 0 

                        ROI_para["algorithm_time"]      = 0 # 其实不需要None
                        ROI_para["interval_time"]       = (TimeStamp - self.first_TimeStamp)*10  #单位ms

                        ROI_para["total_add"]           = 1
                        ROI_para["miss_add"]            = 1

                        ROI_para["cell_area"]           = 0 # 其实不需要None
                        ROI_para["cell_cX"]             = 0 # 其实不需要None
                        ROI_para["cell_cY"]             = 0 # 其实不需要None    

                        ROI_para["roi_frame"]           = self.collectedROI_noneImage
                        ROI_para["processed_frame"]     = self.collectedROI_noneImage
                        ROI_para["target_frame"]        = self.collectedROI_noneImage

                        ROI_para["processing_state"]    = 0 # 0:miss; 1:ok
                        
                        self.signal_processedROIImage_for_view.emit(ROI_para)
                        if self.missEventVideoSaveModel: #如果开启保存missEvent视频模式
                            self.signal_saveMissEventVideo.emit(self.currentIndex,self.missEventSavePreFrames)
                            #发送指令关闭missEvent视频保存
                            self.signal_closeMissEventVideoSave.emit()

                else: #发现了细胞
                    self.collectedScan_number = 0 #扫描次数归零
                    self.totalNumb_collected   += 1
                    finish_state = 1 #捕获到目标细胞
                    if not self._finish_roi_processing(4,finish_state):
                        return
                    end_time = time.perf_counter()  # 记录结束时间
                    algorithm_time = (end_time - self.start_time) * 1e6  # 转换为微秒
                    #发送给UI界面显示ROI的消息
                    ROI_para = {}
                    ROI_para["imageProcessing_way"] = 4 # 4: collected
                    ROI_para["ID_add"]              = 0 
                    
                    ROI_para["algorithm_time"]      = algorithm_time  # 转换为微秒  这个算法的耗时
                    ROI_para["interval_time"]       = (TimeStamp - self.first_TimeStamp)*10  #单位ms
                    
                    ROI_para["total_add"]           = 1
                    ROI_para["miss_add"]            = 0

                    ROI_para["cell_area"]           = area      # 因为只有一个 颗粒所以直接用area
                    ROI_para["cell_cX"]             = cX_0   
                    ROI_para["cell_cY"]             = cY_0
                    
                    roi_frame_8bit = self.convert_16bit_to_8bit(roi_frame,self.maxGray)
                    ROI_para["roi_frame"]           = roi_frame_8bit
                    ROI_para["processed_frame"]     = opened_frame
                    ROI_para["target_frame"]        = cv2.drawContours(roi_frame_8bit.copy(), filtered_contours, -1, (255,255,255), 1)
                    ROI_para["processing_state"]    = 1 # 0:miss; 1:ok
                    self.signal_processedROIImage_for_view.emit(ROI_para)
               
        except Exception as e:
            print(f"图像分析错误capture_ROI: {str(e)}")


    def shutdown_executor(self, wait=True):
        """停止最新帧分发器和 ROI 线程池。

        ``wait`` 只应在后台收尾线程中使用；GUI 关闭路径通过
        :class:`FastCameraThread` 的 reaper 调用，避免把算法收尾时间带回主线程。
        """
        with self._queue_lock:
            if self._executor_shutdown:
                return
            self._executor_shutdown = True
            self._dispatch_stop.set()
            dispatcher = self._dispatch_thread
        if dispatcher is not None and dispatcher is not threading.current_thread():
            # The dispatcher executes the recognition function itself.  A bounded
            # join here would let the facade report ``finished`` while an old
            # frame is still touching shared recognition state. ``wait=True``
            # is only used by the background shutdown reaper, so waiting here
            # cannot block the GUI; if a user supplied algorithm never returns,
            # the reaper keeps the complete camera object alive.
            dispatcher.join()
        # 清掉尚未提交的旧帧；已经运行的任务由 executor 自己安全收尾。
        try:
            while True:
                self._frame_queue.get_nowait()
        except queue.Empty:
            pass
        try:
            self.executor.shutdown(wait=wait, cancel_futures=True)
        except TypeError:  # 兼容旧版 Python 的 ThreadPoolExecutor
            self.executor.shutdown(wait=wait)

class FastCameraThread(QObject):
    """相机系统总控制器"""
    signal_finished = pyqtSignal()
    signal_stop_timeout = pyqtSignal()

    def __init__(self, camera_para):
        super().__init__()
        #def __init__(self, camera_info, exposure_time,frame_rate,ring_buffer_capacity,pre_trigger,post_trigger):
        #创建共享缓冲区
        # 其他初始化代码...
        self.ring_buffer = RingBuffer(camera_para["ring_buffer_capacity"],camera_para["pixel_height"],camera_para["pixel_width"],dtype=np.uint16)  #根据实际分辨率调整
        
        #创建保存线程
        self.video_saver = VideoSaver(self.ring_buffer)
        self.saver_thread = QThread(self)
        self.video_saver.moveToThread(self.saver_thread)

        #创建图像处理线程
        self.image_processor = ImageProcessor(self.ring_buffer)
        self.imageProcessor_thread = QThread(self)
        self.image_processor.moveToThread(self.imageProcessor_thread)
        #创建采集线程
        self.camera_thread = QThread(self)
        self.camera_worker = FastCameraWorker(camera_para, self.ring_buffer, self.image_processor._processing_token)
        self.camera_worker.moveToThread(self.camera_thread)
        #连接信号
        self.camera_worker.signal_triggerReady.connect(self.video_saver.slot_start_save_video) # 保存视频的信号
        self.camera_worker.signal_cameraSnapshot.connect(self.video_saver.slot_save_camera_snapshot)
        self.camera_thread.started.connect(self.camera_worker.run)
        self.camera_worker.signal_finished.connect(self.camera_thread.quit, Qt.DirectConnection)
        self.camera_thread.finished.connect(self._on_camera_thread_finished)

        self.camera_worker.signal_sendImageProcessorFrame.connect(
            self.image_processor._accept_camera_snapshot, Qt.DirectConnection
        )

        self.image_processor.signal_saveMissEventVideo.connect(self.video_saver.slot_start_save_miss_event_video) # 保存missEvent的图像
        self._state_lock = threading.Lock()
        self._started = False
        self._stop_requested = False
        self._finished_event = threading.Event()
        self._reaper_thread = None

    def _on_camera_thread_finished(self):
        # 初始化失败或 SDK 主动结束时也要走统一异步收尾，避免保存/识别线程遗留。
        with self._state_lock:
            stopping = self._stop_requested
        if not stopping and self._started and not self._finished_event.is_set():
            self.stop(wait=False)

    def start(self):
        """启动系统"""
        with self._state_lock:
            if self._started:
                # 一个 facade 只负责一次硬件生命周期；重连由主界面创建新实例，
                # 避免复用已 shutdown 的 executor/dispatcher。
                return
            self._started = True
            self._stop_requested = False
            self._finished_event.clear()
        self.camera_worker.prepare_for_start()
        self.imageProcessor_thread.start()
        self.saver_thread.start()
        self.camera_thread.start()

    def isRunning(self):
        """兼容旧 GUI 的运行状态查询。"""
        return bool(self._started and not self._finished_event.is_set())

    def stop(self, wait=False, timeout_ms=2000):
        """请求停止系统；默认异步，避免 GUI 等待厂商 SDK 返回。"""
        with self._state_lock:
            if self._finished_event.is_set():
                return True
            if self._stop_requested:
                return self.wait(timeout_ms) if wait else True
            self._stop_requested = True
        self.image_processor._invalidate_processing()
        self.camera_worker.stop()
        self.camera_thread.quit()
        self._reaper_thread = threading.Thread(
            target=self._finish_stop,
            name="fast-camera-stop-reaper",
            daemon=True,
        )
        self._reaper_thread.start()
        return self.wait(timeout_ms) if wait else True

    def _finish_stop(self):
        # 相机可能正在 SDK 调用中；等待只能发生在后台 reaper，不能发生在 GUI。
        self.camera_thread.wait()
        self.image_processor.shutdown_executor(wait=True)
        self.imageProcessor_thread.quit()
        self.imageProcessor_thread.wait()
        self.saver_thread.quit()
        self.saver_thread.wait()
        self._finished_event.set()
        self.signal_finished.emit()

    def wait(self, timeout_ms=None):
        """等待异步收尾，仅供测试或后台协调器使用。"""
        timeout = None if timeout_ms is None else max(0.0, float(timeout_ms) / 1000.0)
        return bool(self._finished_event.wait(timeout))
