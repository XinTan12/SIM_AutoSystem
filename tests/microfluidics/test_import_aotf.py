"""Offline microfluidics v26 bootstrap and CSV installation in temporary files."""

from __future__ import annotations

from unittest.mock import Mock

import pytest

from sim_control.aotf import AOTF_WAVELENGTHS
from sim_control.config_lock import ConfigLockError, acquire_config_lock
from sim_control.config_store import app_config_to_dict, load_app_config_strict, save_app_config
from sim_control.models import AppConfig, DaqLineConfig, default_daq_line_map
from systems.microfluidics import import_aotf


CSV = "wavelength_nm,ao0_voltage_v,first_order_power_mw\n488,1,0\n488,2,2\n488,4,10\n"


def test_import_preview_then_pinned_atomic_write_without_real_devices(tmp_path, capsys, monkeypatch):
    path = tmp_path / "machine.json"
    csv_path = tmp_path / "measured.csv"
    save_app_config(AppConfig(), path)
    original = path.read_bytes()
    csv_path.write_text(CSV, encoding="utf-8")
    args = ["--config", str(path), "--csv", str(csv_path)]
    lock = Mock(wraps=acquire_config_lock)
    monkeypatch.setattr(import_aotf, "acquire_config_lock", lock)
    assert import_aotf.main(args) == 0
    lock.assert_not_called()
    assert path.read_bytes() == original
    assert "仅预览" in capsys.readouterr().out

    assert import_aotf.main(args + ["--write"]) == 0
    lock.assert_called_once_with(path)
    loaded = load_app_config_strict(path)
    assert 488 in loaded.aotf.curves
    assert not loaded.aotf.available(488, simulation=False)

    assert import_aotf.main(args + [
        "--write", "--gate-polarities", "high", "low", "high", "low", "--blk-off-voltage", "0.5",
    ]) == 0
    loaded = load_app_config_strict(path)
    assert loaded.aotf.blk_off_voltage == 0.5
    assert [loaded.aotf.gate_polarities[nm] for nm in AOTF_WAVELENGTHS] == [True, False, True, False]
    assert loaded.aotf.voltage_for(488, 40, simulation=False) == pytest.approx(2.5)
    assert loaded.aotf.available(488, simulation=False)


def test_import_lock_failure_preserves_target(tmp_path, capsys, monkeypatch):
    path = tmp_path / "machine.json"
    csv_path = tmp_path / "measured.csv"
    save_app_config(AppConfig(), path)
    original = path.read_bytes()
    csv_path.write_text(CSV, encoding="utf-8")
    monkeypatch.setattr(import_aotf, "acquire_config_lock",
                        Mock(side_effect=ConfigLockError("busy", 0, "config lock busy")))
    assert import_aotf.main(["--config", str(path), "--csv", str(csv_path), "--write"]) == 2
    assert path.read_bytes() == original
    assert "config lock busy" in capsys.readouterr().err


def test_init_locked_v26_before_any_measurements_only_writes_on_explicit_request(tmp_path, capsys, monkeypatch):
    path = tmp_path / "machine.json"
    config = AppConfig(daq=DaqLineConfig(device_name="LocalNIDev", **default_daq_line_map("LocalNIDev")))
    config.backend.simulation_mode = False
    config.selected_laser_nm = 561
    config.save.folder = "X:/local-recordings"
    save_app_config(config, path)
    original = path.read_bytes()
    args = ["--config", str(path), "--init-locked"]
    lock = Mock(wraps=acquire_config_lock)
    monkeypatch.setattr(import_aotf, "acquire_config_lock", lock)

    assert import_aotf.main(args) == 0
    lock.assert_not_called()
    assert path.read_bytes() == original
    assert capsys.readouterr().out.count("真机出光锁定") == 4

    assert import_aotf.main(args + ["--write"]) == 0
    lock.assert_called_once_with(path)
    loaded = load_app_config_strict(path)
    actual = app_config_to_dict(loaded)
    aotf_raw = actual.pop("aotf")
    assert actual.pop("config_version") == 26
    want = app_config_to_dict(config)
    assert want.pop("config_version") == 25
    assert actual == want
    assert set(aotf_raw["gate_polarities"].values()) == {None}
    assert aotf_raw["blk_off_voltage"] is None
    assert aotf_raw["curves"] == {}
    assert set(aotf_raw["live_percent"].values()) == {0}
    assert set(aotf_raw["record_percent"].values()) == {0}
    assert all(not loaded.aotf.available(nm, simulation=False) for nm in AOTF_WAVELENGTHS)

    measured = tmp_path / "curve.csv"
    measured.write_text(CSV, encoding="utf-8")
    assert import_aotf.main(["--config", str(path), "--csv", str(measured), "--write"]) == 0
    old_v26 = path.read_bytes()
    assert import_aotf.main(args + ["--write"]) == 2
    assert path.read_bytes() == old_v26
    assert "不会覆盖现有 v26 标定" in capsys.readouterr().err


@pytest.mark.parametrize("extra", [
    ["--csv", "ignored.csv"],
    ["--gate-polarities", "high", "low", "high", "low"],
    ["--blk-off-voltage", "0"],
])
def test_init_locked_is_mutually_exclusive_with_commissioning_arguments(extra):
    with pytest.raises(SystemExit) as exc:
        import_aotf.main(["--init-locked", *extra])
    assert exc.value.code == 2
