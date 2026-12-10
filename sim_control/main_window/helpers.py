"""SIM 主界面用到的模块级函数、常量和一次性后台 worker。

从微流控主窗口 ``control_wangbo/main.py`` 原样搬来，两套系统共用；微流控主窗口也从这里导入
``_ConnectWorker``、``_GuiCallbackBridge``（高速相机枚举用）。
"""

from __future__ import annotations

from PyQt5.QtCore import QObject, Qt, pyqtSlot, pyqtSignal
from PyQt5.QtGui import QFontMetrics, QTextLayout, QTextOption
import PyQt5.QtWidgets as qw
import logging
from pathlib import Path
from sim_control.legacy_settings import clone_sim_app_config


# 仓库根：本文件在 sim_control/main_window/ 下，向上两级（与搬家前按 control_wangbo/main.py 算的是同一个目录）。
PROJECT_ROOT = Path(__file__).resolve().parents[2]

logger = logging.getLogger("sim_control.main_window")

# SIM 集成区使用毫秒级 UI 控件，进入 sim_control 前统一转换为微秒级配置。
SIM_EXPOSURE_MIN_MS = 1
SIM_EXPOSURE_MAX_MS = 10_000
SIM_EXPOSURE_DEFAULT_MS = 10
SIM_PREVIEW_EXPOSURE_US = 30_000
SIM_BIT_DEPTH_DEFAULT = 16
USER_FACING_BIT_DEPTHS = (8, 12, 16)
SIM_RUNTIME_LED_SIZE_PX = 16
SIM_RUNTIME_LED_RADIUS_PX = SIM_RUNTIME_LED_SIZE_PX // 2
SIM_RUNTIME_LED_GRAY_STYLE = (
    f"background-color: #8b949e; border-radius: {SIM_RUNTIME_LED_RADIUS_PX}px;"
)
SIM_RAW_STACK_DEFAULT_FOLDER = PROJECT_ROOT / "data" / "sim_9frames"
SIM_RAW_STACK_DEFAULT_SUFFIX = ""


def _two_line_save_preview_text(text, font, width, paint_device):
    """Wrap using the label's actual font metrics, eliding only the second line."""
    if width <= 0:
        return text
    layout = QTextLayout(text, font, paint_device)
    option = QTextOption()
    option.setWrapMode(QTextOption.WrapAtWordBoundaryOrAnywhere)
    layout.setTextOption(option)
    layout.beginLayout()
    lines = []
    try:
        for _ in range(3):
            line = layout.createLine()
            if not line.isValid():
                break
            line.setLineWidth(width)
            lines.append((line.textStart(), line.textLength()))
    finally:
        layout.endLayout()
    if len(lines) <= 2:
        return text
    first_start, first_length = lines[0]
    second_start = lines[1][0]
    metrics = QFontMetrics(font, paint_device)
    second = metrics.elidedText(text[second_start:], Qt.ElideMiddle, width)
    return text[first_start:first_start + first_length].rstrip() + "\n" + second


def classify_sim_z_scan_acquisition(z_scan_config, *, raw_only):
    """Return the formal-acquisition branch for the Z-Scan three-state UI.

    ``z_stack`` is intentionally available only to the manual raw SIM9 entry.
    The reconstruction/MCU entry has no multi-plane result contract, so that
    combination is rejected before any preview, stage, laser, or device action.
    """
    if not bool(getattr(z_scan_config, "enabled", False)):
        return "single"
    if bool(getattr(z_scan_config, "select_focus_plane", True)):
        return "autofocus"
    return "z_stack" if bool(raw_only) else "blocked_z_stack"


def _zscan_return_outcome_payload(source):
    """Normalize a return outcome from a result attribute or acquisition metadata."""
    if source is None:
        return {}
    if isinstance(source, dict):
        outcome = source.get("return_outcome")
        metadata = source.get("metadata", source)
    else:
        outcome = getattr(source, "return_outcome", None)
        metadata = getattr(source, "metadata", None)
    if outcome is None and isinstance(metadata, dict):
        z_scan_metadata = metadata.get("z_scan", {})
        if isinstance(z_scan_metadata, dict):
            outcome = z_scan_metadata.get("return_outcome")
        if outcome is None:
            outcome = metadata.get("return_outcome")
    if outcome is None:
        return {}

    def read(name, default=None):
        if isinstance(outcome, dict):
            return outcome.get(name, default)
        return getattr(outcome, name, default)

    return {
        "requested": bool(read("requested", False)),
        "attempted": bool(read("attempted", False)),
        "succeeded": bool(read("succeeded", False)),
        "target_z_um": read("target_z_um"),
        "final_z_um": read("final_z_um"),
        "error": str(read("error", "") or ""),
    }


def _zscan_return_message(source):
    """Build a concise user-facing return summary without changing scan status."""
    outcome = _zscan_return_outcome_payload(source)
    if not outcome or not outcome["requested"]:
        return ""
    if outcome["succeeded"]:
        final_z_um = outcome.get("final_z_um")
        try:
            return f"Returned to initial Z ({float(final_z_um):.2f} um)."
        except (TypeError, ValueError):
            return "Returned to initial Z."
    if outcome["attempted"]:
        error = outcome.get("error")
        return f"Return failed: {error}." if error else "Return failed."
    return "Return was requested but not attempted."


def create_sim_runtime_led(parent, object_name=""):
    led = qw.QLabel(parent)
    if object_name:
        led.setObjectName(object_name)
    led.setFixedSize(SIM_RUNTIME_LED_SIZE_PX, SIM_RUNTIME_LED_SIZE_PX)
    led.setText("")
    led.setStyleSheet(SIM_RUNTIME_LED_GRAY_STYLE)
    return led


def apply_real_hardware_preference(config, camera_devices, slm_devices, daq_devices):
    """根据探测到的真实设备更新配置，让主界面优先选择已连接的相机、SLM 和 DAQ。"""
    updated = clone_sim_app_config(config)
    if camera_devices:
        current_label = (updated.camera.device_label or "").strip().lower()
        matching_camera = next(
            (device for device in camera_devices if int(device.get("index", -1)) == int(updated.camera.device_index)),
            None,
        )
        if matching_camera is None:
            matching_camera = camera_devices[0]
        elif current_label != str(matching_camera.get("display", "")).strip().lower():
            matching_camera = camera_devices[0]
        updated.camera.device_index = int(matching_camera.get("index", 0))
        updated.camera.device_label = str(matching_camera.get("display", ""))
    return updated


def sim_exposure_us_to_ms(exposure_us):
    """把 SIM 配置中的微秒曝光换算成旧主界面 spinbox 使用的毫秒整数。"""
    value_ms = int(round(float(exposure_us) / 1000.0))
    return max(SIM_EXPOSURE_MIN_MS, min(SIM_EXPOSURE_MAX_MS, value_ms))


def sim_exposure_ms_to_us(exposure_ms):
    """把主界面毫秒输入转换回 SIM 配置持久化使用的微秒值。"""
    value_ms = int(round(float(exposure_ms)))
    value_ms = max(SIM_EXPOSURE_MIN_MS, min(SIM_EXPOSURE_MAX_MS, value_ms))
    return value_ms * 1000


def normalize_legacy_sim_exposure_setting(exposure_value):
    """兼容旧配置里可能混用毫秒和微秒的曝光字段，并统一输出毫秒值。"""
    value = int(round(float(exposure_value)))
    if value > SIM_EXPOSURE_MAX_MS:
        return sim_exposure_us_to_ms(value)
    return max(SIM_EXPOSURE_MIN_MS, min(SIM_EXPOSURE_MAX_MS, value))


def sim_bit_depth_to_label(bit_depth):
    """把相机位深整数格式化成主界面下拉框的显示文本。"""
    value = int(round(float(bit_depth)))
    return f"{value}-bit"


def sim_bit_depth_from_label(label, default=SIM_BIT_DEPTH_DEFAULT):
    """从下拉框文本中解析相机位深；无数字时回退到默认位深。"""
    digits = "".join(ch for ch in str(label) if ch.isdigit())
    if not digits:
        return int(default)
    return int(digits)


# _ConnectWorker 和 _GuiCallbackBridge 名字带下划线，但微流控 main.py 的高速相机枚举也从这里导入它们，
# 是跨包共用的接口：改名或改签名时同步改 systems/microfluidics/control_wangbo/main.py。
class _ConnectWorker(QObject):
    """One-shot hardware-connect worker; runs ``fn()`` in a QThread and reports back.

    Signals are emitted in order: ``signal_success`` or ``signal_error``, then ``signal_finished``.
    The caller is responsible for calling ``thread.quit()`` and ``thread.wait()`` in the
    ``signal_finished`` slot.
    """

    signal_success = pyqtSignal(object)
    signal_error = pyqtSignal(str)
    signal_finished = pyqtSignal()

    def __init__(self, fn, parent=None, cleanup_fn=None):
        super().__init__(parent)
        self._fn = fn
        self._cleanup_fn = cleanup_fn

    @pyqtSlot()
    def run(self) -> None:
        try:
            result = self._fn()
            self.signal_success.emit(result)
        except Exception as exc:
            if self._cleanup_fn is not None:
                try:
                    self._cleanup_fn()
                except Exception:
                    pass
            self.signal_error.emit(str(exc))
        finally:
            self.signal_finished.emit()


class _GuiCallbackBridge(QObject):
    """把一次性 worker 的 Python 回调安全投递回 GUI 所在线程。"""

    def __init__(self, on_success=None, on_error=None, on_finished=None, parent=None):
        super().__init__(parent)
        self._on_success = on_success
        self._on_error = on_error
        self._on_finished = on_finished

    @pyqtSlot(object)
    def slot_success(self, payload):
        if self._on_success is not None:
            self._on_success(payload)

    @pyqtSlot(str)
    def slot_error(self, message):
        if self._on_error is not None:
            self._on_error(str(message))

    @pyqtSlot()
    def slot_finished(self):
        if self._on_finished is not None:
            self._on_finished()
