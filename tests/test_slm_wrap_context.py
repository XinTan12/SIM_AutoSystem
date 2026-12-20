import json
from unittest.mock import Mock

from PyQt5 import QtWidgets

from sim_control.models import DaqLineConfig, TimingConfig
from sim_control.slm_wrap_context import export_wrap_context, read_wrap_context
from tests.test_aotf_sim9_pattern_handoff import mf_live  # noqa: F401
from tests.test_slm_lit_pair_source import _profile


def test_context_uses_readonly_identity_and_exports_reference_not_cert(tmp_path):
    profile = _profile("1.7")
    slm = Mock()
    slm.is_connected.return_value = True
    slm.read_repertoire_name.return_value = profile.repertoire_name
    slm.list_running_orders.return_value = list(profile.running_orders)
    slm.read_wrap_hardware_identity.return_value = {
        "serial_number": 48, "microcode_version": "4.3.2.1", "microcode_timestamp": "F180 test",
    }
    bundle = read_wrap_context(slm, profile, DaqLineConfig(), TimingConfig(),
                               wavelength_nm=561, exposure_us=10_000)
    identity = bundle[0]
    assert identity["ro_name"] == "561_1.7_2d_10ms"
    assert identity["slm_identity"]["serial_number"] == 48
    assert identity["evidence_kind"] == "context_only"
    assert not {"observed_45_ordered_frames", "trace_sha256", "measured_max_us"}.intersection(identity)
    assert {call[0] for call in slm.mock_calls} == {
        "is_connected", "read_repertoire_name", "list_running_orders", "read_wrap_hardware_identity",
    }
    out = export_wrap_context(tmp_path, bundle)
    assert {item.name for item in out.iterdir()} == {
        "sim9_wrap_context.local.json", "18_edges_reference_only.csv", "45_edges_reference_only.csv",
    }
    assert "OFFLINE_REFERENCE_NOT_MEASURED_NOT_CERTIFIED" in (
        out / "45_edges_reference_only.csv"
    ).read_text(encoding="utf-8")
    assert json.loads((out / "sim9_wrap_context.local.json").read_text(encoding="utf-8")) == identity


def test_actual_mf_config_menu_exposes_context_but_refuses_simulated_board(mf_live, monkeypatch):
    window, _, controller, _ = mf_live
    assert controller.backend.simulation_mode
    dialogs = []
    monkeypatch.setattr(QtWidgets.QMessageBox, "information", lambda *args: dialogs.append(args[2]))
    dialog = Mock()
    monkeypatch.setattr(QtWidgets.QFileDialog, "getExistingDirectory", dialog)
    actions = window._config_menu_button.menu().actions()
    action = next(action for action in actions if action.objectName() == "actionExportSlmWrapContext")
    action.trigger()
    dialog.assert_not_called()
    assert dialogs and "实机 SLM" in dialogs[0]
