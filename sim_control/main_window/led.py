"""SIM 主界面：LED 电源：连接、输出开关和错误提示的界面接线。

由 ``sim_control.main_window.window.SimMainWindow`` 组合；仅在 SIM-微流控中启用。
"""

from __future__ import annotations

from PyQt5.QtCore import QTimer
import PyQt5.QtWidgets as qw
from sim_control.button_style import set_confirmed_button_style
from sim_control.led_power_controller import LedPowerController
from sim_control.main_window.helpers import logger


class LedMixin:
    """LED 电源：连接、输出开关和错误提示的界面接线。

    方法体从微流控主窗口原样搬来；``SimMainWindow`` 把各个混入类组合成完整的主界面。
    """

    def setup_led_power_control(self):
        """只接线静态按钮；串口创建、查询和关闭由独立 worker 完成。"""
        if self.sim_app_config.system == "flm":
            group = getattr(self.ui, "grp_sim_led_actions", None)
            if group is not None:
                self.ui.layout_sim_acquisition_and_led.removeWidget(group)
                group.hide()
                group.setParent(None)
                group.deleteLater()
                del self.ui.grp_sim_led_actions
                del self.ui.layout_sim_led_actions
                del self.ui.btn_led_connect
                del self.ui.btn_led_power
            return
        if getattr(self, "led_power_controller", None) is not None:
            return
        self._led_close_pending = False
        self._led_power_last_error = ""
        controller = LedPowerController(
            self.sim_app_config.led_power, self.sim_app_config.backend, self,
        )
        self.led_power_controller = controller
        self.ui.btn_led_connect.clicked.connect(self._on_led_connect_clicked)
        self.ui.btn_led_power.clicked.connect(lambda _checked=False: LedMixin._on_led_power_clicked(self))
        controller.state_changed.connect(self._on_led_power_state_changed)
        controller.busy_changed.connect(self._on_led_power_busy_changed)
        controller.error.connect(self._on_led_power_error)
        controller.shutdown_finished.connect(self._on_led_power_shutdown_finished)
        self._refresh_led_power_controls()

    def _on_led_connect_clicked(self, _checked=False):
        controller = self.led_power_controller
        if controller.is_connected:
            controller.disconnect()
        elif not getattr(self, "_sim_stage_position_closing", False):
            # 关窗开始后不再连接（关窗自己会调 ``shutdown()`` 补关灯）；断开是停止类，上面照常。
            controller.initialize()

    def _on_led_power_clicked(self, _checked=False):
        controller = self.led_power_controller
        if getattr(self, "_sim_stage_position_closing", False) and controller.output_on is not True:
            # 关窗开始后不再开灯；输出已开时点击是关灯，属于停止类，照常交给 controller。
            return
        controller.toggle()

    def _led_power_tooltip(self, message):
        config = self.sim_app_config.led_power
        def protection_label(value):
            return "开启" if value is True else ("关闭" if value is False else str(value))

        summary = (
            f"配置：{config.voltage_v} V / {config.current_a} A；"
            f"OVP {protection_label(config.ovp_enabled)}，"
            f"OCP {protection_label(config.ocp_enabled)}。"
        )
        previous_error = getattr(self, "_led_power_last_error", "")
        return "\n".join(filter(None, (message, summary, previous_error)))

    def _on_led_power_state_changed(self, enabled):
        self._led_power_last_error = self.led_power_controller.last_error
        self._refresh_led_power_controls()

    def _refresh_led_power_controls(self):
        controller = self.led_power_controller
        connected = controller.is_connected
        enabled = controller.output_on
        closing = (
            controller.is_closing or controller.is_shutdown
            or getattr(self, "_led_close_pending", False)
        )
        blocked = controller.busy or closing
        self.ui.btn_led_connect.setText("断开LED" if connected else "LED连接")
        self.ui.btn_led_connect.setEnabled(not blocked)
        self.ui.btn_led_power.setEnabled(not blocked and connected and enabled is not None)
        set_confirmed_button_style(
            self.ui.btn_led_power,
            connected and enabled is True and not blocked
            and not getattr(self, "_sim_stage_position_closing", False),
        )
        self.ui.btn_led_power.setText(
            "LED：未知" if enabled is None and self._led_power_last_error
            else ("LED：ON" if enabled else "LED：OFF")
        )
        if closing:
            message = "正在取消 LED 准备并完成必要的关灯和串口释放。"
        elif controller.busy:
            message = (
                "正在处理 LED 请求并回读确认输出状态，请稍候。" if connected
                else "正在连接 LED 电源，确认关闭、设置电压和电流并回读 OVP/OCP。"
            )
        elif enabled is None and self._led_power_last_error:
            message = "LED 电源状态未知；请点击上方 LED连接，重新连接并确认关闭。"
        elif not connected:
            message = (
                "已确认输出关闭并断开；请点击上方 LED连接。" if enabled is False
                else "尚未连接；默认不开灯，电源实际输出尚未回读。请先点击上方 LED连接。"
            )
        else:
            message = (
                "已确认输出开启；点击关闭 LED。" if enabled
                else "已确认输出关闭；点击开启前会重新设置并回读电压、电流和保护状态。"
            )
        self.ui.btn_led_power.setToolTip(self._led_power_tooltip(message))
        connection_message = (
            "点击断开：先关闭 LED 并回读确认，再释放串口。" if connected
            else "点击连接 LED 电源：确认关闭、应用并回读工作预设；连接成功保持关灯。"
        )
        self.ui.btn_led_connect.setToolTip(self._led_power_tooltip(
            message if blocked else connection_message
        ))

    def _on_led_power_busy_changed(self, busy):
        self._refresh_led_power_controls()

    def _on_led_power_error(self, message):
        logger.error("%s", message)
        self._led_power_last_error = message
        self._refresh_led_power_controls()
        controller = self.led_power_controller
        if not (
            controller.is_closing or controller.is_shutdown
            or getattr(self, "_led_close_pending", False)
        ):
            qw.QMessageBox.warning(self, "LED 电源", message)

    def _on_led_power_shutdown_finished(self):
        if getattr(self, "_led_close_pending", False):
            # SLM 关光期间由它自己的完成回调推进关窗。LED 的迟到通知不能替用户重试失败的关光。
            if (getattr(self, "_sim_alignment_owned", False)
                    or getattr(self, "_sim_preview_pattern_stop_failed", False)
                    or getattr(self, "_sim_preview_activation_cancel", None) is not None
                    or getattr(getattr(self, "sim_acquisition_controller", None),
                               "is_immediate_live_engaged", False) is True):
                return
            QTimer.singleShot(0, self.close)
