"""Hardware-free regression checks for the capture/stability boundary."""

from __future__ import annotations

import json
import threading
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

import numpy as np
import pytest
import tifffile

from sim_control.acquisition_core import (
    ZStackAcquisitionCancelled,
    ZStackAcquisitionFailed,
    run_z_stack_acquisition,
)
from sim_control.z_scan_core import run_z_scan, ZScanCancelled
from sim_control.z_stability import ZAcquisitionPositionSettings, ZStabilitySettings, wait_for_z_stable
from sim_control.z_stack_io import SeriesWriteJob, ZStackAsyncWriter
from tests.test_z_stack_acquisition_core import _LayerSink, _Stage
from tests import test_z_stack_acquisition_core as stack_fakes
from tests.test_z_scan_focus_records import _MeasuredStage, _FocusCamera, _Daq, _zscan_kwargs


class _Clock:
    def __init__(self, stop_event=None):
        self.now = 0.0
        self.stop_event = stop_event

    def read(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds
        if self.stop_event is not None:
            self.stop_event.set()


@contextmanager
def _gate(clock):
    def wait(*args, **kwargs):
        return wait_for_z_stable(*args, clock=clock.read, sleep=clock.sleep, **kwargs)
    with mock.patch("sim_control.z_scan_core.wait_for_z_stable", side_effect=wait), \
            mock.patch("sim_control.z_scan_core.time.perf_counter", side_effect=clock.read):
        yield


def _raw_kwargs(stage, sink, *, return_enabled=False):
    kwargs = stack_fakes.ZStackAcquisitionCoreTests()._real_layer_kwargs(
        stage, sink, return_enabled=return_enabled,
    )
    kwargs["z_scan_config"].step_um = 0.1
    kwargs["z_scan_config"].stability = ZStabilitySettings(timeout_ms=200.0)
    kwargs["z_scan_config"].acquisition_position_check = ZAcquisitionPositionSettings(timeout_ms=25.0)
    return kwargs


@pytest.mark.parametrize("offset_um", [0.011, 0.1])
def test_readback_error_above_10nm_blocks_first_sim9_and_cleans_up(offset_um):
    stage, sink = _Stage(readback_offset_um=offset_um), _LayerSink()
    kwargs = _raw_kwargs(stage, sink)
    with pytest.raises(ZStackAcquisitionFailed) as caught:
        run_z_stack_acquisition(**kwargs)
    assert caught.value.partial_result.completed_layers == 0
    assert kwargs["camera"].read_positions == []
    assert sink.submissions == []
    assert kwargs["camera"].disarm_count > 0
    assert kwargs["daq"].set_low_count > 0


def test_sim9_uses_single_pre_and_post_checks_with_timing_metadata():
    stage, sink = _Stage(), _LayerSink()
    kwargs = _raw_kwargs(stage, sink)
    kwargs["camera"].get_last_hardware_timestamps = lambda: [12.0 + i * 0.05 for i in range(9)]
    result = run_z_stack_acquisition(**kwargs)
    assert result.status == "complete"
    assert len(kwargs["camera"].read_positions) == 3
    for item in sink.submissions:
        diagnostics = item["diagnostics"]
        assert diagnostics["stability"]["status"] == "not_measured"
        assert diagnostics["pre_check"]["status"] == diagnostics["post_check"]["status"] == "passed"
        assert diagnostics["pre_check"]["query_count"] == 1
        assert diagnostics["post_check"]["query_count"] == 1
        assert "samples" not in diagnostics
        assert diagnostics["frame_hardware_timestamps_s"][0] == 12.0
        assert diagnostics["anchor_z_um"] == 10.0
        assert diagnostics["direction"] == "center_down"
        assert diagnostics["time_basis"] == diagnostics["daq_call_time_basis"] == "time.perf_counter"
        assert (diagnostics["move_start_monotonic_s"] <= diagnostics["move_complete_monotonic_s"]
                <= diagnostics["pre_check"]["started_monotonic_s"]
                <= diagnostics["pre_check"]["finished_monotonic_s"]
                <= diagnostics["daq_call_started_monotonic_s"]
                <= diagnostics["daq_call_finished_monotonic_s"]
                <= diagnostics["post_check"]["started_monotonic_s"]
                <= diagnostics["post_check"]["finished_monotonic_s"])


def test_cancel_during_wait_prevents_capture():
    stop = threading.Event()
    stage, sink = _Stage(), _LayerSink()
    kwargs = _raw_kwargs(stage, sink)
    kwargs["stop_event"] = stop
    move = stage.move_z_um
    def move_then_cancel(target):
        move(target)
        stop.set()
    stage.move_z_um = move_then_cancel
    with pytest.raises(ZStackAcquisitionCancelled):
        run_z_stack_acquisition(**kwargs)
    assert kwargs["camera"].read_positions == []
    assert sink.submissions == []


def test_return_position_error_keeps_completed_layers_but_reports_failure():
    class ReturnErrorStage(_Stage):
        def move_z_um(self, target):
            super().move_z_um(target)
            if len(self.moves) == 4:
                self.position_um += 0.1
    stage, sink = ReturnErrorStage(), _LayerSink()
    result = run_z_stack_acquisition(**_raw_kwargs(stage, sink, return_enabled=True))
    assert result.status == "complete"
    assert result.completed_layers == 3
    assert len(sink.submissions) == 3
    assert not result.return_outcome.succeeded
    assert result.return_outcome.position_check["pre_check"]["status"] == "timeout"


def test_invalid_stability_config_is_rejected_before_motion():
    stage, sink = _Stage(), _LayerSink()
    kwargs = _raw_kwargs(stage, sink)
    kwargs["z_scan_config"].stability = replace(ZStabilitySettings(), timeout_ms=float("nan"))
    with pytest.raises(ValueError):
        run_z_stack_acquisition(**kwargs)
    assert stage.moves == []


def test_autofocus_wait_cancellation_cleans_up_without_an_image():
    stop = threading.Event()
    stage = _MeasuredStage(offset_um=0)
    camera, daq = _FocusCamera(stage), _Daq()
    with _gate(_Clock(stop)), pytest.raises(ZScanCancelled):
        run_z_scan(**_zscan_kwargs(stage, camera, daq), stop_event=stop)
    assert camera.read_count == 0
    assert daq.low_count > 0


def test_writer_owns_and_persists_stability_and_timestamp_semantics():
    diagnostics = {"stability": {"status": "stable", "samples": [{"position_um": 1.0}]},
                   "frame_hardware_timestamps_s": [10.0 + i for i in range(9)]}
    with TemporaryDirectory() as directory:
        output = Path(directory) / "trace.tif"
        writer = ZStackAsyncWriter()
        try:
            writer.begin_job(SeriesWriteJob("trace", "zstack", output, 1, (4, 5), 488, 50000, "formal"))
            writer.submit_z_layer(0, np.zeros((9, 4, 5), dtype=np.uint16), 1.0, 1.0, "z0", diagnostics=diagnostics)
            diagnostics["stability"]["samples"][0]["position_um"] = 99.0
            result = writer.finalize("complete")
            assert result.outcome == "complete"
        finally:
            writer.shutdown()
        with tifffile.TiffFile(output) as tif:
            for page in tif.pages:
                metadata = json.loads(page.description)
                assert metadata["timestamp_kind"] == "layer_submission_utc"
                assert "samples" not in metadata["z_diagnostics"]["stability"]
                assert len(metadata["z_diagnostics"]["frame_hardware_timestamps_s"]) == 9
