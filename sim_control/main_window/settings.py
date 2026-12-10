"""SIM 主界面：参数文件里 SIM 段的回填（Load 时用）。

由 ``sim_control.main_window.window.SimMainWindow`` 组合；两套系统（微流控、FLM）共用。
"""

from __future__ import annotations

import copy
import PyQt5.QtWidgets as qw
from sim_control.config_store import save_app_config
from sim_control.legacy_settings import merge_legacy_sim_control_payload


# 方法体里用 ``SimMainWindow.xxx(self, ...)`` 显式调用同一窗口的方法（搬家前写作
# ``MainWindow.xxx(self, ...)``）。类在 window.py 里定义好以后回填这个名字。
SimMainWindow = None


class SettingsMixin:
    """参数文件里 SIM 段的回填（Load 时用）。

    方法体从微流控主窗口原样搬来；``SimMainWindow`` 把各个混入类组合成完整的主界面。
    """

    def apply_loaded_sim_settings_payload(self, configure_settings, *, apply_legacy_sim_camera_settings=True):
        if SimMainWindow._block_during_sim_alignment(self):
            return
        sim_control_payload = configure_settings.get('sim_control')
        if sim_control_payload:
            # E3a stop-first 安全序列：Load = 重置采集。先关找样品激光并硬互锁——关光失败
            # （DAQ 拉低失败、状态仍 active/pending）则中止：不 merge、不改任何 config/UI，
            # 避免"config 已变硬件未停"中间态（load_configure_settings 期 on_sim_camera_setting_changed
            # 因 _loading 守卫 early-return，故安全序列必须在此显式补）。
            stop_immediate = getattr(self, "stop_immediate_live_mode", None)
            if callable(stop_immediate):
                stop_immediate(reset_dropdown=False)
            active_or_pending = getattr(self, "_immediate_live_active_or_pending", None)
            if callable(active_or_pending) and active_or_pending():
                qw.QMessageBox.warning(
                    self,
                    "SIM SLM",
                    "找样品激光未能关闭（DAQ 拉低失败），已中止加载 SIM 配置以避免硬件状态冲突。请检查 DAQ 后重试。",
                )
                return
            self.sim_app_config = merge_legacy_sim_control_payload(self.sim_app_config, sim_control_payload)
            save_app_config(self.sim_app_config, self.sim_app_config.config_path)
            # 先按新机器红光重建"按红光"的 UI 选项（采集/recon 波长项 + 红光下拉），
            # **必须先于下方 sync_sim_camera_controls_from_config 的 findData 回显**：否则 647 机器
            # 配置选 647 时下拉项还只有 638，findData(647) 失败回落 488（B-1 关键顺序）。
            self._apply_sim_red_laser_options(int(getattr(self.sim_app_config, "red_laser_nm", 638)))
            # B3：Load 替换了 sim_app_config（含 DAQ/Recon/Z-Scan）；把主界面三个 SIM 模块控件
            # 回填到最新配置（各 _init_* 内 blockSignals 防回环），并同步 controller DAQ / z-scan /
            # 常驻 recon worker，避免配置与控件/后端状态分裂（下次 Save 才不会用旧控件值覆盖）。
            for init_name in (
                "_init_daq_module_from_config",
                "_init_recon_module_from_config",
                "_init_zscan_module_from_config",
            ):
                init_fn = getattr(self, init_name, None)
                if callable(init_fn):
                    init_fn()
            controller = getattr(self, "sim_acquisition_controller", None)
            real_backend = bool(
                SimMainWindow._async_sim_hardware_available(self)
                and getattr(self.sim_app_config, "backend", None) is not None
                and not bool(getattr(self.sim_app_config.backend, "simulation_mode", True))
            )
            if controller is not None:
                if real_backend:
                    daq_snapshot = copy.copy(self.sim_app_config.daq)
                    wavelength = int(self.sim_app_config.selected_laser_nm)
                    exposure_us = int(self.sim_app_config.camera.exposure_us)

                    def _loaded_hardware_config():
                        controller.apply_daq_config(daq_snapshot)
                        controller.z_scan_config = self.sim_app_config.z_scan
                        if getattr(self, "sim_slm_connected", False):
                            return controller.select_running_order_for_task(wavelength, exposure_us)
                        return None

                    def _loaded_hardware_success(result):
                        list_immediate = getattr(controller, "list_immediate_dropdown_running_orders", None)
                        self.sim_immediate_ro_items = list(list_immediate()) if callable(list_immediate) else []
                        if result:
                            self.sim_app_config.selected_running_order = str(
                                dict(result).get("running_order_name", "")
                            )
                        self.refresh_sim_settings_summary()
                        refresh_dropdown = getattr(self, "refresh_immediate_ro_dropdown", None)
                        if callable(refresh_dropdown):
                            refresh_dropdown()

                    def _loaded_hardware_error(message):
                        print(f"SIM apply DAQ/z-scan config on load failed: {message}")

                    SimMainWindow._start_sim_hardware_command(
                        self,
                        _loaded_hardware_config,
                        _loaded_hardware_success,
                        _loaded_hardware_error,
                        "load hardware configuration",
                    )
                else:
                    try:
                        controller.apply_daq_config(self.sim_app_config.daq)
                        controller.z_scan_config = self.sim_app_config.z_scan
                        list_immediate = getattr(controller, "list_immediate_dropdown_running_orders", None)
                        self.sim_immediate_ro_items = list(list_immediate()) if callable(list_immediate) else []
                    except Exception as exc:
                        print(f"SIM apply DAQ/z-scan config on load failed: {exc}")
            ensure_worker = getattr(self, "ensure_sim_reconstruction_worker", None)
            if callable(ensure_worker):
                ensure_worker()  # B6：经 queued signal 下发 reconstruction 快照到常驻 worker
        elif apply_legacy_sim_camera_settings:
            self.sync_sim_camera_config_from_ui(save_to_disk=False)
        self.sync_sim_camera_controls_from_config()
        refresh_save_preview = getattr(self, "_refresh_sim_save_path_preview", None)
        if callable(refresh_save_preview):
            refresh_save_preview()
        self.refresh_sim_settings_summary()
        # E3a：加载新红光/波长后，若 SLM 已连接则按新采集波长重选正式 RO 并刷新 immediate 下拉，
        # 使 UI / config / SLM RO 三者一致（stop 已在上方完成且互锁通过）。
        if sim_control_payload and getattr(self, "sim_slm_connected", False) and not real_backend:
            try:
                self.select_current_sim_running_order(save_to_disk=False)
            except Exception as e:
                print(f"SIM SLM running order refresh on load failed: {str(e)}")
                self.sim_app_config.selected_running_order = ""
            refresh_dropdown = getattr(self, "refresh_immediate_ro_dropdown", None)
            if callable(refresh_dropdown):
                refresh_dropdown()
