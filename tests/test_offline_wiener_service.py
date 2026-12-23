"""Offline Wiener service tests; no GPU, hardware or persisted config required."""
from __future__ import annotations

import hashlib
import json
import threading

import numpy as np
import pytest
import tifffile

from sim_control.models import ReconstructionConfig
from sim_control.offline_sim_input import SimInput
from sim_control.offline_wiener import (
    OfflineWienerCancelled, OfflineWienerJob, run_offline_wiener,
    run_offline_wiener_subprocess,
)
from sim_control.sim_reconstruction import reconstruction_admission


def _job(tmp_path, *, groups=1, phase_major=False):
    source = tmp_path / "raw.tif"
    shape = (groups * 9, 4, 6)
    data = np.broadcast_to(np.arange(groups * 9, dtype=np.uint16)[:, None, None], shape).copy()
    tifffile.imwrite(source, data, photometric="minisblack")
    otf = tmp_path / "otf.tif"
    tifffile.imwrite(otf, np.ones((8, 8), np.float32), photometric="minisblack")
    stat = source.stat()
    page_groups = tuple(
        tuple(p * groups + z if phase_major else z * 9 + p for p in range(9))
        for z in range(groups)
    )
    layout = SimInput(
        source, page_groups, 4, 6, "YX" if groups == 1 else "ZYX",
        {"source_size": stat.st_size, "source_mtime_ns": stat.st_mtime_ns},
        561, 108.0, 0.79, 0.3,
    )
    config = ReconstructionConfig(otf_561_path=str(otf), device="cpu",
                                  pixel_size_nm=108.0, excitation_na=0.79)
    return OfflineWienerJob(layout, config, 561)


class FakeWarm:
    def __init__(self):
        self.calls = []

    def reconstruct(self, stack, **kwargs):
        self.calls.append((stack[:, 0, 0].tolist(), kwargs))
        result = np.full((1, 8, 12), stack[0, 0, 0] + 0.125, np.float32)
        return {"reconstruction": result, "metadata": {"c6": [0.5], "angle6": [0], "R2_angles": [1]}}


@pytest.mark.parametrize("groups,phase_major", [(1, False), (3, False), (3, True)])
def test_service_mapping_streaming_metadata_and_collisions(tmp_path, groups, phase_major):
    job = _job(tmp_path, groups=groups, phase_major=phase_major)
    baseline_hash = hashlib.sha256(job.layout.path.read_bytes()).hexdigest()
    fake = FakeWarm()
    progress = []
    out = run_offline_wiener(job, lambda i, n: progress.append((i, n)),
                             reconstructor_factory=lambda **_: fake)
    assert out.planes == groups
    assert [indices for indices, _ in fake.calls] == [list(x) for x in job.layout.page_groups]
    assert progress == [(i, groups) for i in range(groups + 1)]
    assert fake.calls[0][1]["pixel_size_nm"] == 108.0
    with tifffile.TiffFile(out.output_path) as tf:
        assert tf.series[0].axes == job.layout.axes
        assert len(tf.pages) == groups
        assert tf.pages[0].dtype == np.float32
        meta = json.loads(tf.pages[0].description)
        assert meta["source_page_groups_zero_based"] == [list(x) for x in job.layout.page_groups]
        assert meta["pixel_size_nm"] == 54
        assert len(meta["group_estimates"]) == groups
        assert tf.pages[-1].asarray()[0, 0] == job.layout.page_groups[-1][0] + 0.125
        if groups > 1:
            assert meta["spacing"] == 0.3
    original_output = out.output_path.read_bytes()
    out2 = run_offline_wiener(job, reconstructor_factory=lambda **_: FakeWarm())
    assert out2.output_path != out.output_path
    assert out.output_path.read_bytes() == original_output
    assert hashlib.sha256(job.layout.path.read_bytes()).hexdigest() == baseline_hash
    assert not list(tmp_path.glob(".sim-wiener-*"))


def test_cancel_after_first_group_never_publishes(tmp_path):
    job = _job(tmp_path, groups=3)
    stop = threading.Event()

    def progress(i, n):
        if i == 1:
            stop.set()
    with pytest.raises(OfflineWienerCancelled):
        run_offline_wiener(job, progress, stop.is_set, lambda **_: FakeWarm())
    assert not list(tmp_path.glob("*_Wiener*.tif"))
    assert not list(tmp_path.glob(".sim-wiener-*"))


def test_backend_error_or_nonfinite_is_atomic(tmp_path):
    job = _job(tmp_path, groups=2)

    class Bad(FakeWarm):
        def reconstruct(self, stack, **kwargs):
            result = super().reconstruct(stack, **kwargs)
            if len(self.calls) == 2:
                result["reconstruction"][0, 0, 0] = np.nan
            return result

    with pytest.raises(RuntimeError, match=r"SIM group 2/2.*non-finite"):
        run_offline_wiener(job, reconstructor_factory=lambda **_: Bad())
    assert not list(tmp_path.glob("*_Wiener*.tif"))
    assert not list(tmp_path.glob(".sim-wiener-*"))


def test_estimates_saved_and_warn_or_reject(tmp_path):
    job = _job(tmp_path)

    class Low(FakeWarm):
        def reconstruct(self, stack, **kwargs):
            result = super().reconstruct(stack, **kwargs)
            result["metadata"]["c6"] = [0.04]
            result["metadata"]["R2_angles"] = [0.08]
            return result

    out = run_offline_wiener(job, reconstructor_factory=lambda **_: Low())
    assert len(out.warnings) == 2
    with tifffile.TiffFile(out.output_path) as tf:
        meta = json.loads(tf.pages[0].description)
    assert meta["group_estimates"][0]["R2_angles"] == [0.08]
    assert meta["warnings"] == list(out.warnings)


def test_multipage_otf_and_changed_source_rejected(tmp_path):
    job = _job(tmp_path)
    tifffile.imwrite(job.config.otf_561_path, np.ones((2, 8, 8), np.float32),
                     photometric="minisblack")
    with pytest.raises(ValueError, match="exactly one 2D"):
        run_offline_wiener(job, reconstructor_factory=lambda **_: FakeWarm())
    with job.layout.path.open("ab") as f:
        f.write(b"new bytes")
    with pytest.raises(ValueError, match="changed since"):
        run_offline_wiener(job, reconstructor_factory=lambda **_: FakeWarm())


def test_host_admission_cancel_while_online_busy(tmp_path, monkeypatch):
    job = _job(tmp_path)
    stop = threading.Event()
    entered = threading.Event()
    exceptions = []

    def fail_to_launch(*args):
        entered.set()
        raise AssertionError("Child must not launch while host admission is held.")

    monkeypatch.setattr("sim_control.offline_wiener._run_offline_child", fail_to_launch)

    def offline():
        try:
            run_offline_wiener_subprocess(job, None, stop)
        except Exception as exc:
            exceptions.append(exc)

    with reconstruction_admission():
        thread = threading.Thread(target=offline)
        thread.start()
        stop.set()
        thread.join(timeout=3)
        assert not thread.is_alive()
    assert not entered.is_set()
    assert len(exceptions) == 1 and isinstance(exceptions[0], OfflineWienerCancelled)


def test_child_protocol_cooperative_cancellation(tmp_path, monkeypatch):
    """Actual child Python + IPC, injecting only the expensive GPU operation."""
    import subprocess
    from sim_control import offline_wiener
    job = _job(tmp_path)
    real_popen = subprocess.Popen
    fake_child = """
from sim_control import offline_wiener as ow
import time
def fake(job, progress, cancelled):
    progress(0, len(job.layout.page_groups))
    for _ in range(400):
        if cancelled():
            raise ow.OfflineWienerCancelled()
        time.sleep(.01)
    raise AssertionError('Cancellation was not delivered')
ow.run_offline_wiener = fake
raise SystemExit(ow._child_main())
"""

    def factory(argv, **kwargs):
        return real_popen([*argv[:-1], fake_child], **kwargs)

    monkeypatch.setattr(offline_wiener.subprocess, "Popen", factory)
    stop = threading.Event()

    def progress(done, total):
        assert (done, total) == (0, 1)
        stop.set()

    with pytest.raises(OfflineWienerCancelled):
        run_offline_wiener_subprocess(job, progress, stop)
    assert not list(tmp_path.glob("*Wiener*"))


@pytest.mark.skipif(
    __import__("os").environ.get("SIM_RUN_TORCH_IPC_TEST") != "1",
    reason="Opt-in dependency smoke test: imports the real Torch+SciPy backend in child, no GPU work",
)
def test_real_backend_import_in_child_without_stdin_deadlock(tmp_path, monkeypatch):
    """Regression for Windows native DLL import hanging with a blocked CRT stdin reader."""
    import subprocess
    from sim_control import offline_wiener

    job = _job(tmp_path)
    real_popen = subprocess.Popen
    fake_child = """
import faulthandler
faulthandler.dump_traceback_later(60, exit=True)
import torch
from sim_control import offline_wiener as ow
from sim_control.sim_reconstruction import _load_backend
def fake(job, progress, cancelled):
    progress(0, 1)
    _load_backend()
    assert not cancelled()
    return ow.OfflineWienerResult(job.layout.path, 1, (8,12))
ow.run_offline_wiener = fake
raise SystemExit(ow._child_main())
"""

    def factory(argv, **kwargs):
        return real_popen([*argv[:-1], fake_child], **kwargs)

    monkeypatch.setattr(offline_wiener.subprocess, "Popen", factory)
    result = run_offline_wiener_subprocess(job, None, threading.Event())
    assert result.shape == (8, 12)

