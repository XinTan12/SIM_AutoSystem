"""SIM 主界面：Save Path 页：保存文件夹、后缀、编号和文件名预览。

由 ``sim_control.main_window.window.SimMainWindow`` 组合；两套系统（微流控、FLM）共用。
"""

from __future__ import annotations

import os
import threading
from time import monotonic as _monotonic
from dataclasses import dataclass, field
from PyQt5.QtCore import QRegExp, pyqtSlot
from PyQt5.QtGui import QRegExpValidator
import PyQt5.QtWidgets as qw
import math
from pathlib import Path
from sim_control.illumination_na import (
    illumination_na_from_radius,
    illumination_na_from_running_order_name,
)
from sim_control.models import DEFAULT_SIM_OBJECTIVE_ID, SIM_OBJECTIVES, SaveSettings
from sim_control.pipeline import _safe_filename_token
from sim_control.save_numbering import ScanResult, next_number_after_scan, scan_folder_max_number
from sim_control.main_window.helpers import (
    PROJECT_ROOT,
    SIM_RAW_STACK_DEFAULT_FOLDER,
    SIM_RAW_STACK_DEFAULT_SUFFIX,
    _two_line_save_preview_text,
)


# 方法体里用 ``SimMainWindow.xxx(self, ...)`` 显式调用同一窗口的方法（搬家前写作
# ``MainWindow.xxx(self, ...)``）。类在 window.py 里定义好以后回填这个名字。
SimMainWindow = None

# 保存文件夹核对状态。
SAVE_CHECK_CHECKING = "checking"
SAVE_CHECK_OK = "ok"
SAVE_CHECK_UNREADABLE = "unreadable"

# 在途扫描的年龄上限（秒）。扫描线程卡在失效的网络盘上时，系统调用可能很久才返回；超过这个时间，
# 门槛就不再复用这次在途扫描，允许再发一次新请求（新请求号会作废旧的）。取 30 秒：慢盘或刚插回的
# 硬盘做一次目录列举通常远小于这个时间，而操作者重新触发采集时不会被一次卡死的旧调用拖到一分钟以上。
SAVE_SCAN_INFLIGHT_MAX_AGE_S = 30.0


def _save_folder_key(folder) -> str:
    """文件夹在“本次已预留最大号”表里的键：绝对路径并统一大小写（Windows 不分大小写）。"""
    return os.path.normcase(os.path.abspath(os.fspath(folder)))


@dataclass
class SaveLocationState:
    """保存位置状态：存图编号按它来预留，不再从控件读。

    - ``folder``：当前保存文件夹（已规范成绝对路径的文字）；只在启动、Load、浏览选定时改变。
    - ``generation``：编号代次；手动改起始号、启动和 Load 都加一，扫描结果只有代次对得上才改“下一个号”。
    - ``scan_generation``：最近一次“正式”扫描（启动、Load、换文件夹）用的编号代次；手动改起始号只加
      ``generation``、不动它。门槛的重扫（读不了时的 ``gate_retry``、核对中超龄的 ``gate_stale_retry``）换新请求号，
      但沿用它：这样手动改过号之后，重扫的结果只更新核对状态，不会因为文件夹里有更大的号把手选的号改掉。
    - ``check`` / ``reason``：核对状态（核对中、已核对、读不了）和读不了的原因。
    - ``current_request``：当前请求号；0 表示没有，扫描结果的请求号不是它就整个丢弃。
    - ``inflight``：还没回来的那次扫描的 ``(请求号, 文件夹, 这次扫描用的编号代次, 开始时刻)``（开始时刻是
      ``time.monotonic()``）；线程 ``start()`` 成功后才记，结果被认领或关窗作废后清空。
      门槛的重扫只在没有同文件夹、同扫描代次（与 ``scan_generation`` 比，重扫带的就是它）、且没超过
      ``SAVE_SCAN_INFLIGHT_MAX_AGE_S`` 的在途扫描时才发新请求，免得新请求号把上一次作废；超龄的在途扫描
      （卡在失效的网络盘上）不再被复用。核对中的首次扫描超龄时，门槛也会再发一次（只看请求号、文件夹和年龄，
      不看代次）。
    - ``reserved_max``：每个文件夹（按 ``_save_folder_key``）本次运行预留过的最大号。SIM9 原图交给写图
      线程后文件可能还没写出来，扫描看不到，靠它补上。
    """

    folder: str = ""
    generation: int = 0
    scan_generation: int = 0
    check: str = SAVE_CHECK_CHECKING
    reason: str = ""
    current_request: int = 0
    request_counter: int = 0
    inflight: tuple | None = None
    reserved_max: dict[str, int] = field(default_factory=dict)
    pending_numbers: dict[tuple[str, int], object] = field(default_factory=dict)
    late_published_numbers: set[tuple[str, int]] = field(default_factory=set)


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
        state = getattr(self, "_sim_save_state", None)
        if state is not None:
            state.folder = self._normal_sim_save_folder(folder)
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

    # ---- 存图设置与保存位置状态 ----
    def _current_sim_save_settings(self) -> SaveSettings:
        """配置快照用：当前保存文件夹、后缀、起始号和下一个号（文件夹的写法与旧 ``sim_save_folder`` 相同）。"""
        state = getattr(self, "_sim_save_state", None)
        folder_edit = getattr(self.ui, "edit_main_savePath_folder", None)
        suffix_edit = getattr(self.ui, "edit_main_savePath_prefix", None)
        start_spin = getattr(self.ui, "spb_main_savePath_startNumber", None)
        folder = state.folder if state is not None and state.folder else (
            folder_edit.text().strip() if folder_edit is not None else ""
        )
        start_number = self._coerce_sim_save_start_number(start_spin.value() if start_spin is not None else 1)
        return SaveSettings(
            folder=self._normal_sim_save_folder(folder),
            suffix=self._sanitize_sim_save_suffix(suffix_edit.text() if suffix_edit is not None else ""),
            start_number=start_number,
            next_number=self._coerce_sim_save_next_number(
                getattr(self, "sim_save_next_number", start_number), default=start_number,
            ),
        )

    def _apply_sim_save_settings(self, save: SaveSettings, *, reason: str) -> None:
        """启动和 Load 用：把存图设置填进控件和保存位置状态，编号代次加一，发起一次文件夹扫描。"""
        SimMainWindow._set_sim_save_path_controls(
            self, folder=save.folder, suffix=save.suffix,
            start_number=save.start_number, next_number=save.next_number,
        )
        state = getattr(self, "_sim_save_state", None)
        if state is None:
            return
        state.generation += 1
        SimMainWindow._start_sim_save_folder_scan(self, reason=reason)

    def _sim_save_location_token(self):
        """保存位置的凭据 ``(文件夹, 编号代次)``；没有保存位置状态（测试里的假对象）时为 None。"""
        state = getattr(self, "_sim_save_state", None)
        return None if state is None else (state.folder, state.generation)

    def _start_sim_save_folder_scan(self, *, reason: str) -> int:
        """给当前保存文件夹发起一次后台扫描，核对状态置为“核对中”，返回请求号（没有状态时返回 0）。"""
        return SimMainWindow._begin_sim_save_scan(self, mark_checking=True, reason=reason)

    def _begin_sim_save_scan(self, *, mark_checking: bool, reason: str, generation: int | None = None) -> int:
        """发起一次后台扫描，返回请求号（没有状态时返回 0）。

        ``generation`` 不给：这是一次“正式”扫描（启动、Load、换文件夹），用当前编号代次，并记为 ``scan_generation``。
        给了：这是门槛的重扫，换新请求号但沿用被重扫那次的编号代次（``scan_generation``），不动 ``scan_generation``；
        手动改过起始号后，结果的代次与当前 ``generation`` 对不上，只更新核对状态、不改号。
        """
        state = getattr(self, "_sim_save_state", None)
        if state is None:
            return 0
        state.request_counter += 1
        request_id = state.request_counter
        state.current_request = request_id
        if mark_checking:
            state.check = SAVE_CHECK_CHECKING
            state.reason = ""
        folder = state.folder
        if generation is None:
            generation = state.generation
            state.scan_generation = generation
        signal = self.signal_sim_save_scan_finished

        def worker() -> None:
            try:
                result = scan_folder_max_number(folder)
            except Exception as exc:  # 扫描函数本不该抛；万一抛了按读不了处理，不能让核对卡在“核对中”。
                result = ScanResult("unreadable", None, f"扫描保存文件夹 {folder} 时出错：{exc}")
            try:
                signal.emit((request_id, folder, generation, result))
            except RuntimeError:
                pass  # 窗口已销毁，没有接收者了。

        try:
            threading.Thread(target=worker, name=f"sim-save-scan-{request_id}", daemon=True).start()
        except Exception as exc:
            # 线程没起来：不留在途记录，核对状态按“读不了”处理（门槛每次被拒绝都会重扫），不能卡在“核对中”。
            state.inflight = None
            state.check = SAVE_CHECK_UNREADABLE
            state.reason = f"无法启动保存文件夹扫描线程：{exc}"
            print(f"SIM save folder scan could not start: {exc}")
            return request_id
        # start() 成功之后才记在途：本函数在界面线程里跑，扫描结果经排队信号回到界面线程才被认领，
        # 所以这里先 start()、后记录不会和结果的认领（清 inflight）发生竞态。
        state.inflight = (request_id, state.folder, generation, _monotonic())
        return request_id

    def _cancel_sim_save_folder_scans(self) -> None:
        """开始关窗时调用：还没回来的扫描结果都作废。"""
        state = getattr(self, "_sim_save_state", None)
        if state is not None:
            state.current_request = 0
            state.inflight = None

    @pyqtSlot(object)
    def _on_sim_save_scan_finished(self, payload) -> None:
        """界面线程收扫描结果：请求号不是当前的整个丢弃；对得上就收核对状态，代次也对得上才往后调“下一个号”。"""
        state = getattr(self, "_sim_save_state", None)
        if state is None:
            return
        request_id, folder, generation, result = payload
        if request_id != state.current_request:
            return
        state.inflight = None
        state.check = SAVE_CHECK_OK if result.status == "ok" else SAVE_CHECK_UNREADABLE
        state.reason = "" if result.status == "ok" else str(result.reason)
        if result.status != "ok" or generation != state.generation or folder != state.folder:
            return
        current = self._coerce_sim_save_next_number(getattr(self, "sim_save_next_number", 1))
        new_number = next_number_after_scan(
            current, result.max_number, state.reserved_max.get(_save_folder_key(folder)),
        )
        if new_number > current:
            self.sim_save_next_number = new_number
            self._refresh_sim_save_path_preview()
            try:
                SimMainWindow._submit_sim_config_snapshot(self)
            except Exception as exc:
                print(f"SIM save numbering persistence failed: {exc}")

    def _sim_save_scan_inflight_for_current_location(self) -> bool:
        """有没有一次还没回来、且文件夹和扫描代次（``scan_generation``）都与当前一致的扫描（它的请求号也还是当前的，也没超过年龄上限）。

        门槛的重扫带的是 ``scan_generation``，所以这里与它比而不是与 ``generation`` 比；手动改起始号之后
        ``generation`` 变了，在途的重扫仍然算同一次，不会因为每次触发都重发而被作废。
        """
        state = getattr(self, "_sim_save_state", None)
        inflight = None if state is None else state.inflight
        return (
            inflight is not None
            and inflight[0] == state.current_request
            and inflight[1] == state.folder
            and inflight[2] == state.scan_generation
            and _monotonic() - inflight[3] <= SAVE_SCAN_INFLIGHT_MAX_AGE_S
        )

    def _sim_save_scan_inflight_is_stale(self) -> bool:
        """“核对中”时的在途扫描是不是已经卡死：请求号是当前的、文件夹相同、并且超过年龄上限。

        这里故意不看编号代次：手动改起始号只让代次加一、请求号不变，在途那次扫描不再改号，但核对状态照收，
        不需要另发扫描；代次不同不能当作重扫的理由。
        """
        state = getattr(self, "_sim_save_state", None)
        inflight = None if state is None else state.inflight
        return (
            inflight is not None
            and inflight[0] == state.current_request
            and inflight[1] == state.folder
            and _monotonic() - inflight[3] > SAVE_SCAN_INFLIGHT_MAX_AGE_S
        )

    def _sim_save_folder_gate(self, *, manual: bool, what: str) -> bool:
        """会存图的采集入口在动硬件和界面状态之前调用：保存文件夹核对中或读不了时返回 False。

        已按规则提示：打印一行；手动操作另在状态标签上写原因。读不了时顺带重新扫描一次，插回硬盘或
        改好权限之后再触发就能通过；同一文件夹、同一扫描代次已有扫描在途时直接复用它，不发新请求
        （新请求号会把在途的作废，连续触发时门槛可能一直不开）。核对中时，在途扫描若已超过年龄上限
        （首次扫描卡在失效的网络盘上），也再发一次新请求（状态仍是“核对中”，提示不变）。两种重扫都沿用
        ``scan_generation``：手动改过起始号之后，重扫只更新核对状态，不把手选的号改掉。关窗开始后一律返回 False
        （不提示）。没有保存位置状态的假对象（测试）直接放行。
        """
        state = getattr(self, "_sim_save_state", None)
        if state is None:
            return True
        if getattr(self, "_sim_stage_position_closing", False):
            return False
        if state.check == SAVE_CHECK_OK:
            return True
        if state.check == SAVE_CHECK_UNREADABLE:
            message = f"保存文件夹读不了：{state.reason}。请检查后重新选择文件夹或换一个。"
            if not SimMainWindow._sim_save_scan_inflight_for_current_location(self):
                SimMainWindow._begin_sim_save_scan(
                    self, mark_checking=False, reason="gate_retry", generation=state.scan_generation,
                )
        else:
            message = "正在核对保存文件夹里的已有编号，请稍后再试。"
            if SimMainWindow._sim_save_scan_inflight_is_stale(self):
                SimMainWindow._begin_sim_save_scan(
                    self, mark_checking=True, reason="gate_stale_retry", generation=state.scan_generation,
                )
        print(f"{what}：{message}")
        if manual:
            SimMainWindow._report_sim_status(self, message)
        return False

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
        # 手动改起始号是有意的重新编号：编号代次加一，还没回来的扫描不再改号（核对状态照收）。
        state = getattr(self, "_sim_save_state", None)
        if state is not None:
            state.generation += 1
        self._refresh_sim_save_path_preview()

    def _browse_main_save_path_folder(self):
        if getattr(self, "_sim_stage_position_closing", False):
            return  # 关窗开始后与其他入口一样：不弹对话框，也不发起新扫描。
        edit = getattr(self.ui, "edit_main_savePath_folder", None)
        current = edit.text().strip() if edit is not None else ""
        start_dir = current if current else str(SIM_RAW_STACK_DEFAULT_FOLDER)
        path = qw.QFileDialog.getExistingDirectory(self, "Select SIM9 Stack Save Folder", start_dir)
        if path and edit is not None:
            edit.setText(self._normal_sim_save_folder(path))
            state = getattr(self, "_sim_save_state", None)
            if state is not None:
                state.folder = self._normal_sim_save_folder(path)
                SimMainWindow._start_sim_save_folder_scan(self, reason="browse")
            self._refresh_sim_save_path_preview()

    def _reserve_next_sim_save_spec(
        self, z_scan_config=None, mask_radius_mm=None, objective_id=None, *, expected_location=None,
        commit_on_publish=False,
    ):
        """Reserve a filename number; provisional SIM9 numbers are not yet consumed.

        文件夹取保存位置状态里记的，不再从控件读。``expected_location`` 是检查通过时拿到的
        ``_sim_save_location_token``：给了而保存位置（文件夹或编号代次）已经变了，就抛 ``RuntimeError``
        （调用方按启动失败处理，这时还没启动采集）。预留的号记进“本次已预留的最大号”，并提交配置快照。
        """
        state = getattr(self, "_sim_save_state", None)
        if expected_location is not None and SimMainWindow._sim_save_location_token(self) != expected_location:
            raise RuntimeError("保存文件夹或编号在检查之后变了，请重新开始采集。")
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
            "folder": self._normal_sim_save_folder(
                state.folder if state is not None and state.folder
                else (folder_edit.text() if folder_edit is not None else "")
            ),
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
        if state is not None:
            key = _save_folder_key(save_spec["folder"])
            while (key, number) in state.pending_numbers or (key, number) in state.late_published_numbers:
                number += 1
            save_spec["number"] = number
            if commit_on_publish:
                token = object()
                state.pending_numbers[key, number] = token
                save_spec["_reservation"] = (state, state.generation, key, number, token)
                return save_spec
            state.reserved_max[key] = max(state.reserved_max.get(key, 0), number)
        SimMainWindow._advance_sim_save_number(self, number)
        return save_spec

    def _advance_sim_save_number(self, number):
        current = self._coerce_sim_save_next_number(getattr(self, "sim_save_next_number", 1))
        if number < current:
            return
        self.sim_save_next_number = number + 1
        self._refresh_sim_save_path_preview()
        try:
            SimMainWindow._submit_sim_config_snapshot(self)
        except Exception as exc:
            print(f"SIM raw save numbering persistence failed: {exc}")

    def _settle_sim_save_reservation(self, save_spec, *, published=False):
        reservation = (save_spec or {}).get("_reservation")
        if reservation is None:
            return
        state, generation, key, number, token = reservation
        if state.pending_numbers.get((key, number)) is not token:
            return
        del state.pending_numbers[key, number]
        if not published:
            return
        state.reserved_max[key] = max(state.reserved_max.get(key, 0), number)
        if state.generation == generation and _save_folder_key(state.folder) == key:
            SimMainWindow._advance_sim_save_number(self, number)
        else:
            # The destination may already have been scanned before this write landed.
            # Keep the current UI cursor, but do not reuse this published prefix.
            state.late_published_numbers.add((key, number))

    def _assign_sim_raw_save_spec_to_task(self, task_id, save_spec):
        task_id = str(task_id or "")
        if not task_id:
            return
        pending_specs = getattr(self, "_sim_raw_pending_save_specs", None)
        if pending_specs is None:
            pending_specs = {}
            self._sim_raw_pending_save_specs = pending_specs
        pending_specs[task_id] = dict(save_spec)

    def _clear_sim_raw_pending_save_path(self, task_id, *, published=False):
        try:
            pending_specs = getattr(self, "_sim_raw_pending_save_specs", None)
        except RuntimeError:
            return
        if hasattr(pending_specs, "pop"):
            spec = pending_specs.pop(str(task_id or ""), None)
            SimMainWindow._settle_sim_save_reservation(self, spec, published=published)
