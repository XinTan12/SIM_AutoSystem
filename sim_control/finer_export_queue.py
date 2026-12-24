"""Optional FINER import copies after raw output publication."""
from __future__ import annotations

import json
import logging
import math
import os
from pathlib import Path
from queue import Empty, Full, Queue
from tempfile import NamedTemporaryFile
from threading import Event, Thread

import numpy as np
from PyQt5.QtCore import QObject, pyqtSignal
import tifffile

from .finer_tiff import FINER_IMAGING_MODES
from .sim9_optics import positive_finite

logger = logging.getLogger(__name__)


def _provenance(raw, *, page_ranges, qualification, qualified_compat=False, profile_verified=False):
    source_stat = raw.stat()
    return {
        "source_tiff_relative": f"../{raw.name}",
        "source_size_bytes": source_stat.st_size,
        "source_mtime_ns": source_stat.st_mtime_ns,
        "source_pages_1based_inclusive": page_ranges,
        "slm_wrap_qualification": qualification,
        "finer_qualified_encoding": qualified_compat,
        "local_wiener_profile_verified": profile_verified,
        "wiener_import_objective_confirmation_required": (
            False if profile_verified else None if qualified_compat else True
        ),
    }



def _copy_fingerprint(stat):
    return {
        "derivative_size_bytes": stat.st_size,
        "derivative_mtime_ns": stat.st_mtime_ns,
    }


def _check_derivative(path, frame_shape, z_count, size):
    try:
        with tifffile.TiffFile(path) as saved:
            if len(saved.pages) != z_count * 9:
                raise ValueError("unexpected page count")
            expected = f"1-1-9-{z_count}-1-1".encode()
            if saved.pages[0].tags[65091].value.rstrip(b"\0") != expected:
                raise ValueError("unexpected phase or Z axis")
            for page in saved.pages:
                if page.shape != frame_shape or page.dtype != np.dtype("uint16"):
                    raise ValueError("unexpected page shape or dtype")
                if (not page.dataoffsets or len(page.dataoffsets) != len(page.databytecounts)
                        or any(offset <= 0 or count <= 0 or offset + count > size
                               for offset, count in zip(page.dataoffsets, page.databytecounts))):
                    raise ValueError("truncated pixel data")
    except (OSError, ValueError, KeyError, IndexError) as exc:
        raise ValueError(f"FINER 副本格式检查失败，不会覆盖：{path} ({exc})") from exc


def _verified_existing_copy(path, record, frame_shape, z_count):
    manifest = path.with_suffix(".source.json")
    if not path.exists():
        if manifest.exists():
            raise FileExistsError(f"只有来源说明、没有对应 TIFF：{manifest}")
        return False
    stat = path.stat()
    if (not manifest.is_file() or json.loads(manifest.read_text(encoding="utf-8"))
            != {**record, **_copy_fingerprint(stat)}):
        raise FileExistsError(f"目标已存在，且无法确认属于本次原图：{path}")
    _check_derivative(path, frame_shape, z_count, stat.st_size)
    return True


def _save_provenance(path, record):
    """A separately published map remains readable without FINER."""
    target = path.with_suffix(".source.json")
    with NamedTemporaryFile(
        mode="w", dir=target.parent, prefix=".finer-source-", encoding="utf-8", delete=False,
    ) as staging:
        staging_path = Path(staging.name)
        try:
            json.dump(record, staging, ensure_ascii=False, indent=2, allow_nan=False)
            staging.close()
            if os.name == "nt":
                staging_path.rename(target)
            else:
                os.link(staging_path, target)
        finally:
            staging.close()
            staging_path.unlink(missing_ok=True)


def _write_copy(path, pages, *, frame_shape, z_count, record, params, acquisition_info=None, page_datetimes=None):
    from .finer_tiff import write_finer_import_pages

    if _verified_existing_copy(path, record, frame_shape, z_count):
        return
    qualified = record["finer_qualified_encoding"]
    write_finer_import_pages(
        path, pages, z_count=z_count, frame_shape=frame_shape,
        qualified_compat=qualified,
        acquisition_info=acquisition_info if qualified else None,
        page_datetimes=page_datetimes if qualified else None,
        **params,
    )
    stat = path.stat()
    try:
        _check_derivative(path, frame_shape, z_count, stat.st_size)
        _save_provenance(path, {**record, **_copy_fingerprint(stat)})
    except Exception as exc:
        try:
            # Writer just exclusively created this copy; never remove a prior
            # file or a file another process replaced.
            current = path.stat()
            if (current.st_ino == stat.st_ino and current.st_dev == stat.st_dev
                    and _copy_fingerprint(current) == _copy_fingerprint(stat)):
                path.unlink()
            else:
                raise OSError("目标已被其他程序更改，保留")
        except FileNotFoundError:
            pass
        except OSError as cleanup:
            raise RuntimeError(f"FINER 副本未完成并保留待检查：{path}。{exc}；{cleanup}") from exc
        raise RuntimeError(f"FINER 副本未完成，已撤回本次副本：{path}。{exc}") from exc


def _z_is_regular(pages, depth, step):
    positions = [json.loads(pages[9 * z].description)["requested_z_um"] for z in range(depth)]
    if not all(math.isfinite(z) for z in positions):
        return False
    direction = 1 if positions[1] > positions[0] else -1
    return all(math.isclose(direction * (b - a), step, rel_tol=1e-6, abs_tol=1e-6)
               for a, b in zip(positions, positions[1:]))


def _export_parameters(optics):
    mode = optics.get("mode")
    if mode not in FINER_IMAGING_MODES:
        raise ValueError("该 SLM 模式未验证。")
    if optics.get("lateral_pixel_size_source") != "operator_confirmed_specimen_pitch":
        raise ValueError("请先确认该物镜对应的 FINER 样品平面像素尺寸。")
    mapping = {
        "excitation_nm": "excitation_nm",
        "emission_nm": "emission_nm",
        "magnification": "magnification",
        "numerical_aperture": "numerical_aperture",
        "pixel_size_xy_um": "lateral_pixel_size_um",
    }
    params = {k: positive_finite(optics.get(v)) for k, v in mapping.items()}
    missing = [name for name, value in params.items() if value is None]
    if missing:
        raise ValueError("请检查发射波长、物镜和像素尺寸，缺少：" + ", ".join(missing))
    for key in ("excitation_nm", "emission_nm", "magnification"):
        if int(params[key]) != params[key]:
            raise ValueError(f"{key} must be an integer")
        params[key] = int(params[key])
    params["imaging_mode"] = mode
    return params


# FINER 1.3.9a Wiener + ordinary Fiji verified on actual 561/609, 60x/NA1.2
# single nine-phase and regular 11-layer Z-stack data.
PRIMARY_FINER_VALIDATED = True
PRIMARY_METADATA_SENTINEL = "\nSIM9_ACQUISITION_JSON_V1\n"


def primary_finer_parameters(optics):
    """Return valid opt-in settings for the proven single-file format, or None."""
    if not PRIMARY_FINER_VALIDATED or not isinstance(optics, dict) or optics.get("finer_export_enabled") is not True:
        return None
    try:
        params = _export_parameters(optics)
        if (params["excitation_nm"], params["emission_nm"], params["magnification"],
            params["numerical_aperture"]) != (561, 609, 60, 1.2):
            return None  # Real FINER Wiener qualification is limited to this profile.
        return params
    except ValueError:
        return None


def primary_acquisition_info(summary, payload):
    """Preserve all existing acquisition metadata without replacing ImageJ dimensions."""
    return (summary or "SIM9 acquisition metadata") + PRIMARY_METADATA_SENTINEL + json.dumps(
        {"schema": "sim9_finer_primary_v1", **payload},
        ensure_ascii=True, separators=(",", ":"), allow_nan=False,
    )


def read_sim9_acquisition_metadata(saved):
    """Decode native JSON or the dual-reader TIFF's versioned ImageJ Info."""
    first = saved.pages[0]
    try:
        return json.loads(first.description)
    except (ValueError, TypeError):
        info = (saved.imagej_metadata or {}).get("Info")
        if not isinstance(info, str) or PRIMARY_METADATA_SENTINEL not in info:
            raise ValueError("No acquisition metadata in TIFF")
        data = json.loads(info.split(PRIMARY_METADATA_SENTINEL, 1)[1])
        if data.get("schema") != "sim9_finer_primary_v1":
            raise ValueError("Unsupported acquisition metadata schema")
        return data


def export_finer_derivatives(raw_path, *, z_stack=False):
    """Read the published raw file, never rewrite it, and write deterministic copies."""
    raw = Path(raw_path)
    if ".partial-z" in raw.name:
        raise ValueError("未完整保存的 Z stack 不导出。")
    output = raw.parent / "FINER_IMPORT"
    with tifffile.TiffFile(raw) as saved:
        pages = saved.pages
        first = pages[0]
        first_metadata = read_sim9_acquisition_metadata(saved)
        if first_metadata.get("schema") == "sim9_finer_primary_v1":
            return ()  # Already directly readable; never write duplicate derivatives.
        optics = first_metadata.get("sim9_optics") or {}
        timing = first_metadata.get("sim9_timing") or {}
        qualification = (timing.get("slm_wrap_qualification") or {}).get("source")
        if optics.get("finer_export_enabled") is not True:
            return ()
        params = _export_parameters(optics)
        depth, rem = divmod(len(pages), 9)
        if not depth or rem:
            raise ValueError("原图页数不是完整 SIM9 序列。")
        expected = optics.get("z_layers" if z_stack else "group_count")
        expected_order = "z_then_acquisition_frame" if z_stack else "group_then_acquisition_frame"
        if depth != expected or optics.get("page_order") != expected_order:
            raise ValueError("原图维度和帧顺序未通过校验。")
        if first.dtype != np.dtype("uint16") or len(first.shape) != 2:
            raise ValueError("原图不是单通道 uint16。")
        # A continuous time series is not a Z stack. Its copies are independent
        # nine-frame inputs in original chronological group order.
        if z_stack and depth > 1:
            step = positive_finite(optics.get("z_step_nominal_um"))
            if step is None or not _z_is_regular(pages, depth, step):
                raise ValueError("Z stack 缺少有效的等间隔计划步长。")
            params["z_step_um"] = step
        output.mkdir(exist_ok=True)
        result = []
        profile_verified = primary_finer_parameters(optics) is not None
        qualified = PRIMARY_FINER_VALIDATED

        def subset_info(indices, *, group=None):
            """Use source-clock metadata verbatim with an explicit subset mapping."""
            if not qualified:
                return None, None
            if z_stack:
                source_metadata = [json.loads(page.description) for page in pages]
                data = {"source_page_metadata": source_metadata, "sim9_optics": optics}
                timestamps = [
                    pages[i].tags["DateTime"].value if "DateTime" in pages[i].tags else None
                    for i in indices
                ]
            else:
                data = dict(first_metadata)
                from .tiff_timing import tiff_datetime
                # Group headers are not necessarily stamped separately in the legacy stack.
                # When true group start times are known, use those; retain full unrounded
                # hardware clock arrays and acquisition index correspondence in Info.
                group_timing = timing
                children = timing.get("frame_groups", [])
                if group is not None and group < len(children):
                    child = children[group]
                    if isinstance(child, dict):
                        group_timing = child.get("sim9_timing") or {}
                timestamps = [tiff_datetime(group_timing)] * len(indices)
                times = timing.get("frame_camera_timestamps_s")
                if isinstance(times, (list, tuple)) and len(times) == len(pages):
                    data["selected_camera_timestamps_s"] = [times[i] for i in indices]
                data["selected_group_timing"] = group_timing
                data["selected_group_index_0based"] = group
            data.update({
                "source_page_order": expected_order,
                "physical_axis_order": "phase_then_z",
                "local_wiener_profile_verified": profile_verified,
                "output_page_to_acquisition_page_0based": indices,
                "note": "A separate nine-phase input, not a Z layer inferred from time."
                        if not z_stack else "Actual Z positions retained from source pages.",
            })
            return primary_acquisition_info("SIM9 source acquisition and page subset", data), timestamps

        def read_page(index):
            page = pages[index]
            if page.shape != first.shape or page.dtype.kind != "u" or page.dtype.itemsize != 2:
                raise ValueError(f"原图页 {index + 1} 的像素尺寸或数据类型不一致。")
            return page.asarray().astype(np.uint16, copy=False)
        if z_stack and depth > 1:
            dest = output / f"{raw.stem}_FINER.tif"
            indices = [9*z + phase for phase in range(9) for z in range(depth)]
            record = _provenance(raw, page_ranges=[[1, depth * 9]], qualification=qualification,
                                 qualified_compat=qualified, profile_verified=profile_verified)
            info, times = subset_info(indices)
            phase_major = (read_page(i) for i in indices)
            _write_copy(dest, phase_major, z_count=depth, frame_shape=first.shape, record=record,
                        params=params, acquisition_info=info, page_datetimes=times)
            result.append(dest)
        else:
            for group in range(depth):
                suffix = f"_group-{group + 1:03d}" if depth > 1 else ""
                dest = output / f"{raw.stem}{suffix}_FINER.tif"
                record = _provenance(
                    raw, page_ranges=[[group * 9 + 1, group * 9 + 9]], qualification=qualification,
                    qualified_compat=qualified, profile_verified=profile_verified,
                )
                try:
                    indices = list(range(group*9, group*9+9))
                    info, times = subset_info(indices, group=group)
                    phase_major = (read_page(i) for i in indices)
                    _write_copy(dest, phase_major, z_count=1, frame_shape=first.shape, record=record,
                                params=params, acquisition_info=info, page_datetimes=times)
                except Exception as exc:
                    if result:
                        summary = "、".join(path.name for path in result)
                        raise RuntimeError(
                            f"未完成第 {group + 1}/{depth} 组，已在 {output} 保留：{summary}。{exc}"
                        ) from exc
                    raise
                result.append(dest)
        return tuple(result)


def derivative_status_note(records):
    if records and all(r.get("local_wiener_profile_verified") for r in records):
        return "已验证的光学配置，不需要物镜识别确认。"
    if records and all(r.get("finer_qualified_encoding") for r in records):
        return "采用已验证的 18 标签格式；当前光学配置未经本机重建验证，可能需要匹配 OTF 或确认参数。"
    return "旧式导入格式：需要确认物镜。"


class FinerExportQueue(QObject):
    status = pyqtSignal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._queue = Queue(maxsize=2)
        self._closed = Event()
        self._thread = Thread(target=self._run, daemon=True, name="FINER import export")
        self._thread.start()

    def close(self):
        """Stop accepting inputs; allow queued work to finish while running."""
        self._closed.set()

    def _notify(self, message):
        try:
            self.status.emit(message)
        except RuntimeError:
            # The Qt window may have been deleted before optional exports drain.
            logger.info("%s", message)

    def submit(self, raw_path, *, z_stack=False):
        if self._closed.is_set():
            return False
        try:
            self._queue.put_nowait((raw_path, z_stack))
        except Full:
            self._notify(f"FINER 导出队列已满，已跳过 {Path(raw_path).name}；原图已保存。")
            return False
        return True

    def _run(self):
        while not self._closed.is_set() or not self._queue.empty():
            try:
                raw, z_stack = self._queue.get(timeout=0.2)
            except Empty:
                continue
            try:
                paths = export_finer_derivatives(raw, z_stack=z_stack)
                if paths:
                    records = [json.loads(p.with_suffix(".source.json").read_text(encoding="utf-8")) for p in paths]
                    note = derivative_status_note(records)
                    self._notify(
                        f"FINER 导入副本（已有文件保留）：{len(paths)} 份，{paths[0].parent}；"
                        + note + " 多组图案验证状态见随附说明。"
                    )
            except Exception as error:
                logger.warning("FINER export skipped for %s: %s", raw, error)
                self._notify(f"FINER 副本未全部导出：{Path(raw).name}。{error} 原图仍保留。")
            finally:
                self._queue.task_done()
