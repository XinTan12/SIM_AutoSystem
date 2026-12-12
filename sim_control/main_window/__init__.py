"""两套系统共用的 SIM 主界面。

``SimMainWindow`` 组合同目录的各功能混入类；微流控主窗口继承它，FLM 直接用它。
本包不导入 ``systems``、``control_wangbo`` 或高速相机、单片机等微流控模块（有边界测试）。
"""

from __future__ import annotations

from sim_control.main_window.window import SimMainWindow, load_window_style

__all__ = ["SimMainWindow", "load_window_style"]
