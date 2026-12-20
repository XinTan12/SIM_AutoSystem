"""End-to-end Microfluidics batch SIM9 writes one TIFF using fake hardware."""

import pytest

from sim_control.aotf import AotfConfig
from sim_control.config_store import save_app_config
from sim_control.models import AppConfig, BackendConfig, SaveSettings
from systems import MICROFLUIDICS
from tests.flm import test_flm_window_boundary as boundary
from tests.flm.test_flm_sim9_tiff_timing import _SETUP


_MF_SETUP = r"""
import importlib
from types import ModuleType
from systems.microfluidics.app import configure_import_paths
configure_import_paths()
for module_name in ("MCUTriggerThread", "mvsdk", "FastCameraThread"):
    sys.modules[module_name] = ModuleType(module_name)
sys.modules["mvsdk"].CameraEnumerateDevice = lambda: []
main_module = importlib.import_module("control_wangbo.main")
fake_control_root = temp_root / "legacy"
fake_control_root.mkdir()
main_module.__file__ = str(fake_control_root / "main.py")
from tests.microfluidics.test_main_window_hooks_integration import FakeDiagnostics
from sim_control.main_window import window as window_module
window_module.RuntimeDiagnostics = FakeDiagnostics
"""


_CHECK = r"""
        from threading import Event

        window = captured["window"]
        controller = window.sim_acquisition_controller
        camera = controller.camera_adapter
        daq = controller.daq_adapter
        use_aotf = scenario.startswith("aotf")
        aotf_backend = getattr(daq, "_daq", None) if use_aotf else None
        if use_aotf:
            assert aotf_backend is not None
        temp_config = captured["context"].config_path
        folder = temp_root / "raw"
        events, starts, plans, saved, failed, dialogs = [], [], [], [], [], []
        preview_switches, aotf_calls_at_publish = [], []
        QtWidgets.QMessageBox.warning = lambda _owner, title, text: dialogs.append((title, text))
        QtWidgets.QMessageBox.information = lambda _owner, title, text: dialogs.append((title, text))
        delayed_ack = scenario == "aotf_async_ack"
        activation_entered, release_activation = Event(), Event()
        preview_apply = object()

        def on_save_dialog(*_):
            if delayed_ack:
                assert window._sim_camera_apply_thread is None
                window._sim_camera_apply_thread = preview_apply

        window._show_sim_raw_stack_saved_dialog = on_save_dialog
        capture = camera.read_frame_sequence
        arm = camera.arm
        recording_daq = aotf_backend or daq
        play = recording_daq.play_waveform
        start = controller.start_single_acquisition
        write = pipeline._publish_raw_stack_exclusively
        playing, release_waveform = Event(), Event()
        real_unverified = scenario in {"real_unverified2", "real_unverified5"}
        requested_groups = {
            "single": 1, "aotf1": 1, "aotf_async_ack": 1, "aotf_missing3dir": 1, "ok5": 5, "aotf5": 5,
            "real_unverified2": 2, "real_unverified5": 5,
        }.get(scenario, 3)
        expected_pages = requested_groups * 9

        def track_start(*args, **kwargs):
            task_id = start(*args, **kwargs)
            starts.append(task_id)
            return task_id

        def camera_arm(frame_count):
            events.append(("arm", frame_count))
            return arm(frame_count)

        def daq_play(device, plan, *, stop_event=None):
            plans.append(plan)
            events.append(("waveform", plan.sample_count))
            camera_line = int(window.sim_app_config.daq.camera_trigger_line.rsplit("line", 1)[1])
            slm_line = int(window.sim_app_config.daq.slm_trigger_line.rsplit("line", 1)[1])
            words = np.asarray(plan.packed_port_values)
            assert words.dtype == np.uint32 and len(words) == plan.sample_count
            for line in (camera_line, slm_line):
                high = (words & np.uint32(1 << line)) != 0
                edges = np.flatnonzero(~high[:-1] & high[1:])
                assert len(edges) == expected_pages
                # Group boundaries do not add a software re-arm interval.
                assert np.all(np.diff(edges) == np.diff(edges)[0])
            if scenario in {"replay", "cancel"}:
                playing.set()
                assert release_waveform.wait(8), "test did not release the only waveform"
            if scenario == "capture_fail":
                raise RuntimeError("injected continuous SIM9 waveform failure")
            return play(device, plan, stop_event=stop_event)

        def camera_frames(*args, **kwargs):
            pixels, stamps = capture(*args, **kwargs)
            assert pixels.shape == (expected_pages, 576, 576)
            events.append(("read", len(pixels)))
            for n in range(requested_groups):
                for i in range(9):
                    pixels[n * 9 + i, 8:16, 8:16] = 1000 * (n + 1) + i
            return pixels, stamps

        def writer(stack, path, *args, **kwargs):
            assert stack.shape == (expected_pages, 576, 576)
            assert Path(path).name.startswith("1_")
            events.append(("write", stack.shape[0]))
            if scenario in {"write_fail", "aotf_write_fail"}:
                raise OSError("injected final TIFF publication failure")
            actual = write(stack, path, *args, **kwargs)
            events.append(("publish", stack.shape[0]))
            if use_aotf:
                aotf_calls_at_publish.append(tuple(aotf_backend.aotf_calls))
            return actual

        def disk_number():
            try:
                return json.loads(temp_config.read_text(encoding="utf-8"))["save"]["next_number"]
            except PermissionError:
                # Windows may reject a concurrent read during atomic replacement.
                # Let wait_for retry the temporary config; the expected value is still required.
                return None

        controller.start_single_acquisition = track_start
        camera.arm = camera_arm
        camera.read_frame_sequence = camera_frames
        recording_daq.play_waveform = daq_play
        if scenario == "hardware":
            camera.get_last_hardware_timestamps = lambda: [10 + i * .02 for i in range(expected_pages)]
        elif scenario == "reset_clock":
            camera.get_last_hardware_timestamps = lambda: [10 + (i % 9) * .02 for i in range(expected_pages)]
        pipeline._publish_raw_stack_exclusively = writer
        wait_for(lambda: not SimMainWindow._sim_runtime_busy(window), "startup workers did not idle")
        wait_for(lambda: SimMainWindow._sim_save_folder_gate(window, manual=False, what="test"),
                 "temporary save folder not ready")
        controller.connect_camera()
        controller.connect_slm()
        verified_slm_ro = []
        if real_unverified:
            from zipfile import ZipFile
            from sim_control import slm_wrap_qualification
            from sim_control.slm_lit_pair_source import _read_orders

            slm_wrap_qualification.SLM_WRAP_CERTIFICATE = temp_root / "missing-wrap-certificate.json"
            with ZipFile(slm_wrap_qualification.SLM_WRAP_F180_DIR / "2d_1.75.repz11") as archive:
                _, source_orders, _ = _read_orders(
                    archive.read("2d_1.75.rep").decode("utf-8").replace("\r\n", "\n"),
                )
            # The in-process SLM reports the actual archived F180 RO order/name
            # list and ACT_HARDWARE, but all hardware interfaces stay simulated.
            slm = controller.slm_adapter
            slm._running_orders = [name for _, name in source_orders]
            slm.read_wrap_hardware_identity = lambda: {
                "serial_number": 1234, "microcode_version": "fake-v1", "microcode_timestamp": "fake-ts",
            }
            slm.get_running_order_activation_state = lambda: {"code": 0x54, "name": "MHW(simulated)"}

            def verify_selected_ro(index):
                assert index == slm._prepared.metadata["running_order_index"]
                verified_slm_ro.append(index)

            slm.verify_selected_running_order = verify_selected_ro
            controller.refresh_slm_repertoire()
        window.sim_camera_connected = window.sim_slm_connected = True
        slm = controller.slm_adapter
        if scenario == "aotf_missing3dir":
            scan = slm.list_running_orders_with_activation

            def scan_without_selectable_3dir():
                return [
                    {**item, "is_immediate": False, "activation_type": 0x04}
                    if item["name"] == "488_1.75_2d_imm_3dir" else item
                    for item in scan()
                ]

            slm.list_running_orders_with_activation = scan_without_selectable_3dir
        window._apply_sim_slm_repertoire_result(window._read_sim_slm_running_orders(controller, 488, 10000))
        activate = slm.activate_prepared_patterns

        def track_slm_activation():
            activate()
            name = slm._prepared.metadata.get("running_order_name", "")
            if name.endswith("_3dir"):
                if delayed_ack:
                    activation_entered.set()
                    assert release_activation.wait(8), "test did not release the fake SLM ACK"
                preview_switches.append((name, tuple(events), tuple(aotf_backend.aotf_calls) if use_aotf else ()))

        slm.activate_prepared_patterns = track_slm_activation
        if delayed_ack:
            activate_now = window._activate_immediate_now

            def activate_asynchronously(index, wavelength, *, dark_default=False):
                assert dark_default
                # Enter the real QThread dispatch branch, but keep the already
                # initialized controller and fake adapters in simulation.
                backend = window.sim_app_config.backend
                window.sim_app_config.backend = replace(backend, simulation_mode=False)
                try:
                    return activate_now(index, wavelength, dark_default=dark_default)
                finally:
                    window.sim_app_config.backend = backend

            window._activate_immediate_now = activate_asynchronously
        window.update_sim_camera_action_buttons()
        window.ensure_sim_raw_stack_save_worker()
        worker = window.sim_raw_stack_save_worker
        worker.signal_stack_saved.connect(lambda task, path: saved.append((task, path)))
        worker.signal_stack_save_failed.connect(lambda task, message: failed.append((task, message)))
        count = window.ui.spin_sim9_group_count
        count.setValue(requested_groups)
        acquire = window.ui.btn_sim9_acquire
        assert acquire.isEnabled()
        original_backend = controller.backend
        try:
            if real_unverified:
                # Only the immutable task payload sees real mode; the window
                # and existing factory/adapters remain isolated simulations.
                controller.backend = replace(original_backend, simulation_mode=False)
            acquire.click()
        finally:
            controller.backend = original_backend
        if scenario in {"replay", "cancel"}:
            try:
                wait_for(playing.is_set, "continuous waveform did not start")
                assert not saved and not list(folder.glob("*.tif"))
                assert window.sim_save_next_number == disk_number() == 1
                assert window._sim9_batch is not None
                if scenario == "cancel":
                    assert acquire.isEnabled()
                    acquire.click()
                else:
                    assert starts == [window.sim_current_task_id]
                    active_batch = window._sim9_batch
                    original_dialogs = list(dialogs)
                    # Replayed notification from a different task cannot advance
                    # or stop the continuous finite acquisition.
                    stale_id = starts[0] + "-stale"
                    window.__dict__.setdefault("_sim9_last_batch_tasks", {})[stale_id] = True
                    window.slot_handle_sim_acquisition_ready({"task_id": stale_id})
                    window.slot_handle_sim_acquisition_failed(stale_id, "injected stale failure")
                    window.slot_handle_sim_acquisition_cancelled(stale_id, "injected stale cancellation")
                    assert window.sim_current_task_id == starts[0]
                    assert window.sim_acquisition_in_progress and window.sim_current_acquisition_raw_only
                    assert window._sim9_batch is active_batch
                    assert dialogs == original_dialogs
            finally:
                release_waveform.set()

        succeeds = scenario in {"single", "ok", "ok5", "aotf1", "aotf5", "aotf_missing3dir",
                               "aotf_async_ack", "replay", "hardware", "reset_clock",
                               "real_unverified2", "real_unverified5"}
        try:
            wait_for(lambda: (not succeeds or len(saved) == 1) and getattr(window, "_sim9_batch", None) is None
                     and not window.sim_acquisition_in_progress, "batch did not terminate")
        except AssertionError as exc:
            raise AssertionError(f"{exc}: events={events}, saved={saved}, failed={failed}, dialogs={dialogs}") from exc
        wait_for(lambda: disk_number() == (2 if succeeds else 1), "disk prefix did not settle")
        QtTest.QTest.qWait(100)
        assert window.sim_save_next_number == (2 if succeeds else 1)
        assert len(starts) == len(plans) == 1
        assert events[:2] == [("arm", expected_pages), ("waveform", plans[0].sample_count)]
        files = list(folder.glob("*.tif"))
        expect_preview_switch = scenario in {"aotf1", "aotf5", "aotf_async_ack"}
        combo = window.ui.cmb_SLM_immediateRO
        if delayed_ack:
            assert window._sim_camera_apply_thread is preview_apply
            assert not activation_entered.is_set()
            assert combo.currentData() is None
            window._sim_camera_apply_thread = None
            try:
                wait_for(activation_entered.is_set, "post-SIM9 pattern did not wait for camera apply")
                assert combo.currentData() is None
                assert window.sim_immediate_active_ro_index is None
                assert not controller.live_laser_enabled
            finally:
                release_activation.set()
        if expect_preview_switch:
            wait_for(lambda: len(preview_switches) == 1 and combo.currentText().endswith("_3dir"),
                     "same-wavelength 3dir was not loaded and confirmed")
            name, events_at_switch, daq_calls_at_switch = preview_switches[0]
            assert name == combo.currentText() == "488_1.75_2d_imm_3dir"
            assert events_at_switch[-1] == ("publish", expected_pages)
            assert aotf_calls_at_publish == [daq_calls_at_switch]
            assert tuple(aotf_backend.aotf_calls) == daq_calls_at_switch
            assert not controller.live_laser_enabled
        else:
            assert not preview_switches
            assert combo.currentData() is None
        if use_aotf:
            calls = aotf_backend.aotf_calls
            waveform_entries = [entry for entry in calls if entry[0] == "waveform"]
            assert len(waveform_entries) == 1 and waveform_entries[0][2] is plans[0]
            preset = ("ao0", window.sim_app_config.daq.device_name,
                      window.sim_app_config.aotf.voltage_for(488, 35, simulation=True))
            assert calls.count(preset) == 1
            assert [entry[0] for entry in calls[-3:]] == ["gate", "ao0", "close"]
            assert calls[-3][-1] == calls[-2][-1] == 0
        if not succeeds:
            assert not files and not saved
            if scenario in {"write_fail", "aotf_write_fail"}:
                assert events[2:] == [("read", expected_pages), ("write", expected_pages)]
                assert len(failed) == 1 and "injected final TIFF" in failed[0][1]
            else:
                assert events[2:] == []
                if scenario == "capture_fail":
                    assert any("injected continuous SIM9" in message for _, message in dialogs), dialogs
        else:
            assert len(files) == len(saved) == 1
            path = Path(saved[0][1])
            assert path == files[0] and path.name.startswith("1_")
            assert events[2:] == [
                ("read", expected_pages), ("write", expected_pages), ("publish", expected_pages),
            ]
            with tifffile.TiffFile(path) as tif:
                pixels = tif.asarray()
                assert len(tif.pages) == expected_pages
                assert pixels.shape == (expected_pages, 576, 576) and pixels.dtype == np.uint16
                sentinels = [1000 * n + i for n in range(1, requested_groups + 1) for i in range(9)]
                np.testing.assert_array_equal(pixels[:, 8, 8], sentinels)
                timing = json.loads(tif.pages[0].description)["sim9_timing"]
                if requested_groups == 1:
                    assert len(timing["frame_host_observed_utc"]) == 9
                    assert "frame_groups" not in timing
                else:
                    assert timing["collection_mode"] == "continuous_ni_waveform"
                    wrap = timing["slm_wrap_qualification"]
                    assert wrap["source"] == ("unverified_wrap" if real_unverified else "simulation_only")
                    if real_unverified:
                        assert wrap["guard_us"] == plans[0].metadata["slm_wrap_guard_us"] == 1000
                        assert (plans[0].metadata["inter_frame_gap_samples"] * 1_000_000
                                >= 1000 * plans[0].sample_rate_hz)
                        assert not slm_wrap_qualification.SLM_WRAP_CERTIFICATE.exists()
                        assert verified_slm_ro
                    assert path.stem.endswith(f"_{requested_groups}x9")
                    assert timing["group_count"] == requested_groups
                    assert timing["frames_per_group"] == 9 and timing["page_count"] == expected_pages
                    assert len(timing["frame_groups"]) == requested_groups
                    for n, entry in enumerate(timing["frame_groups"], 1):
                        assert entry["group_index"] == n
                        assert entry["first_page"] == (n - 1) * 9 + 1
                        assert entry["last_page"] == n * 9
                if scenario == "hardware":
                    expected = [10 + i * .02 for i in range(expected_pages)]
                    np.testing.assert_allclose(timing["frame_camera_timestamps_s"], expected, rtol=0, atol=1e-9)
                    np.testing.assert_allclose(timing["frame_camera_adjacent_intervals_s"], np.diff(expected),
                                               rtol=0, atol=1e-9)
                    np.testing.assert_allclose(timing["inter_group_gaps_s"], [.02] * (requested_groups - 1),
                                               rtol=0, atol=1e-9)
                else:
                    assert "frame_camera_timestamps_s" not in timing
                    assert len(timing["frame_host_observed_utc"]) == expected_pages
"""


@pytest.mark.parametrize("scenario", [
    "single", "ok", "ok5", "capture_fail", "write_fail", "cancel", "replay",
    "hardware", "reset_clock", "real_unverified2", "real_unverified5",
    "aotf1", "aotf5", "aotf_write_fail", "aotf_missing3dir", "aotf_async_ack",
])
def test_mf_entry_sim9_batch_writes_one_file_or_nothing(tmp_path, monkeypatch, scenario):
    config = AppConfig(
        system="microfluidics", red_laser_nm=638, backend=BackendConfig(simulation_mode=True),
        save=SaveSettings(folder=str(tmp_path / "raw")),
    )
    if scenario.startswith("aotf"):
        config.config_version = 26
        config.aotf = AotfConfig(record_percent={488: 35})
    config.camera.roi_width = config.camera.roi_height = 576
    config.z_scan.enabled = False
    save_app_config(config, MICROFLUIDICS.config_path_in(tmp_path))
    script = (
        boundary.CHILD_SCRIPT.replace("from systems.flm import app as flm_app", "from systems.microfluidics import app as flm_app")
        .replace("stage_adapter.Ti2ZStageAdapter, LedPowerController,", "stage_adapter.Ti2ZStageAdapter,")
    )
    monkeypatch.setattr(boundary, "CHILD_SCRIPT", script)
    result = boundary.run_flm_main(
        tmp_path, extra_setup=f"scenario = {scenario!r}\n" + _SETUP + _MF_SETUP, exec_checks=_CHECK,
    )
    assert result["exit_code"] == 0, result["ui_calls"]
    assert result["config_system"] == "microfluidics"
    assert result["window_class"] == "control_wangbo.main.MainWindow"
    assert result["forbidden"] == []
    assert result["closed"] is True
