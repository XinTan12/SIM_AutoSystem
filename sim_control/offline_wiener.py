"""Offline SIM9 Wiener reconstruction using the existing in-memory backend.

No acquisition/hardware/config mutation occurs here.  A logical nine-frame
group is read and reconstructed at a time; one complete float TIFF stack is
published exclusively only after every group succeeds.
"""
from __future__ import annotations

import json
import logging
import math
import os
import subprocess
import sys
from collections import deque
from contextlib import contextmanager
import tempfile
import threading
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable

import numpy as np
import tifffile
from PyQt5.QtCore import QObject, pyqtSignal, pyqtSlot

from sim_control.models import ReconstructionConfig
from sim_control.offline_sim_input import SimInput
from sim_control.sim_reconstruction import WarmSIMReconstructor, reconstruction_admission

logger = logging.getLogger(__name__)


class OfflineWienerCancelled(Exception):
    """Cooperative cancellation before publication."""


@dataclass(frozen=True)
class OfflineWienerJob:
    layout: SimInput
    config: ReconstructionConfig
    wavelength_nm: int
    output_dir: Path | str | None = None

    def __post_init__(self) -> None:
        # Freeze the mutable GUI settings at submission, independent of future edits.
        object.__setattr__(self, "config", self.config.snapshot())


@dataclass(frozen=True)
class OfflineWienerResult:
    output_path: Path
    planes: int
    shape: tuple[int, ...]
    warnings: tuple[str, ...] = ()


def _fingerprint(path: Path) -> tuple[int, int]:
    stat = path.stat()
    return stat.st_size, stat.st_mtime_ns


def _checked_calibration(path: str, label: str) -> Path:
    if not str(path or "").strip():
        raise ValueError(f"{label} TIFF is required. Please choose a matching single-page TIFF.")
    resolved = Path(path).expanduser().resolve(strict=True)
    if not resolved.is_file():
        raise ValueError(f"{label} is not a file: {resolved}")
    # The backend silently takes page zero of a multipage TIFF.  Reject that
    # ambiguity rather than guessing a channel or calibration plane.
    with tifffile.TiffFile(resolved) as tf:
        if len(tf.pages) != 1:
            raise ValueError(f"{label} must contain exactly one 2D TIFF page: {resolved}")
        page = tf.pages[0]
        if len(page.shape) != 2 or page.shape[0] < 2 or page.shape[1] < 2:
            raise ValueError(f"{label} must be a 2D grayscale TIFF: {resolved}")
        values = page.asarray()
        if values.dtype.kind not in "uif" or not np.isfinite(values).all():
            raise ValueError(f"{label} TIFF must contain finite real values: {resolved}")
        if label == "OTF" and not np.any(values):
            raise ValueError(f"OTF TIFF cannot be all zero: {resolved}")
    return resolved


def _publish_exclusive(staging: Path, target: Path) -> Path:
    for suffix in range(1, 1001):
        candidate = target if suffix == 1 else target.with_name(
            f"{target.stem}_{suffix}{target.suffix}"
        )
        try:
            if os.name == "nt":
                staging.rename(candidate)  # Windows refuses an existing destination.
            else:
                os.link(staging, candidate)  # POSIX rename would overwrite.
        except FileExistsError:
            continue
        return candidate
    raise FileExistsError(f"No free output TIFF name near {target}")


def _image_from_result(result: dict, height: int, width: int) -> np.ndarray:
    array = np.asarray(result["reconstruction"])
    if array.ndim == 3 and array.shape[0] == 1:
        array = array[0]
    if array.shape != (2 * height, 2 * width):
        raise ValueError(f"Expected one {2 * height} x {2 * width} reconstruction, got {array.shape}.")
    if np.iscomplexobj(array):
        raise ValueError("Backend returned complex pixels instead of a real image.")
    image = np.ascontiguousarray(array, dtype=np.float32)
    if not np.isfinite(image).all():
        raise ValueError("Backend returned non-finite reconstruction pixels.")
    return image


def _check_estimates(metadata: dict, plane: int) -> list[str]:
    warnings = []
    for key in ("c6", "angle6", "R2_angles"):
        values = np.asarray(metadata.get(key, []), dtype=np.float64)
        if values.size and not np.isfinite(values).all():
            raise ValueError(f"Non-finite reconstruction estimate {key}.")
        if key == "c6" and values.size and np.any(values <= 0):
            raise ValueError("Non-positive reconstruction modulation coefficients.")
        if key == "c6" and values.size and np.any(values <= 0.0400001):
            warnings.append(f"第 {plane} 组存在低调制度侧带（c6 ≤ 0.04），建议复核重建质量。")
        if key == "R2_angles" and values.size and np.any(values < 0.1):
            warnings.append(f"第 {plane} 组估参 R² < 0.1，建议复核重建质量。")
    return warnings


def run_offline_wiener(
    job: OfflineWienerJob,
    progress: Callable[[int, int], None] | None = None,
    cancelled: Callable[[], bool] | None = None,
    reconstructor_factory=None,
) -> OfflineWienerResult:
    """Reconstruct every logical group with one warm instance; save float32 pixels unscaled."""
    def check_cancel() -> None:
        if cancelled is not None and cancelled():
            raise OfflineWienerCancelled("Offline Wiener reconstruction cancelled.")

    check_cancel()
    layout = job.layout
    config = job.config.snapshot()
    source = Path(layout.path).resolve(strict=True)
    source_signature = _fingerprint(source)
    if "source_size" in layout.metadata and "source_mtime_ns" in layout.metadata:
        inspected = (int(layout.metadata["source_size"]), int(layout.metadata["source_mtime_ns"]))
        if inspected != source_signature:
            raise ValueError("Source TIFF changed since selection; please select it again.")
    output_dir = Path(job.output_dir).resolve(strict=True) if job.output_dir else source.parent
    if not output_dir.is_dir():
        raise ValueError(f"Output directory does not exist: {output_dir}")
    count = len(layout.page_groups)
    if not count or any(len(group) != 9 for group in layout.page_groups):
        raise ValueError("Each logical SIM group must contain exactly nine TIFF pages.")
    if sorted(index for group in layout.page_groups for index in group) != list(range(count * 9)):
        raise ValueError("Invalid SIM TIFF page mapping: duplicate or missing source pages.")
    axes = str(layout.axes)
    if axes not in {"YX", "ZYX", "TYX", "IYX"} or (axes == "YX" and count != 1):
        raise ValueError(f"Invalid reconstruction axes: {axes}")
    if int(job.wavelength_nm) not in {405, 488, 561, 638, 647}:
        raise ValueError("Choose the source illumination wavelength.")
    if not math.isfinite(config.pixel_size_nm) or config.pixel_size_nm <= 0:
        raise ValueError("Source sample pixel size (nm) must be explicit and positive.")
    if not math.isfinite(config.excitation_na) or not 0 < config.excitation_na <= 2:
        raise ValueError("Source excitation NA must be explicit and positive (<= 2).")
    if not math.isfinite(config.wiener) or config.wiener <= 0:
        raise ValueError("Wiener parameter must be positive and finite.")
    if len(config.theta_ratio) != 3 or any(int(value) <= 0 for value in config.theta_ratio):
        raise ValueError("Theta ratio must contain three positive values.")
    wavelength = int(job.wavelength_nm)
    otf = _checked_calibration(config.otf_path_for_wavelength(wavelength), "OTF")
    background = _checked_calibration(config.background_path, "Background") if config.background_path else None
    saved_params = None
    if config.use_saved_params:
        raw_path = config.estimated_params_path_for_wavelength(wavelength)
        if not raw_path.strip():
            raise ValueError("A matching saved-parameter path is required.")
        saved_params = Path(raw_path).resolve(strict=True)
        if not saved_params.is_file():
            raise ValueError(f"Saved-parameter file does not exist: {saved_params}")
    calibrations = {path: _fingerprint(path) for path in (otf, background, saved_params) if path is not None}
    # A backend reading the changed path on the next group could mix calibrations
    # within one output; recheck before and after the job.
    def check_files() -> None:
        if _fingerprint(source) != source_signature:
            raise ValueError("Source TIFF changed during reconstruction; please select it again.")
        for path, signature in calibrations.items():
            if _fingerprint(path) != signature:
                raise ValueError(f"Calibration file changed during reconstruction: {path}")

    height, width = int(layout.height), int(layout.width)
    if height < 2 or width < 2:
        raise ValueError("Source ROI must contain at least two pixels per axis.")
    plane_shape = (2 * height, 2 * width)
    output_shape = plane_shape if axes == "YX" else (count, *plane_shape)
    pixel_size_nm = float(config.pixel_size_nm) / 2
    metadata = {
        "axes": axes,
        "algorithm": "sim_wiener_gpu",
        "offline": True,
        "source_path": str(source),
        "source_page_groups_zero_based": [list(group) for group in layout.page_groups],
        "source_size_bytes": source_signature[0],
        "source_mtime_ns": source_signature[1],
        "source_pixel_size_nm": float(config.pixel_size_nm),
        "pixel_size_nm": pixel_size_nm,
        "unit": "um",
        "laser_wavelength_nm": wavelength,
        "excitation_na": float(config.excitation_na),
        "otf_path": str(otf),
        "background_path": str(background or ""),
        "use_saved_params": bool(config.use_saved_params),
        "saved_params_path": str(saved_params or ""),
        "saved_params_fallback": str(config.saved_params_fallback),
        "wiener": float(config.wiener),
        "theta_ratio": [int(value) for value in config.theta_ratio],
        "device": str(config.device),
        "dtype": str(config.dtype),
        "recon_group_batch": int(config.recon_group_batch),
        "calibration_files": [{"path": str(path), "size": signature[0], "mtime_ns": signature[1]}
                              for path, signature in calibrations.items()],
    }
    if axes == "ZYX" and layout.z_step_um is not None:
        z_step = float(layout.z_step_um)
        if math.isfinite(z_step) and z_step > 0:
            metadata["spacing"] = metadata["z_step_um"] = z_step
    # The source metadata may carry richer optics; preserve JSON-safe values.
    if layout.metadata:
        metadata["source_metadata"] = json.loads(
            json.dumps(layout.metadata, default=str), parse_constant=lambda _value: None
        )
    warnings: list[str] = []
    estimates: list[dict] = []
    factory = reconstructor_factory or WarmSIMReconstructor
    warm = factory(device=config.device, dtype=config.dtype)

    with tifffile.TiffFile(source) as raw:
        check_files()
        if len(raw.pages) != 9 * count:
            raise ValueError("Source TIFF page count changed after selection.")
        def images():
            for number, indices in enumerate(layout.page_groups, 1):
                check_cancel()
                check_files()
                try:
                    pages = [raw.pages[index].asarray() for index in indices]
                    if any(page.shape != (height, width) or page.dtype.kind != "u" or page.dtype.itemsize != 2
                           for page in pages):
                        raise ValueError("Expected nine matching uint16 grayscale source images.")
                    stack = np.ascontiguousarray(np.stack(pages), dtype=np.uint16)
                    result = warm.reconstruct(
                        stack,
                        wavelength_nm=wavelength,
                        otf_path=str(otf),
                        background_path=str(background or ""),
                        device=config.device,
                        dtype=config.dtype,
                        wiener=config.wiener,
                        pixel_size_nm=config.pixel_size_nm,
                        excitation_na=config.excitation_na,
                        theta_ratio=tuple(config.theta_ratio),
                        recon_group_batch=config.recon_group_batch,
                        use_saved_params=config.use_saved_params,
                        estimated_params_path=str(saved_params or ""),
                        saved_params_fallback=config.saved_params_fallback,
                    )
                    image = _image_from_result(result, height, width)
                    result_meta = result.get("metadata", {}) or {}
                    warnings.extend(_check_estimates(result_meta, number))
                    estimates.append({
                        key: np.asarray(result_meta.get(key, []), dtype=float).tolist()
                        for key in ("c6", "angle6", "R2_angles")
                    })
                    estimates[-1]["fallback_used"] = bool(result_meta.get("fallback_used", False))
                except OfflineWienerCancelled:
                    raise
                except Exception as exc:
                    raise RuntimeError(f"SIM group {number}/{count}: {exc}") from exc
                check_cancel()
                if progress is not None:
                    progress(number, count)
                check_cancel()
                yield image

        # A random hidden staging name is created exclusively on the target
        # volume. Never publish a partial/error/cancelled stack.
        fd, tmp_name = tempfile.mkstemp(prefix=".sim-wiener-", suffix=".tif.tmp", dir=output_dir)
        os.close(fd)
        staging = Path(tmp_name)
        target = output_dir / f"{source.stem}_Wiener.tif"
        try:
            if progress is not None:
                progress(0, count)
            bigtiff = math.prod(output_shape) * np.dtype(np.float32).itemsize >= 2**32 - 32 * 1024**2
            with reconstruction_admission(check_cancel), tifffile.TiffWriter(
                staging, bigtiff=bigtiff, shaped=True
            ) as writer:
                writer.write(
                    data=images(),
                    shape=output_shape,
                    dtype=np.float32,
                    photometric="minisblack",
                    metadata=metadata,
                    resolution=(1e7 / pixel_size_nm, 1e7 / pixel_size_nm),
                    resolutionunit="CENTIMETER",
                    maxworkers=1,
                )
                # TIFF shaped JSON is written initially before the generator
                # has yielded all groups. Replace it with the final diagnostics.
                metadata.update(shape=list(output_shape), group_estimates=estimates, warnings=warnings)
                writer.overwrite_description(json.dumps(metadata, ensure_ascii=True, allow_nan=False))
            check_files()
            check_cancel()
            actual = _publish_exclusive(staging, target)
        finally:
            try:
                staging.unlink(missing_ok=True)
            except OSError:
                logger.warning("Could not remove offline reconstruction staging file %s", staging, exc_info=True)
    return OfflineWienerResult(actual, count, output_shape, tuple(warnings))


_IPC_PREFIX = "SIM_OFFLINE_WIENER_V1:"


def _send_child_event(event: str, **payload) -> None:
    print(_IPC_PREFIX + json.dumps({"event": event, **payload}, default=str, ensure_ascii=True), flush=True)


@contextmanager
def _parent_alive(pid: int):
    """Yield non-blocking liveness check; no competing reads of child stdin."""
    if os.name != "nt":
        yield lambda: os.getppid() == pid
        return
    import ctypes
    from ctypes import wintypes

    api = ctypes.WinDLL("kernel32", use_last_error=True)
    open_process = api.OpenProcess
    open_process.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    open_process.restype = wintypes.HANDLE
    wait = api.WaitForSingleObject
    wait.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    wait.restype = wintypes.DWORD
    close = api.CloseHandle
    close.argtypes = [wintypes.HANDLE]
    close.restype = wintypes.BOOL
    handle = open_process(0x00100000, False, pid)  # SYNCHRONIZE
    if not handle:
        yield lambda: False
        return
    try:
        yield lambda: wait(handle, 0) == 0x102  # WAIT_TIMEOUT => parent running
    finally:
        close(handle)


def _child_main() -> int:
    """Interpreter child: torch must be imported by the launcher BEFORE QtCore."""
    try:
        # Read only the request, then close stdin. A concurrent blocking
        # os.read(stdin) on Windows demonstrably stalls SciPy DLL import.
        payload = json.load(sys.stdin)
        sys.stdin.close()
        source = payload["layout"]
        source["path"] = Path(source["path"])
        source["page_groups"] = tuple(tuple(group) for group in source["page_groups"])
        layout = SimInput(**source)
        config = ReconstructionConfig(**payload["config"])
        job = OfflineWienerJob(layout, config, payload["wavelength_nm"], payload["output_dir"])
        marker = Path(payload["cancel_marker"])
        with _parent_alive(int(payload["parent_pid"])) as parent_alive:
            def cancelled() -> bool:
                return marker.exists() or not marker.parent.is_dir() or not parent_alive()

            result = run_offline_wiener(
                job,
                lambda done, total: _send_child_event("progress", done=done, total=total),
                cancelled,
            )
        _send_child_event("succeeded", result=asdict(result))
        return 0
    except OfflineWienerCancelled:
        _send_child_event("cancelled")
        return 0
    except Exception as exc:
        logger.exception("Offline Wiener child failed.")
        _send_child_event("failed", error=str(exc))
        return 1


def run_offline_wiener_subprocess(
    job: OfflineWienerJob,
    progress: Callable[[int, int], None] | None,
    stop_event: threading.Event,
) -> OfflineWienerResult:
    """Hold host GPU admission until the offline child has finished."""
    def check_cancel() -> None:
        if stop_event.is_set():
            raise OfflineWienerCancelled("Offline Wiener reconstruction cancelled.")

    with reconstruction_admission(check_cancel):
        return _run_offline_child(job, progress, stop_event)


def _run_offline_child(
    job: OfflineWienerJob,
    progress: Callable[[int, int], None] | None,
    stop_event: threading.Event,
) -> OfflineWienerResult:
    """Isolate Windows torch DLL loading from a running Qt GUI.

    Child stdout is a line-delimited protocol with a unique event prefix;
    backend stdout/stderr are logged rather than interpreted as status.
    """
    if stop_event.is_set():
        raise OfflineWienerCancelled("Offline Wiener reconstruction cancelled.")
    # Private per-job filesystem cancellation control. Keeping stdin open
    # with a blocked CRT read thread causes native extension loading stalls on
    # the target Windows environment.
    with tempfile.TemporaryDirectory(prefix="sim-offline-wiener-ipc-") as control_dir:
        return _run_child_with_marker(job, progress, stop_event, Path(control_dir) / "cancel")


def _run_child_with_marker(
    job: OfflineWienerJob,
    progress: Callable[[int, int], None] | None,
    stop_event: threading.Event,
    marker: Path,
) -> OfflineWienerResult:
    argv = [
        sys.executable, "-u", "-B", "-c",
        "import torch; from sim_control.offline_wiener import _child_main; raise SystemExit(_child_main())",
    ]
    kwargs = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
    process = subprocess.Popen(
        argv, cwd=str(Path(__file__).resolve().parent.parent), stdin=subprocess.PIPE,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8", errors="replace",
        **kwargs,
    )
    assert process.stdin is not None and process.stdout is not None
    result_payload = None
    failure = None
    was_cancelled = False
    done_event = threading.Event()
    recent = deque(maxlen=20)
    payload = asdict(job)
    payload.update(cancel_marker=str(marker), parent_pid=os.getpid())

    def request_cancel() -> None:
        while not done_event.is_set():
            if stop_event.wait(0.1):
                try:
                    marker.touch(exist_ok=True)
                except OSError:
                    logger.exception("Could not signal offline Wiener cancellation.")

                return

    monitor = threading.Thread(target=request_cancel, name="offline-cancel-sender", daemon=True)
    try:
        process.stdin.write(json.dumps(payload, default=str, ensure_ascii=True) + "\n")
        process.stdin.close()  # Child reads request to EOF before running.
        monitor.start()
        for line in process.stdout:
            line = line.rstrip("\r\n")
            if not line.startswith(_IPC_PREFIX):
                recent.append(line)
                logger.debug("Offline Wiener child: %s", line)
                continue
            event = json.loads(line[len(_IPC_PREFIX):])
            kind = event.get("event")
            if kind == "progress" and progress is not None:
                progress(int(event["done"]), int(event["total"]))
            elif kind == "succeeded":
                result_payload = event["result"]
            elif kind == "failed":
                failure = event["error"]
            elif kind == "cancelled":
                was_cancelled = True
        rc = process.wait()
    finally:
        done_event.set()
        if monitor.is_alive():
            monitor.join(timeout=1)
        if not process.stdin.closed:
            try:
                process.stdin.close()
            except OSError:
                pass
        if process.poll() is None:
            try:
                marker.touch(exist_ok=True)
            except OSError:
                logger.exception("Could not signal child cancellation after IPC error.")
            process.stdout.read()
            process.wait()
        process.stdout.close()
    if was_cancelled:
        raise OfflineWienerCancelled("Offline Wiener reconstruction cancelled.")
    if failure is not None:
        raise RuntimeError(str(failure))
    if rc != 0 or result_payload is None:
        details = "\n".join(recent)
        raise RuntimeError(f"Offline Wiener child exited with code {rc}.\n{details}")
    return OfflineWienerResult(
        Path(result_payload["output_path"]),
        int(result_payload["planes"]),
        tuple(result_payload["shape"]),
        tuple(result_payload.get("warnings", [])),
    )


class OfflineWienerWorker(QObject):
    """Run in a QThread. cancel() is safe to call directly from the GUI thread."""

    progress = pyqtSignal(int, int)
    succeeded = pyqtSignal(object)
    failed = pyqtSignal(str)
    cancelled = pyqtSignal()
    finished = pyqtSignal()

    def __init__(self, job: OfflineWienerJob):
        super().__init__()
        self.job = job
        self._stop = threading.Event()

    def cancel(self) -> None:
        self._stop.set()

    @pyqtSlot()
    def run(self) -> None:
        try:
            result = run_offline_wiener_subprocess(self.job, self.progress.emit, self._stop)
        except OfflineWienerCancelled:
            self.cancelled.emit()
        except Exception as exc:
            logger.exception("Offline Wiener reconstruction failed.")
            self.failed.emit(str(exc))
        else:
            self.succeeded.emit(result)
        finally:
            self.finished.emit()

