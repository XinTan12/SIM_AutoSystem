"""Run the actual FLM entry with simulated DAQ enumeration and temporary settings."""

from sim_control.config_store import save_app_config
from sim_control.models import AppConfig, BackendConfig, DaqLineConfig
from systems import FLM
from tests.flm.test_flm_window_boundary import run_flm_main


_DAQ_SETUP = r"""
from PyQt5 import QtTest
from sim_control.main_window import SimMainWindow
from sim_control.sim_adapters import SimulatedDaqAdapter

enum_calls = []
output_calls = []

def list_devices(self, default_device="Dev1"):
    enum_calls.append(("devices", default_device))
    return ["Dev2", "Dev3"]

def list_lines(self, device_name=None, default_device=None):
    device = device_name or default_device
    enum_calls.append(("lines", device))
    return [f"{device}/port0/line{i}" for i in range(16)]

def no_output(self, *args, **kwargs):
    output_calls.append((args, kwargs))
    raise AssertionError("DAQ configuration editing must not emit an output")

SimulatedDaqAdapter.list_devices = list_devices
SimulatedDaqAdapter.list_port0_lines = list_lines
SimulatedDaqAdapter.set_all_low = no_output
SimulatedDaqAdapter.set_line = no_output
SimulatedDaqAdapter.pulse_line = no_output
SimulatedDaqAdapter.play_waveform = no_output
SimMainWindow._daq_sync_uses_async_command = lambda self: True

def wait_until(predicate, description, timeout=8):
    deadline = time.monotonic() + timeout
    while not predicate() and time.monotonic() < deadline:
        QtTest.QTest.qWait(10)
    assert predicate(), description
"""


_DAQ_CHECK = r"""
        window = captured["window"]
        context = captured["context"]
        ui = window.ui
        config_path = context.config_path
        controller = window.sim_acquisition_controller
        original = window.sim_app_config.daq
        start_version = window._config_writer.latest_version
        original_disk_daq = json.loads(config_path.read_bytes())["daq"]
        tab = ui.tabWidget_simConfiguration
        assert tab.currentWidget() is not ui.tab_sim_daq
        assert [call for call in enum_calls if call[0] == "lines"] == []

        tab.setCurrentWidget(ui.tab_sim_daq)
        combos = window.main_daq_line_combos
        expected_lines = {f"Dev2/port0/line{i}" for i in range(16)}
        red = combos["laser_red_line"]
        camera = combos["camera_trigger_line"]
        wait_until(
            lambda: window._main_daq_refresh_thread is None and red.count() == 16 and red.isEnabled(),
            "DAQ lines never populated on page open",
        )
        assert ("lines", "Dev2") in enum_calls
        assert ui.cmb_main_daq_device.currentText() == "Dev2"
        for role, combo in combos.items():
            assert combo.isEnabled(), role
            assert {combo.itemText(i) for i in range(combo.count())} == expected_lines, role
            assert combo.currentText() == original.line_map()[role], role
        assert window.sim_app_config.daq == controller.daq_config == original
        assert window._config_writer.latest_version == start_version
        assert json.loads(config_path.read_bytes())["daq"] == original_disk_daq

        new_line = "Dev2/port0/line14"
        red.setCurrentIndex(red.findText(new_line))
        def saved_line():
            return json.loads(config_path.read_text(encoding="utf-8"))["daq"]["laser_red_line"]
        wait_until(
            lambda: red.isEnabled() and controller.daq_config.laser_red_line == new_line and saved_line() == new_line,
            "Valid DAQ edit was not applied and persisted",
        )
        assert window.sim_app_config.daq.laser_red_line == new_line
        assert controller.daq_config.laser_red_line == new_line
        good_version = window._config_writer.latest_version
        good_config = config_path.read_bytes()

        red.setCurrentIndex(red.findText(camera.currentText()))
        wait_until(lambda: red.currentText() == new_line, "Duplicate DAQ edit did not restore last good mapping")
        assert {red.itemText(i) for i in range(red.count())} == expected_lines
        assert window._config_writer.latest_version == good_version
        assert config_path.read_bytes() == good_config
        assert window.sim_app_config.daq.laser_red_line == controller.daq_config.laser_red_line == new_line
        # Load/failure UI refills must not collapse the already verified choices.
        assert SimMainWindow._refill_main_daq_controls_from_config(window, mark_unsynced=True)
        assert {red.itemText(i) for i in range(red.count())} == expected_lines
        assert red.currentText() == new_line

        # An explicit device change carries the validated role indices to the new device.
        ui.cmb_main_daq_device.setCurrentIndex(ui.cmb_main_daq_device.findText("Dev3"))
        wait_until(
            lambda: red.isEnabled() and controller.daq_config.device_name == "Dev3"
            and saved_line() == "Dev3/port0/line14",
            "Explicit device change was not applied and persisted",
        )
        assert ("lines", "Dev3") in enum_calls
        assert config_path.read_bytes() != good_config
        for role, line in controller.daq_config.line_map().items():
            wanted = new_line if role == "laser_red_line" else original.line_map()[role]
            assert line == wanted.replace("Dev2/", "Dev3/"), role
            assert combos[role].currentText() == line
        assert not output_calls
"""


def test_flm_daq_page_enumerates_and_persists_only_valid_line_edits(tmp_path):
    path = FLM.config_path_in(tmp_path)
    daq = DaqLineConfig(
        device_name="Dev2",
        **{role: line.replace("Dev1/", "Dev2/") for role, line in DaqLineConfig().line_map().items()},
    )
    save_app_config(AppConfig(
        system="flm", red_laser_nm=647, daq=daq, backend=BackendConfig(simulation_mode=True),
    ), path)
    result = run_flm_main(tmp_path, extra_setup=_DAQ_SETUP, exec_checks=_DAQ_CHECK)
    assert result["forbidden"] == []
    assert result["closed"] is True
