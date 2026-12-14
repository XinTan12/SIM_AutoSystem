"""AOTF calibration and local configuration tests; all IO is in temporary files."""

from __future__ import annotations

from io import StringIO

import pytest

from sim_control.aotf import AOTF_WAVELENGTHS, AotfConfig, AotfCurve, read_aotf_csv
from sim_control.config_store import (
    StrictConfigError, app_config_to_dict, load_app_config_strict, parse_v25_payload,
    save_app_config,
)
from sim_control.legacy_settings import merge_sim_candidate, parse_settings_candidate
from sim_control.models import AppConfig, DaqLineConfig, default_daq_line_map


CSV = "wavelength_nm,ao0_voltage_v,first_order_power_mw\n488,1,0\n488,2,2\n488,4,10\n"


def _commissioned() -> AotfConfig:
    return AotfConfig(
        blk_off_voltage=0.5,
        gate_polarities=dict(zip(AOTF_WAVELENGTHS, (True, False, True, False), strict=True)),
        curves=read_aotf_csv(StringIO(CSV)),
    )


def test_aotf_curves_invert_measured_power_and_use_separate_off_voltage():
    aotf = _commissioned()
    assert aotf.voltage_for(488, simulation=False, percent=0) == 0.5
    assert aotf.voltage_for(488, simulation=False, percent=20) == 2
    assert aotf.voltage_for(488, simulation=False, percent=40) == pytest.approx(2.5)
    assert aotf.voltage_for(488, simulation=False, percent=100) == 4
    assert aotf.active_high(488, simulation=False) is False
    assert aotf.active_high(405, simulation=False) is True  # known off level, even without curve
    assert aotf.available(405, simulation=False) is False
    with pytest.raises(ValueError, match="locked"):
        aotf.voltage_for(405, simulation=False, percent=0)


def test_decreasing_voltage_curve_is_valid_but_simulation_is_isolated():
    aotf = _commissioned()
    aotf.curves[638] = AotfCurve(((3, 15), (5, 0), (4, 5)))
    assert aotf.voltage_for(638, 50, simulation=False) == pytest.approx(3.75)
    assert aotf.voltage_for(638, 50, simulation=True) == 2.5
    assert aotf.off_voltage(simulation=True) == 0
    assert aotf.active_high(638, simulation=True) is True
    unverified = AotfConfig(curves=aotf.curves)
    assert unverified.available(638, simulation=True)
    assert not unverified.available(638, simulation=False)
    with pytest.raises(ValueError, match="locked"):
        unverified.off_voltage(simulation=False)


@pytest.mark.parametrize("bad", [
    "488,1,0\n488,3,1\n488,2,2\n",  # voltage reverses inside the branch
    "488,1,0\n488,3,1\n488,2,1\n",  # repeated power
    "488,1,0\n488,1,2\n",            # repeated voltage
    "488,0,1\n488,2,2\n",            # no measured zero anchor
    "488,0,0\n488,5.01,1\n",         # beyond BLK range
    "488,0,0\n488,1,nan\n",
    "488,0,0\n488,1,-1\n",
    "647,0,0\n647,1,1\n",            # FLM red not this hardware
    "488,0,0,extra\n",
])
def test_invalid_measurements_rejected(bad):
    with pytest.raises(ValueError):
        read_aotf_csv(StringIO(CSV.splitlines()[0] + "\n" + bad))


@pytest.mark.parametrize("percent", [-1, 101, float("nan"), float("inf"), True, "50"])
def test_percent_outside_range_never_generates_voltage(percent):
    with pytest.raises(ValueError):
        _commissioned().voltage_for(488, percent, simulation=False)


def test_partial_commissioning_cannot_use_known_gate_or_calibration_in_real_mode():
    aotf = _commissioned()
    del aotf.gate_polarities[638]
    assert not aotf.available(488, simulation=False)
    with pytest.raises(ValueError, match="locked"):
        aotf.active_high(488, simulation=False)
    aotf.gate_polarities[638] = True
    aotf.blk_off_voltage = None
    with pytest.raises(ValueError, match="locked"):
        aotf.voltage_for(488, 23, simulation=False)


def test_v25_plain_direct_and_v26_round_trip(tmp_path):
    cfg = AppConfig()
    path = tmp_path / "config.json"
    v25 = app_config_to_dict(cfg)
    assert v25["config_version"] == 25
    assert "aotf" not in v25
    assert parse_v25_payload(v25).aotf is None

    cfg.aotf = _commissioned()
    cfg.aotf.live_percent[488] = 23
    cfg.aotf.record_percent[488] = 44
    raw = app_config_to_dict(cfg)
    assert raw["config_version"] == 26
    assert raw["aotf"]["gate_channels"] == {"405": 1, "488": 2, "561": 3, "638": 4}
    assert "live_enabled" not in raw["aotf"]
    save_app_config(cfg, path)
    loaded = load_app_config_strict(path, system="microfluidics", pinned=True)
    assert loaded.config_version == 26
    assert loaded.aotf == cfg.aotf
    candidate = parse_settings_candidate(raw)
    assert candidate.sim_config.aotf == cfg.aotf


@pytest.mark.parametrize("corrupt", [
    lambda raw: raw.pop("aotf"),
    lambda raw: raw.update(aotf=None),
    lambda raw: raw.update(config_version=25),
    lambda raw: raw.update(system="flm"),
    lambda raw: raw.update(red_laser_nm=647),
    lambda raw: raw["aotf"].update(ao_channel="ao1"),
    lambda raw: raw["aotf"]["gate_channels"].update({"488": 1}),
    lambda raw: raw["aotf"]["gate_polarities"].update({"488": 1}),
    lambda raw: raw["aotf"].update(blk_off_voltage=float("nan")),
    lambda raw: raw["aotf"]["live_percent"].update({"488": 101}),
    lambda raw: raw["daq"].update(laser_488_line="Dev1/port0/line13"),
    lambda raw: raw["aotf"]["curves"].update({"488": [[1, 2], [0, 1]]}),
])
def test_malformed_aotf_configuration_never_falls_back_to_direct_dio(corrupt):
    raw = app_config_to_dict(AppConfig(aotf=_commissioned()))
    corrupt(raw)
    with pytest.raises(StrictConfigError):
        parse_v25_payload(raw)


def _daq(device_name):
    return DaqLineConfig(device_name=device_name, **default_daq_line_map(device_name))


def test_experiment_load_preserves_local_v26_and_cannot_activate_local_v25():
    local = AppConfig(aotf=_commissioned(), daq=_daq("LocalNIDev"), config_path="machine.json")
    local.aotf.live_percent[488] = 42
    stored = AppConfig(daq=_daq("AnotherDev"), red_laser_nm=647, selected_laser_nm=647)
    stored.timing.sample_rate_hz = 55000
    merged = merge_sim_candidate(local, stored)
    assert merged.config_version == 26
    assert merged.aotf == local.aotf
    assert merged.aotf is not local.aotf
    assert merged.daq == local.daq
    assert merged.selected_laser_nm == 638
    assert merged.red_laser_nm == 638
    assert merged.config_path == "machine.json"
    assert merged.timing.sample_rate_hz == 55000

    base = AppConfig(daq=_daq("DirectNIDev"))
    merged = merge_sim_candidate(base, local)
    assert merged.aotf is None
    assert merged.config_version == 25
    assert merged.daq == base.daq


def test_v26_declared_experiment_cannot_fall_through_to_legacy_parameters():
    from sim_control.legacy_settings import SettingsFileError

    with pytest.raises(SettingsFileError):
        parse_settings_candidate({"config_version": 26, "sim_save_folder": "X:/somewhere"})


@pytest.mark.parametrize("remove", ["daq", "system", "red_laser_nm"])
def test_compatibility_parser_requires_explicit_v26_wiring_and_identity(remove):
    from sim_control.config_store import app_config_from_dict

    raw = app_config_to_dict(AppConfig(aotf=_commissioned()))
    del raw[remove]
    with pytest.raises(ValueError, match="explicit"):
        app_config_from_dict(raw)
