"""SIM 主界面：Save Path 页：保存文件夹、后缀、编号和文件名预览。

由 ``sim_control.main_window.window.SimMainWindow`` 组合；两套系统（微流控、FLM）共用。
"""

from __future__ import annotations

from PyQt5.QtCore import QRegExp
from PyQt5.QtGui import QRegExpValidator
import PyQt5.QtWidgets as qw
import math
from pathlib import Path
from sim_control.illumination_na import (
    illumination_na_from_radius,
    illumination_na_from_running_order_name,
)
from sim_control.models import DEFAULT_SIM_OBJECTIVE_ID, SIM_OBJECTIVES
from sim_control.pipeline import _safe_filename_token
from sim_control.main_window.helpers import (
    PROJECT_ROOT,
    SIM_RAW_STACK_DEFAULT_FOLDER,
    SIM_RAW_STACK_DEFAULT_SUFFIX,
    _two_line_save_preview_text,
)


# 方法体里用 ``SimMainWindow.xxx(self, ...)`` 显式调用同一窗口的方法（搬家前写作
# ``MainWindow.xxx(self, ...)``）。类在 window.py 里定义好以后回填这个名字。
SimMainWindow = None


class SavePathMixin:
    """Save Path 页：保存文件夹、后缀、编号和文件名预览。

    方法体从微流控主窗口原样搬来；``SimMainWindow`` 把各个混入类组合成完整的主界面。
    """

    def setup_sim_save_path_module(self):
        group = getattr(self.ui, "grp_savePath", None)
        if group is None or getattr(self, "_sim_save_path_module_wired", False):
            return
        grid = getattr(self.ui, "gridLayout_savePath", None)
        if grid is not None:
            grid.setColumnStretch(0, 0)
            grid.setColumnStretch(1, 1)
            grid.setColumnStretch(2, 0)
        suffix_edit = getattr(self.ui, "edit_main_savePath_prefix", None)
        if suffix_edit is not None:
            suffix_edit.setValidator(QRegExpValidator(QRegExp("[A-Za-z0-9_.-]*"), suffix_edit))
        preview_label = getattr(self.ui, "lbl_main_savePath_preview", None)
        if preview_label is not None:
            preview_label.installEventFilter(self)
        objective_combo = self.ui.cmb_main_savePath_objective
        for objective_id, objective in SIM_OBJECTIVES.items():
            objective_combo.addItem(objective.label, objective_id)
        objective_combo.setCurrentIndex(objective_combo.findData(SimMainWindow._current_sim_objective_id(self)))
        objective_combo.currentIndexChanged.connect(self._on_sim_objective_changed)
        self._set_sim_save_path_controls(
            folder=str(SIM_RAW_STACK_DEFAULT_FOLDER),
            suffix=SIM_RAW_STACK_DEFAULT_SUFFIX,
            start_number=1,
            next_number=getattr(self, "sim_save_next_number", 1),
        )
        browse = getattr(self.ui, "btn_main_savePath_browse", None)
        if browse is not None:
            browse.clicked.connect(self._browse_main_save_path_folder)
        if suffix_edit is not None:
            suffix_edit.textChanged.connect(self._refresh_sim_save_path_preview)
            suffix_edit.editingFinished.connect(self._normalize_main_save_path_suffix)
        start_spin = getattr(self.ui, "spb_main_savePath_startNumber", None)
        if start_spin is not None:
            start_spin.valueChanged.connect(self._on_main_save_path_start_number_changed)
        self._sim_save_path_module_wired = True

    def _current_sim_objective_id(self):
        recon = getattr(getattr(self, "sim_app_config", None), "reconstruction", None)
        return getattr(recon, "objective_id", DEFAULT_SIM_OBJECTIVE_ID)

    def _on_sim_objective_changed(self, index):
        objective_id = self.ui.cmb_main_savePath_objective.itemData(index)
        if objective_id in SIM_OBJECTIVES:
            self.sim_app_config.reconstruction.objective_id = objective_id
            SimMainWindow._refresh_sim_illumination_na(self)
            self._refresh_sim_save_path_preview()

    def _coerce_sim_save_start_number(self, value):
        try:
            number = int(value)
        except (TypeError, ValueError):
            number = 1
        return max(1, min(99999, number))

    def _coerce_sim_save_next_number(self, value, default=1):
        try:
            number = int(value)
        except (TypeError, ValueError):
            number = int(default)
        return max(1, number)

    def _normal_sim_save_folder(self, folder_text):
        text = str(folder_text or "").strip()
        folder = Path(text) if text else SIM_RAW_STACK_DEFAULT_FOLDER
        if not folder.is_absolute():
            folder = PROJECT_ROOT / folder
        return str(folder)

    def _sanitize_sim_save_suffix(self, suffix_text):
        raw = str(suffix_text or "").strip()
        if not raw:
            return ""
        token = _safe_filename_token(raw)
        while ".." in token:
            token = token.replace("..", ".")
        return token.strip("._-")

    def _sim_save_filename_for_number(
        self,
        number,
        suffix=None,
        wavelength_nm=None,
        illumination_na=None,
        running_order_name=None,
        z_scan_enabled=None,
        z_scan_step_nm=None,
        exposure_us=None,
        roi_width=None,
        roi_height=None,
        capture_mode="sim9",
        prefix=None,
        mask_radius_mm=None,
        objective_id=None,
    ):
        # ``prefix`` remains an internal call-site alias for older settings/tests;
        # its value is now appended as the user suffix.
        if suffix is None:
            suffix = prefix
        suffix_edit = getattr(self.ui, "edit_main_savePath_prefix", None)
        current_suffix = suffix if suffix is not None else (suffix_edit.text() if suffix_edit is not None else "")
        safe_suffix = self._sanitize_sim_save_suffix(current_suffix)

        config = getattr(self, "sim_app_config", None)
        if objective_id is None:
            objective_id = SimMainWindow._current_sim_objective_id(self)
        objective = SIM_OBJECTIVES[objective_id]
        camera = getattr(config, "camera", None)
        z_scan_config = getattr(config, "z_scan", None)
        if wavelength_nm is None:
            wavelength_nm = getattr(config, "selected_laser_nm", None)
        if capture_mode in {"sim9", "zfocus"} and illumination_na is None:
            if running_order_name is not None:
                illumination_na = illumination_na_from_running_order_name(running_order_name, objective_id)
            else:
                if mask_radius_mm is None:
                    mask_radius_mm = SimMainWindow._current_sim_mask_radius(self)
                if mask_radius_mm is not None:
                    illumination_na = illumination_na_from_radius(mask_radius_mm, objective_id)
        if exposure_us is None:
            exposure_us = getattr(camera, "exposure_us", None)
        if roi_width is None:
            roi_width = getattr(camera, "roi_width", None)
        if roi_height is None:
            roi_height = getattr(camera, "roi_height", None)

        try:
            wavelength_value = int(wavelength_nm)
        except (TypeError, ValueError):
            wavelength_value = 0
        wavelength_token = str(wavelength_value) if wavelength_value > 0 else "NA"

        try:
            illumination_na_value = float(illumination_na)
        except (TypeError, ValueError):
            illumination_na_value = 0.0
        illumination_na_token = (
            f"{illumination_na_value:.2f}"
            if math.isfinite(illumination_na_value) and illumination_na_value > 0
            else "NA"
        )

        if capture_mode == "single":
            z_scan_enabled = False
        elif z_scan_enabled is None:
            z_scan_enabled = bool(getattr(z_scan_config, "enabled", False))
        if z_scan_enabled and z_scan_step_nm is None:
            try:
                z_scan_step_nm = int(round(float(z_scan_config.step_um) * 1000.0))
            except (AttributeError, TypeError, ValueError, OverflowError):
                z_scan_step_nm = None

        try:
            exposure_value_us = int(exposure_us)
        except (TypeError, ValueError):
            exposure_value_us = 0
        exposure_token = f"{exposure_value_us / 1000:g}ms" if exposure_value_us > 0 else "NAms"

        try:
            width_value = int(roi_width)
            height_value = int(roi_height)
        except (TypeError, ValueError):
            width_value = height_value = 0
        if width_value > 0 and height_value > 0:
            roi_token = str(width_value) if width_value == height_value else f"{width_value}x{height_value}"
        else:
            roi_token = "NA"

        sequence_token = self._coerce_sim_save_next_number(number)
        filename_tokens = [str(sequence_token), wavelength_token]
        if capture_mode == "sim9":
            filename_tokens.extend(("2D-SIM", illumination_na_token))
        elif capture_mode == "widefield":
            filename_tokens.append("WF")
        elif capture_mode == "zfocus":
            # The autofocus TIFF and its CSV share a separate diagnostic stem.
            filename_tokens.extend((illumination_na_token, objective.filename_token))
        if z_scan_enabled:
            try:
                step_nm = int(round(float(z_scan_step_nm)))
            except (TypeError, ValueError, OverflowError):
                step_nm = 0
            step_token = f"({step_nm}nm)" if step_nm > 0 else "(NA)"
            filename_tokens.append(step_token if capture_mode == "zfocus" else f"zstack{step_token}")
        filename_tokens.extend((exposure_token, roi_token))
        filename_tokens.append("zfocus" if capture_mode == "zfocus" else objective.filename_token)
        if safe_suffix:
            filename_tokens.append(safe_suffix)
        return "_".join(filename_tokens) + ".tif"

    def _sim_z_scan_series_output_paths(self, save_spec, *, kind, app_config=None):
        """Build deterministic Z-stack/focus artifact paths from one reserved number."""
        if kind not in {"zstack", "zfocus"}:
            raise ValueError(f"Unsupported Z-Scan series kind: {kind!r}")
        config = app_config if app_config is not None else self.sim_app_config
        z_scan = config.z_scan
        z_scan_enabled = bool(save_spec.get("z_scan_enabled", getattr(z_scan, "enabled", False)))
        step_nm = save_spec.get("z_scan_step_nm")
        if z_scan_enabled and step_nm is None:
            step_nm = int(round(float(z_scan.step_um) * 1000.0))
        exposure_us = (
            int(z_scan.actual_exposure_us)
            if kind == "zfocus"
            else int(config.camera.exposure_us)
        )
        running_order_name = str(getattr(config, "selected_running_order", "") or "")
        radius = save_spec.get("mask_radius_mm")
        filename = self._sim_save_filename_for_number(
            save_spec.get("number", 1),
            suffix=save_spec.get("suffix", save_spec.get("prefix")),
            wavelength_nm=int(config.selected_laser_nm),
            running_order_name=running_order_name if radius is None else None,
            mask_radius_mm=radius,
            objective_id=save_spec.get("objective_id", config.reconstruction.objective_id),
            z_scan_enabled=z_scan_enabled,
            z_scan_step_nm=step_nm,
            exposure_us=exposure_us,
            roi_width=int(config.camera.roi_width),
            roi_height=int(config.camera.roi_height),
            capture_mode="zfocus" if kind == "zfocus" else "sim9",
        )
        folder = Path(self._normal_sim_save_folder(save_spec.get("folder")))
        tiff_path = folder / filename
        if kind == "zstack":
            return tiff_path, None
        csv_path = tiff_path.with_name(f"{tiff_path.stem}.sml.csv")
        return tiff_path, csv_path

    def _current_sim_raw_save_path(self):
        folder_edit = getattr(self.ui, "edit_main_savePath_folder", None)
        folder = self._normal_sim_save_folder(folder_edit.text() if folder_edit is not None else "")
        filename = self._sim_save_filename_for_number(getattr(self, "sim_save_next_number", 1))
        if Path(filename).name != filename:
            raise ValueError(f"Invalid SIM raw stack filename: {filename}")
        return Path(folder) / filename

    def _sim_raw_output_path_for_spec(self, save_spec, app_config):
        """Reserve the final SIM9 filename before any Z-enabled hardware work."""
        running_order_name = str(getattr(app_config, "selected_running_order", "") or "")
        radius = save_spec.get("mask_radius_mm")
        filename = self._sim_save_filename_for_number(
            save_spec.get("number", 1),
            suffix=save_spec.get("suffix", save_spec.get("prefix")),
            wavelength_nm=int(app_config.selected_laser_nm),
            running_order_name=running_order_name if radius is None else None,
            mask_radius_mm=radius,
            objective_id=save_spec.get("objective_id", app_config.reconstruction.objective_id),
            z_scan_enabled=bool(save_spec.get("z_scan_enabled", getattr(app_config.z_scan, "enabled", False))),
            z_scan_step_nm=save_spec.get("z_scan_step_nm"),
            exposure_us=int(app_config.camera.exposure_us),
            roi_width=int(app_config.camera.roi_width),
            roi_height=int(app_config.camera.roi_height),
        )
        return Path(self._normal_sim_save_folder(save_spec.get("folder"))) / filename

    def _set_sim_save_path_controls(
        self, folder=None, suffix=None, start_number=None, next_number=None, prefix=None,
    ):
        if suffix is None:
            suffix = prefix
        folder_edit = getattr(self.ui, "edit_main_savePath_folder", None)
        suffix_edit = getattr(self.ui, "edit_main_savePath_prefix", None)
        start_spin = getattr(self.ui, "spb_main_savePath_startNumber", None)
        start_value = self._coerce_sim_save_start_number(start_number if start_number is not None else 1)
        next_value = self._coerce_sim_save_next_number(next_number, default=start_value)
        if folder_edit is not None:
            folder_edit.blockSignals(True)
            folder_edit.setText(self._normal_sim_save_folder(folder))
            folder_edit.blockSignals(False)
        if suffix_edit is not None:
            suffix_edit.blockSignals(True)
            suffix_edit.setText(self._sanitize_sim_save_suffix(suffix))
            suffix_edit.blockSignals(False)
        if start_spin is not None:
            start_spin.blockSignals(True)
            start_spin.setValue(start_value)
            start_spin.blockSignals(False)
        self.sim_save_next_number = next_value
        self._refresh_sim_save_path_preview()

    def _apply_loaded_sim_save_path_settings(self, configure_settings):
        start_value = configure_settings.get("sim_save_start_number", 1)
        next_value = configure_settings.get("sim_save_next_number", start_value)
        self._set_sim_save_path_controls(
            folder=configure_settings.get("sim_save_folder", str(SIM_RAW_STACK_DEFAULT_FOLDER)),
            suffix=configure_settings.get(
                "sim_save_suffix",
                configure_settings.get("sim_save_prefix", SIM_RAW_STACK_DEFAULT_SUFFIX),
            ),
            start_number=start_value,
            next_number=next_value,
        )

    def _refresh_sim_save_path_preview(self, *_args):
        label = getattr(self.ui, "lbl_main_savePath_preview", None)
        if label is None or getattr(self, "_sim_save_preview_refreshing", False):
            return
        # Changing the two-line height may synchronously trigger another Resize.
        self._sim_save_preview_refreshing = True
        try:
            metrics = label.fontMetrics()
            height = 2 * max(metrics.height(), metrics.lineSpacing()) + 2 * label.margin()
            if label.minimumHeight() != height or label.maximumHeight() != height:
                label.setFixedHeight(height)
            filename = self._sim_save_filename_for_number(getattr(self, "sim_save_next_number", 1))
            text = _two_line_save_preview_text(
                f"Next: {filename}", label.font(),
                label.contentsRect().width() - 2 * label.margin(), label,
            )
            if label.text() != text:
                label.setText(text)
            try:
                label.setToolTip(str(self._current_sim_raw_save_path()))
            except Exception:
                label.setToolTip("")
        finally:
            self._sim_save_preview_refreshing = False

    def _normalize_main_save_path_suffix(self):
        edit = getattr(self.ui, "edit_main_savePath_prefix", None)
        if edit is None:
            return
        normalized = self._sanitize_sim_save_suffix(edit.text())
        if edit.text() != normalized:
            edit.setText(normalized)
        self._refresh_sim_save_path_preview()

    def _on_main_save_path_start_number_changed(self, value):
        if getattr(self, "_loading_configure_settings", False):
            return
        self.sim_save_next_number = self._coerce_sim_save_start_number(value)
        self._refresh_sim_save_path_preview()

    def _browse_main_save_path_folder(self):
        edit = getattr(self.ui, "edit_main_savePath_folder", None)
        current = edit.text().strip() if edit is not None else ""
        start_dir = current if current else str(SIM_RAW_STACK_DEFAULT_FOLDER)
        path = qw.QFileDialog.getExistingDirectory(self, "Select SIM9 Stack Save Folder", start_dir)
        if path and edit is not None:
            edit.setText(self._normal_sim_save_folder(path))
            self._refresh_sim_save_path_preview()

    def _reserve_next_sim_save_spec(self, z_scan_config=None, mask_radius_mm=None, objective_id=None):
        """Atomically consume one GUI save number for raw or Z-Scan artifacts."""
        folder_edit = getattr(self.ui, "edit_main_savePath_folder", None)
        suffix_edit = getattr(self.ui, "edit_main_savePath_prefix", None)
        number = self._coerce_sim_save_next_number(getattr(self, "sim_save_next_number", 1))
        if z_scan_config is None:
            z_scan_config = getattr(getattr(self, "sim_app_config", None), "z_scan", None)
        z_scan_enabled = bool(getattr(z_scan_config, "enabled", False))
        try:
            z_scan_step_nm = (
                int(round(float(z_scan_config.step_um) * 1000.0))
                if z_scan_enabled
                else None
            )
        except (AttributeError, TypeError, ValueError, OverflowError):
            z_scan_step_nm = None
        save_spec = {
            "folder": self._normal_sim_save_folder(folder_edit.text() if folder_edit is not None else ""),
            "suffix": self._sanitize_sim_save_suffix(suffix_edit.text() if suffix_edit is not None else ""),
            "number": number,
            "objective_id": (
                objective_id if objective_id is not None else SimMainWindow._current_sim_objective_id(self)
            ),
            "z_scan_enabled": z_scan_enabled,
            "z_scan_step_nm": z_scan_step_nm,
            "mask_radius_mm": (
                mask_radius_mm if mask_radius_mm is not None else SimMainWindow._current_sim_mask_radius(self)
            ),
        }
        self.sim_save_next_number = number + 1
        self._refresh_sim_save_path_preview()
        try:
            self.save_current_settings_to_default()
        except Exception as exc:
            print(f"SIM raw save numbering persistence failed: {exc}")
        return save_spec

    def _assign_sim_raw_save_spec_to_task(self, task_id, save_spec):
        task_id = str(task_id or "")
        if not task_id:
            return
        pending_specs = getattr(self, "_sim_raw_pending_save_specs", None)
        if pending_specs is None:
            pending_specs = {}
            self._sim_raw_pending_save_specs = pending_specs
        pending_specs[task_id] = dict(save_spec)

    def _reserve_sim_raw_save_path_for_task(self, task_id, z_scan_config=None):
        task_id = str(task_id or "")
        if not task_id:
            return None
        save_spec = self._reserve_next_sim_save_spec(z_scan_config=z_scan_config)
        self._assign_sim_raw_save_spec_to_task(task_id, save_spec)
        return save_spec

    def _clear_sim_raw_pending_save_path(self, task_id):
        try:
            pending_specs = getattr(self, "_sim_raw_pending_save_specs", None)
        except RuntimeError:
            return
        if hasattr(pending_specs, "pop"):
            pending_specs.pop(str(task_id or ""), None)
