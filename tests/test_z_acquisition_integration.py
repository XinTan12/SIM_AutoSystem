"""End-to-end simulated formal Z capture, including real reader-thread races."""

from __future__ import annotations

import copy
import threading
import time
from types import SimpleNamespace

import numpy as np
import pytest

from sim_control.acquisition_core import (
    AcquisitionCancelled, ZStackAcquisitionCancelled, ZStackAcquisitionFailed,
    run_single_acquisition, run_z_stack_acquisition,
)
from sim_control.models import DaqLineConfig, PatternPreparationResult, SimTaskConfig, ZScanConfig
from sim_control.stage_adapter import SimulatedZStageAdapter
from sim_control.z_stability import ZAcquisitionPositionSettings


class RecordSink:
    def __init__(self):
        self.records = []

    def check_health(self):
        pass

    def submit_record(self, record):
        self.records.append(copy.deepcopy(record))


class LayerSink:
    def __init__(self):
        self.layers = []

    def check_health(self):
        pass

    def submit_z_layer(self, **layer):
        self.layers.append(layer)


class Stage:
    is_connected = True

    def __init__(self):
        self.position = 5.0
        self.offset = 0.0
        self.moves = []
        self.queries = []
        self.drift_read = threading.Event()
        self.fail_reads = False

    def get_position_um(self):
        if self.fail_reads:
            raise RuntimeError("SDK read failed during imaging")
        value = self.position + self.offset
        self.queries.append((time.perf_counter(), value, threading.get_ident()))
        if self.offset:
            self.drift_read.set()
        return value

    def get_z_ranges_um(self):
        return 0.0, 10.0

    def move_z_um(self, target):
        self.moves.append(float(target))
        self.position = float(target)
        self.offset = 0.0


class Camera:
    def __init__(self, stage, *, post_drift=False, cancel_after_frames=None):
        self.stage = stage
        self.post_drift = post_drift
        self.cancel_after_frames = cancel_after_frames
        self.arms = []
        self.disarmed = False
        self.configs = []

    def apply_config(self, config):
        self.configs.append(config.exposure_us)

    def arm(self, frame_count):
        self.arms.append((frame_count, time.perf_counter()))

    def disarm(self):
        self.disarmed = True

    def read_frame_sequence(self, frame_count, **kwargs):
        array = np.arange(frame_count * 20, dtype=np.uint16).reshape(frame_count, 4, 5)
        if self.post_drift:
            self.stage.offset = .03
        if self.cancel_after_frames:
            self.cancel_after_frames.set()
        return array, list(map(float, range(frame_count)))


class Daq:
    def __init__(self, stage, *, drift=False, fail_monitor=False):
        self.stage = stage
        self.drift = drift
        self.fail_monitor = fail_monitor
        self.low = False

    def play_waveform(self, device, plan, stop_event=None):
        if self.drift:
            self.stage.drift_read.clear()
            self.stage.offset = .03
            assert self.stage.drift_read.wait(.5), "Z reader did not run concurrently with DAQ"
            self.stage.offset = 0.0
        if self.fail_monitor:
            self.stage.fail_reads = True
            deadline = time.perf_counter() + .5
            while not stop_event.is_set() and time.perf_counter() < deadline:
                time.sleep(.001)
            assert stop_event.is_set(), "SDK failure did not request DAQ cancellation"
            self.stage.fail_reads = False
            raise RuntimeError("DAQ stopped by monitor")

    def set_all_low(self, device):
        self.low = True


def stack_kwargs(stage, camera, daq, layers, records, **config_options):
    config = ZScanConfig(enabled=True, select_focus_plane=False, direction="positive_z",
                         step_um=.1, num_steps=2, return_to_initial_z=False)
    for key, value in config_options.items():
        setattr(config, key, value)
    config.acquisition_position_check = ZAcquisitionPositionSettings(timeout_ms=25)
    return dict(task=SimTaskConfig(), daq_config=DaqLineConfig(),
                pattern_result=PatternPreparationResult(pattern_files=["formal"] * 9),
                camera=camera, slm=SimpleNamespace(activate_prepared_patterns=lambda: None),
                daq=daq, stage_adapter=stage, z_scan_config=config,
                layer_sink=layers, position_record_sink=records)


def assert_no_samples(value):
    if isinstance(value, dict):
        assert "samples" not in value
        for item in value.values():
            assert_no_samples(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            assert_no_samples(item)


@pytest.mark.parametrize("direction,expected", [
    ("positive_z", [5., 5.1, 5.2]), ("negative_z", [5., 4.9, 4.8]),
    ("center", [4.9, 5., 5.1]), ("center_down", [5.1, 5., 4.9]),
])
def test_real_capture_reader_monitors_drift_and_checks_again_after_all_frames(direction, expected):
    stage, layers, records = Stage(), LayerSink(), RecordSink()
    camera, daq = Camera(stage), Daq(stage, drift=True)
    result = run_z_stack_acquisition(**stack_kwargs(stage, camera, daq, layers, records, direction=direction))
    assert result.status == "complete"
    assert stage.moves == pytest.approx(expected)
    assert len(layers.layers) == len(records.records) == 3
    for record, layer, arm in zip(records.records, layers.layers, camera.arms):
        assert record["images_complete"] and record["frame_count"] == 9
        assert record["pre_check"]["status"] == record["post_check"]["status"] == "passed"
        pre_end = record["pre_check"]["finished_monotonic_s"]
        post_start = record["post_check"]["started_monotonic_s"]
        assert pre_end <= arm[1] < post_start
        assert any(sample["phase"] == "capture" and not sample["within_tolerance"]
                   for sample in record["samples"])
        assert record["post_check"]["first_query_started_monotonic_s"] >= post_start
        assert_no_samples(layer["diagnostics"])


@pytest.mark.parametrize("return_enabled", [False, True])
def test_post_failure_preserves_complete_layer_and_stops_following_moves(return_enabled):
    stage, layers, records = Stage(), LayerSink(), RecordSink()
    camera, daq = Camera(stage, post_drift=True), Daq(stage)
    with pytest.raises(ZStackAcquisitionFailed) as caught:
        run_z_stack_acquisition(**stack_kwargs(stage, camera, daq, layers, records,
                                              return_to_initial_z=return_enabled))
    assert caught.value.partial_result.completed_layers == 1
    assert len(layers.layers) == 1 and layers.layers[0]["frames"].shape == (9, 4, 5)
    assert records.records[0]["post_check"]["status"] == "timeout"
    assert records.records[0]["images_complete"]
    assert len(stage.moves) == 1 + int(return_enabled)
    if return_enabled:
        assert records.records[-1]["capture_kind"] == "return"
        assert caught.value.partial_result.return_outcome.succeeded
    assert camera.disarmed and daq.low


def test_cancel_after_frame_return_preserves_image_but_never_moves_on():
    stop = threading.Event()
    stage, layers, records = Stage(), LayerSink(), RecordSink()
    camera, daq = Camera(stage, cancel_after_frames=stop), Daq(stage)
    with pytest.raises(ZStackAcquisitionCancelled) as caught:
        run_z_stack_acquisition(**stack_kwargs(stage, camera, daq, layers, records), stop_event=stop)
    assert caught.value.partial_result.completed_layers == len(layers.layers) == 1
    assert len(stage.moves) == 1
    assert records.records[0]["images_complete"]
    assert records.records[0]["status"] == "cancelled"


def test_monitor_sdk_error_requests_capture_stop_and_is_reported_as_failure():
    stage, layers, records = Stage(), LayerSink(), RecordSink()
    camera, daq = Camera(stage), Daq(stage, fail_monitor=True)
    with pytest.raises(ZStackAcquisitionFailed, match="SDK read failed"):
        run_z_stack_acquisition(**stack_kwargs(stage, camera, daq, layers, records))
    assert layers.layers == [] and len(stage.moves) == 1
    assert records.records[0]["status"] == "failed"
    assert daq.low and camera.disarmed


@pytest.mark.parametrize("sdk_failure", [False, True])
def test_cancel_during_blocked_capture_read_waits_and_prefers_late_sdk_failure(sdk_failure):
    entered, release, sampling = threading.Event(), threading.Event(), threading.Event()
    stop = threading.Event()

    class BlockedStage(Stage):
        def get_position_um(self):
            if sampling.is_set():
                entered.set()
                assert release.wait(2)
                sampling.clear()
                if sdk_failure:
                    raise RuntimeError("late SDK read error")
            return super().get_position_um()

    stage, layers, records = BlockedStage(), LayerSink(), RecordSink()
    camera, daq = Camera(stage), Daq(stage)

    def cancel_while_query_is_blocked(*args, **kwargs):
        sampling.set()
        assert entered.wait(1)
        stop.set()
        raise RuntimeError("capture stopped")

    daq.play_waveform = cancel_while_query_is_blocked
    outcome = []

    def run():
        try:
            run_z_stack_acquisition(**stack_kwargs(stage, camera, daq, layers, records,
                                                   return_to_initial_z=True), stop_event=stop)
        except Exception as error:
            outcome.append(error)

    worker = threading.Thread(target=run)
    worker.start()
    try:
        assert entered.wait(1)
        deadline = time.perf_counter() + 1
        while not daq.low and time.perf_counter() < deadline:
            time.sleep(.001)
        assert daq.low and camera.disarmed
        assert worker.is_alive()
        assert len(stage.moves) == 1, "Return overlapped an in-flight Z query"
    finally:
        release.set()
        worker.join(2)
    assert not worker.is_alive()
    assert len(stage.moves) == 2
    assert len(outcome) == 1
    if sdk_failure:
        assert isinstance(outcome[0], ZStackAcquisitionFailed)
        assert "late SDK read error" in str(outcome[0])
        assert records.records[0]["status"] == "failed"
    else:
        assert isinstance(outcome[0], ZStackAcquisitionCancelled)
        assert records.records[0]["status"] == "cancelled"


def autofocus_kwargs(stage, camera, daq, records, *, stop_event=None):
    slm = SimpleNamespace(activate_prepared_patterns=lambda: None,
                          select_running_order=lambda index: None)
    config = ZScanConfig(enabled=True, select_focus_plane=True, direction="positive_z",
                         step_um=.1, num_steps=1, return_to_initial_z=True)
    config.acquisition_position_check = ZAcquisitionPositionSettings(timeout_ms=25)
    return dict(task=SimTaskConfig(), daq_config=DaqLineConfig(),
                pattern_result=PatternPreparationResult(pattern_files=["formal"] * 9,
                    metadata={"mode": "running_order", "running_order_index": 1}),
                z_scan_pattern_result=PatternPreparationResult(), camera=camera, slm=slm,
                daq=daq, stage_adapter=stage, z_scan_config=config,
                position_record_sink=records, stop_event=stop_event)


def test_autofocus_records_prescan_best_sim9_and_return_without_focus_image_diagnostics():
    stage, records = Stage(), RecordSink()
    camera, daq = Camera(stage), Daq(stage, drift=True)
    batch = run_single_acquisition(**autofocus_kwargs(stage, camera, daq, records))
    assert batch.stack.shape == (9, 4, 5)
    assert [record["capture_kind"] for record in records.records] == [
        "focus_prescan", "focus_prescan", "best_focus_sim9", "return"]
    assert [arm[0] for arm in camera.arms] == [1, 1, 9]
    assert all(record["post_check"]["status"] == "passed" for record in records.records[:-1])
    assert_no_samples(batch.metadata)
    assert batch.metadata["z_scan"]["return_outcome"]["succeeded"]


@pytest.mark.parametrize("final_low_ok", [True, False])
def test_autofocus_does_not_reuse_earlier_low_confirmation_for_final_sim9(final_low_ok):
    stage, records = Stage(), RecordSink()
    camera, daq = Camera(stage), Daq(stage)
    low, attempts = daq.set_all_low, []

    def record_low(device):
        after_formal_run = bool(camera.arms and camera.arms[-1][0] == 9)
        attempts.append(after_formal_run)
        if after_formal_run and not final_low_ok:
            raise OSError("injected final SIM9 low-write failure")
        low(device)

    daq.set_all_low = record_low
    batch = run_single_acquisition(**autofocus_kwargs(stage, camera, daq, records))
    assert batch.stack.shape == (9, 4, 5)  # The existing image/save contract is unchanged.
    assert attempts[-2:] == [False, True]
    assert batch.metadata["daq_port_low_confirmed"] is final_low_ok


def test_best_sim9_post_failure_carries_complete_batch_for_save_only_path():
    stage, records = Stage(), RecordSink()
    camera, daq = Camera(stage), Daq(stage)
    original = camera.read_frame_sequence

    def fail_final_post(frame_count, **kwargs):
        result = original(frame_count, **kwargs)
        if frame_count == 9:
            stage.offset = .03
        return result

    camera.read_frame_sequence = fail_final_post
    with pytest.raises(Exception, match="(timed out|timeout|within)") as caught:
        run_single_acquisition(**autofocus_kwargs(stage, camera, daq, records))
    batch = caught.value.completed_batch
    assert batch.stack.shape == (9, 4, 5)
    assert records.records[-2]["post_check"]["status"] == "timeout"
    assert records.records[-1]["capture_kind"] == "return"
    assert_no_samples(batch.metadata)


def test_real_simulated_session_is_released_after_autofocus_and_return():
    stage = SimulatedZStageAdapter(start_um=5, min_um=0, max_um=10)
    stage.connect()
    camera, records = Camera(stage), RecordSink()
    daq = SimpleNamespace(play_waveform=lambda *args, **kwargs: None,
                          set_all_low=lambda *args: None)
    batch = run_single_acquisition(**autofocus_kwargs(stage, camera, daq, records))
    assert batch.stack.shape[0] == 9
    assert not stage.position_session_active
    assert stage.get_position_um() == 5


def test_focus_disarm_error_still_lowers_daq_before_waiting_for_blocked_z_read():
    entered, release, sampling = threading.Event(), threading.Event(), threading.Event()
    stop = threading.Event()

    class BlockedStage(Stage):
        def get_position_um(self):
            if sampling.is_set():
                entered.set()
                assert release.wait(2)
                sampling.clear()
            return super().get_position_um()

    stage, records = BlockedStage(), RecordSink()
    camera, daq = Camera(stage), Daq(stage)

    def fail_disarm():
        camera.disarmed = True
        raise RuntimeError("disarm failed")

    def cancel_capture(*args, **kwargs):
        sampling.set()
        assert entered.wait(1)
        stop.set()
        raise RuntimeError("capture stopped")

    camera.disarm = fail_disarm
    daq.play_waveform = cancel_capture
    errors = []

    def run():
        try:
            run_single_acquisition(**autofocus_kwargs(stage, camera, daq, records,
                                                      stop_event=stop))
        except Exception as error:
            errors.append(error)

    worker = threading.Thread(target=run)
    worker.start()
    try:
        assert entered.wait(1)
        deadline = time.perf_counter() + 1
        while not daq.low and time.perf_counter() < deadline:
            time.sleep(.001)
        assert daq.low and camera.disarmed
        assert worker.is_alive()
        assert len(stage.moves) == 1, "Return must wait for the in-flight SDK read"
    finally:
        release.set()
        worker.join(2)
    assert not worker.is_alive()
    assert errors and len(stage.moves) == 2
    assert records.records[-1]["capture_kind"] == "return"
