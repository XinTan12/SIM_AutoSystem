"""Per-file, non-persistent offline Wiener controls for the shared Recon page."""

from __future__ import annotations

from pathlib import Path

from PyQt5.QtCore import QThread, Qt, pyqtSlot
from PyQt5.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QDialogButtonBox, QDoubleSpinBox,
    QFileDialog, QFormLayout, QHBoxLayout, QInputDialog, QLabel, QLineEdit,
    QPushButton, QVBoxLayout, QWidget,
)

from sim_control.offline_sim_input import AmbiguousSimInputError, inspect_sim_input
from sim_control.offline_wiener import OfflineWienerJob, OfflineWienerWorker


class OfflineWienerSettingsDialog(QDialog):
    """Confirm optics for this file without editing the acquisition configuration."""

    def __init__(self, parent, layout, recon_config):
        super().__init__(parent)
        self.setWindowTitle("离线 Wiener 重建参数")
        self._layout = layout
        self._config = recon_config.snapshot()
        self.job = None
        self.resize(520, 400)
        box = QVBoxLayout(self)
        meta = getattr(layout, "metadata", {}) or {}
        optics_text = [f"{meta[key]:g}×" if key == "magnification" else f"NA {meta[key]:g}"
                       for key in ("magnification", "numerical_aperture")
                       if isinstance(meta.get(key), (int, float))]
        if meta.get("immersion"):
            optics_text.append(str(meta["immersion"]))
        objective = " / ".join(optics_text) if optics_text else "未知"
        calibration = ", ".join(
            str(meta[key]) for key in ("wavelength_source", "pixel_size_source", "excitation_na_source")
            if meta.get(key)
        )
        summary = QLabel(
            f"{layout.path.name}\n{len(layout.page_groups)} 组 × 9 帧，"
            f"{layout.width} × {layout.height}\n"
            f"文件物镜：{objective}；参数来源：{calibration or '未标定/未知'}。\n"
            "请核对来源和标定值；此处参数仅用于本次文件重建。\n"
            "逐组从本原图估计条纹参数，不套用在线估参文件。"
        )
        summary.setTextFormat(Qt.PlainText)
        summary.setWordWrap(True)
        box.addWidget(summary)
        form = QFormLayout()
        box.addLayout(form)
        self.wavelength = QComboBox()
        self.wavelength.setObjectName("cmb_offline_recon_wavelength")
        self.wavelength.addItem("请选择原图激发波长", None)
        for value in (405, 488, 561, 638, 647):
            self.wavelength.addItem(f"{value} nm", value)
        idx = self.wavelength.findData(layout.wavelength_nm)
        self.wavelength.setCurrentIndex(max(idx, 0))
        form.addRow("Ex 波长", self.wavelength)

        self.pixel_nm = self._number("spb_offline_recon_pixel_nm", 0, 1000, 4, layout.pixel_size_nm)
        self.pixel_nm.setSpecialValueText("请填写物方实测值")
        form.addRow("原图物方像元 (nm)", self.pixel_nm)
        self.illumination_na = self._number("spb_offline_recon_na", 0, 2, 4, layout.excitation_na)
        self.illumination_na.setSpecialValueText("请填写照明 NA")
        self.illumination_na.setToolTip("照明 NA 不是物镜标称 NA；需与拍摄原图时的 SLM 图案相符。")
        form.addRow("照明 NA", self.illumination_na)
        self.wiener = self._number("spb_offline_recon_wiener", 0.0001, 1000, 4, self._config.wiener)
        form.addRow("Wiener", self.wiener)

        self.otf = QLineEdit(self._configured_otf())
        self.otf.setObjectName("edit_offline_recon_otf")
        self.otf.setPlaceholderText("选择匹配原图的单页 OTF TIFF")
        form.addRow("OTF", self._file_row(self.otf, "选择 OTF"))
        self.background = QLineEdit()
        self.background.setObjectName("edit_offline_recon_background")
        self.background.setPlaceholderText("可选：匹配原图的二维暗场 TIFF")
        form.addRow("Backgr.", self._file_row(self.background, "选择暗场"))
        self.output_dir = QLineEdit(str(layout.path.parent))
        self.output_dir.setObjectName("edit_offline_recon_output_directory")
        form.addRow("输出文件夹", self._file_row(self.output_dir, "选择输出文件夹", directory=True))
        self.confirm = QCheckBox("已核对激发波长、照明 NA、物方像元和 OTF 与原图相匹配")
        self.confirm.setObjectName("chk_offline_recon_calibration")
        box.addWidget(self.confirm)
        self.error = QLabel()
        self.error.setObjectName("lbl_offline_recon_error")
        self.error.setTextFormat(Qt.PlainText)
        self.error.setWordWrap(True)
        self.error.setStyleSheet("color: #b02020;")
        box.addWidget(self.error)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Ok).setText("开始重建")
        buttons.accepted.connect(self._accept_job)
        buttons.rejected.connect(self.reject)
        box.addWidget(buttons)
        self.wavelength.currentIndexChanged.connect(self._change_wavelength)
        for widget in (self.pixel_nm, self.illumination_na):
            widget.valueChanged.connect(self._invalidate_confirmation)
        self.otf.textChanged.connect(self._invalidate_confirmation)

    def _number(self, name, minimum, maximum, decimals, value):
        widget = QDoubleSpinBox(self)
        widget.setObjectName(name)
        widget.setDecimals(decimals)
        widget.setRange(minimum, maximum)
        widget.setValue(float(value) if value is not None else minimum)
        return widget

    def _configured_otf(self):
        wavelength = self.wavelength.currentData()
        return self._config.otf_path_for_wavelength(wavelength) if wavelength else ""

    def _invalidate_confirmation(self, *_):
        self.confirm.setChecked(False)

    def _change_wavelength(self, *_):
        self.otf.setText(self._configured_otf())
        self._invalidate_confirmation()

    def _file_row(self, edit, title, *, directory=False):
        widget = QWidget(self)
        row = QHBoxLayout(widget)
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(edit, 1)
        button = QPushButton("...", widget)
        button.setMaximumWidth(40)
        row.addWidget(button)

        def choose():
            value = edit.text().strip()
            start = str(Path(value) if directory and value else Path(value).parent if value else self._layout.path.parent)
            if directory:
                path = QFileDialog.getExistingDirectory(self, title, start)
            else:
                path, _ = QFileDialog.getOpenFileName(self, title, start, "TIFF Files (*.tif *.tiff)")
            if path:
                edit.setText(path)

        button.clicked.connect(choose)
        return widget

    def _accept_job(self):
        wavelength = self.wavelength.currentData()
        pixel = self.pixel_nm.value()
        excitation_na = self.illumination_na.value()
        otf = self.otf.text().strip()
        background = self.background.text().strip()
        output_dir = self.output_dir.text().strip()
        if wavelength is None or pixel <= 0 or excitation_na <= 0:
            self.error.setText("必须填写原图激发波长、物方像元和照明 NA。")
            return
        if not otf or not Path(otf).is_file():
            self.error.setText("请选择存在的单页 OTF TIFF；不能自动猜测 OTF 通道。")
            return
        try:
            from tifffile import TiffFile
            with TiffFile(otf) as tif:
                if len(tif.pages) != 1 or len(tif.pages[0].shape) != 2:
                    raise ValueError("OTF 必须为单页二维 TIFF，请先选择正确通道。")
        except Exception as exc:
            self.error.setText(f"OTF 无效：{exc}")
            return
        if background and not Path(background).is_file():
            self.error.setText("暗场文件不存在。")
            return
        if not output_dir or not Path(output_dir).is_dir():
            self.error.setText("请选择存在的输出文件夹。")
            return
        if not self.confirm.isChecked():
            self.error.setText("请核对本次图像的标定参数（尤其物方像元和 OTF），并勾选确认。")
            return
        config = self._config.snapshot()
        config.enabled = True
        config.backend = "sim_wiener_gpu"
        config.wiener = self.wiener.value()
        config.excitation_na = excitation_na
        config.pixel_size_nm = pixel
        config.background_path = str(Path(background).resolve()) if background else ""
        config.use_saved_params = False
        setattr(config, f"otf_{wavelength}_path", str(Path(otf).resolve()))
        self.job = OfflineWienerJob(self._layout, config, int(wavelength), Path(output_dir).resolve())
        self.accept()


class OfflineReconMixin:
    """UI-thread state for a one-shot offline worker; never calls hardware."""

    def _setup_offline_recon(self):
        ui = getattr(self, "ui", None)
        if not hasattr(ui, "btn_main_recon_select_input") or getattr(self, "_offline_recon_wired", False):
            return
        self._offline_recon_wired = True
        self._offline_sim_input = None
        self._offline_wiener_thread = None
        self._offline_wiener_worker = None
        self._offline_wiener_result = None
        ui.btn_main_recon_select_input.clicked.connect(lambda _=False: OfflineReconMixin._choose_offline_sim_input(self))
        ui.btn_main_recon_wiener.clicked.connect(lambda _=False: OfflineReconMixin._start_offline_wiener(self))
        ui.btn_main_recon_cancel.clicked.connect(lambda _=False: OfflineReconMixin._cancel_offline_wiener(self))
        OfflineReconMixin._update_offline_recon_controls(self)

    def _offline_recon_status(self, message, details=None):
        label = self.ui.lbl_main_recon_offline_status
        label.setTextFormat(Qt.PlainText)
        label.setText(str(message))
        label.setToolTip(str(details if details is not None else message))

    def _offline_recon_active(self):
        return getattr(self, "_offline_wiener_thread", None) is not None

    def _online_recon_active(self):
        return bool(
            self.__dict__.get("_offline_online_tasks")
            or getattr(self, "btn_runScreenCell_continue_state", False)
            or getattr(self, "btn_runScreenCell_single_state", False)
            or (getattr(self, "sim_acquisition_in_progress", False)
                and not getattr(self, "sim_current_acquisition_raw_only", False))
        )

    def _update_offline_recon_controls(self):
        active = OfflineReconMixin._offline_recon_active(self)
        closing = getattr(self, "_sim_stage_position_closing", False)
        ui = self.ui
        ui.btn_main_recon_select_input.setEnabled(not (active or closing))
        ui.btn_main_recon_wiener.setEnabled(not (active or closing) and getattr(self, "_offline_sim_input", None) is not None)
        ui.btn_main_recon_cancel.setEnabled(active and not closing)

    def _choose_offline_sim_input(self):
        if OfflineReconMixin._offline_recon_active(self) or getattr(self, "_sim_stage_position_closing", False):
            return
        current = getattr(self, "_offline_sim_input", None)
        start = str(current.path.parent if current else Path.cwd() / "data" / "sim_9frames")
        path, _ = QFileDialog.getOpenFileName(self, "选择 SIM 原始九帧 TIFF", start, "TIFF Files (*.tif *.tiff)")
        if not path or getattr(self, "_sim_stage_position_closing", False):
            return
        self._offline_sim_input = None
        self._offline_wiener_result = None
        self.ui.edit_main_recon_input.clear()
        self.ui.edit_main_recon_input.setToolTip("")
        try:
            try:
                layout = inspect_sim_input(path)
            except AmbiguousSimInputError:
                choices = {
                    "请选择已核实的物理页序": None,
                    "时间连续组（每组 9 页相邻）": "group_then_acquisition_frame",
                    "Z 层优先（每 Z 层 9 页相邻）": "z_then_acquisition_frame",
                    "相位优先（每相位的全部 Z 层相邻）": "phase_then_z",
                }
                selected, accepted = QInputDialog.getItem(
                    self, "原图页序未标明",
                    "不能仅凭 9 的倍数推断采集页序。请按实际采集/导出方式指定：",
                    list(choices), 0, False,
                )
                if not accepted or not choices.get(selected):
                    OfflineReconMixin._offline_recon_status(self, "未确认原图物理页序；未选择文件。")
                    OfflineReconMixin._update_offline_recon_controls(self)
                    return
                layout = inspect_sim_input(path, order=choices[selected])
        except Exception as exc:
            OfflineReconMixin._offline_recon_status(self, f"原图无法读取：{exc}")
        else:
            if getattr(self, "_sim_stage_position_closing", False):
                return
            self._offline_sim_input = layout
            self.ui.edit_main_recon_input.setText(str(layout.path))
            self.ui.edit_main_recon_input.setToolTip(str(layout.path))
            OfflineReconMixin._offline_recon_status(
                self, f"原图：{len(layout.page_groups)} 组 × 9 帧 · {layout.width} × {layout.height}"
            )
        OfflineReconMixin._update_offline_recon_controls(self)

    def _confirm_offline_wiener_job(self, layout):
        dialog = OfflineWienerSettingsDialog(self, layout, self.sim_app_config.reconstruction)
        return dialog.job if dialog.exec_() == QDialog.Accepted else None

    def _start_offline_wiener(self):
        if (OfflineReconMixin._offline_recon_active(self) or getattr(self, "_sim_stage_position_closing", False)
                or getattr(self, "_offline_wiener_dialog_open", False)):
            return
        if OfflineReconMixin._online_recon_active(self):
            OfflineReconMixin._offline_recon_status(self, "正在进行在线重建或自动筛选，请结束后再开始离线重建。")
            return
        layout = getattr(self, "_offline_sim_input", None)
        if layout is None:
            return
        self._offline_wiener_dialog_open = True
        try:
            job = self._confirm_offline_wiener_job(layout)
        except Exception as exc:
            OfflineReconMixin._offline_recon_status(self, f"参数无效：{exc}")
            return
        finally:
            self._offline_wiener_dialog_open = False
        if job is None or getattr(self, "_sim_stage_position_closing", False):
            return
        # The dialog runs a nested event loop; an MCU task may have started meanwhile.
        if OfflineReconMixin._online_recon_active(self) or OfflineReconMixin._offline_recon_active(self):
            OfflineReconMixin._offline_recon_status(self, "已有重建任务，请待其结束。")
            return
        thread = QThread(self)
        try:
            worker = OfflineWienerWorker(job)
        except Exception as exc:
            thread.deleteLater()
            OfflineReconMixin._offline_recon_status(self, f"无法启动重建：{exc}")
            return
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.progress.connect(self._on_offline_wiener_progress)
        worker.succeeded.connect(self._on_offline_wiener_succeeded)
        worker.failed.connect(self._on_offline_wiener_failed)
        worker.cancelled.connect(self._on_offline_wiener_cancelled)
        worker.finished.connect(thread.quit, Qt.DirectConnection)
        thread.finished.connect(worker.deleteLater)
        thread.finished.connect(self._on_offline_wiener_thread_finished)
        self._offline_wiener_thread = thread
        self._offline_wiener_worker = worker
        self._offline_wiener_result = None
        self._offline_wiener_cancelling = False
        OfflineReconMixin._update_offline_recon_controls(self)
        OfflineReconMixin._offline_recon_status(self, "正在初始化 Wiener 重建…")
        thread.start()

    @pyqtSlot(int, int)
    def _on_offline_wiener_progress(self, done, total):
        if getattr(self, "_offline_wiener_cancelling", False):
            return
        OfflineReconMixin._offline_recon_status(self, f"正在重建：{done}/{total}")

    @pyqtSlot(object)
    def _on_offline_wiener_succeeded(self, result):
        self._offline_wiener_result = result
        warnings = "\n".join(result.warnings)
        message = f"已保存：{result.output_path.name}（{result.planes} 张）"
        if warnings:
            message += " · 有提示"
        OfflineReconMixin._offline_recon_status(self, message, f"{result.output_path}\n{warnings}".rstrip())

    @pyqtSlot(str)
    def _on_offline_wiener_failed(self, message):
        lines = str(message).splitlines()
        OfflineReconMixin._offline_recon_status(self, f"重建失败：{lines[0] if lines else '未知错误'}", message)

    @pyqtSlot()
    def _on_offline_wiener_cancelled(self):
        OfflineReconMixin._offline_recon_status(self, "已取消离线重建。")

    def _cancel_offline_wiener(self):
        worker = getattr(self, "_offline_wiener_worker", None)
        if worker is not None and not getattr(self, "_offline_wiener_cancelling", False):
            self._offline_wiener_cancelling = True
            worker.cancel()  # thread-safe Event, not a queued slot behind GPU work.
            self.ui.btn_main_recon_cancel.setEnabled(False)
            OfflineReconMixin._offline_recon_status(self, "取消中，等待当前重建完成…")

    def _shutdown_offline_wiener(self):
        OfflineReconMixin._cancel_offline_wiener(self)
        return not OfflineReconMixin._offline_recon_active(self)

    @pyqtSlot()
    def _on_offline_wiener_thread_finished(self):
        thread = self.sender()
        if thread is not getattr(self, "_offline_wiener_thread", None):
            return
        self._offline_wiener_thread = None
        self._offline_wiener_worker = None
        self._offline_wiener_cancelling = False
        thread.deleteLater()
        OfflineReconMixin._update_offline_recon_controls(self)
        if getattr(self, "_sim_stage_position_closing", False):
            self._resume_close_after_hardware()
