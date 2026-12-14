"""SIM 主界面：Save/Load 两个按钮，以及 Load 的全过程（第二步 C5，方案第 6 项“Save”和“Load”）。

由 ``sim_control.main_window.window.SimMainWindow`` 组合；两套系统（微流控、FLM）共用。

作用：
    - **Save**（SIM Summary 和微流控隐藏区的两个按钮都接到 ``btn_saveConfigureSettings_function``）：
      先把控件状态写回配置，再生成快照。选定的是本系统自己的配置：不另写文件，提交快照后按写盘结局提示；
      选定的是别的文件：先看它是不是另一套系统的配置（按路径：入口工厂传进来的另一套系统本机配置路径；
      按内容：文件里已有的 ``system``）、再持有它的互斥量，写的是快照副本，运行中配置的 ``config_path`` 不变。
    - **Load**（两个 Load 按钮都接到 ``btn_loadConfigureSettings_function``）：读文件、识别格式和身份、在内存里
      解析并校验候选设置（任一项不通过整份拒绝）→ 互锁 → 先关找样品激光 → 暂停写盘线程并回填界面
      （SIM 部分 → 保存路径 → 系统参数）→ 锁住相机/Z-Scan/手动输入三组控件、发硬件命令（有 SIM 候选时）→
      结果回来后按“已确认的线位”校正配置的 DAQ 段并刷新 DAQ 控件 → 必要时补一次 controller 同步 →
      两件事（结果已校正、命令线程引用已清空）都完成后放开控件，提交最终快照一次、恢复写盘线程、等写盘
      结局 → 把硬件结果和写盘结局合成一个提示。
    - **同一时间只进行一个 Load 或 Save**：从开始到给出结果提示为止（``_settings_op``），再点都拒绝。
    - ``_settle_load_for_close``：关窗在生成最终快照之前调用，把进行中的 Load 收掉（不发命令、不弹窗、
      不恢复写盘线程）。

协作关系：
    上游：两个入口窗口的 Save/Load 按钮；关窗流程（``window.py``，C4）调 ``_settle_load_for_close``。
    下游：``sim_control.legacy_settings``（读文件、识别、候选、合并）、``sim_control.config_lock``（Save 导出时持有
          目标文件的互斥量）、``window.py`` 的写盘入口（``_submit_sim_config_snapshot``、``_watch_config_write``、
          ``_config_writer``）、``runtime.py`` 的硬件命令派发、``daq.py`` 的 DAQ 同步状态和补同步、
          ``acquisition.py`` 的 ``_restore_capture_controls``、``save_path.py`` 的 ``_apply_sim_save_settings``。

维护要点：
    - 系统名字不出现在这里：身份未知的老参数文件是否接受，由钩子 ``_accepts_unidentified_legacy_settings`` 决定。
    - 硬件命令的结果走 ``_load_on_hw_success`` / ``_load_on_hw_error``；“恰好一次回调 + 一次线程结束处理”由
      ``runtime.py`` 的派发保证。结果回调里先校正、不放开控件；放开要等线程引用清空，由 ``runtime.py`` 的线程
      结束处理末尾调 ``_advance_pending_daq_resync`` 推动。
    - Load 收尾时 controller 的线位等于已确认的线位（或没有 controller）就清掉“controller 未同步”，收尾刷新 DAQ 控件
      成功就清掉“DAQ 控件未同步”，不再要用户去点 Refresh（旧状态的残留）。
    - 提示里每条问题自带句号；有问题时开头是“已加载，但有问题：”，没有问题才是“已加载。”。
    - 已确认的线位只看这次命令里 ``apply_daq_config`` 有没有执行成功（``_LoadHardwareRecord``），不看线程有没有
      启动、也不单看 controller 的线位等于候选。
    - 对话框只经 ``_choose_settings_file`` 和 ``_show_settings_message`` 两个方法，测试替换它们。
"""

from __future__ import annotations

import copy
import json
import logging
import os
from dataclasses import dataclass, field
from pathlib import Path

import PyQt5.QtWidgets as qw

from sim_control.config_lock import ConfigLockError, acquire_config_lock
from sim_control.config_store import ConfigTargetLinkError, read_pinned_bytes, save_app_config
from sim_control.legacy_settings import (
    LegacyCameraValues,
    SettingsCandidate,
    SettingsFileError,
    load_settings_candidate,
    merge_sim_candidate,
)
from sim_control.main_window.helpers import SIM_BIT_DEPTH_DEFAULT, sim_bit_depth_to_label
from sim_control.models import DaqLineConfig, SaveSettings, supported_lasers_for
from sim_control.sim_camera_presets import (
    coerce_sim_camera_size,
    label_for_sim_camera_size,
    normalize_sim_camera_roi,
    sim_exposure_us_to_ms,
)


logger = logging.getLogger(__name__)

# 方法体里用 ``SimMainWindow.xxx(self, ...)`` 显式调用同一窗口的方法（搬家前写作
# ``MainWindow.xxx(self, ...)``）。类在 window.py 里定义好以后回填这个名字。
SimMainWindow = None

SETTINGS_BUSY_MESSAGE = "上一次加载或保存还没有完成，请稍后再试。"
LOAD_TITLE = "Load"
SAVE_TITLE = "Save"


@dataclass
class _LoadHardwareRecord:
    """这次 Load 的硬件命令执行到哪一步：worker 线程写，界面线程在命令完成之后读。

    每个字段都只在 worker 线程里被写一次，界面线程在完成信号之后才读，所以不需要锁；结果处理本身抛异常
    也不影响这里已经记下的内容。
    """

    controller: object | None = None   # 派发时的 controller 对象
    started: bool = False              # worker 已经开始执行这次命令
    z_scan_error: str = ""             # 给 controller 赋 Z-Scan 配置出错
    daq_applied: bool = False          # ``apply_daq_config`` 执行成功
    daq_error: str = ""
    ro_error: str = ""                 # 选 RO 出错（不影响线位）


@dataclass
class _LoadSession:
    """一次进行中的 Load：从暂停写盘线程（或没有 SIM 候选时从开始）到给出结果提示为止。"""

    candidate: SettingsCandidate
    parsed_system: dict | None
    has_sim: bool
    base_daq: DaqLineConfig                   # Load 之前的 DAQ 段（拷贝）
    candidate_daq: DaqLineConfig | None = None  # 候选的 DAQ 段（拷贝；没有 SIM 候选时为 None）
    writer_paused: bool = False               # 由这次 Load 暂停了写盘线程
    locked_controls: bool = False             # 由这次 Load 锁住了三组控件
    waiting: bool = False                     # 处于“等硬件结果”状态
    record: _LoadHardwareRecord = field(default_factory=_LoadHardwareRecord)
    cmd_thread: object | None = None          # 这次 Load 的命令线程引用；清空前不放开控件
    result_done: bool = False                 # 硬件结果（成功或出错）已处理
    corrected: bool = False                   # 配置的 DAQ 段已按已确认的线位校正
    finished: bool = False                    # 收尾函数已经执行（只执行一次）
    confirmed_daq: DaqLineConfig | None = None
    no_controller: bool = False               # 派发时没有 controller：没有要同步的硬件
    unsynced_cleared: bool = False            # 这次 Load 清掉了“DAQ 控件未同步”或“controller 未同步”
    problems: list = field(default_factory=list)   # 提示里要说明的问题（中文，一条一句）
    ro_name: str = ""


def _closing(window) -> bool:
    return bool(getattr(window, "_sim_stage_position_closing", False))


def _as_sentence(text: str) -> str:
    """提示里的一条问题：末尾没有句末标点就补“。”，拼在一起才分得清每一条。"""
    text = str(text).rstrip()
    return text if text.endswith(("。", "！", "？", ".", "!", "?")) else text + "。"


def _normalized_path(path) -> str:
    return os.path.normcase(os.path.realpath(os.fspath(path)))


class SettingsMixin:
    """Save/Load 两个按钮和 Load 的全过程；``SimMainWindow`` 把各个混入类组合成完整的主界面。"""

    # 进行中的 Load/Save（"load" / "save" / None）和进行中的 Load 记录；构造函数不设，类属性给默认值。
    _settings_op = None
    _load_session = None
    _save_pending = False

    # ------------------------------------------------------------------
    # 对话框（只经这两个方法创建，测试里换成记录用的替身）
    # ------------------------------------------------------------------
    def _choose_settings_file(self, *, save: bool) -> str:
        """弹选文件对话框；返回选定的路径，取消返回空字符串。"""
        if save:
            path, _ = qw.QFileDialog.getSaveFileName(self, "保存参数", "", "JSON Files (*.json)")
        else:
            path, _ = qw.QFileDialog.getOpenFileName(self, "加载参数", "", "JSON Files (*.json)")
        return str(path or "")

    def _show_settings_message(self, level: str, title: str, text: str) -> None:
        """弹提示框；``level`` 是 ``information`` / ``warning`` / ``critical``。"""
        getattr(qw.QMessageBox, level)(self, title, text)

    def _accepts_unidentified_legacy_settings(self) -> bool:
        """身份未知的老参数文件（没有 ``sim_control`` 段）本系统是否接受。

        拆分前两套系统共用一份参数文件，没有 SIM 配置副本的老文件只可能出自微流控：有微流控自己参数键的
        系统接受，没有的（FLM）拒绝。这样 ``sim_control`` 里不出现系统名字。
        """
        return bool(self._system_param_keys())

    def _settings_busy(self) -> bool:
        """已有 Load 或 Save 在进行：提示并返回 True。"""
        if getattr(self, "_settings_op", None) is None:
            return False
        SimMainWindow._show_settings_message(self, "information", LOAD_TITLE, SETTINGS_BUSY_MESSAGE)
        return True

    def _end_settings_op(self, session=None) -> None:
        """给出结果提示之后调用：这次 Load/Save 结束，再点按钮不再被拒绝。"""
        if session is None or getattr(self, "_load_session", None) is session:
            self._load_session = None
        self._settings_op = None
        self._save_pending = False

    # ------------------------------------------------------------------
    # Save
    # ------------------------------------------------------------------
    def btn_saveConfigureSettings_function(self):
        """SIM Summary 的 Save（微流控隐藏区的旧 Save 按钮也接到这里）。

        导出当前设置到选定文件；选定的是本系统自己的配置时，改为提交一份快照（方案第二步第 6 项“Save”）。
        """
        if _closing(self):
            return
        if SimMainWindow._settings_busy(self):
            return
        path = SimMainWindow._choose_settings_file(self, save=True)
        if not path:
            return
        self._settings_op = "save"
        try:
            SimMainWindow._save_settings_to(self, path)
        except Exception as exc:
            logger.exception("Save 出错")
            self._save_pending = False
            SimMainWindow._show_settings_message(self, "critical", SAVE_TITLE, f"保存失败：{exc}")
        finally:
            if not getattr(self, "_save_pending", False):
                self._settings_op = None

    def _save_settings_to(self, path: str) -> None:
        """Save 的主体。选中本系统配置时置 ``_save_pending`` 等写盘结局，其余路径在这里同步结束。"""
        # 先把控件状态写回配置（相机、Recon、Z-Scan；DAQ 段一律取配置，不从下拉框回读）。
        self.sync_sim_camera_config_from_ui(save_to_disk=False)
        self._persist_main_recon_config_from_ui()
        self._persist_main_zscan_config_from_ui()
        own_path = getattr(self, "_config_write_path", None)
        if own_path is not None and _normalized_path(path) == _normalized_path(own_path):
            version = SimMainWindow._submit_sim_config_snapshot(self)
            if version is None:
                SimMainWindow._show_settings_message(
                    self, "warning", SAVE_TITLE, "配置写盘线程已停止，没有写入。",
                )
                return
            self._save_pending = True

            def done(outcome: str, detail: str) -> None:
                # 与 Load 一样：提示之后这次 Save 才算结束（提示弹出期间再点 Save/Load 仍被拒绝）。
                try:
                    if _closing(self):
                        return
                    if outcome == "failed":
                        SimMainWindow._show_settings_message(
                            self, "warning", SAVE_TITLE,
                            f"写盘失败：{detail}。设置已在界面上生效，关窗时会再写一次，也可以再点一次 Save。",
                        )
                        return
                    suffix = "（连同之后的改动）" if outcome == "merged" else ""
                    SimMainWindow._show_settings_message(self, "information", SAVE_TITLE, f"已写入{suffix}：{path}")
                finally:
                    self._save_pending = False
                    self._settings_op = None

            try:
                SimMainWindow._watch_config_write(self, version, done)
            except Exception as exc:
                # 快照已经交给写盘线程，只是登记等结局出错：不是“保存失败”，文件多半会写成，只是这里无从确认。
                logger.exception("Save 登记写盘结局出错")
                # 与 Load 和 done() 一致：提示弹完才算这次 Save 结束，提示期间再点 Save/Load 仍被拒绝。
                # 弹窗本身出错时异常交给 ``btn_saveConfigureSettings_function`` 的兜底（它先清 ``_save_pending``，
                # 弹完“保存失败”后由它的 ``finally`` 清 ``_settings_op``）。
                SimMainWindow._show_settings_message(
                    self, "warning", SAVE_TITLE,
                    f"配置已交给写盘线程，但无法确认是否写成（{exc}）；关窗时会再写一次，也可以再点一次 Save。",
                )
                self._save_pending = False
                self._settings_op = None
            return
        own_system = str(getattr(self.sim_app_config, "system", "") or "")
        # 先按路径拒绝：目标就是另一套系统的本机配置（文件还不存在、损坏或带 BOM 时内容判断看不出来）。
        chosen = _normalized_path(path)
        foreign_paths = dict(getattr(self, "_foreign_config_paths", None) or {})
        for foreign_system, foreign_path in foreign_paths.items():
            if chosen == _normalized_path(foreign_path):
                SimMainWindow._show_settings_message(
                    self, "warning", SAVE_TITLE,
                    f"{path} 是另一套系统（{foreign_system}）的本机配置，不能覆盖。请换一个文件名。",
                )
                return
        # 快照是深拷贝：``save_app_config`` 会改传进去那个对象的 config_path，运行中配置的路径不变。
        snapshot = SimMainWindow._build_sim_config_snapshot(self)
        other_system: str | None = None
        other_by_path = False
        try:
            with acquire_config_lock(path) as lock:
                # 按文件里已有的 system 判断身份要在拿到互斥量之后读：拿锁之前读，另一个程序可能在
                # 读和写之间写入再放锁，这次导出就会基于过时的身份覆盖它。
                # 锁里读身份和写入都用拿锁时固定下来的 realpath（``lock.path``）：用户选的路径若是链接，
                # 不再各自解析一次（链接可能在两次解析之间改指别处，锁和读写就落在不同文件上）。
                # 按锁记下的路径再查一次是不是另一套系统的本机配置：链接可能在上面那次按路径检查之后、
                # 拿锁之前改指过去（那份文件还不存在时，下面按内容看不出身份）。
                locked = os.path.normcase(os.fspath(lock.path))
                other_system = next(
                    (name for name, foreign_path in foreign_paths.items() if locked == _normalized_path(foreign_path)),
                    None,
                )
                other_by_path = other_system is not None
                if other_system is None:
                    existing = SimMainWindow._existing_config_system(lock.path)
                    if existing is not None and existing != own_system:
                        # 只记结果、出了锁再弹窗：真机上弹窗是模态的，用户不点掉就一直占着锁。
                        other_system = existing
                    else:
                        save_app_config(snapshot, lock.path)
        except ConfigLockError as exc:
            SimMainWindow._show_settings_message(self, "warning", SAVE_TITLE, exc.message)
            return
        if other_system is not None:
            # 按路径命中的（锁外、锁内）写“本机配置”，按文件内容判断的写“配置”。
            what = "本机配置" if other_by_path else "配置"
            SimMainWindow._show_settings_message(
                self, "warning", SAVE_TITLE,
                f"{path} 是另一套系统（{other_system}）的{what}，不能覆盖。请换一个文件名。",
            )
            return
        SimMainWindow._show_settings_message(self, "information", SAVE_TITLE, f"已导出到：{path}")

    @staticmethod
    def _existing_config_system(path) -> str | None:
        """目标文件已存在、能读成顶层带 ``system`` 字符串的 JSON 时返回这个 system，否则返回 None。

        只在 Save 导出的锁里、以 ``lock.path``（拿锁时固定下来的路径）调用：用 ``read_pinned_bytes`` 读，不跟随
        末级符号链接。现在是链接、或在检查之后打开之前被换成了别的文件（``ConfigTargetLinkError``）时不返回
        None，把错误交给 Save 按钮的兜底报“保存失败”：身份没核对成就不能写，写入前的链接检查对换进来的
        普通文件放行，那份文件（可能是另一套系统的配置）会被覆盖。其余读不了（不存在、权限、损坏）照旧返回 None。
        """
        try:
            raw = json.loads(read_pinned_bytes(path).decode("utf-8-sig"))
        except ConfigTargetLinkError:
            raise
        except (OSError, ValueError):
            return None
        system = raw.get("system") if isinstance(raw, dict) else None
        return system.strip() if isinstance(system, str) else None

    # ------------------------------------------------------------------
    # Load：第 1–5 步（读文件、校验、互锁、关光、暂停写盘并回填）
    # ------------------------------------------------------------------
    def btn_loadConfigureSettings_function(self):
        """SIM Summary 的 Load（微流控隐藏区的旧 Load 按钮也接到这里），方案第二步第 6 项“Load”。"""
        if _closing(self):
            return
        if SimMainWindow._settings_busy(self):
            return
        path = SimMainWindow._choose_settings_file(self, save=False)
        if not path:
            return
        self._settings_op = "load"
        try:
            SimMainWindow._run_load(self, path)
        except Exception as exc:
            logger.exception("Load 出错")
            session = getattr(self, "_load_session", None)
            if session is not None and not session.finished:
                session.problems.append(f"加载过程出错：{exc}")
                SimMainWindow._load_abort(self, session)
            else:
                SimMainWindow._show_settings_message(self, "critical", LOAD_TITLE, f"加载失败：{exc}")
        finally:
            if getattr(self, "_load_session", None) is None:
                self._settings_op = None

    def _reject_load(self, text: str) -> None:
        SimMainWindow._show_settings_message(self, "warning", LOAD_TITLE, text)

    def _run_load(self, path: str) -> None:
        """第 1–4 步：读文件、识别、校验、互锁、关光。任一步不通过就拒绝，界面、配置和硬件都不动。"""
        # 第 1 步：读文件，识别格式和身份，在内存里解析出候选设置。
        try:
            candidate = load_settings_candidate(
                path,
                system_param_keys=self._system_param_keys(),
                check_system_settings=self._system_settings_checker(),
            )
        except SettingsFileError as exc:
            SimMainWindow._reject_load(self, str(exc))
            return
        own_system = str(getattr(self.sim_app_config, "system", "") or "")
        if candidate.identity is not None:
            if candidate.identity != own_system:
                SimMainWindow._reject_load(
                    self, f"这份设置属于另一套系统（{candidate.identity}），当前是 {own_system}，不能加载。",
                )
                return
        elif not SimMainWindow._accepts_unidentified_legacy_settings(self):
            SimMainWindow._reject_load(
                self, "这是拆分前共用的旧参数文件，里面没有 SIM 配置副本，无法确认它属于哪套系统（身份未知），"
                      f"当前系统（{own_system}）不接受。",
            )
            return
        # 第 2 步：系统参数过窗口的检查；回填要用的换算先在候选上跑一遍。
        parsed_system = None
        if candidate.system_settings is not None:
            parsed_system, errors = self._validate_system_settings(candidate.system_settings)
            if errors:
                SimMainWindow._reject_load(
                    self, "系统参数没有通过检查：\n" + "\n".join(f"- {error}" for error in errors),
                )
                return
        problem = SimMainWindow._load_dry_run(self, candidate)
        if problem is not None:
            SimMainWindow._reject_load(self, problem)
            return
        # 第 3 步：互锁。
        if SimMainWindow._block_during_sim_alignment(self):
            return
        if SimMainWindow._sim_runtime_busy(self) or SimMainWindow._widefield_owns_hardware(self):
            SimMainWindow._show_settings_message(
                self, "information", LOAD_TITLE,
                "SIM 采集 / Z-Scan / DAQ 测试 / 设备连接 / 宽场进行中，暂不能加载配置。请稍后再试。",
            )
            return
        # 第 4 步：候选会改 SIM 设置时先关找样品激光。
        has_sim = candidate.sim_config is not None
        if has_sim or candidate.legacy_camera is not None:
            stop_immediate = getattr(self, "stop_immediate_live_mode", None)
            if callable(stop_immediate):
                stop_immediate(reset_dropdown=False)
            active_or_pending = getattr(self, "_immediate_live_active_or_pending", None)
            if callable(active_or_pending) and active_or_pending():
                SimMainWindow._reject_load(self, "找样品激光还没有确认关闭，请等它关闭后再加载。")
                return
            if getattr(self, "_sim_hardware_command_thread", None) is not None:
                SimMainWindow._reject_load(self, "硬件命令还没有结束，请稍后再试。")
                return
        # 第 5 步：从这里起这次 Load 由收尾函数管理。
        session = _LoadSession(
            candidate=candidate,
            parsed_system=parsed_system,
            has_sim=has_sim,
            base_daq=copy.deepcopy(self.sim_app_config.daq),
            candidate_daq=copy.deepcopy(candidate.sim_config.daq) if has_sim else None,
        )
        self._load_session = session
        writer = getattr(self, "_config_writer", None)
        if has_sim and writer is not None:
            writer.pause()
            session.writer_paused = True
        SimMainWindow._load_start(self, session)

    def _compute_sim_control_values(self, camera, red_laser_nm, selected_laser_nm) -> dict:
        """回填 SIM 相机控件要用的值（纯计算，不碰控件）；校验时先跑一遍，回填时窗口自己再算。"""
        presets = SimMainWindow.current_sim_camera_size_presets(self)
        sensor_size = SimMainWindow.current_sim_camera_sensor_size(self)
        step_px = SimMainWindow.current_sim_camera_roi_step_px(self)
        roi = normalize_sim_camera_roi(
            camera.roi_width, camera.roi_height, camera.roi_x, camera.roi_y,
            sensor_size=sensor_size, step_px=step_px, presets=presets,
        )
        return {
            "roi": roi,
            "size_label": label_for_sim_camera_size(roi[0], roi[1], presets),
            "exposure_ms": sim_exposure_us_to_ms(camera.exposure_us),
            "bit_depth_label": sim_bit_depth_to_label(getattr(camera, "bit_depth", SIM_BIT_DEPTH_DEFAULT)),
            "wavelengths": supported_lasers_for(int(red_laser_nm)),
            "selected_laser_nm": int(selected_laser_nm),
        }

    def _compute_legacy_camera_control_values(self, values: LegacyCameraValues) -> dict:
        """旧相机值回填要用的值（纯计算）：尺寸标签、ROI 起点、曝光毫秒数。"""
        presets = SimMainWindow.current_sim_camera_size_presets(self)
        sensor_size = SimMainWindow.current_sim_camera_sensor_size(self)
        step_px = SimMainWindow.current_sim_camera_roi_step_px(self)
        width, height = coerce_sim_camera_size(values.width, values.height, presets)
        roi = normalize_sim_camera_roi(
            width, height, values.roi_x, values.roi_y, sensor_size=sensor_size, step_px=step_px, presets=presets,
        )
        return {"roi": roi, "size_label": label_for_sim_camera_size(width, height, presets), "exposure_ms": int(values.exposure_ms)}

    def _compute_save_control_values(self, save: SaveSettings) -> dict:
        """保存路径回填要用的值（纯计算）：规范化的文件夹、后缀、起始号和下一个号。"""
        start_number = SimMainWindow._coerce_sim_save_start_number(self, save.start_number)
        return {
            "folder": SimMainWindow._normal_sim_save_folder(self, save.folder),
            "suffix": SimMainWindow._sanitize_sim_save_suffix(self, save.suffix),
            "start_number": start_number,
            "next_number": SimMainWindow._coerce_sim_save_next_number(self, save.next_number, default=start_number),
        }

    def _load_dry_run(self, candidate: SettingsCandidate) -> str | None:
        """在候选上把回填要用的换算先跑一遍，出错就返回拒绝原因；不改配置、不碰控件。"""
        try:
            if candidate.sim_config is not None:
                merged = merge_sim_candidate(self.sim_app_config, candidate.sim_config)
                expected_red = getattr(self, "_expected_red_laser_nm", None)
                if expected_red is not None and merged.red_laser_nm != expected_red:
                    return (
                        f"本机第四路红光固定为 {expected_red} nm，而这份配置是 {merged.red_laser_nm} nm。"
                        "请选择与本机光路和 DAQ 接线一致的配置。"
                    )
                SimMainWindow._compute_sim_control_values(
                    self, merged.camera, merged.red_laser_nm, merged.selected_laser_nm,
                )
            if candidate.legacy_camera is not None:
                SimMainWindow._compute_legacy_camera_control_values(self, candidate.legacy_camera)
            if candidate.save is not None:
                SimMainWindow._compute_save_control_values(self, candidate.save)
        except Exception as exc:
            return f"设置里的值没法回填到界面：{type(exc).__name__}: {exc}"
        return None

    def _load_start(self, session: _LoadSession) -> None:
        """第 5–6 步：回填界面（防回环守卫下），然后发硬件命令；任何一处出错都走收尾。"""
        candidate = session.candidate
        previous_loading = bool(getattr(self, "_loading_configure_settings", False))
        self._loading_configure_settings = True
        apply_failed = False
        try:
            SimMainWindow._load_apply_settings(self, session)
        except Exception as exc:
            logger.exception("Load 回填界面出错")
            session.problems.append(f"回填界面时出错：{exc}")
            apply_failed = True
        finally:
            self._loading_configure_settings = previous_loading
        if not session.has_sim:
            session.result_done = True
            session.corrected = True
            SimMainWindow._load_try_finish(self)
            return
        if apply_failed:
            # 硬件命令一条都没发：已确认的线位是 Load 之前的。
            session.result_done = True
            SimMainWindow._load_correct_and_resync(self, session)
            SimMainWindow._load_try_finish(self)
            return
        SimMainWindow._load_dispatch_hardware(self, session)

    def _load_apply_settings(self, session: _LoadSession) -> None:
        """回填顺序：SIM 部分 → 保存路径 → 系统参数；整段在 ``_loading_configure_settings`` 守卫下。"""
        candidate = session.candidate
        if candidate.sim_config is not None:
            SimMainWindow._load_apply_sim_config(self, candidate.sim_config)
        elif candidate.legacy_camera is not None:
            SimMainWindow._load_apply_legacy_camera(self, candidate.legacy_camera)
        if candidate.save is not None:
            SimMainWindow._apply_sim_save_settings(self, candidate.save, reason="load")
        if session.parsed_system is not None:
            self._apply_system_settings(session.parsed_system)
        refresh_save_preview = getattr(self, "_refresh_sim_save_path_preview", None)
        if callable(refresh_save_preview):
            refresh_save_preview()
        self.refresh_sim_settings_summary()

    def _load_apply_sim_config(self, sim_config) -> None:
        """SIM 部分：合并进当前配置（不动 backend、LED、SDK 路径和 ``system``），回填控件。"""
        self.sim_app_config = merge_sim_candidate(self.sim_app_config, sim_config)
        # 先按本机红光重建采集/recon 波长项并刷新 DAQ 红光标签，
        # **必须先于下方 sync_sim_camera_controls_from_config 的 findData 回显**：否则 647 机器
        # 配置选 647 时下拉项还只有 638，findData(647) 失败回落 488（B-1 关键顺序）。
        self._apply_sim_red_laser_options(int(getattr(self.sim_app_config, "red_laser_nm", 638)))
        # Load 替换了 sim_app_config（含 DAQ/Recon/Z-Scan）：把三个 SIM 模块控件回填到最新配置
        # （各 _init_* 内 blockSignals 防回环），下次 Save 才不会用旧控件值覆盖。
        for init_name in (
            "_init_daq_module_from_config",
            "_init_recon_module_from_config",
            "_init_zscan_module_from_config",
        ):
            init_fn = getattr(self, init_name, None)
            if callable(init_fn):
                init_fn()
        self.sync_sim_camera_controls_from_config()
        ensure_worker = getattr(self, "ensure_sim_reconstruction_worker", None)
        if callable(ensure_worker):
            ensure_worker()  # B6：经 queued signal 下发 reconstruction 快照到常驻 worker

    def _load_apply_legacy_camera(self, values: LegacyCameraValues) -> None:
        """只有旧相机值（不带 sim_control 段的老参数文件）：先填控件，再同步进配置。

        现有换算（含旧键名回退）已在解析候选时做完；这几项以前是夹在微流控参数里填的，现在必须排在
        同步之前。
        """
        SimMainWindow.refresh_sim_camera_size_choices(self, selected_size=(values.width, values.height))
        self.ui.spb_sCMOS_exposureTime.setValue(values.exposure_ms)
        self.ui.spb_sCMOS_ROI_X.setValue(values.roi_x)
        self.ui.spb_sCMOS_ROI_Y.setValue(values.roi_y)
        self.sync_sim_camera_config_from_ui(save_to_disk=False)
        self.sync_sim_camera_controls_from_config()

    # ------------------------------------------------------------------
    # Load：第 6 步（硬件）
    # ------------------------------------------------------------------
    def _load_lock_controls(self, session: _LoadSession) -> None:
        """进入“等硬件结果”状态：锁住与单帧采集相同的三组控件（最后一组含 DAQ 线位、设备和刷新按钮）。"""
        session.waiting = True
        session.locked_controls = True
        self.set_sim_camera_controls_enabled(False)
        self._set_zscan_formal_controls_enabled(False)
        SimMainWindow._set_manual_capture_inputs_enabled(self, False)

    def _load_dispatch_hardware(self, session: _LoadSession) -> None:
        """用冻结的候选发硬件命令：先赋 Z-Scan 配置，再 ``apply_daq_config``，再选 RO；三步各自记结果。"""
        controller = getattr(self, "sim_acquisition_controller", None)
        if controller is None:
            # 没有 controller：没有要同步的硬件，候选线位直接算已确认；之后建 controller 时拿配置里的线位。
            session.no_controller = True
            session.result_done = True
            SimMainWindow._load_correct_and_resync(self, session)
            SimMainWindow._load_try_finish(self)
            return
        record = session.record
        record.controller = controller
        SimMainWindow._load_lock_controls(self, session)
        daq_snapshot = copy.deepcopy(session.candidate_daq)
        z_scan = self.sim_app_config.z_scan   # 与其他入口一样保持和配置共用同一个对象
        wavelength = int(self.sim_app_config.selected_laser_nm)
        exposure_us = int(self.sim_app_config.camera.exposure_us)
        use_async = SimMainWindow._daq_sync_uses_async_command(self)
        select_ro = bool(use_async and getattr(self, "sim_slm_connected", False))

        def operation():
            record.started = True
            try:
                controller.z_scan_config = z_scan
            except Exception as exc:
                record.z_scan_error = str(exc)
            try:
                controller.apply_daq_config(daq_snapshot)
                record.daq_applied = True
            except Exception as exc:
                record.daq_error = str(exc)
            if select_ro:
                try:
                    return controller.select_running_order_for_task(wavelength, exposure_us)
                except Exception as exc:
                    record.ro_error = str(exc)
            return None

        def on_success(result):
            SimMainWindow._load_on_hw_success(self, session, result)

        def on_error(message):
            SimMainWindow._load_on_hw_error(self, session, str(message))

        if not use_async:
            # 仿真后端：照现有的同步分支当场执行，同样记结果。
            try:
                result = operation()
            except Exception as exc:
                on_error(str(exc))
                return
            on_success(result)
            return
        try:
            started = SimMainWindow._start_sim_hardware_command(
                self, operation, on_success, on_error, "load hardware configuration",
            )
        except Exception as exc:
            logger.exception("Load 派发硬件命令出错")
            on_error(f"派发硬件命令时出错：{exc}")
            return
        if started is True:
            session.cmd_thread = getattr(self, "_sim_hardware_command_thread", None)
            return
        # 命令槽位被占，之后没有任何回调：当场按“命令没有执行”收尾。
        on_error("硬件命令槽位被占，命令没有发出")

    def _load_on_hw_success(self, session: _LoadSession, result) -> None:
        """硬件命令完成（命令里的三步各自的错误记在 ``record`` 里）：处理结果，校正配置的 DAQ 段，补同步。"""
        if session is not getattr(self, "_load_session", None) or session.finished:
            return
        try:
            SimMainWindow._load_process_result(self, session, result)
        except Exception as exc:
            logger.exception("Load 硬件结果处理出错")
            session.problems.append(f"处理硬件结果时出错：{exc}")
        finally:
            session.result_done = True
            SimMainWindow._load_correct_and_resync(self, session)
            SimMainWindow._load_try_finish(self)

    def _load_on_hw_error(self, session: _LoadSession, message: str) -> None:
        """硬件命令出错或没有执行：已确认的线位按 ``record`` 判定（多半是 Load 之前的）。"""
        if session is not getattr(self, "_load_session", None) or session.finished:
            return
        session.problems.append(f"硬件命令没有完成：{message}")
        session.result_done = True
        SimMainWindow._load_correct_and_resync(self, session)
        SimMainWindow._load_try_finish(self)

    def _load_process_result(self, session: _LoadSession, result) -> None:
        """硬件结果：刷新 immediate RO 缓存；RO 选择的结果和摘要。"""
        controller = session.record.controller
        list_immediate = getattr(controller, "list_immediate_dropdown_running_orders", None)
        self.sim_immediate_ro_items = list(list_immediate()) if callable(list_immediate) else []
        if SimMainWindow._daq_sync_uses_async_command(self):
            if result:
                session.ro_name = str(dict(result).get("running_order_name", ""))
                self.sim_app_config.selected_running_order = session.ro_name
        elif getattr(self, "sim_slm_connected", False):
            # 仿真后端：在界面线程里按新采集波长重选正式 RO，使 UI / config / SLM RO 三者一致。
            try:
                self.select_current_sim_running_order(save_to_disk=False)
            except Exception as exc:
                print(f"SIM SLM running order refresh on load failed: {exc}")
                self.sim_app_config.selected_running_order = ""
        self.refresh_sim_settings_summary()
        refresh_dropdown = getattr(self, "refresh_immediate_ro_dropdown", None)
        if callable(refresh_dropdown):
            refresh_dropdown()

    # ------------------------------------------------------------------
    # Load：第 7 步（按已确认的线位校正）
    # ------------------------------------------------------------------
    def _load_confirmed_daq(self, session: _LoadSession) -> DaqLineConfig:
        """已确认的线位：只有这次命令里 ``apply_daq_config`` 确实执行成功才可能是候选。

        记着“已成功”、收尾时还是派发时记下的那个 controller、并且它的线位等于候选，才是候选；没有 controller
        时候选直接算已确认。其余情况（命令没派发出去、线程没能启动、``apply_daq_config`` 出错、controller 被换掉）
        都是 Load 之前的 DAQ 段。不能只看“controller 的线位等于候选”：配置和 controller 可能早已不一致。
        """
        candidate = session.candidate_daq
        if candidate is None:
            return copy.deepcopy(session.base_daq)
        record = session.record
        if session.no_controller:
            return copy.deepcopy(candidate)
        current = getattr(self, "sim_acquisition_controller", None)
        if (
            record.daq_applied
            and current is record.controller
            and getattr(current, "daq_config", None) == candidate
        ):
            return copy.deepcopy(candidate)
        return copy.deepcopy(session.base_daq)

    def _load_correct_daq(self, session: _LoadSession) -> None:
        """把已确认的线位写进配置的 DAQ 段，再在防回环守卫下刷新 DAQ 控件（出错进“DAQ 控件未同步”）。"""
        confirmed = SimMainWindow._load_confirmed_daq(self, session)
        session.confirmed_daq = confirmed
        session.corrected = True
        if session.candidate_daq is None:
            return
        self.sim_app_config.daq = copy.deepcopy(confirmed)
        refilled = SimMainWindow._refill_main_daq_controls_from_config(self, mark_unsynced=True)
        if refilled and getattr(self, "_daq_controls_unsynced", False) is True:
            # 控件已按配置重填成功：之前的“DAQ 控件未同步”（旧的残留）到此为止。
            self._daq_controls_unsynced = False
            session.unsynced_cleared = True

    def _load_correct_and_resync(self, session: _LoadSession) -> None:
        """校正配置的 DAQ 段；controller 的线位不等于已确认的线位就登记补同步并推进。"""
        SimMainWindow._load_correct_daq(self, session)
        if session.candidate_daq is None or _closing(self):
            return
        controller = getattr(self, "sim_acquisition_controller", None)
        confirmed = session.confirmed_daq
        if controller is not None and getattr(controller, "daq_config", None) != confirmed:
            SimMainWindow._register_daq_resync(self, confirmed)
        elif getattr(self, "_daq_controller_desynced", False) is True:
            # controller 的线位已经等于已确认的线位（或没有 controller、新建时拿配置里的线位）：
            # 之前的“controller 未同步”（旧的残留）到此为止，不必再等一次补同步。
            self._daq_controller_desynced = False
            session.unsynced_cleared = True

    # ------------------------------------------------------------------
    # Load：第 8 步（收尾：放开控件、最终快照、恢复写盘、提示）
    # ------------------------------------------------------------------
    def _load_try_finish(self) -> None:
        """两件事都完成才收尾：结果已校正、命令线程引用已清空；补同步也已完成。只执行一次。"""
        session = getattr(self, "_load_session", None)
        if not isinstance(session, _LoadSession) or session.finished:
            return
        if not (session.result_done and session.corrected):
            return
        current_thread = getattr(self, "_sim_hardware_command_thread", None)
        if session.cmd_thread is not None and current_thread is session.cmd_thread:
            return
        if SimMainWindow._daq_resync_in_progress(self):
            return
        SimMainWindow._load_finish(self, session)

    def _load_abort(self, session: _LoadSession) -> None:
        """没法按正常顺序走下去（意外异常）：按 Load 之前的线位收尾。

        现有代码里意外异常都发生在硬件命令派发之前，中止时没有在途的 Load 命令。万一以后有一条在途：它迟到的结果
        照常处理（收尾要等命令线程引用清空，结果先于线程结束送到），按记录重新判定已确认的线位（命令里
        ``apply_daq_config`` 确实成功、同一个 controller 就是候选），配置与 controller 最后仍一致；忽略它反而可能
        留下 controller 已是候选、配置仍是原线位而没人知道的不一致。
        """
        try:
            session.result_done = True
            SimMainWindow._load_correct_and_resync(self, session)
        except Exception:
            logger.exception("Load 中止时校正出错")
            session.corrected = True
        # 不直接收尾：补同步可能刚登记并派发出去，要等它做完、命令线程引用清空（``_load_try_finish`` 的判断）；
        # 之后由线程结束处理末尾的 ``_advance_pending_daq_resync`` 再推动。没有命令在途、也没有补同步时当场收尾。
        SimMainWindow._load_try_finish(self)

    def _load_finish(self, session: _LoadSession) -> None:
        """收尾函数：放开控件、提交最终快照（只一次）、恢复写盘线程、登记等写盘结局。"""
        if session.finished:
            return
        session.finished = True
        session.waiting = False
        if _closing(self):
            # 关窗：不登记、不弹提示；最终快照和恢复写盘由关窗流程负责。
            SimMainWindow._end_settings_op(self, session)
            return
        try:
            if session.locked_controls or session.unsynced_cleared:
                SimMainWindow._restore_capture_controls(self)
                SimMainWindow._apply_daq_unsynced_widget_state(self)
            if session.unsynced_cleared:
                SimMainWindow._say_daq_synced_after_load(self)
        except Exception:
            logger.exception("Load 收尾放开控件出错")
        version = None
        try:
            version = SimMainWindow._submit_sim_config_snapshot(self)
        except Exception as exc:
            logger.exception("Load 提交最终快照出错")
            session.problems.append(f"生成最终配置快照时出错：{exc}")
        finally:
            writer = getattr(self, "_config_writer", None)
            if session.writer_paused and writer is not None:
                if version is None:
                    # 最终快照没交上：暂停期间排着的快照可能带着没确认的候选线位，不能让它落盘。
                    # 内存里的配置已经校正，之后任何一次提交（含关窗的最终快照）都会带上这期间的其他改动。
                    try:
                        writer.discard_pending()
                    except Exception:
                        logger.exception("Load 丢弃排着的快照出错")
                writer.resume()    # 先提交、后恢复：暂停期间排着的候选快照被最终快照取代
        if version is None:
            SimMainWindow._load_report(self, session, "unwritten", "")
            return
        try:
            SimMainWindow._watch_config_write(
                self, version, lambda outcome, detail: SimMainWindow._load_report(self, session, outcome, detail),
            )
        except Exception as exc:
            logger.exception("Load 登记写盘结局出错")
            # 最终快照已经交给写盘线程，只是登记等结局出错：不能说“没有交给写盘线程”。
            SimMainWindow._load_report(self, session, "unconfirmed", str(exc))

    def _load_report(self, session: _LoadSession, outcome: str, detail: str) -> None:
        """把硬件结果和写盘结局合成一个提示；提示之后这次 Load 才算结束。"""
        try:
            if _closing(self):
                return
            problems = list(session.problems)
            record = session.record
            if session.candidate_daq is not None and session.confirmed_daq is not None:
                if session.confirmed_daq != session.candidate_daq and session.candidate_daq != session.base_daq:
                    reason = f"（{record.daq_error}）" if record.daq_error else ""
                    problems.append(f"DAQ 线位没有应用成功{reason}，已恢复为原线位。")
            if record.z_scan_error:
                problems.append(f"Z-Scan 配置没有交给 controller：{record.z_scan_error}")
            if record.ro_error:
                problems.append(f"RO 没有选上（{record.ro_error}），只限制依赖正式 RO 的操作。")
            if SimMainWindow._daq_controller_unsynced(self):
                problems.append("DAQ 线位还没有同步到硬件控制，请点 DAQ 的 Refresh 重试。")
            if getattr(self, "_daq_controls_unsynced", False) is True:
                problems.append("DAQ 控件没有同步成功，请点 DAQ 的 Refresh 重试。")
            problems = [_as_sentence(item) for item in problems]
            if outcome == "failed":
                text = "".join(
                    [
                        f"设置已加载到界面，但配置文件写入失败：{detail}。设置已在界面上生效，",
                        "关窗时会再写一次，也可以再点一次 Save。",
                        *(["另外有问题：", *problems] if problems else []),
                    ]
                )
            elif outcome == "unconfirmed":
                text = "".join(
                    [
                        "已加载，但有问题：" if problems else "已加载。",
                        *problems,
                        f"最终配置已交给写盘线程，但无法确认是否写成（{detail}）；",
                        "关窗时会再写一次，也可以再点一次 Save。",
                    ]
                )
            else:
                if outcome == "unwritten":
                    tail = "配置文件没有写入（最终配置没有交给写盘线程）。"
                elif outcome == "merged":
                    tail = "配置文件已写入（连同之后的改动）。"
                else:
                    tail = "配置文件已写入。"
                opening = "已加载，但有问题：" if problems else "已加载。"
                text = "".join([opening, *problems, tail])
            level = "information" if outcome in ("written", "merged") and not problems else "warning"
            SimMainWindow._show_settings_message(self, level, LOAD_TITLE, text)
        finally:
            SimMainWindow._end_settings_op(self, session)

    # ------------------------------------------------------------------
    # 关窗
    # ------------------------------------------------------------------
    def _settle_load_for_close(self):
        """关窗生成最终快照之前调用（调用点在 ``closeEvent``，实现属于 Load）。

        有一次 Load 还没收尾（写盘线程还在暂停，或 Load 记录还在）时：按“已确认的线位”校正配置的 DAQ 段、
        防回环下刷新 DAQ 控件（出错只记日志）、丢掉还没派发的补同步、结束这次 Load 的进行中状态。不发硬件
        命令、不弹窗、不恢复写盘线程——关窗流程先提交最终快照、再恢复写盘线程，排着的旧快照被最终快照
        取代（方案第二步第 4 项关窗第 1 条）。没有进行中的 Load 时什么都不做；不抛异常。
        """
        try:
            session = getattr(self, "_load_session", None)
            if isinstance(session, _LoadSession) and not session.finished:
                session.finished = True
                session.waiting = False
                if not session.corrected:
                    SimMainWindow._load_correct_daq(self, session)
                else:
                    SimMainWindow._refill_main_daq_controls_from_config(self, mark_unsynced=False)
            SimMainWindow._drop_pending_daq_resync(self)
            if getattr(self, "_settings_op", None) is not None or isinstance(session, _LoadSession):
                SimMainWindow._end_settings_op(self)
        except Exception:
            logger.exception("关窗时收掉进行中的 Load 出错")
