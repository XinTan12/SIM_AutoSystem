"""The microfluidics config menu exposes the SLM wrap context export."""

from __future__ import annotations

from unittest.mock import Mock

from PyQt5 import QtWidgets

from tests.microfluidics.test_aotf_sim9_pattern_handoff import mf_live  # noqa: F401 - shared fixture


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
