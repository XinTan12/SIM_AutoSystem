"""SIM 主界面：Recon 页：重建参数、OTF / 背景 / 输出路径和照明 NA 显示。

由 ``sim_control.main_window.window.SimMainWindow`` 组合；两套系统（微流控、FLM）共用。
"""

from __future__ import annotations

import PyQt5.QtWidgets as qw
from pathlib import Path
from sim_control.config_store import DEFAULT_RECONSTRUCTION_OUTPUT_DIR
from sim_control.illumination_na import effective_reconstruction_config
from sim_control.models import SIM_OBJECTIVES, supported_lasers_for
from sim_control.main_window.offline_recon import OfflineReconMixin


# 方法体里用 ``SimMainWindow.xxx(self, ...)`` 显式调用同一窗口的方法（搬家前写作
# ``MainWindow.xxx(self, ...)``）。类在 window.py 里定义好以后回填这个名字。
SimMainWindow = None


class ReconMixin(OfflineReconMixin):
    """Recon 页：重建参数、OTF / 背景 / 输出路径和照明 NA 显示。

    方法体从微流控主窗口原样搬来；``SimMainWindow`` 把各个混入类组合成完整的主界面。
    """

    # ===================== Recon 模块（主 GUI 一级重建参数接线） =====================
    def setup_sim_recon_module(self):
        """为静态定义的主 GUI Recon 模块填充波长下拉、补列伸缩、从配置初始化并接线。

        控件（``*_main_recon_*`` 前缀）已由 CellSorting_ui 在 DAQ 组与 SIM Runtime 组之间静态定义：
        Wiener / Illumination NA / Pixel(nm) / Ex 波长下拉、OTF / Background / Output 路径 + Browse。
        波长下拉只切换"查看/编辑哪个波长的 OTF"，绝不改采集波长（唯一入口为 cmb_sCMOS_laser）。
        """
        group = getattr(self.ui, "grp_recon", None)
        if group is None:
            return
        if getattr(self, "_recon_module_wired", False):
            return
        # 列伸缩：col1=1 让 OTF/Background/Output 的 edit_* 跨 col1-2 拉伸吸收余量；
        # col3=0——na/wavelength 已限宽 90，不再被列拉伸（避免参数 spinbox 过宽）。
        # .ui columnStretch 不被 pyuic5 生成，运行时补。
        grid = getattr(self.ui, "gridLayout_recon", None)
        if grid is not None:
            grid.setColumnStretch(0, 0)
            grid.setColumnStretch(1, 1)
            grid.setColumnStretch(2, 0)
            grid.setColumnStretch(3, 0)
        # 波长下拉项（带 itemData，.ui 无法静态表达）。
        self.ui.cmb_main_recon_wavelength.blockSignals(True)
        self.ui.cmb_main_recon_wavelength.clear()
        for wl in supported_lasers_for(int(self.sim_app_config.red_laser_nm)):
            self.ui.cmb_main_recon_wavelength.addItem(f"{int(wl)} nm", int(wl))
        self.ui.cmb_main_recon_wavelength.blockSignals(False)
        self._main_recon_current_wavelength_nm = int(self.sim_app_config.selected_laser_nm)
        self._init_recon_module_from_config()
        self.ui.spb_main_recon_wiener.valueChanged.connect(self.on_main_recon_setting_changed)
        self.ui.spb_main_recon_na.valueChanged.connect(self.on_main_recon_setting_changed)
        self.ui.spb_main_recon_pixel_nm.valueChanged.connect(self.on_main_recon_setting_changed)
        self.ui.cmb_main_recon_wavelength.currentIndexChanged.connect(self._on_main_recon_wavelength_changed)
        self.ui.edit_main_recon_otf.editingFinished.connect(self.on_main_recon_setting_changed)
        self.ui.edit_main_recon_background.editingFinished.connect(self.on_main_recon_setting_changed)
        self.ui.edit_main_recon_output.editingFinished.connect(self.on_main_recon_setting_changed)
        self.ui.btn_main_recon_browse_otf.clicked.connect(lambda _c=False: self._browse_main_recon_otf())
        self.ui.btn_main_recon_browse_background.clicked.connect(lambda _c=False: self._browse_main_recon_background())
        self.ui.btn_main_recon_browse_output.clicked.connect(lambda _c=False: self._browse_main_recon_output())
        self._recon_module_wired = True
        OfflineReconMixin._setup_offline_recon(self)

    def _init_recon_module_from_config(self):
        """从 ``self.sim_app_config.reconstruction`` 填充 Recon 控件（blockSignals 防回环）。"""
        if not hasattr(self.ui, "spb_main_recon_wiener"):
            return
        recon = self.sim_app_config.reconstruction
        objective_combo = getattr(self.ui, "cmb_main_savePath_objective", None)
        if objective_combo is not None:
            index = objective_combo.findData(recon.objective_id)
            if index >= 0:
                signals_blocked = objective_combo.blockSignals(True)
                objective_combo.setCurrentIndex(index)
                objective_combo.blockSignals(signals_blocked)
        wavelength_nm = int(self.sim_app_config.selected_laser_nm)
        self._main_recon_current_wavelength_nm = wavelength_nm
        widgets = (
            self.ui.spb_main_recon_wiener,
            self.ui.spb_main_recon_pixel_nm,
            self.ui.cmb_main_recon_wavelength,
            self.ui.edit_main_recon_otf,
            self.ui.edit_main_recon_background,
            self.ui.edit_main_recon_output,
        )
        for w in widgets:
            w.blockSignals(True)
        try:
            self.ui.spb_main_recon_wiener.setValue(float(recon.wiener))
            SimMainWindow._refresh_sim_illumination_na(self)
            self.ui.spb_main_recon_pixel_nm.setValue(float(recon.pixel_size_nm))
            wl_index = self.ui.cmb_main_recon_wavelength.findData(wavelength_nm)
            self.ui.cmb_main_recon_wavelength.setCurrentIndex(wl_index if wl_index >= 0 else 0)
            self.ui.edit_main_recon_otf.setText(recon.otf_path_for_wavelength(wavelength_nm))
            self.ui.edit_main_recon_background.setText(str(recon.background_path))
            self.ui.edit_main_recon_output.setText(str(recon.output_path))
        finally:
            for w in widgets:
                w.blockSignals(False)

    def _refresh_sim_illumination_na(self):
        spin = getattr(self.ui, "spb_main_recon_na", None)
        if spin is None:
            return
        recon = self.sim_app_config.reconstruction
        radius = SimMainWindow._current_sim_mask_radius(self)
        na = recon.excitation_na if radius is None else effective_reconstruction_config(recon, radius).excitation_na
        if radius is None:
            tooltip = "连接或刷新 SLM 后按板载图案确定照明 NA。"
        else:
            objective = SIM_OBJECTIVES[recon.objective_id]
            tooltip = f"半径 {radius:g} mm，{objective.label}，怀柔一楼照明 NA {na:.6g}。重建使用实时参数估计。"
            if na > objective.numerical_aperture:
                tooltip += " 计算值超过物镜标称 NA，请核对板载图案与物镜的组合。"
        signals_blocked = spin.blockSignals(True)
        try:
            spin.setValue(float(f"{na:.2f}"))
            spin.setEnabled(False)
            spin.setToolTip(tooltip)
        finally:
            spin.blockSignals(signals_blocked)

    def _store_main_recon_otf_path(self):
        """把 OTF 输入框存到当前波长对应的 config 字段（``otf_<wl>_path``）。"""
        wavelength_nm = int(getattr(self, "_main_recon_current_wavelength_nm", self.sim_app_config.selected_laser_nm))
        setattr(
            self.sim_app_config.reconstruction,
            f"otf_{wavelength_nm}_path",
            self.ui.edit_main_recon_otf.text().strip(),
        )

    def _on_main_recon_wavelength_changed(self, *_):
        """Recon 波长下拉变化：先存当前波长 OTF，再加载新波长 OTF（不改采集波长、不落盘）。"""
        if getattr(self, "_loading_configure_settings", False):
            return
        self._store_main_recon_otf_path()
        data = self.ui.cmb_main_recon_wavelength.currentData()
        wavelength_nm = int(data) if data is not None else int(self.sim_app_config.selected_laser_nm)
        self._main_recon_current_wavelength_nm = wavelength_nm
        self.ui.edit_main_recon_otf.blockSignals(True)
        self.ui.edit_main_recon_otf.setText(
            self.sim_app_config.reconstruction.otf_path_for_wavelength(wavelength_nm)
        )
        self.ui.edit_main_recon_otf.blockSignals(False)

    def _persist_main_recon_config_from_ui(self):
        """把 Recon 控件读回 ``sim_app_config.reconstruction``（含按波长保存当前 OTF）。"""
        if not getattr(self, "_recon_module_wired", False):
            return
        self._store_main_recon_otf_path()
        recon = self.sim_app_config.reconstruction
        recon.wiener = float(self.ui.spb_main_recon_wiener.value())
        recon.pixel_size_nm = float(self.ui.spb_main_recon_pixel_nm.value())
        recon.background_path = self.ui.edit_main_recon_background.text().strip()
        recon.output_path = self.ui.edit_main_recon_output.text().strip() or DEFAULT_RECONSTRUCTION_OUTPUT_DIR

    def on_main_recon_setting_changed(self, *_):
        """Recon 控件改值 → 写回 reconstruction 配置 + 落盘 + B6 下发 worker + 刷新摘要。"""
        if getattr(self, "_loading_configure_settings", False):
            return
        if not getattr(self, "_recon_module_wired", False):
            return
        self._persist_main_recon_config_from_ui()
        try:
            SimMainWindow._submit_sim_config_snapshot(self)
        except Exception as exc:
            print(f"SIM recon config save failed: {exc}")
        # B6：经常驻 recon worker 的 queued slot 下发配置快照（ensure_* 内部 emit；不裸 setter）。
        ensure_worker = getattr(self, "ensure_sim_reconstruction_worker", None)
        if callable(ensure_worker):
            ensure_worker()
        refresh_summary = getattr(self, "refresh_sim_settings_summary", None)
        if callable(refresh_summary):
            refresh_summary()

    def _browse_main_recon_file(self, edit, title):
        """Recon 路径文件选择器：选中后写回输入框并触发一次保存。"""
        current = edit.text().strip()
        start_dir = str(Path(current).parent if current else Path.cwd())
        path, _ = qw.QFileDialog.getOpenFileName(
            self, title, start_dir, "TIFF Files (*.tif *.tiff);;All Files (*.*)"
        )
        if path:
            edit.setText(path)
            self.on_main_recon_setting_changed()

    def _browse_main_recon_otf(self):
        self._browse_main_recon_file(self.ui.edit_main_recon_otf, "Select OTF File")

    def _browse_main_recon_background(self):
        self._browse_main_recon_file(self.ui.edit_main_recon_background, "Select Background File")

    def _browse_main_recon_output(self):
        current = self.ui.edit_main_recon_output.text().strip()
        start_dir = current if current else str(Path.cwd())
        path = qw.QFileDialog.getExistingDirectory(self, "Select Reconstruction Output Folder", start_dir)
        if path:
            self.ui.edit_main_recon_output.setText(path)
            self.on_main_recon_setting_changed()
