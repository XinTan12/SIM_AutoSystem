from __future__ import annotations

import threading
import time

import pytest

from sim_control.errors import HardwareError
from sim_control.stage_adapter import SimulatedZStageAdapter
from sim_control.z_acquisition_monitor import ZAcquisitionMonitor
from sim_control.z_scan_core import ZScanCancelled
from sim_control.z_stability import ZAcquisitionPositionSettings, validate_z_acquisition_position_settings


class Stage:
    def __init__(self):
        self.position = 0.0
        self.reads = []
        self.moves = []
        self.on_read = None
        self.on_move = None
        self.in_move = False
        self.in_read = False
        self.is_connected = True

    def get_z_ranges_um(self):
        return -100., 100.

    def get_position_um(self):
        assert not self.in_read and not self.in_move
        self.in_read = True
        try:
            value = self.on_read() if self.on_read is not None else self.position
            self.reads.append((time.perf_counter(), value))
            return value
        finally:
            self.in_read = False

    def move_z_um(self, target):
        assert not self.in_read and not self.in_move
        self.in_move = True
        try:
            if self.on_move:
                self.on_move()
            self.position = target
            self.moves.append(target)
        finally:
            self.in_move = False


class Sink:
    def __init__(self):
        self.records = []
        self.failure = None

    def check_health(self):
        if self.failure:
            raise self.failure

    def submit_record(self, record):
        self.check_health()
        self.records.append(record)


def make_monitor(stage=None, sink=None, **kwargs):
    return ZAcquisitionMonitor(stage or Stage(), ZAcquisitionPositionSettings(timeout_ms=50),
                               task_id="test", targets_um=[0, .1, .2], record_sink=sink, **kwargs)


@pytest.mark.parametrize("offset", [-.01, 0., .01])
def test_single_boundary_read_releases_without_stability_window(offset):
    stage, sink = Stage(), Sink()
    stage.on_read = lambda: stage.position + offset
    with make_monitor(stage, sink) as monitor:
        result = monitor.move_and_check(.1, capture_kind="sim9", plane_index=0)
        assert result["pre_check"]["query_count"] == 1
        assert result["pre_check"]["status"] == "passed"
        assert result["stability"]["status"] == "not_measured"
        assert "samples" not in result
        monitor.finish_record()
    assert len(sink.records[0]["samples"]) == 1
    sample = sink.records[0]["samples"][0]
    assert sample["read_started_monotonic_s"] >= sink.records[0]["move"]["finished_monotonic_s"]


def test_failed_first_read_retries_with_query_start_period():
    stage, sink = Stage(), Sink()
    values = iter([.0, .1])
    stage.on_read = lambda: next(values)
    with make_monitor(stage, sink) as monitor:
        summary = monitor.move_and_check(.1, capture_kind="sim9")
        monitor.finish_record()
    assert summary["pre_check"]["query_count"] == 2
    first, second = sink.records[0]["samples"]
    assert second["read_started_monotonic_s"] - first["read_started_monotonic_s"] >= .001
    assert first["within_tolerance"] is False
    assert second["within_tolerance"] is True


def test_readback_runs_during_capture_and_drift_does_not_abort():
    stage, sink = Stage(), Sink()
    read = threading.Event()
    with make_monitor(stage, sink) as monitor:
        monitor.move_and_check(.1, capture_kind="sim9")
        def drifting_read():
            read.set()
            return .12
        stage.on_read = drifting_read
        monitor.start_capture()
        assert read.wait(1)
        monitor.check_health()
        stage.on_read = lambda: .1
        monitor.complete_capture(9)
        summary = monitor.finish_record()
    assert summary["images_complete"] and summary["frame_count"] == 9
    assert summary["capture_stats"]["out_of_tolerance_count"] >= 1
    assert summary["post_check"]["status"] == "passed"
    assert sink.records[0]["samples"][-1]["phase"] == "post_check"


def test_inflight_capture_read_cannot_pass_post_check():
    stage, sink = Stage(), Sink()
    began, release = threading.Event(), threading.Event()
    with make_monitor(stage, sink) as monitor:
        monitor.move_and_check(.1, capture_kind="sim9")
        def blocked_capture_read():
            began.set()
            assert release.wait(1)
            return .1
        stage.on_read = blocked_capture_read
        monitor.start_capture()
        assert began.wait(1)
        timer = threading.Timer(.005, release.set)
        timer.start()
        monitor.complete_capture(9)
        timer.join()
        monitor.finish_record()
    samples = sink.records[0]["samples"]
    capture = next(item for item in samples if item["phase"] == "capture")
    post = next(item for item in samples if item["phase"] == "post_check")
    boundary = sink.records[0]["events"]["images_validated_monotonic_s"]
    assert capture["read_started_monotonic_s"] < boundary < capture["read_finished_monotonic_s"]
    assert capture["position_check_attempted"] is False
    assert post["read_started_monotonic_s"] >= boundary


def test_slow_query_returning_after_deadline_cannot_pass():
    stage, sink = Stage(), Sink()
    def slow_read():
        time.sleep(.015)
        return .1
    stage.on_read = slow_read
    monitor = ZAcquisitionMonitor(stage, ZAcquisitionPositionSettings(timeout_ms=5),
                                  task_id="test", targets_um=[.1], record_sink=sink)
    with pytest.raises(HardwareError, match="timed out"):
        with monitor:
            monitor.move_and_check(.1, capture_kind="sim9")
    assert sink.records[0]["pre_check"]["status"] == "timeout"
    assert sink.records[0]["pre_check"]["passed_query_index"] is None
    assert stage.moves == [.1]


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), 101, None])
def test_invalid_readback_stops_and_preserves_failure(bad):
    stage, sink = Stage(), Sink()
    stage.on_read = lambda: bad
    with pytest.raises(HardwareError):
        with make_monitor(stage, sink) as monitor:
            monitor.move_and_check(.1, capture_kind="sim9")
    assert sink.records[0]["status"] == "failed"
    assert sink.records[0]["samples"][0]["error"]


def test_sdk_error_takes_priority_over_user_cancellation():
    stage, sink, stop = Stage(), Sink(), threading.Event()
    def failed_read():
        stop.set()
        raise RuntimeError("SDK failed")
    stage.on_read = failed_read
    with pytest.raises(HardwareError, match="SDK failed"):
        with make_monitor(stage, sink, stop_event=stop) as monitor:
            monitor.move_and_check(.1, capture_kind="sim9")


def test_post_capture_cancel_keeps_complete_image_marker():
    stage, sink, stop = Stage(), Sink(), threading.Event()
    with pytest.raises(ZScanCancelled):
        with make_monitor(stage, sink, stop_event=stop) as monitor:
            monitor.move_and_check(.1, capture_kind="sim9")
            monitor.start_capture()
            stop.set()
            monitor.complete_capture(9)
    record = sink.records[0]
    assert record["images_complete"] and record["frame_count"] == 9
    assert record["status"] == "cancelled"


def test_cancel_while_sdk_blocked_waits_then_preserves_sdk_error_priority():
    stage, sink, stop = Stage(), Sink(), threading.Event()
    began, release = threading.Event(), threading.Event()
    def blocked_failure():
        began.set()
        assert release.wait(1)
        raise RuntimeError("blocked SDK failed")
    stage.on_read = blocked_failure
    def cancel_then_release():
        assert began.wait(1)
        stop.set()
        time.sleep(.02)
        assert stage.in_read
        release.set()
    helper = threading.Thread(target=cancel_then_release)
    helper.start()
    with pytest.raises(HardwareError, match="blocked SDK failed"):
        with make_monitor(stage, sink, stop_event=stop) as monitor:
            monitor.move_and_check(.1, capture_kind="sim9")
    helper.join(1)
    assert not stage.in_read
    assert sink.records[0]["status"] == "failed"
    assert sink.records[0]["pre_check"]["status"] == "failed"


def test_pause_waits_for_read_before_next_move():
    stage, sink = Stage(), Sink()
    began, release = threading.Event(), threading.Event()
    with make_monitor(stage, sink) as monitor:
        monitor.move_and_check(.1, capture_kind="sim9")
        def blocked_read():
            began.set()
            assert release.wait(1)
            return .1
        stage.on_read = blocked_read
        monitor.start_capture()
        assert began.wait(1)
        timer = threading.Timer(.005, release.set)
        timer.start()
        monitor.finish_record("failed", "cancelled acquisition")
        timer.join()
        stage.on_read = None
        monitor.move_and_check(.2, capture_kind="sim9")
        monitor.finish_record()
    assert stage.moves == [.1, .2]


def test_sample_capacity_is_fatal_and_no_silent_drop():
    stage, sink = Stage(), Sink()
    with make_monitor(stage, sink, max_samples_per_record=2) as monitor:
        monitor.move_and_check(.1, capture_kind="sim9")
        monitor.start_capture()
        assert monitor.combined_stop_event.wait(1)
        with pytest.raises(HardwareError, match="capacity"):
            monitor.check_health()
        monitor.finish_record("failed", "capacity")
    assert len(sink.records[0]["samples"]) == 2


def test_return_can_ignore_cancel_and_writer_failure_but_uses_gate():
    stage, sink, stop = Stage(), Sink(), threading.Event()
    with make_monitor(stage, sink, stop_event=stop) as monitor:
        monitor.move_and_check(.1, capture_kind="sim9")
        monitor.finish_record()
        stop.set()
        sink.failure = OSError("disk failed")
        summary = monitor.move_and_check(0., capture_kind="return", ignore_cancel=True, ignore_sink_failure=True)
        assert summary["pre_check"]["status"] == "passed"
        monitor.finish_record()
        assert len(monitor.unsaved_records) == 1
    assert stage.moves == [.1, 0.]


def test_writer_failure_cannot_be_silently_ignored():
    stage, sink = Stage(), Sink()
    monitor = make_monitor(stage, sink)
    with pytest.raises(HardwareError, match="disk failed"):
        with monitor:
            monitor.move_and_check(.1, capture_kind="sim9")
            sink.failure = OSError("disk failed")
            monitor.finish_record()
    assert len(monitor.unsaved_records) == 1


def test_final_handoff_includes_sdk_metadata_and_rejected_records():
    stage, sink = Stage(), Sink()
    received = {}
    sink.update_run_metadata = lambda metadata: received.update(metadata=metadata)
    sink.note_unaccepted_records = lambda records: received.update(records=list(records))
    monitor = make_monitor(stage, sink)
    with pytest.raises(HardwareError, match="disk failed"):
        with monitor:
            monitor.move_and_check(.1, capture_kind="sim9")
            sink.failure = OSError("disk failed")
            monitor.finish_record()
    state = monitor.handoff_report_state()
    assert state["unaccepted_record_count"] == 1
    assert received["metadata"]["effective_position_check"]["position_tolerance_um"] == .01
    assert received["metadata"]["clock"]["name"] == "perf_counter"
    assert len(received["records"][0]["samples"]) == 1


def test_acquisition_session_allows_new_focus_target_between_moves():
    stage = SimulatedZStageAdapter()
    stage.connect()
    with make_monitor(stage) as monitor:
        monitor.move_and_check(.1, capture_kind="prescan")
        monitor.finish_record()
        monitor.move_and_check(.101, capture_kind="best_focus")
        monitor.finish_record()
        assert stage.position_session_active
        assert stage.latest_position_um == .101
    assert not stage.position_session_active


@pytest.mark.parametrize("kwargs", [dict(position_tolerance_um=-1), dict(poll_interval_ms=0),
                                   dict(timeout_ms=float("nan")), dict(poll_interval_ms=3, timeout_ms=2)])
def test_invalid_settings_rejected(kwargs):
    with pytest.raises(ValueError):
        validate_z_acquisition_position_settings(ZAcquisitionPositionSettings(**kwargs))
